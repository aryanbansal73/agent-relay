"""Small-demo recovery and detached signatures for source update bundles."""
import argparse
from contextlib import ExitStack, closing
from importlib import metadata
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import tomllib
from zipfile import BadZipFile, ZipFile

from cryptography.exceptions import InvalidSignature
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from . import db as dbs
from .memory import _prepare
from .store import _assignment, SCHEMA_VERSION
from hashlib import sha256
from time import time

ROOT = Path(__file__).resolve().parents[1]
HUB = "hub.sqlite"
MEMORY = HUB + ".memory.sqlite"
FLEET = HUB + ".devices.sqlite"
TRACES = HUB + ".traces.sqlite"
TRIGGERS = HUB + ".triggers.sqlite"
OPTIONAL = (FLEET, TRACES, TRIGGERS)
FORMAT = b"relay-backup-v1"


def create_file(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)


def verify_memory(db):
    db.execute("INSERT INTO documents(documents) VALUES('integrity-check')")
    if db.execute("SELECT rowid FROM documents EXCEPT SELECT id FROM handoffs").fetchone():
        raise ValueError("Orphaned search document")
    rows = db.execute("""SELECT h.id, h.project, h.handoff_id, d.body
                         FROM handoffs h LEFT JOIN documents d ON d.rowid=h.id""")
    for source, project, handoff_id, raw in rows:
        if not raw:
            raise ValueError("Missing search document")
        body = json.loads(raw)
        if body["handoff_id"] != handoff_id:
            raise ValueError("Mismatched handoff ID")
        # Expired history can be archived. Preserve the original expiry in SQLite.
        body.pop("expires_at", None)
        artifacts = dict(db.execute("SELECT digest,body FROM artifacts WHERE source=?", (source,)))
        _prepare(project, body, artifacts)


def check(db, name):
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or db.execute(
        "PRAGMA foreign_key_check"
    ).fetchone():
        raise ValueError(f"Damaged database {name}")
    if name == MEMORY:
        verify_memory(db)
    elif name == HUB:
        if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            raise ValueError("Incompatible hub schema")
        for digest, body in db.execute("SELECT digest,body FROM artifacts"):
            if digest != "sha256:" + sha256(body.encode()).hexdigest():
                raise ValueError("Lease artifact digest mismatch")
    elif name == FLEET:
        db.execute("SELECT worker_id,revoked FROM devices LIMIT 0")


def backup(state, archive, key):
    if dbs.url() in (None, "sqlite"):
        return _backup(state, archive, key)
    from .dbmove import copy
    with TemporaryDirectory(dir=state) as staging:  # the archive always holds SQLite files
        copy(state, dbs.url(), "sqlite", into=staging)
        _backup(Path(staging), archive, key)


def _backup(state, archive, key):
    cipher = Fernet(key.read_bytes())
    content = BytesIO()
    names = [HUB, MEMORY] + [n for n in OPTIONAL if (state / n).exists()]
    with ExitStack() as stack, ZipFile(content, "w") as bundle:
        bundle.writestr("format", FORMAT)
        # Reserve all writers first. Read committed snapshots from separate connections.
        for name in names:
            path = state / name
            if not path.is_file() or path.is_symlink():
                raise ValueError(f"Expected regular database {name}")
            lock = stack.enter_context(closing(sqlite3.connect(path)))
            lock.execute("BEGIN IMMEDIATE")
        for name in names:
            with closing(sqlite3.connect(state / name)) as db, closing(sqlite3.connect(":memory:")) as copy:
                db.backup(copy)
                with copy:
                    check(copy, name)
                bundle.writestr(name, copy.serialize())
    create_file(archive, cipher.encrypt(content.getvalue()))


def quarantine(db, name):
    if name == HUB:
        if db.execute("UPDATE control SET paused=1,changed=?", (time(),)).rowcount != 1:
            raise ValueError("Missing dispatch control")
        db.execute("DELETE FROM workers")
        db.execute("UPDATE policies SET status='revoked'")
        db.execute("UPDATE tasks SET status='uncertain', expires=0 WHERE status='running'")
        rows = db.execute("""SELECT task_id, task, plan, version FROM tasks
                             WHERE status IN ('queued','awaiting_approval') AND worker_id IS NOT NULL""")
        for task_id, task, plan, version in rows.fetchall():
            _, version, digest, _, _ = _assignment(task_id, json.loads(task), json.loads(plan), version + 1)
            db.execute("""UPDATE tasks SET version=?,digest=?,approved_by=NULL,status='awaiting_approval'
                          WHERE task_id=?""", (version, digest, task_id))
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='pool'").fetchone():
            db.execute("UPDATE pool SET shared=0")  # sharing is consent: each owner gives it again
            db.execute("DELETE FROM invites WHERE used_by IS NULL")
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='session_machines'").fetchone():
            # Their tokens were in the archive and the key that signs permissions was not: each one joins again.
            db.execute("UPDATE session_machines SET active=0")
            db.execute("DELETE FROM session_shares")
            db.execute("DELETE FROM session_codes")
    elif name == FLEET:
        db.execute("UPDATE devices SET state='revoked', revoked=coalesce(revoked, ?)", (time(),))
        db.execute("UPDATE certs SET state='revoked'")
        db.execute("DELETE FROM pairing_codes")
        db.execute("DELETE FROM enrollments")
        db.execute("DELETE FROM device_leases")
    elif name == TRIGGERS:
        db.execute("DELETE FROM schedules")
        db.execute("DELETE FROM repos")


def restore(state, archive, key):
    if state.exists() or state.is_symlink():
        raise FileExistsError("Choose a new restore directory")
    try:
        data = Fernet(key.read_bytes()).decrypt(archive.read_bytes())
    except InvalidToken:
        raise ValueError("Backup authentication failed") from None
    with ZipFile(BytesIO(data)) as bundle, TemporaryDirectory(dir=state.parent) as staging:
        names = bundle.namelist()
        required = {"format", HUB, MEMORY}
        if (not required <= set(names) <= required.union(OPTIONAL) or len(set(names)) != len(names)
                or bundle.read("format") != FORMAT):
            raise ValueError("Unexpected backup contents")
        for name in set(names) - {"format"}:
            path = Path(staging) / name
            create_file(path, bundle.read(name))
            with closing(sqlite3.connect(path)) as db, db:
                check(db, name)
                quarantine(db, name)
        Path(staging).rename(state)


def signing_keys(key):
    signer = Ed25519PrivateKey.generate()
    create_file(key, signer.private_bytes_raw())
    create_file(Path(str(key) + ".pub"), signer.public_key().public_bytes_raw())


def package(archive, key):
    # Only ship the source tree, pinned fixtures and dependency declarations.
    includes = (
        "relay/*.py", "relay/dashboard/*.html", "relay/dashboard/*.css", "relay/dashboard/*.js",
        "schemas/*.json", "examples/*.json", "benchmarks/*/src/*.py", "benchmarks/*/tests/*.py",
        "worker/Cargo.toml", "worker/Cargo.lock", "worker/src/**/*.rs", "worker/tests/**/*.rs",
        "worker/tests/fixtures/*.jsonl", "worker/tests/fixtures/*.sh", "worker/README.md", "requirements.txt",
    )
    signer = Ed25519PrivateKey.from_private_bytes(key.read_bytes())
    packages = {dist.metadata["Name"]: dist.version for dist in metadata.distributions()}
    inventory = {"python": sys.version.split()[0], "installed": packages,
                 "cargo": tomllib.loads((ROOT / "worker/Cargo.lock").read_text())["package"]}
    content = BytesIO()
    with ZipFile(content, "w") as bundle:
        for pattern in includes:
            for path in sorted(ROOT.glob(pattern)):
                if path.resolve() != path or path.samefile(key):
                    raise ValueError("Refusing symlink or private key in package")
                bundle.write(path, path.relative_to(ROOT))
        bundle.writestr("inventory.json", json.dumps(inventory, indent=2, sort_keys=True))
    data = content.getvalue()
    signature = signer.sign(data)
    create_file(archive, data)
    create_file(Path(str(archive) + ".sig"), signature)


def verify(archive, key):
    data = archive.read_bytes()
    verifier = Ed25519PublicKey.from_public_bytes(key.read_bytes())
    try:
        verifier.verify(Path(str(archive) + ".sig").read_bytes(), data)
    except InvalidSignature:
        raise ValueError("Invalid update signature") from None
    with ZipFile(BytesIO(data)) as bundle:
        if bundle.testzip() or "relay/worker.py" not in bundle.namelist():
            raise ValueError("Invalid update contents")
        return json.loads(bundle.read("inventory.json"))


def main():
    parser = argparse.ArgumentParser(prog="python -m relay.recovery")
    commands = parser.add_subparsers(dest="command", required=True)
    for action in ("keygen", "sign-keygen"):
        commands.add_parser(action).add_argument("key", type=Path)
    for action in ("backup", "restore", "package", "verify"):
        command = commands.add_parser(action)
        command.add_argument("archive", type=Path)
        command.add_argument("--key", type=Path, required=True)
        if action in ("backup", "restore"):
            command.add_argument("--state", type=Path, default=Path(".relay"), required=action == "restore")
    args = parser.parse_args()
    if args.command == "keygen":
        create_file(args.key, Fernet.generate_key())
    elif args.command == "sign-keygen":
        signing_keys(args.key)
    elif args.command == "package":
        package(args.archive, args.key)
    elif args.command == "verify":
        print(json.dumps(verify(args.archive, args.key), indent=2))
    elif args.command == "backup":
        dbs.configure(args.state)
        backup(args.state, args.archive, args.key)
    else:
        restore(args.state, args.archive, args.key)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        main()
    except (BadZipFile, OSError, ValueError, sqlite3.Error) as exc:
        sys.exit(str(exc))

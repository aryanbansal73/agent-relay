"""Exercise the real Seatbelt boundary against synthetic host resources."""

import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import unittest

SUPERVISOR = sys.argv.pop()
PYTHON = "/opt/homebrew/bin/python3.12"


class OfflineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.work = self.root / 'job "quoted"'
        self.work.mkdir(mode=0o700)

    def command(self, code, seconds=5):
        return [SUPERVISOR, self.work, str(seconds), PYTHON, "-IS", "-c", code]

    def test_host_files_environment_and_descriptors(self):
        host = self.root / "outside"
        host.write_text("host-only")
        code = """
import os, resource, sys
assert os.environ["HOME"] == os.getcwd() == os.environ["TMPDIR"]
assert "SYNTHETIC_SECRET" not in os.environ
assert resource.getrlimit(resource.RLIMIT_NOFILE) == (128,128)
assert resource.getrlimit(resource.RLIMIT_FSIZE) == (64<<20,64<<20)
assert resource.getrlimit(resource.RLIMIT_CORE) == (0,0)
assert resource.getrlimit(resource.RLIMIT_CPU) == (5,5)
try:
    os.read(int(sys.argv[1]), 1)
except OSError:
    pass
else:
    raise AssertionError("inherited fd")
open("output", "w").write(input())
os.symlink("../outside", "link")
for path in ("../outside", "link"):
    for mode in ("r", "w"):
        try:
            open(path, mode)
        except PermissionError:
            continue
        raise AssertionError((path, mode))
print(open("output").read())
"""
        with host.open() as fd:
            result = subprocess.run(
                self.command(code) + [str(fd.fileno())], pass_fds=(fd.fileno(),),
                env=dict(os.environ, SYNTHETIC_SECRET="marker"), input="ok\n",
                capture_output=True, text=True, timeout=10,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "ok\n")
        self.assertNotIn("marker", result.stderr)
        self.assertEqual(host.read_text(), "host-only")

    def test_no_connections_or_children(self):
        unix = str(self.root / "host.sock")
        with socket.socket() as tcp, socket.socket(socket.AF_UNIX) as local:
            tcp.bind(("127.0.0.1", 0))
            tcp.listen()
            local.bind(unix)
            local.listen()
            code = """
import os, socket, sys
def denied(action):
    try:
        action()
    except PermissionError:
        return
    raise AssertionError("operation unexpectedly permitted")
denied(lambda: socket.socket().connect(("127.0.0.1", int(sys.argv[1]))))
denied(lambda: socket.socket(socket.AF_UNIX).connect(sys.argv[2]))
denied(lambda: os.posix_spawn(sys.executable, [sys.executable, "-V"], {}))
denied(os.fork)
"""
            subprocess.run(self.command(code) + [str(tcp.getsockname()[1]), unix],
                           timeout=10, check=True)

    def test_reap_on_timeout_and_cancel(self):
        code = "import os,time; print(os.getpid(),flush=True); time.sleep(15)"
        for cancel in (False, True):
            with self.subTest(cancel=cancel), subprocess.Popen(
                self.command(code, 5 if cancel else 1), stdout=subprocess.PIPE,
            ) as job:
                pid = int(job.stdout.readline())
                if cancel:
                    job.send_signal(signal.SIGTERM)
                self.assertEqual(job.wait(timeout=8), 130 if cancel else 124)
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)

    def test_reject_unsafe_workspaces_and_invalid_limits(self):
        def rejected(seconds=5):
            result = subprocess.run(self.command("print('ran')", seconds),
                                    capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 125)
            self.assertFalse(result.stdout)

        rejected(0)
        rejected(3601)
        host = self.root / "host"
        host.touch()
        link = self.work / "link"
        link.symlink_to(host)
        rejected()
        link.unlink()
        os.link(host, link)
        rejected()


if __name__ == "__main__":
    unittest.main(verbosity=2)

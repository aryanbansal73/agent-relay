"""Owner routing profiles: per kind of task, which agents to prefer, which model, and effort bounds.

A profile only re-orders pairs that already passed every routing check and picks a model and
effort level inside the adapter. It can never add an adapter the task did not allow, so it widens
nothing. Profiles live in the hub database and change only through owner routes.
"""

import json
import re

from .effort import KINDS, TIERS

MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,63}$")
ADAPTER = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

# Shipped defaults: empty preferences keep the task's own allowlist order. Effort bounds follow the
# research notes: docs never need more than medium, reviews cap at high, everything else may
# ladder up to xhigh. max is only ever chosen by the owner.
DEFAULTS = {
    "docs": {"prefer": [], "models": {}, "min_effort": None, "max_effort": "medium"},
    "tests": {"prefer": [], "models": {}, "min_effort": None, "max_effort": "high"},
    "bugfix": {"prefer": [], "models": {}, "min_effort": None, "max_effort": "xhigh"},
    "review": {"prefer": [], "models": {}, "min_effort": "medium", "max_effort": "high"},
    "refactor": {"prefer": [], "models": {}, "min_effort": None, "max_effort": "xhigh"},
    "feature": {"prefer": [], "models": {}, "min_effort": None, "max_effort": "xhigh"},
    "investigate": {"prefer": [], "models": {}, "min_effort": "medium", "max_effort": "xhigh"},
    "ops": {"prefer": [], "models": {}, "min_effort": None, "max_effort": "high"},
}


def ensure(db):
    db.execute("CREATE TABLE IF NOT EXISTS routing_profiles (kind TEXT PRIMARY KEY, body TEXT NOT NULL)")


def validate(kind, body):
    """Return a normalized profile or raise ValueError with a reason the dashboard can show."""
    if kind not in KINDS:
        raise ValueError(f"Unknown kind {kind!r}: use one of {', '.join(KINDS)}")
    if not isinstance(body, dict):
        raise ValueError("A profile is a JSON object")
    unknown = set(body) - {"prefer", "models", "min_effort", "max_effort"}
    if unknown:
        raise ValueError(f"Unknown profile fields: {', '.join(sorted(unknown))}")
    prefer = body.get("prefer", [])
    if not isinstance(prefer, list) or len(prefer) > 8 or not all(isinstance(a, str) and ADAPTER.match(a) for a in prefer):
        raise ValueError("prefer must be a list of up to 8 adapter names")
    if len(set(prefer)) != len(prefer):
        raise ValueError("prefer lists an adapter twice")
    models = body.get("models", {})
    if not isinstance(models, dict) or len(models) > 8 or not all(
            isinstance(a, str) and ADAPTER.match(a) and isinstance(m, str) and MODEL.match(m) for a, m in models.items()):
        raise ValueError("models maps adapter names to model names (letters, digits, . _ : / -)")
    bounds = {}
    for key in ("min_effort", "max_effort"):
        value = body.get(key)
        if value not in (None, *TIERS):
            raise ValueError(f"{key} must be one of {', '.join(TIERS)} or null")
        bounds[key] = value
    if bounds["min_effort"] and bounds["max_effort"] and TIERS.index(bounds["min_effort"]) > TIERS.index(bounds["max_effort"]):
        raise ValueError("min_effort is above max_effort")
    return {"prefer": prefer, "models": models, **bounds}


def load(db):
    """Every kind's profile: stored ones over the defaults."""
    ensure(db)
    out = {kind: dict(body) for kind, body in DEFAULTS.items()}
    for row in db.execute("SELECT kind, body FROM routing_profiles"):
        if row[0] in out:
            out[row[0]] = json.loads(row[1])
    return out


def save(db, kind, body):
    profile = validate(kind, body)
    ensure(db)
    db.execute("INSERT INTO routing_profiles VALUES (?, ?) ON CONFLICT (kind) DO UPDATE SET body = excluded.body",
               (kind, json.dumps(profile, sort_keys=True)))
    return profile


def reset(db, kind=None):
    ensure(db)
    if kind is None:
        db.execute("DELETE FROM routing_profiles")
    else:
        db.execute("DELETE FROM routing_profiles WHERE kind = ?", (kind,))

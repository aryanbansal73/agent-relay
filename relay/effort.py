"""Pre-dispatch task classifier: what kind of work a task is and how much effort it needs.

Deterministic and explainable on purpose. Research on reasoning-effort routing found that asking a
model to pick its own effort level does no better than chance, and that the practical rule is a
ladder: start low and escalate only after an external check fails (see docs/effort-routing.md).
So the classifier only sets the *starting* rung from lexical and envelope cues; the hub climbs the
ladder on retries, after the worker's scoped tests or the agent itself report failure.

Nothing here grants access. The result ranks pairs that already passed every policy check and
chooses a model and effort level for the adapter to request.
"""

import re

TIERS = ("low", "medium", "high", "xhigh", "max")
KINDS = ("docs", "tests", "bugfix", "review", "refactor", "feature", "investigate", "ops")

# Kind detection: the first kind whose pattern matches most often wins; ties go to the order here.
_KIND_WORDS = {
    "review": r"review\w*|audit\w*|critique|second opinion|check (?:the|this) (?:patch|diff|pr)",
    "docs": r"docs?|documentation|readme|changelog|typos?|docstrings?|wording|spelling|comments?",
    "tests": r"tests?|coverage|flaky|fixtures?|unit tests?|regression tests?|test suite",
    "bugfix": r"fix\w*|bugs?|fail\w*|errors?|crash\w*|broken|regressions?|exceptions?|traceback|wrong",
    "refactor": r"refactor\w*|renam\w*|clean ?up|extract\w*|simplif\w*|reorgani[sz]\w*|dedupe|split up",
    "feature": r"add|adds|implement\w*|build|support|create|introduce|new (?:endpoint|command|option|flag|page)",
    "investigate": r"investigat\w*|why|diagnos\w*|reproduc\w*|root cause|profil\w*|benchmark\w*|explore|figure out",
    "ops": r"deploy\w*|release|upgrade|bump|dependenc\w*|ci|docker\w*|config\w*|migrat\w* (?:the )?(?:db|database|schema)",
}
_KIND_RE = {k: re.compile(rf"\b(?:{v})\b", re.I) for k, v in _KIND_WORDS.items()}

# Base difficulty per kind, 0-100. Docs and tests are usually narrow; investigation is open-ended.
_KIND_BASE = {"docs": 10, "tests": 24, "bugfix": 32, "review": 30, "refactor": 36,
              "feature": 36, "investigate": 44, "ops": 34}

# Scope and risk cues, as in the E3 estimator: named files and quoted literals suggest a narrow
# edit, codebase-wide phrases and hard domains suggest broad work.
_NARROW = [
    (re.compile(r"\b[\w./-]+\.(?:py|rs|ts|tsx|js|go|java|rb|md|json|toml|ya?ml|css|html|sh)\b"), -8, "names a file"),
    (re.compile(r"[\"'`][^\"'`]{1,60}[\"'`]"), -4, "quotes an exact literal"),
    (re.compile(r"\b(?:one|single|small|tiny|simple|quick|minor|just|only)\b", re.I), -8, "says the change is small"),
    (re.compile(r"\b(?:typo|rename|bump|wording)\b", re.I), -10, "mechanical edit"),
]
_BROAD = [
    (re.compile(r"\b(?:across|throughout|everywhere|entire|whole|all (?:the )?(?:files|modules|callers|services))\b", re.I), 14, "codebase-wide scope"),
    (re.compile(r"\b(?:architecture|redesign|rewrite|migrat\w*|port(?:ing)? to)\b", re.I), 16, "structural change"),
    (re.compile(r"\b(?:concurren\w*|race|deadlock|thread|async|distributed|consensus|cache invalidation)\b", re.I), 14, "concurrency"),
    (re.compile(r"\b(?:security|auth\w*|crypto\w*|permission|sandbox|vulnerab\w*|injection|tls|cve)\b", re.I), 12, "security sensitive"),
    (re.compile(r"\b(?:performance|optimi[sz]\w*|latency|memory leak|scal\w*)\b", re.I), 10, "performance work"),
    (re.compile(r"\b(?:intermittent|flaky|nondeterministic|heisenbug|sometimes)\b", re.I), 10, "intermittent failure"),
    (re.compile(r"\b(?:design|plan|trade-?offs?|evaluate|compare)\b", re.I), 6, "needs judgement"),
]

# Default starting tier per difficulty band and the ladder cap per kind.
# The classifier never picks max on its own: only the owner or a profile floor can.
_BANDS = ((25, "low"), (45, "medium"), (70, "high"), (101, "xhigh"))
_KIND_CAP = {"docs": "medium", "tests": "high", "review": "high"}


def tier_index(tier):
    return TIERS.index(tier)


def clamp(tier, low=None, high=None):
    i = tier_index(tier)
    if low:
        i = max(i, tier_index(low))
    if high:
        i = min(i, tier_index(high))
    return TIERS[i]


def detect_kind(objective):
    """(kind, matched words). Falls back to 'feature' when nothing matches."""
    scores = {k: len(rx.findall(objective)) for k, rx in _KIND_RE.items()}
    best = max(scores.values())
    if best == 0:
        return "feature", []
    # Review and docs words are strong signals: "review the fix" is a review, not a bugfix.
    for kind in ("review", "docs", *KINDS):
        if scores.get(kind) == best or (kind in ("review", "docs") and scores.get(kind)):
            return kind, sorted({m.lower() for m in _KIND_RE[kind].findall(objective)})
    return "feature", []


def classify(task, profile=None):
    """Classify a task envelope. `profile` is the owner's routing profile for the detected kind.

    Returns a JSON-safe dict that the plan records, so the approval covers it.
    """
    objective = task.get("objective", "")
    cues = []
    if task.get("kind"):
        kind, kind_source = task["kind"], "owner"
    else:
        kind, words = detect_kind(objective)
        kind_source = "classifier"
        cues.append(f"kind {kind}" + (f" from '{', '.join(words[:3])}'" if words else " by default"))

    score = _KIND_BASE[kind]
    for rx, weight, label in _NARROW + _BROAD:
        if rx.search(objective):
            score += weight
            cues.append(f"{label} ({weight:+d})")
    inputs = len(task.get("inputs", []))
    if inputs >= 5:
        score += 8
        cues.append(f"{inputs} input paths (+8)")
    elif 0 < inputs <= 2:
        score -= 4
        cues.append(f"{inputs} input path(s) (-4)")
    actions = set(task.get("allowed_actions", []))
    if not actions & {"edit_sandbox", "return_patch"}:
        score -= 6
        cues.append("read-only task (-6)")
    if task.get("classification") == "restricted":
        score += 4
        cues.append("restricted data (+4)")
    words = len(objective.split())
    if words > 60:
        score += 6
        cues.append("long brief (+6)")
    score = max(0, min(100, score))

    base = next(tier for limit, tier in _BANDS if score < limit)
    profile = profile or {}
    effort_source = "classifier"
    if task.get("effort") and task["effort"] != "auto":
        base, effort_source = task["effort"], "owner"
    else:
        base = clamp(base, profile.get("min_effort"), profile.get("max_effort") or _KIND_CAP.get(kind))
        if profile.get("min_effort") or profile.get("max_effort"):
            effort_source = "classifier+profile"

    cap = profile.get("max_effort") or _KIND_CAP.get(kind, "xhigh")
    if effort_source == "owner":
        cap = base
    ladder = [base]
    attempts = task.get("limits", {}).get("max_attempts", 1)
    if attempts > 1 and tier_index(cap) > tier_index(base):
        # Escalate two rungs on the first retry, then to the cap: one big step beats many small ones.
        ladder.append(TIERS[min(tier_index(base) + 2, tier_index(cap))])
        if attempts > 2 and ladder[-1] != cap:
            ladder.append(cap)

    hits = len(cues) - (1 if kind_source == "classifier" else 0)
    confidence = "high" if kind_source == "owner" or hits >= 3 else "medium" if hits >= 1 else "low"
    return {
        "kind": kind, "kind_source": kind_source, "difficulty": score, "effort": base,
        "effort_source": effort_source, "ladder": ladder, "confidence": confidence, "cues": cues,
    }


def effort_for_attempt(routing, attempt_index):
    """The ladder rung for the zero-based attempt index; the last rung repeats."""
    ladder = (routing or {}).get("ladder") or []
    if not ladder:
        return None
    return ladder[min(attempt_index, len(ladder) - 1)]

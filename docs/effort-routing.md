# Auto routing: task type, difficulty and effort

Every task the hub plans gets a **type** (docs, tests, bugfix, review, refactor, feature, investigate, ops), a **difficulty** score from 0 to 100 and an **effort ladder**, such as `low › high › xhigh`. The plan records all three, so the digest you approve covers them. Code: [`relay/effort.py`](../relay/effort.py), [`relay/profiles.py`](../relay/profiles.py), [`relay/routing_api.py`](../relay/routing_api.py).

## What the research says, and what we took from it

| Finding | Source | What Agent Relay does |
| --- | --- | --- |
| Asking a model to pick its own effort level from the task description did no better than random allocation. Higher effort sometimes lost tasks that lower effort solved, and cost up to 42 times more on tasks every level solved. | [What Effort Level Should I Choose? (arXiv 2610.34491)](https://arxiv.org/pdf/2610.34491) | No model self-routing. A deterministic classifier picks the **starting** rung only. |
| "Naive laddering" (start at the lowest effort, retry higher only after an external correctness check fails) matched or beat fixed top effort at lower median cost. | Same paper | The ladder climbs only when an agent reports it could not finish (`agent_error`). Rate-limit retries keep the same rung. |
| Estimating scope from cheap lexical cues (a named file or quoted literal means a narrow edit; "across the codebase" means broad work), then expanding only when verification fails, cut cost about 85% at equal success in simulation. | [Do AI Agents Know When a Task Is Simple? (arXiv 2607.13034)](https://arxiv.org/pdf/2607.13034) | The difficulty score uses the same kind of cues, plus the task envelope: inputs, allowed actions and data classification. |
| Real routers are compositional (a pre-generation classifier plus an escalation rule) and should add new models without retraining. Watch for routers that push cheap queries to expensive models. | [Dynamic Model Routing and Cascading survey (arXiv 2603.04445)](https://arxiv.org/html/2603.04445) | Classifier plus ladder, no trained weights. Profiles name models per adapter, so adding a model is a settings change. The classifier never chooses `max` on its own. |
| Effort is the main control for thinking depth and cost on current Claude models. Levels are `low`, `medium`, `high`, `xhigh` and `max`. Start lower for well-specified agentic work and step up for harder or longer tasks. | [Claude effort docs](https://platform.claude.com/docs/en/build-with-claude/effort) | The tiers are exactly those five. Claude Code receives `--effort` and `--model` ([CLI reference](https://code.claude.com/docs/en/cli-reference)). Codex receives `-c model_reasoning_effort="…"` and `-m`; `max` maps to `xhigh`. |

## How a task is classified

1. **Type.** Your `kind` field if you set one, otherwise the type whose keywords appear most often in the objective. Review and docs words win ties, so "review the fix" is a review.
2. **Difficulty.** Starts from the type (docs 10, tests 24, bugfix 32, review 30, refactor 36, feature 36, ops 34, investigate 44), then moves with cues: a named file −8, a quoted literal −4, "small" or "just" −8, a mechanical edit −10; codebase-wide scope +14, a redesign or migration +16, concurrency +14, security +12, performance +10, intermittent failures +10, judgement words +6; five or more input paths +8, one or two −4, read-only −6, restricted data +4, a brief over 60 words +6. The plan lists every cue that fired.
3. **Starting effort.** Under 25 is `low`, under 45 `medium`, under 70 `high`, otherwise `xhigh`, then clamped to the profile's min and max. Your `effort` field overrides all of this and pins every attempt.
4. **Ladder.** With `max_attempts` above 1, the first escalation jumps two rungs and a second goes to the profile's cap. Docs cap at `medium`, tests, reviews and ops at `high`, everything else at `xhigh`.
5. **Escalation.** When an attempt ends in an `agent_error` failure, the task has attempts left and a higher rung, and its allowed actions stay inside the sandbox (`read_inputs`, `edit_sandbox`, `run_scoped_tests`, `return_patch`, `review_patch`), the hub moves it to the next rung and queues it again. The approved plan, and so its digest, does not change, because you approved the whole ladder. Tasks that may write project memory (`propose_handoff`) are never escalated. Rate-limit retries follow the normal rules and keep the current rung. Each escalation is an `escalate` span in the task's trace.

The hub sends the rung for the current attempt as `effort` on the lease, and the profile's model as `model`. The worker drops any value that is not one of the five tiers or not a plain model name, so a lease can never inject a flag.

## Routing profiles

A profile per type has `prefer` (adapters, first wins), `models` (adapter to model) and `min_effort`/`max_effort`. Preferences only re-order pairs that already passed every routing check: an adapter the task did not allow is never added. Edit them on the dashboard's Routing page or through the API:

| Route | Purpose |
| --- | --- |
| `GET /v1/routing/profiles` | Types, tiers and every profile (stored over defaults) |
| `PUT /v1/routing/profiles/{kind}` | Save one profile |
| `DELETE /v1/routing/profiles/{kind}` | Back to the default |
| `POST /v1/routing/classify` | Classify a draft and show which pair would take it now. Submits nothing |
| `GET /v1/fleet` | Every worker's last heartbeat, liveness and active limits |

Changing a profile affects plans made afterwards. Tasks already waiting for approval keep the plan you are about to approve.

## Limits

- The keyword lists are English and tuned by hand on a few dozen objectives. Expect misclassifications on terse or unusual briefs; set `kind` or `effort` when it matters, and check the classifier on the Routing page.
- The ladder only helps when the agent itself reports failure. A wrong patch that passes its scoped tests is not retried, and failing scoped tests on a returned patch do not trigger an escalation yet; review still matters.
- No benchmark run backs the thresholds yet. The [benchmark](benchmark.md) task set is the place to measure them.

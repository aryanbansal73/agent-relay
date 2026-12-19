# 0006. Classify tasks deterministically and climb an effort ladder on retries

- Status: Accepted
- Date: 2026-12-19

## Context

The owner wants the hub to choose which agent and how much reasoning effort each task gets, in an automatic mode. Model-based routers exist, but published results show that a model picking its own effort level does no better than random, while starting low and escalating after a failed check matches top effort at lower cost (see [effort routing](../effort-routing.md)). Policy decisions on the hub must stay deterministic and explainable.

## Decision

Add a rule-based classifier (`relay/effort.py`) that records a type, a difficulty score, the cues it used and an effort ladder in the plan. Owner routing profiles per type re-order eligible pairs and pick a model. The lease carries the ladder rung for the current attempt. Workers pass it to Claude Code and Codex after validating it against a fixed list.

## Consequences

- Plans are reproducible and the approval covers the effort ladder.
- Thresholds are hand-tuned and English-only until the benchmark measures them.
- A learned router can replace the classifier later behind the same plan fields.

# 0002. Prototype the worker in Python until phase 3

- Status: Proposed
- Date: 2026-12-19

## Context

The architecture names Python for the hub, Rust for the worker and React for the dashboard. Phases 1 and 2 use mock adapters on one machine and need no sandbox, so the worker's job there is to claim leases, run a subprocess and post events. Maintaining three languages before the first demo slows a single developer down.

## Decision

Write the phase 1 and 2 worker in Python, sharing the schema models with the hub. Keep the worker behind the documented HTTP contract and schemas so it can be replaced. Build the Rust supervisor in phase 3, when sandboxing, credential isolation and process control start to matter.

## Consequences

- The first end-to-end demo comes sooner, and the schemas get exercised by two clients early.
- The Python worker is throwaway. Phase 3 must re-run the phase 1 and 2 exit tests against the Rust worker.
- The prototype must not be used with real credentials or real repositories.

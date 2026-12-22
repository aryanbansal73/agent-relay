# 0005. Operate as a private prototype

- Status: Accepted

## Context

One owner is testing on one machine. Additional machines and dedicated provider accounts are unavailable for live acceptance testing.

## Decision

Keep the repository private without a redistribution license. Target the Linux Rust supervisor for real jobs. Keep the local Python mocks for development. Use the CLI adapters behind worker isolation and dedicated test profiles. Defer subscription automation and SDK alternatives pending provider review. Use dashboard notifications first. Keep unsupported steering disabled. Handoffs without explicit expiry require owner deletion, including separate handling of backup retention.

## Consequences

Use synthetic data until the [pending deployment checks](../open-questions.md) pass. Recovery rotates trust, revokes standing permissions and leaves dispatch paused. No automated installer or public package registry is enabled.

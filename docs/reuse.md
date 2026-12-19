# Upstream reuse assessment

This repository contains original planning material and synthetic examples. No upstream code has been imported. These projects are candidates for evaluation, with licenses observed during planning.

| Candidate | Observed license | Proposed evaluation |
| --- | --- | --- |
| [Paperclip](https://github.com/paperclipai/paperclip) | MIT | Compare its task model, approvals and [experimental environments](https://docs.paperclip.ing/experimental/environments/) against worker-local enforcement requirements. |
| [Agent LCM](https://github.com/Team-Volt/agent-lcm) | MIT | Test scoped retrieval and selective ingestion with synthetic sessions before enabling capture. |
| [sampleXbro/agentsmesh](https://github.com/sampleXbro/agentsmesh) | MIT | Evaluate portable instructions and skills. Keep credentials and security policy outside configuration sync. |
| [HAPI](https://github.com/tiann/hapi) | AGPL-3.0 | Study remote sessions. Review network source obligations before adapting or integrating code. |
| [AgentsMesh/AgentsMesh](https://github.com/AgentsMesh/AgentsMesh/blob/main/README.md) | BSL-1.1 | Architecture reference only. Review production restrictions and change terms before any reuse. |
| [A2A protocol](https://github.com/a2aproject/A2A) | Apache-2.0 | Compare its agent cards, task lifecycle and streaming against the proposed worker protocol. Consider exposing an A2A-compatible facade on the hub later rather than replacing the lease model. See [ADR 0003](adr/0003-own-worker-protocol-evaluate-a2a.md). |
| [Claude Agent SDK](https://code.claude.com/docs/en/agent-sdk/overview) | Check at pin time | Evaluate as the Claude Code adapter's invocation layer instead of parsing CLI output. Review usage terms for automated and multi-machine use. |
| [Codex CLI](https://github.com/openai/codex) | Check at pin time | Use `codex exec --json` and `--output-schema` for the Codex adapter. Track flag changes between versions. |

Before importing code, pin a revision, inspect its license and dependency tree, record provenance, preserve required notices and document the integration decision. Review provider terms separately for automation, data handling and account use. Do not switch accounts to bypass provider restrictions. No downstream distribution license has been selected.

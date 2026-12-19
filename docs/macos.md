# Use existing CLI subscriptions on macOS

Run one text task under your own login from a trusted checkout. Agent Relay starts the installed CLI in an empty temporary directory with tools disabled. It passes the approved text on standard input. The hub records the task, usage and report. The CLI itself still runs as you and contacts its provider. This is not a filesystem sandbox. Never use it for secrets, untrusted code execution or local-only data.

## Start here

Use the virtual environment in the [setup instructions](../README.md#run-the-local-demo). Start the hub with `python -m relay serve`. In another terminal, activate the same environment and run:

```sh
python -m relay.macos codex --check
python -m relay.macos claude --check
python -m relay.macos codex
```

Type a task and approve the displayed prompt. The check verifies the native login and CLI version. It cannot tell whether the provider will accept a new request. If necessary, sign in through `codex login` or `claude auth login --claudeai`. Neither keys nor provider tokens are copied into Relay. This profile targets Codex CLI 0.179.0-alpha.5.1 and Claude Code 2.1.251. Validate behavior and update the version pins before enabling another build.

## Review another agent's report

```sh
python -m relay.macos claude --from-task TASK_ID --include-objective
```

The reviewer receives your new question and the selected report. The optional flag adds the previous objective, which can itself contain earlier handoffs. Inspect the preview before confirming. Only standard reports from the macos-reports project in review state are eligible. The combined prompt is limited to 2,000 characters. Run `python -m relay dashboard` to get the local sign-in link. Inspect the task artifacts and trace there.

Scripts can pipe an exact prompt with `--send`. This authorizes one invocation including any requested handoff without another confirmation. The command checks the plan and claimed payload against the local request. A paused hub, missing subscription, wrong assignment, or active cooldown stops dispatch. Names beginning with mac-cli- are reserved for local use. No remote polling, retries, account substitution or API key fallback are provided. The worker reports unsupported steering and checks stop requests while running.

## Limits

A subscription invocation consumes provider quota. It is not a USD spending cap. Check provider-side settings for extra usage or credits before sending. Ordinary tasks retain their existing budget checks. The CLI environment excludes API key variables and ignores user CLI customization, but provider-managed settings still apply. Only use this for personal, operator-directed work. See [Claude authentication rules](https://code.claude.com/docs/en/legal-and-compliance) and [Codex authentication](https://developers.openai.com/codex/auth/).

## Reproduce the synthetic bug

Ask Codex for a corrected Python loop header on its own line for a CSV parser that skips the final comma using `for i in range(len(line) - 1):`. On Apple Silicon with Homebrew Python 3.12, build and test the [offline supervisor](../supervisor/README.md).

```sh
cargo build --release --locked --manifest-path supervisor/Cargo.toml
cargo test --locked --manifest-path supervisor/Cargo.toml
python -m relay.macos verify-parser --from-task TASK_ID
```

The verifier recognizes a single supported loop correction. It tests a known edit to the pinned fixture in disposable directories and prints the diff. It never executes model-generated source or edits the original. General repository jobs still use the Linux Rust worker.

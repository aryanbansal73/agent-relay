# Interactive sessions in the sandbox

A job is one prompt with one answer. Relay Code also runs sessions: an agent CLI that stays open, takes messages over
its standard input, and can be resumed days later. When such a session was asked for by another machine, it runs in the
same sandbox as a job, through one command:

```
relay-worker session --spec FILE -- PROGRAM [ARGS]
relay-worker session --check        # exit 0 when this machine can do it, else the reason
```

The caller starts this in place of the CLI. Standard input, output and error are the program's own, the exit code is the
program's, and SIGINT is passed on. Exit code 125 with a line that starts `relay-sandbox:` means that the sandbox could
not start and the program never ran. There is no way to run it without the sandbox from here.

## The file

JSON, version 1. An unknown field is an error, so a misspelled limit is never ignored.

| Field | Meaning |
|---|---|
| `cwd`, `home`, `tmp`, `scratch` | Working folder; the private `$HOME`; the temporary folder; an empty folder used for the mounts of a job that a session does not have. |
| `read`, `write` | Paths the program can read, or read and write. Paths in `read` that do not exist are skipped. |
| `protect` | Paths inside `write` that stay read-only, such as `.git/config` and `.git/hooks`. They must exist. The folders above them cannot be renamed. |
| `env`, `pass_env` | Variables to set, and names to let through from the caller (`CLAUDE_*` matches a prefix). Nothing else is passed. |
| `allow` | Addresses reached without asking, as `host:port`. |
| `ask` | Unix socket asked about every other address. Without it they are refused. |
| `broker` | `host`, `upstream`, `header` (`authorization` or `x-api-key`), `placeholder`, `secret_env`. The program gets only the placeholder; the proxy puts the real sign-in on requests to `upstream`. The variable in `secret_env` is never passed on, even if `pass_env` names it. |
| `max_procs`, `host_uid`, `host_gid` | Process limit; the ids to use when the caller is root. |

For each address that is not on the list the proxy sends one line, `{"host":"example.com","port":443}`, and lets that one
connection through only when the answer is `{"allow":true}`. A closed socket, another answer, or ten minutes of silence
is a no. The caller keeps "always for this project"; the proxy remembers nothing.

## Differences from a job

- Paths are the same inside and outside, because the caller names files by their real path and reads the transcript.
- There is no limit on time, CPU or file size. The process limit is the caller's choice.
- `/tmp` (on macOS `$TMPDIR`) is a folder on disk that the caller keeps, not memory.
- The program ends with this process, and this process ends when its caller dies, also when it is killed. After SIGTERM
  the program has five seconds.

On macOS the weaker points in [worker-protocol.md](worker-protocol.md) apply to sessions too.

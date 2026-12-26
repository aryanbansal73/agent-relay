use std::process::ExitCode;

fn usage() -> ExitCode {
    eprintln!(
        "usage: relay-worker <command>\n\
         \n\
         commands:\n\
           probe      --config FILE   check the sandbox and adapters, print the heartbeat\n\
           heartbeat  --config FILE   send one heartbeat to the hub\n\
           run-once   --config FILE   heartbeat, claim at most one lease and run it\n\
           serve      --config FILE   heartbeat and run leases until interrupted\n\
           enroll     --config FILE --code CODE --hub-fingerprint sha256:HEX [--wait-seconds N] [--force]\n\
           enroll     --config FILE --resume [--wait-seconds N]\n\
                                      pair with a hub over TLS (https:// hub_url)\n\
           login      --config FILE --adapter claude-code|codex [--device]\n\
                                      sign this machine in to your plan with the provider's own CLI\n\
           login      --config FILE --status   show this machine's sign-ins\n\
           session    --spec FILE -- PROGRAM [ARGS]\n\
                                      run one interactive agent CLI in the sandbox (Relay Code starts it)\n\
           session    --check         say whether this machine can do that\n\
           sandbox-exec --spec FILE   run a SandboxSpec (JSON) and stream its output (debugging and tests)\n\
           local-agent                in-sandbox agent loop for the local model adapter"
    );
    ExitCode::from(2)
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().collect();
    let Some(command) = args.get(1).map(String::as_str) else {
        return usage();
    };
    let rest = &args[2..];
    let code = match command {
        // Hidden: PID 1 inside the sandbox. Never invoked by people.
        "__sandbox-init" => relay_worker::sandbox::init_main(rest),
        "session" => relay_worker::session::main(rest),
        "sandbox-exec" => relay_worker::sandbox::exec_main(rest),
        "local-agent" => relay_worker::local_agent::main(rest),
        "login" => relay_worker::login::main(rest),
        "enroll" => relay_worker::enroll::main(rest),
        "probe" | "heartbeat" | "run-once" | "serve" => relay_worker::supervisor::main(command, rest),
        _ => return usage(),
    };
    ExitCode::from(code)
}

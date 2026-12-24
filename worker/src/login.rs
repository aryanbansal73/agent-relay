//! `relay-worker login`: sign this machine in to a Claude or ChatGPT plan with the provider's own CLI.
//!
//! ```text
//! relay-worker login --config worker.json --adapter claude-code|codex [--device]
//! relay-worker login --config worker.json --status
//! ```
//!
//! The provider's unmodified CLI does the OAuth sign-in. This command only starts it apart from the
//! owner's own login and puts the result in the adapter's credential file, mode 0600, on this
//! machine. It never contacts a provider, and never prints or sends a token. Every machine signs in
//! for itself: a renewed ChatGPT sign-in stops every other copy of it from working.

use crate::adapters::{claude, codex};
use crate::config::{AdapterConfig, AdapterKind, Config};
use std::io::BufRead;
use std::os::unix::fs::{DirBuilderExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::process::Command;

/// `claude setup-token` makes a token that lasts one year.
const CLAUDE_DAYS: i64 = 365;
const WARN_DAYS: i64 = 30;
/// Keys that would make a CLI use, or offer, an API account instead of the plan.
const KEYS: &[&str] = &["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN"];

#[derive(Default)]
struct Args {
    config: Option<PathBuf>,
    adapter: Option<String>,
    device: bool,
    status: bool,
}

fn parse_args(args: &[String]) -> Result<Args, String> {
    let mut out = Args::default();
    let mut rest = args.iter();
    while let Some(flag) = rest.next() {
        let mut value = || rest.next().cloned().ok_or_else(|| format!("{flag} needs a value"));
        match flag.as_str() {
            "--config" => out.config = Some(value()?.into()),
            "--adapter" => out.adapter = Some(value()?),
            "--device" => out.device = true,
            "--status" => out.status = true,
            // Do not echo it: a token pasted here by mistake would end up in a log.
            _ => return Err("unknown argument (a token is never given as an argument)".into()),
        }
    }
    if out.status == out.adapter.is_some() {
        return Err("give either --adapter NAME or --status".into());
    }
    Ok(out)
}

fn save(path: &Path, text: &str) -> Result<(), String> {
    crate::identity::write_atomic(path, text.as_bytes(), 0o600).map_err(|e| format!("cannot write {}: {e}", path.display()))
}

fn private_dir(path: &Path) -> Result<(), String> {
    if path.is_dir() {
        return Ok(());
    }
    std::fs::DirBuilder::new().recursive(true).mode(0o700).create(path)
        .map_err(|e| format!("cannot create {}: {}", path.display(), e.kind()))
}

/// One line from standard input, not shown while it is typed or pasted into a terminal.
fn read_hidden() -> Result<String, String> {
    let mut old: libc::termios = unsafe { std::mem::zeroed() };
    let terminal = unsafe { libc::tcgetattr(0, &mut old) } == 0;
    if terminal {
        let mut quiet = old;
        quiet.c_lflag &= !libc::ECHO;
        unsafe { libc::tcsetattr(0, libc::TCSAFLUSH, &quiet) };
    }
    let mut line = String::new();
    let read = std::io::stdin().lock().read_line(&mut line);
    if terminal {
        unsafe { libc::tcsetattr(0, libc::TCSAFLUSH, &old) };
        eprintln!();
    }
    read.map_err(|e| format!("cannot read the token: {}", e.kind()))?;
    Ok(line.trim().to_string())
}

fn check_claude_token(token: &str) -> Result<(), String> {
    if token.starts_with("sk-ant-api") {
        return Err("that is an API key, which is billed per use. Paste the token `claude setup-token` printed".into());
    }
    if !token.starts_with("sk-ant-oat") || token.len() < 40 || !token.bytes().all(|b| b.is_ascii_graphic()) {
        return Err("that is not a `claude setup-token` token. It starts with sk-ant-oat and is one line".into());
    }
    Ok(())
}

fn run(command: &mut Command, what: &str) -> Result<(), String> {
    for key in KEYS {
        command.env_remove(key);
    }
    match command.status() {
        Ok(status) if status.success() => Ok(()),
        Ok(_) => Err(format!("{what} did not finish. The old sign-in, if there was one, is unchanged")),
        Err(e) => Err(format!("cannot start {what}: {}", e.kind())),
    }
}

fn login(adapter: &AdapterConfig, device: bool) -> Result<PathBuf, String> {
    let wanted = if adapter.kind == AdapterKind::Codex { codex::LOGIN_ENV } else { claude::OAUTH_ENV };
    let credential = adapter.credential.as_ref().filter(|_| adapter.is_subscription())
        .ok_or_else(|| format!("in the config, set this adapter's credential to {{\"env\": \"{wanted}\", \"file\": \"/absolute/path\"}} first"))?;
    let binary = adapter.binary.as_ref().ok_or("this adapter has no binary in the config")?;
    let dir = credential.file.parent().ok_or("the credential file has no folder")?;
    private_dir(dir)?;
    if adapter.kind == AdapterKind::ClaudeCode {
        run(Command::new(binary).arg("setup-token"), "claude setup-token")?;
        eprint!("Paste the token it printed (it stays hidden), then press Enter: ");
        let token = read_hidden()?;
        check_claude_token(&token)?;
        save(&credential.file, &format!("{token}\n"))?;
    } else {
        // A folder of its own, so a sign-in that is cancelled cannot damage the one in use.
        let home = dir.join(format!(".relay-login-{}", std::process::id()));
        private_dir(&home)?;
        let mut command = Command::new(binary);
        command.env("CODEX_HOME", &home).args(["-c", "cli_auth_credentials_store=\"file\"", "login"]);
        if device {
            command.arg("--device-auth");
        }
        let result = run(&mut command, "codex login").and_then(|()| {
            let text = std::fs::read_to_string(home.join("auth.json")).map_err(|_| "codex login saved no sign-in".to_string())?;
            codex::login(&text).ok_or("codex login did not sign in with a ChatGPT plan")?;
            save(&credential.file, &text)
        });
        let _ = std::fs::remove_dir_all(&home);
        result?;
    }
    Ok(credential.file.clone())
}

/// What the owner needs to know about one sign-in. Never any of its contents.
fn state(adapter: &AdapterConfig, now: i64) -> (bool, String) {
    let Some(credential) = adapter.credential.as_ref().filter(|_| adapter.is_subscription()) else {
        return (true, "API key or no sign-in".into());
    };
    if let Err(e) = adapter.read_credential() {
        return (false, format!("not signed in ({e})"));
    }
    let mode = std::fs::metadata(&credential.file).map(|m| m.permissions().mode() & 0o077).unwrap_or(0);
    if mode != 0 {
        return (false, format!("signed in, but other users can read it: chmod 600 {}", credential.file.display()));
    }
    let days = adapter.credential_mtime().map(|t| (now - t).max(0) / 86400).unwrap_or(0);
    if adapter.kind == AdapterKind::Codex {
        return (true, format!("signed in, renewed {days} days ago"));
    }
    match CLAUDE_DAYS - days {
        left if left <= 0 => (false, "the token is over a year old: sign in again".into()),
        left if left <= WARN_DAYS => (true, format!("signed in, but the token ends in about {left} days: sign in again soon")),
        left => (true, format!("signed in, about {left} days left")),
    }
}

pub fn main(args: &[String]) -> u8 {
    let result = parse_args(args).and_then(|a| {
        let path = a.config.as_ref().ok_or("--config FILE is required")?;
        let config = Config::load(path).map_err(|e| e.to_string())?;
        if a.status {
            let mut good = true;
            for adapter in &config.adapters {
                let (ok, text) = state(adapter, crate::util::now_unix());
                good &= ok;
                println!("{}  {} ({}): {text}", if ok { "ok  " } else { "FAIL" }, adapter.adapter, adapter.account_alias);
            }
            return Ok(good);
        }
        let name = a.adapter.unwrap_or_default();
        let adapter = config.adapters.iter().find(|x| x.adapter == name)
            .ok_or_else(|| format!("no adapter named {name} in the config"))?;
        let file = login(adapter, a.device)?;
        println!("Signed in. {} uses {} on this machine only.", adapter.adapter, file.display());
        Ok(true)
    });
    match result {
        Ok(true) => 0,
        Ok(false) => 1,
        Err(e) => {
            eprintln!("relay-worker login: {e}");
            2
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn args(list: &[&str]) -> Result<Args, String> {
        parse_args(&list.iter().map(|s| s.to_string()).collect::<Vec<_>>())
    }

    #[test]
    fn a_token_given_as_an_argument_is_refused_and_not_repeated() {
        let e = args(&["--config", "x", "sk-ant-oat01-secret"]).err().unwrap();
        assert!(!e.contains("secret"));
        assert!(args(&["--config", "x"]).is_err());
        assert!(args(&["--status", "--adapter", "codex"]).is_err());
    }

    #[test]
    fn only_a_subscription_token_is_accepted() {
        let good = format!("sk-ant-oat01-{}", "a".repeat(60));
        assert!(check_claude_token(&good).is_ok());
        assert!(check_claude_token(&format!("sk-ant-api03-{}", "a".repeat(60))).unwrap_err().contains("API key"));
        for bad in ["", "sk-ant-oat01-short", &format!("{good} {good}")] {
            assert!(check_claude_token(bad).is_err());
        }
    }

    #[test]
    fn saving_replaces_the_file_and_keeps_it_private() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("t");
        std::fs::write(&path, "old").unwrap();
        save(&path, "new").unwrap();
        assert_eq!(std::fs::read_to_string(&path).unwrap(), "new");
        assert_eq!(std::fs::metadata(&path).unwrap().permissions().mode() & 0o777, 0o600);
        assert_eq!(std::fs::read_dir(dir.path()).unwrap().count(), 1);
    }
}

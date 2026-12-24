//! Worker configuration (`relay-worker --config worker.json`).
//!
//! Parsing is strict: unknown fields are rejected, every adapter name appears
//! once, local model endpoints must be loopback and per-kind fields are
//! checked. Credential files are only read at job time (see
//! [`AdapterConfig::read_credential`]) and their contents are never logged.

use crate::sandbox::Destination;
use serde::Deserialize;
use std::collections::{BTreeMap, BTreeSet};
use std::net::IpAddr;
use std::path::{Path, PathBuf};

pub const MOCK_VERSION: &str = "0.0.0-synthetic";

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Config {
    pub worker_id: String,
    /// `http://127.0.0.1:<port>` (or localhost) with `token_file`: the hub on
    /// this machine (phase 3). `https://<host>:<port>`: the hub's worker
    /// listener over mutual TLS, identity in `state_dir/identity/` (phase 4).
    pub hub_url: String,
    /// The worker bearer token. Required with an `http://` hub URL and not
    /// allowed with `https://`.
    #[serde(default)]
    pub token_file: Option<PathBuf>,
    pub state_dir: PathBuf,
    #[serde(default = "one")]
    pub slots: u32,
    #[serde(default)]
    pub tools: Vec<String>,
    #[serde(default)]
    pub projects: BTreeMap<String, ProjectConfig>,
    #[serde(default)]
    pub sandbox: SandboxConfig,
    pub adapters: Vec<AdapterConfig>,
    /// Keep `state_dir/jobs/<attempt_id>` after the job (debugging).
    #[serde(default)]
    pub keep_jobs: bool,
}

fn one() -> u32 {
    1
}

#[derive(Debug, Clone, Deserialize, Default)]
#[serde(deny_unknown_fields)]
pub struct ProjectConfig {
    /// Host git checkout that jobs clone from. None = jobs get an empty /work.
    #[serde(default)]
    pub checkout: Option<PathBuf>,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SandboxConfig {
    /// Host uid the sandbox user maps to. Null = own euid, or 65534 when root.
    #[serde(default)]
    pub host_uid: Option<u32>,
    #[serde(default = "default_ro_paths")]
    pub ro_paths: Vec<PathBuf>,
    #[serde(default = "default_max_procs")]
    pub max_procs: Option<u64>,
    #[serde(default = "default_file_size_mb")]
    pub file_size_mb: Option<u64>,
    #[serde(default)]
    pub memory_mb: Option<u64>,
}

fn default_ro_paths() -> Vec<PathBuf> {
    ["/usr", "/lib", "/lib64", "/bin", "/sbin", "/etc/ssl", "/etc/ca-certificates", "/etc/alternatives"]
        .iter()
        .map(PathBuf::from)
        .collect()
}
fn default_max_procs() -> Option<u64> {
    Some(512)
}
fn default_file_size_mb() -> Option<u64> {
    Some(512)
}

impl Default for SandboxConfig {
    fn default() -> Self {
        Self {
            host_uid: None,
            ro_paths: default_ro_paths(),
            max_procs: default_max_procs(),
            file_size_mb: default_file_size_mb(),
            memory_mb: None,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "kebab-case")]
pub enum AdapterKind {
    ClaudeCode,
    Codex,
    Local,
    Mock,
}

impl AdapterKind {
    pub fn as_str(self) -> &'static str {
        match self {
            AdapterKind::ClaudeCode => "claude-code",
            AdapterKind::Codex => "codex",
            AdapterKind::Local => "local",
            AdapterKind::Mock => "mock",
        }
    }
}

#[derive(Debug, Clone, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Credential {
    /// Environment variable the agent receives the secret in.
    pub env: String,
    /// Host file holding the secret. Read at job time only.
    pub file: PathBuf,
    /// Keep the secret out of the sandbox: the agent gets a per-job placeholder and the egress
    /// proxy adds the real sign-in on the way to the provider (claude-code subscription only).
    #[serde(default)]
    pub broker: bool,
}

#[derive(Debug, Clone, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct RateLimitSim {
    pub resets_in_seconds: u64,
}

#[derive(Debug, Clone, Deserialize, PartialEq, Eq, Default)]
#[serde(deny_unknown_fields)]
pub struct Simulate {
    #[serde(default)]
    pub rate_limited: Option<RateLimitSim>,
    #[serde(default)]
    pub sleep_seconds: Option<u64>,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AdapterConfig {
    pub adapter: String,
    pub kind: AdapterKind,
    pub account_alias: String,
    #[serde(default)]
    pub binary: Option<PathBuf>,
    #[serde(default)]
    pub tested_versions: Option<Vec<String>>,
    #[serde(default)]
    pub ro_paths: Vec<PathBuf>,
    #[serde(default)]
    pub egress: Vec<String>,
    #[serde(default)]
    pub credential: Option<Credential>,
    #[serde(default)]
    pub model: Option<String>,
    #[serde(default)]
    pub endpoint: Option<String>,
    #[serde(default)]
    pub simulate: Option<Simulate>,
    /// Mock only: host path of the agent-relay checkout mounted read-only at
    /// /opt/relay. Defaults to the checkout this binary was built from.
    #[serde(default)]
    pub relay_root: Option<PathBuf>,
}

/// Environment names the supervisor sets itself; a credential may not use them.
const RESERVED_ENV: &[&str] = &[
    "PATH", "HOME", "LANG", "TMPDIR", "RELAY_JOB", "RELAY_LEASE_TOKEN", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
    "ALL_PROXY", "LD_PRELOAD", "LD_LIBRARY_PATH", "CODEX_HOME", "PYTHONPATH",
];

impl AdapterConfig {
    pub fn destinations(&self) -> Vec<Destination> {
        match self.kind {
            AdapterKind::Local => self.endpoint.iter().filter_map(|e| Destination::parse(e).ok()).collect(),
            _ => self.egress.iter().filter_map(|e| Destination::parse(e).ok()).collect(),
        }
    }

    /// Heartbeat egress: `none` for local and mock adapters, otherwise `provider_only`.
    pub fn egress_label(&self) -> &'static str {
        match self.kind {
            AdapterKind::Local | AdapterKind::Mock => "none",
            _ if self.egress.is_empty() => "none",
            _ => "provider_only",
        }
    }

    pub fn relay_root(&self) -> PathBuf {
        self.relay_root.clone().unwrap_or_else(|| {
            Path::new(env!("CARGO_MANIFEST_DIR")).parent().map(Path::to_path_buf).unwrap_or_default()
        })
    }

    /// Whether this adapter runs on a signed-in plan rather than an API key.
    pub fn is_subscription(&self) -> bool {
        use crate::adapters::{claude, codex};
        self.credential.as_ref().is_some_and(|c| match self.kind {
            AdapterKind::ClaudeCode => c.env == claude::OAUTH_ENV,
            AdapterKind::Codex => c.env == codex::LOGIN_ENV,
            _ => false,
        })
    }

    /// Read the credential file. Returns (env name, secret). The error never
    /// includes file contents.
    pub fn read_credential(&self) -> Result<Option<(String, String)>, String> {
        let Some(cred) = &self.credential else { return Ok(None) };
        let raw = std::fs::read_to_string(&cred.file)
            .map_err(|e| format!("credential file for {} is unreadable: {}", self.adapter, e.kind()))?;
        if cred.env == crate::adapters::codex::LOGIN_ENV {
            let login = crate::adapters::codex::login(&raw)
                .ok_or_else(|| format!("credential file for {} is not a ChatGPT sign-in (auth.json)", self.adapter))?;
            return Ok(Some((cred.env.clone(), login)));
        }
        let secret = raw.trim().to_string();
        if secret.len() < 8 {
            return Err(format!("credential file for {} is empty or too short", self.adapter));
        }
        if secret.contains('\n') || secret.contains('\0') {
            return Err(format!("credential file for {} must hold one line", self.adapter));
        }
        Ok(Some((cred.env.clone(), secret)))
    }

    /// Modification time of the credential file, used to clear `auth_failed`
    /// once the owner replaces the secret.
    pub fn credential_mtime(&self) -> Option<i64> {
        let cred = self.credential.as_ref()?;
        let meta = std::fs::metadata(&cred.file).ok()?;
        let modified = meta.modified().ok()?;
        modified.duration_since(std::time::UNIX_EPOCH).ok().map(|d| d.as_secs() as i64)
    }
}

impl Config {
    pub fn load(path: &Path) -> Result<Self, String> {
        let text = std::fs::read_to_string(path).map_err(|e| format!("cannot read config {}: {e}", path.display()))?;
        Self::parse(&text)
    }

    pub fn parse(text: &str) -> Result<Self, String> {
        let config: Config = serde_json::from_str(text).map_err(|e| format!("invalid config: {e}"))?;
        config.validate()?;
        Ok(config)
    }

    pub fn adapter(&self, name: &str) -> Option<&AdapterConfig> {
        self.adapters.iter().find(|a| a.adapter == name)
    }

    /// True for an `https://` hub URL (mutual TLS with a device certificate).
    pub fn is_tls(&self) -> bool {
        self.hub_url.starts_with("https://")
    }

    /// Where the device identity lives in TLS mode.
    pub fn identity_paths(&self) -> crate::identity::IdentityPaths {
        crate::identity::IdentityPaths::new(&self.state_dir)
    }

    /// The hub as host:port (in HTTP mode, the egress destination for memory access).
    pub fn hub_destination(&self) -> Result<Destination, String> {
        let rest = self
            .hub_url
            .strip_prefix("http://")
            .or_else(|| self.hub_url.strip_prefix("https://"))
            .ok_or("hub_url must start with http:// or https://")?;
        let authority = rest.split('/').next().unwrap_or("");
        Destination::parse(authority)
    }

    pub fn read_token(&self) -> Result<String, String> {
        let file = self.token_file.as_ref().ok_or("token_file is not configured (an https:// hub uses the device certificate)")?;
        let raw = std::fs::read_to_string(file)
            .map_err(|e| format!("worker token file is unreadable: {}", e.kind()))?;
        let token = raw.trim().to_string();
        if token.is_empty() {
            return Err("worker token file is empty".into());
        }
        Ok(token)
    }

    pub fn validate(&self) -> Result<(), String> {
        if !crate::util::is_slug(&self.worker_id) {
            return Err("worker_id must be a slug".into());
        }
        if self.worker_id == "local-mock" {
            return Err("worker_id local-mock is reserved for the built-in Python mock worker".into());
        }
        if self.is_tls() {
            // Phase 4: the hub's worker listener on any host, mutual TLS.
            validate_https_hub_url(&self.hub_url)?;
            if self.token_file.is_some() {
                return Err("token_file is not used with an https:// hub_url (the worker authenticates with its device certificate)".into());
            }
        } else {
            // Phase 3: the hub is on the same machine, bearer token over loopback HTTP.
            let hub = self.hub_destination()?;
            if !is_loopback_host(&hub.host) {
                return Err("an http:// hub_url must point at a loopback address; use https:// for a remote hub".into());
            }
            if !matches!(hub.host.as_str(), "127.0.0.1" | "localhost") {
                return Err("hub_url host must be 127.0.0.1 or localhost (the hub only trusts those Host headers)".into());
            }
            let rest = &self.hub_url["http://".len()..];
            if rest.contains('@') || rest.trim_end_matches('/').contains('/') {
                return Err("hub_url must be http://host:port with no path or user info".into());
            }
            match &self.token_file {
                None => return Err("token_file is required with an http:// hub_url".into()),
                Some(p) if !p.is_absolute() => return Err("token_file must be an absolute path".into()),
                Some(_) => {}
            }
        }
        if !self.state_dir.is_absolute() {
            return Err("state_dir must be an absolute path".into());
        }
        if self.slots == 0 || self.slots > 64 {
            return Err("slots must be between 1 and 64".into());
        }
        for tool in &self.tools {
            if !crate::util::is_slug(tool) {
                return Err(format!("tool {tool:?} must be a slug"));
            }
        }
        if self.tools.iter().collect::<BTreeSet<_>>().len() != self.tools.len() {
            return Err("tools must be unique".into());
        }
        for (name, project) in &self.projects {
            if !crate::util::is_slug(name) {
                return Err(format!("project {name:?} must be a slug"));
            }
            if let Some(checkout) = &project.checkout {
                if !checkout.is_absolute() {
                    return Err(format!("project {name}: checkout must be an absolute path"));
                }
            }
        }
        if self.sandbox.host_uid == Some(0) {
            return Err("sandbox.host_uid 0 would map the agent to root".into());
        }
        for p in &self.sandbox.ro_paths {
            check_ro_path(p)?;
        }
        if self.adapters.is_empty() {
            return Err("at least one adapter is required".into());
        }
        let mut names = BTreeSet::new();
        for adapter in &self.adapters {
            if !names.insert(adapter.adapter.as_str()) {
                return Err(format!("adapter {} is configured more than once", adapter.adapter));
            }
            validate_adapter(adapter)?;
            // Two jobs renewing one sign-in at once would invalidate each other's tokens.
            if self.slots > 1 && adapter.kind == AdapterKind::Codex && adapter.is_subscription() {
                return Err(format!("adapter {}: a ChatGPT sign-in runs one job at a time, so slots must be 1", adapter.adapter));
            }
        }
        Ok(())
    }
}

fn check_ro_path(p: &Path) -> Result<(), String> {
    if !p.is_absolute() || p.components().any(|c| matches!(c, std::path::Component::ParentDir)) {
        return Err(format!("read-only path {} must be absolute with no ..", p.display()));
    }
    let s = p.to_string_lossy();
    let t = s.trim_end_matches('/');
    let forbidden = ["", "/work", "/job", "/home", "/home/agent", "/tmp", "/proc", "/dev", "/.relay", "/root", "/opt/relay"];
    if forbidden.contains(&t) {
        return Err(format!("read-only path {s} is not allowed"));
    }
    Ok(())
}

/// `https://host:port` with no user info, path, query or fragment. `host` is
/// a DNS name or an IP literal (IPv6 in brackets); the port is required.
fn validate_https_hub_url(url: &str) -> Result<(), String> {
    let shape = "an https:// hub_url must be https://host:port with no path, query or user info";
    let rest = url.strip_prefix("https://").ok_or(shape)?;
    let authority = rest.strip_suffix('/').unwrap_or(rest);
    if authority.is_empty() || authority.contains(['/', '?', '#', '@', '\\']) || authority.chars().any(|c| c.is_whitespace() || c.is_control()) {
        return Err(shape.into());
    }
    let (host, port) = if let Some(v6) = authority.strip_prefix('[') {
        let (h, p) = v6.split_once("]:").ok_or(shape)?;
        h.parse::<std::net::Ipv6Addr>().map_err(|_| format!("{shape}: bad IPv6 literal"))?;
        (h, p)
    } else {
        let (h, p) = authority.rsplit_once(':').ok_or_else(|| format!("{shape}: the port is required"))?;
        let dns_ok = !h.is_empty()
            && h.len() <= 253
            && h.split('.').all(|l| {
                !l.is_empty() && l.len() <= 63 && !l.starts_with('-') && !l.ends_with('-')
                    && l.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-')
            });
        if !dns_ok && h.parse::<std::net::Ipv4Addr>().is_err() {
            return Err(format!("{shape}: bad host"));
        }
        (h, p)
    };
    let _ = host;
    match port.parse::<u16>() {
        Ok(p) if p > 0 && !port.starts_with('+') => Ok(()),
        _ => Err(format!("{shape}: bad port")),
    }
}

pub fn is_loopback_host(host: &str) -> bool {
    if host == "localhost" {
        return true;
    }
    host.parse::<IpAddr>().map(|ip| ip.is_loopback()).unwrap_or(false)
}

fn validate_adapter(a: &AdapterConfig) -> Result<(), String> {
    let name = &a.adapter;
    if !crate::util::is_slug(name) {
        return Err(format!("adapter name {name:?} must be a slug"));
    }
    if a.account_alias.is_empty() || a.account_alias.len() > 64 || a.account_alias.chars().any(char::is_control) {
        return Err(format!("adapter {name}: account_alias must be 1-64 printable characters"));
    }
    let forbid = |field: &str, present: bool| -> Result<(), String> {
        if present {
            Err(format!("adapter {name}: {field} is not allowed for kind {}", a.kind.as_str()))
        } else {
            Ok(())
        }
    };
    for p in &a.ro_paths {
        check_ro_path(p).map_err(|e| format!("adapter {name}: {e}"))?;
    }
    forbid("relay_root", a.relay_root.is_some() && a.kind != AdapterKind::Mock)?;
    match a.kind {
        AdapterKind::ClaudeCode | AdapterKind::Codex => {
            let binary = a.binary.as_ref().ok_or_else(|| format!("adapter {name}: binary is required"))?;
            if !binary.is_absolute() {
                return Err(format!("adapter {name}: binary must be an absolute path"));
            }
            match &a.tested_versions {
                Some(v) if !v.is_empty() => {}
                _ => return Err(format!("adapter {name}: tested_versions must list at least one version")),
            }
            if a.egress.is_empty() {
                return Err(format!("adapter {name}: egress must list the provider endpoint(s)"));
            }
            for e in &a.egress {
                Destination::parse(e).map_err(|err| format!("adapter {name}: {err}"))?;
            }
            let cred = a.credential.as_ref().ok_or_else(|| format!("adapter {name}: credential is required"))?;
            if !crate::util::is_env_name(&cred.env) || RESERVED_ENV.contains(&cred.env.as_str()) || cred.env.starts_with("RELAY_") {
                return Err(format!("adapter {name}: credential.env {:?} is not allowed", cred.env));
            }
            if !cred.file.is_absolute() {
                return Err(format!("adapter {name}: credential.file must be an absolute path"));
            }
            if cred.broker && !(a.kind == AdapterKind::ClaudeCode && cred.env == crate::adapters::claude::OAUTH_ENV) {
                return Err(format!("adapter {name}: credential.broker works only for a claude-code subscription token ({})", crate::adapters::claude::OAUTH_ENV));
            }
            forbid("model", a.model.is_some())?;
            forbid("endpoint", a.endpoint.is_some())?;
            forbid("simulate", a.simulate.is_some())?;
        }
        AdapterKind::Local => {
            let model = a.model.as_deref().unwrap_or("");
            if model.is_empty() || model.len() > 200 || model.chars().any(char::is_control) {
                return Err(format!("adapter {name}: model is required"));
            }
            let endpoint = a.endpoint.as_deref().ok_or_else(|| format!("adapter {name}: endpoint is required"))?;
            let dest = Destination::parse(endpoint).map_err(|e| format!("adapter {name}: {e}"))?;
            if !is_loopback_host(&dest.host) {
                return Err(format!("adapter {name}: endpoint must be a loopback address"));
            }
            forbid("binary", a.binary.is_some())?;
            forbid("tested_versions", a.tested_versions.is_some())?;
            forbid("egress", !a.egress.is_empty())?;
            forbid("credential", a.credential.is_some())?;
            forbid("simulate", a.simulate.is_some())?;
        }
        AdapterKind::Mock => {
            forbid("binary", a.binary.is_some())?;
            forbid("tested_versions", a.tested_versions.is_some())?;
            forbid("egress", !a.egress.is_empty())?;
            forbid("credential", a.credential.is_some())?;
            forbid("model", a.model.is_some())?;
            forbid("endpoint", a.endpoint.is_some())?;
            if let Some(root) = &a.relay_root {
                if !root.is_absolute() {
                    return Err(format!("adapter {name}: relay_root must be an absolute path"));
                }
            }
        }
    }
    Ok(())
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;

    pub(crate) const DOC_EXAMPLE: &str = r#"{
      "worker_id": "desktop-a",
      "hub_url": "http://127.0.0.1:8765",
      "token_file": "/home/me/agent-relay/.relay/worker",
      "state_dir": "/home/me/.local/state/relay-worker",
      "slots": 1,
      "tools": ["git", "python"],
      "projects": {"parser-demo": {"checkout": "/home/me/agent-relay"}},
      "sandbox": {
        "host_uid": null,
        "ro_paths": ["/usr", "/lib", "/lib64", "/bin", "/sbin", "/etc/ssl", "/etc/ca-certificates", "/etc/alternatives"],
        "max_procs": 512,
        "file_size_mb": 512,
        "memory_mb": null
      },
      "adapters": [
        {"adapter": "claude-code", "kind": "claude-code", "account_alias": "relay-test-claude",
         "binary": "/usr/local/bin/claude", "tested_versions": ["2.1.12"], "ro_paths": ["/usr/local/lib/node_modules"],
         "egress": ["api.anthropic.com:443"], "credential": {"env": "ANTHROPIC_API_KEY", "file": "/etc/relay/claude.key"}},
        {"adapter": "codex", "kind": "codex", "account_alias": "relay-test-codex",
         "binary": "/usr/local/bin/codex", "tested_versions": ["0.80.0"],
         "egress": ["api.openai.com:443"], "credential": {"env": "OPENAI_API_KEY", "file": "/etc/relay/openai.key"}},
        {"adapter": "ollama", "kind": "local", "account_alias": "local", "model": "qwen2.5-coder:7b",
         "endpoint": "127.0.0.1:11434"},
        {"adapter": "mock-claude", "kind": "mock", "account_alias": "personal", "simulate": null}
      ]
    }"#;

    fn with(edit: impl FnOnce(&mut serde_json::Value)) -> Result<Config, String> {
        let mut v: serde_json::Value = serde_json::from_str(DOC_EXAMPLE).unwrap();
        edit(&mut v);
        Config::parse(&v.to_string())
    }

    #[test]
    fn documented_example_parses() {
        let c = Config::parse(DOC_EXAMPLE).unwrap();
        assert_eq!(c.adapters.len(), 4);
        assert_eq!(c.adapter("ollama").unwrap().egress_label(), "none");
        assert_eq!(c.adapter("codex").unwrap().egress_label(), "provider_only");
        assert_eq!(c.hub_destination().unwrap(), Destination { host: "127.0.0.1".into(), port: 8765 });
        assert!(!c.keep_jobs);
        assert_eq!(c.sandbox.max_procs, Some(512));
    }

    #[test]
    fn the_doc_example_with_two_claude_code_entries_is_rejected() {
        // The protocol doc lists a mock entry under the same adapter name as the
        // real one; one entry per adapter name means only one may be configured.
        let err = with(|v| v["adapters"][3]["adapter"] = "claude-code".into()).unwrap_err();
        assert!(err.contains("more than once"), "{err}");
    }

    #[test]
    fn rejects_invalid_configs() {
        let cases: Vec<(&str, Box<dyn FnOnce(&mut serde_json::Value)>)> = vec![
            ("unknown field", Box::new(|v| v["surprise"] = true.into())),
            ("unknown field", Box::new(|v| v["adapters"][0]["extra"] = 1.into())),
            ("unknown field", Box::new(|v| v["sandbox"]["seccomp"] = true.into())),
            ("unknown variant", Box::new(|v| v["adapters"][0]["kind"] = "gemini".into())),
            ("reserved", Box::new(|v| v["worker_id"] = "local-mock".into())),
            ("slug", Box::new(|v| v["worker_id"] = "Desktop A".into())),
            ("loopback", Box::new(|v| v["hub_url"] = "http://10.0.0.2:8765".into())),
            ("token_file is not used", Box::new(|v| v["hub_url"] = "https://127.0.0.1:8766".into())),
            ("token_file is required", Box::new(|v| v.as_object_mut().unwrap().remove("token_file").map(|_| ()).unwrap())),
            ("http:// or https://", Box::new(|v| v["hub_url"] = "ftp://127.0.0.1:8765".into())),
            ("no path", Box::new(|v| v["hub_url"] = "http://127.0.0.1:8765/v1".into())),
            ("loopback address", Box::new(|v| v["adapters"][2]["endpoint"] = "192.168.1.5:11434".into())),
            ("loopback address", Box::new(|v| v["adapters"][2]["endpoint"] = "ollama.example.com:11434".into())),
            ("not allowed", Box::new(|v| v["adapters"][2]["egress"] = serde_json::json!(["api.openai.com:443"]))),
            ("not allowed", Box::new(|v| v["adapters"][3]["credential"] = serde_json::json!({"env": "X_KEY", "file": "/k"}))),
            ("tested_versions", Box::new(|v| v["adapters"][0]["tested_versions"] = serde_json::json!([]))),
            ("credential is required", Box::new(|v| v["adapters"][1].as_object_mut().unwrap().remove("credential").map(|_| ()).unwrap())),
            ("credential.env", Box::new(|v| v["adapters"][0]["credential"]["env"] = "PATH".into())),
            ("credential.env", Box::new(|v| v["adapters"][0]["credential"]["env"] = "RELAY_LEASE_TOKEN".into())),
            ("absolute", Box::new(|v| v["adapters"][0]["binary"] = "claude".into())),
            ("absolute", Box::new(|v| v["token_file"] = "worker".into())),
            ("host:port", Box::new(|v| v["adapters"][0]["egress"] = serde_json::json!(["api.anthropic.com"]))),
            ("root", Box::new(|v| v["sandbox"]["host_uid"] = 0.into())),
            ("not allowed", Box::new(|v| v["sandbox"]["ro_paths"] = serde_json::json!(["/home"]))),
            ("slots", Box::new(|v| v["slots"] = 0.into())),
            ("one job at a time", Box::new(|v| {
                v["slots"] = 2.into();
                v["adapters"][1]["credential"]["env"] = "CODEX_AUTH_JSON".into();
            })),
            ("model is required", Box::new(|v| v["adapters"][2].as_object_mut().unwrap().remove("model").map(|_| ()).unwrap())),
        ];
        for (want, edit) in cases {
            let err = with(edit).expect_err(want);
            assert!(err.contains(want), "expected {want:?} in {err:?}");
        }
    }

    fn tls(edit: impl FnOnce(&mut serde_json::Value)) -> Result<Config, String> {
        with(|v| {
            v.as_object_mut().unwrap().remove("token_file");
            v["hub_url"] = "https://relay-hub.tail1234.ts.net:8766".into();
            edit(v);
        })
    }

    #[test]
    fn https_hub_urls_use_the_device_identity() {
        let c = tls(|_| {}).unwrap();
        assert!(c.is_tls());
        assert!(c.token_file.is_none());
        assert_eq!(c.hub_destination().unwrap(), Destination { host: "relay-hub.tail1234.ts.net".into(), port: 8766 });
        assert_eq!(c.identity_paths().key, Path::new("/home/me/.local/state/relay-worker/identity/key.pem"));
        assert!(c.read_token().unwrap_err().contains("not configured"));
        for ok in ["https://100.64.0.7:8766", "https://[fd7a:115c:a1e0::1]:8766", "https://127.0.0.1:8766/", "https://hub:1"] {
            assert!(tls(|v| v["hub_url"] = ok.into()).is_ok(), "{ok}");
        }
        for bad in [
            "https://hub", "https://hub:0", "https://hub:99999", "https://hub:+80", "https://hub:8766/v1",
            "https://user@hub:8766", "https://hub:8766?x=1", "https://hub:8766#f", "https://:8766",
            "https://hub_name:8766", "https://-hub:8766", "https://[::1:8766", "https://[nothex]:8766",
            "https://hub name:8766", "https://hub\\x:8766",
        ] {
            let err = tls(|v| v["hub_url"] = bad.into()).expect_err(bad);
            assert!(err.contains("https://host:port"), "{bad}: {err}");
        }
        let err = tls(|v| v["token_file"] = "/etc/relay/worker".into()).unwrap_err();
        assert!(err.contains("token_file is not used"), "{err}");
        // A non-loopback hub over plain HTTP is still refused.
        let err = tls(|v| v["hub_url"] = "http://100.64.0.7:8765".into()).unwrap_err();
        assert!(err.contains("loopback"), "{err}");
    }

    #[test]
    fn simulate_shapes() {
        let c = with(|v| v["adapters"][3]["simulate"] = serde_json::json!({"rate_limited": {"resets_in_seconds": 600}})).unwrap();
        assert_eq!(c.adapter("mock-claude").unwrap().simulate.as_ref().unwrap().rate_limited.as_ref().unwrap().resets_in_seconds, 600);
        let c = with(|v| v["adapters"][3]["simulate"] = serde_json::json!({"sleep_seconds": 5})).unwrap();
        assert_eq!(c.adapter("mock-claude").unwrap().simulate.as_ref().unwrap().sleep_seconds, Some(5));
        assert!(with(|v| v["adapters"][3]["simulate"] = serde_json::json!({"explode": true})).is_err());
    }

    #[test]
    fn credentials_are_read_at_job_time_without_leaking_content() {
        let dir = tempfile::tempdir().unwrap();
        let file = dir.path().join("key");
        let mut c = Config::parse(DOC_EXAMPLE).unwrap();
        let a = &mut c.adapters[0];
        a.credential.as_mut().unwrap().file = file.clone();
        let err = a.read_credential().unwrap_err();
        assert!(err.contains("unreadable"));
        std::fs::write(&file, "short\n").unwrap();
        assert!(a.read_credential().unwrap_err().contains("too short"));
        assert!(!a.read_credential().unwrap_err().contains("short\n"));
        std::fs::write(&file, "sk-test-0123456789\n").unwrap();
        assert_eq!(a.read_credential().unwrap(), Some(("ANTHROPIC_API_KEY".into(), "sk-test-0123456789".into())));
        assert!(a.credential_mtime().is_some());
    }

    #[test]
    fn the_broker_is_only_for_a_claude_subscription_token() {
        let mut c = Config::parse(DOC_EXAMPLE).unwrap();
        let a = &mut c.adapters[0];
        a.credential.as_mut().unwrap().broker = true;
        assert!(validate_adapter(a).unwrap_err().contains("credential.broker"), "an API key is not brokered");
        a.credential.as_mut().unwrap().env = crate::adapters::claude::OAUTH_ENV.into();
        validate_adapter(a).unwrap();
    }
}

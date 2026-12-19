//! Small helpers: RFC 3339 UTC times, SHA-256 digests, identifier checks.

use sha2::{Digest, Sha256};
use time::format_description::well_known::Rfc3339;
use time::{OffsetDateTime, UtcOffset};

/// Current time as RFC 3339 UTC with whole seconds, e.g. `2026-12-19T05:52:03Z`.
pub fn now_rfc3339() -> String {
    format_rfc3339(OffsetDateTime::now_utc())
}

pub fn now_unix() -> i64 {
    OffsetDateTime::now_utc().unix_timestamp()
}

pub fn format_rfc3339(t: OffsetDateTime) -> String {
    let t = t.to_offset(UtcOffset::UTC);
    let t = t.replace_nanosecond(0).unwrap_or(t);
    t.format(&Rfc3339).unwrap_or_else(|_| "1970-01-01T00:00:00Z".into())
}

pub fn unix_to_rfc3339(secs: i64) -> Option<String> {
    OffsetDateTime::from_unix_timestamp(secs).ok().map(format_rfc3339)
}

/// Parse an RFC 3339 / ISO 8601 timestamp into unix seconds. A timestamp
/// without an offset is taken as UTC.
pub fn parse_time(text: &str) -> Option<i64> {
    let text = text.trim();
    if let Ok(t) = OffsetDateTime::parse(text, &Rfc3339) {
        return Some(t.unix_timestamp());
    }
    // Accept "YYYY-MM-DD HH:MM:SS" and missing offsets.
    let normalized = text.replacen(' ', "T", 1);
    for candidate in [format!("{normalized}Z"), normalized.clone()] {
        if let Ok(t) = OffsetDateTime::parse(&candidate, &Rfc3339) {
            return Some(t.unix_timestamp());
        }
    }
    None
}

/// Normalize a reset time given as unix seconds (number or numeric string;
/// milliseconds are detected) or as an ISO string into RFC 3339 UTC.
pub fn normalize_reset(value: &serde_json::Value) -> Option<String> {
    let secs = match value {
        serde_json::Value::Number(n) => n.as_f64().map(|f| f as i64),
        serde_json::Value::String(s) => {
            let s = s.trim();
            match s.parse::<f64>() {
                Ok(f) if f.is_finite() => Some(f as i64),
                _ => parse_time(s),
            }
        }
        _ => None,
    }?;
    // Values this large are milliseconds.
    let secs = if secs > 100_000_000_000 { secs / 1000 } else { secs };
    if secs <= 0 {
        return None;
    }
    unix_to_rfc3339(secs)
}

pub fn sha256_hex(data: &[u8]) -> String {
    let digest = Sha256::digest(data);
    let mut out = String::with_capacity(64);
    for b in digest {
        out.push_str(&format!("{b:02x}"));
    }
    out
}

pub fn sha256_digest(data: &[u8]) -> String {
    format!("sha256:{}", sha256_hex(data))
}

/// The default handoff reference for an attempt: `ho_` + sha256("<adapter>:<attempt_id>").
pub fn default_handoff_id(adapter: &str, attempt_id: &str) -> String {
    format!("ho_{}", sha256_hex(format!("{adapter}:{attempt_id}").as_bytes()))
}

/// Lowercase slug as in the schemas: `^[a-z0-9][a-z0-9._-]{0,63}$`.
pub fn is_slug(text: &str) -> bool {
    let bytes = text.as_bytes();
    !bytes.is_empty()
        && bytes.len() <= 64
        && (bytes[0].is_ascii_lowercase() || bytes[0].is_ascii_digit())
        && bytes.iter().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || matches!(b, b'.' | b'_' | b'-'))
}

/// Safe single path component / URL segment for hub-supplied IDs.
pub fn is_safe_id(text: &str) -> bool {
    !text.is_empty()
        && text.len() <= 128
        && !text.starts_with('.')
        && text.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-' | b'.'))
}

pub fn is_commit(text: &str) -> bool {
    text.len() == 40 && text.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

/// A relative path inside the work tree with no `..`, no absolute prefix and
/// no leading `-` (so it cannot become a command-line option).
pub fn is_safe_relative_path(text: &str) -> bool {
    !text.is_empty()
        && text.len() <= 4096
        && !text.starts_with('/')
        && !text.starts_with('-')
        && !text.contains('\0')
        && text.split('/').all(|part| !part.is_empty() && part != ".." && part != ".")
}

/// Truncate to at most `max` characters, on a char boundary.
pub fn truncate_chars(text: &str, max: usize) -> String {
    match text.char_indices().nth(max) {
        Some((idx, _)) => text[..idx].to_string(),
        None => text.to_string(),
    }
}

/// Truncate to at most `max` bytes, on a char boundary.
pub fn truncate_bytes(text: &str, max: usize) -> &str {
    if text.len() <= max {
        return text;
    }
    let mut end = max;
    while !text.is_char_boundary(end) {
        end -= 1;
    }
    &text[..end]
}

/// Valid environment variable name for credentials.
pub fn is_env_name(text: &str) -> bool {
    let b = text.as_bytes();
    !b.is_empty()
        && b.len() <= 128
        && (b[0].is_ascii_uppercase() || b[0] == b'_')
        && b.iter().all(|c| c.is_ascii_uppercase() || c.is_ascii_digit() || *c == b'_')
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn times_round_trip() {
        assert_eq!(unix_to_rfc3339(1_797_667_200).unwrap(), "2026-12-19T08:00:00Z");
        assert_eq!(parse_time("2026-12-19T08:00:00Z"), Some(1_797_667_200));
        assert_eq!(parse_time("2026-12-19T08:00:00+00:00"), Some(1_797_667_200));
        assert_eq!(parse_time("2026-12-19T13:30:00+05:30"), Some(1_797_667_200));
        assert_eq!(parse_time("2026-12-19T08:00:00"), Some(1_797_667_200));
        assert_eq!(parse_time("2026-12-19T08:00:00.250Z"), Some(1_797_667_200));
        assert_eq!(parse_time("tomorrow"), None);
        assert!(now_rfc3339().ends_with('Z'));
        assert!(parse_time(&now_rfc3339()).is_some());
    }

    #[test]
    fn reset_values_accept_unix_and_iso() {
        let want = Some("2026-12-19T08:00:00Z".to_string());
        assert_eq!(normalize_reset(&json!(1_797_667_200)), want);
        assert_eq!(normalize_reset(&json!(1_797_667_200.7)), want);
        assert_eq!(normalize_reset(&json!("1797667200")), want);
        assert_eq!(normalize_reset(&json!(1_797_667_200_000i64)), want);
        assert_eq!(normalize_reset(&json!("2026-12-19T08:00:00.000Z")), want);
        assert_eq!(normalize_reset(&json!("2026-12-19T09:00:00+01:00")), want);
        assert_eq!(normalize_reset(&json!(null)), None);
        assert_eq!(normalize_reset(&json!("soon")), None);
        assert_eq!(normalize_reset(&json!(-5)), None);
    }

    #[test]
    fn digests_and_ids() {
        assert_eq!(sha256_hex(b"abc"), "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
        assert_eq!(default_handoff_id("codex", "a1").len(), 3 + 64);
        assert!(is_slug("desktop-a") && !is_slug("Desktop") && !is_slug("-x") && !is_slug(""));
        assert!(is_safe_id("0f3a_b-c") && !is_safe_id("../x") && !is_safe_id("a/b") && !is_safe_id(".hidden"));
        assert!(is_commit("d9a1dca16e2e4333d780bdc7211de103f9af347e") && !is_commit("HEAD"));
        assert!(is_safe_relative_path("tests/test_parser.py"));
        for bad in ["/etc/passwd", "../x", "a/../b", "-k", "a//b", "./a", ""] {
            assert!(!is_safe_relative_path(bad), "{bad}");
        }
        assert!(is_env_name("ANTHROPIC_API_KEY") && !is_env_name("lower") && !is_env_name("1X"));
    }

    #[test]
    fn truncation_respects_char_boundaries() {
        assert_eq!(truncate_chars("héllo", 2), "hé");
        assert_eq!(truncate_chars("hi", 10), "hi");
        assert_eq!(truncate_bytes("hé", 2), "h");
        assert_eq!(truncate_bytes("abc", 10), "abc");
    }
}

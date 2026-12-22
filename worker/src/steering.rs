//! Steering messages (docs/operator-protocol.md, "Steering").
//!
//! The hub repeats every undelivered message on each renew and progress answer. The supervisor
//! delivers each one once: for adapters that can take mid-run input (the mock adapter) it appends
//! a JSON line to `job/steering.jsonl` on the host, which the agent sees read-only at
//! `/job/steering.jsonl`; for the others (`claude -p`, `codex exec`, local) it only reports
//! `unsupported`. Either way each message gets exactly one `steering_ack`, even when the hub
//! repeats it or an acknowledgement has to be retried.

use serde_json::{json, Value};
use std::collections::BTreeSet;
use std::io::Write;
use std::os::fd::AsRawFd;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};

pub const FILE_NAME: &str = "steering.jsonl";
/// The most text one message may carry (the hub accepts 500 characters).
const MAX_CHARS: usize = 500;
/// A hub answer is not trusted to carry an unbounded list.
const MAX_PER_ANSWER: usize = 50;
/// The file never grows past this, whatever the hub sends.
const MAX_FILE_BYTES: u64 = 256 * 1024;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Message {
    pub id: String,
    pub text: String,
}

/// Messages in a renew or event answer (`"steering": [{"steering_message_id", "message"}]`).
/// Entries with an unsafe id or a non-string message are dropped.
pub fn parse(answer: &Value) -> Vec<Message> {
    let Some(list) = answer.get("steering").and_then(Value::as_array) else { return vec![] };
    list.iter()
        .take(MAX_PER_ANSWER)
        .filter_map(|m| {
            let id = m.get("steering_message_id")?.as_str()?;
            let text = m.get("message")?.as_str()?;
            crate::util::is_safe_id(id).then(|| Message { id: id.to_string(), text: crate::util::truncate_chars(text, MAX_CHARS) })
        })
        .collect()
}

/// What the supervisor remembers about one running job's steering.
pub struct Steering {
    dir: PathBuf,
    /// The host uid and gid the agent is mapped to, when the supervisor runs as root.
    owner: Option<(u32, u32)>,
    supported: bool,
    written: BTreeSet<String>,
    acked: BTreeSet<String>,
}

/// What to tell the hub about one message.
#[derive(Debug, PartialEq, Eq)]
pub struct Outcome {
    pub id: String,
    pub delivered: bool,
}

impl Steering {
    pub fn new(job_dir: &Path, owner: Option<(u32, u32)>, supported: bool) -> Self {
        Self { dir: job_dir.to_path_buf(), owner, supported, written: BTreeSet::new(), acked: BTreeSet::new() }
    }

    /// The acknowledgements still owed for the messages in `answer`, after delivering new ones.
    /// A message already acknowledged is skipped. One delivered but not yet acknowledged (the
    /// acknowledgement failed in transit) is acknowledged again without writing it twice.
    pub fn take(&mut self, answer: &Value, now: &str) -> Vec<Outcome> {
        let mut owed = vec![];
        for m in parse(answer) {
            if self.acked.contains(&m.id) {
                continue;
            }
            let delivered = if !self.supported {
                false
            } else if self.written.contains(&m.id) {
                true
            } else {
                match append(&self.dir, self.owner, &json!({"steering_message_id": m.id, "message": m.text, "received_at": now})) {
                    Ok(()) => {
                        self.written.insert(m.id.clone());
                        true
                    }
                    Err(_) => false, // cannot be delivered: say so rather than repeat forever
                }
            };
            owed.push(Outcome { id: m.id, delivered });
        }
        owed
    }

    pub fn acknowledged(&mut self, id: &str) {
        self.acked.insert(id.to_string());
    }
}

/// Append one JSON line to `dir/steering.jsonl`. The job directory belongs to the supervisor, but
/// the file is still opened with O_NOFOLLOW and O_APPEND and must be a regular file with one link,
/// so nothing it names can be redirected.
pub fn append(dir: &Path, owner: Option<(u32, u32)>, line: &Value) -> std::io::Result<()> {
    let path = dir.join(FILE_NAME);
    let mut text = serde_json::to_string(line).map_err(std::io::Error::other)?;
    text.push('\n');
    let mut file = std::fs::OpenOptions::new()
        .append(true)
        .create(true)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC)
        .open(&path)?;
    let meta = file.metadata()?;
    if !meta.is_file() || meta.nlink() != 1 {
        return Err(std::io::Error::other("steering.jsonl is not a plain file"));
    }
    if meta.len() + text.len() as u64 > MAX_FILE_BYTES {
        return Err(std::io::Error::other("steering.jsonl is full"));
    }
    if let Some((uid, gid)) = owner {
        if meta.uid() != uid || meta.gid() != gid {
            // SAFETY: fchown on a file descriptor we own and keep open for the call.
            if unsafe { libc::fchown(file.as_raw_fd(), uid, gid) } != 0 {
                return Err(std::io::Error::last_os_error());
            }
        }
    }
    file.write_all(text.as_bytes())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn answer(items: &[(&str, &str)]) -> Value {
        json!({"steering": items.iter().map(|(i, m)| json!({"steering_message_id": i, "message": m})).collect::<Vec<_>>()})
    }

    #[test]
    fn parse_keeps_only_well_formed_messages() {
        let v = json!({"steering": [
            {"steering_message_id": "a1", "message": "hello"},
            {"steering_message_id": "../x", "message": "bad id"},
            {"steering_message_id": "b2", "message": 5},
            {"message": "no id"},
        ]});
        assert_eq!(parse(&v), vec![Message { id: "a1".into(), text: "hello".into() }]);
        assert!(parse(&json!({"accepted": true})).is_empty());
        let long = "é".repeat(900);
        assert_eq!(parse(&answer(&[("a1", &long)]))[0].text.chars().count(), MAX_CHARS);
    }

    #[test]
    fn each_message_is_written_and_owed_an_ack_once() {
        let dir = tempfile::tempdir().unwrap();
        let mut s = Steering::new(dir.path(), None, true);
        let a = answer(&[("m1", "first"), ("m2", "second \"quoted\"\nline")]);
        let owed = s.take(&a, "t0");
        assert_eq!(owed, vec![Outcome { id: "m1".into(), delivered: true }, Outcome { id: "m2".into(), delivered: true }]);
        // An ack that did not get through is owed again, but nothing is written twice.
        s.acknowledged("m1");
        let owed = s.take(&a, "t1");
        assert_eq!(owed, vec![Outcome { id: "m2".into(), delivered: true }]);
        s.acknowledged("m2");
        assert!(s.take(&a, "t2").is_empty());
        let lines: Vec<Value> = std::fs::read_to_string(dir.path().join(FILE_NAME)).unwrap()
            .lines().map(|l| serde_json::from_str(l).unwrap()).collect();
        assert_eq!(lines.len(), 2);
        assert_eq!(lines[1]["steering_message_id"], "m2");
        assert_eq!(lines[1]["message"], "second \"quoted\"\nline");
    }

    #[test]
    fn unsupported_adapters_write_nothing() {
        let dir = tempfile::tempdir().unwrap();
        let mut s = Steering::new(dir.path(), None, false);
        let owed = s.take(&answer(&[("m1", "x")]), "t0");
        assert_eq!(owed, vec![Outcome { id: "m1".into(), delivered: false }]);
        assert!(!dir.path().join(FILE_NAME).exists());
    }

    #[test]
    fn a_symlink_in_place_of_the_file_is_never_followed() {
        let dir = tempfile::tempdir().unwrap();
        let target = dir.path().join("elsewhere");
        std::fs::write(&target, "keep\n").unwrap();
        let job = dir.path().join("job");
        std::fs::create_dir(&job).unwrap();
        std::os::unix::fs::symlink(&target, job.join(FILE_NAME)).unwrap();
        assert!(append(&job, None, &json!({"a": 1})).is_err());
        assert_eq!(std::fs::read_to_string(&target).unwrap(), "keep\n");
        let mut s = Steering::new(&job, None, true);
        assert_eq!(s.take(&answer(&[("m1", "x")]), "t0"), vec![Outcome { id: "m1".into(), delivered: false }]);
        // A hard link to another file is refused too.
        let job2 = dir.path().join("job2");
        std::fs::create_dir(&job2).unwrap();
        std::fs::hard_link(&target, job2.join(FILE_NAME)).unwrap();
        assert!(append(&job2, None, &json!({"a": 1})).is_err());
        assert_eq!(std::fs::read_to_string(&target).unwrap(), "keep\n");
    }

    #[test]
    fn the_file_has_a_size_cap() {
        let dir = tempfile::tempdir().unwrap();
        let big = json!({"m": "x".repeat(100_000)});
        assert!(append(dir.path(), None, &big).is_ok());
        assert!(append(dir.path(), None, &big).is_ok());
        assert!(append(dir.path(), None, &big).is_err());
    }
}

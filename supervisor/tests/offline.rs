#![cfg(target_os = "macos")]

use std::process::Command;

#[test]
fn offline_boundary() {
    let status = Command::new("/opt/homebrew/bin/python3.12")
        .args([
            "-IS",
            "tests/offline.py",
            env!("CARGO_BIN_EXE_relay-supervisor"),
        ])
        .status()
        .unwrap();
    assert!(status.success());
}

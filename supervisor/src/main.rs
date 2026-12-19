#[cfg(target_os = "macos")]
mod macos;

fn main() {
    #[cfg(target_os = "macos")]
    match macos::run() {
        Ok(status) => std::process::exit(status),
        Err(error) => eprintln!("relay-supervisor: {error}"),
    }
    #[cfg(not(target_os = "macos"))]
    eprintln!("relay-supervisor: offline sandbox requires macOS");
    std::process::exit(125);
}

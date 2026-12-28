// This target is compiled only by cargo test. The installed bridge has no
// endpoint override and never accepts credentials or paths from the fixture.
use playerok_sdk::{Client, Storage};
use std::{env, process::Command, time::Duration};

#[tokio::main]
async fn main() {
    if let Ok(port) = env::var("VEXEL_FIXTURE_PORT") {
        let client = Client::builder()
            .token("fixture")
            .local_endpoint(([127, 0, 0, 1], port.parse().unwrap()).into())
            .storage(Storage::Sqlite(
                env::var("VEXEL_FIXTURE_DB").unwrap().into(),
            ))
            .attempts(1)
            .request_spacing(Duration::ZERO)
            .poll_interval(Duration::from_millis(100))
            .websocket(false)
            .build()
            .await
            .unwrap();
        vexel_bridge::serve(client).await.unwrap();
        return;
    }
    let python = if cfg!(windows) { "python" } else { "python3" };
    let status = Command::new(python)
        .arg("tests/protocol.py")
        .arg(env::current_exe().unwrap())
        .current_dir(env!("CARGO_MANIFEST_DIR"))
        .status()
        .unwrap();
    assert!(status.success(), "Python/Rust protocol contract failed");
}

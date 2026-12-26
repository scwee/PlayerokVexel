//! Offline performance fixture, mirrored by tools/measure.py.
use playerok_sdk::{Chat, Page};
use std::{collections::HashMap, hint::black_box, time::Instant};

type Snapshot = HashMap<String, (Option<String>, Option<u64>)>;
const PAGE: &str = include_str!("../benches/chats.json");

fn snapshot(pages: &[String], previous: &Snapshot) -> Snapshot {
    let mut state = Snapshot::with_capacity(previous.len());
    for json in pages {
        let page: Page<Chat> = serde_json::from_str(json).unwrap();
        for chat in page.items {
            let value = (
                chat.last_message.as_ref().map(|m| m.id.clone()),
                chat.unread_messages_counter,
            );
            if !previous.is_empty() {
                assert_eq!(previous.get(&chat.id), Some(&value));
            }
            state.insert(chat.id, value);
        }
    }
    state
}
fn median<T>(mut f: impl FnMut() -> T) -> u128 {
    let mut runs = Vec::new();
    for _ in 0..11 {
        let start = Instant::now();
        black_box(f());
        runs.push(start.elapsed().as_nanos());
    }
    runs.sort_unstable();
    runs[5]
}
fn main() {
    let pages: Vec<_> = (0..50)
        .map(|i| PAGE.replace("\"id\":\"", &format!("\"id\":\"{i}-")))
        .collect();
    let baseline = snapshot(&pages, &HashMap::new());
    assert_eq!(baseline.len(), 5000);
    println!(
        "page_ns={}",
        median(|| serde_json::from_str::<Page<Chat>>(PAGE).unwrap())
    );
    println!("snapshot_ns={}", median(|| snapshot(&pages, &baseline)));
}

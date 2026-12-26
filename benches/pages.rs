use criterion::{Criterion, black_box, criterion_group, criterion_main};
use playerok_sdk::{Chat, Page};
fn pages(c: &mut Criterion) {
    let data = include_str!("chats.json");
    c.bench_function("parse_100_chats", |b| {
        b.iter(|| serde_json::from_str::<Page<Chat>>(black_box(data)).unwrap())
    });
}
criterion_group!(benches, pages);
criterion_main!(benches);

# Разработка

Для SDK нужен стабильный Rust с Cargo, rustfmt и Clippy. Бот поддерживает Python 3.10–3.13. Необходимые зависимости и команды установки описаны в [руководстве Vexel](bot/README.md).

## Перед отправкой изменений

Для проверок установите Ruff 0.15.5, cargo-audit 0.23.0 и зависимости из `bot/requirements.txt`. Выполните команды из корня проекта. Контрактные тесты запускают локальный HTTP-сервер с вымышленными данными и отдельный тестовый процесс моста. Доступ к аккаунтам не требуется.

```sh
cargo fmt --check
cargo fmt --manifest-path bot/bridge/Cargo.toml --check
cargo clippy --locked --all-targets --all-features -- -D warnings
cargo clippy --locked --manifest-path bot/bridge/Cargo.toml --target-dir target --all-targets -- -D warnings
cargo build --locked --manifest-path bot/bridge/Cargo.toml --target-dir target
cargo build --locked --all-features
cargo check --locked --no-default-features
cargo test --locked --all-features
cargo test --locked --no-default-features
cargo test --locked --manifest-path bot/bridge/Cargo.toml --target-dir target
cargo audit --file Cargo.lock
cargo audit --file bot/bridge/Cargo.lock
ruff check bot
ruff format --check bot
(cd bot && python -m unittest discover -s tests)
bash install.sh --build-only
```

В Windows для сборки и проверки загрузки бота используйте `Setup.bat -BuildOnly`. В CI проверяются форматирование, сборка SDK и моста, импорты Python, синтаксис установщиков и сборка Docker.

Опишите в Pull Request, как воспроизвести проблему и проверить исправление. При изменении запросов GraphQL проверьте тексты, порядок фрагментов и хеши APQ в [реестре операций](src/operations.json). Сохраните переводы строк LF, поскольку build.rs сверяет хеши документов.

## Версии

SDK использует версию из Cargo.toml. Версия бота задана в bot/vexel/__init__.py. Обновляйте соответствующий Cargo.lock при изменении версии пакета Rust. Перед публикацией SDK проверьте содержимое через `cargo package --list`.

Для [автопроверки Vexel](bot/README.md#обновления-vexel) публикуйте стабильные GitHub Releases с тегами вида `v0.1.1`. При выпуске только SDK используйте отдельные теги вида `sdk-v0.3.0` и не отмечайте такой релиз как Latest.

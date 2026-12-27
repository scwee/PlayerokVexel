# Разработка

Для SDK нужен стабильный Rust с Cargo, rustfmt и Clippy. Бот поддерживает Python 3.10–3.13. Необходимые зависимости и команды установки описаны в [руководстве Vexel](bot/README.md).

## Перед отправкой изменений

Из корня проекта выполните проверки без подключения к реальным аккаунтам.

```sh
cargo fmt --check
cargo fmt --manifest-path bot/bridge/Cargo.toml --check
cargo clippy --locked --all-targets --all-features -- -D warnings
cargo clippy --locked --manifest-path bot/bridge/Cargo.toml --target-dir target --all-targets -- -D warnings
cargo build --locked --manifest-path bot/bridge/Cargo.toml --target-dir target
cargo build --locked --all-features
cargo check --locked --no-default-features
bash install.sh --build-only
```

В Windows для сборки и проверки загрузки бота используйте `Setup.bat -BuildOnly`. В CI проверяются форматирование, сборка SDK и моста, импорты Python, синтаксис установщиков и сборка Docker.

Опишите в Pull Request, как воспроизвести проблему и проверить исправление. Если меняете операции GraphQL, проверьте manifest.json и persisted.json в каталоге graphql. Сохраните переводы строк LF, поскольку build.rs сверяет хеши документов.

## Версии

SDK использует версию из Cargo.toml. Версия бота задана в bot/vexel/__init__.py. Обновляйте соответствующий Cargo.lock при изменении версии пакета Rust. Перед публикацией SDK проверьте содержимое через `cargo package --list`.

Для [автопроверки Vexel](bot/README.md#обновления-vexel) публикуйте стабильные GitHub Releases с тегами вида `v0.1.1`. При выпуске только SDK используйте отдельные теги вида `sdk-v0.3.0` и не отмечайте такой релиз как Latest.

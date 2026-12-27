# Playerok Vexel и playerok-sdk

Telegram-бот для управления продажами на Playerok и самостоятельная асинхронная библиотека Rust. Проект не связан с администрацией Playerok.

[Установка и настройка](bot/README.md) · [Rust SDK](#подключение) · [Примеры](examples/) · [Разработка](CONTRIBUTING.md) · [Безопасность](SECURITY.md) · [MIT](LICENSE)

## Playerok Vexel 0.2.0

Владелец управляет ботом из личного чата Telegram. В панели доступны переписка, сделки, лоты, отзывы, склад и уведомления для нескольких групп. Автоответы, выдача товара с переводом сделки в SENT, восстановление и платное поднятие лотов отключены до настройки.

[Профиль продавца](bot/README.md#профиль-продавца) показывает продажи, возвраты и прогноз доступных средств. Для проверки и смены сессии откройте [вход в Playerok](bot/README.md#вход-в-playerok) через `/cookies`.

В [редакторе лотов](bot/README.md#лоты-и-склад) можно создать черновик с нуля, скопировать своё предложение и подтвердить публикацию с указанием тарифа. Команда `/stock` показывает остатки.

В панели можно закреплять чаты, пересылать вложения, сохранять быстрые ответы и загружать плагины на проверку. Встроенный режим [«Чаты в группе»](bot/README.md#чаты-в-группе) подключает одну закрытую группу Telegram и создаёт тему для чата после оплаты заказа. В первой карточке видны покупатель, товар и сумма. Возврат требует подтверждения владельца в личном чате. Для этого нужны основной бот и четыре помощника. Обычная панель работает и без помощников.

![Демонстрационные экраны личной панели](docs/telegram.png)

Скачайте и распакуйте исходники. Откройте терминал в корне проекта.

| Платформа | Установка и запуск |
| --- | --- |
| Ubuntu, Debian, macOS | `bash install.sh` |
| Linux с пользовательским systemd | `bash install.sh --service` |
| Windows | `Setup.bat` |
| Docker Compose | `bash install.sh --docker` |

При первом запуске укажите ID владельца, токен от BotFather и cookies Playerok в локальном терминале. Настройку помощников можно пропустить и позже запустить отдельно командой `bash start.sh helpers` или `Start.bat helpers`. **Храните секреты локально. Для смены cookies без передачи через Telegram используйте терминал.** Затем откройте `/menu` в личном чате бота. Через `/updates` можно настроить уведомления о новых версиях.

Только анимацию покажет команда `bash install.sh --banner`. Для сборки и проверки загрузки без входа в аккаунт используйте `bash install.sh --build-only`.

## playerok-sdk 0.3.0

В эту версию входят вход по email или cookies, профиль, пользователи, чаты, сообщения, вложения, шаблоны, сделки, лоты, каталог игр, категории, отзывы, финансовые операции и события. Для сборки библиотеки нужен только Rust с Cargo и поддержкой Edition 2024.

## Подключение

В другом проекте укажите путь к этой папке в Cargo.toml.

```toml
[dependencies]
playerok-sdk = { path = "../playerokSDK-Rust" }
tokio = { version = "1", features = ["macros", "rt-multi-thread"] }
futures-util = "0.3"
```

Задайте `PLAYEROK_COOKIES_FILE` как путь к файлу Netscape вне проекта. SDK читает действующие cookies для playerok.com и не изменяет файл. Не отправляйте cookies в чат, не добавляйте их в Git. Также доступны `.cookies(...)` для заголовка Cookie и `.token(...)` для значения token.

```rust
use playerok_sdk::Client;
use futures_util::{pin_mut, TryStreamExt};

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let client = Client::builder()
        .cookies_file(std::env::var("PLAYEROK_COOKIES_FILE")?)
        .build().await?;
    let profile = client.profile().get().await?;
    println!("{}", profile.username.as_deref().unwrap_or(&profile.id));

    let chats = client.chats().list().first(50).stream(200);
    pin_mut!(chats);
    while let Some(chat) = chats.try_next().await? {
        println!("{}", chat.unread_messages_counter.unwrap_or_default());
    }
    Ok(())
}
```

Для одной страницы используйте `client.chats().list().first(20).send().await?`. Размер страницы от 1 до 100. Для продолжения передайте курсор в `.after(...)`. При повторяющемся курсоре поток вернёт ошибку. Для полей фильтра `Field::Omitted` пропускает ключ, `Field::Null` передаёт null, `Field::Set(false)` передаёт false. В списках чатов, сделок, отзывов, транзакций и выплат пропущенный userId заполняется из профиля.

| Метод клиента | Операции |
| --- | --- |
| `finance()` | seller_credits, transactions, transaction, payouts, cards, choose_card, payment_url, withdraw, create_payout |
| `profile()` | get, balance, notifications_enabled |
| `users()` | get, by_username |
| `chats()` | list, search, get, count, update, mark_read, mark_read_if_needed |
| `messages()` | list, send, upload, update, remove, send_bulk |
| `templates()` | list, auto_responses |
| `deals()` | seller_history, list, get, count, create, update_status, report_problem, resolve_problem |
| `items()` | list, mine, get, by_slug, create, update, remove, publish, raise_priority, priorities, remove_many, update_many, publish_many |
| `catalog()` | games, game, game_by_slug, category, category_by_slug, obtaining_types, data_fields |
| `reviews()` | list, create, update, remove |
| `workflows()` | create_and_publish_item, publish_and_raise_item |

Мутации меняют аккаунт. SDK сериализует их и не повторяет автоматически. При `Error::UnknownMutationResult` или отмене отправленного запроса проверьте состояние объекта перед следующим действием. Статусы из ответов сохраняются строками, включая новые значения. Для записи статуса применяется `DealStatus`. Денежные значения представлены `Decimal`.

## Лоты, каталог и отзывы

Вызов `items().list()` использует переданный фильтр. Вызов `items().mine()` всегда ограничивает выборку текущим аккаунтом, даже если в фильтре указан другой владелец.

```rust
use playerok_sdk::{Client, Field, ItemFilter, Result};

async fn read_items(client: &Client) -> Result<()> {
    let filter = ItemFilter {
        status: Field::Set(vec!["APPROVED".into()]),
        ..Default::default()
    };
    let page = client.items().mine().filter(filter).first(10).send().await?;
    if let Some(item) = page.items.first() {
        let details = client.items().get(&item.id).await?;
        println!("Карточка доступна: {}", details.is_some());
    }
    Ok(())
}
```

Метод `catalog().games()` возвращает игры с категориями. Для выбранной категории запросите `catalog().obtaining_types(category_id)`. Если способов получения несколько, укажите нужный через `catalog().data_fields(category_id).obtaining_type(type_id).send().await?`.

- Для черновика передайте `CreateItem` и хотя бы одно изображение в `items().create(item, attachments)`. Для `CreateItem.attributes` укажите ключ атрибута в `FieldValue.id`, например `server`. В `CreateItem.data_fields` укажите идентификаторы полей категории. При обновлении передайте `&UpdateItem` и вектор новых вложений, в том числе пустой. Стоимость задаётся неотрицательным `Decimal`. Используйте строковый разбор или `Decimal::new(19999, 2)` для цены 199,99.
- Публикация и повышение приоритета могут повлечь списание средств. Перед выбором приоритета проверьте `items().priorities(item_id, price)`. У `PublishItem::default()` провайдер LOCAL. Для `raise_priority` обязателен `priority_status_id`.
- Пакетные методы принимают срез уникальных идентификаторов. Проверка всего списка предшествует первому запросу. Статус каждого действия доступен через `Outcome.result` в порядке входного списка. Проверяйте все результаты, включая случаи, когда внешний `Result` успешен.
- В двухшаговых операциях ошибка первого шага возвращается сразу. Если второй шаг не удался, результат первого сохраняется в массиве вместе с ошибкой второго. Созданный черновик остаётся на аккаунте.
- Создание отзыва принимает ID сделки, оценку от 1 до 5 и текст. В `UpdateReview` используйте `Field::Omitted` для сохранения текущего значения и `Field::Null` для передачи явного null.

## Вход по email и выход

Для входа по email используйте новый `ClientBuilder` без cookies. Настройки таймаута, прокси и событий можно передать до запроса кода. Вызов `request_email_code` отправляет настоящее письмо. Полученный код передайте строкой, чтобы сохранить начальные нули.

```rust
use playerok_sdk::{Client, Result};

async fn login<F, Fut>(email: &str, read_code: F) -> Result<Client>
where
    F: FnOnce() -> Fut,
    Fut: std::future::Future<Output = Result<String>>,
{
    let pending = Client::builder().request_email_code(email).await?;
    let code = read_code().await?;
    pending.verify(&code).await
}
```

- Если письмо уже запрошено, используйте `Client::builder().login_with_email_code(email, code).await?`. Запрос второго письма не выполняется.
- Для интерфейса с асинхронной функцией ввода доступен `Client::builder().login_with_email(email, read_code).await?`. Функция вызывается один раз после успешной отправки письма.
- После проверки кода SDK принимает cookie token из ответа и сверяет ID пользователя с результатом запроса viewer. Клиент возвращается только при совпадении. Сессия остаётся в памяти, файл cookies не создаётся.
- `client.logout().await?` запрашивает завершение сессии на сервере. Нужен изменяемый клиент без активного потока и клонов. После подтверждения SDK очищает локальную сессию и кеш аккаунта. Файл cookies и база SQLite сохраняются. Чтобы снова использовать экземпляр, передайте действующие учётные данные через `update_credentials` или `reload_cookies`.
- Для ручной проверки есть [пример email_login](examples/email_login.rs). Команда `cargo run --example email_login` отправляет код на введённый адрес. Ввод кода виден в терминале. Не вводите его в общих терминалах и не передавайте в аргументах командной строки.

## Транзакции, выплаты и карты

```rust
use playerok_sdk::{Client, FinanceFilter, Field, Result};

async fn read_history(client: &Client) -> Result<()> {
    let finance = client.finance();
    let filter = FinanceFilter {
        direction: Field::Set("IN".into()),
        ..Default::default()
    };
    let page = finance.transactions().filter(filter).first(10).send().await?;
    println!("Операций на странице: {}", page.items.len());
    Ok(())
}
```

К спискам транзакций и выплат применяются `FinanceFilter`, `first`, `after` и `stream`. Для карт доступен `UserFilter`, по умолчанию передаётся пустой фильтр. Транзакция по ID возвращается как `Option<Transaction>`. В отладочном выводе `Card` и `Payout` скрыты реквизиты. Сериализованные данные могут их содержать.

Для `withdraw` и `payment_url` используется `Payment::new(value, provider_id)`. Сумма передаётся как положительный `Decimal`. Дополнительные поля провайдера в `Payment.fields` не могут заменять `value` или `providerId`. Метод `create_payout` принимает объект `ProviderInput` с полями выбранного провайдера. Проверка обязательных полей конкретного провайдера остаётся на стороне сервера.

Финансовые мутации могут изменить состояние аккаунта и привести к списаниям. SDK не открывает возвращённую HTTPS-ссылку, не проверяет принадлежность её домена провайдеру и не подтверждает завершение платежа по факту получения ссылки. При неопределённом результате сначала сверьте историю операций. Не записывайте в логи реквизиты, платёжные ссылки, коды и содержимое cookies.

## Сессия и транспорт

По умолчанию SDK не меняет сессию по Set-Cookie. Для обработки обновлений используйте `track_session_updates(true)`, `session_changed().await` и `accept_session_change(account_id).await` в одном обработчике. Полученные значения секретны. SDK оставляет сохранение приложению.

Клоны клиента используют общий пул соединений. Для смены сессии закройте поток через `close().await`, освободите клоны и вызовите `update_credentials` или `reload_cookies` на изменяемом клиенте. Кеш идентификатора аккаунта очистится.

По умолчанию дедлайн операции составляет 30 секунд, число попыток чтения до трёх, интервал между началами запросов 100 мс. Параметры настраиваются через `timeout`, `attempts`, `request_spacing`. При отказе APQ клиент отправляет полный запрос. Для запросов с файлами используется GraphQL multipart. При настройке `proxy` используется только HTTP-опрос, прямой WebSocket не открывается. Его также можно отключить через `websocket(false)`.

## События

```rust
let mut stream = client.events().await?;
while let Some(result) = stream.next().await {
    let delivery = result?;
    if let playerok_sdk::Event::Message { .. } = &delivery.event {
        println!("Новое сообщение");
    }
    delivery.ack().await?;
}
```

- Для наблюдения за отзывами включите `Client::builder().include_reviews(true)`. Первый успешный опрос задаёт исходное состояние. Следующие опросы выдают `ReviewCreated` и `ReviewUpdated`. При временном сбое `ReviewsUnavailable` сообщает о пропущенной проверке. SDK сохраняет предыдущий снимок отзывов и продолжает обработку чатов и сделок. По умолчанию опрос отзывов выключен.
- При обновлении с 0.1.0 старые снимки SQLite остаются читаемыми. При исчерпывающем сопоставлении вариантов `Event` учитывайте события отзывов и `Synchronized`. Последнее приходит при первом успешном снимке, а также после восстановления опроса или загрузки отзывов.
- Один активный потребитель на клиент. Первый снимок становится точкой отсчёта. Старая история в обработчики не поступает. `Ready` означает завершение начальной синхронизации, `Connected` сообщает о подтверждении соединения и отправке подписок.
- При запуске отметки о прочтении сохраняются. Явное включение `mark_read_on_start(true)` меняет аккаунт после успешного полного снимка. Отметка касается целого чата, включая сообщения, пришедшие во время запуска.
- Шесть подписок используют один WebSocket. Сделки сверяются по HTTP каждые 25 секунд после завершения опроса. После обработки chatUpdated полная проверка чатов происходит каждые 300 секунд. При разрыве частые проверки возобновляются. Для лотов и профиля нет восстановления через HTTP.
- `Gap` сообщает о разрыве, переполнении входной очереди или потере границы истории. Проверьте соответствующие данные. Ошибка опроса сохраняет предыдущий снимок. После временного сбоя можно продолжить чтение потока. Ошибки авторизации и хранилища завершают мониторинг.
- Вместимость каналов по умолчанию 256, лимит снимка 5000 строк на коллекцию. Настройки доступны через `capacity`, `snapshot_limit` и `poll_interval`. При превышении лимита снимок отклоняется. Временная память также зависит от числа изменений за один проход.

### Восстановление

По умолчанию состояние живёт в памяти активного потока. Для восстановления включите Cargo feature `sqlite` и передайте `.storage(playerok_sdk::Storage::Sqlite(path))` при создании клиента. Храните файл в приватной папке. Он содержит данные событий, в том числе тексты сообщений, без шифрования. Используйте один экземпляр мониторинга на файл и аккаунт. Таблицы SDK независимы от старой базы Python, автоматической миграции нет.

Снимок и события фиксируются вместе. При повторном запуске ожидающие события выдаются до новой сверки. Получение события через `next` отмечает его как взятое в обработку. После успешной обработки вызовите `ack`. Если процесс прервался между этими шагами, проверьте `client.claimed_events().await?`, сверьте последствия и подтвердите обработанные записи вручную. Служебные уведомления о соединении и запуске не требуют восстановления.

## Запуск и проверка

Примеры profile и listen обращаются к реальному аккаунту только при явном запуске. Для SQLite задайте также `PLAYEROK_DB`.

```sh
cargo run --example profile
cargo run --example listen
cargo run --features sqlite --example listen
```

Если на macOS экспорт Netscape сохранён как RTF, расширение .txt не меняет формат. Для проверки можно передать обычный текст через канал без создания дополнительной копии на диске. Переменная `PLAYEROK_COOKIES_FILE` в первой части команды должна указывать на исходный RTF-файл.

```sh
cargo build --example profile
textutil -convert txt -format rtf -stdout "$PLAYEROK_COOKIES_FILE" | PLAYEROK_COOKIES_FILE=/dev/stdin target/debug/examples/profile
```

Файлы операций и фрагментов находятся в graphql. Порядок сборки документов определяет manifest.json, build.rs сверяет хеши с persisted.json.

```sh
cargo fmt --check
cargo clippy --all-targets --all-features -- -D warnings
cargo check --locked --no-default-features
cargo build --release
```

Ранее полученные результаты измерений приведены в [отчёте](PERFORMANCE.md). Лицензия MIT.

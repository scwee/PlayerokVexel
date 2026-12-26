# playerokapi

Неофициальная Python-библиотека для работы с [playerok.com](https://playerok.com) через GraphQL и WebSocket (HTTP/2, имитация браузера через `curl_cffi`).

> Не аффилирована с Playerok и не связана с администрацией площадки.

## Мои лоты за несколько строк

Экспортируйте cookies в формате Netscape и храните файл вне проекта. В примерах путь берётся из переменной окружения `PLAYEROK_COOKIES_FILE`.

```python
import os
from playerokapi import Playerok

with Playerok(cookies_file=os.environ["PLAYEROK_COOKIES_FILE"]) as api:
    print(api.me().username, api.balance())
    for item in api.my_items(limit=5):
        print(item.name, item.price)
```

## Бот на Python

```python
import os
from playerokapi import AsyncPlayerok, ChatMessage

api = AsyncPlayerok(cookies_file=os.environ["PLAYEROK_COOKIES_FILE"])

@api.on_message(text="/help")
async def help_command(message: ChatMessage):
    await api.reply(message, "Чем могу помочь?")

api.run()
```

Бот отвечает на новые входящие сообщения. В собственном цикле событий используйте `await api.start()` и `await api.close()`.

### Прочтение чатов при запуске

По умолчанию `Playerok` и `AsyncPlayerok` при каждом запуске потока событий
через `start()`, `run()` или `events.listen()` загружают все страницы чатов.
После сохранения первого снимка SDK по очереди отмечает прочитанными чаты
с положительным счётчиком непрочитанных сообщений. Дождитесь `on_ready()`
для завершения прохода. Обычный опрос и переподключение WebSocket его не повторяют.

**Это меняет отметки на аккаунте.** Playerok принимает ID целого чата, поэтому
отметка может затронуть и сообщение, пришедшее во время запуска. Старая история
не передаётся заново в `on_message()`. Чтобы сохранить непрочитанные сообщения,
передайте `mark_read_on_start=False` при создании клиента.

При ошибке загрузки или превышении лимита снимка (по умолчанию 5000 чатов)
отметки не отправляются. Отказ в доступе к отдельному чату передаётся через
`stream.error` и `on_error()`. При неопределённом результате или потере сессии
проход прерывается. Простой вход в контекст клиента не запускает мониторинг.
В низкоуровневых клиентах `PlayerokClient` и `AsyncPlayerokClient` автоматическое
прочтение по умолчанию выключено.

## Как доставляются события

При запуске `events.listen()` или бота штатный транспорт открывает один WebSocket
для шести подписок. Параллельно SDK читает сделки и чаты по HTTPS. Событие
`stream.ready` означает, что исходный снимок сохранён. Свойство
`AsyncPlayerokClient.events.websocket_connected` показывает, что сервер подтвердил
соединение. Отдельная подписка при этом всё ещё может получить отказ.

| Событие | Доставка |
|---|---|
| `chat.created`, `chat.updated` | Изменения чатов по WS и сверка по HTTP |
| `chat.message` | При смене последнего сообщения SDK читает историю этого чата до сохранённой границы. Сообщения идут от старых к новым |
| `deal.*`, `review.*` | Состояние из HTTP. Отзывы включаются отдельно |
| `item.created`, `item.updated`, `user.updated` | Только WS. За время отключения возможны пропуски |

Доступны декораторы `on_chat_update()`, `on_item()`, `on_item_update()` и
`on_user_update()`. Они получают объекты `Chat`, `Item`, `Item` и `User` соответственно.
В уведомлении могут быть только изменённые поля. Проверяйте `model_fields_set`,
прежде чем заменять локальные данные. В обработчиках `on_message()` и `on_payment()`
форматы аргументов сохранены.

По умолчанию между опросами сделок проходит 25 секунд. Чаты проверяются с той же
частотой, пока SDK не обработает изменение `chatUpdated` по WS. После этого полная
сверка чатов выполняется на очередном опросе по истечении пяти минут.
При отключении сокета SDK возвращается к частой проверке, восстанавливает подписки
и сверяет данные. Если полный снимок получен за последние три секунды,
повторная загрузка сразу после подключения пропускается.

Для перезапусков можно передать `SQLiteCheckpointStore` в `checkpoint_store`.
События обоих каналов проходят через одну очередь и общий снимок. Окно защиты
от поздних повторов ограничено `snapshot_limit`. Для необратимых действий
по-прежнему нужна своя проверка результата.

Короткие команды принимают ID или объект. Например, `api.set_price(item, 500)` меняет цену, а `api.change_prices([item.id], percent=10)` показывает предварительный расчёт. Параметр `cookies_file` включает автосохранение серверных обновлений и проверку профиля каждые 30 минут. Если Playerok отклонил сессию, замените файл актуальным экспортом того же аккаунта.

## Установка

Из корня репозитория выполните команду в отдельном виртуальном окружении.

```bash
python3 -m pip install -e ./legacy/python
```

Требуется **Python 3.10+**. Зависимости: `curl_cffi`, `pydantic`.

## Архитектура

```
playerokapi/
  core/      # провайдер-агностичное ядро: транспорт-протокол, Executor (APQ, ретраи),
             # middleware, retry-политика, rate limiter, auth-стратегии (StaticAuth/RotatingAuth)
  graphql/   # единственное место знаний о схеме: операции в .graphql-файлах,
             # сгенерированный реестр (registry.py — не редактировать)
  models/    # домен без сети: entities (терпимые к новому), inputs (строгие)
  ports/     # контракты потребителей (Protocol на каждый домен)
  adapters/  # реализации: сервисы над реестром, CurlTransport
  eventstream.py  # события (poll + WS, чекпойнты), stream.ready
  client.py  # AsyncPlayerokClient + sync-мост PlayerokClient
  autodelivery.py / delivery_service.py  # склад, журнал и мост выдачи к событиям
  autoraise.py / delivery_ledger.py      # автоподнятие и SQLite-журнал автовыдачи
```

## Cookies / token

Два способа авторизации — на выбор:

**1. Email + код из письма** (программно, удобно для MCP/ботов — два раздельных шага):

```python
from playerokapi import request_email_code, login_with_email_code

await request_email_code("seller@example.com")          # код уйдёт на почту
credentials = await login_with_email_code("seller@example.com", code_from_mail)
# credentials.cookies == "token=..." — храните вне репозитория
```

Или как стратегия: `ClientBuilder().auth(EmailCodeAuth(email, code_provider=...))` — код
запрашивается при первом обращении и берётся из вашего колбэка.

**2. Cookies из браузера**: DevTools → Network → заголовок **Cookie** (минимум `token=eyJ...`);
`AsyncPlayerokClient(Credentials(cookies=...))`.

Куки/коды передавайте только через переменные окружения или файлы вне репозитория.
При `BotCheckError` добавьте куки DDoS-Guard (`__ddg5_` и т.п.) или укажите прокси
(`proxy=`/`proxies=`); капча не обходится — при неудачном логине решите проверку в браузере.

- Несколько наборов кредов и прокси: соберите клиент через `ClientBuilder` — `AuthStrategy`/`RotatingAuth` меняют креды после отклонений, пул прокси ротируется методом `rotate()` транспорта, `LoggingMiddleware` логирует вызовы. При `401`/bot-check на read-операциях клиент один раз меняет креды/прокси и повторяет запрос; мутации никогда не переигрываются.

## Материалы проекта

[Основной README](../../../README.md) · [Telegram-бот Vexel](../../../bot/README.md) · [Сравнение с Rust](../../../PERFORMANCE.md)

## Лицензия

[MIT](../LICENSE).

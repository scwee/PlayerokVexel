import asyncio
import errno
import logging
import os
import sys

from .bridge import Bridge, Connection, Failure
from .config import (
    HELPER_COUNT,
    STATE,
    SetupError,
    change_cookies,
    launch_command,
    load,
    setup_helpers,
    token_id,
    wizard,
)
from .credentials import LoginError, active_account, seller_dir
from .diagnostics import configure, log, safe_reason
from .plugins import PluginError, approve
from .store import BindingError, Store


class AlreadyRunning(BlockingIOError):
    """Only contention on the instance lock means another process is running."""


class NetworkUnavailable(SetupError):
    """A temporary connection failure can be retried by the supervisor."""


def configuration_error(message):
    if os.getenv("VEXEL_SERVICE") == "1":
        print(message, file=sys.stderr)
        sys.exit(78)
    sys.exit(message)


def lock():
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    file = (STATE / "instance.lock").open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            file.seek(0)
            try:
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) or getattr(
                    exc, "winerror", None
                ) in (32, 33, 36):
                    raise AlreadyRunning from exc
                raise
        else:
            import fcntl

            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise AlreadyRunning from exc
    except BaseException:
        file.close()
        raise
    return file


def helper_bots(cfg):
    """A missing or invalid helper configuration must never disable the panel."""
    from aiogram import Bot

    tokens = cfg.get("helpers")
    if not isinstance(tokens, list) or len(tokens) != HELPER_COUNT:
        return []
    identities = {token_id(t) for t in [cfg["token"], *tokens]}
    if None in identities or len(identities) != HELPER_COUNT + 1:
        return []
    from .forum import TopicSession

    return [Bot(t, session=TopicSession()) for t in tokens]


async def run(mode):
    from aiogram import Bot, Dispatcher
    from aiogram.exceptions import (
        TelegramAPIError,
        TelegramNotFound,
        TelegramUnauthorizedError,
    )
    from aiogram.types import BotCommand, BotCommandScopeAllPrivateChats

    from .forum import TIMEOUT, Forum, ForumError
    from .panel import Panel

    cfg = load()
    owner = cfg["owner"]
    expected = (
        active_account(STATE, owner) if (STATE / "session.cookies").is_file() else None
    )
    directory = seller_dir(STATE, owner, expected)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    api = Connection(
        lambda: Bridge(owner=owner, root=STATE, directory=directory, expected=expected)
    )
    api.account = expected
    bot = Bot(cfg["token"])
    helpers = []
    tasks = []
    db = None
    panel = None
    try:
        try:
            await api.open()
        except Failure as exc:
            # Keep the private recovery controls available even after a cold start.
            if mode != "run" or str(exc) != "auth":
                raise
        except FileNotFoundError as exc:
            raise SetupError(
                "Исполняемый файл SDK не найден. Запустите установщик заново."
            ) from exc
        # A legacy, expired Netscape file may have no seller id at all.
        # Do not bind a real database until the owner verifies a seller.
        unbound = api.offline and not expected
        db = Store(
            ":memory:" if unbound else directory / "panel.sqlite", owner, api.account
        )
        if mode == "import":
            item, path = sys.argv[2:]
            await api.call("item", key=item)
            print("Добавлено:", db.import_file(item, path))
            return
        try:
            await bot.get_me()
        except (TelegramUnauthorizedError, TelegramNotFound) as exc:
            raise SetupError(
                f"Telegram отклонил токен основного бота. Обновите его через {launch_command('setup')}."
            ) from exc
        except (TelegramAPIError, OSError, asyncio.TimeoutError) as exc:
            raise NetworkUnavailable(
                "Telegram недоступен. Проверьте подключение и повторите запуск."
            ) from exc
        helpers = helper_bots(cfg)
        if mode == "check":
            forum = Forum(bot, helpers, db, api, cfg["owner"], None)
            if cfg.get("helpers") or forum.group:
                try:
                    if forum.group:
                        await forum.inspect(forum.group)
                        print("Доступ к закрытой группе и права помощников проверены.")
                    else:
                        await asyncio.wait_for(forum.identities(), TIMEOUT)
                        print(
                            "Четыре помощника доступны. Для подключения группы откройте /sync."
                        )
                except ForumError as exc:
                    print(f"Чаты в группе недоступны. {exc}")
                except (TelegramAPIError, OSError, asyncio.TimeoutError):
                    print("Не удалось проверить помощников. Личная панель доступна.")
            print(
                "Основной бот и Playerok доступны. Публикаций и отправки сообщений не было."
            )
            return
        panel = Panel(bot, owner, db, api, helpers=helpers, root=STATE)
        panel.outbox.start()
        dispatcher = Dispatcher()
        dispatcher.include_router(panel.router)
        commands = {
            "menu": "Мой магазин",
            "chats": "Чаты",
            "inbox": "Ждут ответа",
            "quick": "Быстрые ответы",
            "pins": "Закреплённые чаты",
            "deals": "Сделки",
            "lots": "Лоты",
            "stock": "Остатки и пополнение",
            "reviews": "Отзывы",
            "sync": "Чаты в группе",
            "settings": "Настройки и автоматизация",
            "cookies": "Вход в Playerok",
            "notifications": "Уведомления",
            "plugins": "Плагины",
            "profile": "Профиль и статистика",
            "health": "Состояние",
            "audit": "Журнал и история",
            "updates": "Обновления",
            "restart": "Перезапустить бота",
            "cancel": "Отменить ввод",
            "help": "Помощь",
        }
        try:
            await bot.set_my_commands(
                [BotCommand(command=c, description=d) for c, d in commands.items()],
                scope=BotCommandScopeAllPrivateChats(),
            )
            # Retire the global menu published by older installations.
            if db.get("private_menu") != bot.id:
                await bot.delete_my_commands()
                db.set("private_menu", bot.id)
        except (TelegramAPIError, OSError, asyncio.TimeoutError):
            print(
                "Меню команд не обновилось. Откройте личный чат и отправьте /menu.",
                flush=True,
            )
        if os.environ.pop("VEXEL_RESTARTED", None):
            try:
                await panel.open(("home",))
            except (TelegramAPIError, OSError, asyncio.TimeoutError):
                print("Не удалось прислать меню. Откройте /menu вручную.", flush=True)
        log("started")
        print("Playerok Vexel запущен. Для управления откройте /menu.", flush=True)
        polling = asyncio.create_task(
            dispatcher.start_polling(
                bot,
                allowed_updates=dispatcher.resolve_used_update_types(),
                handle_as_tasks=False,
                close_bot_session=False,
            )
        )
        tasks = [
            polling,
            asyncio.create_task(
                panel.engine.supervise("auth" if api.offline else None)
            ),
            asyncio.create_task(panel.updates.watch()),
            asyncio.create_task(panel.engine.timer()),
            asyncio.create_task(panel.forum.monitor()),
            asyncio.create_task(panel.restart.wait()),
        ]
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
        if panel.restart.is_set() and not polling.done():
            await dispatcher.stop_polling()
        return panel.restart.is_set()
    finally:
        log("stopped")
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if panel:
            await panel.close_jobs()
            await panel.outbox.close()
            panel.login.clear()
            panel.editor.clear()
        try:
            await api.close()
        finally:
            if db:
                db.db.close()
            await asyncio.gather(
                *(client.session.close() for client in (bot, *helpers))
            )


def main():
    os.umask(0o077)
    mode = sys.argv[1] if len(sys.argv) > 1 else "run"
    if (
        mode in ("run", "setup")
        and sys.stdout.isatty()
        and not os.getenv("VEXEL_BANNER_SHOWN")
    ):
        from .banner import intro

        intro()
    configure()
    try:
        if mode == "approve":
            if len(sys.argv) != 4:
                raise SetupError("Укажите имя и контрольную сумму из сообщения бота.")
            approve(*sys.argv[2:])
            print("Плагин установлен. Включите его в разделе «Плагины».")
            return
        if mode not in ("run", "setup", "helpers", "check", "import", "cookies"):
            raise SetupError(
                "Команды запуска — run, setup, cookies, helpers, check, import, approve."
            )
        with lock():
            if mode == "cookies":
                change_cookies()
                return
            if mode == "helpers":
                if not (STATE / "config.json").exists():
                    raise SetupError(
                        "Сначала запустите настройку — bash start.sh setup или Start.bat setup."
                    )
                setup_helpers()
                return
            if mode == "setup" or not (STATE / "config.json").exists():
                if mode == "run" and os.getenv("VEXEL_SERVICE") == "1":
                    raise SetupError(
                        f"Настройка не завершена. Выполните {launch_command('setup')} в SSH-терминале."
                    )
                wizard()
                if mode == "setup":
                    print(
                        "Чтобы запустить бота, выполните bash start.sh или Start.bat."
                    )
                    return
            restart = asyncio.run(run(mode))
        if restart:
            os.environ["VEXEL_BANNER_SHOWN"] = "1"
            os.environ["VEXEL_RESTARTED"] = "1"
            os.execv(sys.executable, [sys.executable, "-m", "vexel", "run"])
    except KeyboardInterrupt:
        return
    except NetworkUnavailable as exc:
        sys.exit(str(exc))
    except (SetupError, PluginError, LoginError) as exc:
        configuration_error(str(exc))
    except EOFError:
        sys.exit("Ввод прерван. Запустите настройку снова в интерактивном терминале.")
    except AlreadyRunning:
        configuration_error(
            "Playerok Vexel уже запущен. Остановите его перед настройкой."
        )
    except BindingError:
        configuration_error(
            "База принадлежит другому владельцу или аккаунту. Проверьте ID и сессию. Для нового аккаунта укажите отдельный каталог VEXEL_HOME."
        )
    except Failure as exc:
        log("worker_failed", level=logging.ERROR, reason=str(exc))
        if str(exc) == "auth":
            sys.exit(
                "Playerok отклонил сессию. Обновите cookies через bash start.sh setup или Start.bat setup."
            )
        sys.exit(
            f"Playerok недоступен ({safe_reason(str(exc))}). Проверьте сессию и сеть."
        )
    except Exception as exc:  # noqa: BLE001 - never print raw exceptions containing credentials
        log("worker_failed", level=logging.ERROR)
        sys.exit(
            f"Playerok Vexel: {type(exc).__name__}. Проверьте настройки, права, подключение и привязку аккаунта."
        )


if __name__ == "__main__":
    main()

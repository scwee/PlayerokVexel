import asyncio
import logging
import os
import sys

from .bridge import Bridge, Failure
from .config import STATE, SetupError, load, wizard
from .store import Store


def lock():
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    file = (STATE / "instance.lock").open("a+b")
    if os.name == "nt":
        import msvcrt

        file.seek(0)
        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return file


async def run(mode):
    from aiogram import Bot, Dispatcher
    from aiogram.types import BotCommand

    from .panel import Panel

    cfg = load()
    api = Bridge()
    bot = Bot(cfg["token"])
    tasks = []
    db = None
    try:
        await api.open()
        db = Store(STATE / "panel.sqlite", cfg["owner"], api.account)
        if mode == "import":
            item, path = sys.argv[2:]
            await api.call("item", key=item)
            with open(path, encoding="utf-8-sig") as file:
                print("Добавлено:", db.put(item, file))
            return
        await bot.get_me()
        panel = Panel(bot, cfg["owner"], db, api)
        if mode == "check":
            print(
                "Telegram и Playerok доступны. Публикаций и отправки сообщений не было."
            )
            return
        dispatcher = Dispatcher()
        dispatcher.include_router(panel.router)
        commands = {
            "updates": "Обновления Vexel",
            "menu": "Панель продавца",
            "chats": "Чаты",
            "deals": "Сделки",
            "lots": "Лоты",
            "settings": "Автоматизация",
            "plugins": "Плагины",
            "status": "Профиль",
            "cancel": "Отменить ввод",
            "help": "Помощь",
        }
        await bot.set_my_commands(
            [BotCommand(command=c, description=d) for c, d in commands.items()]
        )
        print("Playerok Vexel запущен. Для управления откройте /menu.", flush=True)
        tasks = [
            asyncio.create_task(panel.engine.watch()),
            asyncio.create_task(panel.updates.watch()),
            asyncio.create_task(panel.engine.timer()),
            asyncio.create_task(
                dispatcher.start_polling(
                    bot,
                    allowed_updates=["message", "callback_query"],
                    handle_as_tasks=False,
                    close_bot_session=False,
                )
            ),
        ]
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await api.close()
        if db:
            db.db.close()
        await bot.session.close()


def main():
    os.umask(0o077)
    if sys.stdout.isatty() and not os.getenv("VEXEL_BANNER_SHOWN"):
        from .banner import intro

        intro()
    logging.disable(logging.CRITICAL)
    mode = sys.argv[1] if len(sys.argv) > 1 else "run"
    try:
        with lock():
            if mode == "setup" or not (STATE / "config.json").exists():
                wizard()
                if mode == "setup":
                    return
            if mode not in ("run", "check", "import"):
                raise ValueError()
            asyncio.run(run(mode))
    except KeyboardInterrupt:
        return
    except SetupError as exc:
        sys.exit(str(exc))
    except EOFError:
        sys.exit("Ввод прерван. Запустите настройку снова в интерактивном терминале.")
    except BlockingIOError:
        sys.exit("Playerok Vexel уже запущен. Остановите его перед настройкой.")
    except Failure as exc:
        if str(exc) == "auth":
            sys.exit(
                "Playerok отклонил сессию. Обновите cookies через bash start.sh setup или Start.bat setup."
            )
        sys.exit(f"Playerok недоступен ({exc}). Проверьте сессию и сеть.")
    except Exception as exc:
        sys.exit(
            f"Playerok Vexel: {type(exc).__name__}. Проверьте настройки, права, подключение и привязку аккаунта."
        )


if __name__ == "__main__":
    main()

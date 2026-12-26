"""Copy this file to state/plugins and enable it in the private bot menu."""


async def on_event(kind, body, notify):
    if kind == "DealProblem":
        await notify(
            "deals",
            "Обращение покупателя",
            "Проверьте сделку и ответьте в чате.",
            ("deal", body["id"]),
        )

# vexel: {"name":"Order Helper","permissions":["payments","messages","user","stock","notify","delivery"],"settings":{"api_key":{"label":"Ввести API-ключ","type":"secret"},"pause":{"label":"Ручная проверка","type":"toggle"},"word":{"label":"Слово для уведомления","type":"text"}}}
"""Sample. Use synthetic data. No external API or network access."""


def on_event(event, settings):
    if event.get("decision"):
        return "hold" if settings.get("pause") else "deliver"
    if event["kind"] == "Message":
        word = settings.get("word", "помощь")
        if word.casefold() in event["text"].casefold():
            return "notify"
    return "ok"

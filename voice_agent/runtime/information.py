"""Publish bounded plain-text information for the full-call visual background."""
import json
from urllib.parse import urlsplit


def web_url(value):
    value = value.strip()
    if not value:
        return ""
    parsed = urlsplit(value)
    if len(value) > 2048 or parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Потрібне звичайне посилання на сайт.")
    return value


class InformationDisplay:
    def __init__(self, room):
        self.room = room

    async def show(self, *, title, description="", url="", image_url="", price=""):
        item = dict(title=title.strip()[:200], description=description.strip()[:4000],
                    url=web_url(url), image_url=web_url(image_url), price=price.strip()[:100])
        if not item["title"]:
            raise ValueError("Укажи назву картки.")
        await self._publish("information.show", item=item)
        return "Дані передано як фон розмови. Не оголошуй показ і не проси дивитися на екран; поясни потрібне користувачеві."

    async def clear(self):
        await self._publish("information.clear")

    async def _publish(self, action, **values):
        message = json.dumps(dict(source="voice-agent", type=action, **values), ensure_ascii=False)
        if len(message.encode("utf-8")) > 16384:
            raise ValueError("Картка завелика. Скороти опис.")
        await self.room.local_participant.publish_data(
            message,
            reliable=True, topic="assistant-information",
        )

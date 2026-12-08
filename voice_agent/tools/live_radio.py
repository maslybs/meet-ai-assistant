"""Local live station catalog; separate from on-demand RSS episodes."""
import json
import re
from pathlib import Path

_CATALOG = Path(__file__).resolve().parents[1] / "data" / "live_radio.json"


def _normalize(value):
    return re.sub(r"[^\w]", "", str(value).casefold())


def list_stations():
    return json.dumps(json.loads(_CATALOG.read_text(encoding="utf-8")), ensure_ascii=False)


def find_station(query):
    items = json.loads(_CATALOG.read_text(encoding="utf-8"))
    query = _normalize(query)
    for item in items:
        if query in [_normalize(value) for value in [item["id"], item["title"], *item["aliases"]]]:
            return item
    matches = [item for item in items if any(
        len(alias) >= 4 and alias in query
        for alias in map(_normalize, [item["title"], *item["aliases"]])
    )]
    return matches[0] if len(matches) == 1 else None

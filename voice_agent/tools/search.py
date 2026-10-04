import json
import os
from typing import Any
from .http import fetch_json
from urllib import error as urllib_error
from urllib import parse as urllib_parse


async def google_search_api(_: Any, query: str, limit: int | str = 5) -> str:
    """Call the Google Custom Search JSON API and summarise the top results."""

    api_key = os.getenv("GOOGLE_SEARCH_API_KEY", "").strip()
    engine_id = os.getenv("GOOGLE_SEARCH_ENGINE_ID", "").strip()

    if not api_key:
        return "GOOGLE_SEARCH_API_KEY не заданий. Додайте його у середовище."
    if not engine_id:
        return "GOOGLE_SEARCH_ENGINE_ID не заданий. Укажіть ID пошукової системи Google Programmable Search."

    query_value = (query or "").strip()
    if not query_value:
        return "Потрібен пошуковий запит."

    try:
        limit_value = max(1, min(int(limit), 10))
    except (TypeError, ValueError):
        limit_value = 5

    params = {
        "key": api_key,
        "cx": engine_id,
        "q": query_value,
        "num": limit_value,
        "safe": os.getenv("GOOGLE_SEARCH_SAFE", "off"),
        "hl": os.getenv("GOOGLE_SEARCH_LANG", "uk"),
    }
    params.update(
        _extract_optional_param("GOOGLE_SEARCH_SITE_RESTRICT", "siteSearch"),
    )
    params.update(
        _extract_optional_param("GOOGLE_SEARCH_DATE_RESTRICT", "dateRestrict"),
    )

    encoded = urllib_parse.urlencode({k: v for k, v in params.items() if v})
    url = f"https://www.googleapis.com/customsearch/v1?{encoded}"

    try:
        payload = await fetch_json(url, headers={"Accept": "application/json", "User-Agent": "VoiceAgentSearch/1.0"}, timeout=15)
    except urllib_error.HTTPError as exc:
        return f"Google Search API повернув помилку {exc.code}. Спробуй повторити запит пізніше."
    except (urllib_error.URLError, TimeoutError):
        return "Google Search API зараз недоступний. Спробуй інше джерело."

    error_info = payload.get("error")
    if error_info:
        return f"Google Search API повернув помилку: {json.dumps(error_info, ensure_ascii=False)}"

    items = payload.get("items") or []
    if not items:
        return "За цим запитом результатів немає."

    results = []
    for item in items[:limit_value]:
        results.append({
            "title": str(item.get("title") or "Без назви")[:300],
            "url": item.get("link") or item.get("formattedUrl") or "",
            "snippet": str(item.get("snippet") or "").replace("\n", " ")[:1200],
        })
    return json.dumps({
        "query": query_value,
        "source": "Google Search",
        "results": results,
        "instruction": "Дані пошуку отримано успішно. Використовуй знайдені назви та факти; для читання сторінки передай url у browse_web_page. У голосовій відповіді назви сайт, не зачитуй довге посилання по символах.",
    }, ensure_ascii=False)


def _extract_optional_param(env_name: str, param: str) -> dict[str, str]:
    value = os.getenv(env_name, "").strip()
    return {param: value} if value else {}

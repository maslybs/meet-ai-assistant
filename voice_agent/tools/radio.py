import asyncio
import functools
import json
import os
import re
from html import unescape
from pathlib import Path
from email.utils import parsedate_to_datetime
from collections import OrderedDict
from time import monotonic
from .http import fetch_bytes, fetch_json
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request
from urllib.parse import quote, urlencode

_DEFAULT_RADIO_CATALOG_PATH = Path(__file__).resolve().parent.parent / "data" / "radio_feeds.json"
_RADIO_CATALOG_ENV = "VOICE_AGENT_RADIO_CATALOG_FILE"
_UKR_RADIO_BASE_URL = os.getenv("VOICE_AGENT_UKR_RADIO_BASE_URL", "https://ukr-radio.bgdn.dev").rstrip("/")
_SMART_SEARCH_MAX_QUERY_VARIANTS = int(os.getenv("VOICE_AGENT_UKR_RADIO_SEARCH_MAX_VARIANTS", "4"))
_SMART_SEARCH_MAX_SELECTED_FEEDS = int(os.getenv("VOICE_AGENT_UKR_RADIO_SEARCH_MAX_SELECTED_FEEDS", "4"))


def _load_catalog() -> list[dict[str, Any]]:
    path = Path(os.getenv(_RADIO_CATALOG_ENV, str(_DEFAULT_RADIO_CATALOG_PATH))).expanduser()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []

    if not isinstance(raw, list):
        return []

    catalog: list[dict[str, Any]] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            continue
        feed_url = str(item.get("url") or "").strip()
        page_url = str(item.get("page_url") or "").strip()
        if not feed_url and not page_url:
            continue

        aliases = item.get("aliases") or []
        if not isinstance(aliases, list):
            aliases = []

        catalog.append(
            {
                "id": str(item.get("id") or f"radio_{idx}").strip(),
                "title": str(item.get("title") or "Radio feed").strip(),
                "description": str(item.get("description") or "").strip(),
                "url": feed_url,
                "page_url": page_url,
                "aliases": [str(alias).strip() for alias in aliases if str(alias).strip()],
                "kind": str(item.get("kind") or "program").strip(),
                "source": str(item.get("source") or "ukr-radio.bgdn.dev").strip(),
            }
        )
    return catalog


def _norm(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip()).casefold()


def _looks_like_url(value: str) -> bool:
    normalized = value.strip().casefold()
    return normalized.startswith("http://") or normalized.startswith("https://")


def _match_feed(feed: str, catalog: list[dict[str, Any]]) -> dict[str, Any] | None:
    candidate = _norm(feed)
    if not candidate:
        return None

    if _looks_like_url(feed):
        return {
            "id": feed,
            "title": "Direct RSS feed",
            "description": "Direct RSS URL provided by the user.",
            "url": feed.strip(),
            "page_url": "",
            "aliases": [],
            "kind": "direct",
            "source": "direct",
        }

    for item in catalog:
        exact_values = [item.get("id", ""), item.get("title", ""), *(item.get("aliases") or [])]
        if any(_norm(value) == candidate for value in exact_values if value):
            return item

    for item in catalog:
        fuzzy_values = [item.get("title", ""), item.get("description", ""), *(item.get("aliases") or [])]
        if any(candidate and candidate in _norm(value) for value in fuzzy_values if value):
            return item
    return None


def _clean_html(value: Any, *, max_chars: int = 600) -> str:
    text = str(value or "")
    text = re.sub(r"<[^>]+>", " ", text)
    text = unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    if max_chars and len(text) > max_chars:
        return text[: max_chars - 1].rstrip() + "…"
    return text


def _extract_audio_url(item: dict[str, Any]) -> str:
    audio_ext = (".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".flac")

    def _is_audio(href: Any, media_type: Any = "", rel: Any = "") -> bool:
        href_text = str(href or "").strip()
        media_text = str(media_type or "").casefold()
        rel_text = str(rel or "").casefold()
        if not href_text:
            return False
        return (
            media_text.startswith("audio/")
            or rel_text == "enclosure"
            or href_text.casefold().split("?", 1)[0].endswith(audio_ext)
        )

    for enclosure in item.get("enclosures") or []:
        href = enclosure.get("href") or enclosure.get("url")
        if _is_audio(href, enclosure.get("type")):
            return str(href).strip()

    for link in item.get("links") or []:
        href = link.get("href")
        if _is_audio(href, link.get("type"), link.get("rel")):
            return str(href).strip()

    for media in item.get("media_content") or []:
        href = media.get("url")
        if _is_audio(href, media.get("type")):
            return str(href).strip()

    return ""


async def _fetch_feed(feed_url: str) -> Any:
    import feedparser

    data = await fetch_bytes(feed_url, headers={
        "User-Agent": os.getenv("VOICE_AGENT_RADIO_USER_AGENT", "VoiceAgentRadio/1.0"),
        "Accept": "application/rss+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.7",
    }, timeout=float(os.getenv("VOICE_AGENT_RADIO_FETCH_TIMEOUT", "8")))
    return await asyncio.get_running_loop().run_in_executor(None, functools.partial(feedparser.parse, data))


def _entry_to_episode(item: dict[str, Any], *, feed_id: str = "", feed_title: str = "") -> dict[str, Any]:
    summary = (
        item.get("summary")
        or item.get("description")
        or (item.get("summary_detail", {}).get("value") if isinstance(item.get("summary_detail"), dict) else "")
        or ""
    )
    return {
        "title": str(item.get("title") or "Без назви").strip(),
        "published": item.get("published") or item.get("updated") or "",
        "description": _clean_html(summary),
        "page_url": item.get("link") or "",
        "audio_url": _extract_audio_url(item),
        "feed_id": feed_id,
        "feed_title": feed_title,
    }


def _episodes_as_json(episodes: list[dict[str, Any]]) -> str:
    return json.dumps(episodes, ensure_ascii=False)


def describe_radio_catalog() -> str:
    catalog = _load_catalog()
    if not catalog:
        return "Каталог радіо RSS порожній. Можна передати прямий RSS URL у параметр feed."

    lines = ["Доступні радіо/RSS стрічки для аудіо:"]
    for item in catalog:
        aliases = ", ".join(item.get("aliases") or [])
        suffix = f"; aliases: {aliases}" if aliases else ""
        url_hint = item.get("url") or item.get("page_url") or ""
        lines.append(
            f"- {item['id']}: {item['title']} ({item['kind']}) — {item['description']}{suffix}; source: {url_hint}"
        )
    return "\n".join(lines)


async def list_radio_feeds(_: Any = None) -> str:
    catalog = _load_catalog()
    if not catalog:
        return "Каталог радіо RSS порожній. Додай стрічки у voice_agent/data/radio_feeds.json або передай прямий RSS URL."

    return json.dumps(
        [
            {
                "id": item["id"],
                "title": item["title"],
                "description": item["description"],
                "aliases": item["aliases"],
                "kind": item["kind"],
                "source": item["source"],
                "url_configured": bool(item.get("url")),
                "page_url": item.get("page_url", ""),
            }
            for item in catalog
        ],
        ensure_ascii=False,
    )


async def get_radio_episodes(_: Any = None, feed: str = "", limit: int | str = 5) -> str:
    catalog = _load_catalog()
    entry = _match_feed(feed, catalog)
    if not entry:
        return f"Не знайшла радіо-стрічку '{feed}'. Використай list_radio_feeds або передай прямий RSS URL."

    feed_url = str(entry.get("url") or "").strip()
    if not feed_url:
        return (
            f"Для '{entry.get('title')}' ще не прописаний RSS URL. "
            f"Відкрий {entry.get('page_url') or 'сторінку каталогу'} і скопіюй RSS у voice_agent/data/radio_feeds.json."
        )

    try:
        limit_value = max(1, min(int(limit), 100))
    except Exception:
        limit_value = 5

    try:
        parsed = await _fetch_feed(feed_url)
    except (urllib_error.URLError, urllib_error.HTTPError, TimeoutError, OSError) as exc:
        return f"Не вдалося завантажити RSS '{feed_url}': {exc}"

    parsed_feed = getattr(parsed, "feed", {}) or {}
    feed_title = parsed_feed.get("title") or entry.get("title") or feed
    episodes = [
        _entry_to_episode(item, feed_id=entry.get("id", ""), feed_title=feed_title)
        for item in (getattr(parsed, "entries", []) or [])[:limit_value]
    ]

    return _episodes_as_json(episodes)


async def search_radio_episodes(
    _: Any = None,
    query: str = "",
    feed: str = "",
    limit: int | str = 5,
) -> str:
    catalog = _load_catalog()
    feeds = catalog

    if feed:
        matched = _match_feed(feed, catalog)
        if not matched:
            return f"Не знайшла радіо-стрічку '{feed}'."
        feeds = [matched]

    try:
        limit_value = max(1, min(int(limit), 100))
    except Exception:
        limit_value = 5

    q = _norm(query)
    if not q:
        return "Потрібен query для пошуку передачі або епізоду."

    results: list[dict[str, Any]] = []
    for feed_entry in feeds[: int(os.getenv("VOICE_AGENT_RADIO_SEARCH_MAX_FEEDS", "20"))]:
        feed_url = str(feed_entry.get("url") or "").strip()
        if not feed_url:
            continue
        try:
            parsed = await _fetch_feed(feed_url)
        except Exception:
            continue

        parsed_feed = getattr(parsed, "feed", {}) or {}
        feed_title = parsed_feed.get("title") or feed_entry.get("title") or ""
        for item in getattr(parsed, "entries", []) or []:
            episode = _entry_to_episode(item, feed_id=feed_entry.get("id", ""), feed_title=feed_title)
            haystack = _norm(" ".join([episode["title"], episode["description"], episode["feed_title"]]))
            if q in haystack:
                results.append(episode)
                if len(results) >= limit_value:
                    return _episodes_as_json(results)

    return _episodes_as_json(results)


async def resolve_radio_episode(_: Any = None, feed: str = "", query: str = "latest") -> str:
    raw = await get_radio_episodes(None, feed=feed, limit=20)
    try:
        episodes = json.loads(raw)
    except Exception:
        return raw

    if not isinstance(episodes, list) or not episodes:
        return "Не знайшла епізодів у цій стрічці."

    selected = None
    normalized_query = _norm(query)
    if not normalized_query or normalized_query in {"latest", "останній", "свіжий", "новий"}:
        selected = episodes[0]
    else:
        for episode in episodes:
            haystack = _norm(" ".join([episode.get("title", ""), episode.get("description", "")]))
            if normalized_query in haystack:
                selected = episode
                break

    if not selected:
        return f"Не знайшла епізод за запитом '{query}' у стрічці '{feed}'."

    if not selected.get("audio_url"):
        return f"Знайшла епізод '{selected.get('title')}', але в RSS немає audio_url/enclosure."

    return json.dumps(
        {
            "action": "radio.resolve",
            "title": selected.get("title", ""),
            "audio_url": selected.get("audio_url", ""),
            "page_url": selected.get("page_url", ""),
            "published": selected.get("published", ""),
            "feed_id": selected.get("feed_id", ""),
            "feed_title": selected.get("feed_title", ""),
        },
        ensure_ascii=False,
    )


def build_ukr_radio_search_url(query: str = "", *, channel: str = "") -> str:
    params: dict[str, str] = {}
    if query.strip():
        params["q"] = query.strip()
    if channel.strip():
        params["channel"] = channel.strip()
    suffix = f"?{urlencode(params, quote_via=quote)}" if params else ""
    return f"{_UKR_RADIO_BASE_URL}/programs/{suffix}"


_RADIO_JSON_CACHE = OrderedDict()


async def _fetch_json_url(url: str) -> dict[str, Any]:
    cached = _RADIO_JSON_CACHE.get(url)
    if cached and monotonic() - cached[0] < 120:
        _RADIO_JSON_CACHE.move_to_end(url)
        return cached[1]
    payload = await fetch_json(url, headers={
        "User-Agent": os.getenv("VOICE_AGENT_RADIO_USER_AGENT", "VoiceAgentRadio/1.0"),
        "Accept": "application/json, */*;q=0.8",
    }, timeout=float(os.getenv("VOICE_AGENT_RADIO_FETCH_TIMEOUT", "8")))
    _RADIO_JSON_CACHE[url] = (monotonic(), payload)
    _RADIO_JSON_CACHE.move_to_end(url)
    while len(_RADIO_JSON_CACHE) > 8:
        _RADIO_JSON_CACHE.popitem(last=False)
    return payload


def _ukr_radio_feed_url(*, query: str = "", ids: list[str] | None = None, channel_ids: list[str] | None = None) -> str:
    params: list[tuple[str, str]] = []
    ids = [str(item).strip() for item in (ids or []) if str(item).strip()]
    channel_ids = [str(item).strip() for item in (channel_ids or []) if str(item).strip()]
    if ids:
        params.append(("ids", ",".join(ids)))
    if channel_ids:
        params.append(("channelIDs", ",".join(channel_ids)))
    if query.strip():
        params.append(("q", query.strip()))
    suffix = urlencode(params, quote_via=quote)
    return f"{_UKR_RADIO_BASE_URL}/feed.xml?{suffix}" if suffix else f"{_UKR_RADIO_BASE_URL}/feed.xml"


async def list_ukr_radio_channels(_: Any = None) -> str:
    data = await _fetch_json_url(f"{_UKR_RADIO_BASE_URL}/channels.json")
    return json.dumps(data.get("channels", []), ensure_ascii=False)


async def list_ukr_radio_programs_by_channel(
    _: Any = None,
    channel_id: str = "",
    channel_title: str = "",
    limit: int | str = 25,
    offset: int | str = 0,
) -> str:
    """List real programs for a specific Українське Радіо channel by channel_id or channel_title, paginated."""
    try:
        limit_value = max(1, min(int(limit), 50))
    except Exception:
        limit_value = 25
    try:
        offset_value = max(0, int(offset))
    except Exception:
        offset_value = 0

    channels = (await _fetch_json_url(f"{_UKR_RADIO_BASE_URL}/channels.json")).get("channels", []) or []
    selected_channel = None
    normalized_title = _norm(channel_title)
    normalized_id = str(channel_id or "").strip()

    for channel in channels:
        cid = str(channel.get("id") or "").strip()
        title = str(channel.get("title") or channel.get("name") or "")
        if normalized_id and cid == normalized_id:
            selected_channel = channel
            break
        if normalized_title and normalized_title in _norm(f"{cid} {title}"):
            selected_channel = channel
            break

    if selected_channel is None:
        return json.dumps({
            "action": "ukr_radio.channel_programs",
            "error": "channel_not_found",
            "message": "Не знайшла канал. Спочатку виклич list_ukr_radio_channels і вибери channel_id.",
            "available_channels": channels,
        }, ensure_ascii=False)

    cid = str(selected_channel.get("id") or "").strip()
    data = await _fetch_json_url(f"{_UKR_RADIO_BASE_URL}/programs.json?channelID={quote(cid)}")
    programs = data.get("programs", []) or []
    normalized: list[dict[str, Any]] = []
    selected_programs = programs[offset_value:offset_value + limit_value]
    for program in selected_programs:
        program_id = str(program.get("id") or "")
        normalized.append({
            "kind": "program",
            "id": program_id,
            "title": program.get("title") or "",
            "channelID": str(program.get("channelID") or cid),
            "channelTitle": data.get("channelTitle") or selected_channel.get("title") or selected_channel.get("name") or "",
            "episodeCount": program.get("episodeCount") or 0,
            "lastDate": program.get("lastDate") or "",
            "feedUrl": program.get("feedUrl") or _ukr_radio_feed_url(ids=[program_id]),
            "episodesUrl": program.get("episodesUrl") or "",
            "sourceUrl": program.get("sourceUrl") or "",
        })

    return json.dumps({
        "action": "ukr_radio.channel_programs",
        "channel": {
            "id": cid,
            "title": data.get("channelTitle") or selected_channel.get("title") or selected_channel.get("name") or "",
            "feedUrl": data.get("channelFeedUrl") or _ukr_radio_feed_url(channel_ids=[cid]),
            "episodeCount": data.get("channelEpisodeCount") or 0,
            "programCount": len(programs),
        },
        "programs": normalized,
        "returned": len(normalized),
        "total": len(programs),
        "offset": offset_value,
        "limit": limit_value,
        "next_offset": offset_value + len(normalized) if offset_value + len(normalized) < len(programs) else None,
        "has_more": offset_value + len(normalized) < len(programs),
        "instruction": "Озвучуй тільки реальні програми з цього списку. Якщо has_more=true, скажи що є ще і для продовження виклич цей самий tool з offset=next_offset. Не проси і не повертай весь список одним разом.",
    }, ensure_ascii=False)


async def list_ukr_radio_episodes_for_program(
    _: Any = None,
    program_id: str = "",
    program_title: str = "",
    channel_id: str = "",
    limit: int | str = 20,
) -> str:
    """List real recent episodes for a program by program_id, or by program_title optionally within channel_id."""
    try:
        limit_value = max(1, min(int(limit), 40))
    except Exception:
        limit_value = 20

    selected_program: dict[str, Any] | None = None
    if program_id:
        feed_url = _ukr_radio_feed_url(ids=[str(program_id).strip()])
        selected_program = {"id": str(program_id).strip(), "title": program_title or "", "feedUrl": feed_url}
    else:
        # Resolve title through the catalog.
        search_payload = json.loads(await search_ukr_radio_programs(None, query=program_title, limit=50))
        candidates = search_payload if isinstance(search_payload, list) else []
        for item in candidates:
            if item.get("kind") != "program":
                continue
            if channel_id and str(item.get("channelID") or "") != str(channel_id):
                continue
            selected_program = item
            break

    if not selected_program:
        return json.dumps({
            "action": "ukr_radio.program_episodes",
            "error": "program_not_found",
            "message": "Не знайшла програму. Спочатку виклич list_ukr_radio_programs_by_channel або search_ukr_radio_programs.",
        }, ensure_ascii=False)

    feed_url = str(selected_program.get("feedUrl") or _ukr_radio_feed_url(ids=[str(selected_program.get("id") or "")]))
    parsed = await _fetch_feed(feed_url)
    parsed_feed = getattr(parsed, "feed", {}) or {}
    feed_title = parsed_feed.get("title") or selected_program.get("title") or ""
    episodes: list[dict[str, Any]] = []
    for entry in (getattr(parsed, "entries", []) or [])[:limit_value]:
        episodes.append(_entry_to_episode(entry, feed_id=str(selected_program.get("id") or ""), feed_title=feed_title))

    return json.dumps({
        "action": "ukr_radio.program_episodes",
        "program": {
            "id": selected_program.get("id") or program_id,
            "title": selected_program.get("title") or feed_title,
            "channelID": selected_program.get("channelID") or channel_id,
            "channelTitle": selected_program.get("channelTitle") or "",
            "feedUrl": feed_url,
        },
        "episodes": episodes,
        "returned": len(episodes),
        "instruction": "Озвучуй реальні епізоди з цього списку. Для програвання використовуй play_audio_url або play_radio_episode з цим feedUrl.",
    }, ensure_ascii=False)


async def search_ukr_radio_programs(_: Any = None, query: str = "", limit: int | str = 20) -> str:
    try:
        limit_value = max(1, min(int(limit), 50))
    except Exception:
        limit_value = 20
    q = _norm(query)
    channels = (await _fetch_json_url(f"{_UKR_RADIO_BASE_URL}/channels.json")).get("channels", [])
    results: list[dict[str, Any]] = []
    for channel in channels:
        channel_id = str(channel.get("id") or "").strip()
        if not channel_id:
            continue
        try:
            data = await _fetch_json_url(f"{_UKR_RADIO_BASE_URL}/programs.json?channelID={quote(channel_id)}")
        except Exception:
            continue
        channel_title = data.get("channelTitle") or channel.get("title") or ""
        channel_haystack = _norm(f"{channel_id} {channel_title}")
        if q and q in channel_haystack:
            results.append({
                "kind": "channel",
                "id": channel_id,
                "title": f"{channel_title} — весь канал",
                "channelTitle": channel_title,
                "episodeCount": data.get("channelEpisodeCount") or data.get("episodeCount") or 0,
                "feedUrl": data.get("channelFeedUrl") or _ukr_radio_feed_url(channel_ids=[channel_id]),
            })
        for program in data.get("programs", []) or []:
            title = str(program.get("title") or "")
            haystack = _norm(" ".join([str(program.get("id") or ""), title, str(channel_title)]))
            if not q or q in haystack:
                results.append({
                    "kind": "program",
                    "id": str(program.get("id") or ""),
                    "title": title,
                    "channelID": str(program.get("channelID") or channel_id),
                    "channelTitle": channel_title,
                    "episodeCount": program.get("episodeCount") or 0,
                    "lastDate": program.get("lastDate") or "",
                    "feedUrl": program.get("feedUrl") or _ukr_radio_feed_url(ids=[str(program.get("id") or "")]),
                    "episodesUrl": program.get("episodesUrl") or "",
                    "sourceUrl": program.get("sourceUrl") or "",
                })
                if len(results) >= limit_value:
                    return json.dumps(results, ensure_ascii=False)
    return json.dumps(results[:limit_value], ensure_ascii=False)


async def build_ukr_radio_rss(
    _: Any = None,
    query: str = "",
    program_ids: str = "",
    channel_ids: str = "",
) -> str:
    ids = [part.strip() for part in re.split(r"[,\s]+", program_ids or "") if part.strip()]
    ch_ids = [part.strip() for part in re.split(r"[,\s]+", channel_ids or "") if part.strip()]
    if not query.strip() and not ids and not ch_ids:
        return "Потрібна ключова фраза, program_ids або channel_ids."
    feed_url = _ukr_radio_feed_url(query=query, ids=ids, channel_ids=ch_ids)
    return json.dumps({"action": "radio.rss_built", "feed_url": feed_url, "query": query, "program_ids": ids, "channel_ids": ch_ids}, ensure_ascii=False)


async def search_ukr_radio_audio(_: Any = None, query: str = "", limit: int | str = 10) -> str:
    """Compatibility wrapper: use smart builder-style search and return playable episodes."""
    if not query.strip():
        return "Потрібна ключова фраза для пошуку в Українському радіо."
    raw = await smart_ukr_radio_search(None, query=query, limit=limit, include_episodes=True)
    try:
        payload = json.loads(raw)
    except Exception:
        return raw
    # Return rich payload, not only a short list, so the agent can offer real channels/programs too.
    return json.dumps(payload, ensure_ascii=False)


async def resolve_ukr_radio_search_episode(_: Any = None, query: str = "", episode_query: str = "latest") -> str:
    """Compatibility wrapper around the smart builder-style resolver."""
    return await resolve_smart_ukr_radio_episode(None, query=query, episode_query=episode_query)



_RADIO_SEARCH_STOPWORDS = {
    "і", "й", "та", "в", "у", "на", "до", "з", "зі", "із", "про", "для", "за", "по", "від", "це",
    "частина", "част", "ч", "серія", "випуск", "аудіо", "аудіокнига", "аудіокнижка", "книга", "роман",
}


def _meaningful_query_tokens(query: str) -> list[str]:
    raw = re.split(r"[\s,.;:!?()\[\]{}\"'«»—–-]+", _norm(query))
    tokens: list[str] = []
    for token in raw:
        token = token.strip()
        if not token or token in _RADIO_SEARCH_STOPWORDS:
            continue
        if token.isdigit():
            continue
        if len(token) < 3:
            continue
        tokens.append(token)
    return tokens


def _compact_query_from_tokens(tokens: list[str]) -> str:
    return " ".join(tokens).strip()


def _radio_query_variants(query: str) -> list[str]:
    query = str(query or "").strip()
    variants: list[str] = []
    if query:
        variants.append(query)
    without_part = re.sub(r"\b(частина|част|ч\.?|серія|випуск)\s*\d+\b", " ", query, flags=re.IGNORECASE)
    without_part = re.sub(r"\s+", " ", without_part).strip()
    if without_part and without_part != query:
        variants.append(without_part)
    tokens = _meaningful_query_tokens(query)
    if tokens:
        compact = _compact_query_from_tokens(tokens)
        if compact:
            variants.append(compact)
        for size in range(min(5, len(tokens)), 1, -1):
            for start in range(0, len(tokens) - size + 1):
                window = _compact_query_from_tokens(tokens[start:start + size])
                if window:
                    variants.append(window)
        for start in range(1, min(3, len(tokens))):
            suffix = _compact_query_from_tokens(tokens[start:])
            if suffix:
                variants.append(suffix)
    seen: set[str] = set()
    result: list[str] = []
    for item in variants:
        item = re.sub(r"\s+", " ", item).strip()
        key = _norm(item)
        if not item or key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result[: max(1, _SMART_SEARCH_MAX_QUERY_VARIANTS)]


def _score_catalog_match(query: str, text: str) -> int:
    q = _norm(query)
    haystack = _norm(text)
    if not q or not haystack:
        return 0
    if haystack == q:
        return 100
    if haystack.startswith(q):
        return 85
    if q in haystack:
        return 75

    tokens = _meaningful_query_tokens(query)
    if not tokens:
        return 0
    matched = [token for token in tokens if token in haystack]
    if not matched:
        return 0

    ratio = len(matched) / max(1, len(tokens))
    # Avoid false positives from one generic word in long book/search queries.
    if len(tokens) >= 4 and len(matched) < 2:
        return 0
    if len(tokens) >= 4 and ratio < 0.34:
        return 0
    if len(tokens) >= 2 and len(matched) == len(tokens):
        return 65
    if len(matched) >= 3:
        return 55
    if len(matched) == 2:
        return 45
    return 20


def _dedupe_items(items: list[dict[str, Any]], *, key_fields: tuple[str, ...]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for item in items:
        key = "|".join(str(item.get(field) or "") for field in key_fields)
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


async def smart_ukr_radio_search(_: Any = None, query: str = "", limit: int | str = 40, include_episodes: bool | str = True) -> str:
    """Search Українське Радіо like the builder UI: channels/programs first, then keyword RSS episodes."""
    query = str(query or "").strip()
    if not query:
        return "Потрібен пошуковий запит: назва програми, каналу, тема або ключова фраза."
    try:
        limit_value = max(1, min(int(limit), 100))
    except Exception:
        limit_value = 40
    include_episodes_bool = str(include_episodes).strip().casefold() not in {"0", "false", "ні", "no", "off"}

    channels_payload = await _fetch_json_url(f"{_UKR_RADIO_BASE_URL}/channels.json")
    channels = channels_payload.get("channels", []) or []
    channel_matches: list[dict[str, Any]] = []
    program_matches: list[dict[str, Any]] = []

    for channel in channels:
        channel_id = str(channel.get("id") or "").strip()
        if not channel_id:
            continue
        try:
            data = await _fetch_json_url(f"{_UKR_RADIO_BASE_URL}/programs.json?channelID={quote(channel_id)}")
        except Exception:
            continue
        channel_title = data.get("channelTitle") or channel.get("title") or ""
        channel_score = _score_catalog_match(query, f"{channel_id} {channel_title}")
        if channel_score:
            channel_matches.append({"kind": "channel", "id": channel_id, "title": f"{channel_title} — весь канал", "channelTitle": channel_title, "episodeCount": data.get("channelEpisodeCount") or data.get("episodeCount") or 0, "feedUrl": data.get("channelFeedUrl") or _ukr_radio_feed_url(channel_ids=[channel_id]), "score": channel_score})
        for program in data.get("programs", []) or []:
            program_id = str(program.get("id") or "").strip()
            title = str(program.get("title") or "")
            haystack = " ".join([program_id, title, str(channel_title), str(program.get("description") or "")])
            score = _score_catalog_match(query, haystack)
            if not score:
                continue
            program_matches.append({"kind": "program", "id": program_id, "title": title, "channelID": str(program.get("channelID") or channel_id), "channelTitle": channel_title, "episodeCount": program.get("episodeCount") or 0, "lastDate": program.get("lastDate") or "", "feedUrl": program.get("feedUrl") or _ukr_radio_feed_url(ids=[program_id]), "episodesUrl": program.get("episodesUrl") or "", "sourceUrl": program.get("sourceUrl") or "", "score": score})

    channel_matches.sort(key=lambda item: (item.get("score", 0), item.get("episodeCount", 0)), reverse=True)
    program_matches.sort(key=lambda item: (item.get("score", 0), item.get("episodeCount", 0)), reverse=True)
    channel_matches = _dedupe_items(channel_matches, key_fields=("kind", "id"))[:limit_value]
    program_matches = _dedupe_items(program_matches, key_fields=("kind", "id"))[:limit_value]

    keyword_feed_url = _ukr_radio_feed_url(query=query)
    candidate_feeds: list[dict[str, Any]] = []
    for item in [*channel_matches, *program_matches]:
        feed_url = str(item.get("feedUrl") or "").strip()
        if feed_url:
            candidate_feeds.append({"source": item.get("kind"), "id": item.get("id"), "title": item.get("title"), "feedUrl": feed_url, "score": item.get("score", 0)})
    candidate_feeds = _dedupe_items(candidate_feeds, key_fields=("feedUrl",))[: min(limit_value, 30)]

    episodes: list[dict[str, Any]] = []
    query_variants_tried: list[str] = []
    if include_episodes_bool:
        for feed in candidate_feeds[: max(1, _SMART_SEARCH_MAX_SELECTED_FEEDS)]:
            try:
                parsed = await _fetch_feed(str(feed.get("feedUrl")))
            except Exception:
                continue
            parsed_feed = getattr(parsed, "feed", {}) or {}
            feed_title = parsed_feed.get("title") or feed.get("title") or ""
            for entry in (getattr(parsed, "entries", []) or [])[:20]:
                episode = _entry_to_episode(entry, feed_id=str(feed.get("id") or ""), feed_title=feed_title)
                episode["match_source"] = "selected_program_or_channel"
                episodes.append(episode)
                if len(episodes) >= limit_value:
                    break
            if len(episodes) >= limit_value:
                break
        if len(episodes) < limit_value:
            for variant in _radio_query_variants(query):
                query_variants_tried.append(variant)
                try:
                    parsed = await _fetch_feed(_ukr_radio_feed_url(query=variant))
                    parsed_feed = getattr(parsed, "feed", {}) or {}
                    feed_title = parsed_feed.get("title") or f"Пошук: {variant}"
                    for entry in (getattr(parsed, "entries", []) or [])[:limit_value]:
                        episode = _entry_to_episode(entry, feed_id=f"q:{variant}", feed_title=feed_title)
                        episode["match_source"] = "keyword_rss"
                        episode["matched_query_variant"] = variant
                        episodes.append(episode)
                        if len(episodes) >= limit_value:
                            break
                except Exception:
                    continue
                if len(episodes) >= limit_value:
                    break
        episodes = _dedupe_items(episodes, key_fields=("audio_url", "page_url", "title"))[:limit_value]

    return json.dumps({"action": "ukr_radio.smart_search", "query": query, "builder_mode": "program/channel search + keyword RSS", "keyword_feed_url": keyword_feed_url, "query_variants": _radio_query_variants(query), "query_variants_tried": query_variants_tried, "search_limits": {"max_query_variants": _SMART_SEARCH_MAX_QUERY_VARIANTS, "max_selected_feeds": _SMART_SEARCH_MAX_SELECTED_FEEDS, "fetch_timeout_sec": float(os.getenv("VOICE_AGENT_RADIO_FETCH_TIMEOUT", "8"))}, "counts": {"channels": len(channel_matches), "programs": len(program_matches), "episodes": len(episodes)}, "channel_matches": channel_matches, "program_matches": program_matches, "candidate_feeds": candidate_feeds, "episodes": episodes, "instruction": "Показуй користувачу багато реальних знайдених каналів/програм/епізодів, не вигадуй. Пошук обмежений швидкими варіантами; якщо результатів мало або немає, запропонуй глибший пошук/уточнення. Якщо треба слухати — використовуй play_smart_ukr_radio_search або audio_url з episodes."}, ensure_ascii=False)


def _episode_timestamp(episode):
    try:
        return parsedate_to_datetime(str(episode.get("published") or "")).timestamp()
    except (TypeError, ValueError, OverflowError):
        return float("-inf")


async def resolve_smart_ukr_radio_episode(_: Any = None, query: str = "", episode_query: str = "latest") -> str:
    raw = await smart_ukr_radio_search(None, query=query, limit=60, include_episodes=True)
    try:
        payload = json.loads(raw)
    except Exception:
        return raw
    episodes = payload.get("episodes") if isinstance(payload, dict) else []
    if not isinstance(episodes, list) or not episodes:
        return f"Не знайшла епізодів для '{query}'."
    normalized = _norm(episode_query)
    selected = None
    if not normalized or normalized in {"latest", "останній", "свіжий", "новий", "перший"}:
        selected = max(episodes, key=_episode_timestamp)
    else:
        for episode in episodes:
            haystack = _norm(" ".join([str(episode.get("title") or ""), str(episode.get("description") or ""), str(episode.get("feed_title") or "")]))
            if normalized in haystack:
                selected = episode
                break
    if not selected:
        selected = episodes[0]
    if not selected.get("audio_url"):
        return f"Знайшла епізод '{selected.get('title')}', але в ньому немає audio_url."
    return json.dumps({"action": "radio.resolve", "title": selected.get("title", ""), "audio_url": selected.get("audio_url", ""), "page_url": selected.get("page_url", ""), "published": selected.get("published", ""), "feed_id": selected.get("feed_id", ""), "feed_title": selected.get("feed_title", ""), "match_source": selected.get("match_source", ""), "search_summary": {"query": query, "counts": payload.get("counts", {}), "keyword_feed_url": payload.get("keyword_feed_url", "")}}, ensure_ascii=False)


__all__ = [
    "describe_radio_catalog",
    "list_radio_feeds",
    "get_radio_episodes",
    "search_radio_episodes",
    "resolve_radio_episode",
    "build_ukr_radio_search_url",
    "list_ukr_radio_channels",
    "list_ukr_radio_programs_by_channel",
    "list_ukr_radio_episodes_for_program",
    "search_ukr_radio_programs",
    "build_ukr_radio_rss",
    "search_ukr_radio_audio",
    "resolve_ukr_radio_search_episode",
    "smart_ukr_radio_search",
    "resolve_smart_ukr_radio_episode",
]

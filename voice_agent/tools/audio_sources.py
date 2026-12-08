"""Discover bounded, publicly reachable audio sources without downloading a stream."""
import asyncio
from html import unescape
from html.parser import HTMLParser
import ipaddress
import json
import re
import socket
import time
from urllib import request
from urllib.parse import urljoin, urlsplit

from .http import run_blocking_request

_AUDIO_PATH = re.compile(r"\.(?:mp3|aac|ogg|opus|wav|m4a|m3u8?|pls)(?:[?#]|$)", re.I)


def public_url(url):
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or len(url) > 4096:
        raise ValueError("Потрібне відкрите посилання на радіо або аудіо.")
    addresses = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(row[4][0]).is_global for row in addresses):
        raise ValueError("Локальні адреси не є джерелами радіо.")
    return url


class SafeRedirect(request.HTTPRedirectHandler):
    max_redirections = 4

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class MediaLinks(HTMLParser):
    def __init__(self, base):
        super().__init__()
        self.base, self.links = base, []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        link = values.get("src") if tag in {"audio", "source"} else values.get("href") if tag == "a" else None
        if link and (tag in {"audio", "source"} or _AUDIO_PATH.search(link)):
            self.links.append(urljoin(self.base, link))


def inspect_resource(url, timeout=8):
    public_url(url)
    req = request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Icy-MetaData": "0"})
    with request.build_opener(SafeRedirect()).open(req, timeout=timeout) as response:
        final = public_url(response.geturl())
        mime = response.headers.get_content_type()
        playlist = mime in {"audio/x-mpegurl", "audio/mpegurl", "audio/x-scpls", "application/x-scpls"} or urlsplit(final).path.lower().endswith((".m3u", ".pls"))
        if (mime.startswith("audio/") and not playlist) or mime in {"application/vnd.apple.mpegurl", "application/x-mpegurl"}:
            return dict(audio_url=final, content_type=mime)
        # A media stream is never read to completion. Only pages and playlists are inspected.
        if not playlist and mime not in {"text/html", "application/xhtml+xml", "text/plain"}:
            return dict(links=[])
        text = response.read(256 * 1024).decode("utf-8", errors="replace")
        if "#EXT-X-" in text and (playlist or urlsplit(final).path.endswith(".m3u8")):
            return dict(audio_url=final, content_type="application/vnd.apple.mpegurl")
        if playlist or text.lstrip().startswith(("#EXTM3U", "[playlist]")):
            links = [urljoin(final, re.sub(r"^File\d+\s*=\s*", "", line, flags=re.I).strip())
                     for line in text.splitlines() if re.match(r"^(?:https?://|File\d+\s*=|/)", line.strip(), re.I)]
        else:
            parser = MediaLinks(final)
            parser.feed(text)
            links = parser.links
            links += re.findall(r'(?:stream_?url|audio_?url|stream)\s*["\x27]?\s*[:=]\s*["\x27](https?://[^"\x27<>\s]+)', text, re.I)
        return dict(links=list(dict.fromkeys(unescape(link) for link in links))[:6])


async def find_audio_source(url):
    pending, seen = [(url.strip(), 0)], set()
    deadline = time.monotonic() + 28
    while pending and len(seen) < 6 and time.monotonic() < deadline:
        current, depth = pending.pop(0)
        if current in seen:
            continue
        seen.add(current)
        try:
            result = await asyncio.wait_for(run_blocking_request(lambda target=current: inspect_resource(target), timeout=8), timeout=max(0.1, deadline-time.monotonic()))
        except (OSError, ValueError, asyncio.TimeoutError):
            continue
        if result.get("audio_url"):
            return json.dumps(dict(source_url=url, **result, instruction="Передай audio_url у play_audio_url, щоб почати відтворення."), ensure_ascii=False)
        if depth < 2:
            pending.extend((link, depth + 1) for link in result.get("links", []) if link not in seen)
    return json.dumps(dict(source_url=url, audio_url=None, message="Відкритий потік не знайдено. Перевір іншу сторінку або посилання на плеєр радіостанції."), ensure_ascii=False)

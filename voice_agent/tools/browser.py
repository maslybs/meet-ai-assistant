import asyncio
import json
import logging
import os
import random
import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Optional
from urllib.parse import urlparse
from urllib import request as urllib_request
from urllib import error as urllib_error

from ..browser_pool import BrowserContextConfig, ProxyConfig, get_browser_pool


_BROWSER_LOGGER = logging.getLogger("voice-agent.browser")

# Jina Reader configuration
_JINA_BASE_URL = "https://r.jina.ai/"
_JINA_TIMEOUT = 12
_JINA_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="voice-reader")
_BROWSE_LOCK = asyncio.Lock()


async def browse_web_page(
    _: Any,
    url: str,
    wait: Any = "",
    max_chars: int | str = 0,
) -> str:
    """Bound both simultaneous fetches and the total time spent on one page."""
    queue_timeout = _resolve_int(
        os.getenv("VOICE_AGENT_BROWSER_QUEUE_TIMEOUT_SECONDS"), 20, 1, 60
    )
    total_timeout = _resolve_int(
        os.getenv("VOICE_AGENT_BROWSER_TOTAL_TIMEOUT_SECONDS"), 35, 5, 90
    )
    try:
        await asyncio.wait_for(_BROWSE_LOCK.acquire(), timeout=queue_timeout)
    except asyncio.TimeoutError:
        _BROWSER_LOGGER.warning("Browser fetch queue timeout for %s", url)
        return "Браузер ще читає попередню сторінку. Спробуйте трохи пізніше."
    started = time.monotonic()
    try:
        return await asyncio.wait_for(
            _browse_web_page_once(_, url, wait, max_chars), timeout=total_timeout
        )
    except asyncio.TimeoutError:
        _BROWSER_LOGGER.warning("Total page fetch timeout for %s", url)
        return "Сторінка не відповіла вчасно. Спробуйте іншу адресу або повторіть пізніше."
    finally:
        _BROWSE_LOCK.release()
        _BROWSER_LOGGER.info("Page fetch completed in %.2fs: %s", time.monotonic() - started, url)


async def _browse_web_page_once(
    _: Any, url: str, wait: Any, max_chars: int | str
) -> str:
    """
    Fetch textual content from a web page.
    
    Uses Jina Reader as the primary method to avoid launching Chromium.
    Falls back to Playwright if Jina fails or is disabled.
    
    Returns Markdown content with links preserved for navigation.
    """
    _BROWSER_LOGGER.info("=" * 60)
    _BROWSER_LOGGER.info("BROWSE_WEB_PAGE CALLED")
    _BROWSER_LOGGER.info("URL parameter: %s", url)
    _BROWSER_LOGGER.info("=" * 60)
    
    url_value = (url or "").strip()
    if not url_value:
        url_value = os.getenv("VOICE_AGENT_BROWSER_HOME", "").strip()
    if not url_value:
        _BROWSER_LOGGER.warning("No URL provided and VOICE_AGENT_BROWSER_HOME not set")
        return "Будь ласка, надайте URL сторінки або встановіть VOICE_AGENT_BROWSER_HOME."

    if not urlparse(url_value).scheme:
        url_value = f"https://{url_value}"

    parsed = urlparse(url_value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        _BROWSER_LOGGER.warning("Invalid URL: %s", url_value)
        return "URL виглядає некоректним. Перевірте адресу і спробуйте ще раз."
    final_url = parsed.geturl()
    
    _BROWSER_LOGGER.info("Final URL to fetch: %s", final_url)

    # Resolve max_chars - default 20000 for rich content (prices, descriptions)
    max_chars_env = os.getenv("VOICE_AGENT_BROWSER_MAX_CHARS", "").strip()
    max_chars_val = _resolve_int(
        max_chars if isinstance(max_chars, (int, str)) else None,
        fallback=_resolve_int(max_chars_env or None, 20000, 500, 100000),
        minimum=500,
        maximum=100000,
    )
    _BROWSER_LOGGER.info("Max chars: %d", max_chars_val)

    # Check if Jina is enabled (default: yes)
    jina_enabled = os.getenv("VOICE_AGENT_JINA_ENABLED", "1").strip().lower() not in {
        "0", "false", "no", "off"
    }

    result = None
    
    # Try Jina Reader first
    if jina_enabled:
        _BROWSER_LOGGER.info("Attempting Jina Reader for: %s", final_url)
        result = await _fetch_via_jina(final_url, max_chars_val)
        if result:
            _BROWSER_LOGGER.info("Jina Reader SUCCESS - got %d chars", len(result))
            return result
        _BROWSER_LOGGER.warning("Jina Reader returned no content")

    # Fallback to Playwright
    playwright_enabled = os.getenv("VOICE_AGENT_PLAYWRIGHT_FALLBACK", "1").strip().lower() not in {
        "0", "false", "no", "off"
    }
    
    if playwright_enabled:
        _BROWSER_LOGGER.info("Attempting Playwright fallback for: %s", final_url)
        result = await _fetch_via_playwright(final_url, wait, max_chars_val)
        if result:
            _BROWSER_LOGGER.info("Playwright SUCCESS - got %d chars", len(result))
            return result
        _BROWSER_LOGGER.warning("Playwright returned no content")

    _BROWSER_LOGGER.error("FAILED to fetch page with all methods: %s", final_url)
    return "Не вдалося завантажити сторінку жодним із доступних методів."


async def _fetch_via_jina(url: str, max_chars: int) -> Optional[str]:
    """Use an ordinary API client, with bounded reads, retries and one thread."""
    jina_api_key = os.getenv("JINA_API_KEY", "").strip()
    timeout = _resolve_int(os.getenv("VOICE_AGENT_JINA_TIMEOUT"), _JINA_TIMEOUT, 3, 20)
    attempts = _resolve_int(os.getenv("VOICE_AGENT_JINA_RETRIES"), 2, 1, 3)
    budget = _resolve_int(os.getenv("VOICE_AGENT_JINA_TOTAL_SECONDS"), 15, 3, 25)
    deadline = time.monotonic() + budget
    # Do not present the Reader API request as an unrelated desktop browser.
    headers = {
        "Accept": "text/markdown",
        "x-with-links-summary": "true",
        "x-retain-images": "none",
        "x-retain-media": "none",
        "x-remove-selector": "footer, .ads, .advertisement",
    }
    if jina_api_key:
        headers["Authorization"] = f"Bearer {jina_api_key}"
    loop = asyncio.get_running_loop()

    def _fetch(request_timeout: float) -> str:
        req = urllib_request.Request(f"{_JINA_BASE_URL}{url}", headers=headers)
        with urllib_request.urlopen(req, timeout=request_timeout) as response:
            # Cap the response even if the upstream sends an enormous page.
            return response.read(512 * 1024).decode("utf-8", errors="replace")

    for attempt in range(attempts):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            content = await asyncio.wait_for(
                loop.run_in_executor(_JINA_EXECUTOR, _fetch, min(timeout, remaining)),
                timeout=remaining,
            )
            if not _content_is_usable(content):
                _BROWSER_LOGGER.warning("Jina returned empty/error/protection content for %s", url)
                return None
            _BROWSER_LOGGER.info("Jina read %d chars on attempt %d: %s", len(content), attempt + 1, url)
            return _truncate_content(content, max_chars)
        except urllib_error.HTTPError as exc:
            exc.close()
            _BROWSER_LOGGER.warning("Jina HTTP %d on attempt %d: %s", exc.code, attempt + 1, url)
            if exc.code != 429 and exc.code < 500:
                return None
        except (urllib_error.URLError, TimeoutError) as exc:
            _BROWSER_LOGGER.warning("Jina network/timeout on attempt %d: %s (%s)", attempt + 1, url, type(exc).__name__)
        except Exception:
            _BROWSER_LOGGER.exception("Jina fetch failed: %s", url)
            return None
        if attempt + 1 < attempts:
            delay = min(0.5 * (2 ** attempt), max(0.0, deadline - time.monotonic()))
            if delay > 0:
                await asyncio.sleep(delay)
    return None


def _truncate_content(content: str, max_chars: int) -> str:
    if len(content) > max_chars:
        return content[:max_chars - 3].rstrip() + "..."
    return content


def _content_is_usable(content: str) -> bool:
    """Do not feed an access-denied page or Reader error envelope to the model."""
    text = (content or "").strip()
    if not text:
        return False
    if text.lower().startswith(("<!doctype html", "<html")):
        return False
    if text.startswith("{"):
        try:
            payload = json.loads(text)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            status = payload.get("code", payload.get("status", 0))
            try:
                if int(status) >= 400:
                    return False
            except (ValueError, TypeError):
                pass
            if payload.get("error") and not payload.get("content"):
                return False
    if re.search(r"^Warning:.*(?:returned error|status code)\s*[45]\d\d", text, re.I | re.M):
        return False
    title = re.search(r"^Title:\s*(.+)$", text, re.I | re.M)
    heading = title.group(1).strip() if title else text.splitlines()[0].strip()
    if re.fullmatch(
        r"(?:just a moment[.!…]*|access denied[.!]*|attention required[! ]*(?:\|.*)?|"
        r"verify (?:you are|you're) human[.!]*|robot check|403 forbidden|"
        r"checking your browser.*|privacy error|this site can.t be reached|"
        r"(?:404\s*[-:–]?\s*)?(?:not found|page not found|не знайдено|сторінк[ау] не знайден[ао])[.!]*)",
        heading, re.I,
    ):
        return False
    body = text.split("Markdown Content:", 1)[-1]
    body = body.split("\nLinks/Buttons:", 1)[0]
    body = re.sub(r"^(?:Title:|URL Source:|Published Time:|Опубліковано:).*?$", "", body, flags=re.M)
    if re.fullmatch(r"A\s+1[x×]1\s+image[^\n]*", body.strip(), re.I):
        return False
    return len(body.strip()) >= 20


async def _fetch_via_playwright(
    url: str,
    wait: Any,
    max_chars: int,
    snapshot: Optional[dict] = None,
) -> Optional[str]:
    """Fetch page content using Playwright (fallback method)."""

    try:
        from playwright.async_api import TimeoutError as PlaywrightTimeout
    except ImportError:
        _BROWSER_LOGGER.warning("Playwright not available for fallback")
        return None

    # Keep the actual Chromium identity and a stable context between calls.
    user_agent = os.getenv("VOICE_AGENT_BROWSER_USER_AGENT", "").strip() or None

    locale = os.getenv("VOICE_AGENT_BROWSER_LOCALE", "uk-UA").strip() or "uk-UA"
    timeout_ms_raw = os.getenv("VOICE_AGENT_BROWSER_TIMEOUT_MS", "").strip()
    wait_default = os.getenv("VOICE_AGENT_BROWSER_WAIT_UNTIL", "domcontentloaded").strip()
    proxy_server = os.getenv("VOICE_AGENT_BROWSER_PROXY_SERVER", "").strip()
    proxy_username = os.getenv("VOICE_AGENT_BROWSER_PROXY_USERNAME", "").strip() or None
    proxy_password = os.getenv("VOICE_AGENT_BROWSER_PROXY_PASSWORD", "").strip() or None
    proxy_bypass = os.getenv("VOICE_AGENT_BROWSER_PROXY_BYPASS", "").strip() or None

    timeout_ms = _resolve_int(timeout_ms_raw or None, fallback=15000, minimum=1000, maximum=60000)
    
    viewport_width_env = os.getenv("VOICE_AGENT_BROWSER_VIEWPORT_WIDTH", "").strip()
    viewport_height_env = os.getenv("VOICE_AGENT_BROWSER_VIEWPORT_HEIGHT", "").strip()
    viewport_width = _resolve_int(viewport_width_env or None, fallback=1280, minimum=640, maximum=2560)
    viewport_height = _resolve_int(viewport_height_env or None, fallback=720, minimum=480, maximum=1600)

    chromium_args = [
        "--disable-dev-shm-usage",
        "--no-sandbox",
        "--disable-gpu",
    ]
    extra_args = os.getenv("VOICE_AGENT_BROWSER_CHROMIUM_ARGS", "").strip()
    if extra_args:
        chromium_args.extend(arg for arg in extra_args.split() if arg)

    allowed_wait_conditions = {"load", "domcontentloaded", "networkidle", "commit"}
    wait_default_normalized = (wait_default or "").lower()
    wait_condition = (
        wait_default_normalized if wait_default_normalized in allowed_wait_conditions else "domcontentloaded"
    )
    extra_wait_ms = _resolve_extra_wait(wait)

    idle_timeout_raw = os.getenv("VOICE_AGENT_BROWSER_IDLE_SECONDS", "20").strip()
    try:
        idle_timeout = float(idle_timeout_raw) if idle_timeout_raw else 20.0
    except ValueError:
        idle_timeout = 20.0
    idle_timeout = max(0.0, min(idle_timeout, 3600.0))

    proxy_enabled = os.getenv("VOICE_AGENT_BROWSER_ENABLE_PROXY", "1").strip().lower() not in {
        "", "0", "false", "no", "off",
    }

    proxy = None
    if proxy_enabled:
        if proxy_server:
            proxy = ProxyConfig(
                server=proxy_server,
                username=proxy_username,
                password=proxy_password,
                bypass=proxy_bypass,
            )
        else:
            proxy = await _maybe_fetch_webshare_proxy()

    pool = get_browser_pool()
    page = None
    text_result = ""

    try:
        page = await pool.acquire_page(
            config=BrowserContextConfig(
                chromium_args=tuple(chromium_args),
                user_agent=user_agent,
                locale=locale,
                timezone_id=os.getenv("VOICE_AGENT_BROWSER_TIMEZONE", "Europe/Kyiv"),
                viewport=(viewport_width, viewport_height),
                proxy=proxy,
            ),
            launch_timeout_ms=timeout_ms,
            idle_timeout_s=idle_timeout,
        )
        page.set_default_timeout(timeout_ms)
        page.set_default_navigation_timeout(timeout_ms)

        block_resources_setting = os.getenv("VOICE_AGENT_BROWSER_BLOCK_RESOURCES", "1").strip().lower()
        block_resources = snapshot is None and block_resources_setting not in {"", "0", "false", "no"}
        blocked_types = {"media"} if snapshot is not None else {"image", "media", "font"}
        blocked_extensions = tuple(
            ext.strip().lower()
            for ext in os.getenv("VOICE_AGENT_BROWSER_BLOCK_EXT", ".ico,.png,.jpg,.jpeg,.gif,.svg,.webp,.mp4,.webm").split(",")
            if ext.strip()
        )

        if snapshot is not None:
            blocked_extensions = ()
        if block_resources or snapshot is not None:
            async def _route_handler(route):
                try:
                    req = route.request
                    resource_type = req.resource_type
                    req_url = req.url.lower()
                    if resource_type in blocked_types:
                        await route.abort()
                        return
                    if blocked_extensions and any(urlparse(req_url).path.endswith(ext) for ext in blocked_extensions):
                        await route.abort()
                        return
                    await route.continue_()
                except Exception:
                    await route.continue_()

            await page.route("**/*", _route_handler)

        response = None
        navigation_timed_out = False
        try:
            response = await page.goto(url, wait_until=wait_condition, timeout=timeout_ms)
        except PlaywrightTimeout:
            navigation_timed_out = True
            _BROWSER_LOGGER.warning("Navigation timed out; checking already loaded content: %s", url)
        if response is not None and response.status >= 400 and snapshot is None:
            _BROWSER_LOGGER.warning("Playwright HTTP %d: %s", response.status, url)
            return None
        if navigation_timed_out and page.url == "about:blank":
            return None
        if extra_wait_ms > 0 and not navigation_timed_out:
            await page.wait_for_timeout(extra_wait_ms)

        if snapshot is not None:
            # A viewport is enough for visual inspection; never build a giant full-page image.
            try:
                await page.wait_for_load_state('networkidle', timeout=2000)
            except PlaywrightTimeout:
                pass
            snapshot['image'] = await page.screenshot(type='png', full_page=False, animations='disabled', timeout=4000)
            snapshot['url'] = page.url
            snapshot['title'] = await page.title()
            snapshot['elements'] = await page.evaluate(r'''() => Array.from(document.querySelectorAll('a[href],button,input,select,textarea,[role="button"]')).map(el => {
                const r=el.getBoundingClientRect(), s=getComputedStyle(el);
                return {tag:el.tagName.toLowerCase(),label:(el.innerText||el.getAttribute('aria-label')||el.getAttribute('placeholder')||el.name||'').trim().slice(0,160),
                    href: /^https?:/.test(el.href||'') ? el.href.slice(0,512) : '',x:Math.round(r.x),y:Math.round(r.y),width:Math.round(r.width),height:Math.round(r.height),
                    visible:r.width>0 && r.height>0 && r.bottom>0 && r.right>0 && r.top<innerHeight && r.left<innerWidth && s.visibility!=='hidden' && s.display!=='none'};
                }).filter(el=>el.visible).slice(0,60)''')

        # Extract content with links preserved
        text_result = await asyncio.wait_for(_extract_markdown_content(page), timeout=3.0)
        
    except RuntimeError as exc:
        _BROWSER_LOGGER.error("Playwright runtime error for %s: %s", url, exc)
        return None
    except PlaywrightTimeout:
        _BROWSER_LOGGER.warning("Playwright timeout for %s", url)
        return None
    except Exception as exc:
        _BROWSER_LOGGER.exception("Playwright failed for %s", url)
        return None
    finally:
        if page is not None:
            await pool.release_page(page)

    if not _content_is_usable(text_result):
        return None
    return _truncate_content(text_result, max_chars)


async def capture_web_page(url: str) -> dict:
    parsed = urlparse(url)
    if parsed.scheme not in {'http','https'} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError('Потрібне звичайне посилання на сайт.')
    await asyncio.wait_for(_BROWSE_LOCK.acquire(),timeout=15)
    try:
        snapshot = {}
        text = await asyncio.wait_for(_fetch_via_playwright(url,0,12000,snapshot=snapshot),timeout=32)
        if not snapshot.get('image'):
            raise ValueError('Не вдалося отримати знімок сторінки.')
        if len(snapshot['image'])>4*1024*1024:
            raise ValueError('Знімок сторінки завеликий.')
        snapshot['text'] = text or ''
        return snapshot
    finally:
        _BROWSE_LOCK.release()


async def _extract_markdown_content(page: Any) -> str:
    """Extract page content with navigation and source metadata kept separately."""

    try:
        extracted = await page.evaluate(
            r"""() => {
                const clean = (value) => (value || '').replace(/\s+/g, ' ').trim();
                const meta = (selector) => {
                    const el = document.querySelector(selector);
                    return clean(el ? el.content || el.getAttribute('content') || '' : '');
                };

                const title = clean(
                    meta('meta[property="og:title"]') ||
                    meta('meta[name="twitter:title"]') ||
                    document.title ||
                    ''
                );
                const description = clean(
                    meta('meta[name="description"]') ||
                    meta('meta[property="og:description"]') ||
                    meta('meta[name="twitter:description"]') ||
                    ''
                );
                const published = clean(
                    meta('meta[property="article:published_time"]') ||
                    meta('meta[name="date"]') ||
                    meta('meta[itemprop="datePublished"]') ||
                    ''
                );
                const image = meta('meta[property="og:image"]') || meta('meta[name="twitter:image"]');
                const price = meta('meta[property="product:price:amount"]') || meta('meta[itemprop="price"]');
                const navigation = [];
                const seenNavigation = new Set();
                for (const a of document.querySelectorAll('nav a[href], [role="navigation"] a[href], header a[href], [class*="catalog"] a[href], [class*="menu"] a[href]')) {
                    const label = clean(a.innerText || a.textContent || a.getAttribute('aria-label'));
                    if (label && /^https?:/.test(a.href) && !seenNavigation.has(a.href)) {
                        seenNavigation.add(a.href); navigation.push({text:label.slice(0,160), href:a.href});
                    }
                    if (navigation.length >= 30) break;
                }

                let jsonLdBodies = [];
                for (const script of document.querySelectorAll('script[type="application/ld+json"]')) {
                    try {
                        const parsed = JSON.parse(script.textContent || '');
                        const nodes = Array.isArray(parsed) ? parsed : [parsed, ...(parsed['@graph'] || [])];
                        for (const node of nodes) {
                            if (!node || typeof node !== 'object') continue;
                            const body = node.articleBody || node.text;
                            if (typeof body === 'string' && clean(body).length > 300) jsonLdBodies.push(clean(body));
                        }
                    } catch (_) {}
                }

                const selectors = [
                    'article [itemprop="articleBody"]',
                    '[itemprop="articleBody"]',
                    'article .post_text',
                    '.post_text',
                    'article .article__text',
                    '.article__text',
                    'article .article_text',
                    '.article_text',
                    'article .article-content',
                    '.article-content',
                    'article .article__content',
                    '.article__content',
                    'article .news-text',
                    '.news-text',
                    'article .news_text',
                    '.news_text',
                    'article .text',
                    'article .content',
                    'main article',
                    'article',
                    'main'
                ];

                const cloneAndCleanText = (el) => {
                    if (!el) return '';
                    const clone = el.cloneNode(true);
                    clone.querySelectorAll('script, style, noscript, iframe, nav, header, footer, aside, form, button, input, textarea, select, svg, canvas, video, audio, .advert, .advertisement, .ads, .ad, .banner, .cookie, .cookies, .comments, .comment, .subscribe, .subscription, .social, .share, .related, .read-also, .recommend, .weather, .footer, .header, .nav').forEach(n => n.remove());
                    return clean(clone.innerText || clone.textContent || '');
                };

                let candidates = [];
                for (const selector of selectors) {
                    for (const el of document.querySelectorAll(selector)) {
                        const text = cloneAndCleanText(el);
                        if (text.length > 300) candidates.push({ selector, text, length: text.length });
                    }
                }
                candidates.sort((a, b) => b.length - a.length);

                let body = jsonLdBodies.sort((a, b) => b.length - a.length)[0] || '';
                if (!body && candidates.length) body = candidates[0].text;
                if (!body) body = cloneAndCleanText(document.body);

                const links = [];
                document.querySelectorAll('a[href]').forEach((a) => {
                    const text = clean(a.innerText || a.textContent || '');
                    const href = a.href;
                    if (text && href && !href.startsWith('javascript:') && text.length < 160) {
                        links.push({ text, href });
                    }
                });

                return {
                    url: location.href,
                    title,
                    description,
                    published,
                    image,
                    price,
                    navigation,
                    body,
                    links: links.slice(0, 60),
                    source_selector: candidates.length ? candidates[0].selector : (jsonLdBodies.length ? 'json-ld' : 'body')
                };
            }"""
        )

        if not isinstance(extracted, dict):
            return ""

        parts = []
        title = str(extracted.get("title") or "").strip()
        current_url = str(extracted.get("url") or page.url or "").strip()
        description = str(extracted.get("description") or "").strip()
        published = str(extracted.get("published") or "").strip()
        body = str(extracted.get("body") or "").strip()
        links_data = extracted.get("links") or []

        if title:
            parts.append(f"Title: {title}")
        if current_url:
            parts.append(f"URL Source: {current_url}")
        if published:
            parts.append(f"Опубліковано: {published}")
        if description:
            parts.append(description)
        if extracted.get("image"):
            parts.append(f"Зображення: {extracted['image']}")
        if extracted.get("price"):
            parts.append(f"Ціна: {extracted['price']}")
        navigation = extracted.get("navigation") or []
        if navigation:
            parts.append("Меню й категорії сайту:\n" + "\n".join(
                f"- [{row.get('text', '')}]({row.get('href', '')})"
                for row in navigation[:30] if isinstance(row, dict)
            ))
        if body:
            parts.append(body)

        if isinstance(links_data, list):
            seen_hrefs = set()
            link_lines = []
            for link in links_data:
                if not isinstance(link, dict):
                    continue
                href = str(link.get("href") or "").strip()
                text = str(link.get("text") or "").replace("\n", " ").strip()
                if href and href not in seen_hrefs and text:
                    seen_hrefs.add(href)
                    link_lines.append(f"- [{text}]({href})")
            if link_lines:
                parts.append("---")
                parts.append("## Посилання на сторінці:")
                parts.extend(link_lines)

        return "\n".join(parts).strip()

    except Exception as exc:
        _BROWSER_LOGGER.warning("Failed to extract clean article content: %s", exc)
        try:
            return await page.inner_text("body")
        except Exception:
            return ""


def _resolve_int(
    raw: int | str | None, fallback: int, minimum: int, maximum: int | None = None
) -> int:
    candidate = raw
    if candidate in (None, "", 0):
        candidate = fallback
    try:
        value = int(candidate)
    except (TypeError, ValueError):
        value = fallback
    value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def _resolve_extra_wait(wait: Any) -> int:
    """Resolve extra wait time in milliseconds."""
    extra_wait_env = os.getenv("VOICE_AGENT_BROWSER_EXTRA_WAIT_MS", "").strip()
    random_jitter_env = os.getenv("VOICE_AGENT_BROWSER_RANDOM_DELAY_RANGE", "").strip()
    
    extra_wait_ms = 500
    
    if extra_wait_env:
        try:
            extra_wait_ms = int(float(extra_wait_env))
        except ValueError:
            pass
    
    if random_jitter_env:
        try:
            parts = [float(p) for p in re.split(r"[,;:/\-]+", random_jitter_env) if p.strip()]
            if len(parts) >= 2:
                low = max(0.0, min(parts[0], parts[1]))
                high = max(parts[0], parts[1])
                extra_wait_ms = int(random.uniform(low, high) * 1000)
            elif len(parts) == 1:
                extra_wait_ms += int(parts[0] * 1000)
        except ValueError:
            pass
    
    # Override with explicit wait parameter
    if isinstance(wait, (int, float)):
        extra_wait_ms = int(float(wait) * 1000)
    elif isinstance(wait, str) and wait.strip():
        try:
            extra_wait_ms = int(float(wait.strip()) * 1000)
        except ValueError:
            pass
    
    return max(0, min(3000, extra_wait_ms))


async def _maybe_fetch_webshare_proxy() -> Optional[ProxyConfig]:
    """Fetch a random proxy from Webshare API."""
    api_key = os.getenv("VOICE_AGENT_WEBSHARE_API_KEY", "").strip()
    if not api_key:
        return None

    endpoint = os.getenv(
        "VOICE_AGENT_WEBSHARE_ENDPOINT",
        "https://proxy.webshare.io/api/proxy/list/",
    ).strip()
    query = os.getenv("VOICE_AGENT_WEBSHARE_QUERY", "mode=direct&limit=20").strip()
    if query:
        separator = "&" if "?" in endpoint else "?"
        url = f"{endpoint}{separator}{query}"
    else:
        url = endpoint

    headers = {
        "Authorization": api_key,
        "Accept": "application/json",
    }

    timeout_raw = os.getenv("VOICE_AGENT_WEBSHARE_TIMEOUT", "10").strip()
    try:
        timeout = max(3.0, float(timeout_raw))
    except ValueError:
        timeout = 10.0

    loop = asyncio.get_running_loop()

    def _fetch() -> bytes:
        req = urllib_request.Request(url, headers=headers)
        with urllib_request.urlopen(req, timeout=timeout) as response:
            return response.read()

    try:
        payload = await loop.run_in_executor(None, _fetch)
    except (urllib_error.URLError, urllib_error.HTTPError, TimeoutError) as exc:
        _BROWSER_LOGGER.warning("Webshare proxy request failed: %s", exc)
        return None

    try:
        data = json.loads(payload.decode("utf-8"))
    except json.JSONDecodeError as exc:
        _BROWSER_LOGGER.warning("Webshare proxy response is not JSON: %s", exc)
        return None

    results = data.get("results") or data.get("data") or []
    if not isinstance(results, list) or not results:
        _BROWSER_LOGGER.warning("Webshare proxy list is empty.")
        return None

    entry = random.choice(results)
    host = entry.get("proxy_address") or entry.get("ip") or entry.get("host")
    port = entry.get("port") or entry.get("proxy_port")
    scheme = entry.get("protocol") or entry.get("scheme") or "http"
    username = entry.get("username") or entry.get("user")
    password = entry.get("password") or entry.get("pass") or entry.get("pwd")

    if not host or not port:
        _BROWSER_LOGGER.warning("Webshare proxy entry missing host/port; skipping.")
        return None

    try:
        port_int = int(str(port))
    except ValueError:
        _BROWSER_LOGGER.warning("Webshare proxy entry has invalid port: %s", port)
        return None

    server = f"{scheme}://{host}:{port_int}"
    return ProxyConfig(
        server=server,
        username=username,
        password=password,
        bypass=None,
    )

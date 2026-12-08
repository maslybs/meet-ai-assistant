"""Bound network work even when cancellation cannot stop a urllib worker."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from urllib import request
from weakref import WeakKeyDictionary

_WORKERS = 3
_MAX_BYTES = 4 * 1024 * 1024
_EXECUTOR = ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="voice-tools-http")
_SLOTS = WeakKeyDictionary()


async def run_blocking_request(download, *, timeout=15):
    loop = asyncio.get_running_loop()
    slots = _SLOTS.setdefault(loop, asyncio.Semaphore(_WORKERS))
    await asyncio.wait_for(slots.acquire(), timeout=5)

    try:
        future = asyncio.wrap_future(_EXECUTOR.submit(download), loop=loop)
    except BaseException:
        slots.release()
        raise

    def finished(done):
        slots.release()
        # A cancelled caller still leaves the worker running. Consume its error.
        if not done.cancelled():
            done.exception()

    future.add_done_callback(finished)
    # Hold the slot until the actual worker exits, including after cancellation.
    return await asyncio.wait_for(asyncio.shield(future), timeout=timeout + 2)


async def fetch_bytes(url, *, headers=None, timeout=15):
    def download():
        req = request.Request(url, headers=headers or {})
        with request.urlopen(req, timeout=timeout) as response:
            data = response.read(_MAX_BYTES + 1)
            if len(data) > _MAX_BYTES:
                raise ValueError("Відповідь джерела перевищує допустимий розмір.")
            return data
    return await run_blocking_request(download, timeout=timeout)


async def fetch_json(url, *, headers=None, timeout=15):
    payload = json.loads(await fetch_bytes(url, headers=headers, timeout=timeout))
    if not isinstance(payload, dict):
        raise ValueError("Джерело повернуло неправильний формат даних.")
    return payload

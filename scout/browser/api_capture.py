"""Passive Chromium capture for JSON listings without a decoded Content-Length."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
from typing import Any

from .. import api_recipes as api


def bounded_identity(headers: dict) -> bool:
    return (headers.get("content-length", "").isdigit() and not headers.get("transfer-encoding")
            and headers.get("content-encoding", "identity").lower() == "identity")


@dataclass
class Listing:
    document: object
    url: str
    order: int
    wall_time: float
    timestamp: float
    start: float = 0
    status: int = 0
    content_type: str = ""
    size: int = 0


MAX_OBSERVERS = 2  # each Network.enable reserves a separate inspector buffer


class Observers:
    """One pool per browser profile. Serialize popup attachment with eviction and shutdown."""

    def __init__(self):
        self.closed = False
        self.detach_failed = False
        self.lock = asyncio.Lock()
        self.sessions: dict[Any, Any] = {}
        self.tasks: set[asyncio.Task] = set()

    def _schedule(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def schedule(self, runner, page):
        if not self.closed:
            self._schedule(self.observe(runner, page))

    async def _detach(self, page):
        session = self.sessions.get(page)
        if session is not None:
            try:
                await session.detach()
            except Exception:  # noqa: BLE001 - Chromium may already have destroyed the target
                # A live target may still own the buffer. Do not spend its slot again.
                if not page.is_closed():
                    self.detach_failed = True
                    return  # retain the handle for the page close or pool shutdown
            self.sessions.pop(page, None)

    def removed(self, page):
        if not self.closed and page in self.sessions:
            self._schedule(self._removed(page))

    async def _removed(self, page):
        async with self.lock:
            await self._detach(page)

    async def observe(self, runner, page):
        async with self.lock:
            if self.closed or page.is_closed() or not runner._is_own(page) or page in self.sessions:
                return
            if self.detach_failed:
                return
            if len(self.sessions) >= MAX_OBSERVERS:
                # A background popup must not displace the page the planner still uses.
                victim = next(p for p in self.sessions if p is not runner.page)
                await self._detach(victim)
            if self.closed or self.detach_failed or page.is_closed():
                return
            try:
                cdp = await page.context.new_cdp_session(page)
                self.sessions[page] = cdp

                def active():
                    return not self.closed and self.sessions.get(page) is cdp and not page.is_closed()

                if active():
                    await _listen(runner, page, cdp, active)
                if not active():
                    await self._detach(page)
            except Exception:  # noqa: BLE001 - inspector unavailable or page closed during setup
                await self._detach(page)

    async def close(self):
        self.closed = True
        async with self.lock:
            for page in list(self.sessions):
                await self._detach(page)
        await asyncio.gather(*self.tasks, return_exceptions=True)


async def _listen(runner: Any, page: Any, cdp: Any, active) -> None:
    """Count decoded bytes by Chromium request id. Only read a *finished*, measured GET from the
    inspector's bounded buffer. Never correlate concurrent requests by URL or fetch a missing body."""
    key = id(page)
    pending: dict[str, Listing] = {}
    early: dict[str, dict] = {}
    waiting: dict[str, asyncio.Future] = {}

    def started(event):
        rid, req = event["requestId"], event["request"]
        pending.pop(rid, None)
        if (event.get("type") in ("XHR", "Fetch") and req["method"] == "GET" and not req.get("hasPostData")
                and not event.get("redirectResponse") and req["url"] not in runner._api_replayed
                and len(pending) < api.MAX_CALLS_PER_PAGE):
            pending[rid] = Listing(runner._api_documents.setdefault(key, object()), req["url"],
                                   next(runner._api_order), event["wallTime"], event["timestamp"])

    def headers(event):
        # ExtraInfo includes the actual wire headers (including HttpOnly cookies), and may arrive first.
        rid = event["requestId"]
        # Keep presence only for credential headers. ExtraInfo can also arrive after loadingFinished.
        flags = api.credential_flags(event["headers"])
        if rid in waiting:
            if not waiting[rid].done():
                waiting[rid].set_result(flags)
        else:
            early[rid] = flags
            if len(early) > api.MAX_CALLS_PER_PAGE:
                early.pop(next(iter(early)))

    def response(event):
        rid, resp = event["requestId"], event["response"]
        item = pending.get(rid)
        if item is None:
            return
        h = {k.lower(): v for k, v in resp["headers"].items()}
        ctype = h.get("content-type", "")
        if (bounded_identity(h) or not api.JSON_TYPE.search(ctype) or resp["url"] != item.url
                or resp.get("fromDiskCache") or resp.get("fromServiceWorker") or not event.get("hasExtraInfo")):
            pending.pop(rid)
            return
        # Playwright Request.timing.startTime uses the network request's start in epoch milliseconds.
        # CDP reports requestTime on its monotonic clock, with both clocks sampled at requestWillBeSent.
        request_time = (resp.get("timing") or {}).get("requestTime", item.timestamp)
        item.start = (request_time - item.timestamp + item.wall_time) * 1000
        item.status, item.content_type = resp["status"], ctype

    def received(event):
        rid = event["requestId"]
        item = pending.get(rid)
        if item is not None:
            item.size += event["dataLength"]  # decoded, unlike encodedDataLength or the wire Content-Length
            if item.size > api.MAX_RESPONSE_BYTES:
                pending.pop(rid)
                if runner._api_documents.get(key) is item.document:
                    runner.api_capture.oversized(key)

    async def read(rid, item, flags):
        try:
            if flags is None:
                flags = await asyncio.wait_for(waiting[rid], api.SETTLE_SECONDS)
            async with runner._api_slots:
                if not active() or runner._api_documents.get(key) is not item.document:
                    return
                result = await cdp.send("Network.getResponseBody", {"requestId": rid})
                if not active():
                    return
                data = (base64.b64decode(result["body"], validate=True) if result["base64Encoded"]
                        else result["body"].encode())
                if (len(data) == item.size and runner._api_documents.get(key) is item.document
                        and runner._is_own(page) and item.url not in runner._api_replayed):
                    runner.api_capture.add(key, page_url=page.url, method="GET", url=item.url, headers=flags,
                                           post=None, status=item.status, content_type=item.content_type,
                                           payload=data, secrets=runner.api_secrets,
                                           request_order=(item.start, item.order))
        except Exception:  # noqa: BLE001 - eviction, navigation or an unavailable inspector: skip this hint
            pass
        finally:
            waiting.pop(rid, None)

    def finished(event):
        rid = event["requestId"]
        item = pending.pop(rid, None)
        flags = early.pop(rid, None)
        if (item and item.content_type and item.size > 0 and "errorText" not in event
                and len(runner._api_pending) < api.MAX_CALLS_PER_PAGE):
            if flags is None:
                waiting[rid] = asyncio.get_running_loop().create_future()
            runner._api_schedule(read(rid, item, flags))

    for name, callback in (("requestWillBeSent", started), ("requestWillBeSentExtraInfo", headers),
                           ("responseReceived", response), ("dataReceived", received),
                           ("loadingFinished", finished), ("loadingFailed", finished)):
        cdp.on("Network." + name, lambda event, fn=callback: active() and fn(event))
    await cdp.send("Network.enable", {"maxResourceBufferSize": api.MAX_RESPONSE_BYTES,
                                      "maxTotalBufferSize": api.MAX_RESPONSE_BYTES * api.MAX_CAPTURES})

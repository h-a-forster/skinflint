"""The proxy server: forwards every request upstream; meters, caps and records the metered ones."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import signal
import socket
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterator, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, TypeVar
from urllib.parse import unquote

import aiohttp
from aiohttp import web
from aiohttp.web_protocol import RequestPayloadError
from multidict import CIMultiDict
from yarl import URL

from skinflint import __version__, segments
from skinflint.budget import DEFAULT_PENDING_TTL, Budget
from skinflint.config import Config
from skinflint.model import Decision, Endpoint, Provider, Record, RequestInfo, Segment, State, Usage
from skinflint.pricing import Pricing
from skinflint.providers import ADAPTERS, Adapter, StreamTracker, client_name, detect
from skinflint.providers.base import (
    cache_lifetime,
    estimate_prompt,
    estimate_unfinished,
    output_chars,
)
from skinflint.store import Store

log = logging.getLogger("skinflint")

T = TypeVar("T")

FIRST_PARTY = {Provider.ANTHROPIC: "https://api.anthropic.com"}
SCOPE_RE = re.compile(r"^[A-Za-z0-9._:@+-]{1,64}$")
HEALTH_PATH = "/_skinflint/health"
PENDING_TTL = DEFAULT_PENDING_TTL
# How often the proxy marks its in-flight requests as alive in the ledger, so a request
# running longer than PENDING_TTL keeps its reservation; well under PENDING_TTL.
HEARTBEAT_INTERVAL = 60.0
# Longest silence tolerated from the upstream mid-response. Providers send keep-alive pings
# during long generations, so this only trips on a hung connection.
UPSTREAM_IDLE_TIMEOUT = 600.0
# Grace period on shutdown (Ctrl+C, SIGTERM) before in-flight handlers are cancelled and
# settled as aborted. Short enough to finish well inside process-supervisor kill timeouts.
SHUTDOWN_TIMEOUT = 2.0
MAX_BODY = 256 * 1024 * 1024
MAX_CONVERSATIONS = 10_000
# Free endpoints that stay reachable when unmetered = "block".
FREE_POSTS = ("/v1/messages/count_tokens", "/v1/responses/input_tokens")
# Request content-encodings aiohttp decodes before the handler reads the body.
DECODED_ENCODINGS = {"gzip", "deflate", "br", "zstd"}
UPSTREAM_ERRORS = (TimeoutError, aiohttp.ClientError, OSError)

HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailer",
    "trailers",
    "transfer-encoding",
    "upgrade",
}
DROP_REQUEST = HOP_BY_HOP | {"host", "content-length", "accept-encoding"}
DROP_RESPONSE = HOP_BY_HOP | {"content-length", "content-encoding"}


class ClientGone(Exception):
    """The downstream client closed its connection."""


class Proxy:
    def __init__(self, cfg: Config, store: Store, pricing: Pricing, budget: Budget) -> None:
        self.cfg = cfg
        self.store = store
        self.pricing = pricing
        self.budget = budget
        self.db = ThreadPoolExecutor(max_workers=1, thread_name_prefix="skinflint-db")
        # Request segmentation runs alongside the upstream call, off the critical path.
        self.cpu = ThreadPoolExecutor(max_workers=2, thread_name_prefix="skinflint-profile")
        self.http: aiohttp.ClientSession | None = None
        self.in_flight: set[int] = set()  # ledger ids of unsettled calls, for heartbeats
        self._active_tasks: set[asyncio.Task[Any]] = set()  # metered handler tasks still running
        self._profiling: set[Future] = set()  # background segmentation futures not yet saved
        self._profiling_lock = threading.Lock()
        self.beat: asyncio.Task[None] | None = None
        self.diagnostics = cfg.cache_diagnostics
        self.last_message: OrderedDict[tuple[str, str | None], tuple[float, str]] = OrderedDict()
        # Per conversation: (arrival ts, reported usage, pre-flight prompt estimate) of the
        # last request the provider reported usage for; see Call.prompt_estimate.
        self.last_prompt: OrderedDict[tuple[str | None, ...], tuple[float, Usage, int]] = (
            OrderedDict()
        )

    # -- lifecycle -------------------------------------------------------------------------

    async def start(self, app: web.Application) -> None:
        self.http = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(
                total=None, sock_connect=30, sock_read=UPSTREAM_IDLE_TIMEOUT
            ),
            connector=aiohttp.TCPConnector(limit=0),
            auto_decompress=True,
            trust_env=True,
        )
        self.beat = asyncio.create_task(self.heartbeat())

    async def stop(self, app: web.Application) -> None:
        """Runs after every handler has finished: cancel any detached metered handlers so
        they settle before the ledger closes, close upstream connections, then drain the
        ledger queue so the owner can close the store."""
        if self.beat is not None:
            self.beat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.beat
        remaining = [t for t in self._active_tasks if not t.done()]
        for task in remaining:
            task.cancel()
        if remaining:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    asyncio.gather(*remaining, return_exceptions=True), timeout=5.0
                )
        if self.http is not None:
            await self.http.close()
        await asyncio.to_thread(self.cpu.shutdown, True)
        await asyncio.to_thread(self.db.shutdown, True)

    def app(self) -> web.Application:
        app = web.Application(client_max_size=MAX_BODY)
        app[PROXY] = self
        app.on_startup.append(self.start)
        app.on_cleanup.append(self.stop)
        app.router.add_route("*", "/{tail:.*}", self.handle)
        return app

    async def run_db(self, fn: Callable[..., T], *args: Any) -> T:
        return await asyncio.get_running_loop().run_in_executor(self.db, fn, *args)

    def profile(self, provider: Provider, endpoint: Endpoint, data: dict[str, Any]) -> Future:
        """Segment the request body in the background; the future yields its segments."""
        try:
            future = self.cpu.submit(segments.segment, provider, endpoint, data)
        except RuntimeError:  # shutting down
            future = Future()
            future.set_result(None)
            return future
        with self._profiling_lock:
            self._profiling.add(future)
        return future

    def done_profile(self, future: Future) -> None:
        with self._profiling_lock:
            self._profiling.discard(future)

    def has_pending_profiles(self) -> bool:
        with self._profiling_lock:
            return bool(self._profiling)

    async def heartbeat(self) -> None:
        """Every HEARTBEAT_INTERVAL, mark the ledger rows of requests still in flight as
        alive. A reservation then expires PENDING_TTL after its process stops beating (a
        crash), not PENDING_TTL after the request arrived."""
        while True:
            await asyncio.sleep(HEARTBEAT_INTERVAL)
            if self.in_flight:
                self.submit(self.store.heartbeat, sorted(self.in_flight), time.time())

    def submit(self, fn: Callable[..., Any], *args: Any) -> None:
        """Queue a ledger write without waiting for it; failures are logged, never raised."""
        try:
            future = self.db.submit(fn, *args)
        except RuntimeError as e:
            log.error("ledger closed; dropped %s: %s", fn.__name__, e)
            return
        future.add_done_callback(log_failure)

    # -- request handling ------------------------------------------------------------------

    async def handle(self, request: web.Request) -> web.StreamResponse:
        if request.path == HEALTH_PATH:
            return web.json_response(
                {
                    "ok": True,
                    "version": __version__,
                    "pid": os.getpid(),
                    "db": str(self.cfg.db_path),
                }
            )
        raw_path, _, raw_query = request.raw_path.partition("?")
        try:
            scope, target = split_scope(raw_path)
        except ValueError as e:
            return plain_error(400, str(e))
        scope = request.headers.get("x-skinflint-scope") or scope
        if not SCOPE_RE.match(scope):
            return plain_error(400, f"invalid scope {scope!r}: use 1-64 of A-Z a-z 0-9 . _ : @ + -")
        path = unquote(target)
        if raw_query:
            target += "?" + raw_query

        provider = detect(path, request.headers)
        adapter = ADAPTERS[provider]
        if request.headers.get("upgrade", "").lower() == "websocket":
            log.info("refused websocket upgrade on %s (clients fall back to HTTP)", path)
            return plain_error(426, "skinflint does not proxy WebSockets; use HTTP streaming")
        try:
            body = await request.read()
        except RequestPayloadError as e:
            # The parser is stuck mid-body: answer, then close the connection.
            request.content.feed_eof()
            encoding = request.headers.get("content-encoding", "none")
            log.warning("could not read the %s request body (%s): %r", path, encoding, e)
            resp = api_error(
                provider,
                400,
                f"skinflint: could not decode the request body (content-encoding: {encoding})",
                "invalid_request_error",
            )
            resp.force_close()
            return resp

        endpoint = adapter.endpoint(request.method, path)
        if endpoint is None:
            if request.method == "POST" and not is_free_post(path):
                refusal = self.refuse_unmetered(adapter, path)
                if refusal is not None:
                    return refusal
            return await self.passthrough(request, provider, target, body)
        return await self.metered(request, adapter, endpoint, scope, path, target, body)

    def refuse_unmetered(self, adapter: Adapter, path: str) -> web.Response | None:
        """The refusal for a request that cannot be metered, when the config blocks those."""
        if self.cfg.unmetered != "block" or not self.cfg.budgets:
            return None
        status, headers, err = adapter.error_body(
            f'skinflint: {path} is not metered and [limits] unmetered = "block"'
        )
        return web.Response(status=status, headers=headers, body=err)

    async def passthrough(
        self, request: web.Request, provider: Provider, target: str, body: bytes
    ) -> web.StreamResponse:
        try:
            upstream = await self.send(request, provider, target, body)
        except UPSTREAM_ERRORS as e:
            return self.upstream_failure(provider, e)
        async with upstream:
            resp = web.StreamResponse(status=upstream.status, headers=response_headers(upstream))
            try:
                await to_client(resp.prepare(request))
                async for chunk in upstream.content.iter_any():
                    await to_client(resp.write(chunk))
                await to_client(resp.write_eof())
            except ClientGone:
                upstream.close()
            except UPSTREAM_ERRORS as e:
                log.warning("upstream failed mid-response on %s: %s", target, e)
                drop_client(request)
            return resp

    async def metered(
        self,
        request: web.Request,
        adapter: Adapter,
        endpoint: Endpoint,
        scope: str,
        path: str,
        target: str,
        raw: bytes,
    ) -> web.StreamResponse:
        provider = adapter.provider
        started_mono = time.monotonic()
        try:
            data, info, fp, thread = await asyncio.to_thread(prepare, adapter, endpoint, raw)
        except Exception as e:  # noqa: BLE001 - unparseable bodies go upstream untouched
            refusal = self.refuse_unmetered(adapter, path)
            if refusal is not None:
                return refusal
            log.warning("could not parse %s request body (%s); forwarding unmetered", path, e)
            return await self.passthrough(request, provider, target, raw)

        started = time.time()
        headers = request.headers
        session = headers.get("x-skinflint-session") or adapter.session_hint(headers, data)
        agent_id = headers.get("x-claude-code-agent-id")
        agent = agent_id or ("fp:" + fp)
        record = Record(
            ts=started,
            provider=provider,
            endpoint=endpoint,
            scope=scope,
            model=info.model,
            state=State.PENDING,
            session=session,
            agent=agent,
            client=client_name(headers.get("user-agent")),
            stream=info.stream,
            plan=is_plan_traffic(headers),
            request_class=headers.get("x-claude-code-request-class"),
        )
        try:
            decision: Decision = await self.run_db(self.budget.admit, record, info)
        except Exception as e:  # noqa: BLE001
            log.error("could not check budgets for %s: %s", path, e)
            if self.cfg.budgets:
                return api_error(
                    provider, 503, f"skinflint: ledger unavailable, budgets not checked: {e}"
                )
            return await self.passthrough(request, provider, target, raw)
        for warning in decision.warnings:
            log.warning("%s", warning)
        if not decision.allowed:
            log.warning("BLOCKED %s %s %s: %s", scope, short(session), info.model, decision.message)
            status, err_headers, body = adapter.error_body(decision.message)
            return web.Response(status=status, headers=err_headers, body=body)
        assert decision.record_id is not None

        call = Call(
            self,
            request,
            record,
            decision.record_id,
            self.profile(provider, endpoint, data),
            raw if self.cfg.store_bodies else None,
            started_mono=started_mono,
        )
        # The conversation a cache-diagnostics comparison runs against. The first message
        # identifies it: it survives tool and system changes (which are what we want the API
        # to report) but differs for side requests and subagents in the same session.
        conversation = (session, agent_id or thread or agent) if session else None
        call.conversation = conversation
        # The previous request whose cache a cut-off request's input estimate reads from: same
        # conversation, provider and model (caches are per model). Without a session the first
        # message must identify the conversation too, or unrelated requests that share tools
        # and system prompt would read each other's cache; with neither, no prior is used.
        if conversation is not None:
            call.cache_key = (provider.value, info.model, *conversation)
        elif thread is not None:
            call.cache_key = (provider.value, info.model, "scope:" + scope, agent, thread)
        call.est_prompt_tokens = info.est_prompt_tokens
        call.max_prompt_tokens = info.max_prompt_tokens
        task = asyncio.current_task()
        if task is not None:
            self._active_tasks.add(task)
        try:
            return await self.forward(
                call, adapter, endpoint, target, raw, data, info, conversation
            )
        except asyncio.CancelledError:
            call.settle(State.ABORTED, None, error="cancelled")
            raise
        except Exception as e:
            call.settle(State.ERROR, 500, error=f"proxy error: {e!r}")
            raise
        finally:
            if task is not None:
                self._active_tasks.discard(task)

    async def forward(
        self,
        call: Call,
        adapter: Adapter,
        endpoint: Endpoint,
        target: str,
        raw: bytes,
        data: dict[str, Any],
        info: RequestInfo,
        conversation: tuple[str, str | None] | None,
    ) -> web.StreamResponse:
        provider = adapter.provider
        request = call.request
        new, injected_usage, injected_diag = self.rewrite(
            adapter, endpoint, data, info, conversation
        )
        try:
            body = raw if new is None else await asyncio.to_thread(encode, new)
            upstream = await self.send(request, provider, target, body)
            if injected_diag and upstream.status == 400:
                call.ttft = time.monotonic() - call.started_mono
                limits = adapter.ratelimit_headers(upstream.headers)
                if limits:
                    self.submit(self.store.save_ratelimit, provider, limits, time.time())
                async with upstream:
                    rejected = await upstream.read()
                if b"diagnostics" not in rejected:
                    return call.relay_bytes(upstream, rejected)
                log.warning("upstream rejected the diagnostics field; disabling cache diagnostics")
                self.diagnostics = False
                new, injected_usage, _ = self.rewrite(adapter, endpoint, data, info, None)
                body = raw if new is None else await asyncio.to_thread(encode, new)
                upstream = await self.send(request, provider, target, body)
            async with upstream:
                call.ttft = time.monotonic() - call.started_mono
                limits = adapter.ratelimit_headers(upstream.headers)
                if limits:
                    self.submit(self.store.save_ratelimit, provider, limits, time.time())
                if upstream.status >= 300:
                    return call.relay_bytes(upstream, await upstream.read())
                if is_event_stream(upstream, info.stream):
                    return await call.relay_stream(
                        upstream, adapter.stream_tracker(endpoint, injected_usage)
                    )
                return await call.relay_json(upstream, endpoint)
        except UPSTREAM_ERRORS as e:
            call.settle(State.ERROR, 502, error=f"upstream unreachable: {e}")
            return self.upstream_failure(provider, e)

    def rewrite(
        self,
        adapter: Adapter,
        endpoint: Endpoint,
        data: dict[str, Any],
        info: RequestInfo,
        conversation: tuple[str, str | None] | None,
    ) -> tuple[dict[str, Any] | None, bool, bool]:
        """Return (new body or None, injected stream usage, injected diagnostics)."""
        provider = adapter.provider
        previous: Any = ...
        if (
            self.diagnostics
            and conversation is not None
            and provider is Provider.ANTHROPIC
            and self.cfg.upstreams[provider] == FIRST_PARTY[provider]
            and "diagnostics" not in data
        ):
            saved = self.last_message.get(conversation)
            previous = saved[1] if saved is not None else None
        new = adapter.rewrite_request(
            endpoint,
            data,
            inject_stream_usage=self.cfg.inject_stream_usage,
            previous_message_id=previous,
        )
        if new is None:
            return None, False, False
        injected_usage = provider is Provider.OPENAI and info.stream
        injected_diag = "diagnostics" in new and "diagnostics" not in data
        return new, injected_usage, injected_diag

    def remember(
        self, conversation: tuple[str, str | None] | None, ts: float, message_id: str | None
    ) -> None:
        if conversation is None or not message_id:
            return
        current = self.last_message.get(conversation)
        if current is not None and current[0] > ts:
            return
        remember_bounded(self.last_message, conversation, (ts, message_id))

    def remember_prompt(
        self, key: tuple[str | None, ...] | None, ts: float, usage: Usage, est_tokens: int
    ) -> None:
        """Keep the newest reported prompt usage per conversation (by arrival time, so a
        slow request settling late does not replace a newer one)."""
        if key is None or usage.prompt_tokens <= 0:
            return
        current = self.last_prompt.get(key)
        if current is not None and current[0] > ts:
            return
        remember_bounded(self.last_prompt, key, (ts, usage, est_tokens))

    async def send(
        self, request: web.Request, provider: Provider, target: str, body: bytes
    ) -> aiohttp.ClientResponse:
        """Send upstream; `target` is the raw (still percent-encoded) path and query."""
        assert self.http is not None
        return await self.http.request(
            request.method,
            URL(self.cfg.upstreams[provider] + target, encoded=True),
            headers=request_headers(request.headers),
            data=body if body else None,
            allow_redirects=False,
        )

    def upstream_failure(self, provider: Provider, error: BaseException) -> web.Response:
        log.error("upstream %s unreachable: %s", self.cfg.upstreams[provider], error)
        message = f"skinflint: could not reach {self.cfg.upstreams[provider]}: {error}"
        return api_error(provider, 502, message)


PROXY = web.AppKey("proxy", Proxy)


class Call:
    """One metered request in flight: relays the response and settles the ledger row once."""

    def __init__(
        self,
        proxy: Proxy,
        request: web.Request,
        record: Record,
        record_id: int,
        segs: Future,
        body: bytes | None,
        *,
        started_mono: float | None = None,
    ) -> None:
        self.proxy = proxy
        self.request = request
        self.record = record
        self.record_id = record_id
        self.segs = segs
        self.body = body
        self.started_mono = time.monotonic() if started_mono is None else started_mono
        self.ttft: float | None = None
        self.settled = False
        self.conversation: tuple[str, str | None] | None = None
        self.cache_key: tuple[str | None, ...] | None = None  # see Proxy.last_prompt
        self.est_prompt_tokens = 0  # pre-flight estimate
        self.max_prompt_tokens = 0  # conservative bound, for streams cut off before usage
        proxy.in_flight.add(record_id)

    def relay_bytes(self, upstream: aiohttp.ClientResponse, data: bytes) -> web.Response:
        """A non-2xx upstream answer, passed through unchanged."""
        self.settle(State.ERROR, upstream.status, error=error_text(data.decode("utf-8", "replace")))
        return web.Response(status=upstream.status, headers=response_headers(upstream), body=data)

    async def relay_json(
        self, upstream: aiohttp.ClientResponse, endpoint: Endpoint
    ) -> web.Response:
        buf = bytearray()
        try:
            async for chunk in upstream.content.iter_any():
                buf.extend(chunk)
        except asyncio.CancelledError:
            upstream.close()
            self.settle_estimated_json(State.ABORTED, None, bytes(buf), "cancelled")
            raise
        except UPSTREAM_ERRORS as e:
            self.settle_estimated_json(
                State.ERROR, 502, bytes(buf), f"upstream response failed: {e!r}"
            )
            return self.proxy.upstream_failure(self.record.provider, e)
        data = bytes(buf)
        adapter = ADAPTERS[self.record.provider]
        try:
            payload = json.loads(data)
            usage, model, upstream_id = adapter.usage_from_json(endpoint, payload)
            diag = adapter.cache_miss_from_json(payload)
            self.settle(
                State.OK,
                upstream.status,
                usage=usage,
                model=model,
                upstream_id=upstream_id,
                diag=diag,
            )
        except Exception as e:  # noqa: BLE001 - never fail the response because metering failed
            self.settle_estimated_json(
                State.OK, upstream.status, data, f"could not read usage: {e}"
            )
        return web.Response(status=upstream.status, headers=response_headers(upstream), body=data)

    def settle_estimated_json(
        self, state: State, status: int | None, partial: bytes, error: str
    ) -> None:
        """Settle a 2xx non-streaming response whose body was cut off or unparseable: bill
        the prompt (cache-aware) plus output estimated from the bytes received so far."""
        chars = output_chars(partial.decode("utf-8", "replace")) if partial else 0
        estimated = estimate_unfinished(Usage(), chars, self.prompt_estimate())
        if estimated is not None:
            note = f"usage estimated from {chars:,} response chars"
            error = f"{error}; {note}"
        self.settle(
            state,
            status,
            usage=estimated or Usage(),
            error=error,
            estimated=estimated is not None,
        )

    async def relay_stream(
        self, upstream: aiohttp.ClientResponse, tracker: StreamTracker
    ) -> web.StreamResponse:
        resp = web.StreamResponse(status=upstream.status, headers=response_headers(upstream))
        state = State.OK
        error: str | None = None
        metering = True
        try:
            await to_client(resp.prepare(self.request))
            async for chunk in upstream.content.iter_any():
                out = chunk
                if metering:
                    try:
                        out = tracker.feed(chunk)
                    except Exception as e:  # noqa: BLE001
                        metering, out, error = False, chunk, f"meter failed: {e}"
                if out:
                    await to_client(resp.write(out))
            if metering:
                try:
                    tail = tracker.close()
                except Exception as e:  # noqa: BLE001
                    metering, tail, error = False, b"", f"meter failed: {e}"
                if tail:
                    await to_client(resp.write(tail))
            # Settle before write_eof so the client's next request sees the released
            # reservation and real cost ahead of it on the single-worker ledger queue.
            if metering:
                if not tracker.finished:
                    state, error = State.ERROR, error or tracker.error or "stream ended early"
                elif tracker.error:
                    state, error = State.ERROR, tracker.error
            self.settle_from(tracker, state, upstream.status, error)
            await to_client(resp.write_eof())
        except ClientGone:
            # Clients may hang up once they have the terminal event (Codex does): that is a
            # complete response, not an abort.
            if not self.settled:
                if not (metering and tracker.finished):
                    state, error = State.ABORTED, "client disconnected"
                elif tracker.error:
                    state, error = State.ERROR, tracker.error
                self.settle_from(tracker, state, upstream.status, error)
            upstream.close()
        except asyncio.CancelledError:
            upstream.close()
            if not self.settled:
                finished = metering and tracker.finished
                if finished and tracker.error:
                    c_state, c_err = State.ERROR, tracker.error
                elif finished:
                    c_state, c_err = State.OK, None
                else:
                    c_state, c_err = State.ABORTED, "cancelled"
                self.settle_from(tracker, c_state, upstream.status, c_err)
            raise
        except UPSTREAM_ERRORS as e:
            if not self.settled:
                self.settle_from(
                    tracker,
                    State.ERROR,
                    upstream.status,
                    f"upstream stream failed: {e!r}",
                )
            drop_client(self.request)
        return resp

    def settle_from(
        self, tracker: StreamTracker, state: State, status: int, error: str | None
    ) -> None:
        diag = (
            getattr(tracker, "cache_miss_reason", None),
            getattr(tracker, "cache_missed_tokens", None),
        )
        usage = tracker.usage
        estimated = None
        chars = getattr(tracker, "streamed_chars", 0)
        refused = tracker.error is not None and usage.is_empty() and not chars
        if state is not State.OK and not tracker.finished and not refused:
            # Cut off before the final usage (Anthropic sends output_tokens last; OpenAI sends
            # nothing until the end): bill what had streamed, marked as an estimate. A stream
            # that opens with the provider's error event (`refused`) generated nothing.
            estimated = estimate_unfinished(usage, chars, self.prompt_estimate())
            if estimated is not None:
                if usage.prompt_tokens:  # the input side is still the provider's report
                    self.proxy.remember_prompt(
                        self.cache_key, self.record.ts, usage, self.est_prompt_tokens
                    )
                usage = estimated
                note = f"usage estimated from {chars:,} streamed chars"
                error = f"{error}; {note}" if error else note
        self.settle(
            state,
            status,
            usage=usage,
            model=tracker.model,
            upstream_id=tracker.upstream_id,
            error=error,
            diag=diag,
            estimated=estimated is not None,
        )

    def prompt_estimate(self) -> Usage:
        """The prompt of a request cut off before usage: split into cache reads, writes and
        uncached input from the previous request of the conversation while its cache is
        still live, else the conservative bound as uncached input (see estimate_prompt)."""
        rec = self.record
        prior = self.proxy.last_prompt.get(self.cache_key) if self.cache_key else None
        if prior is not None:
            ts, usage, est = prior
            if 0 <= rec.ts - ts <= cache_lifetime(rec.provider, usage):
                return estimate_prompt(
                    rec.provider, self.est_prompt_tokens, self.max_prompt_tokens, usage, est
                )
        return estimate_prompt(rec.provider, self.est_prompt_tokens, self.max_prompt_tokens)

    def settle(
        self,
        state: State,
        status: int | None,
        *,
        usage: Usage | None = None,
        model: str | None = None,
        upstream_id: str | None = None,
        error: str | None = None,
        diag: tuple[str | None, int | None] = (None, None),
        estimated: bool = False,
    ) -> None:
        """Compute cost and queue the ledger update. Synchronous so cancellation cannot skip it.
        `estimated`: the usage is skinflint's estimate, not the provider's report."""
        if self.settled:
            return
        self.settled = True
        proxy, rec = self.proxy, self.record
        proxy.in_flight.discard(self.record_id)
        # The reported model prices the request (an alias can resolve to a dated snapshot), but
        # the ledger keeps the requested id: budget rules match it, at admission and in spend.
        priced = model or rec.model
        rec.model = rec.model or priced
        rec.state = state
        rec.status = status
        rec.usage = usage or Usage()
        rec.upstream_id = upstream_id
        rec.error = error
        rec.cache_miss_reason, rec.cache_missed_tokens = diag
        rec.duration_ms = max(0, int((time.monotonic() - self.started_mono) * 1000))
        rec.ttft_ms = max(0, int(self.ttft * 1000)) if self.ttft is not None else None
        try:
            rec.cost_usd, rec.cost_estimated = proxy.pricing.cost(rec.provider, priced, rec.usage)
            rec.cost_estimated = rec.cost_estimated or estimated
        except Exception as e:  # noqa: BLE001
            rec.cost_usd, rec.cost_estimated = 0.0, True
            log.warning("could not price %s: %s", priced, e)
        rec.reserved_usd = 0.0
        rec.reserved_tokens = 0
        if state is State.OK:
            proxy.remember(self.conversation, rec.ts, upstream_id)
        if not estimated:
            proxy.remember_prompt(self.cache_key, rec.ts, rec.usage, self.est_prompt_tokens)
        if self.segs.done():
            self.write(self.segs)
        else:
            proxy.submit(proxy.store.finish, self.record_id, rec, None, self.body)
            self.segs.add_done_callback(self.write_profile)
        log_record(rec)

    def _extract_segments(self, future: Future) -> list[Segment] | None:
        try:
            segs = future.result()
            if segs is not None and self.record.usage.prompt_tokens:
                segments.calibrate(segs, self.record.usage.prompt_tokens)
            return segs
        except Exception as e:  # noqa: BLE001 - a profile is optional; the ledger row is not
            log.warning("could not profile request %s: %s", self.record_id, e)
            return None

    def write(self, future: Future) -> None:
        """Queue the settled row and profile together when segmentation is already done."""
        segs = self._extract_segments(future)
        self.proxy.submit(self.proxy.store.finish, self.record_id, self.record, segs, self.body)
        self.proxy.done_profile(future)

    def write_profile(self, future: Future) -> None:
        """Queue the profile once background segmentation finishes for an already-settled row."""
        segs = self._extract_segments(future)
        if segs is not None:
            self.proxy.submit(self.proxy.store.save_profile, self.record_id, segs)
        self.proxy.done_profile(future)


# -- helpers -------------------------------------------------------------------------------


def remember_bounded(cache: OrderedDict[Any, Any], key: Any, value: Any) -> None:
    """Insert or refresh `key` as the newest entry, dropping the oldest past
    MAX_CONVERSATIONS."""
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > MAX_CONVERSATIONS:
        cache.popitem(last=False)


def is_free_post(path: str) -> bool:
    """True for free token-counting POST endpoints that stay open when unmetered = 'block'."""
    norm = path.rstrip("/")
    return norm in FREE_POSTS or norm.endswith("/responses/input_tokens")


def first_thread_item(endpoint: Endpoint, data: dict[str, Any]) -> Any:
    """The first non-system item of a conversation array, used to separate unrelated
    conversations that share tools and a system prompt."""
    if endpoint is Endpoint.RESPONSES:
        inp = data.get("input")
        if not isinstance(inp, list):
            return None
        for item in inp:
            if isinstance(item, dict) and item.get("role") in ("system", "developer"):
                continue
            return item
        return None
    messages = data.get("messages")
    if not isinstance(messages, list):
        return None
    if endpoint is Endpoint.CHAT:
        for msg in messages:
            if isinstance(msg, dict) and msg.get("role") in ("system", "developer"):
                continue
            return msg
        return None
    return messages[0] if messages else None


def prepare(
    adapter: Adapter, endpoint: Endpoint, raw: bytes
) -> tuple[dict[str, Any], RequestInfo, str, str | None]:
    """Parse a metered request body; fingerprint its agent and hash its first message
    (CPU-bound; runs off the event loop)."""
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("body is not a JSON object")
    info = adapter.parse_request(endpoint, data)
    head = segments.segment(adapter.provider, endpoint, agent_head(endpoint, data))
    first = first_thread_item(endpoint, data)
    thread = None
    if first is not None:
        text = segments.canonical(first)
        digest = hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()
        thread = "m:" + digest[:16]
    return data, info, segments.fingerprint(head), thread


def agent_head(endpoint: Endpoint, data: dict[str, Any]) -> dict[str, Any]:
    """The parts of a body that identify the agent (tools, system prompt), without the
    conversation, so fingerprinting stays cheap however long the session gets."""
    if endpoint is Endpoint.CHAT:
        messages = data.get("messages")
        system = [
            m
            for m in (messages if isinstance(messages, list) else [])
            if isinstance(m, dict) and m.get("role") in ("system", "developer")
        ]
        return {**data, "messages": system}
    return {k: v for k, v in data.items() if k not in ("messages", "input")}


def encode(body: dict[str, Any]) -> bytes:
    try:
        return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    except UnicodeEncodeError:  # a lone surrogate: JSON can only carry it as an escape
        return json.dumps(body, separators=(",", ":")).encode()


async def to_client(aw: Awaitable[T]) -> T:
    """Await a write to the downstream client; a closed connection raises ClientGone."""
    try:
        return await aw
    except ConnectionError as e:
        raise ClientGone(str(e)) from e


def drop_client(request: web.Request) -> None:
    """Close the client connection without finishing the response, so a truncated upstream
    answer reaches the client as a truncated answer rather than a clean end of stream."""
    if request.transport is not None:
        request.transport.close()


def log_failure(future: Future) -> None:
    if not future.cancelled() and future.exception() is not None:
        log.error("ledger write failed: %s", future.exception())


def split_scope(path: str) -> tuple[str, str]:
    """'/s/<scope>/v1/messages' -> ('<scope>', '/v1/messages'); otherwise ('default', path)."""
    if not path.startswith("/s/"):
        return "default", path
    rest = path[3:]
    scope, sep, tail = rest.partition("/")
    if not scope:
        raise ValueError("empty scope in /s/<scope>/ path")
    return unquote(scope), "/" + tail if sep else "/"


def request_headers(headers: Mapping[str, str]) -> CIMultiDict[str]:
    out: CIMultiDict[str] = CIMultiDict()
    for key, value in headers.items():
        lower = key.lower()
        if lower in DROP_REQUEST or lower.startswith("x-skinflint-"):
            continue
        if lower == "content-encoding" and value.isascii() and value.lower() in DECODED_ENCODINGS:
            continue  # aiohttp decoded the body; we forward it decoded
        out.add(key, value)
    return out


def response_headers(upstream: aiohttp.ClientResponse) -> CIMultiDict[str]:
    out: CIMultiDict[str] = CIMultiDict()
    for key, value in upstream.headers.items():
        if key.lower() not in DROP_RESPONSE:
            out.add(key, value)
    return out


def is_plan_traffic(headers: Mapping[str, str]) -> bool:
    """Subscription logins: Claude (OAuth beta flag) or ChatGPT (Codex account header)."""
    return "oauth-" in headers.get("anthropic-beta", "") or "chatgpt-account-id" in headers


def is_event_stream(upstream: aiohttp.ClientResponse, requested: bool) -> bool:
    """SSE by content type; without one, trust the request (Codex's ChatGPT backend sends none)."""
    content_type = upstream.headers.get("content-type", "").lower()
    if content_type:
        return content_type.startswith("text/event-stream")
    return requested


def plain_error(status: int, message: str) -> web.Response:
    return web.json_response(
        {
            "type": "error",
            "error": {"type": "invalid_request_error", "message": f"skinflint: {message}"},
        },
        status=status,
        headers={"x-should-retry": "false"},
    )


def api_error(
    provider: Provider, status: int, message: str, kind: str | None = None
) -> web.Response:
    """An error in the provider's own shape (for failures that are not budget refusals)."""
    if provider is Provider.ANTHROPIC:
        body: dict[str, Any] = {
            "type": "error",
            "error": {"type": kind or "api_error", "message": message},
        }
    else:
        body = {
            "error": {
                "message": message,
                "type": kind or "server_error",
                "param": None,
                "code": None,
            }
        }
    return web.json_response(body, status=status)


def error_text(text: str) -> str:
    try:
        data = json.loads(text)
        err = data.get("error", data) if isinstance(data, dict) else data
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])[:500]
    except ValueError:
        pass
    return text.strip()[:500]


def short(session: str | None) -> str:
    return session[:8] if session else "-"


def log_record(rec: Record) -> None:
    from skinflint import fmt

    u = rec.usage
    hit = u.cache_hit_rate
    parts = [
        rec.scope,
        short(rec.session),
        rec.model,
        f"in {fmt.tokens(u.prompt_tokens)}"
        + (f" ({fmt.percent(hit)} cached)" if hit is not None else ""),
        f"out {fmt.tokens(u.output_tokens)}",
        fmt.money(rec.cost_usd) + ("~" if rec.cost_estimated else ""),
        fmt.duration((rec.duration_ms or 0) / 1000),
    ]
    if rec.cache_miss_reason:
        parts.append(f"cache miss: {rec.cache_miss_reason}")
    if rec.state is not State.OK:
        parts.append(f"{rec.state.value.upper()} {rec.status or ''} {rec.error or ''}".strip())
    log.info("  ".join(parts))


# -- running -------------------------------------------------------------------------------


def create_app(cfg: Config, store: Store, pricing: Pricing, budget: Budget) -> web.Application:
    """The proxy as an aiohttp application; the caller owns (and closes) the store."""
    return Proxy(cfg, store, pricing, budget).app()


def build(cfg: Config) -> tuple[Proxy, Store]:
    store = Store(cfg.db_path)
    store.mark_lost(time.time() - PENDING_TTL)
    pricing = Pricing.load(cfg.prices, unknown_model=cfg.unknown_model)
    budget = Budget(cfg.budgets, store, pricing, reserve=cfg.reserve, config_path=cfg.source)
    return Proxy(cfg, store, pricing, budget), store


def reuse_address() -> bool:
    """SO_REUSEADDR for the listener. On POSIX it only lets a restart bind over connections
    in TIME_WAIT; on Windows it would let a second process bind the same port while this one
    listens, so it stays off there (and `_listen_sockets` binds exclusively instead)."""
    return sys.platform != "win32"


def _listen_sockets(host: str, port: int, sock_mod: Any = socket) -> list[socket.socket]:
    """Non-blocking listening sockets, one per address `host` resolves to (every interface
    for "", as aiohttp's TCPSite binds), that no other process can share the port with
    (SO_EXCLUSIVEADDRUSE, Windows only). Port 0 picks one free port for all of them."""
    infos = sock_mod.getaddrinfo(
        host or None, port, type=sock_mod.SOCK_STREAM, flags=sock_mod.AI_PASSIVE
    )
    socks: list[socket.socket] = []
    seen: set[tuple[int, str]] = set()
    try:
        for family, kind, proto, _, addr in infos:
            if (family, addr[0]) in seen:
                continue
            seen.add((family, addr[0]))
            sock = sock_mod.socket(family, kind, proto)
            socks.append(sock)
            sock.setsockopt(sock_mod.SOL_SOCKET, sock_mod.SO_EXCLUSIVEADDRUSE, 1)
            if family == sock_mod.AF_INET6:
                # IPv6 and IPv4 get a socket each, so the IPv6 one must not claim IPv4 too.
                sock.setsockopt(sock_mod.IPPROTO_IPV6, sock_mod.IPV6_V6ONLY, 1)
            sock.bind((addr[0], port, *addr[2:]))
            sock.listen()
            sock.setblocking(False)
            port = port or sock.getsockname()[1]
    except BaseException:
        for sock in socks:
            sock.close()
        raise
    return socks


def _install_sigterm(
    loop: asyncio.AbstractEventLoop, stop: asyncio.Event
) -> Callable[[], None] | None:
    """Arrange for SIGTERM to trigger a clean shutdown (settling in-flight requests)."""
    if sys.platform != "win32":
        try:
            loop.add_signal_handler(signal.SIGTERM, stop.set)
        except (NotImplementedError, RuntimeError):
            return None

        def restore_posix() -> None:
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.remove_signal_handler(signal.SIGTERM)

        return restore_posix

    if threading.current_thread() is not threading.main_thread():
        return None

    def on_sigterm(_signum: int, _frame: Any) -> None:
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(stop.set)

    try:
        prev = signal.signal(signal.SIGTERM, on_sigterm)
    except (OSError, ValueError):
        return None

    def restore_win() -> None:
        with contextlib.suppress(OSError, ValueError):
            signal.signal(signal.SIGTERM, prev)

    return restore_win


async def _serve(
    cfg: Config,
    ready: threading.Event | None = None,
    holder: dict | None = None,
    *,
    shutdown_timeout: float = SHUTDOWN_TIMEOUT,
) -> None:
    proxy, store = build(cfg)
    try:
        runner = web.AppRunner(
            proxy.app(),
            access_log=None,
            handle_signals=False,
            shutdown_timeout=shutdown_timeout,
        )
        await runner.setup()
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        restore_sigterm: Callable[[], None] | None = None
        try:
            sites: list[web.BaseSite]
            socks: list[socket.socket] = []
            if sys.platform == "win32":
                socks = _listen_sockets(cfg.host, cfg.port)
                sites = [web.SockSite(runner, s) for s in socks]
            else:
                sites = [web.TCPSite(runner, cfg.host, cfg.port, reuse_address=reuse_address())]
            started_sites = 0
            try:
                for site in sites:
                    await site.start()
                    started_sites += 1
            except BaseException:
                for sock in socks[started_sites:]:
                    sock.close()
                raise
            port = runner.addresses[0][1] if runner.addresses else cfg.port
            if ready is None and hasattr(signal, "SIGTERM"):
                restore_sigterm = _install_sigterm(loop, stop)
            if holder is not None:
                holder.update(port=port, stop=stop, loop=loop)
            if ready is not None:
                ready.set()
            await stop.wait()
        finally:
            if restore_sigterm is not None:
                restore_sigterm()
            await runner.cleanup()
    finally:
        store.close()


def serve(cfg: Config) -> None:
    """Run the proxy in the foreground until interrupted."""
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_serve(cfg))


@contextlib.contextmanager
def embedded(cfg: Config) -> Iterator[str]:
    """Run a proxy on a background thread; yield its base URL (``http://127.0.0.1:<port>``)."""
    ready = threading.Event()
    holder: dict[str, Any] = {}
    errors: list[BaseException] = []

    def target() -> None:
        try:
            asyncio.run(_serve(cfg, ready, holder))
        except BaseException as e:  # noqa: BLE001
            errors.append(e)
            ready.set()

    thread = threading.Thread(target=target, name="skinflint-proxy", daemon=True)
    thread.start()
    ready.wait()
    if errors:
        thread.join(timeout=10)
        raise errors[0]
    host = f"[{cfg.host}]" if ":" in cfg.host else cfg.host
    try:
        yield f"http://{host}:{holder['port']}"
    finally:
        with contextlib.suppress(RuntimeError):
            holder["loop"].call_soon_threadsafe(holder["stop"].set)
        thread.join(timeout=10)
        if errors:
            raise errors[0]

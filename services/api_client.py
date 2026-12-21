import asyncio
import json as _json
import logging
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional, Sequence

import aiohttp
import aiosqlite
import yarl
from multidict import CIMultiDict, CIMultiDictProxy

logger = logging.getLogger("discord_bot")

# Automatic batching (APIClient._batched): how long a call waits for company,
# and the most procedures / URL length one batch request may carry.
_BATCH_WINDOW_S = 0.025
_BATCH_MAX = 50
_BATCH_MAX_URL = 6000
_NO_INPUT = object()  # a procedure called without input


def _settle(fut: asyncio.Future, *, result: Any = None, exc: Optional[BaseException] = None) -> None:
    """Hand a batched call its answer, unless its caller already gave up."""
    if fut.done():
        return
    if exc is not None:
        fut.set_exception(exc)
    else:
        fut.set_result(result)


# ── shared API usage tracker ──────────────────────────────────────────────
# Per minute, how many HTTP requests every APIClient in this process made, by
# source (discord-bot / data-fetcher / rijksoverheid-web …), calling function,
# key, procedure and status — for the hidden /api-usage dashboard. Counts only
# (it used to keep one row per call for 30 days: 42 GB), kept for a week.
# ``requests`` is what the rate limit counts (one per HTTP request, a batch
# included, shared out over the procedures in it); ``procs`` the procedures.
# Buffered in memory and flushed periodically so logging never adds latency.
_USAGE_DB_PATH = os.getenv("RW_API_USAGE_DB_PATH", "database/api_usage_stats.db")
_USAGE_FLUSH_INTERVAL = 5.0
_USAGE_RETENTION_DAYS = 7
_usage_buffer: dict[tuple, list[float]] = {}
_usage_flush_task: Optional[asyncio.Task] = None
_usage_last_prune_at: float = 0.0

_USAGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS api_usage (
    minute TEXT NOT NULL,
    source TEXT NOT NULL,
    caller TEXT NOT NULL,
    key_index INTEGER NOT NULL,
    endpoint TEXT NOT NULL,
    status INTEGER NOT NULL,
    requests REAL NOT NULL,
    procs INTEGER NOT NULL,
    PRIMARY KEY (minute, source, caller, key_index, endpoint, status)
) WITHOUT ROWID;
"""

# Thin wrappers around get()/post() in the callers; the function that called
# the wrapper is the interesting one.
_CALLER_WRAPPERS = frozenset({
    "_call", "_call_get", "_call_post", "_fetch", "_get", "_post", "call", "fetch",
    "_api_get", "_api_call", "_safe_call", "get", "post", "batch_get",
})


def _caller_label() -> str:
    """``module.function`` of the code that asked for this call: the first frame
    outside this file and outside the thin ``_call``-style wrappers."""
    fallback = None
    f = sys._getframe(1)
    while f is not None:
        code = f.f_code
        if code.co_filename != __file__:
            name = f"{os.path.splitext(os.path.basename(code.co_filename))[0]}.{code.co_name}"
            if code.co_name not in _CALLER_WRAPPERS:
                return name
            fallback = fallback or name
        f = f.f_back
    return fallback or "?"


def _record_api_call(
    source: str, key_index: int, usage: list[tuple[str, str]], status: Optional[int]
) -> None:
    """One HTTP request; *usage* = (caller, procedure) per procedure in it."""
    minute = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M")
    share = 1.0 / max(1, len(usage))
    for caller, endpoint in usage:
        key = (minute, source, caller, key_index, endpoint.strip("/"), status or 0)
        slot = _usage_buffer.setdefault(key, [0.0, 0])
        slot[0] += share
        slot[1] += 1
    global _usage_flush_task
    if _usage_flush_task is None or _usage_flush_task.done():
        try:
            loop = asyncio.get_running_loop()
            _usage_flush_task = loop.create_task(_usage_flush_loop())
        except RuntimeError:
            pass  # no running loop (e.g. called outside async context) — will flush on next call


async def _usage_flush_loop() -> None:
    while True:
        await asyncio.sleep(_USAGE_FLUSH_INTERVAL)
        await _flush_usage_buffer()


async def _flush_usage_buffer() -> None:
    global _usage_buffer, _usage_last_prune_at
    if not _usage_buffer:
        return
    batch, _usage_buffer = _usage_buffer, {}
    try:
        os.makedirs(os.path.dirname(_USAGE_DB_PATH) or ".", exist_ok=True)
        async with aiosqlite.connect(_USAGE_DB_PATH, timeout=30) as conn:
            await conn.execute("PRAGMA journal_mode=WAL")
            await conn.executescript(_USAGE_SCHEMA)
            await conn.executemany(
                "INSERT INTO api_usage (minute, source, caller, key_index, endpoint, status, requests, procs) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO UPDATE SET "
                "requests = requests + excluded.requests, procs = procs + excluded.procs",
                [(*k, v[0], v[1]) for k, v in batch.items()],
            )
            now = time.monotonic()
            if now - _usage_last_prune_at > 3600:
                cutoff = (datetime.now(timezone.utc) - timedelta(days=_USAGE_RETENTION_DAYS)).strftime("%Y-%m-%dT%H:%M")
                await conn.execute("DELETE FROM api_usage WHERE minute < ?", (cutoff,))
                _usage_last_prune_at = now
            await conn.commit()
    except Exception:
        logger.warning("api_client: failed to flush usage stats", exc_info=True)


class APIClient:
    """
    Async API client with retries, exponential backoff and API-key rotation.

    - Supports passing an ordered list of API keys (`api_keys`) which will be rotated
      when the server returns rate-limit / auth errors.
    - Implements retries with exponential backoff for transient errors (5xx, 429, network).
    """

    def __init__(
        self,
        base_url: str,
        concurrency: int = 10,
        timeout: int = 30,
        headers: Optional[Dict[str, str]] = None,
        api_keys: Optional[Sequence[str]] = None,
        source: str = "unknown",
        auto_batch: bool = True,
    ) -> None:
        # Labels every call this client makes in the shared usage tracker
        # (see _record_api_call below) — e.g. "discord-bot", "data-fetcher",
        # "rijksoverheid-web". Purely for the /api-usage dashboard.
        self._source = source
        # Automatic tRPC batching (see _batched): single query calls made within
        # a few milliseconds of each other go out as ONE HTTP request. The rate
        # limit (500 requests a minute per account, shared by all its keys)
        # counts a batch once, however many procedures it holds.
        self._auto_batch = auto_batch
        self._batch_queue: list[tuple[str, Any, asyncio.Future, str]] = []
        self._batch_timer: Optional[asyncio.TimerHandle] = None
        self._batch_tasks: set[asyncio.Task] = set()
        self.base_url = base_url.rstrip("/")
        self._session: Optional[aiohttp.ClientSession] = None
        self._semaphore = asyncio.Semaphore(concurrency)
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        # fallback headers provided by caller
        self._base_headers: Dict[str, str] = dict(headers or {})
        self.last_success_at: Optional[datetime] = None
        self.last_failure_at: Optional[datetime] = None
        self.last_error: Optional[str] = None
        self.last_status: Optional[int] = None
        self.is_available: Optional[bool] = None

        # API key rotation
        self._api_keys = list(api_keys) if api_keys else []
        self._key_index = 0
        self._key_rate_limited_until: Dict[int, float] = {}
        if self._api_keys:
            # ensure header contains the active API key
            self._base_headers["x-api-key"] = self._api_keys[self._key_index]

    def _set_active_key_index(self, key_index: int) -> None:
        self._key_index = key_index
        self._base_headers["x-api-key"] = self._api_keys[self._key_index]

    async def start(self) -> None:
        if self._session is None:
            self._session = aiohttp.ClientSession(timeout=self._timeout)
            logger.info("APIClient session started with %d API key(s)", len(self._api_keys))

    async def close(self) -> None:
        if self._session:
            await self._session.close()
            self._session = None
            logger.info("APIClient session closed")

    def _record_success(self, status: int) -> None:
        self.last_success_at = datetime.now(timezone.utc)
        self.last_status = status
        self.last_error = None
        self.is_available = True

    def _record_failure(self, error: object, status: Optional[int] = None) -> None:
        self.last_failure_at = datetime.now(timezone.utc)
        self.last_status = status
        self.last_error = str(error)
        self.is_available = False

    def status_snapshot(self) -> dict[str, object]:
        return {
            "available": self.is_available,
            "last_success_at": self.last_success_at,
            "last_failure_at": self.last_failure_at,
            "last_error": self.last_error,
            "last_status": self.last_status,
            "base_url": self.base_url,
        }

    def _rotate_key(self) -> None:
        if not self._api_keys:
            return
        next_index = (self._key_index + 1) % len(self._api_keys)
        self._set_active_key_index(next_index)
        logger.warning(
            "Rotated API key: now using key %d/%d",
            self._key_index + 1, len(self._api_keys),
        )

    def _mark_key_rate_limited(
        self, key_index: int, retry_after: Optional[float], fallback_wait: float
    ) -> None:
        if not self._api_keys:
            return
        wait_seconds = retry_after if retry_after is not None else fallback_wait
        wait_seconds = max(wait_seconds, 0.0)
        now = asyncio.get_running_loop().time()
        limited_until = now + wait_seconds
        current_until = self._key_rate_limited_until.get(key_index, 0.0)
        if limited_until > current_until:
            self._key_rate_limited_until[key_index] = limited_until

    def _next_available_key_index(self) -> Optional[int]:
        if not self._api_keys:
            return None
        now = asyncio.get_running_loop().time()
        key_count = len(self._api_keys)
        for offset in range(1, key_count + 1):
            idx = (self._key_index + offset) % key_count
            if self._key_rate_limited_until.get(idx, 0.0) <= now:
                return idx
        return None

    def _seconds_until_next_key_available(self) -> float:
        if not self._api_keys:
            return 0.0
        now = asyncio.get_running_loop().time()
        soonest = min(
            self._key_rate_limited_until.get(i, 0.0) for i in range(len(self._api_keys))
        )
        return max(soonest - now, 0.0)

    def _acquire_key_for_attempt(self) -> int:
        """Round-robin: return the next non-rate-limited key index and advance the pointer.

        Each concurrent request gets a different key so all keys are used at equal rate.
        If all keys are currently rate-limited, returns the current index (caller will sleep).
        """
        if not self._api_keys:
            return 0
        now = asyncio.get_running_loop().time()
        key_count = len(self._api_keys)
        for offset in range(key_count):
            idx = (self._key_index + offset) % key_count
            if self._key_rate_limited_until.get(idx, 0.0) <= now:
                # Advance pointer past this key so the next caller gets a different one
                self._key_index = (idx + 1) % key_count
                self._base_headers["x-api-key"] = self._api_keys[idx]
                return idx
        # All keys are rate-limited — return current without advancing
        return self._key_index

    async def _request(self, method: str, path: str, **kwargs) -> Any:
        if self._session is None:
            raise RuntimeError("APIClient not started; call start() first")

        url = f"{self.base_url}{path}"
        # (caller, procedure) per procedure in this request, for the usage stats
        usage = kwargs.pop("_usage", None)
        if usage is None:
            caller = _caller_label()
            usage = [(caller, p) for p in path.strip("/").split(",")]

        attempts = 0
        max_attempts = 5
        backoff = 1.0
        # Waits (rate limit, auth rotation, 5xx backoff) happen here, at the top
        # of the next attempt, OUTSIDE the semaphore: sleeping while holding a
        # slot let a burst of rate-limited background calls fill every slot for
        # seconds, stalling unrelated requests that had done nothing wrong.
        pending_sleep = 0.0

        while attempts < max_attempts:
            # Never send while every key is known to be rate-limited: wait for
            # the first one to free up instead of earning another 429.
            pending_sleep = max(pending_sleep, self._seconds_until_next_key_available())
            if pending_sleep > 0:
                await asyncio.sleep(pending_sleep)
                pending_sleep = 0.0
            attempts += 1
            # Round-robin: pick next available API key for this attempt
            attempt_key_index = self._acquire_key_for_attempt()
            try:
                # merge default headers with per-call headers
                call_kwargs = dict(kwargs)
                call_headers = dict(self._base_headers)
                # Pin the key for this specific attempt so concurrent requests
                # don't interfere with each other's key selection.
                if self._api_keys:
                    call_headers["x-api-key"] = self._api_keys[attempt_key_index]
                # Always pop "headers" (may be None from default args) before merging,
                # so setdefault / direct assignment is never blocked by a None value.
                per_call_headers = call_kwargs.pop("headers", None)
                if per_call_headers:
                    call_headers.update(per_call_headers)
                if call_headers:
                    call_kwargs["headers"] = call_headers

                async with self._semaphore:
                    async with self._session.request(
                        method, url, **call_kwargs
                    ) as resp:
                        status = resp.status
                        _record_api_call(self._source, attempt_key_index, usage, status)
                        # success
                        if 200 <= status < 300:
                            self._record_success(status)
                            try:
                                return await resp.json()
                            except Exception:
                                return await resp.text()

                        # handle rate limiting: respect Retry-After if provided
                        if status == 429:
                            retry_after = None
                            try:
                                ra = resp.headers.get("Retry-After")
                                if ra is not None:
                                    retry_after = float(ra)
                            except Exception:
                                retry_after = None

                            logger.warning(
                                "Rate-limited on %s (429, key %d/%d). Retry-after=%s, attempt %d/%d",
                                url,
                                attempt_key_index + 1,
                                len(self._api_keys) if self._api_keys else 0,
                                retry_after,
                                attempts,
                                max_attempts,
                            )

                            if self._api_keys:
                                self._mark_key_rate_limited(
                                    attempt_key_index, retry_after, backoff
                                )
                                next_idx = self._next_available_key_index()
                                if next_idx is not None:
                                    logger.warning(
                                        "Rate-limited: key %d/%d → switching to key %d/%d",
                                        attempt_key_index + 1, len(self._api_keys),
                                        next_idx + 1, len(self._api_keys),
                                    )
                                    if attempts < max_attempts:
                                        continue

                                sleep_for = self._seconds_until_next_key_available()
                                if sleep_for <= 0:
                                    sleep_for = (
                                        retry_after
                                        if retry_after is not None
                                        else backoff
                                    )
                                now_t = asyncio.get_running_loop().time()
                                n_limited = sum(
                                    1 for i in range(len(self._api_keys))
                                    if self._key_rate_limited_until.get(i, 0.0) > now_t
                                )
                                logger.warning(
                                    "Rate-limited: %d/%d API keys exhausted; waiting %.2fs before retry",
                                    n_limited, len(self._api_keys), sleep_for,
                                )
                                pending_sleep = sleep_for
                            else:
                                pending_sleep = (
                                    retry_after if retry_after is not None else backoff
                                )

                            backoff = min(backoff * 2, 30.0)
                            if attempts < max_attempts:
                                continue
                            # fallthrough to raise after loop

                        # rotate on auth failures and retry once
                        if status in (401, 403):
                            logger.warning(
                                "Auth error %s on %s - rotating key if possible",
                                status,
                                url,
                            )
                            if self._api_keys:
                                # Park the failing key briefly so the retry
                                # really goes to another key (round-robin can
                                # hand the same key back under concurrency;
                                # e.g. a banned account only fails some calls).
                                if len(self._api_keys) > 1:
                                    self._mark_key_rate_limited(
                                        attempt_key_index, None, 5.0
                                    )
                                self._rotate_key()
                                pending_sleep = 0.5
                                if attempts < max_attempts:
                                    continue

                        # retry on server errors
                        if 500 <= status < 600 and attempts < max_attempts:
                            logger.warning(
                                "Server error %s on %s - retrying after %s seconds",
                                status,
                                url,
                                backoff,
                            )
                            pending_sleep = backoff
                            backoff = min(backoff * 2, 30.0)
                            continue

                        if status == 400:
                            try:
                                error_data = await resp.json()
                                logger.error("Bad request to %s: %s", url, error_data)
                            except Exception:
                                logger.error(
                                    "Bad request to %s with status 400 and non-JSON response",
                                    url,
                                )
                            self._record_failure(f"HTTP {status}", status=status)
                            resp.raise_for_status()

                        # otherwise raise the status error
                        self._record_failure(f"HTTP {status}", status=status)
                        resp.raise_for_status()
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                # ClientResponseError (from resp.raise_for_status() above) was
                # already recorded at the `status = resp.status` point; only
                # genuine network-level failures (no response at all) are new here.
                if not isinstance(e, aiohttp.ClientResponseError):
                    _record_api_call(self._source, attempt_key_index, usage, None)
                # 4xx errors are definitive (not transient) — don't retry them
                if isinstance(e, aiohttp.ClientResponseError) and 400 <= e.status < 500:
                    raise
                logger.warning(
                    "API request error %s - attempt %d/%d",
                    str(e),
                    attempts,
                    max_attempts,
                )
                if attempts < max_attempts:
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 30.0)
                    continue
                status = (
                    e.status if isinstance(e, aiohttp.ClientResponseError) else None
                )
                self._record_failure(e, status=status)
                raise
        self._record_failure("Max API attempts exhausted")
        raise RuntimeError("Max API attempts exhausted")

    async def get(
        self,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        json: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Any:
        caller = _caller_label()
        batchable = self._batchable("GET", path, params, json, headers)
        if batchable:
            return await self._batched(*batchable, caller)
        return await self._request(
            "GET", path, params=params, json=json, headers=headers,
            _usage=[(caller, p) for p in path.strip("/").split(",")],
        )

    async def post(
        self,
        path: str,
        json: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Any:
        caller = _caller_label()
        batchable = self._batchable("POST", path, None, json, headers)
        if batchable:
            return await self._batched(*batchable, caller)
        return await self._request("POST", path, json=json, headers=headers,
                                   _usage=[(caller, path)])

    # ── automatic batching ──────────────────────────────────────────────────
    # A call is queued for _BATCH_WINDOW_S; everything queued meanwhile (up to
    # _BATCH_MAX, or a URL of _BATCH_MAX_URL characters) goes out as one tRPC
    # batch request: GET /a,b,c?batch=1&input={"0":…,"1":…,"2":…}. Each caller
    # gets exactly what a single call would have given: the same
    # {"result": {"data": …}} answer, or an aiohttp.ClientResponseError with
    # the procedure's own HTTP status (the batch answers 207 when only some
    # procedures fail).

    def _batchable(
        self, method: str, path: str, params: Optional[Dict[str, Any]],
        json: Optional[Dict[str, Any]], headers: Optional[Dict[str, str]],
    ) -> Optional[tuple[str, Any]]:
        """(procedure, input) when this call can join a batch, else None."""
        if not self._auto_batch or headers:
            return None
        proc = path.strip("/")
        if not proc or "," in proc or "/" in proc or "?" in proc:
            return None
        if method == "GET":
            if json is not None:
                return None
            if not params:
                return proc, _NO_INPUT
            if set(params) != {"input"}:
                return None
            try:
                return proc, _json.loads(params["input"])
            except (TypeError, ValueError):
                return None
        # POST is used for some queries too; only those can go in a GET batch
        # (never a mutation: those don't start with get/fetch).
        verb = proc.rsplit(".", 1)[-1]
        if method == "POST" and json is not None and verb.startswith(("get", "fetch")):
            return proc, json
        return None

    async def _batched(self, proc: str, inp: Any, caller: str) -> Any:
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._batch_queue.append((proc, inp, fut, caller))
        if len(self._batch_queue) >= _BATCH_MAX:
            self._flush_batch()
        elif self._batch_timer is None:
            self._batch_timer = loop.call_later(_BATCH_WINDOW_S, self._flush_batch)
        return await fut

    def _flush_batch(self) -> None:
        if self._batch_timer is not None:
            self._batch_timer.cancel()
            self._batch_timer = None
        items, self._batch_queue = self._batch_queue, []
        if not items:
            return
        task = asyncio.get_running_loop().create_task(self._send_batch(items))
        self._batch_tasks.add(task)
        task.add_done_callback(self._batch_tasks.discard)

    @staticmethod
    def _split_for_url(items: list) -> list[list]:
        groups: list[list] = []
        size = 0
        for it in items:
            proc, inp = it[0], it[1]
            # URL-encoded JSON grows roughly 1.5x
            cost = len(proc) + 1 + (0 if inp is _NO_INPUT else int(len(_json.dumps(inp)) * 1.6) + 8)
            if not groups or size + cost > _BATCH_MAX_URL:
                groups.append([])
                size = 0
            groups[-1].append(it)
            size += cost
        return groups

    def _item_error(self, proc: str, status: int, message: str) -> aiohttp.ClientResponseError:
        url = yarl.URL(f"{self.base_url}/{proc}")
        info = aiohttp.RequestInfo(url, "GET", CIMultiDictProxy(CIMultiDict()), url)
        return aiohttp.ClientResponseError(info, (), status=status, message=message)

    async def _send_batch(self, items: list) -> None:
        for group in self._split_for_url(items):
            futs = [it[2] for it in group]
            if len(group) == 1:
                proc, inp, fut, caller = group[0]
                params = None if inp is _NO_INPUT else {"input": _json.dumps(inp)}
                try:
                    result = await self._request("GET", f"/{proc}", params=params, _usage=[(caller, proc)])
                except BaseException as exc:  # handed to the caller, like a direct call
                    _settle(fut, exc=exc)
                    if isinstance(exc, asyncio.CancelledError):
                        raise
                else:
                    _settle(fut, result=result)
                continue

            path = "/" + ",".join(it[0] for it in group)
            input_map = {str(i): it[1] for i, it in enumerate(group) if it[1] is not _NO_INPUT}
            usage = [(it[3], it[0]) for it in group]
            try:
                resp = await self._request(
                    "GET", path, params={"batch": "1", "input": _json.dumps(input_map)}, _usage=usage,
                )
            except aiohttp.ClientResponseError as exc:
                # A 4xx for the whole batch means every procedure failed with it.
                for it in group:
                    _settle(it[2], exc=self._item_error(it[0], exc.status, exc.message))
                continue
            except BaseException as exc:
                for fut in futs:
                    _settle(fut, exc=exc)
                if isinstance(exc, asyncio.CancelledError):
                    raise
                continue

            if not isinstance(resp, list) or len(resp) != len(group):
                logger.warning("auto-batch: unexpected answer to a batch of %d (%s); sending them one by one",
                               len(group), type(resp).__name__)
                for it in group:
                    await self._send_batch([it])
                continue
            for it, item in zip(group, resp):
                if isinstance(item, dict) and "error" in item and "result" not in item:
                    err = item.get("error") or {}
                    err = err.get("json", err) if isinstance(err, dict) else {}
                    data = err.get("data") or {} if isinstance(err, dict) else {}
                    status = int(data.get("httpStatus") or 500)
                    _settle(it[2], exc=self._item_error(it[0], status, str(err.get("message") or "")))
                else:
                    _settle(it[2], result=item)

    async def ping(self) -> dict[str, object]:
        """Check whether the WarEra API responds to a lightweight request."""
        started = asyncio.get_running_loop().time()
        try:
            await self.get("/country.getAllCountries")
            elapsed_ms = int((asyncio.get_running_loop().time() - started) * 1000)
            return {
                "ok": True,
                "latency_ms": elapsed_ms,
                **self.status_snapshot(),
            }
        except Exception as exc:
            elapsed_ms = int((asyncio.get_running_loop().time() - started) * 1000)
            self._record_failure(exc)
            return {
                "ok": False,
                "latency_ms": elapsed_ms,
                **self.status_snapshot(),
            }

    @staticmethod
    def _unwrap_trpc_batch_item(item: Any) -> Any:
        """Extract the data payload from one tRPC batch response element."""
        if not isinstance(item, dict):
            return item
        result = item.get("result")
        if isinstance(result, dict):
            data = result.get("data")
            return data if data is not None else result
        if "error" in item:
            return None
        return item

    async def batch_get(
        self,
        procedure: str,
        inputs: list[Dict[str, Any]],
        *,
        batch_size: int = 100,
        chunk_sleep: float = 0.0,
    ) -> list[Any]:
        """Call one tRPC procedure for many inputs using tRPC HTTP batching.

        Each chunk of up to *batch_size* inputs is sent as a single HTTP request:
                GET /proc,proc,...?batch=1&input={"0":{...},"1":{...},...}
        If the server doesn't return a list of the right length the whole chunk
        falls back to individual ``get()`` calls automatically.

        Returns a flat list of unwrapped results in the same order as *inputs*.
        *chunk_sleep* seconds are awaited between HTTP requests (default 0 — rely
        on 429 backoff instead of artificial delays).
        """
        proc = procedure.lstrip("/")
        caller = _caller_label()
        all_results: list[Any] = []

        for chunk_start in range(0, len(inputs), batch_size):
            if chunk_start > 0 and chunk_sleep > 0:
                await asyncio.sleep(chunk_sleep)

            chunk = inputs[chunk_start : chunk_start + batch_size]
            path = "/" + ",".join(proc for _ in chunk)
            input_map = {str(j): inp for j, inp in enumerate(chunk)}
            params = {"batch": "1", "input": _json.dumps(input_map)}

            chunk_results: list[Any] | None = None
            try:
                resp = await self._request("GET", path, params=params, _usage=[(caller, proc)] * len(chunk))
                if isinstance(resp, list) and len(resp) == len(chunk):
                    chunk_results = [
                        self._unwrap_trpc_batch_item(item) for item in resp
                    ]
                else:
                    logger.warning(
                        "batch_get: unexpected response shape for chunk %d (got %s), falling back",
                        chunk_start // batch_size,
                        type(resp).__name__,
                    )
            except aiohttp.ClientResponseError as exc:
                if 400 <= exc.status < 500:
                    # every procedure in it failed with this status: retrying
                    # them one by one would only cost len(chunk) requests
                    chunk_results = [None] * len(chunk)
                else:
                    logger.warning("batch_get: batch of %d failed (%s), falling back to individual calls",
                                   len(chunk), exc)
            except Exception as exc:
                logger.warning(
                    "batch_get: batch of %d failed (%s), falling back to individual calls",
                    len(chunk),
                    exc,
                )

            if chunk_results is None:
                chunk_results = []
                for inp in chunk:
                    try:
                        result = await self._request(
                            "GET", f"/{proc}", params={"input": _json.dumps(inp)},
                            _usage=[(caller, proc)],
                        )
                        chunk_results.append(self._unwrap_trpc_batch_item(result))
                    except Exception:
                        chunk_results.append(None)
                    # await asyncio.sleep(0.3)

            all_results.extend(chunk_results)

        return all_results


__all__ = ["APIClient"]

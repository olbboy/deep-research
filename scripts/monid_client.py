"""Monid API gateway client (https://api.monid.ai) for the deep-research collectors.

One key and one prepaid wallet front thousands of structured data endpoints.
This module is the transport only; `collect.py` shapes the output.

Money safety lives here, not in the caller:
- `run()` always sends `maxCost`; the default is $0.05 and nothing above
  $5.00 is accepted, so a typo cannot drain the wallet.
- The free search / fetch endpoints are called with `maxCost = 0`, which makes
  the gateway refuse the call instead of billing if they ever stop being free.

Stdlib only, so the skill keeps working without the `mr` CLI or httpx.
"""

from __future__ import annotations

import json
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

DEFAULT_BASE_URL = "https://api.monid.ai"
DEFAULT_MAX_COST_USD = 0.05
HARD_MAX_COST_USD = 5.0
DEFAULT_RUN_TIMEOUT_S = 120.0
HTTP_TIMEOUT_S = 60.0
POLL_INITIAL_S = 1.0
POLL_MAX_S = 5.0
MAX_429_RETRIES = 2
MAX_RETRY_AFTER_S = 10.0

FREE_PROVIDER = "tinyfish"
FREE_SEARCH_ENDPOINT = "/free/search"
FREE_FETCH_ENDPOINT = "/free/fetch"
FETCH_BATCH_SIZE = 10

TERMINAL_STATUSES = {"COMPLETED", "FAILED", "BLOCKED", "STOPPED", "TIMED_OUT"}
IN_PROGRESS_STATUSES = {"READY", "RUNNING", "STOPPING"}
INPUT_BUCKETS = {"body", "queryParams", "pathParams"}

URL_FIELDS = ("url", "final_url", "link", "webpage_url", "story_url", "pdf_url", "source_url", "permalink", "href")
LIST_KEYS = (
    "results", "items", "data", "posts", "reviews", "products", "articles",
    "entries", "records", "companies", "videos", "tweets", "comments",
)
BILLING_DIVISORS = {"DOLLAR": 1.0, "CENT": 100.0, "MICRO_DOLLAR": 1_000_000.0}
URL_RE = re.compile(r"https?://[^\s\"'<>)\]]+")

# (method, path, json_body) -> (http_status, parsed_json, response_headers)
Transport = Callable[[str, str, "dict | None"], "tuple[int, dict, dict]"]


class MonidError(RuntimeError):
    """A Monid call failed. `code` is the gateway's errorCode when it sent one."""

    def __init__(self, message: str, *, code: str = "MONID_ERROR", status: int | None = None, run_id: str | None = None):
        super().__init__(message)
        self.code = code
        self.status = status
        self.run_id = run_id


def base_url() -> str:
    return (os.environ.get("MONID_API_BASE_URL", "").strip() or DEFAULT_BASE_URL).rstrip("/")


def http_transport(api_key: str, ssl_ctx: ssl.SSLContext, *, timeout_s: float = HTTP_TIMEOUT_S) -> Transport:
    """Real transport. HTTP error statuses are returned, not raised, so `run()` can branch on them.

    A synchronous run holds the connection open until it finishes, so the socket timeout
    has to cover the whole run, not just one round trip.
    """

    def send(method: str, path: str, body: dict | None) -> tuple[int, dict, dict]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            base_url() + path,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                # Identify the client instead of sending the anonymous Python-urllib agent.
                "User-Agent": "deep-research-collect/1.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_s, context=ssl_ctx) as resp:
                status, raw, headers = resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            status, raw, headers = exc.code, exc.read(), dict(exc.headers or {})
        except urllib.error.URLError as exc:
            raise MonidError(f"network error for api.monid.ai: {exc.reason}", code="NETWORK") from exc
        except TimeoutError as exc:  # a read timeout escapes urllib as a bare socket error
            raise MonidError(f"api.monid.ai did not answer within {timeout_s:.0f}s; retry or raise --timeout",
                             code="TIMEOUT") from exc
        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            parsed = {"message": raw.decode("utf-8", "replace")[:300]}
        return status, parsed if isinstance(parsed, dict) else {"raw": parsed}, headers

    return send


# ------------------------------------------------------------------ pure helpers


def is_external_url(value: Any) -> bool:
    """True for an http(s) URL that is not the gateway itself (gateway links are not sources)."""
    if not isinstance(value, str) or not value.strip().startswith(("http://", "https://")):
        return False
    try:
        host = (urllib.parse.urlsplit(value.strip()).hostname or "").lower()
    except ValueError:
        return False
    return bool(host) and host != "monid.ai" and not host.endswith(".monid.ai")


def primary_url(item: Any) -> str | None:
    """Best web URL of one record: a known URL field, directly or one level down."""
    if not isinstance(item, dict):
        return None
    for scope in [item, *[v for v in item.values() if isinstance(v, dict)]]:
        for key in URL_FIELDS:
            if is_external_url(scope.get(key)):
                return scope[key].strip()
    return None


def all_urls(node: Any, limit: int = 50) -> list[str]:
    """Every distinct external URL anywhere in a JSON value (depth- and count-bounded)."""
    found: list[str] = []

    def walk(value: Any, depth: int) -> None:
        if len(found) >= limit or depth > 6:
            return
        if isinstance(value, str):
            candidates = [value] if is_external_url(value) else URL_RE.findall(value) if "http" in value else []
            for url in candidates:
                url = url.strip().rstrip(".,;:")
                if is_external_url(url) and url not in found and len(found) < limit:
                    found.append(url)
        elif isinstance(value, dict):
            for child in value.values():
                walk(child, depth + 1)
        elif isinstance(value, list):
            for child in value[:100]:
                walk(child, depth + 1)

    walk(node, 0)
    return found


def find_items(output: Any) -> list | None:
    """The main list of records inside an endpoint's output, if it has one."""
    if isinstance(output, list):
        return output
    if isinstance(output, dict):
        for key in LIST_KEYS:
            value = output.get(key)
            if isinstance(value, list):
                return value
            if isinstance(value, dict):
                for nested in LIST_KEYS:
                    if isinstance(value.get(nested), list):
                        return value[nested]
    return None


def cost_usd(run: dict) -> float | None:
    """Billed cost in USD. The gateway reports it in several shapes and units."""
    cost = run.get("cost")
    if isinstance(cost, dict) and isinstance(cost.get("value"), (int, float)):
        return float(cost["value"])
    billing = run.get("billing")
    if not isinstance(billing, dict):
        return None
    reported = billing.get("reportedCost")
    if isinstance(reported, dict) and isinstance(reported.get("value"), (int, float)):
        return float(reported["value"]) / BILLING_DIVISORS.get(str(reported.get("unit") or "DOLLAR").upper(), 1.0)
    for candidate in (billing.get("actual"), billing.get("cost"), billing.get("charged"), billing.get("total"), billing):
        if isinstance(candidate, dict) and isinstance(candidate.get("value"), (int, float)):
            return float(candidate["value"])
        if isinstance(candidate, (int, float)) and not isinstance(candidate, bool):
            return float(candidate)
    return None


def is_composite(raw: dict) -> bool:
    return bool(raw) and set(raw) <= INPUT_BUCKETS and all(isinstance(v, dict) for v in raw.values())


def normalize_input(raw: dict | None, spec: dict | None = None) -> dict | None:
    """Route a flat input dict into the `{body, queryParams, pathParams}` shape `/v1/run` requires.

    `spec` is the endpoint's `inspect` payload; without it every field goes to `body`.
    """
    if not raw:
        return None
    if not isinstance(raw, dict):
        raise ValueError("endpoint input must be a JSON object")
    if is_composite(raw):
        return {k: v for k, v in raw.items() if v}
    if not spec:
        return {"body": dict(raw)}

    schema = spec.get("input") or {}
    props = {b: set(((schema.get(b) or {}).get("properties") or {}).keys()) for b in INPUT_BUCKETS}
    query_only = bool(schema.get("queryParams")) and not schema.get("body")
    fallback = "queryParams" if query_only or str(spec.get("method", "POST")).upper() == "GET" else "body"
    buckets: dict[str, dict] = {"pathParams": {}, "queryParams": {}, "body": {}}
    for key, value in raw.items():
        if key in props["pathParams"]:
            buckets["pathParams"][key] = value
        elif key in props["body"]:
            buckets["body"][key] = value
        elif key in props["queryParams"]:
            buckets["queryParams"][key] = value
        else:
            buckets[fallback][key] = value
    return {k: v for k, v in buckets.items() if v}


def validate_max_cost(max_cost: float) -> float:
    if not 0 <= max_cost <= HARD_MAX_COST_USD:
        raise ValueError(f"max cost {max_cost} must be between 0 and {HARD_MAX_COST_USD:.2f} USD")
    return round(float(max_cost), 6)


# ------------------------------------------------------------------------ client


class MonidClient:
    def __init__(self, transport: Transport, *, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic):
        self._send = transport
        self._sleep = sleep
        self._clock = clock

    def _call(self, method: str, path: str, body: dict | None, what: str) -> dict:
        status, data, _ = self._send(method, path, body)
        if status != 200:
            raise _error(data, status, f"{what} failed (HTTP {status})")
        return data

    def balance(self) -> dict:
        return self._call("GET", "/v1/wallet/balance", None, "balance")

    def discover(self, query: str, *, limit: int = 10, free_only: bool = False) -> dict:
        """Semantic search over the endpoint catalog. Read-only endpoints only: research never writes."""
        if not query.strip():
            raise ValueError("discover query must not be empty")
        body: dict[str, Any] = {"q": query.strip()[:1000], "limit": max(1, int(limit)), "readonly": True}
        if free_only:
            body["tags"] = ["free"]
        return self._call("POST", "/v1/discover/endpoints", body, "discover")

    def inspect(self, provider: str, endpoint: str) -> dict:
        """Input schema, live price and health of one endpoint."""
        return self._call("POST", "/v1/inspect", {"provider": provider.strip(), "endpoint": endpoint.strip()}, "inspect")

    def run(self, provider: str, endpoint: str, *, input_data: dict | None = None,
            max_cost: float = DEFAULT_MAX_COST_USD, timeout_s: float = DEFAULT_RUN_TIMEOUT_S) -> dict:
        """Execute an endpoint under a hard cost ceiling; waits for asynchronous runs to finish."""
        provider, endpoint = provider.strip(), endpoint.strip()
        if not provider or not endpoint:
            raise ValueError("provider and endpoint are both required")
        payload: dict[str, Any] = {"provider": provider, "endpoint": endpoint, "maxCost": validate_max_cost(max_cost)}
        if input_data:
            spec = None if is_composite(input_data) else self.inspect(provider, endpoint)
            payload["input"] = normalize_input(input_data, spec)

        for attempt in range(MAX_429_RETRIES + 1):
            status, data, headers = self._send("POST", "/v1/run", payload)
            if status != 429:
                break
            code = str(data.get("errorCode") or "RATE_LIMITED")
            # FREE_LOOKUPS_USED is a quota, not a burst limit: waiting does not help.
            if code == "FREE_LOOKUPS_USED" or attempt == MAX_429_RETRIES:
                raise _error(data, 429, f"rate limited ({code})")
            try:
                wait = min(float(headers.get("Retry-After", "")), MAX_RETRY_AFTER_S)
            except (TypeError, ValueError):
                wait = float(2 ** attempt)
            self._sleep(max(0.1, wait))

        if status not in (200, 202):
            err = _error(data, status, f"run failed (HTTP {status})")
            if status == 402 or err.code == "WALLET_INSUFFICIENT_FUNDS":
                err.args = (f"{err} - top up the Monid wallet at https://app.monid.ai/wallet",)
            elif err.code == "MAX_COST_EXCEEDED":
                err.args = (f"{err} - the endpoint costs more than --max-cost; inspect its price first",)
            raise err

        run_status, run_id = str(data.get("status") or ""), data.get("runId")
        if status == 202 or run_status in IN_PROGRESS_STATUSES:
            data = self._poll(run_id, run_status, timeout_s)
            run_status = str(data.get("status") or "")

        if run_status == "BLOCKED":
            raise MonidError(f"run blocked: {data.get('reason') or 'workspace budget or run cap'}", code="BLOCKED", run_id=run_id)
        if run_status in ("FAILED", "TIMED_OUT", "STOPPED"):
            raise MonidError(str(data.get("reason") or f"run ended with status {run_status}"), code=run_status, run_id=run_id)
        # A COMPLETED run can still wrap an upstream provider failure.
        upstream = data.get("providerResponse")
        if isinstance(upstream, dict) and isinstance(upstream.get("httpStatus"), int) and upstream["httpStatus"] >= 400:
            raise MonidError(
                f"provider {provider} returned HTTP {upstream['httpStatus']}: {str(upstream.get('error'))[:300]}",
                code="PROVIDER_ERROR", status=upstream["httpStatus"], run_id=run_id,
            )
        return data

    def _poll(self, run_id: str | None, run_status: str, timeout_s: float) -> dict:
        if not run_id:
            raise MonidError("asynchronous run accepted without a runId", code="MISSING_RUN_ID")
        deadline, delay = self._clock() + float(timeout_s), POLL_INITIAL_S
        while True:
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise MonidError(
                    f"run {run_id} still {run_status or 'pending'} after {timeout_s:.0f}s", code="POLL_TIMEOUT", run_id=run_id
                )
            self._sleep(min(delay, max(0.05, remaining)))
            status, data, _ = self._send("GET", f"/v1/runs/{run_id}", None)
            if status != 200:
                raise _error(data, status, f"polling run {run_id} failed (HTTP {status})", run_id=run_id)
            run_status = str(data.get("status") or "")
            if run_status in TERMINAL_STATUSES:
                return data
            delay = min(delay * 2.0, POLL_MAX_S)

    def search(self, query: str, *, domain_type: str = "web", location: str | None = None,
               language: str | None = None, timeout_s: float = DEFAULT_RUN_TIMEOUT_S) -> dict:
        """Live web / news / paper search on the free endpoint (refused, not billed, if it stops being free)."""
        params: dict[str, Any] = {"query": query, "domain_type": domain_type}
        if location:
            params["location"] = location.upper()
        if language:
            params["language"] = language
        return self.run(FREE_PROVIDER, FREE_SEARCH_ENDPOINT, input_data={"queryParams": params}, max_cost=0.0, timeout_s=timeout_s)

    def fetch(self, urls: list[str], *, fmt: str = "markdown", timeout_s: float = DEFAULT_RUN_TIMEOUT_S) -> list[dict]:
        """Browser-rendered page fetch on the free endpoint; one run per batch of 10 URLs."""
        bad = [u for u in urls if not is_external_url(u)]
        if bad:
            raise ValueError(f"not a fetchable http(s) URL: {bad[0]}")
        return [
            self.run(FREE_PROVIDER, FREE_FETCH_ENDPOINT,
                     input_data={"body": {"urls": urls[i:i + FETCH_BATCH_SIZE], "format": fmt}},
                     max_cost=0.0, timeout_s=timeout_s)
            for i in range(0, len(urls), FETCH_BATCH_SIZE)
        ]


def _error(data: dict, status: int, fallback: str, *, run_id: str | None = None) -> MonidError:
    message = str(data.get("message") or data.get("reason") or fallback)
    return MonidError(message, code=str(data.get("errorCode") or f"HTTP_{status}"), status=status,
                      run_id=run_id or data.get("runId"))

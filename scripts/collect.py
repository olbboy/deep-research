#!/usr/bin/env python3
"""Deep-research collectors: Serper (Google SERP), Brave Search, Jina (search + reader), SearXNG (local metasearch),
Monid (API gateway: free search / fetch plus cost-capped structured endpoints).

Every sub-command prints ONE normalized JSON document to stdout so the research
loop can treat all providers the same way:

    {"provider": ..., "kind": ..., "query": ..., "fetched_at": ..., "results": [...]}

Each result carries `origin` (registrable domain of the result URL) because the
Independence round groups evidence by origin, never by the search engine that
surfaced it. Search engines and the Monid gateway are index/transport only; they
are NOT sources. A Monid record with no web URL has an empty `origin`.

API keys are read from the environment first, then from `.env` files in
priority order: skill-local `.env` -> ~/.claude/skills/.env -> ~/.claude/.env.
Keys are never printed.
"""

from __future__ import annotations

import argparse
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parent.parent
SAIGON_TZ = timezone(timedelta(hours=7))
DEFAULT_TIMEOUT_S = 30

# Two-label suffixes such as `com.vn`, `co.uk`, `gov.vn` need three labels to
# identify the registrable domain. Kept intentionally small (KISS).
SECOND_LEVEL_SUFFIXES = {"com", "co", "net", "org", "gov", "edu", "ac", "or"}


# --------------------------------------------------------------------------- env


def load_env() -> None:
    """Populate os.environ from .env files without overriding existing values."""
    candidates = [
        SKILL_ROOT / ".env",
        Path.home() / ".claude" / "skills" / ".env",
        Path.home() / ".claude" / ".env",
    ]
    for path in candidates:
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def require_key(name: str) -> str:
    load_env()
    value = os.environ.get(name, "").strip()
    if not value:
        fail(f"{name} not set. Add it to ~/.claude/.env (see .env.example).", code=2)
    return value


# -------------------------------------------------------------------------- http


def ssl_context() -> ssl.SSLContext:
    """python.org builds on macOS ship without root CAs; prefer certifi when present."""
    try:
        import certifi  # bundled with `requests` in the skills venv

        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def http_json(url: str, *, headers: dict, body: dict | None = None, timeout: int) -> dict:
    """POST when `body` is given, otherwise GET. Returns parsed JSON or exits."""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
    host = urllib.parse.urlsplit(url).netloc
    for attempt in range(2):  # one retry, only for 429 (Brave free tier = 1 request/second)
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ssl_context()) as resp:
                raw = resp.read()
            break
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt == 0:
                time.sleep(1.5)
                continue
            detail = exc.read().decode("utf-8", "replace")[:300]
            fail(f"HTTP {exc.code} from {host}: {detail}", code=3)
        except urllib.error.URLError as exc:
            fail(f"network error for {host}: {exc.reason}", code=3)
    try:
        return json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError:
        fail("provider returned non-JSON body", code=3)


def fail(message: str, *, code: int) -> None:
    print(json.dumps({"error": message}), file=sys.stderr)
    sys.exit(code)


# ------------------------------------------------------------------- normalize


def origin_of(url: str) -> str:
    """Registrable domain, e.g. https://www.vnexpress.net/a -> vnexpress.net."""
    host = urllib.parse.urlsplit(url).hostname or ""
    host = host.lower().removeprefix("www.")
    labels = host.split(".")
    if len(labels) >= 3 and labels[-2] in SECOND_LEVEL_SUFFIXES:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:]) if len(labels) >= 2 else host


def result(rank: int, title: str, url: str, snippet: str, date: str | None, **extra) -> dict:
    return {
        "rank": rank,
        "title": title or "",
        "url": url or "",
        "snippet": snippet or "",
        "date": date,
        "origin": origin_of(url or ""),
        "source_type": "non-AI",  # search index / page fetch, not an LLM answer
        **extra,
    }


def envelope(provider: str, kind: str, query: str, results: list, raw: dict | None, **meta) -> dict:
    doc = {
        "provider": provider,
        "kind": kind,
        "query": query,
        "fetched_at": datetime.now(SAIGON_TZ).isoformat(timespec="seconds"),
        "count": len(results),
        "results": results,
        **meta,
    }
    if raw is not None:
        doc["raw"] = raw
    return doc


# ------------------------------------------------------------------ providers


def run_serper(args: argparse.Namespace) -> dict:
    key = require_key("SERPER_API_KEY")
    body = {"q": args.query, "num": args.num, "page": args.page, "gl": args.gl, "hl": args.hl}
    if args.tbs:
        body["tbs"] = args.tbs  # e.g. qdr:y = past year
    data = http_json(
        f"https://google.serper.dev/{args.type}",
        headers={"X-API-KEY": key, "Content-Type": "application/json"},
        body=body,
        timeout=args.timeout,
    )
    items = data.get("organic") or data.get("news") or []
    results = [
        result(i, it.get("title"), it.get("link"), it.get("snippet"), it.get("date"), source=it.get("source"))
        for i, it in enumerate(items, 1)
    ]
    meta = {"gl": args.gl, "hl": args.hl, "type": args.type}
    if data.get("knowledgeGraph"):
        meta["knowledge_graph"] = data["knowledgeGraph"]
    if data.get("relatedSearches"):
        meta["related_searches"] = [r.get("query") for r in data["relatedSearches"]]
    return envelope("serper", args.type, args.query, results, data if args.raw else None, **meta)


def run_brave(args: argparse.Namespace) -> dict:
    key = require_key("BRAVE_API_KEY")
    params = {"q": args.query, "count": args.count, "country": args.country, "search_lang": args.search_lang}
    if args.freshness:
        params["freshness"] = args.freshness  # pd | pw | pm | py
    endpoint = "web" if args.type == "web" else "news"
    data = http_json(
        f"https://api.search.brave.com/res/v1/{endpoint}/search?" + urllib.parse.urlencode(params),
        headers={"Accept": "application/json", "X-Subscription-Token": key},
        timeout=args.timeout,
    )
    items = data.get("web", {}).get("results", []) if endpoint == "web" else data.get("results", [])
    results = [
        result(i, it.get("title"), it.get("url"), it.get("description"), it.get("page_age") or it.get("age"))
        for i, it in enumerate(items, 1)
    ]
    meta = {"country": args.country, "search_lang": args.search_lang, "type": args.type}
    return envelope("brave", args.type, args.query, results, data if args.raw else None, **meta)


def run_jina_search(args: argparse.Namespace) -> dict:
    key = require_key("JINA_API_KEY")
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
    if args.site:
        headers["X-Site"] = args.site
    if args.no_content:
        headers["X-Respond-With"] = "no-content"
    data = http_json(
        "https://s.jina.ai/?" + urllib.parse.urlencode({"q": args.query}),
        headers=headers,
        timeout=args.timeout,
    )
    results = []
    for i, it in enumerate(data.get("data") or [], 1):
        content = (it.get("content") or "")[: args.max_chars] if not args.no_content else ""
        results.append(result(i, it.get("title"), it.get("url"), it.get("description"), None, content=content))
    return envelope("jina", "search", args.query, results, data if args.raw else None, site=args.site)


def run_jina_read(args: argparse.Namespace) -> dict:
    key = require_key("JINA_API_KEY")
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
    if args.with_links:
        headers["X-With-Links-Summary"] = "true"
    data = http_json(f"https://r.jina.ai/{args.url}", headers=headers, timeout=args.timeout)
    page = data.get("data") or {}
    content = page.get("content") or ""
    doc = envelope(
        "jina", "read", args.url, [], data if args.raw else None,
        title=page.get("title"),
        url=page.get("url") or args.url,
        origin=origin_of(page.get("url") or args.url),
        source_type="non-AI",
        content=content[: args.max_chars],
        truncated=len(content) > args.max_chars,
        links=page.get("links"),
    )
    doc.pop("results")
    doc.pop("count")
    return doc


def run_searxng(args: argparse.Namespace) -> dict:
    """Local SearXNG metasearch; bootstraps the instance on first use (no API key)."""
    import searxng_runtime as sx  # sibling module, imported lazily to keep other providers light

    if args.stop:
        return {"provider": "searxng", "kind": "stop", "stopped": sx.stop()}
    if args.status:
        return {"provider": "searxng", "kind": "status", **sx.status()}
    if not args.query:
        fail("searxng needs a query (or --status / --stop)", code=2)
    try:
        mode = sx.ensure_running()
    except (RuntimeError, OSError) as exc:
        fail(f"searxng bootstrap failed: {exc}", code=3)
    params = {"q": args.query, "format": "json", "pageno": args.pageno, "safesearch": args.safesearch}
    if args.categories:
        params["categories"] = args.categories
    if args.engines:
        params["engines"] = args.engines
    if args.language:
        params["language"] = args.language
    if args.time_range:
        params["time_range"] = args.time_range
    data = http_json(f"{sx.BASE_URL}/search?" + urllib.parse.urlencode(params), headers={"Accept": "application/json"}, timeout=args.timeout)
    results = [
        result(i, it.get("title"), it.get("url"), it.get("content"), it.get("publishedDate"),
               engines=it.get("engines") or [it.get("engine")], score=it.get("score"))
        for i, it in enumerate(data.get("results") or [], 1)
    ]
    meta = {
        "runtime": mode,
        "language": args.language,
        "categories": args.categories,
        "answers": data.get("answers") or [],
        "suggestions": data.get("suggestions") or [],
        "unresponsive_engines": data.get("unresponsive_engines") or [],
    }
    return envelope("searxng", "search", args.query, results, data if args.raw else None, **meta)


def run_monid(args: argparse.Namespace) -> dict:
    """Monid API gateway: free search / fetch, plus discover -> inspect -> run for paid endpoints."""
    import monid_client as mc  # sibling module, imported lazily like searxng_runtime

    client = mc.MonidClient(mc.http_transport(require_key("MONID_API_KEY"), ssl_context(), timeout_s=args.timeout))
    try:
        return MONID_ACTIONS[args.action](client, mc, args)
    except ValueError as exc:
        fail(str(exc), code=2)
    except mc.MonidError as exc:
        fail(f"monid {args.action}: {exc} [{exc.code}]", code=3)


def monid_balance(client, mc, args) -> dict:
    data = client.balance()
    money = lambda key: (data.get(key) or {}).get("value")  # noqa: E731
    return {"provider": "monid", "kind": "balance", "balance_usd": money("balance"), "held_usd": money("held")}


def monid_search(client, mc, args) -> dict:
    run = client.search(args.query, domain_type=args.domain_type, location=args.location,
                        language=args.language, timeout_s=args.timeout)
    items = [it for it in (mc.find_items(run.get("output")) or []) if isinstance(it, dict)][: args.num]
    results = [
        result(i, it.get("title") or it.get("name"), mc.primary_url(it),
               it.get("snippet") or it.get("description") or it.get("summary"),
               it.get("published_date") or it.get("date"), site=it.get("site_name") or it.get("publisher"))
        for i, it in enumerate(items, 1)
    ]
    return envelope("monid", "search", args.query, results, run if args.raw else None,
                    domain_type=args.domain_type, location=args.location, **monid_run_meta(mc, run))


def monid_fetch(client, mc, args) -> dict:
    runs = client.fetch(args.urls, fmt=args.format, timeout_s=args.timeout)
    pages, errors = [], []
    for run in runs:
        output = run.get("output")
        errors += (output.get("errors") or []) if isinstance(output, dict) else []
        for page in mc.find_items(output) or []:
            if not isinstance(page, dict):
                continue
            content = page.get("text") or page.get("markdown") or page.get("content") or page.get("html") or ""
            if not isinstance(content, str):
                content = json.dumps(content, ensure_ascii=False)
            url = page.get("final_url") or page.get("url") or ""
            pages.append({
                "rank": len(pages) + 1,
                "title": page.get("title"),
                "url": url,
                "origin": origin_of(url),
                "source_type": "non-AI",
                "content": content[: args.max_chars],
                "truncated": len(content) > args.max_chars,
            })
    costs = [c for c in (mc.cost_usd(r) for r in runs) if c is not None]
    return envelope("monid", "fetch", " ".join(args.urls), pages, runs if args.raw else None,
                    endpoint=f"{mc.FREE_PROVIDER}:{mc.FREE_FETCH_ENDPOINT}", errors=errors,
                    cost_usd=sum(costs) if costs else None)


def monid_discover(client, mc, args) -> dict:
    data = client.discover(args.query, limit=args.limit, free_only=args.free)
    cards = mc.find_items(data) or data.get("endpoints") or []
    return {"provider": "monid", "kind": "discover", "query": args.query, "count": len(cards), "endpoints": cards}


def monid_inspect(client, mc, args) -> dict:
    return {"provider": "monid", "kind": "inspect", "endpoint": f"{args.endpoint_provider}:{args.endpoint}",
            **client.inspect(args.endpoint_provider, args.endpoint)}


def monid_run(client, mc, args) -> dict:
    try:
        payload = json.loads(args.input) if args.input else None
    except json.JSONDecodeError as exc:
        raise ValueError(f"--input is not valid JSON: {exc}") from exc
    run = client.run(args.endpoint_provider, args.endpoint, input_data=payload,
                     max_cost=args.max_cost, timeout_s=args.timeout)
    output = run.get("output")
    items = mc.find_items(output)
    label = f"{args.endpoint_provider}:{args.endpoint}"
    if items is None:  # a single record, not a list: hand it over whole
        return envelope("monid", "run", label, [], run if args.raw else None,
                        output=output, source_urls=mc.all_urls(output), **monid_run_meta(mc, run))
    results = []
    for i, it in enumerate(items[: args.max_items], 1):
        record = it if isinstance(it, dict) else {"value": it}
        results.append(result(
            i, record.get("title") or record.get("name"), mc.primary_url(record),
            record.get("snippet") or record.get("description") or record.get("summary"),
            record.get("published_date") or record.get("date"),
            source_type="gateway", record=record,
        ))
    return envelope("monid", "run", label, results, run if args.raw else None,
                    total_items=len(items), **monid_run_meta(mc, run))


def monid_run_meta(mc, run: dict) -> dict:
    return {"run_id": run.get("runId"), "cost_usd": mc.cost_usd(run)}


MONID_ACTIONS = {
    "balance": monid_balance,
    "search": monid_search,
    "fetch": monid_fetch,
    "discover": monid_discover,
    "inspect": monid_inspect,
    "run": monid_run,
}


# ------------------------------------------------------------------------ cli


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="collect.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="provider", required=True)

    def common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--raw", action="store_true", help="include the provider's raw response under `raw`")
        sp.add_argument("--out", type=Path, help="also write the JSON document to this file")
        sp.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_S)

    s = sub.add_parser("serper", help="Google SERP via serper.dev (search | news | scholar)")
    s.add_argument("query")
    s.add_argument("--type", choices=["search", "news", "scholar"], default="search")
    s.add_argument("--num", type=int, default=10)
    s.add_argument("--page", type=int, default=1)
    s.add_argument("--gl", default="us", help="country code, e.g. vn")
    s.add_argument("--hl", default="en", help="UI language, e.g. vi")
    s.add_argument("--tbs", help="time filter: qdr:d | qdr:w | qdr:m | qdr:y")
    common(s)
    s.set_defaults(func=run_serper)

    b = sub.add_parser("brave", help="Brave Search API (independent index; web | news)")
    b.add_argument("query")
    b.add_argument("--type", choices=["web", "news"], default="web")
    b.add_argument("--count", type=int, default=10)
    b.add_argument("--country", default="ALL", help="Brave enum (US, GB, JP, ...); VN is NOT supported, keep ALL + --search-lang vi")
    b.add_argument("--search-lang", default="en", help="e.g. vi")
    b.add_argument("--freshness", choices=["pd", "pw", "pm", "py"], help="past day/week/month/year")
    common(b)
    b.set_defaults(func=run_brave)

    js = sub.add_parser("jina-search", help="Jina s.jina.ai: search that returns page content")
    js.add_argument("query")
    js.add_argument("--site", help="restrict to a domain, e.g. vnexpress.net")
    js.add_argument("--no-content", action="store_true", help="titles/urls only (cheaper)")
    js.add_argument("--max-chars", type=int, default=4000, help="truncate each page's content")
    common(js)
    js.set_defaults(func=run_jina_search)

    jr = sub.add_parser("jina-read", help="Jina r.jina.ai: fetch one URL as clean markdown")
    jr.add_argument("url")
    jr.add_argument("--with-links", action="store_true", help="append a links summary")
    jr.add_argument("--max-chars", type=int, default=20000)
    common(jr)
    jr.set_defaults(func=run_jina_read)
    sx = sub.add_parser("searxng", help="local SearXNG metasearch (auto-installs on first use; no API key)")
    sx.add_argument("query", nargs="?")
    sx.add_argument("--categories", help="general | news | science | it | ... (comma-separated)")
    sx.add_argument("--engines", help="comma-separated engine names, e.g. google,bing,duckduckgo")
    sx.add_argument("--language", help="e.g. vi, en, vi-VN")
    sx.add_argument("--time-range", choices=["day", "month", "year"])
    sx.add_argument("--pageno", type=int, default=1)
    sx.add_argument("--safesearch", type=int, choices=[0, 1, 2], default=0)
    sx.set_defaults(timeout=60)
    sx.add_argument("--status", action="store_true", help="report runtime state and exit")
    sx.add_argument("--stop", action="store_true", help="stop the local instance this skill started")
    common(sx)
    sx.set_defaults(func=run_searxng)

    m = sub.add_parser("monid", help="Monid API gateway: free search/fetch + cost-capped structured endpoints")
    msub = m.add_subparsers(dest="action", required=True)
    m.set_defaults(func=run_monid)

    def monid_common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--raw", action="store_true", help="include the gateway's raw run payload under `raw`")
        sp.add_argument("--out", type=Path, help="also write the JSON document to this file")
        sp.add_argument("--timeout", type=int, default=120, help="seconds to wait for the run to finish")

    monid_common(msub.add_parser("balance", help="wallet balance ($0)"))

    ms = msub.add_parser("search", help="live web / news / paper search ($0)")
    ms.add_argument("query")
    ms.add_argument("--domain-type", choices=["web", "news", "research_paper"], default="web")
    ms.add_argument("--location", help="2-letter country code, e.g. VN")
    ms.add_argument("--language", help="e.g. vi")
    ms.add_argument("--num", type=int, default=10)
    monid_common(ms)

    mf = msub.add_parser("fetch", help="browser-rendered page fetch, 1+ URLs ($0)")
    mf.add_argument("urls", nargs="+")
    mf.add_argument("--format", choices=["markdown", "html", "json"], default="markdown")
    mf.add_argument("--max-chars", type=int, default=20000, help="truncate each page's content")
    monid_common(mf)

    md = msub.add_parser("discover", help="find endpoints in the catalog by meaning ($0)")
    md.add_argument("query")
    md.add_argument("--limit", type=int, default=10)
    md.add_argument("--free", action="store_true", help="only $0 endpoints")
    monid_common(md)

    mi = msub.add_parser("inspect", help="input schema and live price of one endpoint ($0)")
    mi.add_argument("endpoint_provider", metavar="provider")
    mi.add_argument("endpoint", help="endpoint path, e.g. /free/search")
    monid_common(mi)

    mr = msub.add_parser("run", help="execute one endpoint under a hard cost ceiling (may bill the wallet)")
    mr.add_argument("endpoint_provider", metavar="provider")
    mr.add_argument("endpoint")
    mr.add_argument("-i", "--input", help="endpoint input as a JSON object")
    mr.add_argument("--max-cost", type=float, default=0.05, help="USD ceiling for this run (0 = free only, cap 5.00)")
    mr.add_argument("--max-items", type=int, default=25)
    monid_common(mr)
    return p


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    doc = args.func(args)
    text = json.dumps(doc, ensure_ascii=False, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()

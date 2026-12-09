"""Monid collector: money guards, input routing, async polling, and output shaping.

No network: the client takes a transport callable, so every case scripts the
gateway's replies. Run with:  python3 -m unittest discover -s tests
"""

from __future__ import annotations

import argparse
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import collect  # noqa: E402
import monid_client as mc  # noqa: E402


class FakeGateway:
    """Replays queued (status, json, headers) replies and records what was sent."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.sent: list[tuple[str, str, dict | None]] = []
        self.slept: list[float] = []

    def __call__(self, method, path, body):
        self.sent.append((method, path, body))
        status, data, *rest = self.replies.pop(0)
        return status, data, rest[0] if rest else {}

    def client(self) -> mc.MonidClient:
        return mc.MonidClient(self, sleep=self.slept.append, clock=lambda: 0.0)


def done(output, **extra) -> tuple[int, dict]:
    return 200, {"status": "COMPLETED", "runId": "run_1", "output": output, **extra}


class CostGuard(unittest.TestCase):
    def test_run_rejects_cost_above_hard_cap_before_any_request(self):
        gw = FakeGateway()
        with self.assertRaises(ValueError):
            gw.client().run("p", "/e", max_cost=5.01)
        self.assertEqual(gw.sent, [])

    def test_run_always_sends_a_cost_ceiling(self):
        gw = FakeGateway(done({}))
        gw.client().run("p", "/e")
        self.assertEqual(gw.sent[0][2]["maxCost"], mc.DEFAULT_MAX_COST_USD)

    def test_free_search_and_fetch_are_capped_at_zero(self):
        gw = FakeGateway(done({"results": []}), done({"results": []}))
        gw.client().search("q", location="vn", language="vi")
        gw.client().fetch(["https://example.com/a"])
        search_body, fetch_body = gw.sent[0][2], gw.sent[1][2]
        self.assertEqual((search_body["maxCost"], fetch_body["maxCost"]), (0.0, 0.0))
        self.assertEqual(search_body["input"]["queryParams"],
                         {"query": "q", "domain_type": "web", "location": "VN", "language": "vi"})

    def test_over_budget_endpoint_tells_the_user_to_inspect_the_price(self):
        gw = FakeGateway((400, {"errorCode": "MAX_COST_EXCEEDED", "message": "too expensive"}))
        with self.assertRaises(mc.MonidError) as ctx:
            gw.client().run("p", "/e", max_cost=0.01)
        self.assertEqual(ctx.exception.code, "MAX_COST_EXCEEDED")
        self.assertIn("--max-cost", str(ctx.exception))

    def test_discover_only_asks_for_readonly_endpoints(self):
        gw = FakeGateway((200, {"endpoints": []}))
        gw.client().discover("linkedin company", free_only=True)
        self.assertEqual(gw.sent[0][2], {"q": "linkedin company", "limit": 10, "readonly": True, "tags": ["free"]})


class InputRouting(unittest.TestCase):
    SPEC = {"method": "POST", "input": {
        "pathParams": {"properties": {"id": {}}},
        "queryParams": {"properties": {"page": {}}},
        "body": {"properties": {"url": {}}},
    }}

    def test_flat_input_is_routed_by_the_inspected_schema(self):
        routed = mc.normalize_input({"id": 7, "page": 2, "url": "https://x.vn", "extra": 1}, self.SPEC)
        self.assertEqual(routed, {"pathParams": {"id": 7}, "queryParams": {"page": 2},
                                  "body": {"url": "https://x.vn", "extra": 1}})

    def test_unknown_fields_go_to_query_for_get_endpoints(self):
        self.assertEqual(mc.normalize_input({"q": "a"}, {"method": "GET", "input": {}}), {"queryParams": {"q": "a"}})

    def test_composite_input_passes_through_without_an_inspect_call(self):
        gw = FakeGateway(done({}))
        gw.client().run("p", "/e", input_data={"body": {"url": "https://x.vn"}})
        self.assertEqual([path for _, path, _ in gw.sent], ["/v1/run"])

    def test_flat_input_triggers_inspect_first(self):
        gw = FakeGateway((200, self.SPEC), done({}))
        gw.client().run("p", "/e", input_data={"url": "https://x.vn"})
        self.assertEqual([path for _, path, _ in gw.sent], ["/v1/inspect", "/v1/run"])
        self.assertEqual(gw.sent[1][2]["input"], {"body": {"url": "https://x.vn"}})


class RunLifecycle(unittest.TestCase):
    def test_async_run_is_polled_until_completed(self):
        gw = FakeGateway((202, {"status": "RUNNING", "runId": "run_9"}),
                         (200, {"status": "RUNNING", "runId": "run_9"}),
                         done({"results": [1]}))
        data = gw.client().run("p", "/e")
        self.assertEqual(data["output"], {"results": [1]})
        self.assertEqual([path for _, path, _ in gw.sent], ["/v1/run", "/v1/runs/run_9", "/v1/runs/run_9"])
        self.assertEqual(gw.slept, [1.0, 2.0])

    def test_poll_gives_up_at_the_deadline(self):
        ticks = iter([0.0, 0.0, 999.0])
        gw = FakeGateway((202, {"status": "RUNNING", "runId": "run_9"}), (200, {"status": "RUNNING"}))
        client = mc.MonidClient(gw, sleep=lambda _: None, clock=lambda: next(ticks))
        with self.assertRaises(mc.MonidError) as ctx:
            client.run("p", "/e", timeout_s=5)
        self.assertEqual(ctx.exception.code, "POLL_TIMEOUT")

    def test_burst_rate_limit_is_retried_but_exhausted_quota_is_not(self):
        gw = FakeGateway((429, {}, {"Retry-After": "3"}), done({}))
        gw.client().run("p", "/e")
        self.assertEqual(gw.slept, [3.0])

        quota = FakeGateway((429, {"errorCode": "FREE_LOOKUPS_USED"}))
        with self.assertRaises(mc.MonidError) as ctx:
            quota.client().run("p", "/e")
        self.assertEqual((ctx.exception.code, len(quota.sent)), ("FREE_LOOKUPS_USED", 1))

    def test_completed_run_wrapping_a_provider_failure_is_an_error(self):
        gw = FakeGateway(done({}, providerResponse={"httpStatus": 503, "error": "down"}))
        with self.assertRaises(mc.MonidError) as ctx:
            gw.client().run("p", "/e")
        self.assertEqual(ctx.exception.code, "PROVIDER_ERROR")

    def test_blocked_and_failed_runs_raise(self):
        for status in ("BLOCKED", "FAILED", "TIMED_OUT"):
            gw = FakeGateway((200, {"status": status, "runId": "r", "reason": "nope"}))
            with self.assertRaises(mc.MonidError) as ctx:
                gw.client().run("p", "/e")
            self.assertEqual(ctx.exception.code, status)


class Transport(unittest.TestCase):
    def test_read_timeout_becomes_a_monid_error_and_uses_the_given_timeout(self):
        seen = {}

        def slow(req, timeout, context):
            seen["timeout"] = timeout
            raise TimeoutError("The read operation timed out")

        original = mc.urllib.request.urlopen
        mc.urllib.request.urlopen = slow
        try:
            send = mc.http_transport("k" * 30, None, timeout_s=240)
            with self.assertRaises(mc.MonidError) as ctx:
                send("POST", "/v1/run", {})
        finally:
            mc.urllib.request.urlopen = original
        self.assertEqual((ctx.exception.code, seen["timeout"]), ("TIMEOUT", 240))

class OutputHelpers(unittest.TestCase):
    def test_cost_is_read_from_each_billing_shape(self):
        self.assertEqual(mc.cost_usd({"cost": {"value": 0.02}}), 0.02)
        self.assertEqual(mc.cost_usd({"billing": {"reportedCost": {"value": 5, "unit": "CENT"}}}), 0.05)
        self.assertEqual(mc.cost_usd({"billing": {"actual": {"value": 0.01}}}), 0.01)
        self.assertIsNone(mc.cost_usd({}))

    def test_gateway_links_are_not_sources(self):
        self.assertFalse(mc.is_external_url("https://api.monid.ai/v1/runs/1"))
        self.assertEqual(mc.primary_url({"author": {"url": "https://x.vn/a"}}), "https://x.vn/a")
        self.assertEqual(mc.all_urls({"t": "see https://a.vn/x, and https://api.monid.ai/y"}), ["https://a.vn/x"])

    def test_items_are_found_one_level_down(self):
        self.assertEqual(mc.find_items({"data": {"items": [1, 2]}}), [1, 2])
        self.assertIsNone(mc.find_items({"profile": {"name": "x"}}))


class CollectEnvelope(unittest.TestCase):
    """collect.py turns a run into the same envelope every other collector prints."""

    @staticmethod
    def args(**kw) -> argparse.Namespace:
        base = {"raw": False, "timeout": 120, "num": 10, "max_items": 25, "max_chars": 20000,
                "domain_type": "web", "location": None, "language": None, "format": "markdown",
                "input": None, "max_cost": 0.05}
        return argparse.Namespace(**{**base, **kw})

    def test_search_results_carry_the_origin_of_the_page_not_of_the_gateway(self):
        gw = FakeGateway(done({"results": [
            {"title": "BESS VN", "url": "https://www.vnexpress.net/a", "snippet": "s", "published_date": "2026-01-02"},
        ]}, cost={"value": 0}))
        doc = collect.monid_search(gw.client(), mc, self.args(query="bess"))
        hit = doc["results"][0]
        self.assertEqual((doc["provider"], doc["kind"], doc["count"], doc["cost_usd"]), ("monid", "search", 1, 0.0))
        self.assertEqual((hit["origin"], hit["source_type"], hit["date"]), ("vnexpress.net", "non-AI", "2026-01-02"))

    def test_fetch_reports_final_url_truncation_and_partial_errors(self):
        gw = FakeGateway(done({"results": [{"url": "https://a.vn", "final_url": "https://b.com.vn/p", "text": "x" * 50}],
                               "errors": [{"url": "https://dead.vn"}]}))
        doc = collect.monid_fetch(gw.client(), mc, self.args(urls=["https://a.vn"], max_chars=10))
        page = doc["results"][0]
        self.assertEqual((page["origin"], len(page["content"]), page["truncated"]), ("b.com.vn", 10, True))
        self.assertEqual(doc["errors"], [{"url": "https://dead.vn"}])

    def test_run_record_without_a_web_url_has_no_origin(self):
        gw = FakeGateway(done({"items": [{"name": "Acme", "employees": 40}, {"name": "B", "url": "https://b.io/x"}]}))
        doc = collect.monid_run(gw.client(), mc, self.args(endpoint_provider="p", endpoint="/e"))
        self.assertEqual([r["origin"] for r in doc["results"]], ["", "b.io"])
        self.assertEqual({r["source_type"] for r in doc["results"]}, {"gateway"})
        self.assertEqual(doc["results"][0]["record"], {"name": "Acme", "employees": 40})

    def test_run_with_a_single_record_returns_it_whole_with_its_urls(self):
        gw = FakeGateway(done({"profile": {"name": "Acme", "site": "https://acme.vn"}}))
        doc = collect.monid_run(gw.client(), mc, self.args(endpoint_provider="p", endpoint="/e"))
        self.assertEqual((doc["count"], doc["source_urls"]), (0, ["https://acme.vn"]))
        self.assertEqual(doc["output"]["profile"]["name"], "Acme")

    def test_bad_input_json_is_a_usage_error(self):
        with self.assertRaises(ValueError):
            collect.monid_run(FakeGateway().client(), mc, self.args(endpoint_provider="p", endpoint="/e", input="{oops"))


class Cli(unittest.TestCase):
    def test_every_monid_action_parses_and_routes_to_the_monid_runner(self):
        parser = collect.build_parser()
        for argv in (["balance"], ["search", "q", "--location", "VN"], ["fetch", "https://a.vn", "https://b.vn"],
                     ["discover", "q", "--free"], ["inspect", "tinyfish", "/free/search"],
                     ["run", "p", "/e", "-i", "{}", "--max-cost", "0.01"]):
            args = parser.parse_args(["monid", *argv])
            self.assertIs(args.func, collect.run_monid)
            self.assertIn(args.action, collect.MONID_ACTIONS)
            self.assertEqual(args.provider, "monid")


if __name__ == "__main__":
    unittest.main()

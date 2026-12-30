"""Tests for pacing, retries, 429 cooldowns and log rotation. Run: python3 -m unittest"""
import email.utils
import http.client
import json
import os
import tempfile
import unittest
from unittest import mock

import tests.test_proxy as t

proxy = t.proxy


class FakeClock:
    """Stands in for the `time` module inside the proxy so tests control the clock."""

    def __init__(self, now: float = 1000.0, wall: float = 1_700_000_000.0):
        self.now = now
        self.wall = wall

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return self.wall

    def advance(self, seconds: float):
        self.now += seconds
        self.wall += seconds


def reset_cooldowns():
    proxy._global_cooldown_until = 0.0
    proxy._model_cooldown_until.clear()
    proxy._budget_fallback_until = 0.0
    proxy._budget_probe_in_flight = False


class ClockTestCase(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        patcher = mock.patch.object(proxy, "time", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        reset_cooldowns()
        self.addCleanup(reset_cooldowns)


class RateBudgetTests(ClockTestCase):
    def test_reserve_under_limit_succeeds(self):
        budget = proxy.RateBudget(1000, 10)
        entry, wait = budget.reserve(400)
        self.assertEqual(wait, 0.0)
        self.assertEqual(entry, [self.clock.now, 400])
        self.assertEqual(budget.entries, [entry])

    def test_over_token_limit_waits_for_enough_old_entries_to_expire(self):
        budget = proxy.RateBudget(1000, 0)
        budget.reserve(300)              # t=0
        self.clock.advance(10)
        budget.reserve(300)              # t=10
        self.clock.advance(10)
        budget.reserve(300)              # t=20, 900 used
        self.clock.advance(5)            # t=25
        # 600 more needs 500 freed: the first two entries must leave -> t=10+60.
        entry, wait = budget.reserve(600)
        self.assertIsNone(entry)
        self.assertAlmostEqual(wait, 10 + 60 - 25)
        # 200 more needs only 100 freed: the first entry leaving is enough -> t=0+60.
        entry, wait = budget.reserve(200)
        self.assertIsNone(entry)
        self.assertAlmostEqual(wait, 60 - 25)
        self.assertEqual(len(budget.entries), 3)  # refused reservations aren't recorded

    def test_rpm_limit(self):
        budget = proxy.RateBudget(0, 2)
        budget.reserve(1)                # t=0
        self.clock.advance(5)
        budget.reserve(1)                # t=5
        self.clock.advance(5)            # t=10
        entry, wait = budget.reserve(1)
        self.assertIsNone(entry)
        self.assertAlmostEqual(wait, 50.0)  # the oldest request leaves at t=60
        self.clock.advance(50)
        entry, wait = budget.reserve(1)
        self.assertIsNotNone(entry)
        self.assertEqual(wait, 0.0)

    def test_check_flags_skip_limits(self):
        budget = proxy.RateBudget(100, 1)
        budget.reserve(100)
        entry, wait = budget.reserve(50, check_tokens=False, check_rpm=False)
        self.assertEqual(wait, 0.0)
        self.assertEqual(entry[1], 0)  # unchecked tokens aren't counted
        # Tokens unchecked, RPM still checked: refused on RPM.
        entry, wait = budget.reserve(50, check_tokens=False)
        self.assertIsNone(entry)
        self.assertGreater(wait, 0)
        # RPM unchecked, tokens still checked: refused on tokens.
        entry, wait = budget.reserve(50, check_rpm=False)
        self.assertIsNone(entry)
        self.assertGreater(wait, 0)

    def test_request_larger_than_budget_is_admitted_when_window_empty(self):
        budget = proxy.RateBudget(1000, 0)
        entry, wait = budget.reserve(5000)
        self.assertEqual(wait, 0.0)
        self.assertEqual(entry[1], 5000)
        # ...but it then blocks the next request until it leaves the window.
        entry, wait = budget.reserve(1)
        self.assertIsNone(entry)
        self.assertAlmostEqual(wait, 60.0)

    def test_correct_replaces_estimate(self):
        budget = proxy.RateBudget(1000, 0)
        entry, _ = budget.reserve(900)
        self.assertIsNone(budget.reserve(500)[0])
        budget.correct(entry, 100)
        self.assertEqual(entry[1], 100)
        self.assertIsNotNone(budget.reserve(500)[0])

    def test_entries_older_than_window_expire(self):
        budget = proxy.RateBudget(1000, 1)
        budget.reserve(1000)
        self.clock.advance(proxy.WINDOW + 0.01)
        entry, wait = budget.reserve(1000)
        self.assertEqual(wait, 0.0)
        self.assertEqual(budget.entries, [entry])


class WaitSecondsTests(ClockTestCase):
    def setUp(self):
        super().setUp()
        for name, value in (("MIN_WAIT", 2.0), ("MAX_WAIT", 60.0)):
            patcher = mock.patch.object(proxy, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_numeric_retry_after(self):
        self.assertEqual(proxy._hint_seconds({"Retry-After": "7"}, b"", 0), 7.5)
        self.assertEqual(proxy.wait_seconds({"Retry-After": "7"}, b"", 0), 7.5)

    def test_http_date_retry_after(self):
        date = email.utils.formatdate(self.clock.wall + 20, usegmt=True)
        self.assertAlmostEqual(proxy._hint_seconds({"Retry-After": date}, b"", 0), 20.5)

    def test_past_http_date_falls_back(self):
        date = email.utils.formatdate(self.clock.wall - 20, usegmt=True)
        self.assertEqual(proxy._hint_seconds({"Retry-After": date}, b"", 3), 8)

    def test_unparseable_retry_after_falls_back(self):
        self.assertEqual(proxy._hint_seconds({"Retry-After": "soon"}, b"", 2), 4)

    def test_retry_after_in_body(self):
        self.assertEqual(proxy._hint_seconds({}, b'{"error": {"retry_after": 12}}', 0), 12.5)
        self.assertEqual(proxy._hint_seconds(None, b'{"RETRY_AFTER_SECONDS": 3.5}', 0), 4.0)

    def test_header_wins_over_body(self):
        self.assertEqual(proxy._hint_seconds({"Retry-After": "1"}, b'{"retry_after": 30}', 0), 1.5)

    def test_malformed_retry_after_in_body_falls_back(self):
        self.assertEqual(proxy._hint_seconds({}, b'{"retry_after": .}', 2), 4)

    def test_exponential_fallback(self):
        self.assertEqual([proxy._hint_seconds({}, b"", a) for a in range(4)], [1, 2, 4, 8])
        self.assertEqual(proxy._hint_seconds({}, b"", 10), 60.0)

    def test_clamped_to_min_and_max(self):
        self.assertEqual(proxy.wait_seconds({}, b"", 0), 2.0)
        self.assertEqual(proxy.wait_seconds({"Retry-After": "0"}, b"", 0), 2.0)
        self.assertEqual(proxy.wait_seconds({"Retry-After": "-5"}, b"", 0), 2.0)
        self.assertEqual(proxy.wait_seconds({"Retry-After": "500"}, b"", 0), 60.0)
        self.assertEqual(proxy.wait_seconds({}, b'{"retry_after": 500}', 0), 60.0)


class ParsingHelperTests(unittest.TestCase):
    def test_is_shared_tpm_limit(self):
        self.assertTrue(proxy.is_shared_tpm_limit(b'{"code": "TOKENS_PER_MINUTE_EXCEEDED"}'))
        self.assertTrue(proxy.is_shared_tpm_limit(b"Rate limit: tokens per minute reached"))
        self.assertTrue(proxy.is_shared_tpm_limit(b'{"code": "TPM_LIMIT_EXCEEDED"}'))
        self.assertTrue(proxy.is_shared_tpm_limit(b"600000 tokens-per-minute quota exceeded"))
        self.assertFalse(proxy.is_shared_tpm_limit(b'{"code": "requests_per_minute_exceeded"}'))
        self.assertFalse(proxy.is_shared_tpm_limit(b""))
        self.assertFalse(proxy.is_shared_tpm_limit(None))

    def test_is_credit_budget_error(self):
        self.assertTrue(proxy.is_credit_budget_error(402, {}, b""))
        self.assertTrue(proxy.is_credit_budget_error(429, {}, b'{"error": {"code": "daily_credit_budget_exceeded"}}'))
        self.assertTrue(proxy.is_credit_budget_error(429, {}, b'{"message": "Daily credit budget exhausted"}'))
        self.assertTrue(proxy.is_credit_budget_error(429, {}, b'{"error": "Insufficient credits remaining"}'))
        self.assertTrue(proxy.is_credit_budget_error(429, {}, b'{"error": "insufficient_quota"}'))
        self.assertTrue(proxy.is_credit_budget_error(403, {}, b'{"error": "Credit limit exceeded"}'))
        self.assertTrue(proxy.is_credit_budget_error(429, {"Retry-After": "3600"}, b'{"error": "rate limit"}'))
        self.assertTrue(proxy.is_credit_budget_error(200, {}, b'{"error": "daily budget exceeded"}'))
        # Non-budget errors must not trigger fallback.
        self.assertFalse(proxy.is_credit_budget_error(403, {}, b'{"error": "Invalid API key"}'))
        self.assertFalse(proxy.is_credit_budget_error(429, {"Retry-After": "10"}, b'{"error": "slow down"}'))
        self.assertFalse(proxy.is_credit_budget_error(
            429, {"Retry-After": "3600"}, b'{"code": "tokens_per_minute_exceeded", "note": "daily credit budget ok"}'
        ))
        self.assertFalse(proxy.is_credit_budget_error(
            429, {"Retry-After": "3600"}, b'{"code": "requests_per_minute_exceeded"}'
        ))
        self.assertFalse(proxy.is_credit_budget_error(500, {}, b'{"error": "credit budget"}'))

    def test_assist_models_and_neon_only_default(self):
        self.assertEqual(proxy.FREE_MODEL_FALLBACK_ORDER, ["gemini-4-neon"])
        for model in ("gemini-4-neon", "gemini-4-carbon", "gemini-4-hydrogen"):
            self.assertIn(model, proxy.ASSIST_MODELS)
        self.assertEqual(proxy.assist_model_for("gemini-4-neon-withtools"), "gemini-4-neon")
        self.assertEqual(proxy.assist_model_for("gemini-4-carbon-withtools"), "gemini-4-carbon")
        self.assertEqual(proxy.assist_model_for("gemini-4-hydrogen-withtools"), "gemini-4-hydrogen")
        self.assertEqual(proxy.assist_model_for("unknown-withtools"), "gemini-4-neon")

    def test_parse_usage(self):
        self.assertEqual(proxy.parse_usage(b'{"usage": {"prompt_tokens": 12, "completion_tokens": 3}}'), (12, 3))
        self.assertEqual(proxy.parse_usage(b'{"usage": {"prompt_tokens": 12}}'), (12, 0))
        self.assertIsNone(proxy.parse_usage(b'{"choices": []}'))
        # The last usage block in a stream wins.
        stream = (b'data: {"usage": {"prompt_tokens": 1, "completion_tokens": 1}}\n\n'
                  b'data: {"usage": {"prompt_tokens": 40, "completion_tokens": 9}}\n\n')
        self.assertEqual(proxy.parse_usage(stream), (40, 9))


class CooldownTests(ClockTestCase):
    def test_global_cooldown_applies_to_every_model(self):
        proxy.set_cooldown(10)
        self.assertEqual(proxy.cooldown_remaining(), 10)
        self.assertEqual(proxy.cooldown_remaining("any-model"), 10)
        self.clock.advance(4)
        self.assertEqual(proxy.cooldown_remaining("any-model"), 6)
        self.clock.advance(7)
        self.assertEqual(proxy.cooldown_remaining(), 0.0)

    def test_model_cooldown_applies_only_to_that_model(self):
        proxy.set_cooldown(10, model="a", is_global=False)
        self.assertEqual(proxy.cooldown_remaining("a"), 10)
        self.assertEqual(proxy.cooldown_remaining("b"), 0.0)
        self.assertEqual(proxy.cooldown_remaining(), 0.0)

    def test_model_and_global_cooldown(self):
        proxy.set_cooldown(10, model="a", is_global=True)
        self.assertEqual(proxy.cooldown_remaining("b"), 10)
        proxy.set_cooldown(30, model="a", is_global=False)
        self.assertEqual(proxy.cooldown_remaining("a"), 30)
        self.assertEqual(proxy.cooldown_remaining("b"), 10)

    def test_shorter_cooldown_never_shortens_a_longer_one(self):
        proxy.set_cooldown(30, model="a")
        proxy.set_cooldown(5, model="a")
        self.assertEqual(proxy.cooldown_remaining("a"), 30)
        self.assertEqual(proxy.cooldown_remaining(), 30)

    def test_pick_prefers_requested_model(self):
        order = ["gemini-4-neon", "gemini-4-carbon", "gemini-4-hydrogen"]
        with mock.patch.object(proxy, "FREE_MODEL_FALLBACK_ORDER", order):
            proxy.set_cooldown(10, model=order[0], is_global=False)
            self.assertEqual(proxy.pick_healthy_assist_model(order[2]), order[2])

    def test_pick_falls_back_to_first_healthy_model(self):
        order = ["gemini-4-neon", "gemini-4-carbon", "gemini-4-hydrogen"]
        with mock.patch.object(proxy, "FREE_MODEL_FALLBACK_ORDER", order):
            proxy.set_cooldown(10, model=order[0], is_global=False)
            proxy.set_cooldown(10, model=order[2], is_global=False)
            self.assertEqual(proxy.pick_healthy_assist_model(order[2]), order[1])

    def test_pick_soonest_available_when_all_cooling(self):
        order = ["gemini-4-neon", "gemini-4-carbon", "gemini-4-hydrogen"]
        with mock.patch.object(proxy, "FREE_MODEL_FALLBACK_ORDER", order):
            for i, model in enumerate(order):
                proxy.set_cooldown(50 - i, model=model, is_global=False)
            proxy._model_cooldown_until[order[2]] = self.clock.now + 5
            self.assertEqual(proxy.pick_healthy_assist_model(order[0]), order[2])
            # The requested model is kept when it is the soonest.
            proxy._model_cooldown_until[order[0]] = self.clock.now + 1
            self.assertEqual(proxy.pick_healthy_assist_model(order[0]), order[0])

    def test_cooldown_expiry_makes_model_healthy_again(self):
        order = ["gemini-4-neon", "gemini-4-carbon", "gemini-4-hydrogen"]
        with mock.patch.object(proxy, "FREE_MODEL_FALLBACK_ORDER", order):
            proxy.set_cooldown(10, model=order[0], is_global=False)
            self.assertNotEqual(proxy.pick_healthy_assist_model(order[0]), order[0])
            self.clock.advance(10)
            self.assertEqual(proxy.pick_healthy_assist_model(order[0]), order[0])

    def test_neon_only_never_rotates_away_from_neon(self):
        proxy.set_cooldown(10, model="gemini-4-neon", is_global=False)
        self.assertEqual(proxy.pick_healthy_assist_model("gemini-4-neon"), "gemini-4-neon")


class BudgetFallbackStateTests(ClockTestCase):
    def test_budget_fallback_seconds(self):
        with mock.patch.object(proxy, "BUDGET_REPROBE_SECONDS", 900.0):
            self.assertEqual(proxy.budget_fallback_seconds({}, b""), 900.0)
            self.assertEqual(proxy.budget_fallback_seconds({"Retry-After": "14400"}, b""), 900.0)
            self.assertEqual(proxy.budget_fallback_seconds({"Retry-After": "300"}, b""), 300.0)
            self.assertEqual(proxy.budget_fallback_seconds({"Retry-After": "5"}, b""), 60.0)

    def test_single_flight_probe_lifecycle(self):
        self.assertEqual(proxy.acquire_budget_route(), (False, False))
        proxy.activate_budget_fallback(900.0, orig_model="gemini-4-neon-withtools")
        self.assertEqual(proxy.acquire_budget_route(), (True, False))
        self.assertAlmostEqual(proxy.budget_fallback_remaining(), 900.0)

        self.clock.advance(900.0)
        # Exactly one request gets to probe; concurrent ones keep routing to Assist.
        self.assertEqual(proxy.acquire_budget_route(), (False, True))
        self.assertEqual(proxy.acquire_budget_route(), (True, False))

        # Releasing a failed/cancelled probe lets the next request try probing again.
        proxy.release_budget_probe()
        self.assertEqual(proxy.acquire_budget_route(), (False, True))

        # Clearing on probe success restores normal native routing.
        proxy.clear_budget_fallback("gemini-4-neon-withtools")
        self.assertEqual(proxy.budget_fallback_remaining(), 0.0)
        self.assertEqual(proxy.acquire_budget_route(), (False, False))


class ScriptedUpstreamTests(unittest.TestCase):
    """Drive the real proxy; the fake upstream replies from `self.script` before its normal reply."""

    def setUp(self):
        reset_cooldowns()
        self.addCleanup(reset_cooldowns)
        # Earlier stream tests can leave half-closed keep-alive connections in the pool;
        # one of those would add a network-error retry and skew the counts below.
        with proxy.POOL.lock:
            for conn in proxy.POOL.pool:
                conn.close()
            proxy.POOL.pool.clear()
        self.pauses = []
        self.script = []
        test = self
        original = t.FakeUpstream.do_POST

        def scripted_do_post(handler):
            if not test.script:
                return original(handler)
            status, headers, data = test.script.pop(0)
            t.FakeUpstream.requests.append(json.loads(handler.rfile.read(int(handler.headers["Content-Length"]))))
            handler.send_response(status)
            for k, v in headers.items():
                handler.send_header(k, v)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(data)))
            handler.end_headers()
            handler.wfile.write(data)

        t.FakeUpstream.do_POST = scripted_do_post
        self.addCleanup(setattr, t.FakeUpstream, "do_POST", original)
        for target, name, value in (
            (proxy.Proxy, "pause", lambda handler, seconds: self.pauses.append(seconds)),
            (proxy, "MIN_WAIT", 2.0),
            (proxy, "MAX_WAIT", 60.0),
            (proxy, "MAX_RETRIES", 3),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def post(self, model: str, tools=None, replies=None, sync=False):
        """Send a non-streaming chat request; return (status, body bytes)."""
        t.FakeUpstream.replies = list(replies) if replies is not None else ["ok"]
        t.FakeUpstream.requests = []
        payload = {
            "model": model, "stream": False, "messages": [{"role": "user", "content": "hi"}],
        }
        if tools is not None:
            payload["tools"] = list(tools)
        conn = http.client.HTTPConnection("127.0.0.1", t.PROXY_SERVER.server_address[1], timeout=10)
        conn.request("POST", "/v1/chat/completions", body=json.dumps(payload),
                     headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        data = resp.read()
        if sync:
            # A reply can arrive before the server applies its usage correction. The
            # next request on the same connection runs only after that correction.
            conn.request("GET", "/healthz")
            conn.getresponse().read()
        conn.close()
        return resp.status, data

    def enable_pacing(self):
        clock = FakeClock()
        budget = proxy.RateBudget(600000, 118)

        def pause(handler, seconds):
            self.pauses.append(seconds)
            clock.advance(seconds)

        for patcher in (
            mock.patch.multiple(proxy, TOKEN_BUDGET=600000, RPM_BUDGET=118, COMPLETION_RESERVE=8000,
                                PACE_FREE_MODELS=True, BUDGET=budget,
                                time=mock.Mock(wraps=proxy.time, monotonic=clock.monotonic)),
            mock.patch.object(proxy.Proxy, "pause", pause),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        return budget, clock

    def test_paid_and_direct_free_share_actual_usage_for_one_minute(self):
        budget, clock = self.enable_pacing()
        self.script = [(200, {}, b'{"choices":[{"message":{"content":"ok"}}],'
                                 b'"usage":{"prompt_tokens":590000,"completion_tokens":2000}}')]
        self.assertEqual(self.post("gemini-4-neon-withtools", sync=True)[0], 200)
        self.assertEqual(budget.entries, [[clock.now, 592000]])
        clock.advance(15)
        self.assertEqual(self.post("gemini-4-neon", tools=[t.READ_TOOL], sync=True)[0], 200)
        self.assertEqual(self.pauses, [45.05])
        self.assertEqual(budget.entries, [[clock.now, 15]])
        self.assertEqual(t.FakeUpstream.requests[0]["model"], "gemini-4-neon")
        self.assertNotIn("tools", t.FakeUpstream.requests[0])

    def test_large_native_fallback_paces_the_rewritten_assist_prompt(self):
        budget, clock = self.enable_pacing()
        # Room for the native prompt + reserve, but not the longer Assist prompt.
        budget.reserve(591850)
        clock.advance(10)
        first = clock.now
        self.script = [(402, {}, b'{"error":"daily credit budget exhausted"}')]
        status, _ = self.post("gemini-4-neon-withtools-large", tools=[t.READ_TOOL], sync=True)
        self.assertEqual(status, 200)
        paid, free = t.FakeUpstream.requests
        self.assertEqual([paid["model"], free["model"]], ["gemini-4-neon-withtools", "gemini-4-neon"])
        self.assertIn("tools", paid)
        self.assertNotIn("tools", free)
        self.assertEqual(self.pauses, [50.05])
        self.assertEqual(budget.entries, [[first, proxy.estimate_tokens(json.dumps(paid).encode())],
                                          [clock.now, 15]])

    def test_minute_limit_retries_paid_and_counts_both_sends(self):
        budget, clock = self.enable_pacing()
        self.script = [(429, {"Retry-After": "180"}, b'{"code":"TPM_LIMIT_EXCEEDED","message":"quota exceeded"}')]
        status, _ = self.post("gemini-4-neon-withtools", sync=True)
        self.assertEqual(status, 200)
        self.assertEqual([r["model"] for r in t.FakeUpstream.requests], ["gemini-4-neon-withtools"] * 2)
        self.assertEqual(proxy.budget_fallback_remaining(), 0)
        self.assertGreaterEqual(self.pauses[0], 60)
        # The retry gets a new reservation after the cooldown, not a stale one.
        self.assertEqual(budget.entries, [[clock.now, 15]])

    def test_retry_releases_only_the_unused_output_reserve(self):
        budget, clock = self.enable_pacing()
        first = clock.now
        self.script = [(503, {}, b'{"error":"down"}')]
        self.assertEqual(self.post("gemini-4-neon", sync=True)[0], 200)
        prompt = proxy.estimate_tokens(json.dumps(t.FakeUpstream.requests[0], ensure_ascii=False).encode())
        self.assertEqual(budget.entries, [[first, prompt], [clock.now, 15]])

    def test_500_then_200_is_retried(self):
        self.script = [(500, {}, b'{"error": "boom"}')]
        status, data = self.post("paid-model")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["choices"][0]["message"]["content"], "ok")
        self.assertEqual(len(t.FakeUpstream.requests), 2)
        self.assertEqual(self.pauses, [2.0])  # 2**0 = 1s, raised to MIN_WAIT

    def test_400_is_passed_through_unchanged(self):
        body = b'{"error": {"message": "bad request", "code": 400}}'
        self.script = [(400, {}, body)]
        status, data = self.post("paid-model")
        self.assertEqual(status, 400)
        self.assertEqual(data, body)
        self.assertEqual(len(t.FakeUpstream.requests), 1)
        self.assertEqual(self.pauses, [])

    def test_429_on_assist_model_rotates_to_next_model(self):
        order = ["gemini-4-neon", "gemini-4-carbon", "gemini-4-hydrogen"]
        with mock.patch.object(proxy, "FREE_MODEL_FALLBACK_ORDER", order):
            self.script = [(429, {"Retry-After": "10"}, b'{"error": "requests_per_minute_exceeded"}')]
            status, _ = self.post(order[1])
            self.assertEqual(status, 200)
            self.assertEqual([r["model"] for r in t.FakeUpstream.requests], [order[1], order[2]])
            self.assertGreater(proxy.cooldown_remaining(order[1]), 9)
            self.assertEqual(proxy.cooldown_remaining(), 0.0)  # no global cooldown

    def test_429_on_neon_assist_does_not_rotate_to_other_models(self):
        self.script = [(429, {"Retry-After": "10"}, b'{"error": "requests_per_minute_exceeded"}')]
        status, _ = self.post("gemini-4-neon")
        self.assertEqual(status, 200)
        self.assertEqual([r["model"] for r in t.FakeUpstream.requests], ["gemini-4-neon", "gemini-4-neon"])
        self.assertGreater(proxy.cooldown_remaining("gemini-4-neon"), 9)
        self.assertEqual(proxy.cooldown_remaining(), 0.0)

    def test_shared_tpm_429_does_not_rotate_and_cools_globally(self):
        self.script = [(429, {"Retry-After": "10"}, b'{"error": {"code": "tokens_per_minute_exceeded"}}')]
        status, _ = self.post("gemini-4-neon")
        self.assertEqual(status, 200)
        self.assertEqual([r["model"] for r in t.FakeUpstream.requests], ["gemini-4-neon", "gemini-4-neon"])
        self.assertGreater(proxy.cooldown_remaining(), 9)
        self.assertEqual(proxy._model_cooldown_until, {})
        self.assertEqual(len(self.pauses), 1)  # waited out the global cooldown once
        self.assertGreater(self.pauses[0], 10)

    def test_withtools_credit_budget_429_fails_over_to_neon_assist_and_reprobes(self):
        tool_reply = '<tool_call>{"name": "read_file", "arguments": {"filePath": "/a"}}</tool_call>'
        # 1. First request hits daily credit budget exhaustion on -withtools; same request
        #    fails over to gemini-4-neon with Assist tool emulation and parses <tool_call>.
        self.script = [(429, {"Retry-After": "3600"}, b'{"error": {"code": "daily_credit_budget_exceeded"}}')]
        status, data = self.post("gemini-4-neon-withtools", tools=[t.READ_TOOL], replies=[tool_reply])
        self.assertEqual(status, 200)
        self.assertEqual([r["model"] for r in t.FakeUpstream.requests], ["gemini-4-neon-withtools", "gemini-4-neon"])
        self.assertNotIn("tools", t.FakeUpstream.requests[1])  # flattened into Assist prompt
        choice = json.loads(data)["choices"][0]
        self.assertEqual(choice["finish_reason"], "tool_calls")
        self.assertEqual(choice["message"]["tool_calls"][0]["function"]["name"], "read_file")
        self.assertGreater(proxy.budget_fallback_remaining(), 0)
        self.assertEqual(self.pauses, [])  # immediate failover with no cooldown wait

        # 2. While fallback window is active, subsequent -withtools requests go straight to Assist.
        status, _ = self.post("gemini-4-neon-withtools", tools=[t.READ_TOOL], replies=["assist answer"])
        self.assertEqual(status, 200)
        self.assertEqual([r["model"] for r in t.FakeUpstream.requests], ["gemini-4-neon"])

        # 3. Once the window expires, the next request probes -withtools and resumes native mode on 200.
        proxy._budget_fallback_until = proxy.time.monotonic() - 1.0
        status, data = self.post("gemini-4-neon-withtools", tools=[t.READ_TOOL], replies=["native back"])
        self.assertEqual(status, 200)
        self.assertEqual([r["model"] for r in t.FakeUpstream.requests], ["gemini-4-neon-withtools"])
        self.assertIn("tools", t.FakeUpstream.requests[0])  # native tools preserved
        self.assertEqual(proxy.budget_fallback_remaining(), 0.0)
        self.assertEqual(json.loads(data)["choices"][0]["message"]["content"], "native back")

    def test_streaming_withtools_credit_budget_429_fails_over_to_assist_sse(self):
        tool_reply = 'Reading it. <tool_call>{"name": "read_file", "arguments": {"filePath": "/a"}}</tool_call>'
        self.script = [(429, {"Retry-After": "3600"}, b'{"error": "Daily credit budget exhausted"}')]
        t.FakeUpstream.replies = [tool_reply]
        t.FakeUpstream.requests = []
        conn = http.client.HTTPConnection("127.0.0.1", t.PROXY_SERVER.server_address[1], timeout=10)
        conn.request("POST", "/v1/chat/completions", body=json.dumps({
            "model": "gemini-4-neon-withtools", "stream": True,
            "messages": [{"role": "user", "content": "read it"}], "tools": [t.READ_TOOL],
        }), headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        raw = resp.read().decode()
        conn.close()
        self.assertEqual(resp.status, 200)
        self.assertEqual([r["model"] for r in t.FakeUpstream.requests], ["gemini-4-neon-withtools", "gemini-4-neon"])
        content, calls, finish = "", {}, None
        for line in raw.splitlines():
            if not line.startswith("data: {"):
                continue
            evt = json.loads(line[6:])
            choice = evt["choices"][0]
            delta = choice["delta"]
            content += delta.get("content") or ""
            for tc in delta.get("tool_calls") or []:
                entry = calls.setdefault(tc["index"], {"name": "", "arguments": ""})
                entry["name"] += tc.get("function", {}).get("name", "")
                entry["arguments"] += tc.get("function", {}).get("arguments", "")
            finish = choice["finish_reason"] or finish
        self.assertEqual(content.strip(), "Reading it.")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["name"], "read_file")
        self.assertEqual(json.loads(calls[0]["arguments"]), {"filePath": "/a"})
        self.assertEqual(finish, "tool_calls")

    def test_withtools_reprobe_budget_error_stays_on_assist(self):
        proxy._budget_fallback_until = proxy.time.monotonic() - 1.0
        self.script = [(402, {}, b'{"error": "Daily credit budget exhausted"}')]
        status, data = self.post("gemini-4-neon-withtools", tools=[t.READ_TOOL], replies=["still assist"])
        self.assertEqual(status, 200)
        self.assertEqual([r["model"] for r in t.FakeUpstream.requests], ["gemini-4-neon-withtools", "gemini-4-neon"])
        self.assertEqual(json.loads(data)["choices"][0]["message"]["content"], "still assist")
        self.assertGreater(proxy.budget_fallback_remaining(), 0)
        self.assertFalse(proxy._budget_probe_in_flight)

    def test_withtools_normal_tpm_429_does_not_trigger_assist_fallback(self):
        self.script = [(429, {"Retry-After": "10"}, b'{"error": {"code": "tokens_per_minute_exceeded"}}')]
        status, _ = self.post("gemini-4-neon-withtools", tools=[t.READ_TOOL])
        self.assertEqual(status, 200)
        self.assertEqual(
            [r["model"] for r in t.FakeUpstream.requests],
            ["gemini-4-neon-withtools", "gemini-4-neon-withtools"],
        )
        self.assertEqual(proxy.budget_fallback_remaining(), 0.0)

    def test_withtools_empty_200_budget_error_fails_over_to_assist(self):
        self.script = [(200, {}, b'{"choices": [], "error": {"message": "Daily credit budget exhausted"}}')]
        status, data = self.post("gemini-4-neon-withtools", tools=[t.READ_TOOL], replies=["assist rescued"])
        self.assertEqual(status, 200)
        self.assertEqual([r["model"] for r in t.FakeUpstream.requests], ["gemini-4-neon-withtools", "gemini-4-neon"])
        self.assertEqual(json.loads(data)["choices"][0]["message"]["content"], "assist rescued")
        self.assertGreater(proxy.budget_fallback_remaining(), 0)

    def test_auto_assist_fallback_disabled_passes_402_through(self):
        with mock.patch.object(proxy, "AUTO_ASSIST_FALLBACK", False):
            self.script = [(402, {}, b'{"error": "Daily credit budget exhausted"}')]
            status, _ = self.post("gemini-4-neon-withtools", tools=[t.READ_TOOL])
        self.assertEqual(status, 402)
        self.assertEqual([r["model"] for r in t.FakeUpstream.requests], ["gemini-4-neon-withtools"])
        self.assertEqual(proxy.budget_fallback_remaining(), 0.0)

    def test_429_on_paid_model_cools_down_without_rotating(self):
        self.script = [(429, {"Retry-After": "10"}, b'{"error": "slow down"}')]
        status, _ = self.post("paid-model")
        self.assertEqual(status, 200)
        self.assertEqual([r["model"] for r in t.FakeUpstream.requests], ["paid-model", "paid-model"])
        self.assertGreater(proxy.cooldown_remaining(), 9)

    def test_retries_stop_after_max_retries(self):
        # After MAX_RETRIES retries the last upstream error is passed to VS Code as-is.
        self.script = [(503, {}, b'{"error": "down %d"}' % i) for i in range(10)]
        status, data = self.post("paid-model")
        self.assertEqual(len(t.FakeUpstream.requests), proxy.MAX_RETRIES + 1)
        self.assertEqual(status, 503)
        self.assertEqual(data, b'{"error": "down 3"}')
        self.assertEqual(len(self.pauses), proxy.MAX_RETRIES)

    def test_unreachable_upstream_gives_502_after_max_retries(self):
        dead = proxy.UpstreamPool(f"http://127.0.0.1:{t._free_port()}", timeout=2)
        with mock.patch.object(proxy, "POOL", dead):
            status, data = self.post("paid-model")
        self.assertEqual(status, 502)
        self.assertIn(b"upstream unreachable", data)
        self.assertEqual(len(self.pauses), proxy.MAX_RETRIES)


class UsageLogRotationTests(unittest.TestCase):
    def test_usage_log_rotates_and_rewrites_header(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "usage.csv")
            with mock.patch.object(proxy, "USAGE_LOG", path), mock.patch.object(proxy, "LOG_MAX_BYTES", 200):
                rows = [("2026-11-24T00:00:%02d" % i, "m", 200, 10, 5, 20, 0, 0.0, 1.0) for i in range(10)]
                for row in rows:
                    proxy.record_usage(row)
                with open(path + ".1") as f:
                    rotated = f.read()
                with open(path) as f:
                    current = f.read()
            self.assertTrue(rotated.startswith(proxy.USAGE_HEADER))
            self.assertEqual(rotated.count(proxy.USAGE_HEADER), 1)
            self.assertTrue(current.startswith(proxy.USAGE_HEADER))
            self.assertEqual(current.count(proxy.USAGE_HEADER), 1)
            # The rotated file ends where the current one begins: no row lost or repeated.
            lines = [l for l in (rotated + current).splitlines() if l + "\n" != proxy.USAGE_HEADER]
            expected = [",".join(map(str, r)) for r in rows]
            self.assertEqual(lines, expected[-len(lines):])
            self.assertTrue(current.endswith(expected[-1] + "\n"))


if __name__ == "__main__":
    unittest.main()

"""Gift checkout availability: real local handlers, a temporary DB and fake upstream."""
from contextlib import ExitStack
import http.client
import io
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error

import server


AVAILABILITY = "/orders/gift-availability"
OPEN = {"code": 0, "msg": "success", "data": {"paused": False, "message": ""}}
PAUSED = {"code": 0, "msg": "success", "data": {"paused": True, "message": "礼品卡维护中，请晚些再来。"}}
GIFT = {"product_id": 9, "amount": 10}
DETAIL = {"id": 9, "name": "fixture", "amounts": [10], "brand_levels": {"level_2": {}},
          "display_buy_rate": "1.00", "service_fee_rmb": 0}


class GiftAvailabilityTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        tmp = stack.enter_context(tempfile.TemporaryDirectory())
        for key, value in dict(DB_FILE=str(Path(tmp) / "shop.db"), RATE_LIMITER=server.RateLimiter(),
                               ORDER_SECRETS={}, ENABLE_AI=True, ENABLE_GIFTCARD=True,
                               UPSTREAM_BASE="https://fixture.invalid/api/v1", UPSTREAM_PAY_PASS="fixture",
                               upstream_token="fixture", token_expire=time.time() + 3600).items():
            stack.enter_context(patch.object(server, key, value))
        server.init_db()
        self.availability = OPEN
        self.dispatch = (409, {"code": 1020, "msg": "礼品卡暂停，恢复时间另行通知。"})
        self.calls = []
        stack.enter_context(patch.object(server.urllib.request, "urlopen", side_effect=self.upstream))
        self.qr = stack.enter_context(patch.object(server, "payment_qr", return_value="fixture-qr"))
        self.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        stack.callback(thread.join)
        stack.callback(self.httpd.server_close)
        stack.callback(self.httpd.shutdown)

    def upstream(self, request, timeout):
        path = request.full_url.removeprefix(server.UPSTREAM_BASE)
        self.calls.append(path)
        if path == AVAILABILITY:
            self.assertEqual((request.get_method(), request.get_header("Authorization"), timeout),
                             ("GET", "Bearer fixture", 5))
            result = self.availability
        elif path == "/wallet/recharge/55":
            result = {"code": 0, "data": {"id": 55, "status": 1, "amount": server.read_order(1)["sell_price"]}}
        elif path in ("/orders", "/orders/ai-membership"):
            self.assertEqual(request.get_method(), "POST")
            result = self.dispatch
        else:
            result = {"code": 0, "data": {
                "/products/9": DETAIL,
                "/site/ai-membership-plans": {"plans": [{"id": 2, "enabled": True, "price_rmb": 10}]},
                "/wallet/recharge": {"id": 55, "pay_data": {"qr_code": "fixture"}},
                "/wallet": {"balance": 500},
            }[path]}
        if isinstance(result, Exception):
            raise result
        if isinstance(result, tuple):
            status, payload = result
            raise urllib.error.HTTPError(request.full_url, status, "fixture", {}, io.BytesIO(json.dumps(payload).encode()))
        return io.BytesIO(json.dumps(result).encode())

    def post(self, path="/api/create-order", body=GIFT):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_port, timeout=5)
        try:
            conn.request("POST", path, json.dumps(body), {"Content-Type": "application/json", "Idempotency-Key": "a"*64})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def create(self, ai=False):
        status, result = self.post("/api/create-ai-order", {"plan_id": 2}) if ai else self.post()
        self.assertEqual((status, result["code"], result["data"]["qr_code"]), (200, 0, "fixture-qr"))
        return {"order_id": result["data"]["id"], "access_token": result["data"]["access_token"]}

    def assert_blocked(self, status, code, msg):
        self.assertEqual(self.post(), (status, {"code": code, "msg": msg}))
        self.assertNotIn("/wallet/recharge", self.calls)
        self.qr.assert_not_called()
        with server.database() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM checkout_requests").fetchone()[0], 0)

    def test_pause_before_qr_then_reopen_with_same_key(self):
        self.availability = PAUSED
        self.assert_blocked(409, 1020, PAUSED["data"]["message"])
        self.availability = OPEN
        self.create()
        self.assertEqual(self.calls, ["/products/9", AVAILABILITY, "/products/9", AVAILABILITY, "/wallet/recharge"])

    def test_configuration_error_uses_503_business_message(self):
        self.availability = (503, {"code": 1021, "data": None, "msg": "通道状态读取失败，请稍后再试。"})
        self.assert_blocked(503, 1021, "通道状态读取失败，请稍后再试。")

    def test_missing_message_uses_pause_fallback(self):
        self.availability = {"code": 0, "data": {"paused": True, "message": "  "}}
        self.assert_blocked(409, 1020, "当前礼品卡充值通道暂时异常，正在紧急处理中，请稍后再试。给您带来的不便，敬请谅解。")

    def test_unknown_state_never_charges_or_leaks_raw_error(self):
        for value in (None, {"code": 0}, {"code": 0, "data": {"paused": "false"}},
                      {"code": 0, "data": {"paused": 0}}, (503, {"code": 99, "msg": "internal error"}), TimeoutError()):
            with self.subTest(value=value):
                self.availability = value
                self.assert_blocked(503, 1021, "暂时无法确认礼品卡下单状态，请稍后重试。")

    def test_existing_unpaid_qr_is_withheld_on_replay_and_resume(self):
        order = self.create()
        self.availability = PAUSED
        expected = (409, {"code": 1020, "msg": PAUSED["data"]["message"]})
        self.assertEqual(self.post(), expected)
        self.assertEqual(self.post("/api/payment-info", order), expected)
        self.qr.assert_called_once()
        self.availability = OPEN
        self.assertEqual(self.create(), order)
        self.assertEqual(self.calls.count("/wallet/recharge"), 1)

    def test_paid_during_preflight_returns_order_not_unpaid_notice_or_qr(self):
        self.create()

        def confirm_payment():
            with server.database() as db:
                db.execute("UPDATE orders SET payment_verified=1 WHERE id=1")
            raise server.GiftCheckoutError(1020)

        with patch.object(server, "ensure_gift_available", side_effect=confirm_payment):
            status, reply = self.post()
        self.assertEqual(status, 200)
        self.assertTrue(reply["data"]["paid"])
        self.assertIsNone(reply["data"]["qr_code"])
        self.qr.assert_called_once()

    def check_paid_block(self, background=False):
        order = self.create()
        if background:
            server.maintenance_tick()
        status, result = self.post("/api/check-recharge", order)
        self.assertEqual((status, result["code"]), (200, 0))
        flags = result["data"]
        self.assertTrue(flags["paid"] and flags["review_required"])
        self.assertFalse(flags["processing"] or flags["need_account"])
        self.assertEqual(flags["gift_notice"], self.dispatch[1]["msg"])
        server.init_db()
        row = server.read_order(1)
        self.assertEqual((row["fulfillment_state"], row["payment_verified"], row["upstream_order_id"]), ("review", 1, 0))
        self.assertEqual(server.public_order(row)["fail_reason"], flags["gift_notice"])
        self.assertEqual(self.post("/api/check-recharge", order)[1], result)
        replay = self.post()[1]["data"]
        self.assertTrue(replay["paid"])
        self.assertIsNone(replay["qr_code"])
        self.assertEqual(replay["gift_notice"], flags["gift_notice"])
        self.assertEqual(self.calls.count(AVAILABILITY), 1)
        self.assertEqual(self.calls.count("/orders"), 1)
        self.assertEqual(self.calls.count("/wallet/recharge"), 1)

    def test_409_after_payment_stops_dispatch_and_retains_notice(self):
        self.check_paid_block()

    def test_worker_503_after_payment_preserves_business_notice_and_never_retries(self):
        self.dispatch = (503, {"code": 1021, "msg": "暂时无法确认礼品卡下单状态，请稍后重试。"})
        self.check_paid_block(background=True)

    def test_unrelated_503_stays_generic_review(self):
        self.dispatch = (503, {"code": 88, "msg": "internal details"})
        result = self.post("/api/check-recharge", self.create())[1]["data"]
        self.assertTrue(result["review_required"])
        self.assertNotIn("gift_notice", result)
        self.assertNotIn("internal details", str(server.public_order(server.read_order(1))))

    def test_ai_checkout_resume_and_dispatch_ignore_gift_pause(self):
        self.availability = PAUSED
        self.dispatch = {"code": 0, "data": {"id": 234}}
        order = self.create(ai=True)
        self.assertEqual(self.post("/api/payment-info", order)[0], 200)
        result = self.post("/api/check-ai-recharge", order)[1]["data"]
        self.assertTrue(result["paid"] and result["need_token"])
        self.assertNotIn("gift_notice", result)
        self.assertNotIn(AVAILABILITY, self.calls)
        self.assertEqual(self.calls.count("/orders/ai-membership"), 1)

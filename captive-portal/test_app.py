"""Run:  python -m unittest -v test_app   (no real M-Pesa calls are made)"""
import base64
import itertools
import os
import tempfile
import time
import unittest
from unittest import mock

_tmp = tempfile.mkdtemp()
os.environ.update(
    MPESA_ENV="sandbox", MPESA_CONSUMER_KEY="key", MPESA_CONSUMER_SECRET="secret", MPESA_PASSKEY="passkey",
    MPESA_SHORTCODE="174379", MPESA_PARTY_B="555555", MPESA_TRANSACTION_TYPE="CustomerBuyGoodsOnline",
    PUBLIC_BASE_URL="https://portal.example.com", MPESA_CALLBACK_SECRET="topsecret",
    DB_PATH=os.path.join(_tmp, "test.db"), MOCK_AUTO="0")
import app as portal  # noqa: E402

_phones = itertools.count(700000000)
_ids = itertools.count(1)


def new_phone():
    return "0" + str(next(_phones))


def cb_payload(checkout_id, code=0, amount=10, receipt="QWE123"):
    cb = {"MerchantRequestID": "m-1", "CheckoutRequestID": checkout_id, "ResultCode": code,
          "ResultDesc": "ok" if code == 0 else "failed"}
    if code == 0:
        cb["CallbackMetadata"] = {"Item": [{"Name": "Amount", "Value": float(amount)},
                                           {"Name": "MpesaReceiptNumber", "Value": receipt},
                                           {"Name": "PhoneNumber", "Value": 254712345678}]}
    return {"Body": {"stkCallback": cb}}


class Base(unittest.TestCase):
    def setUp(self):
        portal._hits.clear()
        portal._tok.update(v=None, exp=0.0)
        self.c = portal.app.test_client()
        self.posts = []

        def fake_post(url, json=None, headers=None, timeout=None):
            self.posts.append((url, json))
            if url.endswith("/processrequest"):
                return mock.Mock(json=lambda: {"ResponseCode": "0", "MerchantRequestID": "m-1",
                                               "CheckoutRequestID": f"ws_CO_{next(_ids)}"})
            return mock.Mock(json=lambda: {"errorCode": "500.001.1001"})

        tok = mock.Mock(json=lambda: {"access_token": "tok", "expires_in": "3599"}, raise_for_status=lambda: None)
        self.patches = [mock.patch.object(portal.requests, "post", fake_post),
                        mock.patch.object(portal.requests, "get", lambda *a, **k: tok)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def pay(self, phone=None, plan="10", **extra):
        phone = phone or new_phone()
        r = self.c.post("/api/pay", json={"phone": phone, "plan": plan, **extra})
        return phone, r

    def checkout_for(self, ref):
        return portal.one("SELECT checkout_id FROM payments WHERE ref=?", (ref,))["checkout_id"]


class PhoneTests(unittest.TestCase):
    def test_formats(self):
        for raw in ("0712345678", "0712 345 678", "+254712345678", "254712345678", "0712-345-678", "0112345678"):
            self.assertIn(portal.normalise_phone(raw), ("254712345678", "254112345678"), raw)
        for raw in ("", None, "12345", "0812345678", "07123456789", "abcdefghij"):
            self.assertIsNone(portal.normalise_phone(raw), raw)


class PayTests(Base):
    def test_validation(self):
        self.assertEqual(self.pay("123")[1].status_code, 400)
        self.assertEqual(self.pay(plan="1")[1].status_code, 400)

    def test_push_body_uses_server_price_and_till_settings(self):
        phone, r = self.pay(plan="25", amount=1)          # client tries to sneak in amount=1
        self.assertEqual(r.status_code, 200)
        url, body = [p for p in self.posts if p[0].endswith("/processrequest")][0]
        self.assertEqual(body["Amount"], 25)
        self.assertEqual(body["TransactionType"], "CustomerBuyGoodsOnline")
        self.assertEqual(body["BusinessShortCode"], "174379")
        self.assertEqual(body["PartyB"], "555555")
        self.assertEqual(body["PartyA"], "254" + phone[1:])
        self.assertEqual(body["CallBackURL"], "https://portal.example.com/api/mpesa/callback/topsecret")
        self.assertEqual(base64.b64decode(body["Password"]).decode(), "174379passkey" + body["Timestamp"])
        self.assertLessEqual(len(body["AccountReference"]), 12)
        self.assertLessEqual(len(body["TransactionDesc"]), 13)

    def test_double_tap_resumes_same_payment(self):
        phone, r1 = self.pay()
        _, r2 = self.pay(phone)
        self.assertEqual(r1.get_json()["ref"], r2.get_json()["ref"])
        self.assertEqual(len([p for p in self.posts if p[0].endswith("/processrequest")]), 1)

    def test_other_plan_while_pending_is_refused(self):
        phone, _ = self.pay(plan="10")
        self.assertEqual(self.pay(phone, plan="25")[1].status_code, 409)

    def test_too_many_attempts_for_one_number(self):
        phone = new_phone()
        p = portal.normalise_phone(phone)
        for _ in range(3):
            portal.run("INSERT INTO payments(ref,phone,plan,amount,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                       (os.urandom(6).hex(), p, "10", 10, "failed", time.time(), time.time()))
        self.assertEqual(self.pay(phone)[1].status_code, 429)


class ResultTests(Base):
    def start(self, plan="10"):
        phone, r = self.pay(plan=plan)
        ref = r.get_json()["ref"]
        return ref, self.checkout_for(ref)

    def status(self, ref):
        return self.c.get(f"/api/status/{ref}").get_json()

    def test_success_callback_gives_voucher_once(self):
        ref, cid = self.start()
        self.assertEqual(self.status(ref)["status"], "pending")
        r = self.c.post("/api/mpesa/callback/topsecret", json=cb_payload(cid, 0, 10, "ABC999"))
        self.assertEqual(r.get_json()["ResultCode"], 0)
        s = self.status(ref)
        self.assertEqual((s["status"], s["receipt"], s["provisioned"], s["plan"]), ("paid", "ABC999", True, "1 hour"))
        self.assertTrue(s["username"].startswith("WF"))
        self.c.post("/api/mpesa/callback/topsecret", json=cb_payload(cid, 0, 10, "OTHER1"))   # duplicate
        self.assertEqual(self.status(ref)["receipt"], "ABC999")

    def test_wrong_secret_is_404(self):
        _, cid = self.start()
        self.assertEqual(self.c.post("/api/mpesa/callback/nope", json=cb_payload(cid)).status_code, 404)

    def test_cancelled_by_user(self):
        ref, cid = self.start()
        self.c.post("/api/mpesa/callback/topsecret", json=cb_payload(cid, 1032))
        s = self.status(ref)
        self.assertEqual(s["status"], "failed")
        self.assertIn("cancelled", s["message"])

    def test_amount_mismatch_is_rejected(self):
        ref, cid = self.start(plan="50")
        self.c.post("/api/mpesa/callback/topsecret", json=cb_payload(cid, 0, amount=1))
        self.assertEqual(self.status(ref)["status"], "failed")

    def test_gateway_failure_after_payment_is_flagged_not_lost(self):
        ref, cid = self.start()
        with mock.patch.object(portal, "gateway_create_user", side_effect=RuntimeError("router down")):
            self.c.post("/api/mpesa/callback/topsecret", json=cb_payload(cid, 0, 10, "RCPT42"))
        s = self.status(ref)
        self.assertEqual((s["status"], s["provisioned"], s["receipt"]), ("paid", False, "RCPT42"))
        self.assertNotIn("username", s)

    def test_lost_callback_is_recovered_by_query(self):
        ref, cid = self.start()
        portal.run("UPDATE payments SET created_at=created_at-30 WHERE ref=?", (ref,))
        with mock.patch.object(portal, "stk_query", return_value=(0, "ok")):
            self.assertEqual(self.status(ref)["status"], "paid")

    def test_query_still_processing_stays_pending_then_times_out(self):
        ref, cid = self.start()
        portal.run("UPDATE payments SET created_at=created_at-30 WHERE ref=?", (ref,))
        with mock.patch.object(portal, "stk_query", return_value=None):
            self.assertEqual(self.status(ref)["status"], "pending")
        portal.run("UPDATE payments SET created_at=created_at-300, last_query_at=0 WHERE ref=?", (ref,))
        with mock.patch.object(portal, "stk_query", return_value=None):
            self.assertEqual(self.status(ref)["status"], "failed")

    def test_unknown_ref(self):
        self.assertEqual(self.c.get("/api/status/doesnotexist").status_code, 404)


if __name__ == "__main__":
    unittest.main()

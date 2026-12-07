"""
Guest WiFi captive portal backend: M-Pesa STK Push (Safaricom Daraja) + access grant.

Flow
  1. Guest picks a plan and enters their phone on the portal page.
  2. POST /api/pay      -> we look up the price ON THE SERVER, send the STK Push, return an opaque `ref`.
  3. The guest's phone shows the M-Pesa PIN prompt.
  4. Safaricom POSTs the result to /api/mpesa/callback/<secret>  (needs a public HTTPS URL).
  5. The portal polls GET /api/status/<ref>; when paid it receives a voucher (username/password).
  6. grant_access() creates that user on your gateway (MikroTik etc.) and the portal logs the guest in.

Run (dev):   python app.py
Run (prod):  gunicorn -w 2 -b 0.0.0.0:8000 app:app
"""
import base64
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv
from flask import Flask, abort, jsonify, request, send_from_directory

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("portal")

# ----------------------------------------------------------------------------- config
ENV = os.getenv("MPESA_ENV", "mock").lower()                      # mock | sandbox | production
BASE = {"sandbox": "https://sandbox.safaricom.co.ke", "production": "https://api.safaricom.co.ke"}.get(ENV)
CONSUMER_KEY = os.getenv("MPESA_CONSUMER_KEY", "")
CONSUMER_SECRET = os.getenv("MPESA_CONSUMER_SECRET", "")
PASSKEY = os.getenv("MPESA_PASSKEY", "")
SHORTCODE = os.getenv("MPESA_SHORTCODE", "")                      # BusinessShortCode: paybill, or STORE number for a till
PARTY_B = os.getenv("MPESA_PARTY_B", SHORTCODE)                   # paybill number, or your TILL number
TRANSACTION_TYPE = os.getenv("MPESA_TRANSACTION_TYPE", "CustomerBuyGoodsOnline")  # CustomerPayBillOnline for a paybill
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")    # e.g. https://portal.example.com
CALLBACK_SECRET = os.getenv("MPESA_CALLBACK_SECRET", "")
ACCOUNT_REF = os.getenv("MPESA_ACCOUNT_REF", "GuestWiFi")[:12]    # Daraja limit: 12 characters
DB_PATH = os.getenv("DB_PATH", "payments.db")
MOCK_AUTO = os.getenv("MOCK_AUTO", "1") == "1"

# Prices live ONLY here. The browser sends a plan key, never an amount.
PLANS = {
    "10":  {"label": "1 hour",  "seconds": 3600},
    "25":  {"label": "3 hours", "seconds": 3 * 3600},
    "50":  {"label": "24 hours", "seconds": 24 * 3600},
    "200": {"label": "7 days",  "seconds": 7 * 24 * 3600},
    "549": {"label": "30 days", "seconds": 30 * 24 * 3600},
}

if ENV not in ("mock", "sandbox", "production"):
    raise RuntimeError("MPESA_ENV must be mock, sandbox or production")
if ENV != "mock":
    missing = [n for n, v in {
        "MPESA_CONSUMER_KEY": CONSUMER_KEY, "MPESA_CONSUMER_SECRET": CONSUMER_SECRET,
        "MPESA_PASSKEY": PASSKEY, "MPESA_SHORTCODE": SHORTCODE,
        "PUBLIC_BASE_URL": PUBLIC_BASE_URL, "MPESA_CALLBACK_SECRET": CALLBACK_SECRET}.items() if not v]
    if missing:
        raise RuntimeError("Missing settings in .env: " + ", ".join(missing))
    if not PUBLIC_BASE_URL.startswith("https://"):
        raise RuntimeError("PUBLIC_BASE_URL must be a public https:// address so Safaricom can reach the callback")
else:
    CALLBACK_SECRET = CALLBACK_SECRET or "mock-secret"
    log.warning("MOCK mode: no real M-Pesa requests are made. Numbers ending 0000/1111/2222/3333 simulate failures.")

app = Flask(__name__, static_folder="static", static_url_path="/static")

# ----------------------------------------------------------------------------- database
_lock = threading.Lock()


def _con():
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    return con


def one(sql, args=()):
    with closing(_con()) as con:
        return con.execute(sql, args).fetchone()


def run(sql, args=()):
    with closing(_con()) as con:
        con.execute(sql, args)
        con.commit()


def init_db():
    run("""CREATE TABLE IF NOT EXISTS payments(
        ref TEXT PRIMARY KEY, checkout_id TEXT UNIQUE, merchant_id TEXT,
        phone TEXT NOT NULL, plan TEXT NOT NULL, amount INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        result_code INTEGER, user_msg TEXT, raw_desc TEXT, receipt TEXT,
        username TEXT, password TEXT, provisioned INTEGER NOT NULL DEFAULT 0,
        mac TEXT, ip TEXT,
        created_at REAL NOT NULL, updated_at REAL NOT NULL, last_query_at REAL NOT NULL DEFAULT 0)""")
    run("CREATE INDEX IF NOT EXISTS ix_pay_phone ON payments(phone, created_at)")


init_db()

# ----------------------------------------------------------------------------- helpers
def normalise_phone(raw):
    """Return 2547XXXXXXXX / 2541XXXXXXXX or None. (Only Safaricom numbers can receive M-Pesa prompts.)"""
    p = re.sub(r"[\s\-()]", "", str(raw or ""))
    p = p[1:] if p.startswith("+") else p
    if re.fullmatch(r"0[17]\d{8}", p):
        p = "254" + p[1:]
    return p if re.fullmatch(r"254[17]\d{8}", p) else None


_hits = {}


def rate_ok(key, limit, window):
    now = time.time()
    recent = [t for t in _hits.get(key, []) if now - t < window]
    ok = len(recent) < limit
    if ok:
        recent.append(now)
    _hits[key] = recent
    return ok


FRIENDLY = {
    1032: "You cancelled the M-Pesa prompt.",
    1037: "The M-Pesa prompt timed out. Please try again.",
    2001: "The M-Pesa PIN was wrong. Please try again.",
    1: "Your M-Pesa balance is too low for this plan.",
}


def friendly(code, desc):
    return FRIENDLY.get(code, "The payment was not completed. Please try again.")


def new_voucher():
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    user = "WF" + "".join(secrets.choice(alphabet) for _ in range(6))
    pwd = "".join(secrets.choice("0123456789") for _ in range(6))
    return user, pwd


# ----------------------------------------------------------------------------- gateway
def gateway_create_user(username, password, seconds, mac=None):
    """Create the paid guest on your WiFi gateway. THIS is the part that depends on your hardware."""
    mode = os.getenv("GATEWAY", "none").lower()
    if mode == "none":
        log.info("[gateway=none] would create user %s for %ss (mac=%s)", username, seconds, mac)
        return
    if mode == "mikrotik":
        # UNTESTED sample. pip install RouterOS-api. Keep the router API (port 8728) OFF the public internet:
        # run this backend on your LAN or reach the router over a VPN.
        import routeros_api
        pool = routeros_api.RouterOsApiPool(
            os.environ["MIKROTIK_HOST"], username=os.environ["MIKROTIK_USER"],
            password=os.environ["MIKROTIK_PASS"], plaintext_login=True)
        try:
            pool.get_api().get_resource("/ip/hotspot/user").add(
                name=username, password=password, **{"limit-uptime": f"{seconds}s"})
        finally:
            pool.disconnect()
        return
    raise RuntimeError(f"Unknown GATEWAY '{mode}'")


# ----------------------------------------------------------------------------- Daraja
class MpesaError(Exception):
    pass


_tok = {"v": None, "exp": 0.0}


def _stamp():
    return datetime.now(ZoneInfo("Africa/Nairobi")).strftime("%Y%m%d%H%M%S")


def _password(ts):
    return base64.b64encode(f"{SHORTCODE}{PASSKEY}{ts}".encode()).decode()


def access_token():
    if _tok["v"] and time.time() < _tok["exp"] - 30:
        return _tok["v"]
    r = requests.get(BASE + "/oauth/v1/generate", params={"grant_type": "client_credentials"},
                     auth=(CONSUMER_KEY, CONSUMER_SECRET), timeout=20)
    r.raise_for_status()
    d = r.json()
    _tok.update(v=d["access_token"], exp=time.time() + int(d.get("expires_in", 3599)))
    return _tok["v"]


def stk_push(phone, amount):
    """Ask Safaricom to show the PIN prompt. Returns (checkout_request_id, merchant_request_id)."""
    if ENV == "mock":
        return mock_push(phone, amount)
    ts = _stamp()
    body = {
        "BusinessShortCode": SHORTCODE, "Password": _password(ts), "Timestamp": ts,
        "TransactionType": TRANSACTION_TYPE, "Amount": int(amount),
        "PartyA": phone, "PartyB": PARTY_B, "PhoneNumber": phone,
        "CallBackURL": f"{PUBLIC_BASE_URL}/api/mpesa/callback/{CALLBACK_SECRET}",
        "AccountReference": ACCOUNT_REF, "TransactionDesc": "WiFi access",
    }
    try:
        r = requests.post(BASE + "/mpesa/stkpush/v1/processrequest", json=body,
                          headers={"Authorization": f"Bearer {access_token()}"}, timeout=25)
        data = r.json()
    except (requests.RequestException, ValueError, KeyError):
        log.exception("STK push request failed")
        raise MpesaError("Could not reach M-Pesa. Please try again in a moment.")
    if str(data.get("ResponseCode")) != "0":
        log.warning("STK push rejected: %s", data)
        if data.get("errorCode") == "500.001.1001":
            raise MpesaError("Another M-Pesa prompt is still open on that phone. Wait 30 seconds and try again.")
        raise MpesaError("M-Pesa did not accept the request. Check the number and try again.")
    return data["CheckoutRequestID"], data.get("MerchantRequestID")


def stk_query(checkout_id):
    """Ask Safaricom what happened. Returns (result_code, desc) once final, else None (still processing/unknown)."""
    if ENV == "mock":
        return None
    ts = _stamp()
    body = {"BusinessShortCode": SHORTCODE, "Password": _password(ts), "Timestamp": ts,
            "CheckoutRequestID": checkout_id}
    try:
        r = requests.post(BASE + "/mpesa/stkpushquery/v1/query", json=body,
                          headers={"Authorization": f"Bearer {access_token()}"}, timeout=20)
        d = r.json()
    except (requests.RequestException, ValueError, KeyError):
        log.exception("STK query failed")
        return None
    if "ResultCode" not in d:      # e.g. errorCode 500.001.1001 while the request is still being processed
        return None
    return int(d["ResultCode"]), d.get("ResultDesc", "")


def mock_push(phone, amount):
    cid = "ws_CO_MOCK_" + secrets.token_hex(6)
    outcomes = {"0000": (1032, "Request cancelled by user", 5), "1111": (2001, "Wrong PIN", 5),
                "2222": (1, "Insufficient balance", 5), "3333": (1037, "DS timeout", 12)}
    code, desc, delay = outcomes.get(phone[-4:], (0, "The service request is processed successfully.", 6))
    items = []
    if code == 0:
        items = [{"Name": "Amount", "Value": float(amount)},
                 {"Name": "MpesaReceiptNumber", "Value": "MOCK" + secrets.token_hex(4).upper()},
                 {"Name": "PhoneNumber", "Value": int(phone)}]
    if MOCK_AUTO:
        t = threading.Timer(delay, process_result, args=(cid, code, desc, items))
        t.daemon = True
        t.start()
    return cid, "mock-" + secrets.token_hex(4)


# ----------------------------------------------------------------------------- payment state machine
def process_result(checkout_id, code, desc, items):
    """Apply a final result from the callback OR from a status query. Safe to call twice."""
    meta = {i.get("Name"): i.get("Value") for i in (items or [])}
    with _lock:
        row = one("SELECT * FROM payments WHERE checkout_id=?", (checkout_id,))
        if not row:
            log.warning("Result for unknown checkout_id %s", checkout_id)
            return
        if row["status"] != "pending":
            return                                           # duplicate callback / already settled
        now = time.time()
        if code != 0:
            run("UPDATE payments SET status='failed', result_code=?, user_msg=?, raw_desc=?, updated_at=? WHERE ref=?",
                (code, friendly(code, desc), desc, now, row["ref"]))
            return
        paid_amount = meta.get("Amount")
        if paid_amount is not None and float(paid_amount) != float(row["amount"]):
            log.error("AMOUNT MISMATCH ref=%s expected=%s got=%s", row["ref"], row["amount"], paid_amount)
            run("UPDATE payments SET status='failed', result_code=?, user_msg=?, raw_desc=?, updated_at=? WHERE ref=?",
                (code, "The amount paid did not match the plan. Please contact the front desk.", "amount mismatch", now, row["ref"]))
            return
        username, password = new_voucher()
        provisioned = 1
        try:
            gateway_create_user(username, password, PLANS[row["plan"]]["seconds"], row["mac"])
        except Exception:
            provisioned = 0
            log.exception("PAID BUT NOT PROVISIONED: ref=%s receipt=%s phone=%s", row["ref"], meta.get("MpesaReceiptNumber"), row["phone"])
        run("""UPDATE payments SET status='paid', result_code=0, raw_desc=?, receipt=?, username=?, password=?,
               provisioned=?, updated_at=? WHERE ref=?""",
            (desc, meta.get("MpesaReceiptNumber"), username, password, provisioned, now, row["ref"]))


def reconcile(row):
    """Callbacks are not retried by Safaricom, so ask them if we have waited a while."""
    now = time.time()
    age = now - row["created_at"]
    if row["checkout_id"] and age > 20 and now - row["last_query_at"] > 5:
        run("UPDATE payments SET last_query_at=? WHERE ref=?", (now, row["ref"]))
        result = stk_query(row["checkout_id"])
        if result:
            process_result(row["checkout_id"], result[0], result[1], [])
    if age > 180:
        with _lock:
            cur = one("SELECT status FROM payments WHERE ref=?", (row["ref"],))
            if cur and cur["status"] == "pending":
                run("UPDATE payments SET status='failed', user_msg=?, raw_desc='timed out', updated_at=? WHERE ref=?",
                    ("We did not get a confirmation from M-Pesa. Please try again.", now, row["ref"]))


def public_view(row):
    out = {"status": row["status"], "message": row["user_msg"] if row["status"] == "failed" else ""}
    if row["status"] == "paid":
        out.update(plan=PLANS[row["plan"]]["label"], receipt=row["receipt"], provisioned=bool(row["provisioned"]))
        if row["provisioned"] and time.time() - row["created_at"] < 3600:
            out.update(username=row["username"], password=row["password"])
    return out


# ----------------------------------------------------------------------------- routes
@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/healthz")
def healthz():
    return jsonify(ok=True, mode=ENV)


@app.post("/api/pay")
def pay():
    data = request.get_json(silent=True) or {}
    phone = normalise_phone(data.get("phone"))
    plan = str(data.get("plan", ""))
    if not phone:
        return jsonify(error="Enter a valid Safaricom number, like 0712 345 678."), 400
    if plan not in PLANS:
        return jsonify(error="Please choose a plan."), 400
    if not rate_ok("ip:" + (request.remote_addr or "?"), 6, 60):
        return jsonify(error="Too many requests. Please wait a minute."), 429

    now = time.time()
    recent = one("SELECT COUNT(*) AS n FROM payments WHERE phone=? AND created_at>?", (phone, now - 600))["n"]
    if recent >= 3:
        return jsonify(error="Too many attempts for this number. Try again in a few minutes."), 429
    pending = one("SELECT ref, plan FROM payments WHERE phone=? AND status='pending' AND created_at>? ORDER BY created_at DESC",
                  (phone, now - 90))
    if pending:
        if pending["plan"] == plan:
            return jsonify(ref=pending["ref"], resumed=True)
        return jsonify(error="A prompt was already sent to this phone. Answer it or wait a minute."), 409

    mac = str(data.get("mac", ""))
    mac = mac if re.fullmatch(r"[0-9A-Fa-f:\-]{11,17}", mac) else ""
    ip = str(data.get("ip", ""))
    ip = ip if re.fullmatch(r"[0-9a-fA-F:.]{3,45}", ip) else ""

    ref = secrets.token_urlsafe(18)
    amount = int(plan)
    run("INSERT INTO payments(ref, phone, plan, amount, mac, ip, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
        (ref, phone, plan, amount, mac, ip, now, now))
    try:
        checkout_id, merchant_id = stk_push(phone, amount)
    except MpesaError as e:
        run("UPDATE payments SET status='failed', user_msg=?, raw_desc='push failed', updated_at=? WHERE ref=?",
            (str(e), time.time(), ref))
        return jsonify(error=str(e)), 502
    run("UPDATE payments SET checkout_id=?, merchant_id=?, updated_at=? WHERE ref=?",
        (checkout_id, merchant_id, time.time(), ref))
    return jsonify(ref=ref)


@app.post("/api/mpesa/callback/<token>")
def mpesa_callback(token):
    if not secrets.compare_digest(token, CALLBACK_SECRET):
        abort(404)
    payload = request.get_json(silent=True) or {}
    cb = (payload.get("Body") or {}).get("stkCallback")
    if cb and "CheckoutRequestID" in cb:
        items = ((cb.get("CallbackMetadata") or {}).get("Item")) or []
        process_result(cb["CheckoutRequestID"], int(cb.get("ResultCode", -1)), cb.get("ResultDesc", ""), items)
    return jsonify(ResultCode=0, ResultDesc="Accepted")      # always acknowledge


@app.get("/api/status/<ref>")
def status(ref):
    row = one("SELECT * FROM payments WHERE ref=?", (ref,))
    if not row:
        abort(404)
    if row["status"] == "pending":
        reconcile(row)
        row = one("SELECT * FROM payments WHERE ref=?", (ref,))
    return jsonify(public_view(row))


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 8000)))

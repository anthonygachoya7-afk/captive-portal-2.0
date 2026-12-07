# Guest WiFi portal with a real M-Pesa PIN prompt

```
Guest phone  ->  portal page (static/index.html)  ->  POST /api/pay  ->  Daraja STK Push  ->  PIN prompt on the phone
                                                                                   |
Gateway user created  <-  /api/mpesa/callback/<secret>  <-  Safaricom posts the result
Portal polls GET /api/status/<ref> and logs the guest in when it says "paid".
```

## 1. Try it in 2 minutes (no Safaricom account needed)
```
python -m venv venv && venv\Scripts\activate        # Windows  (Linux/Mac: source venv/bin/activate)
pip install -r requirements.txt
copy .env.example .env                              # keep MPESA_ENV=mock
python app.py                                       # open http://localhost:8000
```
In mock mode the "prompt" is simulated and approves after ~6 seconds. Phone numbers ending
`0000` = cancelled, `1111` = wrong PIN, `2222` = low balance, `3333` = timeout, so you can see every screen.

Run the tests: `python -m unittest -v test_app`

## 2. Real prompts with Daraja
1. Create an account at developer.safaricom.co.ke and add an app with **Lipa Na M-Pesa Online (STK Push)**.
2. Copy the consumer key, consumer secret and passkey into `.env`.
3. Set the shortcode fields:
   - **Till (Buy Goods):** `MPESA_SHORTCODE` = your store number, `MPESA_PARTY_B` = your till number, `MPESA_TRANSACTION_TYPE=CustomerBuyGoodsOnline`.
   - **Paybill:** put the paybill in both fields and use `CustomerPayBillOnline`.
4. Safaricom must reach your callback, so the server needs a public **https** address. Put it in `PUBLIC_BASE_URL`
   and set `MPESA_CALLBACK_SECRET` to a long random string. While developing, a tunnel such as ngrok gives you one.
5. Start with `MPESA_ENV=sandbox` (test credentials from the Daraja portal), then complete Daraja's **Go Live**
   steps for your till/paybill and switch to `production`. Requirements change, so follow the portal's current instructions.

## 3. Connect it to your WiFi gateway
`gateway_create_user()` in `app.py` is the only hardware-specific part. It runs once per confirmed payment.
- `GATEWAY=none`: only logs (good for testing).
- `GATEWAY=mikrotik`: creates a hotspot user with a time limit (untested sample, check it against your RouterOS version).
  Keep the router's API port off the public internet: run this server on your LAN or reach the router through a VPN.
- Other gateways (pfSense, UniFi, CoovaChilli): replace the function body with their voucher or user API.

The router should send guests to this server with `?mac=..&ip=..&login=<gateway login url>&dst=<original url>`.
The portal then posts the voucher to `login` so the guest is logged in. Add this server to the gateway's **walled garden**
so guests can reach it before they are online.

## 4. Before going live
- Run behind HTTPS (nginx or Caddy) with `gunicorn -w 2 -b 127.0.0.1:8000 app:app`.
- Behind a proxy, pass the real client IP (`werkzeug.middleware.proxy_fix.ProxyFix`) or the per-IP rate limit sees only the proxy.
- STK prompts can be abused to spam strangers' phones, so keep the rate limits and consider a captcha.
- Safaricom does not retry a lost callback. The server asks Safaricom for the result (STK Query) after 20 seconds.
- A payment that arrives but cannot create the gateway user is logged as `PAID BUT NOT PROVISIONED`
  and the guest sees the receipt number. Check the logs and fix those by hand.
- Look at payments any time: `sqlite3 payments.db "select phone,plan,amount,status,receipt,created_at from payments order by created_at desc limit 20"`
- The access-code tab is still simulated. Add an `/api/redeem` endpoint when you want real vouchers.

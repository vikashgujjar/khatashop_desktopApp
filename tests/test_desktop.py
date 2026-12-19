"""End-to-end test of the desktop app against a KhataShop database (local copy).

Runs the sync service and the desktop engine (local pages, SQLite, sync worker) in one process:
sign-in online and offline -> offline billing on the web app's Generate Bill page -> sync -> real
bill numbers and cashiers -> reports -> deletions on the server.
Everything it creates in the database (temporary staff logins, bills, devices) is removed at the end.

    python tests/test_desktop.py [--webapp ../khatashop_python] [--company 8]
"""
from __future__ import annotations

import argparse
import http.cookiejar
import importlib.util
import json
import os
import random
import re
import shutil
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid as uuidlib
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

FAILS = []


def check(cond, label):
    print(("  ok    " if cond else "  FAIL  ") + label)
    if not cond:
        FAILS.append(label)


def load_sync_module():
    spec = importlib.util.spec_from_file_location("ks_desktop_sync", ROOT / "sync_server" / "ks_desktop_sync.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class SyncServer:
    def __init__(self, svc, port):
        self.svc, self.port, self.httpd = svc, port, None

    def start(self):
        from app.core.server import make_server
        self.httpd = make_server(self.svc, "127.0.0.1", self.port, threads=4)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Browser:
    """Talks to the desktop's local pages like the app window does (cookies, no auto-redirect)."""

    def __init__(self, base, key):
        self.base, self.key = base, key
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar), NoRedirect)

    def go(self, path, data=None, form=None, headers=None):
        hdrs = dict(headers or {})
        body = None
        if form is not None:
            body = urllib.parse.urlencode(form).encode()
            hdrs["Content-Type"] = "application/x-www-form-urlencoded"
        elif data is not None:
            body = json.dumps(data).encode()
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path.lstrip("/"), data=body, headers=hdrs,
                                     method="POST" if body is not None else "GET")
        try:
            with self.opener.open(req, timeout=60) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def api(self, path, data=None):
        status, _h, body = self.go("api/" + path, data=data, headers={"X-KS-Key": self.key})
        try:
            return status, json.loads(body)
        except ValueError:
            return status, {}

    def login(self, email, password, **extra):
        return self.go("login", form={"_csrf": self.key, "email": email, "password": password, **extra})

    def logout(self):
        return self.go("logout", form={"_csrf": self.key})

    def save(self, payload):
        status, _h, body = self.go("pos/save", data=payload, headers={"X-CSRF-Token": self.key})
        return status, json.loads(body or b"{}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--webapp", default=str(ROOT.parent / "khatashop_python"))
    ap.add_argument("--company", type=int, default=8)
    ap.add_argument("--port", type=int, default=5098)
    args = ap.parse_args()

    home = Path(tempfile.mkdtemp(prefix="ks_desktop_test_"))
    os.environ["KHATASHOP_DESKTOP_HOME"] = str(home)

    sync_mod = load_sync_module()
    settings = sync_mod.load_settings(Path("nonexistent.json"))
    settings["webapp_dir"] = str(Path(args.webapp).resolve())
    settings["log_file"] = str(home / "sync.log")
    svc = sync_mod.create_service(settings)

    from app import db
    from app.core import passwords
    from app.services import billing as web_billing

    company = args.company
    tag = random.randint(100000, 999999)
    accounts = {  # role: (email, password, user_type)
        "admin": (f"desktop.e2e.admin.{tag}@example.com", "E2e-admin-pass-1", 1),
        "cashier": (f"desktop.e2e.cashier.{tag}@example.com", "E2e-cash-pass-1", 2),
        "store": (f"desktop.e2e.store.{tag}@example.com", "E2e-store-pass-1", 3),
    }
    ids = {}
    with svc.app_context():
        for role, (email, pw, ut) in accounts.items():
            _, ids[role] = db.execute(
                "INSERT INTO aspirant_registration (company_detail_id, employee_id, password, name, email, user_type, active) "
                "VALUES (%s, 0, %s, %s, %s, %s, 1)", (company, passwords.hash_password(pw, rounds=4), f"E2E {role}", email, ut))
        items = db.fetch_all(
            "SELECT M.item_id AS id, M.rate, M.item_gst AS gst FROM menu M JOIN menu_category MC ON "
            "MC.menu_category_id = M.menu_category_id WHERE MC.company_detail_id = %s AND M.active = 1 AND MC.active = 1 "
            "ORDER BY M.item_id LIMIT 6", (company,))
        modes = db.fetch_all("SELECT payment_mode_id AS id FROM bill_payment_mode WHERE company_detail_id = %s "
                             "ORDER BY `order`, payment_mode_id", (company,))

    server = SyncServer(svc, args.port)
    from desktop import calc
    from desktop.localweb import LocalApp
    from desktop.settings import Settings
    from desktop.store import Store
    from desktop.syncer import SyncClient, SyncWorker

    st = Settings()
    store = Store(home / "khatashop.db")
    client = SyncClient(st, store)
    worker = SyncWorker(client)
    local = LocalApp(store, client, worker)
    base = local.start()
    br = Browser(base, local.key)
    sync_url = f"http://127.0.0.1:{args.port}/desktop/v1"
    admin_email, admin_pw, _ = accounts["admin"]
    cash_email, cash_pw, _ = accounts["cashier"]

    try:
        print("1. Calculation matches the web app")
        rnd = random.Random(7)
        same = True
        for _ in range(3000):
            rows = [(rnd.randint(1, 99), Decimal(rnd.randint(1, 99999)) / 100, rnd.randint(1, 30),
                     Decimal(rnd.choice(["0", "5", "12", "18", "2.5", "28"]))) for _ in range(rnd.randint(1, 6))]
            svc_pct = Decimal(rnd.choice(["0", "5", "7.5", "10"]))
            cmode = rnd.choice([None, "percent", "amount"])
            cval = Decimal(rnd.randint(0, 5000)) / 100
            a = calc.calculate([calc.Line(i, "x", r, q, g) for i, r, q, g in rows], svc_pct, cmode, cval)
            b = web_billing.calculate([web_billing.BillLine(i, "x", r, q, g) for i, r, q, g in rows], svc_pct, cmode, cval)
            if (a.grand_total, a.cgst, a.sgst, a.service_cost, a.container_charges, a.round_off, a.subtotal) != \
                    (b.grand_total, b.cgst, b.sgst, b.service_cost, b.container_charges, b.round_off, b.subtotal):
                same = False
                break
        check(same, "3000 random bills give identical totals")

        print("2. Nothing opens without signing in")
        status, headers, _ = br.go("pos")
        check(status == 303 and headers["Location"] == "/login", "billing page sends you to sign-in")
        status, _ = br.api("state")
        check(status == 401, "API refuses calls without a sign-in")
        status, _h, page = br.go("login")
        check(status == 200 and b"server_url" in page and b"Welcome back" in page, "first start asks for the web address")
        status, _h, page = br.login(admin_email, admin_pw, server_url="http://127.0.0.1:5000", sync_url=sync_url)
        check(status == 503 or b"No connection" in page, "connecting without the server is refused")

        print("3. First sign-in connects the computer (online)")
        server.start()
        status, _h, page = br.login(admin_email, "wrong-password", server_url="http://127.0.0.1:5000", sync_url=sync_url)
        check(status == 401 and b"incorrect" in page, "wrong password refused")
        status, headers, _ = br.login(admin_email, admin_pw, server_url="http://127.0.0.1:5000", sync_url=sync_url,
                                      device_name="E2E PC")
        check(status == 303 and headers["Location"] == "/pos", f"admin signed in, goes to billing ({headers.get('Location')})")
        worker.sync_now(full=True)
        status, s = br.api("state")
        check(s.get("connected") and s["user"]["email"] == admin_email and "password" not in s["user"],
              "state shows the signed-in person (never the password)")
        check(store.local_user_count() == 1, "admin can now sign in offline")
        check(store.counts()["total"] > 0, f"bills copied for reports ({store.counts()['total']})")

        print("4. The billing page is the web app's Generate Bill page")
        status, _h, page = br.go("pos")
        html = page.decode("utf-8")
        check(status == 200 and 'id="item-grid"' in html and 'data-save-url="/pos/save"' in html, "page served")
        check('/static/js/billing.js' in html and '/static/css/app.css' in html, "uses the web app's billing.js and CSS")
        menu = json.loads(re.search(r'<script type="application/json" id="menu-data">(.*?)</script>', html, re.S).group(1))
        check(sum(len(c["items"]) for c in menu) > 0, f"menu data ({sum(len(c['items']) for c in menu)} items)")
        status, _h, js = br.go("static/js/billing.js")
        web_js = (Path(args.webapp) / "app" / "static" / "js" / "billing.js").read_bytes()
        check(status == 200 and js == web_js, "billing.js is identical to the web app's")
        cached = [i for c in menu for i in c["items"] if i.get("image")]
        if cached:
            status, _h, img = br.go(cached[0]["image"])
            check(status == 200 and len(img) > 100, f"menu photos available offline ({len(cached)} items)")
        else:
            print("  (no menu photos on this server)")
        check("E2E admin · Sign out" in html, "page shows who is signed in")

        print("5. Cashier signs in online once, then offline")
        br.logout()
        status, _ = br.api("state")
        check(status == 401, "signed out")
        status, headers, _ = br.login(cash_email, cash_pw)
        check(status == 303, "cashier signed in online (checked by the server)")
        br.logout()
        server.stop()
        worker.check_connection()
        check(worker.online is False, "server gone: offline")
        status, _h, page = br.go("login")
        check(b"No internet" in page, "sign-in page says it is offline")
        status, _h, page = br.login(cash_email, "wrong-password")
        check(status == 401 and b"incorrect" in page, "offline: wrong password refused")
        status, _h, page = br.login(accounts["store"][0], accounts["store"][1])
        check(status == 401 and b"has not been used on this computer" in page, "offline: unknown login refused")
        status, headers, _ = br.login(cash_email, cash_pw)
        check(status == 303 and headers["Location"] == "/pos", "offline: cashier signed in")

        print("6. Offline billing")
        lines = [{"item_id": items[0]["id"], "quantity": 2}, {"item_id": items[1]["id"], "quantity": 1}]
        status, r1 = br.save({"order_type": "dine_in", "items": lines, "payment_mode_id": modes[0]["id"],
                              "service_mode_id": None, "container": {"enabled": False, "mode": "percent", "value": 10},
                              "customer_name": "Offline Test", "customer_phone": "9876543210"})
        expect = calc.calculate([calc.Line(i["id"], "x", i["rate"], qty, i["gst"] or 0)
                                 for i, qty in ((items[0], 2), (items[1], 1))]).grand_total
        check(status == 200 and r1.get("bill_no", "").startswith("OFF-") and Decimal(str(r1["total"])) == expect,
              f"bill saved as {r1.get('bill_no')} (₹{r1.get('total')}), answer in the web app's format")
        total2 = calc.calculate([calc.Line(items[2]["id"], "x", items[2]["rate"], 3, items[2]["gst"] or 0)],
                                0, "percent", Decimal("10")).grand_total
        half = (total2 / 2).quantize(Decimal("0.01"))
        status, r2 = br.save({"order_type": "pickup", "items": [{"item_id": items[2]["id"], "quantity": 3}],
                              "payment_mode_id": None, "container": {"enabled": True, "mode": "percent", "value": 10},
                              "part": True, "payments": [{"payment_mode_id": modes[0]["id"], "amount": str(half)},
                                                         {"payment_mode_id": modes[-1]["id"], "amount": str(total2 - half)}]})
        check(status == 200 and r2.get("bill_no", "").startswith("OFF-"), f"part-paid pickup bill {r2.get('bill_no')}")
        status, bad = br.save({"order_type": "dine_in", "items": lines, "part": True,
                               "payments": [{"payment_mode_id": modes[0]["id"], "amount": "1.00"}]})
        check(status == 400 and "add up" in bad.get("error", ""), "part payments that do not add up are refused")
        status, _h, rec = br.go(f"pos/receipt/{r1['bill_id']}?embed=1")
        rec = rec.decode("utf-8")
        check(status == 200 and "TAX INVOICE" in rec and r1["bill_no"] in rec and "E2E cashier" in rec,
              "printed bill (web app's layout) shows the temporary number and the cashier")
        b1, b2 = store.get_bill(r1["bill_id"]), store.get_bill(r2["bill_id"])

        print("7. Store manager: reports only")
        br.logout()
        server.start()
        worker.check_connection()
        status, headers, _ = br.login(accounts["store"][0], accounts["store"][1])
        check(status == 303 and headers["Location"] == "/#reports", "store manager goes to reports")
        status, bad = br.save({"order_type": "dine_in", "items": lines, "payment_mode_id": modes[0]["id"]})
        check(status == 403, "store manager cannot make bills")
        br.logout()

        print("8. Back online: bills get real numbers and the right cashier")
        worker.sync_now()
        s1, s2 = store.get_bill(b1["local_id"]), store.get_bill(b2["local_id"])
        check(s1["status"] == "synced" and s1["bill_no"], f"{s1['offline_no']} -> {s1['bill_no']}")
        check(s2["status"] == "synced" and s2["bill_no"], f"{s2['offline_no']} -> {s2['bill_no']}")
        with svc.app_context():
            row = db.fetch_one("SELECT * FROM bill WHERE bill_id = %s", (s1["server_id"],))
            check(row and row["bill_no"] == s1["bill_no"] and Decimal(str(row["total"])) == Decimal(s1["total"]),
                  "server bill = printed bill")
            check(row["counter_no"] == ids["cashier"], "cashier on the server is the person who billed offline")
            check(row["created"].isoformat() == s1["created"], "original bill time kept")
            pays = db.fetch_all("SELECT amount FROM ks_bill_payment WHERE bill_id = %s", (s2["server_id"],))
            check(len(pays) == 2 and sum(Decimal(str(p["amount"])) for p in pays) == Decimal(s2["total"]),
                  "part payments on the server")
            row2 = db.fetch_one("SELECT order_placement_type, total FROM bill WHERE bill_id = %s", (s2["server_id"],))
            check(row2["order_placement_type"] == 2, "pickup with container charge")

        print("9. Same bill twice / wrong totals")
        payload = store.pending_payloads()  # none left
        check(payload == [], "nothing left to send")
        resend = {"uuid": s1["uuid"], "offline_no": s1["offline_no"], "created": s1["created"], "order_type": 1,
                  "payment_mode_id": modes[0]["id"], "grand_total": s1["total"],
                  "lines": [{"item_id": i["item_id"], "name": i["name"], "rate": i["rate"], "quantity": i["quantity"],
                             "gst": i["gst"]} for i in s1["items"]]}
        r = client.request("POST", "/bills", {"bills": [resend]})["results"][0]
        check(r["status"] == "synced" and r.get("already") and r["bill_id"] == s1["server_id"], "same bill id returned")
        r = client.request("POST", "/bills", {"bills": [dict(resend, uuid=str(uuidlib.uuid4()),
                                                             grand_total=str(Decimal(s1["total"]) - 50))]})["results"][0]
        check(r["status"] == "rejected" and "does not match" in r["error"], "a wrong total is refused")

        print("10. Password changed on the server")
        with svc.app_context():
            db.execute("UPDATE aspirant_registration SET password = %s WHERE aspirant_registration_id = %s",
                       (passwords.hash_password("New-pass-2", rounds=4), ids["cashier"]))
        status, _h, page = br.login(cash_email, cash_pw)
        check(status == 401, "old password refused online")
        server.stop()
        worker.check_connection()
        status, _h, page = br.login(cash_email, cash_pw)
        check(status == 401, "old password no longer works offline either")
        server.start()
        worker.check_connection()

        print("11. Reports, export, deletions, sign-out on the server")
        br.login(admin_email, admin_pw)
        today = s1["billing_date"]
        status, rep = br.api(f"report?from={today}&to={today}")
        check(status == 200 and rep["summary"]["bills"] >= 2, f"today's report: {rep['summary']['bills']} bills")
        status, _h, csv_body = br.go(f"api/export.csv?from={today}&to={today}&key={local.key}")
        check(s1["bill_no"] in csv_body.decode("utf-8-sig"), "CSV export")
        with svc.app_context():
            with db.transaction() as cur:
                cur.execute("DELETE FROM bill_detail WHERE bill_id = %s", (s1["server_id"],))
                cur.execute("DELETE FROM bill WHERE bill_id = %s", (s1["server_id"],))
        check(client.reconcile() >= 1 and store.get_bill(s1["local_id"]) is None, "bill deleted on the server is removed here")
        with svc.app_context():
            db.execute("UPDATE ks_desktop_device SET active = 0 WHERE company_detail_id = %s", (company,))
        worker.sync_now(full=True)
        check(store.get("signed_out") is True, "computer signed out on the server is noticed")
    finally:
        print("Cleaning up")
        try:
            server.stop()
        except Exception:  # noqa: BLE001
            pass
        local.stop()
        store.close()
        with svc.app_context():
            user_ids = list(ids.values())
            marks = ",".join(["%s"] * len(user_ids))
            devices = [r["id"] for r in db.fetch_all(f"SELECT id FROM ks_desktop_device WHERE user_id IN ({marks})", user_ids)]
            bill_ids = []
            if devices:
                dm = ",".join(["%s"] * len(devices))
                bill_ids = [r["bill_id"] for r in db.fetch_all(f"SELECT bill_id FROM ks_desktop_bill WHERE device_id IN ({dm})", devices)]
                db.execute(f"DELETE FROM ks_desktop_bill WHERE device_id IN ({dm})", devices)
                db.execute(f"DELETE FROM ks_desktop_device WHERE id IN ({dm})", devices)
            for bill_id in set(bill_ids):
                db.execute("DELETE FROM ks_bill_payment WHERE bill_id = %s", (bill_id,))
                db.execute("DELETE FROM bill_detail WHERE bill_id = %s", (bill_id,))
                db.execute("DELETE FROM bill WHERE bill_id = %s", (bill_id,))
            db.execute(f"DELETE FROM aspirant_registration WHERE aspirant_registration_id IN ({marks})", user_ids)
        shutil.rmtree(home, ignore_errors=True)

    print()
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()

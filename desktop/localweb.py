"""The desktop app's own screens: a small web server on this computer only (127.0.0.1).

    /login            sign-in (the web app's sign-in page). Online: checked by the server.
                      Offline: checked against a salted hash kept from the last online sign-in.
    /pos              offline billing: the web app's Generate Bill page (same markup, CSS and JS,
                      copied by tools/import_web_ui.py); bills are saved on this computer
    /pos/receipt/<id> the printed bill (the web app's receipt layout)
    /                 bills, reports, sync & settings (ui/app.html)
    /api/...          JSON for those pages

Every page except /login needs a signed-in staff member (session cookie). Every API call and
form must also carry the secret key that is put into the page, so other websites that are open
in the same window cannot use these pages.
"""
from __future__ import annotations

import csv
import io
import json
import logging
import mimetypes
import re
import secrets
import threading
import time
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from . import calc, secret
from .settings import VERSION, resource_dir
from .store import Store
from .syncer import Offline, SyncClient, SyncError, SyncWorker, image_file

log = logging.getLogger("khatashop.desktop.web")
PHONE_RE = re.compile(r"^\+?\d{10,14}$")
MAX_BODY = 1024 * 1024
ORDER_CODES = {"dine_in": 1, "pickup": 2, "delivery": 3}
SESSION_COOKIE = "ks_session"
TITLE_RE = re.compile(r"([-\s({\[<]+)")
LOGIN_ERRORS_FOR_USER = {"bad_login", "forbidden", "other_company", "locked"}


class BadRequest(Exception):
    def __init__(self, message: str, status: int = 400, code: str = "error"):
        super().__init__(message)
        self.message, self.status, self.code = message, status, code


class Redirect(Exception):
    def __init__(self, location: str, cookie: str | None = None):
        super().__init__(location)
        self.location, self.cookie = location, cookie


def _dec(value, default=None):
    try:
        number = Decimal(str(value).strip())
        return number if number.is_finite() else default
    except (InvalidOperation, ValueError, TypeError):
        return default


def _int(value, default=None):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _day(value) -> str | None:
    try:
        return date.fromisoformat(str(value)).isoformat() if value else None
    except ValueError:
        return None


def money(value) -> str:
    """Indian grouping, as the web app's money filter: 1,23,456.78"""
    number = _dec(value, Decimal("0")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    sign = "-" if number < 0 else ""
    whole, frac = f"{abs(number):.2f}".split(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        whole = ",".join(groups + [tail])
    return f"{sign}{whole}.{frac}"


def title_case(value: str) -> str:
    """The web app's `title` filter."""
    return "".join(part[0].upper() + part[1:].lower() for part in TITLE_RE.split(str(value)) if part)


def html_json(data) -> str:
    """JSON that is safe inside <script> (like the web app's tojson filter)."""
    text = json.dumps(data, ensure_ascii=False, sort_keys=True, default=str)
    return (text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026").replace("'", "\\u0027"))


def fill(template: str, values: dict) -> str:
    for key, value in values.items():
        template = template.replace("{{" + key + "}}", value)
    return template


class LocalApp:
    def __init__(self, store: Store, client: SyncClient, worker: SyncWorker, shell=None):
        self.store = store
        self.client = client
        self.worker = worker
        self.shell = shell
        self.printing = None  # desktop.printing.Printing (only in the app window)
        self.key = secrets.token_urlsafe(24)
        self.ui_dir = resource_dir() / "ui"
        self.web_dir = self.ui_dir / "web"
        self.httpd: ThreadingHTTPServer | None = None
        self.sessions: dict[str, dict] = {}
        self._sessions_lock = threading.Lock()
        self._handoffs: dict[str, tuple[str, float]] = {}
        self.version = str(int(time.time()))

    # ------------------------------------------------------------- server ---

    def start(self, port: int = 0) -> str:
        app = self

        class Handler(_Handler):
            local_app = app

        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, name="ks-local-web", daemon=True).start()
        return self.url

    @property
    def port(self) -> int:
        return self.httpd.server_address[1] if self.httpd else 0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    def stop(self) -> None:
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()

    def template(self, name: str) -> str:
        return (self.web_dir / name).read_text(encoding="utf-8")

    # ------------------------------------------------------------ sessions ---

    def new_session(self, user: dict, password: str, mode: str) -> str:
        token = secrets.token_urlsafe(32)
        with self._sessions_lock:
            self.sessions.clear()  # one person at a time on a computer
            self.sessions[token] = {**user, "password": password, "mode": mode,
                                    "since": datetime.now().isoformat(timespec="seconds")}
        return token

    def end_sessions(self) -> None:
        with self._sessions_lock:
            self.sessions.clear()

    # "Stay signed in": the last sign-in is kept on this computer (password encrypted by Windows) and
    # used again when the app starts, until Sign out is chosen or KhataShop.exe is updated.
    SAVED = "saved_sign_in"

    def remember_session(self, user: dict, password: str) -> None:
        blob = secret.protect(password)
        if not blob:
            return
        self.store.set(self.SAVED, {"user": {k: v for k, v in user.items() if k != "password"},
                                    "password": blob, "build": secret.build_id(),
                                    "saved": datetime.now().isoformat(timespec="seconds")})

    def forget_session(self, email: str | None = None) -> None:
        saved = self.store.get(self.SAVED)
        if saved and (email is None or str((saved.get("user") or {}).get("email") or "").lower() == email.lower()):
            self.store.delete(self.SAVED)
            log.info("Saved sign-in removed")

    def saved_session(self) -> tuple[dict, str] | None:
        """(user, password) of the saved sign-in, if it belongs to this build of the app."""
        saved = self.store.get(self.SAVED)
        if not isinstance(saved, dict) or not isinstance(saved.get("user"), dict):
            return None
        if saved.get("build") != secret.build_id():
            log.info("KhataShop was updated: the saved sign-in is not used, please sign in again")
            self.store.delete(self.SAVED)
            return None
        password = secret.unprotect(saved.get("password") or "")
        if not password or not saved["user"].get("email"):
            self.store.delete(self.SAVED)
            return None
        return saved["user"], password

    def handoff(self, path: str) -> str:
        """Address of a desktop page for the app window, with a one-time pass to the current sign-in:
        signing in to the web app clears the window's cookies, the desktop's own one included."""
        path = path.lstrip("/")
        with self._sessions_lock:
            token = next(iter(self.sessions), None)
            if not token:
                return path
            now = time.monotonic()
            self._handoffs = {k: v for k, v in self._handoffs.items() if v[1] > now}
            one_time = secrets.token_urlsafe(24)
            self._handoffs[one_time] = (token, now + 60)
        return f"resume?t={one_time}&next={quote(path, safe='')}"

    def use_handoff(self, one_time: str) -> str | None:
        with self._sessions_lock:
            token, until = self._handoffs.pop(one_time, (None, 0))
            if token and until > time.monotonic() and token in self.sessions:
                return token
        return None

    def current_user(self) -> dict | None:
        with self._sessions_lock:
            return next(iter(self.sessions.values()), None)

    def state(self, user: dict | None = None) -> dict:
        store = self.store
        settings = self.client.settings
        return {
            "version": VERSION,
            "server_url": settings.server_url,
            "connected": self.worker.connected,
            "signed_out": bool(store.get("signed_out")),
            "online": bool(self.worker.online),
            "web_online": bool(self.worker.web_online),
            "checked": self.worker.online is not None,
            "syncing": self.worker.syncing,
            "last_sync": store.get("last_sync") or "",
            "last_error": self.worker.last_error,
            "clock_offset": self.worker.clock_offset if self.worker.online else 0,
            "company": store.get("company") or {},
            "user": {k: v for k, v in (user or {}).items() if k != "password"},
            "counts": store.counts(),
            "catalog_at": store.get("catalog_at") or "",
            "bills_at": store.get("bills_at") or "",
            "has_shell": self.shell is not None,
            "today": date.today().isoformat(),
            "next_offline_no": store.next_offline_no(),
        }

    # ------------------------------------------------------------ sign-in ---

    def sign_in(self, form: dict) -> tuple[dict, str]:
        """Checks a sign-in. Returns (user, mode) where mode is 'online' or 'offline'."""
        email = str(form.get("email") or "").strip().lower()
        password = str(form.get("password") or "")
        if not email or not password:
            raise BadRequest("Enter your email and password.")
        max_days = int(self.client.settings.get("offline_login_days") or 30)

        if not self.worker.connected:
            server_url = str(form.get("server_url") or self.client.settings.server_url or "").strip()
            if not server_url:
                raise BadRequest("Enter the KhataShop web address.")
            device = str(form.get("device_name") or "").strip() or _computer_name()
            try:
                result = self.client.login(server_url, email, password, device, str(form.get("sync_url") or ""))
            except Offline:
                raise BadRequest("No connection to the server. The first sign-in on a computer needs the internet "
                                 "(and the right web address).")
            user = result["user"]
            self.store.remember_user(user, password)
            try:
                self.client.pull_catalog(images=False)
            except (Offline, SyncError) as exc:
                log.warning("Menu not copied after connecting: %s", exc)
            self.worker.trigger(full=True)
            threading.Thread(target=self.worker.check_connection, daemon=True).start()
            return user, "online"

        try:
            user = self.client.verify(email, password)
        except Offline:
            user = None
        except SyncError as exc:
            if exc.code in LOGIN_ERRORS_FOR_USER:
                if exc.code == "bad_login":
                    self.forget_session(email)
                    self.store.forget_user(email)  # password changed or wrong: the offline copy must not work either
                raise BadRequest(exc.message, 401, exc.code)
            if exc.code == "signed_out":
                raise BadRequest("This computer was signed out on the server. Sign in again to connect it.", 401,
                                 "signed_out")
            log.warning("Online sign-in check failed (%s); checking offline", exc.message)
            user = None
        if user:
            self.store.remember_user(user, password)
            return user, "online"

        user, reason = self.store.check_local_user(email, password, max_days)
        if not user:
            raise BadRequest(reason, 401, "offline_login")
        return user, "offline"

    # ----------------------------------------------------------- billing ---

    def build_bill(self, payload: dict) -> dict:
        """Prices a bill from the local menu copy."""
        raw = payload.get("lines")
        if not isinstance(raw, list) or not raw:
            raise BadRequest("Add at least one item.")
        quantities: dict[int, int] = {}
        for entry in raw:
            item_id = _int((entry or {}).get("item_id")) if isinstance(entry, dict) else None
            qty = _int((entry or {}).get("quantity")) if isinstance(entry, dict) else None
            if not item_id or qty is None:
                raise BadRequest("One of the bill lines is invalid. Please reload the page.")
            if qty < 1:
                raise BadRequest("Quantity cannot be zero.")
            quantities[item_id] = quantities.get(item_id, 0) + qty
            if quantities[item_id] > calc.MAX_QUANTITY:
                raise BadRequest(f"Quantity per item cannot be more than {calc.MAX_QUANTITY}.")
        if len(quantities) > calc.MAX_LINES:
            raise BadRequest(f"A bill can have at most {calc.MAX_LINES} different items.")
        priced = self.store.items_by_id(quantities)
        if any(i not in priced for i in quantities):
            raise BadRequest("Some items are no longer available (hidden or removed). Reload the page to refresh "
                             "the menu.", code="missing_items")
        lines = [calc.Line(item_id=i, name=priced[i]["name"][:calc.ITEM_NAME_MAX], rate=Decimal(priced[i]["rate"]),
                           quantity=q, gst_percent=Decimal(priced[i]["gst"] or "0")) for i, q in quantities.items()]

        order_type = _int(payload.get("order_type"), 1)
        if order_type not in calc.ORDER_TYPES:
            raise BadRequest("Choose Dine-in, Pickup or Delivery.")
        service_percent, service_mode_id = Decimal("0"), _int(payload.get("service_mode_id"))
        if service_mode_id:
            mode = self.store.service_mode(service_mode_id)
            if not mode:
                raise BadRequest("Choose a valid service mode.")
            service_percent = _dec(mode["percent"], Decimal("0"))
        container = payload.get("container") if isinstance(payload.get("container"), dict) else {}
        container_mode, container_value = None, Decimal("0")
        if order_type != 1 and container.get("enabled"):
            container_mode = container.get("mode")
            container_value = _dec(container.get("value"))
            if container_mode not in ("percent", "amount"):
                raise BadRequest("Choose % or a fixed amount for container charges.")
            if container_value is None or container_value < 0:
                raise BadRequest("Container charge must be zero or more.")
            if container_mode == "percent" and container_value > 100:
                raise BadRequest("Container charge cannot be more than 100%.")
            if container_mode == "amount" and container_value > 100000:
                raise BadRequest("Container charge is too large.")
        totals = calc.calculate(lines, service_percent, container_mode, container_value)
        return {
            "lines": [{"item_id": l.item_id, "name": l.name, "rate": str(l.rate), "quantity": l.quantity,
                       "gst": str(l.gst_percent), "amount": str(l.total)} for l in lines],
            "order_type": order_type,
            "service_percent": str(service_percent),
            "container": {"enabled": True, "mode": container_mode, "value": str(container_value)} if container_mode else {},
            "subtotal": str(totals.subtotal), "cgst": str(totals.cgst), "sgst": str(totals.sgst),
            "service_cost": str(totals.service_cost), "container_charges": str(totals.container_charges),
            "round_off": str(totals.round_off), "total": str(totals.grand_total),
            "total_quantity": totals.total_quantity,
        }

    def save_bill(self, payload: dict, user: dict) -> dict:
        if not user.get("can_bill"):
            raise BadRequest("Your login may not make bills. Sign in with a counter or admin account.", 403)
        quote_ = self.build_bill(payload)
        total = Decimal(quote_["total"])
        payments = []
        if payload.get("part"):
            raw = payload.get("payments")
            if not isinstance(raw, list) or not raw:
                raise BadRequest("Add the amounts paid by each mode.")
            if len(raw) > 10:
                raise BadRequest("A bill can be split into at most 10 payments.")
            for entry in raw:
                mode = self.store.payment_mode(_int((entry or {}).get("payment_mode_id")))
                amount = _dec((entry or {}).get("amount"))
                if not mode:
                    raise BadRequest("One of the part payments has no valid payment mode.")
                if amount is None or amount <= 0 or amount != amount.quantize(Decimal("0.01")):
                    raise BadRequest("Enter each part payment as an amount in rupees, e.g. 250 or 99.50.")
                payments.append({"payment_mode_id": mode["id"], "mode": mode["name"], "amount": amount})
            paid = sum((p["amount"] for p in payments), Decimal("0"))
            if paid != total:
                raise BadRequest(f"The part payments add up to ₹{paid:,.2f} but the bill is ₹{total:,.2f}. "
                                 "Make them equal to the bill total.")
            by_mode: dict[int, Decimal] = {}
            for p in payments:
                by_mode[p["payment_mode_id"]] = by_mode.get(p["payment_mode_id"], Decimal("0")) + p["amount"]
            mode = self.store.payment_mode(max(by_mode, key=by_mode.get))
        else:
            mode = self.store.payment_mode(_int(payload.get("payment_mode_id")))
            if not mode:
                raise BadRequest("Choose a payment mode.")

        name = str(payload.get("customer_name") or "").strip()
        if len(name) > 100:
            raise BadRequest("Keep the customer name under 100 characters.")
        phone = re.sub(r"[\s-]", "", str(payload.get("customer_phone") or ""))
        if phone and not PHONE_RE.match(phone):
            raise BadRequest("Enter a valid mobile number (10 digits).")
        moment = datetime.now().replace(microsecond=0)
        bill = {
            **quote_,
            "created": moment.isoformat(), "billing_date": moment.date().isoformat(),
            "customer_name": name, "customer_phone": phone,
            "payment_mode_id": mode["id"], "payment_mode": mode["name"],
            "counter_name": user.get("name") or "", "user_id": user.get("id"),
        }
        saved = self.store.add_offline_bill(bill, quote_["lines"], payments)
        log.info("Offline bill %s saved by user %s: total %s", saved["offline_no"], user.get("id"), saved["total"])
        if self.worker.online and self.worker.connected:
            try:  # online: send it now, so the printed bill already has its real number
                self.worker.sync_now()
            except Exception:  # noqa: BLE001
                log.exception("Immediate sync failed")
            saved = self.store.get_bill(saved["local_id"])
        else:
            self.worker.trigger()
        return saved

    # -------------------------------------------------------------- pages ---

    def image_url(self, kind: str, record_id: int, version) -> str | None:
        if not version or not image_file(kind, record_id).is_file():
            return None
        return f"/img/{kind}/{int(record_id)}?v={int(version)}"

    def logo_url(self) -> str:
        company = self.store.get("company") or {}
        return (self.image_url("logo", company.get("id") or 0, self.store.get("logo_v"))
                or f"/static/img/kp-logo.png?v={self.version}")

    def login_page(self, error: str = "", email: str = "") -> str:
        connected = self.worker.connected
        company = self.store.get("company") or {}
        online = self.worker.online
        extra = ""
        if not connected:
            server = escape(self.client.settings.server_url)
            extra = (
                '\n        <label class="field">\n          <span>KhataShop web address</span>\n'
                f'          <input type="url" name="server_url" value="{server}" placeholder="https://your-khatashop-address" required>\n'
                '        </label>\n        <details class="field"><summary class="muted small">Advanced</summary>\n'
                '          <label class="field"><span>Sync service address (leave empty for the usual one)</span>\n'
                '            <input type="url" name="sync_url" placeholder="https://your-khatashop-address/desktop/v1"></label>\n'
                '          <label class="field"><span>Name of this computer</span>\n'
                '            <input type="text" name="device_name" placeholder="e.g. Counter 1" maxlength="100"></label>\n'
                '        </details>')
            subtitle = "Connect this computer: sign in with a counter or admin account."
            note = ('<div class="alert alert-warning compact"><span>The first sign-in needs the internet. After that, '
                    'staff who have signed in here once can also sign in and bill without internet.</span></div>')
        else:
            subtitle = f"Sign in to {escape(company.get('name') or 'KhataShop')}."
            if online is False:
                note = ('<div class="alert alert-warning compact"><span><strong>No internet:</strong> offline sign-in. '
                        'Works for staff who have signed in on this computer before.</span></div>')
            else:
                note = ""
        error_block = fill(self.template("login_error.html"), {"ERROR": escape(error)}) if error else ""
        return fill(self.template("login.html"), {
            "VER": self.version, "KEY": self.key, "LOGO": self.logo_url(), "EMAIL": escape(email),
            "ERROR_BLOCK": error_block, "EXTRA_FIELDS": extra, "SUBTITLE": subtitle, "NOTE": note,
        })

    def pos_page(self, user: dict) -> str:
        store = self.store
        company = store.get("company") or {}
        menu = store.get("menu") or []
        versions = store.get("image_versions") or {}
        cats_html, menu_json = [], []
        for cat in menu:
            items = cat.get("items") or []
            if not items:
                continue
            name = str(cat.get("name") or "")
            letter = escape(name[:1].upper())
            cat_img = self.image_url("category", cat["id"], versions.get(f"category:{cat['id']}"))
            img = (f'<img class="cat-img" src="{escape(cat_img)}" alt="" loading="lazy" data-letter="{letter}" '
                   "onerror=\"this.replaceWith(Object.assign(document.createElement('span'), {className: 'cat-img', "
                   'textContent: this.dataset.letter}))">') if cat_img else f'<span class="cat-img">{letter}</span>'
            cats_html.append(
                f'\n    <button type="button" class="cat" data-cat="{int(cat["id"])}" title="{escape(name)}">\n'
                f"      {img}\n      <span class=\"cat-name\">{escape(title_case(name))}</span>\n"
                f'      <span class="cat-count">{len(items)}</span>\n    </button>\n    ')
            menu_json.append({
                "id": cat["id"], "name": name, "image": cat_img,
                "items": [{"id": i["id"], "name": i["name"], "rate": i["rate"], "gst": i["gst"], "veg": i["veg"],
                           "description": i.get("description") or "",
                           "image": self.image_url("item", i["id"], versions.get(f"item:{i['id']}"))}
                          for i in items],
            })
        modes = store.catalog()["payment_modes"]
        pay = "".join(
            f'\n            <button type="button" class="pay{" active" if n == 0 else ""}" data-pay="{int(m["id"])}" '
            f'role="radio" aria-checked="{"true" if n == 0 else "false"}">{escape(m["name"])}</button>\n          '
            for n, m in enumerate(modes))
        services = store.catalog()["service_modes"]
        service_row = ""
        if services:
            options = "".join(
                f'<option value="{int(s["id"])}" data-percent="{float(_dec(s["percent"], Decimal("0")))}">'
                f'{escape(s["name"])}'
                + (f" ({float(_dec(s['percent'], Decimal('0'))):g}%)" if _dec(s["percent"], Decimal("0")) else "")
                + "</option>" for s in services)
            service_row = ('<label class="pay-row">\n        <span class="pay-label">Service</span>\n'
                           '        <select id="service-mode" class="mini-select">\n'
                           f'          <option value="" data-percent="0">None</option>\n          {options}\n'
                           "        </select>\n      </label>")
        status = (
            '<a class="pos-billno ks-net" id="ks-net" href="/#sync" title="Connection and sync">…</a>'
            '<button class="pos-billno ks-web" id="ks-web" type="button" hidden>Full web app</button>'
            f'<button class="pos-billno ks-user" id="ks-signout" type="button" title="Sign out">'
            f'{escape(user.get("name") or "")} · Sign out</button>')
        return fill(self.template("pos.html"), {
            "VER": self.version, "KEY": self.key, "COMPANY": escape(company.get("name") or "KhataShop"),
            "LOGO": self.logo_url(), "CATEGORIES": "".join(cats_html), "PAY_BUTTONS": pay,
            "SERVICE_ROW": service_row, "MENU_JSON": html_json(menu_json), "BILL_NO": escape(store.next_offline_no()),
            "CLOCK": datetime.now().strftime("%d-%m-%Y %H:%M"), "STATUS": status,
        })

    def receipt_page(self, bill: dict, embedded: bool, auto_print: bool) -> str:
        company = self.store.get("company") or {}
        pending = not bill.get("bill_no")
        number = bill.get("bill_no") or bill.get("offline_no") or ""
        created = bill.get("created") or ""
        try:
            when = datetime.fromisoformat(created).strftime("%d-%m-%Y %I:%M %p")
        except ValueError:
            when = created
        meta = [("Bill No", escape(number)),
                ("Order", f"<strong>{escape(calc.ORDER_TYPES.get(bill.get('order_type'), 'Dine-in').upper())}</strong>"),
                ("Date", escape(when))]
        if bill.get("counter_name"):
            meta.append(("Cashier", escape(bill["counter_name"])))
        if bill.get("customer_name"):
            meta.append(("Customer", escape(bill["customer_name"])))
        if bill.get("customer_phone"):
            meta.append(("Mobile", escape(bill["customer_phone"])))
        rows = "".join(
            f'\n        <tr><td>{escape(i["name"])}</td><td class="num">{i["quantity"]}</td>'
            f'<td class="num">{money(i["rate"])}</td><td class="num">{money(i["amount"])}</td></tr>\n        '
            for i in bill.get("items") or []) or '<tr><td colspan="4" class="center">No items</td></tr>'
        subtotal = _dec(bill.get("subtotal"), Decimal("0"))
        totals = [f'<div><span>Subtotal ({bill.get("total_quantity")} items)</span><span>{money(subtotal)}</span></div>',
                  f'<div><span>CGST</span><span>{escape(str(bill.get("cgst")))}</span></div>',
                  f'<div><span>SGST</span><span>{escape(str(bill.get("sgst")))}</span></div>']
        service = _dec(bill.get("service_cost"), Decimal("0"))
        container = _dec(bill.get("container_charges"), Decimal("0"))
        if service > 0:
            totals.append(f"<div><span>Service charge</span><span>{money(service)}</span></div>")
        if container > 0:
            totals.append(f"<div><span>Container charges</span><span>{money(container)}</span></div>")
        total = _dec(bill.get("total"), Decimal("0"))
        parts = subtotal + _dec(bill.get("cgst"), Decimal("0")) + _dec(bill.get("sgst"), Decimal("0")) + service + container
        round_off = total - parts
        if Decimal("0.005") <= abs(round_off) < 1:
            totals.append(f'<div><span>Round off</span><span>{"+" if round_off > 0 else "−"}{money(abs(round_off))}</span></div>')
        totals.append(f'<div class="r-grand"><span>Grand Total</span><span>₹{money(total)}</span></div>')
        if bill.get("payments"):
            for p in bill["payments"]:
                totals.append(f"<div><span>Paid via {escape(p['mode'])}</span><span>{money(p['amount'])}</span></div>")
        elif bill.get("payment_mode"):
            totals.append(f"<div><span>Paid by</span><span>{escape(bill['payment_mode'])}</span></div>")
        address = (f"<p>{escape(company['address_line'])}</p>" if company.get("address_line") else "")
        gst = f"<p>GSTIN: {escape(company['gst_no'])}</p>" if company.get("gst_no") else ""
        toolbar = "" if embedded else (
            '<div class="receipt-toolbar no-print"><a class="btn btn-ghost" href="/#bills">Bills</a>'
            '<a class="btn btn-ghost" href="/pos">New Bill</a>'
            '<button class="btn btn-primary" type="button" id="print-now">Print</button></div>')
        script = "" if embedded else f'<script src="/ui/receipt.js?v={self.version}"></script>'
        offline_note = ('<p class="muted small">Offline bill. The final bill number is given when it reaches the '
                        "server.</p>") if pending else ""
        return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Bill {escape(number)} · Kailash Parvatam</title>
  <link rel="icon" type="image/png" href="/static/img/favicon.png?v={self.version}">
  <link rel="stylesheet" href="/static/css/fonts.css?v={self.version}">
  <link rel="stylesheet" href="/static/css/app.css?v={self.version}">
</head>
<body class="receipt-page{' embedded' if embedded else ''}"{' data-auto-print="1"' if auto_print else ''}>
  {toolbar}
  <article class="receipt">
    <header class="r-head">
      <img class="r-logo" src="{self.logo_url()}" alt="{escape(company.get('name') or '')}">
      <h1>{escape(company.get('name') or '')}</h1>
      {address}
      {gst}
      <p class="r-title">TAX INVOICE</p>
    </header>

    <dl class="r-meta">
      {''.join(f'<div><dt>{k}</dt><dd>{v}</dd></div>' for k, v in meta)}
    </dl>

    <table class="r-items">
      <thead><tr><th>Item</th><th class="num">Qty</th><th class="num">Rate</th><th class="num">Amt</th></tr></thead>
      <tbody>{rows}</tbody>
    </table>

    <div class="r-totals">
      {''.join(totals)}
    </div>

    <footer class="r-foot">
      <p>Thank you! Visit again.</p>
      {offline_note}
    </footer>
  </article>
  {script}
</body>
</html>"""

    # ----------------------------------------------------------- exports ---

    def export_csv(self, filters: dict) -> bytes:
        rows = self.store.export_rows(filters)
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["Bill No", "Temporary No", "Status", "Date", "Time", "Order", "Customer", "Mobile",
                         "Qty", "Subtotal", "CGST", "SGST", "Service", "Container", "Round off", "Total", "Payment",
                         "Cashier"])

        def cell(value):
            text = str(value if value is not None else "")
            return "'" + text if text[:1] in ("=", "+", "-", "@") else text

        for r in rows:
            status = {"pending": "Not synced", "rejected": "Refused by server", "synced": "Synced",
                      "server": "Server"}.get(r["status"], r["status"])
            writer.writerow([r["bill_no"] or "", r["offline_no"] or "", status, r["billing_date"],
                             (r["created"] or "")[11:16], calc.ORDER_TYPES.get(r["order_type"], ""),
                             cell(r["customer_name"]), cell(r["customer_phone"]), r["total_quantity"], r["subtotal"],
                             r["cgst"], r["sgst"], r["service_cost"], r["container_charges"], r["round_off"],
                             r["total"], cell(r["payment_mode"]), cell(r["counter_name"])])
        return out.getvalue().encode("utf-8-sig")


class _Handler(BaseHTTPRequestHandler):
    local_app: LocalApp = None  # set by LocalApp.start
    server_version = "KhataShopDesktop"
    sys_version = ""

    def log_message(self, fmt, *args):
        log.debug("%s", fmt % args)

    # ------------------------------------------------------------ helpers ---

    def _send(self, status: int, body: bytes, content_type: str, extra: dict | None = None) -> None:
        try:
            self._write(status, body, content_type, extra)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            log.info("Page closed before the answer to %s %s was sent", self.command, self.path.split("?")[0])

    def _write(self, status: int, body: bytes, content_type: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, data, status: int = 200) -> None:
        body = json.dumps(data, default=str, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _html(self, html: str, status: int = 200, cookie: str | None = None) -> None:
        extra = {"Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                                            "script-src 'self' 'unsafe-inline'; connect-src 'self'; frame-src 'self'; "
                                            "frame-ancestors 'self'; form-action 'self'"}
        if cookie:
            extra["Set-Cookie"] = cookie
        self._send(status, html.encode("utf-8"), "text/html; charset=utf-8", extra)

    def _redirect(self, location: str, cookie: str | None = None) -> None:
        extra = {"Location": location}
        if cookie:
            extra["Set-Cookie"] = cookie
        self._send(303, b"", "text/plain", extra)

    def _raw_body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise BadRequest("Request too large.", 413)
        return self.rfile.read(length) if length else b""

    def _body(self) -> dict:
        raw = self._raw_body() or b"{}"
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except ValueError:
            raise BadRequest("Invalid JSON.")
        if not isinstance(data, dict):
            raise BadRequest("Invalid JSON.")
        return data

    def _form(self) -> dict:
        return {k: v[0] for k, v in parse_qs(self._raw_body().decode("utf-8"), keep_blank_values=True).items()}

    def _allowed_host(self) -> bool:
        return self.headers.get("Host") in (f"127.0.0.1:{self.local_app.port}", f"localhost:{self.local_app.port}")

    def _key_ok(self, query: dict, form: dict | None = None) -> bool:
        given = (self.headers.get("X-KS-Key") or self.headers.get("X-CSRF-Token") or (query.get("key") or [""])[0]
                 or (form or {}).get("_csrf") or "")
        return secrets.compare_digest(str(given), self.local_app.key)

    def _session_user(self) -> dict | None:
        cookies = self.headers.get("Cookie") or ""
        match = re.search(rf"(?:^|;\s*){SESSION_COOKIE}=([\w-]+)", cookies)
        if not match:
            return None
        with self.local_app._sessions_lock:  # noqa: SLF001
            return self.local_app.sessions.get(match.group(1))

    # ----------------------------------------------------------- dispatch ---

    def do_GET(self):  # noqa: N802
        self._dispatch("GET")

    def do_HEAD(self):  # noqa: N802
        self._dispatch("GET")

    def do_POST(self):  # noqa: N802
        self._dispatch("POST")

    def _dispatch(self, method: str) -> None:
        parts = urlsplit(self.path)
        path, query = parts.path, parse_qs(parts.query)
        try:
            if not self._allowed_host():
                raise BadRequest("Forbidden.", 403)
            if path.startswith("/static/") and method == "GET":
                return self._file(self.local_app.web_dir / "static", path[8:])
            if path.startswith("/ui/") and method == "GET":
                return self._file(self.local_app.ui_dir, path[4:])
            if path == "/login":
                return self._login(method, query)
            if path == "/logout" and method == "POST":
                return self._logout(query)
            if path == "/resume" and method == "GET":
                token = self.local_app.use_handoff((query.get("t") or [""])[0])
                target = (query.get("next") or [""])[0]
                if not re.fullmatch(r"[\w-]*(#[\w-]*)?", target):
                    target = ""
                if not token:
                    return self._redirect("/" + target)
                cookie = f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict"
                return self._redirect("/" + target, cookie)
            user = self._session_user()
            if path.startswith("/api/"):
                if not self._key_ok(query):
                    raise BadRequest("Reload the page.", 403, "bad_key")
                if not user:
                    raise BadRequest("Please sign in.", 401, "signed_out_local")
                return self._api(method, path[5:], query, user)
            if not user:
                if path.startswith("/pos/save"):
                    raise BadRequest("Your session has ended. Please sign in again.", 401)
                return self._redirect("/login")
            if path.startswith("/img/") and method == "GET":
                return self._image(path)
            if path in ("/", "/index.html") and method == "GET":
                html = (self.local_app.ui_dir / "app.html").read_text(encoding="utf-8")
                return self._html(html.replace("__KS_KEY__", self.local_app.key))
            if path == "/pos" and method == "GET":
                if not user.get("can_bill"):
                    return self._redirect("/#reports")
                return self._html(self.local_app.pos_page(user))
            if path == "/pos/save" and method == "POST":
                return self._pos_save(query, user)
            match = re.fullmatch(r"/pos/receipt/(\d+)", path)
            if match and method == "GET":
                bill = self.local_app.store.get_bill(int(match.group(1)))
                if not bill:
                    raise BadRequest("That bill does not exist.", 404)
                embedded = (query.get("embed") or [""])[0] == "1"
                auto = (query.get("print") or [""])[0] == "1"
                return self._html(self.local_app.receipt_page(bill, embedded, auto))
            if path == "/opening" and method == "GET":
                return self._html(self._opening_page())
            if path == "/print-test" and method == "GET":
                return self._html(self.local_app.receipt_page({
                    "offline_no": "TEST PRINT", "bill_no": "TEST PRINT", "order_type": 1,
                    "created": datetime.now().isoformat(timespec="seconds"), "counter_name": user.get("name") or "",
                    "items": [{"name": "Printer test", "quantity": 1, "rate": "0", "amount": "0"}],
                    "total_quantity": 1, "subtotal": "0", "cgst": "0.00", "sgst": "0.00", "total": "0",
                    "payment_mode": "-"}, embedded=True, auto_print=False))
            raise BadRequest("Not found.", 404)
        except BadRequest as exc:
            self._json({"ok": False, "error": exc.message, "code": exc.code}, exc.status)
        except SyncError as exc:
            self._json({"ok": False, "error": exc.message, "code": exc.code}, 400)
        except Offline:
            self._json({"ok": False, "error": "No connection to the server. Check the internet and the server address.",
                        "code": "offline"}, 503)
        except Exception:  # noqa: BLE001
            log.exception("Local error on %s %s", method, path)
            self._json({"ok": False, "error": "Something went wrong. Please try again.", "code": "crash"}, 500)

    def _file(self, base: Path, name: str) -> None:
        base = base.resolve()
        target = (base / name).resolve()
        if base not in target.parents or not target.is_file():
            raise BadRequest("Not found.", 404)
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if target.suffix == ".woff2":
            ctype = "font/woff2"
        if ctype.startswith("text/") or ctype == "application/javascript":
            ctype += "; charset=utf-8"
        self._send(200, target.read_bytes(), ctype)

    def _image(self, path: str) -> None:
        match = re.fullmatch(r"/img/(item|category|logo)/(\d+)", path)
        if not match:
            raise BadRequest("Not found.", 404)
        target = image_file(match.group(1), int(match.group(2)))
        if not target.is_file():
            raise BadRequest("Not found.", 404)
        self._send(200, target.read_bytes(), "image/png" if match.group(1) == "logo" else "image/jpeg")

    # -------------------------------------------------------------- sign-in ---

    def _login(self, method: str, query: dict) -> None:
        app = self.local_app
        if method == "GET":
            if self._session_user():
                return self._redirect(self._home(self._session_user()))
            saved = app.saved_session() if app.worker.connected else None
            if saved:  # stay signed in: no sign-in page while the saved sign-in is valid
                user, password = saved
                for _ in range(24):  # the first connection check, so we know whether to open the web app
                    if app.worker.web_online is not None:
                        break
                    time.sleep(0.25)
                online = bool(app.worker.web_online)
                token = app.new_session(user, password, "online" if online else "offline")
                cookie = f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict"
                log.info("%s signed in again from the saved sign-in (%s)", user.get("email"), "online" if online else "offline")
                if online and app.shell:
                    app.shell.web_login(user["email"], password, home=self._home(user))
                    return self._redirect("/opening", cookie)
                return self._redirect(self._home(user), cookie)
            return self._html(app.login_page())
        form = self._form()
        if not self._key_ok({}, form):
            return self._html(app.login_page("The page was out of date. Please try again."), 403)
        email = str(form.get("email") or "").strip()
        try:
            user, mode = app.sign_in(form)
        except BadRequest as exc:
            return self._html(app.login_page(exc.message, email), exc.status if exc.status >= 400 else 400)
        except SyncError as exc:
            return self._html(app.login_page(exc.message, email), 401 if exc.code in LOGIN_ERRORS_FOR_USER else 400)
        password = str(form.get("password") or "")
        token = app.new_session(user, password, mode)
        app.remember_session(user, password)
        cookie = f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict"
        log.info("%s signed in (%s)", user.get("email"), mode)
        if mode == "online" and app.shell and app.worker.web_online is not False:
            app.shell.web_login(user["email"], password, home=self._home(user))
            return self._redirect("/opening", cookie)
        return self._redirect(self._home(user), cookie)

    def _home(self, user: dict) -> str:
        return "/pos" if user.get("can_bill") else "/#reports"

    def _logout(self, query: dict) -> None:
        form = {}
        if (self.headers.get("Content-Type") or "").startswith("application/x-www-form-urlencoded"):
            form = self._form()
        if not self._key_ok(query, form):
            raise BadRequest("Reload the page.", 403, "bad_key")
        self.local_app.forget_session()
        self.local_app.end_sessions()
        if self.local_app.shell:
            self.local_app.shell.signed_out()
        cookie = f"{SESSION_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"
        if self.headers.get("Accept", "").startswith("application/json"):
            body = json.dumps({"ok": True}).encode()
            return self._send(200, body, "application/json", {"Set-Cookie": cookie})
        return self._redirect("/login", cookie)

    def _opening_page(self) -> str:
        v = self.local_app.version
        return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>KhataShop</title>'
                f'<link rel="stylesheet" href="/static/css/fonts.css?v={v}"><link rel="stylesheet" href="/static/css/app.css?v={v}">'
                '</head><body class="auth-page"><div class="accent-bar" aria-hidden="true"></div>'
                '<div class="auth-wrap"><section class="auth-side" style="margin:auto"><div class="auth-card">'
                f'<img class="auth-emblem" src="/static/img/kp-emblem.png?v={v}" alt=""><h1>Opening KhataShop…</h1>'
                '<p class="muted">Signing you in to the web app.</p><p><a href="/pos">Use offline billing instead</a></p>'
                "</div></section></div></body></html>")

    # ------------------------------------------------------------- billing ---

    def _pos_save(self, query: dict, user: dict) -> None:
        if not self._key_ok(query):
            raise BadRequest("The page was out of date. Reload it and try again.", 403, "bad_key")
        data = self._body()
        payload = {
            "lines": [{"item_id": i.get("item_id"), "quantity": i.get("quantity")}
                      for i in (data.get("items") or []) if isinstance(i, dict)],
            "order_type": ORDER_CODES.get(str(data.get("order_type") or "dine_in")),
            "payment_mode_id": data.get("payment_mode_id"),
            "service_mode_id": data.get("service_mode_id"),
            "container": data.get("container") or {},
            "customer_name": data.get("customer_name"),
            "customer_phone": data.get("customer_phone"),
            "part": bool(data.get("part")),
            "payments": data.get("payments") or [],
        }
        if payload["order_type"] is None:
            raise BadRequest("Choose Dine-in, Pickup or Delivery.")
        bill = self.local_app.save_bill(payload, user)
        self._json({"ok": True, "bill_id": bill["local_id"], "bill_no": bill.get("bill_no") or bill["offline_no"],
                    "total": float(Decimal(bill["total"])), "next_bill_no": self.local_app.store.next_offline_no(),
                    "synced": bool(bill.get("bill_no"))})

    # ----------------------------------------------------------------- API ---

    def _api(self, method: str, route: str, query: dict, user: dict) -> None:
        app = self.local_app
        q = {k: v[0] for k, v in query.items()}
        store = app.store

        if route == "state" and method == "GET":
            return self._json({"ok": True, **app.state(user)})

        if route == "signout" and method == "POST":  # disconnect this computer
            data = self._body()
            pending = store.counts()["pending"]
            if pending and not data.get("force"):
                raise BadRequest(f"{pending} offline bill(s) are not on the server yet. Sync them first, "
                                 "or they stay on this computer until it is connected again.", code="pending")
            app.client.logout()
            app.forget_session()
            app.end_sessions()
            if app.shell:
                app.shell.signed_out()
            return self._json({"ok": True})

        if route == "bills" and method == "GET":
            filters = {"from": _day(q.get("from")), "to": _day(q.get("to")), "q": q.get("q"), "status": q.get("status")}
            page = max(1, _int(q.get("page"), 1))
            per = 50
            result = store.list_bills(filters, per, (page - 1) * per)
            return self._json({"ok": True, **result, "page": page, "per_page": per})

        match = re.fullmatch(r"bills/(\d+)", route)
        if match and method == "GET":
            bill = store.get_bill(int(match.group(1)))
            if not bill:
                raise BadRequest("That bill does not exist.", 404)
            return self._json({"ok": True, "bill": bill, "company": store.get("company") or {}})

        match = re.fullmatch(r"bills/(\d+)/retry", route)
        if match and method == "POST":
            if not store.retry_rejected(int(match.group(1))):
                raise BadRequest("Only bills refused by the server can be sent again.")
            app.worker.trigger()
            return self._json({"ok": True})

        if route == "report" and method == "GET":
            d_from, d_to = _day(q.get("from")), _day(q.get("to"))
            if not d_from or not d_to or d_from > d_to:
                raise BadRequest("Choose a valid date range.")
            return self._json({"ok": True, **store.report(d_from, d_to)})

        if route == "export.csv" and method == "GET":
            filters = {"from": _day(q.get("from")), "to": _day(q.get("to")), "q": q.get("q"), "status": q.get("status")}
            name = f"khatashop_bills_{filters['from'] or 'all'}_{filters['to'] or 'all'}.csv"
            return self._send(200, app.export_csv(filters), "text/csv; charset=utf-8",
                              {"Content-Disposition": f'attachment; filename="{quote(name)}"'})

        if route == "sync" and method == "POST":
            if not app.worker.connected:
                raise BadRequest("This computer is not connected. Sign out and sign in again.")
            if not app.worker.check_connection():
                raise Offline("offline")
            result = app.worker.sync_now(full=True)
            if app.worker.last_error:
                raise BadRequest(app.worker.last_error)
            return self._json({"ok": True, "result": result, **app.state(user)})

        if route == "printers" and method == "GET":
            from .printing import installed_printers
            names, default = installed_printers() if app.printing else ([], "")
            cfg = app.printing.config() if app.printing else {"mode": "dialog", "printers": []}
            chosen = {p["name"]: p for p in cfg["printers"]}
            listed = [{"name": n, "default": n == default, "bills": chosen.get(n, {}).get("bills", False),
                       "kot": chosen.get(n, {}).get("kot", False), "copies": chosen.get(n, {}).get("copies", 1),
                       "paper": chosen.get(n, {}).get("paper", "80"), "text": chosen.get(n, {}).get("text", "normal"),
                       "layout": chosen.get(n, {}).get("layout", "portrait"), "color": chosen.get(n, {}).get("color", "color"),
                       "installed": True} for n in names]
            listed += [{**p, "default": False, "installed": False} for n, p in chosen.items() if n not in names]
            return self._json({"ok": True, "available": app.printing is not None, "mode": cfg["mode"],
                               "printers": listed})

        if route == "printers" and method == "POST":
            if not app.printing:
                raise BadRequest("Printer settings are only available in the desktop app window.")
            data = self._body()
            printers = [{"name": str(p.get("name") or "")[:200], "bills": bool(p.get("bills")),
                         "kot": bool(p.get("kot")), "copies": max(1, min(5, _int(p.get("copies"), 1) or 1)),
                         "paper": str(p.get("paper") or "80"), "text": str(p.get("text") or "normal"),
                         "layout": str(p.get("layout") or "portrait"), "color": str(p.get("color") or "color")}
                        for p in (data.get("printers") or []) if isinstance(p, dict) and p.get("name")
                        and (p.get("bills") or p.get("kot"))]
            cfg = app.printing.save({"mode": "direct", "printers": printers})
            return self._json({"ok": True, **cfg})

        if route == "print-test" and method == "POST":
            if not app.printing:
                raise BadRequest("Direct printing is only available in the desktop app window.")
            body = self._body()
            name = str(body.get("name") or "")
            look = {k: str(body[k]) for k in ("paper", "text", "layout", "color") if body.get(k)}
            result = app.printing.print_url(app.url + "print-test", only=name, look=look)
            if not result.get("ok"):
                raise BadRequest(result.get("error") or "Printing failed.")
            return self._json(result)

        match = re.fullmatch(r"bills/(\d+)/print", route)
        if match and method == "POST":
            if not (app.printing and app.printing.direct):
                return self._json({"ok": False, "code": "dialog", "error": "Use the print window."})
            result = app.printing.print_url(f"{app.url}pos/receipt/{int(match.group(1))}?embed=1")
            if not result.get("ok"):
                raise BadRequest(result.get("error") or "Printing failed.")
            return self._json(result)

        if route == "open-online" and method == "POST":
            if not app.shell:
                raise BadRequest("Open the web app in your browser.")
            if not app.worker.web_online:
                raise BadRequest("The server cannot be reached right now.", code="offline")
            app.shell.web_login(user["email"], user.get("password") or "", home=None)
            return self._json({"ok": True})

        raise BadRequest("Not found.", 404)


def _computer_name() -> str:
    import os
    import platform
    return (os.environ.get("COMPUTERNAME") or platform.node() or "Desktop")[:100]

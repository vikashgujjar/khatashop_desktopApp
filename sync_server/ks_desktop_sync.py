"""KhataShop desktop sync service.

A small, separate web service that the KhataShop desktop app talks to. It runs next to the
KhataShop web app on the server, on its own port, and uses the web app's code (bill numbers,
GST calculation, database settings) by importing it. It never changes the web app's files.

    python3 ks_desktop_sync.py              # serve (settings in sync_config.json)
    python3 ks_desktop_sync.py --check      # check settings, database and tables, then exit

Endpoints (all JSON, under /desktop/v1):
    GET  /ping                        no sign-in; used by the desktop to see if it is online
    POST /login                       restaurant email + password -> device token
    POST /logout                      switches the device token off
    POST /verify                      checks a staff sign-in on a connected computer
    GET  /catalog                     restaurant, menu, payment and service modes for offline billing
    GET  /image/<item|category|logo>/<id>   menu photos and logo, for offline billing
    GET  /bills?since=&after_id=&from_date=   bills changed since a time (for offline reports)
    GET  /bill-ids?from_date=         ids of all bills since a date (to drop deleted ones)
    POST /bills                       bills made offline; each gets the next real bill number
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import logging.handlers
import re
import secrets
import sys
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

HERE = Path(__file__).resolve().parent
API = "/desktop/v1"
VERSION = "1.0"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
MAX_BILLS_PER_PUSH = 50
PAGE_SIZE = 500
BILLING_ROLES = {1, 2, 7, 8}   # web app: Admin, Counter Manager, Manager, Coordinator (Generate Bill)
REPORT_ROLES = {1, 2, 3, 7, 8}  # + Store Manager (Bill Detail / Reports)

DEFAULT_SETTINGS = {
    "webapp_dir": "../khatashop_python",
    "host": "127.0.0.1",
    "port": 5001,
    "threads": 4,
    "max_history_days": 800,
    "log_file": "logs/desktop_sync.log",
}

log = logging.getLogger("khatashop.desktop_sync")


# ------------------------------------------------------------------ setup ---

def load_settings(path: Path) -> dict:
    settings = dict(DEFAULT_SETTINGS)
    if path.is_file():
        settings.update(json.loads(path.read_text(encoding="utf-8-sig")))
    webapp = Path(settings["webapp_dir"])
    settings["webapp_dir"] = str(webapp if webapp.is_absolute() else (HERE / webapp).resolve())
    return settings


def import_webapp(webapp_dir: str) -> None:
    """Makes the web app's `app` package importable (read only; nothing in it is changed)."""
    if not (Path(webapp_dir) / "app" / "__init__.py").is_file():
        sys.exit(f"KhataShop web app not found in {webapp_dir}. Set webapp_dir in sync_config.json.")
    if webapp_dir not in sys.path:
        sys.path.insert(0, webapp_dir)


def setup_logging(settings: dict, level: str) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    log_file = Path(settings["log_file"])
    log_file = log_file if log_file.is_absolute() else HERE / log_file
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.handlers.RotatingFileHandler(log_file, maxBytes=5_000_000, backupCount=3, encoding="utf-8"))
    except OSError:
        pass
    logging.basicConfig(level=getattr(logging, level.upper(), logging.INFO), handlers=handlers,
                        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")


# ------------------------------------------------------------------ helpers ---

def _json_default(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%dT%H:%M:%S")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", "replace")
    raise TypeError(f"Cannot send {type(value).__name__} as JSON")


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _dec(value, field: str, low: Decimal, high: Decimal) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError(f"{field} is not a number")
    if not number.is_finite() or number < low or number > high:
        raise ValueError(f"{field} is out of range")
    return number


def _int(value, field: str, low: int, high: int) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{field} is not a whole number")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field} is not a whole number")
    if str(number) != str(value).strip() and not isinstance(value, int):
        raise ValueError(f"{field} is not a whole number")
    if number < low or number > high:
        raise ValueError(f"{field} is out of range")
    return number


def _parse_day(value) -> date | None:
    try:
        return date.fromisoformat(str(value)) if value else None
    except ValueError:
        return None


def _parse_moment(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value)).replace(tzinfo=None, microsecond=0) if value else None
    except ValueError:
        return None


# --------------------------------------------------------------- the app ---

def create_service(settings: dict):
    import_webapp(settings["webapp_dir"])

    from app import db
    from app.config import load_config
    from app.core import App, Response, request
    from app.core.http import HTTPException
    from app.errors import AppError
    from app.models import bill as bill_model
    from app.models import company as company_model
    from app.models import menu_item
    from app.models import modules as modules_model
    from app.models import part_payment
    from app.models import payment as payment_model
    from app.models import user as user_model
    from app.security import LoginThrottle
    from app.services import billing
    from app.utils import financial_period, now

    cfg = load_config(Path(settings["webapp_dir"]) / "db_config.json")
    svc = App("", root_path=str(HERE))
    svc.config.update(KS=cfg, SECRET_KEY=cfg["app"]["secret_key"], MAX_CONTENT_LENGTH=4 * 1024 * 1024)
    svc.teardown_appcontext(db.close_conn)
    throttle = LoginThrottle()

    class ApiError(Exception):
        def __init__(self, message: str, status: int = 400, code: str = "error"):
            super().__init__(message)
            self.message, self.status, self.code = message, status, code

    def reply(data, status: int = 200):
        body = json.dumps(data, default=_json_default, ensure_ascii=False, separators=(",", ":"))
        resp = Response(body, status=status, mimetype="application/json")
        resp.headers.set("Cache-Control", "no-store")
        return resp

    @svc.errorhandler(ApiError)
    def _api_error(exc):
        return reply({"ok": False, "error": exc.message, "code": exc.code}, exc.status)

    @svc.errorhandler(AppError)
    def _app_error(exc):
        return reply({"ok": False, "error": exc.message, "code": "app_error"}, exc.status_code or 400)

    @svc.errorhandler(HTTPException)
    def _http_error(exc):
        return reply({"ok": False, "error": exc.description or exc.name, "code": "http"}, exc.code or 400)

    @svc.errorhandler(Exception)
    def _crash(exc):
        log.exception("Unexpected error on %s %s", request.method, request.path)
        return reply({"ok": False, "error": "The sync service had an unexpected problem. Try again shortly.",
                      "code": "server_error"}, 500)

    def body() -> dict:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise ApiError("Send the data as a JSON object.")
        return data

    # ------------------------------------------------------------ devices ---

    def ensure_tables() -> None:
        missing = [t for t in ("ks_desktop_device", "ks_desktop_bill") if not db.fetch_value(
            "SELECT COUNT(*) AS c FROM information_schema.tables WHERE table_schema = DATABASE() AND table_name = %s",
            (t,), 0)]
        if missing:
            raise ApiError("The desktop sync tables are missing on the server. Run 004_desktop_sync_tables.sql.",
                           503, "setup")

    def role_info(user: dict) -> dict:
        company_id = user["company_detail_id"]
        enabled = modules_model.enabled(company_id)
        ut = user.get("user_type")
        billing_on = "billing" in enabled
        return {
            "can_bill": billing_on and ut in BILLING_ROLES,
            "can_report": billing_on and ut in REPORT_ROLES,
            "billing_module": billing_on,
        }

    def current_device() -> dict:
        header = request.headers.get("Authorization") or ""
        token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        if not token:
            raise ApiError("Sign in to the desktop app again.", 401, "signed_out")
        ensure_tables()
        row = db.fetch_one(
            "SELECT D.id, D.company_detail_id, D.user_id, D.name, D.active, U.name AS user_name, U.user_type, "
            "U.company_detail_id AS user_company FROM ks_desktop_device D "
            "LEFT JOIN aspirant_registration U ON U.aspirant_registration_id = D.user_id WHERE D.token_hash = %s",
            (_hash_token(token),),
        )
        if not row or not row["active"]:
            raise ApiError("This computer was signed out. Sign in to the desktop app again.", 401, "signed_out")
        if row["user_company"] != row["company_detail_id"]:
            raise ApiError("The staff account of this computer no longer exists. Sign in again.", 401, "signed_out")
        user = {"id": row["user_id"], "name": row["user_name"], "user_type": row["user_type"],
                "company_detail_id": row["company_detail_id"]}
        row["roles"] = role_info(user)
        if not row["roles"]["can_report"]:
            raise ApiError("This staff account may not use billing any more.", 403, "forbidden")
        db.execute("UPDATE ks_desktop_device SET last_seen = %s WHERE id = %s", (now(), row["id"]))
        return row

    @svc.route(f"{API}/ping")
    def ping():
        return reply({"ok": True, "service": "khatashop-desktop-sync", "version": VERSION,
                      "server_time": now()})

    @svc.route(f"{API}/login", methods=["POST"])
    def login():
        data = body()
        email = str(data.get("email") or "").strip().lower()
        password = str(data.get("password") or "")
        device_name = re.sub(r"\s+", " ", str(data.get("device_name") or "Desktop")).strip()[:100] or "Desktop"
        if not email or not password:
            raise ApiError("Enter your email and password.")
        key = f"desktop|{email}|{request.remote_addr}"
        wait = throttle.seconds_locked(key)
        if wait:
            raise ApiError(f"Too many failed attempts. Try again in {max(1, wait // 60)} minute(s).", 429, "locked")
        ensure_tables()
        user = user_model.authenticate(email, password)
        if not user:
            throttle.failed(key)
            log.warning("Failed desktop sign-in for %s from %s", email, request.remote_addr)
            raise ApiError("The email or password is incorrect.", 401, "bad_login")
        roles = role_info(user)
        if not roles["billing_module"]:
            raise ApiError("The Billing module is turned off for this restaurant.", 403, "forbidden")
        if not roles["can_report"]:
            raise ApiError("This staff account cannot use billing. Sign in with a counter or admin account.",
                           403, "forbidden")
        throttle.succeeded(key)
        token = secrets.token_urlsafe(32)
        moment = now()
        _, device_id = db.execute(
            "INSERT INTO ks_desktop_device (company_detail_id, user_id, name, token_hash, active, created, last_seen) "
            "VALUES (%s, %s, %s, %s, 1, %s, %s)",
            (user["company_detail_id"], user["id"], device_name, _hash_token(token), moment, moment),
        )
        company = company_model.get(user["company_detail_id"])
        log.info("Desktop %s (%s) signed in for company %s by user %s", device_id, device_name,
                 user["company_detail_id"], user["id"])
        return reply({"ok": True, "token": token, "device_id": device_id, "server_time": moment,
                      "company": {"id": company["id"], "name": company["name"]},
                      "user": {"id": user["id"], "name": user["name"], "user_type": user["user_type"], **roles}})

    @svc.route(f"{API}/logout", methods=["POST"])
    def logout():
        device = current_device()
        db.execute("UPDATE ks_desktop_device SET active = 0 WHERE id = %s", (device["id"],))
        return reply({"ok": True})

    @svc.route(f"{API}/verify", methods=["POST"])
    def verify():
        """A staff member signs in on an already connected computer (online check)."""
        device = current_device()
        data = body()
        email = str(data.get("email") or "").strip().lower()
        password = str(data.get("password") or "")
        if not email or not password:
            raise ApiError("Enter your email and password.")
        key = f"desktop-verify|{email}|{request.remote_addr}"
        wait = throttle.seconds_locked(key)
        if wait:
            raise ApiError(f"Too many failed attempts. Try again in {max(1, wait // 60)} minute(s).", 429, "locked")
        user = user_model.authenticate(email, password)
        if not user:
            throttle.failed(key)
            log.warning("Failed desktop sign-in for %s on desktop %s", email, device["id"])
            raise ApiError("The email or password is incorrect.", 401, "bad_login")
        if user["company_detail_id"] != device["company_detail_id"]:
            throttle.failed(key)
            raise ApiError("This login belongs to another restaurant than this computer.", 403, "other_company")
        roles = role_info(user)
        if not roles["can_report"]:
            raise ApiError("This staff account cannot use billing. Sign in with a counter or admin account.",
                           403, "forbidden")
        throttle.succeeded(key)
        return reply({"ok": True, "server_time": now(),
                      "user": {"id": user["id"], "name": user["name"], "email": email,
                               "user_type": user["user_type"], **roles}})

    # -------------------------------------------------------------- images ---

    def image_path(kind: str, record_id: int) -> Path | None:
        base = Path(cfg["uploads"]["base_dir"])
        if kind == "item":
            return base / "item_img" / f"{record_id}.jpg"
        if kind == "category":
            return base / "category_img" / f"{record_id}.jpg"
        if kind == "logo":
            return base / "logo" / f"{record_id}.png"
        return None

    def image_version(kind: str, record_id: int) -> int:
        path = image_path(kind, record_id)
        try:
            return int(path.stat().st_mtime) if path else 0
        except OSError:
            return 0

    @svc.route(f"{API}/image/<kind>/<int:record_id>")
    def image(kind, record_id):
        device = current_device()
        company_id = device["company_detail_id"]
        if kind == "logo":
            owner = record_id
        elif kind == "category":
            owner = db.fetch_value("SELECT company_detail_id AS c FROM menu_category WHERE menu_category_id = %s",
                                   (record_id,))
        elif kind == "item":
            owner = db.fetch_value(
                "SELECT MC.company_detail_id AS c FROM menu M JOIN menu_category MC "
                "ON MC.menu_category_id = M.menu_category_id WHERE M.item_id = %s", (record_id,))
        else:
            raise ApiError("Unknown image.", 404, "not_found")
        path = image_path(kind, record_id)
        if owner != company_id or not path or not path.is_file():
            raise ApiError("No such image.", 404, "not_found")
        resp = Response(path.read_bytes(), mimetype="image/png" if kind == "logo" else "image/jpeg")
        resp.headers.set("Cache-Control", "private, max-age=3600")
        return resp

    # ------------------------------------------------------------ catalog ---

    @svc.route(f"{API}/catalog")
    def catalog():
        device = current_device()
        company_id = device["company_detail_id"]
        company = company_model.get(company_id)
        categories = db.fetch_all(
            "SELECT menu_category_id AS id, menu_category_name AS name FROM menu_category "
            "WHERE company_detail_id = %s AND active = 1 ORDER BY `order`, menu_category_name", (company_id,))
        items = db.fetch_all(
            "SELECT M.item_id AS id, M.item_name AS name, M.menu_category_id AS category_id, M.rate, "
            "M.item_gst AS gst, M.veg FROM menu M JOIN menu_category MC ON MC.menu_category_id = M.menu_category_id "
            "WHERE MC.company_detail_id = %s AND M.active = 1 AND MC.active = 1 ORDER BY M.item_name", (company_id,))
        for item in items:
            item["gst"] = item["gst"] if item["gst"] is not None else Decimal("0")
        # The Generate Bill screen's menu, exactly as the web app builds it, plus photo versions.
        menu = menu_item.billing_menu(company_id)
        for cat in menu:
            cat["image_v"] = image_version("category", cat["id"])
            for item in cat["items"]:
                item["image_v"] = image_version("item", item["id"])
        has_container = db.column_exists("bill", "container_charges")
        return reply({
            "ok": True,
            "server_time": now(),
            "company": {"id": company["id"], "name": company["name"], "address_line": company["address_line"],
                        "address": company["address"], "gst_no": company["gst_no"],
                        "abbreviation": company["abbreviation"]},
            "user": {"id": device["user_id"], "name": device["user_name"], "user_type": device["user_type"],
                     **device["roles"]},
            "categories": categories,
            "items": items,
            "menu": menu,
            "logo_v": image_version("logo", company_id),
            "payment_modes": payment_model.payment_modes(company_id),
            "service_modes": payment_model.service_modes(company_id),
            "container_percent_default": bill_model.DEFAULT_CONTAINER_PERCENT,
            "has_container_column": has_container,
        })

    # -------------------------------------------------------- bill history ---

    def history_start(raw) -> date:
        earliest = now().date() - timedelta(days=int(settings["max_history_days"]))
        day = _parse_day(raw) or earliest
        return max(day, earliest)

    @svc.route(f"{API}/bills")
    def bills():
        device = current_device()
        company_id = device["company_detail_id"]
        from_day = history_start(request.args.get("from_date"))
        since = _parse_moment(request.args.get("since"))
        after_id = int(request.args.get("after_id") or 0)
        extra = ", B.container_charges" if db.column_exists("bill", "container_charges") else ", 0 AS container_charges"
        sql = (f"SELECT {bill_model.BILL_FIELDS}, B.updated{extra} FROM bill B "
               "WHERE B.company_detail_id = %s AND B.payment_mode_id <> 0 AND B.billing_date >= %s AND B.bill_id > %s")
        params: list = [company_id, from_day, after_id]
        if since:
            sql += " AND (B.updated >= %s OR B.created >= %s)"
            params += [since, since]
        rows = db.fetch_all(sql + " ORDER BY B.bill_id LIMIT %s", params + [PAGE_SIZE])
        bill_model._attach_items(rows)  # noqa: SLF001 - same item loading as the web app
        if rows:
            part_payment.ensure_schema()
            marks = ",".join(["%s"] * len(rows))
            parts = db.fetch_all(
                "SELECT P.bill_id, P.payment_mode_id, PM.payment_mode AS mode, P.amount FROM ks_bill_payment P "
                f"LEFT JOIN bill_payment_mode PM ON PM.payment_mode_id = P.payment_mode_id WHERE P.bill_id IN ({marks}) "
                "ORDER BY P.id", [r["id"] for r in rows])
            by_bill: dict[int, list] = {}
            for p in parts:
                by_bill.setdefault(p["bill_id"], []).append(
                    {"payment_mode_id": p["payment_mode_id"], "mode": p["mode"], "amount": p["amount"]})
            for r in rows:
                r["payments"] = by_bill.get(r["id"], [])
        return reply({"ok": True, "server_time": now(), "bills": rows,
                      "more": len(rows) == PAGE_SIZE, "last_id": rows[-1]["id"] if rows else after_id})

    @svc.route(f"{API}/bill-ids")
    def bill_ids():
        device = current_device()
        from_day = history_start(request.args.get("from_date"))
        rows = db.fetch_all(
            "SELECT bill_id FROM bill WHERE company_detail_id = %s AND payment_mode_id <> 0 AND billing_date >= %s",
            (device["company_detail_id"], from_day))
        return reply({"ok": True, "from_date": from_day, "ids": [r["bill_id"] for r in rows]})

    # -------------------------------------------------------- offline bills ---

    def save_offline_bill(device: dict, company: dict, modes: dict, data: dict) -> dict:
        company_id = device["company_detail_id"]
        uid = str(data.get("uuid") or "").lower()
        if not UUID_RE.match(uid):
            raise ValueError("bill has no valid id")
        done = db.fetch_one("SELECT bill_id, bill_no FROM ks_desktop_bill WHERE uuid = %s", (uid,))
        if done:
            return {"uuid": uid, "status": "synced", "bill_id": done["bill_id"], "bill_no": done["bill_no"],
                    "already": True}

        if not company["abbreviation"]:
            raise ValueError("the restaurant has no bill abbreviation, so bill numbers cannot be made")
        moment = _parse_moment(data.get("created"))
        server_now = now()
        if not moment:
            raise ValueError("bill time is missing")
        if moment > server_now + timedelta(days=1):
            raise ValueError(f"bill time {moment} is in the future: check the computer's date and time")
        if moment < server_now - timedelta(days=int(settings["max_history_days"])):
            raise ValueError(f"bill time {moment} is too old")
        offline_no = str(data.get("offline_no") or "")[:30]

        raw_lines = data.get("lines")
        if not isinstance(raw_lines, list) or not raw_lines:
            raise ValueError("bill has no items")
        if len(raw_lines) > billing.MAX_LINES:
            raise ValueError("bill has too many items")
        lines = []
        for entry in raw_lines:
            if not isinstance(entry, dict):
                raise ValueError("an item line is invalid")
            lines.append(billing.BillLine(
                item_id=_int(entry.get("item_id"), "item id", 1, 2_147_483_647),
                name=str(entry.get("name") or "").strip()[:bill_model.ITEM_NAME_MAX] or "Item",
                rate=_dec(entry.get("rate"), "rate", Decimal("0"), Decimal("1000000")),
                quantity=_int(entry.get("quantity"), "quantity", 1, billing.MAX_QUANTITY),
                gst_percent=_dec(entry.get("gst"), "GST %", Decimal("0"), Decimal("100")),
            ))
        ids = sorted({line.item_id for line in lines})
        marks = ",".join(["%s"] * len(ids))
        known = {r["item_id"] for r in db.fetch_all(
            f"SELECT M.item_id FROM menu M JOIN menu_category MC ON MC.menu_category_id = M.menu_category_id "
            f"WHERE MC.company_detail_id = %s AND M.item_id IN ({marks})", [company_id, *ids])}
        unknown = [i for i in ids if i not in known]
        if unknown:
            raise ValueError(f"items {unknown} do not belong to this restaurant")

        order_type = _int(data.get("order_type") or 1, "order type", 1, 3)
        service_percent = _dec(data.get("service_percent") or 0, "service charge %", Decimal("0"), Decimal("100"))
        container = data.get("container") if isinstance(data.get("container"), dict) else {}
        container_mode, container_value = None, Decimal("0")
        if order_type != 1 and container.get("enabled"):
            container_mode = container.get("mode")
            if container_mode not in ("percent", "amount"):
                raise ValueError("container charge type is invalid")
            container_value = _dec(container.get("value") or 0, "container charge", Decimal("0"),
                                   Decimal("100") if container_mode == "percent" else Decimal("100000"))
        totals = billing.calculate(lines, service_percent, container_mode, container_value)
        sent_total = _dec(data.get("grand_total"), "bill total", Decimal("0"), Decimal("100000000"))
        if sent_total != totals.grand_total:
            raise ValueError(f"bill total {sent_total} does not match the items ({totals.grand_total})")

        parts = []
        if isinstance(data.get("payments"), list) and data["payments"]:
            if len(data["payments"]) > part_payment.MAX_PARTS:
                raise ValueError("too many part payments")
            for entry in data["payments"]:
                mode = _int((entry or {}).get("payment_mode_id"), "payment mode", 1, 2_147_483_647)
                if mode not in modes:
                    raise ValueError("a part payment uses a payment mode that no longer exists")
                parts.append((mode, _dec(entry.get("amount"), "part payment", Decimal("0.01"), Decimal("100000000"))))
            if sum((a for _m, a in parts), Decimal("0")) != totals.grand_total:
                raise ValueError("the part payments do not add up to the bill total")
            by_mode: dict[int, Decimal] = {}
            for mode, amount in parts:
                by_mode[mode] = by_mode.get(mode, Decimal("0")) + amount
            payment_mode_id = max(by_mode, key=by_mode.get)
        else:
            payment_mode_id = _int(data.get("payment_mode_id"), "payment mode", 1, 2_147_483_647)
            if payment_mode_id not in modes:
                raise ValueError("the payment mode no longer exists on the server")

        # Cashier: the staff member signed in on the computer when the bill was made, if they
        # belong to this restaurant and may bill; otherwise the account that connected the computer.
        counter_no = device["user_id"]
        cashier = data.get("user_id")
        if cashier and str(cashier).isdigit() and int(cashier) != counter_no:
            staff = db.fetch_one("SELECT company_detail_id, user_type FROM aspirant_registration "
                                 "WHERE aspirant_registration_id = %s", (int(cashier),))
            if staff and staff["company_detail_id"] == company_id and staff["user_type"] in BILLING_ROLES:
                counter_no = int(cashier)

        customer_name = str(data.get("customer_name") or "").strip()[:100]
        phone = re.sub(r"[\s-]", "", str(data.get("customer_phone") or ""))
        if phone and not bill_model.PHONE_RE.match(phone):
            phone = ""
        session_year, quarter = financial_period(moment.date())
        has_container_col = db.column_exists("bill", "container_charges")
        service_cost = totals.service_cost
        if totals.container_charges and not has_container_col:
            service_cost += totals.container_charges

        with bill_model.bill_no_lock(company_id):
            bill_no = bill_model.next_bill_no(company_id, company["abbreviation"])
            columns = {
                "company_detail_id": company_id, "bill_no": bill_no,
                "cgst": str(totals.cgst), "sgst": str(totals.sgst),
                "total_quantity": str(totals.total_quantity), "total": totals.grand_total,
                "service_cost": service_cost, "billing_date": moment.date(),
                "customer_name": customer_name, "customer_mb_no": phone,
                "counter_no": counter_no, "financial_quarter": quarter, "financial_session": session_year,
                "payment_mode_id": payment_mode_id, "serving_table_id": 0, "order_placement_type": order_type,
                "active": 1, "created": moment, "updated": server_now,
            }
            if has_container_col:
                columns["container_charges"] = totals.container_charges
            names = ", ".join(f"`{c}`" for c in columns)
            with db.transaction() as cur:
                cur.execute(f"INSERT INTO bill ({names}) VALUES ({', '.join(['%s'] * len(columns))})",
                            list(columns.values()))
                bill_id = cur.lastrowid
                cur.executemany(
                    "INSERT INTO bill_detail (bill_id, item_id, item_name, rate, quantity, item_gst, created, updated) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                    [(bill_id, l.item_id, l.name, l.rate, l.quantity, l.gst_percent, moment, moment) for l in lines])
                if parts:
                    part_payment.save_for_new_bill(cur, company_id, bill_id, parts, counter_no)
                cur.execute(
                    "INSERT INTO ks_desktop_bill (uuid, device_id, company_detail_id, bill_id, bill_no, offline_no, "
                    "offline_created, synced) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                    (uid, device["id"], company_id, bill_id, bill_no, offline_no, moment, server_now))
        log.info("Offline bill %s from desktop %s saved as %s (id %s): total %s",
                 offline_no, device["id"], bill_no, bill_id, totals.grand_total)
        return {"uuid": uid, "status": "synced", "bill_id": bill_id, "bill_no": bill_no}

    @svc.route(f"{API}/bills", methods=["POST"])
    def push_bills():
        device = current_device()
        if not device["roles"]["can_bill"]:
            raise ApiError("This staff account may not make bills.", 403, "forbidden")
        incoming = body().get("bills")
        if not isinstance(incoming, list):
            raise ApiError("Send the bills as a list.")
        if len(incoming) > MAX_BILLS_PER_PUSH:
            raise ApiError(f"Send at most {MAX_BILLS_PER_PUSH} bills at a time.")
        company = company_model.get(device["company_detail_id"])
        modes = {m["id"]: m for m in payment_model.payment_modes(device["company_detail_id"])}
        results = []
        for data in incoming:
            uid = str((data or {}).get("uuid") or "") if isinstance(data, dict) else ""
            try:
                results.append(save_offline_bill(device, company, modes, data if isinstance(data, dict) else {}))
            except ValueError as exc:
                log.warning("Offline bill %s from desktop %s refused: %s", uid, device["id"], exc)
                results.append({"uuid": uid, "status": "rejected", "error": str(exc)[:300]})
            except Exception as exc:  # noqa: BLE001 - one bad bill must not stop the others
                if db.fetch_one("SELECT bill_id FROM ks_desktop_bill WHERE uuid = %s", (uid.lower(),)):
                    done = db.fetch_one("SELECT bill_id, bill_no FROM ks_desktop_bill WHERE uuid = %s", (uid.lower(),))
                    results.append({"uuid": uid, "status": "synced", **done, "already": True})
                    continue
                log.exception("Offline bill %s from desktop %s failed", uid, device["id"])
                results.append({"uuid": uid, "status": "retry",
                                "error": getattr(exc, "message", None) or "temporary server problem"})
        return reply({"ok": True, "server_time": now(), "results": results})

    return svc


# ------------------------------------------------------------------ main ---

def main() -> None:
    parser = argparse.ArgumentParser(description="KhataShop desktop sync service")
    parser.add_argument("--config", default=str(HERE / "sync_config.json"), help="settings file")
    parser.add_argument("--check", action="store_true", help="check settings and database, then exit")
    args = parser.parse_args()

    settings = load_settings(Path(args.config))
    setup_logging(settings, "INFO")
    svc = create_service(settings)

    if args.check:
        from app import db
        with svc.app_context():
            ok = True
            print(f"Web app:  {settings['webapp_dir']}")
            try:
                print(f"Database OK ({db.fetch_value('SELECT COUNT(*) AS c FROM bill', None, 0)} bills)")
            except Exception as exc:  # noqa: BLE001
                print(f"Database FAILED: {exc}")
                sys.exit(1)
            for table in ("ks_desktop_device", "ks_desktop_bill", "ks_bill_payment", "ks_company_modules"):
                found = db.fetch_value(
                    "SELECT COUNT(*) AS c FROM information_schema.tables WHERE table_schema = DATABASE() "
                    "AND table_name = %s", (table,), 0)
                print(f"Table {table}: {'OK' if found else 'MISSING'}")
                ok = ok and bool(found)
            if not ok:
                print("Run 004_desktop_sync_tables.sql (and the web app's deploy/001 file) on the database.")
                sys.exit(1)
        print(f"Ready to serve on http://{settings['host']}:{settings['port']}{API}/")
        return

    from app.core.server import serve
    log.info("KhataShop desktop sync on http://%s:%s%s/", settings["host"], settings["port"], API)
    serve(svc, host=settings["host"], port=int(settings["port"]), threads=int(settings["threads"]))


if __name__ == "__main__":
    main()

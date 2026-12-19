"""Local SQLite database of the desktop app.

Tables:
    meta            key/value: sign-in token, restaurant, last sync times, offline bill counter
    categories, items, payment_modes, service_modes
                    copy of the restaurant's menu and payment options (for offline billing)
    bills, bill_items, bill_payments
                    bills made on this computer (source 'offline') and bills copied from the
                    server (source 'server') so reports also work offline

Bill status: pending (made offline, not on the server yet) -> synced (got a real bill number),
or rejected (the server refused it; the reason is kept and shown). Server copies have status 'server'.
Money is stored as text and added up with Decimal, so nothing is lost to rounding.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import threading
import uuid as uuidlib
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS categories (id INTEGER PRIMARY KEY, name TEXT NOT NULL, sort INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, category_id INTEGER, rate TEXT NOT NULL, gst TEXT NOT NULL,
    veg INTEGER);
CREATE TABLE IF NOT EXISTS payment_modes (id INTEGER PRIMARY KEY, name TEXT NOT NULL, sort INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS service_modes (id INTEGER PRIMARY KEY, name TEXT NOT NULL, percent TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bills (
    local_id INTEGER PRIMARY KEY AUTOINCREMENT,
    uuid TEXT UNIQUE,
    server_id INTEGER UNIQUE,
    bill_no TEXT,
    offline_no TEXT,
    source TEXT NOT NULL,
    status TEXT NOT NULL,
    error TEXT,
    created TEXT NOT NULL,
    billing_date TEXT NOT NULL,
    order_type INTEGER NOT NULL DEFAULT 1,
    customer_name TEXT NOT NULL DEFAULT '',
    customer_phone TEXT NOT NULL DEFAULT '',
    payment_mode_id INTEGER,
    payment_mode TEXT,
    subtotal TEXT NOT NULL DEFAULT '0',
    cgst TEXT NOT NULL DEFAULT '0',
    sgst TEXT NOT NULL DEFAULT '0',
    service_cost TEXT NOT NULL DEFAULT '0',
    container_charges TEXT NOT NULL DEFAULT '0',
    round_off TEXT NOT NULL DEFAULT '0',
    total TEXT NOT NULL DEFAULT '0',
    total_quantity INTEGER NOT NULL DEFAULT 0,
    service_percent TEXT NOT NULL DEFAULT '0',
    container_json TEXT NOT NULL DEFAULT '{}',
    counter_name TEXT NOT NULL DEFAULT '',
    synced_at TEXT,
    attempts INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_bills_date ON bills (billing_date);
CREATE INDEX IF NOT EXISTS idx_bills_status ON bills (status);
CREATE TABLE IF NOT EXISTS bill_items (
    bill_local_id INTEGER NOT NULL, item_id INTEGER NOT NULL, name TEXT NOT NULL, rate TEXT NOT NULL,
    quantity INTEGER NOT NULL, gst TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_bill_items_bill ON bill_items (bill_local_id);
CREATE TABLE IF NOT EXISTS bill_payments (
    bill_local_id INTEGER NOT NULL, payment_mode_id INTEGER NOT NULL, mode TEXT NOT NULL, amount TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_bill_payments_bill ON bill_payments (bill_local_id);
CREATE TABLE IF NOT EXISTS local_users (
    email TEXT PRIMARY KEY, user_id INTEGER NOT NULL, name TEXT NOT NULL, user_type INTEGER,
    can_bill INTEGER NOT NULL DEFAULT 0, can_report INTEGER NOT NULL DEFAULT 0,
    salt TEXT NOT NULL, hash TEXT NOT NULL, iterations INTEGER NOT NULL, verified_at TEXT NOT NULL);
"""
# columns added after the first version (added to existing databases on start)
MIGRATIONS = [("bills", "user_id", "INTEGER")]
PBKDF2_ITERATIONS = 200_000

D0 = Decimal("0")


def _d(value) -> Decimal:
    try:
        return Decimal(str(value if value not in (None, "") else "0"))
    except Exception:  # noqa: BLE001
        return D0


def _s(value) -> str:
    return str(value if value is not None else "")


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self.db = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")  # a bill must survive a power cut
        self.db.executescript(SCHEMA)
        for table, column, kind in MIGRATIONS:
            have = {r[1] for r in self.db.execute(f"PRAGMA table_info({table})")}
            if column not in have:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")

    def close(self) -> None:
        with self._lock:
            self.db.close()

    # ------------------------------------------------------------- basics ---

    def _all(self, sql, params=()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self.db.execute(sql, params).fetchall()]

    def _one(self, sql, params=()) -> dict | None:
        with self._lock:
            row = self.db.execute(sql, params).fetchone()
            return dict(row) if row else None

    def _tx(self):
        store = self

        class _Tx:
            def __enter__(self_inner):
                store._lock.acquire()
                store.db.execute("BEGIN IMMEDIATE")
                return store.db

            def __exit__(self_inner, exc_type, exc, tb):
                try:
                    store.db.execute("COMMIT" if exc_type is None else "ROLLBACK")
                finally:
                    store._lock.release()
                return False

        return _Tx()

    # --------------------------------------------------------------- meta ---

    def get(self, key, default=None):
        row = self._one("SELECT value FROM meta WHERE key = ?", (key,))
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except ValueError:
            return default

    def set(self, key, value) -> None:
        with self._lock:
            self.db.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                            (key, json.dumps(value, default=str)))

    def delete(self, *keys) -> None:
        with self._lock:
            for key in keys:
                self.db.execute("DELETE FROM meta WHERE key = ?", (key,))

    # ------------------------------------------------------------ catalog ---

    def replace_catalog(self, data: dict) -> None:
        with self._tx() as db:
            for table in ("categories", "items", "payment_modes", "service_modes"):
                db.execute(f"DELETE FROM {table}")
            db.executemany("INSERT INTO categories (id, name, sort) VALUES (?, ?, ?)",
                           [(c["id"], c["name"], n) for n, c in enumerate(data.get("categories") or [])])
            db.executemany("INSERT INTO items (id, name, category_id, rate, gst, veg) VALUES (?, ?, ?, ?, ?, ?)",
                           [(i["id"], i["name"], i.get("category_id"), _s(i.get("rate") or 0), _s(i.get("gst") or 0),
                             i.get("veg")) for i in data.get("items") or []])
            db.executemany("INSERT INTO payment_modes (id, name, sort) VALUES (?, ?, ?)",
                           [(m["id"], m["name"], n) for n, m in enumerate(data.get("payment_modes") or [])])
            db.executemany("INSERT INTO service_modes (id, name, percent) VALUES (?, ?, ?)",
                           [(s["id"], s["name"], _s(s.get("percent") or 0)) for s in data.get("service_modes") or []])
            for key in ("company", "user", "container_percent_default", "has_container_column", "menu", "logo_v"):
                db.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                           (key, json.dumps(data.get(key), default=str)))

    def catalog(self) -> dict:
        return {
            "categories": self._all("SELECT id, name FROM categories ORDER BY sort"),
            "items": self._all("SELECT id, name, category_id, rate, gst, veg FROM items ORDER BY name COLLATE NOCASE"),
            "payment_modes": self._all("SELECT id, name FROM payment_modes ORDER BY sort"),
            "service_modes": self._all("SELECT id, name, percent FROM service_modes ORDER BY id"),
            "company": self.get("company") or {},
            "user": self.get("user") or {},
            "container_percent_default": self.get("container_percent_default", 10),
        }

    def items_by_id(self, ids) -> dict[int, dict]:
        ids = list(ids)
        if not ids:
            return {}
        marks = ",".join("?" * len(ids))
        return {r["id"]: r for r in self._all(f"SELECT id, name, rate, gst FROM items WHERE id IN ({marks})", ids)}

    def payment_mode(self, mode_id) -> dict | None:
        return self._one("SELECT id, name FROM payment_modes WHERE id = ?", (mode_id,))

    def service_mode(self, mode_id) -> dict | None:
        return self._one("SELECT id, name, percent FROM service_modes WHERE id = ?", (mode_id,))

    # ------------------------------------------------------ offline bills ---

    def add_offline_bill(self, bill: dict, lines: list, payments: list) -> dict:
        """Saves a bill made on this computer. Returns it with its temporary number."""
        with self._tx() as db:
            row = db.execute("SELECT value FROM meta WHERE key = 'offline_seq'").fetchone()
            seq = (json.loads(row["value"]) if row else 0) + 1
            db.execute("INSERT INTO meta (key, value) VALUES ('offline_seq', ?) "
                       "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (json.dumps(seq),))
            offline_no = f"OFF-{seq:04d}"
            uid = str(uuidlib.uuid4())
            cur = db.execute(
                "INSERT INTO bills (uuid, offline_no, source, status, created, billing_date, order_type, customer_name, "
                "customer_phone, payment_mode_id, payment_mode, subtotal, cgst, sgst, service_cost, container_charges, "
                "round_off, total, total_quantity, service_percent, container_json, counter_name, user_id) "
                "VALUES (?, ?, 'offline', 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (uid, offline_no, bill["created"], bill["billing_date"], bill["order_type"], bill["customer_name"],
                 bill["customer_phone"], bill["payment_mode_id"], bill["payment_mode"], _s(bill["subtotal"]),
                 _s(bill["cgst"]), _s(bill["sgst"]), _s(bill["service_cost"]), _s(bill["container_charges"]),
                 _s(bill["round_off"]), _s(bill["total"]), bill["total_quantity"], _s(bill["service_percent"]),
                 json.dumps(bill.get("container") or {}), bill.get("counter_name") or "", bill.get("user_id")),
            )
            local_id = cur.lastrowid
            db.executemany("INSERT INTO bill_items (bill_local_id, item_id, name, rate, quantity, gst) VALUES (?, ?, ?, ?, ?, ?)",
                           [(local_id, l["item_id"], l["name"], _s(l["rate"]), l["quantity"], _s(l["gst"])) for l in lines])
            db.executemany("INSERT INTO bill_payments (bill_local_id, payment_mode_id, mode, amount) VALUES (?, ?, ?, ?)",
                           [(local_id, p["payment_mode_id"], p["mode"], _s(p["amount"])) for p in payments])
        return self.get_bill(local_id)

    def pending_payloads(self, limit: int = 50) -> list[dict]:
        """Offline bills not on the server yet, in the form the sync service expects."""
        bills = self._all("SELECT * FROM bills WHERE status = 'pending' ORDER BY local_id LIMIT ?", (limit,))
        out = []
        for b in bills:
            items = self._all("SELECT item_id, name, rate, quantity, gst FROM bill_items WHERE bill_local_id = ?",
                              (b["local_id"],))
            pays = self._all("SELECT payment_mode_id, amount FROM bill_payments WHERE bill_local_id = ?", (b["local_id"],))
            out.append({
                "uuid": b["uuid"], "offline_no": b["offline_no"], "created": b["created"], "user_id": b["user_id"],
                "order_type": b["order_type"], "customer_name": b["customer_name"],
                "customer_phone": b["customer_phone"], "payment_mode_id": b["payment_mode_id"],
                "payments": pays, "service_percent": b["service_percent"],
                "container": json.loads(b["container_json"] or "{}"), "grand_total": b["total"],
                "lines": [{"item_id": i["item_id"], "name": i["name"], "rate": i["rate"], "quantity": i["quantity"],
                           "gst": i["gst"]} for i in items],
            })
        return out

    def mark_synced(self, uid: str, server_id: int, bill_no: str) -> None:
        with self._tx() as db:
            # a copy of this bill may already have come down from the server; keep only this row
            dup = db.execute("SELECT local_id FROM bills WHERE server_id = ? AND uuid IS NOT ?", (server_id, uid)).fetchone()
            if dup:
                db.execute("DELETE FROM bill_items WHERE bill_local_id = ?", (dup["local_id"],))
                db.execute("DELETE FROM bill_payments WHERE bill_local_id = ?", (dup["local_id"],))
                db.execute("DELETE FROM bills WHERE local_id = ?", (dup["local_id"],))
            db.execute("UPDATE bills SET status = 'synced', server_id = ?, bill_no = ?, error = NULL, synced_at = ? "
                       "WHERE uuid = ?", (server_id, bill_no, datetime.now().isoformat(timespec="seconds"), uid))

    def mark_failed(self, uid: str, error: str, final: bool) -> None:
        with self._lock:
            self.db.execute("UPDATE bills SET status = ?, error = ?, attempts = attempts + 1 WHERE uuid = ?",
                            ("rejected" if final else "pending", error[:300], uid))

    def retry_rejected(self, local_id: int) -> bool:
        with self._lock:
            cur = self.db.execute("UPDATE bills SET status = 'pending', error = NULL WHERE local_id = ? AND status = 'rejected'",
                                  (local_id,))
            return cur.rowcount > 0

    # ------------------------------------------------------- server copies ---

    def upsert_server_bills(self, bills: list[dict]) -> int:
        """Stores bills copied from the server. An offline bill that has synced keeps its row."""
        count = 0
        with self._tx() as db:
            for b in bills:
                server_id = int(b["id"])
                existing = db.execute("SELECT local_id, source FROM bills WHERE server_id = ?", (server_id,)).fetchone()
                items = b.get("items") or []
                payments = b.get("payments") or []
                subtotal = sum((_d(i.get("rate")) * int(i.get("quantity") or 0) for i in items), D0)
                parts = subtotal + _d(b.get("cgst")) + _d(b.get("sgst")) + _d(b.get("service_cost")) + _d(b.get("container_charges"))
                values = dict(
                    bill_no=b.get("bill_no") or "", created=str(b.get("created") or b.get("billing_date") or ""),
                    billing_date=str(b.get("billing_date") or str(b.get("created") or "")[:10]),
                    order_type=int(b.get("order_type") or 1), customer_name=b.get("customer_name") or "",
                    customer_phone=b.get("customer_mb_no") or "", payment_mode_id=b.get("payment_mode_id"),
                    payment_mode=b.get("payment_mode") or "", subtotal=_s(subtotal), cgst=_s(b.get("cgst") or 0),
                    sgst=_s(b.get("sgst") or 0), service_cost=_s(b.get("service_cost") or 0),
                    container_charges=_s(b.get("container_charges") or 0), round_off=_s(_d(b.get("total")) - parts),
                    total=_s(b.get("total") or 0), total_quantity=int(_d(b.get("total_quantity"))),
                    counter_name=b.get("counter_name") or "",
                )
                if existing:
                    local_id = existing["local_id"]
                    sets = ", ".join(f"{k} = ?" for k in values)
                    db.execute(f"UPDATE bills SET {sets} WHERE local_id = ?", [*values.values(), local_id])
                    db.execute("DELETE FROM bill_items WHERE bill_local_id = ?", (local_id,))
                    db.execute("DELETE FROM bill_payments WHERE bill_local_id = ?", (local_id,))
                else:
                    cols = ["server_id", "source", "status", *values]
                    cur = db.execute(f"INSERT INTO bills ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                                     [server_id, "server", "server", *values.values()])
                    local_id = cur.lastrowid
                db.executemany("INSERT INTO bill_items (bill_local_id, item_id, name, rate, quantity, gst) VALUES (?, ?, ?, ?, ?, ?)",
                               [(local_id, i.get("item_id") or 0, i.get("item_name") or "", _s(i.get("rate") or 0),
                                 int(i.get("quantity") or 0), _s(i.get("item_gst") or 0)) for i in items])
                db.executemany("INSERT INTO bill_payments (bill_local_id, payment_mode_id, mode, amount) VALUES (?, ?, ?, ?)",
                               [(local_id, p.get("payment_mode_id") or 0, p.get("mode") or "", _s(p.get("amount") or 0))
                                for p in payments])
                count += 1
        return count

    def prune_server_bills(self, from_date: str, server_ids) -> int:
        """Removes copies of bills that were deleted on the server (from from_date on)."""
        keep = set(int(i) for i in server_ids)
        rows = self._all("SELECT local_id, server_id FROM bills WHERE server_id IS NOT NULL AND billing_date >= ?",
                         (from_date,))
        gone = [r["local_id"] for r in rows if r["server_id"] not in keep]
        with self._tx() as db:
            for local_id in gone:
                db.execute("DELETE FROM bill_items WHERE bill_local_id = ?", (local_id,))
                db.execute("DELETE FROM bill_payments WHERE bill_local_id = ?", (local_id,))
                db.execute("DELETE FROM bills WHERE local_id = ?", (local_id,))
        return len(gone)

    def wipe(self) -> None:
        """Forgets everything (used when the computer is connected to a different restaurant)."""
        with self._tx() as db:
            for table in ("bills", "bill_items", "bill_payments", "categories", "items", "payment_modes",
                          "service_modes", "local_users"):
                db.execute(f"DELETE FROM {table}")
            db.execute("DELETE FROM meta WHERE key <> 'offline_seq'")

    # -------------------------------------------------------- staff sign-in ---

    def remember_user(self, user: dict, password: str) -> None:
        """After a sign-in the server accepted: keep a salted hash so this person can sign in offline.
        The password itself is never stored."""
        salt = secrets.token_bytes(16)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
        with self._lock:
            self.db.execute(
                "INSERT INTO local_users (email, user_id, name, user_type, can_bill, can_report, salt, hash, iterations, "
                "verified_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(email) DO UPDATE SET "
                "user_id = excluded.user_id, name = excluded.name, user_type = excluded.user_type, "
                "can_bill = excluded.can_bill, can_report = excluded.can_report, salt = excluded.salt, "
                "hash = excluded.hash, iterations = excluded.iterations, verified_at = excluded.verified_at",
                (user["email"].lower(), user["id"], user.get("name") or user["email"], user.get("user_type"),
                 int(bool(user.get("can_bill"))), int(bool(user.get("can_report"))), salt.hex(), digest.hex(),
                 PBKDF2_ITERATIONS, datetime.now().isoformat(timespec="seconds")))

    def forget_user(self, email: str) -> None:
        with self._lock:
            self.db.execute("DELETE FROM local_users WHERE email = ?", (email.lower(),))

    def check_local_user(self, email: str, password: str, max_days: int) -> tuple[dict | None, str]:
        """Offline sign-in. Returns (user, "") or (None, reason)."""
        row = self._one("SELECT * FROM local_users WHERE email = ?", (email.lower(),))
        if not row:
            return None, ("This login has not been used on this computer while online. Connect to the internet "
                          "and sign in once, then it also works offline.")
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(row["salt"]), row["iterations"])
        if not secrets.compare_digest(digest.hex(), row["hash"]):
            return None, "The email or password is incorrect."
        try:
            age = datetime.now() - datetime.fromisoformat(row["verified_at"])
        except ValueError:
            age = None
        if age is None or age.days > max_days:
            return None, (f"This login was last checked online more than {max_days} days ago. "
                          "Connect to the internet and sign in once.")
        return {"id": row["user_id"], "name": row["name"], "email": row["email"], "user_type": row["user_type"],
                "can_bill": bool(row["can_bill"]), "can_report": bool(row["can_report"])}, ""

    def local_user_count(self) -> int:
        return self._one("SELECT COUNT(*) AS n FROM local_users")["n"]

    def next_offline_no(self) -> str:
        return f"OFF-{int(self.get('offline_seq', 0) or 0) + 1:04d}"

    # ------------------------------------------------------------ reading ---

    def counts(self) -> dict:
        row = self._one("SELECT SUM(status = 'pending') AS pending, SUM(status = 'rejected') AS rejected, "
                        "COUNT(*) AS total FROM bills")
        return {k: int(row[k] or 0) for k in ("pending", "rejected", "total")}

    def _where(self, filters: dict):
        sql, params = " FROM bills B WHERE 1 = 1", []
        if filters.get("from"):
            sql += " AND B.billing_date >= ?"
            params.append(filters["from"])
        if filters.get("to"):
            sql += " AND B.billing_date <= ?"
            params.append(filters["to"])
        status = filters.get("status")
        if status == "pending":
            sql += " AND B.status IN ('pending', 'rejected')"
        elif status == "offline":
            sql += " AND B.source = 'offline'"
        q = (filters.get("q") or "").strip()
        if q:
            like = f"%{q}%"
            sql += (" AND (B.bill_no LIKE ? OR B.offline_no LIKE ? OR B.customer_name LIKE ? OR B.customer_phone LIKE ?"
                    " OR B.local_id IN (SELECT bill_local_id FROM bill_items WHERE name LIKE ?))")
            params += [like, like, like, like, like]
        return sql, params

    def list_bills(self, filters: dict, limit: int = 100, offset: int = 0) -> dict:
        where, params = self._where(filters)
        rows = self._all(f"SELECT B.local_id, B.bill_no, B.offline_no, B.source, B.status, B.error, B.created, "
                         f"B.billing_date, B.customer_name, B.customer_phone, B.payment_mode, B.total, B.total_quantity, "
                         f"B.order_type {where} ORDER BY B.created DESC, B.local_id DESC LIMIT ? OFFSET ?",
                         params + [limit, offset])
        total = self._one(f"SELECT COUNT(*) AS n {where}", params)["n"]
        self._attach_payment_labels(rows)
        return {"bills": rows, "count": total}

    def _attach_payment_labels(self, rows: list[dict]) -> None:
        ids = [r["local_id"] for r in rows]
        if not ids:
            return
        marks = ",".join("?" * len(ids))
        parts = defaultdict(list)
        for p in self._all(f"SELECT bill_local_id, mode, amount FROM bill_payments WHERE bill_local_id IN ({marks})", ids):
            parts[p["bill_local_id"]].append(p)
        for r in rows:
            if parts.get(r["local_id"]):
                r["payment_mode"] = " + ".join(f"{p['mode']} {_d(p['amount']):.2f}" for p in parts[r["local_id"]])

    def get_bill(self, local_id: int) -> dict | None:
        bill = self._one("SELECT * FROM bills WHERE local_id = ?", (local_id,))
        if not bill:
            return None
        bill["items"] = self._all("SELECT item_id, name, rate, quantity, gst FROM bill_items WHERE bill_local_id = ?",
                                  (local_id,))
        for item in bill["items"]:
            item["amount"] = str(_d(item["rate"]) * item["quantity"])
        bill["payments"] = self._all("SELECT payment_mode_id, mode, amount FROM bill_payments WHERE bill_local_id = ?",
                                     (local_id,))
        bill["container"] = json.loads(bill.pop("container_json") or "{}")
        return bill

    def report(self, date_from: str, date_to: str) -> dict:
        bills = self._all("SELECT local_id, billing_date, status, payment_mode, total, cgst, sgst, service_cost, "
                          "container_charges, subtotal, total_quantity FROM bills WHERE billing_date BETWEEN ? AND ?",
                          (date_from, date_to))
        ids = [b["local_id"] for b in bills]
        parts = defaultdict(list)
        items = defaultdict(lambda: {"quantity": 0, "amount": D0})
        if ids:
            for chunk in range(0, len(ids), 900):
                part_ids = ids[chunk:chunk + 900]
                marks = ",".join("?" * len(part_ids))
                for p in self._all(f"SELECT bill_local_id, mode, amount FROM bill_payments WHERE bill_local_id IN ({marks})",
                                   part_ids):
                    parts[p["bill_local_id"]].append(p)
                for i in self._all(f"SELECT name, rate, quantity FROM bill_items WHERE bill_local_id IN ({marks})", part_ids):
                    entry = items[i["name"]]
                    entry["quantity"] += int(i["quantity"])
                    entry["amount"] += _d(i["rate"]) * int(i["quantity"])

        summary = {"bills": 0, "total": D0, "subtotal": D0, "cgst": D0, "sgst": D0, "service": D0, "container": D0,
                   "quantity": 0, "pending": 0}
        by_mode = defaultdict(lambda: {"bills": 0, "amount": D0})
        by_day = defaultdict(lambda: {"bills": 0, "subtotal": D0, "gst": D0, "total": D0})
        for b in bills:
            total = _d(b["total"])
            summary["bills"] += 1
            summary["total"] += total
            summary["subtotal"] += _d(b["subtotal"])
            summary["cgst"] += _d(b["cgst"])
            summary["sgst"] += _d(b["sgst"])
            summary["service"] += _d(b["service_cost"])
            summary["container"] += _d(b["container_charges"])
            summary["quantity"] += int(b["total_quantity"] or 0)
            if b["status"] in ("pending", "rejected"):
                summary["pending"] += 1
            if parts.get(b["local_id"]):
                for p in parts[b["local_id"]]:
                    by_mode[p["mode"]]["bills"] += 1
                    by_mode[p["mode"]]["amount"] += _d(p["amount"])
            else:
                mode = b["payment_mode"] or "Other"
                by_mode[mode]["bills"] += 1
                by_mode[mode]["amount"] += total
            day = by_day[b["billing_date"]]
            day["bills"] += 1
            day["subtotal"] += _d(b["subtotal"])
            day["gst"] += _d(b["cgst"]) + _d(b["sgst"])
            day["total"] += total

        def money(d: dict) -> dict:
            return {k: (f"{v:.2f}" if isinstance(v, Decimal) else v) for k, v in d.items()}

        return {
            "from": date_from, "to": date_to,
            "summary": money(summary),
            "payment_modes": [money({"mode": k, **v}) for k, v in sorted(by_mode.items(), key=lambda kv: -kv[1]["amount"])],
            "days": [money({"date": k, **v}) for k, v in sorted(by_day.items())],
            "items": [money({"name": k, **v}) for k, v in sorted(items.items(), key=lambda kv: -kv[1]["amount"])],
        }

    def export_rows(self, filters: dict) -> list[dict]:
        where, params = self._where(filters)
        rows = self._all(f"SELECT B.* {where} ORDER BY B.billing_date, B.created, B.local_id", params)
        self._attach_payment_labels(rows)
        return rows


def today_iso() -> str:
    return date.today().isoformat()

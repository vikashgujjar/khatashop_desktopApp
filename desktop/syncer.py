"""Talks to the KhataShop desktop sync service on the server, and keeps the local copy up to date.

A background thread checks the connection every few seconds. While online it:
  * sends bills made offline (they get their real bill number),
  * refreshes the menu and payment options (every few minutes),
  * copies new and changed bills for the offline reports, and drops ones deleted on the server.
"""
from __future__ import annotations

import json
import logging
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

from .settings import VERSION, Settings, data_dir, normalise_url
from .store import Store

log = logging.getLogger("khatashop.desktop.sync")

import http.client  # noqa: E402
import re  # noqa: E402


# ------------------------------------------------------------------ https ---
# Python's own name check never lets a wildcard certificate (*.khatashop.com) match a host name with an
# underscore (api_test.khatashop.com), although browsers and Windows accept it. So the certificate
# chain is still fully verified (trusted issuer, dates), and the name is then checked here, the way
# browsers do: exact name, or "*." matching exactly one leftmost label (letters, digits, - and _).

_LABEL = re.compile(r"^[a-z0-9_-]+$")


def host_matches(host: str, cert: dict) -> bool:
    host = (host or "").lower().rstrip(".")
    names = [value.lower().rstrip(".") for kind, value in cert.get("subjectAltName", ()) if kind == "DNS"]
    if not names:   # very old certificates: the common name
        names = [value.lower() for rdn in cert.get("subject", ()) for key, value in rdn if key == "commonName"]
    for name in names:
        if name == host:
            return True
        if name.startswith("*.") and "." in host:
            first, rest = host.split(".", 1)
            if rest == name[2:] and _LABEL.match(first) and rest.count(".") >= 1:
                return True
    return False


class _CheckedHTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        super().connect()
        cert = self.sock.getpeercert()
        if not cert or not host_matches(self.host, cert):
            self.sock.close()
            raise ssl.SSLCertVerificationError(f"certificate is not valid for '{self.host}'")


class _CheckedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_CheckedHTTPSConnection, req, context=self._context)


def _ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()   # trusted issuers, dates: verified as usual
    ctx.check_hostname = False           # the name is checked by _CheckedHTTPSConnection instead
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


_OPENER = urllib.request.build_opener(_CheckedHTTPSHandler(context=_ssl_context()))


def open_url(req, timeout: float):
    """urllib.request.urlopen() with the name check above. Plain http (a local test server) works too."""
    return _OPENER.open(req, timeout=timeout)


CATALOG_EVERY = 5 * 60
BILLS_EVERY = 2 * 60
RECONCILE_EVERY = 6 * 60 * 60


def image_file(kind: str, record_id: int):
    """Where a copied menu photo / logo is kept."""
    return data_dir() / "images" / kind / f"{int(record_id)}.{'png' if kind == 'logo' else 'jpg'}"


class Offline(Exception):
    """The server could not be reached."""


class SyncError(Exception):
    def __init__(self, message: str, code: str = "error", status: int = 0):
        super().__init__(message)
        self.message, self.code, self.status = message, code, status


class SyncClient:
    def __init__(self, settings: Settings, store: Store):
        self.settings = settings
        self.store = store
        self._ssl = ssl.create_default_context()

    # ---------------------------------------------------------------- http ---

    def request(self, method: str, path: str, data=None, params=None, timeout: float = 20, base: str | None = None,
                auth: bool = True) -> dict:
        base = base or self.settings.sync_url
        if not base:
            raise SyncError("The server address is not set.", "setup")
        url = base + path + ("?" + urllib.parse.urlencode(params) if params else "")
        headers = {"Accept": "application/json", "User-Agent": f"KhataShop-Desktop/{VERSION}"}
        body = None
        if data is not None:
            body = json.dumps(data, default=str).encode("utf-8")
            headers["Content-Type"] = "application/json"
        token = self.store.get("token") if auth else None
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with open_url(req, timeout=timeout) as resp:
                raw = resp.read()
                status = resp.status
        except urllib.error.HTTPError as exc:
            raw, status = exc.read(), exc.code
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, ssl.SSLError, OSError) as exc:
            raise Offline(str(getattr(exc, "reason", exc))) from exc
        if status >= 500 and status != 500:
            # 502-504 and Cloudflare's 520-526: the server cannot be reached right now; offline bills wait
            raise Offline(f"server answered {status}")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except ValueError:
            if status >= 500:
                raise Offline(f"server answered {status}")
            raise SyncError(f"The server sent an unexpected answer ({status}). Check the server address.", "bad_answer", status)
        if status >= 400 or not payload.get("ok", False):
            code = payload.get("code") or "error"
            if code == "signed_out":
                self.store.set("signed_out", True)
            raise SyncError(payload.get("error") or f"Server error {status}", code, status)
        return payload

    # ------------------------------------------------------------- actions ---

    def ping(self, timeout: float = 5) -> dict:
        return self.request("GET", "/ping", timeout=timeout, auth=False)

    def login(self, server_url: str, email: str, password: str, device_name: str, sync_url: str = "") -> dict:
        server_url = normalise_url(server_url)
        if not server_url:
            raise SyncError("Enter the KhataShop web address.")
        base = normalise_url(sync_url) or server_url + "/desktop/v1"
        result = self.request("POST", "/login", {"email": email, "password": password, "device_name": device_name},
                              base=base, auth=False)
        old_company = (self.store.get("company") or {}).get("id")
        if old_company and old_company != result["company"]["id"]:
            if self.store.counts()["pending"]:
                try:
                    self.request("POST", "/logout", base=base, auth=False)
                except Exception:  # noqa: BLE001
                    pass
                raise SyncError("This computer still has offline bills of another restaurant that are not on the "
                                "server yet. Sign in to that restaurant first so they can be sent.", "other_company")
            self.store.wipe()
        self.settings.update(server_url=server_url, sync_url=normalise_url(sync_url))
        self.store.set("token", result["token"])
        self.store.set("device_id", result["device_id"])
        self.store.set("company", result["company"])
        self.store.set("user", result["user"])
        self.store.delete("signed_out", "bills_since")
        result["user"]["email"] = email.lower()
        return result

    def verify(self, email: str, password: str) -> dict:
        """Checks a staff sign-in with the server. Returns the user (with email)."""
        result = self.request("POST", "/verify", {"email": email, "password": password}, timeout=15)
        return {**result["user"], "email": email.lower()}

    def logout(self) -> None:
        try:
            self.request("POST", "/logout", timeout=8)
        except (Offline, SyncError):
            pass
        self.store.delete("token", "signed_out")

    def pull_catalog(self, images: bool = True) -> None:
        data = self.request("GET", "/catalog")
        self.store.replace_catalog(data)
        self.store.set("catalog_at", datetime.now().isoformat(timespec="seconds"))
        if not images:
            return
        try:
            self.pull_images(data)
        except Offline:
            raise
        except Exception:  # noqa: BLE001 - photos are optional
            log.warning("Could not copy menu photos", exc_info=True)

    def pull_images(self, data: dict, limit: int = 400) -> int:
        """Copies changed menu photos and the logo, so offline billing looks the same."""
        wanted = []
        for cat in data.get("menu") or []:
            if cat.get("image_v"):
                wanted.append(("category", cat["id"], cat["image_v"]))
            for item in cat.get("items") or []:
                if item.get("image_v"):
                    wanted.append(("item", item["id"], item["image_v"]))
        company_id = (data.get("company") or {}).get("id")
        if data.get("logo_v") and company_id:
            wanted.append(("logo", company_id, data["logo_v"]))
        have = self.store.get("image_versions") or {}
        done = 0
        for kind, record_id, version in wanted:
            key = f"{kind}:{record_id}"
            path = image_file(kind, record_id)
            if have.get(key) == version and path.is_file():
                continue
            if done >= limit:
                break
            try:
                raw = self.fetch_bytes(f"/image/{kind}/{record_id}")
            except SyncError:
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(raw)
            tmp.replace(path)
            have[key] = version
            done += 1
            if done % 50 == 0:
                self.store.set("image_versions", have)
        self.store.set("image_versions", have)
        return done

    def fetch_bytes(self, path: str, timeout: float = 30) -> bytes:
        headers = {"User-Agent": f"KhataShop-Desktop/{VERSION}", "Authorization": f"Bearer {self.store.get('token')}"}
        req = urllib.request.Request(self.settings.sync_url + path, headers=headers)
        try:
            with open_url(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            raise SyncError(f"Server error {exc.code}", "http", exc.code) from exc
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, ssl.SSLError, OSError) as exc:
            raise Offline(str(exc)) from exc

    def push_pending(self) -> dict:
        sent = synced = rejected = 0
        for _round in range(40):
            batch = self.store.pending_payloads(limit=20)
            if not batch:
                break
            result = self.request("POST", "/bills", {"bills": batch}, timeout=60)
            progressed = False
            for r in result.get("results") or []:
                uid = r.get("uuid")
                if r.get("status") == "synced":
                    self.store.mark_synced(uid, int(r["bill_id"]), r["bill_no"])
                    synced += 1
                    progressed = True
                elif r.get("status") == "rejected":
                    self.store.mark_failed(uid, r.get("error") or "refused by the server", final=True)
                    rejected += 1
                    progressed = True
                else:
                    self.store.mark_failed(uid, r.get("error") or "temporary problem", final=False)
            sent += len(batch)
            if not progressed:
                break
        return {"sent": sent, "synced": synced, "rejected": rejected}

    def pull_bills(self) -> int:
        days = int(self.settings.get("history_days") or 400)
        from_date = (date.today() - timedelta(days=days)).isoformat()
        since = self.store.get("bills_since")  # None the first time: copy everything from from_date on
        after_id, started, count = 0, None, 0
        for _page in range(1000):
            params = {"from_date": from_date, "after_id": after_id}
            if since:
                params["since"] = since
            data = self.request("GET", "/bills", params=params, timeout=60)
            started = started or data.get("server_time")
            count += self.store.upsert_server_bills(data.get("bills") or [])
            after_id = data.get("last_id") or after_id
            if not data.get("more"):
                break
        if started:
            moment = datetime.fromisoformat(str(started)) - timedelta(minutes=5)
            self.store.set("bills_since", moment.isoformat(timespec="seconds"))
        self.store.set("bills_at", datetime.now().isoformat(timespec="seconds"))
        return count

    def reconcile(self) -> int:
        days = int(self.settings.get("history_days") or 400)
        from_date = (date.today() - timedelta(days=days)).isoformat()
        data = self.request("GET", "/bill-ids", params={"from_date": from_date}, timeout=60)
        removed = self.store.prune_server_bills(str(data.get("from_date") or from_date), data.get("ids") or [])
        self.store.set("reconciled_at", datetime.now().isoformat(timespec="seconds"))
        return removed


class SyncWorker(threading.Thread):
    """Checks the connection and keeps everything in sync, in the background."""

    def __init__(self, client: SyncClient, on_change=None):
        super().__init__(name="ks-sync", daemon=True)
        self.client = client
        self.on_change = on_change
        self.online: bool | None = None
        self.web_online: bool | None = None
        self.syncing = False
        self.last_error = ""
        self.last_sync = ""
        self.clock_offset = 0
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._run_lock = threading.Lock()
        self._next = {"catalog": 0.0, "bills": 0.0, "reconcile": 0.0}

    @property
    def connected(self) -> bool:
        store = self.client.store
        return bool(store.get("token")) and not store.get("signed_out")

    def trigger(self, full: bool = False) -> None:
        if full:
            self._next = {k: 0.0 for k in self._next}
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - the worker must keep running
                log.exception("Sync loop error")
            interval = max(3, int(self.client.settings.get("check_seconds") or 10))
            self._wake.wait(interval if self.online else min(interval, 5))
            self._wake.clear()

    def check_connection(self) -> bool:
        online = False
        try:
            info = self.client.ping(timeout=5)
            online = True
            server = datetime.fromisoformat(str(info.get("server_time")))
            self.clock_offset = int((datetime.now() - server).total_seconds())
        except (Offline, SyncError, ValueError, TypeError):
            online = False
        web = online or self._web_reachable()
        changed = online != self.online or web != self.web_online
        self.online, self.web_online = online, web
        if changed and self.on_change:
            try:
                self.on_change(online, web)
            except Exception:  # noqa: BLE001
                log.exception("on_change failed")
        return online

    def _web_reachable(self) -> bool:
        url = self.client.settings.server_url
        if not url:
            return False
        try:
            req = urllib.request.Request(url + "/login", method="HEAD", headers={"User-Agent": f"KhataShop-Desktop/{VERSION}"})
            with open_url(req, timeout=5):
                return True
        except urllib.error.HTTPError as exc:
            # 4xx: the web app answered. 5xx: the server (or Cloudflare in front of it: 502, 520-526) is down,
            # so the window must switch to offline billing instead of showing an error page.
            return exc.code < 500
        except Exception:  # noqa: BLE001
            return False

    def tick(self) -> None:
        if not self.client.settings.sync_url:
            return
        if not self.check_connection() or not self.connected:
            return
        self.sync_now()

    def sync_now(self, full: bool = False) -> dict:
        """Sends pending bills and refreshes what is due. Returns a short result."""
        if full:
            self._next = {k: 0.0 for k in self._next}
        with self._run_lock:
            self.syncing = True
            result = {}
            try:
                store = self.client.store
                if store.counts()["pending"]:
                    result["pushed"] = self.client.push_pending()
                now = time.monotonic()
                if now >= self._next["catalog"]:
                    self.client.pull_catalog()
                    self._next["catalog"] = now + CATALOG_EVERY
                if now >= self._next["bills"]:
                    result["bills"] = self.client.pull_bills()
                    self._next["bills"] = now + BILLS_EVERY
                if now >= self._next["reconcile"]:
                    result["removed"] = self.client.reconcile()
                    self._next["reconcile"] = now + RECONCILE_EVERY
                self.last_error = ""
                self.last_sync = datetime.now().isoformat(timespec="seconds")
                store.set("last_sync", self.last_sync)
            except Offline as exc:
                self.last_error = "No connection to the server."
                log.info("Sync stopped, offline: %s", exc)
                self.online = False
            except SyncError as exc:
                self.last_error = exc.message
                log.warning("Sync problem: %s (%s)", exc.message, exc.code)
            finally:
                self.syncing = False
            return result

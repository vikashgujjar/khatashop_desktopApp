"""KhataShop desktop app: one window, one sign-in.

  * It opens on the KhataShop sign-in page. Online, the server checks the email and password and
    the web app opens already signed in. Offline, they are checked against a salted hash kept from
    that person's last online sign-in on this computer.
  * Online, the window shows the live web app (everything works as on the web).
  * When the connection drops, it switches to offline billing (the web app's Generate Bill
    screen); bills are kept and sent when the connection is back.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import logging
import logging.handlers
import os
import sys
import threading
import time

from .localweb import LocalApp
from .printing import OVERRIDE_JS, Printing
from .settings import APP_NAME, VERSION, Settings, data_dir
from .store import Store
from .syncer import SyncClient, SyncWorker

log = logging.getLogger("khatashop.desktop")


def setup_logging(debug: bool = False) -> None:
    logs = data_dir() / "logs"
    logs.mkdir(exist_ok=True)
    handlers: list[logging.Handler] = [
        logging.handlers.RotatingFileHandler(logs / "desktop.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")]
    if sys.stderr and not getattr(sys, "frozen", False):
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.DEBUG if debug else logging.INFO, handlers=handlers,
                        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")


def message_box(text: str, title: str = APP_NAME) -> None:
    try:
        ctypes.windll.user32.MessageBoxW(None, text, title, 0x40)
    except Exception:  # noqa: BLE001 - not on Windows
        print(text)


class SingleInstance:
    """Only one copy of the app may use the local database at a time."""

    def __init__(self):
        self.handle = None

    def acquire(self) -> bool:
        path = data_dir() / "app.lock"
        self.handle = open(path, "a+")  # noqa: SIM115 - kept open while the app runs
        try:
            if os.name == "nt":
                import msvcrt
                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False


FILL_LOGIN_JS = """(function () {
  if (location.origin + location.pathname.replace(/\\/$/, '') !== %s) return 'wrong-page';
  if (document.readyState === 'loading') return 'not-ready';
  var f = document.querySelector('form[method="post"]');
  if (!f || !f.querySelector('[name="password"]')) return 'no-form';
  f.querySelector('[name="email"]').value = %s;
  f.querySelector('[name="password"]').value = %s;
  f.submit();
  return 'submitted';
})()"""


class PrintBridge:
    """What pages in the window may ask the desktop: print a bill / KOT, full screen, open the printer
    settings, sign out."""

    def __init__(self, printing, shell=None):
        self._printing = printing
        self._shell = shell

    def open_printers(self):
        log.info("Opening the printer settings")
        if self._shell:
            self._shell.show_local("#printers")
        return True

    def sign_out(self):
        """The web app's own Sign out button: signs out of the desktop too and forgets the saved sign-in."""
        if self._shell:
            self._shell.menu_sign_out()
        return True

    def print_url(self, url):
        return self._printing.print_url(str(url or ""))

    def toggle_fullscreen(self):
        """F11: full screen without the title bar, and back."""
        import webview
        log.info("F11: toggling full screen")
        if webview.windows:
            webview.windows[0].toggle_fullscreen()
        return True


# Keys on any page in the window: F11 full screen on / off, F9 printer settings.
FULLSCREEN_KEY_JS = """
(function () {
  if (window.__ksF11) return;
  window.__ksF11 = true;
  var api = function (name) {
    if (window.pywebview && window.pywebview.api && window.pywebview.api[name]) window.pywebview.api[name]();
  };
  document.addEventListener("keydown", function (e) {
    if (e.key === "F11") { e.preventDefault(); api("toggle_fullscreen"); }
    else if (e.key === "F9") { e.preventDefault(); api("open_printers"); }
  }, true);
})();
"""

# Only in the web app's pages: a "Printers" link in its menu (the window's own menu bar is hidden in
# full screen), and its Sign out button also signs out of the desktop (and forgets the saved sign-in).
WEB_APP_JS = """
(function () {
  if (window.__ksDesk) return;
  window.__ksDesk = true;
  var call = function (name) {
    if (window.pywebview && window.pywebview.api && window.pywebview.api[name]) { window.pywebview.api[name](); return true; }
    return false;
  };
  var nav = document.querySelector('.sidebar .nav');
  if (nav && !document.getElementById('ks-printers-link')) {
    var group = document.createElement('div');
    group.className = 'nav-group'; group.textContent = 'Desktop app';
    var a = document.createElement('a');
    a.id = 'ks-printers-link'; a.className = 'nav-link'; a.href = '#'; a.title = 'Printer settings (F9)';
    a.innerHTML = '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" ' +
      'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 9V2h12v7"/>' +
      '<path d="M6 18H4a2 2 0 0 1-2-2v-5a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v5a2 2 0 0 1-2 2h-2"/><rect x="6" y="14" width="12" height="8"/></svg>' +
      '<span>Printers</span>';
    a.addEventListener('click', function (e) { e.preventDefault(); call('open_printers'); });
    nav.appendChild(group); nav.appendChild(a);
  }
  document.querySelectorAll('form.signout-form').forEach(function (f) {
    f.addEventListener('submit', function (e) { if (call('sign_out')) e.preventDefault(); }, true);
  });
})();
"""


class Shell:
    """Moves the window between the web app and the desktop's own pages, and signs in to the web app."""

    def __init__(self, settings: Settings, worker: SyncWorker, local: LocalApp):
        self.settings = settings
        self.worker = worker
        self.local = local
        self.window = None
        self.printing = None
        self._pending: tuple[str, str] | None = None
        self._submitted = False
        self._relogins: list[float] = []
        self._lock = threading.Lock()

    # ------------------------------------------------------------- helpers ---

    def _url(self) -> str:
        try:
            return self.window.get_current_url() or ""
        except Exception:  # noqa: BLE001
            return ""

    def showing_online(self) -> bool:
        server = self.settings.server_url
        return bool(server) and self._url().startswith(server)

    def show_local(self, path: str = "pos") -> None:
        if self.window:
            path = path.lstrip("/")
            self.window.load_url(self.local.url + (path if path == "login" else self.local.handoff(path)))

    def alert(self, text: str) -> None:
        try:
            self.window.evaluate_js(f"setTimeout(function(){{alert({json.dumps(text)});}}, 300)")
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------- web sign-in ---

    def web_login(self, email: str, password: str, home: str | None = None) -> None:
        """Opens the web app and signs in with the email and password just checked."""
        if not self.window or not self.settings.server_url:
            return
        # Start from a clean web session, so nobody lands in the previous person's web sign-in.
        self.signed_out()
        with self._lock:
            self._pending = (email, password) if password else None
            self._submitted = False
        self.window.load_url(self.settings.server_url + "/login")
        if password:
            threading.Thread(target=self._drive_login, args=(self._pending,), daemon=True).start()

    def _drive_login(self, pending) -> None:
        """Backup for the page-loaded event: keeps trying for a while until the sign-in is sent."""
        for _ in range(40):
            time.sleep(0.5)
            with self._lock:
                if self._pending != pending:
                    return
            self._try_fill()
        with self._lock:
            if self._pending == pending:
                self._pending = None
                log.warning("Web app sign-in page did not appear; sign-in not sent")

    def _try_fill(self) -> None:
        server = self.settings.server_url
        with self._lock:
            pending = self._pending
        if not pending or not server:
            return
        url = self._url()
        if not url.startswith(server) or url[len(server):].split("?")[0].rstrip("/") != "/login":
            return
        script = FILL_LOGIN_JS % (json.dumps(server.rstrip("/") + "/login"), json.dumps(pending[0]),
                                  json.dumps(pending[1]))
        try:
            result = self.window.evaluate_js(script)
        except Exception:  # noqa: BLE001
            result = "error"
        if result == "submitted":
            with self._lock:
                if self._pending == pending:
                    self._pending, self._submitted = None, True
                    log.info("Web app sign-in sent")
                    return
        log.debug("Web app sign-in not sent yet: %s", result)

    def on_loaded(self) -> None:
        """Every page load in the window."""
        try:
            self.window.evaluate_js(FULLSCREEN_KEY_JS)
        except Exception:  # noqa: BLE001
            log.debug("Could not add the F11 key to the page", exc_info=True)
        if self.printing and self.printing.direct:
            try:  # bills and KOTs go straight to the chosen printers (no print window)
                self.window.evaluate_js(OVERRIDE_JS)
            except Exception:  # noqa: BLE001
                log.debug("Could not switch the page to direct printing", exc_info=True)
        url = self._url()
        server = self.settings.server_url
        if not server or not url.startswith(server):
            return
        try:
            self.window.evaluate_js(WEB_APP_JS)
        except Exception:  # noqa: BLE001
            log.debug("Could not add the desktop links to the web app", exc_info=True)
        path = url[len(server):].split("?")[0].rstrip("/")
        with self._lock:
            pending, submitted = self._pending, self._submitted
            if path != "/login":
                self._pending, self._submitted = None, False
        if path != "/login":
            return
        if pending:
            # The event can arrive while the previous page is still shown: the script checks that
            # it really is the web app's sign-in page, and the sign-in is used only once it is sent.
            self._try_fill()
            return
        if submitted:
            # The same page can report "loaded" more than once while the sign-in is being sent.
            # Only an error message on the page means the web app refused it.
            try:
                refused = bool(self.window.evaluate_js("!!document.querySelector('.alert-error')"))
            except Exception:  # noqa: BLE001
                refused = False
            if not refused:
                return
            with self._lock:
                self._submitted = False
            log.warning("The web app refused the automatic sign-in")
            self.local.forget_session()
            self.local.end_sessions()
            self.show_local("login")
            self.alert("The web app did not accept the sign-in. Please sign in again.")
            return
        # The web app's sign-in page without a sign-in on the way: its session ended. With "stay
        # signed in" the desktop signs in to it again by itself (at most 3 times in 2 minutes).
        user = self.local.current_user()
        now = time.monotonic()
        self._relogins = [t for t in self._relogins if now - t < 120]
        if user and user.get("password") and self.local.saved_session() and len(self._relogins) < 3:
            self._relogins.append(now)
            log.info("Web app session ended: signing in again (stay signed in)")
            threading.Thread(target=self.web_login, args=(user["email"], user["password"]), daemon=True).start()
            return
        # Otherwise the desktop signs out too: one sign-in for both.
        log.info("Web app shows its sign-in page: signing out of the desktop too")
        self.local.end_sessions()
        self.show_local("login")

    def signed_out(self) -> None:
        """The desktop sign-out also signs out of the web app (its cookies are removed)."""
        if not self.window:
            return
        try:
            self.window.clear_cookies()
        except Exception:  # noqa: BLE001
            log.warning("Could not clear the web app's cookies", exc_info=True)

    # ------------------------------------------------------------ menu ---

    def menu_online(self) -> None:
        user = self.local.current_user()
        if not user:
            self.show_local("login")
        elif self.worker.web_online:
            self.web_login(user["email"], user.get("password") or "")
        else:
            self.show_local("pos" if user.get("can_bill") else "#reports")
            self.alert("The server cannot be reached right now, so offline billing is open.")

    def menu_sign_out(self) -> None:
        log.info("Signed out (saved sign-in removed)")
        self.local.forget_session()
        self.local.end_sessions()
        self.signed_out()
        self.show_local("login")

    # ------------------------------------------------------- connection ---

    def on_connection_change(self, online: bool, web_online: bool) -> None:
        """Called by the sync worker whenever the connection changes."""
        if not self.window:
            return
        if not web_online and self.showing_online():
            user = self.local.current_user()
            log.info("Connection lost: switching to offline billing")
            if user:
                self.show_local("pos" if user.get("can_bill") else "#reports")
            else:
                self.show_local("login")


def main() -> None:
    parser = argparse.ArgumentParser(description="KhataShop desktop app")
    parser.add_argument("--browser", action="store_true", help="no app window: print the local address")
    parser.add_argument("--port", type=int, default=0, help="port of the local pages (default: any free)")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()

    setup_logging(args.debug)
    log.info("%s desktop %s starting (data in %s)", APP_NAME, VERSION, data_dir())

    lock = SingleInstance()
    if not lock.acquire():
        message_box("KhataShop is already open on this computer.")
        return

    settings = Settings()
    store = Store(data_dir() / "khatashop.db")
    client = SyncClient(settings, store)
    worker = SyncWorker(client)
    local = LocalApp(store, client, worker)
    local_url = local.start(args.port)
    log.info("Local pages on %s", local_url)

    if args.browser:
        worker.start()
        print(f"Open {local_url}login")
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            pass
        return

    import webview
    from webview.menu import Menu, MenuAction, MenuSeparator

    webview.settings["ALLOW_DOWNLOADS"] = True
    webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True

    shell = Shell(settings, worker, local)
    local.shell = shell
    worker.on_change = shell.on_connection_change
    printing = Printing(settings, lambda: [local.url, settings.server_url + "/" if settings.server_url else ""])
    shell.printing = printing
    local.printing = printing

    # Opens in full screen; F11 (or KhataShop > Full screen) switches to the maximized window and back.
    window = webview.create_window(APP_NAME, f"{local_url}login", width=1360, height=860, min_size=(980, 640),
                                   maximized=True, text_select=True, zoomable=True, js_api=PrintBridge(printing, shell))
    shell.window = window
    window.events.loaded += shell.on_loaded
    # Hidden windows that load bills / KOTs and print them straight to the chosen printers: one for
    # bills and one for KOTs, so both print at the same time on their own printers.
    for kind in ("bill", "kot"):
        printing.windows[kind] = webview.create_window(f"KhataShop printing ({kind})",
                                                       html="<!doctype html><title>print</title>", hidden=True)

    def main_closed():
        for print_window in printing.windows.values():
            try:
                print_window.destroy()
            except Exception:  # noqa: BLE001
                pass

    window.events.closed += main_closed
    menu = [
        Menu("KhataShop", [
            MenuAction("Full web app (online)", shell.menu_online),
            MenuSeparator(),
            MenuAction("Billing (works offline)", lambda: shell.show_local("pos")),
            MenuAction("Bills", lambda: shell.show_local("#bills")),
            MenuAction("Reports", lambda: shell.show_local("#reports")),
            MenuSeparator(),
            MenuAction("Sync now", lambda: worker.trigger(full=True)),
            MenuAction("Sync && Settings", lambda: shell.show_local("#sync")),
            MenuAction("Printers", lambda: shell.show_local("#printers")),
            MenuSeparator(),
            MenuAction("Full screen (F11)", lambda: window.toggle_fullscreen()),
            MenuAction("Sign out", shell.menu_sign_out),
            MenuAction("Exit", window.destroy),
        ]),
    ]

    def started():
        try:
            window.maximize()            # F11 returns to this maximized window
            window.toggle_fullscreen()   # starts in full screen (no title bar, taskbar hidden)
        except Exception:  # noqa: BLE001
            log.debug("Could not open full screen", exc_info=True)
        if not local.saved_session():
            shell.signed_out()  # no saved sign-in: start from the KhataShop sign-in, never an old web session
        worker.start()

    try:
        webview.start(started, private_mode=False, storage_path=str(data_dir() / "webview"), menu=menu,
                      debug=args.debug)
    finally:
        worker.stop()
        local.stop()
        store.close()
        log.info("Closed")


if __name__ == "__main__":
    main()

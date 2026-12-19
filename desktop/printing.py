"""Direct printing: bills and KOTs go straight to one or more printers, without the print window.

Settings (Sync & Settings → Printers), kept in settings.json under "print":
    {"mode": "dialog" | "direct",
     "printers": [{"name": "EPSON TM-T82", "bills": true, "kot": false, "copies": 1,
                   "paper": "80", "text": "normal"}, ...]}
    paper   roll width in mm: "58", "72" or "80" (the page is fitted to it and cut to the bill's length)
    text    "small", "normal" or "large" (a kitchen printer often wants large)
    layout  "portrait" or "landscape";  color  "color" or "bw" (black & white)

The print window is never shown in the app: bills and KOTs always print directly. A bill / KOT with no
printer ticked for it goes to the Windows default printer.

How it works: the web app (online) and the offline billing page both print through one function,
KS.printUrl(url). In direct mode the desktop replaces it in every page shown in the window, so the
page asks the desktop to print that url. A hidden window loads the bill / KOT page (it shares the
sign-in of the main window) and WebView2 prints it to each chosen printer (CoreWebView2.PrintAsync
with a printer name: no dialog).

Bills and KOTs each have their own hidden window and queue, so a KOT for the kitchen printer and the
bill for the counter printer print at the same time; neither waits for the other.
"""
from __future__ import annotations

import json
import logging
import queue
import threading
import time
from urllib.parse import urlsplit

log = logging.getLogger("khatashop.desktop.print")

DEFAULT = {"mode": "dialog", "printers": []}
# roll width (mm) -> printable width (mm): thermal printers cannot print the outer few mm
PAPERS = {"58": 48, "72": 64, "80": 72}
TEXT_SIZES = {"small": 0.9, "normal": 1.0, "large": 1.2}
LAYOUTS = ("portrait", "landscape")
COLORS = ("color", "bw")
MM_PER_PX = 25.4 / 96
KINDS = ("bill", "kot")
LOAD_TIMEOUT = 20
PRINT_TIMEOUT = 60

# Replaces KS.printUrl in the pages of the main window (web app and offline billing).
OVERRIDE_JS = """(function () {
  if (window.__ksDirect) return 'skip';
  window.__ksDirect = true;
  var say = function (msg, type) {
    if (window.KS && KS.toast) KS.toast(msg, type); else if (type === 'error') alert(msg);
  };
  var direct = function (url, onDone) {
    var abs = new URL(url, location.href).href;
    var done = function () { if (onDone) setTimeout(onDone, 150); };
    if (!window.pywebview || !window.pywebview.api || !window.pywebview.api.print_url) {
      say('Direct printing is not ready yet. Please try again.', 'error'); done(); return;
    }
    window.pywebview.api.print_url(abs).then(function (r) {
      if (r && r.ok) say('Printing on ' + r.printers.join(', '), 'success');
      else say((r && r.error) || 'Printing failed.', 'error');
      done();
    }, function () { say('Printing failed.', 'error'); done(); });
  };
  // Billing / table screens print through KS.printUrl
  if (window.KS && typeof KS.printUrl === 'function') KS.printUrl = direct;
  // A bill / KOT / online order opened on its own (Print button, reprint): its Print button too
  if (document.body && document.body.classList.contains('receipt-page')) {
    window.print = function () {
      var u = new URL(location.href);
      u.searchParams.delete('print');
      u.searchParams.set('embed', '1');
      direct(u.href);
    };
  }
  return 'ok';
})()"""


def installed_printers() -> tuple[list[str], str]:
    """Printer names installed in Windows, and the default one."""
    try:
        import clr  # noqa: PLC0415 - pythonnet, loaded with pywebview

        clr.AddReference("System.Drawing")
        from System.Drawing.Printing import PrinterSettings  # noqa: PLC0415

        names = [str(n) for n in PrinterSettings.InstalledPrinters]
        return names, str(PrinterSettings().PrinterName or "")
    except Exception:  # noqa: BLE001 - not on Windows / no .NET
        log.warning("Could not list printers", exc_info=True)
        return [], ""


def kind_of(url: str) -> str:
    return "kot" if "/tables/kot" in urlsplit(url).path else "bill"


class Printing:
    def __init__(self, settings, allowed_bases):
        self.settings = settings
        self.allowed_bases = allowed_bases  # callable -> list of url prefixes that may be printed
        self.windows: dict = {}             # kind -> hidden pywebview window, set by main
        self._jobs = {kind: queue.Queue() for kind in KINDS}
        for kind in KINDS:  # one worker per kind: a KOT and a bill print at the same time
            threading.Thread(target=self._run, args=(kind,), name=f"ks-print-{kind}", daemon=True).start()

    @property
    def window(self):
        return self.windows.get("bill")

    # ------------------------------------------------------------ settings ---

    def config(self) -> dict:
        cfg = self.settings.get("print") or {}
        printers = []
        for p in cfg.get("printers") or []:
            if isinstance(p, dict) and p.get("name"):
                printers.append({"name": str(p["name"]), "bills": bool(p.get("bills")), "kot": bool(p.get("kot")),
                                 "copies": max(1, min(5, int(p.get("copies") or 1))),
                                 "paper": str(p.get("paper")) if str(p.get("paper")) in PAPERS else "80",
                                 "text": p.get("text") if p.get("text") in TEXT_SIZES else "normal",
                                 "layout": p.get("layout") if p.get("layout") in LAYOUTS else "portrait",
                                 "color": p.get("color") if p.get("color") in COLORS else "color"})
        return {"mode": "direct", "printers": printers}

    def save(self, data: dict) -> dict:
        cfg = {"mode": "direct", "printers": data.get("printers") or []}
        self.settings.update(print=cfg)
        return self.config()

    @property
    def direct(self) -> bool:
        return bool(self.windows)   # always direct in the app window: no print window

    def targets(self, kind: str) -> list[dict]:
        key = "kot" if kind == "kot" else "bills"
        chosen = [p for p in self.config()["printers"] if p[key]]
        if chosen:
            return chosen
        name = installed_printers()[1]   # nothing ticked for it: the Windows default printer
        if not name:
            return []
        return [{"name": name, "copies": 1, "paper": "80", "text": "normal", "layout": "portrait", "color": "color"}]

    # ------------------------------------------------------------ printing ---

    def print_url(self, url: str, only: str | None = None, look: dict | None = None) -> dict:
        """Queues a bill / KOT page for its printers. `only` = one printer name (test print), `look` = its
        roll width / text size as chosen on screen (not yet saved)."""
        if not self.windows:
            return {"ok": False, "error": "Direct printing is only available in the desktop app window."}
        if not any(url.startswith(base) for base in self.allowed_bases() if base):
            log.warning("Refused to print %s", url)
            return {"ok": False, "error": "This page cannot be printed directly."}
        kind = kind_of(url)
        if only:
            saved = {**next((p for p in self.config()["printers"] if p["name"] == only), {}), **(look or {})}
            targets = [{"name": only, "copies": 1, "paper": saved.get("paper", "80"), "text": saved.get("text", "normal"),
                        "layout": saved.get("layout", "portrait"), "color": saved.get("color", "color")}]
        else:
            targets = self.targets(kind)
        if not targets:
            what = "KOTs" if kind == "kot" else "bills"
            return {"ok": False, "error": f"No printer for {what}: none is ticked and Windows has no default printer. "
                                          "Set it under Printers (F9)."}
        lane = kind if kind in self.windows else "bill"
        self._jobs[lane].put((url, targets))
        return {"ok": True, "printers": [t["name"] for t in targets]}

    def _run(self, kind: str) -> None:
        while True:
            url, targets = self._jobs[kind].get()
            win = self.windows.get(kind) or self.windows.get("bill")
            try:
                self._print(win, url, targets)
            except Exception:  # noqa: BLE001 - one failed print must not stop the next
                log.exception("Printing %s failed", url)

    @staticmethod
    def _js(win, script: str):
        try:
            return win.evaluate_js(script)
        except Exception:  # noqa: BLE001
            return None

    def _load(self, win, url: str) -> bool:
        win.load_url(url)
        deadline = time.monotonic() + LOAD_TIMEOUT
        while time.monotonic() < deadline:
            time.sleep(0.25)
            ready = self._js(win, "(location.href === %s) && document.readyState === 'complete' && "
                             "Array.from(document.images).every(function (i) { return i.complete; }) && "
                             "(!document.fonts || document.fonts.status === 'loaded')" % json.dumps(url))
            if ready:
                time.sleep(0.2)
                return True
        return False

    def _print(self, win, url: str, targets: list[dict]) -> None:
        if not self._load(win, url):
            log.error("Print page did not load: %s", url)
            return
        if "/login" in (self._js(win, "location.pathname") or ""):
            log.error("Print page needs a sign-in: %s", url)
            return
        for target in targets:
            size = self._fit(win, target.get("paper") or "80", target.get("text") or "normal")
            status = self._print_to(win, target["name"], int(target.get("copies") or 1), size,
                                    target.get("layout") == "landscape", target.get("color") == "bw")
            log.info("Printed %s on %s x%s: %s", urlsplit(url).path, target["name"], target.get("copies") or 1, status)

    def _fit(self, win, paper: str, text: str) -> tuple[float, float]:
        """Fits the loaded bill / KOT to the roll: its width, the text size, and a page as long as the
        longest ticket (so the printer does not feed blank paper). Returns the page (width, height) in mm."""
        roll = int(paper) if paper in PAPERS else 80
        width, zoom = PAPERS.get(paper, 72), TEXT_SIZES.get(text, 1.0)
        css = ("@page { size: %dmm auto; margin: 0; }"
               "html, body { margin: 0 !important; padding: 0 !important; background: #fff !important; }"
               ".receipt-page { padding: 0 !important; }"
               ".receipt { width: %.1fmm !important; max-width: none !important; margin: 0 auto !important;"
               " padding: 1mm 0 3mm !important; box-shadow: none !important; zoom: %.2f; }"
               ".receipt.kot + .receipt.kot { margin-top: 0 !important; }") % (roll, width / zoom, zoom)
        height_px = self._js(win, """(function () {
          var s = document.getElementById('ks-fit') || document.head.appendChild(document.createElement('style'));
          s.id = 'ks-fit'; s.textContent = %s;
          var tickets = document.querySelectorAll('.receipt');
          var h = 0;
          tickets.forEach(function (t) { h = Math.max(h, t.getBoundingClientRect().height); });
          return Math.ceil(h || document.documentElement.scrollHeight);
        })()""" % json.dumps(css))
        try:
            height = float(height_px) * MM_PER_PX + 6   # a little spare so it never spills onto a 2nd page
        except (TypeError, ValueError):
            height = 297.0
        return float(roll), max(40.0, min(height, 2000.0))

    def _print_to(self, win, printer: str, copies: int, size: tuple[float, float] = (80.0, 297.0),
                  landscape: bool = False, black_white: bool = False) -> str:
        from System import Func, Object  # noqa: PLC0415 - pythonnet

        form = win.native
        holder = {}

        def start():
            core = form.webview.CoreWebView2
            ps = core.Environment.CreatePrintSettings()
            ps.PrinterName = printer
            ps.Copies = copies
            ps.ShouldPrintHeaderAndFooter = False
            ps.ShouldPrintBackgrounds = True
            ps.MarginTop = ps.MarginBottom = ps.MarginLeft = ps.MarginRight = 0
            ps.PageWidth = size[0] / 25.4     # inches: the roll width
            ps.PageHeight = size[1] / 25.4    # inches: as long as the ticket
            try:
                from Microsoft.Web.WebView2.Core import (  # noqa: PLC0415
                    CoreWebView2PrintColorMode, CoreWebView2PrintOrientation)
                ps.Orientation = (CoreWebView2PrintOrientation.Landscape if landscape
                                  else CoreWebView2PrintOrientation.Portrait)
                ps.ColorMode = (CoreWebView2PrintColorMode.Grayscale if black_white
                                else CoreWebView2PrintColorMode.Color)
            except Exception:  # noqa: BLE001 - older WebView2: the printer's own setting
                log.debug("Layout / colour not set", exc_info=True)
            holder["task"] = core.PrintAsync(ps)
            return None

        form.Invoke(Func[Object](start))
        task = holder.get("task")
        if task is None:
            return "not started"
        if not task.Wait(PRINT_TIMEOUT * 1000):
            return "timed out"
        return str(task.Result)

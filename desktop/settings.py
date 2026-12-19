"""Where the desktop app keeps its files, and its settings (settings.json).

Everything lives in %LOCALAPPDATA%\\KhataShop (or KHATASHOP_DESKTOP_HOME if set):
    settings.json     server address
    khatashop.db      local database (menu copy, offline bills, bills for reports)
    webview/          the web app's sign-in cookies
    logs/desktop.log
"""
from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path

APP_NAME = "KhataShop"
VERSION = "1.0.0"
SYNC_PATH = "/desktop/v1"

DEFAULTS = {
    "server_url": "",     # the KhataShop web app, e.g. https://khatashop.example.com
    "sync_url": "",       # empty = server_url + /desktop/v1 (nginx sends that path to the sync service)
    "check_seconds": 10,  # how often the internet connection is checked
    "history_days": 400,  # how far back bills are copied for offline reports
    "offline_login_days": 30,  # offline sign-in works this long after the person's last online sign-in
}


def data_dir() -> Path:
    base = os.environ.get("KHATASHOP_DESKTOP_HOME")
    if base:
        path = Path(base)
    else:
        root = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        path = Path(root) / APP_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def resource_dir() -> Path:
    """Folder with the bundled ui/ files (inside the .exe when frozen)."""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent)) / "desktop"
    return Path(__file__).resolve().parent


class Settings:
    def __init__(self, path: Path | None = None):
        self.path = path or data_dir() / "settings.json"
        self._lock = threading.Lock()
        self.values = dict(DEFAULTS)
        if self.path.is_file():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8-sig"))
                if isinstance(loaded, dict):
                    self.values.update({k: v for k, v in loaded.items() if k in DEFAULTS})
            except (OSError, ValueError):
                pass

    def get(self, key):
        return self.values.get(key, DEFAULTS.get(key))

    def update(self, **changes) -> None:
        with self._lock:
            self.values.update(changes)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.values, indent=2), encoding="utf-8")
            tmp.replace(self.path)

    @property
    def server_url(self) -> str:
        return normalise_url(self.get("server_url"))

    @property
    def sync_url(self) -> str:
        custom = normalise_url(self.get("sync_url"))
        if custom:
            return custom
        return self.server_url + SYNC_PATH if self.server_url else ""


def normalise_url(value) -> str:
    url = str(value or "").strip().rstrip("/")
    if url and "://" not in url:
        url = "https://" + url
    return url

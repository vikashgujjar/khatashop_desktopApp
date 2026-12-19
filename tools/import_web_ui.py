"""Copies the KhataShop web app's look into the desktop app (run before building; build.ps1 does).

Reads the web app (it is only read, never changed) and writes desktop/ui/web/:
    static/css/app.css, static/js/{app,pos_menu,part_pay,billing}.js, static/img/*   copied as they are
    static/css/fonts.css + static/fonts/*.woff2                                       Poppins, for offline use
    pos.html          the web app's Generate Bill page, rendered by the web app's own templates,
                      with {{PLACEHOLDERS}} where the desktop fills in the menu, payment modes ...
    login.html, login_error.html   the web app's sign-in page, the same way

So the offline billing screen is the web app's screen: same markup, CSS and JavaScript.
After the web app changes, run this again and rebuild KhataShop.exe.

    python tools/import_web_ui.py [--webapp ../khatashop_python]
"""
from __future__ import annotations

import argparse
import datetime
import json
import re
import shutil
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "desktop" / "ui" / "web"
STATIC_FILES = ["css/app.css", "js/app.js", "js/pos_menu.js", "js/part_pay.js", "js/billing.js",
                "img/favicon.png", "img/kp-logo.png", "img/kp-emblem.png"]
FONT_CSS = "https://fonts.googleapis.com/css2?family=Poppins:wght@400;500;600;700;800&display=swap"
CHROME_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"


def sub_once(pattern: str, repl: str, text: str, flags=0, what: str = "") -> str:
    new, n = re.subn(pattern, lambda m: m.expand(repl), text, count=1, flags=flags)
    if n != 1:
        raise SystemExit(f"The web page changed: could not find {what or pattern!r}. Update tools/import_web_ui.py.")
    return new


def common(html: str) -> str:
    """Asset links: local fonts instead of Google, cache-busting version filled in by the desktop."""
    html = re.sub(r'\s*<link rel="preconnect"[^>]*>', "", html)
    html = sub_once(r'<link rel="stylesheet" href="https://fonts\.googleapis\.com[^"]*">',
                    '<link rel="stylesheet" href="/static/css/fonts.css?v={{VER}}">', html, what="Google font link")
    html = re.sub(r'(/static/[\w./-]+)\?v=\d+', r"\1?v={{VER}}", html)
    return html


def build_pos(app) -> str:
    from app.core import g, render_template
    with app.test_request_context("/bills/new"):
        g.user = {"id": 1, "name": "x", "email": "x@x", "user_type": 1, "role": "staff", "company_id": None,
                  "company_name": None}
        html = render_template(
            "bills/create.html", company={"name": "__COMPANY__"},
            categories=[{"id": 900001, "name": "__CATNAME__", "image": "__CATIMG__", "items": [{"id": 1}]}],
            payment_modes=[{"id": 900101, "name": "__PAY1__"}, {"id": 900102, "name": "__PAY2__"}],
            service_modes=[{"id": 900201, "name": "__SVC__", "percent": 5}],
            next_bill_no="__BILLNO__", started=datetime.datetime(2001, 2, 3, 4, 5), can_manage_payments=False,
            initial_order="dine_in")
    html = common(html)
    html = sub_once(r'<meta name="csrf-token" content="[^"]*">', '<meta name="csrf-token" content="{{KEY}}">', html,
                    what="csrf meta")
    html = sub_once(r'\s*<button type="button" class="cat" data-cat="900001".*?</button>', "{{CATEGORIES}}", html,
                    re.S, "category button")
    html = sub_once(r'\s*<button type="button" class="pay active" data-pay="900101".*?</button>'
                    r'\s*<button type="button" class="pay" data-pay="900102".*?</button>', "{{PAY_BUTTONS}}", html,
                    re.S, "payment buttons")
    html = sub_once(r'<label class="pay-row">\s*<span class="pay-label">Service</span>.*?</label>', "{{SERVICE_ROW}}",
                    html, re.S, "service row")
    html = sub_once(r'(<script type="application/json" id="menu-data">).*?(</script>)', r"\1{{MENU_JSON}}\2", html,
                    re.S, "menu data")
    html = html.replace("__COMPANY__", "{{COMPANY}}")
    html = sub_once(r"__BILLNO__", "{{BILL_NO}}", html, what="bill number")
    html = sub_once(r"03-02-2001 04:05", "{{CLOCK}}", html, what="clock")
    html = sub_once(r'data-save-url="[^"]*"', 'data-save-url="/pos/save"', html, what="save url")
    # KOT & Print (pickup / delivery to the Table View) needs the server: hidden in offline billing
    html = re.sub(r'data-kot-url="[^"]*"', 'data-kot-url=""', html)
    html = sub_once(r'data-receipt-url="[^"]*"', 'data-receipt-url="/pos/receipt/0"', html, what="receipt url")
    html = sub_once(r'data-done-url="[^"]*"', 'data-done-url="/pos"', html, what="done url")
    html = sub_once(r'<a class="icon-btn" href="[^"]*" title="Back to Table View" aria-label="Back to Table View">',
                    '<a class="icon-btn" href="/#bills" title="Bills &amp; reports" aria-label="Bills and reports">',
                    html, what="back link")
    html = sub_once(r'<img class="pos-logo" src="[^"]*"', '<img class="pos-logo" src="{{LOGO}}"', html, what="logo")
    html = sub_once(r'(<div class="pos-meta">)', r"\1{{STATUS}}", html, what="pos meta")
    html = sub_once(r"</body>", '<script src="/ui/pos_extra.js?v={{VER}}"></script>\n</body>', html, what="body end")
    return html


def build_login(app) -> tuple[str, str]:
    from app.core import render_template
    with app.test_request_context("/login"):
        html = render_template("auth/login.html", email="__EMAIL__", error="__ERROR__")
    html = common(html)
    match = re.search(r'<div class="alert alert-error"[^>]*>.*?__ERROR__.*?</div>', html, re.S)
    if not match:
        raise SystemExit("The web sign-in page changed: error message not found.")
    error_html = match.group(0).replace("__ERROR__", "{{ERROR}}")
    html = html.replace(match.group(0), "{{ERROR_BLOCK}}")
    html = sub_once(r'<meta name="csrf-token" content="[^"]*">\s*', "", html, what="csrf meta")
    html = sub_once(r'(<input type="hidden" name="_csrf" value=")[^"]*(">)', r"\1{{KEY}}\2{{EXTRA_FIELDS}}", html,
                    what="csrf field")
    html = sub_once(r'<form method="post"', '<form method="post" action="/login"', html, what="form")
    html = sub_once(r'value="__EMAIL__"', 'value="{{EMAIL}}"', html, what="email value")
    html = sub_once(r'<p class="muted">Sign in with your staff account.</p>', '<p class="muted">{{SUBTITLE}}</p>{{NOTE}}',
                    html, what="subtitle")
    html = sub_once(r'(<img src=")[^"]*(" alt="[^"]*" class="auth-logo">)', r"\1{{LOGO}}\2", html, what="auth logo")
    return html, error_html


def fetch_fonts(out_static: Path) -> bool:
    try:
        req = urllib.request.Request(FONT_CSS, headers={"User-Agent": CHROME_UA})
        css = urllib.request.urlopen(req, timeout=20).read().decode("utf-8")
    except Exception as exc:  # noqa: BLE001
        print(f"  fonts: not downloaded ({exc}); keeping the previous copy")
        return False
    fonts = out_static / "fonts"
    fonts.mkdir(parents=True, exist_ok=True)
    blocks = re.findall(r"/\*\s*([\w-]+)\s*\*/\s*(@font-face\s*{.*?})", css, re.S)
    keep = []
    for subset, block in blocks:
        if subset not in ("latin", "latin-ext"):
            continue
        url = re.search(r"url\((https://[^)]+)\)", block).group(1)
        weight = re.search(r"font-weight:\s*(\d+)", block).group(1)
        name = f"poppins-{weight}-{subset}.woff2"
        (fonts / name).write_bytes(urllib.request.urlopen(url, timeout=30).read())
        keep.append(f"/* {subset} */\n" + block.replace(url, f"/static/fonts/{name}"))
    (out_static / "css" / "fonts.css").write_text("/* Poppins (SIL Open Font License), copied for offline use */\n"
                                                 + "\n".join(keep) + "\n", encoding="utf-8")
    print(f"  fonts: {len(keep)} Poppins files")
    return True


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--webapp", default=str(ROOT.parent / "khatashop_python"))
    args = ap.parse_args()
    webapp = Path(args.webapp).resolve()
    if not (webapp / "app" / "__init__.py").is_file():
        raise SystemExit(f"Web app not found in {webapp}")
    sys.path.insert(0, str(webapp))
    from app import create_app

    app = create_app()
    static_out = OUT / "static"
    for rel in STATIC_FILES:
        target = static_out / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(webapp / "app" / "static" / rel, target)
    print(f"  copied {len(STATIC_FILES)} files from the web app")
    fetch_fonts(static_out)
    if not (static_out / "css" / "fonts.css").is_file():
        (static_out / "css" / "fonts.css").write_text("/* fonts not downloaded */\n", encoding="utf-8")

    (OUT / "pos.html").write_text(build_pos(app), encoding="utf-8")
    login, login_error = build_login(app)
    (OUT / "login.html").write_text(login, encoding="utf-8")
    (OUT / "login_error.html").write_text(login_error, encoding="utf-8")
    (OUT / "web_ui.json").write_text(json.dumps({
        "imported": datetime.datetime.now().isoformat(timespec="seconds"),
        "from": str(webapp),
    }, indent=2), encoding="utf-8")
    print(f"  wrote pos.html, login.html into {OUT}")


if __name__ == "__main__":
    main()

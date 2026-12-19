# KhataShop Desktop

A Windows app for the shop computers. It keeps billing going when the internet is off.

| Internet | What the window shows | Where data goes |
|---|---|---|
| **On** | The full KhataShop web app (every screen, same as the browser) | Straight to the server |
| **Off** | Built-in **offline billing**, **bills** and **reports** | Saved on this computer, sent automatically when the internet is back |

The web app itself is **not changed**. The desktop app talks to a small, separate
**sync service** on the server (see [sync_server/README.md](sync_server/README.md)).

## For the shop computer

1. Copy `dist\KhataShop.exe` to the computer and open it. Nothing else has to be installed
   (it uses Microsoft Edge WebView2, which comes with Windows 10 and 11).
   Windows may warn "Windows protected your PC" because the file is not signed. Click
   **More info → Run anyway**.
2. **First sign-in (internet on)** connects the computer: enter the KhataShop web address and the
   email and password of a counter or admin login. The menu (with photos), payment options and
   recent bills are copied.

**Signing in: one sign-in for everything.** The app always opens on the KhataShop sign-in page:
- **Online:** the server checks the email and password, and the web app opens already signed in.
- **Offline:** the email and password are checked on this computer. This works for any staff member of
  the restaurant who has signed in on this computer online before, within the last 30 days. Only a
  salted hash is kept, never the password itself. If a password is changed on the server, the old one
  stops working here at the next online sign-in.
- **Who can do what:** Admin, Counter Manager, Manager and Coordinator can bill. A Store Manager sees
  reports only.
- **Signing out:** use *Sign out* on the billing page or in the KhataShop menu. Signing out of the
  web app also signs out of the desktop.

**When the internet goes off**, the window switches to **Billing** by itself. It is the web app's own
Generate Bill screen, with the same layout, buttons, part payment and printed bill:
- The bill gets a temporary number like `OFF-0001`. The person signed in is recorded as the cashier.
- **Bills** lists every bill with its status. **Reports** shows totals, payment modes, day-wise
  and item-wise sales for any period (this quarter is the default), with print and Excel (CSV) export.

**When the internet is back**, offline bills are sent within seconds and get their real number
(for example `OFF-0001 → Op58`). The **Open full web app** button goes back to the web app.
The **KhataShop** menu at the top also has *Full web app*, *Offline billing*, *Sync now* and more.

Notes:
- Offline billing uses the prices from the last copy of the menu, refreshed every 5 minutes while online.
- Table service, KOT, menu changes and the other web app screens need the internet.
- Keep the computer's date and time correct. The app warns you if the clock is wrong.
- Data is kept in `%LOCALAPPDATA%\KhataShop` (local database, logs, web sign-in).
- **Sync & Settings → Sign this computer out** removes the sign-in. It warns you if bills are not sent yet.

## For developers

```
khatashop_desktop/
├── run_desktop.py          entry point (also of KhataShop.exe)
├── build.ps1               builds dist\KhataShop.exe (PyInstaller, one file)
├── tools/import_web_ui.py  copies the web app's Generate Bill + sign-in screens, CSS, JS (build.ps1 runs it)
├── desktop/
│   ├── main.py             window (pywebview / Edge WebView2), menu, web app auto sign-in, online ↔ offline
│   ├── localweb.py         local pages: sign-in, /pos billing, receipt, bills/reports (127.0.0.1 only)
│   ├── syncer.py           connection check, sending bills, copying menu and bills
│   ├── store.py            local SQLite database
│   ├── calc.py             bill totals: same rules as the web app (checked by the test)
│   ├── settings.py         file locations and settings.json
│   └── ui/                 web/ (copied from the web app), app.html/js/css (bills, reports, sync), icon
├── sync_server/            the service for the server (see its README)
└── tests/test_desktop.py   end-to-end test
```

- **Run without building:** `.venv\Scripts\python run_desktop.py`
  (options: `--offline-only`, `--debug`, `--browser` to use a normal browser instead of the app window).
- **Build:** `.\build.ps1` → `dist\KhataShop.exe`. It first copies the web app's current screens
  (`tools\import_web_ui.py`), so after changing the web app's Generate Bill page just rebuild.
- **Test:** `python tests\test_desktop.py`. It needs the local KhataShop database. It creates a temporary
  login and bills, then removes them. It checks:
  - the totals match the web app;
  - offline bills, syncing, real numbers, part payments and container charges;
  - no duplicate bills on resend; wrong totals refused;
  - reports and CSV export;
  - bills deleted on the server are removed here; a device signed out on the server is noticed.
- Use a separate data folder for testing: set `KHATASHOP_DESKTOP_HOME`.
"# khatashop_desktopApp" 
# khatashop_desktopApp

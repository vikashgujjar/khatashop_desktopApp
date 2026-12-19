# KhataShop desktop sync service (server side)

The desktop app (`KhataShop.exe`) talks to this small service to send bills made offline and to
copy the menu and bills. It runs next to the KhataShop web app, on its own port. It reads the web
app's code and `db_config.json`, but **it does not change any web app file**.

Needs Python 3.9 or newer and nothing else (no pip install).

## Install on the server (once)

1. **Upload this folder** somewhere outside `public_html`, for example `/home/angular/khatashop_sync/`
   (files: `ks_desktop_sync.py`, `004_desktop_sync_tables.sql`, `sync_config.example.json`).

2. **Add the two new tables.** This is safe to run more than once and changes nothing else.
   ```
   mysql -u <db_user> -p <database_name> < 004_desktop_sync_tables.sql
   ```

3. **Settings:** copy `sync_config.example.json` to `sync_config.json` and set `webapp_dir` to the web
   app folder:
   ```json
   {
     "webapp_dir": "/home/angular/public_html/api_test.khatashop",
     "host": "127.0.0.1",
     "port": 5001
   }
   ```

4. **Check it:**
   ```
   python3 ks_desktop_sync.py --check
   ```
   It should print `Database OK` and `OK` for the four tables.

5. **Start it:**
   ```
   python3 ks_desktop_sync.py
   ```
   To keep it running after you log out, and restart it after a reboot, use a systemd service
   (`/etc/systemd/system/khatashop-sync.service`):
   ```ini
   [Unit]
   Description=KhataShop desktop sync
   After=network.target mysql.service

   [Service]
   User=angular
   WorkingDirectory=/home/angular/khatashop_sync
   ExecStart=/usr/bin/python3 /home/angular/khatashop_sync/ks_desktop_sync.py
   Restart=always

   [Install]
   WantedBy=multi-user.target
   ```
   ```
   sudo systemctl daemon-reload && sudo systemctl enable --now khatashop-sync
   ```
   Without root access: `nohup python3 ks_desktop_sync.py > sync.out 2>&1 &`

6. **nginx:** in the web app's `server { ... }` block, add this so the desktop app can reach the
   service at the web app's own address (`https://<your address>/desktop/v1/...`), then reload nginx:
   ```nginx
   location /desktop/v1/ {
       proxy_pass http://127.0.0.1:5001;
       proxy_set_header Host $host;
       proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
       client_max_body_size 5m;
       proxy_read_timeout 120s;
   }
   ```
   Test from your PC: open `https://<your address>/desktop/v1/ping` in a browser. It should show
   `{"ok":true,"service":"khatashop-desktop-sync",...}`.

## Look after it

- **See the computers signed in:**
  `SELECT id, company_detail_id, user_id, name, active, created, last_seen FROM ks_desktop_device;`
- **Sign a computer out** (for example a stolen laptop): `UPDATE ks_desktop_device SET active = 0 WHERE id = <id>;`
- **Bills that came from the desktop:** `SELECT * FROM ks_desktop_bill ORDER BY synced DESC;`
  (`offline_no` is the temporary number printed on the slip; `bill_no` is the real number.)
- **Log:** `logs/desktop_sync.log` in this folder.
- **Update the web app:** restart this service too, because it uses the web app's code.

## What it accepts

- Only staff who may bill in the web app (Admin, Counter Manager, Manager, Coordinator), and only
  when the restaurant's Billing module is on. A Store Manager can sign in to view reports only.
- An offline bill gets the restaurant's next bill number when it arrives, keeps the time it was made,
  and keeps the prices that were on the printed bill. The total is recalculated with the web app's own
  code; a bill whose total does not match, or with items of another restaurant, is refused, and the
  desktop shows why.
- A bill is never saved twice, even if the connection drops while it is being sent.

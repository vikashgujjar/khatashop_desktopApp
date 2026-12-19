/* KhataShop desktop: bills, reports and sync screens (billing itself is /pos, the web app's screen). */
(function () {
  "use strict";

  var KEY = document.querySelector('meta[name="ks-key"]').content;
  var $ = function (sel, root) { return (root || document).querySelector(sel); };
  var $$ = function (sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); };
  var state = null;
  var ORDER_TYPES = { 1: "Dine-in", 2: "Pickup", 3: "Delivery" };

  // ------------------------------------------------------------------ helpers
  function esc(v) {
    return String(v == null ? "" : v).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  var fmt = new Intl.NumberFormat("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  function money(v) { var n = Number(v || 0); return fmt.format(Math.abs(n) < 0.005 ? 0 : n); }
  function pad(n) { return (n < 10 ? "0" : "") + n; }
  function iso(d) { return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()); }
  function showDate(s) { if (!s) return ""; var p = String(s).slice(0, 10).split("-"); return p[2] + "-" + p[1] + "-" + p[0]; }
  function showTime(s) {
    if (!s || String(s).length < 16) return "";
    var h = Number(String(s).slice(11, 13)), m = String(s).slice(14, 16);
    return pad(h % 12 || 12) + ":" + m + " " + (h < 12 ? "AM" : "PM");
  }
  function ago(s) {
    if (!s) return "never";
    var t = new Date(String(s).replace(" ", "T")), sec = Math.round((Date.now() - t.getTime()) / 1000);
    if (isNaN(sec)) return s;
    if (sec < 60) return "just now";
    if (sec < 3600) return Math.round(sec / 60) + " min ago";
    if (sec < 86400) return Math.round(sec / 3600) + " h ago";
    return showDate(s) + " " + showTime(s);
  }

  function api(path, opts) {
    opts = opts || {};
    var init = { method: opts.method || "GET", headers: { "X-KS-Key": KEY }, credentials: "same-origin" };
    if (opts.body !== undefined) {
      init.method = opts.method || "POST";
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(opts.body);
    }
    return fetch("/api/" + path, init).then(function (r) {
      if (r.status === 401) { location.href = "/login"; throw new Error("Please sign in."); }
      return r.json().catch(function () { return { ok: false, error: "Unexpected answer (" + r.status + ")." }; });
    }).then(function (data) {
      if (!data.ok) { var e = new Error(data.error || "Something went wrong."); e.code = data.code; throw e; }
      return data;
    });
  }

  var toastTimer;
  function toast(msg) {
    var t = $("#toast"); t.textContent = msg; t.hidden = false;
    clearTimeout(toastTimer); toastTimer = setTimeout(function () { t.hidden = true; }, 2600);
  }
  function showError(el, msg) { el.textContent = msg || ""; el.hidden = !msg; }

  // ------------------------------------------------------------- date ranges
  function quarterStart(d) {
    var m = d.getMonth();
    var start = m >= 3 ? 3 + Math.floor((m - 3) / 3) * 3 : 0;
    return new Date(d.getFullYear(), start, 1);
  }
  function addMonths(d, n) { return new Date(d.getFullYear(), d.getMonth() + n, 1); }
  function lastDay(d) { return new Date(d.getFullYear(), d.getMonth() + 1, 0); }
  var PRESETS = [
    ["today", "Today"], ["yesterday", "Yesterday"], ["this_month", "This month"], ["last_month", "Last month"],
    ["this_quarter", "This quarter"], ["last_quarter", "Last quarter"], ["this_fy", "This financial year"],
    ["last_fy", "Last financial year"], ["custom", "Custom dates"]
  ];
  function presetRange(key) {
    var now = new Date(), today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
    var fyStart = new Date(now.getMonth() >= 3 ? now.getFullYear() : now.getFullYear() - 1, 3, 1);
    switch (key) {
      case "today": return [today, today];
      case "yesterday": var y = new Date(today); y.setDate(y.getDate() - 1); return [y, y];
      case "this_month": return [new Date(today.getFullYear(), today.getMonth(), 1), today];
      case "last_month": var lm = addMonths(today, -1); return [lm, lastDay(lm)];
      case "this_quarter": return [quarterStart(today), today];
      case "last_quarter": var qs = addMonths(quarterStart(today), -3); return [qs, lastDay(addMonths(qs, 2))];
      case "this_fy": return [fyStart, today];
      case "last_fy": var ls = new Date(fyStart.getFullYear() - 1, 3, 1); return [ls, new Date(fyStart.getFullYear(), 2, 31)];
    }
    return null;
  }
  var ranges = {};
  function setupRange(name, onChange, initial) {
    var box = $('.range[data-range="' + name + '"]');
    box.innerHTML = '<select aria-label="Period">' + PRESETS.map(function (p) {
      return '<option value="' + p[0] + '">' + p[1] + "</option>";
    }).join("") + '</select><input type="date" aria-label="From"><span class="muted">to</span><input type="date" aria-label="To">';
    var sel = $("select", box), inputs = $$("input", box), sep = $("span", box);
    var r = ranges[name] = { from: "", to: "" };
    function fromPreset() {
      var custom = sel.value === "custom";
      inputs.forEach(function (i) { i.hidden = !custom; }); sep.hidden = !custom;
      if (!custom) { var pr = presetRange(sel.value); r.from = iso(pr[0]); r.to = iso(pr[1]); inputs[0].value = r.from; inputs[1].value = r.to; }
      onChange();
    }
    sel.value = initial; sel.addEventListener("change", fromPreset);
    inputs.forEach(function (i) {
      i.addEventListener("change", function () {
        r.from = inputs[0].value; r.to = inputs[1].value;
        if (r.from && r.to && r.from <= r.to) onChange();
      });
    });
    fromPreset();
  }

  // ------------------------------------------------------------------- state
  function refreshState() {
    return api("state").then(function (s) { state = s; renderState(); return s; }, function () {});
  }

  function renderState() {
    var s = state;
    $("#company-name").textContent = (s.company && s.company.name) || "KhataShop";
    $("#user-name").textContent = s.user && s.user.name ? s.user.name : "";
    $("#tab-pos").hidden = !(s.user && s.user.can_bill);
    var pill = $("#status-pill");
    var pending = s.counts.pending, rejected = s.counts.rejected;
    pill.className = "pill " + (!s.checked ? "" : s.syncing ? "syncing" : s.online ? "online" : "offline");
    pill.textContent = !s.checked ? "Checking…" : s.syncing ? "Syncing…" : (s.online ? "Online" : "Offline") +
      (pending ? " · " + pending + " to send" : "");
    $("#open-online").hidden = !(s.has_shell && s.web_online);

    var banner = $("#banner"), msg = "", ok = false;
    if (s.checked && !s.online) {
      msg = "No connection to the server: working offline. Bills are saved on this computer and sent automatically when the internet is back.";
    } else if (s.online && pending) {
      msg = "Online. Sending " + pending + " offline bill(s) to the server…"; ok = true;
    } else if (rejected) {
      msg = rejected + " offline bill(s) were refused by the server. Open Bills → “Not on server yet” to see why.";
    } else if (s.online && Math.abs(s.clock_offset) > 600) {
      msg = "This computer's clock is " + Math.round(Math.abs(s.clock_offset) / 60) + " minutes " +
        (s.clock_offset > 0 ? "ahead of" : "behind") + " the server. Correct it in Windows settings, so bill times are right.";
    } else if (s.signed_out) {
      msg = "This computer was signed out on the server. Sign out here and sign in again to connect it.";
    }
    banner.textContent = msg; banner.hidden = !msg; banner.className = "banner no-print" + (ok ? " ok" : "");
    if (currentView === "sync") renderSync();
  }

  // ------------------------------------------------------------------ router
  var currentView = null;
  function route() {
    var view = (location.hash || "#bills").slice(1).split("/")[0];
    if (["bills", "reports", "sync", "printers"].indexOf(view) < 0) view = "bills";
    currentView = view;
    $$(".view").forEach(function (v) { v.hidden = v.id !== "view-" + view; });
    $$("#tabs a").forEach(function (a) { a.classList.toggle("on", a.dataset.view === view); });
    if (view === "bills") loadBills(1);
    if (view === "reports") loadReport();
    if (view === "sync") renderSync();
    if (view === "printers") loadPrinters();
  }
  window.addEventListener("hashchange", route);

  // ---------------------------------------------------------------- printers
  function loadPrinters() {
    showError($("#printers-error"), "");
    api("printers").then(function (res) {
      $("#printers-note").textContent = res.available ? "" : "Printer settings work in the KhataShop desktop app window only.";
      $("#printers-body").innerHTML = res.printers.length ? res.printers.map(function (p) {
        return '<tr data-name="' + esc(p.name) + '"><td><strong>' + esc(p.name) + "</strong>" +
          (p.default ? ' <span class="badge b-server">Windows default</span>' : "") +
          (p.installed ? "" : ' <span class="badge b-rejected">not found</span>') + "</td>" +
          '<td><input type="checkbox" data-k="bills"' + (p.bills ? " checked" : "") + ' aria-label="Bills"></td>' +
          '<td><input type="checkbox" data-k="kot"' + (p.kot ? " checked" : "") + ' aria-label="KOT"></td>' +
          '<td><input type="number" min="1" max="5" value="' + (p.copies || 1) + '" aria-label="Copies"></td>' +
          '<td>' + pick("paper", p.paper || "80", [["58", "58 mm"], ["72", "72 mm"], ["80", "80 mm"]], "Roll width") + "</td>" +
          '<td>' + pick("text", p.text || "normal", [["small", "Small"], ["normal", "Normal"], ["large", "Large"]], "Text size") + "</td>" +
          '<td>' + pick("layout", p.layout || "portrait", [["portrait", "Portrait"], ["landscape", "Landscape"]], "Layout") + "</td>" +
          '<td>' + pick("color", p.color || "color", [["color", "Color"], ["bw", "Black & white"]], "Color") + "</td>" +
          '<td><button class="btn btn-ghost" type="button" data-test>Test print</button></td></tr>';
      }).join("") : '<tr><td colspan="9" class="empty">No printers found in Windows.</td></tr>';
    }, function (err) { showError($("#printers-error"), err.message); });
  }
  function pick(key, value, options, label) {
    return '<select data-k="' + key + '" aria-label="' + label + '">' + options.map(function (o) {
      return '<option value="' + o[0] + '"' + (o[0] === String(value) ? " selected" : "") + ">" + o[1] + "</option>";
    }).join("") + "</select>";
  }
  function printerRows() {
    return $$("#printers-body tr[data-name]").map(function (tr) {
      return { name: tr.dataset.name, bills: $('[data-k="bills"]', tr).checked, kot: $('[data-k="kot"]', tr).checked,
        copies: Number($('input[type="number"]', tr).value) || 1,
        paper: $('[data-k="paper"]', tr).value, text: $('[data-k="text"]', tr).value,
        layout: $('[data-k="layout"]', tr).value, color: $('[data-k="color"]', tr).value };
    });
  }
  $("#printers-save").addEventListener("click", function () {
    showError($("#printers-error"), "");
    api("printers", { body: { printers: printerRows() } }).then(function (res) {
      var n = res.printers.length;
      toast(n ? "Saved. Bills and KOTs print directly on " + n + " printer(s)." : "Saved. Bills and KOTs print directly on the Windows default printer.");
      loadPrinters();
    }, function (err) { showError($("#printers-error"), err.message); });
  });
  $("#printers-reload").addEventListener("click", loadPrinters);
  $("#printers-body").addEventListener("click", function (e) {
    var b = e.target.closest("[data-test]"); if (!b) return;
    var tr = b.closest("tr"), name = tr.dataset.name;
    api("print-test", { body: { name: name, paper: $('[data-k="paper"]', tr).value, text: $('[data-k="text"]', tr).value,
      layout: $('[data-k="layout"]', tr).value, color: $('[data-k="color"]', tr).value } }).then(function () { toast("Test print sent to " + name + "."); },
      function (err) { toast(err.message); });
  });

  // ----------------------------------------------------------------- receipt
  var receiptBill = null;
  function openReceipt(localId) {
    api("bills/" + localId).then(function (res) {
      var b = receiptBill = res.bill;
      $("#receipt-title").textContent = "Bill " + (b.bill_no || b.offline_no) + (b.bill_no && b.offline_no ? " (was " + b.offline_no + ")" : "");
      $("#receipt-frame").src = "/pos/receipt/" + b.local_id + "?embed=1";
      var refused = b.status === "rejected";
      showError($("#receipt-error"), refused ? "Refused by the server: " + (b.error || "") : (b.status === "pending" && b.error ? "Not sent yet: " + b.error : ""));
      $("#receipt-retry").hidden = !refused;
      $("#receipt-modal").hidden = false;
    }, function (err) { toast(err.message); });
  }
  $("#receipt-print").addEventListener("click", function () {
    var dialogPrint = function () { var f = $("#receipt-frame"); if (f.contentWindow) { f.contentWindow.focus(); f.contentWindow.print(); } };
    if (!receiptBill) return dialogPrint();
    api("bills/" + receiptBill.local_id + "/print", { body: {} }).then(function (r) {
      toast("Printing on " + r.printers.join(", "));
    }, function (err) { if (err.code === "dialog") dialogPrint(); else toast(err.message); });
  });
  $("#receipt-retry").addEventListener("click", function () {
    if (!receiptBill) return;
    api("bills/" + receiptBill.local_id + "/retry", { body: {} }).then(function () {
      toast("It will be sent again."); closeModal(); refreshState(); if (currentView === "bills") loadBills(billsPage);
    }, function (err) { toast(err.message); });
  });
  function closeModal() { $("#receipt-modal").hidden = true; $("#receipt-frame").src = "about:blank"; }
  $("#receipt-modal").addEventListener("click", function (e) { if (e.target.id === "receipt-modal" || e.target.closest("[data-close]")) closeModal(); });

  // ------------------------------------------------------------------- bills
  var billsPage = 1, billsTimer;
  function billFilters() {
    var r = ranges.bills || {};
    return "from=" + encodeURIComponent(r.from || "") + "&to=" + encodeURIComponent(r.to || "") +
      "&q=" + encodeURIComponent($("#bills-q").value.trim()) + "&status=" + encodeURIComponent($("#bills-status").value);
  }
  var STATUS = { pending: ["b-pending", "Not synced"], rejected: ["b-rejected", "Refused"], synced: ["b-synced", "Synced"], server: ["b-server", "Server"] };
  function loadBills(page) {
    if (!ranges.bills) return;
    billsPage = page || 1;
    api("bills?" + billFilters() + "&page=" + billsPage).then(function (res) {
      $("#bills-count").textContent = res.count + " bill(s)";
      $("#bills-body").innerHTML = res.bills.length ? res.bills.map(function (b) {
        var no = b.bill_no ? "<strong>" + esc(b.bill_no) + "</strong>" + (b.offline_no ? '<div class="temp-no">was ' + esc(b.offline_no) + "</div>" : "")
          : "<strong>" + esc(b.offline_no) + '</strong><div class="temp-no">temporary</div>';
        var st = STATUS[b.status] || ["", b.status];
        return '<tr data-id="' + b.local_id + '"><td>' + no + "</td><td>" + showDate(b.created || b.billing_date) + '<div class="temp-no">' + showTime(b.created) +
          "</div></td><td>" + esc(b.customer_name) + (b.customer_phone ? '<div class="temp-no">' + esc(b.customer_phone) + "</div>" : "") +
          "</td><td>" + esc(ORDER_TYPES[b.order_type] || "") + "</td><td>" + esc(b.payment_mode) + '</td><td class="num">' + money(b.total) +
          '</td><td><span class="badge ' + st[0] + '"' + (b.error ? ' title="' + esc(b.error) + '"' : "") + ">" + st[1] + "</span></td></tr>";
      }).join("") : '<tr><td colspan="7" class="empty">No bills in this period.</td></tr>';
      var pages = Math.max(1, Math.ceil(res.count / res.per_page));
      $("#bills-pager").innerHTML = pages > 1 ? '<button class="btn btn-ghost" data-p="' + (billsPage - 1) + '"' + (billsPage <= 1 ? " disabled" : "") +
        '>Previous</button><span class="muted" style="align-self:center">Page ' + billsPage + " of " + pages + '</span><button class="btn btn-ghost" data-p="' +
        (billsPage + 1) + '"' + (billsPage >= pages ? " disabled" : "") + ">Next</button>" : "";
    }, function (err) { toast(err.message); });
  }
  $("#bills-body").addEventListener("click", function (e) { var tr = e.target.closest("tr[data-id]"); if (tr) openReceipt(Number(tr.dataset.id)); });
  $("#bills-pager").addEventListener("click", function (e) { var b = e.target.closest("button[data-p]"); if (b && !b.disabled) loadBills(Number(b.dataset.p)); });
  $("#bills-q").addEventListener("input", function () { clearTimeout(billsTimer); billsTimer = setTimeout(function () { loadBills(1); }, 250); });
  $("#bills-status").addEventListener("change", function () { loadBills(1); });
  $("#bills-export").addEventListener("click", function () { location.href = "/api/export.csv?" + billFilters() + "&key=" + encodeURIComponent(KEY); });

  // ----------------------------------------------------------------- reports
  var lastReport = null;
  function loadReport() {
    var r = ranges.reports; if (!r || !r.from || !r.to) return;
    api("report?from=" + r.from + "&to=" + r.to).then(function (rep) { lastReport = rep; renderReport(rep); }, function (err) { toast(err.message); });
  }
  function table(head, rows, foot) {
    return '<div class="table-wrap"><table class="table"><thead><tr>' + head.map(function (h, i) {
      return "<th" + (i ? ' class="num"' : "") + ">" + esc(h) + "</th>";
    }).join("") + "</tr></thead><tbody>" + (rows.length ? rows.map(function (r) {
      return "<tr>" + r.map(function (c, i) { return "<td" + (i ? ' class="num"' : "") + ">" + c + "</td>"; }).join("") + "</tr>";
    }).join("") : '<tr><td colspan="' + head.length + '" class="empty">Nothing in this period.</td></tr>') + "</tbody>" +
      (foot ? "<tfoot><tr>" + foot.map(function (c, i) { return "<td" + (i ? ' class="num"' : "") + ">" + c + "</td>"; }).join("") + "</tr></tfoot>" : "") +
      "</table></div>";
  }
  function renderReport(rep) {
    var s = rep.summary;
    $("#report-note").textContent = "Includes bills copied from the server (last copy: " + ago(state && state.bills_at) + ") and bills made on this computer" +
      (s.pending ? " (" + s.pending + " not on the server yet)." : ".");
    var stats = [["Bills", s.bills], ["Total sale", "₹" + money(s.total)], ["Taxable value", "₹" + money(s.subtotal)], ["CGST", "₹" + money(s.cgst)],
      ["SGST", "₹" + money(s.sgst)], ["Service + container", "₹" + money(Number(s.service) + Number(s.container))]];
    var html = '<div class="print-title print-only"><h2>' + esc((state && state.company && state.company.name) || "") + " · Sale report " + showDate(rep.from) + " to " + showDate(rep.to) + "</h2></div>";
    html += '<div class="stats">' + stats.map(function (x) { return '<div class="stat"><small>' + esc(x[0]) + "</small><b>" + esc(x[1]) + "</b></div>"; }).join("") + "</div>";
    html += '<div class="report-grid"><div class="card"><h2>By payment mode</h2>' + table(["Payment", "Bills", "Amount"], rep.payment_modes.map(function (m) {
      return [esc(m.mode), m.bills, money(m.amount)];
    })) + '</div><div class="card"><h2>Day-wise sale</h2>' + table(["Date", "Bills", "Taxable", "GST", "Total"], rep.days.map(function (d) {
      return [showDate(d.date), d.bills, money(d.subtotal), money(d.gst), money(d.total)];
    }), rep.days.length ? ["Total", s.bills, money(s.subtotal), money(Number(s.cgst) + Number(s.sgst)), money(s.total)] : null) + "</div></div>";
    html += '<div class="card"><h2>Item-wise sale</h2>' + table(["Item", "Qty", "Amount"], rep.items.map(function (i) {
      return [esc(i.name), i.quantity, money(i.amount)];
    })) + "</div>";
    $("#report-body").innerHTML = html;
  }
  $("#report-print").addEventListener("click", function () {
    if (!lastReport) return;
    $("#print-area").innerHTML = '<div class="report">' + $("#report-body").innerHTML + "</div>";
    document.body.classList.add("print-report"); window.print();
  });
  $("#report-export").addEventListener("click", function () {
    var r = ranges.reports; location.href = "/api/export.csv?from=" + r.from + "&to=" + r.to + "&key=" + encodeURIComponent(KEY);
  });

  // -------------------------------------------------------------------- sync
  function renderSync() {
    var s = state; if (!s) return;
    var rows = [
      ["Status", s.online ? "Online" : (s.checked ? "Offline" : "Checking…")],
      ["Restaurant", (s.company && s.company.name) || ""], ["Signed in", (s.user && s.user.name ? s.user.name + " (" + s.user.email + ")" : "")],
      ["Web address", s.server_url], ["Last sync", ago(s.last_sync)], ["Menu copied", ago(s.catalog_at)],
      ["Bills copied", ago(s.bills_at)], ["Bills on this computer", s.counts.total],
      ["Not on server yet", s.counts.pending + (s.counts.rejected ? " (+ " + s.counts.rejected + " refused)" : "")],
      ["App version", s.version]
    ];
    if (s.last_error) rows.push(["Last problem", s.last_error]);
    $("#sync-info").innerHTML = rows.map(function (r) { return "<div><dt>" + esc(r[0]) + "</dt><dd>" + esc(r[1]) + "</dd></div>"; }).join("");
  }
  $("#sync-now").addEventListener("click", function () {
    var btn = this; btn.disabled = true; btn.textContent = "Syncing…"; showError($("#sync-error"), "");
    api("sync", { body: {} }).then(function (s) { state = s; renderState(); toast("Everything is up to date."); },
      function (err) { showError($("#sync-error"), err.message); })
      .then(function () { btn.disabled = false; btn.textContent = "Sync now"; refreshState(); });
  });
  $("#disconnect").addEventListener("click", function () {
    if (!confirm("Disconnect this computer from the restaurant? Signing in again needs the internet.")) return;
    api("signout", { body: {} }).catch(function (err) {
      if (err.code === "pending" && confirm(err.message + "\n\nDisconnect anyway?")) return api("signout", { body: { force: true } });
      throw err;
    }).then(function (r) { if (r) location.href = "/login"; }, function (err) { toast(err.message); });
  });
  $("#sign-out-user").addEventListener("click", function () {
    fetch("/logout", { method: "POST", headers: { "X-KS-Key": KEY, Accept: "application/json" }, credentials: "same-origin" })
      .then(function () { location.href = "/login"; });
  });
  $("#open-online").addEventListener("click", function () {
    api("open-online", { body: {} }).catch(function (err) { toast(err.message); });
  });

  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape" && !$("#receipt-modal").hidden) closeModal();
  });

  // -------------------------------------------------------------------- start
  setupRange("bills", function () { if (currentView === "bills") loadBills(1); }, "this_quarter");
  setupRange("reports", function () { if (currentView === "reports") loadReport(); }, "this_quarter");
  refreshState().then(route);
  setInterval(refreshState, 3000);
})();

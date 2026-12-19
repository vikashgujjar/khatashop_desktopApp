/* Desktop additions to the web app's Generate Bill page: connection / sync status,
   "Full web app" button and sign-out. The billing itself is the web app's own billing.js. */
(function () {
  "use strict";
  var KEY = (document.querySelector('meta[name="csrf-token"]') || {}).content || "";
  var net = document.getElementById("ks-net");
  var web = document.getElementById("ks-web");
  var out = document.getElementById("ks-signout");

  var style = document.createElement("style");
  style.textContent =
    ".pos-meta .ks-net,.pos-meta .ks-web,.pos-meta .ks-user{cursor:pointer;border:0;font:inherit;text-decoration:none;white-space:nowrap}" +
    ".pos-meta .ks-net.is-online{background:var(--brand-50);color:var(--brand)}" +
    ".pos-meta .ks-net.is-offline{background:var(--red-bg);color:var(--red)}" +
    ".pos-meta .ks-web{background:var(--sun);color:#3a2c00}";
  document.head.appendChild(style);

  function api(path, opts) {
    opts = opts || {};
    return fetch(path, {
      method: opts.method || "GET",
      headers: { "X-KS-Key": KEY, Accept: "application/json", "Content-Type": "application/json" },
      body: opts.body ? JSON.stringify(opts.body) : undefined,
      credentials: "same-origin"
    }).then(function (r) {
      if (r.status === 401) { location.href = "/login"; throw new Error("signed out"); }
      return r.json();
    });
  }

  function refresh() {
    api("/api/state").then(function (s) {
      var pending = s.counts.pending + s.counts.rejected;
      net.classList.toggle("is-online", !!s.online);
      net.classList.toggle("is-offline", s.checked && !s.online);
      net.textContent = (!s.checked ? "Checking…" : s.syncing ? "Syncing…" : s.online ? "● Online" : "● Offline") +
        (pending ? " · " + pending + " to send" : "");
      net.title = s.online ? "Connected. Bills go to the server right away." :
        "No internet. Bills are saved on this computer and sent automatically when the internet is back.";
      web.hidden = !(s.has_shell && s.web_online);
    }).catch(function () { /* the next refresh will try again */ });
  }

  web.addEventListener("click", function () {
    api("/api/open-online", { method: "POST", body: {} }).then(function (r) {
      if (r && !r.ok && KS.toast) KS.toast(r.error, "error");
    });
  });
  out.addEventListener("click", function () {
    if (!confirm("Sign out?")) return;
    fetch("/logout", { method: "POST", headers: { "X-KS-Key": KEY, Accept: "application/json" }, credentials: "same-origin" })
      .then(function () { location.href = "/login"; });
  });

  refresh();
  setInterval(refresh, 4000);
})();

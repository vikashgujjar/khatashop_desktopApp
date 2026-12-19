/* Printed bill page (not embedded): Print button, and auto-print when opened with ?print=1. */
(function () {
  var btn = document.getElementById("print-now");
  if (btn) btn.addEventListener("click", function () { window.print(); });
  if (document.body.dataset.autoPrint) {
    window.addEventListener("load", function () { setTimeout(function () { window.print(); }, 150); });
  }
})();

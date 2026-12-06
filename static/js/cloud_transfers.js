// Polls the transfer endpoint while Google Drive copies are queued for this
// user (shared → receiver's StudyHub/Shared folder). Each poll processes a
// few transfers server-side; when the queue drains we reload once so the
// "in your Drive" badges appear. Included only when transfers are pending.
(function () {
  var CSRF = (document.cookie.match(/(?:^|;\s*)csrftoken=([^;]*)/) || [])[1] || "";
  var attempts = 0;
  var MAX_ATTEMPTS = 60; // ~3 minutes at 3s intervals, then stop quietly.

  function poll() {
    attempts += 1;
    fetch("/shared/transfers/process/", {
      method: "POST",
      credentials: "same-origin",
      headers: { "X-CSRFToken": CSRF },
    })
      .then(function (res) {
        return res.ok ? res.json() : null;
      })
      .then(function (data) {
        if (!data) return;
        if (!data.remaining) {
          window.location.reload();
          return;
        }
        if (attempts < MAX_ATTEMPTS) {
          setTimeout(poll, 3000);
        }
      })
      .catch(function () {
        if (attempts < MAX_ATTEMPTS) {
          setTimeout(poll, 3000);
        }
      });
  }

  setTimeout(poll, 800);
})();

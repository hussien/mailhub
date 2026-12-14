// mailhub per-account new-mail notifications (MAIL-6) and live unread badges.
// On every SSE "mail.changed" event the unread counts are fetched again; badges marked with
// [data-unread-for="<account id>"] are updated for every account, and a desktop notification
// is shown only for accounts that have notifications on, only when that account got a newer
// message than before, and only after the user granted permission from the button.
// Web accounts (Outlook on the web in the desktop window) report the site's own notifications
// as SSE "web.notification" and badge changes as "web.unread"; they use the same badges.
(() => {
  const ENDPOINT = "/ui/accounts/unread-counts";
  let last = null;            // Map account id -> {newest message id, synced} at the last fetch
  let queue = Promise.resolve();
  const seen = new WeakSet(); // one SSE message can reach several listening elements

  const canNotify = () => "Notification" in window && window.Notification.permission === "granted";

  function updateBadges(accounts) {
    for (const a of accounts || []) {
      document.querySelectorAll(`[data-unread-for="${a.id}"]`).forEach((el) => {
        el.textContent = a.unread > 0 ? String(a.unread) : "";
        el.dataset.count = String(a.unread);
      });
    }
  }

  function notify(a) {
    if (!canNotify()) return;
    const body = [a.newest_from, a.newest_subject].filter(Boolean).join(": ");
    try {
      new window.Notification(`New mail in ${a.name}`, { body, tag: `mailhub-${a.id}` });
    } catch (_) { /* some platforms only allow notifications from a service worker */ }
  }

  async function refresh(notifyAllowed) {
    const r = await fetch(ENDPOINT, { credentials: "same-origin", headers: { Accept: "application/json" } });
    if (!r.ok) return;
    const data = await r.json();
    updateBadges(data.accounts);
    updateBadges(data.web);
    if (notifyAllowed && last !== null) {
      for (const a of data.accounts) {
        const before = last.get(a.id);
        // An account that had not finished a sync before (just added) never notifies: its
        // first sync would otherwise announce its whole mailbox.
        if (a.notifications && before && before.synced && a.newest_id > before.newest) notify(a);
      }
    }
    last = new Map(data.accounts.map((a) => [a.id, { newest: a.newest_id, synced: a.synced }]));
    document.body.dataset.unreadReady = "1";
  }

  function schedule(notifyAllowed) {
    queue = queue.then(() => refresh(notifyAllowed)).catch(() => {});
    return queue;
  }

  function updatePermissionButtons() {
    const show = "Notification" in window && window.Notification.permission === "default";
    document.querySelectorAll("[data-notify-permission]").forEach((b) => { b.hidden = !show; });
  }

  function webEvent(msg) {
    let d;
    try { d = JSON.parse(msg.data); } catch (_) { return; }
    const id = Number(d.account_id);
    if (!Number.isInteger(id)) return;
    updateBadges([{ id, unread: Number(d.unread) || 0 }]);
    if (msg.type === "web.notification" && d.notify && canNotify()) {
      const title = d.title ? `${d.name}: ${d.title}` : `New in ${d.name}`;
      try {
        const n = new window.Notification(title, { body: d.body || "", tag: `mailhub-web-${id}` });
        n.onclick = () => { window.focus(); window.location.assign(`/ui/web/${id}`); };
      } catch (_) { /* see notify() */ }
    }
  }

  // Chat apps (Teams, Zoom, Meet...): the same, with their own badges and pages.
  function chatEvent(msg) {
    let d;
    try { d = JSON.parse(msg.data); } catch (_) { return; }
    const id = Number(d.app_id);
    if (!Number.isInteger(id)) return;
    const unread = Number(d.unread) || 0;
    document.querySelectorAll(`[data-chat-unread-for="${id}"]`).forEach((el) => {
      el.textContent = unread > 0 ? String(unread) : "";
      el.dataset.count = String(unread);
    });
    if (msg.type === "chat.notification" && d.notify && canNotify()) {
      const title = d.title ? `${d.name}: ${d.title}` : `New in ${d.name}`;
      try {
        const n = new window.Notification(title, { body: d.body || "", tag: `mailhub-chat-${id}` });
        n.onclick = () => { window.focus(); window.location.assign(`/ui/chat/${id}`); };
      } catch (_) { /* see notify() */ }
    }
  }

  document.addEventListener("htmx:sseMessage", (e) => {
    const msg = e.detail;
    if (!msg || seen.has(msg)) return;
    if (msg.type === "chat.notification" || msg.type === "chat.unread") {
      seen.add(msg);
      chatEvent(msg);
      return;
    }
    if (msg.type === "web.notification" || msg.type === "web.unread") {
      seen.add(msg);
      webEvent(msg);
      return;
    }
    if (msg.type !== "mail.changed") return;
    seen.add(msg);
    schedule(true);
  });

  // Permission is asked only from a user gesture on the button, never on page load.
  document.addEventListener("click", (e) => {
    const btn = e.target.closest && e.target.closest("[data-notify-permission]");
    if (!btn || !("Notification" in window)) return;
    Promise.resolve(window.Notification.requestPermission()).finally(updatePermissionButtons);
  });

  // Re-rendered pickers come with fresh server counts; only the button state needs fixing.
  document.addEventListener("htmx:afterSettle", updatePermissionButtons);

  function start() {
    // A hidden listener so the SSE extension delivers mail.changed on every page.
    if (window.htmx && document.body.hasAttribute("sse-connect")) {
      const watch = document.createElement("span");
      watch.hidden = true;
      watch.setAttribute(
        "hx-trigger",
        "sse:mail.changed, sse:web.notification, sse:web.unread, sse:chat.notification, sse:chat.unread",
      );
      watch.dataset.mailWatch = "";
      document.body.appendChild(watch);
      window.htmx.process(watch);
    }
    updatePermissionButtons();
    schedule(false); // baseline: nothing that is already there notifies
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => setTimeout(start, 0));
  } else {
    setTimeout(start, 0);
  }
})();

// Injected by mailhub's desktop window into its hidden collector page only, in an isolated
// JavaScript world (QWebEngineScript.ApplicationWorld): the site's own scripts cannot see or call
// it. It shares the DOM with the page.
//
// It passes the message fields that collector_hook.js found ("mailhub:collected" events, JSON
// strings) to the window, and, when the page's data could not be seen, reads the message list
// and the reading pane off the page. It is active on the account's own site only.
(() => {
  if (window.__mailhubCollectorBridge) return;
  window.__mailhubCollectorBridge = true;
  // Outlook on the web moves between hosts (outlook.office.com -> outlook.cloud.microsoft).
  const ORIGINS = __MAILHUB_SITE_ORIGINS__;
  const active = () => ORIGINS.indexOf(window.location.origin) >= 0;
  if (!active()) return;

  const seen = new Set();
  document.addEventListener("mailhub:seen", (event) => {
    if (typeof event.detail === "string" && seen.size < 60) seen.add(event.detail);
  });
  // The names of the Outlook operations the page called (for the status when nothing is found).
  window.__mailhubCollectorSeen = () => JSON.stringify(Array.from(seen));
  // What the calendar page's answers held (counts and field names, never values).
  const shapes = new Set();
  document.addEventListener("mailhub:shape", (event) => {
    if (typeof event.detail === "string" && shapes.size < 30) shapes.add(event.detail);
  });
  window.__mailhubCollectorShapes = () => JSON.stringify(Array.from(shapes));

  const MAX_DETAIL = 50000000;
  const queue = [];
  let collector = null;

  document.addEventListener("mailhub:collected", (event) => {
    const detail = event.detail;
    if (!active() || typeof detail !== "string" || detail.length > MAX_DETAIL) return;
    if (collector) collector.collected(detail);
    else if (queue.length < 100) queue.push(detail);
  });

  function connect() {
    if (typeof qt === "undefined" || !qt.webChannelTransport) {
      window.setTimeout(connect, 50);
      return;
    }
    new QWebChannel(qt.webChannelTransport, (channel) => {
      collector = channel.objects.mailhubCollector;
      while (queue.length) collector.collected(queue.shift());
    });
  }
  connect();

  const listbox = () => document.querySelector('[role="listbox"]');

  // The message list: {list: bool, rows: [{convid, label}]}
  window.__mailhubCollectorRows = () => {
    if (!active()) return "";
    const rows = [];
    for (const el of document.querySelectorAll('[role="listbox"] [role="option"][data-convid]')) {
      if (rows.length >= 500) break;
      const label = el.getAttribute("aria-label") || el.innerText || "";
      rows.push({ convid: el.getAttribute("data-convid"), label: label.slice(0, 4000) });
    }
    return JSON.stringify({ list: !!listbox(), rows });
  };

  // The reading pane's message text (HTML), or "" when there is none.
  window.__mailhubCollectorBody = () => {
    if (!active()) return "";
    const el =
      document.querySelector('[aria-label="Message body"]') ||
      document.querySelector('[role="document"]');
    return el ? JSON.stringify({ html: el.innerHTML.slice(0, 2000000) }) : "";
  };

  // Open one conversation in the reading pane by clicking its row in the message list, as a
  // person would (Outlook does not open a conversation from an address with its id).
  // Answers "opened", "missing" (no such row on the page yet) or "nolist".
  window.__mailhubCollectorOpenRow = (convid) => {
    if (!active()) return "nolist";
    if (!listbox()) return "nolist";
    let row = null;
    for (const el of document.querySelectorAll('[role="option"][data-convid]')) {
      if (el.getAttribute("data-convid") === convid) {
        row = el;
        break;
      }
    }
    if (!row) return "missing";
    row.scrollIntoView({ block: "center" });
    const box = row.getBoundingClientRect();
    const at = { bubbles: true, cancelable: true, view: window, button: 0,
                 clientX: box.left + Math.min(40, box.width / 2), clientY: box.top + box.height / 2 };
    row.dispatchEvent(new PointerEvent("pointerdown", { ...at, pointerType: "mouse", isPrimary: true }));
    row.dispatchEvent(new MouseEvent("mousedown", at));
    row.dispatchEvent(new PointerEvent("pointerup", { ...at, pointerType: "mouse", isPrimary: true }));
    row.dispatchEvent(new MouseEvent("mouseup", at));
    row.dispatchEvent(new MouseEvent("click", at));
    return "opened";
  };

  // The calendar as the page shows it, for when its data could not be read: the labels
  // screen readers get for the events (a title, a time and a date), at most 400.
  const TIMEISH = /\d{1,2}:\d\d|all[ -]day|toute la journ|ganzt|todo el d/i;
  const YEARISH = /\b(19|20)\d\d\b/;
  window.__mailhubCollectorCalendarLabels = () => {
    if (!active()) return "";
    const labels = [];
    const seenLabels = new Set();
    for (const el of document.querySelectorAll("[aria-label], [title]")) {
      if (labels.length >= 400) break;
      if (el.closest('[role="dialog"], [role="menu"], header, nav')) continue;
      const label = (el.getAttribute("aria-label") || el.getAttribute("title") || "").trim();
      if (label.length < 8 || label.length > 2000 || seenLabels.has(label)) continue;
      if (!TIMEISH.test(label) || !YEARISH.test(label)) continue;
      seenLabels.add(label);
      labels.push(label);
    }
    return JSON.stringify(labels);
  };

  // Scroll the message list down, so the page loads older conversations.
  window.__mailhubCollectorScroll = () => {
    if (!active()) return false;
    let el = listbox();
    let moved = false;
    while (el && el !== document.documentElement) {
      if (el.scrollHeight > el.clientHeight + 2) {
        el.scrollTop = el.scrollHeight;
        moved = true;
      }
      el = el.parentElement;
    }
    window.scrollTo(0, document.documentElement.scrollHeight);
    return moved;
  };
})();

// Injected by mailhub's desktop window into the mailhub page only, in an isolated JavaScript
// world (QWebEngineScript.ApplicationWorld): the page's own scripts cannot see or call it, and
// the page's Content-Security-Policy does not apply to it. It shares the DOM with the page.
//
// It reports where the web account slot (#web-account) or chat app slot (#chat-app) is on
// screen, so the window can lay the site's own browser view exactly over it, and it hides the
// slot's browser-mode card.
// Messages: {account: null} (no slot shown), {account, x, y, w, h[, open]} or
// {chat, x, y, w, h} in CSS pixels; ``open`` is the Outlook address of a message to show (the
// window checks it is the account's).
(() => {
  if (window.__mailhubShellBridge) return;
  window.__mailhubShellBridge = true;
  if (window.location.origin !== "__MAILHUB_ORIGIN__") return;

  document.documentElement.setAttribute("data-desktop-shell", "");
  let shell = null;
  let last = "";
  let observed = null;
  let pending = false;

  const slotEl = () =>
    document.querySelector("#web-account[data-web-account]") ||
    document.querySelector("#chat-app[data-chat-app]");

  function measure() {
    pending = false;
    const slot = slotEl();
    let msg = { account: null };
    if (slot && slot.getClientRects().length > 0) {
      const r = slot.getBoundingClientRect();
      const x = Math.max(0, r.left);
      const y = Math.max(0, r.top);
      const w = Math.max(0, Math.min(window.innerWidth, r.right) - x);
      const h = Math.max(0, Math.min(window.innerHeight, r.bottom) - y);
      const chat = slot.id === "chat-app";
      const id = Number(chat ? slot.dataset.chatApp : slot.dataset.webAccount);
      if (chat && Number.isInteger(id) && w > 0 && h > 0) {
        msg = { chat: id, x, y, w, h };
      } else if (Number.isInteger(id) && w > 0 && h > 0) {
        msg = { account: id, x, y, w, h };
        // "Reply or forward in Outlook" on a read-only copy: open the site at that message.
        if (slot.dataset.webOpenUrl) msg.open = slot.dataset.webOpenUrl;
      }
    }
    const text = JSON.stringify(msg);
    if (shell && text !== last) {
      last = text;
      shell.report(text);
    }
  }

  function schedule() {
    if (pending) return;
    pending = true;
    window.requestAnimationFrame(measure);
    window.setTimeout(measure, 100); // when animation frames are throttled
  }

  const resized = new ResizeObserver(schedule);
  function watch() {
    const slot = slotEl();
    if (slot !== observed) {
      if (observed) resized.unobserve(observed);
      if (slot) resized.observe(slot);
      observed = slot;
    }
    schedule();
  }

  new MutationObserver(watch).observe(document.documentElement, {
    childList: true, subtree: true, attributes: true, attributeFilter: ["style", "class", "hidden"],
  });
  window.addEventListener("resize", schedule);
  window.addEventListener("scroll", schedule, true);
  window.addEventListener("pageshow", () => { last = ""; schedule(); });
  window.setInterval(measure, 400); // safety net: anything the observers missed

  new QWebChannel(qt.webChannelTransport, (channel) => {
    shell = channel.objects.mailhubShell;
    last = "";
    watch();
  });
})();

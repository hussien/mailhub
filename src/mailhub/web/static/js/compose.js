// Compose: autosave with optimistic locking, conflict notice, send after the last save.
// The form itself is server-rendered (templates/compose/form.html) into #reader.
(() => {
  const AUTOSAVE_MS = 3000;
  let dirty = false;      // the form has changes the server has not seen
  let blocked = false;    // a conflict is showing: no autosave until the user picks a side
  let inflight = null;    // the running save, if any
  let swapPending = false; // the From account changed: the server may swap the signature

  const $ = (id) => document.getElementById(id);
  const form = () => $("compose-form");

  function csrf() {
    const m = document.cookie.match(/(?:^|;\s*)mh_csrf=([^;]+)/);
    return m ? decodeURIComponent(m[1]) : "";
  }

  function status(text) {
    const el = $("compose-status");
    if (el) el.textContent = text;
  }

  function fillConflict(current, message) {
    const box = $("compose-conflict");
    if (!box) return;
    box.dataset.current = JSON.stringify(current);
    if (message) box.querySelector(".compose-conflict-text").textContent =
      message + " Your text is kept here.";
    box.querySelector(".compose-conflict-subject").textContent = "Subject: " + (current.subject || "");
    box.querySelector(".compose-conflict-body").textContent = current.body_text || "";
    const mine = box.querySelector('[data-compose-resolve="mine"]');
    if (mine) mine.hidden = !!current.sent;
    box.hidden = false;
    blocked = true;
    status("Not saved: conflict");
  }

  async function save(opts = {}) {
    if (inflight) await inflight;  // one save at a time, in order
    const f = form();
    const root = $("compose");
    if (!f || !root || blocked || !dirty) return;
    dirty = false;
    if (window.mhEditor) window.mhEditor.sync();
    const swap = swapPending;
    swapPending = false;
    const sent = new URLSearchParams(new FormData(f));
    status("Saving…");
    inflight = (async () => {
      try {
        const resp = await fetch(root.dataset.saveUrl, {
          method: "POST",
          headers: { "X-CSRF-Token": csrf(), "Content-Type": "application/x-www-form-urlencoded" },
          body: sent,
          keepalive: !!opts.keepalive,
        });
        const data = await resp.json().catch(() => ({}));
        if (resp.ok) {
          if (form() !== f) return;  // the form was replaced meanwhile
          f.elements.version.value = data.version;
          // The server may swap the signature when the From account changes.
          const body = f.elements.body_text;
          if (sent.has("body_text") && data.body_text !== undefined &&
              body.value === sent.get("body_text")) {
            body.value = data.body_text;
          }
          const html = f.elements.body_html;
          if (swap && sent.has("body_html") && typeof data.body_html === "string" && window.mhEditor) {
            window.mhEditor.sync();
            if (html.value === sent.get("body_html")) window.mhEditor.setHTML(data.body_html);
          }
          status("Saved");
        } else if (resp.status === 409 && data.current) {
          fillConflict(data.current, data.message);
        } else {
          dirty = true;
          status(data.message || "Not saved");
        }
      } catch (_) {
        dirty = true;
        status("Not saved (offline?)");
      }
    })();
    try { await inflight; } finally { inflight = null; }
  }

  function markDirty() {
    dirty = true;
    status("Editing…");
  }

  document.addEventListener("input", (e) => {
    if (e.target.closest && e.target.closest("#compose-form")) markDirty();
  });
  // Sending disabled (globally or for the From account): Send is off, the reason is shown.
  function updateBlocked(select) {
    const btn = $("compose-send");
    const note = $("compose-send-blocked");
    let reasons = {};
    try { reasons = JSON.parse(select.dataset.sendBlocked || "{}"); } catch (_) { /* none */ }
    const reason = reasons[select.value] || "";
    if (btn) {
      btn.disabled = !!reason;
      if (reason) btn.setAttribute("aria-describedby", "compose-send-blocked");
      else btn.removeAttribute("aria-describedby");
    }
    if (note) {
      note.textContent = reason;
      note.hidden = !reason;
    }
  }

  document.addEventListener("change", (e) => {
    if (e.target.id !== "compose-from") return;
    const opt = e.target.selectedOptions[0];
    const sw = $("compose-swatch");
    if (opt && sw) sw.style.backgroundColor = opt.dataset.color || "";
    updateBlocked(e.target);
    swapPending = true;
    markDirty();
    save();
  });
  document.addEventListener("focusout", (e) => {
    if (e.target.closest && e.target.closest("#compose-form") && dirty) save();
  });
  setInterval(() => { if (dirty && form()) save(); }, AUTOSAVE_MS);

  document.addEventListener("click", (e) => {
    const t = e.target;
    if (!(t instanceof Element)) return;
    if (t.classList.contains("compose-show-cc")) {
      const rows = $("compose-cc-rows");
      if (rows) rows.hidden = false;
      t.remove();
      return;
    }
    const side = t.getAttribute("data-compose-resolve");
    if (!side) return;
    const box = $("compose-conflict");
    const f = form();
    if (!box || !f) return;
    const current = JSON.parse(box.dataset.current || "{}");
    f.elements.version.value = current.version;
    box.hidden = true;
    blocked = false;
    if (side === "theirs") {
      f.elements.account_id.value = String(current.account_id);
      f.elements.to.value = (current.to || []).join(", ");
      f.elements.cc.value = (current.cc || []).join(", ");
      f.elements.bcc.value = (current.bcc || []).join(", ");
      f.elements.subject.value = current.subject || "";
      f.elements.body_text.value = current.body_text || "";
      if (window.mhEditor && !window.mhEditor.isPlain()) {
        const esc = (t) => t.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
        window.mhEditor.setHTML(typeof current.body_html === "string" ? current.body_html
          : (current.body_text || "").split("\n").map((l) => `<div>${esc(l) || "<br>"}</div>`).join(""));
      }
      dirty = false;
      status("Took the other copy");
    } else {
      dirty = true;  // save my text over the newer copy, now that the user chose to
      save();
    }
  });

  // Send: make sure the last edits are saved first, and never send while in conflict.
  document.addEventListener("htmx:confirm", (e) => {
    if (!e.detail.elt || e.detail.elt.id !== "compose-send") return;
    if (window.mhEditor) window.mhEditor.sync();
    if (blocked) {
      e.preventDefault();
      status("Resolve the conflict first");
      return;
    }
    if (dirty || inflight) {
      e.preventDefault();
      save().then(() => { if (!blocked) e.detail.issueRequest(true); });
    }
  });

  // A conflict found by the send request itself (server-rendered notice), or a new form.
  document.addEventListener("htmx:afterSwap", (e) => {
    const target = e.detail.target;
    if (target && target.id === "compose-conflict") {
      const b = $("compose-conflict");
      if (b && b.dataset.current) fillConflict(JSON.parse(b.dataset.current));
    } else if (target && target.id === "reader") {
      dirty = false;
      blocked = false;
    }
  });

  // "Send anyway?" dialog: a modal (focus stays inside, Escape cancels); focus returns to Send.
  function openConfirm() {
    const dlg = $("send-confirm");
    if (!dlg || !dlg.dataset.open || dlg.open) return;
    delete dlg.dataset.open;
    dlg.hidden = false;
    dlg.addEventListener("close", () => {
      // After the browser's own focus restore (and htmx re-enabling the button).
      setTimeout(() => {
        const send = $("compose-send");
        if (send) send.focus();
      }, 0);
    });
    if (typeof dlg.showModal === "function") dlg.showModal();
    else dlg.setAttribute("open", "");
    status("Please confirm");
  }
  document.addEventListener("click", (e) => {
    const t = e.target;
    if (!(t instanceof Element) || !t.closest("[data-send-confirm-close]")) return;
    const dlg = $("send-confirm");
    if (dlg && dlg.open) dlg.close();
    status("Not sent");
  });

  // "Sending in N s… Undo": count down; when it reaches 0 the message is on its way.
  function startUndoCountdown() {
    const box = $("send-undo");
    if (!box || box.dataset.started) return;
    box.dataset.started = "1";
    let left = Number(box.dataset.undoSeconds) || 0;
    const count = box.querySelector("[data-undo-count]");
    const timer = setInterval(() => {
      if (!document.body.contains(box)) { clearInterval(timer); return; }
      left -= 1;
      if (left > 0) {
        if (count) count.textContent = String(left);
        return;
      }
      clearInterval(timer);
      const text = box.querySelector(".send-undo-text");
      if (text) text.textContent = "Sending now…";
      const btn = $("send-undo-btn");
      if (btn) btn.hidden = true;
      box.dataset.done = "1";
    }, 1000);
  }

  function afterContent() {
    openConfirm();
    startUndoCountdown();
  }
  document.addEventListener("htmx:afterSettle", afterContent);
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", afterContent);
  else afterContent();

  // Leaving the form (another message opened in #reader): save what is pending.
  document.addEventListener("htmx:beforeSwap", (e) => {
    if (e.detail.target && e.detail.target.id === "reader" && dirty && form() && !blocked) {
      save({ keepalive: true });
    }
  });
})();

// The CSP forbids inline handlers, so block native submission of the compose form here.
document.addEventListener("submit", (e) => {
  if (e.target instanceof HTMLFormElement && e.target.id === "compose-form") e.preventDefault();
});

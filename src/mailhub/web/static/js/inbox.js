// Inbox list behaviour: row selection (aria-selected), keyboard moves, bulk toolbar state,
// and marking the current folder in the sidebar. Rendering stays server-side.
(() => {
  const list = () => document.getElementById("message-list");

  function syncToolbar() {
    const root = list();
    if (!root) return;
    const boxes = [...root.querySelectorAll('.msg-row input[name="ids"]')];
    const checked = boxes.filter((b) => b.checked).length;
    root.querySelectorAll(".bulk-action").forEach((b) => { b.disabled = checked === 0; });
    const all = root.querySelector("[data-select-all]");
    if (all) {
      all.checked = checked > 0 && checked === boxes.length;
      all.indeterminate = checked > 0 && checked < boxes.length;
    }
    const count = root.querySelector(".selected-count");
    if (count) count.textContent = checked ? `${checked} selected` : "";
  }

  function markFolder() {
    const key = list()?.dataset.folderKey;
    document.querySelectorAll("#folders .folder-link").forEach((a) => {
      if (a.dataset.folderKey === key) a.setAttribute("aria-current", "true");
      else a.removeAttribute("aria-current");
    });
  }

  document.addEventListener("change", (e) => {
    const t = e.target;
    if (!(t instanceof HTMLInputElement) || !t.closest("#message-list")) return;
    if (t.matches("[data-select-all]")) {
      list().querySelectorAll('.msg-row input[name="ids"]').forEach((b) => { b.checked = t.checked; });
    }
    syncToolbar();
  });

  document.addEventListener("click", (e) => {
    const open = e.target instanceof Element && e.target.closest(".msg-open");
    if (open) {
      list().querySelectorAll('.msg-row[aria-selected="true"]').forEach((r) => r.setAttribute("aria-selected", "false"));
      open.closest(".msg-row").setAttribute("aria-selected", "true");
    }
    const link = e.target instanceof Element && e.target.closest("#folders .folder-link");
    if (link) e.preventDefault();
  });

  document.addEventListener("keydown", (e) => {
    const cur = e.target instanceof Element && e.target.closest(".msg-open");
    if (!cur) return;
    const all = [...list().querySelectorAll(".msg-open")];
    const i = all.indexOf(cur);
    let next = null;
    if (e.key === "ArrowDown" || e.key === "j") next = all[i + 1];
    else if (e.key === "ArrowUp" || e.key === "k") next = all[i - 1];
    else if (e.key === "Home") next = all[0];
    else if (e.key === "End") next = all[all.length - 1];
    if (next) { e.preventDefault(); next.focus(); }
  });

  document.addEventListener("htmx:afterSettle", () => { syncToolbar(); markFolder(); });
})();

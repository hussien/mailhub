// Tags (Sprint 3): the sidebar tag filter. A tag button toggles that tag in the list being
// shown (folder and other filters stay); selected tags combine (messages with ALL of them).
// Rendering stays server-side; this only edits the list URL and marks the pressed buttons.
(() => {
  const list = () => document.getElementById("message-list");

  function selected() {
    const raw = list()?.dataset.tags || "";
    return new Set(raw.split(",").filter(Boolean));
  }

  function markPressed() {
    const on = selected();
    document.querySelectorAll("[data-tag-filter]").forEach((b) => {
      b.setAttribute("aria-pressed", on.has(b.dataset.tagFilter) ? "true" : "false");
    });
  }

  document.addEventListener("click", (e) => {
    const button = e.target instanceof Element && e.target.closest("[data-tag-filter]");
    if (!button) return;
    e.preventDefault();
    const root = list();
    const id = button.dataset.tagFilter;
    if (!root) {  // not on the inbox: open it filtered by this tag
      window.location.assign(`/?tags=${encodeURIComponent(id)}`);
      return;
    }
    const url = new URL(root.getAttribute("hx-get") || "/ui/inbox/list", window.location.origin);
    const tags = selected();
    if (tags.has(id)) tags.delete(id); else tags.add(id);
    url.searchParams.delete("cursor");
    if (tags.size) url.searchParams.set("tags", [...tags].sort((a, b) => a - b).join(","));
    else url.searchParams.delete("tags");
    htmx.ajax("GET", url.pathname + url.search, { target: "#message-list", swap: "outerHTML" });
  });

  document.addEventListener("htmx:afterSettle", markPressed);
})();

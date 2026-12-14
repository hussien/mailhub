// Search (Sprint 3). Rendering stays server-side; this only wires the top-bar box to the
// filter form on the search page (so filters are kept) and marks the opened result row.
(() => {
  const filters = () => document.getElementById("search-filters");

  // A search from the inbox keeps its tabs (To me, Ads, Meetings): the top-bar form sends the
  // tabs that are on in the message list. On the search page the filter form has its own.
  const syncTabs = () => {
    const field = document.querySelector(".topbar-search [data-search-tabs]");
    const list = document.getElementById("message-list");
    if (!field) return;
    field.value = (list && list.dataset.tabs) || "";
    field.disabled = !field.value;
  };
  document.addEventListener("submit", (e) => {
    const top = e.target instanceof HTMLFormElement && e.target.matches(".topbar-search");
    if (top) syncTabs(); // the tabs on right now, even if the list was just swapped
    const form = filters();
    if (!top || !form) return; // elsewhere the top bar simply opens /ui/search?q=...
    e.preventDefault();
    const q = e.target.querySelector('input[name="q"]').value;
    form.querySelector('input[name="q"]').value = q;
    form.requestSubmit();
  });

  document.addEventListener("click", (e) => {
    const open = e.target instanceof Element && e.target.closest("#search-results .msg-open");
    if (!open) return;
    document.querySelectorAll('#search-results .msg-row[aria-selected="true"]')
      .forEach((r) => r.setAttribute("aria-selected", "false"));
    open.closest(".msg-row").setAttribute("aria-selected", "true");
  });

  document.addEventListener("DOMContentLoaded", syncTabs);
  document.addEventListener("htmx:afterSettle", syncTabs);

  // Keep the top-bar box showing the query being displayed.
  document.addEventListener("htmx:afterSettle", () => {
    const results = document.getElementById("search-results");
    const box = document.querySelector('.topbar-search input[name="q"]');
    if (results && box && document.activeElement !== box) box.value = results.dataset.query || "";
  });
})();

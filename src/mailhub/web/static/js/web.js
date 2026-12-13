// Web account pages (/ui/web/{id}): there is no message list here, so a folder in the sidebar
// opens the inbox page showing that folder instead of loading into a list that is not there.
(() => {
  document.addEventListener("click", (e) => {
    const link = e.target instanceof Element && e.target.closest("#folders .folder-link[hx-get]");
    if (!link || document.getElementById("message-list")) return;
    const url = new URL(link.getAttribute("hx-get"), window.location.origin);
    e.preventDefault();
    e.stopPropagation();
    window.location.assign("/" + url.search);
  }, true);
})();

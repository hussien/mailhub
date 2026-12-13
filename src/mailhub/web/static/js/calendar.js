// Calendar glue: the event dialog opens when the server fills it, and closes on Cancel or a
// little after a save; the week and day views start scrolled to the morning.
(() => {
  const dialog = () => document.getElementById("cal-dialog");

  document.addEventListener("htmx:afterSwap", (e) => {
    const d = dialog();
    if (!d || e.detail.target.id !== "cal-dialog-body") return;
    if (!d.open) d.showModal();
    if (d.querySelector("[data-cal-saved]")) window.setTimeout(() => d.open && d.close(), 900);
  });

  document.addEventListener("click", (e) => {
    const d = dialog();
    if (d && e.target.closest("[data-cal-cancel]")) d.close();
    if (d && e.target === d) d.close(); // a click on the backdrop
  });

  document.addEventListener("close", (e) => {
    if (e.target.id === "cal-dialog") document.getElementById("cal-dialog-body").replaceChildren();
  }, true);

  function scrollToMorning(root) {
    const el = (root || document).querySelector("[data-cal-scroll]");
    if (el && !el.dataset.scrolled) {
      const hour = parseInt(getComputedStyle(el.closest(".cal-grid")).getPropertyValue("--hour"), 10) || 48;
      el.scrollTop = hour * 7;
      el.dataset.scrolled = "1";
    }
  }
  document.addEventListener("DOMContentLoaded", () => scrollToMorning());
  document.addEventListener("htmx:afterSettle", (e) => {
    if (e.detail.target.id === "calendar") scrollToMorning(e.detail.target);
  });
})();

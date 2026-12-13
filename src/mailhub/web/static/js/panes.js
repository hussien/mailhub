// Resizable panes: drag the divider between the sidebar and the main area, and between the
// message list and the reading pane. Keyboard: focus a divider (Tab), then Left/Right arrows
// (Shift for bigger steps); Home or a double-click resets. Widths are kept in this browser.
(() => {
  const KEY = "mailhub.panes";
  const LIMITS = {
    sidebar: { min: 160, max: 520, def: 240 },
    list: { min: 280, def: null }, // max depends on the window: the reader keeps 320px
  };
  const READER_MIN = 320;
  const root = document.documentElement;

  const load = () => {
    try {
      const v = JSON.parse(localStorage.getItem(KEY) || "{}");
      return typeof v === "object" && v ? v : {};
    } catch {
      return {};
    }
  };
  const save = (v) => {
    try {
      localStorage.setItem(KEY, JSON.stringify(v));
    } catch {
      /* private mode: widths last for this page only */
    }
  };
  const state = load();

  const mainEl = () => document.querySelector(".layout > .main");
  const hasReader = () => {
    const m = mainEl();
    return !!(m && m.querySelector(":scope > #reader") && m.children.length >= 2 &&
              !m.querySelector(":scope > .reader-standalone"));
  };
  const listMax = () => {
    const m = mainEl();
    return m ? Math.max(LIMITS.list.min, m.clientWidth - READER_MIN) : 900;
  };
  const clamp = (name, px) => {
    const max = name === "sidebar" ? LIMITS.sidebar.max : listMax();
    return Math.round(Math.min(max, Math.max(LIMITS[name].min, px)));
  };

  function apply() {
    if (state.sidebar) root.style.setProperty("--sidebar-w", clamp("sidebar", state.sidebar) + "px");
    else root.style.removeProperty("--sidebar-w");
    if (state.list) {
      const px = clamp("list", state.list);
      root.style.setProperty("--list-w", px + "px");
      root.style.setProperty("--list-px", px + "px");
    } else {
      root.style.removeProperty("--list-w");
      const first = mainEl() && mainEl().firstElementChild;
      if (first) root.style.setProperty("--list-px", first.getBoundingClientRect().width + "px");
    }
    for (const h of document.querySelectorAll(".splitter")) {
      const name = h.dataset.pane;
      const el = name === "sidebar" ? document.querySelector(".layout > .sidebar")
                                    : mainEl() && mainEl().firstElementChild;
      if (el) h.setAttribute("aria-valuenow", String(Math.round(el.getBoundingClientRect().width)));
    }
  }

  function set(name, px) {
    state[name] = clamp(name, px);
    apply();
  }
  function reset(name) {
    delete state[name];
    save(state);
    apply();
  }

  function handle(name, parent, label) {
    const h = document.createElement("div");
    h.className = `splitter splitter-${name}`;
    h.dataset.pane = name;
    h.tabIndex = 0;
    h.setAttribute("role", "separator");
    h.setAttribute("aria-orientation", "vertical");
    h.setAttribute("aria-label", label);
    h.setAttribute("aria-valuemin", String(LIMITS[name].min));
    h.title = "Drag to resize. Double-click to reset.";
    h.addEventListener("pointerdown", (e) => {
      if (e.button !== 0) return;
      e.preventDefault();
      h.setPointerCapture(e.pointerId);
      h.classList.add("dragging");
      document.body.classList.add("resizing");
      const left = parent.getBoundingClientRect().left;
      const move = (ev) => set(name, ev.clientX - left);
      const up = () => {
        h.removeEventListener("pointermove", move);
        h.removeEventListener("pointerup", up);
        h.removeEventListener("pointercancel", up);
        h.classList.remove("dragging");
        document.body.classList.remove("resizing");
        save(state);
      };
      h.addEventListener("pointermove", move);
      h.addEventListener("pointerup", up);
      h.addEventListener("pointercancel", up);
    });
    h.addEventListener("dblclick", () => reset(name));
    h.addEventListener("keydown", (e) => {
      const step = e.shiftKey ? 64 : 16;
      const current = Number(h.getAttribute("aria-valuenow")) || LIMITS[name].min;
      if (e.key === "ArrowLeft") set(name, current - step);
      else if (e.key === "ArrowRight") set(name, current + step);
      else if (e.key === "Home") return reset(name), e.preventDefault();
      else return;
      e.preventDefault();
      save(state);
    });
    parent.appendChild(h);
    return h;
  }

  function init() {
    const layout = document.querySelector(".layout");
    if (layout && !layout.querySelector(":scope > .splitter-sidebar")) {
      handle("sidebar", layout, "Resize the sidebar");
    }
    const main = mainEl();
    const existing = main && main.querySelector(":scope > .splitter-list");
    if (main && hasReader() && !existing) handle("list", main, "Resize the message list");
    if (existing && !hasReader()) existing.remove();
    apply();
  }

  // Apply saved widths as soon as the script runs, then add the handles.
  apply();
  document.addEventListener("DOMContentLoaded", init);
  window.addEventListener("resize", apply);
  document.addEventListener("htmx:afterSettle", init);
})();

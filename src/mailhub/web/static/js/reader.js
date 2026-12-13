// Reading pane: size the mail-body frame to its content, so the message scrolls with the pane
// and the frame never shows its own vertical scrollbar. The frame is sandboxed without
// allow-scripts but same-origin, so this (parent) script can read its document's height;
// nothing runs inside the frame itself.
(() => {
  const MIN = 120;

  function measure(frame) {
    let doc;
    try {
      doc = frame.contentDocument;
    } catch (_) {
      return;  // not readable (should not happen): keep the CSS fallback height
    }
    if (!doc || !doc.documentElement || !doc.body) return;
    doc.documentElement.classList.add("mh-sized");
    const de = doc.documentElement;
    let h = Math.max(MIN, Math.ceil(doc.body.scrollHeight));
    if (Math.abs(frame.clientHeight - h) > 1) frame.style.height = h + "px";
    // Anything still overflowing (margins, a pane scrollbar that narrowed the frame): add it.
    for (let i = 0; i < 3 && de.scrollHeight > de.clientHeight; i++) {
      h = Math.max(MIN, Math.ceil(doc.body.scrollHeight), h + (de.scrollHeight - de.clientHeight));
      frame.style.height = h + "px";
    }
    frame.classList.add("is-sized");
  }

  function wire(frame) {
    if (frame.dataset.mhWired) return;
    frame.dataset.mhWired = "1";
    const onLoad = () => {
      measure(frame);
      let doc;
      try { doc = frame.contentDocument; } catch (_) { return; }
      if (!doc) return;
      for (const img of Array.from(doc.images)) {
        if (!img.complete) {
          img.addEventListener("load", () => measure(frame));
          img.addEventListener("error", () => measure(frame));
        }
      }
      doc.addEventListener("toggle", () => measure(frame), true);  // "Show quoted text"
      if (window.ResizeObserver && doc.body) {
        try {
          new ResizeObserver(() => measure(frame)).observe(doc.body);
        } catch (_) { /* cross-document observing unsupported: timers below cover it */ }
      }
      // Late layout (fonts, slow images): a few more looks.
      [100, 400, 1200, 3000].forEach((ms) => setTimeout(() => measure(frame), ms));
    };
    frame.addEventListener("load", onLoad);
    try {
      if (frame.contentDocument && frame.contentDocument.readyState === "complete" &&
          frame.contentDocument.body && frame.contentDocument.body.childNodes.length) onLoad();
    } catch (_) { /* ignore */ }
  }

  function scan() {
    document.querySelectorAll("iframe.reader-frame").forEach(wire);
  }

  document.addEventListener("htmx:load", scan);
  document.addEventListener("DOMContentLoaded", scan);
  let timer = null;
  window.addEventListener("resize", () => {
    clearTimeout(timer);
    timer = setTimeout(() => document.querySelectorAll("iframe.reader-frame").forEach(measure), 100);
  });
  // The panes can be resized by dragging (panes.js): re-measure when the pane width changes.
  if (window.ResizeObserver) {
    const ro = new ResizeObserver(() => document.querySelectorAll("iframe.reader-frame").forEach(measure));
    const watch = () => { const r = document.getElementById("reader"); if (r) ro.observe(r); };
    document.addEventListener("DOMContentLoaded", watch);
  }
})();

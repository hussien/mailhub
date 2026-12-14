// Attachment viewer (Sprint 4). Links marked data-att-view (attachments page, reader pane) open
// the viewer in an overlay dialog; the same viewer is a full page when opened directly. PDFs are
// drawn page by page onto <canvas> with the vendored PDF.js (never the browser's PDF plug-in);
// PDF scripts, XFA and eval are off. Nothing here runs inline: the CSP forbids it.
(() => {
  const PDFJS = "/static/vendor/pdf-5.7.284.min.mjs";
  const PDF_WORKER = "/static/vendor/pdf.worker-5.7.284.min.mjs";
  const ZOOM_STEPS = [0.5, 0.67, 0.8, 0.9, 1, 1.1, 1.25, 1.5, 1.75, 2, 2.5, 3];
  const MAX_PAGES = 300; // bigger files: the first pages, then "download to see the rest"
  let pdfjsPromise = null;

  function pdfjs() {
    if (!pdfjsPromise) {
      pdfjsPromise = import(PDFJS).then((lib) => {
        lib.GlobalWorkerOptions.workerSrc = PDF_WORKER;
        return lib;
      });
    }
    return pdfjsPromise;
  }

  // -- PDF viewer -----------------------------------------------------------------------------

  async function initPdf(root) {
    if (root.dataset.pdfState) return;
    root.dataset.pdfState = "loading";
    const pagesEl = root.querySelector("[data-pdf-pages]");
    const countEl = root.querySelector("[data-pdf-count]");
    const scaleEl = root.querySelector("[data-pdf-scale]");
    const state = { doc: null, scale: 1, fit: true, run: 0 };
    root._pdf = state;

    const fail = () => {
      root.dataset.pdfState = "error";
      root.querySelector(".att-pdf-toolbar").hidden = true;
      pagesEl.hidden = true;
      root.querySelector("[data-pdf-error]").hidden = false;
    };

    try {
      const lib = await pdfjs();
      state.doc = await lib.getDocument({
        url: root.dataset.pdfUrl,
        isEvalSupported: false,
        enableXfa: false,
        disableAutoFetch: true,
      }).promise;
    } catch (err) {
      fail();
      return;
    }
    if (!root.isConnected) { state.doc.destroy(); return; }
    const n = state.doc.numPages;
    countEl.textContent = n === 1 ? "1 page" : `${n} pages`;

    async function render() {
      const run = ++state.run;
      const first = await state.doc.getPage(1);
      if (state.fit) {
        const width = Math.max(200, pagesEl.clientWidth - 32);
        state.scale = Math.min(3, width / first.getViewport({ scale: 1 }).width);
      }
      scaleEl.textContent = `${Math.round(state.scale * 100)}%`;
      const ratio = window.devicePixelRatio || 1;
      pagesEl.replaceChildren();
      const shown = Math.min(n, MAX_PAGES);
      for (let i = 1; i <= shown; i++) {
        if (run !== state.run || !root.isConnected) return;
        const page = i === 1 ? first : await state.doc.getPage(i);
        const viewport = page.getViewport({ scale: state.scale });
        const canvas = document.createElement("canvas");
        canvas.className = "att-pdf-page";
        canvas.width = Math.floor(viewport.width * ratio);
        canvas.height = Math.floor(viewport.height * ratio);
        canvas.style.width = `${Math.floor(viewport.width)}px`;
        canvas.style.height = `${Math.floor(viewport.height)}px`;
        canvas.setAttribute("role", "img");
        canvas.setAttribute("aria-label", `Page ${i} of ${n}`);
        pagesEl.append(canvas);
        await page.render({
          canvas,
          canvasContext: canvas.getContext("2d"),
          viewport,
          transform: ratio !== 1 ? [ratio, 0, 0, ratio, 0, 0] : null,
        }).promise;
      }
      if (n > shown) {
        const more = document.createElement("p");
        more.className = "att-pdf-more";
        more.textContent = `Showing the first ${shown} of ${n} pages. Download the file to see all of it.`;
        pagesEl.append(more);
      }
      if (run === state.run) root.dataset.pdfState = "ready";
    }

    root.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-pdf-zoom]");
      if (!btn || !state.doc) return;
      const how = btn.dataset.pdfZoom;
      if (how === "fit") {
        state.fit = true;
      } else {
        state.fit = false;
        const steps = how === "in" ? ZOOM_STEPS : [...ZOOM_STEPS].reverse();
        const next = steps.find((s) => (how === "in" ? s > state.scale + 0.01 : s < state.scale - 0.01));
        if (next) state.scale = next;
      }
      render().catch(fail);
    });

    try {
      await render();
    } catch (err) {
      fail();
    }
  }

  function initImage(img) {
    if (img.dataset.attInit) return;
    img.dataset.attInit = "1";
    const broken = () => {
      img.closest(".att-image").hidden = true;
      const err = img.closest("[data-att-viewer]").querySelector("[data-image-error]");
      if (err) err.hidden = false;
    };
    img.addEventListener("error", broken);
    if (img.complete && img.naturalWidth === 0 && img.currentSrc) broken();
  }

  function init(root) {
    root.querySelectorAll("[data-pdf-viewer]").forEach((el) => initPdf(el));
    root.querySelectorAll("img[data-att-image]").forEach(initImage);
  }

  // -- the overlay dialog ---------------------------------------------------------------------

  function dialog() {
    let d = document.getElementById("att-dialog");
    if (!d) {
      d = document.createElement("dialog");
      d.id = "att-dialog";
      d.className = "att-dialog";
      d.setAttribute("aria-label", "Attachment");
      d.addEventListener("close", () => {
        d.querySelectorAll("[data-pdf-viewer]").forEach((el) => el._pdf?.doc?.destroy());
        d.replaceChildren();
      });
      document.body.append(d);
    }
    return d;
  }

  async function openViewer(url) {
    const d = dialog();
    d.replaceChildren();
    const loading = document.createElement("p");
    loading.className = "att-loading";
    loading.setAttribute("role", "status");
    loading.textContent = "Opening…";
    d.append(loading);
    if (!d.open) d.showModal();
    try {
      const r = await fetch(url, { headers: { "HX-Request": "true" }, credentials: "same-origin" });
      if (!r.ok) throw new Error(String(r.status));
      // Server-rendered, autoescaped template (no file content is HTML here).
      d.innerHTML = await r.text();
    } catch (err) {
      loading.textContent = "This attachment could not be opened.";
      return;
    }
    init(d);
    d.querySelector("[data-att-close]")?.focus();
  }

  document.addEventListener("click", (e) => {
    const link = e.target.closest("a[data-att-view]");
    if (link) {
      if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
      e.preventDefault();
      openViewer(link.getAttribute("href"));
      return;
    }
    const d = document.getElementById("att-dialog");
    if (!d || !d.open) return;
    if (e.target.closest("[data-att-close]") || e.target === d) d.close();
  });

  document.addEventListener("DOMContentLoaded", () => init(document));
})();

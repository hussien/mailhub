// Rich mail editor: Squire (static/vendor/squire-*.js) on #compose-body, our own toolbar
// (templates/compose/toolbar.html), DOMPurify for everything loaded or pasted into it.
// The HTML goes to the hidden #compose-html field (body_html); the server sanitizes it again
// on every save and before sending (domain/richtext.py) and derives the plain-text part.
// Inline images are uploaded to /ui/compose/{id}/images and stored in the HTML as cid: URLs.
(() => {
  const IMAGE_MAX = 5 * 1024 * 1024;
  const IMAGE_TYPES = /^image\/(png|jpeg|gif|webp)$/;
  const IS_MAC = /Mac|iPhone|iPad/.test(navigator.platform || "");
  const CTRL = IS_MAC ? "Meta-" : "Ctrl-";
  const TAGS = ["a", "b", "blockquote", "br", "caption", "code", "col", "colgroup", "del", "div",
    "em", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "i", "img", "ins", "li", "ol", "p", "pre", "s",
    "span", "strike", "strong", "sub", "sup", "table", "tbody", "td", "tfoot", "th", "thead", "tr",
    "u", "ul", "font", "center"];
  const ATTRS = ["href", "src", "alt", "width", "height", "dir", "style", "class", "align",
    "colspan", "rowspan", "start", "type", "border", "cellpadding", "cellspacing", "valign",
    "color", "size", "face", "title", "value"];
  const CLASSES = new Set(["mh-signature", "mh-quote", "mh-forward", "mh-color", "mh-font",
    "mh-size", "mh-highlight", "align-left", "align-right", "align-center", "align-justify"]);
  const STYLES = new Set(["color", "background-color", "font-family", "font-size", "font-style",
    "font-weight", "text-decoration", "text-decoration-line", "text-align", "direction",
    "line-height", "vertical-align", "margin-left", "margin-right", "margin-top",
    "margin-bottom", "padding-left", "padding-right", "padding-top", "padding-bottom", "border",
    "border-left", "border-right", "border-top", "border-bottom", "border-collapse", "width",
    "height", "min-width", "max-width", "list-style-type", "text-indent"]);

  let ed = null;        // the Squire instance
  let root = null;      // #compose-body
  let imageBase = "";   // /ui/compose/{id}/images
  let droppedRemote = 0;
  let pendingImages = []; // data: images from a paste, uploaded once they are in the document
  let plainSnapshot = null; // {html, text} when switching to plain text

  const $ = (sel, el) => (el || document).querySelector(sel);
  const htmlField = () => document.getElementById("compose-html");
  const plainField = () => document.getElementById("compose-plain");
  const toolbar = () => document.getElementById("compose-toolbar");

  function csrf() {
    const m = document.cookie.match(/(?:^|;\s*)mh_csrf=([^;]+)/);
    return m ? decodeURIComponent(m[1]) : "";
  }
  function status(text) {
    const el = document.getElementById("compose-status");
    if (el) el.textContent = text;
  }

  // -- sanitizing (paste, load) -----------------------------------------------------------------

  function cleanStyle(node) {
    const style = node.getAttribute("style");
    if (style === null) return;
    const keep = [];
    for (const decl of style.split(";")) {
      const i = decl.indexOf(":");
      if (i < 0) continue;
      const prop = decl.slice(0, i).trim().toLowerCase();
      const value = decl.slice(i + 1).trim();
      if (!STYLES.has(prop) || !value || /url\(|expression|javascript:/i.test(value)) continue;
      keep.push(prop + ": " + value);
    }
    if (keep.length) node.setAttribute("style", keep.join("; "));
    else node.removeAttribute("style");
  }

  function hookAttributes(node) {
    if (!(node instanceof Element)) return;
    if (node.hasAttribute("class")) {
      const kept = node.getAttribute("class").split(/\s+/).filter((c) => CLASSES.has(c));
      if (kept.length) node.setAttribute("class", kept.join(" "));
      else node.removeAttribute("class");
    }
    cleanStyle(node);
    const dir = (node.getAttribute("dir") || "").toLowerCase();
    if (node.hasAttribute("dir") && !["ltr", "rtl", "auto"].includes(dir)) node.removeAttribute("dir");
    if (node.nodeName === "A") {
      node.removeAttribute("target");
      const href = (node.getAttribute("href") || "").replace(/[\u0000- ]/g, "");
      if (href && !/^(https?:|mailto:)/i.test(href)) node.removeAttribute("href");
    }
    if (node.nodeName === "IMG") {
      const src = (node.getAttribute("src") || "").trim();
      if (/^cid:/i.test(src) && imageBase) {
        node.setAttribute("src", imageBase + "/" + encodeURIComponent(src.slice(4)));
      } else if (/^data:image\/(png|jpeg|gif|webp);base64,/i.test(src)) {
        pendingImages.push(node);
      } else if (!(imageBase && src.startsWith(imageBase + "/"))) {
        droppedRemote += 1;   // remote or unknown images are never sent (privacy)
        node.setAttribute("data-mh-drop", "1");
      }
    }
  }

  function hookElement(node) {
    // Google Docs wraps a paste in <b style="font-weight:normal" id="docs-internal-guid-...">.
    if (node.nodeName === "B" && /font-weight:\s*(normal|400)/i.test(node.getAttribute("style") || "")) {
      const span = node.ownerDocument.createElement("span");
      while (node.firstChild) span.appendChild(node.firstChild);
      node.replaceWith(span);
    }
  }

  if (window.DOMPurify) {
    window.DOMPurify.addHook("afterSanitizeAttributes", hookAttributes);
    window.DOMPurify.addHook("uponSanitizeElement", hookElement);
  }

  function sanitizeToFragment(html) {
    // Word: drop conditional comments and the <o:p> noise before parsing.
    html = String(html || "").replace(/<!--\[if[\s\S]*?<!\[endif\]-->/gi, "")
      .replace(/<\/?o:p>/gi, "");
    const frag = window.DOMPurify.sanitize(html, {
      ALLOWED_TAGS: TAGS,
      ALLOWED_ATTR: ATTRS,
      // DOMPurify checks every attribute value against this (not only URLs): scheme-less
      // values pass; schemes other than these fail. hookAttributes narrows href/src further.
      ALLOWED_URI_REGEXP:
        /^(?:(?:https?|mailto|cid):|data:image\/(?:png|gif|jpeg|webp);|[^a-z]|[a-z+.-]+(?:[^a-z+.\-:]|$))/i,
      RETURN_DOM_FRAGMENT: true,
      WHOLE_DOCUMENT: false,
    });
    const out = document.importNode(frag, true);
    out.querySelectorAll("img[data-mh-drop]").forEach((img) => img.remove());
    return out;
  }

  // -- reading and writing the HTML -----------------------------------------------------------

  function storedHTML() {
    if (!ed) return "";
    const t = document.createElement("template");
    t.innerHTML = ed.getHTML();
    for (const img of t.content.querySelectorAll("img")) {
      const src = img.getAttribute("src") || "";
      if (imageBase && src.startsWith(imageBase + "/")) {
        img.setAttribute("src", "cid:" + decodeURIComponent(src.slice(imageBase.length + 1)));
      }
    }
    return t.innerHTML;
  }

  function sync() {
    const f = htmlField();
    if (ed && f && !f.disabled) f.value = storedHTML();
  }

  function changed() {
    sync();
    const f = htmlField();
    if (f) f.dispatchEvent(new Event("input", { bubbles: true }));  // compose.js: dirty
  }

  function setHTML(html) {
    if (!ed) return;
    droppedRemote = 0;
    ed.setHTML(html || "");
    flushPendingImages();
    sync();
  }

  // -- images ---------------------------------------------------------------------------------

  async function uploadBlob(blob, name) {
    if (!IMAGE_TYPES.test(blob.type)) {
      status("Only PNG, JPEG, GIF and WebP images can be inserted");
      return null;
    }
    if (blob.size > IMAGE_MAX) {
      status("Images can be at most 5 MB each");
      return null;
    }
    status("Adding image…");
    try {
      const resp = await fetch(imageBase, {
        method: "POST",
        headers: { "Content-Type": blob.type, "X-CSRF-Token": csrf(),
                   "X-Filename": encodeURIComponent(name || "") },
        body: blob,
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        status(data.message || "The image could not be added");
        return null;
      }
      status("Image added");
      return data.url;
    } catch (_) {
      status("The image could not be added (offline?)");
      return null;
    }
  }

  async function insertFiles(files) {
    for (const file of files) {
      const url = await uploadBlob(file, file.name);
      if (url && ed) {
        ed.insertImage(url, { alt: file.name || "image", style: "max-width: 100%" });
        changed();
      }
    }
  }

  function dataUrlToBlob(url) {
    const m = url.match(/^data:([^;]+);base64,(.*)$/);
    if (!m) return null;
    const bin = atob(m[2]);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    return new Blob([bytes], { type: m[1] });
  }

  function flushPendingImages() {
    const imgs = pendingImages;
    pendingImages = [];
    setTimeout(async () => {
      for (const img of imgs) {
        if (!root || !root.contains(img)) continue;
        const blob = dataUrlToBlob(img.getAttribute("src") || "");
        const url = blob ? await uploadBlob(blob, img.getAttribute("alt") || "") : null;
        if (url) img.setAttribute("src", url);
        else img.remove();
        changed();
      }
    }, 0);
  }

  // -- toolbar state --------------------------------------------------------------------------

  function currentBlock() {
    if (!ed) return null;
    let node = ed.getSelection().startContainer;
    if (node && node.nodeType !== 1) node = node.parentNode;
    while (node && node !== root) {
      if (/^(DIV|P|H[1-6]|LI|TD|TH|BLOCKQUOTE|PRE)$/.test(node.nodeName)) return node;
      node = node.parentNode;
    }
    return null;
  }

  function closestInRoot(sel) {
    if (!ed) return null;
    let node = ed.getSelection().startContainer;
    if (node && node.nodeType !== 1) node = node.parentNode;
    const found = node && node.closest ? node.closest(sel) : null;
    return found && root.contains(found) ? found : null;
  }

  function press(name, on) {
    const b = toolbar() && toolbar().querySelector(`[data-ed="${name}"]`);
    if (b) b.setAttribute("aria-pressed", on ? "true" : "false");
  }

  function updateState() {
    if (!ed || !toolbar()) return;
    const path = ed.getPath();
    press("bold", ed.hasFormat("B"));
    press("italic", ed.hasFormat("I"));
    press("underline", ed.hasFormat("U"));
    press("strike", ed.hasFormat("S"));
    press("ul", /\bUL\b/.test(path));
    press("ol", /\bOL\b/.test(path));
    press("quote", /\bBLOCKQUOTE\b/.test(path));
    const block = currentBlock();
    const align = block ? (block.style.textAlign || "") : "";
    press("left", align === "left");
    press("center", align === "center");
    press("right", align === "right");
    const dir = block ? (block.getAttribute("dir") || "") : "";
    press("ltr", dir === "ltr");
    press("rtl", dir === "rtl");
    const sel = $("select[data-ed=block]", toolbar());
    if (sel && block) {
      const tag = block.nodeName.toLowerCase();
      sel.value = /^h[1-3]$/.test(tag) ? tag : "div";
    }
    const tools = $(".ed-table-tools", toolbar());
    if (tools) tools.hidden = !closestInRoot("td, th");
  }

  // -- commands -------------------------------------------------------------------------------

  function toggle(tag, on, off) {
    if (ed.hasFormat(tag)) ed[off](); else ed[on]();
  }

  function setBlockTag(tag) {
    ed.modifyBlocks((frag) => {
      const blocks = frag.querySelectorAll("div, p, h1, h2, h3, h4, h5, h6");
      for (const b of Array.from(blocks)) {
        if (b.querySelector("div, p, h1, h2, h3, h4, h5, h6, ul, ol, table, blockquote")) continue;
        if (b.closest("li, td, th")) continue;
        const n = document.createElement(tag);
        for (const a of Array.from(b.attributes)) n.setAttribute(a.name, a.value);
        while (b.firstChild) n.appendChild(b.firstChild);
        b.replaceWith(n);
      }
      return frag;
    });
  }

  function indent(delta) {
    if (/\b(UL|OL)\b/.test(ed.getPath())) {
      if (delta > 0) ed.increaseListLevel(); else ed.decreaseListLevel();
      return;
    }
    ed.forEachBlock((block) => {
      const rtl = getComputedStyle(block).direction === "rtl";
      const prop = rtl ? "marginRight" : "marginLeft";
      const value = Math.max(0, (parseInt(block.style[prop], 10) || 0) + delta);
      block.style[prop] = value ? value + "px" : "";
    }, true);
  }

  function setDirection(dir) {
    const block = currentBlock();
    const current = block ? block.getAttribute("dir") : null;
    ed.setTextDirection(current === dir ? "auto" : dir);
    if (dir === "rtl" && current !== "rtl") ed.setTextAlignment("");
  }

  function normalizeLink(raw) {
    const url = String(raw || "").trim();
    if (!url) return null;
    if (/^(https?:\/\/|mailto:)\S+$/i.test(url)) return url;
    if (/^[^\s@/:]+@[^\s@/:]+\.[^\s@/:]+$/.test(url)) return "mailto:" + url;
    if (/^[a-z][a-z0-9+.-]*:/i.test(url)) return null;   // javascript:, data:, ...
    if (/^[^\s]+\.[^\s]+$/.test(url)) return "https://" + url;
    return null;
  }

  function tableHTML(rows, cols) {
    const cell = '<td style="border: 1px solid #8c959f; padding: 4px 6px; min-width: 4em; ' +
      'vertical-align: top"><br></td>';
    const row = "<tr>" + cell.repeat(cols) + "</tr>";
    return '<table style="border-collapse: collapse" border="1" cellpadding="4"><tbody>' +
      row.repeat(rows) + "</tbody></table><div><br></div>";
  }

  function tableOp(op) {
    const cell = closestInRoot("td, th");
    if (!cell) return;
    const row = cell.parentNode;
    const table = cell.closest("table");
    const index = Array.from(row.children).indexOf(cell);
    ed.saveUndoState();
    if (op === "row-add") {
      const copy = row.cloneNode(true);
      copy.querySelectorAll("td, th").forEach((c) => { c.innerHTML = "<br>"; });
      row.after(copy);
    } else if (op === "row-del") {
      if (table.rows.length <= 1) table.remove(); else row.remove();
    } else {
      for (const r of Array.from(table.rows)) {
        const c = r.children[Math.min(index, r.children.length - 1)];
        if (!c) continue;
        if (op === "col-add") {
          const n = c.cloneNode(false);
          n.innerHTML = "<br>";
          c.after(n);
        } else if (r.children.length <= 1) {
          table.remove();
          break;
        } else {
          c.remove();
        }
      }
    }
    changed();
    updateState();
  }

  // -- popovers -------------------------------------------------------------------------------

  function closePops(except) {
    const tb = toolbar();
    if (!tb) return;
    tb.querySelectorAll(".ed-pop").forEach((p) => {
      if (p.dataset.pop === except) return;
      p.hidden = true;
      const b = tb.querySelector(`[data-ed="${p.dataset.pop}"]`);
      if (b) b.setAttribute("aria-expanded", "false");
    });
  }

  function openPop(name) {
    const tb = toolbar();
    const pop = tb.querySelector(`[data-pop="${name}"]`);
    const btn = tb.querySelector(`[data-ed="${name}"]`);
    if (!pop) return;
    const opening = pop.hidden;
    closePops(name);
    pop.hidden = !opening;
    if (btn) btn.setAttribute("aria-expanded", opening ? "true" : "false");
    if (!opening) return;
    if (name === "link") {
      const a = closestInRoot("a");
      const input = $(".ed-link-url", pop);
      input.value = a ? a.getAttribute("href") || "" : "";
      $(".ed-link-error", pop).textContent = "";
      input.focus();
    } else {
      const first = pop.querySelector("input, button");
      if (first) first.focus();
    }
  }

  function applyLink() {
    const pop = $('[data-pop="link"]', toolbar());
    const url = normalizeLink($(".ed-link-url", pop).value);
    if (!url) {
      $(".ed-link-error", pop).textContent = "Use an http(s) address or an email address.";
      return;
    }
    closePops();
    ed.focus();
    ed.makeLink(url);
    changed();
  }

  function command(name, el) {
    if (!ed) return;
    switch (name) {
      case "undo": ed.undo(); break;
      case "redo": ed.redo(); break;
      case "bold": toggle("B", "bold", "removeBold"); break;
      case "italic": toggle("I", "italic", "removeItalic"); break;
      case "underline": toggle("U", "underline", "removeUnderline"); break;
      case "strike": toggle("S", "strikethrough", "removeStrikethrough"); break;
      case "clear": ed.removeAllFormatting(); break;
      case "ul": if (/\bUL\b/.test(ed.getPath())) ed.removeList(); else ed.makeUnorderedList(); break;
      case "ol": if (/\bOL\b/.test(ed.getPath())) ed.removeList(); else ed.makeOrderedList(); break;
      case "indent": indent(40); break;
      case "outdent": indent(-40); break;
      case "quote":
        if (/\bBLOCKQUOTE\b/.test(ed.getPath())) ed.decreaseQuoteLevel(); else ed.increaseQuoteLevel();
        break;
      case "left": case "center": case "right": ed.setTextAlignment(name); break;
      case "ltr": case "rtl": setDirection(name); break;
      case "hr": ed.insertElement(document.createElement("hr")); break;
      case "image": { const f = $(".ed-file", toolbar()); if (f) f.click(); return; }
      case "color": case "highlight": case "link": case "table": openPop(name); return;
      case "row-add": case "row-del": case "col-add": case "col-del": tableOp(name); return;
      case "plain": togglePlain(); return;
      default: return;
    }
    ed.focus();
    changed();
    updateState();
  }

  // -- plain text mode ------------------------------------------------------------------------

  function escapeText(s) {
    return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  }

  function togglePlain() {
    const hf = htmlField(), pf = plainField(), tb = toolbar();
    if (!hf || !pf || !ed) return;
    const toPlain = !hf.disabled;
    if (toPlain) {
      sync();
      const text = root.innerText.replace(/\n$/, "");
      plainSnapshot = { html: hf.value, text };
      pf.value = text;
    } else {
      const text = pf.value;
      const html = plainSnapshot && plainSnapshot.text === text ? plainSnapshot.html
        : text.split("\n").map((l) => `<div dir="auto">${escapeText(l) || "<br>"}</div>`).join("");
      setHTML(html);
    }
    hf.disabled = toPlain;
    pf.disabled = !toPlain;
    pf.hidden = !toPlain;
    root.hidden = toPlain;
    tb.querySelectorAll(".ed-group:not(.ed-end)").forEach((g) => { g.hidden = toPlain; });
    if (!toPlain) updateState();
    press("plain", toPlain);
    (toPlain ? pf : root).focus();
    changed();
    pf.dispatchEvent(new Event("input", { bubbles: true }));
  }

  // -- setup ----------------------------------------------------------------------------------

  function init() {
    const el = document.getElementById("compose-body");
    if (!el || el === root || !window.Squire) return;
    if (ed) { try { ed.destroy(); } catch (_) { /* old form already gone */ } }
    root = el;
    imageBase = el.dataset.imageUrl || "";
    ed = new window.Squire(el, {
      blockTag: "DIV",
      blockAttributes: { dir: "auto" },
      classNames: { color: "mh-color", fontFamily: "mh-font", fontSize: "mh-size",
                    highlight: "mh-highlight" },
      sanitizeToDOMFragment: sanitizeToFragment,
      addLinks: true,
      didError: () => {},
    });
    const hf = htmlField();
    setHTML(hf ? hf.value : "");
    el.dataset.editorReady = "1"; // typing before this would be replaced by the draft's text
    if (droppedRemote) status("Remote images in the quoted message are left out");
    ed.addEventListener("input", changed);
    ed.addEventListener("pathChange", updateState);
    ed.addEventListener("select", updateState);
    ed.addEventListener("cursor", updateState);
    ed.addEventListener("undoStateChange", (e) => {
      const tb = toolbar();
      if (!tb) return;
      $('[data-ed="undo"]', tb).disabled = !e.detail.canUndo;
      $('[data-ed="redo"]', tb).disabled = !e.detail.canRedo;
    });
    ed.addEventListener("willPaste", () => {
      if (droppedRemote) status("Remote images were left out of the paste");
      droppedRemote = 0;
      if (pendingImages.length) flushPendingImages();
    });
    ed.addEventListener("pasteImage", (e) => {
      const items = Array.from((e.detail.clipboardData || {}).items || []);
      insertFiles(items.filter((i) => i.kind === "file").map((i) => i.getAsFile()).filter(Boolean));
    });
    ed.setKeyHandler(CTRL + "k", (self, event) => { event.preventDefault(); openPop("link"); });
    el.addEventListener("drop", (e) => {
      const files = Array.from((e.dataTransfer && e.dataTransfer.files) || [])
        .filter((f) => f.type.startsWith("image/"));
      if (!files.length) return;
      e.preventDefault();
      insertFiles(files);
    });
    updateState();
  }

  document.addEventListener("htmx:load", init);
  document.addEventListener("DOMContentLoaded", init);
  // The form was swapped out (another message opened): let the old editor go.
  document.addEventListener("htmx:afterSwap", () => {
    if (ed && root && !document.contains(root)) {
      try { ed.destroy(); } catch (_) { /* already detached */ }
      ed = null;
      root = null;
    }
  });

  document.addEventListener("mousedown", (e) => {
    // Keep the editor's selection when a toolbar button is pressed.
    const b = e.target instanceof Element && e.target.closest(".ed-btn, .ed-swatch, .ed-swatch-none");
    if (b && b.closest("#compose-toolbar")) e.preventDefault();
  });

  document.addEventListener("click", (e) => {
    const t = e.target instanceof Element ? e.target : null;
    const tb = toolbar();
    if (!t || !tb) return;
    if (!tb.contains(t)) {
      if (!t.closest(".ed-pop")) closePops();
      return;
    }
    const sw = t.closest("[data-color]");
    if (sw) {
      const pop = sw.closest(".ed-pop");
      const color = sw.dataset.color || null;
      closePops();
      ed.focus();
      if (pop.dataset.pop === "color") ed.setTextColor(color); else ed.setHighlightColor(color);
      changed();
      return;
    }
    const link = t.closest("[data-ed-link]");
    if (link) {
      if (link.dataset.edLink === "apply") applyLink();
      else { closePops(); ed.focus(); ed.removeLink(); changed(); }
      return;
    }
    if (t.closest("[data-ed-table]")) {
      const pop = t.closest(".ed-pop");
      const rows = Math.min(50, Math.max(1, parseInt($(".ed-table-rows", pop).value, 10) || 2));
      const cols = Math.min(20, Math.max(1, parseInt($(".ed-table-cols", pop).value, 10) || 2));
      closePops();
      ed.focus();
      ed.insertHTML(tableHTML(rows, cols));
      changed();
      return;
    }
    const btn = t.closest("button[data-ed]");
    if (btn && !btn.disabled) command(btn.dataset.ed, btn);
  });

  document.addEventListener("change", (e) => {
    const t = e.target;
    if (!(t instanceof Element) || !t.closest("#compose-toolbar") || !ed) return;
    if (t.matches("select[data-ed=block]")) { setBlockTag(t.value); ed.focus(); changed(); }
    else if (t.matches("select[data-ed=size]")) { ed.setFontSize(t.value || null); ed.focus(); changed(); }
    else if (t.matches(".ed-file")) { insertFiles(Array.from(t.files || [])); t.value = ""; }
  });

  document.addEventListener("keydown", (e) => {
    const tb = toolbar();
    if (!tb || !(e.target instanceof Element) || !tb.contains(e.target)) return;
    if (e.key === "Escape") { closePops(); if (ed) ed.focus(); return; }
    if (e.key === "Enter" && e.target.matches(".ed-link-url")) { e.preventDefault(); applyLink(); return; }
    if (e.key === "Enter" && e.target.matches(".ed-table-rows, .ed-table-cols")) {
      e.preventDefault();
      $("[data-ed-table]", tb).click();
      return;
    }
    if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") return;
    if (e.target.closest(".ed-pop") || e.target.matches("select")) return;
    const items = Array.from(tb.querySelectorAll(".ed-btn, .ed-select"))
      .filter((b) => !b.disabled && b.offsetParent !== null);
    const i = items.indexOf(e.target);
    if (i < 0) return;
    e.preventDefault();
    const rtl = getComputedStyle(tb).direction === "rtl";
    const step = (e.key === "ArrowRight") !== rtl ? 1 : -1;
    items[(i + step + items.length) % items.length].focus();
  });

  window.mhEditor = {
    sync,
    setHTML,
    isPlain: () => !!(htmlField() && htmlField().disabled),
    setPlain: (text) => { const p = plainField(); if (p) p.value = text; },
  };
})();

// Live preview on the Appearance page: changes <html data-theme> and the colour variables
// before saving. The server re-validates everything on save. (No inline scripts: CSP.)
(() => {
  const FONT = { small: 13, medium: 14, large: 16, "x-large": 18 };
  const varName = (t) => "--" + t.replace(/_/g, "-");
  const textOn = (hex) => {
    const ch = (i) => {
      const s = parseInt(hex.slice(i, i + 2), 16) / 255;
      return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
    };
    const l = 0.2126 * ch(1) + 0.7152 * ch(3) + 0.0722 * ch(5);
    return (l + 0.05) / 0.05 >= 1.05 / (l + 0.05) ? "#000000" : "#ffffff";
  };

  function preview(form) {
    const root = document.documentElement;
    const preset = form.querySelector("input[name=preset]:checked");
    if (preset) root.dataset.theme = preset.value;
    const size = form.querySelector("input[name=font_size]:checked");
    if (size) root.style.setProperty("--font-size", FONT[size.value] + "px");
    const custom = form.querySelector("input[name=use_custom]");
    for (const input of form.querySelectorAll("input[data-token]")) {
      const token = input.dataset.token;
      if (custom && custom.checked) {
        root.style.setProperty(varName(token), input.value);
        if (token === "accent") root.style.setProperty("--accent-fg", textOn(input.value));
        if (token === "topbar_bg") root.style.setProperty("--topbar-fg", textOn(input.value));
      } else {
        root.style.removeProperty(varName(token));
        if (token === "accent") root.style.removeProperty("--accent-fg");
        if (token === "topbar_bg") root.style.removeProperty("--topbar-fg");
      }
    }
  }

  document.addEventListener("input", (e) => {
    const form = e.target instanceof Element && e.target.closest("#appearance-form");
    if (form) preview(form);
  });
  document.addEventListener("change", (e) => {
    const form = e.target instanceof Element && e.target.closest("#appearance-form");
    if (form) preview(form);
  });
})();

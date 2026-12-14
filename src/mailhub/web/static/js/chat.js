// Chats tab (/ui/chat/manage): a chosen icon picture is read in the page and sent with the form
// as a data: URL (the server checks it is really a PNG, JPEG, GIF or WebP picture).
(() => {
  document.addEventListener("change", (e) => {
    const input = e.target;
    if (!(input instanceof HTMLInputElement) || !input.matches("[data-chat-icon-file]")) return;
    const form = input.closest("form");
    if (!form) return;
    const value = form.querySelector("[data-chat-icon-value]");
    const preview = form.querySelector("[data-chat-icon-preview]");
    const error = form.querySelector("[data-chat-icon-error]");
    const show = (message) => {
      if (error) { error.textContent = message; error.hidden = !message; }
    };
    value.value = "";
    if (preview) preview.hidden = true;
    show("");
    const file = input.files && input.files[0];
    if (!file) return;
    const max = Number(input.dataset.maxBytes) || 200000;
    if (file.size > max) {
      show(`The picture is too big: at most ${Math.round(max / 1000)} KB.`);
      input.value = "";
      return;
    }
    const reader = new FileReader();
    reader.onload = () => {
      value.value = String(reader.result || "");
      if (preview) { preview.src = value.value; preview.hidden = false; }
    };
    reader.onerror = () => show("The picture could not be read.");
    reader.readAsDataURL(file);
  });
})();

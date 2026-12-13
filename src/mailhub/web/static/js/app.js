// mailhub client glue. Keep this small: behaviour lives in server-rendered HTMX partials.
document.addEventListener("htmx:responseError", (e) => {
  const box = document.getElementById("notices");
  if (!box) return;
  let msg = "Something went wrong.";
  try { msg = JSON.parse(e.detail.xhr.responseText).message || msg; } catch (_) {}
  const div = document.createElement("div");
  div.className = "banner error";
  div.setAttribute("role", "alert");
  div.textContent = msg;  // textContent: never HTML from the server here
  box.replaceChildren(div);
});

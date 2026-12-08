// Opens a <dialog> HTMX loads into #modal as a modal (Esc and Cancel close it), and
// empties #modal once it closes. The only script the GUI has besides htmx.
document.addEventListener("htmx:afterSwap", (event) => {
  const target = event.detail.target;
  if (target.id !== "modal") return;
  const dialog = target.querySelector("dialog");
  if (!dialog) return;
  dialog.addEventListener("close", () => target.replaceChildren(), { once: true });
  dialog.showModal();
});

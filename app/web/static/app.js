// The only script the GUI has besides htmx. Everything works without it, just without the
// modals and the "Are you sure?" step.

// Opens a <dialog> HTMX loads into #modal as a modal (Esc and Cancel close it), and
// empties #modal once it closes.
document.addEventListener("htmx:afterSwap", (event) => {
  const target = event.detail.target;
  if (target.id !== "modal") return;
  const dialog = target.querySelector("dialog");
  if (!dialog) return;
  dialog.addEventListener("close", () => target.replaceChildren(), { once: true });
  dialog.showModal();
});

// A submit button with data-confirm asks first, in the #confirm dialog (base.html):
// data-confirm is the question, data-confirm-detail an optional line under it, and
// data-confirm-button the label of the button that goes ahead (default: the button's own).
const confirmed = new WeakSet();
document.addEventListener("submit", (event) => {
  const button = event.submitter;
  if (!button || !button.dataset.confirm) return;
  if (confirmed.has(button)) {
    confirmed.delete(button);
    return;
  }
  event.preventDefault();
  const dialog = document.getElementById("confirm");
  dialog.querySelector(".confirm-title").textContent = button.dataset.confirm;
  dialog.querySelector(".confirm-detail").textContent = button.dataset.confirmDetail || "";
  const ok = dialog.querySelector(".confirm-ok");
  ok.textContent = button.dataset.confirmButton || button.textContent.trim();
  dialog.returnValue = "";
  dialog.addEventListener(
    "close",
    () => {
      if (dialog.returnValue !== "ok") return;
      confirmed.add(button);
      button.form.requestSubmit(button); // keeps the button's name and value, if it has them
    },
    { once: true },
  );
  dialog.showModal();
  dialog.querySelector(".confirm-cancel").focus(); // Enter on a stray keypress cancels
});

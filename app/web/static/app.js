// The only script the GUI has besides htmx. Everything works without it, just without the
// modals, the "Are you sure?" step, banners that go away, "select all" checkboxes, closing the
// profile menu by clicking outside it, the offline page, Copy buttons beside new keys, and
// "Open in the app" (shown only on an iPhone or iPad).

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
// That button is red, for undoing or removing things; data-confirm-plain makes it an ordinary one.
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
  ok.classList.toggle("danger", !("confirmPlain" in button.dataset));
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

// The banner at the top of a page (base.html, from ?msg=): green ones fade out after a few
// seconds (not while the pointer is on them), red ones stay until closed. Either way msg
// leaves the address, so reloading or going back doesn't show it again.
const flash = document.querySelector(".page-flash");
if (flash) {
  const url = new URL(window.location.href);
  if (url.searchParams.has("msg")) {
    url.searchParams.delete("msg");
    history.replaceState(history.state, "", url);
  }
  const dismiss = () => {
    flash.classList.add("leaving");
    setTimeout(() => flash.remove(), 450); // after the fade (none with reduced motion)
  };
  const close = flash.querySelector(".flash-close");
  close.hidden = false;
  close.addEventListener("click", dismiss);
  if (flash.classList.contains("ok")) {
    // One timer at a time. When it fires it checks :hover too, since a pointer already on
    // the banner when the page loads never sends mouseenter; mouseleave starts it again.
    let timer;
    const dismissIn = (ms) => {
      clearTimeout(timer);
      timer = setTimeout(() => {
        if (!flash.matches(":hover")) dismiss();
      }, ms);
    };
    dismissIn(5000);
    flash.addEventListener("mouseenter", () => clearTimeout(timer));
    flash.addEventListener("mouseleave", () => dismissIn(2000));
  }
}

// A header checkbox with class select-all checks or unchecks every row checkbox in its table,
// and shows checked, unchecked or partly checked (indeterminate) as rows change.
for (const all of document.querySelectorAll("input.select-all")) {
  const table = all.closest("table");
  const rows = () => [...table.querySelectorAll("tbody input[type=checkbox]")];
  const sync = () => {
    const checked = rows().filter((box) => box.checked).length;
    all.checked = checked > 0 && checked === rows().length;
    all.indeterminate = checked > 0 && checked < rows().length;
  };
  all.hidden = false;
  all.addEventListener("change", () => {
    for (const box of rows()) box.checked = all.checked;
    all.indeterminate = false;
  });
  table.querySelector("tbody").addEventListener("change", sync);
  sync(); // the browser may restore row checks on Back
}

// A Copy button (data-copy: the id of the read-only box beside it, _copy_key.html) copies a
// key shown only once, and says so. It's hidden until now: without JavaScript there's nothing
// for it to do, and the box selects as usual. If the clipboard is refused (an http address,
// say), the key is selected instead, ready for the usual copy shortcut.
for (const button of document.querySelectorAll("button[data-copy]")) {
  const box = document.getElementById(button.dataset.copy);
  if (!box) continue;
  const status = button.parentElement.querySelector("[role=status]");
  const label = button.textContent;
  let timer;
  button.hidden = false;
  button.addEventListener("click", async () => {
    let copied = false;
    try {
      await navigator.clipboard.writeText(box.value);
      copied = true;
    } catch {
      box.focus();
      box.select();
    }
    button.textContent = copied ? "Copied" : "Selected";
    if (status) status.textContent = copied ? "Copied to the clipboard." : "Selected: copy it now.";
    clearTimeout(timer);
    timer = setTimeout(() => {
      button.textContent = label;
      if (status) status.textContent = "";
    }, 2000);
  });
}

// "Open in the app" (_open_in_app.html, data-ios-only) opens the iPhone app with a
// terminator:// link, which does nothing on a computer: hidden until here, and shown only on an
// iPhone or iPad. iPadOS Safari says it's a Mac by default; its touch screen gives it away.
const onIOS =
  /iPhone|iPad|iPod/.test(navigator.userAgent) ||
  (/Macintosh/.test(navigator.userAgent) && navigator.maxTouchPoints > 1);
if (onIOS) {
  for (const link of document.querySelectorAll("[data-ios-only]")) link.hidden = false;
}

// The service worker (/sw.js, from templates/sw.js): it shows an offline page when a page can't
// load, and keeps scripts and styles for next time. It needs HTTPS, or localhost.
if ("serviceWorker" in navigator) {
  window.addEventListener("load", () => {
    navigator.serviceWorker.register("/sw.js").catch(() => {}); // the site works without it
  });
}

// Totals: switching to "Split by: Preset" shows moving time instead of distance, which preset
// workouts mostly don't have (any other measure you chose stays). Runs before htmx sends the
// form, as a capturing listener.
document.addEventListener(
  "change",
  (event) => {
    const split = event.target;
    if (split.name !== "split" || !split.form || !split.form.elements.metric) return;
    const metric = split.form.elements.metric;
    if (split.value === "preset" && metric.value === "distance") metric.value = "time";
  },
  true,
);

// The profile menu (base.html) is a <details>: close it on a click outside it, or on Esc
// (focus goes back to its button). Not while a dialog is open, such as Log out's "Are you
// sure?": Esc and Cancel close the dialog, and focus goes back to Log out in the open menu.
const profile = document.querySelector("details.profile");
if (profile) {
  const dialogOpen = () => document.querySelector("dialog[open]") !== null;
  document.addEventListener("click", (event) => {
    if (!profile.open || profile.contains(event.target)) return;
    if (dialogOpen() || event.target.closest("dialog")) return;
    profile.open = false;
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || !profile.open || dialogOpen()) return;
    profile.open = false;
    profile.querySelector("summary").focus();
  });
}

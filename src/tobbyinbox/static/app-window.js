// Replace the browser's Back, Reload and address bar when TobbyInbox runs in a window of its own.
// DESIGN.md, "Installed as an app", lists the dead ends this file avoids.
(() => {
  const root = document.documentElement;
  const appWindow = matchMedia("(display-mode: standalone)");
  // Without an answer in this time, a reload would probably fail too.
  const REACHABLE_MS = 5000;
  const UNREACHABLE = "TobbyInbox cannot be reached. Check the connection and try again.";

  const inAppWindow = () => appWindow.matches || navigator.standalone === true;

  // Older browsers cannot tell whether there is a page to go back to.
  const canGoBack = () => window.navigation?.canGoBack ?? history.length > 1;

  function updateControls() {
    root.toggleAttribute("data-app-window", inAppWindow());
    for (const button of document.querySelectorAll("[data-app-back]")) button.hidden = !canGoBack();
  }

  function showProblem(message) {
    const main = document.querySelector("main");
    main.querySelector("[data-navigation-error]")?.remove();
    const note = document.createElement("p");
    note.dataset.navigationError = "";
    note.setAttribute("role", "alert");
    note.textContent = message;
    main.prepend(note);
    note.scrollIntoView({ block: "nearest" });
  }

  // Reload only if the server answers.
  //
  // On an iPhone, a failed load leaves the app window empty until the owner closes the app.
  // Any answer will do, including the 401 of a session that has ended.
  async function reload(button) {
    button.disabled = true;
    try {
      await fetch("/browser/status", { cache: "no-store", signal: AbortSignal.timeout(REACHABLE_MS) });
      location.reload();
    } catch {
      showProblem(UNREACHABLE);
    } finally {
      button.disabled = false;
    }
  }

  document.addEventListener("click", event => {
    const button = event.target.closest("[data-app-back], [data-app-reload]");
    if (button) return button.matches("[data-app-back]") ? history.back() : reload(button);

    // Another site in this window would leave no way back to TobbyInbox.
    const link = event.target.closest("a[href]");
    if (link && inAppWindow() && /^https?:$/.test(link.protocol) && link.origin !== location.origin) {
      link.target = "_blank";
      link.relList.add("noopener");
    }
  });

  // Keep the Chat input above the keyboard of iOS, which covers the page instead of shrinking it.
  //
  // Pinch zoom also makes the visual viewport smaller, so ignore it while the page is zoomed.
  // A difference of less than KEYBOARD_PX is a browser bar.
  const KEYBOARD_PX = 100;
  const view = window.visualViewport;
  function fitKeyboard() {
    const open = Math.abs(view.scale - 1) < 0.01 && window.innerHeight - view.height > KEYBOARD_PX;
    root.toggleAttribute("data-keyboard", open);
    root.style.setProperty("--visible-height", open ? view.height + "px" : "100dvh");
    const rem = parseFloat(getComputedStyle(root).fontSize);
    root.toggleAttribute("data-short", matchMedia("(pointer: coarse)").matches && view.height * view.scale < 15 * rem);
    // iOS has already scrolled the page to show the input at its old place.
    if (open && document.body.classList.contains("chat-workspace")) window.scrollTo(0, 0);
  }
  if (view) {
    view.addEventListener("resize", fitKeyboard);
    fitKeyboard();
  }

  appWindow.addEventListener("change", updateControls);
  for (const name of ["tobbyinbox:navigated", "pageshow", "popstate"]) window.addEventListener(name, updateControls);
  updateControls();
  window.TobbyInboxWindow = { UNREACHABLE, showProblem };
})();

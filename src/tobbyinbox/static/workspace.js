// Leave a page whose session has ended and return to it after sign-in.
function openSignIn() {
  location.assign("/sign-in?next=" + encodeURIComponent(location.pathname + location.search));
}

let browserStatusRequest;
async function refreshBrowserReminder() {
  const reminder = document.getElementById("browser-reminder");
  if (!reminder || document.hidden) return;
  browserStatusRequest?.abort();
  const request = new AbortController();
  browserStatusRequest = request;
  try {
    const response = await fetch("/browser/status", { cache: "no-store", signal: request.signal });
    if (response.status === 401) return openSignIn();
    if (!response.ok) return;
    const status = await response.json();
    if (!request.signal.aborted) reminder.hidden = !status.can_close;
  } catch {
    // Preserve the server-rendered state until the next successful check.
  }
}

window.addEventListener("focus", refreshBrowserReminder);
window.addEventListener("pageshow", refreshBrowserReminder);
document.addEventListener("visibilitychange", refreshBrowserReminder);
setInterval(refreshBrowserReminder, 15000);

async function refreshUnreadCounts() {
  try {
    const response = await fetch("/schedule/counts", { cache: "no-store" });
    if (response.status === 401) return openSignIn();
    if (!response.ok) return;

    const counts = await response.json();
    for (const badge of document.querySelectorAll("[data-unread]")) {
      const count = counts[badge.dataset.unread];
      badge.querySelector("[data-count]").textContent = count;
      badge.toggleAttribute("data-has-unread", count > 0);
      badge.hidden = false;
    }
  } catch {
    // Keep the last known counts when the scheduler is unavailable.
  }
}

refreshUnreadCounts();
setInterval(refreshUnreadCounts, 15000);
window.addEventListener("pageshow", (event) => {
  if (event.persisted) refreshUnreadCounts();
});

window.addEventListener("tobbyinbox:navigated", refreshUnreadCounts);

// Accept output only from the current document's isolated renderer.
window.addEventListener("message", event => {
  const frame = document.getElementById("diagram-renderer");
  if (!frame || event.source !== frame.contentWindow) return;
  const blocks = document.querySelectorAll(".document pre > code.language-mermaid");
  if (event.data === "diagrams-ready") {
    frame.contentWindow.postMessage(Array.from(blocks, block => block.textContent), "*");
    return;
  }
  const { index, svg } = event.data || {};
  if (!Number.isInteger(index) || !blocks[index] || typeof svg !== "string") return;
  const block = blocks[index];
  const image = new Image();
  image.alt = "Mermaid diagram";
  image.className = "library-diagram";
  image.onload = () => {
    const details = document.createElement("details");
    const summary = document.createElement("summary");
    summary.textContent = "Diagram source";
    block.parentElement.before(image, details);
    details.append(summary, block.parentElement);
  };
  image.src = "data:image/svg+xml;charset=utf-8," + encodeURIComponent(svg);
});

// Start only after the message handler exists, including on workspace tab changes.
function mountDiagrams() {
  const template = document.getElementById("diagram-template");
  if (template) template.replaceWith(template.content.cloneNode(true));
}
mountDiagrams();
window.addEventListener("tobbyinbox:navigated", mountDiagrams);

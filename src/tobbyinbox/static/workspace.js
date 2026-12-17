async function refreshUnreadCounts() {
  try {
    const response = await fetch("/schedule/counts", { cache: "no-store" });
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

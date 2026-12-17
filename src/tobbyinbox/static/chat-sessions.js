(() => {
  let cleanup;
  function mountChat() {
    if (!document.getElementById("chat")) return;
    const topic = "inbox";
    const mainSession = "main";
    const sessionsUrl = "/chat/sessions/" + topic;
    const chatElement = document.getElementById("chat");
    const sessionStatus = document.getElementById("current-session");
    const openButton = document.getElementById("open-sessions");
    const connectionStatus = document.getElementById("chat-connection");
    const dialog = document.getElementById("sessions-dialog");
    const list = document.getElementById("sessions-list");
    const status = document.getElementById("sessions-status");
    const newButton = document.getElementById("new-session");
    const dateFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });
    let active = chatElement.dataset.session;
    let requestedSession = null;
    let listRequest;

    const box = R2D2Box.mount(chatElement, {
      endpoint: "/chat",
      topic,
      session: active,
      WebSocket: window.TobbyInboxWorkspace?.ChatSocket,
    });
    cleanup = () => {
      listRequest?.abort();
      box.destroy();
    };

    function titleOf(session, preview) {
      return session === mainSession ? "Main" : preview || "Session " + session;
    }

    function showStatus(message) {
      status.textContent = message;
      status.hidden = !message;
    }

    function chooseSession(session, preview) {
      dialog.close();
      if (session === active) return;

      requestedSession = { session, title: titleOf(session, preview) };
      sessionStatus.textContent = "Switching session…";
      box.attach(topic, session);
    }

    function renderSession({ session, preview, turns, last_active }) {
      const item = document.createElement("li");
      const button = document.createElement("button");
      button.type = "button";
      button.className = "session-option";

      const title = document.createElement("span");
      title.className = "session-title";
      title.textContent = titleOf(session, preview);
      button.append(title);

      const meta = document.createElement("span");
      meta.className = "session-meta";
      const details = [];
      if (session === active) {
        button.setAttribute("aria-current", "true");
        details.push("Current session");
        sessionStatus.textContent = title.textContent;
      }
      if (session === mainSession && preview) details.push(preview);
      if (last_active) {
        details.push(turns === 1 ? "1 turn" : turns + " turns");
        details.push(dateFormat.format(last_active * 1000));
      }
      if (details.length) {
        meta.textContent = details.join(" · ");
        button.append(meta);
      }

      button.addEventListener("click", () => chooseSession(session, preview));
      item.append(button);
      return item;
    }

    openButton.addEventListener("click", async () => {
      dialog.showModal();
      list.replaceChildren();
      showStatus("Loading sessions…");
      listRequest = new AbortController();
      const signal = listRequest.signal;
      try {
        const response = await fetch(sessionsUrl, { cache: "no-store", signal });
        if (!response.ok) throw new Error("Session listing failed");
        const { sessions } = await response.json();
        if (signal.aborted) return;

        if (!sessions.some(({ session }) => session === mainSession)) {
          sessions.push({ session: mainSession });
        }
        list.replaceChildren(...sessions.map(renderSession));
        showStatus("");
      } catch (error) {
        if (!signal.aborted) showStatus("Couldn't load sessions. Close and reopen to try again.");
      }
    });

    dialog.addEventListener("close", () => listRequest?.abort());

    newButton.addEventListener("click", async () => {
      listRequest?.abort();
      newButton.disabled = true;
      list.inert = true;
      showStatus("Creating session…");
      try {
        const response = await fetch(sessionsUrl, { method: "POST" });
        if (!response.ok) throw new Error("Session creation failed");
        const { session } = await response.json();
        if (dialog.open) chooseSession(session);
      } catch {
        showStatus("Couldn't create a session. Try again.");
      } finally {
        newButton.disabled = false;
        list.inert = false;
      }
    });

    function hideOpeningPrompt() {
      const firstPrompt = chatElement.querySelector(".r2d2-message-user .r2d2-content");
      if (firstPrompt?.textContent === chatElement.dataset.openingPrompt) {
        firstPrompt.parentElement.remove();
      }
    }

    box.on("turn_prompt", ({ text }) => {
      if (text === chatElement.dataset.openingPrompt) hideOpeningPrompt();
    });

    box.on("disconnected", () => {
      connectionStatus.textContent = "Reconnecting to Chat…";
      connectionStatus.hidden = false;
    });

    box.on("attached", ({ session }) => {
      hideOpeningPrompt();
      if (requestedSession && session !== requestedSession.session) return;

      const selected = requestedSession;
      if (selected || active !== session) sessionStatus.textContent = selected?.title || titleOf(session);
      requestedSession = null;
      active = session;
      connectionStatus.hidden = true;

      const secure = location.protocol === "https:" ? "; Secure" : "";
      document.cookie = "tobbyinbox_session=" + encodeURIComponent(session) +
        "; Path=/; Max-Age=31536000; SameSite=Strict" + secure;
      if (selected && document.activeElement === document.body) openButton.focus();
    });
    openButton.disabled = false;
  }
  window.addEventListener("tobbyinbox:before-navigate", () => {
    cleanup?.();
    cleanup = null;
  });
  window.addEventListener("tobbyinbox:navigated", mountChat);
  mountChat();
})();

(() => {
  const endpoint = new URL("/chat/ws", location.href);
  endpoint.protocol = location.protocol === "https:" ? "wss:" : "ws:";
  const CONNECT_TIMEOUT_MS = 25000;
  const CHAT_ATTACH_TIMEOUT_MS = 4000;
  let socket = null;
  let probeTimer = null;
  let nextId = 0;
  const channels = new Map();

  function decode(data) {
    try { return JSON.parse(data); } catch { return null; }
  }

  function connectionLost(connection) {
    if (socket !== connection) return;
    socket = null;
    clearTimeout(probeTimer);
    probeTimer = null;
    const lost = [...channels.values()];
    channels.clear();
    lost.forEach(channel => channel.close());
  }

  function restartConnection(connection) {
    if (socket !== connection) return;
    // Notify the logical channels now. Firefox may take time to deliver the close event.
    connectionLost(connection);
    connection.close();
  }

  function checkConnection() {
    const connection = socket;
    if (document.visibilityState !== "visible" || connection?.readyState !== WebSocket.OPEN ||
        !channels.has("chat") || probeTimer !== null) return;
    send({ event: "ping" });
    probeTimer = setTimeout(() => restartConnection(connection), CHAT_ATTACH_TIMEOUT_MS);
  }

  document.addEventListener("visibilitychange", checkConnection);
  window.addEventListener("pageshow", event => {
    if (event.persisted) checkConnection();
  });

  function send(frame) {
    if (socket?.readyState === WebSocket.OPEN) socket.send(JSON.stringify(frame));
  }

  function disconnect(channel, notify = true) {
    if (channels.get(channel.name) !== channel) return;
    channels.delete(channel.name);
    send({ channel: channel.name, id: channel.id, event: "close" });
    if (notify) channel.close();
  }

  function requestChannel(channel) {
    if (channels.get(channel.name) !== channel) return;
    channel.opening?.();
    send({ channel: channel.name, id: channel.id, event: "open", token: channel.token });
  }

  function openChannel(name, handlers, token) {
    const existing = channels.get(name);
    if (existing) disconnect(existing);
    const channel = { name, id: ++nextId, token, ...handlers };
    channels.set(name, channel);
    if (socket?.readyState === WebSocket.OPEN) {
      queueMicrotask(() => requestChannel(channel));
    } else if (!socket || socket.readyState >= WebSocket.CLOSING) {
      const connection = new WebSocket(endpoint, "tobbyinbox.workspace.v1");
      socket = connection;
      connection.onopen = () => {
        if (socket === connection) channels.forEach(requestChannel);
      };
      connection.onmessage = ({ data }) => {
        if (socket !== connection) return;
        const frame = decode(data);
        if (frame?.event === "pong") {
          clearTimeout(probeTimer);
          probeTimer = null;
          return;
        }
        const target = channels.get(frame?.channel);
        if (!target || target.id !== frame.id) return;
        if (frame.event === "open") target.open();
        if (frame.event === "message") target.message(frame.data);
        if (frame.event === "close") disconnect(target);
      };
      connection.onclose = () => connectionLost(connection);
    }
    return {
      send: data => {
        if (channels.get(name) === channel) send({ channel: name, id: channel.id, event: "message", data });
      },
      close: () => disconnect(channel, false),
      restart: () => {
        if (channels.get(name) === channel && socket) restartConnection(socket);
      },
    };
  }

  // r2d2box uses the browser WebSocket interface, including its readyState values.
  class ChatSocket {
    constructor() {
      this.readyState = WebSocket.CONNECTING;
      this.waitingFor = null;
      this.channel = openChannel("chat", {
        opening: () => this.watch(CHAT_ATTACH_TIMEOUT_MS),
        open: () => {
          this.readyState = WebSocket.OPEN;
          this.onopen?.();
        },
        message: data => {
          const reply = decode(data);
          if (reply?.type === "attached" && (!this.waitingFor || reply.session === this.waitingFor)) {
            clearTimeout(this.watchdog);
          }
          this.onmessage?.({ data });
        },
        close: () => this.didClose(),
      });
      this.watch(CONNECT_TIMEOUT_MS);
    }

    watch(duration) {
      clearTimeout(this.watchdog);
      this.watchdog = setTimeout(() => this.channel.restart(), duration);
    }

    send(data) {
      const command = decode(data);
      if (command?.type === "attach") {
        this.waitingFor = command.session;
        this.watch(CHAT_ATTACH_TIMEOUT_MS);
      }
      this.channel.send(data);
    }

    didClose() {
      if (this.readyState === WebSocket.CLOSED) return;
      this.readyState = WebSocket.CLOSED;
      clearTimeout(this.watchdog);
      this.onclose?.();
    }

    close() {
      this.channel.close();
      this.didClose();
    }
  }
  window.TobbyInboxWorkspace = { ChatSocket };

  let viewerRelay;
  function unmountViewer() {
    viewerRelay?.close();
    viewerRelay = null;
  }

  // Install the listener before loading the iframe.
  window.addEventListener("message", event => {
    const frame = document.querySelector("iframe[data-viewer-url]");
    if (!frame || event.source !== frame.contentWindow ||
        event.data?.type !== "tabbraid-viewer:connect" || event.data.version !== 1 ||
        event.ports.length !== 1) return;

    const target = new URL(frame.dataset.viewerUrl);
    if (event.origin !== target.origin) return;
    unmountViewer();
    const [port] = event.ports;
    const channel = openChannel("viewer", {
      open: () => port.postMessage({ type: "ready" }),
      message: data => port.postMessage(data),
      close: () => {
        port.postMessage({ type: "closed" });
        port.close();
      },
    }, target.searchParams.get("token"));
    port.onmessage = ({ data }) => {
      if (typeof data === "string") channel.send(data);
    };
    viewerRelay = { close: () => { channel.close(); port.close(); } };
  });

  function mountViewer() {
    const frame = document.querySelector("iframe[data-viewer-url]");
    if (frame) frame.src = frame.dataset.viewerUrl;
  }

  function workspaceUrl(url) {
    return url.origin === location.origin &&
      /^\/(?:browser(?:\/shared\/[^/]+)?)?$/.test(url.pathname);
  }

  let pending;
  async function navigate(url, options = {}, push = true) {
    pending?.abort();
    const request = new AbortController();
    pending = request;
    try {
      const response = await fetch(url, { ...options, signal: request.signal });
      const target = new URL(response.url);
      if (!response.headers.get("content-type")?.includes("text/html")) {
        if (!options.method) return location.assign(url);
        const error = await response.json();
        throw new Error(error.detail || "The browser action failed.");
      }
      const page = new DOMParser().parseFromString(await response.text(), "text/html");
      if (request.signal.aborted) return;
      const main = page.querySelector("main");
      const header = page.querySelector(".workspace-header");
      if (!main || !header || (response.ok && !workspaceUrl(target))) return location.assign(target);

      window.dispatchEvent(new Event("tobbyinbox:before-navigate"));
      unmountViewer();
      document.querySelector("main").replaceWith(main);
      document.querySelector(".workspace-header").replaceWith(header);
      document.body.className = page.body.className;
      document.title = page.title;
      if (push && response.ok) history.pushState(null, "", target);
      mountViewer();
      window.dispatchEvent(new Event("tobbyinbox:navigated"));
    } catch (error) {
      if (request.signal.aborted) return;
      const main = document.querySelector("main");
      main.querySelector("[data-navigation-error]")?.remove();
      const message = document.createElement("p");
      message.dataset.navigationError = "";
      message.setAttribute("role", "alert");
      message.textContent = error.message;
      main.prepend(message);
    }
  }

  document.addEventListener("click", event => {
    const link = event.target.closest("a[href]");
    if (!link || event.defaultPrevented || event.button !== 0 ||
        event.altKey || event.ctrlKey || event.metaKey || event.shiftKey ||
        link.hasAttribute("download") || !workspaceUrl(new URL(link.href))) return;
    if (link.target && link.target !== "_self" && !link.pathname.startsWith("/browser/shared/")) return;
    event.preventDefault();
    navigate(link.href);
  });

  document.addEventListener("submit", event => {
    const form = event.target;
    const action = new URL(form.action);
    if (event.defaultPrevented || form.method !== "post" || action.origin !== location.origin ||
        !/^\/browser\/(?:start|finish|shared\/[^/]+\/(?:done|reopen))$/.test(action.pathname)) return;
    event.preventDefault();
    navigate(action, { method: "POST", body: new URLSearchParams(new FormData(form)) });
  });

  window.addEventListener("popstate", () => {
    if (workspaceUrl(new URL(location.href))) navigate(location.href, {}, false);
    else location.reload();
  });
  mountViewer();
})();

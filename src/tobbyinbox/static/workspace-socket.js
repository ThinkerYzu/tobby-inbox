(() => {
  const endpoint = new URL("/chat/ws", location.href);
  endpoint.protocol = location.protocol === "https:" ? "wss:" : "ws:";
  let socket = null;
  let nextId = 0;
  const channels = new Map();

  // The browser does not tell why a WebSocket closed. Ask once whether this browser is still signed in.
  async function checkSignIn() {
    try {
      const response = await fetch("/browser/status", { cache: "no-store" });
      if (response.status === 401) openSignIn();
    } catch {
      // The server is unreachable. The chat reports that and reconnects.
    }
  }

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
        let frame;
        try { frame = JSON.parse(data); } catch { return; }
        const target = channels.get(frame.channel);
        if (!target || target.id !== frame.id) return;
        if (frame.event === "open") target.open();
        if (frame.event === "message") target.message(frame.data);
        if (frame.event === "close") disconnect(target);
      };
      connection.onclose = () => {
        if (socket !== connection) return;
        socket = null;
        const lost = [...channels.values()];
        channels.clear();
        lost.forEach(target => target.close());
        checkSignIn();
      };
    }
    return {
      send: data => {
        if (channels.get(name) === channel) send({ channel: name, id: channel.id, event: "message", data });
      },
      close: () => disconnect(channel, false),
    };
  }

  // r2d2box uses the browser WebSocket interface, including its readyState values.
  class ChatSocket {
    constructor() {
      this.readyState = WebSocket.CONNECTING;
      this.channel = openChannel("chat", {
        open: () => {
          this.readyState = WebSocket.OPEN;
          this.onopen?.();
        },
        message: data => this.onmessage?.({ data }),
        close: () => {
          this.readyState = WebSocket.CLOSED;
          this.onclose?.();
        },
      });
    }

    send(data) {
      this.channel.send(data);
    }

    close() {
      this.readyState = WebSocket.CLOSED;
      this.channel.close();
      this.onclose?.();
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
      (url.pathname === "/" || url.pathname === "/account" ||
        /^\/(?:todos|library|schedule)(?:\/|$)/.test(url.pathname) ||
        /^\/browser(?:\/shared\/[^/]+)?$/.test(url.pathname));
  }

  function headAssets(page) {
    return [...page.head.querySelectorAll("link[href], script[src]")]
      .map(node => node.getAttribute(node.tagName === "LINK" ? "href" : "src"))
      .join("\n");
  }

  let pending;
  async function navigate(url, options = {}, push = true) {
    pending?.abort();
    const request = new AbortController();
    pending = request;
    try {
      const response = await fetch(url, { ...options, signal: request.signal });
      if (response.status === 401) {
        return options.method ? openSignIn() : location.assign(url);
      }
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
      if (!main || !header || (response.ok && !workspaceUrl(target)) ||
          headAssets(page) !== headAssets(document)) return location.assign(target);

      window.dispatchEvent(new Event("tobbyinbox:before-navigate"));
      unmountViewer();
      document.querySelector('meta[name="referrer"]').content =
        page.querySelector('meta[name="referrer"]').content;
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
    if (link.hash && link.pathname === location.pathname && link.search === location.search) return;
    event.preventDefault();
    navigate(link.href);
  });

  document.addEventListener("submit", event => {
    const form = event.target;
    const action = new URL(form.action);
    if (event.defaultPrevented || form.method !== "post" || action.origin !== location.origin ||
        !/^\/browser\/(?:start|finish|shared\/[^/]+\/(?:done|reopen))$/.test(action.pathname)) return;
    event.preventDefault();
    navigate(action, { method: "POST", body: new URLSearchParams(new FormData(form, event.submitter)) });
  });

  window.addEventListener("popstate", () => {
    if (workspaceUrl(new URL(location.href))) navigate(location.href, {}, false);
    else location.reload();
  });
  mountViewer();
})();

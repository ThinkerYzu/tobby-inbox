// Only the sandbox sees Mermaid's DOM. Never send HTML into the workspace.
mermaid.initialize({
  theme: "dark",
  startOnLoad: false, securityLevel: "strict", htmlLabels: false,
  flowchart: { htmlLabels: false }, suppressErrorRendering: true,
});
window.addEventListener("message", async event => {
  if (event.source !== parent || !Array.isArray(event.data)) return;
  for (const [index, source] of event.data.entries()) {
    if (source.length > 50000 || /%%\s*\{|^\s*---|^\s*click\s|\bimg\s*:|<\s*(?:img|image|script)\b|url\s*\(/im.test(source)) continue;
    try {
      const { svg } = await mermaid.render("diagram" + index, source);
      parent.postMessage({ index, svg }, "*");
    } catch {
      // The workspace keeps the original code block.
    }
  }
}, { once: true });
parent.postMessage("diagrams-ready", "*");

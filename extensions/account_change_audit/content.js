(() => {
  const marker = "account-change-audit";
  if (window[marker]) return;
  window[marker] = true;

  function notify(kind, status, source) {
    window.postMessage({ source: marker, kind, status, source }, window.location.origin);
  }

  const originalFetch = window.fetch;
  window.fetch = async (...args) => {
    const response = await originalFetch(...args);
    const url = typeof args[0] === "string" ? args[0] : args[0]?.url;
    if (url) notify(url, response.status, "fetch");
    return response;
  };

  const originalOpen = XMLHttpRequest.prototype.open;
  const originalSend = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (method, url, ...rest) {
    this.__auditUrl = String(url);
    return originalOpen.call(this, method, url, ...rest);
  };
  XMLHttpRequest.prototype.send = function (...args) {
    this.addEventListener("loadend", () => notify(this.__auditUrl, this.status, "xhr"), { once: true });
    return originalSend.apply(this, args);
  };
})();

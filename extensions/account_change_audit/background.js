const ENDPOINTS = {
  eligibility: /\/accounts\/change_email\/eligibility$/,
  begin: /\/accounts\/change_email\/begin$/,
  verify: /\/accounts\/change_email\/verify$/,
  mfaIssue: /\/api\/accounts\/mfa\/issue_challenge$/,
  mfaVerify: /\/api\/accounts\/mfa\/verify$/
};

const keyFor = (tabId) => `audit:${tabId}`;

function classify(url) {
  return Object.entries(ENDPOINTS).find(([, pattern]) => pattern.test(url))?.[0] ?? null;
}

function record(tabId, details) {
  if (tabId < 0) return;
  const kind = classify(details.url);
  if (!kind) return;
  const event = {
    kind,
    status: details.statusCode,
    url: new URL(details.url).pathname,
    at: new Date().toISOString()
  };
  chrome.storage.session.get(keyFor(tabId)).then((value) => {
    const events = value[keyFor(tabId)]?.events ?? [];
    events.push(event);
    return chrome.storage.session.set({ [keyFor(tabId)]: { events: events.slice(-50) } });
  });
}

chrome.webRequest.onCompleted.addListener(
  (details) => record(details.tabId, details),
  { urls: ["https://chatgpt.com/*", "https://auth.openai.com/*"] }
);

chrome.webRequest.onErrorOccurred.addListener(
  (details) => record(details.tabId, { ...details, statusCode: 0 }),
  { urls: ["https://chatgpt.com/*", "https://auth.openai.com/*"] }
);

chrome.tabs.onRemoved.addListener((tabId) => chrome.storage.session.remove(keyFor(tabId)));

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (message?.type !== "get-audit" || sender.tab?.id == null) return;
  chrome.storage.session.get(keyFor(sender.tab.id)).then((value) => {
    sendResponse(value[keyFor(sender.tab.id)] ?? { events: [] });
  });
  return true;
});

const kinds = ["eligibility", "mfaIssue", "mfaVerify", "begin", "verify"];
const labels = { eligibility: "资格检查", mfaIssue: "发起 MFA challenge", mfaVerify: "MFA 校验", begin: "开始换绑", verify: "完成换绑" };

async function currentTab() {
  const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
  return tabs[0];
}

async function render() {
  const tab = await currentTab();
  const key = `audit:${tab.id}`;
  const stored = await chrome.storage.session.get(key);
  const events = stored[key]?.events ?? [];
  for (const kind of kinds) {
    const item = document.querySelector(`[data-kind="${kind}"]`);
    const event = [...events].reverse().find((entry) => entry.kind === kind);
    item.textContent = `${labels[kind]}${event ? ` (${event.status || "网络错误"})` : ""}`;
    item.className = event ? (event.status >= 200 && event.status < 300 ? "ok" : "fail") : "";
  }
  const completed = kinds.every((kind) => events.some((event) => event.kind === kind && event.status >= 200 && event.status < 300));
  document.querySelector("#result").textContent = completed ? "已观察到完整成功链路。请在站点 UI 中自行确认邮箱。" : "尚未观察到完整成功链路。";
}

document.querySelector("#clear").addEventListener("click", async () => {
  const tab = await currentTab();
  await chrome.storage.session.remove(`audit:${tab.id}`);
  render();
});
render();

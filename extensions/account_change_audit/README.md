# Account Change Audit

这是一个 Chrome Manifest V3 审计插件，用于在**明确授权的测试环境**中观察邮箱换绑与 MFA 请求是否按预期完成。

## 安全边界

- 只记录请求路径、HTTP 状态和时间戳。
- 不读取或保存请求体、响应体、Cookie、Authorization、密码或验证码。
- 不自动登录、不填写表单、不调用 `fetch` 重放 HAR、不绕过 MFA 或账号年龄限制。
- 记录保存在当前浏览器会话的 `chrome.storage.session` 中，标签页关闭即清理。

## 安装与测试

1. 打开 `chrome://extensions`，启用“开发者模式”。
2. 选择“加载已解压的扩展程序”，指向本目录。
3. 只使用你明确控制的测试账号和测试域名，手工完成登录、MFA 和换绑。
4. 点击扩展图标查看链路状态；插件不会替你提交任何敏感操作。

HAR 分析结论见仓库中的 `output/har_th_analysis.md`。

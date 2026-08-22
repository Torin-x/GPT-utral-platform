# 安全策略

## 支持范围

项目处于持续开发阶段。安全修复优先针对 `main` 分支和最近发布版本；报告问题时请先确认仍可在最新版本复现。

## 私下报告漏洞

请勿通过公开 Issue、Pull Request、日志或截图披露漏洞细节、真实 token、Cookie、密码或其他个人信息。优先使用 GitHub 的 [Private vulnerability reporting](https://docs.github.com/code-security/security-advisories/guidance-on-reporting-and-writing/privately-reporting-a-security-vulnerability)；如果仓库未启用该功能，请通过仓库主页公布的联系方式私下报告。

报告内容建议包括：

- 受影响的版本、组件和文件路径；
- 可重复的步骤或最小化 PoC；
- 影响范围（例如数据泄露、权限绕过或远程代码执行）；
- 可选的修复建议。

收到报告后，我们会在合理时间内确认并评估，必要时协调修复和披露时间。

## 使用安全要求

- 不要提交 `acc*.json`、`*.db`、`*.har`、`*_inspect.txt`、`otp_*.txt`、日志或任何真实凭证。
- 所有第三方 API key、代理凭证和管理员密码都应通过环境变量或本地配置提供。
- 公网部署前必须设置 `APP_PASSWORD`，并修改门户 API 的 JWT 密钥、管理员密码和 CORS 白名单。
- 只开放必要端口，并在反向代理后启用 TLS 和访问控制。
- 怀疑凭证泄露时，应立即在对应平台吊销、重置并检查审计日志。

更多使用边界和责任限制见 [免责声明](DISCLAIMER.md)。

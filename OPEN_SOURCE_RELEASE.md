# 开源发布检查清单

本文档用于每次公开发布前的人工检查。它不是安全审计或法律意见；发布人仍需对仓库内容、历史提交和第三方许可证承担最终责任。

## 发布前必须完成

- [ ] 确认仓库中没有真实账号、密码、Cookie、token、API key、代理凭证、邮箱内容或个人信息。
- [ ] 确认账号导出、数据库、抓包和调试文件均已从 Git 跟踪中移除，并加入 `.gitignore`。
- [ ] 检查全部 Git 历史，而不仅是当前工作区；一旦凭证曾经提交，必须先吊销/轮换，并在获授权后重写历史。
- [ ] 将源码中的密钥改为环境变量或本地配置，并为生产环境设置强随机密钥。
- [ ] 检查第三方代码的 LICENSE、NOTICE、版权声明和来源提交记录。
- [ ] 更新 README、免责声明、SECURITY.md 和版本信息。
- [ ] 执行后端测试、前端构建和必要的静态检查。
- [ ] 在干净的临时目录中按 README 重新安装并启动一次。

## 建议的本地检查

```powershell
git status --short
git ls-files | Select-String -Pattern '(^|/)(acc.*\.json|.*\.db$|.*\.har$|.*_inspect\.txt$|otp_.*\.txt$|.*token.*|.*secret.*|.*\.env$)'
git log --all --stat --oneline
python -m pytest -q
cd frontend
npm ci --legacy-peer-deps
npm run build
```

如果历史中出现过真实凭证，不要仅依赖删除文件或新增 `.gitignore`；这些操作不会清除 Git 历史中的对象。应先完成凭证轮换，再使用经过审查的历史重写方案，并在推送前确认所有协作者知悉新的提交基线。

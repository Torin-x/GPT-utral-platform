# 脱敏记录

## 未打包内容

- `.venv`、Python cache 和机器相关依赖
- `secrets`、真实账号、Session、Access Token、Cookie
- 真实代理池及 `proxies.txt`
- 数据库、统计文件、日志、debug trace、历史结果
- 综合项目中的邮箱注册、WebUI、迁移服务及其它业务模块

## 已处理源码项

- 将机器绝对路径 `GOST_PATH` 调整为包内相对占位路径 `bin/gost.exe`
- 将源码里的固定 fallback email 调整为 `buyer@example.com`
- 独立启动器仅默认绑定本机 `127.0.0.1`
- 配置示例只保留 `HOST`、`PORT` 和本地工具占位值

## 运行数据

真实 Session、Token、代理和账单覆盖资料由使用者在本地页面临时输入；这些值未写入本源码包。

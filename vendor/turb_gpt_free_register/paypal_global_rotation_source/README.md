# PayPal 全球轮转（独立脱敏源码包）

这是从综合项目中**新复制并裁出的独立源码包**。原项目未作为运行依赖，也不在启动脚本中被读写。UI 沿用原版提链工具界面，启动后默认进入“提链工具 → PayPal 全球轮转”。

## 已包含

- PayPal 全球轮转与 PayPal 全球轮转（无折扣）模式
- Session JSON / Access Token 输入与最多 500 条 Session 池
- 主链代理池、推广代理池、并发、重试、超时和失败回退
- 21 个账单国家/地区轮转资料、固定账单国家和自定义账单资料
- checkout、税务地址、支付方式、confirm、approve、结果解析完整流程
- 原版 UI、进度、日志和结果导出能力
- Windows 一键启动及本地自检

## 一键启动

### Windows

双击 `start.bat`。首次运行会在当前目录建立 `.venv` 并安装依赖，随后自动打开：

`http://127.0.0.1:5088`

PowerShell 也可运行：

```powershell
.\start.ps1
```

### macOS / Linux

```bash
chmod +x start.sh
./start.sh
```

## 使用

1. 页面默认选择“PayPal 全球轮转”。
2. 在 Session 池粘贴 Access Token（每行一条）或完整 Session JSON（每个 JSON 单独一行）。
3. 按需填写主链代理池、推广代理池、并发、重试及账单国家配置。
4. 生成结果仅保留在本次本地进程和浏览器页面中，按页面按钮复制或导出。

代理示例格式：

```text
http://USER:PASSWORD@HOST:PORT
socks5://USER:PASSWORD@HOST:PORT
HOST:PORT:USER:PASSWORD
```

## 配置与自检

默认监听 `127.0.0.1:5088`。可通过环境变量调整：

```powershell
$env:HOST='127.0.0.1'
$env:PORT='5088'
.\.venv\Scripts\python.exe launcher.py --no-browser
```

执行离线自检：

```powershell
.\.venv\Scripts\python.exe launcher.py --check
```

运行单元测试：

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

## 目录

```text
app.py                         Flask API、任务并发、Session 池
core.py                        PayPal 全球轮转核心流程
gpt_account_plan.py            账号套餐解析辅助
sentinel*.py / *.js            请求校验辅助
templates/index.html           原版提链工具 UI
static/js/sff_core.js           前端公共脚本
launcher.py                    独立启动器/自检
start.bat / start.ps1/start.sh 一键启动
tests/                          PayPal 全球轮转账单控制测试
```

## 脱敏边界

源码包不带入真实 Session、Access Token、Cookie、账号、代理、数据库、运行日志、历史结果、`secrets`、`.venv` 或综合项目其它服务。具体清单见 `SANITIZATION.md`。

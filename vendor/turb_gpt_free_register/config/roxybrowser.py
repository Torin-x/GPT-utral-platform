# -*- coding: utf-8 -*-
"""
RoxyBrowser 指纹浏览器自动化注册配置。

官方文档：
- API 默认 host: http://127.0.0.1:50000
- 所有接口请求头必须带 token
- 可配合 Selenium / Puppeteer / Playwright 自动化
"""
from config.env_loader import env_str, apply_env_overrides


# 注册驱动：
#   "protocol"     = 原有 curl_cffi 纯协议注册
#   "roxy"         = 调用 RoxyBrowser 指纹浏览器 + Selenium 自动化注册
#   "cloak"        = 调用 CloakBrowser + Playwright/Selenium 适配层注册
#   "browser_use"  = Browser Use Cloud stealth Chromium + Playwright
REGISTRATION_DRIVER: str = "roxy"

# RoxyBrowser 本地 API
ROXY_API_BASE: str = "http://127.0.0.1:50000"
ROXY_API_TOKEN: str = env_str("ROXY_API_TOKEN", "")
# 留空时由目标项目或 Selenium 环境解析 ChromeDriver。
ROXY_CHROMEDRIVER_PATH: str = ""

# Roxy 环境/Profile ID；留空时使用 ROXY_PROFILE_CREATE_* 先创建临时环境（如果接口支持）
ROXY_PROFILE_ID: str = ""

# Roxy 工作区 ID。Roxy 创建 Profile 时接口要求 workspaceId，必须填写。
# 可在 Roxy 工作区/团队页面或 API 返回中查看。
ROXY_WORKSPACE_ID: str = "138324"

# Roxy 项目 ID。/browser/workspace 返回 project_details.projectId；创建 Profile 时一并提交。
ROXY_PROJECT_ID: str = "148345"

# 获取团队/工作区列表接口路径。不同版本若不同，可在 WebUI 修改；客户端也会自动尝试多个常见路径。
ROXY_WORKSPACE_LIST_PATH: str = "/browser/workspace"
ROXY_WORKSPACE_LIST_METHOD: str = "GET"

# 接口路径模板。不同版本如有差异，只改这里即可。
# {profile_id} 会替换为 ROXY_PROFILE_ID。
ROXY_OPEN_PATH: str = "/browser/open"
ROXY_CLOSE_PATH: str = "/browser/close"
ROXY_CREATE_PATH: str = "/browser/create"

# 接口方法：常见 open/close 为 GET；若你的版本要求 POST，可在 WebUI/配置里改。
ROXY_OPEN_METHOD: str = "POST"
ROXY_CLOSE_METHOD: str = "POST"
ROXY_CREATE_METHOD: str = "POST"

# 打开浏览器时是否无头启动：
#   False = 显示 Roxy 浏览器窗口（便于观察/调试）
#   True  = 无头启动，不显示窗口（如果当前 Roxy 版本支持 headless）
ROXY_OPEN_HEADLESS: bool = False

# 仅自动刷新 Access Token 时使用；注册流程仍遵循 ROXY_OPEN_HEADLESS。
ROXY_TOKEN_REFRESH_HEADLESS: bool = True

# 打开浏览器时附加参数；会合并到 /browser/open 请求体，优先级高于默认值。
ROXY_OPEN_EXTRA_PARAMS: dict = {}

# Selenium 行为
ROXY_SELENIUM_TIMEOUT: int = 90
ROXY_KEEP_BROWSER_OPEN: bool = True

# Block nonessential telemetry and heavy first-party assets through CDP.  The
# bridge maps the workbench's shared ``low_traffic`` switch onto this setting.
ROXY_LOW_TRAFFIC: bool = False
# Public JS/CSS cache is independently controllable from URL blocking.
ROXY_STATIC_CACHE: bool = True

# Roxy API transient 错误重试。create 接口默认不重试，避免超时后重复创建孤儿环境；open/close/delete 会重试。
ROXY_API_RETRIES: int = 3
ROXY_API_RETRY_DELAY: int = 2

# 创建环境遇到“正在创建中 / 请求过频 / 窗口额度不足”时等待可用额度。
# 这些是 Roxy 明确返回的业务拒绝，不存在请求超时后重复创建孤儿环境的歧义。
ROXY_CREATE_WAIT_TIMEOUT: int = 900
ROXY_CREATE_RETRY_DELAY: int = 5

# 环境生命周期：
#   True  = 一号一环境：每个账号强制创建新 Profile，用完关闭并删除，不允许复用 ROXY_PROFILE_ID
#   False = 可复用 ROXY_PROFILE_ID 或只关闭不删除
ROXY_ONE_PROFILE_PER_ACCOUNT: bool = True

# 一号一环境结束后是否删除 Profile。建议保持 True。
ROXY_DELETE_PROFILE_AFTER_RUN: bool = False

# 删除环境接口路径/方法；如你的 Roxy 版本不同，只改这里。
ROXY_DELETE_PATH: str = "/browser/delete"
ROXY_DELETE_METHOD: str = "POST"

# 创建 Roxy 环境时默认系统指纹。Roxy 官方 os 枚举：Windows / macOS / Linux / IOS / Android。
ROXY_DEFAULT_OS: str = "random"
# 留空则使用 Roxy 对应系统的默认/最大版本；如需固定可填 15.3.2、14.7 等。
ROXY_DEFAULT_OS_VERSION: str = ""

# 可选 K12 Sentinel/OTP 前置流程。当前宿主未内置 K12 驱动，默认关闭，
# 保持 Roxy 自身邮箱注册流程，并复用宿主现有邮箱/验证码适配层。
ROXY_USE_K12_OTP_PRELUDE: bool = False

# Keep the proven K12-style same-page CSRF/signin bootstrap as the default
# entry, then complete email/OTP/profile steps in the real Roxy browser.
ROXY_SIGNUP_ENTRY_MODE: str = "k12_bootstrap"

# 注册环境不要复用同一套粗粒度设备模板。Roxy 会成套生成 UA、WebGL、
# Canvas、设备名等字段；浏览器启动后不要再由 Selenium 单独篡改 navigator。
ROXY_RANDOM_FINGERPRINT: bool = True
ROXY_RANDOM_DEVICE: bool = True

# 随机设备使用的桌面系统池。当前 Roxy 内核在 macOS 指纹下可能暴露宿主机
# 的触控能力，因此默认只使用 Windows；确认当前版本一致性后可显式加入 macOS。
ROXY_DEVICE_OS_POOL: str = "Windows"

# 创建 Roxy 环境时是否使用 config/proxy.py 的 PROXY_POOL：
#   False = 不主动给 Roxy 环境设置代理
#   True  = 每次创建环境时从 PROXY_POOL 随机取一个代理写入 proxyInfo
ROXY_CREATE_USE_PROXY_POOL: bool = True

# Roxy 代理检测通道；留空则不传 checkChannel。
ROXY_PROXY_CHECK_CHANNEL: str = "IPRust.io"

# Optional strict proxy verification.  Some provider gateways work in Roxy
# but reject requests to public IP-check services, so this must not block the
# normal registration path unless explicitly enabled for diagnostics.
# Strict browser/public-IP exit verification remains opt-in: some provider
# gateways reject public IP-check services while working in Roxy itself.
ROXY_VERIFY_PROXY_EXIT: bool = False
ROXY_PROXY_PREFLIGHT_TIMEOUT: int = 20
ROXY_PROXY_EXIT_CHECK_URL: str = "https://ipinfo.io/json"

# Cloudflare 挑战恢复：当前窗口等待失败后，由注册驱动销毁 Profile，
# 冷却代理并使用新的独立环境重试。
ROXY_CHALLENGE_WAIT_SECONDS: int = 180
ROXY_CHALLENGE_MAX_PROFILE_ATTEMPTS: int = 5
ROXY_PROXY_COOLDOWN_SECONDS: int = 900
# signin/openai 的同 Profile 恢复次数与无挑战 URL 时的静置时间。
ROXY_SIGNIN_CF_RETRIES: int = 2
ROXY_SIGNIN_CF_RETRY_DELAY: int = 15
ROXY_REFRESH_SYSTEM_FALLBACK: bool = True

# Optional per-task chain: Roxy -> local Mihomo/Clash -> provider gateway.
ROXY_PROXY_CHAIN_ENABLED: bool = False
ROXY_PROXY_CHAIN_CLASH_URL: str = "http://127.0.0.1:7897"

# 没有 ROXY_PROFILE_ID 时创建环境的最小 payload；按你的 Roxy 版本字段调整。
ROXY_PROFILE_CREATE_PAYLOAD: dict = {
    "name": "gpt-free-register",
}


# Roxy Codex 授权等待 callback 的最长秒数
ROXY_CODEX_CALLBACK_TIMEOUT: int = 180

# ---- .env overrides for WebUI editable fields ----
apply_env_overrides(globals(), {'REGISTRATION_DRIVER': 'str', 'ROXY_API_BASE': 'str', 'ROXY_API_TOKEN': 'str', 'ROXY_CHROMEDRIVER_PATH': 'str', 'ROXY_PROFILE_ID': 'str', 'ROXY_WORKSPACE_ID': 'str', 'ROXY_PROJECT_ID': 'str', 'ROXY_WORKSPACE_LIST_PATH': 'str', 'ROXY_OPEN_PATH': 'str', 'ROXY_OPEN_HEADLESS': 'bool', 'ROXY_TOKEN_REFRESH_HEADLESS': 'bool', 'ROXY_CLOSE_PATH': 'str', 'ROXY_KEEP_BROWSER_OPEN': 'bool', 'ROXY_LOW_TRAFFIC': 'bool', 'ROXY_STATIC_CACHE': 'bool', 'ROXY_ONE_PROFILE_PER_ACCOUNT': 'bool', 'ROXY_DELETE_PROFILE_AFTER_RUN': 'bool', 'ROXY_RANDOM_FINGERPRINT': 'bool', 'ROXY_RANDOM_DEVICE': 'bool', 'ROXY_DEVICE_OS_POOL': 'str', 'ROXY_DEFAULT_OS': 'str', 'ROXY_DEFAULT_OS_VERSION': 'str', 'ROXY_USE_K12_OTP_PRELUDE': 'bool', 'ROXY_SIGNUP_ENTRY_MODE': 'str', 'ROXY_CREATE_USE_PROXY_POOL': 'bool', 'ROXY_PROXY_CHECK_CHANNEL': 'str', 'ROXY_VERIFY_PROXY_EXIT': 'bool', 'ROXY_PROXY_PREFLIGHT_TIMEOUT': 'int', 'ROXY_PROXY_EXIT_CHECK_URL': 'str', 'ROXY_PROXY_CHAIN_ENABLED': 'bool', 'ROXY_PROXY_CHAIN_CLASH_URL': 'str', 'ROXY_CHALLENGE_WAIT_SECONDS': 'int', 'ROXY_CHALLENGE_MAX_PROFILE_ATTEMPTS': 'int', 'ROXY_PROXY_COOLDOWN_SECONDS': 'int', 'ROXY_SIGNIN_CF_RETRIES': 'int', 'ROXY_SIGNIN_CF_RETRY_DELAY': 'int', 'ROXY_REFRESH_SYSTEM_FALLBACK': 'bool', 'ROXY_DELETE_PATH': 'str', 'ROXY_CREATE_WAIT_TIMEOUT': 'int', 'ROXY_CREATE_RETRY_DELAY': 'int', 'ROXY_CODEX_CALLBACK_TIMEOUT': 'int'})

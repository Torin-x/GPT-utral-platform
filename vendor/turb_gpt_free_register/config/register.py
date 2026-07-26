# -*- coding: utf-8 -*-
"""
注册基础信息（默认值）

CLI 走 main.py 时会优先读这里；Web 控制台批量注册时也会用同样的默认值。
留空字段会触发交互式输入或自动生成（仅 USE_EMAIL_SERVICE=True 时邮箱会从 Outlook 池领取）。
"""
from config.env_loader import apply_env_overrides

# 注册邮箱（留空 + USE_EMAIL_SERVICE=True 时从 Outlook 池领取）
REGISTER_EMAIL = ""

# 注册密码（OTP-only 流程已不需要，留作备用）
REGISTER_PASSWORD = ""

# 用户名（注册完成后设置的显示名称，留空会自动生成 "Foo Bar" 形式）
# OpenAI 限制：name_invalid_chars —— 只允许字母和空格
REGISTER_NAME = ""

# 批量注册启动节奏。即使 WebUI 设置了较高 workers，也会按该间隔错峰启动。
REGISTRATION_WORKER_LIMIT = 1
REGISTRATION_MIN_START_INTERVAL = 30.0
REGISTRATION_START_JITTER = 20.0

# 浏览器在首次导航阶段遇到代理隧道错误时，自动换下一条注册代理并重建环境。
REGISTRATION_PROXY_RETRY_MAX = 3

# 浏览器拿到 accessToken 后，在同一浏览器/同一出口上做官方接口健康检查。
# 多次检查之间留出间隔，可尽早剔除 token_invalidated 账号。
REGISTRATION_TOKEN_HEALTH_CHECKS = 3
REGISTRATION_TOKEN_HEALTH_DELAY = 20.0

# ---- .env overrides for WebUI editable fields ----
apply_env_overrides(globals(), {
    'REGISTER_EMAIL': 'str',
    'REGISTER_NAME': 'str',
    'REGISTRATION_WORKER_LIMIT': 'int',
    'REGISTRATION_MIN_START_INTERVAL': 'float',
    'REGISTRATION_START_JITTER': 'float',
    'REGISTRATION_PROXY_RETRY_MAX': 'int',
    'REGISTRATION_TOKEN_HEALTH_CHECKS': 'int',
    'REGISTRATION_TOKEN_HEALTH_DELAY': 'float',
})

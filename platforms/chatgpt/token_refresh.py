"""
Token 刷新模块
支持 Session Token 和 OAuth Refresh Token 两种刷新方式
"""

import base64
import logging
import json
import time
from typing import Optional, Dict, Any, Tuple
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from curl_cffi import requests as cffi_requests

# from ..config.settings import get_settings  # removed: external dep
# from ..database.session import get_db  # removed: external dep
# from ..database import crud  # removed: external dep
# from ..database.models import Account  # removed: external dep

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _decode_jwt_payload(token: str) -> dict:
    """Decode JWT claims without verifying the signature for metadata only."""
    try:
        parts = str(token or "").split(".")
        if len(parts) < 2:
            return {}
        payload = parts[1] + ("=" * (-len(parts[1]) % 4))
        decoded = json.loads(base64.urlsafe_b64decode(payload).decode("utf-8"))
        return decoded if isinstance(decoded, dict) else {}
    except Exception:
        return {}


def account_id_from_token(token: str) -> str:
    payload = _decode_jwt_payload(token)
    auth = payload.get("https://api.openai.com/auth", {})
    if isinstance(auth, dict):
        value = auth.get("chatgpt_account_id") or auth.get("account_id")
        if value:
            return str(value).strip()
    for key in ("account_id", "user_id", "sub"):
        value = payload.get(key)
        if value:
            return str(value).strip()
    return ""


def email_from_token(token: str) -> str:
    payload = _decode_jwt_payload(token)
    profile = payload.get("https://api.openai.com/profile", {})
    if isinstance(profile, dict) and profile.get("email"):
        return str(profile["email"]).strip()
    return str(payload.get("email") or "").strip()


def _token_expiration(token: str) -> Optional[datetime]:
    value = _decode_jwt_payload(token).get("exp")
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return datetime.fromtimestamp(value, tz=timezone.utc)
    return None


def _parse_cookie_header(value: str) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for raw_part in str(value or "").split(";"):
        name, separator, cookie_value = raw_part.strip().partition("=")
        if separator and name and cookie_value:
            cookies[name] = cookie_value
    return cookies


def _session_token_from_cookies(cookies: dict[str, str]) -> str:
    direct = str(
        cookies.get("__Secure-next-auth.session-token")
        or cookies.get("__Secure-authjs.session-token")
        or ""
    ).strip()
    if direct:
        return direct
    for prefix in (
        "__Secure-next-auth.session-token.",
        "__Secure-authjs.session-token.",
    ):
        chunks = sorted(
            (
                (int(name[len(prefix):]), value)
                for name, value in cookies.items()
                if name.startswith(prefix) and name[len(prefix):].isdigit()
            ),
            key=lambda item: item[0],
        )
        if chunks:
            return "".join(value for _, value in chunks)
    return ""


def _transport_error_code(error: Exception) -> str:
    text = str(error or "").lower()
    if "proxy connect" in text or "tunnel" in text or "could not connect to proxy" in text:
        return "proxy_connect"
    if "timed out" in text or "timeout" in text:
        return "timeout"
    if any(
        marker in text
        for marker in (
            "failed to connect",
            "could not resolve",
            "name resolution",
            "connection reset",
            "connection refused",
            "recv failure",
            "send failure",
            "ssl connect error",
        )
    ):
        return "transport_error"
    return "invalid_response"


@dataclass
class TokenRefreshResult:
    """Token 刷新结果"""
    success: bool
    access_token: str = ""
    refresh_token: str = ""
    expires_at: Optional[datetime] = None
    error_message: str = ""
    id_token: str = ""
    account_id: str = ""
    email: str = ""
    session: str = ""
    session_token: str = ""
    cookies: str = ""
    driver: str = ""
    error_code: str = ""
    status_code: Optional[int] = None
    client_id: str = ""


class TokenRefreshManager:
    """
    Token 刷新管理器
    支持两种刷新方式：
    1. OAuth Refresh Token 刷新（优先）
    2. Session Token 刷新
    """

    # OpenAI OAuth 端点
    SESSION_URL = "https://chatgpt.com/api/auth/session"
    TOKEN_URL = "https://auth.openai.com/oauth/token"

    def __init__(self, proxy_url: Optional[str] = None):
        """
        初始化 Token 刷新管理器

        Args:
            proxy_url: 代理 URL
        """
        self.proxy_url = proxy_url
        from .constants import OAUTH_CLIENT_ID, OAUTH_REDIRECT_URI
        self._oauth_client_id = OAUTH_CLIENT_ID
        self._oauth_redirect_uri = OAUTH_REDIRECT_URI

    def _create_session(self) -> cffi_requests.Session:
        """创建 HTTP 会话"""
        session = cffi_requests.Session(impersonate="chrome120", proxy=self.proxy_url)
        return session

    def refresh_by_session_token(
        self,
        session_token: str,
        cookies: str = "",
        *,
        timeout_seconds: float = 30,
    ) -> TokenRefreshResult:
        """
        使用 Session Token 刷新

        Args:
            session_token: 会话令牌

        Returns:
            TokenRefreshResult: 刷新结果
        """
        result = TokenRefreshResult(success=False)

        try:
            session = self._create_session()

            cookie_map = _parse_cookie_header(cookies)
            if session_token and not _session_token_from_cookies(cookie_map):
                cookie_map["__Secure-next-auth.session-token"] = session_token
            for name, value in cookie_map.items():
                session.cookies.set(name, value, domain=".chatgpt.com", path="/")

            # 请求会话端点
            response = session.get(
                self.SESSION_URL,
                headers={
                    "accept": "application/json",
                    "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                },
                timeout=max(1.0, float(timeout_seconds or 30))
            )

            if response.status_code != 200:
                result.error_message = f"Session token 刷新失败: HTTP {response.status_code}"
                result.error_code = f"http_{response.status_code}"
                result.status_code = int(response.status_code)
                logger.warning(result.error_message)
                return result

            data = response.json()

            # 提取 access_token
            access_token = data.get("accessToken")
            if not access_token:
                result.error_message = "Session token 刷新失败: 未找到 accessToken"
                result.error_code = "missing_access_token"
                logger.warning(result.error_message)
                return result

            # Session responses do not normally expose a standalone ID token;
            # use the fresh access token as the same-generation compatibility
            # value for exporters that require one.
            expires_at = None
            expires_str = data.get("expires")
            if expires_str:
                try:
                    expires_at = datetime.fromisoformat(expires_str.replace("Z", "+00:00"))
                    if expires_at.tzinfo is None:
                        expires_at = expires_at.replace(tzinfo=timezone.utc)
                    else:
                        expires_at = expires_at.astimezone(timezone.utc)
                except (TypeError, ValueError):
                    pass
            id_token = str(data.get("id_token") or data.get("idToken") or "").strip()
            response_cookies = dict(cookie_map)
            get_dict = getattr(session.cookies, "get_dict", None)
            if callable(get_dict):
                try:
                    response_cookies.update(
                        {
                            str(name): str(value)
                            for name, value in dict(get_dict()).items()
                            if str(name) and str(value)
                        }
                    )
                except Exception:
                    pass

            result.success = True
            result.access_token = access_token
            result.id_token = id_token
            result.account_id = account_id_from_token(access_token)
            user = data.get("user") if isinstance(data.get("user"), dict) else {}
            result.email = str(user.get("email") or email_from_token(access_token)).strip()
            result.expires_at = expires_at or _token_expiration(access_token)
            result.session = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
            result.session_token = (
                _session_token_from_cookies(response_cookies) or session_token
            )
            result.cookies = "; ".join(
                f"{name}={value}" for name, value in response_cookies.items()
            )
            result.driver = "session_token_http"

            logger.info(f"Session token 刷新成功，过期时间: {expires_at}")
            return result

        except Exception as e:
            result.error_message = f"Session token 刷新异常: {str(e)}"
            result.error_code = _transport_error_code(e)
            logger.error(result.error_message)
            return result

    def refresh_by_oauth_token(
        self,
        refresh_token: str,
        client_id: Optional[str] = None,
        *,
        timeout_seconds: float = 30,
    ) -> TokenRefreshResult:
        """
        使用 OAuth Refresh Token 刷新

        Args:
            refresh_token: OAuth 刷新令牌
            client_id: OAuth Client ID

        Returns:
            TokenRefreshResult: 刷新结果
        """
        result = TokenRefreshResult(success=False)

        try:
            session = self._create_session()

            # 使用配置的 client_id 或默认值
            from .constants import CODEX_CLIENT_ID, CODEX_REDIRECT_URI

            client_id = str(client_id or self._oauth_client_id).strip()
            redirect_uri = CODEX_REDIRECT_URI if client_id == CODEX_CLIENT_ID else self._oauth_redirect_uri

            # 构建请求体
            token_data = {
                "client_id": client_id,
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "redirect_uri": redirect_uri
            }

            response = session.post(
                self.TOKEN_URL,
                headers={
                    "content-type": "application/x-www-form-urlencoded",
                    "accept": "application/json"
                },
                data=token_data,
                timeout=max(1.0, float(timeout_seconds or 30))
            )

            if response.status_code != 200:
                try:
                    error_payload = response.json()
                except Exception:
                    error_payload = {}
                if not isinstance(error_payload, dict):
                    error_payload = {}
                error_code = str(
                    error_payload.get("error")
                    or error_payload.get("code")
                    or f"http_{response.status_code}"
                ).strip()
                error_description = str(
                    error_payload.get("error_description")
                    or error_payload.get("message")
                    or ""
                ).strip()
                result.error_code = error_code
                result.status_code = int(response.status_code)
                result.error_message = (
                    f"OAuth token 刷新失败: HTTP {response.status_code}"
                    + (
                        f" ({error_code}: {error_description})"
                        if error_description
                        else f" ({error_code})"
                    )
                )
                logger.warning(f"{result.error_message}, 响应: {response.text[:200]}")
                return result

            data = response.json()

            # 提取令牌。 OAuth rotation may return a new ID token; keeping it
            # alongside AT/RT is required for Codex/CPA-compatible exports.
            access_token = data.get("access_token")
            new_refresh_token = str(data.get("refresh_token") or refresh_token).strip()
            id_token = str(data.get("id_token") or data.get("idToken") or "").strip()
            try:
                expires_in = max(0, int(data.get("expires_in", 3600) or 3600))
            except (TypeError, ValueError):
                expires_in = 3600

            if not access_token:
                result.error_message = "OAuth token 刷新失败: 未找到 access_token"
                result.error_code = "missing_access_token"
                logger.warning(result.error_message)
                return result

            # 计算过期时间
            expires_at = _utcnow() + timedelta(seconds=expires_in)

            result.success = True
            result.access_token = access_token
            result.refresh_token = new_refresh_token
            result.id_token = id_token
            result.account_id = (
                str(data.get("account_id") or data.get("user_id") or "").strip()
                or account_id_from_token(id_token)
                or account_id_from_token(access_token)
            )
            result.email = email_from_token(id_token) or email_from_token(access_token)
            result.expires_at = _token_expiration(access_token) or expires_at
            result.driver = "oauth_refresh_token"
            result.client_id = client_id

            logger.info(f"OAuth token 刷新成功，过期时间: {expires_at}")
            return result

        except Exception as e:
            result.error_message = f"OAuth token 刷新异常: {str(e)}"
            result.error_code = _transport_error_code(e)
            logger.error(result.error_message)
            return result

    def refresh_account(self, account: Any) -> TokenRefreshResult:
        """
        刷新账号的 Token

        优先级：
        1. OAuth Refresh Token 刷新
        2. Session Token 刷新

        Args:
            account: 账号对象

        Returns:
            TokenRefreshResult: 刷新结果
        """
        # 优先尝试 OAuth Refresh Token
        refresh_token = str(getattr(account, "refresh_token", "") or "").strip()
        session_token = str(getattr(account, "session_token", "") or "").strip()
        email = str(getattr(account, "email", "") or "").strip()
        from .credentials import infer_oauth_client_id

        client_id = infer_oauth_client_id(
            {
                "codex_client_id": getattr(account, "codex_client_id", ""),
                "client_id": getattr(account, "client_id", ""),
                "codex_id_token": getattr(account, "codex_id_token", ""),
                "id_token": getattr(account, "id_token", ""),
                "codex_access_token": getattr(account, "codex_access_token", ""),
                "access_token": getattr(account, "access_token", ""),
            },
        )

        if refresh_token:
            logger.info(f"尝试使用 OAuth Refresh Token 刷新账号 {email}")
            result = self.refresh_by_oauth_token(
                refresh_token=refresh_token,
                client_id=client_id,
            )
            if result.success:
                return result
            logger.warning("OAuth Refresh Token 刷新失败，尝试 Session Token 刷新")

            if session_token:
                session_result = self.refresh_by_session_token(session_token)
                if session_result.success:
                    session_result.refresh_token = session_result.refresh_token or refresh_token
                    session_result.account_id = (
                        session_result.account_id
                        or account_id_from_token(session_result.access_token)
                    )
                    return session_result
                if result.error_message and session_result.error_message:
                    session_result.error_message = (
                        f"OAuth refresh failed: {result.error_message}; "
                        f"Session refresh failed: {session_result.error_message}"
                    )
                return session_result
            return result

        # 没有 Refresh Token 时再尝试 Session Token
        if session_token:
            logger.info(f"尝试使用 Session Token 刷新账号 {email}")
            session_result = self.refresh_by_session_token(session_token)
            if session_result.success:
                session_result.account_id = (
                    session_result.account_id
                    or account_id_from_token(session_result.access_token)
                )
            return session_result

        # 无可用刷新方式
        return TokenRefreshResult(
            success=False,
            error_message="账号没有可用的刷新方式（缺少 session_token 和 refresh_token）"
        )

    def validate_token(self, access_token: str) -> Tuple[bool, Optional[str]]:
        """
        验证 Access Token 是否有效

        Args:
            access_token: 访问令牌

        Returns:
            Tuple[bool, Optional[str]]: (是否有效, 错误信息)
        """
        try:
            session = self._create_session()

            # 调用 OpenAI API 验证 token
            response = session.get(
                "https://chatgpt.com/backend-api/me",
                headers={
                    "authorization": f"Bearer {access_token}",
                    "accept": "application/json"
                },
                timeout=30
            )

            if response.status_code == 200:
                return True, None
            elif response.status_code == 401:
                return False, "Token 无效或已过期"
            elif response.status_code == 403:
                return False, "账号可能被封禁"
            else:
                return False, f"验证失败: HTTP {response.status_code}"

        except Exception as e:
            return False, f"验证异常: {str(e)}"


def refresh_account_token(account_id: int, proxy_url: Optional[str] = None) -> TokenRefreshResult:
    """
    刷新指定账号的 Token 并更新数据库

    Args:
        account_id: 账号 ID
        proxy_url: 代理 URL

    Returns:
        TokenRefreshResult: 刷新结果
    """
    with get_db() as db:
        account = crud.get_account_by_id(db, account_id)
        if not account:
            return TokenRefreshResult(success=False, error_message="账号不存在")

        manager = TokenRefreshManager(proxy_url=proxy_url)
        result = manager.refresh_account(account)

        if result.success:
            # 更新数据库
            update_data = {
                "access_token": result.access_token,
                "last_refresh": _utcnow()
            }

            if result.refresh_token:
                update_data["refresh_token"] = result.refresh_token

            if result.id_token:
                update_data["id_token"] = result.id_token

            if result.account_id:
                update_data["account_id"] = result.account_id

            if result.expires_at:
                update_data["expires_at"] = result.expires_at

            crud.update_account(db, account_id, **update_data)

        return result


def validate_account_token(account_id: int, proxy_url: Optional[str] = None) -> Tuple[bool, Optional[str]]:
    """
    验证指定账号的 Token 是否有效

    Args:
        account_id: 账号 ID
        proxy_url: 代理 URL

    Returns:
        Tuple[bool, Optional[str]]: (是否有效, 错误信息)
    """
    with get_db() as db:
        account = crud.get_account_by_id(db, account_id)
        if not account:
            return False, "账号不存在"

        if not account.access_token:
            return False, "账号没有 access_token"

        manager = TokenRefreshManager(proxy_url=proxy_url)
        return manager.validate_token(account.access_token)

use async_trait::async_trait;
use axum::{
    extract::{Path, Query, State},
    http::{header, HeaderMap, HeaderValue, StatusCode},
    response::{Html, IntoResponse, Redirect, Response},
    routing::{get, post},
    Json, Router,
};
use base64::{engine::general_purpose::URL_SAFE_NO_PAD, Engine as _};
use regex::Regex;
use reqwest::redirect::Policy;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sqlx::{postgres::PgPoolOptions, PgPool};
use std::{
    collections::BTreeMap,
    env, fs,
    io::ErrorKind,
    path::{Path as FsPath, PathBuf},
    sync::{
        atomic::{AtomicBool, AtomicU64, Ordering},
        Arc, Mutex as StdMutex, OnceLock,
    },
    time::{Duration, SystemTime, UNIX_EPOCH},
};
use tokio::sync::{mpsc, Mutex as TokioMutex};
use url::{Host, Url};
use uuid::Uuid;

pub const DEFAULT_STRIPE_PK: &str = "pk_REDACTED";
pub const STRIPE_VERSION_FULL: &str =
    "2025-03-31.basil; checkout_server_update_beta=v1; checkout_manual_approval_preview=v1";
pub const PAYPAL_STRIPE_VERSION: &str =
    "2020-08-27;custom_checkout_beta=v1; checkout_server_update_beta=v1; checkout_manual_approval_preview=v1";
pub const DEFAULT_STRIPE_RUNTIME_VERSION: &str = "6f8494a281";
pub const PAYPAL_STRIPE_RUNTIME_VERSION: &str = "81274c9437";
pub const CHATGPT_CHROME_USER_AGENT: &str = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36";
pub const PAYPAL_USER_AGENT: &str = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/IP_REDACTED Safari/537.36";
pub const CHATGPT_CLIENT_VERSION: &str = "prod-db390ebea64862bf1899c420a4c736e0cf639747";
pub const CHATGPT_CLIENT_BUILD_NUMBER: &str = "7904904";

const ACCEPT_LANGUAGE: &str = "nl-NL,nl;q=0.9,en;q=0.8";
const BROWSER_LOCALE: &str = "nl-NL";
const ELEMENTS_LOCALE: &str = "nl";
const BROWSER_TIMEZONE: &str = "Europe/Amsterdam";
const IDEAL_BILLING_NAME: &str = "Jan de Vries";
const IDEAL_BILLING_LINE1: &str = "Prinsengracht 263";
const IDEAL_BILLING_CITY: &str = "Amsterdam";
const IDEAL_BILLING_POSTAL_CODE: &str = "1016 GV";
// Payment Element normally makes the customer choose an issuer before
// confirm. Direct form submission must include the same choice; a bank-less
// iDEAL PaymentMethod is accepted initially but later becomes
// setup_attempt_failed/generic_decline after merchant approval.
const IDEAL_BANK: &str = "ing";
// iDEAL's allowed payment-method list is fixed when Stripe Checkout is
// created.  Create the session through NL so iDEAL is present, then send the
// official ChatGPT checkout/update request through VN to apply the regional
// promotion, and finally return to NL for Stripe and approval.
const CHECKOUT_REGION: &str = "NL";
const PROMOTION_REGION: &str = "VN";
const PROVIDER_REGION: &str = "NL";
const APPROVE_REGION: &str = "NL";
const PAYPAL_ACCEPT_LANGUAGE: &str = "pt-BR,pt;q=0.9,en;q=0.8";
const PAYPAL_BROWSER_LOCALE: &str = "pt-BR";
const PAYPAL_ELEMENTS_LOCALE: &str = "pt-BR";
const PAYPAL_BROWSER_TIMEZONE: &str = "America/Sao_Paulo";
const PAYPAL_CHECKOUT_REGION: &str = "BR";
const PAYPAL_PROVIDER_REGION: &str = "JP";
const PAYPAL_APPROVE_REGION: &str = "BR";
// Align Ideal final step with Mode5 UPI: multi-shot approve + longer materialize poll.
// UPI-style diversified approval wave. 711 proxies use `session-*` rather than
// `sid-*`; proxy_with_fresh_sid handles both forms below.
const MAX_APPROVE_ATTEMPTS: usize = 8;
const APPROVE_CONCURRENCY: usize = 6;
// Outer rebuilds: keep lean like PIX/UPI (fresh cs), not multi-strategy PaidGuard churn.
const MAX_REBUILD_ATTEMPTS: usize = 2;
const PAYPAL_PROVIDER_MAX_ATTEMPTS: usize = 10;
const PAYPAL_REDIRECT_POLL_ATTEMPTS: usize = 45;
// After OpenAI approve, Stripe needs a settle window then several polls
// (UPI/PIX pattern). Original used 1 and failed when SI redirect was not ready.
const APPROVED_REDIRECT_POLL_ATTEMPTS: usize = 12;
const POST_APPROVE_SETTLE_SECS: u64 = 3;
const REDIRECT_POLL_INTERVAL_MS: u64 = 700;
const DEFAULT_IDEAL_POLL_SECONDS: usize = 40;
const IDEAL_APPROVE_WORKERS_ENV: &str = "IDEAL_APPROVE_WORKERS";
const IDEAL_APPROVE_ATTEMPTS_ENV: &str = "IDEAL_APPROVE_ATTEMPTS";
const IDEAL_POLL_SECONDS_ENV: &str = "IDEAL_POLL_SECONDS";
// Brief grace only (UPI race window). sticky last_setup_error after approve is
// almost always terminal for iDEAL — fail into soft recovery (new pm_) quickly
// instead of burning a full 12-poll wave on a dead SI.
const HTTP_REQUEST_TIMEOUT_SECS: u64 = 45;
const DEFAULT_PROXY_ENV: &str = "OPENAI_PAY_DEFAULT_PROXY";
const QUEUE_CONFIG_FILE: &str = "queue-config.json";
const RUN_OUTPUT_DIR: &str = "run-output";
const APPROVED_PROXY_CACHE_FILE: &str = "run-output/approved-proxies.json";
const FINGERPRINT_DATA_DIR: &str = "data";
const FINGERPRINT_LEGACY_DIR: &str = "run-logs";
const DEFAULT_EXTRACT_WORKERS: usize = 100;
const DEFAULT_EXTRACT_QUEUE_CAPACITY: usize = 1000;
const MIN_FINISHED_JOB_RETAINED: usize = 80;
const DATABASE_URL_ENV: &str = "DATABASE_URL";
const DEFAULT_CDK_USES: usize = 10;
const ANONYMOUS_CDK_USER_PREFIX: &str = "cdk:";
const SESSION_COOKIE_NAME: &str = "ideal_linuxdo_session";
const OAUTH_STATE_COOKIE_NAME: &str = "ideal_linuxdo_oauth_state";
const SESSION_TTL_SECS: i64 = 30 * 24 * 60 * 60;
const LINUXDO_CLIENT_ID_ENV: &str = "LINUXDO_CLIENT_ID";
const LINUXDO_CLIENT_SECRET_ENV: &str = "LINUXDO_CLIENT_SECRET";
const LINUXDO_REDIRECT_URI_ENV: &str = "LINUXDO_REDIRECT_URI";
const LINUXDO_AUTH_URL: &str = "https://connect.linux.do/oauth2/authorize";
const LINUXDO_TOKEN_URL: &str = "https://connect.linux.do/oauth2/token";
const LINUXDO_USERINFO_URL: &str = "https://connect.linux.do/api/user";
const OAUTH_STATE_TTL_SECS: u64 = 600;
const MAX_OAUTH_STATES: usize = 512;

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct LockedConfig {
    pub link_type: &'static str,
    pub billing_country: &'static str,
    pub currency: &'static str,
    pub checkout_ui_mode: &'static str,
    pub payment_locale: &'static str,
    pub client_fingerprint: &'static str,
    pub user_agent: &'static str,
    pub checkout_proxy_region: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub promotion_proxy_region: Option<&'static str>,
    pub provider_proxy_region: &'static str,
    pub approve_proxy_region: &'static str,
    pub approve_max_attempts: usize,
    pub approve_concurrency: usize,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum LinkType {
    Ideal,
    Paypal,
}

impl LinkType {
    fn parse(value: &str) -> Result<Self, ExtractError> {
        match value.trim().to_ascii_lowercase().as_str() {
            "" | "ideal" => Ok(Self::Ideal),
            "paypal" | "pp" => Ok(Self::Paypal),
            other => Err(ExtractError::BadResponse(format!(
                "unsupported link_type: {other}"
            ))),
        }
    }

    const fn as_str(self) -> &'static str {
        match self {
            Self::Ideal => "ideal",
            Self::Paypal => "paypal",
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct ExtractInput {
    pub access_token: String,
    pub proxy: String,
    /// Optional sticky template for the VN promotion stage. When empty, the
    /// main `--proxy` seed is rewritten to region-VN (original behaviour).
    #[serde(default)]
    pub promotion_proxy: String,
    pub base_url: String,
    pub link_type: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct ExtractApiInput {
    pub access_token: String,
    #[serde(default)]
    pub link_type: Option<String>,
}

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct Step {
    pub name: String,
    pub status: String,
    pub detail: String,
}

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct ExtractOutput {
    pub ok: bool,
    pub cs_id: String,
    pub billing_country: String,
    pub currency: String,
    pub payment_method_id: String,
    pub stripe_redirect_url: String,
    pub provider_redirect_url: String,
    pub long_url: String,
    pub amount: String,
    pub amount_display: String,
    #[serde(default)]
    pub fallback: bool,
    #[serde(default)]
    pub provider_error: String,
    pub config: LockedConfig,
    pub steps: Vec<Step>,
}

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct ExtractApiResponse {
    pub ok: bool,
    pub output: Option<ExtractOutput>,
    pub error: Option<String>,
    pub job: Option<ExtractJobSnapshot>,
}

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct AuthApiResponse {
    pub ok: bool,
    pub user: Option<AuthUserSnapshot>,
    pub error: Option<String>,
    pub login_url: Option<String>,
}

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct AuthUserSnapshot {
    pub linuxdo_id: String,
    pub username: String,
    pub display_name: String,
    pub cdk: String,
    pub total_uses: usize,
    pub remaining_uses: usize,
    pub pending_uses: usize,
    pub available_uses: usize,
}

#[derive(Debug, Clone, Deserialize, PartialEq, Eq)]
pub struct BindCdkInput {
    pub cdk: String,
}

#[derive(Debug, Clone, Copy, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum ExtractJobStatus {
    Queued,
    Running,
    Completed,
    Failed,
    Canceled,
}

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct ExtractJobSnapshot {
    pub job_id: String,
    pub status: ExtractJobStatus,
    pub position: usize,
    pub queue_size: usize,
    pub steps: Vec<Step>,
    pub output: Option<ExtractOutput>,
    pub error: Option<String>,
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
pub struct QueueConfig {
    #[serde(default = "default_extract_workers")]
    pub worker_count: usize,
    #[serde(default = "default_extract_queue_capacity")]
    pub queue_capacity: usize,
}

impl QueueConfig {
    fn normalized(self) -> Self {
        Self {
            worker_count: self.worker_count.max(1),
            queue_capacity: self.queue_capacity.max(1),
        }
    }

    fn finished_job_retained(self) -> usize {
        let config = self.normalized();
        config
            .worker_count
            .saturating_add(config.queue_capacity)
            .max(MIN_FINISHED_JOB_RETAINED)
    }
}

impl Default for QueueConfig {
    fn default() -> Self {
        Self {
            worker_count: default_extract_workers(),
            queue_capacity: default_extract_queue_capacity(),
        }
    }
}

fn default_extract_workers() -> usize {
    DEFAULT_EXTRACT_WORKERS
}

fn default_extract_queue_capacity() -> usize {
    DEFAULT_EXTRACT_QUEUE_CAPACITY
}

fn configured_queue_config() -> QueueConfig {
    configured_queue_config_from_path(FsPath::new(QUEUE_CONFIG_FILE))
}

fn configured_queue_config_from_path(path: &FsPath) -> QueueConfig {
    match fs::read_to_string(path) {
        Ok(text) => queue_config_from_json(&text).unwrap_or_default(),
        Err(error) if error.kind() == ErrorKind::NotFound => {
            let config = QueueConfig::default();
            let _ = fs::write(path, queue_config_json(config));
            config
        }
        Err(_) => QueueConfig::default(),
    }
}

fn queue_config_from_json(text: &str) -> Result<QueueConfig, serde_json::Error> {
    serde_json::from_str::<QueueConfig>(text).map(QueueConfig::normalized)
}

fn queue_config_json(config: QueueConfig) -> String {
    format!(
        "{}\n",
        serde_json::to_string_pretty(&config.normalized()).expect("queue config should serialize")
    )
}

#[derive(Clone)]
struct AuthStore {
    pool: PgPool,
}

#[derive(Debug, Clone, Copy, Default)]
struct OAuthStateRecord {
    created_at_secs: u64,
}

#[derive(Debug, Clone)]
struct AuthUserRecord {
    linuxdo_id: String,
    username: String,
    display_name: String,
    cdk: String,
    total_uses: usize,
    remaining_uses: usize,
    pending_uses: usize,
}

#[derive(Debug, Clone, Deserialize)]
pub struct LinuxDoCallbackQuery {
    code: Option<String>,
    state: Option<String>,
    error: Option<String>,
}

#[derive(Debug, Clone, Deserialize)]
struct LinuxDoTokenResponse {
    access_token: String,
}

#[derive(Debug, Clone, Deserialize)]
struct LinuxDoUserInfo {
    id: Value,
    #[serde(default)]
    username: String,
    #[serde(default)]
    name: String,
    #[serde(default)]
    active: bool,
    #[serde(default)]
    trust_level: i64,
    #[serde(default)]
    silenced: bool,
}

#[derive(Debug, Clone)]
struct LinuxDoOAuthConfig {
    client_id: String,
    client_secret: String,
    redirect_uri: String,
    auth_url: String,
    token_url: String,
    user_url: String,
    min_trust_level: i64,
}

#[derive(Debug, thiserror::Error)]
enum AuthError {
    #[error("请先输入 CDK。")]
    Unauthorized,
    #[error("CDK 使用次数已用完。")]
    NoQuota,
    #[error("LinuxDo OAuth 未配置。")]
    OAuthNotConfigured,
    #[error("CDK 不能为空。")]
    MissingCdk,
    #[error("当前 CDK 仍有剩余额度或进行中任务，暂不能绑定新 CDK。")]
    CdkNotReady,
    #[error("CDK 不存在或已被绑定。")]
    CdkUnavailable,
    #[error("数据库暂不可用。")]
    Database,
    #[error("LinuxDo 授权失败：{0}")]
    OAuth(String),
    #[error("LinuxDo 账号未启用。")]
    InactiveAccount,
    #[error("LinuxDo 账号已被禁言，无法使用。")]
    SilencedAccount,
    #[error("LinuxDo 账号信任等级不足，当前 {current}，需要 {required}。")]
    TrustLevel { required: i64, current: i64 },
}

impl AuthStore {
    async fn new_from_env() -> Self {
        let database_url = configured_database_url()
            .unwrap_or_else(|| panic!("{DATABASE_URL_ENV} is required for production storage"));
        let pool = PgPoolOptions::new()
            .max_connections(10)
            .connect(&database_url)
            .await
            .unwrap_or_else(|error| panic!("failed to connect PostgreSQL: {error}"));
        migrate_auth_store(&pool)
            .await
            .unwrap_or_else(|error| panic!("failed to migrate PostgreSQL auth store: {error}"));
        clear_stale_pending_uses(&pool)
            .await
            .unwrap_or_else(|error| panic!("failed to clear stale pending CDK uses: {error}"));
        Self { pool }
    }

    async fn user_from_headers(&self, headers: &HeaderMap) -> Result<AuthUserSnapshot, AuthError> {
        let session = cookie_value(headers, SESSION_COOKIE_NAME).ok_or(AuthError::Unauthorized)?;
        self.user_from_session(&session)
            .await?
            .ok_or(AuthError::Unauthorized)
    }

    async fn user_from_session(
        &self,
        session: &str,
    ) -> Result<Option<AuthUserSnapshot>, AuthError> {
        self.prune_expired_sessions().await?;
        let linuxdo_id = sqlx::query_scalar::<_, String>(
            "SELECT linuxdo_id FROM auth_sessions
             WHERE session = $1
               AND created_at > now() - ($2::bigint * INTERVAL '1 second')",
        )
        .bind(session)
        .bind(SESSION_TTL_SECS)
        .fetch_optional(&self.pool)
        .await
        .map_err(|_| AuthError::Database)?;
        match linuxdo_id {
            Some(linuxdo_id) => self.user_by_id(&linuxdo_id).await,
            None => Ok(None),
        }
    }

    async fn login_cdk_user(&self, cdk: &str) -> Result<(String, AuthUserSnapshot), AuthError> {
        let cdk = normalize_cdk(cdk)?;
        let session = Uuid::new_v4().to_string();
        let mut tx = self.pool.begin().await.map_err(|_| AuthError::Database)?;
        let candidate = sqlx::query_as::<_, (String, Option<String>, bool, i32, i32, i32)>(
            "SELECT cdk, linuxdo_id, active, total_uses, remaining_uses, pending_uses
             FROM auth_cdks
             WHERE cdk = $1
             FOR UPDATE",
        )
        .bind(&cdk)
        .fetch_optional(&mut *tx)
        .await
        .map_err(|_| AuthError::Database)?
        .ok_or(AuthError::CdkUnavailable)?;

        let (cdk, linuxdo_id, active, _total_uses, remaining_uses, _pending_uses) = candidate;
        let linuxdo_id = match linuxdo_id {
            Some(linuxdo_id) => {
                if !active {
                    return Err(AuthError::CdkUnavailable);
                }
                if linuxdo_id.starts_with(ANONYMOUS_CDK_USER_PREFIX) {
                    sqlx::query(
                        "UPDATE auth_users
                         SET username = $2,
                             display_name = $3,
                             active = true,
                             silenced = false,
                             updated_at = now()
                         WHERE linuxdo_id = $1",
                    )
                    .bind(&linuxdo_id)
                    .bind("cdk-user")
                    .bind(anonymous_cdk_display_name(&cdk))
                    .execute(&mut *tx)
                    .await
                    .map_err(|_| AuthError::Database)?;
                }
                linuxdo_id
            }
            None => {
                if active {
                    return Err(AuthError::CdkUnavailable);
                }
                if remaining_uses <= 0 {
                    return Err(AuthError::NoQuota);
                }
                let linuxdo_id = anonymous_cdk_user_id(&cdk);
                let display_name = anonymous_cdk_display_name(&cdk);
                sqlx::query(
                    "INSERT INTO auth_users (linuxdo_id, username, display_name, trust_level, active, silenced, updated_at)
                     VALUES ($1, $2, $3, 0, true, false, now())
                     ON CONFLICT (linuxdo_id) DO UPDATE SET
                       username = EXCLUDED.username,
                       display_name = EXCLUDED.display_name,
                       trust_level = EXCLUDED.trust_level,
                       active = EXCLUDED.active,
                       silenced = EXCLUDED.silenced,
                       updated_at = now()",
                )
                .bind(&linuxdo_id)
                .bind("cdk-user")
                .bind(&display_name)
                .execute(&mut *tx)
                .await
                .map_err(|_| AuthError::Database)?;
                sqlx::query(
                    "UPDATE auth_cdks
                     SET linuxdo_id = $1, active = true, bound_at = COALESCE(bound_at, now())
                     WHERE cdk = $2",
                )
                .bind(&linuxdo_id)
                .bind(&cdk)
                .execute(&mut *tx)
                .await
                .map_err(|_| AuthError::Database)?;
                linuxdo_id
            }
        };

        sqlx::query("INSERT INTO auth_sessions (session, linuxdo_id) VALUES ($1, $2)")
            .bind(&session)
            .bind(&linuxdo_id)
            .execute(&mut *tx)
            .await
            .map_err(|_| AuthError::Database)?;
        tx.commit().await.map_err(|_| AuthError::Database)?;
        let snapshot = self
            .user_by_id(&linuxdo_id)
            .await?
            .ok_or(AuthError::Unauthorized)?;
        Ok((session, snapshot))
    }

    async fn create_oauth_state(&self) -> Result<String, AuthError> {
        let state = Uuid::new_v4().simple().to_string();
        let now = now_epoch_secs();
        self.prune_oauth_states().await?;
        sqlx::query("INSERT INTO oauth_states (state, created_at_secs) VALUES ($1, $2)")
            .bind(&state)
            .bind(now as i64)
            .execute(&self.pool)
            .await
            .map_err(|_| AuthError::Database)?;
        self.trim_oauth_states_to_cap().await?;
        Ok(state)
    }

    async fn consume_oauth_state(&self, state: &str) -> Result<bool, AuthError> {
        self.prune_oauth_states().await?;
        let row = sqlx::query_as::<_, (i64,)>(
            "DELETE FROM oauth_states WHERE state = $1 RETURNING created_at_secs",
        )
        .bind(state)
        .fetch_optional(&self.pool)
        .await
        .map_err(|_| AuthError::Database)?;
        Ok(row
            .map(|(created_at_secs,)| {
                !oauth_state_is_expired(
                    OAuthStateRecord {
                        created_at_secs: created_at_secs.max(0) as u64,
                    },
                    now_epoch_secs(),
                )
            })
            .unwrap_or(false))
    }

    async fn login_linuxdo_user(
        &self,
        user: LinuxDoUserInfo,
        min_trust_level: i64,
    ) -> Result<(String, AuthUserSnapshot), AuthError> {
        let linuxdo_id = linuxdo_id_string(&user.id)
            .ok_or_else(|| AuthError::OAuth("LinuxDo 没有返回用户 ID。".to_string()))?;
        let username = user.username;
        let display_name = user_display_name(&username, &user.name);
        let trust_level = user.trust_level;
        let active = user.active;
        let silenced = user.silenced;
        let session = Uuid::new_v4().to_string();
        let mut tx = self.pool.begin().await.map_err(|_| AuthError::Database)?;
        sqlx::query(
            "INSERT INTO auth_users (linuxdo_id, username, display_name, trust_level, active, silenced, updated_at)
             VALUES ($1, $2, $3, $4, $5, $6, now())
             ON CONFLICT (linuxdo_id) DO UPDATE SET
               username = EXCLUDED.username,
               display_name = EXCLUDED.display_name,
               trust_level = EXCLUDED.trust_level,
               active = EXCLUDED.active,
               silenced = EXCLUDED.silenced,
               updated_at = now()",
        )
        .bind(&linuxdo_id)
        .bind(&username)
        .bind(&display_name)
        .bind(trust_level)
        .bind(active)
        .bind(silenced)
        .execute(&mut *tx)
        .await
        .map_err(|_| AuthError::Database)?;
        if let Some(error) = linuxdo_account_error(active, silenced, trust_level, min_trust_level) {
            sqlx::query("DELETE FROM auth_sessions WHERE linuxdo_id = $1")
                .bind(&linuxdo_id)
                .execute(&mut *tx)
                .await
                .map_err(|_| AuthError::Database)?;
            tx.commit().await.map_err(|_| AuthError::Database)?;
            return Err(error);
        }
        let active_cdk = sqlx::query_as::<_, (String,)>(
            "SELECT cdk FROM auth_cdks WHERE linuxdo_id = $1 AND active = true LIMIT 1",
        )
        .bind(&linuxdo_id)
        .fetch_optional(&mut *tx)
        .await
        .map_err(|_| AuthError::Database)?;
        if active_cdk.is_none() {
            sqlx::query(
                "INSERT INTO auth_cdks (cdk, linuxdo_id, kind, total_uses, remaining_uses, pending_uses, active, bound_at)
                 VALUES ($1, $2, 'auto', $3, $3, 0, true, now())",
            )
            .bind(new_cdk())
            .bind(&linuxdo_id)
            .bind(DEFAULT_CDK_USES as i32)
            .execute(&mut *tx)
            .await
            .map_err(|_| AuthError::Database)?;
        }
        sqlx::query("INSERT INTO auth_sessions (session, linuxdo_id) VALUES ($1, $2)")
            .bind(&session)
            .bind(&linuxdo_id)
            .execute(&mut *tx)
            .await
            .map_err(|_| AuthError::Database)?;
        tx.commit().await.map_err(|_| AuthError::Database)?;
        let snapshot = self
            .user_by_id(&linuxdo_id)
            .await?
            .ok_or(AuthError::Unauthorized)?;
        Ok((session, snapshot))
    }

    async fn logout(&self, session: &str) -> Result<(), AuthError> {
        sqlx::query("DELETE FROM auth_sessions WHERE session = $1")
            .bind(session)
            .execute(&self.pool)
            .await
            .map_err(|_| AuthError::Database)?;
        Ok(())
    }

    async fn reserve_use(&self, linuxdo_id: &str) -> Result<AuthUserSnapshot, AuthError> {
        let mut tx = self.pool.begin().await.map_err(|_| AuthError::Database)?;
        let row = active_cdk_row_for_update(&mut tx, linuxdo_id).await?;
        let Some((cdk, _, remaining_uses, pending_uses)) = row else {
            return Err(AuthError::Unauthorized);
        };
        if available_uses(remaining_uses, pending_uses) == 0 {
            return Err(AuthError::NoQuota);
        }
        sqlx::query("UPDATE auth_cdks SET pending_uses = pending_uses + 1 WHERE cdk = $1")
            .bind(cdk)
            .execute(&mut *tx)
            .await
            .map_err(|_| AuthError::Database)?;
        tx.commit().await.map_err(|_| AuthError::Database)?;
        self.user_by_id(linuxdo_id)
            .await?
            .ok_or(AuthError::Unauthorized)
    }

    async fn release_reserved_use(&self, linuxdo_id: &str) {
        let _ = sqlx::query(
            "UPDATE auth_cdks SET pending_uses = GREATEST(pending_uses - 1, 0)
             WHERE linuxdo_id = $1 AND active = true",
        )
        .bind(linuxdo_id)
        .execute(&self.pool)
        .await;
    }

    async fn complete_reserved_use(&self, linuxdo_id: &str, success: bool) {
        let _ = sqlx::query(
            "UPDATE auth_cdks SET
               pending_uses = GREATEST(pending_uses - 1, 0),
               remaining_uses = CASE WHEN $2 THEN GREATEST(remaining_uses - 1, 0) ELSE remaining_uses END
             WHERE linuxdo_id = $1 AND active = true",
        )
        .bind(linuxdo_id)
        .bind(success)
        .execute(&self.pool)
        .await;
    }

    async fn bind_cdk(&self, linuxdo_id: &str, cdk: &str) -> Result<AuthUserSnapshot, AuthError> {
        let cdk = normalize_cdk(cdk)?;
        let mut tx = self.pool.begin().await.map_err(|_| AuthError::Database)?;
        let active = active_cdk_row_for_update(&mut tx, linuxdo_id)
            .await?
            .ok_or(AuthError::Unauthorized)?;
        let (_, _, remaining_uses, pending_uses) = active;
        if remaining_uses > 0 || pending_uses > 0 {
            return Err(AuthError::CdkNotReady);
        }
        let candidate = sqlx::query_as::<_, (String, Option<String>, bool)>(
            "SELECT cdk, linuxdo_id, active FROM auth_cdks WHERE cdk = $1 FOR UPDATE",
        )
        .bind(&cdk)
        .fetch_optional(&mut *tx)
        .await
        .map_err(|_| AuthError::Database)?
        .ok_or(AuthError::CdkUnavailable)?;
        if candidate.1.is_some() || candidate.2 {
            return Err(AuthError::CdkUnavailable);
        }
        sqlx::query("UPDATE auth_cdks SET active = false WHERE linuxdo_id = $1 AND active = true")
            .bind(linuxdo_id)
            .execute(&mut *tx)
            .await
            .map_err(|_| AuthError::Database)?;
        sqlx::query(
            "UPDATE auth_cdks SET linuxdo_id = $1, active = true, bound_at = now() WHERE cdk = $2",
        )
        .bind(linuxdo_id)
        .bind(&cdk)
        .execute(&mut *tx)
        .await
        .map_err(|_| AuthError::Database)?;
        tx.commit().await.map_err(|_| AuthError::Database)?;
        self.user_by_id(linuxdo_id)
            .await?
            .ok_or(AuthError::Unauthorized)
    }

    async fn user_by_id(&self, linuxdo_id: &str) -> Result<Option<AuthUserSnapshot>, AuthError> {
        let row = sqlx::query_as::<_, (String, String, String, String, i32, i32, i32)>(
            "SELECT u.linuxdo_id, u.username, u.display_name,
                    c.cdk, c.total_uses, c.remaining_uses, c.pending_uses
             FROM auth_users u
             JOIN auth_cdks c ON c.linuxdo_id = u.linuxdo_id AND c.active = true
             WHERE u.linuxdo_id = $1
               AND u.active = true
               AND u.silenced = false
               AND u.trust_level >= $2",
        )
        .bind(linuxdo_id)
        .bind(configured_min_trust_level())
        .fetch_optional(&self.pool)
        .await
        .map_err(|_| AuthError::Database)?;
        Ok(row.map(auth_user_from_row).map(|record| record.snapshot()))
    }

    async fn prune_expired_sessions(&self) -> Result<(), AuthError> {
        sqlx::query(
            "DELETE FROM auth_sessions
             WHERE created_at <= now() - ($1::bigint * INTERVAL '1 second')",
        )
        .bind(SESSION_TTL_SECS)
        .execute(&self.pool)
        .await
        .map_err(|_| AuthError::Database)?;
        Ok(())
    }

    async fn prune_oauth_states(&self) -> Result<(), AuthError> {
        let cutoff = now_epoch_secs().saturating_sub(OAUTH_STATE_TTL_SECS) as i64;
        sqlx::query("DELETE FROM oauth_states WHERE created_at_secs < $1")
            .bind(cutoff)
            .execute(&self.pool)
            .await
            .map_err(|_| AuthError::Database)?;
        Ok(())
    }

    async fn trim_oauth_states_to_cap(&self) -> Result<(), AuthError> {
        sqlx::query(
            "DELETE FROM oauth_states
             WHERE state IN (
               SELECT state FROM oauth_states
               ORDER BY created_at_secs DESC
               OFFSET $1
             )",
        )
        .bind(MAX_OAUTH_STATES as i64)
        .execute(&self.pool)
        .await
        .map_err(|_| AuthError::Database)?;
        Ok(())
    }
}

fn configured_database_url() -> Option<String> {
    env::var(DATABASE_URL_ENV)
        .ok()
        .map(|value| value.trim().to_string())
        .filter(|value| !value.is_empty())
        .or_else(|| {
            fs::read_to_string(".env")
                .ok()
                .and_then(|text| env_value_from_text(&text, DATABASE_URL_ENV))
                .map(|value| value.trim().to_string())
                .filter(|value| !value.is_empty())
        })
}

async fn active_cdk_row_for_update(
    tx: &mut sqlx::Transaction<'_, sqlx::Postgres>,
    linuxdo_id: &str,
) -> Result<Option<(String, i32, i32, i32)>, AuthError> {
    sqlx::query_as::<_, (String, i32, i32, i32)>(
        "SELECT cdk, total_uses, remaining_uses, pending_uses
         FROM auth_cdks
         WHERE linuxdo_id = $1 AND active = true
         FOR UPDATE",
    )
    .bind(linuxdo_id)
    .fetch_optional(&mut **tx)
    .await
    .map_err(|_| AuthError::Database)
}

async fn migrate_auth_store(pool: &PgPool) -> Result<(), sqlx::Error> {
    sqlx::query(
        "CREATE TABLE IF NOT EXISTS auth_users (
            linuxdo_id TEXT PRIMARY KEY,
            username TEXT NOT NULL,
            display_name TEXT NOT NULL,
            trust_level BIGINT NOT NULL,
            active BOOLEAN NOT NULL,
            silenced BOOLEAN NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )",
    )
    .execute(pool)
    .await?;
    sqlx::query(
        "CREATE TABLE IF NOT EXISTS auth_cdks (
            cdk TEXT PRIMARY KEY,
            linuxdo_id TEXT REFERENCES auth_users(linuxdo_id) ON DELETE SET NULL,
            kind TEXT NOT NULL DEFAULT 'external',
            total_uses INTEGER NOT NULL DEFAULT 10 CHECK (total_uses >= 0),
            remaining_uses INTEGER NOT NULL DEFAULT 10 CHECK (remaining_uses >= 0),
            pending_uses INTEGER NOT NULL DEFAULT 0 CHECK (pending_uses >= 0),
            active BOOLEAN NOT NULL DEFAULT false,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            bound_at TIMESTAMPTZ
        )",
    )
    .execute(pool)
    .await?;
    sqlx::query(
        "CREATE UNIQUE INDEX IF NOT EXISTS auth_cdks_one_active_per_user
         ON auth_cdks(linuxdo_id)
         WHERE active = true AND linuxdo_id IS NOT NULL",
    )
    .execute(pool)
    .await?;
    sqlx::query(
        "CREATE TABLE IF NOT EXISTS auth_sessions (
            session TEXT PRIMARY KEY,
            linuxdo_id TEXT NOT NULL REFERENCES auth_users(linuxdo_id) ON DELETE CASCADE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )",
    )
    .execute(pool)
    .await?;
    sqlx::query(
        "CREATE TABLE IF NOT EXISTS oauth_states (
            state TEXT PRIMARY KEY,
            created_at_secs BIGINT NOT NULL
        )",
    )
    .execute(pool)
    .await?;
    Ok(())
}

async fn clear_stale_pending_uses(pool: &PgPool) -> Result<(), sqlx::Error> {
    sqlx::query("UPDATE auth_cdks SET pending_uses = 0 WHERE pending_uses > 0")
        .execute(pool)
        .await?;
    Ok(())
}

fn auth_user_from_row(row: (String, String, String, String, i32, i32, i32)) -> AuthUserRecord {
    AuthUserRecord {
        linuxdo_id: row.0,
        username: row.1,
        display_name: row.2,
        cdk: row.3,
        total_uses: row.4.max(0) as usize,
        remaining_uses: row.5.max(0) as usize,
        pending_uses: row.6.max(0) as usize,
    }
}

fn available_uses(remaining_uses: i32, pending_uses: i32) -> usize {
    (remaining_uses.max(0) as usize).saturating_sub(pending_uses.max(0) as usize)
}

impl AuthUserRecord {
    fn available_uses(&self) -> usize {
        self.remaining_uses.saturating_sub(self.pending_uses)
    }

    fn snapshot(&self) -> AuthUserSnapshot {
        AuthUserSnapshot {
            linuxdo_id: self.linuxdo_id.clone(),
            username: self.username.clone(),
            display_name: self.display_name.clone(),
            cdk: self.cdk.clone(),
            total_uses: self.total_uses,
            remaining_uses: self.remaining_uses,
            pending_uses: self.pending_uses,
            available_uses: self.available_uses(),
        }
    }
}

fn oauth_state_is_expired(record: OAuthStateRecord, now: u64) -> bool {
    now.saturating_sub(record.created_at_secs) > OAUTH_STATE_TTL_SECS
}

fn now_epoch_secs() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .expect("system clock must be after unix epoch")
        .as_secs()
}

fn linuxdo_id_string(value: &Value) -> Option<String> {
    value
        .as_i64()
        .map(|value| value.to_string())
        .or_else(|| value.as_u64().map(|value| value.to_string()))
        .or_else(|| value.as_str().map(str::trim).map(ToOwned::to_owned))
        .filter(|value| !value.is_empty())
}

fn user_display_name(username: &str, name: &str) -> String {
    let name = name.trim();
    if name.is_empty() {
        username.trim().to_string()
    } else {
        name.to_string()
    }
}

fn new_cdk() -> String {
    Uuid::new_v4().simple().to_string().to_ascii_uppercase()
}

fn normalize_cdk(cdk: &str) -> Result<String, AuthError> {
    let cdk = cdk.trim().to_ascii_uppercase();
    if cdk.is_empty() {
        return Err(AuthError::MissingCdk);
    }
    Ok(cdk)
}

fn anonymous_cdk_user_id(cdk: &str) -> String {
    format!("{ANONYMOUS_CDK_USER_PREFIX}{cdk}")
}

fn anonymous_cdk_display_name(cdk: &str) -> String {
    let suffix = cdk
        .chars()
        .filter(|ch| ch.is_ascii_alphanumeric())
        .rev()
        .take(6)
        .collect::<Vec<_>>()
        .into_iter()
        .rev()
        .collect::<String>();
    if suffix.is_empty() {
        "CDK 用户".to_string()
    } else {
        format!("CDK 用户 {suffix}")
    }
}

fn cookie_value(headers: &HeaderMap, name: &str) -> Option<String> {
    headers
        .get(header::COOKIE)?
        .to_str()
        .ok()?
        .split(';')
        .filter_map(|part| part.trim().split_once('='))
        .find_map(|(key, value)| (key == name).then(|| value.to_string()))
}

fn session_cookie(session: &str, secure: bool) -> HeaderValue {
    HeaderValue::from_str(&format!(
        "{SESSION_COOKIE_NAME}={session}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_TTL_SECS}{}",
        cookie_secure_suffix(secure)
    ))
    .expect("session cookie should be valid")
}

fn oauth_state_cookie(state: &str, secure: bool) -> HeaderValue {
    HeaderValue::from_str(&format!(
        "{OAUTH_STATE_COOKIE_NAME}={state}; Path=/; HttpOnly; SameSite=Lax; Max-Age=600{}",
        cookie_secure_suffix(secure)
    ))
    .expect("oauth state cookie should be valid")
}

fn clear_cookie(name: &str, secure: bool) -> HeaderValue {
    HeaderValue::from_str(&format!(
        "{name}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0{}",
        cookie_secure_suffix(secure)
    ))
    .expect("clear cookie should be valid")
}

fn cookie_secure_suffix(secure: bool) -> &'static str {
    if secure {
        "; Secure"
    } else {
        ""
    }
}

fn linuxdo_oauth_config(headers: &HeaderMap) -> Result<LinuxDoOAuthConfig, AuthError> {
    let client_id = env::var(LINUXDO_CLIENT_ID_ENV).unwrap_or_default();
    let client_secret = env::var(LINUXDO_CLIENT_SECRET_ENV).unwrap_or_default();
    if client_id.trim().is_empty() || client_secret.trim().is_empty() {
        return Err(AuthError::OAuthNotConfigured);
    }
    let redirect_uri = env::var(LINUXDO_REDIRECT_URI_ENV)
        .ok()
        .map(|value| value.trim().to_string())
        .filter(|value| !value.is_empty())
        .unwrap_or_else(|| request_base_url(headers) + "/api/oauth/linuxdo");
    let token_url = env::var("LINUX_DO_TOKEN_ENDPOINT")
        .ok()
        .filter(|value| !value.trim().is_empty())
        .unwrap_or_else(|| LINUXDO_TOKEN_URL.to_string());
    let user_url = env::var("LINUX_DO_USER_ENDPOINT")
        .ok()
        .filter(|value| !value.trim().is_empty())
        .unwrap_or_else(|| LINUXDO_USERINFO_URL.to_string());
    Ok(LinuxDoOAuthConfig {
        client_id,
        client_secret,
        redirect_uri,
        auth_url: LINUXDO_AUTH_URL.to_string(),
        token_url,
        user_url,
        min_trust_level: configured_min_trust_level(),
    })
}

fn configured_min_trust_level() -> i64 {
    env::var("LINUXDO_MIN_TRUST_LEVEL")
        .ok()
        .and_then(|value| value.trim().parse::<i64>().ok())
        .unwrap_or(0)
}

fn linuxdo_account_error(
    active: bool,
    silenced: bool,
    trust_level: i64,
    min_trust_level: i64,
) -> Option<AuthError> {
    if !active {
        return Some(AuthError::InactiveAccount);
    }
    if silenced {
        return Some(AuthError::SilencedAccount);
    }
    if trust_level < min_trust_level {
        return Some(AuthError::TrustLevel {
            required: min_trust_level,
            current: trust_level,
        });
    }
    None
}

fn request_base_url(headers: &HeaderMap) -> String {
    let scheme = request_scheme(headers);
    let host = headers
        .get(header::HOST)
        .and_then(|value| value.to_str().ok())
        .filter(|value| !value.trim().is_empty())
        .unwrap_or("IP_REDACTED:8793");
    format!("{scheme}://{host}")
}

fn request_scheme(headers: &HeaderMap) -> &'static str {
    match headers
        .get("x-forwarded-proto")
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.split(',').next())
        .map(str::trim)
    {
        Some("https") => "https",
        Some("http") => "http",
        _ => "http",
    }
}

fn request_is_https(headers: &HeaderMap) -> bool {
    request_scheme(headers) == "https"
}

fn auth_api_error(status: StatusCode, error: AuthError) -> (StatusCode, Json<AuthApiResponse>) {
    (
        status,
        Json(AuthApiResponse {
            ok: false,
            user: None,
            error: Some(error.to_string()),
            login_url: None,
        }),
    )
}

fn extract_auth_error(
    status: StatusCode,
    error: AuthError,
) -> (StatusCode, Json<ExtractApiResponse>) {
    (
        status,
        Json(ExtractApiResponse {
            ok: false,
            output: None,
            error: Some(error.to_string()),
            job: None,
        }),
    )
}

async fn fetch_linuxdo_user(
    config: &LinuxDoOAuthConfig,
    code: &str,
) -> Result<LinuxDoUserInfo, AuthError> {
    let client = reqwest::Client::builder()
        .redirect(Policy::none())
        .timeout(Duration::from_secs(30))
        .build()
        .map_err(|error| AuthError::OAuth(format!("HTTP 客户端创建失败：{error}")))?;
    let token_response = client
        .post(&config.token_url)
        .basic_auth(&config.client_id, Some(&config.client_secret))
        .form(&[
            ("grant_type", "authorization_code"),
            ("code", code),
            ("redirect_uri", config.redirect_uri.as_str()),
        ])
        .send()
        .await
        .map_err(|error| AuthError::OAuth(format!("换取 access token 失败：{error}")))?;
    let token_status = token_response.status();
    let token_body = token_response
        .text()
        .await
        .map_err(|error| AuthError::OAuth(format!("读取 token 响应失败：{error}")))?;
    if !token_status.is_success() {
        return Err(AuthError::OAuth(format!(
            "换取 access token 失败：HTTP {token_status} {}",
            token_body.chars().take(200).collect::<String>()
        )));
    }
    let token = serde_json::from_str::<LinuxDoTokenResponse>(&token_body)
        .map_err(|error| AuthError::OAuth(format!("解析 token 响应失败：{error}")))?;
    if token.access_token.trim().is_empty() {
        return Err(AuthError::OAuth(
            "LinuxDo 没有返回 access token。".to_string(),
        ));
    }

    let user_response = client
        .get(&config.user_url)
        .bearer_auth(token.access_token)
        .send()
        .await
        .map_err(|error| AuthError::OAuth(format!("读取 LinuxDo 用户失败：{error}")))?;
    let user_status = user_response.status();
    let user_body = user_response
        .text()
        .await
        .map_err(|error| AuthError::OAuth(format!("读取用户响应失败：{error}")))?;
    if !user_status.is_success() {
        return Err(AuthError::OAuth(format!(
            "读取 LinuxDo 用户失败：HTTP {user_status} {}",
            user_body.chars().take(200).collect::<String>()
        )));
    }
    serde_json::from_str::<LinuxDoUserInfo>(&user_body)
        .map_err(|error| AuthError::OAuth(format!("解析 LinuxDo 用户失败：{error}")))
}

fn oauth_error_response(error: AuthError) -> Response {
    let text = error.to_string();
    (
        StatusCode::BAD_REQUEST,
        Html(format!(
            "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\"><title>LinuxDo 登录失败</title></head><body><p>{}</p><p><a href=\"/\">返回首页</a></p></body></html>",
            escape_html(&text)
        )),
    )
        .into_response()
}

fn escape_html(text: &str) -> String {
    text.replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
        .replace('"', "&quot;")
        .replace('\'', "&#39;")
}

#[derive(Clone)]
pub struct AppState {
    queue: ExtractQueue,
    auth: AuthStore,
}

impl AppState {
    pub async fn new() -> Self {
        Self::with_queue_config_and_auth(configured_queue_config(), AuthStore::new_from_env().await)
    }

    pub async fn with_queue_config(config: QueueConfig) -> Self {
        Self::with_queue_config_and_auth(config, AuthStore::new_from_env().await)
    }

    fn with_queue_config_and_auth(config: QueueConfig, auth: AuthStore) -> Self {
        Self {
            queue: ExtractQueue::new(config.normalized()),
            auth,
        }
    }
}

#[cfg(all(test, feature = "postgres-integration-tests"))]
impl AppState {
    fn new_unstarted_for_test(capacity: usize) -> (Self, mpsc::Receiver<ExtractJobMessage>) {
        let auth = AuthStore::in_memory();
        let (queue, receiver) = ExtractQueue::new_unstarted_for_test(capacity, auth.clone());
        (Self { queue, auth }, receiver)
    }
}

#[derive(Clone)]
struct ExtractQueue {
    sender: mpsc::Sender<ExtractJobMessage>,
    jobs: Arc<StdMutex<BTreeMap<String, ExtractJob>>>,
    cancel_flags: Arc<StdMutex<BTreeMap<String, Arc<AtomicBool>>>>,
    next_order: Arc<AtomicU64>,
}

#[derive(Debug)]
struct ExtractJobMessage {
    job_id: String,
    input: ExtractInput,
    cancel_flag: Arc<AtomicBool>,
}

pub type ProgressSink = Arc<dyn Fn(Step) + Send + Sync + 'static>;
const JOB_CANCELED_MESSAGE: &str = "任务已中断。";

#[derive(Debug, Clone)]
struct ExtractJob {
    status: ExtractJobStatus,
    order: u64,
    steps: Vec<Step>,
    output: Option<ExtractOutput>,
    error: Option<String>,
}

#[derive(Debug, thiserror::Error)]
enum QueueError {
    #[error("队列已满，请稍后再试。")]
    Full,
    #[error("队列暂不可用，请重启服务。")]
    Closed,
}

impl ExtractQueue {
    fn new(config: QueueConfig) -> Self {
        let config = config.normalized();
        let finished_job_retained = config.finished_job_retained();
        let (sender, receiver) = mpsc::channel::<ExtractJobMessage>(config.queue_capacity);
        let receiver = Arc::new(TokioMutex::new(receiver));
        let jobs = Arc::new(StdMutex::new(BTreeMap::<String, ExtractJob>::new()));
        let cancel_flags = Arc::new(StdMutex::new(BTreeMap::<String, Arc<AtomicBool>>::new()));
        for _ in 0..config.worker_count {
            let worker_jobs = Arc::clone(&jobs);
            let worker_receiver = Arc::clone(&receiver);
            let worker_cancel_flags = Arc::clone(&cancel_flags);
            let _worker = tokio::spawn(async move {
                loop {
                    let message = {
                        let mut receiver = worker_receiver.lock().await;
                        receiver.recv().await
                    };
                    let Some(message) = message else {
                        break;
                    };
                    if message.cancel_flag.load(Ordering::Relaxed)
                        || job_is_canceled(&worker_jobs, &message.job_id)
                    {
                        remove_cancel_flag(&worker_cancel_flags, &message.job_id);
                        prune_finished_jobs(&worker_jobs, finished_job_retained);
                        continue;
                    }
                    if !set_job_running(&worker_jobs, &message.job_id) {
                        remove_cancel_flag(&worker_cancel_flags, &message.job_id);
                        prune_finished_jobs(&worker_jobs, finished_job_retained);
                        continue;
                    }
                    let progress_jobs = Arc::clone(&worker_jobs);
                    let progress_job_id = message.job_id.clone();
                    let progress_cancel_flag = Arc::clone(&message.cancel_flag);
                    let progress: ProgressSink = Arc::new(move |step| {
                        if !progress_cancel_flag.load(Ordering::Relaxed) {
                            push_job_step(&progress_jobs, &progress_job_id, step);
                        }
                    });
                    let result =
                        run_extract_job(message.input, Some(progress), message.cancel_flag).await;
                    set_job_finished(&worker_jobs, &message.job_id, result);
                    remove_cancel_flag(&worker_cancel_flags, &message.job_id);
                    prune_finished_jobs(&worker_jobs, finished_job_retained);
                }
            });
        }

        Self {
            sender,
            jobs,
            cancel_flags,
            next_order: Arc::new(AtomicU64::new(1)),
        }
    }

    async fn enqueue(&self, input: ExtractInput) -> Result<ExtractJobSnapshot, QueueError> {
        let job_id = Uuid::new_v4().to_string();
        let order = self.next_order.fetch_add(1, Ordering::Relaxed);
        let cancel_flag = Arc::new(AtomicBool::new(false));
        {
            let mut jobs = self.jobs.lock().expect("queue mutex poisoned");
            jobs.insert(
                job_id.clone(),
                ExtractJob {
                    status: ExtractJobStatus::Queued,
                    order,
                    steps: vec![Step {
                        name: "queued".to_string(),
                        status: "queued".to_string(),
                        detail: "任务已进入队列，等待开始。".to_string(),
                    }],
                    output: None,
                    error: None,
                },
            );
        }
        {
            let mut flags = self.cancel_flags.lock().expect("cancel mutex poisoned");
            flags.insert(job_id.clone(), Arc::clone(&cancel_flag));
        }

        let message = ExtractJobMessage {
            job_id: job_id.clone(),
            input,
            cancel_flag,
        };
        match self.sender.try_send(message) {
            Ok(()) => self.snapshot(&job_id).ok_or(QueueError::Closed),
            Err(mpsc::error::TrySendError::Full(message)) => {
                self.remove(&message.job_id);
                Err(QueueError::Full)
            }
            Err(mpsc::error::TrySendError::Closed(message)) => {
                self.remove(&message.job_id);
                Err(QueueError::Closed)
            }
        }
    }

    fn snapshot(&self, job_id: &str) -> Option<ExtractJobSnapshot> {
        snapshot_from_jobs(&self.jobs, job_id)
    }

    async fn cancel(&self, job_id: &str) -> Option<ExtractJobSnapshot> {
        let mut should_signal_cancel = false;
        {
            let mut jobs = self.jobs.lock().expect("queue mutex poisoned");
            let job = jobs.get_mut(job_id)?;
            if matches!(
                job.status,
                ExtractJobStatus::Queued | ExtractJobStatus::Running
            ) {
                should_signal_cancel = true;
                job.status = ExtractJobStatus::Canceled;
                job.output = None;
                job.error = Some(JOB_CANCELED_MESSAGE.to_string());
                job.steps.push(Step {
                    name: "canceled".to_string(),
                    status: "warn".to_string(),
                    detail: JOB_CANCELED_MESSAGE.to_string(),
                });
            }
        }
        if should_signal_cancel {
            let flags = self.cancel_flags.lock().expect("cancel mutex poisoned");
            if let Some(flag) = flags.get(job_id) {
                flag.store(true, Ordering::Relaxed);
            }
        }
        self.snapshot(job_id)
    }

    fn remove(&self, job_id: &str) {
        let mut jobs = self.jobs.lock().expect("queue mutex poisoned");
        jobs.remove(job_id);
        drop(jobs);
        remove_cancel_flag(&self.cancel_flags, job_id);
    }

    #[cfg(all(test, feature = "postgres-integration-tests"))]
    fn new_unstarted_for_test(
        capacity: usize,
        _auth: AuthStore,
    ) -> (Self, mpsc::Receiver<ExtractJobMessage>) {
        let (sender, receiver) = mpsc::channel::<ExtractJobMessage>(capacity);
        (
            Self {
                sender,
                jobs: Arc::new(StdMutex::new(BTreeMap::<String, ExtractJob>::new())),
                cancel_flags: Arc::new(StdMutex::new(BTreeMap::<String, Arc<AtomicBool>>::new())),
                next_order: Arc::new(AtomicU64::new(1)),
            },
            receiver,
        )
    }
}

async fn run_extract_job(
    input: ExtractInput,
    progress: Option<ProgressSink>,
    cancel_flag: Arc<AtomicBool>,
) -> Result<ExtractOutput, ExtractError> {
    let transport = ReqwestTransport::new(&input.proxy)?;
    let mut transport = CancellableTransport {
        inner: transport,
        cancel_flag,
    };
    extract_link_with_progress(&mut transport, input, progress).await
}

struct CancellableTransport<T> {
    inner: T,
    cancel_flag: Arc<AtomicBool>,
}

#[async_trait]
impl<T: Transport + Send> Transport for CancellableTransport<T> {
    async fn send(&mut self, request: HttpRequest) -> Result<HttpResponse, ExtractError> {
        if self.cancel_flag.load(Ordering::Relaxed) {
            return Err(ExtractError::Canceled);
        }
        let response = self.inner.send(request).await;
        if self.cancel_flag.load(Ordering::Relaxed) {
            return Err(ExtractError::Canceled);
        }
        response
    }
}

fn set_job_running(jobs: &Arc<StdMutex<BTreeMap<String, ExtractJob>>>, job_id: &str) -> bool {
    let mut jobs = jobs.lock().expect("queue mutex poisoned");
    if let Some(job) = jobs.get_mut(job_id) {
        if job.status != ExtractJobStatus::Queued {
            return false;
        }
        job.status = ExtractJobStatus::Running;
        job.steps.push(Step {
            name: "running".to_string(),
            status: "running".to_string(),
            detail: "任务已开始执行。".to_string(),
        });
        return true;
    }
    false
}

fn push_job_step(jobs: &Arc<StdMutex<BTreeMap<String, ExtractJob>>>, job_id: &str, step: Step) {
    let mut jobs = jobs.lock().expect("queue mutex poisoned");
    if let Some(job) = jobs.get_mut(job_id) {
        if job.status == ExtractJobStatus::Canceled {
            return;
        }
        job.steps.push(step);
    }
}

fn set_job_finished(
    jobs: &Arc<StdMutex<BTreeMap<String, ExtractJob>>>,
    job_id: &str,
    result: Result<ExtractOutput, ExtractError>,
) {
    let mut jobs = jobs.lock().expect("queue mutex poisoned");
    if let Some(job) = jobs.get_mut(job_id) {
        if job.status == ExtractJobStatus::Canceled {
            return;
        }
        match result {
            Ok(output) => {
                job.status = ExtractJobStatus::Completed;
                if job.steps.is_empty() {
                    job.steps = output.steps.clone();
                } else {
                    for step in &output.steps {
                        if !job.steps.iter().any(|existing| existing == step) {
                            job.steps.push(step.clone());
                        }
                    }
                }
                job.output = Some(output);
                job.error = None;
            }
            Err(error) => {
                job.status = ExtractJobStatus::Failed;
                job.output = None;
                let error = error.to_string();
                job.steps.push(Step {
                    name: "error".to_string(),
                    status: "error".to_string(),
                    detail: error.clone(),
                });
                job.error = Some(error);
            }
        }
    }
}

fn job_is_canceled(jobs: &Arc<StdMutex<BTreeMap<String, ExtractJob>>>, job_id: &str) -> bool {
    let jobs = jobs.lock().expect("queue mutex poisoned");
    jobs.get(job_id)
        .map(|job| job.status == ExtractJobStatus::Canceled)
        .unwrap_or(true)
}

fn remove_cancel_flag(
    cancel_flags: &Arc<StdMutex<BTreeMap<String, Arc<AtomicBool>>>>,
    job_id: &str,
) {
    let mut flags = cancel_flags.lock().expect("cancel mutex poisoned");
    flags.remove(job_id);
}

fn snapshot_from_jobs(
    jobs: &Arc<StdMutex<BTreeMap<String, ExtractJob>>>,
    job_id: &str,
) -> Option<ExtractJobSnapshot> {
    let jobs = jobs.lock().expect("queue mutex poisoned");
    let job = jobs.get(job_id)?.clone();
    snapshot_from_locked_jobs(&jobs, job_id, job)
}

fn snapshot_from_locked_jobs(
    jobs: &BTreeMap<String, ExtractJob>,
    job_id: &str,
    job: ExtractJob,
) -> Option<ExtractJobSnapshot> {
    let queue_size = jobs
        .values()
        .filter(|job| job.status == ExtractJobStatus::Queued)
        .count();
    let position = match job.status {
        ExtractJobStatus::Queued => jobs
            .values()
            .filter(|candidate| {
                candidate.status == ExtractJobStatus::Queued && candidate.order <= job.order
            })
            .count(),
        _ => 0,
    };
    Some(ExtractJobSnapshot {
        job_id: job_id.to_string(),
        status: job.status,
        position,
        queue_size,
        steps: job.steps,
        output: job.output,
        error: job.error,
    })
}

fn prune_finished_jobs(
    jobs: &Arc<StdMutex<BTreeMap<String, ExtractJob>>>,
    finished_job_retained: usize,
) {
    let mut jobs = jobs.lock().expect("queue mutex poisoned");
    let mut finished = jobs
        .iter()
        .filter(|(_, job)| {
            matches!(
                job.status,
                ExtractJobStatus::Completed | ExtractJobStatus::Failed | ExtractJobStatus::Canceled
            )
        })
        .map(|(job_id, job)| (job.order, job_id.clone()))
        .collect::<Vec<_>>();
    if finished.len() <= finished_job_retained {
        return;
    }
    finished.sort_by_key(|(order, _)| *order);
    let remove_count = finished.len() - finished_job_retained;
    for (_, job_id) in finished.into_iter().take(remove_count) {
        jobs.remove(&job_id);
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HttpRequest {
    pub method: String,
    pub url: String,
    pub headers: BTreeMap<String, String>,
    pub body: RequestBody,
    pub stage_proxy: String,
    pub proxy_url: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum RequestBody {
    Empty,
    Json(Value),
    Form(BTreeMap<String, String>),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HttpResponse {
    pub status: u16,
    pub headers: BTreeMap<String, String>,
    pub body: String,
}

#[derive(Debug, thiserror::Error)]
pub enum ExtractError {
    #[error("Access Token is required")]
    MissingToken,
    #[error("任务已中断。")]
    Canceled,
    #[error("non-default --base-url must be localhost or loopback: {0}")]
    UnsafeBaseUrl(String),
    #[error("http error: {0}")]
    Http(String),
    #[error("bad response: {0}")]
    BadResponse(String),
    #[error("paypal provider failed: {detail}")]
    PaypalProviderFailed {
        detail: String,
        cs_id: String,
        processor_entity: String,
        stripe_hosted_url: String,
        amount: String,
        payment_method_id: String,
    },
}

#[async_trait]
pub trait Transport {
    async fn send(&mut self, request: HttpRequest) -> Result<HttpResponse, ExtractError>;
}

pub struct ReqwestTransport;

impl ReqwestTransport {
    pub fn new(_proxy: &str) -> Result<Self, ExtractError> {
        Ok(Self)
    }
}

pub async fn app_router() -> Router {
    app_router_with_state(AppState::new().await)
}

pub fn app_router_with_state(state: AppState) -> Router {
    Router::new()
        .route("/", get(index_page))
        .route("/api/config", get(api_config))
        .route("/api/auth/me", get(api_auth_me))
        .route("/api/auth/logout", post(api_auth_logout))
        .route("/api/cdk/bind", post(api_bind_cdk))
        .route("/api/oauth/linuxdo/login", get(linuxdo_oauth_login))
        .route("/api/oauth/linuxdo", get(linuxdo_oauth_callback))
        .route("/api/extract", post(api_extract))
        .route("/api/extract/{job_id}/cancel", post(api_extract_cancel))
        .route("/api/extract/{job_id}", get(api_extract_status))
        .with_state(state)
}

pub fn frontend_html() -> &'static str {
    include_str!("index.html")
}

async fn index_page() -> Html<&'static str> {
    Html(frontend_html())
}

pub async fn api_config() -> Json<LockedConfig> {
    Json(locked_config())
}

pub async fn api_auth_me(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> (StatusCode, Json<AuthApiResponse>) {
    match state.auth.user_from_headers(&headers).await {
        Ok(user) => (
            StatusCode::OK,
            Json(AuthApiResponse {
                ok: true,
                user: Some(user),
                error: None,
                login_url: None,
            }),
        ),
        Err(error) => auth_api_error(StatusCode::OK, error),
    }
}

pub async fn api_auth_logout(State(state): State<AppState>, headers: HeaderMap) -> Response {
    let secure_cookie = request_is_https(&headers);
    if let Some(session) = cookie_value(&headers, SESSION_COOKIE_NAME) {
        let _ = state.auth.logout(&session).await;
    }
    let mut response = Json(AuthApiResponse {
        ok: true,
        user: None,
        error: None,
        login_url: None,
    })
    .into_response();
    response.headers_mut().append(
        header::SET_COOKIE,
        clear_cookie(SESSION_COOKIE_NAME, secure_cookie),
    );
    response
}

pub async fn api_bind_cdk(
    State(state): State<AppState>,
    headers: HeaderMap,
    Json(input): Json<BindCdkInput>,
) -> Response {
    let secure_cookie = request_is_https(&headers);
    let logged_in_user = match state.auth.user_from_headers(&headers).await {
        Ok(user) => Some(user),
        Err(AuthError::Unauthorized) => None,
        Err(error) => return auth_api_error(StatusCode::UNAUTHORIZED, error).into_response(),
    };

    if let Some(user) = logged_in_user {
        match state.auth.bind_cdk(&user.linuxdo_id, &input.cdk).await {
            Ok(user) => {
                return (
                    StatusCode::OK,
                    Json(AuthApiResponse {
                        ok: true,
                        user: Some(user),
                        error: None,
                        login_url: None,
                    }),
                )
                    .into_response();
            }
            Err(AuthError::MissingCdk) => {
                return auth_api_error(StatusCode::BAD_REQUEST, AuthError::MissingCdk)
                    .into_response()
            }
            Err(AuthError::CdkNotReady) => {
                return auth_api_error(StatusCode::CONFLICT, AuthError::CdkNotReady).into_response()
            }
            Err(AuthError::CdkUnavailable) => {
                return auth_api_error(StatusCode::NOT_FOUND, AuthError::CdkUnavailable)
                    .into_response()
            }
            Err(AuthError::NoQuota) => {
                return auth_api_error(StatusCode::FORBIDDEN, AuthError::NoQuota).into_response()
            }
            Err(error) => return auth_api_error(StatusCode::UNAUTHORIZED, error).into_response(),
        }
    }

    let (session, user) = match state.auth.login_cdk_user(&input.cdk).await {
        Ok((session, user)) => (session, user),
        Err(AuthError::MissingCdk) => {
            return auth_api_error(StatusCode::BAD_REQUEST, AuthError::MissingCdk).into_response()
        }
        Err(AuthError::NoQuota) => {
            return auth_api_error(StatusCode::FORBIDDEN, AuthError::NoQuota).into_response()
        }
        Err(AuthError::CdkUnavailable) => {
            return auth_api_error(StatusCode::NOT_FOUND, AuthError::CdkUnavailable).into_response()
        }
        Err(error) => return auth_api_error(StatusCode::UNAUTHORIZED, error).into_response(),
    };

    let mut response = (
        StatusCode::OK,
        Json(AuthApiResponse {
            ok: true,
            user: Some(user),
            error: None,
            login_url: None,
        }),
    )
        .into_response();
    response
        .headers_mut()
        .append(header::SET_COOKIE, session_cookie(&session, secure_cookie));
    response
}

pub async fn linuxdo_oauth_login(State(state): State<AppState>, headers: HeaderMap) -> Response {
    let secure_cookie = request_is_https(&headers);
    let config = match linuxdo_oauth_config(&headers) {
        Ok(config) => config,
        Err(error) => return oauth_error_response(error),
    };
    let state_value = match state.auth.create_oauth_state().await {
        Ok(state_value) => state_value,
        Err(error) => return oauth_error_response(error),
    };
    let mut auth_url = match Url::parse(&config.auth_url) {
        Ok(url) => url,
        Err(_) => return oauth_error_response(AuthError::OAuth("授权地址无效。".to_string())),
    };
    auth_url
        .query_pairs_mut()
        .append_pair("response_type", "code")
        .append_pair("client_id", &config.client_id)
        .append_pair("redirect_uri", &config.redirect_uri)
        .append_pair("state", &state_value);
    let mut response = Redirect::temporary(auth_url.as_str()).into_response();
    response.headers_mut().append(
        header::SET_COOKIE,
        oauth_state_cookie(&state_value, secure_cookie),
    );
    response
}

pub async fn linuxdo_oauth_callback(
    State(state): State<AppState>,
    headers: HeaderMap,
    Query(query): Query<LinuxDoCallbackQuery>,
) -> Response {
    let secure_cookie = request_is_https(&headers);
    if let Some(error) = query.error {
        return oauth_error_response(AuthError::OAuth(error));
    }
    let Some(code) = query.code.filter(|value| !value.trim().is_empty()) else {
        return oauth_error_response(AuthError::OAuth("缺少授权码。".to_string()));
    };
    let Some(returned_state) = query.state.filter(|value| !value.trim().is_empty()) else {
        return oauth_error_response(AuthError::OAuth("缺少 state。".to_string()));
    };
    let Some(cookie_state) = cookie_value(&headers, OAUTH_STATE_COOKIE_NAME) else {
        return oauth_error_response(AuthError::OAuth("授权状态已过期，请重新登录。".to_string()));
    };
    let state_valid = match state.auth.consume_oauth_state(&returned_state).await {
        Ok(state_valid) => state_valid,
        Err(error) => return oauth_error_response(error),
    };
    if cookie_state != returned_state || !state_valid {
        return oauth_error_response(AuthError::OAuth(
            "授权状态校验失败，请重新登录。".to_string(),
        ));
    }
    let config = match linuxdo_oauth_config(&headers) {
        Ok(config) => config,
        Err(error) => return oauth_error_response(error),
    };
    let linuxdo_user = match fetch_linuxdo_user(&config, &code).await {
        Ok(user) => user,
        Err(error) => return oauth_error_response(error),
    };
    let (session, _) = match state
        .auth
        .login_linuxdo_user(linuxdo_user, config.min_trust_level)
        .await
    {
        Ok(value) => value,
        Err(error) => return oauth_error_response(error),
    };
    let mut response = Redirect::to("/").into_response();
    response
        .headers_mut()
        .append(header::SET_COOKIE, session_cookie(&session, secure_cookie));
    response.headers_mut().append(
        header::SET_COOKIE,
        clear_cookie(OAUTH_STATE_COOKIE_NAME, secure_cookie),
    );
    response
}

pub async fn api_extract(
    State(state): State<AppState>,
    _headers: HeaderMap,
    Json(input): Json<ExtractApiInput>,
) -> (StatusCode, Json<ExtractApiResponse>) {
    if normalize_access_token(&input.access_token).is_none() {
        return api_error(StatusCode::BAD_REQUEST, ExtractError::MissingToken);
    }
    let input = extract_input_for_api(input, configured_default_proxy());
    match state.queue.enqueue(input).await {
        Ok(job) => (
            StatusCode::ACCEPTED,
            Json(ExtractApiResponse {
                ok: true,
                output: None,
                error: None,
                job: Some(job),
            }),
        ),
        Err(QueueError::Full) => api_queue_error(StatusCode::TOO_MANY_REQUESTS, QueueError::Full),
        Err(QueueError::Closed) => {
            api_queue_error(StatusCode::SERVICE_UNAVAILABLE, QueueError::Closed)
        }
    }
}

pub async fn api_extract_cancel(
    State(state): State<AppState>,
    _headers: HeaderMap,
    Path(job_id): Path<String>,
) -> (StatusCode, Json<ExtractApiResponse>) {
    match state.queue.cancel(&job_id).await {
        Some(job) => (
            StatusCode::OK,
            Json(ExtractApiResponse {
                ok: true,
                output: job.output.clone(),
                error: job.error.clone(),
                job: Some(job),
            }),
        ),
        None => (
            StatusCode::NOT_FOUND,
            Json(ExtractApiResponse {
                ok: false,
                output: None,
                error: Some("任务不存在或已过期。".to_string()),
                job: None,
            }),
        ),
    }
}

pub async fn api_extract_status(
    State(state): State<AppState>,
    _headers: HeaderMap,
    Path(job_id): Path<String>,
) -> (StatusCode, Json<ExtractApiResponse>) {
    match state.queue.snapshot(&job_id) {
        Some(job) => {
            let ok = !matches!(
                job.status,
                ExtractJobStatus::Failed | ExtractJobStatus::Canceled
            );
            let output = job.output.clone();
            let error = job.error.clone();
            (
                StatusCode::OK,
                Json(ExtractApiResponse {
                    ok,
                    output,
                    error,
                    job: Some(job),
                }),
            )
        }
        None => (
            StatusCode::NOT_FOUND,
            Json(ExtractApiResponse {
                ok: false,
                output: None,
                error: Some("任务不存在或已过期。".to_string()),
                job: None,
            }),
        ),
    }
}

fn api_error(status: StatusCode, error: ExtractError) -> (StatusCode, Json<ExtractApiResponse>) {
    (
        status,
        Json(ExtractApiResponse {
            ok: false,
            output: None,
            error: Some(error.to_string()),
            job: None,
        }),
    )
}

fn api_queue_error(
    status: StatusCode,
    error: QueueError,
) -> (StatusCode, Json<ExtractApiResponse>) {
    (
        status,
        Json(ExtractApiResponse {
            ok: false,
            output: None,
            error: Some(error.to_string()),
            job: None,
        }),
    )
}

fn extract_input_for_api(input: ExtractApiInput, proxy: String) -> ExtractInput {
    ExtractInput {
        access_token: input.access_token,
        proxy,
        promotion_proxy: String::new(),
        base_url: String::new(),
        link_type: input.link_type.unwrap_or_else(|| "ideal".to_string()),
    }
}

fn configured_default_proxy() -> String {
    let env_proxy = env::var(DEFAULT_PROXY_ENV)
        .ok()
        .map(|value| value.trim().to_string())
        .filter(|value| !value.is_empty());
    env_proxy
        .or_else(|| {
            fs::read_to_string(".env")
                .ok()
                .map(|text| default_proxy_from_env_text(&text))
                .filter(|value| !value.is_empty())
        })
        .unwrap_or_default()
}

fn default_proxy_from_env_text(text: &str) -> String {
    env_value_from_text(text, DEFAULT_PROXY_ENV).unwrap_or_default()
}

fn env_value_from_text(text: &str, wanted_key: &str) -> Option<String> {
    for line in text.lines() {
        let line = line.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let line = line.strip_prefix("export ").unwrap_or(line).trim();
        let Some((key, value)) = line.split_once('=') else {
            continue;
        };
        if key.trim() != wanted_key {
            continue;
        }
        let value = value.trim();
        return Some(
            value
                .strip_prefix('"')
                .and_then(|value| value.strip_suffix('"'))
                .or_else(|| {
                    value
                        .strip_prefix('\'')
                        .and_then(|value| value.strip_suffix('\''))
                })
                .unwrap_or(value)
                .trim()
                .to_string(),
        );
    }
    None
}

/// Standalone reqwest send (no shared mut transport). Used for concurrent
/// Ideal approve shots with distinct sticky SIDs — same idea as Mode5 UPI.
async fn http_send_reqwest(request: HttpRequest) -> Result<HttpResponse, ExtractError> {
    let mut builder = reqwest::Client::builder()
        .redirect(Policy::none())
        .timeout(Duration::from_secs(HTTP_REQUEST_TIMEOUT_SECS));
    if !request.proxy_url.trim().is_empty() {
        let proxy_url = normalize_proxy_url_for_reqwest(&request.proxy_url);
        let proxy = reqwest::Proxy::all(&proxy_url)
            .map_err(|error| ExtractError::Http(format!("invalid proxy: {error}")))?;
        builder = builder.proxy(proxy);
    }
    let client = builder
        .build()
        .map_err(|error| ExtractError::Http(format!("client build failed: {error}")))?;
    let method = reqwest::Method::from_bytes(request.method.as_bytes())
        .map_err(|error| ExtractError::Http(format!("invalid method: {error}")))?;
    let mut req = client.request(method.clone(), &request.url);
    for (key, value) in &request.headers {
        req = req.header(key, value);
    }
    match &request.body {
        RequestBody::Empty => {}
        RequestBody::Json(body) => req = req.json(body),
        RequestBody::Form(form) if method == reqwest::Method::GET => req = req.query(form),
        RequestBody::Form(form) => req = req.form(form),
    }
    let response = req
        .send()
        .await
        .map_err(|error| ExtractError::Http(format!("request failed: {error}")))?;
    let status = response.status().as_u16();
    let mut headers = BTreeMap::new();
    for (key, value) in response.headers() {
        if let Ok(text) = value.to_str() {
            headers.insert(key.as_str().to_ascii_lowercase(), text.to_string());
        }
    }
    let body = response
        .text()
        .await
        .map_err(|error| ExtractError::Http(format!("response body failed: {error}")))?;
    Ok(HttpResponse {
        status,
        headers,
        body,
    })
}

#[async_trait]
impl Transport for ReqwestTransport {
    async fn send(&mut self, request: HttpRequest) -> Result<HttpResponse, ExtractError> {
        http_send_reqwest(request).await
    }
}

pub fn locked_config() -> LockedConfig {
    config_for_link_type(LinkType::Ideal)
}

fn config_for_link_type(link_type: LinkType) -> LockedConfig {
    match link_type {
        LinkType::Ideal => ideal_config(),
        LinkType::Paypal => paypal_config(),
    }
}

fn ideal_config() -> LockedConfig {
    LockedConfig {
        link_type: "ideal",
        billing_country: "NL",
        currency: "EUR",
        checkout_ui_mode: "custom",
        payment_locale: "auto",
        client_fingerprint: "chrome",
        user_agent: CHATGPT_CHROME_USER_AGENT,
        checkout_proxy_region: CHECKOUT_REGION,
        promotion_proxy_region: Some(PROMOTION_REGION),
        provider_proxy_region: PROVIDER_REGION,
        approve_proxy_region: APPROVE_REGION,
        approve_max_attempts: ideal_approve_max_attempts(),
        approve_concurrency: ideal_approve_concurrency(),
    }
}

fn paypal_config() -> LockedConfig {
    LockedConfig {
        link_type: "paypal",
        billing_country: "BR",
        currency: "USD",
        checkout_ui_mode: "hosted",
        payment_locale: "auto",
        client_fingerprint: "chrome",
        user_agent: PAYPAL_USER_AGENT,
        checkout_proxy_region: PAYPAL_CHECKOUT_REGION,
        promotion_proxy_region: None,
        provider_proxy_region: PAYPAL_PROVIDER_REGION,
        approve_proxy_region: PAYPAL_APPROVE_REGION,
        approve_max_attempts: MAX_APPROVE_ATTEMPTS,
        approve_concurrency: APPROVE_CONCURRENCY,
    }
}

fn bounded_env_usize(name: &str, default: usize, minimum: usize, maximum: usize) -> usize {
    env::var(name)
        .ok()
        .and_then(|value| value.trim().parse::<usize>().ok())
        .unwrap_or(default)
        .clamp(minimum, maximum)
}

fn ideal_approve_concurrency() -> usize {
    bounded_env_usize(IDEAL_APPROVE_WORKERS_ENV, APPROVE_CONCURRENCY, 1, 16)
}

fn ideal_approve_max_attempts() -> usize {
    bounded_env_usize(IDEAL_APPROVE_ATTEMPTS_ENV, MAX_APPROVE_ATTEMPTS, 1, 32)
}

fn ideal_poll_attempts_from_seconds(seconds: usize) -> usize {
    let interval_ms = REDIRECT_POLL_INTERVAL_MS as usize;
    let budget_ms = seconds.clamp(1, 300).saturating_mul(1000);
    budget_ms
        .saturating_add(interval_ms - 1)
        .saturating_div(interval_ms)
        .clamp(2, 430)
}

fn ideal_redirect_poll_attempts() -> usize {
    ideal_poll_attempts_from_seconds(bounded_env_usize(
        IDEAL_POLL_SECONDS_ENV,
        DEFAULT_IDEAL_POLL_SECONDS,
        1,
        300,
    ))
}

fn ideal_setup_error_grace_polls(total_attempts: usize) -> usize {
    // Kakao/UPI keeps polling after an early generic_decline because Stripe can
    // expose a stale SI error before the winning approve has materialized.
    total_attempts.min(APPROVED_REDIRECT_POLL_ATTEMPTS).max(4)
}

pub fn proxy_for_region(proxy: &str, region: &str) -> String {
    let proxy = proxy.trim();
    let region = proxy_region_value(proxy, region);
    if proxy.is_empty() || region.is_empty() {
        return proxy.to_string();
    }
    static REGION_RE: OnceLock<Regex> = OnceLock::new();
    static ST_RE: OnceLock<Regex> = OnceLock::new();
    let region_re =
        REGION_RE.get_or_init(|| Regex::new(r"region-[A-Za-z]{2}").expect("valid region regex"));
    let st_re = ST_RE.get_or_init(|| Regex::new(r"-st-[^-:@]+-sid-").expect("valid sticky regex"));
    let rewritten = region_re
        .replace(proxy, format!("region-{region}"))
        .to_string();
    if region.eq_ignore_ascii_case("JP") {
        rewritten
    } else {
        st_re.replace(&rewritten, "-sid-").to_string()
    }
}

fn proxy_with_fresh_sid(proxy: &str) -> String {
    let proxy = proxy.trim();
    if proxy.is_empty() {
        return String::new();
    }
    static SID_RE: OnceLock<Regex> = OnceLock::new();
    static SESSION_RE: OnceLock<Regex> = OnceLock::new();
    let fresh = &Uuid::new_v4().simple().to_string()[..8];
    let sid_re = SID_RE.get_or_init(|| Regex::new(r"(?i)sid-[^-:@]*-t-").expect("valid sid regex"));
    if sid_re.is_match(proxy) {
        return sid_re.replace(proxy, format!("sid-{fresh}-t-")).to_string();
    }
    // 711/RotGB sticky usernames use `session-12345678-sessTime-...`.
    // Previously every approve gun reused the same session/IP, making the
    // concurrent wave equivalent to repeated calls from one blocked exit.
    let session_re =
        SESSION_RE.get_or_init(|| Regex::new(r"(?i)session-[^-:@]+").expect("valid session regex"));
    if session_re.is_match(proxy) {
        return session_re
            .replace(proxy, format!("session-{fresh}"))
            .to_string();
    }
    proxy.to_string()
}

fn proxy_region_value(proxy: &str, region: &str) -> String {
    let region = region.trim();
    if uses_lowercase_proxy_region(proxy) {
        region.to_ascii_lowercase()
    } else {
        region.to_ascii_uppercase()
    }
}

fn uses_lowercase_proxy_region(proxy: &str) -> bool {
    let proxy = proxy.trim().to_ascii_lowercase();
    proxy.contains("PROXY_REDACTED") || (!proxy.contains("://") && proxy.split(':').count() >= 4)
}

fn normalize_proxy_url_for_reqwest(proxy: &str) -> String {
    let proxy = proxy.trim();
    if proxy.is_empty() || proxy.contains("://") {
        return proxy.to_string();
    }
    let mut parts = proxy.splitn(4, ':');
    let Some(host) = parts.next() else {
        return proxy.to_string();
    };
    let Some(port) = parts.next() else {
        return format!("http://{proxy}");
    };
    let Some(username) = parts.next() else {
        return format!("http://{proxy}");
    };
    let Some(password) = parts.next() else {
        return format!("http://{proxy}");
    };
    if host.trim().is_empty() || port.parse::<u16>().is_err() {
        return format!("http://{proxy}");
    }
    let Ok(mut url) = Url::parse(&format!("http://{host}:{port}")) else {
        return format!("http://{proxy}");
    };
    let _ = url.set_username(username);
    let _ = url.set_password(Some(password));
    url.to_string()
}

fn proxy_seed_for_attempt(proxy: &str, attempt: usize) -> String {
    if attempt <= 1 {
        proxy.to_string()
    } else {
        proxy_with_fresh_sid(proxy)
    }
}

fn proxy_region_from_url(proxy: &str) -> String {
    static REGION_RE: OnceLock<Regex> = OnceLock::new();
    let region_re =
        REGION_RE.get_or_init(|| Regex::new(r"region-([A-Za-z]{2})").expect("valid region regex"));
    region_re
        .captures(proxy)
        .and_then(|captures| captures.get(1))
        .map(|region| region.as_str().to_ascii_uppercase())
        .unwrap_or_default()
}

fn proxy_summary(proxy: &str) -> String {
    let proxy = proxy.trim();
    if proxy.is_empty() {
        return "no proxy".to_string();
    }
    let region = proxy_region_from_url(proxy);
    let target = normalize_proxy_url_for_reqwest(proxy);
    let host = Url::parse(&target)
        .ok()
        .and_then(|url| url.host_str().map(ToOwned::to_owned))
        .unwrap_or_else(|| "***".to_string());
    if region.is_empty() {
        host
    } else {
        format!("{region} / {host}")
    }
}

fn approved_proxy_cache_lock() -> &'static StdMutex<()> {
    static LOCK: OnceLock<StdMutex<()>> = OnceLock::new();
    LOCK.get_or_init(|| StdMutex::new(()))
}

fn approved_proxy_cache_key(token: &str, link_type: LinkType, region: &str) -> String {
    format!(
        "{}|{}|{}",
        approved_proxy_account_key(token),
        link_type.as_str(),
        region.trim().to_ascii_uppercase()
    )
}

fn approved_proxy_account_key(token: &str) -> String {
    let Some(payload) = jwt_payload(token) else {
        return "anonymous".to_string();
    };
    let profile = payload
        .get("https://api.openai.com/profile")
        .and_then(Value::as_object);
    for value in [
        profile
            .and_then(|profile| {
                profile
                    .get("email")
                    .or_else(|| profile.get("email_address"))
            })
            .and_then(Value::as_str),
        payload.get("chatgpt_account_id").and_then(Value::as_str),
        payload.get("chatgpt_user_id").and_then(Value::as_str),
        payload.get("user_id").and_then(Value::as_str),
        payload.get("sub").and_then(Value::as_str),
    ]
    .into_iter()
    .flatten()
    {
        let text = value.trim().to_ascii_lowercase();
        if !text.is_empty() {
            return stable_hash_24(&text);
        }
    }
    "anonymous".to_string()
}

fn stable_hash_24(value: &str) -> String {
    fn fnv(seed: u64, value: &str) -> u64 {
        let mut hash = seed;
        for byte in value.as_bytes() {
            hash ^= u64::from(*byte);
            hash = hash.wrapping_mul(0x100000001b3);
        }
        hash
    }
    let first = fnv(0xcbf29ce484222325, value);
    let second = fnv(0x84222325cbf29ce4, value);
    format!("{:016x}{:08x}", first, second as u32)
}

fn read_approved_proxy_cache() -> BTreeMap<String, ApprovedProxyEntry> {
    fs::read_to_string(APPROVED_PROXY_CACHE_FILE)
        .ok()
        .and_then(|text| serde_json::from_str::<BTreeMap<String, ApprovedProxyEntry>>(&text).ok())
        .unwrap_or_default()
}

fn write_approved_proxy_cache(cache: &BTreeMap<String, ApprovedProxyEntry>) {
    let path = FsPath::new(APPROVED_PROXY_CACHE_FILE);
    if let Some(parent) = path.parent() {
        let _ = fs::create_dir_all(parent);
    } else {
        let _ = fs::create_dir_all(RUN_OUTPUT_DIR);
    }
    if let Ok(text) = serde_json::to_string_pretty(cache) {
        let _ = fs::write(path, format!("{text}\n"));
    }
}

fn approved_proxy_for_request(token: &str, link_type: LinkType, region: &str) -> Option<String> {
    let region = region.trim().to_ascii_uppercase();
    let _guard = approved_proxy_cache_lock()
        .lock()
        .expect("approved proxy cache mutex poisoned");
    let cache = read_approved_proxy_cache();
    let entry = cache.get(&approved_proxy_cache_key(token, link_type, &region))?;
    if entry.proxy.trim().is_empty() {
        return None;
    }
    let entry_region = entry.region.trim().to_ascii_uppercase();
    if !region.is_empty() && !entry_region.is_empty() && entry_region != region {
        return None;
    }
    Some(entry.proxy.clone())
}

fn remember_approved_proxy(token: &str, link_type: LinkType, region: &str, proxy: &str) {
    let proxy = proxy.trim();
    if proxy.is_empty() {
        return;
    }
    let region = region.trim().to_ascii_uppercase();
    let account_key = approved_proxy_account_key(token);
    let key = approved_proxy_cache_key(token, link_type, &region);
    let entry = ApprovedProxyEntry {
        proxy: proxy.to_string(),
        region,
        link_type: link_type.as_str().to_string(),
        account_key,
        saved_at: now_epoch_secs().to_string(),
        proxy_summary: proxy_summary(proxy),
    };
    let _guard = approved_proxy_cache_lock()
        .lock()
        .expect("approved proxy cache mutex poisoned");
    let mut cache = read_approved_proxy_cache();
    cache.insert(key, entry);
    write_approved_proxy_cache(&cache);
}

async fn extract_link_with_progress<T: Transport>(
    transport: &mut T,
    input: ExtractInput,
    progress: Option<ProgressSink>,
) -> Result<ExtractOutput, ExtractError> {
    match LinkType::parse(&input.link_type)? {
        LinkType::Ideal => extract_ideal_link_with_progress(transport, input, progress).await,
        LinkType::Paypal => extract_paypal_link_with_progress(transport, input, progress).await,
    }
}

pub async fn extract_ideal_link<T: Transport>(
    transport: &mut T,
    input: ExtractInput,
) -> Result<ExtractOutput, ExtractError> {
    extract_ideal_link_with_progress(transport, input, None).await
}

/// Local WebUI / CLI entry with step progress callbacks (stderr streaming).
pub async fn extract_ideal_link_with_progress<T: Transport>(
    transport: &mut T,
    input: ExtractInput,
    progress: Option<ProgressSink>,
) -> Result<ExtractOutput, ExtractError> {
    let progress = progress.as_ref();
    let token = normalize_access_token(&input.access_token).ok_or(ExtractError::MissingToken)?;
    let base = EndpointBase::new(&input.base_url)?;
    if input.proxy.trim().is_empty() {
        return Err(ExtractError::BadResponse(
            "proxy is required for strict NL-bootstrap / VN-promotion / NL-iDEAL extraction"
                .to_string(),
        ));
    }
    let mut steps = Vec::new();
    let approve_concurrency = ideal_approve_concurrency();
    let approve_max_attempts = ideal_approve_max_attempts();
    let redirect_polls = ideal_redirect_poll_attempts();
    add_step_with_progress(
        &mut steps,
        "locked config",
        "ok",
        &format!(
            "ideal NL/EUR Chrome (Kakao/UPI request + materialize policy): NL bootstrap -> VN promo update -> NL tax/PM/confirm/approve -> redirect poll; approve_max={approve_max_attempts} approve_workers={approve_concurrency} rebuild_max={MAX_REBUILD_ATTEMPTS} redirect_polls={redirect_polls}"
        ),
        progress,
    );

    let mut last_error = None;
    for attempt in 1..=MAX_REBUILD_ATTEMPTS {
        if attempt > 1 {
            add_step_with_progress(
                &mut steps,
                "rebuild checkout",
                "info",
                &format!(
                    "attempt {attempt}/{MAX_REBUILD_ATTEMPTS}; fresh NL cs + VN promo (no multi-strategy churn)"
                ),
                progress,
            );
        }
        match run_ideal_attempt(
            transport,
            &base,
            &token,
            &input.proxy,
            &input.promotion_proxy,
            attempt,
            &mut steps,
            progress,
        )
        .await
        {
            Ok(mut output) => {
                output.steps = steps;
                return Ok(output);
            }
            Err(error) => {
                let retryable = !is_amount_policy_error(&error)
                    && (is_chatgpt_approve_blocked_error(&error)
                        || retryable_stripe_provider_error(&error)
                        || retryable_transient_error(&error));
                let detail = error.to_string();
                if !retryable || attempt >= MAX_REBUILD_ATTEMPTS {
                    return Err(error);
                }
                add_step_with_progress(
                    &mut steps,
                    "rebuild retry",
                    "warn",
                    &format!("{detail}; discarding current checkout and retrying"),
                    progress,
                );
                last_error = Some(error);
            }
        }
    }
    Err(last_error.unwrap_or_else(|| {
        ExtractError::BadResponse("extract failed after rebuild retries".to_string())
    }))
}

async fn run_ideal_attempt<T: Transport>(
    transport: &mut T,
    base: &EndpointBase,
    token: &str,
    proxy: &str,
    promotion_proxy_override: &str,
    attempt: usize,
    steps: &mut Vec<Step>,
    progress: Option<&ProgressSink>,
) -> Result<ExtractOutput, ExtractError> {
    let attempt_proxy = proxy_seed_for_attempt(proxy, attempt);
    let checkout_proxy = proxy_for_region(&attempt_proxy, CHECKOUT_REGION);
    // Prefer an explicit VN/BR promo seed from the WebUI dual-pool wrapper.
    // Fall back to rewriting the main sticky template to region-VN.
    let promotion_proxy = if !promotion_proxy_override.trim().is_empty() {
        let promo_seed = proxy_seed_for_attempt(promotion_proxy_override, attempt);
        proxy_for_region(&promo_seed, PROMOTION_REGION)
    } else {
        proxy_for_region(&attempt_proxy, PROMOTION_REGION)
    };
    let provider_proxy = proxy_for_region(&attempt_proxy, PROVIDER_REGION);
    // Keep the normal approval leg on the same vetted NL route that created
    // the iDEAL-capable Checkout Session. approve_with_retries itself rotates
    // to fresh SIDs only after an unsuccessful approval response.
    let approve_proxy = provider_proxy.clone();
    add_step_with_progress(
        steps,
        "proxy chain",
        "ok",
        &format!(
            "attempt {attempt}/{MAX_REBUILD_ATTEMPTS}; checkout={CHECKOUT_REGION}; promo={PROMOTION_REGION}{}; provider={PROVIDER_REGION}; approve={APPROVE_REGION}",
            if promotion_proxy_override.trim().is_empty() {
                ""
            } else {
                " (override seed)"
            }
        ),
        progress,
    );
    let device_id = Uuid::new_v4().to_string();
    let mut chatgpt_headers = chatgpt_headers(&token, &device_id);
    let checkout = create_checkout(
        transport,
        &base,
        &chatgpt_headers,
        &checkout_proxy,
        LinkType::Ideal,
    )
    .await?;
    add_step_with_progress(
        steps,
        "checkout",
        "ok",
        &format!("NL bootstrap cs={}", checkout.cs_id),
        progress,
    );

    let stripe_pk = if checkout.publishable_key.is_empty() {
        DEFAULT_STRIPE_PK.to_string()
    } else {
        checkout.publishable_key.clone()
    };
    let mut init = stripe_init(
        transport,
        &base,
        &checkout.cs_id,
        &stripe_pk,
        &provider_proxy,
        LinkType::Ideal,
    )
    .await?;
    add_step_with_progress(
        steps,
        "stripe init",
        "ok",
        &format!(
            "NL bootstrap amount={}; methods={}",
            expected_amount(&init.payload),
            stripe_init_payment_method_types(&init.payload).join(",")
        ),
        progress,
    );
    ensure_ideal_is_offered(&init.payload, "NL bootstrap")?;

    // Do not create a second VN Checkout Session. Stripe would bind that
    // session to card/link-only methods. Instead update the existing NL
    // session through a VN exit; the official ChatGPT checkout/update API
    // applies the eligible campaign without replacing the iDEAL method list.
    // At most one promo SID refresh on the same cs (cheaper than full rebuild).
    let mut amount = String::new();
    let mut promo_applied = false;
    let mut current_promotion_proxy = promotion_proxy.clone();
    for promo_try in 1..=2 {
        update_checkout_promotion(
            transport,
            &base,
            &chatgpt_headers,
            &checkout,
            &current_promotion_proxy,
        )
        .await?;
        add_step_with_progress(
            steps,
            "VN promotion update",
            "ok",
            &format!("checkout/update try {promo_try}/2; reinit NL"),
            progress,
        );

        match stripe_init(
            transport,
            &base,
            &checkout.cs_id,
            &stripe_pk,
            &provider_proxy,
            LinkType::Ideal,
        )
        .await
        {
            Ok(next_init) => {
                init = next_init;
            }
            Err(error) => {
                let text = error.to_string().to_ascii_lowercase();
                if text.contains("not_active") || text.contains("no longer active") {
                    return Err(ExtractError::BadResponse(format!(
                        "checkout_not_active after promo try {promo_try}: {error}"
                    )));
                }
                return Err(error);
            }
        }
        amount = expected_amount(&init.payload);
        ensure_ideal_is_offered(&init.payload, "VN promotion refresh")?;
        promo_applied = amount.parse::<i64>().unwrap_or(i64::MAX) <= 50;
        add_step_with_progress(
            steps,
            "VN promotion Stripe init",
            if promo_applied { "ok" } else { "warn" },
            &format!(
                "try {promo_try}/2; amount={amount}; methods={}",
                stripe_init_payment_method_types(&init.payload).join(",")
            ),
            progress,
        );
        if promo_applied {
            break;
        }
        if promo_try == 1 {
            current_promotion_proxy = proxy_with_fresh_sid(&promotion_proxy);
            add_step_with_progress(
                steps,
                "VN promotion retry",
                "info",
                "amount still high; one more promo with fresh VN sid (same cs)",
                progress,
            );
        }
    }
    if !promo_applied {
        return Err(ExtractError::BadResponse(format!(
            "amount policy failed after VN promotion update: amount={amount}, allowed<= 50"
        )));
    }

    // Prefer token profile email; never use example.com (fraud magnets).
    let email = account_email_from_token(&token).unwrap_or_else(|| {
        format!(
            "jan.de.vries.{}@outlook.com",
            &Uuid::new_v4().simple().to_string()[..10]
        )
    });
    // Soft taxes (PIX flake tolerance): a tax network blip must not throw away
    // an already free NL session after promo.
    match update_ideal_checkout_taxes(
        transport,
        &base,
        &chatgpt_headers,
        &checkout,
        &provider_proxy,
        &email,
    )
    .await
    {
        Ok(()) => {
            add_step_with_progress(steps, "iDEAL ChatGPT taxes", "ok", "country=NL", progress)
        }
        Err(error) => add_step_with_progress(
            steps,
            "iDEAL ChatGPT taxes",
            "warn",
            &format!("soft-skip: {error}"),
            progress,
        ),
    }
    match stripe_update_ideal_tax_region(
        transport,
        &base,
        &checkout.cs_id,
        &stripe_pk,
        &provider_proxy,
    )
    .await
    {
        Ok(()) => add_step_with_progress(
            steps,
            "iDEAL Stripe tax region",
            "ok",
            "country=NL",
            progress,
        ),
        Err(error) => add_step_with_progress(
            steps,
            "iDEAL Stripe tax region",
            "warn",
            &format!("soft-skip: {error}"),
            progress,
        ),
    }

    // Taxes can change the expected_amount/init_checksum. Refresh the entire
    // init payload before PM/confirm so Checkout does not reject the later
    // approval with checkout_upcoming_invoice_mismatch.
    init = stripe_init(
        transport,
        &base,
        &checkout.cs_id,
        &stripe_pk,
        &provider_proxy,
        LinkType::Ideal,
    )
    .await?;
    amount = expected_amount(&init.payload);
    ensure_ideal_is_offered(&init.payload, "tax refresh")?;
    if amount.parse::<i64>().unwrap_or(0) > 50 {
        return Err(ExtractError::BadResponse(format!(
            "amount policy failed after iDEAL tax sync: amount={amount}, allowed<= 50"
        )));
    }
    add_step_with_progress(
        steps,
        "iDEAL tax Stripe init",
        "ok",
        &format!(
            "amount={amount}; methods={}",
            stripe_init_payment_method_types(&init.payload).join(",")
        ),
        progress,
    );

    // Free SI (amount≈0): PIX proved detached pm_* often fails after approve with
    // setup_attempt_failed/generic_decline. Use inline payment_method_data confirm
    // so billing binds on the same submission (mode7 confirm_pix_inline).
    let mut stripe_ctx = stripe_context(&init.payload, LinkType::Ideal);
    let zero_due = amount.parse::<i64>().unwrap_or(0) <= 50;
    let mut payment_method_id;
    let mut confirm_payload;
    if zero_due {
        add_step_with_progress(
            steps,
            "payment method",
            "ok",
            "inline payment_method_data (free SI; no detached pm_)",
            progress,
        );
        confirm_payload = stripe_confirm_ideal_inline(
            transport,
            &base,
            &checkout,
            &stripe_ctx,
            &stripe_pk,
            &init.stripe_hosted_url,
            &provider_proxy,
            &email,
        )
        .await?;
        payment_method_id = find_nested_payment_method_id(&confirm_payload)
            .unwrap_or_else(|| "inline_ideal".to_string());
        add_step_with_progress(
            steps,
            "stripe confirm",
            "ok",
            &format!(
                "inline free SI; requires_approval={}; redirect={}; pm={}",
                confirm_requires_approval(&confirm_payload),
                extract_redirect_to_url(&confirm_payload).is_some(),
                payment_method_id
            ),
            progress,
        );
    } else {
        payment_method_id = create_ideal_payment_method(
            transport,
            &base,
            &checkout.cs_id,
            &stripe_pk,
            &provider_proxy,
            &email,
            &stripe_ctx,
        )
        .await?;
        add_step_with_progress(steps, "payment method", "ok", &payment_method_id, progress);
        confirm_payload = stripe_confirm(
            transport,
            &base,
            &checkout,
            &init,
            &stripe_ctx,
            &stripe_pk,
            &payment_method_id,
            &init.stripe_hosted_url,
            &provider_proxy,
        )
        .await?;
        add_step_with_progress(
            steps,
            "stripe confirm",
            "ok",
            &format!(
                "completed; requires_approval={}; redirect={}",
                confirm_requires_approval(&confirm_payload),
                extract_redirect_to_url(&confirm_payload).is_some()
            ),
            progress,
        );
    }

    // PIX/UPI-style post-confirm: approve once -> settle -> poll payment_pages.
    // One soft recovery (fresh pm_ + reconfirm + reapprove + poll) if redirect
    // still missing; then outer rebuild owns the next full checkout.
    let stripe_redirect_url = match extract_redirect_to_url(&confirm_payload) {
        Some(url) => url,
        None => {
            let needs_approval = confirm_requires_approval(&confirm_payload);
            let mut got = None;
            if needs_approval {
                chatgpt_headers.insert(
                    "referer".to_string(),
                    format!(
                        "https://chatgpt.com/checkout/{}/{}",
                        checkout.processor_entity, checkout.cs_id
                    ),
                );
                match approve_with_retries(
                    transport,
                    &base,
                    &chatgpt_headers,
                    &checkout,
                    &approve_proxy,
                    LinkType::Ideal,
                    Some(ApproveRedirectPoll {
                        stripe_pk: &stripe_pk,
                        poll_proxy: &provider_proxy,
                        stage_region: PROVIDER_REGION,
                        elements_session_id: Some(stripe_ctx.elements_session_id.as_str()),
                        stripe_js_id: Some(stripe_ctx.stripe_js_id.as_str()),
                        soft_setup_errors: true,
                    }),
                    steps,
                    progress,
                )
                .await
                {
                    Ok(approval) => got = approval.stripe_redirect_url,
                    Err(error) => {
                        add_step_with_progress(
                            steps,
                            "approve redirect",
                            "warn",
                            &format!("first wave missed redirect: {error}"),
                            progress,
                        );
                    }
                }
            } else {
                match poll_stripe_redirect(
                    transport,
                    &base,
                    &checkout.cs_id,
                    &stripe_pk,
                    &provider_proxy,
                    LinkType::Ideal,
                    PROVIDER_REGION,
                    redirect_poll_attempts_for_link_type(LinkType::Ideal),
                    steps,
                    progress,
                    Some(stripe_ctx.elements_session_id.as_str()),
                    Some(stripe_ctx.stripe_js_id.as_str()),
                    true,
                )
                .await
                {
                    Ok(url) => got = Some(url),
                    Err(error) => {
                        add_step_with_progress(
                            steps,
                            "stripe redirect",
                            "warn",
                            &format!("poll missed redirect: {error}"),
                            progress,
                        );
                    }
                }
            }

            // If SI already materialized without redirect, another full soft
            // recovery only burns NL/VN traffic — fail the attempt and let the
            // outer rebuild rotate proxies/cs once.
            let first_err_text = steps
                .iter()
                .rev()
                .find(|step| step.name.contains("redirect") && step.status == "warn")
                .map(|step| step.detail.clone())
                .unwrap_or_default();
            let si_stuck = first_err_text.contains("si=true")
                || first_err_text.contains("intent=")
                || first_err_text.contains("seti_");

            if got.is_none() && si_stuck {
                add_step_with_progress(
                    steps,
                    "soft recovery",
                    "warn",
                    "skip: SI already present without redirect (avoid burning another approve/poll wave)",
                    progress,
                );
            } else if got.is_none() {
                // Soft recovery mirrors PIX free SI: refresh init + inline ideal
                // payment_method_data (not detached pm_) + reapprove + poll.
                add_step_with_progress(
                    steps,
                    "soft recovery",
                    "info",
                    "re-init + inline ideal payment_method_data + reconfirm + reapprove + poll on same cs",
                    progress,
                );
                init = stripe_init(
                    transport,
                    &base,
                    &checkout.cs_id,
                    &stripe_pk,
                    &provider_proxy,
                    LinkType::Ideal,
                )
                .await?;
                amount = expected_amount(&init.payload);
                ensure_ideal_is_offered(&init.payload, "soft recovery init")?;
                if amount.parse::<i64>().unwrap_or(0) > 50 {
                    return Err(ExtractError::BadResponse(format!(
                        "amount policy failed during soft recovery: amount={amount}, allowed<= 50"
                    )));
                }
                stripe_ctx = stripe_context(&init.payload, LinkType::Ideal);
                confirm_payload = stripe_confirm_ideal_inline(
                    transport,
                    &base,
                    &checkout,
                    &stripe_ctx,
                    &stripe_pk,
                    &init.stripe_hosted_url,
                    &provider_proxy,
                    &email,
                )
                .await?;
                payment_method_id = find_nested_payment_method_id(&confirm_payload)
                    .unwrap_or_else(|| "inline_ideal_recovery".to_string());
                add_step_with_progress(
                    steps,
                    "payment method",
                    "ok",
                    &format!("recovery inline {payment_method_id}"),
                    progress,
                );
                add_step_with_progress(
                    steps,
                    "stripe confirm",
                    "ok",
                    &format!(
                        "recovery inline; requires_approval={}; redirect={}",
                        confirm_requires_approval(&confirm_payload),
                        extract_redirect_to_url(&confirm_payload).is_some()
                    ),
                    progress,
                );
                if let Some(url) = extract_redirect_to_url(&confirm_payload) {
                    got = Some(url);
                } else if confirm_requires_approval(&confirm_payload) {
                    chatgpt_headers.insert(
                        "referer".to_string(),
                        format!(
                            "https://chatgpt.com/checkout/{}/{}",
                            checkout.processor_entity, checkout.cs_id
                        ),
                    );
                    let approval = approve_with_retries(
                        transport,
                        &base,
                        &chatgpt_headers,
                        &checkout,
                        &approve_proxy,
                        LinkType::Ideal,
                        Some(ApproveRedirectPoll {
                            stripe_pk: &stripe_pk,
                            poll_proxy: &provider_proxy,
                            stage_region: PROVIDER_REGION,
                            elements_session_id: Some(stripe_ctx.elements_session_id.as_str()),
                            stripe_js_id: Some(stripe_ctx.stripe_js_id.as_str()),
                            soft_setup_errors: true,
                        }),
                        steps,
                        progress,
                    )
                    .await?;
                    got = approval.stripe_redirect_url;
                } else {
                    got = Some(
                        poll_stripe_redirect(
                            transport,
                            &base,
                            &checkout.cs_id,
                            &stripe_pk,
                            &provider_proxy,
                            LinkType::Ideal,
                            PROVIDER_REGION,
                            redirect_poll_attempts_for_link_type(LinkType::Ideal),
                            steps,
                            progress,
                            Some(stripe_ctx.elements_session_id.as_str()),
                            Some(stripe_ctx.stripe_js_id.as_str()),
                            true,
                        )
                        .await?,
                    );
                }
            }

            got.ok_or_else(|| {
                ExtractError::BadResponse(
                    "approved/polled but stripe redirect url missing after soft recovery"
                        .to_string(),
                )
            })?
        }
    };

    let provider_redirect_url = resolve_external_redirect(
        transport,
        &base,
        &stripe_redirect_url,
        &provider_proxy,
        LinkType::Ideal,
    )
    .await?;
    let long_url = if provider_redirect_url.is_empty() {
        stripe_redirect_url.clone()
    } else {
        provider_redirect_url.clone()
    };
    add_step_with_progress(steps, "provider redirect", "ok", &long_url, progress);

    Ok(ExtractOutput {
        ok: true,
        cs_id: checkout.cs_id,
        billing_country: "NL".to_string(),
        currency: "EUR".to_string(),
        payment_method_id,
        stripe_redirect_url,
        provider_redirect_url,
        long_url,
        amount: amount.clone(),
        amount_display: display_amount(&amount),
        fallback: false,
        provider_error: String::new(),
        config: config_for_link_type(LinkType::Ideal),
        steps: steps.clone(),
    })
}

async fn extract_paypal_link_with_progress<T: Transport>(
    transport: &mut T,
    input: ExtractInput,
    progress: Option<ProgressSink>,
) -> Result<ExtractOutput, ExtractError> {
    let progress = progress.as_ref();
    let token = normalize_access_token(&input.access_token).ok_or(ExtractError::MissingToken)?;
    let base = EndpointBase::new(&input.base_url)?;
    if input.proxy.trim().is_empty() {
        return Err(ExtractError::BadResponse(
            "proxy is required for strict BR-JP-BR PayPal extraction with BR billing address"
                .to_string(),
        ));
    }
    let mut steps = Vec::new();
    add_step_with_progress(
        &mut steps,
        "locked config",
        "ok",
        "paypal BR billing address / USD Chrome checkout BR provider JP approve BR attempts=10 approve_attempts=20",
        progress,
    );

    let mut last_error = None;
    let mut last_fallback = None;
    for attempt in 1..=PAYPAL_PROVIDER_MAX_ATTEMPTS {
        if attempt > 1 {
            add_step_with_progress(
                &mut steps,
                "rebuild checkout",
                "info",
                &format!("attempt {attempt}/{PAYPAL_PROVIDER_MAX_ATTEMPTS}; proxy chain {PAYPAL_CHECKOUT_REGION}->{PAYPAL_PROVIDER_REGION}->{PAYPAL_APPROVE_REGION} retry"),
                progress,
            );
        }
        match run_paypal_attempt(
            transport,
            &base,
            &token,
            &input.proxy,
            attempt,
            &mut steps,
            progress,
        )
        .await
        {
            Ok(mut output) => {
                output.steps = steps;
                return Ok(output);
            }
            Err(error) => {
                if let Some(fallback) = paypal_fallback_from_error(&error) {
                    last_fallback = Some(fallback);
                }
                let retryable = is_amount_policy_error(&error)
                    || is_chatgpt_approve_blocked_error(&error)
                    || retryable_paypal_provider_error(&error)
                    || retryable_transient_error(&error);
                let detail = error.to_string();
                if !retryable || attempt >= PAYPAL_PROVIDER_MAX_ATTEMPTS {
                    if let Some(fallback) = last_fallback {
                        add_step_with_progress(
                            &mut steps,
                            "provider fallback",
                            "warn",
                            &format!("{detail}; returning hosted checkout link"),
                            progress,
                        );
                        return Ok(paypal_fallback_output(fallback, &steps, detail));
                    }
                    return Err(error);
                }
                add_step_with_progress(
                    &mut steps,
                    "rebuild retry",
                    "warn",
                    &format!("{detail}; discarding current checkout and retrying"),
                    progress,
                );
                last_error = Some(error);
            }
        }
    }
    if let Some(fallback) = last_fallback {
        add_step_with_progress(
            &mut steps,
            "provider fallback",
            "warn",
            "paypal extract failed after retries; returning hosted checkout link",
            progress,
        );
        return Ok(paypal_fallback_output(
            fallback,
            &steps,
            last_error
                .map(|error| error.to_string())
                .unwrap_or_else(|| "paypal extract failed after retries".to_string()),
        ));
    }
    Err(last_error.unwrap_or_else(|| {
        ExtractError::BadResponse("paypal extract failed after retries".to_string())
    }))
}

async fn run_paypal_attempt<T: Transport>(
    transport: &mut T,
    base: &EndpointBase,
    token: &str,
    proxy: &str,
    attempt: usize,
    steps: &mut Vec<Step>,
    progress: Option<&ProgressSink>,
) -> Result<ExtractOutput, ExtractError> {
    let attempt_proxy = proxy_seed_for_attempt(proxy, attempt);
    let checkout_proxy = proxy_for_region(&attempt_proxy, PAYPAL_CHECKOUT_REGION);
    let provider_proxy = proxy_for_region(&attempt_proxy, PAYPAL_PROVIDER_REGION);
    let approve_proxy =
        proxy_with_fresh_sid(&proxy_for_region(&attempt_proxy, PAYPAL_APPROVE_REGION));
    add_step_with_progress(
        steps,
        "proxy chain",
        "ok",
        &format!("attempt {attempt}/{PAYPAL_PROVIDER_MAX_ATTEMPTS}; checkout={PAYPAL_CHECKOUT_REGION}; provider={PAYPAL_PROVIDER_REGION}; approve={PAYPAL_APPROVE_REGION}"),
        progress,
    );

    let device_id = Uuid::new_v4().to_string();
    let mut chatgpt_headers = chatgpt_headers_for(token, &device_id, LinkType::Paypal);
    let checkout = create_checkout(
        transport,
        base,
        &chatgpt_headers,
        &checkout_proxy,
        LinkType::Paypal,
    )
    .await?;
    add_step_with_progress(steps, "checkout", "ok", &checkout.cs_id, progress);

    let stripe_pk = if checkout.publishable_key.is_empty() {
        DEFAULT_STRIPE_PK.to_string()
    } else {
        checkout.publishable_key.clone()
    };
    let init = stripe_init(
        transport,
        base,
        &checkout.cs_id,
        &stripe_pk,
        &provider_proxy,
        LinkType::Paypal,
    )
    .await?;
    add_step_with_progress(
        steps,
        "stripe init",
        "ok",
        &init.stripe_hosted_url,
        progress,
    );

    let amount = expected_amount(&init.payload);
    if amount.parse::<i64>().unwrap_or(0) > 50 {
        let error = ExtractError::BadResponse(format!(
            "amount policy failed: amount={amount}, allowed<= 50"
        ));
        return Err(paypal_provider_failed(error, &checkout, &init, &amount, ""));
    }

    let email = account_email_from_token(token).unwrap_or_else(|| {
        format!(
            "buyer.{}@example.com",
            &Uuid::new_v4().simple().to_string()[..12]
        )
    });
    let paypal_billing_country = paypal_billing_country_for_provider_region(PAYPAL_PROVIDER_REGION);
    stripe_update_paypal_tax_region(
        transport,
        base,
        &checkout.cs_id,
        &stripe_pk,
        &provider_proxy,
        paypal_billing_country,
    )
    .await
    .map_err(|error| paypal_provider_failed(error, &checkout, &init, &amount, ""))?;
    add_step_with_progress(
        steps,
        "paypal tax region",
        "ok",
        &format!(
            "country={}; state={}",
            paypal_billing_country,
            paypal_billing_state(paypal_billing_country).unwrap_or("-")
        ),
        progress,
    );

    let ctx = stripe_context(&init.payload, LinkType::Paypal);
    let inline_confirm = attempt % 2 == 0;
    add_step_with_progress(
        steps,
        "payment method",
        "info",
        if inline_confirm {
            "strategy=inline; submit payment_method_data in confirm"
        } else {
            "strategy=baseline; create PayPal payment_method before confirm"
        },
        progress,
    );
    let (payment_method_id, confirm_payload) = if inline_confirm {
        let payload = stripe_confirm_paypal_inline(
            transport,
            base,
            &checkout,
            &ctx,
            &stripe_pk,
            &init.stripe_hosted_url,
            &provider_proxy,
            &email,
            paypal_billing_country,
        )
        .await
        .map_err(|error| paypal_provider_failed(error, &checkout, &init, &amount, ""))?;
        let pm_id = find_nested_payment_method_id(&payload).unwrap_or_default();
        add_step_with_progress(
            steps,
            "payment method",
            "ok",
            if pm_id.is_empty() {
                "inline confirm completed"
            } else {
                &pm_id
            },
            progress,
        );
        (pm_id, payload)
    } else {
        let pm_id = create_paypal_payment_method(
            transport,
            base,
            &checkout.cs_id,
            &stripe_pk,
            &provider_proxy,
            &email,
            paypal_billing_country,
            &ctx,
        )
        .await
        .map_err(|error| paypal_provider_failed(error, &checkout, &init, &amount, ""))?;
        add_step_with_progress(steps, "payment method", "ok", &pm_id, progress);
        let payload = stripe_confirm_paypal(
            transport,
            base,
            &checkout,
            &ctx,
            &stripe_pk,
            &pm_id,
            &init.stripe_hosted_url,
            &provider_proxy,
        )
        .await
        .map_err(|error| paypal_provider_failed(error, &checkout, &init, &amount, &pm_id))?;
        (pm_id, payload)
    };
    add_step_with_progress(steps, "stripe confirm", "ok", "completed", progress);

    let stripe_redirect_url = match extract_redirect_to_url(&confirm_payload) {
        Some(url) => url,
        None => {
            let mut effective_approve_proxy = approve_proxy.clone();
            if let Some(cached_proxy) =
                approved_proxy_for_request(token, LinkType::Paypal, PAYPAL_APPROVE_REGION)
            {
                add_step_with_progress(
                    steps,
                    "approved proxy cache",
                    "ok",
                    &format!(
                        "using cached approve/poll proxy: {}",
                        proxy_summary(&cached_proxy)
                    ),
                    progress,
                );
                effective_approve_proxy = cached_proxy;
            }
            if confirm_requires_approval(&confirm_payload) {
                chatgpt_headers.insert(
                    "referer".to_string(),
                    format!(
                        "https://chatgpt.com/checkout/{}/{}",
                        checkout.processor_entity, checkout.cs_id
                    ),
                );
                let approval = approve_with_retries(
                    transport,
                    base,
                    &chatgpt_headers,
                    &checkout,
                    &effective_approve_proxy,
                    LinkType::Paypal,
                    Some(ApproveRedirectPoll {
                        stripe_pk: &stripe_pk,
                        poll_proxy: &effective_approve_proxy,
                        stage_region: PAYPAL_APPROVE_REGION,
                        elements_session_id: None,
                        stripe_js_id: None,
                        soft_setup_errors: false,
                    }),
                    steps,
                    progress,
                )
                .await
                .map_err(|error| {
                    paypal_provider_failed(error, &checkout, &init, &amount, &payment_method_id)
                })?;
                approval.stripe_redirect_url.ok_or_else(|| {
                    paypal_provider_failed(
                        ExtractError::BadResponse(
                            "approve completed without stripe redirect url".to_string(),
                        ),
                        &checkout,
                        &init,
                        &amount,
                        &payment_method_id,
                    )
                })?
            } else {
                poll_stripe_redirect(
                    transport,
                    base,
                    &checkout.cs_id,
                    &stripe_pk,
                    &effective_approve_proxy,
                    LinkType::Paypal,
                    PAYPAL_APPROVE_REGION,
                    redirect_poll_attempts_for_link_type(LinkType::Paypal),
                    steps,
                    progress,
                    None,
                    None,
                    false,
                )
                .await
                .map_err(|error| {
                    paypal_provider_failed(error, &checkout, &init, &amount, &payment_method_id)
                })?
            }
        }
    };

    let provider_redirect_url = resolve_external_redirect(
        transport,
        base,
        &stripe_redirect_url,
        &provider_proxy,
        LinkType::Paypal,
    )
    .await
    .map_err(|error| {
        paypal_provider_failed(error, &checkout, &init, &amount, &payment_method_id)
    })?;
    let long_url = if provider_redirect_url.is_empty() {
        stripe_redirect_url.clone()
    } else {
        provider_redirect_url.clone()
    };
    add_step_with_progress(steps, "provider redirect", "ok", &long_url, progress);

    Ok(ExtractOutput {
        ok: true,
        cs_id: checkout.cs_id,
        billing_country: paypal_billing_country.to_string(),
        currency: "USD".to_string(),
        payment_method_id,
        stripe_redirect_url,
        provider_redirect_url,
        long_url,
        amount: amount.clone(),
        amount_display: display_amount_for(&amount, "USD"),
        fallback: false,
        provider_error: String::new(),
        config: config_for_link_type(LinkType::Paypal),
        steps: steps.clone(),
    })
}

#[derive(Debug, Clone)]
struct EndpointBase {
    raw: String,
    mock: bool,
}

impl EndpointBase {
    fn new(value: &str) -> Result<Self, ExtractError> {
        let supplied = value.trim().trim_end_matches('/');
        if supplied.is_empty() {
            return Ok(Self {
                raw: "https://chatgpt.com".to_string(),
                mock: false,
            });
        }
        let parsed =
            Url::parse(supplied).map_err(|_| ExtractError::UnsafeBaseUrl(supplied.to_string()))?;
        let official_chatgpt = matches!(parsed.host(), Some(Host::Domain(domain)) if domain.eq_ignore_ascii_case("chatgpt.com"));
        if official_chatgpt {
            return Ok(Self {
                raw: supplied.to_string(),
                mock: false,
            });
        }
        if is_local_base_host(&parsed) {
            return Ok(Self {
                raw: supplied.to_string(),
                mock: true,
            });
        }
        Err(ExtractError::UnsafeBaseUrl(supplied.to_string()))
    }

    fn chatgpt(&self, path: &str) -> String {
        if self.mock {
            format!("{}{}", self.raw, path)
        } else {
            format!("https://chatgpt.com{path}")
        }
    }

    fn stripe(&self, path: &str) -> String {
        if self.mock {
            format!("{}{}", self.raw, path)
        } else {
            format!("https://api.stripe.com{path}")
        }
    }

    fn redirect(&self, url: &str) -> String {
        if !self.mock {
            return url.to_string();
        }
        match Url::parse(url) {
            Ok(parsed) => format!("{}{}", self.raw, parsed.path()),
            Err(_) => url.to_string(),
        }
    }
}

fn is_local_base_host(parsed: &Url) -> bool {
    match parsed.host() {
        Some(Host::Domain(domain)) => domain.eq_ignore_ascii_case("localhost"),
        Some(Host::Ipv4(ip)) => ip.is_loopback(),
        Some(Host::Ipv6(ip)) => ip.is_loopback(),
        None => false,
    }
}

#[derive(Debug)]
struct Checkout {
    cs_id: String,
    processor_entity: String,
    publishable_key: String,
}

#[derive(Debug)]
struct InitPayload {
    stripe_hosted_url: String,
    payload: Value,
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct PaypalFallback {
    cs_id: String,
    processor_entity: String,
    stripe_hosted_url: String,
    amount: String,
    payment_method_id: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
struct ApprovedProxyEntry {
    proxy: String,
    region: String,
    link_type: String,
    account_key: String,
    saved_at: String,
    proxy_summary: String,
}

#[derive(Debug, Clone)]
struct StripeContext {
    stripe_js_id: String,
    client_session_id: String,
    guid: String,
    muid: String,
    sid: String,
    elements_session_id: String,
    elements_session_config_id: String,
    config_id: String,
    init_checksum: String,
    checkout_amount: String,
    locale: String,
    runtime_version: String,
    stripe_version: String,
}

fn add_step_with_progress(
    steps: &mut Vec<Step>,
    name: &str,
    status: &str,
    detail: &str,
    progress: Option<&ProgressSink>,
) {
    let step = Step {
        name: name.to_string(),
        status: status.to_string(),
        detail: detail.to_string(),
    };
    if let Some(progress) = progress {
        (progress.as_ref())(step.clone());
    }
    steps.push(step);
}

fn normalize_access_token(raw: &str) -> Option<String> {
    let trimmed = raw
        .trim()
        .strip_prefix("Bearer ")
        .unwrap_or(raw.trim())
        .trim();
    if trimmed.is_empty() {
        return None;
    }
    if trimmed.starts_with('{') || trimmed.starts_with('[') {
        if let Ok(value) = serde_json::from_str::<Value>(trimmed) {
            return find_token(&value);
        }
        return None;
    }
    Some(trimmed.to_string())
}

fn find_token(value: &Value) -> Option<String> {
    match value {
        Value::String(text) => normalize_access_token(text),
        Value::Array(items) => items.iter().find_map(find_token),
        Value::Object(map) => {
            for key in ["accessToken", "access_token", "token"] {
                if let Some(token) = map.get(key).and_then(find_token) {
                    return Some(token);
                }
            }
            map.values().find_map(find_token)
        }
        _ => None,
    }
}

fn jwt_payload(token: &str) -> Option<Value> {
    let payload = token.split('.').nth(1)?;
    let decoded = URL_SAFE_NO_PAD.decode(payload.as_bytes()).ok()?;
    serde_json::from_slice(&decoded).ok()
}

fn account_email_from_token(token: &str) -> Option<String> {
    let value = jwt_payload(token)?;
    let profile = value
        .get("https://api.openai.com/profile")
        .and_then(Value::as_object);
    if let Some(email) = profile
        .and_then(|profile| {
            profile
                .get("email")
                .or_else(|| profile.get("email_address"))
        })
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|email| email.contains('@'))
    {
        return Some(email.to_string());
    }
    let direct = value
        .get("email")
        .and_then(Value::as_str)
        .or_else(|| value.get("preferred_username").and_then(Value::as_str));
    direct
        .map(str::trim)
        .filter(|email| email.contains('@'))
        .map(ToOwned::to_owned)
}

fn chatgpt_headers(token: &str, device_id: &str) -> BTreeMap<String, String> {
    chatgpt_headers_for(token, device_id, LinkType::Ideal)
}

fn chatgpt_headers_for(
    token: &str,
    device_id: &str,
    link_type: LinkType,
) -> BTreeMap<String, String> {
    let mut headers = BTreeMap::new();
    let (user_agent, accept_language, browser_locale, sec_ch_ua, platform) = match link_type {
        LinkType::Ideal => (
            CHATGPT_CHROME_USER_AGENT,
            ACCEPT_LANGUAGE,
            BROWSER_LOCALE,
            "\"Google Chrome\";v=\"147\", \"Not.A/Brand\";v=\"8\", \"Chromium\";v=\"147\"",
            "\"Windows\"",
        ),
        LinkType::Paypal => (
            PAYPAL_USER_AGENT,
            PAYPAL_ACCEPT_LANGUAGE,
            PAYPAL_BROWSER_LOCALE,
            "\"Google Chrome\";v=\"147\", \"Chromium\";v=\"147\", \"Not.A/Brand\";v=\"24\"",
            "\"Windows\"",
        ),
    };
    headers.insert("user-agent".to_string(), user_agent.to_string());
    headers.insert("accept".to_string(), "application/json".to_string());
    headers.insert("accept-language".to_string(), accept_language.to_string());
    headers.insert("authorization".to_string(), format!("Bearer {token}"));
    headers.insert("origin".to_string(), "https://chatgpt.com".to_string());
    headers.insert("referer".to_string(), "https://chatgpt.com/".to_string());
    headers.insert("content-type".to_string(), "application/json".to_string());
    headers.insert("oai-device-id".to_string(), device_id.to_string());
    headers.insert("oai-language".to_string(), browser_locale.to_string());
    if link_type == LinkType::Paypal {
        headers.insert("oai-session-id".to_string(), Uuid::new_v4().to_string());
        headers.insert(
            "oai-client-version".to_string(),
            CHATGPT_CLIENT_VERSION.to_string(),
        );
        headers.insert(
            "oai-client-build-number".to_string(),
            CHATGPT_CLIENT_BUILD_NUMBER.to_string(),
        );
    }
    headers.insert("sec-fetch-dest".to_string(), "empty".to_string());
    headers.insert("sec-fetch-mode".to_string(), "cors".to_string());
    headers.insert("sec-fetch-site".to_string(), "same-origin".to_string());
    headers.insert("sec-ch-ua".to_string(), sec_ch_ua.to_string());
    headers.insert("sec-ch-ua-mobile".to_string(), "?0".to_string());
    headers.insert("sec-ch-ua-platform".to_string(), platform.to_string());
    headers.insert("cookie".to_string(), format!("oai-did={device_id}"));
    headers
}

fn stripe_headers() -> BTreeMap<String, String> {
    stripe_headers_for(LinkType::Ideal)
}

fn stripe_headers_for(link_type: LinkType) -> BTreeMap<String, String> {
    let mut headers = BTreeMap::new();
    let (user_agent, accept_language) = match link_type {
        LinkType::Ideal => (CHATGPT_CHROME_USER_AGENT, ACCEPT_LANGUAGE),
        LinkType::Paypal => (PAYPAL_USER_AGENT, PAYPAL_ACCEPT_LANGUAGE),
    };
    headers.insert("user-agent".to_string(), user_agent.to_string());
    headers.insert("accept-language".to_string(), accept_language.to_string());
    headers
}

async fn create_checkout<T: Transport>(
    transport: &mut T,
    base: &EndpointBase,
    headers: &BTreeMap<String, String>,
    checkout_proxy: &str,
    link_type: LinkType,
) -> Result<Checkout, ExtractError> {
    let config = config_for_link_type(link_type);
    let body = json!({
        "plan_name": "chatgptplusplan",
        "billing_details": { "country": config.billing_country, "currency": config.currency },
        "cancel_url": "https://chatgpt.com/#pricing",
        "promo_campaign": { "promo_campaign_id": "plus-1-month-free", "is_coupon_from_query_param": false },
        "checkout_ui_mode": config.checkout_ui_mode
    });
    let mut request_headers = headers.clone();
    request_headers.insert(
        "x-openai-target-path".to_string(),
        "/backend-api/payments/checkout".to_string(),
    );
    request_headers.insert(
        "x-openai-target-route".to_string(),
        "/backend-api/payments/checkout".to_string(),
    );
    let response = transport
        .send(HttpRequest {
            method: "POST".to_string(),
            url: base.chatgpt("/backend-api/payments/checkout"),
            headers: request_headers,
            body: RequestBody::Json(body),
            stage_proxy: format!("checkout:{}", config.checkout_proxy_region),
            proxy_url: checkout_proxy.to_string(),
        })
        .await?;
    let payload = json_response(response, "checkout create")?;
    let cs_id = first_string(&payload, &["checkout_session_id", "session_id", "id"])
        .filter(|value| value.starts_with("cs_"))
        .ok_or_else(|| {
            ExtractError::BadResponse(format!("checkout response missing cs_id: {payload}"))
        })?;
    Ok(Checkout {
        cs_id,
        processor_entity: first_string(&payload, &["processor_entity", "processorEntity"])
            .unwrap_or_else(|| "openai_ie".to_string()),
        publishable_key: first_string(&payload, &["publishable_key"]).unwrap_or_default(),
    })
}

async fn stripe_init<T: Transport>(
    transport: &mut T,
    base: &EndpointBase,
    cs_id: &str,
    stripe_pk: &str,
    provider_proxy: &str,
    link_type: LinkType,
) -> Result<InitPayload, ExtractError> {
    let mut form = BTreeMap::new();
    match link_type {
        LinkType::Ideal => {
            form.insert("browser_locale".to_string(), BROWSER_LOCALE.to_string());
            form.insert("browser_timezone".to_string(), BROWSER_TIMEZONE.to_string());
            form.insert(
                "elements_session_client[client_betas][0]".to_string(),
                "custom_checkout_server_updates_1".to_string(),
            );
            form.insert(
                "elements_session_client[client_betas][1]".to_string(),
                "custom_checkout_manual_approval_1".to_string(),
            );
            form.insert(
                "elements_session_client[elements_init_source]".to_string(),
                "custom_checkout".to_string(),
            );
            form.insert(
                "elements_session_client[referrer_host]".to_string(),
                "chatgpt.com".to_string(),
            );
            form.insert(
                "elements_session_client[stripe_js_id]".to_string(),
                Uuid::new_v4().to_string(),
            );
            form.insert(
                "elements_session_client[locale]".to_string(),
                ELEMENTS_LOCALE.to_string(),
            );
            form.insert(
                "elements_session_client[is_aggregation_expected]".to_string(),
                "false".to_string(),
            );
            form.insert(
                "elements_options_client[saved_payment_method][enable_save]".to_string(),
                "never".to_string(),
            );
            form.insert(
                "elements_options_client[saved_payment_method][enable_redisplay]".to_string(),
                "never".to_string(),
            );
            form.insert("key".to_string(), stripe_pk.to_string());
            form.insert(
                "_stripe_version".to_string(),
                STRIPE_VERSION_FULL.to_string(),
            );
        }
        LinkType::Paypal => {
            form.insert("key".to_string(), stripe_pk.to_string());
            form.insert("eid".to_string(), "NA".to_string());
            form.insert(
                "browser_locale".to_string(),
                PAYPAL_BROWSER_LOCALE.to_string(),
            );
            form.insert(
                "browser_timezone".to_string(),
                PAYPAL_BROWSER_TIMEZONE.to_string(),
            );
            form.insert("redirect_type".to_string(), "url".to_string());
        }
    }
    let config = config_for_link_type(link_type);
    let response = transport
        .send(HttpRequest {
            method: "POST".to_string(),
            url: base.stripe(&format!("/v1/payment_pages/{cs_id}/init")),
            headers: stripe_headers_for(link_type),
            body: RequestBody::Form(form),
            stage_proxy: format!("provider:{}", config.provider_proxy_region),
            proxy_url: provider_proxy.to_string(),
        })
        .await?;
    let payload = json_response(response, "stripe init")?;
    let stripe_hosted_url = first_string(&payload, &["stripe_hosted_url"]).ok_or_else(|| {
        ExtractError::BadResponse(format!(
            "stripe init response missing stripe_hosted_url: {payload}"
        ))
    })?;
    Ok(InitPayload {
        stripe_hosted_url,
        payload,
    })
}

async fn update_checkout_promotion<T: Transport>(
    transport: &mut T,
    base: &EndpointBase,
    headers: &BTreeMap<String, String>,
    checkout: &Checkout,
    promotion_proxy: &str,
) -> Result<(), ExtractError> {
    let path = "/backend-api/payments/checkout/update";
    let referer = format!(
        "https://chatgpt.com/checkout/{}/{}",
        checkout.processor_entity, checkout.cs_id
    );
    let body = json!({
        "checkout_session_id": checkout.cs_id,
        "processor_entity": checkout.processor_entity,
        "plan_name": "chatgptplusplan",
        "price_interval": "month",
        "seat_quantity": 1,
        "promo_campaign": {
            "promo_campaign_id": "plus-1-month-free",
            "is_coupon_from_query_param": false,
        },
    });
    let payload = json_response(
        transport
            .send(HttpRequest {
                method: "POST".to_string(),
                url: base.chatgpt(path),
                headers: target_headers(headers, path, &referer),
                body: RequestBody::Json(body),
                stage_proxy: format!("promotion:{PROMOTION_REGION}"),
                proxy_url: promotion_proxy.to_string(),
            })
            .await?,
        "chatgpt checkout promotion update",
    )?;
    if payload.get("success").and_then(Value::as_bool) == Some(false) {
        return Err(ExtractError::BadResponse(format!(
            "chatgpt checkout promotion update rejected: {payload}"
        )));
    }
    Ok(())
}

async fn update_ideal_checkout_taxes<T: Transport>(
    transport: &mut T,
    base: &EndpointBase,
    headers: &BTreeMap<String, String>,
    checkout: &Checkout,
    provider_proxy: &str,
    email: &str,
) -> Result<(), ExtractError> {
    let path = "/backend-api/payments/checkout/taxes";
    let referer = format!(
        "https://chatgpt.com/checkout/{}/{}",
        checkout.processor_entity, checkout.cs_id
    );
    let body = json!({
        "checkout_session_id": checkout.cs_id,
        "checkout_email": email,
        "billing_country": "NL",
        "billing_name": IDEAL_BILLING_NAME,
        "currency": "EUR",
        "tax_id": Value::Null,
        "processor_entity": checkout.processor_entity,
        "billing_address": {
            "line1": IDEAL_BILLING_LINE1,
            "city": IDEAL_BILLING_CITY,
            "country": "NL",
            "postal_code": IDEAL_BILLING_POSTAL_CODE,
        },
    });
    let _ = json_response(
        transport
            .send(HttpRequest {
                method: "POST".to_string(),
                url: base.chatgpt(path),
                headers: target_headers(headers, path, &referer),
                body: RequestBody::Json(body),
                stage_proxy: format!("provider:{PROVIDER_REGION}"),
                proxy_url: provider_proxy.to_string(),
            })
            .await?,
        "chatgpt checkout taxes",
    )?;
    Ok(())
}

async fn stripe_update_ideal_tax_region<T: Transport>(
    transport: &mut T,
    base: &EndpointBase,
    cs_id: &str,
    stripe_pk: &str,
    provider_proxy: &str,
) -> Result<(), ExtractError> {
    let mut form = BTreeMap::new();
    form.insert("eid".to_string(), "NA".to_string());
    form.insert("tax_region[country]".to_string(), "NL".to_string());
    form.insert(
        "tax_region[postal_code]".to_string(),
        IDEAL_BILLING_POSTAL_CODE.to_string(),
    );
    form.insert(
        "tax_region[line1]".to_string(),
        IDEAL_BILLING_LINE1.to_string(),
    );
    form.insert(
        "tax_region[city]".to_string(),
        IDEAL_BILLING_CITY.to_string(),
    );
    form.insert("key".to_string(), stripe_pk.to_string());
    let _ = json_response(
        transport
            .send(HttpRequest {
                method: "POST".to_string(),
                url: base.stripe(&format!("/v1/payment_pages/{cs_id}")),
                headers: stripe_headers(),
                body: RequestBody::Form(form),
                stage_proxy: format!("provider:{PROVIDER_REGION}"),
                proxy_url: provider_proxy.to_string(),
            })
            .await?,
        "stripe ideal tax region",
    )?;
    Ok(())
}

fn stripe_init_payment_method_types(payload: &Value) -> Vec<String> {
    fn push(value: &Value, methods: &mut Vec<String>) {
        match value {
            Value::String(value) => {
                let method = value.trim().to_ascii_lowercase();
                if !method.is_empty() && !methods.iter().any(|item| item == &method) {
                    methods.push(method);
                }
            }
            Value::Array(values) => {
                for value in values {
                    push(value, methods);
                }
            }
            Value::Object(values) => {
                if let Some(kind) = values.get("type") {
                    push(kind, methods);
                }
            }
            _ => {}
        }
    }

    let mut methods = Vec::new();
    for source in [Some(payload), payload.get("elements_options")]
        .into_iter()
        .flatten()
    {
        for key in [
            "payment_method_types",
            "ordered_payment_method_types",
            "payment_method_specs",
            "custom_payment_methods",
        ] {
            if let Some(value) = source.get(key) {
                push(value, &mut methods);
            }
        }
    }
    methods
}

fn ensure_ideal_is_offered(payload: &Value, phase: &str) -> Result<(), ExtractError> {
    let methods = stripe_init_payment_method_types(payload);
    if !methods.is_empty() && !methods.iter().any(|method| method == "ideal") {
        return Err(ExtractError::BadResponse(format!(
            "{phase} checkout does not offer ideal; available payment methods: {}",
            methods.join(", ")
        )));
    }
    Ok(())
}

async fn create_ideal_payment_method<T: Transport>(
    transport: &mut T,
    base: &EndpointBase,
    cs_id: &str,
    stripe_pk: &str,
    provider_proxy: &str,
    email: &str,
    ctx: &StripeContext,
) -> Result<String, ExtractError> {
    let mut form = BTreeMap::new();
    form.insert(
        "billing_details[name]".to_string(),
        IDEAL_BILLING_NAME.to_string(),
    );
    form.insert("billing_details[email]".to_string(), email.to_string());
    form.insert(
        "billing_details[address][country]".to_string(),
        "NL".to_string(),
    );
    form.insert(
        "billing_details[address][line1]".to_string(),
        IDEAL_BILLING_LINE1.to_string(),
    );
    form.insert(
        "billing_details[address][city]".to_string(),
        IDEAL_BILLING_CITY.to_string(),
    );
    form.insert(
        "billing_details[address][postal_code]".to_string(),
        IDEAL_BILLING_POSTAL_CODE.to_string(),
    );
    form.insert("type".to_string(), "ideal".to_string());
    form.insert("ideal[bank]".to_string(), IDEAL_BANK.to_string());
    // UPI/PIX always stamp device ids on payment_methods create; missing them
    // can leave SI materialization flaky after OpenAI approve.
    form.insert("guid".to_string(), ctx.guid.clone());
    form.insert("muid".to_string(), ctx.muid.clone());
    form.insert("sid".to_string(), ctx.sid.clone());
    form.insert(
        "payment_user_agent".to_string(),
        format!(
            "stripe.js/{}; stripe-js-v3/{}; payment-element; deferred-intent",
            ctx.runtime_version, ctx.runtime_version
        ),
    );
    form.insert("referrer".to_string(), "https://chatgpt.com".to_string());
    form.insert("time_on_page".to_string(), "45000".to_string());
    form.insert(
        "client_attribution_metadata[checkout_session_id]".to_string(),
        cs_id.to_string(),
    );
    form.insert(
        "client_attribution_metadata[client_session_id]".to_string(),
        ctx.stripe_js_id.clone(),
    );
    form.insert(
        "client_attribution_metadata[checkout_config_id]".to_string(),
        ctx.config_id.clone(),
    );
    form.insert(
        "client_attribution_metadata[elements_session_id]".to_string(),
        ctx.elements_session_id.clone(),
    );
    form.insert(
        "client_attribution_metadata[elements_session_config_id]".to_string(),
        ctx.elements_session_config_id.clone(),
    );
    form.insert(
        "client_attribution_metadata[merchant_integration_source]".to_string(),
        "elements".to_string(),
    );
    form.insert(
        "client_attribution_metadata[merchant_integration_subtype]".to_string(),
        "payment-element".to_string(),
    );
    form.insert(
        "client_attribution_metadata[merchant_integration_version]".to_string(),
        "2021".to_string(),
    );
    // PIX/UPI free path: do not force deferred intent creation on amount=0.
    if ctx.checkout_amount.parse::<i64>().unwrap_or(0) > 0 {
        form.insert(
            "client_attribution_metadata[payment_intent_creation_flow]".to_string(),
            "deferred".to_string(),
        );
    }
    form.insert(
        "client_attribution_metadata[payment_method_selection_flow]".to_string(),
        "automatic".to_string(),
    );
    form.insert("key".to_string(), stripe_pk.to_string());
    let response = transport
        .send(HttpRequest {
            method: "POST".to_string(),
            url: base.stripe("/v1/payment_methods"),
            headers: stripe_headers(),
            body: RequestBody::Form(form),
            stage_proxy: "provider:NL".to_string(),
            proxy_url: provider_proxy.to_string(),
        })
        .await?;
    let payload = json_response(response, "stripe payment_methods")?;
    first_string(&payload, &["id"])
        .filter(|id| id.starts_with("pm_"))
        .ok_or_else(|| {
            ExtractError::BadResponse(format!("stripe payment_methods bad response: {payload}"))
        })
}

async fn stripe_update_paypal_tax_region<T: Transport>(
    transport: &mut T,
    base: &EndpointBase,
    cs_id: &str,
    stripe_pk: &str,
    provider_proxy: &str,
    billing_country: &str,
) -> Result<(), ExtractError> {
    let billing_country = paypal_billing_country_for_provider_region(billing_country);
    let mut updates = vec![vec![
        ("eid".to_string(), "NA".to_string()),
        (
            "tax_region[country]".to_string(),
            billing_country.to_string(),
        ),
        ("key".to_string(), stripe_pk.to_string()),
    ]];
    if let Some(state) = paypal_billing_state(billing_country) {
        updates.push(vec![
            ("eid".to_string(), "NA".to_string()),
            (
                "tax_region[country]".to_string(),
                billing_country.to_string(),
            ),
            ("tax_region[state]".to_string(), state.to_string()),
            ("key".to_string(), stripe_pk.to_string()),
        ]);
    }
    for update in updates {
        let form = update.into_iter().collect::<BTreeMap<_, _>>();
        let response = transport
            .send(HttpRequest {
                method: "POST".to_string(),
                url: base.stripe(&format!("/v1/payment_pages/{cs_id}")),
                headers: stripe_headers_for(LinkType::Paypal),
                body: RequestBody::Form(form),
                stage_proxy: format!("provider:{PAYPAL_PROVIDER_REGION}"),
                proxy_url: provider_proxy.to_string(),
            })
            .await?;
        let _ = json_response(response, "stripe paypal tax region")?;
    }
    Ok(())
}

async fn create_paypal_payment_method<T: Transport>(
    transport: &mut T,
    base: &EndpointBase,
    cs_id: &str,
    stripe_pk: &str,
    provider_proxy: &str,
    email: &str,
    billing_country: &str,
    ctx: &StripeContext,
) -> Result<String, ExtractError> {
    let mut form = paypal_billing_form("billing_details", email, billing_country);
    form.insert("type".to_string(), "paypal".to_string());
    form.insert("guid".to_string(), ctx.guid.clone());
    form.insert("muid".to_string(), ctx.muid.clone());
    form.insert("sid".to_string(), ctx.sid.clone());
    form.insert("_stripe_version".to_string(), ctx.stripe_version.clone());
    form.insert("key".to_string(), stripe_pk.to_string());
    form.insert(
        "payment_user_agent".to_string(),
        format!(
            "stripe.js/{}; stripe-js-v3/{}; checkout",
            ctx.runtime_version, ctx.runtime_version
        ),
    );
    form.insert(
        "client_attribution_metadata[client_session_id]".to_string(),
        ctx.client_session_id.clone(),
    );
    form.insert(
        "client_attribution_metadata[checkout_session_id]".to_string(),
        cs_id.to_string(),
    );
    form.insert(
        "client_attribution_metadata[merchant_integration_source]".to_string(),
        "checkout".to_string(),
    );
    form.insert(
        "client_attribution_metadata[merchant_integration_version]".to_string(),
        "custom_checkout".to_string(),
    );
    form.insert(
        "client_attribution_metadata[payment_method_selection_flow]".to_string(),
        "automatic".to_string(),
    );
    form.insert(
        "client_attribution_metadata[checkout_config_id]".to_string(),
        ctx.config_id.clone(),
    );

    let response = transport
        .send(HttpRequest {
            method: "POST".to_string(),
            url: base.stripe("/v1/payment_methods"),
            headers: stripe_headers_for(LinkType::Paypal),
            body: RequestBody::Form(form),
            stage_proxy: format!("provider:{PAYPAL_PROVIDER_REGION}"),
            proxy_url: provider_proxy.to_string(),
        })
        .await?;
    let payload = json_response(response, "stripe payment_methods")?;
    first_string(&payload, &["id"])
        .filter(|id| id.starts_with("pm_"))
        .ok_or_else(|| {
            ExtractError::BadResponse(format!("stripe payment_methods bad response: {payload}"))
        })
}

async fn stripe_confirm_paypal<T: Transport>(
    transport: &mut T,
    base: &EndpointBase,
    checkout: &Checkout,
    ctx: &StripeContext,
    stripe_pk: &str,
    payment_method_id: &str,
    stripe_hosted_url: &str,
    provider_proxy: &str,
) -> Result<Value, ExtractError> {
    let mut form = BTreeMap::new();
    form.insert("eid".to_string(), "NA".to_string());
    form.insert("payment_method".to_string(), payment_method_id.to_string());
    form.insert("expected_amount".to_string(), ctx.checkout_amount.clone());
    form.insert(
        "expected_payment_method_type".to_string(),
        "paypal".to_string(),
    );
    form.insert(
        "return_url".to_string(),
        paypal_confirm_return_url(
            &checkout.cs_id,
            &checkout.processor_entity,
            stripe_hosted_url,
        ),
    );
    form.insert("_stripe_version".to_string(), ctx.stripe_version.clone());
    form.insert("guid".to_string(), ctx.guid.clone());
    form.insert("muid".to_string(), ctx.muid.clone());
    form.insert("sid".to_string(), ctx.sid.clone());
    form.insert("key".to_string(), stripe_pk.to_string());
    form.insert("version".to_string(), ctx.runtime_version.clone());
    form.insert("init_checksum".to_string(), ctx.init_checksum.clone());
    form.insert(
        "client_attribution_metadata[client_session_id]".to_string(),
        ctx.client_session_id.clone(),
    );
    form.insert(
        "client_attribution_metadata[checkout_session_id]".to_string(),
        checkout.cs_id.clone(),
    );
    form.insert(
        "client_attribution_metadata[merchant_integration_source]".to_string(),
        "checkout".to_string(),
    );
    form.insert(
        "client_attribution_metadata[merchant_integration_version]".to_string(),
        "custom_checkout".to_string(),
    );
    form.insert(
        "client_attribution_metadata[payment_method_selection_flow]".to_string(),
        "automatic".to_string(),
    );
    form.insert(
        "client_attribution_metadata[checkout_config_id]".to_string(),
        ctx.config_id.clone(),
    );
    form.insert("link_brand".to_string(), "link".to_string());
    apply_stripe_fingerprint(&mut form, LinkType::Paypal);

    let response = transport
        .send(HttpRequest {
            method: "POST".to_string(),
            url: base.stripe(&format!("/v1/payment_pages/{}/confirm", checkout.cs_id)),
            headers: stripe_headers_for(LinkType::Paypal),
            body: RequestBody::Form(form),
            stage_proxy: format!("provider:{PAYPAL_PROVIDER_REGION}"),
            proxy_url: provider_proxy.to_string(),
        })
        .await?;
    if let Some(url) = extract_paypal_ba_approve_url_from_text(&response.body) {
        return Ok(json!({ "_ba_approve_url": url, "_raw_status": response.status }));
    }
    json_response(response, "stripe confirm")
}

async fn stripe_confirm_paypal_inline<T: Transport>(
    transport: &mut T,
    base: &EndpointBase,
    checkout: &Checkout,
    ctx: &StripeContext,
    stripe_pk: &str,
    stripe_hosted_url: &str,
    provider_proxy: &str,
    email: &str,
    billing_country: &str,
) -> Result<Value, ExtractError> {
    let mut form = BTreeMap::new();
    form.insert("guid".to_string(), ctx.guid.clone());
    form.insert("muid".to_string(), ctx.muid.clone());
    form.insert("sid".to_string(), ctx.sid.clone());
    form.insert(
        "payment_method_data[type]".to_string(),
        "paypal".to_string(),
    );
    form.insert("init_checksum".to_string(), ctx.init_checksum.clone());
    form.insert("version".to_string(), ctx.runtime_version.clone());
    form.insert("expected_amount".to_string(), ctx.checkout_amount.clone());
    form.insert(
        "expected_payment_method_type".to_string(),
        "paypal".to_string(),
    );
    form.insert(
        "return_url".to_string(),
        stripe_confirm_return_url(
            &checkout.cs_id,
            &checkout.processor_entity,
            stripe_hosted_url,
        ),
    );
    form.insert(
        "elements_session_client[session_id]".to_string(),
        ctx.elements_session_id.clone(),
    );
    form.insert(
        "elements_session_client[locale]".to_string(),
        ctx.locale.clone(),
    );
    form.insert(
        "elements_session_client[referrer_host]".to_string(),
        "chatgpt.com".to_string(),
    );
    form.insert(
        "elements_session_client[is_aggregation_expected]".to_string(),
        "false".to_string(),
    );
    form.insert(
        "elements_session_client[elements_init_source]".to_string(),
        "custom_checkout".to_string(),
    );
    form.insert(
        "elements_session_client[stripe_js_id]".to_string(),
        ctx.stripe_js_id.clone(),
    );
    form.insert(
        "elements_session_client[client_betas][0]".to_string(),
        "custom_checkout_server_updates_1".to_string(),
    );
    form.insert(
        "elements_session_client[client_betas][1]".to_string(),
        "custom_checkout_manual_approval_1".to_string(),
    );
    form.insert(
        "elements_options_client[saved_payment_method][enable_save]".to_string(),
        "never".to_string(),
    );
    form.insert(
        "elements_options_client[saved_payment_method][enable_redisplay]".to_string(),
        "never".to_string(),
    );
    form.insert(
        "client_attribution_metadata[client_session_id]".to_string(),
        ctx.stripe_js_id.clone(),
    );
    form.insert(
        "client_attribution_metadata[checkout_session_id]".to_string(),
        checkout.cs_id.clone(),
    );
    form.insert(
        "client_attribution_metadata[checkout_config_id]".to_string(),
        ctx.config_id.clone(),
    );
    form.insert(
        "client_attribution_metadata[elements_session_id]".to_string(),
        ctx.elements_session_id.clone(),
    );
    form.insert(
        "client_attribution_metadata[elements_session_config_id]".to_string(),
        ctx.elements_session_config_id.clone(),
    );
    form.insert(
        "client_attribution_metadata[merchant_integration_source]".to_string(),
        "checkout".to_string(),
    );
    form.insert(
        "client_attribution_metadata[merchant_integration_subtype]".to_string(),
        "payment-element".to_string(),
    );
    form.insert(
        "client_attribution_metadata[merchant_integration_version]".to_string(),
        "custom".to_string(),
    );
    form.insert(
        "client_attribution_metadata[payment_intent_creation_flow]".to_string(),
        "deferred".to_string(),
    );
    form.insert(
        "client_attribution_metadata[payment_method_selection_flow]".to_string(),
        "automatic".to_string(),
    );
    form.insert(
        "client_attribution_metadata[merchant_integration_additional_elements][0]".to_string(),
        "payment".to_string(),
    );
    form.insert(
        "client_attribution_metadata[merchant_integration_additional_elements][1]".to_string(),
        "address".to_string(),
    );
    form.insert(
        "consent[terms_of_service]".to_string(),
        "accepted".to_string(),
    );
    form.insert("key".to_string(), stripe_pk.to_string());
    form.insert(
        "_stripe_version".to_string(),
        STRIPE_VERSION_FULL.to_string(),
    );
    form.extend(paypal_billing_form(
        "payment_method_data[billing_details]",
        email,
        billing_country,
    ));

    let response = transport
        .send(HttpRequest {
            method: "POST".to_string(),
            url: base.stripe(&format!("/v1/payment_pages/{}/confirm", checkout.cs_id)),
            headers: stripe_headers_for(LinkType::Paypal),
            body: RequestBody::Form(form),
            stage_proxy: format!("provider:{PAYPAL_PROVIDER_REGION}"),
            proxy_url: provider_proxy.to_string(),
        })
        .await?;
    if let Some(url) = extract_paypal_ba_approve_url_from_text(&response.body) {
        return Ok(json!({ "_ba_approve_url": url, "_raw_status": response.status }));
    }
    json_response(response, "stripe inline confirm")
}

/// Free-trial iDEAL confirm with inline payment_method_data (no detached pm_).
///
/// Mirrors mode7 `confirm_pix_inline`: free SetupIntent only materializes after
/// OpenAI approve; a pre-created pm_* often rebinds as setup_attempt_failed /
/// generic_decline. Inline keeps billing on the same confirm submission.
async fn stripe_confirm_ideal_inline<T: Transport>(
    transport: &mut T,
    base: &EndpointBase,
    checkout: &Checkout,
    ctx: &StripeContext,
    stripe_pk: &str,
    stripe_hosted_url: &str,
    provider_proxy: &str,
    email: &str,
) -> Result<Value, ExtractError> {
    let mut form = BTreeMap::new();
    form.insert("eid".to_string(), "NA".to_string());
    form.insert("guid".to_string(), ctx.guid.clone());
    form.insert("muid".to_string(), ctx.muid.clone());
    form.insert("sid".to_string(), ctx.sid.clone());
    form.insert("expected_amount".to_string(), ctx.checkout_amount.clone());
    form.insert(
        "expected_payment_method_type".to_string(),
        "ideal".to_string(),
    );
    form.insert(
        "return_url".to_string(),
        stripe_confirm_return_url(
            &checkout.cs_id,
            &checkout.processor_entity,
            stripe_hosted_url,
        ),
    );
    form.insert("_stripe_version".to_string(), ctx.stripe_version.clone());
    form.insert("key".to_string(), stripe_pk.to_string());
    form.insert("version".to_string(), ctx.runtime_version.clone());
    form.insert("init_checksum".to_string(), ctx.init_checksum.clone());
    form.insert(
        "elements_session_client[session_id]".to_string(),
        ctx.elements_session_id.clone(),
    );
    form.insert(
        "elements_session_client[locale]".to_string(),
        ctx.locale.clone(),
    );
    form.insert(
        "elements_session_client[referrer_host]".to_string(),
        "chatgpt.com".to_string(),
    );
    form.insert(
        "elements_session_client[is_aggregation_expected]".to_string(),
        "false".to_string(),
    );
    form.insert(
        "elements_session_client[elements_init_source]".to_string(),
        "custom_checkout".to_string(),
    );
    form.insert(
        "elements_session_client[stripe_js_id]".to_string(),
        ctx.stripe_js_id.clone(),
    );
    form.insert(
        "elements_session_client[client_betas][0]".to_string(),
        "custom_checkout_server_updates_1".to_string(),
    );
    form.insert(
        "elements_session_client[client_betas][1]".to_string(),
        "custom_checkout_manual_approval_1".to_string(),
    );
    form.insert(
        "elements_options_client[saved_payment_method][enable_save]".to_string(),
        "auto".to_string(),
    );
    form.insert(
        "elements_options_client[saved_payment_method][enable_redisplay]".to_string(),
        "auto".to_string(),
    );
    form.insert(
        "client_attribution_metadata[client_session_id]".to_string(),
        ctx.stripe_js_id.clone(),
    );
    form.insert(
        "client_attribution_metadata[checkout_session_id]".to_string(),
        checkout.cs_id.clone(),
    );
    form.insert(
        "client_attribution_metadata[elements_session_id]".to_string(),
        ctx.elements_session_id.clone(),
    );
    form.insert(
        "client_attribution_metadata[elements_session_config_id]".to_string(),
        ctx.elements_session_config_id.clone(),
    );
    form.insert(
        "client_attribution_metadata[merchant_integration_source]".to_string(),
        "checkout".to_string(),
    );
    form.insert(
        "client_attribution_metadata[merchant_integration_subtype]".to_string(),
        "payment-element".to_string(),
    );
    form.insert(
        "client_attribution_metadata[merchant_integration_version]".to_string(),
        "custom".to_string(),
    );
    form.insert(
        "client_attribution_metadata[payment_method_selection_flow]".to_string(),
        "automatic".to_string(),
    );
    form.insert(
        "client_attribution_metadata[checkout_config_id]".to_string(),
        ctx.config_id.clone(),
    );
    form.insert(
        "client_attribution_metadata[merchant_integration_additional_elements][0]".to_string(),
        "payment".to_string(),
    );
    form.insert(
        "client_attribution_metadata[merchant_integration_additional_elements][1]".to_string(),
        "address".to_string(),
    );
    form.insert(
        "consent[terms_of_service]".to_string(),
        "accepted".to_string(),
    );
    form.insert("link_brand".to_string(), "link".to_string());
    // Inline ideal PM (PIX free-SI pattern) — do not send detached payment_method=.
    form.insert("payment_method_data[type]".to_string(), "ideal".to_string());
    form.insert(
        "payment_method_data[ideal][bank]".to_string(),
        IDEAL_BANK.to_string(),
    );
    form.insert(
        "payment_method_data[billing_details][name]".to_string(),
        IDEAL_BILLING_NAME.to_string(),
    );
    form.insert(
        "payment_method_data[billing_details][email]".to_string(),
        email.to_string(),
    );
    form.insert(
        "payment_method_data[billing_details][address][country]".to_string(),
        "NL".to_string(),
    );
    form.insert(
        "payment_method_data[billing_details][address][line1]".to_string(),
        IDEAL_BILLING_LINE1.to_string(),
    );
    form.insert(
        "payment_method_data[billing_details][address][city]".to_string(),
        IDEAL_BILLING_CITY.to_string(),
    );
    form.insert(
        "payment_method_data[billing_details][address][postal_code]".to_string(),
        IDEAL_BILLING_POSTAL_CODE.to_string(),
    );
    form.insert(
        "payment_method_data[payment_user_agent]".to_string(),
        format!(
            "stripe.js/{}; stripe-js-v3/{}; payment-element; deferred-intent",
            ctx.runtime_version, ctx.runtime_version
        ),
    );
    form.insert(
        "payment_method_data[referrer]".to_string(),
        "https://chatgpt.com".to_string(),
    );
    form.insert(
        "payment_method_data[time_on_page]".to_string(),
        "45000".to_string(),
    );
    form.insert("payment_method_data[guid]".to_string(), ctx.guid.clone());
    form.insert("payment_method_data[muid]".to_string(), ctx.muid.clone());
    form.insert("payment_method_data[sid]".to_string(), ctx.sid.clone());
    form.insert(
        "payment_method_data[client_attribution_metadata][client_session_id]".to_string(),
        ctx.stripe_js_id.clone(),
    );
    form.insert(
        "payment_method_data[client_attribution_metadata][checkout_session_id]".to_string(),
        checkout.cs_id.clone(),
    );
    form.insert(
        "payment_method_data[client_attribution_metadata][checkout_config_id]".to_string(),
        ctx.config_id.clone(),
    );
    form.insert(
        "payment_method_data[client_attribution_metadata][elements_session_id]".to_string(),
        ctx.elements_session_id.clone(),
    );
    form.insert(
        "payment_method_data[client_attribution_metadata][elements_session_config_id]".to_string(),
        ctx.elements_session_config_id.clone(),
    );
    form.insert(
        "payment_method_data[client_attribution_metadata][merchant_integration_source]".to_string(),
        "elements".to_string(),
    );
    form.insert(
        "payment_method_data[client_attribution_metadata][merchant_integration_subtype]"
            .to_string(),
        "payment-element".to_string(),
    );
    form.insert(
        "payment_method_data[client_attribution_metadata][merchant_integration_version]"
            .to_string(),
        "2021".to_string(),
    );
    form.insert(
        "payment_method_data[client_attribution_metadata][payment_method_selection_flow]"
            .to_string(),
        "automatic".to_string(),
    );
    form.insert(
        "payment_method_data[client_attribution_metadata][merchant_integration_additional_elements][0]"
            .to_string(),
        "payment".to_string(),
    );
    form.insert(
        "payment_method_data[client_attribution_metadata][merchant_integration_additional_elements][1]"
            .to_string(),
        "address".to_string(),
    );
    // Unlike PIX, iDEAL's custom Checkout confirm rejects top-level
    // `mandate_data` with `parameter_unknown`.  The consent is collected by
    // the iDEAL redirect itself, so keep the inline PM flow but omit those
    // PIX-only fields.
    let _ = apply_stripe_fingerprint(&mut form, LinkType::Ideal);
    let response = transport
        .send(HttpRequest {
            method: "POST".to_string(),
            url: base.stripe(&format!("/v1/payment_pages/{}/confirm", checkout.cs_id)),
            headers: stripe_headers(),
            body: RequestBody::Form(form),
            stage_proxy: "provider:NL".to_string(),
            proxy_url: provider_proxy.to_string(),
        })
        .await?;
    json_response(response, "stripe ideal inline confirm")
}

async fn stripe_confirm<T: Transport>(
    transport: &mut T,
    base: &EndpointBase,
    checkout: &Checkout,
    _init: &InitPayload,
    ctx: &StripeContext,
    stripe_pk: &str,
    payment_method_id: &str,
    stripe_hosted_url: &str,
    provider_proxy: &str,
) -> Result<Value, ExtractError> {
    // Detached-pm path (paid / non-zero). Free SI prefers stripe_confirm_ideal_inline.
    let mut form = BTreeMap::new();
    form.insert("eid".to_string(), "NA".to_string());
    form.insert("payment_method".to_string(), payment_method_id.to_string());
    form.insert("expected_amount".to_string(), ctx.checkout_amount.clone());
    form.insert(
        "expected_payment_method_type".to_string(),
        "ideal".to_string(),
    );
    form.insert(
        "return_url".to_string(),
        stripe_confirm_return_url(
            &checkout.cs_id,
            &checkout.processor_entity,
            stripe_hosted_url,
        ),
    );
    form.insert("_stripe_version".to_string(), ctx.stripe_version.clone());
    form.insert("guid".to_string(), ctx.guid.clone());
    form.insert("muid".to_string(), ctx.muid.clone());
    form.insert("sid".to_string(), ctx.sid.clone());
    form.insert("key".to_string(), stripe_pk.to_string());
    form.insert("version".to_string(), ctx.runtime_version.clone());
    form.insert("init_checksum".to_string(), ctx.init_checksum.clone());
    form.insert(
        "elements_session_client[session_id]".to_string(),
        ctx.elements_session_id.clone(),
    );
    form.insert(
        "elements_session_client[locale]".to_string(),
        ctx.locale.clone(),
    );
    form.insert(
        "elements_session_client[referrer_host]".to_string(),
        "chatgpt.com".to_string(),
    );
    form.insert(
        "elements_session_client[is_aggregation_expected]".to_string(),
        "false".to_string(),
    );
    form.insert(
        "elements_session_client[elements_init_source]".to_string(),
        "custom_checkout".to_string(),
    );
    form.insert(
        "elements_session_client[stripe_js_id]".to_string(),
        ctx.stripe_js_id.clone(),
    );
    form.insert(
        "elements_session_client[client_betas][0]".to_string(),
        "custom_checkout_server_updates_1".to_string(),
    );
    form.insert(
        "elements_session_client[client_betas][1]".to_string(),
        "custom_checkout_manual_approval_1".to_string(),
    );
    form.insert(
        "elements_options_client[saved_payment_method][enable_save]".to_string(),
        "never".to_string(),
    );
    form.insert(
        "elements_options_client[saved_payment_method][enable_redisplay]".to_string(),
        "never".to_string(),
    );
    form.insert(
        "client_attribution_metadata[client_session_id]".to_string(),
        ctx.stripe_js_id.clone(),
    );
    form.insert(
        "client_attribution_metadata[checkout_session_id]".to_string(),
        checkout.cs_id.clone(),
    );
    form.insert(
        "client_attribution_metadata[elements_session_id]".to_string(),
        ctx.elements_session_id.clone(),
    );
    form.insert(
        "client_attribution_metadata[elements_session_config_id]".to_string(),
        ctx.elements_session_config_id.clone(),
    );
    form.insert(
        "client_attribution_metadata[merchant_integration_source]".to_string(),
        "checkout".to_string(),
    );
    form.insert(
        "client_attribution_metadata[merchant_integration_subtype]".to_string(),
        "payment-element".to_string(),
    );
    form.insert(
        "client_attribution_metadata[merchant_integration_version]".to_string(),
        "custom".to_string(),
    );
    // Zero-total free trial: omit deferred (same as mode7 PIX when due=0).
    if ctx.checkout_amount.parse::<i64>().unwrap_or(0) > 0 {
        form.insert(
            "client_attribution_metadata[payment_intent_creation_flow]".to_string(),
            "deferred".to_string(),
        );
    }
    form.insert(
        "client_attribution_metadata[payment_method_selection_flow]".to_string(),
        "automatic".to_string(),
    );
    form.insert(
        "client_attribution_metadata[checkout_config_id]".to_string(),
        ctx.config_id.clone(),
    );
    form.insert(
        "client_attribution_metadata[merchant_integration_additional_elements][0]".to_string(),
        "payment".to_string(),
    );
    form.insert(
        "client_attribution_metadata[merchant_integration_additional_elements][1]".to_string(),
        "address".to_string(),
    );
    form.insert(
        "consent[terms_of_service]".to_string(),
        "accepted".to_string(),
    );
    form.insert("link_brand".to_string(), "link".to_string());
    // Optional fingerprint capture if data/ files exist (PayPal path); no-op ok.
    let _ = apply_stripe_fingerprint(&mut form, LinkType::Ideal);
    let response = transport
        .send(HttpRequest {
            method: "POST".to_string(),
            url: base.stripe(&format!("/v1/payment_pages/{}/confirm", checkout.cs_id)),
            headers: stripe_headers(),
            body: RequestBody::Form(form),
            stage_proxy: "provider:NL".to_string(),
            proxy_url: provider_proxy.to_string(),
        })
        .await?;
    json_response(response, "stripe confirm")
}

struct ApproveRedirectPoll<'a> {
    stripe_pk: &'a str,
    poll_proxy: &'a str,
    stage_region: &'a str,
    /// Sticky Elements session from confirm (UPI reuses init session).
    elements_session_id: Option<&'a str>,
    stripe_js_id: Option<&'a str>,
    /// When true: do not abort on early last_setup_error / requires_payment_method
    /// (Mode5 UPI post-approve materialize).
    soft_setup_errors: bool,
}

struct ApproveWithRetriesResult {
    stripe_redirect_url: Option<String>,
}

fn approve_result_is_approved(payload: &Value) -> bool {
    first_string(payload, &["result", "status", "state"]).as_deref() == Some("approved")
}

/// Concurrent Ideal approve wave: each shot uses a distinct sticky SID
/// (Mode5 UPI multi-gun pattern). Uses standalone reqwest so shots race.
async fn concurrent_ideal_approve_wave(
    approve_url: &str,
    approve_headers: &BTreeMap<String, String>,
    approve_body: &Value,
    base_proxy: &str,
    region: &str,
    shots: usize,
    steps: &mut Vec<Step>,
    progress: Option<&ProgressSink>,
) -> Option<(Value, String)> {
    let shots = shots.max(1).min(16);
    add_step_with_progress(
        steps,
        "approve concurrent wave",
        "info",
        &format!("firing {shots} independent approve shots (fresh sid each)"),
        progress,
    );
    let mut join_set = tokio::task::JoinSet::new();
    for i in 0..shots {
        let proxy = if i == 0 {
            base_proxy.to_string()
        } else {
            proxy_with_fresh_sid(base_proxy)
        };
        let url = approve_url.to_string();
        let headers = approve_headers.clone();
        let body = approve_body.clone();
        let region = region.to_string();
        let idx = i + 1;
        join_set.spawn(async move {
            if idx > 1 {
                tokio::time::sleep(Duration::from_millis(160 * (idx as u64 - 1))).await;
            }
            let response = http_send_reqwest(HttpRequest {
                method: "POST".to_string(),
                url,
                headers,
                body: RequestBody::Json(body),
                stage_proxy: format!("approve:{region}"),
                proxy_url: proxy.clone(),
            })
            .await;
            let parsed = response.and_then(|r| json_response(r, "chatgpt approve"));
            (idx, parsed, proxy)
        });
    }

    let mut first_approved: Option<(Value, String, usize)> = None;
    let mut last_non_approved: Option<String> = None;
    while let Some(joined) = join_set.join_next().await {
        let Ok((idx, parsed, proxy)) = joined else {
            continue;
        };
        match parsed {
            Ok(payload) if approve_result_is_approved(&payload) => {
                add_step_with_progress(
                    steps,
                    "approve",
                    "ok",
                    &format!("concurrent shot {idx}/{shots} approved"),
                    progress,
                );
                if first_approved.is_none() {
                    first_approved = Some((payload, proxy, idx));
                    // Keep draining briefly so we do not leave tasks dangling,
                    // but stop launching more wait once we have a winner.
                    join_set.abort_all();
                }
            }
            Ok(payload) => {
                let summary = first_string(&payload, &["result", "status", "state"])
                    .unwrap_or_else(|| "unknown".to_string());
                last_non_approved = Some(summary.clone());
                add_step_with_progress(
                    steps,
                    "approve concurrent",
                    "info",
                    &format!("shot {idx}/{shots} result={summary}"),
                    progress,
                );
            }
            Err(error) => {
                last_non_approved = Some(error.to_string());
                add_step_with_progress(
                    steps,
                    "approve concurrent",
                    "warn",
                    &format!("shot {idx}/{shots} error={error}"),
                    progress,
                );
            }
        }
        if first_approved.is_some() {
            break;
        }
    }
    // Drain remaining aborted/completed tasks.
    while join_set.join_next().await.is_some() {}

    if let Some((payload, proxy, _)) = first_approved {
        return Some((payload, proxy));
    }
    if let Some(detail) = last_non_approved {
        add_step_with_progress(
            steps,
            "approve concurrent wave",
            "warn",
            &format!("no approved in concurrent wave; last={detail}"),
            progress,
        );
    }
    None
}

async fn post_approve_poll_redirect<T: Transport>(
    transport: &mut T,
    base: &EndpointBase,
    checkout: &Checkout,
    poll: &ApproveRedirectPoll<'_>,
    link_type: LinkType,
    steps: &mut Vec<Step>,
    progress: Option<&ProgressSink>,
) -> Result<String, ExtractError> {
    let poll_attempts = redirect_poll_attempts_for_link_type(link_type);
    if POST_APPROVE_SETTLE_SECS > 0 {
        add_step_with_progress(
            steps,
            "approve settle",
            "info",
            &format!("waiting {POST_APPROVE_SETTLE_SECS}s for stripe intent materialize"),
            progress,
        );
        tokio::time::sleep(Duration::from_secs(POST_APPROVE_SETTLE_SECS)).await;
    }
    poll_stripe_redirect(
        transport,
        base,
        &checkout.cs_id,
        poll.stripe_pk,
        poll.poll_proxy,
        link_type,
        poll.stage_region,
        poll_attempts,
        steps,
        progress,
        poll.elements_session_id,
        poll.stripe_js_id,
        poll.soft_setup_errors,
    )
    .await
}

async fn approve_with_retries<T: Transport>(
    transport: &mut T,
    base: &EndpointBase,
    headers: &BTreeMap<String, String>,
    checkout: &Checkout,
    approve_proxy: &str,
    link_type: LinkType,
    redirect_poll: Option<ApproveRedirectPoll<'_>>,
    steps: &mut Vec<Step>,
    progress: Option<&ProgressSink>,
) -> Result<ApproveWithRetriesResult, ExtractError> {
    let config = config_for_link_type(link_type);
    let approve_concurrency = config.approve_concurrency.max(1);
    let approve_max_attempts = config.approve_max_attempts.max(1);
    let redirect_poll_attempts = redirect_poll_attempts_for_link_type(link_type);
    add_step_with_progress(
        steps,
        "approve retry policy",
        "ok",
        &format!(
            "total_attempts={approve_max_attempts}; concurrency={approve_concurrency}; post_approve_polls={redirect_poll_attempts}; soft_setup_errors={}",
            redirect_poll
                .as_ref()
                .map(|p| p.soft_setup_errors)
                .unwrap_or(false)
        ),
        progress,
    );
    let header_token = access_token_from_headers(headers);
    let base_approve_proxy = approve_proxy.to_string();
    let ping_headers = target_headers(
        headers,
        "/backend-api/sentinel/ping",
        "https://chatgpt.com/",
    );
    let _ = transport
        .send(HttpRequest {
            method: "POST".to_string(),
            url: base.chatgpt("/backend-api/sentinel/ping"),
            headers: ping_headers,
            body: RequestBody::Json(json!({})),
            stage_proxy: format!("approve:{}", config.approve_proxy_region),
            proxy_url: base_approve_proxy.clone(),
        })
        .await;

    let approve_body = json!({ "checkout_session_id": checkout.cs_id, "processor_entity": checkout.processor_entity });
    let referer = format!(
        "https://chatgpt.com/checkout/{}/{}",
        checkout.processor_entity, checkout.cs_id
    );
    let approve_headers =
        target_headers(headers, "/backend-api/payments/checkout/approve", &referer);
    let approve_url = base.chatgpt("/backend-api/payments/checkout/approve");

    // Ideal: UPI-style concurrent multi-sid approve first, then sequential fallback.
    if link_type == LinkType::Ideal && approve_concurrency > 1 {
        if let Some((_payload, winner_proxy)) = concurrent_ideal_approve_wave(
            &approve_url,
            &approve_headers,
            &approve_body,
            &base_approve_proxy,
            config.approve_proxy_region,
            approve_concurrency,
            steps,
            progress,
        )
        .await
        {
            if let Some(poll) = redirect_poll.as_ref() {
                // Prefer poll on provider proxy (NL Stripe path); fall back already set.
                let _ = winner_proxy;
                match post_approve_poll_redirect(
                    transport, base, checkout, poll, link_type, steps, progress,
                )
                .await
                {
                    Ok(stripe_redirect_url) => {
                        return Ok(ApproveWithRetriesResult {
                            stripe_redirect_url: Some(stripe_redirect_url),
                        });
                    }
                    Err(error) => {
                        let detail = error.to_string();
                        add_step_with_progress(
                            steps,
                            "approve redirect",
                            "warn",
                            &format!(
                                "approved (concurrent) but redirect missing after {redirect_poll_attempts} polls: {detail}"
                            ),
                            progress,
                        );
                        // Do not burn more approve attempts on a declined SI —
                        // soft recovery / rebuild owns the next PM.
                        return Err(error);
                    }
                }
            }
            return Ok(ApproveWithRetriesResult {
                stripe_redirect_url: None,
            });
        }
    }

    let mut last_error = None;
    for attempt in 1..=approve_max_attempts {
        // Always diversify SID (UPI never reuses the same sticky for multi-gun).
        let current_approve_proxy = proxy_with_fresh_sid(&base_approve_proxy);
        if attempt > 1 {
            add_step_with_progress(
                steps,
                "approve retry",
                "info",
                &format!(
                    "attempt {attempt}/{approve_max_attempts}; approve={}; retry proxy",
                    config.approve_proxy_region
                ),
                progress,
            );
        }
        let response = transport
            .send(HttpRequest {
                method: "POST".to_string(),
                url: approve_url.clone(),
                headers: approve_headers.clone(),
                body: RequestBody::Json(approve_body.clone()),
                stage_proxy: format!("approve:{}", config.approve_proxy_region),
                proxy_url: current_approve_proxy.clone(),
            })
            .await;
        match response.and_then(|response| json_response(response, "chatgpt approve")) {
            Ok(payload) if approve_result_is_approved(&payload) => {
                add_step_with_progress(
                    steps,
                    "approve",
                    "ok",
                    &format!("attempt {attempt}/{approve_max_attempts} approved"),
                    progress,
                );
                if link_type == LinkType::Paypal {
                    if let Some(token) = header_token.as_deref() {
                        remember_approved_proxy(
                            token,
                            link_type,
                            config.approve_proxy_region,
                            &current_approve_proxy,
                        );
                        add_step_with_progress(
                            steps,
                            "approved proxy cache",
                            "ok",
                            &format!(
                                "saved approved proxy: {}",
                                proxy_summary(&current_approve_proxy)
                            ),
                            progress,
                        );
                    }
                }
                if let Some(poll) = redirect_poll.as_ref() {
                    match post_approve_poll_redirect(
                        transport, base, checkout, poll, link_type, steps, progress,
                    )
                    .await
                    {
                        Ok(stripe_redirect_url) => {
                            return Ok(ApproveWithRetriesResult {
                                stripe_redirect_url: Some(stripe_redirect_url),
                            });
                        }
                        Err(error) => {
                            let detail = error.to_string();
                            add_step_with_progress(
                                steps,
                                "approve redirect",
                                "warn",
                                &format!(
                                    "approved but redirect missing after {redirect_poll_attempts} polls: {detail}"
                                ),
                                progress,
                            );
                            return Err(error);
                        }
                    }
                }
                return Ok(ApproveWithRetriesResult {
                    stripe_redirect_url: None,
                });
            }
            Ok(payload) => {
                let error = ExtractError::BadResponse(format!(
                    "chatgpt approve unexpected result: {payload}"
                ));
                if attempt >= approve_max_attempts || !retryable_chatgpt_approve_error(&error) {
                    return Err(error);
                }
                let retry_reason = if is_chatgpt_approve_blocked_error(&error) {
                    "blocked response"
                } else {
                    "transient response"
                };
                add_step_with_progress(
                    steps,
                    "approve retry",
                    "warn",
                    &format!("attempt {attempt}/{approve_max_attempts} {retry_reason}; retrying same checkout"),
                    progress,
                );
                last_error = Some(error);
            }
            Err(error) => {
                if attempt >= approve_max_attempts || !retryable_chatgpt_approve_error(&error) {
                    return Err(error);
                }
                let retry_reason = if is_chatgpt_approve_blocked_error(&error) {
                    "blocked/network response"
                } else {
                    "network/transient error"
                };
                add_step_with_progress(
                    steps,
                    "approve retry",
                    "warn",
                    &format!("attempt {attempt}/{approve_max_attempts} {retry_reason}; retrying same checkout: {error}"),
                    progress,
                );
                last_error = Some(error);
            }
        }
    }
    Err(last_error
        .unwrap_or_else(|| ExtractError::BadResponse("approve failed after retries".to_string())))
}

async fn poll_stripe_redirect<T: Transport>(
    transport: &mut T,
    base: &EndpointBase,
    cs_id: &str,
    stripe_pk: &str,
    poll_proxy: &str,
    link_type: LinkType,
    stage_region: &str,
    attempts: usize,
    steps: &mut Vec<Step>,
    progress: Option<&ProgressSink>,
    sticky_elements_session_id: Option<&str>,
    sticky_stripe_js_id: Option<&str>,
    soft_setup_errors: bool,
) -> Result<String, ExtractError> {
    let mut form = BTreeMap::new();
    form.insert(
        "elements_session_client[client_betas][0]".to_string(),
        "custom_checkout_server_updates_1".to_string(),
    );
    form.insert(
        "elements_session_client[client_betas][1]".to_string(),
        "custom_checkout_manual_approval_1".to_string(),
    );
    form.insert(
        "elements_session_client[elements_init_source]".to_string(),
        "custom_checkout".to_string(),
    );
    form.insert(
        "elements_session_client[referrer_host]".to_string(),
        "chatgpt.com".to_string(),
    );
    // Prefer sticky session from confirm (UPI); fall back to one sticky random for this wave.
    let session_id = sticky_elements_session_id
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(|s| s.to_string())
        .unwrap_or_else(|| {
            format!(
                "elements_session_{}",
                &Uuid::new_v4().simple().to_string()[..11]
            )
        });
    let stripe_js_id = sticky_stripe_js_id
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(|s| s.to_string())
        .unwrap_or_else(|| Uuid::new_v4().to_string());
    form.insert(
        "elements_session_client[session_id]".to_string(),
        session_id,
    );
    form.insert(
        "elements_session_client[stripe_js_id]".to_string(),
        stripe_js_id,
    );
    let elements_locale = match link_type {
        LinkType::Ideal => ELEMENTS_LOCALE,
        LinkType::Paypal => PAYPAL_ELEMENTS_LOCALE,
    };
    form.insert(
        "elements_session_client[locale]".to_string(),
        elements_locale.to_string(),
    );
    form.insert(
        "elements_session_client[is_aggregation_expected]".to_string(),
        "false".to_string(),
    );
    form.insert(
        "elements_options_client[saved_payment_method][enable_save]".to_string(),
        "never".to_string(),
    );
    form.insert(
        "elements_options_client[saved_payment_method][enable_redisplay]".to_string(),
        "never".to_string(),
    );
    form.insert("key".to_string(), stripe_pk.to_string());
    form.insert(
        "_stripe_version".to_string(),
        STRIPE_VERSION_FULL.to_string(),
    );
    // Sticky Elements session for the whole poll wave.
    let attempts = attempts.max(1);
    let mut last_summary = String::new();
    let mut known_intent: Option<(&'static str, String, String)> = None;
    let mut saw_si = false;
    let mut setup_error_hits = 0usize;
    let setup_error_grace_polls = if soft_setup_errors {
        ideal_setup_error_grace_polls(attempts)
    } else {
        1
    };
    for attempt in 1..=attempts {
        let response = transport
            .send(HttpRequest {
                method: "GET".to_string(),
                url: base.stripe(&format!("/v1/payment_pages/{cs_id}")),
                headers: stripe_headers_for(link_type),
                body: RequestBody::Form(form.clone()),
                stage_proxy: format!("provider:{stage_region}"),
                proxy_url: poll_proxy.to_string(),
            })
            .await?;
        let payload = json_response(response, "stripe payment_pages poll")?;
        if let Some(summary) = setup_intent_last_error_summary(&payload) {
            setup_error_hits += 1;
            // PayPal: hard fail-fast. Ideal: 1–2 poll grace for race, then treat
            // sticky setup_attempt_failed/generic_decline as terminal so soft
            // recovery can rebind a fresh ideal pm_ (PIX pattern).
            let hard_fail = if soft_setup_errors {
                setup_error_hits >= setup_error_grace_polls
            } else {
                true
            };
            if hard_fail {
                add_step_with_progress(
                    steps,
                    "stripe redirect",
                    "warn",
                    &format!("terminal setup_error after {setup_error_hits} hit(s): {summary}"),
                    progress,
                );
                return Err(ExtractError::BadResponse(format!(
                    "stripe payment_pages poll: setup_intent.last_setup_error: {summary}"
                )));
            }
            last_summary = format!("soft-ignore setup_error poll={attempt}/{attempts}: {summary}");
            add_step_with_progress(
                steps,
                "stripe redirect retry",
                "info",
                &last_summary,
                progress,
            );
            if attempt < attempts {
                tokio::time::sleep(Duration::from_millis(REDIRECT_POLL_INTERVAL_MS)).await;
            }
            continue;
        }
        if let Some(url) = extract_redirect_to_url(&payload) {
            if attempt > 1 {
                add_step_with_progress(
                    steps,
                    "stripe redirect",
                    "ok",
                    &format!("ready on payment_pages poll {attempt}/{attempts}"),
                    progress,
                );
            }
            return Ok(url);
        }

        // Custom Checkout often exposes setup_intent/payment_intent before
        // next_action. GET the intent with client_secret — this is how PIX and
        // the multi-mode iDEAL extractor resolve the bank redirect.
        if let Some(identity) = extract_intent_identity(&payload) {
            known_intent = Some(identity);
            saw_si = true;
        } else if payload
            .get("setup_intent")
            .map(|value| !value.is_null())
            .unwrap_or(false)
        {
            saw_si = true;
        }

        let mut intent_summary = None;
        if let Some((kind, intent_id, client_secret)) = known_intent.as_ref() {
            let mut intent_query = BTreeMap::new();
            intent_query.insert("key".to_string(), stripe_pk.to_string());
            intent_query.insert("client_secret".to_string(), client_secret.clone());
            match transport
                .send(HttpRequest {
                    method: "GET".to_string(),
                    url: base.stripe(&format!("/v1/{kind}/{intent_id}")),
                    headers: stripe_headers_for(link_type),
                    body: RequestBody::Form(intent_query),
                    stage_proxy: format!("provider:{stage_region}"),
                    proxy_url: poll_proxy.to_string(),
                })
                .await
            {
                Ok(intent_response) => {
                    if let Ok(intent_payload) = json_response(intent_response, "stripe intent get")
                    {
                        if let Some(url) = extract_redirect_to_url(&intent_payload) {
                            add_step_with_progress(
                                steps,
                                "stripe redirect",
                                "ok",
                                &format!("ready via {kind}/{intent_id} on poll {attempt}"),
                                progress,
                            );
                            return Ok(url);
                        }
                        let si_status = first_string(&intent_payload, &["status"])
                            .unwrap_or_else(|| "-".to_string());
                        let na = intent_payload
                            .pointer("/next_action/type")
                            .and_then(Value::as_str)
                            .unwrap_or("-");
                        intent_summary = Some(format!(
                            "intent={intent_id}; status={si_status}; next_action={na}; si=true"
                        ));
                        // Terminal only after grace when soft mode (UPI keeps polling).
                        let terminal_status = matches!(
                            si_status.as_str(),
                            "succeeded" | "canceled" | "requires_payment_method"
                        );
                        if terminal_status && attempt >= 2 {
                            if soft_setup_errors && attempt < setup_error_grace_polls {
                                // keep polling — SI may flip after approve materialize
                            } else if !soft_setup_errors || attempt >= setup_error_grace_polls {
                                return Err(ExtractError::BadResponse(format!(
                                    "setup_intent stuck status={si_status} next_action={na} after approve; si=true; no iDEAL redirect"
                                )));
                            }
                        }
                    }
                }
                Err(error) => {
                    intent_summary = Some(format!("intent_get_error={error}"));
                }
            }
        }

        last_summary = intent_summary.unwrap_or_else(|| payment_page_poll_summary(&payload));
        if attempt < attempts {
            if attempt == 1 || attempt % 2 == 0 {
                add_step_with_progress(
                    steps,
                    "stripe redirect retry",
                    "info",
                    &format!("attempt {attempt}/{attempts}; redirect not ready ({last_summary})"),
                    progress,
                );
            }
            tokio::time::sleep(Duration::from_millis(REDIRECT_POLL_INTERVAL_MS)).await;
        }
    }
    let si_tag = if saw_si { "si=true" } else { "si=false" };
    Err(ExtractError::BadResponse(format!(
        "redirect url resolution timeout after {attempts} poll(s): {last_summary}; {si_tag}"
    )))
}

async fn resolve_external_redirect<T: Transport>(
    transport: &mut T,
    base: &EndpointBase,
    redirect_url: &str,
    provider_proxy: &str,
    link_type: LinkType,
) -> Result<String, ExtractError> {
    let config = config_for_link_type(link_type);
    let mut current = redirect_url.trim().to_string();
    for _ in 0..5 {
        if current.is_empty() {
            break;
        }
        if is_final_provider_url(&current, link_type) {
            return Ok(current);
        }
        let request_url = base.redirect(&current);
        let response = transport
            .send(HttpRequest {
                method: "GET".to_string(),
                url: request_url,
                headers: stripe_headers_for(link_type),
                body: RequestBody::Empty,
                stage_proxy: format!("provider:{}", config.provider_proxy_region),
                proxy_url: provider_proxy.to_string(),
            })
            .await?;
        if let Some(url) = extract_provider_url_from_text(&response.body, link_type) {
            return Ok(url);
        }
        if matches!(response.status, 301 | 302 | 303 | 307 | 308) {
            if let Some(location) = response.headers.get("location").cloned() {
                current = Url::parse(&current)
                    .ok()
                    .and_then(|base| base.join(&location).ok())
                    .map(|url| url.to_string())
                    .unwrap_or(location);
                if is_final_provider_url(&current, link_type) {
                    return Ok(current);
                }
                continue;
            }
        }
        break;
    }
    Err(ExtractError::BadResponse(format!(
        "{} redirect not found; last_url={current}",
        link_type.as_str()
    )))
}

fn target_headers(
    base: &BTreeMap<String, String>,
    path: &str,
    referer: &str,
) -> BTreeMap<String, String> {
    let mut headers = base.clone();
    headers.insert("referer".to_string(), referer.to_string());
    headers.insert("x-openai-target-path".to_string(), path.to_string());
    headers.insert("x-openai-target-route".to_string(), path.to_string());
    headers
}

fn access_token_from_headers(headers: &BTreeMap<String, String>) -> Option<String> {
    headers
        .get("authorization")
        .or_else(|| headers.get("Authorization"))
        .and_then(|value| normalize_access_token(value))
}

fn json_response(response: HttpResponse, label: &str) -> Result<Value, ExtractError> {
    if response.status >= 400 {
        let mut parts = Vec::new();
        if let Some(detail) = upstream_error_summary(&response.body) {
            parts.push(detail);
        }
        for (label, name) in [
            ("content_type", "content-type"),
            ("server", "server"),
            ("cf_ray", "cf-ray"),
        ] {
            if let Some(value) = response
                .headers
                .get(name)
                .filter(|value| !value.trim().is_empty())
            {
                parts.push(format!("{label}={}", short_error_text(value, 120)));
            }
        }
        let detail = if parts.is_empty() {
            String::new()
        } else {
            format!(": {}", parts.join("; "))
        };
        return Err(ExtractError::Http(
            format!("{label} failed: HTTP {} from upstream", response.status) + &detail,
        ));
    }
    serde_json::from_str(&response.body).map_err(|error| {
        ExtractError::BadResponse(format!("{label} returned invalid JSON: {error}"))
    })
}

fn upstream_error_summary(body: &str) -> Option<String> {
    let trimmed = body.trim();
    if trimmed.is_empty() {
        return None;
    }
    if trimmed.starts_with('<') || trimmed.to_ascii_lowercase().contains("<html") {
        return Some("HTML error response".to_string());
    }
    if let Ok(payload) = serde_json::from_str::<Value>(trimmed) {
        if let Some(summary) = json_error_summary(&payload) {
            return Some(summary);
        }
    }
    Some(short_error_text(trimmed, 240))
}

fn json_error_summary(payload: &Value) -> Option<String> {
    let error = payload.get("error").unwrap_or(payload);
    let mut parts = Vec::new();
    for key in ["message", "code", "param", "type", "decline_code"] {
        if let Some(value) = error.get(key).and_then(Value::as_str) {
            let value = short_error_text(value, 180);
            if !value.is_empty() {
                parts.push(format!("{key}={value}"));
            }
        }
    }
    if parts.is_empty() {
        for key in ["detail", "message", "error"] {
            if let Some(value) = payload.get(key).and_then(Value::as_str) {
                let value = short_error_text(value, 240);
                if !value.is_empty() {
                    parts.push(format!("{key}={value}"));
                    break;
                }
            }
        }
    }
    if parts.is_empty() {
        None
    } else {
        Some(parts.join("; "))
    }
}

fn short_error_text(text: &str, max_chars: usize) -> String {
    let mut compact = text.split_whitespace().collect::<Vec<_>>().join(" ");
    if compact.chars().count() > max_chars {
        compact = compact.chars().take(max_chars).collect::<String>();
        compact.push_str("...");
    }
    compact
}

fn retryable_stripe_provider_error(error: &ExtractError) -> bool {
    let text = error.to_string().to_ascii_lowercase();
    if !(text.contains("stripe confirm")
        || text.contains("stripe payment_pages poll")
        || text.contains("redirect url resolution timeout"))
    {
        return false;
    }
    [
        "http 400",
        "invalid_request_error",
        "checkout_upcoming_invoice_mismatch",
        "setup_attempt_failed",
        "requires_payment_method",
        "payment_intent_unexpected_state",
        "missing_redirect",
        "redirect url resolution timeout",
        "resource_missing",
        "try again",
        "temporarily",
        "timeout",
    ]
    .iter()
    .any(|needle| text.contains(needle))
}

fn redirect_poll_attempts_for_link_type(link_type: LinkType) -> usize {
    match link_type {
        LinkType::Ideal => ideal_redirect_poll_attempts(),
        LinkType::Paypal => PAYPAL_REDIRECT_POLL_ATTEMPTS,
    }
}

fn retryable_paypal_provider_error(error: &ExtractError) -> bool {
    let text = error.to_string().to_ascii_lowercase();
    [
        "stripe confirm failed",
        "stripe payment_methods failed",
        "stripe paypal tax region failed",
        "stripe payment_pages poll",
        "invalid_request_error",
        "setup_attempt_failed",
        "requires_payment_method",
        "payment_intent_unexpected_state",
        "checkout_upcoming_invoice_mismatch",
        "missing_redirect",
        "redirect url resolution failed",
        "redirect url resolution timeout",
        "paypal redirect not found",
        "resource_missing",
        "not_active",
        "blocked",
        "generic_decline",
    ]
    .iter()
    .any(|needle| text.contains(needle))
}

fn setup_intent_last_error_summary(payload: &Value) -> Option<String> {
    let error = payload.pointer("/setup_intent/last_setup_error")?;
    if error.is_null() {
        return None;
    }
    let mut parts = Vec::new();
    for key in ["code", "decline_code", "type", "message"] {
        if let Some(value) = error.get(key).and_then(Value::as_str) {
            let value = short_error_text(value, 180);
            if !value.is_empty() {
                parts.push(format!("{key}={value}"));
            }
        }
    }
    if let Some(pm_id) = error
        .pointer("/payment_method/id")
        .and_then(Value::as_str)
        .filter(|value| value.starts_with("pm_"))
    {
        parts.push(format!("payment_method={pm_id}"));
    }
    if let Some(country) = error
        .pointer("/payment_method/billing_details/address/country")
        .and_then(Value::as_str)
    {
        parts.push(format!("billing_country={country}"));
    }
    if let Some(country) = error
        .pointer("/payment_method/paypal/country")
        .and_then(Value::as_str)
        .filter(|value| !value.trim().is_empty())
    {
        parts.push(format!("paypal_country={country}"));
    }
    if parts.is_empty() {
        Some(short_error_text(&error.to_string(), 240))
    } else {
        Some(parts.join("; "))
    }
}

fn payment_page_poll_summary(payload: &Value) -> String {
    let object = match payload.as_object() {
        Some(object) => object,
        None => return short_error_text(&payload.to_string(), 180),
    };
    let keys = object
        .keys()
        .take(8)
        .map(String::as_str)
        .collect::<Vec<_>>()
        .join(",");
    let state = payload
        .get("state")
        .and_then(Value::as_str)
        .or_else(|| {
            payload
                .get("submission_attempt")
                .and_then(|value| value.get("state"))
                .and_then(Value::as_str)
        })
        .unwrap_or("-");
    let status = payload
        .get("status")
        .and_then(Value::as_str)
        .or_else(|| {
            payload
                .get("setup_intent")
                .and_then(|value| value.get("status"))
                .and_then(Value::as_str)
        })
        .unwrap_or("-");
    let has_si = payload
        .get("setup_intent")
        .map(|value| !value.is_null())
        .unwrap_or(false);
    let has_pi = payload
        .get("payment_intent")
        .map(|value| !value.is_null())
        .unwrap_or(false);
    let has_redirect = extract_redirect_to_url(payload).is_some();
    format!(
        "keys=[{keys}]; state={state}; status={status}; si={has_si}; pi={has_pi}; redirect={has_redirect}"
    )
}

fn is_chatgpt_approve_blocked_error(error: &ExtractError) -> bool {
    let text = error.to_string().to_ascii_lowercase();
    text.contains("chatgpt approve")
        && [
            "blocked",
            "country",
            "region",
            "unsupported",
            "unavailable",
            "forbidden",
            "403",
        ]
        .iter()
        .any(|needle| text.contains(needle))
}

fn retryable_chatgpt_approve_error(error: &ExtractError) -> bool {
    let text = error.to_string().to_ascii_lowercase();
    is_chatgpt_approve_blocked_error(error)
        || retryable_transient_error(error)
        || (text.contains("chatgpt approve") && text.contains("exception"))
}

fn is_amount_policy_error(error: &ExtractError) -> bool {
    error
        .to_string()
        .to_ascii_lowercase()
        .contains("amount policy failed")
}

fn retryable_transient_error(error: &ExtractError) -> bool {
    let text = error.to_string().to_ascii_lowercase();
    if text.contains("amount policy failed") || text.contains("access token") {
        return false;
    }
    [
        "429",
        "500",
        "502",
        "503",
        "504",
        "bad gateway",
        "gateway timeout",
        "request failed",
        "error sending request",
        "tls",
        "ssl",
        "timeout",
        "timed out",
        "connection",
        "connect",
        "dns",
        "getaddrinfo",
        "eof",
        "proxy error",
        "remote disconnected",
        "reset",
        "temporarily",
        "try again",
        "redirect url resolution failed",
        "redirect url resolution timeout",
        "ideal redirect not found",
        "checkout response missing cs_id",
        "stripe init response missing",
        "invalid json",
        "checkout_not_active",
        "no longer active",
        "setup_intent stuck",
        "si=true",
    ]
    .iter()
    .any(|needle| text.contains(needle))
}

fn first_string(value: &Value, keys: &[&str]) -> Option<String> {
    let object = value.as_object()?;
    keys.iter().find_map(|key| {
        object
            .get(*key)
            .and_then(Value::as_str)
            .map(ToOwned::to_owned)
    })
}

fn expected_amount(payload: &Value) -> String {
    if let Some(due) = payload
        .pointer("/total_summary/due")
        .and_then(number_or_string)
    {
        return due;
    }
    if let Some(due) = payload
        .pointer("/invoice/amount_due")
        .and_then(number_or_string)
    {
        return due;
    }
    if let Some(items) = payload.get("line_items").and_then(Value::as_array) {
        let mut total = 0_i64;
        let mut found = false;
        for item in items {
            if let Some(amount) = item.get("amount").and_then(Value::as_i64) {
                total += amount;
                found = true;
            }
        }
        if found {
            return total.to_string();
        }
    }
    "0".to_string()
}

fn number_or_string(value: &Value) -> Option<String> {
    value
        .as_i64()
        .map(|value| value.to_string())
        .or_else(|| value.as_str().map(ToOwned::to_owned))
}

fn display_amount(amount: &str) -> String {
    display_amount_for(amount, "EUR")
}

fn display_amount_for(amount: &str, currency: &str) -> String {
    match amount.parse::<i64>() {
        Ok(value) => {
            let symbol = match currency {
                "EUR" => "€",
                "USD" => "$",
                _ => "",
            };
            if symbol.is_empty() {
                format!("{:.2} {currency}", value as f64 / 100.0)
            } else {
                format!("{symbol}{:.2}", value as f64 / 100.0)
            }
        }
        Err(_) => format!("{amount} {currency}"),
    }
}

fn paypal_provider_failed(
    error: ExtractError,
    checkout: &Checkout,
    init: &InitPayload,
    amount: &str,
    payment_method_id: &str,
) -> ExtractError {
    ExtractError::PaypalProviderFailed {
        detail: error.to_string(),
        cs_id: checkout.cs_id.clone(),
        processor_entity: checkout.processor_entity.clone(),
        stripe_hosted_url: init.stripe_hosted_url.clone(),
        amount: amount.to_string(),
        payment_method_id: payment_method_id.to_string(),
    }
}

fn paypal_fallback_from_error(error: &ExtractError) -> Option<PaypalFallback> {
    match error {
        ExtractError::PaypalProviderFailed {
            cs_id,
            processor_entity,
            stripe_hosted_url,
            amount,
            payment_method_id,
            ..
        } => Some(PaypalFallback {
            cs_id: cs_id.clone(),
            processor_entity: processor_entity.clone(),
            stripe_hosted_url: stripe_hosted_url.clone(),
            amount: amount.clone(),
            payment_method_id: payment_method_id.clone(),
        }),
        _ => None,
    }
}

fn paypal_fallback_output(
    fallback: PaypalFallback,
    steps: &[Step],
    provider_error: String,
) -> ExtractOutput {
    let hosted_long_url = to_openai_pay_url(&fallback.stripe_hosted_url)
        .unwrap_or_else(|| stripe_checkout_long_url(&fallback.cs_id, &fallback.processor_entity));
    ExtractOutput {
        ok: true,
        cs_id: fallback.cs_id,
        billing_country: "US".to_string(),
        currency: "USD".to_string(),
        payment_method_id: fallback.payment_method_id,
        stripe_redirect_url: hosted_long_url.clone(),
        provider_redirect_url: String::new(),
        long_url: hosted_long_url,
        amount: fallback.amount.clone(),
        amount_display: display_amount_for(&fallback.amount, "USD"),
        fallback: true,
        provider_error,
        config: config_for_link_type(LinkType::Paypal),
        steps: steps.to_vec(),
    }
}

fn paypal_billing_country_for_provider_region(region: &str) -> &'static str {
    if region.trim().eq_ignore_ascii_case("US") {
        "US"
    } else {
        "BR"
    }
}

fn paypal_billing_state(country: &str) -> Option<&'static str> {
    match country.trim().to_ascii_uppercase().as_str() {
        "US" => Some("CA"),
        "BR" => Some("SP"),
        _ => None,
    }
}

fn paypal_billing_form(
    prefix: &str,
    email: &str,
    billing_country: &str,
) -> BTreeMap<String, String> {
    let mut form = BTreeMap::new();
    let (name, country, line1, city, state, postal_code) =
        if paypal_billing_country_for_provider_region(billing_country) == "US" {
            (
                "John Doe",
                "US",
                "3110 Sunset Boulevard",
                "Los Angeles",
                "CA",
                "90026",
            )
        } else {
            (
                "Joao Silva",
                "BR",
                "Avenida Paulista 1000",
                "Sao Paulo",
                "SP",
                "01310-100",
            )
        };
    form.insert(format!("{prefix}[name]"), name.to_string());
    form.insert(format!("{prefix}[email]"), email.to_string());
    form.insert(format!("{prefix}[address][country]"), country.to_string());
    form.insert(format!("{prefix}[address][line1]"), line1.to_string());
    form.insert(format!("{prefix}[address][city]"), city.to_string());
    form.insert(
        format!("{prefix}[address][postal_code]"),
        postal_code.to_string(),
    );
    form.insert(format!("{prefix}[address][state]"), state.to_string());
    form
}

fn stripe_browser_id() -> String {
    format!(
        "{}{}",
        Uuid::new_v4(),
        &Uuid::new_v4().simple().to_string()[..8]
    )
}

fn stripe_context(init_payload: &Value, link_type: LinkType) -> StripeContext {
    let paypal_mode = link_type == LinkType::Paypal;
    let config_id = first_string(init_payload, &["config_id"]).unwrap_or_default();
    let init_checksum = first_string(init_payload, &["init_checksum"]).unwrap_or_default();
    StripeContext {
        stripe_js_id: Uuid::new_v4().to_string(),
        client_session_id: Uuid::new_v4().to_string(),
        guid: stripe_browser_id(),
        muid: stripe_browser_id(),
        sid: stripe_browser_id(),
        elements_session_id: format!(
            "elements_session_{}",
            &Uuid::new_v4().simple().to_string()[..11]
        ),
        elements_session_config_id: if config_id.is_empty() {
            Uuid::new_v4().to_string()
        } else {
            config_id.clone()
        },
        config_id,
        init_checksum,
        checkout_amount: expected_amount(init_payload),
        locale: if paypal_mode {
            PAYPAL_ELEMENTS_LOCALE.to_string()
        } else {
            ELEMENTS_LOCALE.to_string()
        },
        runtime_version: if paypal_mode {
            PAYPAL_STRIPE_RUNTIME_VERSION.to_string()
        } else {
            DEFAULT_STRIPE_RUNTIME_VERSION.to_string()
        },
        stripe_version: if paypal_mode {
            PAYPAL_STRIPE_VERSION.to_string()
        } else {
            STRIPE_VERSION_FULL.to_string()
        },
    }
}

fn apply_stripe_fingerprint(form: &mut BTreeMap<String, String>, link_type: LinkType) -> bool {
    let Some(fingerprint) = stripe_fingerprint_for_link_type(link_type) else {
        return false;
    };
    for (key, value) in fingerprint {
        form.insert(key, value);
    }
    true
}

fn stripe_fingerprint_for_link_type(link_type: LinkType) -> Option<BTreeMap<String, String>> {
    let capture = stripe_fingerprint_capture(link_type)?;
    let mut parsed = BTreeMap::new();
    for (key, value) in url::form_urlencoded::parse(capture.as_bytes()) {
        parsed.insert(key.into_owned(), value.into_owned());
    }
    let keys = ["js_checksum", "rv_timestamp", "version", "_stripe_version"];
    let mut fingerprint = BTreeMap::new();
    for key in keys {
        let value = parsed.get(key)?.trim();
        if value.is_empty() {
            return None;
        }
        fingerprint.insert(key.to_string(), value.to_string());
    }
    Some(fingerprint)
}

fn stripe_fingerprint_capture(link_type: LinkType) -> Option<String> {
    for path in stripe_fingerprint_capture_paths(link_type) {
        if let Ok(text) = fs::read_to_string(&path) {
            if !text.trim().is_empty() {
                return Some(text);
            }
        }
    }
    None
}

fn stripe_fingerprint_capture_paths(link_type: LinkType) -> Vec<PathBuf> {
    let names: &[&str] = match link_type {
        LinkType::Paypal => &[
            "paypal_confirm_post.txt",
            "paypal_fresh_confirm_post_2.txt",
            "paypal_sweep_confirm_post.txt",
        ],
        LinkType::Ideal => &[],
    };
    let mut paths = Vec::new();
    for name in names {
        paths.push(FsPath::new(FINGERPRINT_DATA_DIR).join(name));
        paths.push(FsPath::new(FINGERPRINT_LEGACY_DIR).join(name));
    }
    paths
}

fn to_openai_pay_url(stripe_hosted_url: &str) -> Option<String> {
    let raw = stripe_hosted_url.trim();
    if raw.is_empty() {
        return None;
    }
    if let Some(rest) = raw.strip_prefix("https://checkout.stripe.com") {
        return Some(format!("https://pay.openai.com{rest}"));
    }
    match Url::parse(raw) {
        Ok(mut parsed) if parsed.host_str() == Some("checkout.stripe.com") => {
            parsed.set_host(Some("pay.openai.com")).ok()?;
            Some(parsed.to_string())
        }
        Ok(_) => Some(raw.to_string()),
        Err(_) => None,
    }
}

fn chatgpt_success_return_url(cs_id: &str, processor_entity: &str) -> String {
    format!(
        "https://chatgpt.com/checkout/verify?stripe_session_id={cs_id}&processor_entity={processor_entity}&plan_type=plus"
    )
}

fn stripe_checkout_long_url(cs_id: &str, processor_entity: &str) -> String {
    let success = chatgpt_success_return_url(cs_id, processor_entity);
    format!(
        "https://checkout.stripe.com/c/pay/{cs_id}?returned_from_redirect=true&ui_mode=custom&return_url={}",
        url::form_urlencoded::byte_serialize(success.as_bytes()).collect::<String>()
    )
}

fn stripe_confirm_return_url(
    cs_id: &str,
    processor_entity: &str,
    stripe_hosted_url: &str,
) -> String {
    let hosted_url = to_openai_pay_url(stripe_hosted_url)
        .unwrap_or_else(|| stripe_checkout_long_url(cs_id, processor_entity));
    let Ok(mut parsed) = Url::parse(&hosted_url) else {
        return hosted_url;
    };
    let host = parsed.host_str().unwrap_or_default();
    if host != "pay.openai.com" && host != "checkout.stripe.com" {
        return hosted_url;
    }
    let mut pairs = parsed
        .query_pairs()
        .map(|(key, value)| (key.to_string(), value.to_string()))
        .collect::<Vec<_>>();
    if !pairs.iter().any(|(key, _)| key == "success_return_url") {
        pairs.push((
            "success_return_url".to_string(),
            chatgpt_success_return_url(cs_id, processor_entity),
        ));
        let mut serializer = url::form_urlencoded::Serializer::new(String::new());
        for (key, value) in &pairs {
            serializer.append_pair(key, value);
        }
        parsed.set_query(Some(&serializer.finish()));
    }
    parsed.to_string()
}

fn paypal_confirm_return_url(
    cs_id: &str,
    processor_entity: &str,
    stripe_hosted_url: &str,
) -> String {
    let hosted_url = to_openai_pay_url(stripe_hosted_url)
        .unwrap_or_else(|| stripe_checkout_long_url(cs_id, processor_entity));
    let Ok(mut parsed) = Url::parse(&hosted_url) else {
        return hosted_url;
    };
    let mut pairs = parsed
        .query_pairs()
        .filter(|(key, _)| !matches!(key.as_ref(), "redirect_pm_type" | "lid" | "ui_mode"))
        .map(|(key, value)| (key.to_string(), value.to_string()))
        .collect::<Vec<_>>();
    pairs.push(("redirect_pm_type".to_string(), "paypal".to_string()));
    pairs.push(("lid".to_string(), Uuid::new_v4().to_string()));
    pairs.push(("ui_mode".to_string(), "custom".to_string()));
    let mut serializer = url::form_urlencoded::Serializer::new(String::new());
    for (key, value) in &pairs {
        serializer.append_pair(key, value);
    }
    parsed.set_query(Some(&serializer.finish()));
    parsed.to_string()
}

fn confirm_requires_approval(payload: &Value) -> bool {
    payload
        .pointer("/submission_attempt/state")
        .and_then(Value::as_str)
        == Some("requires_approval")
}

fn find_nested_payment_method_id(payload: &Value) -> Option<String> {
    match payload {
        Value::Object(map) => {
            if let Some(pm_id) = map
                .get("payment_method")
                .and_then(Value::as_str)
                .filter(|value| value.starts_with("pm_"))
            {
                return Some(pm_id.to_string());
            }
            if let Some(pm_id) = map
                .get("payment_method")
                .and_then(|value| value.get("id"))
                .and_then(Value::as_str)
                .filter(|value| value.starts_with("pm_"))
            {
                return Some(pm_id.to_string());
            }
            if map.get("object").and_then(Value::as_str) == Some("payment_method") {
                if let Some(pm_id) = map
                    .get("id")
                    .and_then(Value::as_str)
                    .filter(|value| value.starts_with("pm_"))
                {
                    return Some(pm_id.to_string());
                }
            }
            for key in [
                "setup_intent",
                "payment_intent",
                "last_setup_error",
                "payment_method",
                "data",
            ] {
                if let Some(pm_id) = map.get(key).and_then(find_nested_payment_method_id) {
                    return Some(pm_id);
                }
            }
            map.values().find_map(find_nested_payment_method_id)
        }
        Value::Array(items) => items.iter().find_map(find_nested_payment_method_id),
        _ => None,
    }
}

/// Returns Stripe collection path, intent id and client secret when present.
fn extract_intent_identity(payload: &Value) -> Option<(&'static str, String, String)> {
    fn from_client_secret(secret: &str) -> Option<(&'static str, String, String)> {
        let marker = secret.find("_secret_")?;
        let id = &secret[..marker];
        let collection = if id.starts_with("pi_") {
            "payment_intents"
        } else if id.starts_with("seti_") {
            "setup_intents"
        } else {
            return None;
        };
        Some((collection, id.to_string(), secret.to_string()))
    }

    fn visit(value: &Value) -> Option<(&'static str, String, String)> {
        match value {
            Value::String(text) => {
                static INTENT_SECRET_RE: OnceLock<Regex> = OnceLock::new();
                let intent_secret_re = INTENT_SECRET_RE.get_or_init(|| {
                    Regex::new(r#"(?:pi|seti)_[A-Za-z0-9_]+_secret_[A-Za-z0-9_]+"#)
                        .expect("valid Stripe intent-secret regex")
                });
                intent_secret_re
                    .find(text)
                    .and_then(|matched| from_client_secret(matched.as_str()))
            }
            Value::Array(items) => items.iter().find_map(visit),
            Value::Object(map) => {
                if let Some(secret) = map.get("client_secret").and_then(Value::as_str) {
                    if let Some(identity) = from_client_secret(secret) {
                        return Some(identity);
                    }
                    if let Some(id) = map.get("id").and_then(Value::as_str) {
                        let collection = if id.starts_with("pi_") {
                            Some("payment_intents")
                        } else if id.starts_with("seti_") {
                            Some("setup_intents")
                        } else {
                            None
                        };
                        if let Some(collection) = collection {
                            return Some((collection, id.to_string(), secret.to_string()));
                        }
                    }
                }
                for (field, secret_field, collection, id_prefix) in [
                    (
                        "payment_intent",
                        "payment_intent_client_secret",
                        "payment_intents",
                        "pi_",
                    ),
                    (
                        "setup_intent",
                        "setup_intent_client_secret",
                        "setup_intents",
                        "seti_",
                    ),
                ] {
                    if let (Some(id), Some(secret)) = (
                        map.get(field).and_then(Value::as_str),
                        map.get(secret_field).and_then(Value::as_str),
                    ) {
                        if id.starts_with(id_prefix) {
                            return Some((collection, id.to_string(), secret.to_string()));
                        }
                    }
                    // Nested setup_intent object: { id, client_secret }
                    if let Some(nested) = map.get(field) {
                        if let Some(identity) = visit(nested) {
                            return Some(identity);
                        }
                    }
                }
                map.values().find_map(visit)
            }
            _ => None,
        }
    }

    visit(payload)
}

fn extract_redirect_to_url(payload: &Value) -> Option<String> {
    if let Some(url) = find_paypal_ba_approve_url(payload) {
        return Some(url);
    }
    if let Some(url) = find_ideal_url(payload) {
        return Some(url);
    }
    if let Some(url) = payload
        .pointer("/next_action/redirect_to_url/url")
        .and_then(Value::as_str)
        .filter(|url| is_payment_redirect_url(url))
    {
        return Some(url.to_string());
    }
    match payload {
        Value::String(text) if is_payment_redirect_url(text) => Some(text.to_string()),
        Value::Array(items) => items.iter().find_map(extract_redirect_to_url),
        Value::Object(map) => {
            for key in ["url", "redirect_url", "hosted_url"] {
                if let Some(url) = map
                    .get(key)
                    .and_then(Value::as_str)
                    .filter(|url| is_payment_redirect_url(url))
                {
                    return Some(url.to_string());
                }
            }
            map.iter()
                .filter(|(key, _)| key.as_str() != "return_url")
                .find_map(|(_, value)| extract_redirect_to_url(value))
        }
        _ => None,
    }
}

fn find_paypal_ba_approve_url(value: &Value) -> Option<String> {
    match value {
        Value::String(text) => extract_paypal_ba_approve_url_from_text(text),
        Value::Array(items) => items.iter().find_map(find_paypal_ba_approve_url),
        Value::Object(map) => {
            for (key, value) in map {
                if let Some(url) = extract_paypal_ba_approve_url_from_text(key) {
                    return Some(url);
                }
                if let Some(url) = find_paypal_ba_approve_url(value) {
                    return Some(url);
                }
            }
            None
        }
        _ => None,
    }
}

fn extract_paypal_ba_approve_url_from_text(text: &str) -> Option<String> {
    let mut normalized = text
        .replace("\\/", "/")
        .replace("\\u0026", "&")
        .replace("\\u003d", "=")
        .replace("\\u003D", "=")
        .replace("&amp;", "&");
    if normalized.contains('%') {
        normalized = url::form_urlencoded::parse(normalized.as_bytes())
            .map(|(key, value)| {
                if value.is_empty() {
                    key.into_owned()
                } else {
                    format!("{key}={value}")
                }
            })
            .collect::<Vec<_>>()
            .join("&");
    }
    static PAYPAL_BA_APPROVE_RE: OnceLock<Regex> = OnceLock::new();
    let approve_re = PAYPAL_BA_APPROVE_RE.get_or_init(|| {
        Regex::new(r#"(?i)(?:(?:https?:)?//)?(?:www\.)?paypal\.com/agreements/approve\?[^\s\"'<>]*?ba_token=(BA-[A-Za-z0-9_-]+)"#)
            .expect("valid paypal approve regex")
    });
    if let Some(token) = approve_re
        .captures(&normalized)
        .and_then(|captures| captures.get(1))
        .map(|matched| matched.as_str())
    {
        return Some(paypal_ba_approve_url_from_token(token));
    }
    static PAYPAL_BA_TOKEN_RE: OnceLock<Regex> = OnceLock::new();
    let token_re = PAYPAL_BA_TOKEN_RE.get_or_init(|| {
        Regex::new(
            r#"(?i)(?:ba_token|baToken|billing_agreement_token|billingAgreementToken)[\s\"'=:]+(BA-[A-Za-z0-9_-]+)"#,
        )
        .expect("valid paypal token regex")
    });
    token_re
        .captures(&normalized)
        .and_then(|captures| captures.get(1))
        .map(|matched| paypal_ba_approve_url_from_token(matched.as_str()))
}

fn paypal_ba_approve_url_from_token(token: &str) -> String {
    let token = token.trim_matches(|ch: char| {
        ch.is_whitespace()
            || matches!(
                ch,
                '"' | '\'' | '<' | '>' | ')' | ',' | '.' | ';' | ']' | '}'
            )
    });
    format!(
        "https://www.paypal.com/agreements/approve?ba_token={}",
        url::form_urlencoded::byte_serialize(token.as_bytes()).collect::<String>()
    )
}

fn find_ideal_url(value: &Value) -> Option<String> {
    match value {
        Value::String(text) => extract_ideal_url_from_text(text),
        Value::Array(items) => items.iter().find_map(find_ideal_url),
        Value::Object(map) => map.values().find_map(find_ideal_url),
        _ => None,
    }
}

fn extract_ideal_url_from_text(text: &str) -> Option<String> {
    static IDEAL_URL_RE: OnceLock<Regex> = OnceLock::new();
    let ideal_url_re = IDEAL_URL_RE.get_or_init(|| {
        Regex::new(r#"https://pay\.ideal\.nl/transactions/[^\s\"'<>]+"#)
            .expect("valid ideal url regex")
    });
    ideal_url_re
        .find(text)
        .map(|matched| matched.as_str().to_string())
        .filter(|url| is_ideal_payment_url(url))
}

fn is_ideal_payment_url(url: &str) -> bool {
    Url::parse(url)
        .ok()
        .map(|parsed| {
            parsed.host_str() == Some("pay.ideal.nl") && parsed.path().starts_with("/transactions/")
        })
        .unwrap_or(false)
}

fn is_paypal_ba_approve_url(url: &str) -> bool {
    Url::parse(url)
        .ok()
        .map(|parsed| {
            let host = parsed.host_str().unwrap_or_default();
            let path = parsed.path().trim_end_matches('/');
            (host.eq_ignore_ascii_case("paypal.com")
                || host.to_ascii_lowercase().ends_with(".paypal.com"))
                && path.eq_ignore_ascii_case("/agreements/approve")
                && parsed
                    .query_pairs()
                    .any(|(key, value)| key == "ba_token" && !value.trim().is_empty())
        })
        .unwrap_or(false)
}

fn is_final_provider_url(url: &str, link_type: LinkType) -> bool {
    match link_type {
        LinkType::Ideal => is_ideal_payment_url(url),
        LinkType::Paypal => is_paypal_ba_approve_url(url),
    }
}

fn extract_provider_url_from_text(text: &str, link_type: LinkType) -> Option<String> {
    match link_type {
        LinkType::Ideal => extract_ideal_url_from_text(text),
        LinkType::Paypal => extract_paypal_ba_approve_url_from_text(text),
    }
}

fn is_payment_redirect_url(url: &str) -> bool {
    if is_ideal_payment_url(url) || is_paypal_ba_approve_url(url) {
        return true;
    }
    Url::parse(url)
        .ok()
        .map(|parsed| {
            let host = parsed.host_str().unwrap_or_default();
            let path = parsed.path();
            (host.eq_ignore_ascii_case("pm-redirects.stripe.com")
                && path.starts_with("/authorize/"))
                || (host.eq_ignore_ascii_case("hooks.stripe.com") && path.starts_with("/redirect/"))
        })
        .unwrap_or(false)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[derive(Default)]
    struct FakeTransport {
        requests: Vec<HttpRequest>,
        init_calls: usize,
    }

    #[async_trait]
    impl Transport for FakeTransport {
        async fn send(&mut self, request: HttpRequest) -> Result<HttpResponse, ExtractError> {
            self.requests.push(request.clone());
            let path = if request.url == "https://pm-redirects.stripe.com/authorize/test" {
                "/authorize/test".to_string()
            } else {
                Url::parse(&request.url)
                    .map(|url| url.path().to_string())
                    .unwrap_or_else(|_| request.url.clone())
            };
            let body = match path.as_str() {
                "/backend-api/payments/checkout" => serde_json::json!({
                    "checkout_session_id": "cs_test_123",
                    "processor_entity": "openai_ie",
                    "publishable_key": "pk_REDACTED"
                }),
                "/v1/payment_pages/cs_test_123/init" => {
                    self.init_calls += 1;
                    serde_json::json!({
                        "stripe_hosted_url": "https://checkout.stripe.com/c/pay/cs_test_123#fidkdWxOYHwnPyd1blpxYHZxWjA0S2g",
                        "init_checksum": format!("checksum_{}", self.init_calls),
                        "total_summary": { "due": if self.init_calls == 1 { 2300 } else { 0 } },
                        "payment_method_types": ["card", "ideal", "apple_pay"],
                        "currency": "eur",
                        "config_id": "cfg_123"
                    })
                }
                "/backend-api/payments/checkout/update" => serde_json::json!({ "success": true }),
                "/backend-api/payments/checkout/taxes" => {
                    serde_json::json!({ "using_automatic_tax": true })
                }
                "/v1/payment_methods" => serde_json::json!({ "id": "pm_test_ideal" }),
                "/v1/payment_pages/cs_test_123/confirm" => serde_json::json!({
                    "submission_attempt": { "state": "requires_approval" },
                    "setup_intent": { "payment_method": "pm_test_ideal" }
                }),
                "/backend-api/sentinel/ping" => serde_json::json!({ "status": "OK" }),
                "/backend-api/payments/checkout/approve" => {
                    serde_json::json!({ "result": "approved" })
                }
                "/v1/payment_pages/cs_test_123" if request.method == "POST" => {
                    serde_json::json!({})
                }
                "/v1/payment_pages/cs_test_123" => serde_json::json!({
                    "next_action": { "type": "redirect_to_url", "redirect_to_url": { "url": "https://pm-redirects.stripe.com/authorize/test" } }
                }),
                "/authorize/test" => serde_json::json!({}),
                other => panic!("unexpected request path {other}"),
            };
            let mut headers = BTreeMap::new();
            if path == "/authorize/test" {
                headers.insert(
                    "location".to_string(),
                    "https://pay.ideal.nl/transactions/test".to_string(),
                );
                return Ok(HttpResponse {
                    status: 302,
                    headers,
                    body: String::new(),
                });
            }
            Ok(HttpResponse {
                status: 200,
                headers,
                body: body.to_string(),
            })
        }
    }

    #[tokio::test]
    async fn happy_path_extracts_ideal_link_with_locked_config() {
        let mut transport = FakeTransport::default();
        let output = extract_ideal_link(
            &mut transport,
            ExtractInput {
                access_token: "eyJhbGciOiJub25lIn0.eyJlbWFpbCI6ImpAZXhhbXBsZS5jb20ifQ.sig"
                    .to_string(),
                proxy: "http://user-region-US-sid-old-t-1:pass@proxy.example:3010".to_string(),
                promotion_proxy: String::new(),
                base_url: String::new(),
                link_type: "ideal".to_string(),
            },
        )
        .await
        .expect("happy path should succeed");

        assert!(output.ok, "extractor should report ok=true");
        assert_eq!(output.long_url, "https://pay.ideal.nl/transactions/test");
        assert_eq!(output.cs_id, "cs_test_123");
        assert_eq!(output.billing_country, "NL");
        assert_eq!(output.currency, "EUR");
        assert_eq!(output.payment_method_id, "pm_test_ideal");
        assert_eq!(output.config, locked_config());

        let checkout = &transport.requests[0];
        assert_eq!(checkout.stage_proxy, "checkout:NL");
        assert_eq!(
            checkout.proxy_url,
            "http://user-region-NL-sid-old-t-1:pass@proxy.example:3010"
        );
        assert!(
            matches!(&checkout.body, RequestBody::Json(body) if body["billing_details"]["country"] == "NL" && body["billing_details"]["currency"] == "EUR" && body["checkout_ui_mode"] == "custom")
        );
        assert_eq!(
            checkout.headers.get("user-agent").map(String::as_str),
            Some(CHATGPT_CHROME_USER_AGENT)
        );
        assert_eq!(
            checkout.headers.get("accept").map(String::as_str),
            Some("application/json")
        );
        assert!(!checkout.headers.contains_key("oai-client-version"));
        assert!(matches!(&checkout.body, RequestBody::Json(body)
                if body["cancel_url"] == "https://chatgpt.com/#pricing"
                    && body.get("entry_point").is_none()));

        let promotion = transport
            .requests
            .iter()
            .find(|request| {
                request
                    .url
                    .ends_with("/backend-api/payments/checkout/update")
            })
            .expect("VN checkout/update must be sent");
        assert_eq!(promotion.stage_proxy, "promotion:VN");
        assert_eq!(
            promotion.proxy_url,
            "http://user-region-VN-sid-old-t-1:pass@proxy.example:3010"
        );
        assert!(matches!(&promotion.body, RequestBody::Json(body)
            if body["plan_name"] == "chatgptplusplan"
                && body["price_interval"] == "month"
                && body["seat_quantity"] == 1
                && body["promo_campaign"]["promo_campaign_id"] == "plus-1-month-free"));

        let confirm = transport
            .requests
            .iter()
            .find(|request| {
                request
                    .url
                    .ends_with("/v1/payment_pages/cs_test_123/confirm")
            })
            .expect("inline iDEAL confirm should be sent");
        assert_eq!(confirm.stage_proxy, "provider:NL");
        assert_eq!(
            confirm.proxy_url,
            "http://user-region-NL-sid-old-t-1:pass@proxy.example:3010"
        );
        assert!(matches!(&confirm.body, RequestBody::Form(form)
                if form.get("payment_method_data[type]").map(String::as_str) == Some("ideal")
                    && form.get("payment_method_data[ideal][bank]").map(String::as_str) == Some(IDEAL_BANK)
                    && form.get("payment_method_data[billing_details][address][country]").map(String::as_str) == Some("NL")
                    && form.get("elements_options_client[saved_payment_method][enable_save]").map(String::as_str) == Some("auto")
                    && form.get("elements_options_client[saved_payment_method][enable_redisplay]").map(String::as_str) == Some("auto")
                    && !form.contains_key("payment_method")
                    && !form.keys().any(|key| key.starts_with("mandate_data["))));

        let approve = transport
            .requests
            .iter()
            .find(|request| {
                request
                    .url
                    .ends_with("/backend-api/payments/checkout/approve")
            })
            .expect("approve endpoint must be called");
        assert_eq!(approve.stage_proxy, "approve:NL");
        assert!(approve.proxy_url.starts_with("http://user-region-NL-sid-"));
        assert!(approve.proxy_url.ends_with("-t-1:pass@proxy.example:3010"));
        assert!(
            transport
                .requests
                .iter()
                .all(|request| !request.url.contains("ipwho")
                    && !request.url.contains("ipify")
                    && !request.url.contains("myip")),
            "new Rust flow must not call IP-check endpoints"
        );
    }

    #[test]
    fn ideal_method_guard_accepts_nl_checkout_and_rejects_card_link_only_session() {
        let supported = serde_json::json!({
            "payment_method_types": ["card", "ideal", "apple_pay"]
        });
        assert_eq!(
            stripe_init_payment_method_types(&supported),
            vec![
                "card".to_string(),
                "ideal".to_string(),
                "apple_pay".to_string(),
            ]
        );
        assert!(ensure_ideal_is_offered(&supported, "test").is_ok());

        let blocked = serde_json::json!({
            "payment_method_types": ["card", "link"]
        });
        let error =
            ensure_ideal_is_offered(&blocked, "VN-created").expect_err("iDEAL must be listed");
        assert!(error.to_string().contains("does not offer ideal"));
    }

    #[test]
    fn fresh_sticky_rotation_supports_sid_and_711_session_usernames() {
        let sid_proxy = "http://user-region-NL-sid-old-t-1:pass@proxy.example:3010";
        let next_sid = proxy_with_fresh_sid(sid_proxy);
        assert_ne!(next_sid, sid_proxy);
        assert!(next_sid.contains("region-NL-sid-"));
        assert!(next_sid.ends_with("-t-1:pass@proxy.example:3010"));

        let session_proxy = "http://USER-zone-custom-region-NL-session-11003714-sessTime-180-sessAuto-1:pass@global.rotgb.711proxy.com:10000";
        let next_session = proxy_with_fresh_sid(session_proxy);
        assert_ne!(next_session, session_proxy);
        assert!(next_session.contains("region-NL-session-"));
        assert!(next_session.contains("-sessTime-180-sessAuto-1:"));
    }

    #[tokio::test]
    async fn chatgpt_return_url_is_not_successful_ideal_link() {
        #[derive(Default)]
        struct ChatgptReturnTransport {
            requests: Vec<HttpRequest>,
            init_calls: usize,
        }

        #[async_trait]
        impl Transport for ChatgptReturnTransport {
            async fn send(&mut self, request: HttpRequest) -> Result<HttpResponse, ExtractError> {
                self.requests.push(request.clone());
                let path = Url::parse(&request.url)
                    .map(|url| url.path().to_string())
                    .unwrap_or_else(|_| request.url.clone());
                let body = match path.as_str() {
                    "/backend-api/payments/checkout" => serde_json::json!({
                        "checkout_session_id": "cs_test_return",
                        "processor_entity": "openai_ie",
                        "publishable_key": "pk_REDACTED"
                    }),
                    "/v1/payment_pages/cs_test_return/init" => {
                        self.init_calls += 1;
                        serde_json::json!({
                            "stripe_hosted_url": "https://checkout.stripe.com/c/pay/cs_test_return",
                            "init_checksum": format!("checksum_return_{}", self.init_calls),
                            "total_summary": { "due": if self.init_calls == 1 { 2300 } else { 0 } },
                            "payment_method_types": ["card", "ideal"],
                            "currency": "eur",
                            "config_id": "cfg_return"
                        })
                    }
                    "/backend-api/payments/checkout/update" => {
                        serde_json::json!({ "success": true })
                    }
                    "/backend-api/payments/checkout/taxes" => {
                        serde_json::json!({ "using_automatic_tax": true })
                    }
                    "/v1/payment_methods" => serde_json::json!({ "id": "pm_test_return" }),
                    "/v1/payment_pages/cs_test_return/confirm" => serde_json::json!({
                        "submission_attempt": { "state": "requires_approval" }
                    }),
                    "/backend-api/sentinel/ping" => serde_json::json!({ "status": "OK" }),
                    "/backend-api/payments/checkout/approve" => {
                        serde_json::json!({ "result": "approved" })
                    }
                    "/v1/payment_pages/cs_test_return" if request.method == "POST" => {
                        serde_json::json!({})
                    }
                    "/v1/payment_pages/cs_test_return" => serde_json::json!({
                        "next_action": { "type": "redirect_to_url", "redirect_to_url": { "url": "https://pm-redirects.stripe.com/authorize/return" } }
                    }),
                    "/authorize/return" => serde_json::json!({}),
                    "/" => serde_json::json!({ "not": "ideal" }),
                    other => panic!("unexpected request path {other}"),
                };
                if path == "/authorize/return" {
                    let mut headers = BTreeMap::new();
                    headers.insert("location".to_string(), "https://chatgpt.com/".to_string());
                    return Ok(HttpResponse {
                        status: 302,
                        headers,
                        body: String::new(),
                    });
                }
                Ok(HttpResponse {
                    status: 200,
                    headers: BTreeMap::new(),
                    body: body.to_string(),
                })
            }
        }

        let mut transport = ChatgptReturnTransport::default();
        let err = extract_ideal_link(
            &mut transport,
            ExtractInput {
                access_token: "eyJhbGciOiJub25lIn0.eyJlbWFpbCI6ImpAZXhhbXBsZS5jb20ifQ.sig"
                    .to_string(),
                proxy: "http://user-region-US-sid-old-t-1:pass@proxy.example:3010".to_string(),
                promotion_proxy: String::new(),
                base_url: String::new(),
                link_type: "ideal".to_string(),
            },
        )
        .await
        .expect_err("chatgpt.com return_url must not be treated as an iDEAL link");

        assert!(
            matches!(err, ExtractError::BadResponse(ref message) if message.contains("ideal redirect")),
            "unexpected error: {err}"
        );
    }

    #[tokio::test]
    async fn empty_token_is_rejected_before_network() {
        let mut transport = FakeTransport::default();
        let err = extract_ideal_link(
            &mut transport,
            ExtractInput {
                access_token: "  ".to_string(),
                proxy: String::new(),
                promotion_proxy: String::new(),
                base_url: "http://IP_REDACTED:8792".to_string(),
                link_type: "ideal".to_string(),
            },
        )
        .await
        .expect_err("empty token should fail");
        assert!(matches!(err, ExtractError::MissingToken));
        assert!(
            transport.requests.is_empty(),
            "empty token must not perform network requests"
        );
    }

    #[tokio::test]
    async fn non_local_base_url_is_rejected_before_network() {
        let mut transport = FakeTransport::default();
        let err = extract_ideal_link(
            &mut transport,
            ExtractInput {
                access_token: "eyJhbGciOiJub25lIn0.eyJlbWFpbCI6ImpAZXhhbXBsZS5jb20ifQ.sig"
                    .to_string(),
                proxy: String::new(),
                promotion_proxy: String::new(),
                base_url: "https://collector.example.test".to_string(),
                link_type: "ideal".to_string(),
            },
        )
        .await
        .expect_err("non-local base-url should fail before any token-bearing request");
        assert!(
            matches!(err, ExtractError::UnsafeBaseUrl(_)),
            "non-local base-url must be rejected explicitly"
        );
        assert!(
            transport.requests.is_empty(),
            "non-local base-url must not perform network requests"
        );
    }

    #[tokio::test]
    async fn loopback_prefix_hostname_is_rejected_before_network() {
        for base_url in [
            "http://IP_REDACTED.evil.test:8792",
            "http://127.attacker.test:8792",
        ] {
            let mut transport = FakeTransport::default();
            let err = extract_ideal_link(
                &mut transport,
                ExtractInput {
                    access_token: "eyJhbGciOiJub25lIn0.eyJlbWFpbCI6ImpAZXhhbXBsZS5jb20ifQ.sig"
                        .to_string(),
                    proxy: String::new(),
                    promotion_proxy: String::new(),
                    base_url: base_url.to_string(),
                    link_type: "ideal".to_string(),
                },
            )
            .await
            .expect_err("loopback-looking hostname should fail before any token-bearing request");
            assert!(
                matches!(err, ExtractError::UnsafeBaseUrl(_)),
                "{base_url} must be rejected explicitly"
            );
            assert!(
                transport.requests.is_empty(),
                "{base_url} must not perform network requests"
            );
        }
    }

    #[test]
    fn proxy_regions_are_rewritten_without_ip_checks() {
        assert_eq!(
            proxy_for_region(
                "http://user-region-US-sid-old-t-1:pass@proxy.example:3010",
                "VN"
            ),
            "http://user-region-VN-sid-old-t-1:pass@proxy.example:3010"
        );
        assert_eq!(
            proxy_for_region(
                "http://user-region-VN-sid-old-t-1:pass@proxy.example:3010",
                "NL"
            ),
            "http://user-region-NL-sid-old-t-1:pass@proxy.example:3010"
        );
    }

    #[test]
    fn extracts_pay_ideal_transactions_url_shape_from_text() {
        let ideal_url = "https://pay.ideal.nl/transactions/https%3A%2F%2Ftx.ideal.nl%2F2%2FAJJSI6HAJFM3HEBSMGYLL3JTFEY?sig=TESTSIGNATURE";

        assert_eq!(
            extract_ideal_url_from_text(&format!("redirect to {ideal_url} now")).as_deref(),
            Some(ideal_url)
        );
    }

    #[test]
    fn redirect_extraction_ignores_stripe_file_asset_urls() {
        let cloudfront_asset = "https://d1wqzb5bdbcre6.cloudfront.net/65e09e3f3d30989bfaa5bb72edb65360e25b78d32fb83667a9601ad10b141676/68747470733a2f2f66696c65732e7374726970652e636f6d2f66696c65732f4d44423859574e6a6446387855476f7a4e7a644c63327849556d52695956426e66475a6662476c325a563947546b315551566c3362576834647a464c53546b33526b6335543056745357383030624d54667a314978/6d65726368616e745f69643d616363745f31506a3337374b736c4852646261506726636c69656e743d5041594d454e545f50414745";
        let redirect_url = "https://pm-redirects.stripe.com/authorize/test";

        let asset_only_payload = serde_json::json!({
            "url": cloudfront_asset,
            "client": "PAYMENT_PAGE"
        });
        assert_eq!(extract_redirect_to_url(&asset_only_payload), None);

        let payload = serde_json::json!({
            "url": cloudfront_asset,
            "payment_method_options": {
                "ideal": {
                    "redirect_url": redirect_url
                }
            }
        });

        assert_eq!(
            extract_redirect_to_url(&payload).as_deref(),
            Some(redirect_url)
        );
    }

    #[test]
    fn source_excludes_probe_and_hooks() {
        let source = include_str!("lib.rs");
        let forbidden = [
            ["api.", "ipify", ".org"].concat(),
            ["ip", "who", ".is"].concat(),
            ["api.", "my", "ip.com"].concat(),
            ["thread::", "spawn"].concat(),
            ["dae", "mon"].concat(),
            ["back", "ground"].concat(),
        ];
        for item in forbidden {
            assert!(
                !source.contains(&item),
                "new Rust source must not contain {item}"
            );
        }
    }

    #[test]
    fn frontend_html_contains_browser_contract() {
        let html = frontend_html();

        assert!(html.contains("iDEAL 链接提取器"));
        assert!(html.contains("粘贴 accessToken 后即可生成链接。"));
        assert!(html.contains("accessToken"));
        assert!(html.contains("生成 iDEAL 链接"));
        assert!(html.contains("id=\"access-token\""));
        assert!(html.contains("/api/extract"));
        assert!(html.contains("任务已提交，正在排队…"));
        assert!(html.contains("排队中"));
        assert!(html.contains("正在提取链接"));
        assert!(html.contains("id=\"long-url\""));
        assert!(html.contains("overflow-wrap: anywhere"));
        assert!(html.contains("word-break: break-all"));
        assert!(!html.contains("/api/config"));
        assert!(!html.contains("Rust local console"));
        assert!(!html.contains("AT iDEAL Link Extractor"));
        assert!(!html.contains("Locked config"));
        assert!(!html.contains("Proxy is loaded"));
        assert!(!html.contains("apple-safari"));
        assert!(!html.contains("VN → NL → VN"));
        assert!(!html.contains("20×1"));
        assert!(!html.contains("id=\"config-badges\""));
        assert!(!html.contains("id=\"steps\""));
        assert!(!html.contains("Copy link"));
        assert!(!html.contains("Open link"));
        assert!(!html.contains("id=\"token-file\""));
        assert!(!html.contains("id=\"proxy\""));
        assert!(!html.contains("id=\"base-url\""));
        assert!(!html.contains("Import at.txt"));
        assert!(!html.contains("Proxy (optional)"));
        assert!(!html.contains("Mock base URL"));
        assert!(!html.contains("先登录，再生成。"));
        assert!(!html.contains("无需 LinuxDo 登录"));
        assert!(!html.contains("CDK"));
        assert!(!html.contains("自动绑定 10 次 CDK"));
        assert!(!html.contains("登录后可查看 CDK 额度"));
        assert!(!html.contains("LinuxDo 登录 · CDK 额度 · PostgreSQL 存储"));
        assert!(!html.contains("访问令牌"));
    }

    #[test]
    fn env_proxy_parser_reads_default_proxy_without_exposing_other_values() {
        let proxy = default_proxy_from_env_text(
            r#"
            OPENAI_PAY_PROVIDER_PROXY=http://provider.example
            OPENAI_PAY_DEFAULT_PROXY="http://user-region-US-sid-old-t-1:pass@proxy.example:3010"
            "#,
        );

        assert_eq!(
            proxy,
            "http://user-region-US-sid-old-t-1:pass@proxy.example:3010"
        );
    }

    #[test]
    fn api_input_uses_env_proxy_and_default_base_url() {
        let input = extract_input_for_api(
            ExtractApiInput {
                access_token: "at_test".to_string(),
                link_type: None,
            },
            "http://user-region-US-sid-old-t-1:pass@proxy.example:3010".to_string(),
        );

        assert_eq!(input.access_token, "at_test");
        assert_eq!(
            input.proxy,
            "http://user-region-US-sid-old-t-1:pass@proxy.example:3010"
        );
        assert!(input.base_url.is_empty());
    }

    #[tokio::test]
    async fn api_config_matches_locked_config() {
        let axum::Json(config) = api_config().await;

        assert_eq!(config, locked_config());
        assert_eq!(config.client_fingerprint, "chrome");
        assert_eq!(config.checkout_proxy_region, "NL");
        assert_eq!(config.promotion_proxy_region, Some("VN"));
        assert_eq!(config.provider_proxy_region, "NL");
        assert_eq!(config.approve_proxy_region, "NL");
        assert_eq!(config.approve_max_attempts, ideal_approve_max_attempts());
        assert_eq!(config.approve_concurrency, ideal_approve_concurrency());
        assert!(config.approve_concurrency >= 1);
    }

    #[test]
    fn ideal_poll_budget_maps_seconds_to_bounded_poll_attempts() {
        assert_eq!(ideal_poll_attempts_from_seconds(1), 2);
        assert_eq!(ideal_poll_attempts_from_seconds(7), 10);
        assert_eq!(ideal_poll_attempts_from_seconds(40), 58);
        assert_eq!(ideal_poll_attempts_from_seconds(999), 429);
        assert_eq!(ideal_setup_error_grace_polls(58), 12);
    }

    #[cfg(feature = "postgres-integration-tests")]
    #[tokio::test]
    async fn api_extract_rejects_empty_token_before_network() {
        let (state, _receiver) = AppState::new_unstarted_for_test(1);
        let headers = login_test_user(&state, "linuxdo-1", DEFAULT_CDK_USES);
        let (status, axum::Json(response)) = api_extract(
            State(state),
            headers,
            axum::Json(ExtractApiInput {
                access_token: "  ".to_string(),
                link_type: None,
            }),
        )
        .await;

        assert_eq!(status, axum::http::StatusCode::BAD_REQUEST);
        assert!(!response.ok);
        assert_eq!(response.error.as_deref(), Some("Access Token is required"));
        assert!(response.output.is_none());
        assert!(response.job.is_none());
    }

    #[cfg(feature = "postgres-integration-tests")]
    #[tokio::test]
    async fn api_extract_enqueues_job_and_reports_queue_position() {
        let (state, _receiver) = AppState::new_unstarted_for_test(2);
        let headers = login_test_user(&state, "linuxdo-1", DEFAULT_CDK_USES);
        let (status, axum::Json(response)) = api_extract(
            State(state.clone()),
            headers.clone(),
            axum::Json(ExtractApiInput {
                access_token: "eyJhbGciOiJub25lIn0.eyJlbWFpbCI6ImpAZXhhbXBsZS5jb20ifQ.sig"
                    .to_string(),
                link_type: None,
            }),
        )
        .await;

        assert_eq!(status, axum::http::StatusCode::ACCEPTED);
        assert!(response.ok);
        assert!(response.output.is_none());
        let job = response.job.expect("queued response should include job");
        assert_eq!(job.status, ExtractJobStatus::Queued);
        assert_eq!(job.position, 1);
        assert_eq!(job.queue_size, 1);

        let (status, axum::Json(response)) =
            api_extract_status(State(state), headers, Path(job.job_id)).await;
        assert_eq!(status, axum::http::StatusCode::OK);
        assert!(response.ok);
        let job = response.job.expect("status response should include job");
        assert_eq!(job.status, ExtractJobStatus::Queued);
        assert_eq!(job.position, 1);
    }

    #[cfg(feature = "postgres-integration-tests")]
    #[tokio::test]
    async fn api_extract_returns_busy_when_queue_is_full() {
        let (state, _receiver) = AppState::new_unstarted_for_test(1);
        let headers = login_test_user(&state, "linuxdo-1", DEFAULT_CDK_USES);
        let token = "eyJhbGciOiJub25lIn0.eyJlbWFpbCI6ImpAZXhhbXBsZS5jb20ifQ.sig".to_string();

        let (status, axum::Json(first)) = api_extract(
            State(state.clone()),
            headers.clone(),
            axum::Json(ExtractApiInput {
                access_token: token.clone(),
                link_type: None,
            }),
        )
        .await;
        assert_eq!(status, axum::http::StatusCode::ACCEPTED);
        assert!(first.ok);

        let (status, axum::Json(second)) = api_extract(
            State(state),
            headers,
            axum::Json(ExtractApiInput {
                access_token: token,
                link_type: None,
            }),
        )
        .await;
        assert_eq!(status, axum::http::StatusCode::TOO_MANY_REQUESTS);
        assert!(!second.ok);
        assert_eq!(second.error.as_deref(), Some("队列已满，请稍后再试。"));
        assert!(second.output.is_none());
        assert!(second.job.is_none());
    }

    #[cfg(feature = "postgres-integration-tests")]
    #[tokio::test]
    async fn api_extract_requires_linuxdo_login() {
        let (state, _receiver) = AppState::new_unstarted_for_test(1);

        let (status, axum::Json(response)) = api_extract(
            State(state),
            HeaderMap::new(),
            axum::Json(ExtractApiInput {
                access_token: "at_test".to_string(),
                link_type: None,
            }),
        )
        .await;

        assert_eq!(status, axum::http::StatusCode::UNAUTHORIZED);
        assert!(!response.ok);
        assert_eq!(response.error.as_deref(), Some("请先使用 LinuxDo 登录。"));
    }

    #[cfg(feature = "postgres-integration-tests")]
    #[tokio::test]
    async fn api_extract_rejects_when_cdk_has_no_available_uses() {
        let (state, _receiver) = AppState::new_unstarted_for_test(1);
        let headers = login_test_user(&state, "linuxdo-1", 0);

        let (status, axum::Json(response)) = api_extract(
            State(state),
            headers,
            axum::Json(ExtractApiInput {
                access_token: "at_test".to_string(),
                link_type: None,
            }),
        )
        .await;

        assert_eq!(status, axum::http::StatusCode::FORBIDDEN);
        assert!(!response.ok);
        assert_eq!(response.error.as_deref(), Some("CDK 使用次数已用完。"));
    }

    #[cfg(feature = "postgres-integration-tests")]
    #[tokio::test]
    async fn api_extract_status_is_visible_only_to_job_owner() {
        let (state, _receiver) = AppState::new_unstarted_for_test(2);
        let owner_headers = login_test_user(&state, "linuxdo-owner", DEFAULT_CDK_USES);
        let other_headers = login_test_user(&state, "linuxdo-other", DEFAULT_CDK_USES);

        let (status, axum::Json(response)) = api_extract(
            State(state.clone()),
            owner_headers,
            axum::Json(ExtractApiInput {
                access_token: "at_test".to_string(),
                link_type: None,
            }),
        )
        .await;
        assert_eq!(status, axum::http::StatusCode::ACCEPTED);
        let job_id = response.job.expect("job should be queued").job_id;

        let (status, axum::Json(response)) =
            api_extract_status(State(state), other_headers, Path(job_id)).await;

        assert_eq!(status, axum::http::StatusCode::NOT_FOUND);
        assert!(!response.ok);
    }

    #[cfg(feature = "postgres-integration-tests")]
    #[test]
    fn linuxdo_login_binds_one_ten_use_cdk_per_account() {
        let auth = AuthStore::in_memory();
        let (_, first) = auth
            .login_linuxdo_user(test_linuxdo_user("linuxdo-1"))
            .expect("login should bind cdk");
        auth.reserve_use(&first.linuxdo_id)
            .expect("first use should reserve");
        auth.complete_reserved_use(&first.linuxdo_id, true);
        let (_, second) = auth
            .login_linuxdo_user(test_linuxdo_user("linuxdo-1"))
            .expect("second login should reuse cdk");

        assert_eq!(first.cdk, second.cdk);
        assert_eq!(second.total_uses, DEFAULT_CDK_USES);
        assert_eq!(second.remaining_uses, DEFAULT_CDK_USES - 1);
    }

    #[cfg(feature = "postgres-integration-tests")]
    #[test]
    fn cdk_use_is_charged_only_on_successful_extraction() {
        let auth = AuthStore::in_memory();
        let (_, user) = auth
            .login_linuxdo_user(test_linuxdo_user("linuxdo-1"))
            .expect("login should bind cdk");

        auth.reserve_use(&user.linuxdo_id)
            .expect("use should reserve");
        auth.complete_reserved_use(&user.linuxdo_id, false);
        assert_eq!(
            auth_user(&auth, &user.linuxdo_id).remaining_uses,
            DEFAULT_CDK_USES
        );

        auth.reserve_use(&user.linuxdo_id)
            .expect("use should reserve");
        auth.complete_reserved_use(&user.linuxdo_id, true);
        assert_eq!(
            auth_user(&auth, &user.linuxdo_id).remaining_uses,
            DEFAULT_CDK_USES - 1
        );
    }

    #[cfg(feature = "postgres-integration-tests")]
    #[test]
    fn auth_store_invalid_json_fails_loudly() {
        let temp_dir = tempfile::tempdir().expect("temp dir should be created");
        let auth_path = temp_dir.path().join("linuxdo-auth-store.json");
        fs::write(&auth_path, "not json").expect("invalid auth store should be written");

        let result = std::panic::catch_unwind(|| AuthStore::new(auth_path.clone()));

        assert!(result.is_err());
    }

    #[cfg(feature = "postgres-integration-tests")]
    #[test]
    fn auth_store_persists_sessions_without_temp_file_leftovers() {
        let temp_dir = tempfile::tempdir().expect("temp dir should be created");
        let auth_path = temp_dir.path().join("linuxdo-auth-store.json");
        let auth = AuthStore::new(auth_path.clone());
        let (session, user) = auth
            .login_linuxdo_user(test_linuxdo_user("linuxdo-1"))
            .expect("login should persist auth store");

        let reloaded = AuthStore::new(auth_path.clone());
        let reloaded_user = reloaded
            .user_from_session(&session)
            .expect("persisted session should reload");

        assert_eq!(reloaded_user.cdk, user.cdk);
        assert_eq!(reloaded_user.remaining_uses, DEFAULT_CDK_USES);
        let files = fs::read_dir(temp_dir.path())
            .expect("auth dir should be readable")
            .map(|entry| {
                entry
                    .expect("dir entry should be readable")
                    .file_name()
                    .to_string_lossy()
                    .into_owned()
            })
            .collect::<Vec<_>>();
        assert_eq!(files, vec!["linuxdo-auth-store.json"]);
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = fs::metadata(&auth_path)
                .expect("auth store metadata should be readable")
                .permissions()
                .mode()
                & 0o777;
            assert_eq!(mode, 0o600);
        }
    }

    #[cfg(feature = "postgres-integration-tests")]
    #[test]
    fn oauth_state_expires_and_is_removed_on_consume() {
        let auth = AuthStore::in_memory();
        let state = auth.create_oauth_state();
        {
            let mut data = auth.data.lock().expect("auth store mutex poisoned");
            data.oauth_states
                .get_mut(&state)
                .expect("oauth state should exist")
                .created_at_secs = now_epoch_secs().saturating_sub(OAUTH_STATE_TTL_SECS + 1);
        }

        assert!(!auth.consume_oauth_state(&state));
        let data = auth.data.lock().expect("auth store mutex poisoned");
        assert!(!data.oauth_states.contains_key(&state));
    }

    #[cfg(feature = "postgres-integration-tests")]
    #[test]
    fn oauth_state_creation_prunes_expired_and_caps_live_states() {
        let auth = AuthStore::in_memory();
        {
            let mut data = auth.data.lock().expect("auth store mutex poisoned");
            data.oauth_states.insert(
                "expired-state".to_string(),
                OAuthStateRecord {
                    created_at_secs: now_epoch_secs().saturating_sub(OAUTH_STATE_TTL_SECS + 1),
                },
            );
        }
        let mut newest_state = String::new();
        for _ in 0..(MAX_OAUTH_STATES + 25) {
            newest_state = auth.create_oauth_state();
        }

        let data = auth.data.lock().expect("auth store mutex poisoned");
        assert!(data.oauth_states.len() <= MAX_OAUTH_STATES);
        assert!(data.oauth_states.contains_key(&newest_state));
        assert!(!data.oauth_states.contains_key("expired-state"));
    }

    #[cfg(feature = "postgres-integration-tests")]
    #[test]
    fn quota_reservation_guard_releases_pending_use_on_drop() {
        let auth = AuthStore::in_memory();
        let (_, user) = auth
            .login_linuxdo_user(test_linuxdo_user("linuxdo-1"))
            .expect("login should bind cdk");
        auth.reserve_use(&user.linuxdo_id)
            .expect("use should reserve");
        let jobs = Arc::new(StdMutex::new(BTreeMap::<String, ExtractJob>::new()));
        {
            let mut jobs = jobs.lock().expect("queue mutex poisoned");
            insert_test_job(&mut jobs, "job-1", ExtractJobStatus::Running, 1);
        }

        {
            let _guard = QuotaReservationGuard::new(
                auth.clone(),
                Arc::clone(&jobs),
                "job-1".to_string(),
                user.linuxdo_id.clone(),
            );
        }

        let user = auth_user(&auth, &user.linuxdo_id);
        assert_eq!(user.pending_uses, 0);
        assert_eq!(user.remaining_uses, DEFAULT_CDK_USES);
        let snapshot = snapshot_from_jobs(&jobs, "job-1").expect("job should remain visible");
        assert_eq!(snapshot.status, ExtractJobStatus::Failed);
        assert!(snapshot
            .error
            .as_deref()
            .expect("interrupted job should include error")
            .contains("已释放"));
    }

    #[tokio::test]
    async fn api_extract_uses_default_official_base_url() {
        let response = extract_input_for_api(
            ExtractApiInput {
                access_token: "eyJhbGciOiJub25lIn0.eyJlbWFpbCI6ImpAZXhhbXBsZS5jb20ifQ.sig"
                    .to_string(),
                link_type: None,
            },
            String::new(),
        );

        assert!(response.base_url.is_empty());
    }

    #[test]
    fn queue_config_defaults_to_100_workers_and_1000_capacity() {
        let config = QueueConfig::default();

        assert_eq!(config.worker_count, 100);
        assert_eq!(config.queue_capacity, 1000);
    }

    #[test]
    fn queue_config_reads_json_and_normalizes_zero_values() {
        let config = queue_config_from_json(
            r#"
            {
              "worker_count": 12,
              "queue_capacity": 345
            }
            "#,
        )
        .expect("queue config JSON should parse");
        assert_eq!(config.worker_count, 12);
        assert_eq!(config.queue_capacity, 345);

        let config = queue_config_from_json(
            r#"
            {
              "worker_count": 0,
              "queue_capacity": 0
            }
            "#,
        )
        .expect("queue config JSON should parse");
        assert_eq!(config.worker_count, 1);
        assert_eq!(config.queue_capacity, 1);
    }

    #[test]
    fn queue_config_finished_retention_matches_workers_plus_waiting_capacity() {
        assert_eq!(QueueConfig::default().finished_job_retained(), 1100);
        assert_eq!(
            QueueConfig {
                worker_count: 2,
                queue_capacity: 3,
            }
            .finished_job_retained(),
            MIN_FINISHED_JOB_RETAINED
        );
    }

    #[test]
    fn prune_finished_jobs_keeps_finished_result_when_backlog_is_large() {
        let jobs = Arc::new(StdMutex::new(BTreeMap::<String, ExtractJob>::new()));
        {
            let mut jobs = jobs.lock().expect("queue mutex poisoned");
            for order in 1..=100 {
                insert_test_job(
                    &mut jobs,
                    &format!("queued-{order}"),
                    ExtractJobStatus::Queued,
                    order,
                );
            }
            insert_test_job(&mut jobs, "completed", ExtractJobStatus::Completed, 101);
        }

        prune_finished_jobs(&jobs, MIN_FINISHED_JOB_RETAINED);

        let jobs = jobs.lock().expect("queue mutex poisoned");
        assert!(jobs.contains_key("completed"));
        assert_eq!(jobs.len(), 101);
    }

    #[test]
    fn prune_finished_jobs_removes_only_oldest_excess_finished_jobs() {
        let jobs = Arc::new(StdMutex::new(BTreeMap::<String, ExtractJob>::new()));
        {
            let mut jobs = jobs.lock().expect("queue mutex poisoned");
            for order in 1..=5 {
                insert_test_job(
                    &mut jobs,
                    &format!("finished-{order}"),
                    ExtractJobStatus::Completed,
                    order,
                );
            }
            insert_test_job(&mut jobs, "queued", ExtractJobStatus::Queued, 6);
            insert_test_job(&mut jobs, "running", ExtractJobStatus::Running, 7);
        }

        prune_finished_jobs(&jobs, 3);

        let jobs = jobs.lock().expect("queue mutex poisoned");
        assert!(!jobs.contains_key("finished-1"));
        assert!(!jobs.contains_key("finished-2"));
        assert!(jobs.contains_key("finished-3"));
        assert!(jobs.contains_key("finished-4"));
        assert!(jobs.contains_key("finished-5"));
        assert!(jobs.contains_key("queued"));
        assert!(jobs.contains_key("running"));
    }

    #[test]
    fn queue_config_missing_file_writes_default_config() {
        let temp_dir = tempfile::tempdir().expect("temp dir should be created");
        let config_path = temp_dir.path().join("queue-config.json");

        let config = configured_queue_config_from_path(&config_path);

        assert_eq!(config, QueueConfig::default());
        let written = fs::read_to_string(config_path).expect("default config should be written");
        assert!(written.contains("\"worker_count\": 100"));
        assert!(written.contains("\"queue_capacity\": 1000"));
    }

    #[test]
    fn queue_config_file_override_is_loaded() {
        let temp_dir = tempfile::tempdir().expect("temp dir should be created");
        let config_path = temp_dir.path().join("queue-config.json");
        fs::write(
            &config_path,
            r#"
            {
              "worker_count": 7,
              "queue_capacity": 11
            }
            "#,
        )
        .expect("override config should be written");

        let config = configured_queue_config_from_path(&config_path);

        assert_eq!(config.worker_count, 7);
        assert_eq!(config.queue_capacity, 11);
    }

    fn insert_test_job(
        jobs: &mut BTreeMap<String, ExtractJob>,
        job_id: &str,
        status: ExtractJobStatus,
        order: u64,
    ) {
        jobs.insert(
            job_id.to_string(),
            ExtractJob {
                status,
                order,
                steps: Vec::new(),
                output: None,
                error: None,
            },
        );
    }

    #[cfg(feature = "postgres-integration-tests")]
    fn login_test_user(state: &AppState, linuxdo_id: &str, remaining_uses: usize) -> HeaderMap {
        let (session, user) = state
            .auth
            .login_linuxdo_user(test_linuxdo_user(linuxdo_id))
            .expect("test login should succeed");
        {
            let mut data = state.auth.data.lock().expect("auth store mutex poisoned");
            let record = data
                .users
                .get_mut(&user.linuxdo_id)
                .expect("test user should exist");
            record.remaining_uses = remaining_uses;
            record.pending_uses = 0;
        }
        let mut headers = HeaderMap::new();
        headers.insert(
            header::COOKIE,
            HeaderValue::from_str(&format!("{SESSION_COOKIE_NAME}={session}"))
                .expect("test cookie should be valid"),
        );
        headers
    }

    #[cfg(feature = "postgres-integration-tests")]
    fn test_linuxdo_user(linuxdo_id: &str) -> LinuxDoUserInfo {
        LinuxDoUserInfo {
            id: Value::String(linuxdo_id.to_string()),
            username: format!("user-{linuxdo_id}"),
            name: format!("User {linuxdo_id}"),
            active: true,
            trust_level: 1,
            silenced: false,
        }
    }

    #[cfg(feature = "postgres-integration-tests")]
    fn auth_user(auth: &AuthStore, linuxdo_id: &str) -> AuthUserSnapshot {
        let data = auth.data.lock().expect("auth store mutex poisoned");
        data.users
            .get(linuxdo_id)
            .expect("auth user should exist")
            .snapshot()
    }
}

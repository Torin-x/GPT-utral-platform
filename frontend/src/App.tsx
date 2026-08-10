import {
  BrowserRouter,
  Navigate,
  NavLink,
  Route,
  Routes,
  useLocation,
  useNavigate,
} from "react-router-dom";
import { useEffect, useState } from "react";
import { getPlatforms } from "@/lib/app-data";
import { getAuthToken, setAuthToken, API, cn } from "@/lib/utils";
import { I18nProvider, useI18n } from "@/lib/i18n-context";
import type { TranslationKey } from "@/lib/i18n";
import {
  FALLBACK_WORKBENCHES,
  DIRECT_CARD_WORKBENCH,
  getWorkbenchManifests,
  type WorkbenchManifest,
} from "@/lib/workbenches";
import Dashboard from "@/pages/Dashboard";
import Accounts from "@/pages/Accounts";
import AccountTools from "@/pages/AccountTools";
import SmsPoolBlacklist from "@/pages/SmsPoolBlacklist";
import Workbench from "@/pages/Workbench";
import DirectCardWorkbench from "@/pages/DirectCardWorkbench";
import Proxies from "@/pages/Proxies";
import SettingsPage from "@/pages/SettingsPage";
import TaskHistory from "@/pages/TaskHistory";
import CtfGptPlus from "@/pages/CtfGptPlus";
import GoPayGptPlus from "@/pages/GoPayGptPlus";
import PlusManager from "@/pages/PlusManager";
import UpdateBanner from "@/components/UpdateBanner";
import {
  ChevronRight,
  History,
  LayoutDashboard,
  Moon,
  Settings as SettingsIcon,
  Sun,
  Monitor,
  Languages,
  Users,
  PanelLeftClose,
  PanelLeft,
  Sparkles,
  Link2,
  UserRoundPlus,
  WalletCards,
  Archive,
  CreditCard,
  ListFilter,
  MailPlus,
  Wrench,
  type LucideIcon,
} from "lucide-react";

/* ------------------------------------------------------------------ */
/*  Sidebar                                                            */
/* ------------------------------------------------------------------ */

type NavItem = {
  path: string;
  labelKey: TranslationKey;
  icon: LucideIcon;
  exact?: boolean;
};

const DASHBOARD_NAV_ITEM: NavItem = {
  path: "/",
  labelKey: "nav.dashboard",
  icon: LayoutDashboard,
  exact: true,
};

const NAV_ITEMS: NavItem[] = [
  { path: "/ctf-gpt-plus", labelKey: "nav.ctfGptPlus", icon: Sparkles },
  { path: "/gopay-gpt-plus", labelKey: "nav.gopayGptPlus", icon: Sparkles },
  { path: "/plus-manager", labelKey: "nav.plusManager", icon: Sparkles },
  { path: "/history", labelKey: "nav.tasks", icon: History },
];

function Sidebar({
  theme,
  toggleTheme,
  collapsed,
  setCollapsed,
}: {
  theme: string;
  toggleTheme: () => void;
  collapsed: boolean;
  setCollapsed: (v: boolean) => void;
}) {
  const { t, language, toggleLanguage } = useI18n();
  const location = useLocation();
  const navigate = useNavigate();
  const [platforms, setPlatforms] = useState<{ key: string; label: string }[]>(
    [],
  );
  const [workbenches, setWorkbenches] = useState<WorkbenchManifest[]>(
    FALLBACK_WORKBENCHES,
  );
  const [accountsOpen, setAccountsOpen] = useState(
    location.pathname.startsWith("/accounts"),
  );
  const [accountToolsOpen, setAccountToolsOpen] = useState(
    location.pathname.startsWith("/account-tools"),
  );

  useEffect(() => {
    getWorkbenchManifests().then(setWorkbenches);
  }, []);

  useEffect(() => {
    getPlatforms()
      .then((data) =>
        setPlatforms(
          (data || []).map((p) => ({
            key: p.name,
            label: p.display_name,
          })),
        ),
      )
      .catch(() => setPlatforms([]));
  }, []);

  const isAccounts = location.pathname.startsWith("/accounts");
  const isAccountTools = location.pathname.startsWith("/account-tools");
  const isSettings = location.pathname === "/settings";

  const navLinkClass = (active: boolean) =>
    cn(
      "group flex items-center gap-3 rounded-lg px-3 py-2 text-[13px] font-medium transition-colors",
      active
        ? "bg-[var(--accent-soft)] text-[var(--text-primary)]"
        : "text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)]",
      collapsed && "justify-center px-0",
    );

  const iconClass = (active: boolean) =>
    cn(
      "h-[18px] w-[18px] shrink-0",
      active
        ? "text-[var(--accent)]"
        : "text-[var(--text-muted)] group-hover:text-[var(--text-secondary)]",
    );

  return (
    <aside
      className={cn(
        "flex h-screen flex-col border-r border-[var(--border)] bg-[var(--bg-surface)] transition-[width] duration-200",
        collapsed ? "w-16" : "w-[220px]",
      )}
    >
      {/* Header */}
      <div
        className={cn(
          "flex h-12 shrink-0 items-center border-b border-[var(--border)] px-3",
          collapsed && "justify-center",
        )}
      >
        {!collapsed && (
          <div className="flex items-center gap-2.5 min-w-0 flex-1">
            <div className="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg bg-[var(--accent)] text-[11px] font-bold text-white">
              A
            </div>
            <span className="truncate text-sm font-semibold text-[var(--text-primary)]">
              aBaiAutoplus
            </span>
          </div>
        )}
        {collapsed && (
          <div className="flex h-7 w-7 items-center justify-center rounded-lg bg-[var(--accent)] text-[11px] font-bold text-white">
            A
          </div>
        )}
      </div>

      {/* Nav */}
      <nav className="flex-1 overflow-y-auto px-2 py-3 space-y-0.5">
        {(() => {
          const { path, labelKey, icon: Icon, exact } = DASHBOARD_NAV_ITEM;
          const active = location.pathname === path;
          const label = t(labelKey);
          return (
            <NavLink
              to={path}
              end={exact}
              className={navLinkClass(active)}
              title={collapsed ? label : undefined}
            >
              <Icon className={iconClass(active)} />
              {!collapsed && <span>{label}</span>}
            </NavLink>
          );
        })()}

        {!collapsed && (
          <div className="px-3 pb-1 pt-3 text-[10px] font-semibold uppercase tracking-[0.16em] text-[var(--text-muted)]">
            {language === "zh-CN" ? "工作台" : "Workbenches"}
          </div>
        )}
        {collapsed && <div className="!my-2 mx-1 border-t border-[var(--border)]" />}
        {workbenches.map((workbench) => {
          const active = location.pathname === workbench.route;
          const Icon =
            workbench.key === "register"
              ? UserRoundPlus
              : workbench.key === "upi" || workbench.key === "kakao" || workbench.key === "gopay" || workbench.key === "ideal" || workbench.key === "gcash" || workbench.key === "paypal"
                ? WalletCards
                : Link2;
          const fallbackTitle =
            workbench.key === "register"
              ? language === "zh-CN" ? "注册" : "Register"
              : workbench.key === "upi"
                ? language === "zh-CN" ? "UPI 提链" : "UPI links"
                : workbench.key === "kakao"
                  ? language === "zh-CN" ? "韩国提链" : "Kakao links"
                  : workbench.key === "gopay"
                    ? language === "zh-CN" ? "GoPay 提链" : "GoPay links"
                  : workbench.key === "ideal"
                    ? language === "zh-CN" ? "iDEAL 提链" : "iDEAL links"
                  : workbench.key === "gcash"
                    ? language === "zh-CN" ? "GCash 提链" : "GCash links"
                  : workbench.key === "paypal"
                  ? language === "zh-CN" ? "PayPal 提链" : "PayPal links"
                : language === "zh-CN" ? "PIX 提链" : "PIX links";
          const label = workbench.title || fallbackTitle;
          return (
            <NavLink
              key={workbench.key}
              to={workbench.route}
              className={navLinkClass(active)}
              title={collapsed ? label : undefined}
            >
              <Icon className={iconClass(active)} />
              {!collapsed && <span className="truncate">{label}</span>}
              {!collapsed && active && (
                <span className="ml-auto h-1.5 w-1.5 rounded-full bg-[var(--accent)]" />
              )}
            </NavLink>
          );
        })}
        {(() => {
          const active = location.pathname === DIRECT_CARD_WORKBENCH.route;
          const label = language === "zh-CN"
            ? DIRECT_CARD_WORKBENCH.titleZh
            : DIRECT_CARD_WORKBENCH.titleEn;
          return (
            <NavLink
              to={DIRECT_CARD_WORKBENCH.route}
              className={navLinkClass(active)}
              title={collapsed ? label : undefined}
            >
              <CreditCard className={iconClass(active)} />
              {!collapsed && <span className="truncate">{label}</span>}
              {!collapsed && active && (
                <span className="ml-auto h-1.5 w-1.5 rounded-full bg-[var(--accent)]" />
              )}
            </NavLink>
          );
        })()}

        {!collapsed && (
          <div className="!my-2 mx-1 border-t border-[var(--border)]" />
        )}

        {NAV_ITEMS.map(({ path, labelKey, icon: Icon, exact }) => {
          const active = exact
            ? location.pathname === path
            : location.pathname.startsWith(path);
          const label = t(labelKey);
          return (
            <NavLink
              key={path}
              to={path}
              end={exact}
              className={navLinkClass(active)}
              title={collapsed ? label : undefined}
            >
              <Icon className={iconClass(active)} />
              {!collapsed && <span>{label}</span>}
            </NavLink>
          );
        })}

        {/* Accounts with sub-items */}
        <div>
          <button
            onClick={() => {
              if (collapsed) {
                navigate("/accounts");
              } else {
                setAccountsOpen(!accountsOpen);
              }
            }}
            className={cn(navLinkClass(isAccounts), "w-full")}
            title={collapsed ? t("nav.accounts") : undefined}
          >
            <Users className={iconClass(isAccounts)} />
            {!collapsed && (
              <>
                <span className="flex-1 text-left">{t("nav.accounts")}</span>
                <ChevronRight
                  className={cn(
                    "h-3 w-3 text-[var(--text-muted)] transition-transform duration-150",
                    accountsOpen && "rotate-90",
                  )}
                />
              </>
            )}
          </button>
          {!collapsed && accountsOpen && (
            <div className="ml-[21px] mt-0.5 space-y-px border-l border-[var(--border)] pl-3">
              {platforms.map((p) => (
                <NavLink
                  key={p.key}
                  to={`/accounts/${p.key}`}
                  className={({ isActive }) =>
                    cn(
                      "block rounded-md px-2.5 py-1.5 text-[13px] transition-colors",
                      isActive
                        ? "text-[var(--text-primary)] font-medium bg-[var(--bg-hover)]"
                        : "text-[var(--text-muted)] hover:text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]",
                    )
                  }
                >
                  {p.label}
                </NavLink>
              ))}
              <NavLink
                to="/accounts/sms-pool"
                className={({ isActive }) =>
                  cn(
                    "block rounded-md px-2.5 py-1.5 text-[13px] transition-colors",
                    isActive
                      ? "text-[var(--text-primary)] font-medium bg-[var(--bg-hover)]"
                      : "text-[var(--text-muted)] hover:text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]",
                  )
                }
              >
                {t("nav.accountsSmsPool")}
              </NavLink>
            </div>
          )}
        </div>

        {/* Account tools as an independent collapsible section */}
        <div>
          <button
            onClick={() => {
              if (collapsed) {
                navigate("/account-tools/filter");
              } else {
                setAccountToolsOpen(!accountToolsOpen);
              }
            }}
            className={cn(navLinkClass(isAccountTools), "w-full")}
            title={collapsed ? (language === "zh-CN" ? "账号工具" : "Account tools") : undefined}
          >
            <Wrench className={iconClass(isAccountTools)} />
            {!collapsed && (
              <>
                <span className="flex-1 text-left">
                  {language === "zh-CN" ? "账号工具" : "Account tools"}
                </span>
                <ChevronRight
                  className={cn(
                    "h-3 w-3 text-[var(--text-muted)] transition-transform duration-150",
                    accountToolsOpen && "rotate-90",
                  )}
                />
              </>
            )}
          </button>
          {!collapsed && accountToolsOpen && (
            <div className="ml-[21px] mt-0.5 space-y-px border-l border-[var(--border)] pl-3">
              {[
                {
                  path: "/account-tools/filter",
                  label: language === "zh-CN" ? "账号筛选" : "Account filters",
                  icon: ListFilter,
                },
                {
                  path: "/account-tools/import",
                  label: language === "zh-CN" ? "邮箱导入" : "Mailbox import",
                  icon: MailPlus,
                },
                {
                  path: "/account-tools/codex",
                  label: language === "zh-CN" ? "Codex 完成库" : "Codex completed",
                  icon: Archive,
                },
              ].map((item) => {
                const ItemIcon = item.icon;
                const active = location.pathname === item.path;
                return (
                  <NavLink
                    key={item.path}
                    to={item.path}
                    className={cn(
                      "flex items-center gap-2 rounded-md px-2.5 py-2 text-[13px] transition-colors",
                      active
                        ? "bg-[var(--accent-soft)] font-medium text-[var(--accent)]"
                        : "text-[var(--text-muted)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-secondary)]",
                    )}
                  >
                    <ItemIcon className="h-3.5 w-3.5 shrink-0" />
                    <span>{item.label}</span>
                  </NavLink>
                );
              })}
            </div>
          )}
        </div>

        {/* Divider */}
        {!collapsed && (
          <div className="!my-2 mx-1 border-t border-[var(--border)]" />
        )}

        {/* Settings with sub-items */}
        <div>
          <button
            onClick={() => {
              if (collapsed) {
                navigate("/settings");
              } else {
                navigate("/settings");
              }
            }}
            className={cn(navLinkClass(isSettings), "w-full")}
            title={collapsed ? t("nav.settings") : undefined}
          >
            <SettingsIcon className={iconClass(isSettings)} />
            {!collapsed && <span>{t("nav.settings")}</span>}
          </button>
          {!collapsed && isSettings && (
            <div className="ml-[21px] mt-0.5 space-y-px border-l border-[var(--border)] pl-3">
              {[
                { label: t("nav.settings.general"), hash: "general" },
                { label: t("nav.settings.register"), hash: "register" },
                { label: t("nav.settings.mailbox"), hash: "mailbox" },
                { label: t("nav.settings.captcha"), hash: "captcha" },
                { label: t("nav.settings.sms"), hash: "sms" },
                { label: t("nav.settings.proxies"), hash: "proxies" },
                { label: t("nav.settings.chatgpt"), hash: "chatgpt" },
                { label: t("nav.settings.bitbrowser"), hash: "bitbrowser" },
                { label: t("nav.settings.advanced"), hash: "advanced" },
                { label: t("nav.settings.about"), hash: "about" },
              ].map((item) => {
                const params = new URLSearchParams(location.search);
                const currentTab = params.get("tab") || "general";
                const active = currentTab === item.hash;
                return (
                  <NavLink
                    key={item.hash}
                    to={`/settings?tab=${item.hash}`}
                    className={cn(
                      "relative block rounded-md px-2.5 py-1.5 text-[13px] transition-colors",
                      active
                        ? "text-[var(--accent)] font-medium bg-[var(--accent-soft)]"
                        : "text-[var(--text-muted)] hover:text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]",
                    )}
                  >
                    {active && (
                      <span className="absolute -left-[13.5px] top-1/2 -translate-y-1/2 h-4 w-[2px] rounded-full bg-[var(--accent)]" />
                    )}
                    {item.label}
                  </NavLink>
                );
              })}
            </div>
          )}
        </div>
      </nav>

      {/* Footer */}
      <div className="shrink-0 border-t border-[var(--border)] px-2 py-1.5 flex items-center gap-1">
        <button
          onClick={toggleTheme}
          className={cn(
            "flex items-center justify-center rounded-md p-2 text-[var(--text-muted)] transition-colors hover:bg-[var(--bg-hover)] hover:text-[var(--text-secondary)]",
          )}
          title={
            theme === "light"
              ? t("sidebar.theme.toDark")
              : theme === "dark"
                ? t("sidebar.theme.toLight")
                : t("sidebar.theme.followSystem")
          }
        >
          {theme === "light" ? (
            <Moon className="h-4 w-4" />
          ) : theme === "system" ? (
            <Monitor className="h-4 w-4" />
          ) : (
            <Sun className="h-4 w-4" />
          )}
        </button>
        {!collapsed && (
          <span className="flex-1 text-[12px] text-[var(--text-muted)]">
            {theme === "light"
              ? t("sidebar.theme.light")
              : theme === "dark"
                ? t("sidebar.theme.dark")
                : t("sidebar.theme.system")}
          </span>
        )}
        <button
          onClick={toggleLanguage}
          className="flex items-center justify-center rounded-md p-2 text-[var(--text-muted)] transition-colors hover:bg-[var(--bg-hover)] hover:text-[var(--text-secondary)]"
          title={t("sidebar.languageToggle")}
        >
          <Languages className="h-4 w-4" />
        </button>
        <button
          onClick={() => setCollapsed(!collapsed)}
          className="flex items-center justify-center rounded-md p-2 text-[var(--text-muted)] transition-colors hover:bg-[var(--bg-hover)] hover:text-[var(--text-secondary)]"
          title={collapsed ? t("sidebar.expand") : t("sidebar.collapse")}
        >
          {collapsed ? (
            <PanelLeft className="h-4 w-4" />
          ) : (
            <PanelLeftClose className="h-4 w-4" />
          )}
        </button>
      </div>
    </aside>
  );
}

/* ------------------------------------------------------------------ */
/*  Shell                                                              */
/* ------------------------------------------------------------------ */

function Shell({
  theme,
  setTheme,
  toggleTheme,
}: {
  theme: string;
  setTheme: (t: string) => void;
  toggleTheme: () => void;
}) {
  const location = useLocation();
  const [collapsed, setCollapsed] = useState(
    () => localStorage.getItem("sidebar-collapsed") === "true",
  );
  const [compactViewport, setCompactViewport] = useState(
    () => window.matchMedia("(max-width: 767px)").matches,
  );

  useEffect(() => {
    localStorage.setItem("sidebar-collapsed", String(collapsed));
  }, [collapsed]);

  useEffect(() => {
    const media = window.matchMedia("(max-width: 767px)");
    const update = () => setCompactViewport(media.matches);
    media.addEventListener("change", update);
    return () => media.removeEventListener("change", update);
  }, []);

  const isWorkbench = location.pathname.startsWith("/workbench/");
  const isUpiWorkbench = location.pathname === "/workbench/upi";
  const isWideDirectory = location.pathname.startsWith("/account-tools/");

  return (
    <div className="flex h-screen overflow-hidden bg-[var(--bg-base)]">
      <Sidebar
        theme={theme}
        toggleTheme={toggleTheme}
        collapsed={collapsed || compactViewport}
        setCollapsed={setCollapsed}
      />
      <main className={cn("min-w-0 flex-1 overflow-y-auto", isUpiWorkbench && "[overflow-anchor:none]")}>
        <div
          className={cn(
            "mx-auto px-4 py-4 sm:px-6 lg:px-8",
            isWorkbench ? "max-w-[1460px]" : isWideDirectory ? "max-w-[1720px]" : "max-w-6xl py-6",
          )}
        >
          <UpdateBanner />
          <Routes>
            <Route path="/" element={<Dashboard />} />
            <Route path="/accounts" element={<Accounts />} />
            <Route path="/accounts/sms-pool" element={<SmsPoolBlacklist />} />
            <Route path="/accounts/:platform" element={<Accounts />} />
            <Route
              path="/account-tools"
              element={<Navigate to="/account-tools/filter" replace />}
            />
            <Route
              path="/account-tools/filter"
              element={<AccountTools mode="filter" />}
            />
            <Route
              path="/account-tools/import"
              element={<AccountTools mode="import" />}
            />
            <Route
              path="/account-tools/codex"
              element={<AccountTools mode="codex" />}
            />
            <Route
              path="/register"
              element={<Navigate to="/workbench/register" replace />}
            />
            <Route
              path="/workbench/register"
              element={<Workbench key="register" moduleKey="register" />}
            />
            <Route
              path="/workbench/pix"
              element={<Workbench key="pix" moduleKey="pix" />}
            />
            <Route
              path="/workbench/upi"
              element={<Workbench key="upi" moduleKey="upi" />}
            />
            <Route
              path="/workbench/kakao"
              element={<Workbench key="kakao" moduleKey="kakao" />}
            />
            <Route
              path="/workbench/gopay"
              element={<Workbench key="gopay" moduleKey="gopay" />}
            />
            <Route
              path="/workbench/direct-card"
              element={<DirectCardWorkbench />}
            />
            <Route
              path="/workbench/ideal"
              element={<Workbench key="ideal" moduleKey="ideal" />}
            />
            <Route
              path="/workbench/gcash"
              element={<Workbench key="gcash" moduleKey="gcash" />}
            />
            <Route
              path="/workbench/paypal"
              element={<Workbench key="paypal" moduleKey="paypal" />}
            />
            <Route path="/ctf-gpt-plus" element={<CtfGptPlus />} />
            <Route path="/gopay-gpt-plus" element={<GoPayGptPlus />} />
            <Route
              path="/gopay-link-extractor"
              element={<Navigate to="/workbench/gopay" replace />}
            />
            <Route path="/plus-manager" element={<PlusManager />} />
            <Route path="/history" element={<TaskHistory />} />
            <Route path="/proxies" element={<Proxies />} />
            <Route
              path="/settings"
              element={<SettingsPage theme={theme} setTheme={setTheme} />}
            />
          </Routes>
        </div>
      </main>
    </div>
  );
}

/* ------------------------------------------------------------------ */
/*  Login                                                              */
/* ------------------------------------------------------------------ */

function LoginScreen({ onLogin }: { onLogin: (token: string) => void }) {
  const { t } = useI18n();
  const [pw, setPw] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setLoading(true);
    setError("");
    try {
      const res = await fetch(API + "/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password: pw }),
      });
      const data = await res.json();
      if (data.ok) {
        setAuthToken(data.token || "");
        onLogin(data.token || "");
      } else {
        setError(data.error || t("login.passwordError"));
      }
    } catch {
      setError(t("login.requestFailed"));
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="flex h-screen items-center justify-center bg-[var(--bg-base)]">
      <form
        onSubmit={submit}
        className="w-80 space-y-4 rounded-xl border border-[var(--border)] bg-[var(--bg-card)] p-6"
      >
        <div className="flex items-center gap-2.5">
          <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-[var(--accent)] text-sm font-bold text-white">
            A
          </div>
          <h1 className="text-base font-semibold text-[var(--text-primary)]">
            aBaiAutoplus
          </h1>
        </div>
        <p className="text-sm text-[var(--text-muted)]">{t("login.prompt")}</p>
        <input
          type="password"
          value={pw}
          onChange={(e) => setPw(e.target.value)}
          placeholder={t("login.passwordPlaceholder")}
          autoFocus
          className="control-surface w-full"
        />
        {error && <p className="text-xs text-red-500">{error}</p>}
        <button
          type="submit"
          disabled={loading || !pw}
          className="w-full rounded-lg bg-[var(--accent)] px-4 py-2.5 text-sm font-medium text-white transition-colors hover:bg-[var(--accent-hover)] disabled:opacity-50"
        >
          {loading ? t("login.checking") : t("login.submit")}
        </button>
      </form>
    </div>
  );
}

/* ------------------------------------------------------------------ */
/*  App root                                                           */
/* ------------------------------------------------------------------ */

function AppContent() {
  const { t } = useI18n();
  const [theme, setTheme] = useState(
    () => localStorage.getItem("theme") || "dark",
  );
  const [authState, setAuthState] = useState<
    "loading" | "open" | "locked" | "authed"
  >("loading");

  useEffect(() => {
    const applyTheme = () => {
      let effective = theme;
      if (theme === "system") {
        effective = window.matchMedia("(prefers-color-scheme: light)").matches
          ? "light"
          : "dark";
      }
      document.documentElement.classList.toggle("light", effective === "light");
    };
    applyTheme();
    localStorage.setItem("theme", theme);
    const mq = window.matchMedia("(prefers-color-scheme: light)");
    const handler = () => {
      if (theme === "system") applyTheme();
    };
    mq.addEventListener("change", handler);
    return () => mq.removeEventListener("change", handler);
  }, [theme]);

  useEffect(() => {
    fetch(API + "/auth/check")
      .then((r) => r.json())
      .then((data) => {
        if (!data.required) setAuthState("open");
        else if (getAuthToken()) setAuthState("authed");
        else setAuthState("locked");
      })
      .catch(() => setAuthState("open"));
  }, []);

  const toggleTheme = () =>
    setTheme((c) =>
      c === "dark" ? "light" : c === "light" ? "system" : "dark",
    );

  if (authState === "loading") {
    return (
      <div className="flex h-screen items-center justify-center bg-[var(--bg-base)] text-[var(--text-muted)] text-sm">
        {t("app.loading")}
      </div>
    );
  }
  if (authState === "locked") {
    return <LoginScreen onLogin={() => setAuthState("authed")} />;
  }

  return (
    <BrowserRouter>
      <Shell theme={theme} setTheme={setTheme} toggleTheme={toggleTheme} />
    </BrowserRouter>
  );
}

export default function App() {
  return (
    <I18nProvider>
      <AppContent />
    </I18nProvider>
  );
}

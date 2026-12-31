import { tr } from "../i18n/index.ts";
import { useEffect, useRef, useState } from "react";
import {
  ArrowUpRight,
  Check,
  ChevronDown,
  Copy,
  KeyRound,
  Loader2,
  RefreshCw,
} from "lucide-react";
import "../styles/connections.css";

export type Service = "agy" | "codex" | "copilot" | "deepseek";
type State = {
  status: "not_installed" | "ready" | "logged_out" | "unconfigured" | "unavailable";
  pending?: boolean;
  probing?: boolean;
  requires_native_cli?: boolean;
  masked_key?: string;
  saved?: boolean;
  command?: string;
  notice?: string;
  shares_key_with?: string | null;
};
type Auth = Record<Service, State> & { dsh?: State };
type CodeSession = { auth_url: string; session_id: string };
export type AccountAPI = (
  path: string,
  options?: RequestInit,
) => Promise<Response>;
export type Connections = {
  auth?: Auth;
  checking: boolean;
  error: string;
  check: (refresh?: boolean) => Promise<void>;
  send: (path: string, body?: object) => Promise<State & Partial<CodeSession>>;
};

function needsPoll(auth?: Auth) {
  return auth?.agy.pending || auth?.codex.pending || auth?.copilot?.pending || auth?.copilot?.probing;
}

export function useConnections(
  api: AccountAPI,
  refresh: () => Promise<void>,
  enabled: boolean,
): Connections {
  const [auth, setAuth] = useState<Auth>();
  const [error, setError] = useState(false);
  const [checking, setChecking] = useState(false);
  const sequence = useRef(0);
  const check = async (force = false) => {
    const n = ++sequence.current;
    setChecking(true);
    setError(false);
    try {
      const state: Auth = await (await api(force ? "providers/auth?refresh=1" : "providers/auth")).json();
      if (n !== sequence.current) return;
      setAuth(state);
      if (!needsPoll(state)) await refresh();
    } catch {
      if (n === sequence.current) setError(true);
    } finally {
      if (n === sequence.current) setChecking(false);
    }
  };
  const send = async (path: string, body?: object) => {
    const response = await api(
      "providers/" + path,
      body
        ? {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body),
          }
        : { method: "DELETE" },
    );
    const data = await response.json();
    if (path === "deepseek/key") {
      // Binding already validated the balance. Avoid a duplicate auth probe.
      sequence.current++;
      setChecking(false);
      setAuth((prev) => prev && { ...prev, deepseek: data });
    }
    void check();
    return data;
  };
  const latest = useRef(check);
  latest.current = check;
  useEffect(() => {
    if (!enabled) return;
    void latest.current();
    return () => {
      sequence.current++;
      setAuth(undefined);
      setError(false);
    };
  }, [enabled]);
  useEffect(() => {
    if (!enabled || checking || error || !needsPoll(auth)) return;
    const timer = setTimeout(() => void latest.current(), 4000);
    return () => clearTimeout(timer);
  }, [auth, checking, error, enabled]);
  return { auth, checking, error: error ? tr("暂时无法检测账号，请重试。") : "", check, send };
}

export function Badge({ state }: { state?: State }) {
  const label = state?.pending
    ? tr("等待授权")
    : !state || state.probing
      ? tr("检测中")
      : state.status === "ready"
        ? tr("已就绪")
        : state.status === "logged_out"
          ? tr("待登录")
          : state.status === "unconfigured"
            ? tr("待绑定密钥")
            : state.status === "unavailable"
              ? tr("环境不满足")
              : tr("未安装应用");
  return (
    <span
      className={
        "auth-badge " + (state?.pending ? "pending" : state?.probing ? "" : state?.status || "")
      }
    >
      <i />
      {label}
    </span>
  );
}

function SecretForm({
  label,
  button,
  busy,
  submit,
}: {
  label: string;
  button: string;
  busy: boolean;
  submit: (value: string) => void;
}) {
  return (
    <form
      className="secret-form"
      autoComplete="off"
      onSubmit={(e) => {
        e.preventDefault();
        const field = e.currentTarget.querySelector("input")!;
        const secret = field.value.trim();
        field.value = "";
        if (secret) submit(secret);
      }}
    >
      <input
        type="password"
        required
        autoComplete="new-password"
        autoCapitalize="none"
        spellCheck={false}
        maxLength={2048}
        aria-label={label}
        placeholder={label}
      />
      <button className="primary" disabled={busy}>
        {busy ? <Loader2 className="spin" /> : <KeyRound />}
        {button}
      </button>
    </form>
  );
}

export function Connection({
  service,
  accounts,
}: {
  service: Service;
  accounts: Connections;
}) {
  const state = accounts.auth?.[service];
  const [busy, setBusy] = useState(false);
  const [expanded, expand] = useState(false);
  const [manual, setManual] = useState<CodeSession>();
  const [message, say] = useState("");
  const [error, fail] = useState("");
  const [copied, copy] = useState(false);
  const [confirm, setConfirm] = useState(false);
  const ds = service === "deepseek";
  const agy = service === "agy";
  const copilot = service === "copilot";
  const ready = state?.status === "ready";
  const visible = !ready || expanded || state?.pending;
  useEffect(() => {
    if (state && !state.pending && !accounts.checking) setManual(undefined);
  }, [state, accounts.checking]);
  if (!state || state.probing) return null;
  const blockedLauncher = copilot && state.requires_native_cli;
  async function submit(
    mode: "browser" | "api_key" | "code" | "remove",
    secret?: string,
  ) {
    setBusy(true);
    say("");
    fail("");
    setConfirm(false);
    try {
      const data = await accounts.send(
        ds ? "deepseek/key" : service + "/login",
        ds
          ? mode === "remove"
            ? undefined
            : { api_key: secret }
          : {
              mode,
              ...(mode === "api_key"
                ? { api_key: secret }
                : secret
                  ? { code: secret, session_id: manual?.session_id }
                  : {}),
            },
      );
      if (data.auth_url && data.session_id) {
        setManual({ auth_url: data.auth_url, session_id: data.session_id });
        return;
      }
      setManual(undefined);
      if (ds)
        say(
          mode === "remove"
            ? data.masked_key
              ? tr("本机密钥已移除，正在使用系统提供的密钥。")
              : tr("本机密钥已解绑。")
            : tr("验证通过，密钥已生效。"),
        );
      else if (!data.pending)
        say(
          data.status === "ready"
            ? tr("登录成功，正在刷新额度。")
            : tr("请重新检测登录状态。"),
        );
      expand(false);
    } catch (e) {
      fail(tr("连接失败，请稍后重试。"));
      if (mode === "code" && secret) {
        setManual(undefined);
        void accounts.check();
      }
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="connection">
      {ready && !state.pending && (
        <button
          type="button"
          className="auth-disclosure"
          aria-expanded={expanded}
          onClick={() => {
            expand(!expanded);
            setConfirm(false);
          }}
        >
          {tr("账号与密钥")} {state.masked_key}
          <ChevronDown />
        </button>
      )}
      {state.notice && !copilot && <p>{state.notice}</p>}
      {copilot && state.status === "unavailable" && !blockedLauncher && (
        <p>{tr("暂时无法检测 Copilot，请检查安装和登录状态。")}</p>
      )}
      {visible &&
        (blockedLauncher ? (
          <p>{tr("无法安全启动此 Windows 脚本。请安装官方 @github/copilot，或将 [runtimes.copilot] 的 bin 设为原生 copilot.exe 路径。")}</p>
        ) : state.status === "not_installed" ? (
          <p>
            {copilot
              ? tr("请在 Neko 所在设备安装 @github/copilot，然后重新检测。")
              : tr("请在 Neko 所在设备安装 {0}，然后重新启动 Neko。", service)}
          </p>
        ) : ds ? (
          <>
            <p>
              {tr("绑定密钥即可使用云端对话并查看余额。")}
              <a
                href="https://platform.deepseek.com/api_keys"
                target="_blank"
                rel="noreferrer"
              >
                {tr("获取密钥")} <ArrowUpRight />
              </a>
            </p>
            {state.masked_key && (
              <small>
                {state.masked_key} ·{" "}
                {state.saved ? tr("保存在本机") : tr("由系统提供")}
              </small>
            )}
            <SecretForm
              label={tr("{0} 服务密钥", "DeepSeek")}
              busy={busy}
              submit={(key) => submit("api_key", key)}
              button={state.masked_key ? tr("验证并更换") : tr("验证并绑定")}
            />
            {state.saved && (
              <div className="row">
                <button
                  className="danger-btn"
                  disabled={busy}
                  onClick={() =>
                    confirm ? submit("remove") : setConfirm(true)
                  }
                >
                  {confirm ? tr("确认解绑本机密钥") : tr("解绑")}
                </button>
                {confirm && (
                  <button onClick={() => setConfirm(false)}>{tr("取消")}</button>
                )}
              </div>
            )}
          </>
        ) : (
          <>
            {copilot && (
              <p>{tr("Neko 使用独立的 Copilot 账号目录，不会导入个人登录信息。本机有浏览器时可直接登录。")}</p>
            )}
            {manual ? (
              <>
                <p>
                  <a href={manual.auth_url} target="_blank" rel="noreferrer">
                    {tr("打开授权链接")} <ArrowUpRight />
                  </a>
                  {tr("，完成后粘贴授权码。")}
                </p>
                <SecretForm
                  label={tr("AGY 授权码")}
                  button={tr("完成授权")}
                  busy={busy}
                  submit={(value) => submit("code", value)}
                />
              </>
            ) : state.pending ? (
              <p>{tr("请在服务器的浏览器里完成登录。三分钟内自动检测。")}</p>
            ) : (
              <>
                <button
                  className="primary"
                  disabled={busy}
                  onClick={() => submit("browser")}
                >
                  {busy ? <Loader2 className="spin" /> : <ArrowUpRight />}
                  {agy || copilot ? tr("本机打开浏览器登录") : tr("本机拉起账号登录")}
                </button>
                {agy ? (
                  <button
                    className="pill"
                    disabled={busy}
                    onClick={() => submit("code")}
                  >
                    {tr("免浏览器授权")}
                  </button>
                ) : service === "codex" ? (
                  <details>
                    <summary>{tr("使用 OpenAI 密钥绑定")}</summary>
                    <p>{tr("密钥将由本机的 Codex 安全保存。")}</p>
                    <SecretForm
                      label={tr("{0} 服务密钥", "OpenAI")}
                      button={tr("绑定")}
                      busy={busy}
                      submit={(value) => submit("api_key", value)}
                    />
                  </details>
                ) : null}
              </>
            )}
            {copilot && (
              <>
                <p>{tr("远程使用时，在 Neko 所在设备的终端运行下方命令，再在浏览器中输入设备码。")}</p>
                <p>{tr("无人值守时，为 Neko 服务设置 COPILOT_GITHUB_TOKEN、GH_TOKEN 或 GITHUB_TOKEN，然后重启服务。")}</p>
              </>
            )}
            <div className="row">
              <code>{state.command}</code>
              <button
                title={tr("复制登录命令")}
                onClick={async () => {
                  try {
                    await navigator.clipboard.writeText(state.command!);
                    copy(true);
                    setTimeout(() => copy(false), 1800);
                  } catch {
                    fail(tr("请手动复制左侧命令。"));
                  }
                }}
              >
                {copied ? <Check /> : <Copy />}
                {copied ? tr("已复制") : tr("复制")}
              </button>
            </div>
          </>
        ))}
      {visible && (
        <button
          className="auth-check"
          disabled={busy || accounts.checking}
          onClick={() => {
            say("");
            fail("");
            void accounts.check(true);
          }}
        >
          <RefreshCw className={accounts.checking ? "spin" : ""} />
          {state.pending ? tr("已完成登录，重新检测") : tr("重新检测")}
        </button>
      )}
      <div aria-live="polite">
        {error ? (
          <p className="danger-btn">{error}</p>
        ) : (
          message && <p className="success">{message}</p>
        )}
      </div>
    </div>
  );
}

export function DshConnection({ accounts }: { accounts: Connections }) {
  const state = accounts.auth?.dsh;
  return (
    <div className="connection">
      {state?.notice && <p>{state.notice}</p>}
      {state?.status === "unconfigured" && (
        <button className="ghost" onClick={() => {
          const key = document.querySelector<HTMLElement>("[data-deepseek-connection] button");
          key?.scrollIntoView({ block: "nearest" });
          key?.focus();
        }}>{tr("前往 DeepSeek 连接")}</button>
      )}
      <button className="ghost" onClick={() => void accounts.check(true)} disabled={accounts.checking}>
        <RefreshCw className={accounts.checking ? "spin" : undefined} />
        {tr("重新检测")}
      </button>
    </div>
  );
}

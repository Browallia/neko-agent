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

export type Service = "agy" | "codex" | "deepseek";
type State = {
  status: "not_installed" | "ready" | "logged_out" | "unconfigured" | "unavailable";
  pending?: boolean;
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
  check: () => Promise<void>;
  send: (path: string, body?: object) => Promise<State & Partial<CodeSession>>;
};

export function useConnections(
  api: AccountAPI,
  refresh: () => Promise<void>,
  enabled: boolean,
): Connections {
  const [auth, setAuth] = useState<Auth>();
  const [error, setError] = useState("");
  const [checking, setChecking] = useState(false);
  const sequence = useRef(0);
  const check = async () => {
    const n = ++sequence.current;
    setChecking(true);
    setError("");
    try {
      const state = await (await api("providers/auth")).json();
      if (n !== sequence.current) return;
      setAuth(state);
      if (!state.agy.pending && !state.codex.pending) await refresh();
    } catch {
      if (n === sequence.current) setError("暂时无法检测账号，请重试。");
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
      void check();
    } else {
      void check();
    }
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
      setError("");
    };
  }, [enabled]);
  useEffect(() => {
    if (
      !enabled ||
      checking ||
      error ||
      !(auth?.agy.pending || auth?.codex.pending)
    )
      return;
    const timer = setTimeout(() => void latest.current(), 4000);
    return () => clearTimeout(timer);
  }, [auth, checking, error, enabled]);
  return { auth, checking, error, check, send };
}

export function Badge({ state }: { state?: State }) {
  const label = state?.pending
    ? "等待授权"
    : state?.status === "ready"
      ? "已就绪"
      : state?.status === "logged_out"
        ? "待登录"
        : state?.status === "unconfigured"
          ? "待绑定 API Key"
          : state?.status === "unavailable"
            ? "环境不满足"
            : state
            ? "未安装 CLI"
            : "检测中";
  return (
    <span
      className={
        "auth-badge " + (state?.pending ? "pending" : state?.status || "")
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
  const ready = state?.status === "ready";
  const visible = !ready || expanded || state?.pending;
  useEffect(() => {
    if (state && !state.pending && !accounts.checking) setManual(undefined);
  }, [state, accounts.checking]);
  if (!state) return null;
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
              ? "本机密钥已移除，正在使用环境变量。"
              : "本机密钥已解绑。"
            : "验证通过，密钥已生效。",
        );
      else if (!data.pending)
        say(
          data.status === "ready"
            ? "登录成功，正在刷新额度。"
            : "请重新检测登录状态。",
        );
      expand(false);
    } catch (e) {
      fail(e instanceof Error ? e.message : "连接失败，请稍后重试。");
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
          账号与密钥 {state.masked_key}
          <ChevronDown />
        </button>
      )}
      {state.notice && <p>{state.notice}</p>}
      {visible &&
        (state.status === "not_installed" ? (
          <p>
            请在服务器上安装 <code>{service}</code>{" "}
            CLI，确认命令可用后重启服务。
          </p>
        ) : ds ? (
          <>
            <p>
              绑定 API Key 启用云端对话与余额展示。
              <a
                href="https://platform.deepseek.com/api_keys"
                target="_blank"
                rel="noreferrer"
              >
                获取 API Key <ArrowUpRight />
              </a>
            </p>
            {state.masked_key && (
              <small>
                {state.masked_key} ·{" "}
                {state.saved ? "保存在本机" : "来自环境变量"}
              </small>
            )}
            <SecretForm
              label="DeepSeek API Key"
              busy={busy}
              submit={(key) => submit("api_key", key)}
              button={state.masked_key ? "验证并更换" : "验证并绑定"}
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
                  {confirm ? "确认解绑本机密钥" : "解绑"}
                </button>
                {confirm && (
                  <button onClick={() => setConfirm(false)}>取消</button>
                )}
              </div>
            )}
          </>
        ) : (
          <>
            {manual ? (
              <>
                <p>
                  <a href={manual.auth_url} target="_blank" rel="noreferrer">
                    打开授权链接 <ArrowUpRight />
                  </a>
                  ，完成后粘贴授权码。
                </p>
                <SecretForm
                  label="AGY 授权码"
                  button="完成授权"
                  busy={busy}
                  submit={(value) => submit("code", value)}
                />
              </>
            ) : state.pending ? (
              <p>请在服务器的浏览器里完成登录。三分钟内自动检测。</p>
            ) : (
              <>
                <button
                  className="primary"
                  disabled={busy}
                  onClick={() => submit("browser")}
                >
                  {busy ? <Loader2 className="spin" /> : <ArrowUpRight />}
                  {agy ? "本机打开浏览器登录" : "本机拉起账号登录"}
                </button>
                {agy ? (
                  <button
                    className="pill"
                    disabled={busy}
                    onClick={() => submit("code")}
                  >
                    免浏览器授权
                  </button>
                ) : (
                  <details>
                    <summary>使用 OpenAI API Key 绑定</summary>
                    <p>API Key 将安全保存至本机 Codex CLI 配置中。</p>
                    <SecretForm
                      label="OpenAI API Key"
                      button="绑定"
                      busy={busy}
                      submit={(value) => submit("api_key", value)}
                    />
                  </details>
                )}
              </>
            )}
            <div className="row">
              <code>{state.command}</code>
              <button
                title="复制登录命令"
                onClick={async () => {
                  try {
                    await navigator.clipboard.writeText(state.command!);
                    copy(true);
                    setTimeout(() => copy(false), 1800);
                  } catch {
                    fail("请手动复制左侧命令。");
                  }
                }}
              >
                {copied ? <Check /> : <Copy />}
                {copied ? "已复制" : "复制"}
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
            void accounts.check();
          }}
        >
          <RefreshCw className={accounts.checking ? "spin" : ""} />
          {state.pending ? "已完成登录，重新检测" : "重新检测"}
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
        }}>前往 DeepSeek 连接</button>
      )}
      <button className="ghost" onClick={() => void accounts.check()} disabled={accounts.checking}>
        <RefreshCw className={accounts.checking ? "spin" : undefined} />
        重新检测
      </button>
    </div>
  );
}

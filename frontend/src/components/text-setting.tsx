import { useRef, useState } from "react";

export function useTextSetting(
  path: "profile" | "behavior",
  api: (path: string, options?: RequestInit) => Promise<Response>,
  notify: (toast: { message: string }) => void,
) {
  const [text, setText] = useState("");
  const [saved, setSaved] = useState<string>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const pending = useRef(false);
  const dirty = saved !== undefined && text !== saved;
  const label = path === "profile" ? "关于我" : "回复风格与习惯";

  async function sync(save: boolean) {
    if (pending.current || save !== dirty) return;
    pending.current = true;
    setBusy(true);
    setError("");
    try {
      const response = await api(
        path,
        save
          ? {
              method: "PUT",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ [path]: text }),
            }
          : undefined,
      );
      const value = (await response.json())[path];
      if (typeof value !== "string") throw Error("返回内容无效");
      setText(value);
      setSaved(value);
      if (save) notify({ message: label + "已保存" });
    } catch (e) {
      setError(label + (save ? "保存失败，" : "加载失败，") + String(e));
    } finally {
      pending.current = false;
      setBusy(false);
    }
  }

  return {
    load: () => sync(false),
    editor: (
      <>
        <textarea
          rows={4}
          className="drawer-textarea"
          aria-label={label}
          placeholder={
            path === "profile"
              ? "记录你的长期偏好、背景或工作习惯…"
              : "例如：- 回复尽量简短直接\n- 不需要主动提醒"
          }
          disabled={busy || saved === undefined}
          value={text}
          onChange={(e) => setText(e.target.value)}
        />
        <div className="row" style={{ marginTop: 8 }}>
          <button
            className="primary"
            disabled={busy || !dirty}
            onClick={() => sync(true)}
          >
            {path === "profile" ? "保存关于我" : "保存回复偏好"}
          </button>
          {busy && <span>{dirty ? "保存中…" : "加载中…"}</span>}
          {error && <span role="alert">{error}</span>}
          {error && !dirty && (
            <button onClick={() => sync(false)}>重新加载</button>
          )}
        </div>
      </>
    ),
  };
}

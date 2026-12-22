import { useEffect, useRef, useState } from "react";
import { WikiDialog } from "./wiki-dialog";
import { wikiRequest, type WikiApi, type WikiSnapshot } from "../../lib/wiki/wiki-types";

export function WikiSnapshotsDialog({ api, onDismiss, onRollback, allowRollback, onPending }: {
  api: WikiApi; onDismiss: () => void; onRollback: (pages: number) => void;
  allowRollback: () => boolean; onPending: (pending: boolean) => void;
}) {
  const [items, setItems] = useState<WikiSnapshot[]>();
  const [selected, select] = useState<WikiSnapshot>();
  const [pending, setPending] = useState(false);
  const busy = useRef(false);
  const [error, setError] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    api("wiki/snapshots?limit=30", { signal: controller.signal })
      .then((response) => response.json())
      .then((data) => { if (!controller.signal.aborted) setItems(data.snapshots); })
      .catch((error: Error) => { if (!controller.signal.aborted) setError(error.message); });
    return () => controller.abort();
  }, [api]);
  async function rollback() {
    if (!selected || busy.current || !allowRollback()) return;
    busy.current = true;
    onPending(true);
    setPending(true);
    setError("");
    try {
      const result = await wikiRequest<{ pages: number }>(api, "wiki/rollback", "POST", { sha: selected.sha });
      onPending(false);
      onRollback(result.pages);
    } catch (error) {
      setError((error as Error).message);
    } finally {
      onPending(false);
      busy.current = false;
      setPending(false);
    }
  }
  return <WikiDialog title={selected ? "确认全库级回滚" : "快照历史"} onDismiss={onDismiss} busy={pending}>
    {error && <p role="alert">{error}</p>}
    {selected ? <>
      <p>将整个 Wiki恢复到快照 <code>{selected.sha}</code>（{selected.message}，<time dateTime={selected.date}>{selected.date.slice(0, 16).replace("T", " ")}</time>）。系统会先保存当前状态的快照。</p>
      <div className="wiki-action-row">
        <button disabled={pending} onClick={() => { select(undefined); setError(""); }}>返回快照列表</button>
        <button disabled={pending} className="wiki-danger" onClick={rollback}>{pending ? "正在回滚…" : "确认回滚整个 Wiki"}</button>
      </div>
    </> : <>
      <p>快照记录整个 Wiki。恢复任意版本都会执行全库级回滚。</p>
      {!items && !error && <p role="status">正在读取快照…</p>}
      {items?.length === 0 && <p>暂无快照。</p>}
      <ol className="wiki-snapshots">{items?.map((item, index) => <li key={item.sha}>
        <strong>{item.message}{index === 0 ? " · 最新快照" : ""}</strong>
        <small><time>{item.date.slice(0, 16).replace("T", " ")}</time> · <code>{item.sha}</code></small>
        <button onClick={() => select(item)}>回滚到此版本</button>
      </li>)}</ol>
    </>}
  </WikiDialog>;
}

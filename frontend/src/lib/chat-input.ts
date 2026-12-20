const MAX_ATTACHMENTS = 5;
const MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024;

export function clipboardImages(data: Pick<DataTransfer, "items" | "files">): File[] {
  const images: File[] = [];
  for (const item of Array.from(data.items)) {
    if (item.kind !== "file" || !item.type.startsWith("image/")) continue;
    const file = item.getAsFile();
    if (file) images.push(file);
  }
  return images.length ? images : Array.from(data.files).filter((file) => file.type.startsWith("image/"));
}

export function appendAttachments(current: File[], chosen: File[]) {
  const valid = chosen.filter((file) => file.size > 0 && file.size <= MAX_ATTACHMENT_BYTES);
  const remaining = MAX_ATTACHMENTS - current.length;
  const files = [...current, ...valid.slice(0, remaining)];
  const warnings = [];
  if (valid.length !== chosen.length) warnings.push("请选择非空且不超过 10 MiB 的附件");
  if (valid.length > remaining) warnings.push(`每条消息最多上传 ${MAX_ATTACHMENTS} 个附件`);
  return { files, warning: warnings.join("。") };
}

export type ChatQueueState = {
  running: boolean;
  paused: boolean;
};

export class ChatQueue<T> {
  private nextId = 0;
  private running = false;
  private paused = false;
  private pending: { id: number; value: T; run: (value: T) => Promise<boolean | void> }[] = [];

  private publish: (items: { id: number; value: T }[], state: ChatQueueState) => void;

  constructor(publish: (items: { id: number; value: T }[], state: ChatQueueState) => void) {
    this.publish = publish;
  }

  get isRunning() {
    return this.running;
  }

  get isPaused() {
    return this.paused;
  }

  enqueue(value: T, run: (value: T) => Promise<boolean | void>) {
    this.pending.push({ id: ++this.nextId, value, run });
    this.paused = false;
    this.update();
    void this.drain();
  }

  remove(id: number): T | undefined {
    const idx = this.pending.findIndex((item) => item.id === id);
    if (idx === -1) return undefined;
    const [removed] = this.pending.splice(idx, 1);
    if (this.pending.length === 0) this.paused = false;
    this.update();
    return removed.value;
  }

  pause() {
    this.paused = true;
    this.update();
  }

  resume() {
    if (!this.paused) return;
    this.paused = false;
    this.update();
    void this.drain();
  }

  clear() {
    this.pending = [];
    this.paused = false;
    this.update();
  }

  private update() {
    this.publish(
      this.pending.map(({ id, value }) => ({ id, value })),
      { running: this.running, paused: this.paused },
    );
  }

  private async drain() {
    if (this.running || this.paused) return;
    this.running = true;
    this.update();
    try {
      while (!this.paused && this.pending.length > 0) {
        const item = this.pending.shift()!;
        this.update();
        let ok: boolean | void = true;
        try {
          ok = await item.run(item.value);
        } catch {
          ok = false;
        }
        if (ok === false) {
          if (this.pending.length > 0) {
            this.paused = true;
          }
          break;
        }
      }
    } finally {
      this.running = false;
      if (this.pending.length === 0) this.paused = false;
      this.update();
      if (!this.paused && this.pending.length > 0) {
        void this.drain();
      }
    }
  }
}

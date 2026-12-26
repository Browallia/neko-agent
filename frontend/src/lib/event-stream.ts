import { tr } from "../i18n/index.ts";
export async function* readEvents(response: Response): AsyncGenerator<any> {
  if (!response.body) throw Error(tr("服务未返回事件流"));
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  try {
    while (true) {
      const packet = await reader.read();
      if (packet.done) return;
      buffer += packet.value;
      let frame: RegExpExecArray | null;
      while ((frame = /\r?\n\r?\n/.exec(buffer))) {
        const event = buffer.slice(0, frame.index);
        buffer = buffer.slice(frame.index + frame[0].length);
        const data = event.split(/\r?\n/).filter((line) => line.startsWith("data:"));
        if (data.length) yield JSON.parse(data.map((line) => line.slice(5).replace(/^ /, "")).join("\n"));
      }
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

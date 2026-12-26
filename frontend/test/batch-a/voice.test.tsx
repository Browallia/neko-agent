import { act } from "react";
import { expect, test, vi } from "vitest";
import { useVoiceInput } from "../../src/hooks/use-voice-input";
import type { AppApi } from "../../src/lib/batch-a";
import { mount, tick } from "./dom";

function harness(api: AppApi, configured: boolean, fill = vi.fn()) {
  let current!: ReturnType<typeof useVoiceInput>;
  function Hook() { current = useVoiceInput(api, configured, fill); return <output>{current.state.message ?? current.state.phase}</output>; }
  const dom = mount(<Hook />);
  return { ...dom, get voice() { return current; }, fill };
}
function recorderEnvironment() {
  vi.stubGlobal("isSecureContext", true);
  vi.stubGlobal("SpeechRecognition", undefined);
  vi.stubGlobal("webkitSpeechRecognition", undefined);
  const track = { stop: vi.fn() };
  const stream = { getTracks: () => [track] };
  const media = vi.fn().mockResolvedValue(stream);
  vi.stubGlobal("navigator", { mediaDevices: { getUserMedia: media } });
  class Recorder {
    mimeType = "audio/webm;codecs=opus";
    state = "inactive";
    ondataavailable?: (event: { data: Blob }) => void;
    onstop?: () => void;
    static isTypeSupported(type: string) { return type === "audio/webm"; }
    start() { this.state = "recording"; }
    stop() {
      this.state = "inactive";
      this.ondataavailable?.({ data: new Blob(["recorded"], { type: this.mimeType }) });
      this.onstop?.();
    }
  }
  vi.stubGlobal("MediaRecorder", Recorder);
  return { track, stream, media };
}

test("unsupported and unconfigured stays quiet; unsecured access offers keyboard dictation without recording", async () => {
  vi.useFakeTimers();
  const { media } = recorderEnvironment();
  vi.stubGlobal("isSecureContext", false);
  const api = vi.fn<AppApi>();
  const hidden = harness(api, false);
  expect(hidden.voice.available).toBe(false);
  const hint = harness(api, true);
  expect(hint.voice.available).toBe(true);
  await act(async () => hint.voice.start());
  expect(hint.el.textContent).toContain("手机键盘上的听写");
  expect(media).not.toHaveBeenCalled();
  expect(api).not.toHaveBeenCalled();
});

test("configured recorder stops at one minute, sends just one audio part and fills once", async () => {
  vi.useFakeTimers();
  const { track } = recorderEnvironment();
  const api = vi.fn<AppApi>().mockResolvedValue(Response.json({ enabled: true, text: "记下这件事" }));
  const h = harness(api, true);
  await act(async () => h.voice.start());
  await tick(59_999);
  expect(h.voice.state.phase).toBe("recording");
  expect(api).not.toHaveBeenCalled();
  await tick(1);
  expect(api).toHaveBeenCalledTimes(1);
  const [path, request] = api.mock.calls[0];
  expect(path).toBe("voice/transcribe");
  expect(request?.method).toBe("POST");
  expect([...(request?.body as FormData).keys()]).toEqual(["audio"]);
  expect(((request?.body as FormData).get("audio") as File).type).toBe("audio/webm");
  expect(track.stop).toHaveBeenCalled();
  expect(h.fill).toHaveBeenCalledExactlyOnceWith("记下这件事");
  expect(h.voice.state.phase).toBe("filled");
});

test("unmount releases a recording without uploading; late permission after hiding also releases the microphone", async () => {
  vi.useFakeTimers();
  const { track, media, stream } = recorderEnvironment();
  const api = vi.fn<AppApi>();
  const started = harness(api, true);
  await act(async () => started.voice.start());
  started.unmount();
  expect(track.stop).toHaveBeenCalledTimes(1);
  let grant!: (value: typeof stream) => void;
  media.mockReturnValueOnce(new Promise(resolve => { grant = resolve; }));
  const waiting = harness(api, true);
  act(() => { void waiting.voice.start(); });
  vi.spyOn(document, "hidden", "get").mockReturnValue(true);
  act(() => document.dispatchEvent(new Event("visibilitychange")));
  await act(async () => grant(stream));
  expect(track.stop).toHaveBeenCalledTimes(2);
  expect(waiting.voice.state.phase).toBe("idle");
  expect(api).not.toHaveBeenCalled();
  expect(waiting.fill).not.toHaveBeenCalled();
});

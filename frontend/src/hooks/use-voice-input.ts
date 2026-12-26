import { useEffect, useRef, useState } from "react";
import type { AppApi } from "../lib/batch-a";

type Speech = {
  lang: string; interimResults: boolean; continuous: boolean;
  start(): void; stop(): void; abort(): void;
  onresult: ((event: { results: ArrayLike<ArrayLike<{ transcript: string }>> }) => void) | null;
  onerror: ((event: { error: string }) => void) | null;
  onend: (() => void) | null;
};
const formats = { "audio/webm": "webm", "audio/mp4": "mp4", "audio/ogg": "ogg", "audio/wav": "wav", "audio/mpeg": "mp3" } as const;
const failure = "语音转文字暂时没连上，请稍后再试，或直接打字。";
const silence = "刚才没听清，再说一遍吧。";
const fallback = "当前连接不能在网页里用麦克风，可以试试手机键盘上的听写。";
const maxAudio = 8 * 1024 * 1024;
type Recording = {
  started: number;
  stop?: () => void;
  timer?: number;
  timeout?: number;
  controller: AbortController;
  stream?: MediaStream;
  recorder?: MediaRecorder;
  speech?: Speech;
  transcript: string;
};
export type VoiceState = { phase: "idle" | "starting" | "recording" | "transcribing" | "filled" | "notice"; preview?: string; seconds?: number; message?: string };

function release(session: Recording) {
  window.clearInterval(session.timer);
  window.clearTimeout(session.timeout);
  session.controller.abort();
  if (session.speech) {
    session.speech.onend = session.speech.onerror = session.speech.onresult = null;
    try { session.speech.abort(); } catch { /* Already stopped. */ }
  }
  if (session.recorder) {
    session.recorder.ondataavailable = session.recorder.onstop = session.recorder.onerror = null;
    try { if (session.recorder.state !== "inactive") session.recorder.stop(); } catch { /* Still release the microphone below. */ }
  }
  session.stream?.getTracks().forEach(track => track.stop());
}

export function useVoiceInput(api: AppApi, configured: boolean, onFill: (text: string) => { inserted?: false; message?: string } | void) {
  const [state, setState] = useState<VoiceState>({ phase: "idle" });
  const current = useRef<Recording | null>(null);
  const onFillRef = useRef(onFill);
  onFillRef.current = onFill;
  const preferRecorder = useRef(false);
  const browser = window as Window & { SpeechRecognition?: new () => Speech; webkitSpeechRecognition?: new () => Speech };
  const Recognition = browser.SpeechRecognition ?? browser.webkitSpeechRecognition;
  const canRecord = !!(configured && typeof MediaRecorder !== "undefined" && navigator.mediaDevices?.getUserMedia);
  const available = window.isSecureContext ? !!Recognition || canRecord : !!Recognition || configured;

  function finish(session: Recording, text: string, error?: string) {
    if (current.current !== session) return;
    current.current = null;
    release(session);
    if (text.trim()) {
      const receipt = onFillRef.current(text.trim());
      setState({ phase: receipt?.inserted === false ? "notice" : "filled", message: receipt?.message });
    } else setState({ phase: "notice", message: error || silence });
  }

  function cancel() {
    if (current.current) {
      const session = current.current;
      current.current = null;
      release(session);
    }
    setState({ phase: "idle" });
  }

  useEffect(() => {
    const hide = () => { if (document.hidden && current.current) cancel(); };
    const leave = () => { if (current.current) cancel(); };
    document.addEventListener("visibilitychange", hide);
    window.addEventListener("pagehide", leave);
    return () => {
      document.removeEventListener("visibilitychange", hide);
      window.removeEventListener("pagehide", leave);
      if (current.current) {
        const session = current.current;
        current.current = null;
        release(session);
      }
    };
  }, []);

  async function start() {
    if (current.current) return;
    if (!window.isSecureContext) { setState({ phase: "notice", message: fallback }); return; }
    const session: Recording = { started: Date.now(), controller: new AbortController(), transcript: "" };
    current.current = session;
    const recording = () => {
      session.started = Date.now();
      setState({ phase: "recording", seconds: 0 });
      session.timer = window.setInterval(() => {
        const seconds = Math.floor((Date.now() - session.started) / 1000);
        if (seconds >= 60) session.stop?.();
        else setState(previous => previous.seconds === seconds ? previous : { phase: "recording", seconds, preview: session.transcript });
      }, 250);
    };
    try {
      if (Recognition && !(canRecord && preferRecorder.current)) {
        const speech = session.speech = new Recognition();
        speech.lang = "zh-CN";
        speech.interimResults = true;
        speech.continuous = false;
        speech.onresult = event => {
          if (current.current !== session) return;
          session.transcript = Array.from(event.results, result => result[0]?.transcript || "").join("");
          setState(previous => ({ ...previous, preview: session.transcript }));
        };
        speech.onerror = ({ error }) => {
          if (current.current !== session) return;
          const permission = error === "not-allowed";
          if (canRecord && !permission && error !== "no-speech") preferRecorder.current = true;
          finish(session, session.transcript, permission ? "请允许麦克风权限后再试。" : error === "no-speech" ? silence
            : preferRecorder.current ? "网页听写没连上，再点一次可改用录音转文字。" : failure);
        };
        speech.onend = () => finish(session, session.transcript);
        session.stop = () => {
          window.clearInterval(session.timer);
          session.stop = undefined;
          session.timeout = window.setTimeout(() => finish(session, session.transcript), 4000);
          setState({ phase: "transcribing" });
          try { speech.stop(); } catch { finish(session, session.transcript); }
        };
        speech.start();
        recording();
        return;
      }
      if (!canRecord) { finish(session, "", "当前浏览器不能直接听写，可以使用手机键盘上的听写。"); return; }
      setState({ phase: "starting" });
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      if (current.current !== session) { stream.getTracks().forEach(track => track.stop()); return; }
      session.stream = stream;
      const preferred = Object.keys(formats).find(type => MediaRecorder.isTypeSupported(type));
      const recorder = session.recorder = new MediaRecorder(stream, preferred ? { mimeType: preferred } : undefined);
      const chunks: Blob[] = [];
      let size = 0;
      recorder.ondataavailable = ({ data }) => {
        if (current.current !== session || !data.size) return;
        size += data.size;
        if (size > maxAudio) { finish(session, "", "录音太长了，请分几段说。"); return; }
        chunks.push(data);
      };
      recorder.onerror = () => finish(session, "", failure);
      recorder.onstop = async () => {
        if (current.current !== session) return;
        window.clearInterval(session.timer);
        window.clearTimeout(session.timeout);
        session.stop = undefined;
        stream.getTracks().forEach(track => track.stop());
        session.stream = undefined;
        const mime = (recorder.mimeType || chunks[0]?.type || "").split(";")[0].toLowerCase();
        if (!chunks.length || !Object.hasOwn(formats, mime)) {
          finish(session, "", !chunks.length ? silence : "这段录音无法转成文字，可以使用手机键盘上的听写。");
          return;
        }
        const body = new FormData();
        body.append("audio", new Blob(chunks, { type: mime }), `recording.${formats[mime as keyof typeof formats]}`);
        chunks.length = 0;
        setState({ phase: "transcribing" });
        session.timeout = window.setTimeout(() => finish(session, "", failure), 40_000);
        try {
          const result: { enabled: boolean; text: string } = await (await api("voice/transcribe", {
            method: "POST", body, signal: session.controller.signal,
          })).json();
          finish(session, result.enabled ? result.text : "", result.enabled ? undefined : "还没开启录音转文字，可以使用手机键盘上的听写。");
        } catch { finish(session, "", failure); }
      };
      session.stop = () => {
        window.clearInterval(session.timer);
        session.stop = undefined;
        setState({ phase: "transcribing" });
        session.timeout = window.setTimeout(() => finish(session, "", failure), 4000);
        try { if (recorder.state !== "inactive") recorder.stop(); } catch { finish(session, "", failure); }
      };
      recorder.start(250);
      recording();
    } catch (error) {
      if (current.current !== session) return;
      const name = error instanceof Error ? error.name : "";
      if (session.speech && canRecord && name !== "NotAllowedError") preferRecorder.current = true;
      finish(session, "", name === "NotAllowedError" ? "请允许麦克风权限后再试。"
        : name === "NotFoundError" ? "没有找到麦克风，可以使用手机键盘上的听写。"
        : preferRecorder.current && session.speech ? "网页听写没连上，再点一次可改用录音转文字。" : failure);
    }
  }

  return { available, state, start, cancel, stop: () => current.current?.stop?.() };
}

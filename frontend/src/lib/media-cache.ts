import { useEffect, useState } from "react";

export type MediaApi = (path: string, options?: RequestInit) => Promise<Response>;
export type PreviewImage = { path: string; name: string; caption?: string };

const MAX_ENTRIES = 32;
const MAX_BYTES = 48 * 1024 * 1024;
const blobs = new Map<string, Blob>();
let bytes = 0;
let generation = 0;
type Request = { controller: AbortController; promise: Promise<Blob>; users: number };
const pending = new Map<string, Request>();

export function clearMediaCache() {
  generation++;
  for (const request of pending.values()) request.controller.abort();
  pending.clear();
  blobs.clear();
  bytes = 0;
}

function remember(path: string, blob: Blob) {
  if (blob.size > MAX_BYTES) return;
  blobs.set(path, blob);
  bytes += blob.size;
  for (const [key, oldest] of blobs) {
    if (blobs.size <= MAX_ENTRIES && bytes <= MAX_BYTES) break;
    blobs.delete(key);
    bytes -= oldest.size;
  }
}

function acquire(path: string, api: MediaApi) {
  const cached = blobs.get(path);
  if (cached) {
    blobs.delete(path);
    blobs.set(path, cached);
    return { promise: Promise.resolve(cached), release() {} };
  }
  let request = pending.get(path);
  if (!request) {
    const current = generation;
    const controller = new AbortController();
    const promise = api(path, { signal: controller.signal }).then(response => response.blob()).then(blob => {
      if (!controller.signal.aborted && current === generation) remember(path, blob);
      return blob;
    }).finally(() => {
      if (pending.get(path)?.controller === controller) pending.delete(path);
    });
    request = { controller, promise, users: 0 };
    pending.set(path, request);
  }
  const active = request;
  active.users++;
  return {
    promise: active.promise,
    release() {
      active.users--;
      if (!active.users && pending.get(path) === active) {
        pending.delete(path);
        active.controller.abort();
      }
    },
  };
}

export function useMediaURL(path: string, api: MediaApi, enabled = true) {
  const [attempt, setAttempt] = useState(0);
  const [result, setResult] = useState<{ path: string; attempt: number; url?: string; error?: string }>();
  useEffect(() => {
    if (!enabled) return;
    let active = true;
    let url: string | undefined;
    const current = generation;
    const request = acquire(path, api);
    request.promise.then(blob => {
      if (!active || current !== generation) return;
      url = URL.createObjectURL(blob);
      setResult({ path, attempt, url });
    }).catch(error => {
      if (active && current === generation) {
        setResult({ path, attempt, error: error instanceof Error ? error.message : "图片加载失败" });
      }
    });
    return () => {
      active = false;
      request.release();
      if (url) URL.revokeObjectURL(url);
    };
  }, [path, api, enabled, attempt]);
  const value = enabled && result?.path === path && result.attempt === attempt ? result : undefined;
  return { url: value?.url, error: value?.error, retry: () => setAttempt(value => value + 1) };
}

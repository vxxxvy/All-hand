/* One place that talks to the AGOS server. Same-origin fetch, so the session cookie (HttpOnly) is sent automatically. */
export class ApiError extends Error {
  status: number; data: any;
  constructor(msg: string, status: number, data: any) { super(msg); this.status = status; this.data = data; }
}

const LS = {
  get: (k: string, d: string | null = null) => { try { const v = localStorage.getItem(k); return v == null ? d : v; } catch { return d; } },
  set: (k: string, v: string) => { try { localStorage.setItem(k, v); } catch { /* private mode */ } },
  del: (k: string) => { try { localStorage.removeItem(k); } catch { /* */ } },
};
export const store = LS;

const KEY_RE = /^[A-Za-z0-9_-]{20,200}$/;
function rnd(prefix: string) {
  const b = crypto.getRandomValues(new Uint8Array(16));
  return prefix + Array.from(b, (x) => x.toString(16).padStart(2, "0")).join("");
}
/* the browser's private key for its runs (the server keeps only its SHA-256); shared across the owner's devices after sign-in */
export function clientKey(): string {
  let k = LS.get("ah_client_key");
  if (!KEY_RE.test(k || "")) { k = rnd("cli_"); LS.set("ah_client_key", k); }
  return k!;
}
export function memorySpace(): string | null {
  const s = settings();
  if (!s.memOn) return null;
  let sp = s.memSpace;
  if (!KEY_RE.test(sp || "")) { sp = rnd("mem_"); saveSettings({ ...s, memSpace: sp }); }
  return sp;
}
export function adoptProfile(p: { client_key?: string | null; memory_space?: string | null }) {
  if (p.client_key && KEY_RE.test(p.client_key)) LS.set("ah_client_key", p.client_key);
  if (p.memory_space && KEY_RE.test(p.memory_space)) saveSettings({ ...settings(), memSpace: p.memory_space, memOn: true });
}

export type Settings = {
  provider: "auto" | "free" | "byok" | "platform"; apiKey: string; baseUrl: string; model: string;
  maxAgents: string; memOn: boolean; memSpace: string; execToken: string; approvePlan: boolean;
  routing: "auto" | "ai" | "tools"; /* smart routing (app/router.py): auto, or the user's fixed choice */
};
const DEF: Settings = { provider: "auto", apiKey: "", baseUrl: "", model: "", maxAgents: "", memOn: true, memSpace: "", execToken: "", approvePlan: false, routing: "auto" };
export function settings(): Settings {
  try {
    const old = JSON.parse(LS.get("ah_settings", "{}") || "{}");
    return { ...DEF, ...old, memOn: old.memOn ?? true, memSpace: old.memSpace || "" };
  } catch { return { ...DEF }; }
}
export function saveSettings(s: Settings) { LS.set("ah_settings", JSON.stringify(s)); }

let onUnauthorized: (() => void) | null = null;
export function setUnauthorizedHandler(f: () => void) { onUnauthorized = f; }

function detail(body: any, status: number): string {
  const d = body?.detail;
  if (typeof d === "string") return d;
  if (d && typeof d.msg === "string") return d.msg;
  if (d && typeof d.message === "string") return d.message;
  if (Array.isArray(d) && d[0]?.msg) return "مدخل غير صالح: " + d[0].msg;
  return `تعذر الطلب (HTTP ${status})`;
}

/* diagnostics are the owner's (/api/admin/health); the public /health answers liveness only ({status}) */
export const HEALTH_DETAILS = "/api/admin/health";
export async function health<T = any>(): Promise<T> {
  try { return await api<T>(HEALTH_DETAILS); }
  catch (e) { if (e instanceof ApiError && [401, 403, 503].includes(e.status)) return api<T>("/health"); throw e; }
}

export async function api<T = any>(path: string, opts: RequestInit & { json?: any } = {}): Promise<T> {
  const { json, headers, ...rest } = opts;
  let r: Response;
  try {
    r = await fetch(path, {
      ...rest, credentials: "same-origin",
      body: json !== undefined ? JSON.stringify(json) : rest.body,
      headers: { "Content-Type": "application/json", "X-Client-Key": clientKey(), ...(headers as any || {}) },
    });
  } catch {
    throw new ApiError("تعذر الاتصال بالخادم. تحقق من الشبكة.", 0, null);
  }
  const body = await r.json().catch(() => ({}));
  if (r.status === 401 && body?.auth === "required") onUnauthorized?.();
  if (!r.ok) throw new ApiError(detail(body, r.status), r.status, body?.detail);
  return body as T;
}

/* download a real file from the server (the export endpoint answers with the bytes and its SHA-256) */
export async function download(path: string, fallbackName: string) {
  const r = await fetch(path, { credentials: "same-origin", headers: { "X-Client-Key": clientKey() } });
  if (!r.ok) { const b = await r.json().catch(() => ({})); throw new ApiError(detail(b, r.status), r.status, b?.detail); }
  const name = (r.headers.get("Content-Disposition") || "").match(/filename="([^"]+)"/)?.[1] || fallbackName;
  const blob = await r.blob();
  const url = URL.createObjectURL(blob), a = document.createElement("a");
  a.href = url; a.download = name; document.body.append(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1500);
  return { name, bytes: blob.size, source: r.headers.get("X-AGOS-File"), sha: r.headers.get("X-AGOS-File-SHA256") };
}

/* server-sent events over fetch (EventSource cannot send the private header) */
export function streamEvents(id: string, onMsg: (e: any) => void, onEnd: () => void) {
  const ctl = new AbortController();
  (async () => {
    try {
      const r = await fetch(`/api/runs/${id}/events`, { credentials: "same-origin", headers: { "X-Client-Key": clientKey() }, signal: ctl.signal });
      if (!r.ok || !r.body) throw new Error(String(r.status));
      const reader = r.body.getReader(), dec = new TextDecoder();
      let buf = "";
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        let i;
        while ((i = buf.indexOf("\n\n")) >= 0) {
          const chunk = buf.slice(0, i); buf = buf.slice(i + 2);
          const data = chunk.split("\n").filter((l) => l.startsWith("data: ")).map((l) => l.slice(6)).join("\n");
          if (data) { try { onMsg(JSON.parse(data)); } catch { /* skip */ } }
        }
      }
    } catch (e: any) { if (e?.name === "AbortError") return; }
    onEnd();
  })();
  return () => ctl.abort();
}

/* smart routing: the server decides ai | tools | hybrid for a request (app/router.py), deterministic and free */
export type RouteDecision = { route: "ai" | "tools" | "hybrid"; reason: string; mode: string; overridden: boolean; confidence: number; tool_plan: { tool: string; args: Record<string, any>; available?: boolean }[]; decided_by?: "rules" | "classifier" | "user"; classifier?: { kind: string; scores: Record<string, number>; features: Record<string, number>; us: number; rules: { route: string; confidence: number; reason: string } } };
export function route(text: string, mode?: string) {
  return api<RouteDecision>("/api/route", { method: "POST", json: { text, mode: mode || settings().routing || "auto" } });
}
export const ROUTE_LABEL: Record<string, string> = { ai: "فريق الوكلاء", tools: "الأدوات مباشرة", hybrid: "أدوات ثم وكلاء" };

import * as React from "react";
import {
  ArrowUp, BookOpenText, Check, ChevronDown, Code2, ExternalLink, FileSearch, Github, Globe, Layers, Loader2, Monitor,
  Pause, Play, Search as SearchIcon, ShieldOff, Sparkles, Users, X,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { useToast } from "@/hooks/use-toast";
import { AppCtx } from "@/App";
import { Md, Pill } from "@/components/bits";
import { clientKey, store } from "@/lib/api";
import { startRun } from "@/pages/Home";
import { cn } from "@/lib/utils";

/* AGOS Search: a search-engine answer (no model) streamed step by step, with the "AGOS computer" beside it showing
   what the system is doing at each step: the queries, the result lists, the page being read. */

export type Ev = { type: string; [k: string]: any };
type Source = { n: number; url: string; title: string; publisher?: string; published?: string; snippet?: string; method?: string };
type Result = { id?: string; query: string; markdown?: string; sources?: Source[]; took_s?: number; events: Ev[]; status: "running" | "done" | "error"; error?: string };

const PENDING = "ah_search_pending";
export function queueSearch(q: string) { store.set(PENDING, q); }

function host(u: string) { try { return new URL(u).hostname.replace(/^www\./, ""); } catch { return u; } }
function Fav({ url, className }: { url: string; className?: string }) {
  const h = host(url);
  return <span className={cn("inline-grid place-items-center rounded-md bg-muted text-[10px] font-semibold uppercase text-foreground/80 shrink-0", className || "size-5")} aria-hidden>{h.slice(0, 1)}</span>;
}

async function* sse(q: string, signal: AbortSignal): AsyncGenerator<Ev> {
  const r = await fetch("/api/search", {
    method: "POST", credentials: "same-origin", signal,
    headers: { "Content-Type": "application/json", "X-Client-Key": clientKey() }, body: JSON.stringify({ query: q }),
  });
  if (!r.ok || !r.body) {
    let msg = `تعذر البحث (HTTP ${r.status})`;
    try { const j = await r.json(); msg = typeof j.detail === "string" ? j.detail : j.detail?.message || msg; } catch { /* */ }
    throw new Error(msg);
  }
  const rd = r.body.getReader(); const dec = new TextDecoder(); let buf = "";
  for (;;) {
    const { value, done } = await rd.read();
    if (done) break;
    buf += dec.decode(value, { stream: true });
    let i;
    while ((i = buf.indexOf("\n\n")) >= 0) {
      const chunk = buf.slice(0, i); buf = buf.slice(i + 2);
      const line = chunk.split("\n").find((l) => l.startsWith("data: "));
      if (line) { try { yield JSON.parse(line.slice(6)); } catch { /* */ } }
    }
  }
}

/* one line per step, as the thread shows it */
function stepOf(e: Ev): { icon: React.ReactNode; text: string; sub?: string; tone?: "ok" | "bad" | "run" } | null {
  switch (e.type) {
    case "plan": return { icon: <Sparkles />, text: "فهم السؤال وتخطيط البحث", sub: `${e.queries.length} صيغ بحث${e.code ? " + بحث في GitHub" : ""}` };
    case "search": return { icon: e.kind === "code" ? <Code2 /> : <SearchIcon />, text: e.kind === "code" ? "بحث في مستودعات GitHub" : "بحث في الويب", sub: e.query, tone: "run" };
    case "searched": return { icon: <Check />, text: `${e.count} نتيجة`, sub: e.provider ? `عبر ${e.provider}` : e.query, tone: e.count ? "ok" : "bad" };
    case "results": return { icon: <Layers />, text: "ترتيب النتائج ودمجها", sub: `${(e.items || []).length} نتائج مختارة من مصادر متنوعة` };
    case "open": return { icon: <Globe />, text: "فتح صفحة", sub: e.title || e.url, tone: "run" };
    case "read": return { icon: e.ok ? <BookOpenText /> : <X />, text: e.ok ? `قراءة ${Number(e.chars).toLocaleString("en")} حرف` : "تعذرت القراءة", sub: e.title || e.url, tone: e.ok ? "ok" : "bad" };
    case "skip": return { icon: <ShieldOff />, text: "تخطي صفحة (سياسة الموقع)", sub: e.title || e.url, tone: "bad" };
    case "github": return { icon: <Github />, text: "جلب أرقام GitHub الدقيقة", sub: `${(e.repos || []).length} مستودعات` };
    case "rank": return { icon: <FileSearch />, text: "استخراج المقاطع الأوثق صلة", sub: `${e.passages} مقاطع من ${e.pages} صفحات${e.dropped ? ` · استبعاد ${e.dropped} غير ذات صلة` : ""}` };
    case "answer": return { icon: <Check />, text: "كتابة الإجابة مع المصادر", sub: `${e.took_s} ثانية`, tone: "ok" };
    default: return null;
  }
}

export default function SearchPage({ initial }: { initial?: string }) {
  const { go } = React.useContext(AppCtx);
  const { toast } = useToast();
  const [items, setItems] = React.useState<Result[]>([]);
  const [q, setQ] = React.useState("");
  const [frame, setFrame] = React.useState<number | null>(null); // null = follow the live step
  const [panel, setPanel] = React.useState(true);
  const abort = React.useRef<AbortController | null>(null);
  const bottom = React.useRef<HTMLDivElement>(null);
  const cur = items[items.length - 1];
  const busy = cur?.status === "running";

  const run = React.useCallback(async (query: string) => {
    const t = query.trim(); if (!t) return;
    abort.current?.abort(); const ac = new AbortController(); abort.current = ac;
    setFrame(null);
    setItems((xs) => [...xs, { query: t, events: [], status: "running" }]);
    const patch = (f: (r: Result) => Result) => setItems((xs) => xs.map((r, i) => (i === xs.length - 1 ? f(r) : r)));
    try {
      for await (const ev of sse(t, ac.signal)) {
        patch((r) => {
          const n = { ...r, events: [...r.events, ev] };
          if (ev.type === "answer") Object.assign(n, { id: ev.id, markdown: ev.markdown, sources: ev.sources, took_s: ev.took_s });
          if (ev.type === "done") n.status = "done";
          if (ev.type === "error") Object.assign(n, { status: "error", error: ev.message });
          return n;
        });
      }
      patch((r) => (r.status === "running" ? { ...r, status: r.markdown ? "done" : "error", error: r.markdown ? undefined : "انقطع الاتصال قبل اكتمال البحث." } : r));
    } catch (e) {
      if ((e as Error).name === "AbortError") return;
      patch((r) => ({ ...r, status: "error", error: (e as Error).message }));
    }
  }, []);

  React.useEffect(() => {
    const p = initial || store.get(PENDING, "") || "";
    if (p) { store.del(PENDING); run(p); }
    return () => abort.current?.abort();
  }, [initial, run]);
  React.useEffect(() => { bottom.current?.scrollIntoView({ behavior: "smooth", block: "end" }); }, [items.length, cur?.markdown]);

  async function toTask() {
    if (!cur) return;
    try { const { id } = await startRun({ goal: cur.query }); toast({ title: "بدأ فريق الوكلاء العمل على السؤال" }); go("run/" + id); }
    catch (e) { toast({ title: "لم تبدأ المهمة", description: (e as Error).message, variant: "destructive" }); }
  }
  function submit() { if (!q.trim() || busy) return; run(q); setQ(""); }

  const evs = cur?.events || [];
  const shownAt = frame == null ? evs.length - 1 : Math.min(frame, evs.length - 1);

  return (
    <div className="flex h-[calc(100dvh-3.5rem)] min-h-0" data-testid="search-page">
      {/* thread */}
      <div className="flex-1 min-w-0 flex flex-col">
        <div className="flex-1 overflow-y-auto scrollbar-thin">
          <div className="mx-auto max-w-3xl px-4 sm:px-6 py-6 space-y-8">
            {items.length === 0 && <EmptyThread onPick={(x) => run(x)} />}
            {items.map((r, i) => (
              <Turn key={i} r={r} live={i === items.length - 1} onStep={(k) => { setFrame(k); setPanel(true); }} active={i === items.length - 1 ? shownAt : -1} />
            ))}
            <div ref={bottom} />
          </div>
        </div>
        <div className="border-t bg-background/90 backdrop-blur">
          <div className="mx-auto max-w-3xl px-4 sm:px-6 py-3">
            <div className="flex items-end gap-2 rounded-2xl border bg-card px-3 py-2 focus-within:ring-1 focus-within:ring-ring">
              <textarea value={q} onChange={(e) => setQ(e.target.value)} rows={1} dir="auto" placeholder={items.length ? "اسأل سؤالًا آخر…" : "اكتب سؤالك…"}
                onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); submit(); } }}
                className="flex-1 resize-none bg-transparent py-1.5 text-[15px] outline-none max-h-40" data-testid="input-search-follow" />
              <Button size="icon" className="rounded-xl shrink-0" onClick={submit} disabled={busy || !q.trim()} aria-label="ابحث" data-testid="btn-search-send">
                {busy ? <Loader2 className="animate-spin" /> : <ArrowUp />}
              </Button>
            </div>
            <div className="mt-2 flex flex-wrap items-center gap-2 text-[11px] text-muted-foreground">
              <span>بحث آلي بلا نموذج: يقرأ الصفحات ويقتبس منها مع المصادر.</span>
              {cur?.status === "done" && <button onClick={toTask} className="ms-auto inline-flex items-center gap-1 text-primary hover:underline" data-testid="btn-to-task"><Users className="size-3.5" /> حوّلها إلى مهمة لفريق الوكلاء</button>}
              <button onClick={() => setPanel((x) => !x)} className={cn("inline-flex items-center gap-1 hover:text-foreground", cur?.status !== "done" && "ms-auto")} data-testid="btn-toggle-computer"><Monitor className="size-3.5" /> {panel ? "إخفاء" : "إظهار"} حاسوب AGOS</button>
            </div>
          </div>
        </div>
      </div>
      {/* the AGOS computer */}
      {panel && cur && (
        <aside className="hidden lg:flex w-[46%] max-w-[640px] min-w-[380px] border-s bg-muted/20 flex-col min-h-0" data-testid="agos-computer">
          <Computer evs={evs} at={shownAt} live={frame == null} setFrame={setFrame} busy={busy} onClose={() => setPanel(false)} />
        </aside>
      )}
    </div>
  );
}

function EmptyThread({ onPick }: { onPick: (q: string) => void }) {
  const ex = ["أفضل أدوات الزحف على الويب مفتوحة المصدر لوكلاء الذكاء الاصطناعي", "best open source vector database 2026", "أسعار الذهب اليوم في السعودية", "ما هو بروتوكول MCP"];
  return (
    <div className="pt-16 text-center">
      <div className="mx-auto size-12 rounded-2xl bg-primary/10 text-primary grid place-items-center"><SearchIcon /></div>
      <h2 className="mt-4 text-xl font-semibold">بحث AGOS</h2>
      <p className="mt-1 text-sm text-muted-foreground">يبحث في عدة محركات، يقرأ الصفحات، ويعطيك الخلاصة مع المصادر خلال ثوانٍ.</p>
      <div className="mt-6 grid sm:grid-cols-2 gap-2 text-right">
        {ex.map((x) => <button key={x} onClick={() => onPick(x)} className="rounded-xl border bg-card/60 hover:bg-card px-3.5 py-3 text-[13px]" data-testid="search-example">{x}</button>)}
      </div>
    </div>
  );
}

function Turn({ r, live, onStep, active }: { r: Result; live: boolean; onStep: (k: number) => void; active: number }) {
  const [open, setOpen] = React.useState(true);
  React.useEffect(() => { if (r.status === "done") setOpen(false); }, [r.status]);
  const steps = r.events.map((e, k) => ({ k, s: stepOf(e) })).filter((x) => x.s) as { k: number; s: NonNullable<ReturnType<typeof stepOf>> }[];
  const reads = r.events.filter((e) => e.type === "read" && e.ok).length;
  return (
    <section className="space-y-4" data-testid="search-turn">
      <div className="flex justify-start"><div className="max-w-[85%] rounded-2xl rounded-tr-sm bg-primary/10 px-4 py-2.5 text-[15px] leading-relaxed" dir="auto">{r.query}</div></div>
      <div className="rounded-xl border bg-card/60">
        <button onClick={() => setOpen((x) => !x)} className="w-full flex items-center gap-2 px-3.5 py-2.5 text-[13px]" data-testid="btn-steps">
          {r.status === "running" ? <Loader2 className="size-4 animate-spin text-primary" /> : r.status === "error" ? <X className="size-4 text-destructive" /> : <Check className="size-4 text-[hsl(var(--success))]" />}
          <span className="font-medium">{r.status === "running" ? (steps.at(-1)?.s.text || "يبدأ…") : r.status === "error" ? "توقف البحث" : `اكتمل البحث · ${reads} صفحات مقروءة${r.took_s ? ` · ${r.took_s} ث` : ""}`}</span>
          <ChevronDown className={cn("ms-auto size-4 transition", open && "rotate-180")} />
        </button>
        {open && (
          <ol className="border-t px-3.5 py-2 space-y-0.5 max-h-72 overflow-y-auto scrollbar-thin" data-testid="search-steps">
            {steps.map(({ k, s }) => (
              <li key={k}>
                <button onClick={() => onStep(k)} className={cn("w-full flex items-start gap-2.5 rounded-lg px-2 py-1.5 text-right hover:bg-muted/60 [&_svg]:size-3.5", live && active === k && "bg-muted")}>
                  <span className={cn("mt-0.5", s.tone === "ok" ? "text-[hsl(var(--success))]" : s.tone === "bad" ? "text-destructive" : s.tone === "run" ? "text-primary" : "text-muted-foreground")}>{s.icon}</span>
                  <span className="min-w-0 flex-1"><span className="text-[12.5px]">{s.text}</span>{s.sub && <span className="block truncate text-[11px] text-muted-foreground" dir="auto">{s.sub}</span>}</span>
                </button>
              </li>
            ))}
          </ol>
        )}
      </div>
      {r.sources && r.sources.length > 0 && (
        <div className="flex gap-2 overflow-x-auto scrollbar-thin pb-1" data-testid="search-sources">
          {r.sources.map((s) => (
            <a key={s.n} href={s.url} target="_blank" rel="noopener noreferrer" className="shrink-0 w-48 rounded-xl border bg-card/60 hover:bg-card px-3 py-2">
              <span className="line-clamp-2 text-[12px] leading-snug" dir="auto">{s.title}</span>
              <span className="mt-1.5 flex items-center gap-1.5 text-[11px] text-muted-foreground"><Fav url={s.url} className="size-4" /><span className="truncate">{host(s.url)}</span><span className="ms-auto num">{s.n}</span></span>
            </a>
          ))}
        </div>
      )}
      {r.markdown && <Md className="search-answer">{r.markdown}</Md>}
      {r.status === "error" && <p className="text-sm text-destructive">{r.error}</p>}
    </section>
  );
}

function Computer({ evs, at, live, setFrame, busy, onClose }: { evs: Ev[]; at: number; live: boolean; setFrame: (n: number | null) => void; busy: boolean; onClose: () => void }) {
  const [play, setPlay] = React.useState(false);
  React.useEffect(() => {
    if (!play) return;
    const t = setInterval(() => { const n = at + 1; if (n >= evs.length - 1) { setFrame(null); setPlay(false); } else setFrame(n); }, 700);
    return () => clearInterval(t);
  }, [play, at, evs.length, setFrame]);
  const e = evs[at];
  // what the screen shows: the last "screen" event at or before this step (a results list or a page)
  let scr: Ev | undefined;
  for (let i = at; i >= 0; i--) { const x = evs[i]; if (["results", "read", "open", "searched", "search", "answer", "plan", "github", "rank"].includes(x.type)) { scr = x; break; } }
  const s = e ? stepOf(e) : null;
  const url = scr?.url || (scr?.type === "search" || scr?.type === "searched" ? `agos://search?q=${encodeURIComponent(scr.query)}` : scr?.type === "github" ? "https://api.github.com/repos" : "agos://search");
  return (
    <>
      <div className="flex items-center gap-2 px-4 h-12 border-b bg-background/60">
        <Monitor className="size-4 text-primary" />
        <span className="text-sm font-semibold">حاسوب AGOS</span>
        <Pill tone={busy ? "run" : "ok"} dot>{busy ? "يعمل" : "انتهى"}</Pill>
        <button onClick={onClose} className="ms-auto text-muted-foreground hover:text-foreground" aria-label="إغلاق"><X className="size-4" /></button>
      </div>
      <div className="px-4 py-2.5 border-b text-[12px] flex items-center gap-2 min-h-[44px]">
        <span className="text-muted-foreground shrink-0 [&_svg]:size-3.5">{s?.icon}</span>
        <span className="truncate"><b className="font-medium">{s?.text || "…"}</b>{s?.sub ? <span className="text-muted-foreground"> · {s.sub}</span> : null}</span>
      </div>
      <div className="flex-1 min-h-0 p-3">
        <div className="h-full rounded-xl border bg-background shadow-sm flex flex-col overflow-hidden">
          <div className="flex items-center gap-2 px-3 h-9 border-b bg-muted/40">
            <span className="flex gap-1"><i className="size-2.5 rounded-full bg-red-400/70" /><i className="size-2.5 rounded-full bg-yellow-400/70" /><i className="size-2.5 rounded-full bg-green-400/70" /></span>
            <span className="flex-1 truncate rounded-md bg-background px-2 py-0.5 text-[11px] text-muted-foreground font-mono" dir="ltr" data-testid="computer-url">{url}</span>
            {scr?.url && <a href={scr.url} target="_blank" rel="noopener noreferrer" className="text-muted-foreground hover:text-foreground" aria-label="افتح الصفحة"><ExternalLink className="size-3.5" /></a>}
          </div>
          <div className="flex-1 overflow-y-auto scrollbar-thin p-4 text-[13px]" data-testid="computer-screen"><Screen e={scr} evs={evs} at={at} /></div>
        </div>
      </div>
      <div className="px-4 py-3 border-t flex items-center gap-3">
        <button onClick={() => { if (live) setFrame(0); setPlay((x) => !x); }} className="text-muted-foreground hover:text-foreground" aria-label={play ? "إيقاف" : "إعادة تشغيل الخطوات"} data-testid="btn-replay">{play ? <Pause className="size-4" /> : <Play className="size-4" />}</button>
        <input type="range" min={0} max={Math.max(evs.length - 1, 0)} value={Math.max(at, 0)} onChange={(x) => { setPlay(false); setFrame(Number(x.target.value)); }} className="flex-1 accent-[hsl(var(--primary))]" dir="ltr" data-testid="computer-timeline" />
        <button onClick={() => { setPlay(false); setFrame(null); }} className={cn("text-[11px] rounded-full px-2 py-0.5", live ? "bg-primary/15 text-primary" : "text-muted-foreground hover:text-foreground")} data-testid="btn-live">مباشر</button>
      </div>
    </>
  );
}

function Screen({ e, evs, at }: { e?: Ev; evs: Ev[]; at: number }) {
  if (!e) return <p className="text-muted-foreground">ينتظر أول خطوة…</p>;
  if (e.type === "plan") return (
    <div className="space-y-3"><p className="font-medium">خطة البحث</p>
      <ul className="space-y-1.5">{e.queries.map((x: string) => <li key={x} className="rounded-lg border px-3 py-2 flex items-center gap-2" dir="auto"><SearchIcon className="size-3.5 text-muted-foreground shrink-0" />{x}</li>)}</ul>
      {e.code && <p className="text-muted-foreground text-[12px] flex items-center gap-1.5"><Github className="size-3.5" /> بحث في GitHub: <span dir="auto">{e.code}</span></p>}
    </div>);
  if (e.type === "search" || e.type === "searched") return (
    <div className="h-full grid place-items-center text-center text-muted-foreground"><div><Loader2 className={cn("mx-auto size-6", e.type === "search" && "animate-spin")} /><p className="mt-3" dir="auto">{e.query}</p>{e.type === "searched" && <p className="mt-1 text-[12px]">{e.count} نتيجة {e.provider ? `· ${e.provider}` : ""}</p>}</div></div>);
  if (e.type === "results" || e.type === "github" || e.type === "rank") {
    const res = [...evs.slice(0, at + 1)].reverse().find((x) => x.type === "results");
    return (
      <ol className="space-y-3">
        {(res?.items || []).map((r: any, i: number) => (
          <li key={r.url}><a href={r.url} target="_blank" rel="noopener noreferrer" className="block group">
            <span className="flex items-center gap-1.5 text-[11px] text-muted-foreground"><Fav url={r.url} className="size-4" />{host(r.url)}<span className="ms-auto num">{i + 1}</span></span>
            <span className="block text-primary group-hover:underline" dir="auto">{r.title}</span>
            <span className="block text-[12px] text-muted-foreground line-clamp-2" dir="auto">{r.snippet}</span>
          </a></li>))}
      </ol>);
  }
  if (e.type === "open") return <div className="h-full grid place-items-center text-muted-foreground text-center"><div><Loader2 className="mx-auto size-6 animate-spin" /><p className="mt-3" dir="auto">{e.title}</p></div></div>;
  if (e.type === "read") return e.ok ? (
    <article className="space-y-2" dir="auto">
      <h3 className="text-base font-semibold leading-snug">{e.title}</h3>
      <div className="flex flex-wrap gap-1.5"><Pill tone="ok">{Number(e.chars).toLocaleString("en")} حرف</Pill>{e.method && <Pill>{e.method}</Pill>}</div>
      <p className="leading-relaxed whitespace-pre-line text-foreground/90">{e.preview}</p>
    </article>) : <p className="text-destructive">تعذرت قراءة الصفحة: {e.failure}</p>;
  if (e.type === "answer") return (
    <div className="space-y-2"><p className="font-medium">المصادر المستخدمة</p>
      {(e.sources || []).map((s: Source) => <a key={s.n} href={s.url} target="_blank" rel="noopener noreferrer" className="flex items-center gap-2 rounded-lg border px-3 py-2 hover:bg-muted/50"><span className="num text-muted-foreground">{s.n}</span><Fav url={s.url} /><span className="truncate" dir="auto">{s.title}</span></a>)}
    </div>);
  return null;
}

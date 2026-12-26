/* The Tools world: the same tools the agents use, called directly, with no model in the loop (app/toolbox.py).
   Every call goes through the server's one tool gate (/api/tools/{name} -> tool_registry.call). */
import * as React from "react";
import { Calculator, Code2, Copy, Database, FileCode2, Globe, Landmark, Loader2, PackageSearch, Play, Search as SearchIcon, Type, Wrench } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { useToast } from "@/hooks/use-toast";
import { AppCtx } from "@/App";
import { Empty, Pill } from "@/components/bits";
import { api, settings, store } from "@/lib/api";
import { queueSearch } from "@/pages/Search";
import { cn } from "@/lib/utils";

export type ToolInfo = { name: string; title: string; category: string; kind: string; description: string; schema: any; side_effect: string; available: boolean; why: string; source?: string };
export type ToolResult = { tool: string; ok: boolean; status: string; output: string; ms: number };

const PENDING = "ah_pending_tool";
/* the router (or another page) hands a tool call to this page: it opens with the tool chosen and its arguments
   filled in. Only read-only lookups run at once (AUTO_RUN); anything else, code above all (run_python), waits for
   the user to press Run: text the router mistook for code must never execute unasked (audit H-7). */
export const AUTO_RUN = new Set(["calculate", "fetch_url", "web_search", "agos_search"]);
export function queueTool(tool: string, args: Record<string, any>) { store.set(PENDING, JSON.stringify({ tool, args })); }

export const CATS: Record<string, [string, React.ReactNode]> = {
  web: ["الويب والبحث", <Globe key="w" />], compute: ["حساب", <Calculator key="c" />], code: ["كود", <Code2 key="k" />],
  finance: ["مال وأعمال", <Landmark key="f" />], data: ["بيانات", <Database key="d" />], text: ["نصوص", <Type key="t" />],
  dev: ["أدوات مطورين", <FileCode2 key="v" />], discovered: ["أدوات مكتشفة", <PackageSearch key="x" />], other: ["أخرى", <Wrench key="o" />],
};
const SOURCE_LABEL: Record<string, string> = { local: "محلية", oss: "مفتوحة المصدر", pip: "حزمة" };
const LONG = new Set(["code", "program", "text", "csv", "json", "input", "content"]);

/* the example the tool's own description gives ("المدخل: {...}"), so a spec field starts filled the right way */
function example(desc: string): string {
  const i = desc.indexOf("{");
  if (i < 0) return "{}";
  let depth = 0;
  for (let j = i; j < desc.length; j++) {
    if (desc[j] === "{") depth++;
    else if (desc[j] === "}" && --depth === 0) { const s = desc.slice(i, j + 1); try { JSON.parse(s); return s; } catch { return "{}"; } }
  }
  return "{}";
}

function initial(t: ToolInfo, args?: Record<string, any>): Record<string, string> {
  const props = t.schema?.properties || {};
  const out: Record<string, string> = {};
  let ex: Record<string, any> = {};
  try { ex = JSON.parse(example(t.description)) || {}; } catch { ex = {}; }
  for (const [k, p] of Object.entries<any>(props)) {
    const v = args?.[k] ?? (args ? undefined : ex[k]);  // the description's own example fills an empty form
    if (p.type === "object" || p.type === "array") out[k] = v !== undefined ? JSON.stringify(v, null, 2) : example(t.description);
    else out[k] = v !== undefined ? (typeof v === "string" ? v : JSON.stringify(v)) : "";
  }
  return out;
}

function build(t: ToolInfo, vals: Record<string, string>): Record<string, any> {
  const props = t.schema?.properties || {};
  const out: Record<string, any> = {};
  for (const [k, p] of Object.entries<any>(props)) {
    const v = vals[k] ?? "";
    if (p.type === "object" || p.type === "array") {
      try { out[k] = JSON.parse(v || (p.type === "array" ? "[]" : "{}")); } catch { throw new Error(`الحقل ${k} ليس JSON صالحًا`); }
    } else if (p.type === "number" || p.type === "integer") { if (v !== "") out[k] = Number(v); }
    else if (p.type === "boolean") out[k] = v === "true";
    else if (v !== "" || (t.schema?.required || []).includes(k)) out[k] = v;
  }
  return out;
}

export async function runTool(name: string, args: Record<string, any>): Promise<ToolResult> {
  const s = settings();
  return api<ToolResult>(`/api/tools/${name}`, { method: "POST", json: { args }, headers: s.execToken ? { "X-Exec-Token": s.execToken } : {} });
}

export default function ToolsPage() {
  const { go } = React.useContext(AppCtx);
  const { toast } = useToast();
  const [cat, setCat] = React.useState<{ can_exec: boolean; tools: ToolInfo[] } | null>(null);
  const [err, setErr] = React.useState("");
  const [q, setQ] = React.useState("");
  const [c, setC] = React.useState("all");
  const [sel, setSel] = React.useState<ToolInfo | null>(null);
  const [vals, setVals] = React.useState<Record<string, string>>({});
  const [busy, setBusy] = React.useState(false);
  const [res, setRes] = React.useState<ToolResult | null>(null);
  const auto = React.useRef<Record<string, any> | null>(null);

  React.useEffect(() => {
    api<{ can_exec: boolean; tools: ToolInfo[] }>("/api/tools").then((d) => {
      setCat(d);
      let pend: any = null;
      try { pend = JSON.parse(store.get(PENDING, "") || "null"); } catch { pend = null; }
      store.del(PENDING);
      const t = d.tools.find((x) => x.name === (pend?.tool || "web_search")) || d.tools[1] || d.tools[0];
      if (t) { pick(t, pend?.args); if (pend && AUTO_RUN.has(t.name)) auto.current = pend.args || {}; }
    }).catch((e) => setErr((e as Error).message));
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  React.useEffect(() => { if (auto.current && sel) { const a = auto.current; auto.current = null; exec(sel, a); } });

  function pick(t: ToolInfo, args?: Record<string, any>) { setSel(t); setVals(initial(t, args)); setRes(null); }

  async function exec(t: ToolInfo, args?: Record<string, any>) {
    if (t.name === "agos_search") {
      const query = (args?.query ?? vals.query ?? "").trim();
      if (!query) { toast({ title: "اكتب ما تبحث عنه" }); return; }
      queueSearch(query); go("search"); return;
    }
    let a: Record<string, any>;
    try { a = args ?? build(t, vals); } catch (e) { toast({ title: (e as Error).message, variant: "destructive" }); return; }
    setBusy(true); setRes(null);
    try { setRes(await runTool(t.name, a)); }
    catch (e) { setRes({ tool: t.name, ok: false, status: "error", output: (e as Error).message, ms: 0 }); }
    finally { setBusy(false); }
  }

  if (err) return <div className="p-6"><Empty icon={<Wrench />} title="تعذر تحميل الأدوات" text={err} /></div>;
  if (!cat) return <div className="p-10 grid place-items-center"><Loader2 className="animate-spin text-muted-foreground" /></div>;
  const counts: Record<string, number> = {};
  cat.tools.forEach((t) => { counts[t.category] = (counts[t.category] || 0) + 1; });
  const shown = cat.tools.filter((t) => (c === "all" || t.category === c) && (!q || (t.name + " " + t.title + " " + t.description).toLowerCase().includes(q.toLowerCase())));
  const props = Object.entries<any>(sel?.schema?.properties || {});

  return (
    <div className="mx-auto max-w-6xl px-4 sm:px-6 py-6" data-testid="tools-page">
      <div className="mb-5">
        <h2 className="text-xl font-semibold">الأدوات</h2>
        <p className="text-sm text-muted-foreground mt-1 leading-relaxed">نفس أدوات وكلاء AGOS، تشغّلها بنفسك مباشرة: بلا نموذج ذكاء اصطناعي، وبلا انتظار، وكل استدعاء يمر بنفس البوابة والسجل. <span className="num">{cat.tools.length}</span> أداة.</p>
      </div>
      <div className="grid gap-5 lg:grid-cols-[minmax(0,320px)_1fr]">
        <aside className="space-y-3">
          <Input value={q} onChange={(e) => setQ(e.target.value)} placeholder="ابحث عن أداة…" data-testid="input-tool-filter" />
          <div className="flex flex-wrap gap-1.5 text-[12px]">
            <button onClick={() => setC("all")} className={cn("rounded-full border px-2.5 h-7", c === "all" ? "bg-primary text-primary-foreground border-primary" : "text-muted-foreground")} data-testid="cat-all">الكل</button>
            {Object.entries(CATS).filter(([k]) => counts[k]).map(([k, [l]]) => (
              <button key={k} onClick={() => setC(k)} className={cn("rounded-full border px-2.5 h-7", c === k ? "bg-primary text-primary-foreground border-primary" : "text-muted-foreground")} data-testid={`cat-${k}`}>{l} <span className="num opacity-70">{counts[k]}</span></button>
            ))}
          </div>
          <div className="rounded-xl border bg-card max-h-[60vh] overflow-y-auto scrollbar-thin divide-y" data-testid="tool-list">
            {shown.length === 0 && <p className="p-4 text-xs text-muted-foreground text-center">لا أدوات بهذا البحث.</p>}
            {shown.map((t) => (
              <button key={t.name} onClick={() => pick(t)} className={cn("w-full text-right px-3 py-2.5 hover:bg-muted/50 flex items-start gap-2", sel?.name === t.name && "bg-muted")} data-testid={`tool-${t.name}`}>
                <span className="mt-0.5 text-muted-foreground [&_svg]:size-4">{t.name === "agos_search" ? <SearchIcon className="size-4" /> : CATS[t.category]?.[1]}</span>
                <span className="min-w-0 flex-1">
                  <span className="flex items-center gap-1.5 text-[13px] font-medium">{t.title}{!t.available && <Pill tone="warn">للمالك</Pill>}{t.source && t.source !== "builtin" && <Pill tone="run"><span data-testid={`tool-source-${t.name}`}>{SOURCE_LABEL[t.source] || t.source}</span></Pill>}</span>
                  <span className="block text-[11px] text-muted-foreground font-mono" dir="ltr">{t.name}</span>
                </span>
              </button>
            ))}
          </div>
        </aside>
        <section className="min-w-0">
          {!sel ? <Empty icon={<Wrench />} title="اختر أداة" /> : (
            <div className="rounded-2xl border bg-card p-4 sm:p-5 space-y-4" data-testid="tool-panel">
              <div>
                <div className="flex flex-wrap items-center gap-2"><h3 className="font-semibold">{sel.title}</h3><span className="text-[11px] font-mono text-muted-foreground" dir="ltr">{sel.name}</span>
                  <Pill tone={sel.side_effect === "read" ? "run" : "idle"}>{sel.side_effect === "read" ? "يقرأ من الويب" : "حساب محلي"}</Pill></div>
                <p className="text-sm text-muted-foreground mt-1.5 leading-relaxed whitespace-pre-line" dir="auto">{sel.description}</p>
                {!sel.available && <p className="text-xs text-[hsl(var(--warning))] mt-2">{sel.why}</p>}
              </div>
              <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); exec(sel); }}>
                {props.map(([k, p]) => {
                  const big = p.type === "object" || p.type === "array" || LONG.has(k);
                  return (
                    <label key={k} className="block space-y-1">
                      <span className="text-xs font-medium">{k}{(sel.schema?.required || []).includes(k) && <span className="text-destructive"> *</span>}{(p.type === "object" || p.type === "array") && <span className="text-muted-foreground font-normal"> (JSON)</span>}</span>
                      {big
                        ? <Textarea dir={k === "text" ? "auto" : "ltr"} rows={k === "code" ? 8 : 4} value={vals[k] ?? ""} onChange={(e) => setVals({ ...vals, [k]: e.target.value })} className="font-mono text-[13px]" data-testid={`arg-${k}`} />
                        : <Input dir="auto" value={vals[k] ?? ""} onChange={(e) => setVals({ ...vals, [k]: e.target.value })} data-testid={`arg-${k}`} />}
                    </label>
                  );
                })}
                <Button type="submit" disabled={busy || !sel.available} data-testid="btn-run-tool">{busy ? <Loader2 className="animate-spin" /> : <Play />} شغّل</Button>
              </form>
              {res && (
                <div className="space-y-2" data-testid="tool-result">
                  <div className="flex items-center gap-2 text-xs">
                    <Pill tone={res.ok ? "ok" : "bad"} dot>{res.ok ? "تم" : "لم ينجح"}</Pill>
                    <span className="text-muted-foreground font-mono" dir="ltr">{res.status} · {res.ms} ms</span>
                    <Button variant="ghost" size="sm" className="ms-auto h-7" onClick={() => { navigator.clipboard?.writeText(res.output); toast({ title: "نُسخ الناتج" }); }} data-testid="btn-copy-output"><Copy className="size-3.5" /> نسخ</Button>
                  </div>
                  <pre className="rounded-xl border bg-muted/40 p-3 text-[12.5px] leading-relaxed whitespace-pre-wrap break-words max-h-[55vh] overflow-auto scrollbar-thin" dir="auto" data-testid="tool-output">{res.output}</pre>
                </div>
              )}
            </div>
          )}
        </section>
      </div>
    </div>
  );
}

import * as React from "react";
import { ArrowUp, Beaker, ClipboardCheck, FileText, Loader2, Route as RouteIcon, Search as SearchIcon, Sparkles, Users, Wand2, Wrench } from "lucide-react";
import { queueTool } from "@/pages/Tools";
import { queueSearch } from "@/pages/Search";
import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useToast } from "@/hooks/use-toast";
import { AppCtx } from "@/App";
import { Pill } from "@/components/bits";
import { api, memorySpace, route, ROUTE_LABEL, saveSettings, settings, store, type RouteDecision } from "@/lib/api";
import { EXAMPLES, FORMAT_LABEL, RUN_STATUS, RUN_TONE, ago } from "@/lib/labels";

export async function startRun(opts: { goal: string; resume_from?: string | null; follow_up_of?: string | null; approve_plan?: boolean; scenario?: boolean }) {
  const s = settings();
  const body = {
    goal: opts.goal, provider: s.provider, api_key: s.provider === "byok" ? s.apiKey || null : null,
    base_url: s.provider === "byok" ? s.baseUrl || null : null, model: s.provider === "byok" ? s.model || null : null,
    max_agents: s.maxAgents ? Number(s.maxAgents) : null, memory_space: memorySpace(),
    scenario: !!opts.scenario, approve_plan: !!opts.approve_plan && !opts.resume_from && !opts.follow_up_of,
    resume_from: opts.resume_from || null, follow_up_of: opts.follow_up_of || null,
  };
  return api<{ id: string }>("/api/runs", { method: "POST", json: body, headers: s.execToken ? { "X-Exec-Token": s.execToken } : {} });
}

export default function Home() {
  const { go, reloadRuns, runs, health } = React.useContext(AppCtx);
  const { toast } = useToast();
  const [goal, setGoal] = React.useState(store.get("ah_draft", "") || "");
  const [approve, setApprove] = React.useState(settings().approvePlan);
  const [scenario, setScenario] = React.useState(false);
  const [busy, setBusy] = React.useState(false);
  type Mode = "auto" | "search" | "task";
  const [mode, setMode] = React.useState<Mode>(() => { const m = store.get("ah_mode", "auto"); return m === "search" || m === "task" ? m : "auto"; });
  const [preview, setPreview] = React.useState<RouteDecision | null>(null);
  React.useEffect(() => {  // the router's decision, shown while typing (deterministic, no model: cheap to ask)
    if (mode !== "auto" || goal.trim().length < 3) { setPreview(null); return; }
    const t = setTimeout(() => { route(goal.trim()).then(setPreview).catch(() => setPreview(null)); }, 350);
    return () => clearTimeout(t);
  }, [goal, mode]);
  React.useEffect(() => { store.set("ah_mode", mode); }, [mode]);
  const ta = React.useRef<HTMLTextAreaElement>(null);
  React.useEffect(() => { store.set("ah_draft", goal); const t = ta.current; if (t) { t.style.height = "auto"; t.style.height = Math.min(320, t.scrollHeight) + "px"; } }, [goal]);
  React.useEffect(() => { ta.current?.focus(); }, []);

  async function submit() {
    const g = goal.trim();
    if (!g) { ta.current?.focus(); toast({ title: mode === "search" ? "اكتب سؤالك أولًا" : "اكتب ما تريد إنجازه أولًا" }); return; }
    if (mode === "search") { queueSearch(g); setGoal(""); store.set("ah_draft", ""); go("search"); return; }
    if (mode === "auto") {  // smart routing: tools answer lookups directly; the agent team takes the rest
      let d: RouteDecision | null = null;
      try { d = await route(g); } catch { d = null; }
      const step = d?.tool_plan?.[0];
      if (d?.route === "tools" && step && step.available !== false) {
        setGoal(""); store.set("ah_draft", "");
        if (step.tool === "agos_search") { queueSearch(step.args.query || g); go("search"); }
        else { queueTool(step.tool, step.args); go("tools"); }
        return;
      }
    }
    const s = settings();
    if (s.provider === "byok" && !s.apiKey) { toast({ title: "أدخل مفتاح API في الإعدادات أو اختر نموذجًا آخر", variant: "destructive" }); go("settings"); return; }
    setBusy(true);
    try {
      saveSettings({ ...s, approvePlan: approve });
      const { id } = await startRun({ goal: g, approve_plan: approve, scenario });
      setGoal(""); store.set("ah_draft", "");
      toast({ title: "بدأ الفريق العمل" });
      reloadRuns(); go("run/" + id);
    } catch (e) {
      // a password in the goal: clear it from the box and the saved draft too, so it is not kept in this browser
      if ((e as any)?.data?.code === "goal_has_secret") { setGoal(""); store.set("ah_draft", ""); }
      toast({ title: "لم تبدأ المهمة", description: (e as Error).message, variant: "destructive" });
    }
    finally { setBusy(false); }
  }
  const hour = new Date().getHours();
  const hello = hour < 12 ? "صباح الخير" : hour < 18 ? "مساء الخير" : "مساء النور";
  const recent = runs.slice(0, 4);

  return (
    <div className="relative">
      <div className="absolute inset-x-0 top-0 h-[420px] glow pointer-events-none" />
      <div className="relative mx-auto max-w-3xl px-4 sm:px-6 pt-10 sm:pt-16 pb-10">
        <div className="text-center mb-7 rise">
          <p className="text-xs font-medium text-primary mb-2">{hello}</p>
          <h2 className="text-2xl sm:text-[28px] font-semibold tracking-tight text-balance">{mode === "search" ? "عمّ تبحث اليوم؟" : mode === "auto" ? "اطلب أي شيء" : "ماذا ننجز اليوم؟"}</h2>
          <p className="text-sm text-muted-foreground mt-2 max-w-lg mx-auto leading-relaxed">{mode === "search"
            ? "يبحث AGOS في عدة محركات، ويقرأ الصفحات، ويعطيك الخلاصة مع جدول مقارنة والمصادر خلال ثوانٍ، دون انتظار أي نموذج."
            : mode === "auto" ? "يختار المنسق الطريق بنفسه: سؤال أو بحث أو حساب تجيبه الأدوات فورًا دون نموذج، ومهمة تحتاج تفكيرًا أو بناءً يتولاها فريق وكلاء متخصصين يتحقق مدقق مستقل من كل نتيجة."
            : "صف هدفك كما تقوله لشخص. يخطط المنسق، ويوزع العمل على وكلاء متخصصين، ويتحقق من كل نتيجة قبل أن يسلمك ملفًا."}</p>
          <div className="mt-5 inline-flex rounded-full border bg-card p-1 text-[13px]" role="tablist" data-testid="mode-switch">
            {([["auto", "تلقائي", <RouteIcon key="a" className="size-3.5" />], ["search", "بحث سريع", <SearchIcon key="s" className="size-3.5" />], ["task", "مهمة لفريق الوكلاء", <Users key="u" className="size-3.5" />]] as const).map(([k, l, ic]) => (
              <button key={k} role="tab" aria-selected={mode === k} onClick={() => setMode(k)} className={`inline-flex items-center gap-1.5 rounded-full px-3.5 h-8 transition ${mode === k ? "bg-primary text-primary-foreground" : "text-muted-foreground hover:text-foreground"}`} data-testid={`mode-${k}`}>{ic}{l}</button>
            ))}
          </div>
        </div>

        <div className="rounded-2xl border bg-card shadow-[0_10px_40px_-12px_rgba(0,0,0,0.25)] focus-within:ring-1 focus-within:ring-ring transition rise" style={{ animationDelay: "60ms" }}>
          <textarea ref={ta} value={goal} onChange={(e) => setGoal(e.target.value)} rows={3} dir="auto"
            onKeyDown={(e) => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey || (mode === "search" && !e.shiftKey))) { e.preventDefault(); submit(); } }}
            placeholder={mode === "search" ? "مثال: أفضل أدوات الزحف على الويب مفتوحة المصدر لوكلاء الذكاء الاصطناعي" : "مثال: ادرس سوق المقاهي المختصة في جدة واقترح خطة إطلاق بميزانية 200 ألف ريال، وأعد تقريرًا ماليًا"}
            className="w-full resize-none bg-transparent px-4 sm:px-5 pt-4 pb-2 text-[15px] leading-relaxed outline-none placeholder:text-muted-foreground/70 min-h-[96px]" data-testid="input-goal" />
          <div className="flex flex-wrap items-center gap-2 px-3 sm:px-4 pb-3">
            {mode !== "search" ? <>
              <Toggle on={approve} set={setApprove} icon={<ClipboardCheck />} label="اعرض الخطة قبل التنفيذ" tip="لن يعمل أي وكيل قبل أن تعتمد الخطة، ويمكنك حذف مهام منها." id="approve" />
              <Toggle on={scenario} set={setScenario} icon={<Beaker />} label="مهمة تجريبية" tip="تُحفظ في الذاكرة كتجربة، ولا تُعامل كحقائق عنك." id="scenario" />
            </> : <span className="text-[11px] text-muted-foreground px-1">بحث بلا نموذج ذكاء اصطناعي · نتائج مقتبسة من صفحات حقيقية</span>}
            {mode === "auto" && preview && (
              <span className="inline-flex items-center gap-1.5 text-[11px] text-muted-foreground" title={preview.reason} data-testid="route-preview" data-route={preview.route}>
                {preview.route === "tools" ? <Wrench className="size-3.5" /> : <Users className="size-3.5" />}
                <Pill tone={preview.route === "tools" ? "ok" : preview.route === "hybrid" ? "warn" : "run"}>{ROUTE_LABEL[preview.route]}{preview.overridden ? " (يدوي)" : ""}</Pill>{preview.decided_by === "classifier" && <span className="text-[10px] rounded border px-1" data-testid="route-classifier" title={preview.classifier ? `قواعد: ${preview.classifier.rules.route} (${preview.classifier.rules.confidence})` : ""}>المصنّف</span>}
              </span>
            )}
            <div className="ms-auto flex items-center gap-2">
              <span className="hidden sm:inline text-[11px] text-muted-foreground" dir="ltr">{mode === "search" ? "Enter" : "Ctrl + Enter"}</span>
              <Button onClick={submit} disabled={busy} className="rounded-xl h-10 px-4" data-testid={mode === "search" ? "btn-quick-search" : "btn-start"}>
                {busy ? <Loader2 className="animate-spin" /> : mode === "search" ? <SearchIcon /> : <ArrowUp />} {mode === "search" ? "ابحث" : "ابدأ"}
              </Button>
            </div>
          </div>
        </div>

        <div className="grid grid-cols-1 min-[360px]:grid-cols-2 lg:grid-cols-4 gap-2.5 mt-4 rise" style={{ animationDelay: "120ms" }}>
          {EXAMPLES.map((x) => (
            <button key={x.t} onClick={() => { setGoal(x.d); ta.current?.focus(); }} className="group text-right rounded-xl border bg-card/60 hover:bg-card hover:border-primary/40 px-3.5 py-3 transition" data-testid={`example-${x.t}`}>
              <span className="flex items-center gap-1.5 text-[13px] font-medium"><Wand2 className="size-3.5 text-primary" />{x.t}</span>
              <span className="mt-1 block text-[11px] text-muted-foreground line-clamp-2 leading-relaxed">{x.d}</span>
            </button>
          ))}
        </div>

        {recent.length > 0 && (
          <div className="mt-10 rise" style={{ animationDelay: "180ms" }}>
            <div className="flex items-center justify-between mb-2"><h3 className="text-xs font-semibold text-muted-foreground">آخر المهام</h3></div>
            <div className="rounded-2xl border bg-card divide-y">
              {recent.map((r) => (
                <a key={r.id} href={`#/run/${r.id}`} className="flex items-center gap-3 px-4 py-3 hover:bg-muted/40 first:rounded-t-2xl last:rounded-b-2xl" data-testid={`recent-${r.id}`}>
                  <FileText className="size-4 text-muted-foreground shrink-0" />
                  <span className="truncate text-sm flex-1">{r.goal}</span>
                  <span className="hidden sm:inline text-[11px] text-muted-foreground">{ago(r.created_at)}</span>
                  <Pill tone={RUN_TONE[r.status] || "idle"} dot={r.status === "running"}>{RUN_STATUS[r.status] || r.status}</Pill>
                </a>
              ))}
            </div>
          </div>
        )}

        <SystemStrip health={health} />
      </div>
    </div>
  );
}

function Toggle({ on, set, icon, label, tip, id }: { on: boolean; set: (v: boolean) => void; icon: React.ReactNode; label: string; tip: string; id: string }) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <label htmlFor={id} className={`inline-flex items-center gap-2 rounded-full border px-3 h-8 text-xs cursor-pointer select-none transition [&_svg]:size-3.5 ${on ? "border-primary/50 bg-primary/10 text-primary" : "text-muted-foreground hover:text-foreground"}`}>
          {icon}{label}
          <Switch id={id} checked={on} onCheckedChange={set} className="scale-75 -me-1" data-testid={`switch-${id}`} />
        </label>
      </TooltipTrigger>
      <TooltipContent>{tip}</TooltipContent>
    </Tooltip>
  );
}

function SystemStrip({ health }: { health: any }) {
  const [fmts, setFmts] = React.useState<Record<string, boolean> | null>(null);
  React.useEffect(() => { api<any>("/api/formats").then((d) => setFmts(d.formats)).catch(() => setFmts(null)); }, []);
  if (!health) return null;
  const chain: string[] = health.models?.chain || [];
  const holds = Object.values(health.model_holds || {}) as any[];
  const until = holds.map((h: any) => h.until).filter(Boolean).sort().at(-1);
  const ok = Object.entries(fmts || {}).filter(([, v]) => v).map(([k]) => FORMAT_LABEL[k] || k);
  const items = [
    { k: "النماذج", v: chain.length ? (holds.length ? `محجوزة حتى ${new Date(until * 1000).toLocaleTimeString("ar-SA-u-nu-latn", { hour: "2-digit", minute: "2-digit" })}` : "مجانية أولًا · المدفوع " + (health.models?.paid_allowed ? "مسموح" : "محظور")) : "غير مهيأة", tone: chain.length ? (holds.length ? "warn" : "ok") : "bad" },
    { k: "Telegram", v: health.telegram?.enabled ? (health.telegram.linked ? "مربوط بحسابك" : "البوت مفعّل · اضغط Start فيه") : "غير مفعّل", tone: health.telegram?.enabled ? (health.telegram.linked ? "ok" : "warn") : "idle" },
    { k: "ملفات التقارير", v: ok.length ? ok.join(" · ") : "…", tone: ok.length ? "ok" : "idle" },
    { k: "الاستئناف التلقائي", v: health.auto_resume?.enabled ? "يكمل المهام بعد تجدد الحصة" : "معطّل", tone: health.auto_resume?.enabled ? "ok" : "idle" },
  ] as const;
  return (
    <div className="mt-10">
      <h3 className="text-xs font-semibold text-muted-foreground mb-2 flex items-center gap-1.5"><Sparkles className="size-3.5" />حالة النظام الآن</h3>
      <div className="grid sm:grid-cols-2 gap-2.5" data-testid="system-strip">
        {items.map((x) => (
          <a key={x.k} href="#/owner/overview" className="rounded-xl border bg-card/60 px-4 py-3 hover:bg-card transition">
            <div className="flex items-center justify-between"><span className="text-[13px] font-medium">{x.k}</span><Pill tone={x.tone as any} dot>{x.tone === "ok" ? "يعمل" : x.tone === "warn" ? "انتباه" : x.tone === "bad" ? "معطل" : "غير مفعّل"}</Pill></div>
            <p className="text-[11px] text-muted-foreground mt-1 truncate">{x.v}</p>
          </a>
        ))}
      </div>
    </div>
  );
}

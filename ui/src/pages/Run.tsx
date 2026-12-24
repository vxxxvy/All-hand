import * as React from "react";
import {
  AlertTriangle, Check, CheckCircle2, ChevronDown, Copy, Download, FileCheck2, Loader2, MessageSquareReply, Play, RefreshCw,
  RotateCcw, Send, Square, Users, Clock, Cpu, Link2, X,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { Skeleton } from "@/components/ui/skeleton";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { useToast } from "@/hooks/use-toast";
import { AppCtx } from "@/App";
import { Empty, Md, Pill, Section, useAsk } from "@/components/bits";
import { startRun } from "@/pages/Home";
import { api, download, ROUTE_LABEL, streamEvents } from "@/lib/api";
import {
  CLARIFY_LABEL, FORMAT_LABEL, LABEL, MINOR, PHASES, RESUMABLE, ROLE, RUN_STATUS, RUN_TONE, STATUS, eventTone, fmtN, fmtT, phaseName, phaseOf,
} from "@/lib/labels";
import { cn } from "@/lib/utils";

export default function RunView({ id }: { id: string }) {
  const { go, reloadRuns } = React.useContext(AppCtx);
  const { toast } = useToast();
  const ask = useAsk();
  const [r, setR] = React.useState<any>(null);
  const [err, setErr] = React.useState<string | null>(null);
  const [events, setEvents] = React.useState<any[]>([]);
  const [tab, setTab] = React.useState("result");
  const timer = React.useRef<any>(null);

  const refresh = React.useCallback(async () => {
    try { const d = await api(`/api/runs/${id}`); setR(d); setErr(null); if (d.events) setEvents(d.events); }
    catch (e) { setErr((e as Error).message); }
  }, [id]);
  const soon = React.useCallback(() => { clearTimeout(timer.current); timer.current = setTimeout(refresh, 500); }, [refresh]);

  React.useEffect(() => { refresh(); }, [refresh]);
  const running = r?.status === "running";
  React.useEffect(() => {
    if (!running) return;
    const stop = streamEvents(id, (e) => {
      setEvents((xs) => xs.some((x) => x.seq === e.seq) ? xs : [...xs, e]);
      if (!MINOR.has(e.type)) soon();
      if (e.type === "run_finished") { setTimeout(refresh, 400); reloadRuns(); }
    }, () => setTimeout(refresh, 300));
    const poll = setInterval(refresh, 8000);
    return () => { stop(); clearInterval(poll); };
  }, [id, running, refresh, soon, reloadRuns]);
  const wasRunning = React.useRef<boolean | null>(null);
  React.useEffect(() => {
    if (r == null) return;
    if (running && wasRunning.current === null && !r.result) setTab("tasks");  // opened while working: show progress
    if (!running && wasRunning.current) setTab("result");  // just finished: show the result and the files
    wasRunning.current = running;
  }, [running, r == null]); // eslint-disable-line

  if (err && !r) return <div className="p-6"><Empty icon={<AlertTriangle />} title="تعذر فتح هذه المهمة" text={err} action={<Button variant="outline" size="sm" onClick={() => go("")}>مهمة جديدة</Button>} /></div>;
  if (!r) return <div className="mx-auto max-w-4xl p-6 space-y-4"><Skeleton className="h-8 w-2/3" /><Skeleton className="h-4 w-1/3" /><Skeleton className="h-40 w-full" /></div>;

  const secs = Math.max(0, (r.finished_at || Date.now() / 1000) - r.created_at);
  const dur = secs >= 3600 ? `${(secs / 3600).toFixed(1)} س` : secs >= 90 ? `${Math.round(secs / 60)} د` : `${Math.round(secs)} ث`;
  const tasks = Object.values(r.tasks || {}) as any[];
  const resumable = RESUMABLE.includes(r.status);

  async function cancel() {
    if (!(await ask({ title: "إيقاف المهمة؟", text: "يُحفظ ما أُنجز، ويمكنك استكمالها لاحقًا.", ok: "أوقف", danger: true }))) return;
    try { await api(`/api/runs/${id}/cancel`, { method: "POST" }); toast({ title: "طُلب الإيقاف" }); soon(); }
    catch (e) { toast({ title: "تعذر الإيقاف", description: (e as Error).message, variant: "destructive" }); }
  }
  async function relaunch(kind: "resume" | "rerun") {
    try {
      const { id: nid } = await startRun(kind === "resume" ? { goal: r.goal, resume_from: id } : { goal: r.goal });
      toast({ title: kind === "resume" ? "يُستكمل العمل من حيث توقف" : "بدأت المهمة من جديد" }); reloadRuns(); go("run/" + nid);
    } catch (e) { toast({ title: "لم تبدأ", description: (e as Error).message, variant: "destructive" }); }
  }

  return (
    <div className="mx-auto max-w-5xl px-4 sm:px-6 py-6 space-y-5">
      <div className="space-y-3">
        <div className="flex flex-wrap items-center gap-2">
          <Pill tone={RUN_TONE[r.status] || "idle"} dot={running}>{RUN_STATUS[r.status] || r.status}</Pill>
          {r.verdict?.draft ? <Pill tone="bad">مسودة غير متحقق منها</Pill> : r.verdict?.score != null ? <Pill tone={r.verdict.pass ? "ok" : "bad"}>تحقق نهائي {r.verdict.score}/10</Pill> : null}
          {r.scenario && <Pill tone="warn">تجريبية</Pill>}
          {r.route_decision?.route && <Pill tone={r.route_decision.route === "hybrid" ? "warn" : "run"} title={r.route_decision.reason}><span data-testid="run-route">{ROUTE_LABEL[r.route_decision.route] || r.route_decision.route}</span></Pill>}
          {r.route_decision?.decided_by === "classifier" && <Pill tone="idle" title={r.route_decision.reason}><span data-testid="run-route-classifier">بقرار المصنّف</span></Pill>}
          {r.source === "telegram" && <Pill>من Telegram</Pill>}
          {r.source === "auto_resume" && <Pill>استئناف تلقائي</Pill>}
          <span className="text-[11px] text-muted-foreground font-mono" dir="ltr">{r.id}</span>
        </div>
        <h2 className="text-lg sm:text-xl font-semibold leading-relaxed text-balance" dir="auto" data-testid="run-goal">{r.goal}</h2>
        <div className="flex flex-wrap items-center gap-x-5 gap-y-1.5 text-xs text-muted-foreground">
          <span className="inline-flex items-center gap-1.5"><Clock className="size-3.5" />{fmtT(r.created_at)} · {dur}</span>
          <span className="inline-flex items-center gap-1.5"><CheckCircle2 className="size-3.5" /><span className="num">{r.tasks_done}/{r.tasks_total}</span> مهام متحقق منها</span>
          <span className="inline-flex items-center gap-1.5"><Users className="size-3.5" /><span className="num">{r.agents_spawned}</span> وكلاء</span>
          <span className="inline-flex items-center gap-1.5"><Cpu className="size-3.5" /><span className="num">{r.usage ? fmtN(r.usage.calls) : "…"}</span> ردود نموذج{r.llm?.provider ? ` · ${r.llm.provider}` : ""}</span>
        </div>
        <div className="flex flex-wrap gap-2">
          {running && <Button variant="outline" size="sm" onClick={cancel} data-testid="btn-cancel"><Square /> إيقاف</Button>}
          {resumable && <Button size="sm" onClick={() => relaunch("resume")} data-testid="btn-resume"><Play /> أكمل من حيث توقفت</Button>}
          {!running && <Button variant="outline" size="sm" onClick={() => relaunch("rerun")} data-testid="btn-rerun"><RotateCcw /> ابدأ من جديد</Button>}
          <Button variant="ghost" size="sm" onClick={refresh} data-testid="btn-refresh"><RefreshCw /> تحديث</Button>
        </div>
      </div>

      <Phases r={r} />
      <Waiting r={r} events={events} onDone={soon} />

      <Tabs value={tab} onValueChange={setTab} dir="rtl">
        <TabsList className="w-full sm:w-auto overflow-x-auto justify-start">
          <TabsTrigger value="result" data-testid="tab-result">النتيجة</TabsTrigger>
          <TabsTrigger value="tasks" data-testid="tab-tasks">المهام <span className="ms-1 num text-muted-foreground">{tasks.length || ""}</span></TabsTrigger>
          <TabsTrigger value="log" data-testid="tab-log">السجل الحي</TabsTrigger>
          <TabsTrigger value="evidence" data-testid="tab-evidence">المصادر</TabsTrigger>
        </TabsList>
        <TabsContent value="result" className="mt-4 space-y-4"><Result r={r} /></TabsContent>
        <TabsContent value="tasks" className="mt-4"><TaskBoard r={r} /></TabsContent>
        <TabsContent value="log" className="mt-4"><Log events={events} running={running} /></TabsContent>
        <TabsContent value="evidence" className="mt-4"><Evidence id={id} active={tab === "evidence"} /></TabsContent>
      </Tabs>
    </div>
  );
}

function Phases({ r }: { r: any }) {
  const { i, research } = phaseOf(r);
  const finished = ["done", "partial"].includes(r.status);
  const stopped = String(r.status).startsWith("paused") || ["interrupted", "cancelled"].includes(r.status);
  return (
    <ol className="grid grid-cols-5 gap-1 sm:gap-1.5" data-testid="phases">
      {PHASES.map((name, k) => {
        const st = finished || k < i ? "done" : k === i ? (stopped ? "stop" : r.status === "failed" ? "fail" : r.status === "running" ? "now" : "done") : "todo";
        return (
          <li key={name} className="space-y-1.5">
            <div className={cn("h-1.5 rounded-full", { done: "bg-primary", now: "bg-primary/60 pulse-dot", stop: "bg-[hsl(var(--warning))]", fail: "bg-destructive", todo: "bg-muted" }[st])} />
            <p className={cn("text-[10px] min-[360px]:text-[11px] truncate", st === "todo" ? "text-muted-foreground" : "text-foreground")}>{name}{k === 1 && !research && (k < i || finished) ? " (لا حاجة)" : ""}</p>
          </li>
        );
      })}
    </ol>
  );
}

/* everything that is waiting for the owner: request questions, the plan, an agent's question */
function Waiting({ r, events, onDone }: { r: any; events: any[]; onDone: () => void }) {
  const { toast } = useToast();
  const [answers, setAnswers] = React.useState<Record<string, string>>({});
  const [drop, setDrop] = React.useState<Set<string>>(new Set());
  const [note, setNote] = React.useState("");
  const [reply, setReply] = React.useState("");
  const [busy, setBusy] = React.useState(false);
  const running = r.status === "running";
  const answered = new Set(events.filter((e) => e.type === "owner_answered").map((e) => e.qid));
  const q = running ? [...events].reverse().find((e) => e.type === "owner_question" && !answered.has(e.qid) && !events.some((x) => x.seq > e.seq && (x.type === "owner_answered" || x.type === "owner_answer_timeout"))) : null;

  async function post(path: string, json: any, ok: string) {
    setBusy(true);
    try { await api(path, { method: "POST", json }); toast({ title: ok }); onDone(); }
    catch (e) { toast({ title: "لم يُرسل", description: (e as Error).message, variant: "destructive" }); }
    finally { setBusy(false); }
  }

  if (running && r.awaiting === "clarification") {
    const qs = r.brief?.missing || [];
    return (
      <Section title="يحتاج الفريق إجاباتك قبل البدء" desc="لن يُستهلك أي رد من النموذج قبل أن تجيب." className="border-primary/40 bg-primary/[0.04] rise">
        <div className="space-y-3">
          {qs.map((x: any) => (
            <label key={x.key} className="block space-y-1">
              <span className="text-sm font-medium">{x.question} {!x.blocking && <span className="text-xs text-muted-foreground">(اختياري)</span>}</span>
              {x.why && <span className="block text-xs text-muted-foreground">{x.why}</span>}
              <Input value={answers[x.key] || ""} onChange={(e) => setAnswers({ ...answers, [x.key]: e.target.value })} placeholder={x.example || ""} maxLength={300} data-testid={`clarify-${x.key}`} />
            </label>
          ))}
          <div className="flex flex-wrap gap-2 pt-1">
            <Button disabled={busy} onClick={() => post(`/api/runs/${r.id}/clarify`, { answers, assume: false }, "بدأ الفريق بمعلوماتك")} data-testid="btn-clarify"><Send /> ابدأ بهذه المعلومات</Button>
            <Button variant="outline" disabled={busy} onClick={() => post(`/api/runs/${r.id}/clarify`, { answers, assume: true }, "يتابع الفريق بافتراضات موسومة")} data-testid="btn-assume">تابع بافتراضات موسومة</Button>
          </div>
        </div>
      </Section>
    );
  }
  if (running && r.awaiting === "plan") {
    const tasks = (Object.values(r.tasks || {}) as any[]).filter((t) => !t.parent);
    return (
      <Section title="الخطة جاهزة وتنتظر اعتمادك" desc="أزل علامة أي مهمة لا تريدها. لن يعمل أي وكيل قبل قرارك." className="border-primary/40 bg-primary/[0.04] rise">
        <ul className="space-y-2">
          {tasks.map((t) => (
            <li key={t.id} className="rounded-xl border bg-card px-3 py-2.5">
              <label className="flex items-start gap-3 cursor-pointer">
                <Checkbox checked={!drop.has(t.id)} onCheckedChange={(v) => { const n = new Set(drop); v ? n.delete(t.id) : n.add(t.id); setDrop(n); }} className="mt-0.5" data-testid={`plan-${t.id}`} />
                <span className="min-w-0 flex-1">
                  <span className="text-sm font-medium">{t.title}</span>
                  <span className="ms-2 text-[11px] text-muted-foreground">{ROLE[t.role] || t.role}{t.depends_on?.length ? ` · يعتمد على ${t.depends_on.join("، ")}` : ""}</span>
                  <span className="block text-xs text-muted-foreground mt-1 line-clamp-2">{t.instructions}</span>
                </span>
              </label>
            </li>
          ))}
        </ul>
        <Textarea className="mt-3" value={note} onChange={(e) => setNote(e.target.value)} placeholder="ملاحظة يلتزم بها كل وكيل (اختياري)" maxLength={2000} data-testid="plan-note" />
        <div className="flex flex-wrap gap-2 mt-3">
          <Button disabled={busy} onClick={() => post(`/api/runs/${r.id}/plan`, { action: "approve", drop: [...drop], note: note || null }, "اعتُمدت الخطة")} data-testid="btn-approve"><Check /> اعتمد الخطة</Button>
          <Button variant="outline" disabled={busy} onClick={() => post(`/api/runs/${r.id}/plan`, { action: "reject", drop: [], note: null }, "رُفضت الخطة")} data-testid="btn-reject"><X /> ارفض</Button>
        </div>
      </Section>
    );
  }
  if (q) {
    return (
      <Section title="سؤال لك من الفريق" desc={q.sensitive ? "هذه قيمة حساسة: أرسلها في Telegram لتُحفظ في الخزنة ولا يراها أي وكيل." : "أجب هنا أو في Telegram؛ يصل أول رد."} className="border-primary/40 bg-primary/[0.04] rise">
        <p className="text-sm leading-relaxed" dir="auto">{q.question}</p>
        {!q.sensitive && (
          <div className="flex gap-2 mt-3">
            <Input value={reply} onChange={(e) => setReply(e.target.value)} placeholder="اكتب ردك" maxLength={2000} data-testid="input-owner-answer" />
            <Button disabled={busy || !reply.trim()} onClick={() => post(`/api/runs/${r.id}/answer`, { qid: q.qid, text: reply.trim() }, "وصلت إجابتك")} data-testid="btn-owner-answer"><MessageSquareReply /> أرسل</Button>
          </div>
        )}
      </Section>
    );
  }
  return null;
}

function Result({ r }: { r: any }) {
  const { go, reloadRuns } = React.useContext(AppCtx);
  const { toast } = useToast();
  const [follow, setFollow] = React.useState("");
  const running = r.status === "running";
  const file = (r.files || [])[0];
  const notes: React.ReactNode[] = [];
  if (r.status === "interrupted") notes.push(<Note key="i" tone="bad" text="انقطعت المهمة قبل أن تكتمل لأن الخادم أُعيد تشغيله. ما يظهر هو آخر ما حُفظ، ويمكنك استكمالها." />);
  if (r.pause && String(r.status).startsWith("paused")) {
    const k = r.pause.kept || {};
    if (r.pause.offline_draft) notes.push(<Note key="o" tone="ok" text={`أنجز AGOS هذه النتيجة بلا ذكاء اصطناعي: بحث بمحركات البحث، وقرأ ${k.readings ?? 0} مصدرًا مفيدًا، ونسخ منها الأرقام والجداول والمقتطفات كما وردت مع روابطها (الملف أدناه). النموذج غير متاح الآن، وعند عودته تُستكمل بالتحليل والمقارنة والمراجعة.${r.pause.resume_after ? ` يُتوقع توفره بعد ${fmtT(r.pause.resume_after)}.` : ""}`} />);
    else notes.push(<Note key="p" tone="warn" text={`توقفت مؤقتًا ولم تفشل. ${r.pause.message || ""} محفوظ: ${(k.tasks_done || []).length} مهام مكتملة و${k.readings ?? 0} مصادر مقروءة، عند مرحلة «${phaseName(r.pause.phase || r.pause.step)}».${r.pause.resume_after ? ` يُتوقع توفر النموذج بعد ${fmtT(r.pause.resume_after)}.` : ""}`} />);
  }
  if (r.saved === false) notes.push(<Note key="s" tone="bad" text="تعذر حفظ هذه المهمة في السجل الدائم. انسخ النتيجة إن احتجتها." />);
  if (r.follow_up_of) notes.push(<p key="f" className="text-xs text-muted-foreground">متابعة للمهمة <a className="text-primary" href={`#/run/${r.follow_up_of}`}>{r.follow_up_of}</a>.</p>);
  if (r.resumed?.from) notes.push(<p key="r" className="text-xs text-muted-foreground">استُكملت من <a className="text-primary" href={`#/run/${r.resumed.from}`}>{r.resumed.from}</a>، وأُعيد استخدام {r.resumed.reused?.length ?? 0} مهمة متحقق منها.</p>);

  async function sendFollow(text = follow) {
    if (!text.trim()) return;
    try { const { id } = await startRun({ goal: text.trim(), follow_up_of: r.id }); setFollow(""); toast({ title: "بدأت المتابعة على نتيجة هذه المهمة" }); reloadRuns(); go("run/" + id); }
    catch (e) { toast({ title: "لم تبدأ", description: (e as Error).message, variant: "destructive" }); }
  }
  const canFollow = !running && (!!r.result || (Object.values(r.tasks || {}) as any[]).some((t) => t.status === "done"));
  const sugg = ["لخّص التقرير في نقاط لمتخذ القرار", "أضف تحليلًا للمخاطر وخطط التخفيف", "حوّل خطة التنفيذ إلى جدول زمني أسبوعي"];

  return (
    <>
      {notes}
      {!running && r.result && <Downloads r={r} file={file} />}
      <div className="rounded-2xl border bg-card px-5 sm:px-7 py-6">
        {r.result ? <Md>{r.result}</Md> : running ? (
          <div className="space-y-3"><p className="text-sm text-muted-foreground flex items-center gap-2"><Loader2 className="size-4 animate-spin" />الفريق يعمل… تابع التقدم في «المهام» و«السجل الحي».</p><Skeleton className="h-4 w-full" /><Skeleton className="h-4 w-5/6" /><Skeleton className="h-4 w-2/3" /></div>
        ) : <p className="text-sm text-destructive">{r.error || "لا يوجد جواب لهذه المهمة."}</p>}
      </div>
      {canFollow && (
        <Section title="تابع على هذه النتيجة" desc="تُبنى المتابعة على ما أُنجز، ويُعاد فقط ما يتأثر بالتغيير.">
          <div className="flex flex-wrap gap-1.5 mb-3">{sugg.map((s) => <button key={s} onClick={() => setFollow(s)} className="rounded-full border px-3 py-1 text-xs hover:border-primary/50 hover:text-primary" data-testid="follow-suggestion">{s}</button>)}</div>
          <div className="flex gap-2">
            <Input value={follow} onChange={(e) => setFollow(e.target.value)} onKeyDown={(e) => e.key === "Enter" && sendFollow()} placeholder="مثال: غيّر الميزانية إلى 300 ألف ريال وحدّث النتائج المتأثرة" data-testid="input-follow" />
            <Button onClick={() => sendFollow()} disabled={!follow.trim()} data-testid="btn-follow"><Send /> تابع</Button>
          </div>
        </Section>
      )}
    </>
  );
}

function Note({ tone, text }: { tone: "warn" | "bad" | "ok"; text: string }) {
  return (
    <div className={cn("rounded-xl border px-4 py-3 text-sm leading-relaxed flex gap-2.5", tone === "bad" ? "border-destructive/30 bg-destructive/5" : tone === "warn" ? "border-[hsl(var(--warning)/0.35)] bg-[hsl(var(--warning)/0.06)]" : "border-[hsl(var(--success)/0.35)] bg-[hsl(var(--success)/0.06)]")}>
      <AlertTriangle className={cn("size-4 mt-0.5 shrink-0", tone === "bad" ? "text-destructive" : tone === "ok" ? "text-[hsl(var(--success))]" : "text-[hsl(var(--warning))]")} /><span>{text}</span>
    </div>
  );
}

function Downloads({ r, file }: { r: any; file: any }) {
  const { toast } = useToast();
  const [fmts, setFmts] = React.useState<Record<string, boolean> | null>(null);
  const [busy, setBusy] = React.useState<string | null>(null);
  const [last, setLast] = React.useState<any>(null);
  React.useEffect(() => { api<any>("/api/formats").then((d) => setFmts(d.formats)).catch(() => setFmts({ md: true })); }, []);
  async function get(fmt: string) {
    setBusy(fmt);
    try {
      const d = await download(`/api/runs/${r.id}/export?format=${fmt}`, `agos-${r.id}.${fmt}`);
      setLast({ ...d, fmt });
      toast({ title: `نُزّل ${d.name}`, description: `${(d.bytes / 1024).toFixed(1)} ك.ب · ${d.source === "stored" ? "الملف المحفوظ والمتحقق منه" : "أُعيد بناؤه من البيانات المحفوظة"}` });
    } catch (e) { toast({ title: "تعذر التنزيل", description: (e as Error).message, variant: "destructive" }); }
    finally { setBusy(null); }
  }
  async function copy() { try { await navigator.clipboard.writeText(r.result); toast({ title: "نُسخ التقرير" }); } catch { toast({ title: "تعذر النسخ", variant: "destructive" }); } }
  const list = Object.entries(fmts || {});
  return (
    <div className="rounded-2xl border bg-card p-4 sm:p-5" data-testid="downloads">
      <div className="flex flex-wrap items-start justify-between gap-3 mb-3">
        <div className="flex items-start gap-3">
          <div className={cn("size-10 rounded-xl grid place-items-center shrink-0", file?.verified ? "bg-[hsl(var(--success)/0.12)] text-[hsl(var(--success))]" : "bg-muted text-muted-foreground")}><FileCheck2 className="size-5" /></div>
          <div>
            <p className="text-sm font-medium">{file?.verified ? file.name : "التقرير"}</p>
            <p className="text-xs text-muted-foreground mt-0.5">{file?.verified ? <>تحقق النظام من الملف ({(file.bytes / 1024).toFixed(1)} ك.ب) · SHA-256 <span dir="ltr" className="font-mono">{String(file.sha256).slice(0, 12)}…</span></> : "يُبنى الملف من البيانات المحفوظة عند التنزيل."}</p>
          </div>
        </div>
        <Button variant="ghost" size="sm" onClick={copy} data-testid="btn-copy"><Copy /> نسخ النص</Button>
      </div>
      <div className="flex flex-wrap gap-2">
        {!fmts ? <Skeleton className="h-9 w-64" /> : list.map(([k, ok]) => (
          <Button key={k} variant="outline" size="sm" disabled={!ok || !!busy} onClick={() => get(k)} title={ok ? "" : "غير متاحة على هذا الخادم"} data-testid={`dl-${k}`}>
            {busy === k ? <Loader2 className="animate-spin" /> : <Download />} {FORMAT_LABEL[k] || k}
          </Button>
        ))}
      </div>
      {last && <p className="text-[11px] text-muted-foreground mt-3" data-testid="dl-proof">آخر تنزيل: <span dir="ltr">{last.name}</span> · {fmtN(last.bytes)} بايت{last.sha ? <> · SHA-256 <span dir="ltr" className="font-mono">{last.sha.slice(0, 16)}…</span></> : null}</p>}
    </div>
  );
}

function TaskBoard({ r }: { r: any }) {
  const tasks = Object.values(r.tasks || {}) as any[];
  if (!tasks.length) return r.status === "running"
    ? <div className="space-y-2"><Skeleton className="h-16 w-full" /><Skeleton className="h-16 w-4/5" /><p className="text-xs text-muted-foreground">المنسق يخطط…</p></div>
    : <Empty icon={<Users />} title="لا توجد مهام" text="لم تُنشأ خطة لهذه المهمة." />;
  return (
    <div className="space-y-2.5">
      {tasks.map((t) => {
        const last = t.attempts?.at(-1)?.verdict;
        const sc = last?.score != null ? Number(last.score) : null;
        const tone = t.status === "done" ? "ok" : t.status === "running" ? "run" : t.status === "failed" || t.status === "skipped" ? "bad" : "idle";
        return (
          <Collapsible key={t.id} className={cn("rounded-xl border bg-card", t.depth && "ms-6")}>
            <div className="flex items-start gap-3 px-4 py-3">
              <span className="text-[11px] font-mono text-muted-foreground mt-0.5" dir="ltr">{t.id}</span>
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="text-sm font-medium">{t.title}</span>
                  <Pill>{ROLE[t.role] || t.role}</Pill>
                  <Pill tone={tone as any} dot={t.status === "running"}>{STATUS[t.status] || t.status}</Pill>
                  {t.reused && <Pill>محفوظة</Pill>}
                </div>
                <div className="mt-1.5 flex flex-wrap items-center gap-3 text-[11px] text-muted-foreground">
                  <span>محاولات: <span className="num">{t.attempts?.length ?? 0}</span></span>
                  {t.depends_on?.length ? <span>يعتمد على: {t.depends_on.join("، ")}</span> : null}
                  {sc != null && <span className="inline-flex items-center gap-1.5">تقييم المدقق <span className="inline-block h-1.5 w-16 rounded-full bg-muted overflow-hidden"><span className="block h-full" style={{ width: `${sc * 10}%`, background: sc >= 7 ? "hsl(var(--success))" : sc >= 5 ? "hsl(var(--warning))" : "hsl(var(--destructive))" }} /></span><span className="num">{sc}/10</span></span>}
                </div>
                {last && !last.pass && last.issues?.length ? <p className="text-xs text-destructive mt-1.5">{last.issues.slice(0, 2).join(" · ")}</p> : null}
              </div>
              {t.output && <CollapsibleTrigger asChild><Button variant="ghost" size="sm" className="shrink-0" data-testid={`task-out-${t.id}`}>الناتج <ChevronDown /></Button></CollapsibleTrigger>}
            </div>
            {t.output && <CollapsibleContent className="border-t px-4 py-4"><Md>{t.output}</Md></CollapsibleContent>}
          </Collapsible>
        );
      })}
    </div>
  );
}

function Log({ events, running }: { events: any[]; running: boolean }) {
  const [all, setAll] = React.useState(false);
  const shown = [...events].reverse().filter((e) => all || !MINOR.has(e.type));
  return (
    <div className="rounded-2xl border bg-card">
      <div className="flex items-center justify-between px-4 py-3 border-b">
        <span className="text-xs text-muted-foreground flex items-center gap-2">{running && <span className="size-2 rounded-full bg-primary pulse-dot" />}{fmtN(events.length)} حدثًا</span>
        <div className="flex gap-1 text-xs">
          <button onClick={() => setAll(false)} className={cn("rounded-md px-2 py-1", !all ? "bg-muted font-medium" : "text-muted-foreground")} data-testid="log-key">المهم</button>
          <button onClick={() => setAll(true)} className={cn("rounded-md px-2 py-1", all ? "bg-muted font-medium" : "text-muted-foreground")} data-testid="log-all">الكل</button>
        </div>
      </div>
      <ol className="max-h-[60vh] overflow-y-auto scrollbar-thin divide-y" data-testid="log">
        {shown.length === 0 && <li className="px-4 py-8 text-center text-xs text-muted-foreground">لا أحداث بعد.</li>}
        {shown.map((e) => {
          let text: string; try { text = (LABEL[e.type] || (() => e.type))(e); } catch { text = e.type; }
          const tone = eventTone(e);
          return (
            <li key={e.seq ?? Math.random()} className="flex gap-3 px-4 py-2.5 text-[13px]">
              <span className="num text-[11px] text-muted-foreground w-12 shrink-0 pt-0.5" dir="ltr">{Number(e.t || 0).toFixed(1)}s</span>
              <span className={cn("mt-1.5 size-1.5 rounded-full shrink-0", { ok: "bg-[hsl(var(--success))]", bad: "bg-destructive", warn: "bg-[hsl(var(--warning))]", run: "bg-primary", idle: "bg-muted-foreground/40" }[tone])} />
              <span className={cn("leading-relaxed break-words min-w-0", MINOR.has(e.type) && "text-muted-foreground", tone === "bad" && "text-destructive")} dir="auto">{text}</span>
            </li>
          );
        })}
      </ol>
    </div>
  );
}

const STAGE_AR: Record<string, string> = { discovered: "عُثر عليه", opened: "فُتح", extracted: "استُخرج نصه", relevant: "ذو صلة", cited: "استُشهد به" };
function Evidence({ id, active }: { id: string; active: boolean }) {
  const [d, setD] = React.useState<any>(null);
  const [err, setErr] = React.useState<string | null>(null);
  React.useEffect(() => { if (active && !d) api(`/api/runs/${id}/evidence`).then(setD).catch((e) => setErr(e.message)); }, [active, id, d]);
  if (err) return <Empty icon={<AlertTriangle />} title="تعذر تحميل المصادر" text={err} />;
  if (!d) return <Skeleton className="h-40 w-full" />;
  const recs = d.records || [];
  if (!recs.length) return <Empty icon={<Link2 />} title="لا مصادر" text="لم تحتج هذه المهمة بحثًا على الويب، أو لم يُفتح أي مصدر." />;
  return (
    <div className="space-y-3">
      <div className="grid grid-cols-2 min-[420px]:grid-cols-3 sm:grid-cols-5 gap-2">
        {Object.entries(d.counts || {}).map(([k, v]) => (
          <div key={k} className="rounded-xl border bg-card px-3 py-2.5 text-center"><p className="text-lg font-semibold num">{fmtN(v)}</p><p className="text-[11px] text-muted-foreground">{STAGE_AR[k] || k}</p></div>
        ))}
      </div>
      <ul className="rounded-2xl border bg-card divide-y">
        {recs.map((x: any) => (
          <li key={x.url} className="px-4 py-3 flex items-start gap-3">
            <Pill tone={x.stage === "cited" ? "ok" : x.stage === "relevant" ? "run" : x.failure ? "bad" : "idle"}>{STAGE_AR[x.stage] || x.stage || "—"}</Pill>
            <div className="min-w-0 flex-1">
              <a href={x.url} target="_blank" rel="noopener noreferrer" className="text-sm hover:text-primary line-clamp-1" dir="auto">{x.titles?.[0] || x.url}</a>
              <p className="text-[11px] text-muted-foreground truncate" dir="ltr">{x.url}</p>
              {(x.publisher || x.published || x.failure) && <p className="text-[11px] text-muted-foreground mt-0.5">{[x.publisher, x.published, x.failure && `سبب الفشل: ${x.failure}`].filter(Boolean).join(" · ")}</p>}
            </div>
          </li>
        ))}
      </ul>
    </div>
  );
}

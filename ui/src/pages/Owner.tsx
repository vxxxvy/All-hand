import * as React from "react";
import {
  Activity, Check, ExternalLink, KeyRound, Loader2, Mail, MessageCircle, PlugZap, RefreshCw, Send, ShieldCheck, Trash2, Wrench, X, Inbox, Phone, Plus,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import { Skeleton } from "@/components/ui/skeleton";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { useToast } from "@/hooks/use-toast";
import { AppCtx } from "@/App";
import { Empty, Pill, Section, useAsk } from "@/components/bits";
import { api, HEALTH_DETAILS } from "@/lib/api";
import { fmtN, fmtT } from "@/lib/labels";
import { cn } from "@/lib/utils";

const TABS: [string, string, React.ElementType][] = [
  ["overview", "حالة النظام", Activity], ["telegram", "Telegram", MessageCircle], ["requests", "طلبات الموافقة", Inbox], ["whatsapp", "WhatsApp", Phone],
  ["secrets", "الخزنة", KeyRound], ["google", "Google والبريد", Mail], ["tools", "الأدوات", Wrench], ["security", "الأمان", ShieldCheck],
];

export default function Owner({ tab }: { tab: string }) {
  const { go } = React.useContext(AppCtx);
  const t = TABS.some(([k]) => k === tab) ? tab : "overview";
  return (
    <div className="mx-auto max-w-5xl px-4 sm:px-6 py-6 space-y-5">
      <div>
        <h2 className="text-xl font-semibold">لوحة المالك</h2>
        <p className="text-sm text-muted-foreground mt-1">كل ما هنا متصل بالخادم مباشرة. جلسات المتصفح المصرّح بها في صفحة «العمليات».</p>
      </div>
      <nav className="flex gap-1 overflow-x-auto scrollbar-thin -mx-1 px-1 pb-1" data-testid="owner-tabs">
        {TABS.map(([k, n, I]) => (
          <button key={k} onClick={() => go("owner/" + k)} data-testid={`otab-${k}`}
            className={cn("shrink-0 inline-flex items-center gap-2 rounded-lg px-3 py-2 text-sm transition-colors", t === k ? "bg-primary/10 text-primary font-medium" : "text-muted-foreground hover:bg-muted hover:text-foreground")}>
            <I className="size-4" />{n}
          </button>
        ))}
      </nav>
      {t === "overview" && <Overview />}
      {t === "telegram" && <Telegram />}
      {t === "requests" && <Requests />}
      {t === "whatsapp" && <WhatsApp />}
      {t === "secrets" && <Secrets />}
      {t === "google" && <Google />}
      {t === "tools" && <Tools />}
      {t === "security" && <Security />}
    </div>
  );
}

function useLoad<T = any>(path: string) {
  const [d, setD] = React.useState<T | null>(null);
  const [err, setErr] = React.useState<string | null>(null);
  const load = React.useCallback(async () => { try { setD(await api<T>(path)); setErr(null); } catch (e) { setErr((e as Error).message); } }, [path]);
  React.useEffect(() => { load(); }, [load]);
  return { d, err, load };
}
function useAct(after?: () => void) {
  const { toast } = useToast();
  const [busy, setBusy] = React.useState<string | null>(null);
  return {
    busy,
    run: async (key: string, fn: () => Promise<any>, ok: string | ((r: any) => string)) => {
      setBusy(key);
      try { const r = await fn(); toast({ title: typeof ok === "function" ? ok(r) : ok }); after?.(); return r; }
      catch (e) { toast({ title: "لم يُنفذ", description: (e as Error).message, variant: "destructive" }); return null; }
      finally { setBusy(null); }
    },
  };
}
const Loading = () => <div className="space-y-2"><Skeleton className="h-20" /><Skeleton className="h-20" /></div>;
const Err = ({ text, retry }: { text: string; retry: () => void }) => <Empty icon={<X />} title="تعذر التحميل" text={text} action={<Button size="sm" variant="outline" onClick={retry}><RefreshCw /> أعد المحاولة</Button>} />;
const agoAr = (s: string) => s.replace(/\((\d+(?:\.\d+)?)h ago\)/, (_, h) => `(قبل ${Number(h).toLocaleString("ar-SA-u-nu-latn")} ساعة)`);

function Stat({ label, value, tone }: { label: string; value: React.ReactNode; tone?: "ok" | "bad" | "warn" }) {
  return (
    <div className="rounded-xl border bg-card px-4 py-3">
      <p className="text-xs text-muted-foreground">{label}</p>
      <p className={cn("text-sm font-medium mt-1", tone === "ok" && "text-[hsl(var(--success))]", tone === "bad" && "text-destructive", tone === "warn" && "text-[hsl(var(--warning))]")}>{value}</p>
    </div>
  );
}

function Overview() {
  const { d: h, err, load } = useLoad<any>(HEALTH_DETAILS);
  if (err) return <Err text={err} retry={load} />;
  if (!h) return <Loading />;
  const holds = Object.entries(h.model_holds || {}) as [string, any][];
  const comps = Object.entries(h.monitor?.components || {}) as [string, any][];
  const ar = h.auto_resume || {};
  return (
    <div className="space-y-5">
      <div className="grid grid-cols-1 min-[360px]:grid-cols-2 lg:grid-cols-4 gap-2.5">
        <Stat label="الخادم" value={`يعمل منذ ${Math.round(h.uptime_s / 3600)} ساعة · الإصدار ${(h.build?.commit || "unknown").slice(0, 8)}`} tone="ok" />
        <Stat label="مهام تعمل الآن" value={fmtN(h.runs_live)} />
        <Stat label="السجل الدائم" value={h.history === "supabase" ? "قاعدة البيانات" : "الذاكرة المؤقتة"} tone={h.history === "supabase" ? "ok" : "warn"} />
        <Stat label="النماذج المدفوعة" value={h.models?.paid_allowed ? "مسموحة" : "ممنوعة (مجاني فقط)"} tone={h.models?.paid_allowed ? "warn" : "ok"} />
      </div>
      <Section title="النماذج" desc={`سلسلة المزودين: ${(h.models?.chain || []).join("، ") || "لا يوجد"}`}>
        {holds.length === 0 ? <p className="text-sm text-muted-foreground">لا يوجد مزود موقوف حاليًا.</p> : (
          <ul className="space-y-2">{holds.map(([u, x]) => (
            <li key={u} className="flex flex-wrap items-center gap-2 text-sm"><Pill tone="warn">{x.kind === "quota" ? "حصة منتهية" : "موقوف"}</Pill><span dir="ltr" className="text-xs text-muted-foreground">{u}</span><span className="text-xs">حتى {fmtT(x.until)}</span></li>
          ))}</ul>
        )}
      </Section>
      <Section title="الاستئناف التلقائي" desc={ar.enabled ? "يستكمل المهام المتوقفة بسبب الحصة عند عودة النموذج." : "متوقف."}>
        <div className="space-y-2 text-sm">
          {ar.free_hold_until > Date.now() / 1000 && <p>النماذج المجانية متوقفة حتى <b>{fmtT(ar.free_hold_until)}</b>؛ لن يُستأنف شيء قبل ذلك.</p>}
          {Object.keys(ar.waiting || {}).length ? (
            <ul className="space-y-1">{Object.entries(ar.waiting).map(([id, why]: any) => <li key={id}><a href={`#/run/${id}`} className="text-primary font-mono text-xs" dir="ltr">{id}</a> <span className="text-xs text-muted-foreground">— {String(why)}</span></li>)}</ul>
          ) : <p className="text-muted-foreground">لا توجد مهام بانتظار الاستئناف.</p>}
          {ar.resumed?.length ? <p className="text-xs text-muted-foreground">آخر ما استُؤنف: {ar.resumed.map((x: any) => x.run || x.id || JSON.stringify(x)).join("، ")}</p> : null}
        </div>
      </Section>
      <Section title="المراقبة" desc={h.monitor?.enabled ? `آخر فحص ${fmtT(h.monitor.last_check)}` : "المراقبة غير مفعّلة على هذا الخادم."}
        actions={<Button size="sm" variant="ghost" onClick={load}><RefreshCw /> تحديث</Button>}>
        {comps.length ? (
          <ul className="grid sm:grid-cols-2 gap-2">{comps.map(([k, c]) => (
            <li key={k} className="flex items-center gap-2 rounded-lg border px-3 py-2 text-sm"><Pill tone={c.ok ? "ok" : "bad"}>{c.ok ? "سليم" : "عطل"}</Pill><span>{COMP[k] || k}</span><span className="ms-auto text-xs text-muted-foreground truncate" dir="auto">{agoAr(String(c.detail || ""))}</span></li>
          ))}</ul>
        ) : <p className="text-sm text-muted-foreground">لا توجد نتائج فحص بعد.</p>}
      </Section>
      <Fleet />
    </div>
  );
}

function Fleet() {
  const [d, setD] = React.useState<any>(null);
  const [busy, setBusy] = React.useState(false);
  const [err, setErr] = React.useState("");
  const [open, setOpen] = React.useState<string>("");
  React.useEffect(() => { api("/api/admin/fleet").then((x: any) => x?.total && setD(x)).catch(() => {}); }, []);
  async function go() {
    setBusy(true); setErr("");
    try { setD(await api("/api/admin/fleet", { method: "POST" })); } catch (e: any) { setErr(String(e?.message || e)); }
    setBusy(false);
  }
  const groups = Object.entries(d?.groups || {}) as [string, any][];
  return (
    <Section title="المشاريع والأدوات مفتوحة المصدر" desc={d?.total ? `آخر تشغيل جماعي ${fmtT(d.at)}: ${fmtN(d.ok)} من ${fmtN(d.total)} أجابت في ${d.seconds} ثانية` : "يشغّل AGOS كل مكوّن بمهمة حقيقية صغيرة في الوقت نفسه ويعرض نتيجة كل واحد. لا يستهلك نماذج مدفوعة."}
      actions={<Button size="sm" disabled={busy} onClick={go} data-testid="fleet-run"><RefreshCw className={busy ? "animate-spin" : ""} /> {busy ? "يعمل الكل الآن…" : "شغّل الكل"}</Button>}>
      {err && <p className="text-sm text-destructive">{err}</p>}
      {groups.length ? (
        <div className="space-y-2" data-testid="fleet-groups">{groups.map(([k, g]) => (
          <div key={k} className="rounded-lg border">
            <button className="w-full flex items-center gap-2 px-3 py-2 text-sm" onClick={() => setOpen(open === k ? "" : k)}>
              <Pill tone={g.ok === g.total ? "ok" : g.ok ? "warn" : "bad"}>{fmtN(g.ok)}/{fmtN(g.total)}</Pill><span className="font-medium">{g.name}</span>
              <span className="ms-auto text-xs text-muted-foreground">{open === k ? "إخفاء" : "التفاصيل"}</span>
            </button>
            {open === k && <ul className="divide-y border-t">{(d.parts || []).filter((p: any) => p.group === k).map((p: any) => (
              <li key={p.name} className="flex flex-wrap items-center gap-2 px-3 py-1.5 text-xs">
                <Pill tone={p.ok ? "ok" : "bad"}>{p.ok ? "يعمل" : "عطل"}</Pill><span dir="auto" className="font-medium">{p.project}</span>
                {p.ms ? <span className="text-muted-foreground">{fmtN(p.ms)} م.ث</span> : null}
                <span dir="auto" className="basis-full sm:basis-auto sm:ms-auto text-muted-foreground break-all line-clamp-2">{p.detail}</span>
              </li>))}</ul>}
          </div>))}</div>
      ) : !busy && <p className="text-sm text-muted-foreground">لم يُشغَّل بعد.</p>}
    </Section>
  );
}
const COMP: Record<string, string> = { database: "قاعدة البيانات", browser: "المتصفح", sandbox: "بيئة التشغيل", vault: "الخزنة", backup: "النسخ الاحتياطي", offsite: "النسخة خارج الخادم", telegram: "Telegram", disk: "القرص" };

function Telegram() {
  const { d, err, load } = useLoad<any>("/api/admin/telegram");
  const { busy, run } = useAct(load);
  const ask = useAsk();
  const [tok, setTok] = React.useState("");
  const [tokMsg, setTokMsg] = React.useState<{ ok: boolean; text: string } | null>(null);
  if (err) return <Err text={err} retry={load} />;
  if (!d) return <Loading />;
  const lk = d.linked;
  async function saveToken() {
    setTokMsg(null);
    const r = await run("tok", () => api("/api/admin/telegram/token", { method: "PUT", json: { token: tok.trim() } }), (x) => `حُفظ الرمز وتم التحقق منه: @${x.bot}`);
    if (r) { setTok(""); setTokMsg({ ok: true, text: `حُفظ الرمز في الخزنة، وتحقق منه Telegram (البوت @${r.bot})، وضُبط الاستقبال.` }); }
    else setTokMsg({ ok: false, text: "لم يُحفظ الرمز. تحقق منه وأعد المحاولة؛ الرمز الحالي لم يتغير." });
  }
  return (
    <div className="space-y-5">
      <div className="grid grid-cols-1 min-[360px]:grid-cols-2 lg:grid-cols-4 gap-2.5">
        <Stat label="البوت" value={d.bot?.username ? <span dir="ltr">@{d.bot.username}</span> : d.configured ? "رمز غير صالح" : "غير مضبوط"} tone={d.bot?.username ? "ok" : "bad"} />
        <Stat label="الاستقبال (Webhook)" value={d.webhook?.set ? "يعمل" : "غير مضبوط"} tone={d.webhook?.set ? "ok" : "bad"} />
        <Stat label="حسابك" value={lk ? `مربوط${lk.username ? " @" + lk.username : ""}` : "لم يُربط بعد"} tone={lk ? "ok" : "warn"} />
        <Stat label="الرسائل" value={`${fmtN(d.stats?.received || 0)} واردة · ${fmtN(d.stats?.sent || 0)} صادرة`} />
      </div>
      {d.webhook?.last_error && <p className="text-xs text-destructive">آخر خطأ استقبال: {d.webhook.last_error}</p>}
      {!lk && d.bot?.username && (
        <Section title="اربط حسابك" desc="افتح البوت واضغط Start مرة واحدة؛ يتعرف AGOS على معرّفك ويربطه تلقائيًا.">
          <Button asChild><a href={`https://t.me/${d.bot.username}?start=hello`} target="_blank" rel="noopener noreferrer" data-testid="tg-open"><ExternalLink /> افتح @{d.bot.username}</a></Button>
        </Section>
      )}
      {lk && (
        <Section title="طريقة العمل من Telegram">
          <div className="space-y-4">
            <div className="flex items-center justify-between gap-4">
              <div><p className="text-sm font-medium">النموذج للمهام من Telegram</p><p className="text-xs text-muted-foreground">لا يُستخدم أي نموذج مدفوع في الحالتين.</p></div>
              <Select value={lk.provider} onValueChange={(v) => run("mode", () => api("/api/admin/telegram/mode", { method: "PUT", json: { provider: v, approve_plan: lk.approve_plan } }), "حُفظ")}>
                <SelectTrigger className="w-44" data-testid="tg-provider"><SelectValue /></SelectTrigger>
                <SelectContent><SelectItem value="auto">تلقائي (مجاني أولًا)</SelectItem><SelectItem value="free">مجاني فقط</SelectItem></SelectContent>
              </Select>
            </div>
            <div className="flex items-center justify-between gap-4">
              <div><p className="text-sm font-medium">اعرض الخطة عليّ قبل التنفيذ</p><p className="text-xs text-muted-foreground">تصلك الخطة في Telegram مع أزرار اعتماد.</p></div>
              <Switch checked={lk.approve_plan} onCheckedChange={(v) => run("mode", () => api("/api/admin/telegram/mode", { method: "PUT", json: { provider: lk.provider, approve_plan: v } }), "حُفظ")} data-testid="tg-approve" />
            </div>
            <Button variant="outline" size="sm" disabled={!!busy} data-testid="tg-unlink"
              onClick={async () => { if (await ask({ title: "فك ربط حسابك؟", text: "يعود الربط تلقائيًا عندما تضغط Start في البوت مجددًا.", ok: "فك الربط", danger: true })) run("unlink", () => api("/api/admin/telegram/unlink", { method: "POST" }), "فُك الربط"); }}>فك ربط الحساب</Button>
          </div>
        </Section>
      )}
      <Section title={d.configured ? "استبدال رمز البوت" : "رمز البوت"} desc="يُحفظ في الخزنة مشفرًا ولا يظهر مرة أخرى. يتحقق منه Telegram قبل الحفظ؛ إن رُفض لا يتغير الرمز الحالي.">
        <div className="flex flex-col sm:flex-row gap-2">
          <Input type="password" dir="ltr" autoComplete="off" value={tok} onChange={(e) => { setTok(e.target.value); setTokMsg(null); }} placeholder="123456789:AA..." data-testid="tg-token" />
          <Button disabled={tok.trim().length < 20 || !!busy} onClick={saveToken} data-testid="tg-save-token">{busy === "tok" ? <Loader2 className="animate-spin" /> : <Check />} تحقق واحفظ</Button>
        </div>
        {tokMsg && <p className={cn("text-sm mt-3", tokMsg.ok ? "text-[hsl(var(--success))]" : "text-destructive")} data-testid="tg-token-msg">{tokMsg.text}</p>}
        {d.configured && (
          <Button variant="ghost" size="sm" className="text-destructive mt-3" disabled={!!busy} data-testid="tg-disconnect"
            onClick={async () => { if (await ask({ title: "فصل البوت عن AGOS؟", text: "يُحذف الرمز والربط ويتوقف الاستقبال. تسجيل الدخول برمز Telegram سيتوقف أيضًا حتى تضيف رمزًا جديدًا.", ok: "افصل", danger: true })) run("disc", () => api("/api/admin/telegram/disconnect", { method: "POST" }), "فُصل البوت"); }}>
            <Trash2 /> فصل البوت
          </Button>
        )}
      </Section>
    </div>
  );
}

const REQ_ST: Record<string, [string, "ok" | "bad" | "warn" | "idle" | "run"]> = { pending: ["بانتظارك", "warn"], approved: ["موافق عليه", "run"], executing: ["قيد التنفيذ", "run"], done: ["نُفذ", "ok"], failed: ["فشل التنفيذ", "bad"], in_doubt: ["نتيجة غير معروفة: لم يُعَد التنفيذ", "warn"], rejected: ["مرفوض", "idle"], expired: ["انتهى", "idle"] };
function Requests() {
  const { d, err, load } = useLoad<any>("/api/admin/requests");
  const { busy, run } = useAct(load);
  const [reason, setReason] = React.useState<Record<string, string>>({});
  if (err) return <Err text={err} retry={load} />;
  if (!d) return <Loading />;
  const rs = d.requests || [];
  if (!rs.length) return <Empty icon={<Inbox />} title="لا طلبات" text="عندما يحتاج وكيل إذنك لإجراء له أثر خارجي يظهر الطلب هنا وفي Telegram." />;
  return (
    <ul className="space-y-2.5">
      {rs.map((r: any) => {
        const [st, tone] = REQ_ST[r.status] || [r.status, "idle"];
        return (
          <li key={r.id} className="rounded-xl border bg-card px-4 py-3">
            <div className="flex flex-wrap items-center gap-2">
              <Pill tone={tone}>{st}</Pill><span className="text-sm font-medium" dir="auto">{r.title}</span>
              <span className="ms-auto text-[11px] text-muted-foreground">{fmtT(r.created)}</span>
            </div>
            <p className="text-xs text-muted-foreground mt-1">{d.kinds?.[r.kind] || r.kind}{r.run_id ? <> · المهمة <a className="text-primary" href={`#/run/${r.run_id}`}>{r.run_id}</a></> : null}{r.decided_by ? ` · قرر: ${r.decided_by}` : ""}</p>
            {r.payload && <pre className="mt-2 max-h-40 overflow-auto rounded-lg bg-muted/60 p-2 text-[11px] leading-relaxed scrollbar-thin" dir="ltr">{JSON.stringify(r.payload, null, 2)}</pre>}
            {r.status === "pending" && (
              <div className="flex flex-col sm:flex-row gap-2 mt-3">
                <Button size="sm" disabled={!!busy} onClick={() => run(r.id, () => api(`/api/admin/requests/${r.id}/approve`, { method: "POST" }), "وافقت ونُفذ الطلب")} data-testid="req-approve"><Check /> وافق ونفّذ</Button>
                <Input className="h-9" value={reason[r.id] || ""} onChange={(e) => setReason({ ...reason, [r.id]: e.target.value })} placeholder="سبب الرفض (اختياري)" maxLength={300} />
                <Button size="sm" variant="outline" disabled={!!busy} onClick={() => run(r.id, () => api(`/api/admin/requests/${r.id}/reject`, { method: "POST", json: { reason: reason[r.id] || "" } }), "رُفض الطلب")} data-testid="req-reject"><X /> ارفض</Button>
              </div>
            )}
          </li>
        );
      })}
    </ul>
  );
}

const AUTO = new Set(["AUTH_SESSIONS", "OWNER_PROFILE", "TELEGRAM_LINK", "TELEGRAM_WEBHOOK_SECRET", "GOOGLE_REFRESH_TOKEN", "GOOGLE_ACCOUNT"]);
function Secrets() {
  const { d, err, load } = useLoad<any>("/api/admin/secrets");
  const { busy, run } = useAct(load);
  const ask = useAsk();
  const [name, setName] = React.useState("");
  const [val, setVal] = React.useState("");
  if (err) return <Err text={err} retry={load} />;
  if (!d) return <Loading />;
  if (!d.vault?.enabled) return <Empty icon={<KeyRound />} title="الخزنة غير مفعّلة" text="يلزم ضبط مفتاح التشفير على الخادم." />;
  const okName = /^[A-Z][A-Z0-9_]{1,63}$/.test(name);
  return (
    <div className="space-y-5">
      <Section title="إضافة أو تحديث سر" desc="القيمة تُشفّر ولا تُعرض أبدًا؛ تظهر فقط بصمة قصيرة للتأكد أنها تغيرت.">
        <div className="grid sm:grid-cols-[1fr_1.4fr_auto] gap-2">
          <Input dir="ltr" value={name} onChange={(e) => setName(e.target.value.toUpperCase())} placeholder="SECRET_NAME" data-testid="sec-name" />
          <Input dir="ltr" type="password" autoComplete="off" value={val} onChange={(e) => setVal(e.target.value)} placeholder="القيمة" data-testid="sec-value" />
          <Button disabled={!okName || !val || !!busy} onClick={async () => { const r = await run("put", () => api(`/api/admin/secrets/${name}`, { method: "PUT", json: { value: val } }), (x) => `حُفظ ${name} · بصمة ${x.secret?.fingerprint || ""}`); if (r) { setVal(""); setName(""); } }} data-testid="sec-save"><Check /> احفظ</Button>
        </div>
        {name && !okName && <p className="text-xs text-destructive mt-2">الاسم بحروف إنجليزية كبيرة وأرقام و _ فقط.</p>}
      </Section>
      <Section title={`الأسرار المحفوظة (${fmtN(d.secrets.length)})`}>
        <ul className="divide-y">
          {d.secrets.map((s: any) => (
            <li key={s.name} className="flex flex-wrap items-center gap-3 py-2.5">
              <span className="font-mono text-xs" dir="ltr">{s.name}</span>
              {AUTO.has(s.name) && <Pill>يديره AGOS</Pill>}
              <span className="text-[11px] text-muted-foreground">بصمة <span className="font-mono" dir="ltr">{s.fingerprint}</span> · {fmtT(s.updated)}</span>
              {!AUTO.has(s.name) && <Button size="sm" variant="ghost" className="ms-auto text-destructive" disabled={!!busy}
                onClick={async () => { if (await ask({ title: `حذف ${s.name}؟`, text: "أي ميزة تعتمد عليه ستتوقف.", ok: "احذف", danger: true })) run(s.name, () => api(`/api/admin/secrets/${s.name}`, { method: "DELETE" }), "حُذف"); }}><Trash2 /> احذف</Button>}
            </li>
          ))}
        </ul>
      </Section>
      {d.audit?.length ? (
        <Section title="سجل الخزنة">
          <ul className="space-y-1 text-xs text-muted-foreground max-h-56 overflow-y-auto scrollbar-thin">
            {d.audit.map((a: any, i: number) => <li key={i}><span className="num">{fmtT(a.at)}</span> · {a.op} · <span dir="ltr" className="font-mono">{a.name}</span> · {a.actor}</li>)}
          </ul>
        </Section>
      ) : null}
    </div>
  );
}

function Google() {
  // one Idempotency-Key per intended test, kept until a receipt arrives: a retry is replayed, never a second message
  const mailKey = React.useRef<string | null>(null);
  const { d, err, load } = useLoad<any>("/api/admin/google");
  const { busy, run } = useAct(load);
  const ask = useAsk();
  const [inbox, setInbox] = React.useState<any[] | null>(null);
  if (err) return <Err text={err} retry={load} />;
  if (!d) return <Loading />;
  return (
    <div className="space-y-5">
      <div className="grid grid-cols-1 min-[360px]:grid-cols-2 gap-2.5">
        <Stat label="تطبيق Google" value={d.client_configured ? "مضبوط" : "غير مضبوط"} tone={d.client_configured ? "ok" : "warn"} />
        <Stat label="الحساب" value={d.connected ? <span dir="ltr">{d.email}</span> : "غير مربوط"} tone={d.connected ? "ok" : "warn"} />
      </div>
      {!d.client_configured ? (
        <Section title="خطوة مطلوبة" desc="أضف GOOGLE_OAUTH_CLIENT_ID و GOOGLE_OAUTH_CLIENT_SECRET في الخزنة، وأضف عنوان العودة هذا في Google Cloud:">
          <code className="block rounded-lg bg-muted px-3 py-2 text-xs" dir="ltr">{d.redirect_uri}</code>
        </Section>
      ) : !d.connected ? (
        <Button disabled={!!busy} onClick={async () => { const r = await run("start", () => api("/api/admin/google/start", { method: "POST" }), "يُفتح Google لتأكيد الإذن"); if (r?.auth_url) window.location.href = r.auth_url; }} data-testid="g-connect"><PlugZap /> اربط حساب Google</Button>
      ) : (
        <div className="flex flex-wrap gap-2">
          <Button variant="outline" disabled={!!busy} onClick={async () => { const r = await run("inbox", () => api("/api/admin/mail/inbox?limit=10"), "جُلب البريد"); if (r) setInbox(r.messages); }} data-testid="g-inbox"><Inbox /> آخر الرسائل</Button>
          <Button variant="outline" disabled={!!busy} onClick={() => { mailKey.current = mailKey.current || "mt-" + crypto.randomUUID().replace(/-/g, ""); run("test", () => api("/api/admin/mail/test", { method: "POST", headers: { "Idempotency-Key": mailKey.current! } }), (r) => { mailKey.current = null; return `رسالة اختبار إلى ${r.to}: ${r.state === "confirmed" ? "أُكّد وصولها إلى «المرسل»" : "قبلها Gmail (لم يُؤكَّد بعد)"}${r.replayed ? " — نتيجة مسجلة سابقًا، لم تُرسل مرة ثانية" : ""}`; }); }} data-testid="g-test"><Send /> رسالة اختبار لنفسك</Button>
          <Button variant="ghost" className="text-destructive" disabled={!!busy} onClick={async () => { if (await ask({ title: "فصل حساب Google؟", ok: "افصل", danger: true })) run("disc", () => api("/api/admin/google/disconnect", { method: "POST" }), "فُصل الحساب"); }}><Trash2 /> افصل</Button>
        </div>
      )}
      {inbox && (
        <Section title="آخر الرسائل">
          {inbox.length === 0 ? <p className="text-sm text-muted-foreground">لا رسائل.</p> : (
            <ul className="divide-y">{inbox.map((m: any) => <li key={m.id} className="py-2"><p className="text-sm" dir="auto">{m.subject || "(بلا عنوان)"}</p><p className="text-xs text-muted-foreground" dir="auto">{m.from} · {m.date}</p></li>)}</ul>
          )}
        </Section>
      )}
    </div>
  );
}

function Tools() {
  const { d, err, load } = useLoad<any>("/api/admin/tools");
  const { busy, run } = useAct(load);
  const [q, setQ] = React.useState("");
  if (err) return <Err text={err} retry={load} />;
  if (!d) return <Loading />;
  const tools = (d.tools || []).filter((t: any) => !q || t.name.includes(q) || String(t.description).includes(q));
  return (
    <div className="space-y-5">
      <div className="flex items-center justify-between gap-3">
        <p className="text-sm text-muted-foreground">{fmtN(d.tools.length)} أداة. حدّد ما يعمل تلقائيًا وما يحتاج موافقتك.</p>
        <Input value={q} onChange={(e) => setQ(e.target.value)} placeholder="ابحث" className="w-44" />
      </div>
      <ul className="rounded-2xl border bg-card divide-y">
        {tools.map((t: any) => (
          <li key={t.name} className="flex flex-wrap items-center gap-3 px-4 py-3">
            <div className="min-w-0 flex-1">
              <p className="text-sm font-mono" dir="ltr">{t.name}</p>
              <p className="text-xs text-muted-foreground line-clamp-1">{d.side_effects?.[t.side_effect] || t.side_effect} · {t.description}</p>
            </div>
            <Select value={t.tier} onValueChange={(v) => run(t.name, () => api(`/api/admin/tools/${encodeURIComponent(t.name)}/policy`, { method: "PUT", json: { tier: v } }), "حُفظت السياسة")} disabled={!!busy}>
              <SelectTrigger className="w-40 h-8 text-xs"><SelectValue /></SelectTrigger>
              <SelectContent>{(t.allowed_tiers || []).map((k: string) => <SelectItem key={k} value={k}>{d.tiers?.[k] || k}</SelectItem>)}</SelectContent>
            </Select>
            {t.override && <Button size="sm" variant="ghost" disabled={!!busy} onClick={() => run(t.name, () => api(`/api/admin/tools/${encodeURIComponent(t.name)}/policy`, { method: "DELETE" }), "أُعيدت للافتراضي")}>افتراضي</Button>}
          </li>
        ))}
      </ul>
      <Discovered />
      <Runner />
      <Mcp />
      <ToolAudit />
    </div>
  );
}

function Security() {
  const { d, err, load } = useLoad<any>("/api/auth/me");
  const { busy, run } = useAct();
  const ask = useAsk();
  if (err) return <Err text={err} retry={load} />;
  if (!d) return <Loading />;
  return (
    <div className="space-y-5">
      <div className="grid grid-cols-1 min-[360px]:grid-cols-2 gap-2.5">
        <Stat label="تسجيل الدخول" value={d.enabled ? "برمز مؤقت عبر Telegram" : "غير مفعّل"} tone={d.enabled ? "ok" : "warn"} />
        <Stat label="الجلسات المفتوحة" value={fmtN(d.sessions)} />
      </div>
      <Section title="كيف يحمي AGOS دخولك" desc="">
        <ul className="text-sm leading-7 list-disc ps-5 text-muted-foreground">
          <li>يرسل البوت {d.bot ? <span dir="ltr">@{d.bot}</span> : null} رمزًا من 6 أرقام صالحًا 5 دقائق، إلى معرّف المالك فقط.</li>
          <li>خمس محاولات خاطئة تُبطل الرمز، مع حد للطلبات من كل عنوان.</li>
          <li>الجلسة في ملف تعريف محمي (HttpOnly) مدته 30 يومًا، ولا يُحفظ على الخادم إلا بصمته.</li>
        </ul>
      </Section>
      <Section title="إنهاء كل الجلسات" desc="يُسجَّل الخروج من كل الأجهزة، بما فيها هذا الجهاز.">
        <Button variant="outline" className="text-destructive" disabled={!!busy} data-testid="logout-all"
          onClick={async () => { if (await ask({ title: "إنهاء كل الجلسات؟", text: "ستحتاج رمزًا جديدًا على كل جهاز.", ok: "أنهِ الكل", danger: true })) { const r = await run("all", () => api("/api/auth/logout-all", { method: "POST" }), "أُنهيت كل الجلسات"); if (r) setTimeout(() => location.reload(), 600); } }}>
          <ShieldCheck /> أنهِ كل الجلسات
        </Button>
      </Section>
      <p className="text-xs text-muted-foreground"><Label className="text-xs">ملاحظة:</Label> رمز المالك القديم (للطوارئ) ما زال يعمل للوصول الإداري من سطر الأوامر فقط.</p>
    </div>
  );
}

function WhatsApp() {
  const { d, err, load } = useLoad<any>("/api/admin/whatsapp");
  const [inbox, setInbox] = React.useState<any[] | null>(null);
  const loadInbox = React.useCallback(async () => { try { setInbox((await api<any>("/api/admin/whatsapp/inbox?limit=30")).messages || []); } catch { setInbox([]); } }, []);
  React.useEffect(() => { if (d?.enabled) loadInbox(); }, [d?.enabled, loadInbox]);
  const { busy, run } = useAct(() => { load(); loadInbox(); });
  const [to, setTo] = React.useState("");
  const [text, setText] = React.useState("");
  if (err) return <Err text={err} retry={load} />;
  if (!d) return <Loading />;
  const u = d.usage || {};
  return (
    <div className="space-y-5" data-testid="wa">
      <div className="grid grid-cols-1 min-[360px]:grid-cols-3 gap-2.5">
        <Stat label="الحالة" value={d.enabled ? "مفعّل" : "غير مفعّل"} tone={d.enabled ? "ok" : "warn"} />
        <Stat label="أُرسل اليوم" value={<span className="num">{fmtN(u.sent_today || 0)} / {fmtN(u.daily_cap || 0)}</span>} />
        <Stat label="الرسائل المدفوعة" value={d.allow_paid ? "بموافقتك" : "محجوبة"} tone={d.allow_paid ? "warn" : "ok"} />
      </div>
      {!d.enabled ? (
        <Section title="خطوة مطلوبة" desc="احفظ هذه الأسرار في «الخزنة»، واضبط عنوان Webhook هذا في Meta:">
          <code className="block rounded-lg bg-muted px-3 py-2 text-xs break-all" dir="ltr">{d.webhook_url}</code>
          <div className="flex flex-wrap gap-1.5 mt-2">{(d.missing || []).map((n: string) => <code key={n} dir="ltr" className="rounded bg-muted px-1.5 py-0.5 text-[11px]">{n}</code>)}</div>
        </Section>
      ) : (
        <>
          <Section title="طلب إرسال رسالة" desc="يُسجَّل طلبًا في «طلبات الموافقة»، ولا يُرسل شيء قبل موافقتك.">
            <div className="space-y-2">
              <Input value={to} onChange={(e) => setTo(e.target.value)} placeholder="الرقم الدولي بلا + (مثل 9665…)" dir="ltr" inputMode="tel" data-testid="wa-to" />
              <Textarea value={text} onChange={(e) => setText(e.target.value)} placeholder="نص الرسالة" rows={3} data-testid="wa-text" />
              <Button disabled={!to.trim() || !text.trim() || !!busy} data-testid="wa-request"
                onClick={async () => { const r = await run("req", () => api("/api/admin/whatsapp/request", { method: "POST", json: { to: to.trim(), text: text.trim() } }), (x) => `سُجّل الطلب ${x.request?.id || ""} بانتظار موافقتك`); if (r) setText(""); }}>
                <Send /> سجّل الطلب
              </Button>
            </div>
          </Section>
          <Section title="الوارد" actions={<Button size="sm" variant="ghost" onClick={loadInbox}><RefreshCw /> حدّث</Button>}>
            {inbox === null ? <Skeleton className="h-10" /> : inbox.length === 0 ? <p className="text-sm text-muted-foreground">لا رسائل واردة بعد.</p> : (
              <ul className="divide-y">{inbox.map((m: any, i: number) => (
                <li key={m.id || i} className="py-2 flex flex-wrap items-start gap-2">
                  <div className="min-w-0 flex-1">
                    <p className="text-sm font-medium" dir="auto">{m.name || ""} <span dir="ltr" className="text-muted-foreground">+{m.from}</span></p>
                    <p className="text-sm" dir="auto">{m.text || `[${m.type}]`}</p>
                    <p className="text-[11px] text-muted-foreground">{fmtT(m.received)} · {m.window?.open ? `النافذة مفتوحة (${fmtN(Math.floor((m.window.seconds_left || 0) / 3600))} س)` : "النافذة مغلقة"}</p>
                  </div>
                  {m.window?.open && <Button size="sm" variant="outline" onClick={() => setTo(m.from)}>رد</Button>}
                </li>))}</ul>
            )}
          </Section>
        </>
      )}
    </div>
  );
}

function Mcp() {
  const { d, err, load } = useLoad<any>("/api/admin/mcp/servers");
  const { busy, run } = useAct(load);
  const ask = useAsk();
  const [f, setF] = React.useState({ name: "", transport: "http", url: "", hn: "", hv: "", cmd: "", roles: "" });
  const set = (k: string) => (e: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) => setF({ ...f, [k]: e.target.value });
  async function add() {
    const body: any = { name: f.name.trim(), transport: f.transport, roles: f.roles.split(/[,،]/).map((x) => x.trim()).filter(Boolean) };
    if (f.transport === "http") { body.url = f.url.trim(); if (f.hn.trim() && f.hv) body.headers = { [f.hn.trim()]: f.hv }; }
    else body.command = f.cmd.split("\n").map((x) => x.trim()).filter(Boolean);
    const r = await run("add", () => api("/api/admin/mcp/servers", { method: "POST", json: body }),
      (x) => x.server?.last_error ? `أُضيف ${x.server.name} وتعذّر جلب أدواته: ${x.server.last_error}` : `أُضيف ${x.server?.name} مع ${fmtN(x.server?.tools?.length || 0)} أداة (بموافقتك افتراضيًا)`);
    if (r) setF({ ...f, hv: "" });
  }
  return (
    <Section title="خوادم MCP" desc="أدوات خارجية متصلة. أدوات الخادم الجديد تحتاج موافقتك افتراضيًا." >
      {err ? <p className="text-sm text-destructive">{err}</p> : !d ? <Skeleton className="h-10" /> : d.servers.length === 0 ? <p className="text-sm text-muted-foreground">لا خوادم متصلة.{d.stdio_available ? "" : " (stdio غير متاح: بيئة التنفيذ غير مفعّلة)"}</p> : (
        <ul className="divide-y" data-testid="mcp-list">{d.servers.map((s: any) => (
          <li key={s.name} className="py-2 flex flex-wrap items-center gap-2">
            <div className="min-w-0 flex-1">
              <p className="text-sm"><span dir="ltr" className="font-mono">{s.name}</span> <span className="text-xs text-muted-foreground">{s.transport} · {fmtN(s.tools?.length || 0)} أداة{s.refreshed ? " · " + fmtT(s.refreshed) : ""}</span></p>
              <p className="text-[11px] text-muted-foreground truncate" dir="ltr">{s.url || (s.command || []).join(" ")}</p>
              {s.last_error && <p className="text-xs text-destructive" dir="auto">{s.last_error}</p>}
              {(s.rejected || []).length > 0 && <p className="text-xs text-muted-foreground">رُفضت {fmtN(s.rejected.length)} أداة لمخالفتها القيود.</p>}
            </div>
            <Button size="sm" variant="outline" disabled={!!busy} onClick={() => run(s.name, () => api(`/api/admin/mcp/servers/${encodeURIComponent(s.name)}/refresh`, { method: "POST" }), (x) => `${s.name}: ${fmtN(x.server?.tools?.length || 0)} أداة`)}><RefreshCw /> حدّث</Button>
            <Button size="sm" variant="ghost" className="text-destructive" disabled={!!busy} onClick={async () => { if (await ask({ title: `حذف خادم ${s.name}؟`, text: "تُحذف أدواته وأسراره.", ok: "احذف", danger: true })) run(s.name, () => api(`/api/admin/mcp/servers/${encodeURIComponent(s.name)}`, { method: "DELETE" }), "حُذف"); }}><Trash2 /> احذف</Button>
          </li>))}</ul>
      )}
      <div className="mt-4 grid gap-2 sm:grid-cols-2" data-testid="mcp-add">
        <div className="space-y-1"><Label>الاسم</Label><Input value={f.name} onChange={set("name")} dir="ltr" placeholder="my-server" /></div>
        <div className="space-y-1"><Label>النقل</Label>
          <Select value={f.transport} onValueChange={(v) => setF({ ...f, transport: v })}><SelectTrigger><SelectValue /></SelectTrigger>
            <SelectContent><SelectItem value="http">HTTP</SelectItem><SelectItem value="stdio" disabled={d && !d.stdio_available}>stdio</SelectItem></SelectContent></Select></div>
        {f.transport === "http" ? (<>
          <div className="space-y-1 sm:col-span-2"><Label>العنوان</Label><Input value={f.url} onChange={set("url")} dir="ltr" placeholder="https://…/mcp" /></div>
          <div className="space-y-1"><Label>اسم ترويسة المصادقة (اختياري)</Label><Input value={f.hn} onChange={set("hn")} dir="ltr" placeholder="Authorization" /></div>
          <div className="space-y-1"><Label>قيمتها (تُحفظ في الخزنة)</Label><Input type="password" value={f.hv} onChange={set("hv")} dir="ltr" autoComplete="off" /></div>
        </>) : (
          <div className="space-y-1 sm:col-span-2"><Label>الأمر (جزء في كل سطر)</Label><Textarea value={f.cmd} onChange={set("cmd")} dir="ltr" rows={3} /></div>
        )}
        <div className="space-y-1 sm:col-span-2"><Label>الأدوار المسموح لها (اختياري، مفصولة بفواصل)</Label><Input value={f.roles} onChange={set("roles")} /></div>
        <div className="sm:col-span-2"><Button disabled={!f.name.trim() || (f.transport === "http" ? !f.url.trim() : !f.cmd.trim()) || !!busy} onClick={add} data-testid="mcp-add-btn"><Plus /> أضف الخادم</Button></div>
      </div>
    </Section>
  );
}

const STATUS_AR: Record<string, string> = { active: "مفعّلة", changed: "تغيّرت: تنتظر قبولك", missing: "غير موجودة" };
function Discovered() {
  const { d, err, load } = useLoad<any>("/api/admin/tools/discovered");
  const { busy, run } = useAct(load);
  const [url, setUrl] = React.useState("");
  const summary = (x: any) => `اكتُشف ${fmtN(x.report?.found || 0)}: ${fmtN(x.report?.added?.length || 0)} جديدة، ${fmtN(x.report?.changed?.length || 0)} تغيّرت، ${fmtN(x.report?.errors?.length || 0)} خطأ`;
  return (
    <Section title="الأدوات المكتشفة" desc={d ? `مجلد الأدوات: ${d.tools_dir}${d.writable ? "" : " (غير قابل للكتابة)"} — local/ و oss/ وحزم agos.tools (على المشغّل الخاص) وخوادم MCP.` : ""}
      actions={<Button size="sm" variant="outline" disabled={!!busy} onClick={() => run("discover", () => api("/api/tools/discover", { method: "POST", json: {} }), summary)} data-testid="discover-btn"><RefreshCw /> اكتشف الآن</Button>}>
      {err ? <p className="text-sm text-destructive">{err}</p> : !d ? <Skeleton className="h-10" /> : (d.tools || []).length === 0 ? <p className="text-sm text-muted-foreground">لا أدوات مكتشفة بعد.</p> : (
        <ul className="divide-y" data-testid="discovered-list">{d.tools.map((t: any) => (
          <li key={t.name} className="py-2 flex flex-wrap items-center gap-2">
            <div className="min-w-0 flex-1">
              <p className="text-sm"><span dir="ltr" className="font-mono">{t.name}</span> <Pill tone={t.status === "active" ? "ok" : "warn"}>{STATUS_AR[t.status] || t.status}</Pill> <span className="text-xs text-muted-foreground">{t.side_effect} · {t.tier}</span></p>
              <p className="text-[11px] text-muted-foreground line-clamp-1" dir="auto">{t.description}</p>
            </div>
            {t.status === "changed" && <Button size="sm" variant="outline" disabled={!!busy} onClick={() => run(t.name, () => api("/api/tools/discover", { method: "POST", json: { accept: [t.name] } }), "قُبلت النسخة الجديدة")}><Check /> اقبل</Button>}
            {t.status === "active" && t.accepted_by === "discovery" && <Button size="sm" variant="outline" disabled={!!busy} data-testid={`accept-${t.name}`} title="وجدها الاكتشاف وحده: كل تشغيل ينتظر موافقتك حتى تقبلها" onClick={() => run(t.name, () => api("/api/tools/discover", { method: "POST", json: { accept: [t.name] } }), "قُبلت الأداة")}><Check /> اقبل الأداة</Button>}
          </li>))}</ul>
      )}
      {d && !d.git_import && <p className="mt-3 text-xs text-muted-foreground" dir="rtl" data-testid="git-import-hint">{d.git_import_hint}</p>}
      <div className="mt-3 flex flex-wrap gap-2" data-testid="tool-import">
        <Input value={url} onChange={(e) => setUrl(e.target.value)} dir="ltr" placeholder="https://github.com/owner/project" className="flex-1 min-w-[240px]" disabled={!d?.git_import} />
        <Button size="sm" data-testid="git-import-btn" disabled={!d?.git_import || !url.trim() || !!busy} title={d && !d.git_import ? d.git_import_hint : undefined} onClick={async () => { const r = await run("import", () => api("/api/admin/tools/import", { method: "POST", json: { kind: "git", url: url.trim() } }), (x) => `استُورد ${x.imported?.project}${x.imported?.has_declaration ? "" : " (بلا agos_tools.json بعد)"}`); if (r) setUrl(""); }}><Plus /> استورد مشروعًا</Button>
      </div>
    </Section>
  );
}

function Runner() {
  const { d, err, load } = useLoad<any>("/api/admin/runner");
  const { busy, run } = useAct(load);
  return (
    <Section title="المشغّل الخاص" desc="ينفّذ الأدوات المحلية ومشاريع المصدر المفتوح وحزم pip معزولة، بطلبات موقّعة، بلا شبكة ولا أسرار.">
      {err ? <p className="text-sm text-destructive">{err}</p> : !d ? <Skeleton className="h-10" /> : (
        <div className="flex flex-wrap items-center gap-2 text-sm" data-testid="runner-status">
          <Pill tone={d.configured ? "ok" : "warn"}>{d.configured ? "مضبوط" : "غير مضبوط"}</Pill>
          {d.contract_pinned && <Pill tone="run">العقد مثبّت</Pill>}
          <Button size="sm" variant="outline" disabled={!d.configured || !!busy} onClick={() => run("ping", () => api("/api/admin/runner/ping", { method: "POST" }), (x) => `يعمل: ${x.runner?.version || ""} خلال ${x.ms} ms`)}><PlugZap /> اختبر</Button>
        </div>
      )}
    </Section>
  );
}

function ToolAudit() {
  const { d, err, load } = useLoad<any>("/api/admin/tools/audit?limit=40");
  return (
    <Section title="سجل الأدوات" desc="الرفض وطلبات الموافقة والتنفيذ وتغييرات السياسة وMCP." actions={<Button size="sm" variant="ghost" onClick={load}><RefreshCw /> حدّث</Button>}>
      {err ? <p className="text-sm text-destructive">{err}</p> : !d ? <Skeleton className="h-10" /> : (d.audit || []).length === 0 ? <p className="text-sm text-muted-foreground">لا أحداث بعد.</p> : (
        <ul className="space-y-1 text-xs" data-testid="tool-audit">{d.audit.map((x: any, i: number) => (
          <li key={i} className="flex flex-wrap gap-1.5"><span className="text-muted-foreground">{fmtT(x.at)}</span><span>{x.event}</span><code dir="ltr">{x.tool}</code><span className="text-muted-foreground" dir="auto">{x.detail || ""}</span></li>))}</ul>
      )}
    </Section>
  );
}

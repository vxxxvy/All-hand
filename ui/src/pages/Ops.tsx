/* «عمليات AGOS»: every site AGOS has an account on, its secrets (with an honest lifecycle), notes, sessions and
   activity. Values never come to the page except through «إظهار» (owner signed in with Telegram, 30 s, audited). */
import * as React from "react";
import {
  Activity, ArrowRight, Ban, Eye, EyeOff, Globe, KeyRound, Info, LogIn, MonitorPlay, Plus, RefreshCw, ShieldCheck, Trash2, X,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { Skeleton } from "@/components/ui/skeleton";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { useToast } from "@/hooks/use-toast";
import { AppCtx } from "@/App";
import { Empty, Pill, useAsk } from "@/components/bits";
import { api } from "@/lib/api";
import { ago, fmtT, type Tone } from "@/lib/labels";
import { cn } from "@/lib/utils";

const STATE: Record<string, [string, Tone]> = {
  new: ["جديد", "idle"], unverified: ["غير متحقق", "warn"], verified: ["تم التحقق", "ok"], expired: ["منتهي", "bad"],
  consumed: ["مستهلك", "idle"], revoked: ["ملغى", "bad"], replaced: ["مستبدل", "idle"], disabled: ["معطل", "idle"],
};
const KIND: Record<string, string> = {
  password: "كلمة مرور", api_key: "مفتاح API", access_token: "رمز وصول", refresh_token: "رمز تجديد",
  client_secret: "سر عميل OAuth", otp: "رمز تحقق لمرة واحدة", cookie: "كوكي", other: "سر آخر",
};
const STATUS: Record<string, [string, Tone]> = {
  connected: ["جلسة نشطة", "ok"], verified: ["سر متحقق منه", "ok"], saved: ["أسرار محفوظة غير متحقق منها", "warn"],
  needs_secret: ["لا أسرار حية", "idle"], disabled: ["معطل", "idle"],
};
const ACTION: Record<string, string> = {
  created: "أُنشئ الحساب", secret_added: "أُضيف سر", secret_state: "تغيرت حالة سر", secret_check: "فحص سر",
  secret_revealed: "أُظهرت قيمة", secret_checked: "قُرئت القيمة للفحص", secret_used: "استُخدم سر", login_typed: "كُتب في نافذة الدخول", login_opened: "فُتحت نافذة الدخول",
  login_saved: "حُفظت جلسة", info_added: "أُضيفت معلومة", updated: "تحديث", site_changed: "تغير الموقع", disabled: "تعطيل", enabled: "تفعيل",
};
const LIVE = ["new", "unverified", "verified"];

export default function Ops({ id }: { id?: string }) {
  return id ? <AccountView key={id} id={id} /> : <AccountList />;
}

/* a local letter badge, not a favicon service: the list of the owner's sites is not sent to a third party */
function SiteIcon({ site, className }: { site: string; className?: string }) {
  if (site === "unsorted.agos") return <Globe className={cn("size-8 text-muted-foreground", className)} />;
  return <div className={cn("size-8 rounded-md bg-primary/10 text-primary grid place-items-center font-semibold uppercase", className)} dir="ltr">{site[0]}</div>;
}

function AccountList() {
  const { go } = React.useContext(AppCtx);
  const { toast } = useToast();
  const [d, setD] = React.useState<any>(null);
  const [err, setErr] = React.useState<string | null>(null);
  const [adding, setAdding] = React.useState(false);
  const [f, setF] = React.useState({ site: "", identifier: "", name: "" });
  const load = React.useCallback(async () => {
    try { setD(await api("/api/accounts")); setErr(null); } catch (e) { setErr((e as Error).message); }
  }, []);
  React.useEffect(() => { load(); }, [load]);
  async function create() {
    try {
      const a = await api<any>("/api/accounts", { method: "POST", json: f });
      toast({ title: "أُضيف الحساب" }); go("ops/" + a.id);
    } catch (e) { toast({ title: "لم يُضف", description: (e as Error).message, variant: "destructive" }); }
  }
  const list: any[] = d?.accounts || [];
  return (
    <div className="mx-auto max-w-5xl px-4 sm:px-6 py-6 space-y-5" data-testid="ops-page">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold">عمليات AGOS</h1>
          <p className="text-sm text-muted-foreground mt-1">المواقع التي لدى AGOS حساب فيها، وأسرارها وجلساتها ونشاطها. القيم مشفرة في الخزنة ولا تظهر هنا.</p>
        </div>
        <div className="flex gap-2">
          <Button variant="outline" size="sm" onClick={load}><RefreshCw />تحديث</Button>
          <Button size="sm" onClick={() => setAdding((x) => !x)} data-testid="ops-add"><Plus />إضافة موقع</Button>
        </div>
      </div>
      {adding && (
        <div className="rounded-xl border bg-card p-4 grid gap-3 sm:grid-cols-4 items-end" data-testid="ops-add-form">
          <label className="grid gap-1 text-sm">الموقع<Input dir="ltr" placeholder="github.com" value={f.site} onChange={(e) => setF({ ...f, site: e.target.value })} /></label>
          <label className="grid gap-1 text-sm">البريد أو اسم المستخدم<Input dir="ltr" value={f.identifier} onChange={(e) => setF({ ...f, identifier: e.target.value })} /></label>
          <label className="grid gap-1 text-sm">اسم ظاهر (اختياري)<Input value={f.name} onChange={(e) => setF({ ...f, name: e.target.value })} /></label>
          <div className="flex gap-2"><Button onClick={create} disabled={f.site.trim().length < 3}>حفظ</Button><Button variant="ghost" onClick={() => setAdding(false)}>إلغاء</Button></div>
        </div>
      )}
      {err && <p className="text-sm text-destructive">{err}</p>}
      {!d && !err && <div className="grid gap-3 sm:grid-cols-2"><Skeleton className="h-36" /><Skeleton className="h-36" /></div>}
      {d && !list.length && <Empty icon={<Globe />} title="لا توجد حسابات بعد" text="أضف موقعًا من الزر أعلاه، أو أرسل للبوت بريدًا وكلمة مرور: يحفظها AGOS هنا ويحذف رسالتك." />}
      <div className="grid gap-3 sm:grid-cols-2">
        {list.map((a) => {
          const [sl, st] = STATUS[a.status] || [a.status, "idle"];
          return (
            <button key={a.id} onClick={() => go("ops/" + a.id)} className="text-right rounded-xl border bg-card p-4 hover:border-primary/50 transition-colors space-y-3" data-testid={`acct-${a.id}`}>
              <div className="flex items-start gap-3">
                <SiteIcon site={a.site} />
                <div className="min-w-0 flex-1">
                  <div className="font-medium truncate">{a.name}</div>
                  <div className="text-xs text-muted-foreground truncate" dir="ltr">{a.site}{a.identifier_masked ? " · " + a.identifier_masked : ""}</div>
                </div>
                <Pill tone={st} dot>{sl}</Pill>
              </div>
              <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground num">
                <span>حية {a.counts.live}</span><span>متحقق {a.counts.verified}</span><span>مستهلكة {a.counts.spent}</span>
                <span>جلسات {a.counts.sessions}</span><span>معلومات {a.counts.info}</span><span>مهام {a.counts.runs}</span>
              </div>
              <div className="text-xs text-muted-foreground">أُضيف {fmtT(a.created)}{a.last_used ? " · آخر استخدام " + ago(a.last_used) : ""}{a.last_checked ? " · آخر فحص " + ago(a.last_checked) : ""}</div>
            </button>
          );
        })}
      </div>
    </div>
  );
}

function AccountView({ id }: { id: string }) {
  const { go } = React.useContext(AppCtx);
  const { toast } = useToast();
  const ask = useAsk();
  const [a, setA] = React.useState<any>(null);
  const [err, setErr] = React.useState<string | null>(null);
  const [tab, setTab] = React.useState("secrets");
  const [login, setLogin] = React.useState<string | null>(null);
  const load = React.useCallback(async () => {
    try { setA(await api("/api/accounts/" + id)); setErr(null); } catch (e) { setErr((e as Error).message); }
  }, [id]);
  React.useEffect(() => { load(); }, [load]);
  async function act(fn: () => Promise<any>, ok: string) {
    try { const r = await fn(); toast({ title: ok }); load(); return r; }
    catch (e) { toast({ title: "لم يُنفذ", description: (e as Error).message, variant: "destructive" }); return null; }
  }
  async function edit(field: "identifier" | "site" | "name", title: string) {
    const v = await ask({ title, input: a[field] === "unsorted.agos" ? "" : a[field] || "", ok: "حفظ" });
    if (typeof v === "string") act(() => api("/api/accounts/" + id, { method: "PATCH", json: { [field]: v } }), "حُفظ");
  }
  async function openLogin() {
    const r = await act(() => api<any>(`/api/accounts/${id}/login`, { method: "POST" }), "فُتحت نافذة الدخول");
    if (r?.login_id) setLogin(r.login_id);
  }
  if (err) return <div className="p-6 space-y-3"><p className="text-sm text-destructive">{err}</p><Button variant="outline" size="sm" onClick={() => go("ops")}>كل الحسابات</Button></div>;
  if (!a) return <div className="p-6"><Skeleton className="h-40" /></div>;
  const [sl, st] = STATUS[a.status] || [a.status, "idle"];
  const live = a.secrets.filter((s: any) => LIVE.includes(s.state)), spent = a.secrets.filter((s: any) => !LIVE.includes(s.state));
  const unsorted = a.site === "unsorted.agos";
  return (
    <div className="mx-auto max-w-5xl px-4 sm:px-6 py-6 space-y-5" data-testid="ops-account">
      <button onClick={() => go("ops")} className="text-sm text-muted-foreground inline-flex items-center gap-1 hover:text-foreground"><ArrowRight className="size-4" />عمليات AGOS</button>
      <div className="rounded-xl border bg-card p-4 space-y-4">
        <div className="flex flex-wrap items-start gap-3">
          <SiteIcon site={a.site} className="size-10" />
          <div className="min-w-0 flex-1">
            <h1 className="text-lg font-semibold">{a.name}</h1>
            <div className="text-sm text-muted-foreground" dir="ltr">{a.login_url}</div>
            <div className="text-sm mt-1">الحساب: <span dir="ltr">{a.identifier || "غير محدد"}</span></div>
          </div>
          <Pill tone={st} dot>{sl}</Pill>
        </div>
        <div className="grid gap-x-6 gap-y-1 text-xs text-muted-foreground sm:grid-cols-3">
          <span>طريقة الدخول: {a.auth.length ? a.auth.map((k: string) => k === "session" ? "جلسة متصفح" : KIND[k] || k).join("، ") : "لا شيء بعد"}</span>
          <span>أُضيف: {fmtT(a.created)}</span>
          <span>آخر استخدام: {a.last_used ? fmtT(a.last_used) : "لم يُستخدم"}</span>
          <span>آخر فحص: {a.last_checked ? fmtT(a.last_checked) : "لم يُفحص"}</span>
          <span className="num">الجلسات: {a.counts.sessions}</span>
          <span className="num">مهام استخدمته: {a.counts.runs}</span>
        </div>
        {unsorted && <p className="text-sm rounded-md bg-[hsl(var(--warning)/0.1)] p-2">لم يتعرف AGOS على موقع هذا السر. حدد الموقع ليمكن فحصه واستخدامه.</p>}
        <div className="flex flex-wrap gap-2">
          <Button size="sm" onClick={openLogin} disabled={a.disabled || unsorted} data-testid="ops-login"><LogIn />تسجيل الدخول</Button>
          <Button size="sm" variant="outline" onClick={() => edit("site", "نطاق الموقع (مثل google.com)")}><Globe />{unsorted ? "حدد الموقع" : "تغيير الموقع"}</Button>
          <Button size="sm" variant="outline" onClick={() => edit("identifier", "البريد أو اسم المستخدم")}>تعديل الحساب</Button>
          <Button size="sm" variant="outline" onClick={() => edit("name", "الاسم الظاهر")}>إعادة التسمية</Button>
          <Button size="sm" variant="outline" onClick={() => act(() => api("/api/accounts/" + id, { method: "PATCH", json: { disabled: !a.disabled } }), a.disabled ? "فُعّل" : "عُطّل")}>
            <Ban />{a.disabled ? "تفعيل" : "تعطيل"}</Button>
        </div>
      </div>
      {login && <LoginViewer aid={id} lid={login} account={a} onClose={() => { setLogin(null); load(); }} />}
      <Tabs value={tab} onValueChange={setTab} dir="rtl">
        <TabsList className="w-full sm:w-auto overflow-x-auto justify-start">
          <TabsTrigger value="secrets" data-testid="ops-tab-secrets">الأسرار</TabsTrigger>
          <TabsTrigger value="info" data-testid="ops-tab-info">المعلومات</TabsTrigger>
          <TabsTrigger value="live">الأسرار الحية <span className="num ms-1">{live.length}</span></TabsTrigger>
          <TabsTrigger value="spent">الأسرار المستهلكة <span className="num ms-1">{spent.length}</span></TabsTrigger>
          <TabsTrigger value="sessions">الجلسات</TabsTrigger>
          <TabsTrigger value="activity">النشاط</TabsTrigger>
        </TabsList>
        <TabsContent value="secrets" className="space-y-3">
          <AddSecret aid={id} onDone={load} />
          <SecretList aid={id} items={a.secrets} reload={load} />
        </TabsContent>
        <TabsContent value="live"><SecretList aid={id} items={live} reload={load} empty="لا أسرار حية." /></TabsContent>
        <TabsContent value="spent"><SecretList aid={id} items={spent} reload={load} empty="لا أسرار مستهلكة أو منتهية." /></TabsContent>
        <TabsContent value="info"><InfoTab aid={id} items={a.info} reload={load} /></TabsContent>
        <TabsContent value="sessions"><SessionsTab items={a.sessions} reload={load} /></TabsContent>
        <TabsContent value="activity"><ActivityTab items={a.activity} /></TabsContent>
      </Tabs>
    </div>
  );
}

function AddSecret({ aid, onDone }: { aid: string; onDone: () => void }) {
  const { toast } = useToast();
  const [kind, setKind] = React.useState("password");
  const [value, setValue] = React.useState("");
  const [label, setLabel] = React.useState("");
  async function save() {
    try {
      const r = await api<any>(`/api/accounts/${aid}/secrets`, { method: "POST", json: { kind, value, label } });
      setValue(""); setLabel("");
      toast({ title: r.duplicate ? "القيمة محفوظة من قبل" : "حُفظ في الخزنة" });
      onDone();
    } catch (e) { toast({ title: "لم يُحفظ", description: (e as Error).message, variant: "destructive" }); }
  }
  return (
    <div className="rounded-xl border bg-card p-3 grid gap-2 sm:grid-cols-[180px_1fr_160px_auto] items-end" data-testid="ops-add-secret">
      <Select value={kind} onValueChange={setKind} dir="rtl">
        <SelectTrigger><SelectValue /></SelectTrigger>
        <SelectContent>{Object.entries(KIND).map(([k, l]) => <SelectItem key={k} value={k}>{l}</SelectItem>)}</SelectContent>
      </Select>
      <Input type="password" dir="ltr" autoComplete="new-password" placeholder="القيمة" value={value} onChange={(e) => setValue(e.target.value)} data-testid="ops-secret-value" />
      <Input placeholder="وصف (اختياري)" value={label} onChange={(e) => setLabel(e.target.value)} />
      <Button onClick={save} disabled={!value}><KeyRound />حفظ</Button>
    </div>
  );
}

function SecretList({ aid, items, reload, empty }: { aid: string; items: any[]; reload: () => void; empty?: string }) {
  if (!items.length) return <p className="text-sm text-muted-foreground p-4">{empty || "لا أسرار بعد."}</p>;
  return <div className="space-y-2">{items.map((s) => <SecretRow key={s.n} aid={aid} s={s} reload={reload} />)}</div>;
}

function SecretRow({ aid, s, reload }: { aid: string; s: any; reload: () => void }) {
  const { toast } = useToast();
  const ask = useAsk();
  const { auth } = React.useContext(AppCtx);
  const [shown, setShown] = React.useState<string | null>(null);
  const [busy, setBusy] = React.useState(false);
  React.useEffect(() => { if (!shown) return; const t = setTimeout(() => setShown(null), 30000); return () => clearTimeout(t); }, [shown]);
  const [sl, st] = STATE[s.state] || [s.state, "idle"];
  const live = LIVE.includes(s.state);
  async function run(fn: () => Promise<any>, ok?: string) {
    setBusy(true);
    try { const r = await fn(); if (ok) toast({ title: ok }); reload(); return r; }
    catch (e) { toast({ title: "لم يُنفذ", description: (e as Error).message, variant: "destructive" }); return null; }
    finally { setBusy(false); }
  }
  async function reveal() {
    const r = await run(() => api<any>(`/api/accounts/${aid}/secrets/${s.n}/reveal`, { method: "POST" }));
    if (r?.value) setShown(r.value);
  }
  async function check() {
    const r = await run(() => api<any>(`/api/accounts/${aid}/secrets/${s.n}/check`, { method: "POST" }));
    if (r) toast({ title: r.ok === true ? "يعمل" : r.ok === false ? "لا يعمل" : "لم يُفحص", description: r.detail, variant: r.ok === false ? "destructive" : undefined });
  }
  async function setState(state: string) {
    const reason = await ask({ title: `تغيير الحالة إلى «${STATE[state][0]}»`, text: "سبب مختصر (اختياري)", input: "", ok: "تغيير", danger: state === "revoked" });
    if (reason === null || reason === false) return;
    run(() => api(`/api/accounts/${aid}/secrets/${s.n}/state`, { method: "POST", json: { state, reason: String(reason) } }), "تغيرت الحالة");
  }
  return (
    <div className={cn("rounded-lg border bg-card p-3 space-y-2", !live && "opacity-75")} data-testid={`secret-${s.n}`}>
      <div className="flex flex-wrap items-center gap-2">
        <KeyRound className="size-4 text-muted-foreground" />
        <span className="font-medium text-sm">{KIND[s.kind] || s.kind}</span>
        {s.label && <span className="text-sm text-muted-foreground">· {s.label}</span>}
        <span className="text-xs text-muted-foreground num" dir="ltr">#{s.fingerprint}</span>
        <Pill tone={st} className="ms-auto">{sl}</Pill>
      </div>
      {shown && <div className="flex items-center gap-2 rounded bg-muted p-2"><code dir="ltr" className="text-xs break-all flex-1" data-testid="secret-shown">{shown}</code>
        <Button size="sm" variant="ghost" onClick={() => setShown(null)}><EyeOff />إخفاء</Button></div>}
      <div className="text-xs text-muted-foreground flex flex-wrap gap-x-4 gap-y-1">
        <span>أُضيف {fmtT(s.created)}{s.source === "telegram" ? " من Telegram" : s.source === "web" ? " من الواجهة" : ""}</span>
        {s.last_used && <span>آخر استخدام {ago(s.last_used)}</span>}
        {s.last_checked && <span>آخر فحص {ago(s.last_checked)}: {s.check_detail}</span>}
        {s.reason && <span>السبب: {s.reason}</span>}
        {s.expires && <span>ينتهي {fmtT(s.expires)}</span>}
      </div>
      {live && (
        <div className="flex flex-wrap gap-2">
          {s.kind !== "otp" && <Button size="sm" variant="outline" disabled={busy || !auth?.enabled} onClick={reveal}
            title={auth?.enabled ? "تظهر 30 ثانية وتُسجل في النشاط" : "متاح بعد تسجيل الدخول بـ Telegram"}><Eye />إظهار 30 ثانية</Button>}
          <Button size="sm" variant="outline" disabled={busy || !s.checkable} onClick={check}
            title={s.checkable ? "يسأل الموقع رسميًا إن كان السر يعمل" : "لا توجد طريقة رسمية لفحص هذا النوع آليًا"}><ShieldCheck />فحص</Button>
          <Button size="sm" variant="outline" disabled={busy} onClick={() => setState("expired")}>تعليم كمنتهٍ</Button>
          <Button size="sm" variant="outline" disabled={busy} onClick={() => setState("disabled")}>تعطيل</Button>
          <Button size="sm" variant="outline" className="text-destructive" disabled={busy} onClick={() => setState("revoked")}><X />إلغاء</Button>
        </div>
      )}
      {s.state === "disabled" && <Button size="sm" variant="outline" disabled={busy} onClick={() => setState("unverified")}>إعادة تفعيل</Button>}
    </div>
  );
}

function InfoTab({ aid, items, reload }: { aid: string; items: any[]; reload: () => void }) {
  const { toast } = useToast();
  const [text, setText] = React.useState("");
  const [url, setUrl] = React.useState("");
  async function save() {
    try { await api(`/api/accounts/${aid}/info`, { method: "POST", json: { text, url } }); setText(""); setUrl(""); toast({ title: "أُضيفت" }); reload(); }
    catch (e) { toast({ title: "لم تُضف", description: (e as Error).message, variant: "destructive" }); }
  }
  return (
    <div className="space-y-3">
      <div className="rounded-xl border bg-card p-3 space-y-2">
        <Textarea placeholder="معلومة عن الحساب أو الموقع (لا تكتب هنا كلمات مرور أو مفاتيح)" value={text} onChange={(e) => setText(e.target.value)} />
        <div className="flex gap-2"><Input dir="ltr" placeholder="رابط المصدر (اختياري)" value={url} onChange={(e) => setUrl(e.target.value)} /><Button onClick={save} disabled={!text.trim()}><Info />إضافة</Button></div>
      </div>
      {!items.length && <p className="text-sm text-muted-foreground p-2">لا معلومات بعد.</p>}
      {items.map((i: any, k: number) => (
        <div key={k} className="rounded-lg border bg-card p-3 text-sm space-y-1">
          <p className="whitespace-pre-wrap">{i.text}</p>
          <div className="text-xs text-muted-foreground flex flex-wrap gap-3">
            <span>{fmtT(i.at)}</span><span>{i.source === "owner" ? "من المالك" : i.source}</span>
            {i.url && <a className="text-primary underline" href={i.url} target="_blank" rel="noreferrer" dir="ltr">{i.url}</a>}
            {i.run && <span>مهمة {i.run}</span>}
          </div>
        </div>
      ))}
    </div>
  );
}

function SessionsTab({ items, reload }: { items: any[]; reload: () => void }) {
  const { toast } = useToast();
  const ask = useAsk();
  async function revoke(sid: string) {
    if (!(await ask({ title: "إلغاء الجلسة؟", text: "تُحذف الكوكيز المحفوظة لهذه الجلسة، وتحتاج تسجيل دخول جديدًا.", ok: "إلغاء الجلسة", danger: true }))) return;
    try { await api("/api/admin/browser-sessions/" + sid, { method: "DELETE" }); toast({ title: "أُلغيت الجلسة" }); reload(); }
    catch (e) { toast({ title: "لم تُلغ", description: (e as Error).message, variant: "destructive" }); }
  }
  if (!items.length) return <p className="text-sm text-muted-foreground p-4">لا جلسات محفوظة. استخدم «تسجيل الدخول» لحفظ جلسة.</p>;
  return (
    <div className="space-y-2">
      {items.map((s: any) => (
        <div key={s.id} className="rounded-lg border bg-card p-3 text-sm flex flex-wrap items-center gap-3">
          <MonitorPlay className="size-4 text-muted-foreground" />
          <div className="flex-1 min-w-0">
            <div className="font-medium truncate">{s.label}</div>
            <div className="text-xs text-muted-foreground num">أُنشئت {fmtT(s.created)} · تنتهي {fmtT(s.expires)} · استخدمت {s.uses || 0} مرة · {s.cookies || 0} كوكي</div>
          </div>
          <Pill tone={s.status === "active" ? "ok" : "idle"}>{s.status === "active" ? "نشطة" : s.status === "expired" ? "منتهية" : "ملغاة"}</Pill>
          {s.status === "active" && <Button size="sm" variant="outline" className="text-destructive" onClick={() => revoke(s.id)}><Trash2 />إلغاء</Button>}
        </div>
      ))}
    </div>
  );
}

const WORDS: Record<string, string> = { ...KIND, ...Object.fromEntries(Object.entries(STATE).map(([k, v]) => [k, v[0]])), web: "الواجهة", telegram: "Telegram" };
const ar = (t: string) => String(t || "").replace(/\b[a-z_]+\b/g, (w) => WORDS[w] || w);
function ActivityTab({ items }: { items: any[] }) {
  if (!items.length) return <p className="text-sm text-muted-foreground p-4">لا نشاط بعد.</p>;
  return (
    <ol className="rounded-xl border bg-card divide-y text-sm">
      {items.map((x: any, k: number) => (
        <li key={k} className="p-3 flex flex-wrap gap-x-3 gap-y-1 items-baseline">
          <Activity className={cn("size-3.5", x.ok ? "text-muted-foreground" : "text-destructive")} />
          <span className="font-medium">{ACTION[x.action] || x.action}</span>
          <span className="text-muted-foreground flex-1 min-w-0 break-words">{ar(x.detail)}</span>
          {x.run && <span className="text-xs">مهمة {x.run}</span>}
          <span className="text-xs text-muted-foreground">{fmtT(x.at)}</span>
        </li>
      ))}
    </ol>
  );
}

/* the live login: a picture of the server's browser, refreshed every second. Clicks and keys go to that browser;
   the owner finishes 2FA or a human check himself. AGOS types the saved email and password without showing them. */
const KEYS = new Set(["Enter", "Tab", "Backspace", "Delete", "Escape", "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Home", "End", "PageUp", "PageDown"]);
function LoginViewer({ aid, lid, account, onClose }: { aid: string; lid: string; account: any; onClose: () => void }) {
  const { toast } = useToast();
  const [src, setSrc] = React.useState<string | null>(null);
  const [meta, setMeta] = React.useState({ w: 1280, h: 800, url: "" });
  const [err, setErr] = React.useState<string | null>(null);
  const [text, setText] = React.useState("");
  const [busy, setBusy] = React.useState(false);
  const img = React.useRef<HTMLImageElement>(null);
  const alive = React.useRef(true);
  const pw = account.secrets.find((s: any) => s.kind === "password" && LIVE.includes(s.state));
  const otp = account.secrets.find((s: any) => s.kind === "otp" && LIVE.includes(s.state));

  React.useEffect(() => {
    alive.current = true;
    let last: string | null = null, timer: any;
    async function tick() {
      try {
        const r = await fetch(`/api/admin/browser-sessions/login/${lid}/frame`, { credentials: "same-origin", cache: "no-store" });
        if (!r.ok) { const b = await r.json().catch(() => ({})); throw new Error(typeof b?.detail === "string" ? b.detail : `HTTP ${r.status}`); }
        const u = URL.createObjectURL(await r.blob());
        if (!alive.current) { URL.revokeObjectURL(u); return; }
        setSrc(u); if (last) URL.revokeObjectURL(last); last = u;
        setMeta({ w: +(r.headers.get("x-page-width") || 1280), h: +(r.headers.get("x-page-height") || 800), url: r.headers.get("x-page-url") || "" });
        setErr(null);
      } catch (e) { setErr((e as Error).message); }
      if (alive.current) timer = setTimeout(tick, 1000);
    }
    tick();
    return () => { alive.current = false; clearTimeout(timer); if (last) URL.revokeObjectURL(last); };
  }, [lid]);

  async function send(events: any[]) {
    try { await api(`/api/admin/browser-sessions/login/${lid}/input`, { method: "POST", json: { events } }); }
    catch (e) { toast({ title: "لم يصل للمتصفح", description: (e as Error).message, variant: "destructive" }); }
  }
  async function fill(what: string, label: string) {
    setBusy(true);
    try { const r = await api<any>(`/api/accounts/${aid}/login/${lid}/fill`, { method: "POST", json: { what } }); toast({ title: r.typed ? `كُتب ${label}` : `تعذرت كتابة ${label}` }); }
    catch (e) { toast({ title: "لم يُكتب", description: (e as Error).message, variant: "destructive" }); }
    finally { setBusy(false); }
  }
  function click(e: React.MouseEvent<HTMLImageElement>) {
    const el = img.current!; const b = el.getBoundingClientRect();
    send([{ t: "click", x: Math.round((e.clientX - b.left) * meta.w / b.width), y: Math.round((e.clientY - b.top) * meta.h / b.height) }]);
    el.parentElement?.focus();
  }
  function key(e: React.KeyboardEvent) {
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    if (KEYS.has(e.key)) { e.preventDefault(); send([{ t: "key", key: e.key }]); }
    else if (e.key.length === 1) { e.preventDefault(); send([{ t: "text", text: e.key }]); }
  }
  async function save() {
    setBusy(true);
    try { const r = await api<any>(`/api/accounts/${aid}/login/${lid}/save`, { method: "POST" }); toast({ title: "حُفظت الجلسة", description: `${r.session.cookies} كوكي، مشفرة في الخادم` }); onClose(); }
    catch (e) { toast({ title: "لم تُحفظ", description: (e as Error).message, variant: "destructive" }); }
    finally { setBusy(false); }
  }
  async function cancel() {
    try { await api(`/api/admin/browser-sessions/login/${lid}/cancel`, { method: "POST" }); } catch { /* already gone */ }
    onClose();
  }
  return (
    <div className="rounded-xl border bg-card p-3 space-y-3" data-testid="login-viewer">
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <MonitorPlay className="size-4" /><span className="font-medium">نافذة الدخول الحية</span>
        <span className="text-xs text-muted-foreground truncate max-w-full" dir="ltr">{meta.url}</span>
      </div>
      <p className="text-xs text-muted-foreground">انقر على الحقل في الصورة ثم اضغط «اكتب البريد» أو «اكتب كلمة المرور». إذا طلب الموقع رمز تحقق أو اختبار «لست روبوتًا» فأكمله أنت بالنقر والكتابة هنا. لا يتجاوز AGOS هذه الفحوص.</p>
      <div tabIndex={0} onKeyDown={key} className="relative rounded-md border overflow-hidden bg-muted outline-none focus:ring-2 focus:ring-primary" style={{ aspectRatio: `${meta.w} / ${meta.h}` }}>
        {src ? <img ref={img} src={src} alt="شاشة متصفح الخادم" onClick={click} className="w-full h-full object-contain cursor-pointer select-none" draggable={false} data-testid="login-frame" />
          : <div className="absolute inset-0 grid place-items-center text-sm text-muted-foreground">{err || "يحمّل..."}</div>}
      </div>
      {err && src && <p className="text-xs text-destructive">{err}</p>}
      <div className="flex flex-wrap gap-2">
        <Button size="sm" variant="outline" disabled={busy || !account.identifier} onClick={() => fill("identifier", "البريد")}>اكتب البريد</Button>
        <Button size="sm" variant="outline" disabled={busy || !pw} onClick={() => fill(String(pw.n), "كلمة المرور")} title={pw ? "" : "لا توجد كلمة مرور حية لهذا الحساب"}>اكتب كلمة المرور</Button>
        {otp && <Button size="sm" variant="outline" disabled={busy} onClick={() => fill(String(otp.n), "رمز التحقق")}>اكتب رمز التحقق</Button>}
        <Button size="sm" variant="outline" onClick={() => send([{ t: "key", key: "Enter" }])}>Enter</Button>
        <Button size="sm" variant="outline" onClick={() => send([{ t: "key", key: "Tab" }])}>Tab</Button>
        <Button size="sm" variant="outline" onClick={() => send([{ t: "scroll", dy: 400 }])}>تمرير لأسفل</Button>
        <Button size="sm" variant="outline" onClick={() => send([{ t: "scroll", dy: -400 }])}>تمرير لأعلى</Button>
      </div>
      <div className="flex gap-2">
        <Input placeholder="نص عادي يُكتب في الحقل المحدد (لا تكتب هنا كلمة المرور)" value={text} onChange={(e) => setText(e.target.value)} onKeyDown={(e) => { if (e.key === "Enter" && text) { send([{ t: "text", text }]); setText(""); } }} />
        <Button size="sm" variant="outline" disabled={!text} onClick={() => { send([{ t: "text", text }]); setText(""); }}>اكتب</Button>
      </div>
      <div className="flex flex-wrap gap-2">
        <Button size="sm" onClick={save} disabled={busy} data-testid="login-save"><ShieldCheck />حفظ الجلسة</Button>
        <Button size="sm" variant="ghost" onClick={cancel}><X />إلغاء</Button>
      </div>
    </div>
  );
}

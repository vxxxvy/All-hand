import * as React from "react";
import { LogOut, Moon, Save, Sun } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import { useToast } from "@/hooks/use-toast";
import { AppCtx } from "@/App";
import { Section, useAsk } from "@/components/bits";
import { api, saveSettings, settings, type Settings } from "@/lib/api";
import { useTheme } from "@/lib/hooks";
import { cn } from "@/lib/utils";

const PROVIDERS: [Settings["provider"], string, string][] = [
  ["auto", "تلقائي (مجاني أولًا)", "يجرّب النماذج المجانية المتاحة بالترتيب، ولا يستخدم أي نموذج مدفوع."],
  ["free", "مجاني فقط", "نماذج مجانية فقط؛ إن نفدت الحصة تتوقف المهمة مؤقتًا وتُستكمل لاحقًا."],
  ["byok", "مفتاحي الخاص", "مفتاح API خاص بك يُرسل مع كل مهمة ولا يُحفظ على الخادم."],
  ["platform", "نموذج المنصة", "النموذج المضبوط على الخادم، إن كان متاحًا."],
];

export default function SettingsPage({ onSignedOut }: { onSignedOut: () => void }) {
  const { auth, health } = React.useContext(AppCtx);
  const { toast } = useToast();
  const ask = useAsk();
  const [s, setS] = React.useState<Settings>(settings());
  const [theme, toggle] = useTheme();
  const set = (p: Partial<Settings>) => setS((x) => ({ ...x, ...p }));
  function save() {
    if (s.provider === "byok" && !s.apiKey.trim()) { toast({ title: "أدخل مفتاح API أو اختر مزودًا آخر", variant: "destructive" }); return; }
    if (s.maxAgents && !(Number(s.maxAgents) >= 1 && Number(s.maxAgents) <= 12)) { toast({ title: "عدد الوكلاء بين 1 و12", variant: "destructive" }); return; }
    saveSettings(s); toast({ title: "حُفظت الإعدادات في هذا المتصفح" });
  }
  async function signOut() {
    if (!(await ask({ title: "تسجيل الخروج؟", text: "ستحتاج رمزًا جديدًا من Telegram للدخول.", ok: "اخرج" }))) return;
    try { await api("/api/auth/logout", { method: "POST" }); } catch { /* the cookie may already be gone */ }
    onSignedOut();
  }
  const chain: string[] = health?.models?.chain || [];
  return (
    <div className="mx-auto max-w-3xl px-4 sm:px-6 py-6 space-y-5">
      <div><h2 className="text-xl font-semibold">الإعدادات</h2><p className="text-sm text-muted-foreground mt-1">تُحفظ في هذا المتصفح فقط.</p></div>
      <Section title="النموذج" desc={chain.length ? `المتاح على الخادم الآن: ${chain.join("، ")}` : undefined}>
        <div className="grid sm:grid-cols-2 gap-2">
          {PROVIDERS.map(([k, t, d]) => (
            <button key={k} onClick={() => set({ provider: k })} data-testid={`prov-${k}`}
              className={cn("text-start rounded-xl border px-4 py-3 transition-colors", s.provider === k ? "border-primary bg-primary/[0.06]" : "hover:border-primary/40")}>
              <p className="text-sm font-medium">{t}</p><p className="text-xs text-muted-foreground mt-1 leading-relaxed">{d}</p>
            </button>
          ))}
        </div>
        {s.provider === "byok" && (
          <div className="grid gap-3 mt-4">
            <Field label="مفتاح API"><Input type="password" dir="ltr" value={s.apiKey} onChange={(e) => set({ apiKey: e.target.value })} autoComplete="off" data-testid="byok-key" /></Field>
            <div className="grid sm:grid-cols-2 gap-3">
              <Field label="عنوان المزود (اختياري)"><Input dir="ltr" value={s.baseUrl} onChange={(e) => set({ baseUrl: e.target.value })} placeholder="https://api.openai.com/v1" /></Field>
              <Field label="النموذج (اختياري)"><Input dir="ltr" value={s.model} onChange={(e) => set({ model: e.target.value })} placeholder="gpt-4o-mini" /></Field>
            </div>
          </div>
        )}
      </Section>
      <Section title="الفريق والذاكرة">
        <div className="space-y-4">
          <Field label="أقصى عدد للوكلاء (فارغ = تلقائي)"><Input inputMode="numeric" className="w-32" value={s.maxAgents} onChange={(e) => set({ maxAgents: e.target.value.replace(/\D/g, "") })} data-testid="max-agents" /></Field>
          <Row title="الذاكرة بين المهام" text="يتذكر AGOS ما تخبره به ونتائج مهامك."><Switch checked={s.memOn} onCheckedChange={(v) => set({ memOn: v })} data-testid="mem-toggle" /></Row>
          <Row title="توجيه الطلبات" text="تلقائي: المنسق يختار بين الأدوات وفريق الوكلاء. أو ثبّت اختيارك."><div className="inline-flex rounded-lg border p-0.5 text-xs" data-testid="routing-setting">{([["auto", "تلقائي"], ["ai", "الوكلاء دائمًا"], ["tools", "الأدوات دائمًا"]] as const).map(([k, l]) => <button key={k} onClick={() => set({ routing: k })} className={`rounded-md px-2.5 h-7 ${s.routing === k ? "bg-primary text-primary-foreground" : "text-muted-foreground"}`} data-testid={`routing-${k}`}>{l}</button>)}</div></Row>
          <Row title="اعرض الخطة عليّ قبل التنفيذ" text="لا يعمل أي وكيل قبل أن تعتمد الخطة."><Switch checked={s.approvePlan} onCheckedChange={(v) => set({ approvePlan: v })} data-testid="plan-toggle" /></Row>
          <Field label="رمز تشغيل الشيفرة (اختياري)"><Input type="password" dir="ltr" value={s.execToken} onChange={(e) => set({ execToken: e.target.value })} autoComplete="off" /></Field>
        </div>
      </Section>
      <Section title="المظهر">
        <Row title={theme === "dark" ? "الوضع الداكن" : "الوضع الفاتح"} text="بدّل بين الداكن والفاتح.">
          <Button variant="outline" size="sm" onClick={toggle} data-testid="theme">{theme === "dark" ? <Sun /> : <Moon />} بدّل</Button>
        </Row>
      </Section>
      <div className="flex flex-wrap gap-2">
        <Button onClick={save} data-testid="btn-save"><Save /> احفظ الإعدادات</Button>
        {auth?.enabled && <Button variant="outline" onClick={signOut} data-testid="btn-signout"><LogOut /> تسجيل الخروج</Button>}
      </div>
    </div>
  );
}
function Field({ label, children }: { label: string; children: React.ReactNode }) { return <div className="space-y-1.5"><Label className="text-xs text-muted-foreground">{label}</Label>{children}</div>; }
function Row({ title, text, children }: { title: string; text: string; children: React.ReactNode }) {
  return <div className="flex items-center justify-between gap-4"><div><p className="text-sm font-medium">{title}</p><p className="text-xs text-muted-foreground">{text}</p></div>{children}</div>;
}

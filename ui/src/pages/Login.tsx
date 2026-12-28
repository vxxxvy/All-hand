import * as React from "react";
import { ArrowLeft, Loader2, Send, ShieldCheck, RotateCcw } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { InputOTP, InputOTPGroup, InputOTPSlot } from "@/components/ui/input-otp";
import { Logo } from "@/components/bits";
import { api, ApiError, adoptProfile, clientKey, settings, store } from "@/lib/api";

export default function Login({ bot, onDone }: { bot: string | null; onDone: () => void }) {
  const [step, setStep] = React.useState<"id" | "code">("id");
  const [tid, setTid] = React.useState(store.get("agos_tid", "") || "");
  const [code, setCode] = React.useState("");
  // the challenge binds the code to this browser (a request from elsewhere cannot replace or burn it, audit M-4)
  const [challenge, setChallenge] = React.useState("");
  const [digits, setDigits] = React.useState(8);
  const [busy, setBusy] = React.useState(false);
  const [err, setErr] = React.useState<{ msg: string; link?: string | null } | null>(null);
  const [left, setLeft] = React.useState(0);
  React.useEffect(() => { if (left <= 0) return; const t = setTimeout(() => setLeft(left - 1), 1000); return () => clearTimeout(t); }, [left]);

  async function requestCode(e?: React.FormEvent) {
    e?.preventDefault();
    const id = tid.replace(/\D/g, "");
    if (id.length < 4) { setErr({ msg: "اكتب معرّف Telegram الرقمي." }); return; }
    setBusy(true); setErr(null);
    try {
      const r = await api<{ challenge: string; digits?: number }>("/api/auth/request", { method: "POST", json: { telegram_id: id } });
      setChallenge(r.challenge); setDigits(r.digits || 8);
      store.set("agos_tid", id); setStep("code"); setCode(""); setLeft(45);
    } catch (x) {
      const a = x as ApiError;
      // detail is a plain string for most refusals (403/429/502); a string has a legacy .link() method, so read the
      // link only from an object detail, never call .replace on a function (blank page on a wrong ID, B-29)
      const link = a.data && typeof a.data === "object" && typeof a.data.link === "string" ? a.data.link : null;
      setErr({ msg: a.message, link });
    } finally { setBusy(false); }
  }
  async function verify(v = code) {
    if (v.length !== digits) return;
    setBusy(true); setErr(null);
    try {
      const r = await api<{ client_key: string; memory_space: string }>("/api/auth/verify", {
        method: "POST", json: { telegram_id: tid.replace(/\D/g, ""), code: v, challenge, client_key: clientKey(), memory_space: settings().memSpace || null },
      });
      adoptProfile(r); onDone();
    } catch (x) {
      // report 7 re-audit, N-4: a code Telegram could not deliver («press Start») is told here, not at request
      const a = x as ApiError;
      const link = a.data && typeof a.data === "object" && typeof a.data.link === "string" ? a.data.link : null;
      setErr({ msg: a.message, link }); setCode("");
    }
    finally { setBusy(false); }
  }

  return (
    <div className="min-h-dvh grid lg:grid-cols-[1.05fr_1fr] bg-background" dir="rtl">
      <div className="relative flex flex-col justify-center px-6 py-12 sm:px-12">
        <div className="absolute inset-0 glow pointer-events-none" />
        <div className="relative mx-auto w-full max-w-sm">
          <div className="flex items-center gap-3 mb-10">
            <Logo className="size-10" />
            <div><p className="font-semibold leading-tight">AGOS</p><p className="text-xs text-muted-foreground">منسق الوكلاء</p></div>
          </div>
          {step === "id" ? (
            <form onSubmit={requestCode} className="space-y-5 rise" data-testid="login-id">
              <div>
                <h1 className="text-xl font-semibold">تسجيل الدخول</h1>
                <p className="text-sm text-muted-foreground mt-1.5 leading-relaxed">اكتب معرّفك الرقمي في Telegram، وسيرسل لك بوت AGOS رمز دخول مؤقتًا.</p>
              </div>
              <div className="space-y-2">
                <label htmlFor="tid" className="text-xs font-medium text-muted-foreground">معرّف Telegram</label>
                <Input id="tid" inputMode="numeric" autoComplete="username" dir="ltr" placeholder="123456789" value={tid}
                  onChange={(e) => setTid(e.target.value)} className="h-12 text-base text-center tracking-widest num" autoFocus data-testid="input-tid" />
              </div>
              {err && <Err msg={err.msg} link={err.link} />}
              <Button type="submit" className="w-full h-11" disabled={busy} data-testid="btn-request">
                {busy ? <Loader2 className="animate-spin" /> : <Send />} أرسل رمز الدخول
              </Button>
              <p className="text-[11px] text-muted-foreground leading-relaxed">
                الدخول للمالك وحده. يصل الرمز إلى محادثتك مع {bot ? <a className="text-primary" dir="ltr" href={`https://t.me/${bot}`} target="_blank" rel="noopener noreferrer">@{bot}</a> : "البوت"}، وصلاحيته 5 دقائق.
              </p>
            </form>
          ) : (
            <div className="space-y-5 rise" data-testid="login-code">
              <div>
                <h1 className="text-xl font-semibold">أدخل الرمز</h1>
                <p className="text-sm text-muted-foreground mt-1.5">إن كان هذا معرّف المالك فقد أرسلنا رمزًا من {digits} أرقام إلى Telegram <span dir="ltr" className="num">{tid}</span>.</p>
              </div>
              <div dir="ltr" className="flex justify-center">
                <InputOTP maxLength={digits} value={code} onChange={(v) => { setCode(v); if (v.length === digits) verify(v); }} autoFocus inputMode="numeric" data-testid="input-otp">
                  <InputOTPGroup>{Array.from({ length: digits }, (_, i) => <InputOTPSlot key={i} index={i} className="size-10 sm:size-11 text-lg" />)}</InputOTPGroup>
                </InputOTP>
              </div>
              {err && <Err msg={err.msg} />}
              <Button className="w-full h-11" disabled={busy || code.length !== digits} onClick={() => verify()} data-testid="btn-verify">
                {busy ? <Loader2 className="animate-spin" /> : <ShieldCheck />} دخول
              </Button>
              <div className="flex items-center justify-between text-xs">
                <button className="text-muted-foreground hover:text-foreground inline-flex items-center gap-1" onClick={() => { setStep("id"); setErr(null); setCode(""); }} data-testid="btn-change-id">
                  <ArrowLeft className="size-3.5 rotate-180" /> تغيير المعرّف
                </button>
                <button className="text-primary disabled:text-muted-foreground inline-flex items-center gap-1" disabled={left > 0 || busy} onClick={() => requestCode()} data-testid="btn-resend">
                  <RotateCcw className="size-3.5" /> {left > 0 ? `إعادة الإرسال بعد ${left} ث` : "أعد إرسال الرمز"}
                </button>
              </div>
            </div>
          )}
        </div>
      </div>
      <aside className="hidden lg:flex relative overflow-hidden border-s bg-sidebar items-center justify-center p-12">
        <div className="absolute inset-0 grid-bg opacity-70" />
        <div className="relative max-w-md space-y-6">
          <p className="text-xs font-medium text-primary">فريق وكلاء يعمل لك</p>
          <h2 className="text-2xl font-semibold leading-snug text-balance">اكتب هدفك. يخطط المنسق، ويوزع العمل، ويتحقق من كل نتيجة قبل أن يسلمك ملفًا حقيقيًا.</h2>
          <ul className="space-y-3 text-sm text-muted-foreground">
            {["خطة تراها وتعتمدها قبل أن يعمل أي وكيل", "بحث بمصادر مقروءة فعلًا، ومدقق يرفض الضعيف", "تقارير Word وExcel وPowerPoint وPDF تُفتح فعلًا", "متابعة وأسئلة وموافقات من Telegram"].map((x) => (
              <li key={x} className="flex gap-3"><span className="mt-2 size-1.5 rounded-full bg-primary shrink-0" />{x}</li>
            ))}
          </ul>
        </div>
      </aside>
    </div>
  );
}

function Err({ msg, link }: { msg: string; link?: string | null }) {
  return (
    <div className="rounded-xl border border-destructive/30 bg-destructive/5 px-3.5 py-3 text-sm text-destructive" role="alert" data-testid="login-error">
      {msg}
      {link && <a href={link} target="_blank" rel="noopener noreferrer" className="block mt-2 font-medium underline" dir="ltr">{link.replace("https://", "")}</a>}
    </div>
  );
}

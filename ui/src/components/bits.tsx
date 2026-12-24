import * as React from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { cn } from "@/lib/utils";
import type { Tone } from "@/lib/labels";
import {
  AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent, AlertDialogDescription,
  AlertDialogFooter, AlertDialogHeader, AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Input } from "@/components/ui/input";

const TONE: Record<Tone, string> = {
  ok: "bg-[hsl(var(--success)/0.12)] text-[hsl(var(--success))] ring-[hsl(var(--success)/0.25)]",
  run: "bg-primary/10 text-primary ring-primary/25",
  warn: "bg-[hsl(var(--warning)/0.12)] text-[hsl(var(--warning))] ring-[hsl(var(--warning)/0.25)]",
  bad: "bg-destructive/10 text-destructive ring-destructive/25",
  idle: "bg-muted text-muted-foreground ring-border",
};
export function Pill({ tone = "idle", children, className, dot, title }: { tone?: Tone; children: React.ReactNode; className?: string; dot?: boolean; title?: string }) {
  return (
    <span title={title} className={cn("inline-flex items-center gap-1.5 rounded-full px-2 py-0.5 text-[11px] font-medium ring-1 ring-inset whitespace-nowrap", TONE[tone], className)}>
      {dot && <span className={cn("size-1.5 rounded-full bg-current", tone === "run" && "pulse-dot")} />}
      {children}
    </span>
  );
}

export function Md({ children, className }: { children: string; className?: string }) {
  return (
    <div className={cn("prose prose-sm dark:prose-invert max-w-none prose-agos prose-headings:font-semibold prose-a:text-primary prose-table:text-xs", className)} dir="auto">
      <ReactMarkdown remarkPlugins={[remarkGfm]} components={{ a: ({ node, children, ...p }) => {
        const cite = typeof children === "string" ? /^\d{1,2}$/.test(children) : Array.isArray(children) && children.length === 1 && /^\d{1,2}$/.test(String(children[0]));
        return <a {...p} className={cite ? "cite" : undefined} title={cite ? p.href : undefined} target="_blank" rel="noopener noreferrer">{children}</a>;
      } }}>
        {children}
      </ReactMarkdown>
    </div>
  );
}

export function Empty({ icon, title, text, action }: { icon: React.ReactNode; title: string; text?: string; action?: React.ReactNode }) {
  return (
    <div className="flex flex-col items-center justify-center text-center gap-2 py-10 px-6 text-muted-foreground">
      <div className="size-11 rounded-2xl bg-muted grid place-items-center text-foreground/70 [&_svg]:size-5">{icon}</div>
      <p className="text-sm font-medium text-foreground">{title}</p>
      {text && <p className="text-xs max-w-xs leading-relaxed">{text}</p>}
      {action}
    </div>
  );
}

/* in-page confirmation (native confirm() can be blocked) */
type Ask = { title: string; text?: string; ok?: string; danger?: boolean; input?: string | null };
const AskCtx = React.createContext<(a: Ask) => Promise<string | boolean | null>>(async () => null);
export function AskProvider({ children }: { children: React.ReactNode }) {
  const [st, setSt] = React.useState<(Ask & { resolve: (v: any) => void }) | null>(null);
  const [val, setVal] = React.useState("");
  const ask = React.useCallback((a: Ask) => new Promise<any>((resolve) => { setVal(a.input ?? ""); setSt({ ...a, resolve }); }), []);
  const close = (v: any) => { st?.resolve(v); setSt(null); };
  return (
    <AskCtx.Provider value={ask}>
      {children}
      <AlertDialog open={!!st} onOpenChange={(o) => !o && close(st?.input != null ? null : false)}>
        <AlertDialogContent dir="rtl">
          <AlertDialogHeader className="text-right sm:text-right">
            <AlertDialogTitle>{st?.title}</AlertDialogTitle>
            {st?.text && <AlertDialogDescription>{st.text}</AlertDialogDescription>}
          </AlertDialogHeader>
          {st?.input != null && <Input autoFocus value={val} onChange={(e) => setVal(e.target.value)} />}
          <AlertDialogFooter className="gap-2 sm:gap-2 sm:justify-start">
            <AlertDialogAction className={st?.danger ? "bg-destructive text-destructive-foreground border-destructive" : ""}
              onClick={() => close(st?.input != null ? val : true)} data-testid="ask-ok">{st?.ok || "تأكيد"}</AlertDialogAction>
            <AlertDialogCancel onClick={() => close(st?.input != null ? null : false)}>إلغاء</AlertDialogCancel>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </AskCtx.Provider>
  );
}
export const useAsk = () => React.useContext(AskCtx);

export function Section({ title, desc, actions, children, className }: { title: React.ReactNode; desc?: React.ReactNode; actions?: React.ReactNode; children: React.ReactNode; className?: string }) {
  return (
    <section className={cn("rounded-2xl border bg-card", className)}>
      <header className="flex items-start justify-between gap-3 px-5 pt-4 pb-3">
        <div className="min-w-0">
          <h3 className="text-sm font-semibold">{title}</h3>
          {desc && <p className="text-xs text-muted-foreground mt-0.5 leading-relaxed">{desc}</p>}
        </div>
        {actions && <div className="flex items-center gap-2 shrink-0">{actions}</div>}
      </header>
      <div className="px-5 pb-5">{children}</div>
    </section>
  );
}

export function Logo({ className }: { className?: string }) {
  return (
    <svg viewBox="0 0 32 32" className={cn("size-8", className)} aria-label="AGOS" role="img">
      <defs><linearGradient id="lg" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stopColor="hsl(var(--primary))" /><stop offset="1" stopColor="hsl(190 80% 50%)" /></linearGradient></defs>
      <rect width="32" height="32" rx="9" fill="url(#lg)" />
      <circle cx="16" cy="16" r="3.2" fill="white" />
      {[0, 72, 144, 216, 288].map((a) => {
        const x = 16 + 8.5 * Math.cos((a - 90) * Math.PI / 180), y = 16 + 8.5 * Math.sin((a - 90) * Math.PI / 180);
        return <g key={a}><line x1="16" y1="16" x2={x} y2={y} stroke="white" strokeOpacity=".55" strokeWidth="1.3" /><circle cx={x} cy={y} r="1.9" fill="white" /></g>;
      })}
    </svg>
  );
}

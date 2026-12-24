import * as React from "react";
import {
  Brain, ChevronLeft, CircleDot, Command as CmdIcon, LogOut, Moon, Plus, Search, Settings2, ShieldCheck, Globe, Sun, ListTodo, Home as HomeIcon, Wrench, Sparkles,
} from "lucide-react";
import {
  Sidebar, SidebarContent, SidebarFooter, SidebarGroup, SidebarGroupContent, SidebarGroupLabel, SidebarHeader, SidebarInset,
  SidebarMenu, SidebarMenuButton, SidebarMenuItem, SidebarProvider, SidebarTrigger, useSidebar,
} from "@/components/ui/sidebar";
import { Button } from "@/components/ui/button";
import { Toaster } from "@/components/ui/toaster";
import { TooltipProvider } from "@/components/ui/tooltip";
import { CommandDialog, CommandEmpty, CommandGroup, CommandInput, CommandItem, CommandList } from "@/components/ui/command";
import { AskProvider, Logo, Pill } from "@/components/bits";
import { api, setUnauthorizedHandler, HEALTH_DETAILS } from "@/lib/api";
import { useHash, usePoll, useTheme } from "@/lib/hooks";
import { ago, RUN_STATUS, RUN_TONE } from "@/lib/labels";
import { cn } from "@/lib/utils";
import Login from "@/pages/Login";
import Home from "@/pages/Home";
import RunView from "@/pages/Run";
import MemoryPage from "@/pages/Memory";
import Owner from "@/pages/Owner";
import SettingsPage from "@/pages/Settings";
import Ops from "@/pages/Ops";
import SearchPage from "@/pages/Search";
import ToolsPage from "@/pages/Tools";

export type RunRow = { id: string; goal: string; status: string; created_at: number; finished_at?: number; tasks_total?: number; tasks_done?: number; awaiting?: string | null };
export const AppCtx = React.createContext<{ runs: RunRow[]; reloadRuns: () => void; health: any; auth: AuthState; go: (h: string) => void }>(null as any);
type AuthState = { enabled: boolean; signed_in: boolean; bot: string | null } | null;

export default function App() {
  const [auth, setAuth] = React.useState<AuthState>(null);
  const [authErr, setAuthErr] = React.useState(false);
  const [, toggleTheme] = useTheme();
  const check = React.useCallback(async () => {
    try { setAuth(await api("/api/auth/state")); setAuthErr(false); } catch { setAuthErr(true); }
  }, []);
  React.useEffect(() => { check(); setUnauthorizedHandler(() => setAuth((a) => a ? { ...a, signed_in: false } : a)); }, [check]);
  void toggleTheme;
  if (authErr) return <Center><p className="text-sm text-muted-foreground">تعذر الاتصال بخادم AGOS.</p><Button variant="outline" onClick={check}>أعد المحاولة</Button></Center>;
  if (!auth) return <Center><Logo className="size-10 animate-pulse" /></Center>;
  return (
    <TooltipProvider delayDuration={300}>
      <AskProvider>
        {auth.enabled && !auth.signed_in ? <Login bot={auth.bot} onDone={check} /> : <Shell auth={auth} onSignedOut={check} />}
        <Toaster />
      </AskProvider>
    </TooltipProvider>
  );
}

function Center({ children }: { children: React.ReactNode }) {
  return <div className="min-h-dvh grid place-items-center"><div className="flex flex-col items-center gap-4">{children}</div></div>;
}

function Shell({ auth, onSignedOut }: { auth: AuthState; onSignedOut: () => void }) {
  const [path, go] = useHash();
  const runsQ = usePoll<RunRow[]>("/api/runs", (d) => (d || []).some((r) => r.status === "running") ? 4000 : 20000);
  const healthQ = usePoll<any>(HEALTH_DETAILS, () => 30000);
  const [palette, setPalette] = React.useState(false);
  React.useEffect(() => {
    const f = (e: KeyboardEvent) => { if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); setPalette((x) => !x); } };
    addEventListener("keydown", f); return () => removeEventListener("keydown", f);
  }, []);
  const ctx = { runs: runsQ.data || [], reloadRuns: runsQ.reload, health: healthQ.data, auth, go };
  const [view, arg] = path;
  let page: React.ReactNode;
  if (view === "run" && arg) page = <RunView key={arg} id={arg} />;
  else if (view === "search") page = <SearchPage />;
  else if (view === "tools") page = <ToolsPage />;
  else if (view === "memory") page = <MemoryPage />;
  else if (view === "ops") page = <Ops id={arg} />;
  else if (view === "owner") page = <Owner tab={arg || "overview"} />;
  else if (view === "settings") page = <SettingsPage onSignedOut={onSignedOut} />;
  else page = <Home />;
  const title = view === "tools" ? "الأدوات" : view === "search" ? "بحث AGOS" : view === "run" ? "مهمة" : view === "memory" ? "ذاكرة المنسق" : view === "ops" ? "عمليات AGOS" : view === "owner" ? "لوحة المالك" : view === "settings" ? "الإعدادات" : "مهمة جديدة";
  return (
    <AppCtx.Provider value={ctx}>
      <SidebarProvider>
        <div className="flex min-h-dvh w-full" dir="rtl">
          <AppSidebar view={view} arg={arg} openPalette={() => setPalette(true)} onSignedOut={onSignedOut} />
          <SidebarInset className="min-w-0 bg-background">
            <header className="app-header sticky top-0 z-20 flex h-14 items-center gap-2 border-b bg-background/80 backdrop-blur px-3 sm:px-5">
              <SidebarTrigger data-testid="btn-sidebar" aria-label="القائمة" />
              <WorldSwitch view={view} go={go} />
              <h1 className="text-sm font-semibold truncate hidden sm:block">{title}</h1>
              <div className="ms-auto flex items-center gap-1.5">
                <ModelChip health={healthQ.data} />
                <Button variant="ghost" size="icon" onClick={() => setPalette(true)} aria-label="بحث وأوامر" data-testid="btn-palette"><Search /></Button>
                <ThemeBtn />
              </div>
            </header>
            <main className="flex-1 min-w-0 pb-20 md:pb-0">{page}</main>
            <MobileBar view={view} go={go} />
          </SidebarInset>
        </div>
        <Palette open={palette} setOpen={setPalette} />
      </SidebarProvider>
    </AppCtx.Provider>
  );
}

/* the two worlds of one app: "agos AI" (the orchestrator and its agent team) and "الأدوات" (the same tools,
   called directly, no model). One backend, one tool gate; a click switches between them. */
export const TOOLS_VIEWS = new Set(["tools", "search"]);
function WorldSwitch({ view, go }: { view?: string; go: (h: string) => void }) {
  const tools = TOOLS_VIEWS.has(view || "");
  return (
    <div className="inline-flex rounded-full border bg-card p-0.5 text-[12px] shrink-0" role="tablist" aria-label="العالم" data-testid="world-switch">
      <button role="tab" aria-selected={!tools} onClick={() => go("")} className={cn("inline-flex items-center gap-1 rounded-full px-2.5 h-7 transition [&_svg]:size-3.5", !tools ? "bg-primary text-primary-foreground" : "text-muted-foreground hover:text-foreground")} data-testid="world-ai"><Sparkles />agos AI</button>
      <button role="tab" aria-selected={tools} onClick={() => go("tools")} className={cn("inline-flex items-center gap-1 rounded-full px-2.5 h-7 transition [&_svg]:size-3.5", tools ? "bg-primary text-primary-foreground" : "text-muted-foreground hover:text-foreground")} data-testid="world-tools"><Wrench />الأدوات</button>
    </div>
  );
}

function ThemeBtn() {
  const [t, toggle] = useTheme();
  return <Button variant="ghost" size="icon" onClick={toggle} aria-label="تبديل المظهر" data-testid="btn-theme">{t === "dark" ? <Sun /> : <Moon />}</Button>;
}

function ModelChip({ health }: { health: any }) {
  if (!health) return null;
  const m = health.models || {};
  const holds = Object.values(health.model_holds || {}) as any[];
  const held = holds.length > 0;
  const chain: string[] = m.chain || [];
  const label = held ? "الحصة المجانية مستنفدة مؤقتًا" : chain.length ? "النماذج المجانية متاحة" : "لا يوجد نموذج مهيأ";
  return (
    <a href="#/owner/overview" className="hidden sm:inline-flex" title={chain.join(" ← ")} data-testid="chip-model">
      <Pill tone={held ? "warn" : chain.length ? "ok" : "bad"} dot>{label}</Pill>
    </a>
  );
}

function AppSidebar({ view, arg, openPalette, onSignedOut }: { view?: string; arg?: string; openPalette: () => void; onSignedOut: () => void }) {
  const { runs, go, health, auth } = React.useContext(AppCtx);
  const { setOpenMobile, isMobile } = useSidebar();
  const [q, setQ] = React.useState("");
  const [f, setF] = React.useState("all");
  const nav = (h: string) => { go(h); if (isMobile) setOpenMobile(false); };
  const shown = runs.filter((r) => (!q || r.goal.includes(q)) && (f === "all" || (f === "live" ? r.status === "running" : f === "done" ? r.status === "done" : r.status !== "running" && r.status !== "done")));
  const live = runs.filter((r) => r.status === "running").length;
  const pendingReq = health?.approvals?.counts?.pending || 0;
  async function signOut() { await api("/api/auth/logout", { method: "POST" }).catch(() => null); onSignedOut(); }
  return (
    <Sidebar side="right" collapsible="offcanvas" className="border-s">
      <SidebarHeader className="px-3 pt-3">
        <a href="#/" className="flex items-center gap-2.5 px-1.5 py-1" onClick={() => isMobile && setOpenMobile(false)}>
          <Logo />
          <div className="leading-tight"><p className="font-semibold text-sm">AGOS</p><p className="text-[11px] text-muted-foreground">منسق الوكلاء</p></div>
        </a>
        <Button className="mt-3 w-full justify-center h-10 rounded-xl" onClick={() => nav("")} data-testid="btn-new"><Plus /> مهمة جديدة</Button>
        <button onClick={openPalette} className="mt-2 flex items-center gap-2 rounded-xl border bg-background/60 px-3 h-9 text-xs text-muted-foreground hover:text-foreground" data-testid="btn-search">
          <Search className="size-3.5" /> بحث وأوامر <kbd className="ms-auto rounded border px-1.5 text-[10px] font-mono" dir="ltr">Ctrl K</kbd>
        </button>
      </SidebarHeader>
      <SidebarContent className="scrollbar-thin">
        <SidebarGroup>
          <SidebarGroupContent>
            <SidebarMenu>
              <NavItem icon={<HomeIcon />} label="الرئيسية" on={!view} onClick={() => nav("")} />
              <NavItem icon={<Wrench />} label="الأدوات" on={view === "tools"} onClick={() => nav("tools")} />
              <NavItem icon={<Search />} label="بحث AGOS" on={view === "search"} onClick={() => nav("search")} />
              <NavItem icon={<Globe />} label="عمليات AGOS" on={view === "ops"} onClick={() => nav("ops")} />
              <NavItem icon={<Brain />} label="ذاكرة المنسق" on={view === "memory"} onClick={() => nav("memory")} />
              <NavItem icon={<ShieldCheck />} label="لوحة المالك" on={view === "owner"} onClick={() => nav("owner")} badge={pendingReq || undefined} />
              <NavItem icon={<Settings2 />} label="الإعدادات" on={view === "settings"} onClick={() => nav("settings")} />
            </SidebarMenu>
          </SidebarGroupContent>
        </SidebarGroup>
        <SidebarGroup className="pt-0">
          <SidebarGroupLabel className="flex items-center justify-between">
            <span>المهام {runs.length ? <span className="num text-muted-foreground">({runs.length})</span> : null}</span>
            {live > 0 && <Pill tone="run" dot>{live} تعمل</Pill>}
          </SidebarGroupLabel>
          <div className="px-2 space-y-2 pb-2">
            <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="ابحث في المهام…" className="w-full h-8 rounded-lg border bg-background/60 px-2.5 text-xs outline-none focus:ring-1 focus:ring-ring" data-testid="input-task-search" />
            <div className="flex gap-1 text-[11px]">
              {[["all", "الكل"], ["live", "تعمل"], ["done", "مكتملة"], ["other", "غير مكتملة"]].map(([k, l]) => (
                <button key={k} onClick={() => setF(k)} className={cn("rounded-md px-2 py-1", f === k ? "bg-sidebar-accent text-foreground font-medium" : "text-muted-foreground hover:text-foreground")} data-testid={`filter-${k}`}>{l}</button>
              ))}
            </div>
          </div>
          <SidebarGroupContent>
            <SidebarMenu>
              {shown.length === 0 && <p className="px-3 py-6 text-center text-xs text-muted-foreground">{runs.length ? "لا توجد مهام بهذا الفلتر." : "لا مهام بعد. ابدأ من «مهمة جديدة»."}</p>}
              {shown.slice(0, 80).map((r) => (
                <SidebarMenuItem key={r.id}>
                  <SidebarMenuButton isActive={view === "run" && arg === r.id} onClick={() => nav("run/" + r.id)} className="h-auto py-2 items-start" data-testid={`task-${r.id}`}>
                    <span className={cn("mt-1.5 size-2 rounded-full shrink-0", { run: "bg-primary pulse-dot", ok: "bg-[hsl(var(--success))]", warn: "bg-[hsl(var(--warning))]", bad: "bg-destructive", idle: "bg-muted-foreground/50" }[RUN_TONE[r.status] || "idle"])} />
                    <span className="min-w-0 flex-1">
                      <span className="block truncate text-[13px]">{r.goal}</span>
                      <span className="block text-[11px] text-muted-foreground">{RUN_STATUS[r.status] || r.status} · {ago(r.created_at)}</span>
                    </span>
                  </SidebarMenuButton>
                </SidebarMenuItem>
              ))}
            </SidebarMenu>
          </SidebarGroupContent>
        </SidebarGroup>
      </SidebarContent>
      <SidebarFooter className="border-t">
        <div className="flex items-center gap-2 px-1">
          <CircleDot className={cn("size-3.5", health?.status === "ok" ? "text-[hsl(var(--success))]" : "text-muted-foreground")} />
          <span className="text-[11px] text-muted-foreground">{health?.status === "ok" ? "الخادم يعمل" : "يفحص الخادم…"}</span>
          {auth?.enabled && <Button variant="ghost" size="sm" className="ms-auto h-7 text-xs" onClick={signOut} data-testid="btn-logout"><LogOut className="size-3.5" /> خروج</Button>}
        </div>
      </SidebarFooter>
    </Sidebar>
  );
}

function NavItem({ icon, label, on, onClick, badge }: { icon: React.ReactNode; label: string; on: boolean; onClick: () => void; badge?: number }) {
  return (
    <SidebarMenuItem>
      <SidebarMenuButton isActive={on} onClick={onClick} data-testid={`nav-${label}`}>
        {icon}<span>{label}</span>
        {badge ? <span className="ms-auto rounded-full bg-primary text-primary-foreground text-[10px] px-1.5 num">{badge}</span> : null}
      </SidebarMenuButton>
    </SidebarMenuItem>
  );
}

function MobileBar({ view, go }: { view?: string; go: (h: string) => void }) {
  const { setOpenMobile } = useSidebar();
  const items: [string, string, React.ReactNode, () => void][] = [
    ["", "جديد", <Plus key="p" />, () => go("")],
    ["tools", "الأدوات", <Wrench key="w" />, () => go("tools")],
    ["search", "بحث", <Search key="s" />, () => go("search")],
    ["tasks", "المهام", <ListTodo key="t" />, () => setOpenMobile(true)],
    ["ops", "العمليات", <Globe key="g" />, () => go("ops")],
    ["owner", "المالك", <ShieldCheck key="o" />, () => go("owner")],
  ];
  return (
    <nav className="md:hidden fixed bottom-0 inset-x-0 z-30 border-t bg-background/90 backdrop-blur pb-[env(safe-area-inset-bottom)]" data-testid="mobile-bar">
      <div className="grid grid-cols-6">
        {items.map(([k, l, ic, f]) => (
          <button key={k} onClick={f} className={cn("flex flex-col items-center gap-1 py-2.5 text-[11px] [&_svg]:size-5", (view || "") === k ? "text-primary" : "text-muted-foreground")} data-testid={`tab-${k || "new"}`}>{ic}{l}</button>
        ))}
      </div>
    </nav>
  );
}

function Palette({ open, setOpen }: { open: boolean; setOpen: (o: boolean) => void }) {
  const { runs, go } = React.useContext(AppCtx);
  const run = (f: () => void) => { setOpen(false); f(); };
  return (
    <CommandDialog open={open} onOpenChange={setOpen}>
      <div dir="rtl">
        <CommandInput placeholder="ابحث عن مهمة أو أمر…" data-testid="palette-input" />
        <CommandList>
          <CommandEmpty>لا نتائج.</CommandEmpty>
          <CommandGroup heading="أوامر">
            <CommandItem onSelect={() => run(() => go(""))}><Plus /> مهمة جديدة</CommandItem>
            <CommandItem onSelect={() => run(() => go("tools"))}><Wrench /> الأدوات</CommandItem>
            <CommandItem onSelect={() => run(() => go("memory"))}><Brain /> ذاكرة المنسق</CommandItem>
            <CommandItem onSelect={() => run(() => go("owner/requests"))}><ShieldCheck /> طلبات AGOS</CommandItem>
            <CommandItem onSelect={() => run(() => go("owner/telegram"))}><CmdIcon /> Telegram</CommandItem>
            <CommandItem onSelect={() => run(() => go("owner/secrets"))}><ShieldCheck /> الأسرار</CommandItem>
            <CommandItem onSelect={() => run(() => go("settings"))}><Settings2 /> الإعدادات</CommandItem>
          </CommandGroup>
          {runs.length > 0 && (
            <CommandGroup heading="المهام">
              {runs.slice(0, 50).map((r) => (
                <CommandItem key={r.id} value={r.goal + " " + r.id} onSelect={() => run(() => go("run/" + r.id))}>
                  <ChevronLeft className="opacity-50" /><span className="truncate">{r.goal}</span>
                  <span className="ms-auto text-[11px] text-muted-foreground">{RUN_STATUS[r.status] || r.status}</span>
                </CommandItem>
              ))}
            </CommandGroup>
          )}
        </CommandList>
      </div>
    </CommandDialog>
  );
}

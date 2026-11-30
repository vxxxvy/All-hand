import * as React from "react";
import { Brain, Check, Pencil, Trash2, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { Input } from "@/components/ui/input";
import { Skeleton } from "@/components/ui/skeleton";
import { useToast } from "@/hooks/use-toast";
import { AppCtx } from "@/App";
import { Empty, Pill, useAsk } from "@/components/bits";
import { api, memorySpace } from "@/lib/api";
import { KIND, NATURE, fmtN, fmtT } from "@/lib/labels";

export default function MemoryPage() {
  const { go } = React.useContext(AppCtx);
  const { toast } = useToast();
  const ask = useAsk();
  const space = memorySpace();
  const [items, setItems] = React.useState<any[] | null>(null);
  const [err, setErr] = React.useState<string | null>(null);
  const [q, setQ] = React.useState("");
  const [edit, setEdit] = React.useState<{ id: string; text: string } | null>(null);
  const H = space ? { "X-Memory-Space": space } : undefined;

  const load = React.useCallback(async () => {
    if (!space) return;
    try { const d = await api<any>("/api/memory", { headers: H }); setItems(d.items); setErr(null); }
    catch (e) { setErr((e as Error).message); }
  }, [space]); // eslint-disable-line
  React.useEffect(() => { load(); }, [load]);

  async function act(fn: () => Promise<any>, ok: string) {
    try { await fn(); toast({ title: ok }); load(); } catch (e) { toast({ title: "لم يُنفذ", description: (e as Error).message, variant: "destructive" }); }
  }
  if (!space) return <div className="p-6"><Empty icon={<Brain />} title="الذاكرة متوقفة" text="فعّل الذاكرة من الإعدادات ليتذكر AGOS ما تخبره به بين المهام." action={<Button size="sm" onClick={() => go("settings")}>افتح الإعدادات</Button>} /></div>;

  const shown = (items || []).filter((i) => !q || String(i.content).includes(q) || String(i.subject || "").includes(q));
  return (
    <div className="mx-auto max-w-4xl px-4 sm:px-6 py-6 space-y-5">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h2 className="text-xl font-semibold">ذاكرة AGOS</h2>
          <p className="text-sm text-muted-foreground mt-1">ما يتذكره الفريق عنك وعن مشاريعك. صحّح أي معلومة أو احذفها. {items && <span className="num">{fmtN(items.length)}</span>} عنصر.</p>
        </div>
        <div className="flex gap-2">
          <Input value={q} onChange={(e) => setQ(e.target.value)} placeholder="ابحث في الذاكرة" className="w-48" data-testid="mem-search" />
          <Button variant="outline" size="sm" disabled={!items?.length} data-testid="mem-clear"
            onClick={async () => { if (await ask({ title: "مسح الذاكرة كلها؟", text: "يُحذف كل ما يتذكره AGOS في هذه المساحة ولا يمكن التراجع.", ok: "امسح الكل", danger: true })) act(() => api("/api/memory", { method: "DELETE", headers: H }), "مُسحت الذاكرة"); }}>
            <Trash2 /> مسح الكل
          </Button>
        </div>
      </div>
      {err && <p className="text-sm text-destructive">{err}</p>}
      {!items && !err ? <div className="space-y-2"><Skeleton className="h-20" /><Skeleton className="h-20" /></div>
        : shown.length === 0 ? <Empty icon={<Brain />} title={q ? "لا نتائج" : "الذاكرة فارغة"} text={q ? "" : "ستُحفظ هنا المعلومات المهمة من مهامك القادمة."} />
        : (
          <ul className="space-y-2.5" data-testid="mem-list">
            {shown.map((i) => {
              const [nat, tone] = NATURE[i.nature] || [i.nature, "idle"];
              return (
                <li key={i.id} className="rounded-xl border bg-card px-4 py-3">
                  <div className="flex flex-wrap items-center gap-2 mb-2">
                    <Pill>{KIND[i.kind] || i.kind}</Pill><Pill tone={tone}>{nat}</Pill>
                    {i.subject && <span className="text-xs text-muted-foreground">{i.subject}</span>}
                    <span className="ms-auto text-[11px] text-muted-foreground">{fmtT(i.created_at)}</span>
                  </div>
                  {edit?.id === i.id ? (
                    <div className="space-y-2">
                      <Textarea value={edit?.text ?? ""} onChange={(e) => setEdit({ id: i.id, text: e.target.value })} maxLength={1000} />
                      <div className="flex gap-2">
                        <Button size="sm" onClick={() => act(() => api(`/api/memory/${i.id}`, { method: "PATCH", headers: H, json: { content: edit!.text } }), "حُفظ التصحيح").then(() => setEdit(null))}><Check /> احفظ</Button>
                        <Button size="sm" variant="ghost" onClick={() => setEdit(null)}><X /> إلغاء</Button>
                      </div>
                    </div>
                  ) : <p className="text-sm leading-relaxed" dir="auto">{i.content}</p>}
                  {edit?.id !== i.id && (
                    <div className="flex flex-wrap gap-1 mt-2 -ms-2">
                      <Button size="sm" variant="ghost" onClick={() => setEdit({ id: i.id, text: i.content })} data-testid="mem-edit"><Pencil /> صحّح</Button>
                      {i.nature !== "user_confirmed" && <Button size="sm" variant="ghost" onClick={() => act(() => api(`/api/memory/${i.id}`, { method: "PATCH", headers: H, json: { nature: "user_confirmed" } }), "أُكدت المعلومة")}><Check /> أكّد</Button>}
                      {i.nature !== "assumption" && <Button size="sm" variant="ghost" onClick={() => act(() => api(`/api/memory/${i.id}`, { method: "PATCH", headers: H, json: { nature: "assumption" } }), "صارت افتراضًا")}>اجعلها افتراضًا</Button>}
                      <Button size="sm" variant="ghost" className="text-destructive" onClick={() => act(() => api(`/api/memory/${i.id}`, { method: "DELETE", headers: H }), "حُذفت")} data-testid="mem-del"><Trash2 /> احذف</Button>
                    </div>
                  )}
                </li>
              );
            })}
          </ul>
        )}
    </div>
  );
}

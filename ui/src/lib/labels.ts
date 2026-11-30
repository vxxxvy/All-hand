export const fmtN = (n: any) => Number(n || 0).toLocaleString("ar-SA-u-nu-latn");
export const fmtT = (ts?: number | null) => ts ? new Date(ts * 1000).toLocaleString("ar-SA-u-nu-latn", { calendar: "gregory", dateStyle: "medium", timeStyle: "short" }) : "";
export function ago(ts?: number | null) {
  if (!ts) return "";
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 60) return "الآن";
  if (s < 3600) return `قبل ${Math.round(s / 60)} د`;
  if (s < 86400) return `قبل ${Math.round(s / 3600)} س`;
  return `قبل ${Math.round(s / 86400)} يوم`;
}
export const STATUS: Record<string, string> = { pending: "بانتظار", running: "قيد التنفيذ", done: "مُتحقق منها", failed: "فشلت", skipped: "لم تُنفذ" };
export const RUN_STATUS: Record<string, string> = {
  running: "يعمل", done: "اكتمل", partial: "اكتمل جزئيًا", failed: "فشل", cancelled: "أُوقف", interrupted: "انقطع",
  paused_quota: "متوقف: نفدت الحصة", paused_provider: "متوقف: المزود غير متاح", needs_input: "ينتظر معلومات",
};
export type Tone = "ok" | "run" | "warn" | "bad" | "idle";
export const RUN_TONE: Record<string, Tone> = {
  running: "run", done: "ok", partial: "warn", failed: "bad", cancelled: "idle", interrupted: "bad",
  paused_quota: "warn", paused_provider: "warn", needs_input: "warn",
};
export const RESUMABLE = ["interrupted", "failed", "partial", "cancelled", "paused_quota", "paused_provider"];
export const ROLE: Record<string, string> = { researcher: "باحث", analyst: "محلل", writer: "كاتب", coder: "مبرمج", reviewer: "مراجع", planner: "مخطط", critic: "ناقد", assistant: "مساعد" };
export const PHASE_NAME: Record<string, string> = {
  intake: "الاستقبال", planning: "التخطيط", research: "البحث", analysis: "التحليل", review: "المراجعة",
  finalization: "كتابة التقرير", final_review: "التدقيق النهائي", memory: "الذاكرة", other: "أخرى",
  agent: "التحليل", plan: "التخطيط", task: "التحليل", delivery: "التسليم",
};
export const phaseName = (p: any) => { const k = String(p || "").split(":")[0]; return PHASE_NAME[k] || k || "-"; };
export const CLARIFY_LABEL: Record<string, string> = { subject: "المنتج أو المشروع", budget: "الميزانية", market: "السوق" };
export const FORMAT_LABEL: Record<string, string> = { md: "Markdown", docx: "Word", xlsx: "Excel", pptx: "PowerPoint", pdf: "PDF", csv: "CSV" };
export const KIND: Record<string, string> = { profile: "عنك", project: "مشروع", decision: "قرار", finding: "معلومة", task: "مهمة سابقة", note: "تنبيه" };
export const NATURE: Record<string, [string, Tone]> = {
  user_stated: ["قلتَه أنت", "ok"], user_confirmed: ["أكدتَه", "ok"], external_source: ["مصدر خارجي", "run"],
  task_output: ["نتيجة الفريق", "run"], inferred: ["استنتاج", "warn"], assumption: ["افتراض", "warn"],
  scenario: ["اختباري", "bad"], unverified: ["غير مؤكد", "warn"],
};
export const EXAMPLES = [
  { t: "دراسة فرصة منتج", d: "ادرس فرصة إطلاق منتج جديد في السوق السعودي، وابحث عن المنافسين، وحلل الأسعار والطلب، واكتب خطة تنفيذ وتقريرًا ماليًا، وأعد ملفًا نهائيًا" },
  { t: "سوق المقاهي في جدة", d: "ادرس سوق المقاهي المختصة في جدة واقترح خطة إطلاق بميزانية 200 ألف ريال" },
  { t: "مقارنة منصات المتاجر", d: "قارن بين أفضل 3 منصات متاجر إلكترونية للسوق السعودي من حيث التكلفة والمزايا" },
  { t: "كود مع اختبارات", d: "اكتب دالة Python تتحقق من صحة رقم الآيبان السعودي مع اختبارات" },
];

const R = (r: any) => ROLE[r] || r;
export const LABEL: Record<string, (e: any) => string> = {
  run_interrupted: () => "انقطع التشغيل لأن الخادم يُعاد تشغيله؛ يمكن استكماله",
  resumed: (e) => `استكمال من ${e.from}: إعادة استخدام ${e.reused?.length ?? 0} مهمة، وتنفيذ ${e.remaining?.length ?? 0}`,
  run_started: (e) => `بدأ المنسق (${e.llm?.provider}${e.llm?.model ? ": " + e.llm.model : ""})، حتى ${e.max_agents} وكيلًا`,
  planning: () => "المنسق يخطط",
  goal_checked: (e) => { const bad = (e.checks || []).filter((c: any) => !c.ok); return bad.length ? `تدقيق أرقام طلبك: ${bad.length} علاقة غير صحيحة` : `تدقيق أرقام طلبك: ${(e.checks || []).length} علاقة صحيحة`; },
  intake_brief: (e) => e.blocking?.length ? `تحليل الطلب: ينقصه ${e.blocking.map((k: string) => CLARIFY_LABEL[k] || k).join("، ")}` : "تحليل الطلب: المعطيات الأساسية موجودة",
  clarification_needed: () => "ينتظر إجابتك عن أسئلة الطلب",
  clarification_answered: () => "وصلت إجاباتك عن أسئلة الطلب",
  clarification_timeout: () => "انتهت مهلة الإجابة؛ لم يُنفَّذ شيء",
  plan_awaiting_approval: () => "الخطة جاهزة وتنتظر اعتمادك",
  plan_decision: (e) => ({ approve: "اعتمدتَ الخطة", reject: "رفضتَ الخطة", timeout: "انتهت مهلة الاعتماد" } as any)[e.action] || e.action,
  plan: (e) => `خطة: ${e.tasks?.length ?? 0} مهام — ${e.summary || ""}`,
  plan_adjusted: (e) => `عُدّلت الخطة: ${e.reason || ""}`,
  research_started: (e) => e.resumed ? "البحث: أُعيد استخدام ما جُمع سابقًا" : "بدأ البحث في المصادر",
  research_round: (e) => `جولة بحث ${e.round}: ${(e.facets || []).length} محاور`,
  research_round_done: (e) => `انتهت جولة البحث ${e.round}`,
  agent_spawned: (e) => `وكيل ${e.agent} (${R(e.role)}) للمهمة ${e.task}${e.attempt > 1 ? " — محاولة " + e.attempt : ""}`,
  tool_call: (e) => `${e.agent} ← ${e.tool}: ${JSON.stringify(e.input ?? "").slice(0, 120)}`,
  tool_result: (e) => `نتيجة ${e.tool}: ${String(e.preview || "").slice(0, 140)}`,
  verified: (e) => `المدقق ${e.pass ? "قبل" : "رفض"} ${e.task} (${e.score ?? "-"}/10)${e.issues?.length ? " — " + e.issues[0] : ""}`,
  task_delegated: (e) => `المهمة ${e.task} أُسندت إلى فريق فرعي`,
  task_finished: (e) => `المهمة ${e.task}: ${STATUS[e.status] || e.status}${e.reason ? " — " + e.reason : ""}`,
  task_skipped: (e) => `تخطي ${e.task}: ${e.reason}`,
  agent_error: (e) => `خطأ عند ${e.agent}: ${e.error}`,
  research_gate: (e) => e.verdict === "sufficient" ? "فحص كفاية البحث: كافٍ" : `فحص كفاية البحث: غير كافٍ${(e.gaps || []).length ? " — " + e.gaps.slice(0, 2).join("، ") : ""}`,
  research_search: (e) => `بحث: «${String(e.query || "").slice(0, 80)}»${e.results != null ? ` · ${e.results} نتيجة` : ""}`,
  evidence: (e) => `مصدر ${({ discovered: "عُثر عليه", opened: "فُتح", extracted: "استُخرج نصه", relevant: "ذو صلة", cited: "استُشهد به" } as any)[e.stage] || e.stage || ""}: ${e.title || e.url || ""}`,
  research_stats: (e) => `البحث: ${e.search_calls} بحثًا، ${e.pages_read} صفحة قُرئت، ${e.sources_in_answer} مصدرًا في الجواب`,
  synthesizing: (e) => e.unverified ? "يكتب مسودة موسومة بأنها غير متحقق منها" : "المنسق يجمع النتائج ويكتب التقرير",
  final_check: (e) => `التحقق النهائي: ${e.pass ? "مقبول" : "مرفوض"} (${e.score}/10)`,
  memory_recalled: (e) => `استرجع ${e.count} معلومة من الذاكرة`,
  memory_saved: (e) => `حُفظ في الذاكرة ${e.count} معلومة`,
  memory_error: (e) => `تعذر عمل الذاكرة: ${e.error}`,
  memory_skipped: (e) => `لم يُحفظ في الذاكرة: ${e.reason}`,
  run_error: (e) => `خطأ: ${e.error}`,
  run_cancelled: () => "أُوقفت المهمة",
  file_created: (e) => `أُنشئ الملف ${e.name} (${fmtN(e.bytes)} بايت) وتُحقق منه`,
  file_failed: (e) => `تعذر إنشاء الملف: ${e.error || "فشل التحقق"}`,
  review_reused: (e) => `أُعيد استخدام مراجعة ${e.task}`,
  section_reused: (e) => `أُعيد استخدام قسم ${e.section}`,
  report_revision: (e) => `تصحيح أقسام مرفوضة: ${(e.sections || []).join("، ")}`,
  retries_stopped: (e) => `أُوقفت إعادة المحاولة لـ ${e.task}: ${e.reason}`,
  budget_delta: (e) => `تغيير الميزانية: يُعاد حساب ${(e.affected || []).join("، ") || "لا شيء"}`,
  owner_question: (e) => `سؤال لك من الفريق: ${e.question}`,
  owner_answered: () => "وصلت إجابتك، ويكمل الفريق العمل",
  owner_answer_timeout: () => "لم تصل إجابة؛ تابع الفريق بافتراض موسوم",
  provider_switched: (e) => `انتقل إلى مزود مجاني آخر: ${e.from} ← ${e.to}`,
  run_paused: (e) => `توقف مؤقت في مرحلة ${phaseName(e.phase || e.step)}: ${e.message || ""}`,
  run_finished: (e) => `انتهى: ${RUN_STATUS[e.status] || e.status} — ${e.agents_spawned ?? 0} وكيلًا، ${e.usage?.calls ?? 0} استدعاء`,
};
export const MINOR = new Set(["tool_call", "tool_result", "research_round_done", "planning", "agent_spawned", "memory_recalled", "memory_excluded", "memory_skipped", "evidence", "research_search"]);
export function eventTone(e: any): Tone {
  if (/error|failed|skipped/.test(e.type) || e.pass === false) return "bad";
  if (e.type === "run_paused" || e.type === "retries_stopped") return "warn";
  if (["file_created", "final_check", "research_started", "budget_delta", "owner_answered"].includes(e.type)) return "ok";
  return "idle";
}
export const PHASES = ["التخطيط", "البحث", "التحليل والمراجعة", "كتابة التقرير", "التسليم"];
const PHASE_IDX: Record<string, number> = { intake: 0, planning: 0, plan: 0, start: 0, research: 1, analysis: 2, review: 2, task: 2, finalization: 3, final_review: 3, memory: 4, delivery: 4 };
export function phaseOf(r: any) {
  const types = new Set((r.events || []).map((e: any) => e.type));
  let i = 0;
  if (types.has("research_started")) i = 1;
  if (types.has("agent_spawned") || types.has("verified")) i = 2;
  if (types.has("synthesizing") || types.has("final_check")) i = 3;
  if (types.has("file_created") || types.has("file_failed")) i = 4;
  const cp = r.checkpoint?.phase;
  if (cp in PHASE_IDX) i = Math.max(i, PHASE_IDX[cp]);
  if (r.pause) { const p = String(r.pause.phase || r.pause.step || "").split(":")[0]; if (p in PHASE_IDX) i = PHASE_IDX[p]; }
  return { i, research: types.has("research_started") };
}

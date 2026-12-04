/* AGOS web UI — plain JS, no build step. Talks only to this server's /api and /health. */
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const fmtN = (n) => Number(n || 0).toLocaleString("ar-SA");
const store = {
  get: (k, d = null) => { try { const v = localStorage.getItem(k); return v == null ? d : v; } catch { return d; } },
  set: (k, v) => { try { localStorage.setItem(k, v); } catch { /* private mode */ } },
};

const STATUS = {pending: "بانتظار", running: "قيد التنفيذ", done: "مُتحقق منها", failed: "فشلت", skipped: "لم تُنفذ"};
const RUN_STATUS = {running: "يعمل", done: "اكتمل", partial: "اكتمل جزئيًا", failed: "فشل", cancelled: "أُوقف",
  interrupted: "انقطع", paused_quota: "متوقف مؤقتًا: نفدت حصة النموذج", paused_provider: "متوقف مؤقتًا: المزود غير متاح",
  needs_input: "لم يبدأ: ينقص الطلب معلومات"};
const RUN_SHORT = {paused_quota: "متوقف: الحصة", paused_provider: "متوقف: المزود", needs_input: "ينتظر معلومات"};
const RUN_CLASS = {running: "running", done: "done", partial: "pending", interrupted: "failed", cancelled: "pending",
  paused_quota: "pending", paused_provider: "pending", needs_input: "pending"};
const RESUMABLE = ["interrupted", "failed", "partial", "cancelled", "paused_quota", "paused_provider"];
const ROLE = {researcher: "باحث", analyst: "محلل", writer: "كاتب", coder: "مبرمج", reviewer: "مراجع", planner: "مخطط", critic: "ناقد"};
const PHASE_NAME = {intake: "الاستقبال", planning: "التخطيط", research: "البحث", analysis: "التحليل", review: "المراجعة",
  finalization: "كتابة التقرير", final_review: "التدقيق النهائي", memory: "الذاكرة", other: "أخرى",
  agent: "التحليل", plan: "التخطيط", task: "التحليل", delivery: "التسليم"};
const phaseName = (p) => { const k = String(p || "").split(":")[0]; return PHASE_NAME[k] || k || "-"; };
const EXAMPLES = [
  "ادرس فرصة إطلاق منتج جديد في السوق السعودي، وابحث عن المنافسين، وحلل الأسعار والطلب، واكتب خطة تنفيذ وتقريرًا ماليًا، وأعد ملفًا نهائيًا",
  "ادرس سوق المقاهي المختصة في جدة واقترح خطة إطلاق بميزانية 200 ألف ريال",
  "قارن بين أفضل 3 منصات متاجر إلكترونية للسوق السعودي من حيث التكلفة والمزايا",
  "اكتب دالة Python تتحقق من صحة رقم الآيبان السعودي مع اختبارات",
];
const FREE_DAILY = 100;

// ---------- feedback: toasts and in-page dialogs (native alert/confirm/prompt can be blocked) ----------
function toast(msg, kind = "") {
  const t = document.createElement("div");
  t.className = "toast " + kind; t.textContent = msg; $("#toasts").append(t);
  setTimeout(() => t.remove(), kind === "bad" ? 7000 : 4000);
}
function ask({title, text = "", input = null, ok = "تأكيد", danger = false}) {
  return new Promise((resolve) => {
    const m = $("#modal"), inp = $("#modalInput");
    $("#modalTitle").textContent = title; $("#modalText").textContent = text;
    inp.classList.toggle("hidden", input == null); inp.value = input ?? "";
    $("#modalOk").textContent = ok; $("#modalOk").classList.toggle("danger", danger);
    m.classList.remove("hidden"); (input != null ? inp : $("#modalOk")).focus();
    const done = (v) => { m.classList.add("hidden"); document.removeEventListener("keydown", key); resolve(v); };
    const key = (e) => { if (e.key === "Escape") done(null); };
    document.addEventListener("keydown", key);
    $("#modalOk").onclick = () => done(input != null ? inp.value : true);
    $("#modalCancel").onclick = () => done(null);
    m.onclick = (e) => { if (e.target === m) done(null); };
  });
}

// in-page confirmation (native confirm() can be blocked inside embedded views)
const sure = (text, danger = true) => ask({title: text, ok: "تأكيد", danger});

// ---------- theme ----------
$("#themeBtn").onclick = () => {
  const t = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = t; store.set("ah_theme", t);
};

// ---------- settings ----------
const fields = ["apiKey", "baseUrl", "model", "accessCode", "maxAgents", "memSpace", "execToken"];
function loadSettings() {
  let s = {};
  try { s = JSON.parse(store.get("ah_settings", "{}")) || {}; } catch { s = {}; }
  fields.forEach((f) => { if (s[f]) $("#" + f).value = s[f]; });
  $("#memOn").checked = s.memOn !== false;
  if (!/^[A-Za-z0-9_-]{20,200}$/.test($("#memSpace").value)) $("#memSpace").value = newSpace();
  const p = ["free", "byok", "platform", "auto"].includes(s.provider) ? s.provider : "free";
  document.querySelector(`input[name=provider][value=${p}]`).checked = true;
  syncProvider();
}
function settings() {
  const s = {provider: provider()};
  fields.forEach((f) => (s[f] = $("#" + f).value.trim()));
  s.memOn = $("#memOn").checked;
  return s;
}
function saveSettings() { store.set("ah_settings", JSON.stringify(settings())); }
const provider = () => document.querySelector("input[name=provider]:checked").value;
function syncProvider() {
  $$("[data-for]").forEach((el) => el.classList.toggle("hidden", !el.dataset.for.split(" ").includes(provider())));
}
$$("input[name=provider]").forEach((r) => r.addEventListener("change", () => { syncProvider(); saveSettings(); renderHealth(); analyze(); }));
fields.forEach((f) => $("#" + f).addEventListener("change", saveSettings));
$("#memOn").addEventListener("change", () => { saveSettings(); loadMemory(); });
$("#memSpace").addEventListener("change", () => { saveSettings(); loadMemory(); });
function newSpace() {
  const b = crypto.getRandomValues(new Uint8Array(16));
  return "mem_" + Array.from(b, (x) => x.toString(16).padStart(2, "0")).join("");
}
const memSpace = () => ($("#memOn").checked && /^[A-Za-z0-9_-]{20,200}$/.test($("#memSpace").value.trim()) ? $("#memSpace").value.trim() : null);
const openSettings = () => { $("#settings").classList.remove("hidden"); $("#settingsClose").focus(); };
const closeSettings = () => { $("#settings").classList.add("hidden"); $("#settingsBtn").focus(); };
$("#settingsBtn").onclick = openSettings;
$("#settingsClose").onclick = closeSettings;
$("#settings").addEventListener("click", (e) => { if (e.target.id === "settings") closeSettings(); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && !$("#settings").classList.contains("hidden")) closeSettings(); });

// ---------- markdown (small, safe: escape first) ----------
function md(src) {
  const blocks = [];
  let n = 0;
  let s = esc(src).replace(/```(\w*)\n([\s\S]*?)```/g, (_, l, c) => { blocks.push(`<pre><code>${c}</code></pre>`); return `\u0000${blocks.length - 1}\u0000`; });
  s = s.replace(/^#{4,6} (.*)$/gm, "<h4>$1</h4>").replace(/^### (.*)$/gm, "<h4>$1</h4>")
    .replace(/^#{1,2} (.*)$/gm, (_, t) => `<h3 id="sec-${n++}">${t}</h3>`)
    .replace(/^&gt; ?(.*)$/gm, "<blockquote>$1</blockquote>")
    .replace(/\*\*(.+?)\*\*/g, "<b>$1</b>").replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>')
    .replace(/(^|[\s(])(https?:\/\/[^\s<)]+)/g, '$1<a href="$2" target="_blank" rel="noopener noreferrer">$2</a>');
  s = s.replace(/(?:^\|.*\|\s*$\n?)+/gm, (tbl) => {
    const rows = tbl.trim().split("\n").filter((r) => !/^\|[\s:|-]+\|?\s*$/.test(r));
    return '<div class="tbl"><table>' + rows.map((r) => "<tr>" + r.replace(/^\||\|\s*$/g, "").split("|").map((c) => `<td>${c.trim()}</td>`).join("") + "</tr>").join("") + "</table></div>\n";
  });
  s = s.replace(/(?:^\s*(?:[-*•]|\d+[.)]) .*$\n?)+/gm, (list) => "<ul>" + list.trim().split("\n").map((l) => `<li>${l.replace(/^\s*(?:[-*•]|\d+[.)]) /, "")}</li>`).join("") + "</ul>\n");
  s = s.split(/\n{2,}/).map((p) => (/^\s*<(h\d|ul|div|table|pre|blockquote)/.test(p) || p.includes("\u0000") ? p : `<p>${p.replace(/\n/g, "<br>")}</p>`)).join("\n");
  return s.replace(/\u0000(\d+)\u0000/g, (_, i) => blocks[i]);
}

// ---------- smart composer: reads the request locally (no model call, no quota spent) ----------
const CITIES = ["الرياض", "جدة", "مكة", "المدينة المنورة", "الدمام", "الخبر", "الظهران", "الطائف", "تبوك", "أبها", "خميس مشيط", "بريدة", "القصيم", "حائل", "جازان", "نجران", "ينبع", "الجبيل", "الأحساء", "العلا", "نيوم"];
const MARKETS = /السوق السعودي|السعودية|المملكة|الخليج|دول الخليج|الإمارات|دبي|الكويت|قطر|البحرين|عُمان|مصر|الأردن/;
const INTENTS = [
  ["research", "بحث سوق", /ادرس|ابحث|سوق|منافس|دراسة|استكشف|حلّ?ل الطلب|الطلب/],
  ["finance", "تحليل مالي", /ميزاني|تكلف|تكاليف|مالي|عائد|ربح|أسعار|سعر|تسعير|استثمار|تمويل|نقطة التعادل/],
  ["plan", "خطة تنفيذ", /خطة|تنفيذ|إطلاق|خارطة|جدول زمني|مراحل/],
  ["compare", "مقارنة", /قارن|مقارنة|أفضل \d|بين .* و/],
  ["code", "برمجة", /دالة|كود|برنامج|سكربت|Python|JavaScript|API|SQL|خوارزمية/i],
  ["explain", "شرح", /اشرح|ما هو|ما هي|كيف يعمل|بسّط/],
  ["file", "ملف نهائي", /ملف|تقرير|PDF|مستند|عرض تقديمي/],
];
const AMOUNT = /(\d[\d,٬.]*)\s*(ألف|الف|آلاف|مليون|ملايين|مليار|k|K|M)?\s*(ريال|ر\.س|SAR|دولار|\$|درهم)?/;
const toLatin = (s) => s.replace(/[٠-٩]/g, (d) => "٠١٢٣٤٥٦٧٨٩".indexOf(d)).replace(/٫/g, ".").replace(/٬/g, ",");
function budgetIn(text) {
  const t = toLatin(text || "");
  for (const line of t.split(/[\n،,.؛]/)) {
    if (!/ميزاني|budget|رأس المال/i.test(line)) continue;
    const m = line.match(AMOUNT);
    if (!m) continue;
    let v = parseFloat(m[1].replace(/[,٬]/g, ""));
    v *= {"ألف": 1e3, "الف": 1e3, "آلاف": 1e3, k: 1e3, K: 1e3, "مليون": 1e6, "ملايين": 1e6, M: 1e6, "مليار": 1e9}[m[2]] || 1;
    if (v >= 1000) return {value: v, unit: m[3] || "ريال", text: m[0].trim()};
  }
  return null;
}
const money = (v) => v >= 1e6 ? `${+(v / 1e6).toFixed(2)} مليون` : v >= 1e3 ? `${+(v / 1e3).toFixed(1)} ألف` : String(v);
function analyze() {
  const g = $("#goal").value.trim(), box = $("#insight");
  store.set("ah_draft", $("#goal").value);
  if (g.length < 12) { box.className = "insight"; box.innerHTML = ""; return; }
  const intents = INTENTS.filter(([, , re]) => re.test(g));
  const ids = new Set(intents.map((i) => i[0]));
  const budget = budgetIn(g);
  const city = CITIES.find((c) => g.includes(c));
  const market = g.match(MARKETS)?.[0];
  const period = g.match(/خلال \S+ (?:شهر|أشهر|شهرًا|سنة|سنوات|أسابيع)|\d+\s*(?:شهر|أشهر|شهرًا|سنة|سنوات)|الربع \S+|عام \d{4}/)?.[0];
  const business = ids.has("research") || ids.has("finance") || ids.has("plan");
  const found = [];
  if (budget) found.push(["الميزانية", `${money(budget.value)} ${budget.unit}`]);
  if (city || market) found.push(["النطاق", city || market]);
  if (period) found.push(["المدة", period]);
  const add = [];
  if (business && !budget) add.push(["بميزانية 200 ألف ريال", "حدد الميزانية لتُحسب الخطة المالية بأرقام حقيقية"]);
  if (business && !city && !market) add.push(["في السوق السعودي", "حدد السوق أو المدينة"]);
  if (ids.has("plan") && !period) add.push(["خلال 12 شهرًا", "حدد الأفق الزمني"]);
  if (business && !ids.has("file")) add.push(["وأعد ملفًا نهائيًا", "اطلب ملفًا جاهزًا للتنزيل"]);
  if (/منتج جديد|منتج ما|فكرة/.test(g) && !/(قهوة|عطر|تطبيق|ملابس|غذا|مشروب|منصة|خدمة|متجر)/.test(g))
    add.push(["(اذكر نوع المنتج)", "نوع المنتج غير محدد؛ تحديده يجعل البحث عن المنافسين والأسعار أدق"]);
  // clarity: what a team needs to work without guessing
  const clarity = Math.min(100, 25 + intents.length * 12 + (budget ? 18 : 0) + (city || market ? 15 : 0) + (period ? 8 : 0) + Math.min(14, g.length / 12)
    - (business ? (!budget ? 10 : 0) + (!city && !market ? 8 : 0) : 0));
  // rough model-reply estimate, so the free daily limit is not a surprise
  const tasks = Math.max(1, Math.min(6, intents.filter(([k]) => k !== "file").length + (business ? 1 : 0)));
  const research = ids.has("research") || ids.has("compare") ? 18 : 0;
  const lo = 1 + tasks * 2 + 3 + Math.round(research * 0.6), hi = 2 + tasks * 4 + 5 + research;
  const held = provider() === "free" && HEALTH.hold;
  box.className = "insight on";
  box.innerHTML = `
    <div class="insight-row"><b>فهمتُ أنها</b>${intents.length ? intents.map(([, n]) => `<span class="badge s-running">${n}</span>`).join("") : '<span class="badge">مهمة عامة</span>'}
      ${found.map(([k, v]) => `<span class="badge s-done">${esc(k)}: ${esc(v)}</span>`).join("")}</div>
    ${add.length ? `<div class="insight-row"><b>لنتيجة أدق</b>${add.map(([t, why]) => `<button type="button" class="chip add" data-add="${esc(t)}" title="${esc(why)}">+ ${esc(t)}</button>`).join("")}</div>` : ""}
    <div class="insight-row"><b>وضوح الطلب</b><span class="meter"><i><u style="width:${clarity}%"></u></i><small class="muted">${Math.round(clarity)}%</small></span>
      <small class="muted">· تقدير الاستهلاك: ${lo}–${hi} ردًا من النموذج${provider() === "free" ? ` (الحد المجاني نحو ${FREE_DAILY} يوميًا)` : ""}</small></div>
    ${held ? `<div class="hint warn">الحصة المجانية نفدت الآن${HEALTH.until ? " حتى " + esc(HEALTH.until) : ""}. يمكنك البدء: ستتوقف المهمة مؤقتًا دون فقدان أي عمل، ثم تكملها بزر «أكمل من حيث توقفت».</div>`
      : provider() === "free" && hi > FREE_DAILY * 0.6 ? `<div class="hint warn">المهمة كبيرة على الحد المجاني. إن نفدت الحصة يُحفظ العمل وتُستأنف من المرحلة التي توقفت عندها.</div>` : ""}`;
  $$("[data-add]", box).forEach((b) => (b.onclick = () => {
    const t = b.dataset.add, ta = $("#goal");
    if (t.startsWith("(")) { ta.focus(); toast("أضف نوع المنتج في نص الطلب، مثل: قهوة مختصة معلبة"); return; }
    ta.value = ta.value.trim().replace(/[.،]$/, "") + (/^و/.test(t) ? "، " : " ") + t; analyze(); ta.focus();
  }));
}
let analyzeTimer;
$("#goal").addEventListener("input", () => { clearTimeout(analyzeTimer); analyzeTimer = setTimeout(analyze, 180); });
$("#goal").addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); startRun(); } });
$("#followGoal").addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); $("#followBtn").click(); } });

// ---------- model availability (/health) ----------
const HEALTH = {hold: null, until: "", ok: null};
async function checkHealth() {
  try {
    // diagnostics are the owner's (/api/admin/health, session cookie); without a session only liveness is public
    let r = await fetch("/api/admin/health", {cache: "no-store"});
    if (r.status === 401 || r.status === 403 || r.status === 503) r = await fetch("/health", {cache: "no-store"});
    if (!r.ok) throw new Error("health " + r.status);
    const h = await r.json();
    const holds = h.model_holds || [];
    HEALTH.ok = true;
    HEALTH.hold = holds.find((x) => /pollinations/i.test(x.endpoint || "")) || null;
    HEALTH.until = HEALTH.hold?.until ? new Date(HEALTH.hold.until * 1000).toLocaleString("ar-SA", {hour: "2-digit", minute: "2-digit", weekday: "short"}) : "";
  } catch { HEALTH.ok = false; }
  renderHealth(); analyze();
}
function renderHealth() {
  const pill = $("#modelPill"), txt = $("#modelPillText"), banner = $("#banner");
  const p = provider();
  let cls = "ok", label = {free: "النموذج المجاني متاح", byok: "مفتاحك الخاص", platform: "مفتاح المنصة", auto: "تلقائي مجاني"}[p];
  if (HEALTH.ok === false) { cls = "bad"; label = "الخادم لا يستجيب"; }
  else if (p === "free" && HEALTH.hold) { cls = "warn"; label = HEALTH.hold.kind === "quota_exhausted" ? `الحصة نفدت${HEALTH.until ? " حتى " + HEALTH.until : ""}` : "المزود معلّق مؤقتًا"; }
  pill.className = "pill " + cls; txt.textContent = label;
  pill.title = p === "free" ? "Pollinations المجاني: نحو 100 رد يوميًا لكل عنوان IP" : "";
  const show = p === "free" && HEALTH.hold;
  banner.classList.toggle("hidden", !show);
  if (show) banner.innerHTML = `حصة النموذج المجاني نفدت لهذا اليوم${HEALTH.until ? ` وتعود ${esc(HEALTH.until)}` : ""}. أي مهمة تبدأها الآن ستتوقف مؤقتًا ويُحفظ عملها، ثم تكملها من المرحلة نفسها. أو استخدم مفتاحك الخاص من <a href="#" id="bannerSettings">الإعدادات</a>.`;
  const bs = $("#bannerSettings"); if (bs) bs.onclick = (e) => { e.preventDefault(); openSettings(); };
}
$("#modelPill").onclick = () => { checkHealth(); openSettings(); };

// ---------- run ----------
let current = null, es = null, refreshTimer = null, lastRun = null;
function clientKey() {
  let k = store.get("ah_client_key");
  if (!/^[A-Za-z0-9_-]{20,200}$/.test(k || "")) { k = newSpace().replace("mem_", "cli_"); store.set("ah_client_key", k); }
  return k;
}
async function api(path, opts = {}) {
  const r = await fetch(path, {...opts, headers: {"Content-Type": "application/json", "X-Client-Key": clientKey(), ...(opts.headers || {})}});
  const body = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof body.detail === "string" ? body.detail : `HTTP ${r.status}`);
  return body;
}

$("#runBtn").onclick = () => startRun();
async function startRun(resumeFrom = null, followUpOf = null, followGoal = null) {
  const goal = (followGoal ?? $("#goal").value).trim();
  if (!goal && !resumeFrom) { toast("اكتب ما تريد إنجازه أولًا", "warn"); return (followUpOf ? $("#followGoal") : $("#goal")).focus(); }
  saveSettings();
  const s = settings();
  if (s.provider === "byok" && !s.apiKey) { toast("أدخل مفتاح API في الإعدادات أو اختر المجاني", "warn"); return openSettings(); }
  if ((s.provider === "platform" || s.provider === "auto") && !s.accessCode) { toast("أدخل رمز الوصول في الإعدادات", "warn"); return openSettings(); }
  const body = {goal: goal || lastRun?.goal || "", provider: s.provider, api_key: s.apiKey || null, base_url: s.baseUrl || null,
    model: s.model || null, access_code: s.accessCode || null, max_agents: s.maxAgents ? Number(s.maxAgents) : null, memory_space: memSpace(),
    scenario: $("#scenario").checked, approve_plan: $("#approvePlan").checked && !resumeFrom && !followUpOf, resume_from: resumeFrom, follow_up_of: followUpOf};
  $("#runBtn").disabled = true;
  try {
    // an owner-issued code-execution token (only used when the server enables guarded code execution)
    const {id} = await api("/api/runs", {method: "POST", body: JSON.stringify(body), headers: s.execToken ? {"X-Exec-Token": s.execToken} : {}});
    if (!followUpOf && !resumeFrom) store.set("ah_draft", "");
    toast(resumeFrom ? "يُستكمل العمل من حيث توقف" : followUpOf ? "بدأت المتابعة على نتيجة المهمة السابقة" : "بدأ الفريق العمل");
    openRun(id);
    loadHistory();
  } catch (e) {
    toast(e.message, "bad");
    if (/مفتاح|رمز|key/i.test(e.message)) openSettings();
    $("#runBtn").disabled = false;
  }
}
$("#cancelBtn").onclick = async () => {
  if (!current) return;
  if (!(await ask({title: "إيقاف المهمة؟", text: "يُحفظ ما أُنجز، ويمكنك استكمالها لاحقًا.", ok: "أوقف", danger: true}))) return;
  api(`/api/runs/${current}/cancel`, {method: "POST"}).then(() => toast("طُلب الإيقاف")).catch((e) => toast(e.message, "bad"));
};

function openRun(id) {
  current = id; lastRun = null;
  if (es) es.close();
  try { history.replaceState(null, "", "#run=" + id); } catch { /* sandboxed */ }
  $("#live").classList.remove("hidden");
  $("#log").innerHTML = ""; $("#board").innerHTML = '<div class="skeleton"></div><div class="skeleton" style="width:70%"></div>'; $("#verdict").textContent = "";
  $("#result").className = "md muted"; $("#result").textContent = "قيد العمل...";
  ["#followCard", "#exportBtn", "#exportFmt", "#copyBtn", "#toc", "#deltaCard", "#usageCard"].forEach((s) => $(s).classList.add("hidden"));
  $$("#history li").forEach((li) => li.classList.toggle("active", li.dataset.id === id));
  refresh();
  es = streamEvents(id, onEvent, () => refresh());
  $("#live").scrollIntoView({behavior: "smooth", block: "start"});
}

// Server-sent events over fetch, so the private X-Client-Key header can be sent (EventSource cannot).
function streamEvents(id, onMsg, onEnd) {
  const ctl = new AbortController();
  (async () => {
    try {
      const r = await fetch(`/api/runs/${id}/events`, {headers: {"X-Client-Key": clientKey()}, signal: ctl.signal});
      if (!r.ok || !r.body) throw new Error(`HTTP ${r.status}`);
      const reader = r.body.getReader(), dec = new TextDecoder();
      let buf = "";
      for (;;) {
        const {value, done} = await reader.read();
        if (done) break;
        buf += dec.decode(value, {stream: true});
        let i;
        while ((i = buf.indexOf("\n\n")) >= 0) {
          const chunk = buf.slice(0, i); buf = buf.slice(i + 2);
          const data = chunk.split("\n").filter((l) => l.startsWith("data: ")).map((l) => l.slice(6)).join("\n");
          if (data) { try { onMsg(JSON.parse(data)); } catch { /* malformed event: skip */ } }
        }
      }
    } catch (e) { if (e.name === "AbortError") return; }
    onEnd();
  })();
  return {close: () => ctl.abort()};
}

// Labels return plain text; onEvent escapes once.
const LABEL = {
  run_interrupted: () => "انقطع التشغيل لأن الخادم يُعاد تشغيله؛ يمكنك استكماله لاحقًا",
  resumed: (e) => `استكمال المهمة ${e.from}: إعادة استخدام ${e.reused?.length ?? 0} مهمة مُتحقق منها، وتنفيذ ${e.remaining?.length ?? 0}${e.research_reused ? "، والبحث محفوظ" : ""}`,
  run_started: (e) => `بدأ المنسق (${e.llm?.provider}${e.llm?.model ? ": " + e.llm.model : ""})، ميزانية ${e.max_agents} وكيلًا`,
  planning: (e) => `المنسق يخطط${e.scope && e.scope !== "root" ? " لفريق فرعي " + e.scope : ""}`,
  goal_checked: (e) => {
    const bad = (e.checks || []).filter((c) => !c.ok);
    return bad.length ? "تدقيق حسابي لأرقام طلبك: " + bad.map((c) => `«${c.text}» — الصحيح ${c.expr} = ${Number(c.correct).toLocaleString("ar")} ${c.unit || ""}`).join("؛ ")
      : `تدقيق حسابي لأرقام طلبك: ${(e.checks || []).length} علاقة صحيحة`;
  },
  intake_brief: (e) => e.blocking?.length ? `تحليل الطلب: ينقصه ${e.blocking.map((k) => CLARIFY_LABEL[k] || k).join("، ")}` : "تحليل الطلب: المعطيات الأساسية موجودة",
  clarification_needed: () => "ينتظر إجابتك عن أسئلة الطلب؛ لن يُستهلك أي رد قبلها",
  clarification_answered: (e) => `أجبتَ: ${Object.entries(e.answers || {}).map(([k, v]) => `${CLARIFY_LABEL[k] || k}: ${v}`).join("، ") || "—"}${e.assumed?.length ? `؛ وافتراض: ${e.assumed.map((k) => CLARIFY_LABEL[k] || k).join("، ")}` : ""}`,
  clarification_timeout: () => "انتهت مهلة الانتظار دون إجابة؛ لم يُنفَّذ شيء ولم يُستهلك أي رد",
  financial_model: (e) => e.missing ? `${e.task}: لم يُرسل نموذج مالي، وتُراجع الأرقام كما كُتبت`
    : e.ok ? `${e.task}: حسب النظام النموذج المالي من الافتراضات` + ((e.problems || []).length ? ` (أُعيد وسم ${e.problems.length} رقمًا افتراضًا)` : "")
    : `${e.task}: نموذج مالي غير صالح: ${(e.errors || []).join("؛ ")}`,
  plan_adjusted: (e) => `حُذفت من الخطة مهمة التجميع ${(e.dropped || []).join("، ")}: ${e.reason || ""}`,
  plan_awaiting_approval: () => "الخطة جاهزة وتنتظر اعتمادك؛ لن يعمل أي وكيل قبل قرارك",
  plan_decision: (e) => ({approve: `اعتمدتَ الخطة${e.dropped?.length ? "، وأزلت " + e.dropped.join("، ") : ""}${e.note ? "، مع ملاحظة: " + e.note : ""}`,
    reject: "رفضتَ الخطة؛ لن يُنفَّذ شيء", timeout: "انتهت مهلة الاعتماد دون قرار؛ لم يُنفَّذ شيء"})[e.action] || e.action,
  plan: (e) => `خطة${e.scope && e.scope !== "root" ? " فرعية" : ""}: ${e.tasks?.length ?? 0} مهام — ${e.summary || ""}`,
  research_started: (e) => e.resumed ? "البحث: أُعيد استخدام ما جُمع وقُرئ سابقًا" : "بدأ البحث في المصادر",
  research_round: (e) => `جولة بحث ${e.round}: ${(e.facets || []).length} محاور`,
  research_round_done: (e) => `انتهت جولة البحث ${e.round}`,
  agent_spawned: (e) => `أُنشئ الوكيل ${e.agent} (${ROLE[e.role] || e.role}) للمهمة ${e.task}${e.attempt > 1 ? " — محاولة " + e.attempt : ""}`,
  tool_call: (e) => `${e.agent} يستخدم ${e.tool}: ${JSON.stringify(e.input ?? "").slice(0, 140)}`,
  tool_result: (e) => `نتيجة ${e.tool}: ${String(e.preview || "").slice(0, 160)}`,
  verified: (e) => `المدقق: ${e.pass ? "قبل" : "رفض"} ناتج ${e.task} (${e.score ?? "-"}/10)${e.issues?.length ? " — " + e.issues[0] : ""}`,
  task_delegated: (e) => `المهمة ${e.task} كبيرة؛ أُسندت إلى فريق فرعي`,
  task_finished: (e) => `المهمة ${e.task}: ${STATUS[e.status] || e.status}${e.reason ? " — " + e.reason : ""}`,
  task_skipped: (e) => `تخطي ${e.task}: ${e.reason}`,
  agent_error: (e) => `خطأ عند ${e.agent}: ${e.error}`,
  prior_checked: (e) => `فُحصت النتيجة السابقة: ${Object.entries(e.counts || {}).map(([k, n]) => `${k}: ${n}`).join("، ")}` + ((e.issues || []).length ? ` — مرفوض: ${e.issues.join("؛ ")}` : ""),
  research_stats: (e) => `قياس البحث: ${e.search_calls} بحثًا، ${e.search_ok} بنتائج، ${e.pages_read} صفحة قُرئت فعلًا، ${e.sources_in_answer} مصدرًا في الجواب`,
  memory_excluded: (e) => `استُبعد من الذاكرة ${e.count}: ${e.reason}`,
  memory_skipped: (e) => `لم يُحفظ شيء في الذاكرة: ${e.reason}`,
  synthesizing: (e) => e.unverified ? "لم تجتز أي مهمة التحقق؛ المنسق يكتب مسودة موسومة بأنها غير متحقق منها" : "المنسق يجمع النتائج ويكتب التقرير",
  final_check: (e) => `التحقق النهائي: ${e.pass ? "مقبول" : "مرفوض"} (${e.score}/10)`,
  memory_recalled: (e) => `استرجع المنسق ${e.count} معلومة من الذاكرة (من أصل ${e.total})`,
  memory_saved: (e) => `حُفظ في الذاكرة ${e.count} معلومة${e.superseded ? "، وحُذف " + e.superseded + " قديمة" : ""}`,
  memory_error: (e) => `تعذر ${({recall: "استرجاع", save: "حفظ", extract: "استخراج"})[e.stage] || "عمل"} الذاكرة: ${e.error}`,
  run_error: (e) => `خطأ: ${e.error}`,
  run_cancelled: () => "أُوقفت المهمة",
  file_created: (e) => `أُنشئ الملف النهائي ${e.name} (${fmtN(e.bytes)} بايت) وتُحقق منه`,
  file_failed: (e) => `تعذر إنشاء الملف النهائي: ${e.error || "فشل التحقق"}`,
  review_reused: (e) => `أُعيد استخدام مراجعة سابقة لـ ${e.task} (المدخلات لم تتغير)`,
  review_resumed: (e) => `مراجعة ناتج ${e.task} المحفوظ دون إعادة كتابته`,
  section_reused: (e) => `أُعيد استخدام قسم ${e.section} المحفوظ`,
  report_revision: (e) => `تصحيح أقسام التقرير المرفوضة فقط: ${(e.sections || []).join("، ")}`,
  retries_stopped: (e) => `أُوقفت إعادة المحاولة لـ ${e.task}: ${e.reason}`,
  budget_delta: (e) => `تغيير الميزانية: يُعاد حساب ${(e.affected || []).join("، ") || "لا شيء"}، ويبقى ${(e.reused || []).join("، ") || "لا شيء"} كما هو دون بحث جديد`,
  owner_question: (e) => `سؤال لك من الفريق${e.sensitive ? " (قيمة حساسة تُحفظ في الخزنة)" : ""}: ${e.question} — أجب عنه في Telegram`,
  owner_answered: () => "وصلت إجابتك، ويكمل الفريق العمل",
  owner_answer_timeout: () => "لم تصل إجابة في الوقت المحدد؛ تابع الفريق بافتراض موسوم",
  provider_switched: (e) => `انتقل إلى مزود نماذج مجاني آخر: ${e.from} ← ${e.to} (السبب: ${e.reason === "quota_exhausted" ? "نفدت الحصة" : e.reason === "rate_limited" ? "تجاوز معدل الطلبات" : e.reason === "authentication_error" ? "المفتاح مرفوض" : "المزود غير متاح"})`,
  run_paused: (e) => `توقف مؤقت (${e.kind}) في مرحلة ${phaseName(e.phase || e.step)}: ${e.message || ""}`,
  run_finished: (e) => `انتهى: ${RUN_STATUS[e.status] || e.status} — ${e.agents_spawned ?? 0} وكيلًا، ${e.usage?.calls ?? 0} استدعاء نموذج${e.saved === false ? " — لم يُحفظ في السجل الدائم" : ""}`,
};
const MINOR = new Set(["tool_call", "tool_result", "research_round_done", "planning", "agent_spawned", "memory_recalled", "memory_excluded", "memory_skipped"]);
const GOOD = new Set(["file_created", "final_check", "review_reused", "section_reused", "research_started", "budget_delta"]);

function onEvent(e) {
  const li = document.createElement("li");
  let text;
  try { text = (LABEL[e.type] || (() => e.type))(e); } catch { text = e.type; }
  li.innerHTML = `<span class="t">${Number(e.t || 0).toFixed(1)}ث</span><span>${esc(text)}</span>`;
  if (MINOR.has(e.type)) li.classList.add("minor");
  if (/error|failed|skipped/.test(e.type) || e.pass === false) li.classList.add("err");
  else if (e.type === "run_paused" || e.type === "retries_stopped") li.classList.add("warn");
  else if (GOOD.has(e.type) && e.pass !== false) li.classList.add("good");
  $("#log").prepend(li);
  if (["clarification_needed", "clarification_answered", "plan", "plan_awaiting_approval", "plan_decision", "task_finished", "task_skipped", "agent_spawned", "verified", "run_finished",
    "run_paused", "research_started", "synthesizing", "file_created", "budget_delta", "final_check"].includes(e.type)) scheduleRefresh();
  if (e.type === "run_finished" && es) { es.close(); setTimeout(refresh, 300); }
}
function scheduleRefresh() { clearTimeout(refreshTimer); refreshTimer = setTimeout(refresh, 400); }
$$("[data-log]").forEach((b) => (b.onclick = () => {
  $$("[data-log]").forEach((x) => x.classList.toggle("on", x === b));
  $("#log").classList.toggle("key", b.dataset.log === "key");
}));
$("#log").classList.add("key");

// ---------- phase timeline ----------
const PHASES = [["planning", "التخطيط"], ["research", "البحث"], ["analysis", "التحليل والمراجعة"], ["finalization", "كتابة التقرير"], ["delivery", "التسليم"]];
const PHASE_IDX = {intake: 0, planning: 0, plan: 0, start: 0, research: 1, analysis: 2, review: 2, task: 2, finalization: 3, final_review: 3, memory: 4, delivery: 4};
function phaseOf(r) {
  const types = new Set((r.events || []).map((e) => e.type));
  let i = 0;
  if (types.has("research_started")) i = 1;
  if (types.has("agent_spawned") || types.has("verified") || types.has("review_resumed")) i = 2;
  if (types.has("synthesizing") || types.has("section_reused") || types.has("final_check")) i = 3;
  if (types.has("file_created") || types.has("file_failed")) i = 4;
  const cp = r.checkpoint?.phase;
  if (cp in PHASE_IDX) i = Math.max(i, PHASE_IDX[cp]);
  if (r.pause) { const p = String(r.pause.phase || r.pause.step || "").split(":")[0]; if (p in PHASE_IDX) i = PHASE_IDX[p]; }
  return {i, research: types.has("research_started")};
}
function renderPhases(r) {
  const {i, research} = phaseOf(r);
  const finished = ["done", "partial"].includes(r.status);
  const stopped = String(r.status).startsWith("paused") || ["interrupted", "cancelled"].includes(r.status);
  $("#phases").innerHTML = PHASES.map(([, name], k) => {
    let cls = finished || k < i ? "done" : k === i ? (stopped ? "stop" : r.status === "failed" ? "fail" : "now") : "";
    if (k === 1 && !research && (k < i || finished)) return `<li class="done" title="لم تحتج المهمة بحثًا">${name} <small>(لا حاجة)</small></li>`;
    return `<li class="${cls}"${k === i && stopped ? ' title="توقفت هنا؛ الاستكمال يبدأ من هذه المرحلة"' : ""}>${name}</li>`;
  }).join("");
}

// ---------- refresh / render ----------
async function refresh() {
  if (!current) return;
  let r;
  try { r = await api(`/api/runs/${current}`); } catch (e) {
    if (!lastRun) $("#result").innerHTML = `<div class="note bad">تعذر فتح هذه المهمة: ${esc(e.message)}</div>`;
    return;
  }
  if (r.id !== current) return;
  lastRun = r;
  const busy = r.status === "running";
  $("#runStatus").className = `badge s-${RUN_CLASS[r.status] || "failed"}`; $("#runStatus").textContent = RUN_SHORT[r.status] || RUN_STATUS[r.status] || r.status;
  $("#runGoal").textContent = r.goal; $("#runGoal").title = r.goal;
  renderPhases(r);
  const secs = Math.max(0, ((r.finished_at || Date.now() / 1000) - r.created_at));
  const dur = secs >= 3600 ? `${(secs / 3600).toFixed(1)} س` : secs >= 90 ? `${Math.round(secs / 60)} د` : `${Math.round(secs)} ث`;
  const u = r.usage || {};
  $("#stats").innerHTML = [["مهام مُتحقق منها", `${r.tasks_done} / ${r.tasks_total}`], ["مهام لم تكتمل", r.tasks_failed],
    ["وكلاء", `${r.agents_spawned} / ${r.max_agents}`], ["الزمن", dur], ["ردود النموذج", r.usage ? fmtN(u.calls) : "…"],
    ...(u.avoided ? [["وُفّرت بإعادة الاستخدام", fmtN(u.avoided)]] : [])]
    .map(([k, v]) => `<div class="stat"><b>${esc(v)}</b><span>${k}</span></div>`).join("");
  renderBoard(r);
  renderClarify(r);
  renderApproval(r);
  renderDelta(r);
  renderUsage(r);
  $("#runBtn").disabled = busy; $("#cancelBtn").classList.toggle("hidden", !busy);
  if (!busy) renderResult(r);
  else if (r.result) { $("#result").className = "md"; $("#result").innerHTML = md(r.result); }
  const m = r.memory;
  $("#memRun").classList.toggle("hidden", !m?.enabled);
  if (m?.enabled) {
    const li = (xs) => xs?.length ? '<ul class="mem">' + xs.map((i) => `<li>${memLine(i)}</li>`).join("") + "</ul>" : '<p class="muted">لا شيء</p>';
    $("#memRunBody").innerHTML = `${m.error ? `<div class="note bad">تعذر عمل الذاكرة في هذه المهمة (${esc(m.error)}). الجواب محفوظ، لكن لم يُحفظ شيء جديد في الذاكرة.</div>` : ""}<h4>ما تذكّره المنسق</h4>${li(m.recalled)}<h4>ما حفظه بعد المهمة</h4>${busy ? '<p class="muted">بعد الانتهاء...</p>' : li(m.saved)}`;
  }
}

function renderBoard(r) {
  const open = new Set($$("#board details[open]").map((d) => d.dataset.id));
  const tasks = Object.values(r.tasks || {});
  const done = tasks.filter((t) => t.status === "done").length;
  $("#boardSummary").textContent = tasks.length ? `${done} من ${tasks.length}` : "";
  $("#board").innerHTML = tasks.map((t) => {
    const last = t.attempts?.at(-1)?.verdict;
    const sc = last?.score != null ? Number(last.score) : null;
    const scoreBar = sc != null ? `<span class="score" title="تقييم المدقق ${sc}/10"><u style="width:${sc * 10}%;background:${sc >= 7 ? "var(--ok)" : sc >= 5 ? "var(--warn)" : "var(--bad)"}"></u></span> ${sc}/10` : "";
    return `<div class="task ${t.depth ? "sub" : ""} ${t.status === "running" ? "is-running" : ""}"><div class="task-h"><span class="badge">${esc(t.id)}</span><span class="title">${esc(t.title)}</span>
      <span class="badge">${esc(ROLE[t.role] || t.role)}</span><span class="badge s-${t.status}">${STATUS[t.status] || esc(t.status)}</span>
      ${t.reused ? '<span class="badge" title="نتيجة محفوظة أُعيد استخدامها دون استدعاء جديد">محفوظة</span>' : ""}${t.budget_dependent ? '<span class="badge s-pending">يعتمد على الميزانية</span>' : ""}${t.unreviewed ? '<span class="badge s-pending">بانتظار المراجعة</span>' : ""}</div>
      <div class="meta">${t.decompose ? "فريق فرعي · " : ""}${t.depends_on?.length ? "يعتمد على: " + esc(t.depends_on.join("، ")) + " · " : ""}محاولات: ${t.attempts?.length ?? 0}${scoreBar ? " · " + scoreBar : ""}</div>
      ${last && !last.pass && last.issues?.length ? `<div class="meta err">${esc(last.issues.slice(0, 2).join(" · "))}</div>` : ""}
      ${t.output ? `<details data-id="${esc(t.id)}"${open.has(t.id) ? " open" : ""}><summary>الناتج</summary><div class="md">${md(t.output)}</div></details>` : ""}</div>`;
  }).join("") || (r.status === "running" ? '<div class="skeleton"></div><div class="skeleton" style="width:70%"></div><p class="muted small">المنسق يخطط…</p>' : '<p class="muted">لا توجد مهام.</p>');
}

function renderDelta(r) {
  const d = r.delta;
  $("#deltaCard").classList.toggle("hidden", !d?.change);
  if (!d?.change) return;
  const title = (id) => esc(r.tasks?.[id]?.title || id);
  const unit = d.change.unit || d.old?.unit || "";
  $("#deltaBody").innerHTML = `<p>الميزانية: ${d.old?.value ? `<b>${money(d.old.value)}</b> ${esc(unit)}` : "لم تُذكر سابقًا"} ← <b>${money(d.change.new)}</b> ${esc(unit)}
    ${d.old?.source === "assumed_by_study" ? '<small class="muted">(السابقة استُنتجت من نتائج الدراسة)</small>' : ""}</p>
    <div class="insight-row"><b>يُعاد حسابه</b>${(d.recomputed || []).map((i) => `<span class="badge s-pending">${title(i)}</span>`).join("") || '<span class="muted small">…</span>'}</div>
    <div class="insight-row"><b>يبقى كما هو</b>${(d.reused || []).map((i) => `<span class="badge s-done">${title(i)}</span>`).join("") || '<span class="muted small">لا شيء</span>'}</div>
    <p class="muted small">لا يُعاد التخطيط ولا البحث، ولا يُفتح أي مصدر من جديد. أي نتيجة تبقى على الميزانية القديمة تُرفض تلقائيًا.</p>`;
}

function renderUsage(r) {
  const u = r.usage, bp = u?.by_phase || {};
  const rows = Object.entries(bp).filter(([, v]) => v.calls || v.failed || v.avoided);
  $("#usageCard").classList.toggle("hidden", !rows.length);
  if (!rows.length) return;
  const max = Math.max(1, ...rows.map(([, v]) => v.calls));
  $("#usageNote").textContent = `${fmtN(u.calls)} ردًا${u.failed ? ` · ${fmtN(u.failed)} فاشلة` : ""}${u.retried ? ` · ${fmtN(u.retried)} معادة` : ""}${u.avoided ? ` · وُفّر ${fmtN(u.avoided)}` : ""}`;
  const free = r.llm?.provider === "free";
  $("#usageBody").innerHTML = `<div class="bars">${rows.map(([k, v]) => `<div class="bar"><span>${esc(PHASE_NAME[k] || k)}</span><i><u style="width:${(v.calls / max) * 100}%"></u></i><b>${fmtN(v.calls)}</b></div>`).join("")}</div>
    ${free ? `<div class="quota muted">من الحد المجاني اليومي (نحو ${FREE_DAILY} رد): استهلكت هذه المهمة ${Math.round((u.calls / FREE_DAILY) * 100)}%.</div>` : ""}`;
}

function suggestFollowUps(r) {
  const out = [];
  const b = budgetIn(r.goal) || budgetIn(r.result);
  if (b) {
    const unit = b.unit || "ريال";
    [0.75, 1.5].forEach((f) => out.push(`غيّر الميزانية إلى ${money(Math.round((b.value * f) / 1000) * 1000)} ${unit}، وحدّث النتائج المتأثرة فقط`));
  }
  const res = r.result || "";
  if (!/مخاطر/.test(res)) out.push("أضف تحليلًا للمخاطر وخطط التخفيف");
  if (/منافس/.test(res + r.goal)) out.push("قارن أقوى منافسَين بالتفصيل في جدول");
  if (/خطة|تنفيذ/.test(res + r.goal) && !/جدول زمني|أسبوع/.test(res)) out.push("حوّل خطة التنفيذ إلى جدول زمني أسبوعي");
  out.push("لخّص التقرير في نقاط لمتخذ القرار");
  return out.slice(0, 5);
}
function followHint() {
  const g = $("#followGoal").value, h = $("#followHint");
  const b = /ميزاني/.test(g) && /غيّ?ر|عدّ?ل|حدّ?ث|اجعل|ارفع|خفّ?ض|إلى/.test(g) ? budgetIn(g) : null;
  h.classList.toggle("hidden", !b);
  if (b) h.innerHTML = `ستُعامل كمتابعة لتغيير الميزانية إلى <b>${money(b.value)} ${esc(b.unit)}</b>: يُعاد حساب المهام المعتمدة على الميزانية فقط، ويبقى البحث والمنافسون والأسعار كما هي. هذا أقل استهلاكًا بكثير من إعادة الدراسة.`;
}
$("#followGoal").addEventListener("input", followHint);

function renderResult(r) {
  $("#result").className = "md";
  const notes = [];
  if (r.status === "interrupted") notes.push('<div class="note bad">انقطعت هذه المهمة قبل أن تكتمل لأن الخادم أُعيد تشغيله أو توقف. ما يظهر أدناه هو آخر ما حُفظ منها.</div>');
  if (r.pause && String(r.status).startsWith("paused")) {
    const when = r.pause.resume_after ? new Date(r.pause.resume_after * 1000).toLocaleString("ar-SA") : "";
    const k = r.pause.kept || {};
    notes.push(`<div class="note warn"><b>توقفت المهمة مؤقتًا ولم تفشل.</b> ${esc(r.pause.message || "")}<br>
      العمل المنجز محفوظ: ${(k.tasks_done || []).length} مهام مكتملة، ${k.readings ?? 0} مصادر مقروءة. توقفت عند مرحلة «${esc(phaseName(r.pause.phase || r.pause.step))}».${when ? ` يُتوقع توفر النموذج بعد ${esc(when)}.` : ""}</div>`);
  }
  if (RESUMABLE.includes(r.status)) {
    const kept = Object.values(r.tasks || {}).filter((t) => !t.parent && t.status === "done").length;
    const sections = (r.report?.sections || []).length;
    notes.push(`<p class="row-actions"><button id="resumeBtn" class="primary" type="button">أكمل من حيث توقفت</button> <button id="rerunBtn" class="ghost" type="button">ابدأ من جديد</button>
      <small class="muted">${kept ? `الاستكمال يحتفظ بـ ${kept} مهام مكتملة${sections ? ` و${sections} أقسام من التقرير` : ""}، ولا يعيد البحث المحفوظ.` : "لا توجد مهام مكتملة؛ الاستكمال يعيد الخطة نفسها دون تخطيط جديد."}</small></p>`);
  }
  if (r.follow_up_of) notes.push(`<p class="muted small">متابعة للمهمة <a href="#" data-open="${esc(r.follow_up_of)}">${esc(r.follow_up_of)}</a>، وقد بُنيت على نتيجتها.</p>`);
  if (r.resumed) notes.push(`<p class="muted small">استُكملت من المهمة <a href="#" data-open="${esc(r.resumed.from)}">${esc(r.resumed.from)}</a>، وأُعيد استخدام ${r.resumed.reused?.length ?? 0} مهمة مُتحقق منها.</p>`);
  const file = (r.files || [])[0];
  if (file) notes.push(file.verified
    ? `<div class="note ok">الملف النهائي <b>${esc(file.name)}</b> جاهز (${(file.bytes / 1024).toFixed(1)} ك.ب)، وتحقق النظام من وجوده وسلامته (SHA-256 <code>${esc(String(file.sha256).slice(0, 12))}…</code>).</div>`
    : '<div class="note bad">تعذر إنشاء الملف النهائي أو التحقق منه؛ التقرير محفوظ ويمكن إعادة بنائه بزر «تنزيل التقرير».</div>');
  if (r.saved === false) notes.push('<div class="note bad">تنبيه: تعذر حفظ هذه المهمة في السجل الدائم، وقد تختفي إذا أُعيد تشغيل الخادم. انسخ النتيجة إن احتجتها.</div>');
  $("#result").innerHTML = notes.join("") + (r.result ? md(r.result) : `<p class="err">${esc(r.error || "لا يوجد جواب بعد")}</p>`);
  $$("#result a[data-open]").forEach((a) => (a.onclick = (ev) => { ev.preventDefault(); openRun(a.dataset.open); }));
  // table of contents from the report's headings, marking sections that failed review
  const heads = $$("#result h3[id]");
  const failed = new Set((r.report?.sections || []).filter((s) => s.kind === "task" && s.status !== "verified").map((s) => s.title));
  $("#toc").classList.toggle("hidden", heads.length < 3);
  $("#toc").innerHTML = heads.map((h) => `<a href="#${h.id}" class="${failed.has(h.textContent) ? "warn" : ""}">${esc(h.textContent.slice(0, 40))}</a>`).join("");
  $$("#toc a").forEach((a) => (a.onclick = (ev) => { ev.preventDefault(); document.getElementById(a.getAttribute("href").slice(1))?.scrollIntoView({behavior: "smooth"}); }));
  const rb = $("#rerunBtn");
  if (rb) rb.onclick = () => { window.showHome?.(); $("#goal").value = r.goal; analyze(); startRun(); };
  const sb = $("#resumeBtn");
  if (sb) sb.onclick = () => startRun(r.id);
  const canFollow = !!r.result || Object.values(r.tasks || {}).some((t) => t.status === "done");
  $("#followCard").classList.toggle("hidden", !canFollow);
  if (canFollow) {
    const sug = suggestFollowUps(r);
    $("#followSuggest").innerHTML = sug.map((x) => `<button type="button" class="chip">${esc(x)}</button>`).join("");
    $$("#followSuggest button").forEach((b, i) => (b.onclick = () => { $("#followGoal").value = sug[i]; followHint(); $("#followGoal").focus(); }));
  }
  $("#followBtn").onclick = () => { const g = $("#followGoal").value; if (g.trim()) { $("#followGoal").value = ""; followHint(); startRun(null, r.id, g); } else $("#followGoal").focus(); };
  $("#exportBtn").classList.toggle("hidden", !r.result);
  $("#exportFmt").classList.toggle("hidden", !r.result);
  $("#copyBtn").classList.toggle("hidden", !r.result);
  $("#copyBtn").onclick = () => navigator.clipboard?.writeText(r.result).then(() => toast("نُسخ التقرير"), () => toast("تعذر النسخ", "bad"));
  $("#exportBtn").onclick = async () => {
    try {
      const fmt = $("#exportFmt").value || "md";
      const res = await fetch(`/api/runs/${r.id}/export?format=${encodeURIComponent(fmt)}`, {headers: {"X-Client-Key": clientKey()}});
      if (!res.ok) { let d = ""; try { d = (await res.json()).detail; } catch { /* */ } throw new Error(d || `HTTP ${res.status}`); }
      const name = (res.headers.get("Content-Disposition") || "").match(/filename="([^"]+)"/)?.[1] || `agos-report-${r.id}.md`;
      const url = URL.createObjectURL(await res.blob()), a = document.createElement("a");
      a.href = url; a.download = name; document.body.append(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(url), 1000);
      toast(res.headers.get("X-AGOS-File") === "stored" ? "نُزّل الملف المحفوظ والمتحقق منه" : "نُزّل التقرير (أُعيد بناؤه من البيانات المحفوظة)");
    } catch (e) { toast("تعذر تنزيل التقرير: " + e.message, "bad"); }
  };
  if (!$("#log").children.length && r.events?.length) r.events.forEach(onEvent);
  const v = r.verdict || {};
  $("#verdict").innerHTML = v.draft ? '<span class="badge s-failed">مسودة غير متحقق منها</span>' : v.score != null ? `<span class="badge ${v.pass ? "s-done" : "s-failed"}">تحقق نهائي ${v.score}/10</span>` : "";
  loadHistory();
  loadMemory();
}

const CLARIFY_LABEL = {subject: "المنتج أو المشروع", budget: "الميزانية", market: "السوق"};
function renderClarify(r) {
  const card = $("#clarifyCard"), waiting = r.status === "running" && r.awaiting === "clarification";
  const qs = (r.brief?.missing || []);
  card.classList.toggle("hidden", !waiting && r.status !== "needs_input");
  if (r.status === "needs_input") {  // timed out: nothing ran; offer to put the answers into a new request
    card.dataset.run = "";
    $("#clarifyQs").innerHTML = `<p>${esc(r.result || "")}</p>`;
    $("#clarifyBtn").textContent = "عدّل الطلب وأعد البدء"; $("#assumeBtn").classList.add("hidden");
    $("#clarifyBtn").onclick = () => { window.showHome?.(); $("#goal").value = r.goal; analyze(); $("#goal").scrollIntoView({behavior: "smooth", block: "center"}); $("#goal").focus(); };
    return;
  }
  if (!waiting || card.dataset.run === r.id) return;
  card.dataset.run = r.id; $("#clarifyMsg").textContent = ""; $("#assumeBtn").classList.remove("hidden");
  $("#clarifyBtn").textContent = "ابدأ بهذه المعلومات";
  $("#clarifyQs").innerHTML = qs.map((q) => `<label class="field"><b>${esc(q.question)}${q.blocking ? "" : ' <small class="muted">(اختياري)</small>'}</b>
      <small class="muted">${esc(q.why)}</small>
      <input type="text" maxlength="300" data-key="${esc(q.key)}" placeholder="${esc(q.example || "")}" ${q.blocking ? "required" : ""}></label>`).join("");
  const send = async (assume) => {
    const answers = Object.fromEntries($$("#clarifyQs input").map((i) => [i.dataset.key, i.value.trim()]).filter(([, v]) => v));
    if (!assume && qs.some((q) => q.blocking && !answers[q.key])) { $("#clarifyMsg").textContent = "أجب عن الأسئلة الأساسية، أو اختر المتابعة بافتراضات."; return; }
    $("#clarifyBtn").disabled = $("#assumeBtn").disabled = true;
    try {
      await api(`/api/runs/${r.id}/clarify`, {method: "POST", body: JSON.stringify({answers, assume})});
      card.classList.add("hidden"); scheduleRefresh(); toast(assume ? "يتابع الفريق بافتراضات موسومة" : "بدأ الفريق بمعلوماتك");
    } catch (e) { $("#clarifyMsg").textContent = e.message; }
    $("#clarifyBtn").disabled = $("#assumeBtn").disabled = false;
  };
  $("#clarifyBtn").onclick = () => send(false);
  $("#assumeBtn").onclick = () => send(true);
  $("#clarifyQs input")?.focus();
}

function renderApproval(r) {
  const card = $("#approvalCard"), waiting = r.status === "running" && r.awaiting === "plan";
  card.classList.toggle("hidden", !waiting);
  if (!waiting || card.dataset.run === r.id) return;
  card.dataset.run = r.id; $("#approvalNote").value = ""; $("#approvalMsg").textContent = "";
  $("#approvalTasks").innerHTML = Object.values(r.tasks).filter((t) => !t.parent).map((t) =>
    `<li><label class="check"><input type="checkbox" checked data-id="${esc(t.id)}"> <b>${esc(t.id)}</b> ${esc(t.title)} <span class="badge">${esc(ROLE[t.role] || t.role)}</span>${t.depends_on?.length ? ` <small class="muted">يعتمد على ${esc(t.depends_on.join("، "))}</small>` : ""}</label>
      <details><summary class="muted">التعليمات ومعيار القبول</summary><p>${esc(t.instructions)}</p><p class="muted">القبول: ${esc(t.acceptance)}</p></details></li>`).join("");
  const send = async (action) => {
    const drop = $$("#approvalTasks input:not(:checked)").map((i) => i.dataset.id);
    $("#approveBtn").disabled = $("#rejectBtn").disabled = true;
    try {
      await api(`/api/runs/${r.id}/plan`, {method: "POST", body: JSON.stringify({action, drop, note: $("#approvalNote").value || null})});
      card.classList.add("hidden"); scheduleRefresh(); toast(action === "approve" ? "اعتُمدت الخطة" : "رُفضت الخطة");
    } catch (e) { $("#approvalMsg").textContent = e.message; }
    $("#approveBtn").disabled = $("#rejectBtn").disabled = false;
  };
  $("#approveBtn").onclick = () => send("approve");
  $("#rejectBtn").onclick = () => send("reject");
}

// ---------- memory ----------
const KIND = {profile: "عنك", project: "مشروع", decision: "قرار", finding: "معلومة", task: "مهمة سابقة", note: "تنبيه"};
const NATURE = {user_stated: ["قلتَه أنت", "s-done"], user_confirmed: ["أكدتَه", "s-done"], external_source: ["مصدر خارجي", "s-running"],
  task_output: ["نتيجة/توصية الفريق", "s-running"], inferred: ["استنتاج", "s-pending"], assumption: ["افتراض/تقدير", "s-pending"],
  scenario: ["اختباري", "s-failed"], unverified: ["مصدر غير مؤكد", "s-pending"]};
const conf = (i) => i.confidence != null ? `<small class="muted" title="درجة الثقة تُحسب من طبيعة المعلومة">ثقة ${Math.round(i.confidence * 100)}%</small>` : "";
const safeUrl = (u) => /^https?:\/\//i.test(u || "") ? u : null;
const proof = (i) => !i.evidence ? "" : i.nature === "external_source" && safeUrl(i.evidence)
  ? `<small class="muted">المصدر: <a href="${esc(i.evidence)}" target="_blank" rel="noopener noreferrer">${esc(i.evidence.slice(0, 60))}</a></small>`
  : `<small class="muted">نصك: «${esc(i.evidence)}»</small>`;
const natureBadge = (n) => `<span class="badge ${(NATURE[n] || NATURE.unverified)[1]}">${(NATURE[n] || NATURE.unverified)[0]}</span>`;
const memLine = (i) => `${natureBadge(i.nature)}<span class="badge">${esc(KIND[i.kind] || i.kind)}</span>${i.subject ? `<span class="badge">${esc(i.subject)}</span>` : ""}<span>${esc(i.content)}</span>`;
async function loadMemory() {
  const sp = memSpace();
  if (!sp) { $("#memList").innerHTML = '<li class="empty"><b>الذاكرة معطلة</b>فعّلها من الإعدادات ليتذكر المنسق مشاريعك.</li>'; $("#memCount").textContent = ""; return; }
  let d;
  try { d = await api("/api/memory", {headers: {"X-Memory-Space": sp}}); } catch (e) { $("#memList").innerHTML = `<li class="err">${esc(e.message)}</li>`; return; }
  $("#memCount").textContent = d.count ? `(${fmtN(d.count)})` : "";
  $("#memList").innerHTML = d.items.map((i) => `<li>${memLine(i)}
    <small class="muted" title="${esc(i.source_goal || "")}">${new Date(i.created_at * 1000).toLocaleDateString("ar-SA")}${i.run_id ? " · مهمة " + esc(i.run_id) : ""}</small>
    ${conf(i)} ${proof(i)}
    <span class="mem-actions"><button class="ghost sm edit" type="button" data-id="${esc(i.id)}">تعديل</button>${i.nature !== "scenario" ? `<button class="ghost sm test" type="button" data-id="${esc(i.id)}">بيانات اختبار</button>` : ""}<button class="ghost sm danger del" type="button" data-id="${esc(i.id)}">حذف</button></span></li>`).join("")
    || '<li class="empty"><b>لا شيء بعد</b>سيبدأ المنسق بالتذكر بعد أول مهمة.</li>';
  $$("#memList .del").forEach((b) => (b.onclick = async () => {
    await api(`/api/memory/${encodeURIComponent(b.dataset.id)}`, {method: "DELETE", headers: {"X-Memory-Space": sp}}).then(() => toast("حُذفت المعلومة"), (e) => toast("لم يُحذف: " + e.message, "bad"));
    loadMemory();
  }));
  const patch = (id, body) => api(`/api/memory/${encodeURIComponent(id)}`, {method: "PATCH", body: JSON.stringify(body),
    headers: {"X-Memory-Space": sp}}).then(() => toast("حُفظ التعديل"), (e) => toast(e.message, "bad")).then(loadMemory);
  $$("#memList .edit").forEach((b) => (b.onclick = async () => {
    const it = d.items.find((x) => x.id === b.dataset.id);
    const v = await ask({title: "صحّح المعلومة", text: "ستُعلَّم بأنك أكدتها.", input: it.content, ok: "احفظ"});
    if (v && v.trim() !== it.content) patch(it.id, {content: v.trim()});
  }));
  $$("#memList .test").forEach((b) => (b.onclick = () => patch(b.dataset.id, {nature: "scenario"})));
}
$("#memRefresh").onclick = loadMemory;
$("#memClear").onclick = async () => {
  const sp = memSpace();
  if (!sp) return;
  if (!(await ask({title: "مسح كل ذاكرة المنسق؟", text: "لا يمكن التراجع عن ذلك.", ok: "امسح الكل", danger: true}))) return;
  await api("/api/memory", {method: "DELETE", headers: {"X-Memory-Space": sp}}).then(() => toast("مُسحت الذاكرة"), (e) => toast("لم يُمسح: " + e.message, "bad"));
  loadMemory();
};

// ---------- history ----------
let RUNS = [], histFilter = "all";
const FILTERS = {all: () => true, done: (r) => r.status === "done", paused: (r) => String(r.status).startsWith("paused"),
  running: (r) => r.status === "running", bad: (r) => ["failed", "partial", "interrupted", "cancelled"].includes(r.status)};
async function loadHistory() {
  RUNS = await api("/api/runs").catch(() => RUNS);
  renderHistory();
}
function ago(ts) {
  if (!ts) return "";
  const s = Date.now() / 1000 - ts;
  return s < 3600 ? `قبل ${Math.max(1, Math.round(s / 60))} د` : s < 86400 ? `قبل ${Math.round(s / 3600)} س` : new Date(ts * 1000).toLocaleDateString("ar-SA");
}
function renderHistory() {
  const q = $("#histSearch").value.trim();
  const list = RUNS.filter(FILTERS[histFilter]).filter((r) => !q || (r.goal || "").includes(q) || r.id.includes(q));
  $("#history").innerHTML = list.map((r) => `<li data-id="${esc(r.id)}" class="${r.id === current ? "active" : ""}"><button type="button">
      <span class="badge s-${RUN_CLASS[r.status] || "failed"}">${esc(RUN_SHORT[r.status] || RUN_STATUS[r.status] || r.status)}</span>
      <span class="g">${r.follow_up_of ? "↩ " : ""}${esc((r.goal || "").slice(0, 140))}</span>
      <span class="m">${ago(r.created_at)} · ${r.tasks_done ?? 0}/${r.tasks_total ?? 0} مهام${String(r.status).startsWith("paused") ? " · قابلة للاستكمال" : ""}</span></button></li>`).join("")
    || (RUNS.length ? '<li class="empty">لا توجد مهام تطابق البحث.</li>' : '<li class="empty"><b>لا مهام بعد</b>ابدأ من «مهمة جديدة» وستظهر مهامك هنا.</li>');
  $$("#history li[data-id] button").forEach((b) => (b.onclick = () => openRun(b.parentElement.dataset.id)));
}
$("#histSearch").addEventListener("input", renderHistory);
$$("#histFilter button").forEach((b) => (b.onclick = () => {
  histFilter = b.dataset.f; $$("#histFilter button").forEach((x) => x.classList.toggle("on", x === b)); renderHistory();
}));

// ---------- start ----------
const EXAMPLE_TITLES = ["دراسة فرصة منتج جديد", "سوق المقاهي في جدة", "مقارنة منصات المتاجر", "كود مع اختبارات"];
$("#examples").innerHTML = EXAMPLES.map((x, i) => `<button type="button" class="ex" title="${esc(x)}"><b>${esc(EXAMPLE_TITLES[i] || "مثال")}</b><span>${esc(x.length > 90 ? x.slice(0, 88) + "…" : x)}</span></button>`).join("");
$$("#examples button").forEach((b, i) => (b.onclick = () => { $("#goal").value = EXAMPLES[i]; analyze(); $("#goal").focus(); }));
loadSettings();
saveSettings();
$("#clientKeyField").value = clientKey();
$("#clientKeyField").addEventListener("change", (ev) => {
  const v = ev.target.value.trim();
  if (/^[A-Za-z0-9_-]{20,200}$/.test(v)) { store.set("ah_client_key", v); loadHistory(); toast("تم تغيير مفتاح المهام"); }
  else { toast("المفتاح غير صالح (20 حرفًا على الأقل: حروف إنجليزية وأرقام و_ و-).", "bad"); ev.target.value = clientKey(); }
});
const draft = store.get("ah_draft", "");
if (draft) $("#goal").value = draft;
checkHealth();
setInterval(checkHealth, 60000);
loadHistory();
loadMemory();
analyze();
const hashRun = () => (location.hash.match(/run=([A-Za-z0-9_-]{6,64})/) || [])[1];
if (hashRun()) openRun(hashRun());
window.addEventListener("hashchange", () => { const id = hashRun(); if (id && id !== current) openRun(id); });
setInterval(() => { if (current && lastRun?.status === "running") scheduleRefresh(); }, 15000);


// ---------- AGOS account (owner-only: vault, Google OAuth, AGOS Mail) ----------
const ADMIN_KEY = "agos_admin_code";
const adminCode = () => { try { return sessionStorage.getItem(ADMIN_KEY) || ""; } catch { return ""; } };
const adminMsg = (t, bad = false) => { const el = $("#adminMsg"); el.textContent = t; el.style.color = bad ? "var(--bad)" : ""; if (t) toast(t, bad ? "bad" : ""); };
async function adminApi(path, opts = {}) {
  const r = await fetch(path, {...opts, headers: {"content-type": "application/json", "x-admin-code": adminCode(), ...(opts.headers || {})}});
  let j = {}; try { j = await r.json(); } catch { /* empty */ }
  if (!r.ok) {
    const e = new Error(typeof j.detail === "string" ? j.detail : (j.detail && j.detail.message) || `خطأ ${r.status}`);
    e.status = r.status; throw e;
  }
  return j;
}
const fmtT = (t) => t ? new Date(t * 1000).toLocaleString("ar-SA") : "";
function adminShow(on) {
  $("#adminBody").classList.toggle("hidden", !on);
  $("#adminLogout").classList.toggle("hidden", !on);
  $("#adminLogin").classList.toggle("hidden", on);
  $("#adminCode").closest("label").classList.toggle("hidden", on);
}
async function adminLoad() {
  if (!adminCode()) { adminShow(false); return; }
  try {
    const s = await adminApi("/api/admin/session");
    adminShow(true);
    if (!s.vault.enabled) adminMsg("الخزنة غير مفعّلة على الخادم: " + (s.vault.note || ""), true); else adminMsg("");
    const sel = $("#secretName");
    sel.innerHTML = Object.keys(s.known).filter((n) => n !== "GOOGLE_REFRESH_TOKEN")
      .map((n) => `<option value="${esc(n)}">${esc(n)}</option>`).join("");
    await Promise.all([loadSecrets(), loadGoogle(), loadRequests(), loadTools(), loadTelegram(), loadWhatsApp(), loadBrowserSessions()]);
  } catch (e) {
    adminShow(false);
    if (e.status === 401 || e.status === 429) { try { sessionStorage.removeItem(ADMIN_KEY); } catch { /* */ } }
    adminMsg(e.status === 401 ? "رمز المالك غير صحيح." : e.status === 429 ? "محاولات كثيرة، انتظر 15 دقيقة." :
      e.status === 503 ? "لوحة المالك غير مفعّلة على الخادم." : e.message, true);
  }
}
async function loadSecrets() {
  const d = await adminApi("/api/admin/secrets");
  $("#secretList").innerHTML = d.secrets.length ? d.secrets.map((x) => `<li><code dir="ltr">${esc(x.name)}</code>
    <span class="muted small">بصمة ${esc(x.fingerprint)} · ${esc(fmtT(x.updated))}</span>
    ${x.name.startsWith("GOOGLE_REFRESH") || x.name === "GOOGLE_ACCOUNT" ? "" :
      `<button type="button" class="ghost sm danger" data-del="${esc(x.name)}">حذف</button>`}</li>`).join("")
    : `<li class="muted small">لا توجد أسرار محفوظة بعد.</li>`;
  $("#auditList").innerHTML = d.audit.map((a) => `<li>${esc(fmtT(a.at))} — ${esc(a.action)} <code dir="ltr">${esc(a.name)}</code></li>`).join("");
}
async function loadGoogle() {
  const g = await adminApi("/api/admin/google");
  const st = $("#googleState");
  if (!g.client_configured) {
    st.innerHTML = `لم يُضبط OAuth Client بعد. أنشئه في Google Cloud Console (نوع Web application) وأضف عنوان إعادة التوجيه:
      <code dir="ltr" class="copy">${esc(g.redirect_uri)}</code> ثم احفظ <code dir="ltr">GOOGLE_OAUTH_CLIENT_ID</code> و<code dir="ltr">GOOGLE_OAUTH_CLIENT_SECRET</code> بالأسفل.`;
  } else if (g.connected) {
    st.innerHTML = `متصل بالحساب <b dir="ltr">${esc(g.email)}</b> منذ ${esc(fmtT(g.connected_at))}.`;
  } else {
    st.textContent = "OAuth Client مضبوط، والحساب غير مربوط بعد.";
  }
  $("#googleConnect").classList.toggle("hidden", !g.client_configured || g.connected);
  $("#googleDisconnect").classList.toggle("hidden", !g.connected);
  $("#mailRefresh").disabled = $("#mailTest").disabled = !g.connected;
}
const REQ_ST = {pending: "بانتظارك", approved: "قيد التنفيذ", done: "نُفّذ", failed: "فشل التنفيذ", rejected: "مرفوض"};
function reqItem(r, actions) {
  const p = r.payload || {};
  const res = r.result ? (r.status === "done" ? (r.kind === "browser.session_read" ? `قُرئت: ${esc(r.result.title || "")} (${fmtN(r.result.chars || 0)} حرفًا)`
    : r.kind === "tool.call" ? `نُفّذت: ${esc(String(r.result.output || "").slice(0, 300))}`
    : `أُرسل من ${esc(r.result.from || "")}`) : esc(r.result.error || r.result.reason || "")) : "";
  return `<li class="req ${esc(r.status)}"><div class="req-head"><b>${esc(KIND_AR[r.kind] || r.kind)}</b>
    <span class="muted small">${esc(REQ_ST[r.status] || r.status)} · ${esc(fmtT(r.created))}${r.run_id ? ` · المهمة <code dir="ltr">${esc(r.run_id)}</code>` : ""}</span></div>
    ${r.kind === "mail.send" ? `<dl class="small"><dt>إلى</dt><dd dir="ltr">${esc(p.to)}</dd><dt>الموضوع</dt><dd dir="auto">${esc(p.subject)}</dd></dl>
      <pre class="req-body" dir="auto">${esc(p.body)}</pre>` : ""}
    ${r.kind === "browser.session_read" ? `<dl class="small"><dt>الجلسة</dt><dd dir="auto">${esc(p.label)}</dd><dt>الرابط</dt><dd dir="ltr">${esc(p.url)}</dd></dl>
      <p class="small muted">قراءة فقط. عند الموافقة يُقرأ نص هذه الصفحة بجلستك ويُسلَّم للمهمة المذكورة.</p>` : ""}
    ${r.kind === "tool.call" ? `<dl class="small"><dt>الأداة</dt><dd dir="ltr"><code>${esc(p.tool)}</code></dd>
      <dt>الأثر</dt><dd>${esc(SIDE_AR[p.side_effect] || p.side_effect || "")}</dd></dl>
      <pre class="req-body" dir="ltr">${esc(JSON.stringify(p.args, null, 2))}</pre>` : ""}
    ${r.kind === "whatsapp.send" ? `<dl class="small"><dt>إلى</dt><dd dir="ltr">+${esc(p.to)}</dd><dt>التكلفة</dt><dd>${esc((p.cost || {}).label_ar || "")}</dd>
      ${p.type === "template" ? `<dt>القالب</dt><dd dir="ltr">${esc(p.template)} (${esc(p.language)})</dd>` : ""}</dl>
      ${p.type === "text" ? `<pre class="req-body" dir="auto">${esc(p.text)}</pre>` : ""}` : ""}
    ${res ? `<p class="small muted">${res}</p>` : ""}
    ${actions ? `<div class="actions"><button type="button" class="sm" data-approve="${esc(r.id)}" data-kind="${esc(r.kind)}">${r.kind === "browser.session_read" ? "موافقة وقراءة" : r.kind === "tool.call" ? "موافقة وتشغيل" : "موافقة وإرسال"}</button>
      <button type="button" class="ghost sm danger" data-reject="${esc(r.id)}">رفض</button></div>` : ""}</li>`;
}
const KIND_AR = {"mail.send": "إرسال بريد", "tool.call": "تشغيل أداة", "browser.session_read": "قراءة بجلسة متصفح مصرّح بها", "whatsapp.send": "رسالة واتساب"};
const SIDE_AR = {read: "قراءة", compute: "حساب", write_external: "كتابة خارجية", money: "مال", message: "مراسلة"};
const TIER_AR = {auto: "تلقائي", approval: "بموافقة المالك", forbidden: "محظور"};
async function loadRequests() {
  let d;
  try { d = await adminApi("/api/admin/requests"); }
  catch (e) { $("#reqList").innerHTML = `<li class="muted small">${esc(e.message)}</li>`; return; }
  const pend = d.requests.filter((r) => r.status === "pending");
  $("#reqCount").textContent = pend.length ? `(${fmtN(pend.length)} بانتظارك)` : "";
  $("#reqList").innerHTML = pend.length ? pend.map((r) => reqItem(r, true)).join("") : `<li class="muted small">لا توجد طلبات بانتظارك.</li>`;
  const old = d.requests.filter((r) => r.status !== "pending");
  $("#reqDone").innerHTML = old.length ? old.map((r) => reqItem(r, false)).join("") : `<li class="muted small">لا شيء بعد.</li>`;
}
$("#reqRefresh").onclick = loadRequests;
$("#reqList").addEventListener("click", async (e) => {
  const a = e.target.dataset?.approve, j = e.target.dataset?.reject;
  if (!a && !j) return;
  e.target.disabled = true;
  try {
    if (a) {
      const isRead = e.target.dataset.kind === "browser.session_read";
      const isTool = e.target.dataset.kind === "tool.call";
      if (!(await sure(isRead ? "قراءة هذه الصفحة بجلستك المصرّح بها وتسليم نصها للمهمة؟" : isTool ? "تشغيل هذه الأداة بهذه المدخلات تمامًا، مرة واحدة؟" : "إرسال هذه الرسالة كما هي من حساب AGOS؟"))) { e.target.disabled = false; return; }
      const r = await adminApi(`/api/admin/requests/${encodeURIComponent(a)}/approve`, {method: "POST"});
      adminMsg(isRead ? `قُرئت الصفحة (${fmtN(r.request.result.chars || 0)} حرفًا).` : isTool ? `نُفّذت الأداة ${r.request.payload.tool} مرة واحدة.` : `أُرسلت الرسالة إلى ${r.request.payload.to}.`);
    } else {
      const reason = await ask({title: "رفض الطلب؟", text: "لن يُنفَّذ شيء. يمكنك كتابة سبب الرفض (اختياري).", input: "", ok: "ارفض", danger: true});
      if (reason === null) { e.target.disabled = false; return; }
      await adminApi(`/api/admin/requests/${encodeURIComponent(j)}/reject`, {method: "POST", body: JSON.stringify({reason})});
      adminMsg("رُفض الطلب، ولم يُرسل شيء.");
    }
  } catch (err) { adminMsg(err.message, true); }
  await loadRequests();
});
async function loadWhatsApp() {
  let s;
  try { s = await adminApi("/api/admin/whatsapp"); }
  catch (e) { $("#waState").textContent = e.message; return; }
  const u = s.usage;
  $("#waState").innerHTML = s.enabled
    ? `مفعّل. أُرسل اليوم ${fmtN(u.sent_today)} من ${fmtN(u.daily_cap)} رسالة (المدفوعة ${fmtN(u.paid_today)} من ${fmtN(u.daily_paid_cap)}). رسائل الخدمة هذا الشهر: ${fmtN(u.service_this_month)} من حد مجاني 1000. الرسائل المدفوعة: ${s.allow_paid ? "مسموحة بموافقتك" : "محجوبة"}.`
    : `غير مفعّل. عنوان Webhook: <code dir="ltr" class="copy">${esc(s.webhook_url)}</code> — احفظ في الأسرار بالأسفل: ${s.missing.map((n) => `<code dir="ltr">${esc(n)}</code>`).join(" ")}`;
  $("#waRequest").disabled = $("#waRefresh").disabled = !s.enabled;
  if (!s.enabled) { $("#waList").innerHTML = ""; return; }
  const d = await adminApi("/api/admin/whatsapp/inbox?limit=30");
  $("#waList").innerHTML = d.messages.length ? d.messages.map((m) => `<li><b dir="auto">${esc(m.name || "")} <span dir="ltr">+${esc(m.from)}</span></b>
    <span class="muted small">${esc(fmtT(m.received))} · ${m.window.open ? `النافذة مفتوحة (${fmtN(Math.floor(m.window.seconds_left / 3600))} س)` : "النافذة مغلقة"}</span>
    <span class="small" dir="auto">${esc(m.text || `[${m.type}]`)}</span>
    ${m.window.open ? `<button type="button" class="ghost sm wa-reply" data-wa-to="${esc(m.from)}">رد</button>` : ""}</li>`).join("")
    : `<li class="muted small">لا رسائل واردة بعد.</li>`;
}
async function loadTelegram() {
  let s;
  try { s = await adminApi("/api/admin/telegram"); }
  catch (e) { $("#tgState").textContent = e.message; return; }
  const bot = s.bot && s.bot.username ? `<b dir="ltr">@${esc(s.bot.username)}</b>` : "";
  const wh = s.webhook ? (s.webhook.set ? "الاستقبال يعمل" : "الاستقبال غير مضبوط") + (s.webhook.last_error ? ` (آخر خطأ: ${esc(s.webhook.last_error)})` : "") : "";
  $("#tgState").innerHTML = !s.configured ? "غير مفعّل بعد: لم يُحفظ رمز بوت."
    : `البوت ${bot} مفعّل. ${wh}. ` + (s.linked ? `مربوط بحسابك <b dir="ltr">${esc(s.linked.username || "")}</b> منذ ${esc(fmtT(s.linked.at))}.` : "لم يُربط حسابك بعد.");
  $("#tgPair").disabled = $("#tgDisconnect").disabled = !s.configured;
  $("#tgModeRow").classList.toggle("hidden", !s.linked);
  $("#tgModeSave").classList.toggle("hidden", !s.linked);
  if (s.linked) { $("#tgProvider").value = s.linked.provider || "auto"; $("#tgApprove").checked = !!s.linked.approve_plan; }
}
$("#tgRefresh").onclick = loadTelegram;
$("#tgSave").onclick = async () => {
  const token = $("#tgToken").value.trim(); if (!token) return adminMsg("الصق رمز البوت أولًا.", true);
  try { const r = await adminApi("/api/admin/telegram/token", {method: "PUT", body: JSON.stringify({token})});
    $("#tgToken").value = ""; adminMsg(`فُعّل البوت @${r.bot}. اضغط «ربط حسابي في Telegram».`); await loadTelegram(); await loadSecrets();
  } catch (e) { adminMsg(e.message, true); }
};
$("#tgPair").onclick = async () => {
  try { const r = await adminApi("/api/admin/telegram/pair", {method: "POST", headers: {"X-Client-Key": clientKey()}, body: JSON.stringify({memory_space: memSpace()})});
    $("#tgPairOut").innerHTML = r.link ? `افتح هذا الرابط من هاتفك خلال 10 دقائق واضغط Start: <a href="${esc(r.link)}" target="_blank" rel="noopener" dir="ltr">${esc(r.link)}</a>`
      : `أرسل للبوت: <code dir="ltr">/start ${esc(r.code)}</code> خلال 10 دقائق.`;
  } catch (e) { adminMsg(e.message, true); }
};
$("#tgModeSave").onclick = async () => {
  try { await adminApi("/api/admin/telegram/mode", {method: "PUT", body: JSON.stringify({provider: $("#tgProvider").value, approve_plan: $("#tgApprove").checked})});
    adminMsg("حُفظت إعدادات Telegram."); await loadTelegram();
  } catch (e) { adminMsg(e.message, true); }
};
$("#tgDisconnect").onclick = async () => {
  if (!(await sure("فصل البوت؟ سيتوقف عن استقبال المهام، ويُحذف رمزه وربط حسابك."))) return;
  try { await adminApi("/api/admin/telegram/disconnect", {method: "POST"}); $("#tgPairOut").textContent = ""; adminMsg("فُصل البوت."); await loadTelegram(); await loadSecrets(); }
  catch (e) { adminMsg(e.message, true); }
};
$("#waRefresh").onclick = loadWhatsApp;
$("#waList").addEventListener("click", (e) => { const t = e.target.dataset?.waTo; if (t) { $("#waTo").value = t; $("#waText").focus(); } });
$("#waRequest").onclick = async () => {
  const to = $("#waTo").value.trim(), text = $("#waText").value.trim();
  if (!to || !text) return adminMsg("أدخل الرقم والنص.", true);
  try { const r = await adminApi("/api/admin/whatsapp/request", {method: "POST", body: JSON.stringify({to, text})});
    $("#waText").value = ""; adminMsg(`سُجّل الطلب ${r.request.id} بانتظار موافقتك في «طلبات AGOS». لم يُرسل شيء بعد.`); await loadRequests();
  } catch (e) { adminMsg(e.message, true); }
};
$("#adminLogin").onclick = () => {
  const v = $("#adminCode").value.trim(); if (!v) return;
  try { sessionStorage.setItem(ADMIN_KEY, v); } catch { /* */ }
  $("#adminCode").value = ""; adminLoad();
};
$("#adminCode").addEventListener("keydown", (e) => { if (e.key === "Enter") $("#adminLogin").click(); });
$("#adminLogout").onclick = () => { try { sessionStorage.removeItem(ADMIN_KEY); } catch { /* */ } adminShow(false); adminMsg("خرجت من لوحة المالك."); };
$("#secretSave").onclick = async () => {
  const name = $("#secretName").value, value = $("#secretValue").value;
  if (!value) return adminMsg("أدخل القيمة أولًا.", true);
  try { const r = await adminApi(`/api/admin/secrets/${encodeURIComponent(name)}`, {method: "PUT", body: JSON.stringify({value})});
    $("#secretValue").value = ""; adminMsg(`حُفظ ${name} (بصمة ${r.secret.fingerprint}).`); await loadSecrets(); await loadGoogle();
  } catch (e) { adminMsg(e.message, true); }
};
$("#secretList").addEventListener("click", async (e) => {
  const n = e.target.dataset?.del; if (!n || !(await sure(`حذف السر ${n}؟`))) return;
  try { await adminApi(`/api/admin/secrets/${encodeURIComponent(n)}`, {method: "DELETE"}); adminMsg(`حُذف ${n}.`); await loadSecrets(); await loadGoogle(); }
  catch (err) { adminMsg(err.message, true); }
});
$("#googleConnect").onclick = async () => {
  try { const r = await adminApi("/api/admin/google/start", {method: "POST"}); location.href = r.auth_url; }
  catch (e) { adminMsg(e.message, true); }
};
$("#googleDisconnect").onclick = async () => {
  if (!(await sure("فصل حساب Google وإلغاء صلاحية AGOS عليه؟"))) return;
  try { const r = await adminApi("/api/admin/google/disconnect", {method: "POST"});
    adminMsg(r.revoked_at_google ? "فُصل الحساب وأُلغيت الصلاحية لدى Google." : "فُصل الحساب محليًا؛ تعذّر تأكيد الإلغاء لدى Google."); await loadGoogle(); await loadSecrets();
  } catch (e) { adminMsg(e.message, true); }
};
$("#mailRefresh").onclick = async () => {
  $("#mailList").innerHTML = `<li class="muted small">جارٍ التحميل…</li>`;
  try { const d = await adminApi("/api/admin/mail/inbox?limit=10");
    $("#mailList").innerHTML = d.messages.length ? d.messages.map((m) => `<li class="${m.unread ? "unread" : ""}"><b>${esc(m.subject || "(بلا عنوان)")}</b>
      <span class="muted small" dir="auto">${esc(m.from)} · ${esc(m.date)}</span><span class="small" dir="auto">${esc(m.snippet)}</span></li>`).join("")
      : `<li class="muted small">صندوق الوارد فارغ.</li>`;
  } catch (e) { $("#mailList").innerHTML = ""; adminMsg(e.message, true); }
};
// One Idempotency-Key per intended test: kept until the server answers with a receipt, so a retry after a lost
// answer is replayed by the effects ledger instead of sending a second message.
let mailTestKey = null;
$("#mailTest").onclick = async () => {
  mailTestKey = mailTestKey || ("mt-" + crypto.randomUUID().replace(/-/g, ""));
  try {
    const r = await adminApi("/api/admin/mail/test", {method: "POST", headers: {"Idempotency-Key": mailTestKey}});
    mailTestKey = null;
    const st = r.state === "confirmed" ? "أُكّد وصولها إلى «المرسل»" : "قبلها Gmail (لم يُؤكَّد بعد)";
    adminMsg(`رسالة اختبار إلى ${r.to}: ${st}${r.replayed ? " — نتيجة مسجلة سابقًا، لم تُرسل مرة ثانية" : ""}.`);
  } catch (e) { adminMsg(e.message, true); }
};
// ---------- Authorized browser sessions (owner logs in himself; AGOS never sees the password) ----------
const BS_ST = {active: "سارية", revoked: "ملغاة", expired: "منتهية"};
const bs = {login: null, timer: null, url: null, queue: [], flushT: null, w: 1280, h: 800, busy: false};
async function loadBrowserSessions() {
  let d;
  try { d = await adminApi("/api/admin/browser-sessions"); }
  catch (e) { $("#bsState").textContent = e.message; return; }
  $("#bsState").textContent = d.enabled ? "" : (d.note || "غير مفعّلة على الخادم.");
  $("#bsStart").classList.toggle("hidden", !d.enabled || !!bs.login);
  $("#bsList").innerHTML = d.sessions.length ? d.sessions.map((x) => `<li><b dir="auto">${esc(x.label)}</b>
    <code dir="ltr">${esc((x.allowed_domains || []).join(", "))}</code>
    <span class="muted small">${esc(BS_ST[x.status] || x.status)} · حتى ${esc(fmtT(x.expires))} · استُخدمت ${fmtN(x.uses || 0)} مرة${x.last_used ? ` · آخرها ${esc(fmtT(x.last_used))}` : ""}</span>
    ${x.status === "active" ? `<button type="button" class="ghost sm danger" data-bsrevoke="${esc(x.id)}">إلغاء فوري</button>` : ""}</li>`).join("")
    : `<li class="muted small">لا توجد جلسات مصرّح بها.</li>`;
  $("#bsAudit").innerHTML = (d.audit || []).map((a) => `<li>${esc(fmtT(a.at))} — ${esc(a.action)}${a.url ? ` <span dir="ltr">${esc(a.url)}</span>` : ""}${a.reason ? ` (${esc(a.reason)})` : ""}</li>`).join("");
}
function bsShowLive(on) {
  $("#bsLive").classList.toggle("hidden", !on);
  $("#bsStart").classList.toggle("hidden", on);
  if (!on) {
    clearInterval(bs.timer); bs.timer = null; bs.login = null; bs.queue = [];
    if (bs.url) { URL.revokeObjectURL(bs.url); bs.url = null; }
    $("#bsFrame").removeAttribute("src");
  }
}
async function bsFrame() {
  if (!bs.login || bs.busy || $("#adminBody").classList.contains("hidden")) return;
  bs.busy = true;
  try {
    const r = await fetch(`/api/admin/browser-sessions/login/${encodeURIComponent(bs.login)}/frame`, {headers: {"x-admin-code": adminCode()}, cache: "no-store"});
    if (!r.ok) {
      let j = {}; try { j = await r.json(); } catch { /* */ }
      if (r.status === 404 || r.status === 400) { bsShowLive(false); adminMsg(typeof j.detail === "string" ? j.detail : "انتهت جلسة الدخول.", true); await loadBrowserSessions(); }
      return;
    }
    bs.w = +r.headers.get("x-page-width") || 1280; bs.h = +r.headers.get("x-page-height") || 800;
    $("#bsLiveUrl").textContent = r.headers.get("x-page-url") || "";
    const u = URL.createObjectURL(await r.blob());
    $("#bsFrame").src = u;
    if (bs.url) URL.revokeObjectURL(bs.url);
    bs.url = u;
  } catch { /* network hiccup: next tick retries */ } finally { bs.busy = false; }
}
function bsSend(ev) {
  // merge typed characters; events are relayed only, never kept or logged here
  const last = bs.queue[bs.queue.length - 1];
  if (ev.t === "text" && last && last.t === "text" && last.text.length < 400) last.text += ev.text; else bs.queue.push(ev);
  if (!bs.flushT) bs.flushT = setTimeout(bsFlush, 120);
}
async function bsFlush() {
  bs.flushT = null;
  if (!bs.login || !bs.queue.length) return;
  const events = bs.queue.splice(0, 60);
  try { await adminApi(`/api/admin/browser-sessions/login/${encodeURIComponent(bs.login)}/input`, {method: "POST", body: JSON.stringify({events})}); }
  catch (e) { adminMsg(e.message, true); }
  events.length = 0;
  setTimeout(bsFrame, 150);
}
const BS_KEYS = new Set(["Enter", "Backspace", "Tab", "Escape", "Delete", "ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End", "PageUp", "PageDown"]);
$("#bsScreen").addEventListener("click", (e) => {
  const img = $("#bsFrame"), rc = img.getBoundingClientRect();
  if (!rc.width) return;
  $("#bsScreen").focus();
  bsSend({t: "click", x: Math.round((e.clientX - rc.left) * bs.w / rc.width), y: Math.round((e.clientY - rc.top) * bs.h / rc.height)});
});
$("#bsScreen").addEventListener("keydown", (e) => {
  if (!bs.login) return;
  e.stopPropagation(); // keys typed into the live view belong to the site (Escape must not close the drawer)
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "v") return; // the paste event carries the text
  if ((e.ctrlKey || e.metaKey) && /^[a-z]$/i.test(e.key)) { e.preventDefault(); bsSend({t: "key", key: `Control+${e.key.toLowerCase()}`}); return; }
  if (e.key.length === 1 && !e.altKey) { e.preventDefault(); bsSend({t: "text", text: e.key}); return; }
  if (BS_KEYS.has(e.key)) { e.preventDefault(); bsSend({t: "key", key: (e.shiftKey && e.key === "Tab") ? "Shift+Tab" : e.key}); }
});
$("#bsScreen").addEventListener("paste", (e) => {
  const t = (e.clipboardData && e.clipboardData.getData("text")) || "";
  e.preventDefault();
  if (t) bsSend({t: "text", text: t.slice(0, 500)});
});
$("#bsScreen").addEventListener("wheel", (e) => { if (!bs.login) return; e.preventDefault(); bsSend({t: "scroll", dy: Math.round(e.deltaY)}); }, {passive: false});
$("#bsLoginStart").onclick = async () => {
  const start_url = $("#bsUrl").value.trim();
  if (!start_url) return adminMsg("أدخل رابط صفحة الدخول.", true);
  const allowed_domains = $("#bsDomains").value.split(/[\s,]+/).filter(Boolean);
  $("#bsLoginStart").disabled = true;
  try {
    const r = await adminApi("/api/admin/browser-sessions/login", {method: "POST", body: JSON.stringify({start_url, label: $("#bsLabel").value.trim(), allowed_domains, ttl_days: +$("#bsTtl").value || 7})});
    bs.login = r.login_id; bsShowLive(true);
    adminMsg(`سجّل الدخول بنفسك في النافذة. النطاقات المسموحة: ${r.allowed_domains.join(", ")}`);
    bs.timer = setInterval(bsFrame, 900); bsFrame(); $("#bsScreen").focus();
  } catch (e) { adminMsg(e.message, true); } finally { $("#bsLoginStart").disabled = false; }
};
$("#bsGoBtn").onclick = () => { const u = $("#bsGoto").value.trim(); if (u) { bsSend({t: "goto", url: u}); $("#bsGoto").value = ""; } };
$("#bsBack").onclick = () => bsSend({t: "back"});
$("#bsSave").onclick = async () => {
  if (!bs.login || !(await sure("حفظ هذه الجلسة مشفّرة والتصريح لـ AGOS باستخدامها (قراءة فقط، بموافقتك لكل قراءة)؟"))) return;
  await bsFlush();
  try { const r = await adminApi(`/api/admin/browser-sessions/login/${encodeURIComponent(bs.login)}/save`, {method: "POST"});
    adminMsg(`حُفظت الجلسة «${r.session.label}» مشفّرة لـ ${r.session.allowed_domains.join(", ")} حتى ${fmtT(r.session.expires)}.`);
    bsShowLive(false);
  } catch (e) { adminMsg(e.message, true); }
  await loadBrowserSessions();
};
$("#bsCancel").onclick = async () => {
  if (!bs.login) return;
  try { await adminApi(`/api/admin/browser-sessions/login/${encodeURIComponent(bs.login)}/cancel`, {method: "POST"}); } catch { /* */ }
  bsShowLive(false); adminMsg("أُلغي تسجيل الدخول، ولم يُحفظ شيء."); await loadBrowserSessions();
};
$("#bsList").addEventListener("click", async (e) => {
  const id = e.target.dataset?.bsrevoke; if (!id || !(await sure("إلغاء هذه الجلسة الآن؟ تُحذف بياناتها المشفّرة ويُغلق أي استخدام جارٍ لها."))) return;
  try { const r = await adminApi(`/api/admin/browser-sessions/${encodeURIComponent(id)}`, {method: "DELETE"});
    adminMsg(r.worker_notified ? `أُلغيت الجلسة وحُذفت بياناتها، وأُغلق ${fmtN(r.closed_contexts)} استخدام جارٍ.` : "أُلغيت الجلسة وحُذفت بياناتها؛ تعذّر الوصول لعامل المتصفح الآن، ولن يُقبل أي استخدام لها.");
  } catch (err) { adminMsg(err.message, true); }
  await loadBrowserSessions();
});
(() => {
  const q = new URLSearchParams(location.search), g = q.get("google");
  if (g) {
    history.replaceState(null, "", location.pathname + location.hash);
    openSettings();
    const GMSG = {connected: "رُبط حساب Google بنجاح.", denied: "رفضت منح الصلاحية في Google، لم يُربط شيء.",
      bad_state: "انتهت صلاحية طلب الربط أو استُخدم مسبقًا، ابدأ من جديد.", exchange_failed: "رفضت Google تبادل الرمز، تحقق من OAuth Client.",
      no_refresh_token: "لم تُرسل Google رمز تجديد، افصل AGOS من حسابك في Google ثم أعد الربط.", error: "حدث خطأ أثناء الربط."};
    adminMsg(GMSG[g] || GMSG.error, g !== "connected");
  }
  adminLoad();
})();

// ---------- Tools and permissions (tool registry tiers, MCP servers) ----------
async function loadTools() {
  let d, m;
  try { [d, m] = await Promise.all([adminApi("/api/admin/tools"), adminApi("/api/admin/mcp/servers")]); }
  catch (e) { $("#toolList").innerHTML = `<li class="muted small">${esc(e.message)}</li>`; return; }
  $("#toolList").innerHTML = d.tools.map((t) => `<li class="tool-row"><div class="req-head"><code dir="ltr">${esc(t.name)}</code>
    <span class="muted small">${esc(t.source === "builtin" ? "مدمجة" : t.source)} · ${esc(SIDE_AR[t.side_effect] || t.side_effect)}${t.roles.length ? " · " + esc(t.roles.join("، ")) : ""}</span></div>
    <div class="actions"><label class="small">المستوى <select data-tier="${esc(t.name)}" aria-label="مستوى ${esc(t.name)}">${t.allowed_tiers.map((x) =>
      `<option value="${esc(x)}"${x === t.tier ? " selected" : ""}>${esc(TIER_AR[x] || x)}</option>`).join("")}</select></label>
      ${t.override ? `<button type="button" class="ghost sm" data-reset="${esc(t.name)}">الافتراضي (${esc(TIER_AR[t.default_tier] || t.default_tier)})</button>` : ""}</div></li>`).join("");
  $("#mcpList").innerHTML = m.servers.length ? m.servers.map((s) => `<li class="req"><div class="req-head"><b dir="ltr">${esc(s.name)}</b>
    <span class="muted small">${esc(s.transport)} · ${fmtN(s.tools.length)} أداة${s.refreshed ? " · " + esc(fmtT(s.refreshed)) : ""}</span></div>
    <p class="small muted" dir="ltr">${esc(s.url || (s.command || []).join(" "))}</p>
    ${s.last_error ? `<p class="small" style="color:var(--bad)">${esc(s.last_error)}</p>` : ""}
    ${(s.rejected || []).length ? `<p class="small muted">رُفضت ${fmtN(s.rejected.length)} أداة لمخالفتها القيود.</p>` : ""}
    <div class="actions"><button type="button" class="ghost sm" data-mcp-refresh="${esc(s.name)}">تحديث القائمة</button>
      <button type="button" class="ghost sm danger" data-mcp-del="${esc(s.name)}">حذف</button></div></li>`).join("")
    : `<li class="muted small">لا توجد خوادم MCP.${m.stdio_available ? "" : " (stdio غير متاح: بيئة التنفيذ غير مفعّلة)"}</li>`;
  try {
    const a = await adminApi("/api/admin/tools/audit?limit=40");
    $("#toolAudit").innerHTML = a.audit.map((x) => `<li>${esc(fmtT(x.at))} — ${esc(x.event)} <code dir="ltr">${esc(x.tool)}</code> ${esc(x.detail || "")}</li>`).join("");
  } catch { /* the list above already shows the error */ }
}
$("#toolsRefresh").onclick = loadTools;
$("#toolList").addEventListener("change", async (e) => {
  const n = e.target.dataset?.tier; if (!n) return;
  try { await adminApi(`/api/admin/tools/${encodeURIComponent(n)}/policy`, {method: "PUT", body: JSON.stringify({tier: e.target.value})});
    adminMsg(`صار مستوى ${n}: ${TIER_AR[e.target.value]}.`); } catch (err) { adminMsg(err.message, true); }
  await loadTools();
});
$("#toolList").addEventListener("click", async (e) => {
  const n = e.target.dataset?.reset; if (!n) return;
  try { await adminApi(`/api/admin/tools/${encodeURIComponent(n)}/policy`, {method: "DELETE"}); adminMsg(`أُعيد ${n} إلى الافتراضي.`); }
  catch (err) { adminMsg(err.message, true); }
  await loadTools();
});
$("#mcpTransport").onchange = () => {
  const stdio = $("#mcpTransport").value === "stdio";
  for (const id of ["#mcpUrlWrap", "#mcpHdrWrap", "#mcpHdrValWrap"]) $(id).classList.toggle("hidden", stdio);
  $("#mcpCmdWrap").classList.toggle("hidden", !stdio);
};
$("#mcpAdd").onclick = async () => {
  const transport = $("#mcpTransport").value;
  const body = {name: $("#mcpName").value.trim(), transport,
    roles: $("#mcpRoles").value.split(/[,،]/).map((x) => x.trim()).filter(Boolean)};
  if (transport === "http") {
    body.url = $("#mcpUrl").value.trim();
    const hn = $("#mcpHdrName").value.trim(), hv = $("#mcpHdrValue").value;
    if (hn && hv) body.headers = {[hn]: hv};
  } else body.command = $("#mcpCmd").value.split("\n").map((x) => x.trim()).filter(Boolean);
  $("#mcpAdd").disabled = true;
  try { const r = await adminApi("/api/admin/mcp/servers", {method: "POST", body: JSON.stringify(body)});
    $("#mcpHdrValue").value = "";
    adminMsg(r.server.last_error ? `أُضيف ${r.server.name} وتعذّر جلب أدواته: ${r.server.last_error}` : `أُضيف ${r.server.name} مع ${r.server.tools.length} أداة (بموافقتك افتراضيًا).`, !!r.server.last_error);
  } catch (err) { adminMsg(err.message, true); }
  $("#mcpAdd").disabled = false;
  await loadTools();
};
$("#mcpList").addEventListener("click", async (e) => {
  const rf = e.target.dataset?.mcpRefresh, del = e.target.dataset?.mcpDel;
  if (!rf && !del) return;
  if (del && !(await sure(`حذف خادم MCP ${del} وأدواته وأسراره؟`))) return;
  e.target.disabled = true;
  try {
    if (rf) { const r = await adminApi(`/api/admin/mcp/servers/${encodeURIComponent(rf)}/refresh`, {method: "POST"}); adminMsg(`${rf}: ${r.server.tools.length} أداة.`); }
    else { await adminApi(`/api/admin/mcp/servers/${encodeURIComponent(del)}`, {method: "DELETE"}); adminMsg(`حُذف ${del}.`); }
  } catch (err) { adminMsg(err.message, true); }
  await loadTools();
});

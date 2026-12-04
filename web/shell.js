/* AGOS app shell — navigation, sheets, tabs, command palette and the live system panel.
   Loaded after app.js and reuses its globals (openRun, openSettings, loadMemory, RUNS, api, adminCode, toast). */
(() => {
  const q = (s, el = document) => el.querySelector(s);
  const qa = (s, el = document) => [...el.querySelectorAll(s)];
  const h = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  const mobile = () => matchMedia("(max-width: 960px)").matches;

  // ---------- home / run view ----------
  const home = q("#home"), live = q("#live");
  function setView(v) {
    document.body.dataset.view = v;
    home.classList.toggle("hidden", v !== "home");
    if (v === "home") live.classList.add("hidden");
    q("#crumb").textContent = v === "home" ? "مهمة جديدة" : (q("#runGoal").textContent || "المهمة").slice(0, 80);
    qa('.tabbar [data-go="home"]').forEach((b) => b.classList.toggle("on", v === "home"));
  }
  window.showHome = () => {
    setView("home");
    try { history.replaceState(null, "", location.pathname + location.search); } catch { /* sandboxed */ }
    qa("#history li").forEach((li) => li.classList.remove("active"));
    closeRail();
    window.scrollTo({top: 0, behavior: "smooth"});
    setTimeout(() => q("#goal").focus(), 50);
  };
  // app.js reveals #live when a run opens; follow it.
  new MutationObserver(() => { if (!live.classList.contains("hidden")) { setView("run"); closeRail(); } })
    .observe(live, {attributes: true, attributeFilter: ["class"]});
  new MutationObserver(() => { if (document.body.dataset.view === "run") q("#crumb").textContent = (q("#runGoal").textContent || "المهمة").slice(0, 80); })
    .observe(q("#runGoal"), {childList: true, characterData: true, subtree: true});
  setView(live.classList.contains("hidden") ? "home" : "run");
  q("#newTaskBtn").onclick = window.showHome;

  // ---------- greeting ----------
  const hr = new Date().getHours();
  q("#greetSub").textContent = hr < 12 ? "صباح الخير" : hr < 18 ? "مساء الخير" : "مساء النور";

  // ---------- rail (off-canvas on small screens) ----------
  const rail = q("#rail"), scrim = q("#scrim");
  function openRail(focusSearch = false) { rail.classList.add("open"); scrim.classList.remove("hidden"); if (focusSearch) setTimeout(() => q("#histSearch").focus(), 60); }
  function closeRail() { rail.classList.remove("open"); scrim.classList.add("hidden"); }
  q("#railOpen").onclick = () => openRail();
  q("#railClose").onclick = closeRail;
  scrim.onclick = closeRail;
  // opening a run from the list closes the sheet on phones
  q("#history").addEventListener("click", () => { if (mobile()) closeRail(); });

  // ---------- sheets ----------
  function openSheet(id) { const d = q(id); d.classList.remove("hidden"); (q("[data-close]", d) || q("button", d))?.focus(); }
  function closeSheet(d) { d.classList.add("hidden"); }
  qa(".drawer").forEach((d) => {
    if (d.id === "settings" || d.id === "modal") return; // app.js handles these
    d.addEventListener("click", (e) => { if (e.target === d || e.target.closest("[data-close]")) closeSheet(d); });
  });
  function openMemory() { closeRail(); openSheet("#memSheet"); if (typeof loadMemory === "function") loadMemory(); }

  // ---------- settings tabs ----------
  function settingsTab(name) {
    qa(".stabs [data-stab]").forEach((b) => { const on = b.dataset.stab === name; b.classList.toggle("on", on); b.setAttribute("aria-selected", on); });
    qa(".stab").forEach((p) => p.classList.toggle("hidden", p.dataset.stab !== name));
  }
  qa(".stabs [data-stab]").forEach((b) => (b.onclick = () => settingsTab(b.dataset.stab)));
  function ownerTab(name) {
    qa(".otabs [data-otab]").forEach((b) => { const on = b.dataset.otab === name; b.classList.toggle("on", on); b.setAttribute("aria-selected", on); });
    qa(".otab").forEach((p) => p.classList.toggle("hidden", p.dataset.otab !== name));
  }
  qa(".otabs [data-otab]").forEach((b) => (b.onclick = () => ownerTab(b.dataset.otab)));
  function openOwner(tab) {
    closeRail(); openSettings(); settingsTab("owner");
    if (tab) ownerTab(tab);
    if (!adminCode()) setTimeout(() => q("#adminCode").focus(), 60);
  }
  // arrow-key navigation inside tab lists
  qa('[role="tablist"]').forEach((tl) => tl.addEventListener("keydown", (e) => {
    if (!["ArrowLeft", "ArrowRight"].includes(e.key)) return;
    const tabs = qa('[role="tab"]', tl), i = tabs.indexOf(document.activeElement);
    if (i < 0) return;
    const next = tabs[(i + (e.key === "ArrowLeft" ? 1 : -1) + tabs.length) % tabs.length]; // RTL
    next.focus(); next.click(); e.preventDefault();
  }));

  // ---------- navigation buttons ----------
  const GO = {
    home: () => window.showHome(),
    tasks: () => openRail(true),
    memory: openMemory,
    settings: () => { closeRail(); openSettings(); settingsTab("model"); },
    owner: () => openOwner(),
    palette: () => openPalette(),
  };
  qa("[data-go]").forEach((b) => (b.onclick = () => GO[b.dataset.go]?.()));

  // memory count mirror for the rail
  new MutationObserver(() => { q("#memCountNav").textContent = q("#memCount").textContent; })
    .observe(q("#memCount"), {childList: true, characterData: true, subtree: true});
  // pending owner requests badge (#reqCount is filled by app.js after owner login)
  new MutationObserver(() => {
    const n = parseInt((q("#reqCount").textContent || "").replace(/[^\d٠-٩]/g, "").replace(/[٠-٩]/g, (d) => "٠١٢٣٤٥٦٧٨٩".indexOf(d)), 10) || 0;
    for (const id of ["#reqNav", "#reqBadge"]) { const el = q(id); el.textContent = n ? String(n) : ""; el.classList.toggle("hidden", !n); }
  }).observe(q("#reqCount"), {childList: true, characterData: true, subtree: true});

  // ---------- command palette ----------
  const pal = q("#palette"), pin = q("#paletteInput"), plist = q("#paletteList");
  const COMMANDS = [
    {t: "مهمة جديدة", k: "جديد new task", run: () => window.showHome()},
    {t: "ذاكرة المنسق", k: "memory ذاكرة", run: openMemory},
    {t: "الإعدادات: مصدر النموذج", k: "settings model نموذج مفتاح", run: GO.settings},
    {t: "الإعدادات: الذاكرة والخصوصية", k: "privacy خصوصية مفتاح", run: () => { openSettings(); settingsTab("privacy"); }},
    {t: "لوحة المالك: الطلبات والموافقات", k: "owner approvals طلبات موافقة", run: () => openOwner("requests")},
    {t: "لوحة المالك: ربط Telegram", k: "telegram تيليجرام بوت", run: () => openOwner("telegram")},
    {t: "لوحة المالك: الأدوات والصلاحيات", k: "tools mcp أدوات", run: () => openOwner("tools")},
    {t: "لوحة المالك: الأسرار المحفوظة", k: "secrets vault أسرار خزنة", run: () => openOwner("secrets")},
    {t: "تبديل المظهر (فاتح / داكن)", k: "theme dark light مظهر", run: () => q("#themeBtn").click()},
    {t: "المهام المتوقفة القابلة للاستكمال", k: "paused resume متوقفة استكمال", run: () => { openRail(); q('#histFilter [data-f="paused"]').click(); }},
  ];
  let items = [], sel = 0;
  const norm = (s) => String(s || "").toLowerCase().replace(/[أإآ]/g, "ا").replace(/ة/g, "ه").replace(/ى/g, "ي");
  function renderPalette() {
    const term = norm(pin.value.trim());
    const cmds = COMMANDS.filter((c) => !term || norm(c.t + " " + c.k).includes(term)).map((c) => ({...c, kind: "أمر"}));
    const runs = (typeof RUNS !== "undefined" ? RUNS : []).filter((r) => !term || norm(r.goal).includes(term) || String(r.id).includes(term))
      .slice(0, 8).map((r) => ({t: (r.goal || r.id).slice(0, 110), kind: (typeof RUN_SHORT !== "undefined" && (RUN_SHORT[r.status] || RUN_STATUS[r.status])) || r.status, run: () => openRun(r.id)}));
    items = [...cmds, ...runs];
    sel = Math.min(sel, Math.max(0, items.length - 1));
    plist.innerHTML = items.length ? items.map((it, i) => `<li role="option" data-i="${i}" aria-selected="${i === sel}" class="${i === sel ? "on" : ""}"><span>${h(it.t)}</span><small>${h(it.kind)}</small></li>`).join("")
      : '<li class="empty">لا نتائج. جرّب كلمة أخرى، أو اضغط Enter لبدء مهمة بهذا النص.</li>';
  }
  function openPalette() { closeRail(); pal.classList.remove("hidden"); pin.value = ""; sel = 0; renderPalette(); setTimeout(() => pin.focus(), 20); }
  function closePalette() { pal.classList.add("hidden"); }
  function runItem(i) {
    const it = items[i];
    closePalette();
    if (it) return it.run();
    const text = pin.value.trim();
    if (text) { window.showHome(); q("#goal").value = text; q("#goal").dispatchEvent(new Event("input")); }
  }
  pin.addEventListener("input", () => { sel = 0; renderPalette(); });
  pin.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown") { sel = Math.min(items.length - 1, sel + 1); renderPalette(); e.preventDefault(); }
    else if (e.key === "ArrowUp") { sel = Math.max(0, sel - 1); renderPalette(); e.preventDefault(); }
    else if (e.key === "Enter") { e.preventDefault(); runItem(items.length ? sel : -1); }
  });
  plist.addEventListener("click", (e) => { const li = e.target.closest("li[data-i]"); if (li) runItem(Number(li.dataset.i)); });
  pal.addEventListener("click", (e) => { if (e.target === pal) closePalette(); });

  // ---------- keyboard ----------
  document.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); pal.classList.contains("hidden") ? openPalette() : closePalette(); return; }
    if (e.key !== "Escape") return;
    if (!pal.classList.contains("hidden")) return closePalette();
    if (!q("#memSheet").classList.contains("hidden")) return closeSheet(q("#memSheet"));
    if (rail.classList.contains("open")) closeRail();
  });

  // ---------- live system panel: only what the server reports right now ----------
  const MODEL_AR = {"openrouter:free": "OpenRouter المجاني", "gemini": "Gemini", "groq": "Groq", "pollinations:openai": "Pollinations"};
  function cap(state, title, detail, action) {
    return `<${action ? `button type="button" data-cap="${action}"` : "div"} class="cap ${state}"><span class="dot"></span><b>${h(title)}</b><small>${h(detail)}</small></${action ? "button" : "div"}>`;
  }
  async function loadSystem() {
    let hj, fj = null;
    try {
      let r = await fetch("/api/admin/health", {cache: "no-store"});  // owner diagnostics; public /health is liveness only
      if (r.status === 401 || r.status === 403 || r.status === 503) r = await fetch("/health", {cache: "no-store"});
      if (!r.ok) throw new Error("health " + r.status);
      hj = await r.json();
    }
    catch { q("#caps").innerHTML = cap("bad", "الخادم", "لا يستجيب الآن"); q("#sysMini").innerHTML = '<span class="dot bad"></span> الخادم لا يستجيب'; return; }
    try { fj = (await (await fetch("/api/formats", {cache: "no-store"})).json()).formats; } catch { /* optional */ }
    const m = hj.models || {}, tg = hj.telegram || {}, ar = hj.auto_resume || {}, mon = hj.monitor?.components || {};
    const chain = (m.chain || []).map((x) => MODEL_AR[x] || x);
    const fmts = fj ? Object.entries(fj).filter(([, ok]) => ok).map(([k]) => k.toUpperCase()) : [];
    const cards = [
      cap(chain.length ? "ok" : "warn", "النماذج", chain.length ? `مجانية أولًا: ${chain.join(" ← ")}${m.paid_allowed ? "" : " · المدفوع محظور"}` : "لا مزود مهيأ"),
      cap(tg.linked ? "ok" : tg.enabled ? "warn" : "off", "Telegram", tg.linked ? "مربوط بحسابك" : tg.enabled ? "البوت مفعّل، لم يُربط حسابك" : "غير مربوط بعد — اضغط للإعداد", "telegram"),
      cap(ar.enabled ? "ok" : "off", "الاستئناف التلقائي", ar.enabled ? "يكمل المهام بعد تجدد الحصة" : "معطّل على الخادم"),
      cap(fmts.length ? "ok" : "off", "ملفات التقارير", fmts.length ? fmts.join(" · ") : "غير متاح"),
      cap(mon.backup?.ok ? "ok" : "warn", "النسخ الاحتياطي", mon.backup?.detail || "لا معلومات"),
      cap(hj.sandbox?.status === "ok" ? "ok" : "off", "بيئة التنفيذ المعزولة", hj.sandbox?.status === "ok" ? "تعمل بلا شبكة" : "غير متاحة"),
    ];
    q("#caps").innerHTML = cards.join("");
    q("#capsAt").textContent = "آخر فحص " + new Date().toLocaleTimeString("ar-SA", {hour: "2-digit", minute: "2-digit"});
    qa("#caps [data-cap=telegram]").forEach((b) => (b.onclick = () => openOwner("telegram")));
    const bad = (hj.monitor?.failing || []).length;
    q("#sysMini").innerHTML = `<span class="dot ${hj.status === "ok" && !bad ? "ok" : "warn"}"></span> ${hj.status === "ok" && !bad ? "كل الأنظمة تعمل" : `تنبيه في ${bad} مكوّن`}${hj.runs_live ? ` · ${hj.runs_live} مهمة تعمل الآن` : ""}`;
  }
  loadSystem();
  setInterval(loadSystem, 60000);

  // the settings drawer closes the rail on phones too
  q("#settingsBtn").addEventListener("click", closeRail);
})();

let allSeriesData = [];
let currentSeriesId = "suburban-secrets";
let currentBookId = ""; // "" = All Books in Series, or specific book_id
let currentActiveView = "jobs";
let currentFilePath = null;
let workflowStageSkills = {};
let editingStageKey = null; // When Skills modal is configuring a specific workflow stage
let currentMeta = {};
let currentMediaPath = "";
let lastAIOutput = "";

let allSkills = [];
let selectedSkillIds = new Set([
  "uk-midlands-realism/SKILL.md",
  "crime-vice-research/SKILL.md",
  "intimacy-erotica-craft/SKILL.md",
]);

const entityStore = {
  characters: [],
  locations: [],
  relationships: [],
  plotlines: [],
};
const activeEntityId = {
  characters: null,
  locations: null,
  relationships: null,
  plotlines: null,
};

function toast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.style.display = "block";
  setTimeout(() => { el.style.display = "none"; }, 3000);
}

async function api(url, opts = {}) {
  const res = await fetch(url, { headers: { "Content-Type": "application/json" }, ...opts });
  const data = await res.json();
  if (!res.ok) throw new Error(data.detail || "API error");
  return data;
}

// Mobile Navigation & Drill-Down Helpers
function isMobile() { return window.innerWidth <= 820; }
function toggleMobileRail(force) {
  const rail = document.getElementById("navRail");
  const back = document.getElementById("railBackdrop");
  const open = typeof force === "boolean" ? force : !rail.classList.contains("open");
  rail.classList.toggle("open", open);
  back.classList.toggle("open", open);
}
function mobileShowDetail() { if (isMobile()) document.body.classList.add("mobile-detail"); }
function mobileBackToList() { document.body.classList.remove("mobile-detail"); }

const VIEW_TITLES = {
  authors: "Author Personas (Top-Level)",
  series: "Series Manager",
  books: "Book Manager",
  dashboard: "Readiness Dashboard",
  autopilot: "1-Click Factory",
  pipeline: "Workflow Planner",
  idea: "1 · Idea & Concept",
  world: "2 · World & Collateral",
  characters: "2A · Characters",
  locations: "2B · Locations",
  relationships: "2C · Relationships",
  plotlines: "3 · Plot & Beats",
  authoring: "4 · Detail Authoring",
  editorial: "5 · Editorial & Polish",
  review: "6 · Reader Review",
  visuals: "Cover & Chapter Images",
  publish: "7 · Publish & GitHub",
  research: "0 · Research & Setup",
  jobs: "⚡ Background Jobs",
};

const WORKFLOW_STAGES = [
  {
    num: "0", view: "research", skillKey: null,
    title: "Setup, Research & Uploads",
    desc: "Upload TXT/PDF/DOCX biographies & articles, sync /srv/media books/audiobooks/videos, Whisper transcripts, pgvector RAG & Substack.",
    subs: [
      { label: "📄 Uploads & Augment", fn: "openAugmentModal('library')" },
      { label: "⚡ Full Sync", fn: "goView('research');openResearchPage('sync')" },
      { label: "🎙️ Transcripts", fn: "goView('research');openResearchPage('queue')" },
      { label: "🔎 RAG Search", fn: "goView('research');openResearchPage('search')" },
      { label: "📰 Substack", fn: "goView('research');openResearchPage('substack')" },
      { label: "🧩 Skills", fn: "openSkillsModal()" },
    ],
  },
  {
    num: "1", view: "idea", skillKey: "stage_1_idea",
    title: "Idea, Concept & Ground Rules",
    desc: "Series Plan & Seeder, Book High-Level Outlines, Mandatory Ground Rules (English law, private citizen limits) & Voice Guide.",
    subs: [
      { label: "📖 Series Plan", fn: "goView('idea');loadIdeaDoc('bible')" },
      { label: "📘 Book Plan", fn: "goView('idea');loadIdeaDoc('book')" },
      { label: "⚖️ Ground Rules", fn: "goView('idea');loadIdeaDoc('rules')" },
      { label: "🎭 Voice Guide", fn: "goView('idea');loadIdeaDoc('voice')" },
    ],
  },
  {
    num: "2", view: "world", skillKey: "stage_2_world",
    title: "World & Collateral",
    desc: "Build deep Story World collateral for your AI Ghostwriter.",
    subs: [
      { label: "👤 Characters", fn: "goView('characters')" },
      { label: "📍 Nested Locations", fn: "goView('locations')" },
      { label: "🔗 Relationships", fn: "goView('relationships')" },
      { label: "🎼 Harmonise All", fn: "runPreGhostwriteHarmonise('all')" },
    ],
  },
  {
    num: "3", view: "plotlines", skillKey: "stage_3_plan",
    title: "Plot & Architecture",
    desc: "Cross-cutting Plotlines & Threads spanning Books vertically and Characters/Locations horizontally.",
    subs: [
      { label: "🧵 Plotlines & Threads", fn: "goView('plotlines')" },
      { label: "📑 AI Plan Chapters", fn: "goView('authoring')" },
    ],
  },
  {
    num: "4", view: "authoring", skillKey: "stage_4_author",
    title: "Detail Authoring (Ghostwriter)",
    desc: "Draft chapters paragraph-by-paragraph or in 4x deep batches via LiteLLM with Heat Level (0–5) routing.",
    subs: [
      { label: "✍️ Manuscript & Ghostwriter", fn: "goView('authoring')" },
    ],
  },
  {
    num: "5", view: "editorial", skillKey: "stage_5_edit",
    title: "Editorial & Continuity",
    desc: "De-AI polish (sepia / humanizer / sloptrim), UK voice checks & continuity/Ground Rules audits.",
    subs: [
      { label: "✨ De-AI & Continuity", fn: "goView('editorial')" },
    ],
  },
  {
    num: "6", view: "review", skillKey: "stage_6_review",
    title: "Reader Review",
    desc: "Simulated beta reader critiques by persona, saved directly into kb/reviews/.",
    subs: [
      { label: "👁️ Beta Reader Personas", fn: "goView('review')" },
    ],
  },
  {
    num: "7", view: "publish", skillKey: null,
    title: "Publish & Version Control",
    desc: "Public Reader (books.wallage.org.uk + EPUB + RSS), Substack Formatter & per-series Private GitHub.",
    subs: [
      { label: "🌐 Public Reader & EPUB", fn: "goView('publish')" },
      { label: "🔒 Series GitHub", fn: "goView('publish')" },
    ],
  },
];

function goView(v, pushUrl = true) {
  if (v === "autopilot") v = "pipeline";
  currentActiveView = v;
  document.body.classList.toggle("browser-scroll", v === "authors");
  if (pushUrl) {
    const targetUrl = v === "jobs" ? "/" : `/${v}`;
    if (window.location.pathname !== targetUrl) {
      window.history.pushState({ view: v }, "", targetUrl);
    }
  }
  document.querySelectorAll(".rail-btn").forEach(b => b.classList.toggle("active", b.dataset.view === v));
  document.querySelectorAll(".bnav-btn").forEach(b => b.classList.toggle("active", b.dataset.bnav === v || (["characters","locations","relationships"].includes(v) && b.dataset.bnav === "world") || (v === "review" && b.dataset.bnav === "editorial")));
  document.querySelectorAll(".view").forEach(vw => vw.classList.remove("active"));
  const target = document.getElementById("view-" + v);
  if (target) target.classList.add("active");
  document.getElementById("mobileSectionTitle").textContent = VIEW_TITLES[v] || v;
  mobileBackToList();
  toggleMobileRail(false);

  // Auto-activate this stage's planned skills when entering a workflow stage
  const st = WORKFLOW_STAGES.find(s => s.view === v) || (["characters","locations","relationships"].includes(v) ? { skillKey: "stage_2_world" } : null);
  if (st && st.skillKey && workflowStageSkills[st.skillKey]) {
    selectedSkillIds = new Set(workflowStageSkills[st.skillKey]);
    const badge = document.getElementById("selectedSkillCount");
    if (badge) badge.textContent = selectedSkillIds.size;
  }

  if (isMobile() && v === "authoring") document.getElementById("aiDrawer").classList.add("hidden");
  if (v === "authors") loadAuthors();
  if (v === "series") loadSeriesManager();
  if (v === "books") loadBooksManager();
  if (v === "publish") loadPublishView();
  if (v === "dashboard") loadDashboard();
  if (v === "jobs") loadUnifiedJobs();
  if (v === "autopilot") { loadAutopilotJobsPanel(); renderAutopilotChecklist(); }
  if (v === "pipeline") { renderPipelineView(); loadAutopilotJobsPanel(); }
  if (v === "idea") loadIdeaDoc("bible");
  if (v === "world") loadOntologyGraph();
  if (["characters", "locations", "relationships", "plotlines"].includes(v)) {
    loadEntities(v);
    loadOntologyGraph(true).then(() => {
      if (v === "relationships") {
        renderEntityList("relationships");
        if (activeEntityId.relationships) {
          const item = (entityStore.relationships || []).find(i => i.id === activeEntityId.relationships);
          if (item) renderEntityDetail("relationships", item);
        }
        renderRelationshipGraph();
      }
    });
  }
  if (v === "research") { openResearchPage("hub"); }
  if (v === "authoring") loadSeries();
  if (v === "editorial") loadEditorialChapters();
  if (v === "review") loadReviewChapters();
  if (v === "visuals") loadBookVisuals();
  if (v === "publish") { loadGitStatus(); loadSubstackChapterChoices(); }
}

// Left Navigation Rail
document.querySelectorAll(".rail-btn").forEach(btn => {
  btn.addEventListener("click", () => goView(btn.dataset.view));
});

async function init() {
  try {
    const me = await api("/api/me");
    if (me.public_url) document.getElementById("publicLink").href = me.public_url;
  } catch {}

  try {
    const llm = await api("/api/llm/models");
    document.getElementById("llmDot").classList.toggle("ok", llm.online);
    document.getElementById("llmLabel").textContent = llm.online ? "LiteLLM Online" : "LiteLLM Offline";
    const sel = document.getElementById("aiModel");
    sel.innerHTML = `<option value="smart">Smart Route</option>` +
      llm.models.map(m => `<option value="${m}">${m}</option>`).join("");
  } catch {}

  await loadSkills();
  await refreshSeriesCatalog();
  syncSeriesAuthorVoice();
  await loadCustomVoicesIntoSelects();
  await loadWorkflowPlan();
  await loadDashboard();
  renderPipelineView();
  const initialPathView = window.location.pathname.replace(/^\/+|\/+$/g, "");
  if (initialPathView && VIEW_TITLES[initialPathView]) {
    goView(initialPathView, false);
  } else {
    loadUnifiedJobs(false);
  }
  window.addEventListener("popstate", () => {
    const pv = window.location.pathname.replace(/^\/+|\/+$/g, "") || "jobs";
    goView(VIEW_TITLES[pv] ? pv : "jobs", false);
  });
  loadUnifiedJobs(true);
  let _jobsPollInFlight = false;
  setInterval(async () => {
    if (document.hidden || _jobsPollInFlight) return;
    _jobsPollInFlight = true;
    try {
      await loadUnifiedJobs(currentActiveView !== "jobs");
    } finally {
      _jobsPollInFlight = false;
    }
  }, 6000);
  await loadEntities("characters");
  await loadEntities("locations");
}

async function loadDashboard() {
  const wrap = document.getElementById("dashboardContent");
  if (!wrap) return;
  try {
    const d = await api(`/api/dashboard?series_id=${encodeURIComponent(currentSeriesId)}&book_id=${encodeURIComponent(currentBookId || "")}`);
    const ai = d.ai_ready_to_write;
    const pub = d.publish_readiness;
    const ragDot = r => r === "green" ? "🟢" : r === "amber" ? "🟡" : "🔴";

    const pillarAction = {
      idea: { label: "✨ Harmonise Bible", fn: "runPreGhostwriteHarmonise('bible')" },
      characters: { label: "✨ Harmonise Cast", fn: "runPreGhostwriteHarmonise('characters')" },
      locations: { label: "✨ Harmonise Places", fn: "runPreGhostwriteHarmonise('locations')" },
      relationships: { label: "✨ Harmonise Links", fn: "runPreGhostwriteHarmonise('relationships')" },
      plotlines: { label: "✨ Harmonise Plots", fn: "runPreGhostwriteHarmonise('plotlines')" },
      structure: { label: "📑 Plan All Chapters", fn: "runAutopilot('plan_all_books')" },
      manuscript: { label: "✍️ Ghostwrite Book", fn: "runAutopilot('ghostwrite_book')" },
      research: { label: "⚡ Sync All Research", fn: "runLibrarySync('all')" },
    };

    const pillarsHtml = d.pillars.map(p => {
      const act = pillarAction[p.id];
      return `
      <div class="card" style="padding:14px;gap:8px;cursor:pointer;" onclick="goView('${p.view}')">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
          <strong style="font-size:0.92rem;">${esc(p.title)}</strong>
          <span class="rag-badge rag-${p.rag}">${ragDot(p.rag)} ${p.pct}%</span>
        </div>
        <div class="prog-track"><div class="prog-fill ${p.rag}" style="width:${p.pct}%"></div></div>
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
          <span style="font-size:0.78rem;color:var(--muted);flex:1;">${esc(p.detail)}</span>
          ${act ? `<button class="btn sm" onclick="event.stopPropagation();${act.fn}">${act.label}</button>` : ""}
        </div>
      </div>`;
    }).join("");

    const benchHtml = pub.benchmarks.map(b =>
      `<div style="display:flex;justify-content:space-between;font-size:0.8rem;padding:4px 0;border-bottom:1px solid var(--border);">
        <span>${esc(b.label)}</span><span style="color:var(--muted);">${esc(b.words)} · ${esc(b.pages)}</span>
      </div>`
    ).join("");

    const nextHtml = d.next_actions.length
      ? d.next_actions.map(a => `<div class="media-row clickable" onclick="goView('${a.view}')"><div class="media-row-title" style="font-size:0.86rem;">→ ${esc(a.label)}</div><span class="item-chev">›</span></div>`).join("")
      : `<div style="color:#34d399;font-size:0.88rem;">All readiness pillars are GREEN!</div>`;

    wrap.innerHTML = `
      <div style="display:grid;grid-template-columns:repeat(auto-fit, minmax(260px, 1fr));gap:12px;">
        <div class="card" style="padding:18px;gap:10px;">
          <div style="display:flex;justify-content:space-between;align-items:center;">
            <span style="font-size:0.76rem;text-transform:uppercase;color:var(--muted);font-weight:600;">AI Ready to Write Book?</span>
            <span class="rag-badge rag-${ai.rag}">${ragDot(ai.rag)} ${ai.rag.toUpperCase()} · ${ai.pct}%</span>
          </div>
          <div class="prog-track"><div class="prog-fill ${ai.rag}" style="width:${ai.pct}%"></div></div>
          <div style="font-size:0.84rem;line-height:1.5;color:var(--text);">${esc(ai.verdict)}</div>
        </div>

        <div class="card" style="padding:18px;gap:10px;">
          <div style="display:flex;justify-content:space-between;align-items:center;">
            <span style="font-size:0.76rem;text-transform:uppercase;color:var(--muted);font-weight:600;">Publishable Book Progress</span>
            <span class="rag-badge rag-${pub.rag}">${ragDot(pub.rag)} ${pub.pct}%</span>
          </div>
          <div class="prog-track"><div class="prog-fill ${pub.rag}" style="width:${pub.pct}%"></div></div>
          <div style="font-size:0.84rem;"><strong>${esc(d.book_title)}</strong>: ${pub.manuscript_words.toLocaleString()} / ${pub.target_words.toLocaleString()} words (<strong>${pub.actual_pages} / ${pub.target_pages} pages</strong>)</div>
          <div style="font-size:0.78rem;color:var(--muted);">${pub.chapters_drafted}/${pub.chapters_total} chapters drafted · ${pub.chapters_published} published · ${pub.reviews_completed} reader reviews</div>
        </div>
      </div>

      <div class="media-row clickable" style="border-color:rgba(245,158,11,0.4);" onclick="goView('autopilot')">
        <div class="media-row-info">
          <div class="media-row-title" style="color:var(--accent);">🚀 1-Click Autonomous Book Factory</div>
          <div class="media-row-meta">Harmonise World · Plan All Chapters · Ghostwrite Book/Series/All · Editor & Reader Reviews</div>
        </div>
        <span class="item-chev">›</span>
      </div>

      <div class="card" style="padding:16px;gap:6px;">
        <strong style="font-size:0.88rem;margin-bottom:4px;">📏 Commercial Thriller Target Benchmarks (~280 words/page)</strong>
        ${benchHtml}
      </div>

      <h3 style="margin:6px 0 0;font-size:0.95rem;color:var(--muted);text-transform:uppercase;letter-spacing:0.06em;">Ontology & Build Pillars (Tap Any to Open)</h3>
      <div style="display:grid;grid-template-columns:repeat(auto-fit, minmax(250px, 1fr));gap:10px;">
        ${pillarsHtml}
      </div>

      <h3 style="margin:6px 0 0;font-size:0.95rem;color:var(--muted);text-transform:uppercase;letter-spacing:0.06em;">Next Steps to Reach Green</h3>
      <div style="display:flex;flex-direction:column;gap:8px;">${nextHtml}</div>
    `;
  } catch (e) {
    wrap.innerHTML = `<div style="color:#f87171;padding:16px;">Dashboard error: ${esc(e.message)}</div>`;
  }
}

async function loadWorkflowPlan() {
  try {
    const data = await api(`/api/workflow/plan?series_id=${encodeURIComponent(currentSeriesId)}`);
    workflowStageSkills = data.stage_skills || {};
  } catch {
    workflowStageSkills = {};
  }
}

async function _fetchWorkflowMetrics() {
  const [dash, revRes] = await Promise.all([
    api(`/api/dashboard?series_id=${encodeURIComponent(currentSeriesId)}&book_id=${encodeURIComponent(currentBookId || "")}`).catch(() => null),
    api(`/api/reviews/list?series_id=${encodeURIComponent(currentSeriesId)}&book_id=${encodeURIComponent(currentBookId || "")}`).catch(() => ({ reviews: [] })),
  ]);
  const pillarMap = {};
  for (const pl of (dash?.pillars || [])) {
    if (pl && pl.id) pillarMap[pl.id] = pl;
  }
  const pub = dash?.publish_readiness || {};
  const revs = revRes?.reviews || [];
  const edRevs = revs.filter(r => r.type === "editorial_report");
  const rvRevs = revs.filter(r => r.type === "reader_review");
  const edPopulated = edRevs.filter(r => r.status !== "pending").length;
  const rvScored = rvRevs.filter(r => r.score !== null && r.score !== undefined).length;
  const openActions = edRevs.reduce((acc, r) => acc + (r.open_actions || 0), 0);
  return { dash, pillarMap, pub, edPopulated, rvScored, openActions };
}

async function renderPipelineView() {
  const wrap = document.getElementById("pipelineStageList");
  if (!wrap) return;
  wrap.innerHTML = `<div style="color:var(--muted);padding:16px;">Loading live workflow progress...</div>`;
  const { pillarMap, pub, edPopulated, rvScored, openActions } = await _fetchWorkflowMetrics();

  const pIdea = pillarMap.idea || {};
  const pChar = pillarMap.characters || {};
  const pLoc = pillarMap.locations || {};
  const pRel = pillarMap.relationships || {};
  const pPlot = pillarMap.plotlines || {};
  const pStruct = pillarMap.structure || {};
  const pMs = pillarMap.manuscript || {};
  const pRes = pillarMap.research || {};

  const chPlanned = pub.chapters_total || 0;
  const chDrafted = pub.chapters_drafted || 0;
  const chPub = pub.chapters_published || 0;

  const activeAuthor = (authorsList || []).find(a => a.id === currentAuthorId) || null;
  const activeSeries = getActiveSeriesObj();
  const activeBook = (activeSeries?.books || []).find(b => b.book_id === currentBookId) || null;
  const linkedIds = Array.isArray(activeAuthor?.linked_series) ? activeAuthor.linked_series : [];
  const childSeries = (allSeriesData || []).filter(s => linkedIds.includes(s.series_id));
  const seriesBooks = activeSeries?.books || [];
  const seriesDraftedCh = seriesBooks.reduce((acc, b) => acc + (b.chapters || []).filter(c => (c.word_count || 0) > 100).length, 0);
  const seriesTotalWords = seriesBooks.reduce((acc, b) => acc + (b.total_words || 0), 0);
  const seriesPubCount = seriesBooks.filter(b => b.published).length;

  const authorSummaryHtml = childSeries.length
    ? childSeries.map(s => {
        const bw = (s.books || []).reduce((acc, b) => acc + (b.total_words || 0), 0);
        return `<span class="pill" style="opacity:0.85;">${esc(s.title)} · ${(s.books || []).length} books · ${bw.toLocaleString()}w</span>`;
      }).join(" ")
    : `<span style="color:var(--muted);font-size:0.8rem;">No linked series yet.</span>`;

  const scopeSections = [
    {
      scopeKey: "site",
      scopeBadge: "🌐 SITE-WIDE · INDEPENDENT",
      scopeColor: "#38bdf8",
      scopeTitle: "Global Research & Background Pipeline",
      scopeSubtitle: "Shared read-only RAG library independent of any single author, series, or book.",
      rollupHtml: "",
      stages: [
        {
          num: "S", view: "research", skillKey: null,
          title: "Site-Wide Research & Uploads Library",
          desc: "Ingest /srv/media books, audiobooks & videos into pgvector RAG (runs quietly in the background).",
          steps: [
            { label: `Global /srv/media & pgvector RAG (${pRes.detail || "0 vectors"})`, done: (pRes.pct || 0) >= 60, kind: "proc", doTxt: "▶ Manage Research", redoTxt: "↻ Open Research", fn: "goView('research');openResearchPage('sync')" },
            { label: "Background Jobs & Transcriber / Embedder Status", done: true, kind: "view", doTxt: "⚡ View Jobs", redoTxt: "⚡ View Jobs", fn: "goView('jobs')" },
          ],
        },
      ],
    },
    {
      scopeKey: "author",
      scopeBadge: "🎭 AUTHOR SCOPE",
      scopeColor: "#a78bfa",
      scopeTitle: activeAuthor ? `${activeAuthor.pen_name} — Profile, Bio & Books Notes` : "Active Author",
      scopeSubtitle: "Author-only persona, biography, voice, and book notes. Child series appear below as read-only summaries.",
      rollupHtml: `<div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;padding:6px 0 2px 0;">
        <span style="font-size:0.74rem;color:var(--muted);text-transform:uppercase;letter-spacing:0.05em;">Read-only child series summary:</span>
        ${authorSummaryHtml}
      </div>`,
      stages: [
        {
          num: "A", view: "authors", skillKey: null,
          title: "Author Profile, Bio & Books Notes",
          desc: "Manage pen name, bio, voice/TTS, portrait, social handles, and author-level notes.",
          steps: [
            { label: `Author Profile, Bio & Voice (${activeAuthor ? activeAuthor.pen_name : "None selected"})`, done: !!activeAuthor, kind: "view", doTxt: "▶ Edit Author", redoTxt: "↻ Edit Author", fn: "goView('authors')" },
            { label: "Author Uploads & Books Notes", done: false, kind: "view", doTxt: "▶ Open Notes", redoTxt: "↻ Open Notes", fn: "goView('authors')" },
          ],
        },
      ],
    },
    {
      scopeKey: "series",
      scopeBadge: "🗂️ SERIES SCOPE",
      scopeColor: "#34d399",
      scopeTitle: activeSeries ? `${activeSeries.title} — Series Bible & Story World` : "Active Series",
      scopeSubtitle: "Unique world of characters, locations, relationships, ground rules, and overarching plotlines. Child books are summarised read-only.",
      rollupHtml: `<div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;padding:6px 0 2px 0;">
        <span style="font-size:0.74rem;color:var(--muted);text-transform:uppercase;letter-spacing:0.05em;">Read-only child books summary:</span>
        <span class="pill" style="opacity:0.85;">${seriesBooks.length} books</span>
        <span class="pill" style="opacity:0.85;">${seriesDraftedCh} drafted chs</span>
        <span class="pill" style="opacity:0.85;">${seriesTotalWords.toLocaleString()} words</span>
        <span class="pill" style="opacity:0.85;">${seriesPubCount} published</span>
      </div>`,
      stages: [
        {
          num: "1", view: "idea", skillKey: "stage_1_idea",
          title: "Series Bible & Mandatory Ground Rules",
          desc: "Define the series voice, tone, rules, and constraints shared by every book in this world.",
          steps: [
            { label: `Series Bible & Voice (${pIdea.detail || "0w"})`, done: (pIdea.pct || 0) >= 70, kind: "view", doTxt: "▶ Do Bible", redoTxt: "↻ Edit Bible", fn: "goView('idea');loadIdeaDoc('bible')" },
            { label: "Mandatory Ground Rules (UK Law, Plain English)", done: (pIdea.pct || 0) >= 50, kind: "view", doTxt: "▶ Do Rules", redoTxt: "↻ Edit Rules", fn: "goView('idea');loadIdeaDoc('rules')" },
          ],
        },
        {
          num: "2", view: "world", skillKey: "stage_2_world",
          title: "Series World: Characters, Locations, Relationships & Plots",
          desc: "Maintain the series-unique cast, settings, links, and overarching plot threads.",
          steps: [
            { label: `Characters (${pChar.detail || "0"})`, done: (pChar.pct || 0) >= 70, kind: "view", doTxt: "▶ Do Cast", redoTxt: "↻ Edit Cast", fn: "goView('characters')" },
            { label: `Locations (${pLoc.detail || "0"})`, done: (pLoc.pct || 0) >= 70, kind: "view", doTxt: "▶ Do Places", redoTxt: "↻ Edit Places", fn: "goView('locations')" },
            { label: `Relationships (${pRel.detail || "0"})`, done: (pRel.pct || 0) >= 70, kind: "view", doTxt: "▶ Do Links", redoTxt: "↻ Edit Links", fn: "goView('relationships')" },
            { label: `Series Plotlines & Threads (${pPlot.detail || "0"})`, done: (pPlot.pct || 0) >= 70, kind: "view", doTxt: "▶ Do Plots", redoTxt: "↻ Edit Plots", fn: "goView('plotlines')" },
            { label: "Harmonise Series World Notes", done: (pChar.pct || 0) >= 85 && (pRel.pct || 0) >= 85, kind: "ai", doTxt: "▶ Harmonise World (AI)", redoTxt: "↻ Re-harmonise World (AI)", fn: "runPreGhostwriteHarmonise('all')" },
          ],
        },
      ],
    },
    {
      scopeKey: "book",
      scopeBadge: "📖 BOOK SCOPE · ACTIVE BOOK ONLY",
      scopeColor: "#f59e0b",
      scopeTitle: activeBook ? `Book ${activeBook.book_number}: ${activeBook.title}` : "Active Book",
      scopeSubtitle: "All drafting, editorial review/rewrite, reader review/rewrite, and media preparation run strictly on this book.",
      rollupHtml: "",
      stages: [
        {
          num: "3", view: "idea", skillKey: "stage_3_plan",
          title: "Book Outline & Chapter Plan",
          desc: "Shape this book's bespoke outline and chapter beat plan.",
          steps: [
            { label: `Active Book Outline (${pStruct.detail || ""})`, done: (pStruct.pct || 0) >= 50, kind: "ai", doTxt: "▶ Do Outline (AI)", redoTxt: "↻ Edit Outline", fn: "goView('idea');loadIdeaDoc('book')" },
            { label: `Chapters Planned (${chPlanned} chapters)`, done: chPlanned >= 8, kind: "ai", doTxt: "▶ Plan Chapters (AI)", redoTxt: "↻ Re-plan Chapters (AI)", fn: "runAutopilot('plan_all_books')" },
          ],
        },
        {
          num: "4", view: "authoring", skillKey: "stage_4_author",
          title: "Ghostwrite (This Book)",
          desc: "Draft chapters paragraph-by-paragraph or via 1-Click Ghostwrite using the series bible & RAG.",
          steps: [
            { label: `Manuscript Drafted (${pMs.detail || "0 words"})`, done: chPlanned > 0 && chDrafted >= chPlanned && (pMs.pct || 0) >= 80, kind: "ai", doTxt: "▶ Ghostwrite Book (AI)", redoTxt: "↻ Expand / Redo Book (AI)", fn: "runAutopilot('ghostwrite_book')" },
            { label: `Interactive Chapter Editor (${chDrafted}/${chPlanned} chs)`, done: chDrafted > 0, kind: "view", doTxt: "▶ Open Editor", redoTxt: "↻ Edit Chapters", fn: "goView('authoring')" },
            { label: "Multi-Writer Ensemble Merge (This Book)", done: !!pub.has_ensemble, kind: "ai", doTxt: "⚖️ Ensemble Merge (AI)", redoTxt: "⚖️ Redo Ensemble (AI)", fn: "runAutopilot('ensemble_book')" },
          ],
        },
        {
          num: "5", view: "editorial", skillKey: "stage_5_edit",
          title: "Editor Review & Rewrite (This Book)",
          desc: "Run Editor Styles for markup reports, then rewrite/fix open `- [ ]` actions for this book.",
          steps: [
            { label: `Editor Style Reports (${edPopulated}/5 populated)`, done: edPopulated >= 3, kind: "ai", doTxt: "▶ Editor Review Book (AI)", redoTxt: "↻ Redo Editor Review", fn: "goView('editorial')" },
            { label: `Open Editor Actions & Rewrite (${openActions} open)`, done: edPopulated > 0 && openActions === 0, kind: "ai", doTxt: "▶ Fix & Rewrite (AI)", redoTxt: "↻ Re-check Actions", fn: "goView('editorial')" },
          ],
        },
        {
          num: "6", view: "review", skillKey: "stage_6_review",
          title: "Reader Review & Rewrite (This Book)",
          desc: "Simulate the 5 Reader Personas for feedback and /10 scores, then revise chapters as needed.",
          steps: [
            { label: `Reader Style Scores (${rvScored}/5 scored)`, done: rvScored >= 1, kind: "ai", doTxt: "▶ Reader Review Book (AI)", redoTxt: "↻ Redo Reader Reviews", fn: "goView('review')" },
            { label: "Batch Score This Book (All 5 Reader Styles)", done: rvScored >= 3, kind: "ai", doTxt: "👁️ Score Active Book (AI)", redoTxt: "↻ Re-score Book (AI)", fn: "runAutopilot('reader_review_book', 'all')" },
          ],
        },
        {
          num: "7", view: "publish", skillKey: null,
          title: "Media Preparation & Publish (This Book)",
          desc: "Generate cover, chapter artwork, British audiobook MP3s, EPUB/PDF exports, and publish.",
          steps: [
            { label: "Cover, Tease & Chapter Illustrations", done: !!pub.has_cover, kind: "ai", doTxt: "🎨 Visual Pack (Book)", redoTxt: "↻ Redo Visual Pack", fn: "generateVisualPack()" },
            { label: `British Audiobook MP3s (${pub.audio_chapters || 0}/${chDrafted} chs)`, done: chDrafted > 0 && (pub.audio_chapters || 0) >= chDrafted, kind: "proc", doTxt: "🎧 Build Audiobook", redoTxt: "↻ Rebuild Audiobook", fn: "runAutopilot('audiobook_book')" },
            { label: `Publish Book & Export EPUB/PDF (${chPub}/${chPlanned} public)`, done: chPub > 0 && chPub >= chDrafted, kind: "proc", doTxt: "▶ Publish Book", redoTxt: "↻ Republish Book", fn: "goView('publish')" },
          ],
        },
      ],
    },
  ];

  const bookStages = scopeSections.find(sec => sec.scopeKey === "book")?.stages || [];
  let nextStep = null;
  for (const st of bookStages) {
    const todo = st.steps.find(s => !s.done);
    if (todo) { nextStep = { stage: st, step: todo }; break; }
  }

  const allBookDone = !nextStep;
  const masterHtml = `<div class="card" style="padding:14px 16px;border-color:rgba(245,158,11,0.55);background:var(--accent-soft);flex-direction:row;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;">
    <div>
      <div style="font-size:0.74rem;text-transform:uppercase;letter-spacing:0.06em;color:var(--accent);font-weight:700;">🚀 Active Book Only · Full Cycle</div>
      <strong style="font-size:0.95rem;">Plan → Ghostwrite → Editor Review/Rewrite → Reader Review/Rewrite</strong>
    </div>
    <button class="btn ${allBookDone ? '' : 'primary'} sm" onclick="runAutopilot('master_write_book')">${allBookDone ? '↻ MASTER: Redo Active Book (AI)' : '🚀 MASTER: Do Active Book (AI)'}</button>
  </div>`;

  const legendHtml = `<div class="btn-legend">
    <strong>Button Key:</strong>
    <span><span class="legend-dot" style="background:var(--accent);"></span><strong>Amber = AI Task</strong> (calls LLM)</span>
    <span><span class="legend-dot" style="background:#38bdf8;"></span><strong>Blue = System Process</strong> (sync / export / build)</span>
    <span><span class="legend-dot" style="background:var(--surface-2);border:1px solid var(--border-strong);"></span><strong>Dark = View / Redo</strong></span>
  </div>`;

  const nextHtml = nextStep
    ? `<div class="card" style="padding:14px 16px;border-color:rgba(245,158,11,0.45);background:var(--accent-soft);flex-direction:row;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;">
        <div>
          <div style="font-size:0.74rem;text-transform:uppercase;letter-spacing:0.06em;color:var(--accent);font-weight:700;">👉 Next Book Step · Stage ${nextStep.stage.num}</div>
          <strong style="font-size:0.95rem;">${esc(nextStep.step.label)}</strong>
        </div>
        <button class="btn ${nextStep.step.kind === 'ai' ? 'primary' : nextStep.step.kind === 'proc' ? 'proc' : ''} sm" onclick="${nextStep.step.fn}">${esc(nextStep.step.doTxt)}</button>
      </div>`
    : `<div class="card" style="padding:14px 16px;border-color:rgba(16,185,129,0.45);"><strong>✅ All Active Book Stages Complete!</strong></div>`;

  const renderStageCard = (st) => {
    const doneCount = st.steps.filter(s => s.done).length;
    const allDone = doneCount === st.steps.length;
    const badge = allDone
      ? `<span class="pill pub">✅ Done (${doneCount}/${st.steps.length})</span>`
      : doneCount > 0
        ? `<span class="pill" style="color:var(--accent);border-color:var(--accent);">⏳ ${doneCount}/${st.steps.length}</span>`
        : `<span class="pill">⭕ 0/${st.steps.length}</span>`;
    const skCount = st.skillKey ? (workflowStageSkills[st.skillKey] || []).length : 0;
    const skBtn = st.skillKey
      ? `<button class="btn sm" onclick="event.stopPropagation();openSkillsModal('${st.skillKey}')">🧩 ${skCount} skills</button>`
      : "";
    const stepsHtml = st.steps.map(s => {
      const cls = s.done ? "" : (s.kind === "ai" ? "primary" : s.kind === "proc" ? "proc" : "");
      const txt = s.done ? s.redoTxt : s.doTxt;
      return `<div class="substep-row" onclick="event.stopPropagation();">
        <span>${s.done ? "✅" : "⭕"} <strong>${esc(s.label)}</strong></span>
        <button class="btn ${cls} sm" onclick="${s.fn}">${esc(txt)}</button>
      </div>`;
    }).join("");
    return `<div class="stage-card" style="flex-direction:column;align-items:stretch;gap:10px;cursor:default;">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;cursor:pointer;" onclick="goView('${st.view}')">
        <div style="display:flex;align-items:center;gap:12px;min-width:0;flex:1;">
          <div class="stage-num" style="${allDone ? 'background:rgba(16,185,129,0.2);color:var(--green);' : ''}">${allDone ? "✓" : st.num}</div>
          <div class="item-main">
            <div class="item-title">${esc(st.title)}</div>
            <div class="item-sub" style="white-space:normal;">${esc(st.desc)}</div>
          </div>
        </div>
        <div style="display:flex;align-items:center;gap:6px;flex-shrink:0;">
          ${badge}
          ${skBtn}
          <button class="btn sm" onclick="event.stopPropagation();goView('${st.view}')">Open ›</button>
        </div>
      </div>
      <div style="display:flex;flex-direction:column;gap:6px;padding-left:46px;">${stepsHtml}</div>
    </div>`;
  };

  const cardsHtml = scopeSections.map(sec => `
    <div style="display:flex;flex-direction:column;gap:8px;padding:12px 14px;border:1px solid ${sec.scopeColor}55;border-left:4px solid ${sec.scopeColor};border-radius:10px;background:rgba(255,255,255,0.015);">
      <div style="display:flex;flex-direction:column;gap:2px;">
        <span style="font-size:0.7rem;font-weight:700;letter-spacing:0.07em;text-transform:uppercase;color:${sec.scopeColor};">${sec.scopeBadge}</span>
        <strong style="font-size:0.98rem;">${esc(sec.scopeTitle)}</strong>
        <span style="font-size:0.8rem;color:var(--muted);">${esc(sec.scopeSubtitle)}</span>
        ${sec.rollupHtml || ""}
      </div>
      <div style="display:flex;flex-direction:column;gap:8px;">
        ${sec.stages.map(renderStageCard).join("")}
      </div>
    </div>
  `).join("");

  wrap.innerHTML = masterHtml + legendHtml + nextHtml + cardsHtml;
}

async function renderAutopilotChecklist() {
  try {
    const { pillarMap, pub, edPopulated, rvScored, openActions } = await _fetchWorkflowMetrics();
    const pRes = pillarMap.research || {};
    const pChar = pillarMap.characters || {};
    const pStruct = pillarMap.structure || {};
    const pMs = pillarMap.manuscript || {};

    const chPlanned = pub.chapters_total || 0;
    const chDrafted = pub.chapters_drafted || 0;

    const setBadge = (id, stateText, isDone) => {
      const el = document.getElementById(id);
      if (!el) return;
      el.textContent = stateText;
      el.className = isDone ? "pill pub" : "pill";
    };
    const setBtn = (id, isDone, doLabel, redoLabel, activeCls = "primary") => {
      const el = document.getElementById(id);
      if (!el) return;
      el.textContent = isDone ? redoLabel : doLabel;
      el.className = isDone ? "btn sm" : `btn ${activeCls} sm`;
    };

    const s1aDone = (pRes.pct || 0) >= 60;
    const s1bDone = (pChar.pct || 0) >= 85;
    const s2Done = chPlanned >= 8 && (pStruct.pct || 0) >= 70;
    const s3Done = chPlanned > 0 && chDrafted >= chPlanned && (pMs.pct || 0) >= 80;
    const s4EdDone = edPopulated >= 3 && openActions === 0;
    const s4RvDone = rvScored >= 3;
    const masterDone = s1bDone && s2Done && s3Done && s4EdDone && s4RvDone;

    setBadge("ap-badge-1", (s1aDone && s1bDone) ? "✅ Done" : (s1aDone || s1bDone) ? "⏳ In Progress" : "⭕ To Do", s1aDone && s1bDone);
    setBadge("ap-badge-2", s2Done ? `✅ ${chPlanned} Chapters Planned` : "⭕ To Do", s2Done);
    setBadge("ap-badge-3", s3Done ? `✅ ${chDrafted}/${chPlanned} Drafted` : chDrafted > 0 ? `⏳ ${chDrafted}/${chPlanned} Drafted` : "⭕ To Do", s3Done);
    setBadge("ap-badge-4", (s4EdDone && s4RvDone) ? "✅ Done" : (edPopulated > 0 || rvScored > 0) ? `⏳ ${openActions} open actions · ${rvScored}/5 scored` : "⭕ To Do", s4EdDone && s4RvDone);

    setBtn("ap-btn-1a", s1aDone, "⚡ Do Step 1a · Sync Research (Process)", "↻ Redo Step 1a · Sync Research", "proc");
    setBtn("ap-btn-1b", s1bDone, "🤖 Do Step 1b · Harmonise World (AI)", "↻ Redo Step 1b · Harmonise World");
    setBtn("ap-btn-2", s2Done, "🤖 Do Step 2 · AI Plan Chapters", "↻ Redo Step 2 · AI Plan Chapters");
    setBtn("ap-btn-3a", s3Done, "🤖 Do Step 3a · Ghostwrite Book (AI)", "↻ Redo Step 3a · Ghostwrite Book");
    setBtn("ap-btn-3b", s3Done, "⚖️ Do Step 3b · Ensemble Merge (AI)", "↻ Redo Step 3b · Ensemble Merge");
    setBtn("ap-btn-4a", s4EdDone, "🤖 Do Step 4a · AI Editor Review", "↻ Redo Step 4a · AI Editor Review");
    setBtn("ap-btn-4b", s4EdDone, "🩺 Do Step 4b · Ghost Editor Reconcile", "↻ Redo Step 4b · Ghost Editor Reconcile");
    setBtn("ap-btn-4c", s4RvDone, "👁️ Do Step 4c · AI Reader Score", "↻ Redo Step 4c · AI Reader Score");

    const mBtn = document.getElementById("ap-btn-master");
    if (mBtn) {
      mBtn.textContent = masterDone ? "↻ MASTER: Redo Whole Active Book (AI)" : "🚀 MASTER: Do Whole Active Book (AI)";
      mBtn.className = masterDone ? "btn" : "btn primary";
    }
  } catch (e) {
    console.warn("renderAutopilotChecklist:", e);
  }
}

function getActiveSeriesObj() {
  return allSeriesData.find(s => s.series_id === currentSeriesId) || allSeriesData[0] || null;
}

function getSeriesPoolForAuthor(aid) {
  const a = (authorsList || []).find(x => x.id === aid);
  const linked = Array.isArray(a?.linked_series) ? a.linked_series.filter(Boolean) : [];
  if (linked.length && allSeriesData.some(s => linked.includes(s.series_id))) {
    return allSeriesData.filter(s => linked.includes(s.series_id));
  }
  return allSeriesData;
}

function applySeriesTypeUI(seriesObj) {
  const sType = (seriesObj?.series_type || "fiction").toLowerCase();
  const isFiction = sType === "fiction";
  const fictionViews = new Set(["characters", "locations", "relationships", "plotlines", "world"]);
  document.querySelectorAll("[data-view], [data-bnav]").forEach(el => {
    const v = el.dataset.view || el.dataset.bnav || "";
    if (fictionViews.has(v)) {
      el.style.display = isFiction ? "" : "none";
    }
  });
}

function renderSeriesSelectForAuthor() {
  const sSel = document.getElementById("seriesSelect");
  if (!sSel) return;
  const pool = getSeriesPoolForAuthor(currentAuthorId);
  const others = allSeriesData.filter(s => !pool.some(p => p.series_id === s.series_id));
  if (!pool.some(s => s.series_id === currentSeriesId) && pool.length) {
    currentSeriesId = pool[0].series_id;
  } else if (!allSeriesData.some(s => s.series_id === currentSeriesId) && allSeriesData.length) {
    currentSeriesId = allSeriesData[0].series_id;
  }
  const typeBadge = t => t === "blog" ? " [Blog]" : (t === "photography_blog" ? " [Photo Blog]" : (t === "non_fiction" ? " [Non-Fiction]" : ""));
  const opt = s => `<option value="${escAttr(s.series_id)}" ${s.series_id === currentSeriesId ? "selected" : ""}>${esc(s.title)}${typeBadge(s.series_type)}</option>`;
  if (others.length) {
    const a = (authorsList || []).find(x => x.id === currentAuthorId);
    const label = a?.pen_name ? `${a.pen_name}'s Series` : "Linked Series";
    sSel.innerHTML =
      `<optgroup label="${escAttr(label)}">${pool.map(opt).join("")}</optgroup>` +
      `<optgroup label="Other Series">${others.map(opt).join("")}</optgroup>`;
  } else {
    sSel.innerHTML = allSeriesData.map(opt).join("");
  }
  applySeriesTypeUI(getActiveSeriesObj());
}

async function refreshSeriesCatalog() {
  const data = await api("/api/series");
  allSeriesData = data.series || [];
  if (!allSeriesData.some(s => s.series_id === currentSeriesId) && allSeriesData.length) {
    currentSeriesId = allSeriesData[0].series_id;
  }
  renderSeriesSelectForAuthor();

  const activeSeries = getActiveSeriesObj();
  document.getElementById("seriesNameLabel").textContent = activeSeries ? activeSeries.title : "InkForge";

  const books = activeSeries ? (activeSeries.books || []) : [];
  if (!currentBookId || !books.some(b => b.book_id === currentBookId)) {
    currentBookId = books[0]?.book_id || "";
  }
  const bSel = document.getElementById("bookSelect");
  bSel.innerHTML = books.length
    ? books.map(b =>
        `<option value="${escAttr(b.book_id)}" ${b.book_id === currentBookId ? "selected" : ""}>Book ${b.book_number}: ${esc(b.title)}</option>`
      ).join("")
    : `<option value="">(No Books Yet)</option>`;
}

async function onSeriesChange(newSeriesId) {
  currentSeriesId = newSeriesId;
  currentBookId = "";
  currentFilePath = null;
  activeEntityId.characters = null;
  activeEntityId.locations = null;
  activeEntityId.relationships = null;
  activeEntityId.plotlines = null;
  await refreshSeriesCatalog();
  syncSeriesAuthorVoice();
  await loadCustomVoicesIntoSelects();
  await loadWorkflowPlan();
  await reloadActiveView();
  toast("Switched series");
}

async function onBookChange(newBookId) {
  currentBookId = newBookId;
  await reloadActiveView();
}

async function reloadActiveView() {
  if (currentActiveView === "authors") await loadAuthors();
  else if (currentActiveView === "series") await loadSeriesManager();
  else if (currentActiveView === "books") await loadBooksManager();
  else if (currentActiveView === "dashboard") await loadDashboard();
  else if (currentActiveView === "pipeline") renderPipelineView();
  else if (currentActiveView === "idea") loadIdeaDoc(currentIdeaDocType);
  else if (["characters", "locations", "relationships", "plotlines"].includes(currentActiveView)) {
    await loadEntities(currentActiveView);
  } else if (currentActiveView === "authoring") {
    await loadSeries();
  } else if (currentActiveView === "editorial") {
    await loadEditorialChapters();
  } else if (currentActiveView === "review") {
    await loadReviewChapters();
  } else if (currentActiveView === "visuals") {
    await loadBookVisuals();
  } else if (currentActiveView === "research") {
    loadMediaItems(); loadSubstackFeeds();
  } else if (currentActiveView === "publish") {
    loadPublishView();
  }
}

async function loadPublishView() {
  const aSel = document.getElementById("pubAuthorSelect");
  if (aSel) {
    aSel.innerHTML = (authorsList || []).map(a =>
      `<option value="${escAttr(a.id)}" ${a.id === currentAuthorId ? "selected" : ""}>${esc(a.pen_name || a.id)}</option>`
    ).join("");
  }
  const activeAuthor = (authorsList || []).find(a => a.id === currentAuthorId);
  const linked = activeAuthor?.linked_series || [];
  const seriesPool = (linked.length && allSeriesData.some(s => linked.includes(s.series_id)))
    ? allSeriesData.filter(s => linked.includes(s.series_id))
    : allSeriesData;
  const sSel = document.getElementById("pubSeriesSelect");
  if (sSel) {
    if (!seriesPool.some(s => s.series_id === currentSeriesId) && seriesPool.length) {
      await onSeriesChange(seriesPool[0].series_id);
    }
    sSel.innerHTML = seriesPool.map(s =>
      `<option value="${escAttr(s.series_id)}" ${s.series_id === currentSeriesId ? "selected" : ""}>${esc(s.title)}</option>`
    ).join("");
  }
  const activeSeries = getActiveSeriesObj();
  const books = activeSeries ? (activeSeries.books || []) : [];
  const listEl = document.getElementById("pubBooksList");
  if (listEl) {
    listEl.innerHTML = books.map(b => `
      <div class="item-card ${b.book_id === currentBookId ? "active" : ""}" onclick="selectPubBook('${escAttr(b.book_id)}')">
        <div class="item-main">
          <div class="item-title">Book ${b.book_number}: ${esc(b.title)}</div>
          <div class="item-sub">${(b.total_words || 0).toLocaleString()}w · ${(b.chapters || []).length} ch ${b.published ? "· 🌐 Public" : "· Draft"}</div>
        </div>
        <span class="item-chev">›</span>
      </div>
    `).join("") || `<div style="color:var(--muted);padding:10px;">No books in this series yet.</div>`;
  }
  loadSubstackChapterChoices();
  if (typeof loadBookVisuals === "function") loadBookVisuals();
  if (typeof loadGitStatus === "function") loadGitStatus();
}

async function onPubAuthorChange(aid) {
  await onAuthorChange(aid);
  await loadPublishView();
}

async function onPubSeriesChange(sid) {
  await onSeriesChange(sid);
  await loadPublishView();
}

async function selectPubBook(bid) {
  currentBookId = bid;
  const bSel = document.getElementById("bookSelect");
  if (bSel) bSel.value = bid;
  document.querySelectorAll("#pubBooksList .item-card").forEach(el => {
    el.classList.toggle("active", el.getAttribute("onclick")?.includes(`'${bid}'`));
  });
  loadSubstackChapterChoices();
  if (typeof loadBookVisuals === "function") loadBookVisuals();
  mobileShowDetail();
}

async function loadSeriesManager() {
  await refreshSeriesCatalog();
  const listEl = document.getElementById("seriesMgrList");
  if (listEl) {
    listEl.innerHTML = (allSeriesData || []).map(s => `
      <div class="item-card ${s.series_id === currentSeriesId ? "active" : ""}" onclick="selectSeriesManager('${escAttr(s.series_id)}')">
        <div class="item-main">
          <div class="item-title">${esc(s.title)}</div>
          <div class="item-sub">${(s.books || []).length} books · ${esc(s.genre || "Fiction")}</div>
        </div>
        <span class="item-chev">›</span>
      </div>
    `).join("") || `<div style="color:var(--muted);padding:10px;">Click + Series to create a series.</div>`;
  }
  if (currentSeriesId) await selectSeriesManager(currentSeriesId);
}

async function selectSeriesManager(sid) {
  if (sid !== currentSeriesId) {
    currentSeriesId = sid;
    currentBookId = "";
    await refreshSeriesCatalog();
    syncSeriesAuthorVoice();
  }
  document.querySelectorAll("#seriesMgrList .item-card").forEach(el => {
    el.classList.toggle("active", el.getAttribute("onclick")?.includes(`'${sid}'`));
  });
  const d = await api(`/api/series/${encodeURIComponent(sid)}`);
  document.getElementById("seriesDetailHeading").textContent = d.title || sid;
  document.getElementById("seriesTitleInput").value = d.title || "";
  document.getElementById("seriesGenreInput").value = d.genre || "";
  document.getElementById("seriesStatusInput").value = d.status || "active";
  document.getElementById("seriesSettingInput").value = d.setting || "";
  document.getElementById("seriesBibleBody").value = d.bible_body || "";
  mobileShowDetail();
}

async function saveSeriesDetail() {
  if (!currentSeriesId) return;
  await api(`/api/series/${encodeURIComponent(currentSeriesId)}`, {
    method: "PATCH",
    body: JSON.stringify({
      title: document.getElementById("seriesTitleInput").value.trim(),
      genre: document.getElementById("seriesGenreInput").value.trim(),
      status: document.getElementById("seriesStatusInput").value.trim(),
      setting: document.getElementById("seriesSettingInput").value.trim(),
      bible_body: document.getElementById("seriesBibleBody").value,
    }),
  });
  await refreshSeriesCatalog();
  await loadSeriesManager();
  toast("Saved Series!");
}

async function deleteSeriesDetail() {
  if (!currentSeriesId) return;
  if (!confirm(`Move series '${currentSeriesId}' safely to .trash?`)) return;
  await api(`/api/series/${encodeURIComponent(currentSeriesId)}`, { method: "DELETE" });
  currentSeriesId = "";
  currentBookId = "";
  await refreshSeriesCatalog();
  await loadSeriesManager();
  toast("Series moved to .trash");
}

async function loadBooksManager() {
  await refreshSeriesCatalog();
  const s = getActiveSeriesObj();
  const books = s ? (s.books || []) : [];
  const listEl = document.getElementById("booksMgrList");
  if (listEl) {
    listEl.innerHTML = books.map(b => `
      <div class="item-card ${b.book_id === currentBookId ? "active" : ""}" onclick="selectBookManager('${escAttr(b.book_id)}')">
        <div class="item-main">
          <div class="item-title">Book ${b.book_number}: ${esc(b.title)}</div>
          <div class="item-sub">${(b.total_words || 0).toLocaleString()}w · ${(b.chapters || []).length} ch ${b.published ? "· 🌐 Public" : ""}</div>
        </div>
        <span class="item-chev">›</span>
      </div>
    `).join("") || `<div style="color:var(--muted);padding:10px;">Click + Book to add a book.</div>`;
  }
  if (currentBookId) await selectBookManager(currentBookId);
}

async function selectBookManager(bid) {
  currentBookId = bid;
  const bSel = document.getElementById("bookSelect");
  if (bSel) bSel.value = bid;
  document.querySelectorAll("#booksMgrList .item-card").forEach(el => {
    el.classList.toggle("active", el.getAttribute("onclick")?.includes(`'${bid}'`));
  });
  const d = await api(`/api/books/${encodeURIComponent(currentSeriesId)}/${encodeURIComponent(bid)}`);
  const m = d.meta || {};
  document.getElementById("bookDetailHeading").textContent = `Book ${m.book_number || 1}: ${m.title || bid}`;
  document.getElementById("bookNumInput").value = m.book_number || 1;
  document.getElementById("bookTitleInput").value = m.title || "";
  document.getElementById("bookTargetWordsInput").value = m.target_words || 85000;
  document.getElementById("bookStatusInput").value = m.status || "draft";
  document.getElementById("bookPublishedInput").checked = !!m.published;
  document.getElementById("bookAdultInput").checked = m.adult_content !== false;
  document.getElementById("bookJacketTeaseInput").value = m.jacket_tease || "";
  document.getElementById("bookBlurbInput").value = m.blurb || "";
  document.getElementById("bookOutlineBody").value = d.outline || "";
  mobileShowDetail();
}

async function saveBookDetail() {
  if (!currentSeriesId || !currentBookId) return;
  await api(`/api/books/${encodeURIComponent(currentSeriesId)}/${encodeURIComponent(currentBookId)}`, {
    method: "PATCH",
    body: JSON.stringify({
      book_number: parseInt(document.getElementById("bookNumInput").value || "1", 10),
      title: document.getElementById("bookTitleInput").value.trim(),
      target_words: parseInt(document.getElementById("bookTargetWordsInput").value || "85000", 10),
      status: document.getElementById("bookStatusInput").value.trim(),
      published: document.getElementById("bookPublishedInput").checked,
      adult_content: document.getElementById("bookAdultInput").checked,
      jacket_tease: document.getElementById("bookJacketTeaseInput").value.trim(),
      blurb: document.getElementById("bookBlurbInput").value.trim(),
      outline: document.getElementById("bookOutlineBody").value,
    }),
  });
  await refreshSeriesCatalog();
  await loadBooksManager();
  toast("Saved Book!");
}

async function deleteBookDetail() {
  await promptDeleteBook();
  await loadBooksManager();
}

async function promptNewSeries() {
  const title = prompt("New Book Series Title?", "");
  if (!title || !title.trim()) return;
  const genre = prompt("Genre?", "Psychological Thriller / Noir") || "Fiction";
  const setting = prompt("Primary Setting?", "") || "";
  const res = await api("/api/series", { method: "POST", body: JSON.stringify({ title: title.trim(), genre, setting }) });
  currentSeriesId = res.series_id;
  currentBookId = "";
  await refreshSeriesCatalog();
  await reloadActiveView();
  toast("Created series: " + title.trim());
}

async function promptNewBook() {
  const activeSeries = getActiveSeriesObj();
  const nextNum = activeSeries ? (activeSeries.books.length + 1) : 1;
  const title = prompt(`Book ${nextNum} Title?`, "");
  if (!title || !title.trim()) return;
  const res = await api("/api/books", {
    method: "POST",
    body: JSON.stringify({ series_id: currentSeriesId, book_number: nextNum, title: title.trim() }),
  });
  currentBookId = res.book_id;
  await refreshSeriesCatalog();
  await reloadActiveView();
  toast(`Created Book ${nextNum}: ${title.trim()}`);
}

// ---------------------------------------------------------------------------
// Structured Story World Entities (Characters, Nested Locations, Relationships, Plotlines)
// ---------------------------------------------------------------------------
async function loadEntities(kind) {
  const data = await api(`/api/entities/${kind}?series_id=${encodeURIComponent(currentSeriesId)}`);
  entityStore[kind] = data.items || [];
  renderEntityList(kind);
  if (!activeEntityId[kind] && entityStore[kind].length) {
    selectEntity(kind, entityStore[kind][0].id, false);
  } else if (activeEntityId[kind]) {
    const found = entityStore[kind].find(i => i.id === activeEntityId[kind]);
    if (found) renderEntityDetail(kind, found);
    else if (entityStore[kind].length) selectEntity(kind, entityStore[kind][0].id, false);
    else renderEntityDetail(kind, null);
  } else {
    renderEntityDetail(kind, null);
  }
}

function renderEntityList(kind) {
  const wrap = document.getElementById("list-" + kind);
  const items = entityStore[kind];
  if (!items.length) {
    wrap.innerHTML = `<div style="padding:14px;color:var(--muted);font-size:0.84rem;">No entries yet. Click + Add.</div>`;
    return;
  }

  if (kind === "locations") {
    // Render nested tree (locations inside locations!)
    const byParent = {};
    for (const it of items) {
      const p = it.meta.parent_id || "";
      (byParent[p] = byParent[p] || []).push(it);
    }
    const html = [];
    function walk(parentId, depth) {
      for (const it of (byParent[parentId] || [])) {
        const active = it.id === activeEntityId.locations ? "active" : "";
        const indent = depth * 18;
        const prefix = depth > 0 ? "↳ " : "";
        html.push(`<div class="item-card ${active}" style="margin-left:${indent}px;" onclick="selectEntity('locations','${it.id}')">
          <div class="item-main">
            <div class="item-title">${prefix}${esc(it.meta.name || it.id)}</div>
            <div class="item-sub">${esc(it.meta.location_type || "Place")}</div>
          </div>
          <span class="item-chev">›</span>
        </div>`);
        walk(it.id, depth + 1);
      }
    }
    walk("", 0);
    // Catch any orphaned items whose parent was deleted
    const renderedIds = new Set(html.join("").match(/selectEntity\('locations','([^']+)'\)/g)?.map(m => m.split("'")[3]) || []);
    for (const it of items) {
      if (!renderedIds.has(it.id)) {
        html.push(`<div class="item-card ${it.id === activeEntityId.locations ? 'active' : ''}" onclick="selectEntity('locations','${it.id}')">
          <div class="item-title">${esc(it.meta.name || it.id)}</div>
          <div class="item-sub">${esc(it.meta.location_type || "Place")}</div>
        </div>`);
      }
    }
    wrap.innerHTML = html.join("");
    return;
  }

  let visibleItems = items;
  if (kind === "plotlines" && currentBookId) {
    visibleItems = items.filter(it => {
      const bStr = String(it.meta.books || "");
      return !bStr.trim() || bStr.includes(currentBookId);
    });
  }
  if (kind === "relationships") {
    const q = (document.getElementById("relListFilter")?.value || "").trim().toLowerCase();
    if (q) {
      visibleItems = items.filter(it => {
        const m = it.meta || {};
        const fType = m.from_type || "character";
        const tType = m.to_type || "character";
        const fId = m.from_id || m.character_a || "";
        const tId = m.to_id || m.character_b || "";
        const fLbl = _ontologyNodeLabel(fType, fId);
        const tLbl = _ontologyNodeLabel(tType, tId);
        const hay = `${it.id} ${fType} ${fId} ${fLbl} ${m.relation || ""} ${tType} ${tId} ${tLbl} ${m.public_bond || ""}`.toLowerCase();
        return hay.includes(q);
      });
    }
  }

  wrap.innerHTML = visibleItems.map(it => {
    const active = it.id === activeEntityId[kind] ? "active" : "";
    let title = it.meta.name || it.meta.title || it.id;
    let sub = it.meta.role || it.meta.scope || "";
    if (kind === "relationships") {
      const fType = it.meta.from_type || "character";
      const tType = it.meta.to_type || "character";
      const fId = it.meta.from_id || it.meta.character_a || "?";
      const tId = it.meta.to_id || it.meta.character_b || "?";
      const fLbl = _ontologyNodeLabel(fType, fId);
      const tLbl = _ontologyNodeLabel(tType, tId);
      const rel = it.meta.relation || "linked_to";
      title = `${_typeIcon(fType)} ${fLbl} → ${_typeIcon(tType)} ${tLbl}`;
      sub = `${rel}${it.meta.public_bond ? " · " + it.meta.public_bond : ""}`;
    }
    return `<div class="item-card ${active}" onclick="selectEntity('${kind}','${it.id}')">
      <div class="item-main">
        <div class="item-title">${esc(title)}</div>
        <div class="item-sub">${esc(sub)}</div>
      </div>
      <span class="item-chev">›</span>
    </div>`;
  }).join("");
}

function selectEntity(kind, id, showMobile = true) {
  activeEntityId[kind] = id;
  renderEntityList(kind);
  const item = entityStore[kind].find(i => i.id === id) || null;
  renderEntityDetail(kind, item);
  if (kind === "relationships" && item) {
    const m = item.meta || {};
    const fId = m.from_id || m.character_a || "";
    const fType = m.from_type || "character";
    if (fId) {
      relGraphFocus = { type: fType, id: fId };
      renderRelationshipGraph();
    }
  }
  if (showMobile) mobileShowDetail();
}

function newEntity(kind, defaultParentId = "") {
  activeEntityId[kind] = null;
  renderEntityList(kind);
  const blank = { id: "", meta: {}, body: "" };
  if (kind === "locations") blank.meta.parent_id = defaultParentId;
  if (kind === "plotlines") blank.meta.status = "active";
  renderEntityDetail(kind, blank, true);
  mobileShowDetail();
}

const ENTITY_PAGES = {
  characters: [
    { key: "overview", label: "Overview", type: "overview" },
    { key: "public_face", label: "Public Face", type: "text", field: "public_face" },
    { key: "secret_life", label: "Secret Life & Desires", type: "text", field: "secret_life" },
    { key: "voice", label: "Voice & Mannerisms", type: "text", field: "voice" },
    { key: "arc", label: "Character Arc", type: "text", field: "arc" },
    { key: "body", label: "Backstory & Notes", type: "body" },
  ],
  locations: [
    { key: "overview", label: "Overview & Where", type: "overview" },
    { key: "appearance", label: "Appearance & Inside", type: "text", field: "appearance" },
    { key: "atmosphere", label: "Atmosphere & Sensory", type: "text", field: "atmosphere" },
    { key: "links", label: "Links (People · Plot · Secrets)", type: "location_links" },
    { key: "body", label: "Floor Plans & Notes", type: "body" },
  ],
  relationships: [
    { key: "overview", label: "Overview", type: "overview" },
    { key: "public_bond", label: "Public Bond", type: "text", field: "public_bond" },
    { key: "secret_dynamic", label: "Secret Dynamic", type: "text", field: "secret_dynamic" },
    { key: "power_balance", label: "Power Balance", type: "text", field: "power_balance" },
    { key: "body", label: "Shared History", type: "body" },
  ],
  plotlines: [
    { key: "overview", label: "Overview & Books", type: "overview" },
    { key: "characters", label: "Characters & Places", type: "plot_links" },
    { key: "first_appears", label: "Setup & Escalation", type: "text", field: "first_appears" },
    { key: "payoff", label: "Payoff & Climax", type: "text", field: "payoff" },
    { key: "body", label: "Scene Beats & Notes", type: "body" },
  ],
};

const draftStates = {
  characters: { id: "", meta: {}, body: "", activePage: "overview", editMode: false },
  locations: { id: "", meta: {}, body: "", activePage: "overview", editMode: false },
  relationships: { id: "", meta: {}, body: "", activePage: "overview", editMode: false },
  plotlines: { id: "", meta: {}, body: "", activePage: "overview", editMode: false },
};

function renderMarkdown(md) {
  let src = String(md || "").replace(/\r\n/g, "\n");
  // Hide HTML helper comments in Reading View (still preserved intact in Edit mode & Git!)
  src = src.replace(/<!--[\s\S]*?-->/g, "").trim();
  if (!src) return `<div style="color:var(--muted);font-style:italic;">Nothing written yet. Click <strong>✏️ Edit</strong> to add content.</div>`;

  // Protect fenced code blocks (ASCII floor plans, etc.)
  const blocks = [];
  src = src.replace(/```[a-zA-Z0-9_-]*\n([\s\S]*?)```/g, (_, code) => {
    blocks.push(`<pre><code>${esc(code.replace(/\n$/, ""))}</code></pre>`);
    return `\x00BLOCK${blocks.length - 1}\x00`;
  });

  const inline = (s) => esc(s)
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/\*([^*]+)\*/g, "<em>$1</em>");

  const lines = src.split("\n");
  const out = [];
  let inUl = false, inOl = false, inTable = false;
  const closeLists = () => {
    if (inUl) { out.push("</ul>"); inUl = false; }
    if (inOl) { out.push("</ol>"); inOl = false; }
    if (inTable) { out.push("</tbody></table>"); inTable = false; }
  };

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const trimmed = line.trim();
    if (!trimmed) { closeLists(); continue; }
    if (/^\x00BLOCK(\d+)\x00$/.test(trimmed)) {
      closeLists();
      out.push(blocks[Number(trimmed.match(/\d+/)[0])]);
      continue;
    }
    if (/^---+$/.test(trimmed)) { closeLists(); out.push("<hr/>"); continue; }
    const hm = trimmed.match(/^(#{1,4})\s+(.+)$/);
    if (hm) { closeLists(); out.push(`<h${hm[1].length}>${inline(hm[2])}</h${hm[1].length}>`); continue; }
    if (trimmed.startsWith("|") && trimmed.endsWith("|")) {
      const cells = trimmed.slice(1, -1).split("|").map(c => c.trim());
      if (cells.every(c => /^:?-{2,}:?$/.test(c))) continue;
      if (!inTable) {
        closeLists();
        inTable = true;
        out.push(`<table><thead><tr>${cells.map(c => `<th>${inline(c)}</th>`).join("")}</tr></thead><tbody>`);
      } else {
        out.push(`<tr>${cells.map(c => `<td>${inline(c)}</td>`).join("")}</tr>`);
      }
      continue;
    }
    const ulm = trimmed.match(/^[-*]\s+(.+)$/);
    if (ulm) {
      if (inOl) { out.push("</ol>"); inOl = false; }
      if (inTable) { out.push("</tbody></table>"); inTable = false; }
      if (!inUl) { out.push("<ul>"); inUl = true; }
      out.push(`<li>${inline(ulm[1])}</li>`);
      continue;
    }
    const olm = trimmed.match(/^\d+\.\s+(.+)$/);
    if (olm) {
      if (inUl) { out.push("</ul>"); inUl = false; }
      if (inTable) { out.push("</tbody></table>"); inTable = false; }
      if (!inOl) { out.push("<ol>"); inOl = true; }
      out.push(`<li>${inline(olm[1])}</li>`);
      continue;
    }
    closeLists();
    out.push(`<p>${inline(trimmed)}</p>`);
  }
  closeLists();
  return out.join("\n");
}

function toggleEntityEditMode(kind, wantEdit) {
  if (draftStates[kind].editMode && !wantEdit) {
    captureCurrentPageInput(kind);
  }
  draftStates[kind].editMode = !!wantEdit;
  paintEntityPage(kind, !draftStates[kind].id);
}

function renderEntityDetail(kind, item, isNew = false) {
  const container = document.getElementById("detail-" + kind);
  if (!item) {
    container.innerHTML = `<div style="color:var(--muted);padding:40px 0;">Select an item on the left or click <strong>+ Add</strong>.</div>`;
    return;
  }
  const st = draftStates[kind];
  st.id = item.id || "";
  st.meta = { ...(item.meta || {}) };
  st.body = item.body || "";
  st.activePage = "overview";
  st.editMode = !!isNew;
  paintEntityPage(kind, isNew);
}

function captureCurrentPageInput(kind) {
  const st = draftStates[kind];
  const container = document.getElementById("detail-" + kind);
  if (!st || !container) return;
  const page = ENTITY_PAGES[kind].find(p => p.key === st.activePage);
  if (!page) return;
  if (page.type === "text") {
    const el = container.querySelector(".big-editor");
    if (el) st.meta[page.field] = el.value;
  } else if (page.type === "body") {
    const el = container.querySelector(".big-editor");
    if (el) st.body = el.value;
  } else if (page.type === "plot_links") {
    const ch = container.querySelector('[data-field="characters"]');
    const loc = container.querySelector('[data-field="locations"]');
    if (ch) st.meta.characters = ch.value;
    if (loc) st.meta.locations = loc.value;
  } else if (page.type === "location_links") {
    ["linked_people", "linked_plotlines", "secrets_here"].forEach(f => {
      const el = container.querySelector(`[data-field="${f}"]`);
      if (el) st.meta[f] = el.value;
    });
  } else if (page.type === "overview") {
    ["name", "age", "role", "voice_tts_id", "parent_id", "location_type", "lighting_kelvin", "where_it_is", "from_type", "from_id", "relation", "to_type", "to_id", "character_a", "character_b", "title", "scope", "status"].forEach(f => {
      const el = container.querySelector(`[data-field="${f}"]`) || container.querySelector(`#f_${f}`);
      if (el) st.meta[f] = el.value.trim();
    });
    if (kind === "plotlines") {
      const chks = container.querySelectorAll(".plot-book-chk");
      if (chks.length) {
        st.meta.books = Array.from(chks).filter(c => c.checked).map(c => c.value).join(", ");
      }
    }
  }
}

function switchEntityPage(kind, pageKey) {
  captureCurrentPageInput(kind);
  draftStates[kind].activePage = pageKey;
  paintEntityPage(kind, !draftStates[kind].id);
}

function paintEntityPage(kind, isNew = false) {
  const container = document.getElementById("detail-" + kind);
  const st = draftStates[kind];
  const m = st.meta;
  const pages = ENTITY_PAGES[kind];
  const curPage = pages.find(p => p.key === st.activePage) || pages[0];
  const heading = isNew
    ? `New ${kind.slice(0, -1)}`
    : (kind === "relationships"
        ? `${_ontologyNodeLabel(m.from_type || "character", m.from_id || m.character_a || "?")} → ${_ontologyNodeLabel(m.to_type || "character", m.to_id || m.character_b || "?")}`
        : (m.name || m.title || `${m.character_a || ""} ↔ ${m.character_b || ""}`));

  const tabsHtml = pages.map(p =>
    `<button class="page-tab ${p.key === curPage.key ? "active" : ""}" onclick="switchEntityPage('${kind}','${p.key}')">${p.label}</button>`
  ).join("");

  let pageHtml = "";
  if (curPage.type === "overview") {
    if (kind === "characters") {
      const charVoices = [
        ["", "Default (Follow Book / Author Narrator)"],
        ...(typeof cachedCustomVoices !== "undefined" ? cachedCustomVoices.map(c => [c.id, `🔒 ${c.label || c.name || c.id}`]) : []),
        ["vv_emma", "VibeVoice Emma (Expressive F)"],
        ["vv_grace", "VibeVoice Grace (Warm F)"],
        ["vv_carter", "VibeVoice Carter (Thriller M)"],
        ["vv_davis", "VibeVoice Davis (Noir M)"],
        ["vv_frank", "VibeVoice Frank (Grounded M)"],
        ["vv_mike", "VibeVoice Mike (Natural M)"],
        ["bf_emma", "Kokoro Emma (British F)"],
        ["bf_isabella", "Kokoro Isabella (British F · Deep)"],
        ["bf_alice", "Kokoro Alice (British F · Literary)"],
        ["bf_lily", "Kokoro Lily (British F · Soft)"],
        ["bm_george", "Kokoro George (British M · Refined)"],
        ["bm_lewis", "Kokoro Lewis (British M · Midlands)"],
        ["bm_daniel", "Kokoro Daniel (British M · Thriller)"],
        ["bm_fable", "Kokoro Fable (British M)"],
        ["af_heart", "Kokoro Heart (American F)"],
        ["af_bella", "Kokoro Bella (American F)"],
        ["af_sarah", "Kokoro Sarah (American F)"],
        ["am_adam", "Kokoro Adam (American M)"],
        ["am_michael", "Kokoro Michael (American M)"],
        ["am_onyx", "Kokoro Onyx (American M · Noir)"],
      ];
      const vOpts = charVoices.map(([id, lbl]) => `<option value="${id}" ${(m.voice_tts_id || "") === id ? "selected" : ""}>${esc(lbl)}</option>`).join("");
      pageHtml = `<div class="form-grid">
        <div class="field full"><label>Character Name</label><input id="f_name" value="${escAttr(m.name)}" /></div>
        <div class="field"><label>Age</label><input id="f_age" value="${escAttr(m.age)}" /></div>
        <div class="field"><label>Role in Series</label><input id="f_role" value="${escAttr(m.role)}" /></div>
        <div class="field full">
          <label>Audiobook Cast Voice (Accent &amp; Gender for Dialogue / POV)</label>
          <div style="display:flex;gap:8px;align-items:center;">
            <select id="charVoiceSelect" data-field="voice_tts_id" style="flex:1;">${vOpts}</select>
            <button class="btn sm" type="button" onclick="auditionCharacterVoice()">🔊 Audition</button>
          </div>
        </div>
      </div>
      <div style="color:var(--muted);font-size:0.86rem;margin-top:8px;">Use the tabs above (<strong>Public Face</strong>, <strong>Secret Life & Desires</strong>, <strong>Voice</strong>, <strong>Arc</strong>, <strong>Backstory</strong>) to write full-page collateral for your AI author.</div>`;
    } else if (kind === "locations") {
      const parentOpts = `<option value="">(Top-Level Location)</option>` +
        entityStore.locations
          .filter(l => l.id !== st.id)
          .map(l => `<option value="${l.id}" ${m.parent_id === l.id ? "selected" : ""}>${esc(l.meta.name || l.id)}</option>`)
          .join("");
      pageHtml = `<div class="form-grid">
        <div class="field full"><label>Location Name</label><input data-field="name" value="${escAttr(m.name)}" /></div>
        <div class="field"><label>Inside Location (Parent)</label><select data-field="parent_id">${parentOpts}</select></div>
        <div class="field"><label>Type (Suburb, Street, Building, Room...)</label><input data-field="location_type" value="${escAttr(m.location_type)}" /></div>
        <div class="field full"><label>Lighting Profile (e.g. 2200K Sodium / 4000K Retail)</label><input data-field="lighting_kelvin" value="${escAttr(m.lighting_kelvin || "")}" /></div>
        <div class="field full"><label>Where It Is & What It's Beside (Geography, Neighbours, Borders)</label><textarea data-field="where_it_is" class="big-editor" style="min-height:110px;" placeholder="Describe where this place sits, what borders it, and how you get there...">${esc(m.where_it_is || "")}</textarea></div>
      </div>
      <div style="color:var(--muted);font-size:0.86rem;margin-top:8px;">Describe the <strong>place itself</strong> in <strong>Appearance & Inside</strong> and <strong>Atmosphere & Sensory</strong>. Keep story connections separate in <strong>Links (People · Plot · Secrets)</strong>.</div>`;
    } else if (kind === "relationships") {
      const typeOpts = (sel) => ["character", "location", "plotline", "secret", "book"]
        .map(t => `<option value="${t}" ${(sel || "character") === t ? "selected" : ""}>${t}</option>`).join("");
      const statusOpts = (sel) => ["active", "potential", "hidden", "broken"]
        .map(t => `<option value="${t}" ${(sel || "active") === t ? "selected" : ""}>${t}</option>`).join("");
      pageHtml = `<div class="form-grid">
        <div class="field"><label>From Type</label><select data-field="from_type">${typeOpts(m.from_type || "character")}</select></div>
        <div class="field"><label>From Item ID (e.g. lewis-gemma)</label><input data-field="from_id" value="${escAttr(m.from_id || m.character_a || "")}" /></div>
        <div class="field"><label>Relation (e.g. lives_at, blackmails, romantic_foil)</label><input data-field="relation" value="${escAttr(m.relation || "linked_to")}" /></div>
        <div class="field"><label>Status</label><select data-field="status">${statusOpts(m.status || "active")}</select></div>
        <div class="field"><label>To Type</label><select data-field="to_type">${typeOpts(m.to_type || "character")}</select></div>
        <div class="field"><label>To Item ID (e.g. bullring, croft-karen)</label><input data-field="to_id" value="${escAttr(m.to_id || m.character_b || "")}" /></div>
      </div>
      <div style="color:var(--muted);font-size:0.86rem;margin-top:8px;">Unified ontology edge: <code>${esc(m.from_type || "character")}:${esc(m.from_id || m.character_a || "?")} → [${esc(m.relation || "linked_to")}] → ${esc(m.to_type || "character")}:${esc(m.to_id || m.character_b || "?")}</code>. Stored as a single Markdown file in GitHub (<code>kb/relationships/</code>).</div>`;
    } else if (kind === "plotlines") {
      const activeSeries = getActiveSeriesObj();
      const sBooks = activeSeries ? (activeSeries.books || []) : [];
      const selectedBooks = new Set(String(m.books || "").split(",").map(s => s.trim()).filter(Boolean));
      const bookChecksHtml = sBooks.length
        ? sBooks.map(b => `<label class="book-check-pill"><input type="checkbox" class="plot-book-chk" value="${escAttr(b.book_id)}" ${selectedBooks.has(b.book_id) ? "checked" : ""} /> Bk ${b.book_number}: ${esc(b.title)}</label>`).join("")
        : `<span style="color:var(--muted);font-size:0.82rem;">No books in this series yet.</span>`;
      pageHtml = `<div class="form-grid">
        <div class="field full"><label>Plotline / Thread Title</label><input id="f_title" value="${escAttr(m.title)}" /></div>
        <div class="field"><label>Scope</label><input id="f_scope" value="${escAttr(m.scope)}" /></div>
        <div class="field"><label>Status</label>
          <select id="f_status">
            <option value="active" ${m.status === "active" ? "selected" : ""}>Active</option>
            <option value="planned" ${m.status === "planned" ? "selected" : ""}>Planned</option>
            <option value="resolved" ${m.status === "resolved" ? "selected" : ""}>Resolved</option>
          </select>
        </div>
        <div class="field full"><label>Vertical Span — Books This Thread Cuts Across</label><div class="book-checks">${bookChecksHtml}</div></div>
      </div>`;
    }
  } else if (curPage.type === "plot_links") {
    pageHtml = `
      <div class="field" style="flex:1;display:flex;flex-direction:column;">
        <label>Horizontal — Characters Involved & Roles in This Thread</label>
        <textarea data-field="characters" class="big-editor" style="min-height:150px;">${esc(m.characters || "")}</textarea>
      </div>
      <div class="field" style="flex:1;display:flex;flex-direction:column;">
        <label>Horizontal — Locations Involved</label>
        <textarea data-field="locations" class="big-editor" style="min-height:150px;">${esc(m.locations || "")}</textarea>
      </div>`;
  } else if (curPage.type === "location_links") {
    pageHtml = `
      <div class="field" style="flex:1;display:flex;flex-direction:column;">
        <label>Linked People (Who lives, works, visits, or meets here)</label>
        <textarea data-field="linked_people" class="big-editor" style="min-height:105px;" placeholder="e.g. Lewis, Gemma; Campbell, Maria; Bennett, Chloe...">${esc(m.linked_people || "")}</textarea>
      </div>
      <div class="field" style="flex:1;display:flex;flex-direction:column;">
        <label>Linked Plotlines & Books (Scenes or arcs set here)</label>
        <textarea data-field="linked_plotlines" class="big-editor" style="min-height:105px;" placeholder="e.g. Book 2 Ch 5 — Gemma's wardrobe metamorphosis...">${esc(m.linked_plotlines || "")}</textarea>
      </div>
      <div class="field" style="flex:1;display:flex;flex-direction:column;">
        <label>Linked Secrets & Leverage (What is hidden or risked here)</label>
        <textarea data-field="secrets_here" class="big-editor" style="min-height:105px;" placeholder="Secrets, leverage, or surveillance vulnerabilities tied to this location...">${esc(m.secrets_here || "")}</textarea>
      </div>`;
  } else {
    const val = curPage.type === "body" ? st.body : (m[curPage.field] || "");
    const showEdit = st.editMode || !String(val || "").trim();
    const defaultElabPrompt = kind === "locations"
      ? `Describe the physical place itself for '${curPage.label}' in clean, natural British English (what it is, what it looks like outside/inside, materials, light, sound, smell). Do NOT force plot hooks or character drama here.`
      : `Deepen '${curPage.label}' with rich, natural British detail and concrete specifics.`;
    const modeToggle = `
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;">
        <span style="font-size:0.78rem;color:var(--muted);">${showEdit ? "Editing raw Markdown (saved to GitHub)" : "Clean Reading View (HTML comments hidden)"}</span>
        <div style="display:flex;gap:4px;">
          <button class="btn sm ${!showEdit ? "primary" : ""}" onclick="toggleEntityEditMode('${kind}', false)">👁️ Read</button>
          <button class="btn sm ${showEdit ? "primary" : ""}" onclick="toggleEntityEditMode('${kind}', true)">✏️ Edit Markdown</button>
        </div>
      </div>`;
    const mainArea = showEdit
      ? `<textarea class="big-editor" placeholder="Write rich ${curPage.label} collateral here...">${esc(val)}</textarea>`
      : `<div class="md-preview">${renderMarkdown(val)}</div>`;
    pageHtml = `
      ${modeToggle}
      ${mainArea}
      <div class="ai-bar">
        <div style="font-size:0.8rem;font-weight:600;color:var(--accent);">✨ AI Elaborate: ${curPage.label}</div>
        <div class="ai-bar-row">
          <input class="elab-prompt" style="flex:1;" value="${escAttr(defaultElabPrompt)}" />
          <button class="btn primary elab-btn" onclick="elaborateCurrentPage('${kind}')">Elaborate</button>
        </div>
      </div>`;
  }

  const addChildBtn = (kind === "locations" && st.id)
    ? `<button class="btn sm" onclick="newEntity('locations', '${st.id}')">+ Inside</button>`
    : "";
  const charTools = (kind === "characters" && st.id)
    ? `<button class="btn sm" onclick="pullSeriesGit()" title="Pull latest edits made directly in GitHub">⬇️ Pull Git</button>
       <button class="btn sm" onclick="elaborateCharacterTabs('${escAttr(st.id)}')" title="Read full Backstory / GitHub Autobiography and richly populate Public Face, Secret Life, Voice & Arc">✨ Elaborate Tabs</button>`
    : "";

  const inlineBacklinks = (curPage.type === "overview" && st.id && ["characters", "locations", "plotlines"].includes(kind))
    ? renderInlineOntologyLinks(kind.slice(0, -1), st.id)
    : "";

  container.innerHTML = `
    <div class="detail-top">
      <h2>${esc(heading)}</h2>
      <div style="display:flex;gap:8px;flex-wrap:wrap;">
        ${addChildBtn}
        ${charTools}
        ${st.id ? `<button class="btn danger sm" onclick="deleteEntity('${kind}','${st.id}')">Delete</button>` : ""}
        <button class="btn primary sm" onclick="saveCurrentEntity('${kind}')">Save</button>
      </div>
    </div>
    <div class="page-tabs">${tabsHtml}</div>
    <div class="section-page">${pageHtml}${inlineBacklinks}</div>
  `;
}

// ---------------------------------------------------------------------------
// Unified Ontology Graph & Typed Relationships Map (World Collateral Page)
// ---------------------------------------------------------------------------
let ontologyGraphCache = null;

function _typeIcon(t) {
  return { character: "👤", location: "📍", plotline: "🧵", secret: "🔐", book: "📘" }[t] || "🔗";
}

function _ontologyNodeLabel(type, id) {
  if (!id) return "?";
  const node = (ontologyGraphCache?.nodes || []).find(n => n.type === type && n.id === id);
  if (node && node.label) return node.label;
  const view = _typeToView(type);
  if (view && entityStore[view]) {
    const ent = entityStore[view].find(e => e.id === id);
    if (ent) return ent.meta?.name || ent.meta?.title || id;
  }
  return id;
}

function _typeToView(t) {
  return { character: "characters", location: "locations", plotline: "plotlines" }[t] || null;
}

async function openOntologyNode(type, id) {
  const view = _typeToView(type);
  if (!view) return toast(`${type}:${id} lives in kb/relationships/ or books/`);
  activeEntityId[view] = id;
  goView(view);
}

async function openRelationshipById(relId) {
  if (currentActiveView === "relationships" && entityStore.relationships?.length) {
    activeEntityId.relationships = relId;
    renderEntityList("relationships");
    const item = entityStore.relationships.find(i => i.id === relId) || null;
    renderEntityDetail("relationships", item);
    renderRelationshipGraph();
    return;
  }
  activeEntityId.relationships = relId;
  goView("relationships");
}

function renderInlineOntologyLinks(nodeType, nodeId) {
  if (!ontologyGraphCache || !ontologyGraphCache.edges) return "";
  const matches = ontologyGraphCache.edges.filter(e =>
    (e.from_type === nodeType && e.from_id === nodeId) ||
    (e.to_type === nodeType && e.to_id === nodeId)
  );
  if (!matches.length) {
    return `<div style="margin-top:14px;padding:10px;border:1px dashed var(--border);border-radius:8px;font-size:0.82rem;color:var(--muted);">
      No typed ontology links yet for <code>${esc(nodeType)}:${esc(nodeId)}</code>. Add links on <strong>2 · World & Collateral</strong> or in <strong>Relationships</strong>.
    </div>`;
  }
  return `<div style="margin-top:14px;padding:12px;border:1px solid var(--border);border-radius:8px;display:flex;flex-direction:column;gap:6px;">
    <strong style="font-size:0.84rem;">🔗 Linked Ontology Pages (${matches.length})</strong>
    ${matches.map(e => `
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;font-size:0.8rem;padding:4px 0;border-bottom:1px solid rgba(255,255,255,0.05);">
        <span>
          <a href="#" onclick="openOntologyNode('${escAttr(e.from_type)}','${escAttr(e.from_id)}');return false;">${_typeIcon(e.from_type)} ${_ontologyNodeLabel(e.from_type, e.from_id)}</a>
          <span class="pill" style="margin:0 4px;">${esc(e.relation)}</span>
          <a href="#" onclick="openOntologyNode('${escAttr(e.to_type)}','${escAttr(e.to_id)}');return false;">${_typeIcon(e.to_type)} ${_ontologyNodeLabel(e.to_type, e.to_id)}</a>
        </span>
        <button class="btn sm" onclick="openRelationshipById('${escAttr(e.id)}')">Edit Link</button>
      </div>
    `).join("")}
  </div>`;
}

async function loadOntologyGraph(silent = false) {
  try {
    ontologyGraphCache = await api(`/api/ontology/graph?series_id=${encodeURIComponent(currentSeriesId)}`);
    if (!silent) renderOntologyGraphPanel();
  } catch (e) {
    console.warn("Ontology graph load failed:", e);
  }
}

function populateOntologySelect(selectId, typeVal) {
  const sel = document.getElementById(selectId);
  if (!sel || !ontologyGraphCache) return;
  const opts = (ontologyGraphCache.nodes || []).filter(n => n.type === typeVal);
  sel.innerHTML = opts.map(n => `<option value="${escAttr(n.id)}">${esc(n.label)} (${esc(n.id)})</option>`).join("");
}

async function triggerAugmentAllLocations() {
  if (!confirm("Augment all thin/incomplete locations to Layer 1 Image-Ready standard?\n\nRuns in background via LiteLLM, preserves existing ASCII floor plans, and auto-pushes to GitHub.")) return;
  const res = await api("/api/locations/augment-all", {
    method: "POST",
    body: JSON.stringify({
      series_id: currentSeriesId,
      model: document.getElementById("aiModel")?.value || "chat-large",
    }),
  });
  toast("Batch Location Augmentation started!");
  openAugmentModal("jobs");
  pollAugmentJob(res.job_id);
}

async function createTypedOntologyLink() {
  const from_type = document.getElementById("ogFromType")?.value || "character";
  const from_id = document.getElementById("ogFromId")?.value || "";
  const relation = (document.getElementById("ogRelation")?.value || "linked_to").trim();
  const to_type = document.getElementById("ogToType")?.value || "location";
  const to_id = document.getElementById("ogToId")?.value || "";
  const status = document.getElementById("ogStatus")?.value || "active";
  if (!from_id || !to_id) return toast("Pick both From and To items");
  const res = await api("/api/entities/relationships", {
    method: "POST",
    body: JSON.stringify({
      series_id: currentSeriesId,
      meta: { from_type, from_id, relation, to_type, to_id, status, character_a: from_id, character_b: to_id },
      body: `# ${from_type}:${from_id} -> ${to_type}:${to_id}\n\n- **Relation:** ${relation} (${status})\n`,
    }),
  });
  toast(`Created link page kb/relationships/${res.id}.md & synced to Git!`);
  await loadOntologyGraph();
}

function renderOntologyGraphPanel(filterType = "all") {
  const wrap = document.getElementById("ontologyGraphPanel");
  if (!wrap || !ontologyGraphCache) return;
  const c = ontologyGraphCache.counts || {};
  const sh = ontologyGraphCache.shadow || {};
  const edges = (ontologyGraphCache.edges || []).filter(e =>
    filterType === "all" || e.from_type === filterType || e.to_type === filterType
  );
  wrap.innerHTML = `
    <div class="card" style="padding:16px;gap:12px;">
      <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
        <div>
          <h3 style="margin:0;">🗺️ Three-Layer World Ontology Map & Typed Relationships</h3>
          <div style="font-size:0.8rem;color:var(--muted);"><strong>Layer 1</strong> (Pure Facts) ← drawn on by <strong>Layer 2</strong> (Story · Plots · Secrets) ← grounded by <strong>Shadow Layer</strong> (Research Books & Audiobooks RAG). Every node and link is a single Markdown page in GitHub.</div>
        </div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;">
          <button class="btn primary sm" onclick="triggerAugmentAllLocations()">✨ Augment All Thin Locations</button>
          <button class="btn sm" onclick="loadOntologyGraph()">🔄 Refresh Map</button>
        </div>
      </div>

      <svg viewBox="0 0 860 300" style="width:100%;max-height:310px;background:rgba(255,255,255,0.02);border:1px solid var(--border);border-radius:10px;">
        <defs><marker id="arr" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 1 L 10 5 L 0 9 z" fill="#7c8aa5"/></marker></defs>
        <!-- Layer bands -->
        <rect x="12" y="10" width="836" height="84" rx="10" fill="rgba(192,132,252,0.06)" stroke="rgba(192,132,252,0.35)"/>
        <text x="26" y="28" fill="#d8b4fe" font-size="11" font-weight="700">LAYER 2 — STORY, PLOTS &amp; SECRETS (Draws on Layer 1 via Typed Links)</text>

        <rect x="12" y="110" width="836" height="84" rx="10" fill="rgba(52,211,153,0.06)" stroke="rgba(52,211,153,0.35)"/>
        <text x="26" y="128" fill="#6ee7b7" font-size="11" font-weight="700">LAYER 1 — PURE WORLD KNOWLEDGE &amp; FACTS (Story-Independent, Image-Ready)</text>

        <rect x="12" y="210" width="836" height="78" rx="10" fill="rgba(251,191,36,0.06)" stroke="rgba(251,191,36,0.35)" stroke-dasharray="5,4"/>
        <text x="26" y="228" fill="#fcd34d" font-size="11" font-weight="700">SHADOW LAYER — EXTERNAL RESEARCH CORPUS (pgvector RAG · Books, Audiobooks, Video)</text>

        <!-- Vertical flow arrows -->
        <line x1="210" y1="110" x2="210" y2="94" stroke="#c084fc" stroke-width="1.6" marker-end="url(#arr)"/>
        <line x1="430" y1="110" x2="430" y2="94" stroke="#c084fc" stroke-width="1.6" marker-end="url(#arr)"/>
        <line x1="650" y1="110" x2="650" y2="94" stroke="#c084fc" stroke-width="1.6" marker-end="url(#arr)"/>
        <line x1="280" y1="210" x2="280" y2="194" stroke="#fbbf24" stroke-width="1.6" stroke-dasharray="4,3" marker-end="url(#arr)"/>
        <line x1="580" y1="210" x2="580" y2="194" stroke="#fbbf24" stroke-width="1.6" stroke-dasharray="4,3" marker-end="url(#arr)"/>

        <!-- Layer 2 Nodes -->
        <g style="cursor:pointer" onclick="goView('books')"><rect x="30" y="38" width="180" height="46" rx="8" fill="#1e293b" stroke="#a855f7"/><text x="120" y="58" text-anchor="middle" fill="#f8fafc" font-size="12" font-weight="600">📘 Books &amp; Chapters</text><text x="120" y="74" text-anchor="middle" fill="#d8b4fe" font-size="10">${c.book || 0} books (120 chs)</text></g>
        <g style="cursor:pointer" onclick="goView('plotlines')"><rect x="235" y="38" width="180" height="46" rx="8" fill="#1e293b" stroke="#c084fc"/><text x="325" y="58" text-anchor="middle" fill="#f8fafc" font-size="12" font-weight="600">🧵 Plotlines</text><text x="325" y="74" text-anchor="middle" fill="#d8b4fe" font-size="10">${c.plotline || 0} pages</text></g>
        <g><rect x="440" y="38" width="180" height="46" rx="8" fill="#1e293b" stroke="#f59e0b"/><text x="530" y="58" text-anchor="middle" fill="#f8fafc" font-size="12" font-weight="600">🔐 Secrets Matrix</text><text x="530" y="74" text-anchor="middle" fill="#fcd34d" font-size="10">${c.secret || 0} secrets (SEC-01..10)</text></g>
        <g style="cursor:pointer" onclick="goView('relationships')"><rect x="645" y="38" width="185" height="46" rx="8" fill="#1e293b" stroke="#f472b6"/><text x="737" y="58" text-anchor="middle" fill="#f8fafc" font-size="12" font-weight="600">🔗 Typed Links</text><text x="737" y="74" text-anchor="middle" fill="#f9a8d4" font-size="10">${c.relationship || 0} single-page edges</text></g>

        <!-- Layer 1 Nodes -->
        <g style="cursor:pointer" onclick="goView('characters')"><rect x="30" y="138" width="245" height="46" rx="8" fill="#1e293b" stroke="#60a5fa"/><text x="152" y="158" text-anchor="middle" fill="#f8fafc" font-size="12" font-weight="600">👤 People (Surname, First)</text><text x="152" y="174" text-anchor="middle" fill="#93c5fd" font-size="10">${c.character || 0} dossiers · GitHub-ready</text></g>
        <g style="cursor:pointer" onclick="goView('locations')"><rect x="305" y="138" width="250" height="46" rx="8" fill="#1e293b" stroke="#34d399"/><text x="430" y="158" text-anchor="middle" fill="#f8fafc" font-size="12" font-weight="600">📍 Places (Nested Folders)</text><text x="430" y="174" text-anchor="middle" fill="#6ee7b7" font-size="10">${c.location || 0} places · image-ready</text></g>
        <g style="cursor:pointer" onclick="goView('idea')"><rect x="585" y="138" width="245" height="46" rx="8" fill="#1e293b" stroke="#38bdf8"/><text x="707" y="158" text-anchor="middle" fill="#f8fafc" font-size="12" font-weight="600">⚖️ World &amp; Statutory Rules</text><text x="707" y="174" text-anchor="middle" fill="#7dd3fc" font-size="10">UK law, NHS CQC, Spatial Atlas</text></g>

        <!-- Shadow Layer Node -->
        <g style="cursor:pointer" onclick="goView('research')"><rect x="30" y="236" width="800" height="42" rx="8" fill="#1e293b" stroke="#fbbf24" stroke-dasharray="4,3"/><text x="430" y="254" text-anchor="middle" fill="#fef3c7" font-size="12" font-weight="600">📚 /srv/media &amp; Substack Research Corpus → pgvector Semantic RAG</text><text x="430" y="270" text-anchor="middle" fill="#fcd34d" font-size="10">${(sh.media_ready || 0).toLocaleString()} ready items (${(sh.media_queued || 0).toLocaleString()} queued) · ${(sh.vectors || 0).toLocaleString()} embedded vectors feeding Ghostwriter &amp; {{RAG: query}}</text></g>
      </svg>

      <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;padding:10px;background:rgba(255,255,255,0.03);border-radius:8px;">
        <strong style="font-size:0.8rem;">+ New Typed Link:</strong>
        <select id="ogFromType" onchange="populateOntologySelect('ogFromId', this.value)" style="width:auto;">
          <option value="character">character</option><option value="location">location</option><option value="plotline">plotline</option><option value="secret">secret</option><option value="book">book</option>
        </select>
        <select id="ogFromId" style="max-width:190px;"></select>
        <input id="ogRelation" placeholder="relation (e.g. lives_at, shops_at)" value="linked_to" style="width:155px;" />
        <select id="ogToType" onchange="populateOntologySelect('ogToId', this.value)" style="width:auto;">
          <option value="location">location</option><option value="character">character</option><option value="plotline">plotline</option><option value="secret">secret</option><option value="book">book</option>
        </select>
        <select id="ogToId" style="max-width:190px;"></select>
        <select id="ogStatus" style="width:auto;"><option value="active">active</option><option value="potential">potential</option><option value="hidden">hidden</option></select>
        <button class="btn primary sm" onclick="createTypedOntologyLink()">+ Create Link Page</button>
      </div>

      <div style="display:flex;gap:6px;flex-wrap:wrap;">
        ${["all", "character", "location", "plotline", "secret", "book"].map(t =>
          `<button class="btn sm ${filterType === t ? "primary" : ""}" onclick="renderOntologyGraphPanel('${t}')">${t === "all" ? "All Links (" + (ontologyGraphCache.edges?.length || 0) + ")" : _typeIcon(t) + " " + t}</button>`
        ).join("")}
      </div>

      <div style="display:flex;flex-direction:column;gap:5px;max-height:320px;overflow-y:auto;">
        ${edges.map(e => `
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;padding:7px 10px;border:1px solid var(--border);border-radius:6px;font-size:0.8rem;">
            <span>
              <a href="#" onclick="openOntologyNode('${escAttr(e.from_type)}','${escAttr(e.from_id)}');return false;">${_typeIcon(e.from_type)} <strong>${esc(e.from_type)}:${esc(e.from_id)}</strong></a>
              <span class="pill" style="margin:0 6px;">— ${esc(e.relation)} →</span>
              <a href="#" onclick="openOntologyNode('${escAttr(e.to_type)}','${escAttr(e.to_id)}');return false;">${_typeIcon(e.to_type)} <strong>${esc(e.to_type)}:${esc(e.to_id)}</strong></a>
              <span class="pill" style="margin-left:6px;opacity:0.75;">${esc(e.status)}</span>
            </span>
            <button class="btn sm" onclick="openRelationshipById('${escAttr(e.id)}')">📄 Edit Page</button>
          </div>
        `).join("") || `<div style="color:var(--muted);font-size:0.82rem;padding:8px;">No links matching this filter.</div>`}
      </div>
    </div>
  `;
  populateOntologySelect("ogFromId", "character");
  populateOntologySelect("ogToId", "location");
}

function openOntologyHelp() {
  const modal = document.getElementById("ontologyHelpModal");
  if (modal) modal.classList.add("open");
  loadOntologyGraph(false);
}

function closeOntologyHelp() {
  const modal = document.getElementById("ontologyHelpModal");
  if (modal) modal.classList.remove("open");
}

let relGraphFocus = { type: "", id: "" };

const _NODE_COLORS = {
  character: { stroke: "#60a5fa", fill: "rgba(96,165,250,0.14)", text: "#bfdbfe" },
  location: { stroke: "#34d399", fill: "rgba(52,211,153,0.14)", text: "#a7f3d0" },
  plotline: { stroke: "#c084fc", fill: "rgba(192,132,252,0.14)", text: "#e9d5ff" },
  secret: { stroke: "#fbbf24", fill: "rgba(251,191,36,0.14)", text: "#fde68a" },
  book: { stroke: "#f472b6", fill: "rgba(244,114,182,0.14)", text: "#fbcfe8" },
};

function focusRelationshipGraph(type, id) {
  relGraphFocus = { type, id };
  renderRelationshipGraph();
}

function onRelFocusTypeChange(newType) {
  const nodes = (ontologyGraphCache?.nodes || []).filter(n => n.type === newType);
  relGraphFocus = { type: newType, id: nodes[0]?.id || "" };
  renderRelationshipGraph();
}

function onRelFocusIdChange(newId) {
  relGraphFocus.id = newId;
  renderRelationshipGraph();
}

function renderRelationshipGraph() {
  const wrap = document.getElementById("relationshipGraphPanel");
  if (!wrap) return;
  if (!ontologyGraphCache) {
    wrap.innerHTML = `<div class="card" style="padding:14px;color:var(--muted);">Loading relationship network...</div>`;
    return;
  }
  const nodes = ontologyGraphCache.nodes || [];
  const edges = ontologyGraphCache.edges || [];
  const nodeMap = new Map(nodes.map(n => [`${n.type}:${n.id}`, n]));

  // Pick initial focus node if unset or missing
  if (!relGraphFocus.id || !nodeMap.has(`${relGraphFocus.type}:${relGraphFocus.id}`)) {
    const activeRel = (entityStore.relationships || []).find(r => r.id === activeEntityId.relationships);
    if (activeRel && (activeRel.meta?.from_id || activeRel.meta?.character_a)) {
      relGraphFocus = {
        type: activeRel.meta.from_type || "character",
        id: activeRel.meta.from_id || activeRel.meta.character_a,
      };
    } else if (edges.length) {
      relGraphFocus = { type: edges[0].from_type, id: edges[0].from_id };
    } else if (nodes.length) {
      relGraphFocus = { type: nodes[0].type, id: nodes[0].id };
    }
  }

  const fType = relGraphFocus.type || "character";
  const fId = relGraphFocus.id || "";
  const focusKey = `${fType}:${fId}`;
  const focusNode = nodeMap.get(focusKey) || { type: fType, id: fId, label: fId || "Select an item" };
  const fCol = _NODE_COLORS[fType] || _NODE_COLORS.character;

  // Gather connected edges
  const connEdges = edges.filter(e =>
    (e.from_type === fType && e.from_id === fId) ||
    (e.to_type === fType && e.to_id === fId)
  );

  // Group edges by neighbor so multiple edges between the same pair curve cleanly
  const neighborList = [];
  const neighborSeen = new Map();
  for (const e of connEdges) {
    const outgoing = (e.from_type === fType && e.from_id === fId);
    const nType = outgoing ? e.to_type : e.from_type;
    const nId = outgoing ? e.to_id : e.from_id;
    const nKey = `${nType}:${nId}`;
    if (!neighborSeen.has(nKey)) {
      const nObj = nodeMap.get(nKey) || { type: nType, id: nId, label: nId };
      const entry = { key: nKey, node: nObj, edges: [] };
      neighborSeen.set(nKey, entry);
      neighborList.push(entry);
    }
    neighborSeen.get(nKey).edges.push({ edge: e, outgoing });
  }

  // Layout SVG (880 x 400)
  const W = 880, H = 400, CX = 440, CY = 200;
  const totalN = neighborList.length;
  const placedNeighbors = neighborList.map((nb, idx) => {
    const useOuter = totalN > 10 && idx % 2 === 1;
    const rx = useOuter ? 355 : (totalN <= 4 ? 265 : 295);
    const ry = useOuter ? 160 : (totalN <= 4 ? 128 : 138);
    const angle = (-Math.PI / 2) + (2 * Math.PI * idx) / Math.max(totalN, 1);
    return {
      ...nb,
      x: Math.round(CX + rx * Math.cos(angle)),
      y: Math.round(CY + ry * Math.sin(angle)),
    };
  });

  const focusLbl = String(focusNode.label || focusNode.id).slice(0, 32);
  const focusW = Math.max(160, focusLbl.length * 8 + 44);
  const focusHH = 30;
  const _clipBox = (bx, by, hw, hh, px, py, pad = 2) => {
    const ddx = px - bx, ddy = py - by;
    const t = 1 / Math.max(Math.abs(ddx) / (hw + pad), Math.abs(ddy) / (hh + pad), 1e-6);
    return { x: bx + ddx * Math.min(t, 1), y: by + ddy * Math.min(t, 1) };
  };

  const activeRelId = activeEntityId.relationships || "";
  let pathsSvg = "";
  let labelsSvg = "";
  let nodesSvg = "";

  for (const nb of placedNeighbors) {
    const nCol = _NODE_COLORS[nb.node.type] || _NODE_COLORS.character;
    const lbl = String(nb.node.label || nb.node.id).slice(0, 28);
    const boxW = Math.max(124, lbl.length * 7.2 + 34);
    const boxHH = 22;
    const mCount = nb.edges.length;
    nb.edges.forEach((item, eIdx) => {
      const e = item.edge;
      const isActive = e.id === activeRelId;
      const strokeCol = isActive ? "#fbbf24" : (item.outgoing ? "#cbd5e1" : "#94a3b8");
      const strokeW = isActive ? 3.0 : 2.0;
      // Offset curve if multiple edges exist between the same two nodes
      const dx = nb.x - CX, dy = nb.y - CY;
      const dist = Math.hypot(dx, dy) || 1;
      const nx = -dy / dist, ny = dx / dist;
      const curveOffset = mCount === 1 ? 0 : (eIdx - (mCount - 1) / 2) * 38;
      const ctrlX = (CX + nb.x) / 2 + nx * curveOffset;
      const ctrlY = (CY + nb.y) / 2 + ny * curveOffset;

      const src = item.outgoing
        ? { x: CX, y: CY, hw: focusW / 2, hh: focusHH }
        : { x: nb.x, y: nb.y, hw: boxW / 2, hh: boxHH };
      const dst = item.outgoing
        ? { x: nb.x, y: nb.y, hw: boxW / 2, hh: boxHH }
        : { x: CX, y: CY, hw: focusW / 2, hh: focusHH };

      const pStart = _clipBox(src.x, src.y, src.hw, src.hh, ctrlX, ctrlY, 2);
      const pEnd = _clipBox(dst.x, dst.y, dst.hw, dst.hh, ctrlX, ctrlY, 6);

      const pathD = `M ${pStart.x.toFixed(1)} ${pStart.y.toFixed(1)} Q ${ctrlX.toFixed(1)} ${ctrlY.toFixed(1)} ${pEnd.x.toFixed(1)} ${pEnd.y.toFixed(1)}`;
      const markId = isActive ? "relArrGold" : (item.outgoing ? "relArrOut" : "relArrIn");
      pathsSvg += `<path d="${pathD}" fill="none" stroke="${strokeCol}" stroke-width="${strokeW}" ${e.status === "potential" || e.status === "hidden" ? 'stroke-dasharray="5,4"' : ""} marker-end="url(#${markId})" style="cursor:pointer" onclick="openRelationshipById('${escAttr(e.id)}')" />`;

      // Label at quadratic bezier midpoint between the clipped endpoints
      const mx = 0.25 * pStart.x + 0.5 * ctrlX + 0.25 * pEnd.x;
      const my = 0.25 * pStart.y + 0.5 * ctrlY + 0.25 * pEnd.y;
      const relTxt = String(e.relation || "linked_to").slice(0, 22);
      const pillW = Math.max(66, relTxt.length * 6.8 + 16);
      labelsSvg += `
        <g style="cursor:pointer" onclick="openRelationshipById('${escAttr(e.id)}')">
          <rect x="${(mx - pillW / 2).toFixed(1)}" y="${(my - 10).toFixed(1)}" width="${pillW}" height="20" rx="10" fill="${isActive ? "#451a03" : "#0f172a"}" stroke="${isActive ? "#fbbf24" : "#475569"}" stroke-width="1.2" />
          <text x="${mx.toFixed(1)}" y="${(my + 3.5).toFixed(1)}" text-anchor="middle" fill="${isActive ? "#fde68a" : "#e2e8f0"}" font-size="10" font-weight="600">${esc(relTxt)}</text>
        </g>`;
    });

    nodesSvg += `
      <g style="cursor:pointer" onclick="focusRelationshipGraph('${escAttr(nb.node.type)}','${escAttr(nb.node.id)}')" filter="url(#relShadow)">
        <rect x="${(nb.x - boxW / 2).toFixed(1)}" y="${nb.y - 22}" width="${boxW}" height="44" rx="11" fill="#0f172a" stroke="${nCol.stroke}" stroke-width="1.8" />
        <rect x="${(nb.x - boxW / 2).toFixed(1)}" y="${nb.y - 22}" width="${boxW}" height="44" rx="11" fill="${nCol.fill}" />
        <text x="${nb.x}" y="${nb.y - 3}" text-anchor="middle" fill="#f8fafc" font-size="12" font-weight="700">${_typeIcon(nb.node.type)} ${esc(lbl)}</text>
        <text x="${nb.x}" y="${nb.y + 13}" text-anchor="middle" fill="${nCol.text}" font-size="9.5">${esc(nb.node.type)} · click to focus</text>
      </g>`;
  }

  const typeOpts = ["character", "location", "plotline", "secret", "book"]
    .map(t => `<option value="${t}" ${fType === t ? "selected" : ""}>${_typeIcon(t)} ${t}</option>`).join("");
  const idOpts = nodes.filter(n => n.type === fType)
    .map(n => `<option value="${escAttr(n.id)}" ${n.id === fId ? "selected" : ""}>${esc(n.label)} (${esc(n.id)})</option>`).join("");

  wrap.innerHTML = `
    <div class="card" style="padding:14px 16px;gap:10px;">
      <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <strong style="font-size:0.95rem;">🕸️ Centered Relationship Network</strong>
          <select onchange="onRelFocusTypeChange(this.value)" style="width:auto;padding:4px 8px;font-size:0.8rem;">${typeOpts}</select>
          <select onchange="onRelFocusIdChange(this.value)" style="max-width:220px;padding:4px 8px;font-size:0.8rem;">${idOpts || `<option value="${escAttr(fId)}">${esc(fId)}</option>`}</select>
          ${_typeToView(fType) && fId ? `<button class="btn sm" onclick="openOntologyNode('${escAttr(fType)}','${escAttr(fId)}')">Open ${esc(fType)} ↗</button>` : ""}
        </div>
        <div style="display:flex;gap:6px;align-items:center;">
          <span style="font-size:0.78rem;color:var(--muted);">Click any node to re-center · Click a line label to edit</span>
          <button class="btn sm" onclick="openOntologyHelp()">🗺️ Ontology Help</button>
        </div>
      </div>

      <svg viewBox="0 0 ${W} ${H}" style="width:100%;max-height:400px;background:radial-gradient(circle at 50% 50%, rgba(56,189,248,0.07), rgba(15,23,42,0.45) 72%);border:1px solid var(--border);border-radius:12px;">
        <defs>
          <radialGradient id="focusGlow" cx="50%" cy="50%" r="50%">
            <stop offset="0%" stop-color="${fCol.stroke}" stop-opacity="0.28"/>
            <stop offset="100%" stop-color="${fCol.stroke}" stop-opacity="0"/>
          </radialGradient>
          <filter id="relShadow" x="-15%" y="-15%" width="130%" height="130%">
            <feDropShadow dx="0" dy="3" stdDeviation="4" flood-color="#000" flood-opacity="0.45"/>
          </filter>
          <marker id="relArrOut" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="8" markerHeight="8" orient="auto-start-reverse">
            <path d="M 0 1 L 10 5 L 0 9 z" fill="#cbd5e1"/>
          </marker>
          <marker id="relArrIn" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="8" markerHeight="8" orient="auto-start-reverse">
            <path d="M 0 1 L 10 5 L 0 9 z" fill="#94a3b8"/>
          </marker>
          <marker id="relArrGold" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
            <path d="M 0 1 L 10 5 L 0 9 z" fill="#fbbf24"/>
          </marker>
        </defs>

        <circle cx="${CX}" cy="${CY}" r="130" fill="url(#focusGlow)" />
        ${pathsSvg}
        ${labelsSvg}
        ${nodesSvg}

        <!-- Center Focus Node -->
        <g filter="url(#relShadow)">
          <rect x="${(CX - focusW / 2).toFixed(1)}" y="${CY - 30}" width="${focusW}" height="60" rx="14" fill="#0f172a" stroke="${fCol.stroke}" stroke-width="2.6" />
          <rect x="${(CX - focusW / 2).toFixed(1)}" y="${CY - 30}" width="${focusW}" height="60" rx="14" fill="${fCol.fill}" />
          <text x="${CX}" y="${CY - 5}" text-anchor="middle" fill="#ffffff" font-size="14" font-weight="700">${_typeIcon(fType)} ${esc(focusLbl)}</text>
          <text x="${CX}" y="${CY + 14}" text-anchor="middle" fill="${fCol.text}" font-size="10.5" font-weight="600">${esc(fType.toUpperCase())} · ${connEdges.length} connection${connEdges.length === 1 ? "" : "s"}</text>
        </g>

        ${!connEdges.length ? `<text x="${CX}" y="${CY + 64}" text-anchor="middle" fill="#94a3b8" font-size="12">No connections yet for ${esc(fType)}:${esc(fId)} — click + Add on the left to link it.</text>` : ""}
      </svg>
    </div>
  `;
}

async function pullSeriesGit() {
  toast("Pulling latest edits from GitHub...");
  const res = await api("/api/git/pull", {
    method: "POST",
    body: JSON.stringify({ series_id: currentSeriesId }),
  });
  toast("Git pulled: " + (res.output || "up to date").slice(0, 80));
  await refreshSeriesCatalog();
  await reloadActiveView();
}

async function elaborateCharacterTabs(slug) {
  toast("Pulling Git & elaborating Public Face, Secret Life, Voice & Arc...");
  const res = await api(`/api/entities/characters/${encodeURIComponent(slug)}/elaborate`, {
    method: "POST",
    body: JSON.stringify({
      series_id: currentSeriesId,
      model: document.getElementById("aiModel")?.value || "smart",
    }),
  });
  toast("All 4 character tabs elaborated & synced to Git!");
  activeEntityId.characters = slug;
  await loadEntities("characters");
}

async function saveCurrentEntity(kind) {
  captureCurrentPageInput(kind);
  const st = draftStates[kind];
  const res = await api(`/api/entities/${kind}`, {
    method: "POST",
    body: JSON.stringify({
      series_id: currentSeriesId,
      id: st.id || null,
      meta: st.meta,
      body: st.body,
    }),
  });
  st.id = res.id;
  activeEntityId[kind] = res.id;
  toast("Saved " + res.id);
  await loadEntities(kind);
}

async function deleteEntity(kind, id) {
  if (!confirm("Delete this entry?")) return;
  await api(`/api/entities/${kind}/${encodeURIComponent(id)}?series_id=${encodeURIComponent(currentSeriesId)}`, { method: "DELETE" });
  activeEntityId[kind] = null;
  toast("Deleted");
  await loadEntities(kind);
}

async function elaborateCurrentPage(kind) {
  captureCurrentPageInput(kind);
  const st = draftStates[kind];
  const container = document.getElementById("detail-" + kind);
  const curPage = ENTITY_PAGES[kind].find(p => p.key === st.activePage);
  const btn = container?.querySelector(".elab-btn");
  if (btn) { btn.disabled = true; btn.textContent = "Writing..."; }
  try {
    const currentSectionText = curPage.type === "body" ? st.body : (st.meta[curPage.field] || "");
    const promptInput = container?.querySelector(".elab-prompt");
    const res = await api("/api/ai/elaborate", {
      method: "POST",
      body: JSON.stringify({
        series_id: currentSeriesId,
        kind,
        meta: st.meta,
        body: st.body,
        section_label: curPage.label,
        section_text: currentSectionText,
        instruction: promptInput ? promptInput.value : "",
        skill_ids: Array.from(selectedSkillIds),
      }),
    });
    const ta = container?.querySelector(".big-editor");
    if (ta) {
      ta.value = (ta.value.trimEnd() + "\n\n" + res.output).trimStart();
      captureCurrentPageInput(kind);
    } else {
      const updated = ((currentSectionText || "").trimEnd() + "\n\n" + res.output).trimStart();
      if (curPage.type === "body") st.body = updated;
      else st.meta[curPage.field] = updated;
      paintEntityPage(kind, !st.id);
    }
    toast("AI elaboration added — tap Save");
  } catch (e) {
    toast("AI error: " + e.message);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "Elaborate"; }
  }
}

// ---------------------------------------------------------------------------
// AI Skills Modal
// ---------------------------------------------------------------------------
async function loadSkills() {
  const data = await api("/api/skills");
  allSkills = data.skills || [];
  document.getElementById("skillCountBadge").textContent = allSkills.length;
  document.getElementById("selectedSkillCount").textContent = selectedSkillIds.size;
}

function openSkillsModal(stageKey = null) {
  editingStageKey = stageKey;
  if (stageKey && workflowStageSkills[stageKey]) {
    selectedSkillIds = new Set(workflowStageSkills[stageKey]);
  }
  document.getElementById("skillsModal").classList.add("open");
  renderSkillsModal();
}
async function closeSkillsModal() {
  document.getElementById("skillsModal").classList.remove("open");
  document.getElementById("selectedSkillCount").textContent = selectedSkillIds.size;
  if (editingStageKey) {
    workflowStageSkills[editingStageKey] = Array.from(selectedSkillIds);
    try {
      await api("/api/workflow/plan", {
        method: "POST",
        body: JSON.stringify({ series_id: currentSeriesId, stage_skills: workflowStageSkills }),
      });
      toast("Saved stage skill plan!");
      if (currentActiveView === "pipeline") renderPipelineView();
    } catch {}
    editingStageKey = null;
  }
}
function toggleCustomSkillForm() {
  const f = document.getElementById("customSkillForm");
  f.style.display = f.style.display === "none" ? "flex" : "none";
}

function renderSkillsModal() {
  const q = (document.getElementById("skillSearch").value || "").toLowerCase().trim();
  const filtered = allSkills.filter(s =>
    !q || s.name.toLowerCase().includes(q) || (s.description || "").toLowerCase().includes(q) || s.source.toLowerCase().includes(q)
  );
  const wrap = document.getElementById("skillsModalList");
  wrap.innerHTML = filtered.map(s => `
    <label style="display:flex;align-items:flex-start;gap:10px;padding:8px 10px;background:var(--bg);border:1px solid var(--border);border-radius:8px;cursor:pointer;">
      <input type="checkbox" ${selectedSkillIds.has(s.id) ? "checked" : ""} onchange="toggleSkill('${s.id.replace(/'/g, "\\'")}', this.checked)" />
      <div style="flex:1;">
        <div style="font-size:0.86rem;font-weight:600;">${esc(s.name)} <span class="pill">${esc(s.source)}</span></div>
        <div style="font-size:0.77rem;color:var(--muted);margin-top:2px;">${esc(s.description || "")}</div>
      </div>
    </label>
  `).join("");
}

function toggleSkill(id, checked) {
  if (checked) selectedSkillIds.add(id);
  else selectedSkillIds.delete(id);
  document.getElementById("selectedSkillCount").textContent = selectedSkillIds.size;
}

async function saveCustomSkill() {
  const name = document.getElementById("skillName").value.trim();
  const description = document.getElementById("skillDesc").value.trim();
  const body = document.getElementById("skillBody").value;
  if (!name) return toast("Enter a skill slug");
  const res = await api("/api/skills/custom", { method: "POST", body: JSON.stringify({ name, description, body }) });
  selectedSkillIds.add(res.id);
  await loadSkills();
  renderSkillsModal();
  toggleCustomSkillForm();
  toast("Saved custom skill: " + name);
}

// ---------------------------------------------------------------------------
// AI Authoring (Manuscript)
// ---------------------------------------------------------------------------
function toggleAIDrawer() {
  document.getElementById("aiDrawer").classList.toggle("hidden");
}

async function loadSeries() {
  await refreshSeriesCatalog();
  const s = getActiveSeriesObj();
  const tree = document.getElementById("bookTree");
  tree.innerHTML = "";
  if (!s) return;

  const visibleBooks = currentBookId
    ? s.books.filter(b => b.book_id === currentBookId)
    : s.books;

  if (!visibleBooks.length) {
    tree.innerHTML = `<div style="padding:14px;color:var(--muted);font-size:0.84rem;">No books in this series yet. Click <strong>+ Book</strong> at the top.</div>`;
    return;
  }

  for (const b of visibleBooks) {
    const bEl = document.createElement("div");
    bEl.className = "item-card" + (`${s.series_id}/${b.book_id}/outline.md` === currentFilePath ? " active" : "");
    bEl.innerHTML = `<div class="item-title">Book ${b.book_number}: ${esc(b.title)}</div>
      <div class="item-sub">${b.total_words.toLocaleString()} words · ${b.published ? "Public" : "Draft"}</div>`;
    bEl.onclick = () => openFile(`${s.series_id}/${b.book_id}/outline.md`, b.book_id);
    tree.appendChild(bEl);

    for (const ch of b.chapters) {
      const chPath = `${s.series_id}/${b.book_id}/chapters/${ch.file}`;
      const cEl = document.createElement("div");
      cEl.className = "item-card" + (chPath === currentFilePath ? " active" : "");
      cEl.style.marginLeft = "14px";
      cEl.innerHTML = `<div class="item-title">Ch ${ch.chapter_number}: ${esc(ch.title)}</div>
        <div class="item-sub">${ch.word_count}w · ${ch.published ? "Public" : "Draft"}</div>`;
      cEl.onclick = () => openFile(chPath, b.book_id);
      tree.appendChild(cEl);
    }
  }
  if (!currentFilePath && visibleBooks[0]) {
    const firstBook = visibleBooks[0];
    const firstPath = firstBook.chapters.length
      ? `${s.series_id}/${firstBook.book_id}/chapters/${firstBook.chapters[0].file}`
      : `${s.series_id}/${firstBook.book_id}/outline.md`;
    openFile(firstPath, firstBook.book_id, false).catch(() => {});
  }
}

async function openFile(path, bookId, showMobile = true) {
  currentFilePath = path;
  if (bookId) currentBookId = bookId;
  const data = await api("/api/files?path=" + encodeURIComponent(path));
  currentMeta = data.meta || {};
  document.getElementById("activeFileLabel").textContent = path.split("/").slice(-2).join(" / ");
  document.getElementById("editorBody").value = data.body || "";
  document.getElementById("metaPov").value = currentMeta.pov || "";
  document.getElementById("metaHeat").value = String(currentMeta.heat_level ?? 1);
  document.getElementById("metaPublished").checked = Boolean(currentMeta.published);
  renderLint(data.lint);
  if (showMobile) mobileShowDetail();
  loadSeries();
}

function renderLint(lint) {
  if (!lint) return;
  document.getElementById("lintSummary").textContent = `Words: ${lint.word_count} · Voice/Slop Score: ${lint.quality_score}/100`;
  document.getElementById("lintDetails").textContent = lint.findings.slice(0, 2).map(f => `${f.match} (${f.note})`).join(" · ");
}

async function saveCurrentFile() {
  if (!currentFilePath) return;
  currentMeta.pov = document.getElementById("metaPov").value;
  currentMeta.heat_level = parseInt(document.getElementById("metaHeat").value, 10);
  currentMeta.published = document.getElementById("metaPublished").checked;
  const res = await api("/api/files", {
    method: "POST",
    body: JSON.stringify({ path: currentFilePath, meta: currentMeta, body: document.getElementById("editorBody").value }),
  });
  renderLint(res.lint);
  toast("Saved");
  loadSeries();
}

async function promptNewChapter() {
  const activeSeries = getActiveSeriesObj();
  const targetBook = currentBookId || (activeSeries && activeSeries.books[0] ? activeSeries.books[0].book_id : "");
  if (!targetBook) return toast("Create a book first (+ Book at top)");
  const num = parseInt(prompt("Chapter number?", "2") || "0", 10);
  if (!num) return;
  const title = prompt("Chapter title?", "New Chapter");
  if (!title) return;
  const res = await api("/api/chapters", {
    method: "POST",
    body: JSON.stringify({ series_id: currentSeriesId, book_id: targetBook, chapter_number: num, title }),
  });
  await loadSeries();
  openFile(res.path, targetBook);
}

async function runAI() {
  const btn = document.getElementById("runAiBtn");
  btn.disabled = true; btn.textContent = "Writing...";
  try {
    const res = await api("/api/ai/run", {
      method: "POST",
      body: JSON.stringify({
        series_id: currentSeriesId,
        mode: document.getElementById("aiMode").value,
        model: document.getElementById("aiModel").value,
        heat_level: parseInt(document.getElementById("metaHeat").value, 10),
        instruction: document.getElementById("aiInstruction").value,
        current_text: document.getElementById("editorBody").value,
        skill_ids: Array.from(selectedSkillIds),
        include_kb: document.getElementById("aiIncludeKb").checked,
        include_research: document.getElementById("aiIncludeResearch").checked,
      }),
    });
    lastAIOutput = res.output;
    document.getElementById("aiOutput").textContent = res.output;
    document.getElementById("aiMeta").textContent = `${res.model_used} · ${res.lint.quality_score}/100`;
  } catch (e) {
    document.getElementById("aiOutput").textContent = "Error: " + e.message;
  } finally {
    btn.disabled = false; btn.textContent = "Generate";
  }
}

let lastEditorSnapshot = null;

async function aiPlanBookChapters() {
  const s = getActiveSeriesObj();
  const targetBook = currentBookId || (s && s.books[0] ? s.books[0].book_id : "");
  if (!targetBook) return toast("Select or create a Book first (+ Book at top)");
  const count = parseInt(prompt("How many chapters should LiteLLM plan & create from this Book Outline?", "12") || "0", 10);
  if (!count || count < 1) return;
  toast(`LiteLLM is planning ${count} chapters... (may take 30–60s)`);
  try {
    const res = await api("/api/ai/plan-chapters", {
      method: "POST",
      body: JSON.stringify({
        series_id: currentSeriesId,
        book_id: targetBook,
        num_chapters: count,
        model: document.getElementById("aiModel")?.value || "smart",
        skill_ids: workflowStageSkills.stage_3_plan || Array.from(selectedSkillIds),
      }),
    });
    toast(`Created ${res.created_count} chapters! (${res.skipped_existing.length} existing kept)`);
    await loadSeries();
  } catch (e) {
    toast("Chapter plan error: " + e.message);
  }
}

async function ghostwriteChapter(action) {
  if (!currentFilePath) return toast("Select a chapter or outline first");
  const btnMap = { paragraphs: "gwParaBtn", full_scene: "gwSceneBtn", beats: "gwBeatsBtn", rewrite_chapter: "gwRewriteBtn" };
  const btn = document.getElementById(btnMap[action]);
  const origLabel = btn ? btn.textContent : "";
  if (btn) { btn.disabled = true; btn.textContent = "Ghostwriting..."; }
  try {
    // Save any unsaved edits first so LiteLLM sees the latest text
    await saveCurrentFile();
    const ed = document.getElementById("editorBody");
    lastEditorSnapshot = ed.value;

    const res = await api("/api/ai/ghostwrite", {
      method: "POST",
      body: JSON.stringify({
        series_id: currentSeriesId,
        chapter_path: currentFilePath,
        action,
        direction: document.getElementById("ghostDirection")?.value || "",
        heat_level: parseInt(document.getElementById("metaHeat")?.value || "1", 10),
        model: document.getElementById("aiModel")?.value || "smart",
        skill_ids: workflowStageSkills.stage_4_author || Array.from(selectedSkillIds),
        include_research: document.getElementById("aiIncludeResearch")?.checked ?? true,
      }),
    });
    if (action === "rewrite_chapter") {
      ed.value = res.prose;
      await saveCurrentFile();
      toast(`LiteLLM (${res.model_used}) rewrote chapter (${res.lint.word_count} words) & saved!`);
    } else {
      ed.value = (ed.value.trimEnd() + "\n\n" + res.prose).trimStart();
      ed.scrollTop = ed.scrollHeight;
      await saveCurrentFile();
      toast(`LiteLLM (${res.model_used}) wrote +${res.lint.word_count} words & saved!`);
    }
  } catch (e) {
    toast("Ghostwriter error: " + e.message);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = origLabel; }
  }
}

async function ensembleMergeChapter() {
  if (!currentFilePath) return toast("Select a chapter first");
  const btn = document.getElementById("gwEnsembleBtn");
  const origLabel = btn ? btn.textContent : "";
  if (btn) { btn.disabled = true; btn.textContent = "⚖️ Queuing..."; }
  try {
    await saveCurrentFile();
    const res = await api("/api/ai/ensemble-job", {
      method: "POST",
      body: JSON.stringify({
        series_id: currentSeriesId,
        chapter_path: currentFilePath,
        direction: document.getElementById("ghostDirection")?.value || "",
        heat_level: parseInt(document.getElementById("metaHeat")?.value || "1", 10),
        skill_ids: workflowStageSkills.stage_4_author || Array.from(selectedSkillIds),
        include_research: document.getElementById("aiIncludeResearch")?.checked ?? true,
      }),
    });
    toast("Multi-model ensemble job queued (no timeout)! Watch live progress in Background Jobs.");
    if (typeof startAutopilotPoll === "function") startAutopilotPoll(res.job_id);
  } catch (e) {
    toast("Ensemble merge error: " + e.message);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = origLabel; }
  }
}

let cachedCustomVoices = [];

async function loadCustomVoicesIntoSelects() {
  try {
    const res = await api("/api/audio/voices");
    const custom = res.custom_voices || [];
    cachedCustomVoices = custom;
    const sel = document.getElementById("ttsVoiceSelect");
    if (sel) {
      let grp = sel.querySelector('optgroup[label="Locked Custom Voices"]');
      if (!grp && custom.length) {
        grp = document.createElement("optgroup");
        grp.label = "Locked Custom Voices";
        sel.prepend(grp);
      }
      if (grp) {
        grp.innerHTML = custom.map(c => `<option value="${escAttr(c.id)}">${esc(c.label)}</option>`).join("");
      }
    }
    const charSel = document.getElementById("charVoiceSelect");
    if (charSel) {
      const curVal = charSel.value;
      let cgrp = charSel.querySelector('optgroup[label="Locked Custom Voices"]');
      if (!cgrp && custom.length) {
        cgrp = document.createElement("optgroup");
        cgrp.label = "Locked Custom Voices";
        charSel.insertBefore(cgrp, charSel.children[1] || null);
      }
      if (cgrp) {
        cgrp.innerHTML = custom.map(c => `<option value="${escAttr(c.id)}">${esc(`🔒 ${c.label || c.name || c.id}`)}</option>`).join("");
        if (curVal) charSel.value = curVal;
      }
    }
    const listEl = document.getElementById("cvSavedList");
    if (listEl) {
      listEl.innerHTML = custom.length ? custom.map(c => `
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;font-size:0.82rem;padding:6px 8px;border:1px solid var(--border);border-radius:6px;">
          <span>🔒 <strong>${esc(c.name || c.id)}</strong> <span style="color:var(--muted);">(${esc(c.source_desc || c.base_voice)})</span></span>
          <span style="display:flex;gap:6px;">
            <button class="btn sm" onclick="new Audio('/api/audio/file/_previews/${escAttr(c.id)}.mp3?t='+Date.now()).play()">🔊</button>
            <button class="btn danger sm" onclick="deleteCustomVoice('${escAttr(c.id)}')">🗑️</button>
          </span>
        </div>
      `).join("") : `<div style="color:var(--muted);font-size:0.8rem;">No custom locked voices yet.</div>`;
    }
  } catch {}
}

function openCustomVoiceModal() {
  document.getElementById("customVoiceModal")?.classList.add("open");
  loadCustomVoicesIntoSelects();
}

function closeCustomVoiceModal() {
  document.getElementById("customVoiceModal")?.classList.remove("open");
}

async function createAndLockCustomVoice() {
  const name = (document.getElementById("cvName")?.value || "").trim();
  if (!name) return toast("Enter a name for the custom voice");
  const btn = document.getElementById("cvSaveBtn");
  if (btn) { btn.disabled = true; btn.textContent = "⏳ Creating..."; }
  try {
    const res = await api("/api/audio/voices/custom", {
      method: "POST",
      body: JSON.stringify({
        name,
        source: document.getElementById("cvSource")?.value || "kokoro",
        base_voice: document.getElementById("cvBaseVoice")?.value || "bm_lewis",
        media_path: document.getElementById("cvMediaPath")?.value || "",
        pitch_semitones: parseFloat(document.getElementById("cvPitch")?.value || "0"),
        speed: parseFloat(document.getElementById("cvSpeed")?.value || "1.0"),
        warmth: document.getElementById("cvWarmth")?.value || "neutral",
      }),
    });
    toast(`Locked custom voice: ${res.voice.label}`);
    await loadCustomVoicesIntoSelects();
    if (res.preview_url) new Audio(res.preview_url + "?t=" + Date.now()).play().catch(() => {});
  } catch (e) {
    toast("Custom voice error: " + e.message);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "🔒 Create & Lock Voice"; }
  }
}

async function deleteCustomVoice(id) {
  await api(`/api/audio/voices/custom/${encodeURIComponent(id)}`, { method: "DELETE" });
  loadCustomVoicesIntoSelects();
}

async function auditionCharacterVoice() {
  const vid = document.getElementById("charVoiceSelect")?.value;
  if (!vid) return toast("Pick a character voice first");
  toast(`Generating audition for ${vid}...`);
  const res = await api("/api/audio/preview", { method: "POST", body: JSON.stringify({ voice: vid }) });
  if (res.url) {
    const a = new Audio(res.url + "?t=" + Date.now());
    a.play().catch(() => toast("Click again to allow audio playback"));
  }
}

async function generateBookIntroAudio() {
  if (!currentBookId) return toast("Select a specific Book first (not All Books)");
  const btn = document.getElementById("gwIntroBtn");
  const orig = btn ? btn.textContent : "";
  const voice = document.getElementById("ttsVoiceSelect")?.value || "vv_emma";
  const soundtrack = document.getElementById("ttsSoundtrackSelect")?.value || "auto";
  if (btn) { btn.disabled = true; btn.textContent = "🎬 Building..."; }
  try {
    const res = await api("/api/audio/book-intro", {
      method: "POST",
      body: JSON.stringify({ series_id: currentSeriesId, book_id: currentBookId, voice, soundtrack, include_tease: true }),
    });
    toast(`Audible Book Intro created (${res.soundtrack})!`);
    const player = document.getElementById("chapterAudioPlayer");
    if (player && res.audio_url) {
      player.src = res.audio_url + "?t=" + Date.now();
      player.style.display = "block";
      player.play().catch(() => {});
    }
  } catch (e) {
    toast("Book Intro error: " + e.message);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = orig; }
  }
}

async function generateChapterAudio() {
  if (!currentFilePath) return toast("Select a chapter first");
  const btn = document.getElementById("gwAudioBtn");
  const origLabel = btn ? btn.textContent : "";
  const voice = document.getElementById("ttsVoiceSelect")?.value || "vv_emma";
  const soundtrack = document.getElementById("ttsSoundtrackSelect")?.value || "auto";
  const cast_mode = !!document.getElementById("ttsCastMode")?.checked;
  if (btn) { btn.disabled = true; btn.textContent = "🎧 Queuing..."; }
  try {
    await saveCurrentFile();
    const res = await api("/api/audio/chapter-job", {
      method: "POST",
      body: JSON.stringify({ series_id: currentSeriesId, chapter_path: currentFilePath, voice, speed: 1.0, soundtrack, cast_mode }),
    });
    const engine = voice.startsWith("vv_") ? "VibeVoice" : "Kokoro";
    toast(`${engine} narration (${voice}${cast_mode ? " + Cast" : ""}) queued! Watch Background Jobs.`);
    if (typeof startAutopilotPoll === "function") startAutopilotPoll(res.job_id);
  } catch (e) {
    toast("Audiobook TTS error: " + e.message);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = origLabel; }
  }
}

async function ghostwriteBatched() {
  if (!currentFilePath) return toast("Select a chapter first");
  const segs = parseInt(prompt("How many sequential segments should LiteLLM ghostwrite? (2–8, ~500 words each)", "4") || "0", 10);
  if (!segs || segs < 2) return;
  const btn = document.getElementById("gwBatchBtn");
  btn.disabled = true; btn.textContent = `Batching ${segs}x...`;
  toast(`Running ${segs}-segment deep ghostwrite via LiteLLM (auto-saves after every segment)...`);
  try {
    await saveCurrentFile();
    const ed = document.getElementById("editorBody");
    lastEditorSnapshot = ed.value;
    const res = await api("/api/ai/ghostwrite-batched", {
      method: "POST",
      body: JSON.stringify({
        series_id: currentSeriesId,
        chapter_path: currentFilePath,
        segments: segs,
        direction: document.getElementById("ghostDirection")?.value || "",
        heat_level: parseInt(document.getElementById("metaHeat")?.value || "1", 10),
        model: document.getElementById("aiModel")?.value || "smart",
        skill_ids: workflowStageSkills.stage_4_author || Array.from(selectedSkillIds),
        include_research: document.getElementById("aiIncludeResearch")?.checked ?? true,
      }),
    });
    ed.value = res.body;
    ed.scrollTop = ed.scrollHeight;
    renderLint(res.lint);
    toast(`Done! ${res.segments_completed} segments (+${res.total_added_words} words) saved.`);
  } catch (e) {
    toast("Batched ghostwrite error: " + e.message);
  } finally {
    btn.disabled = false; btn.textContent = "🔥 Deep Batched (4x)";
  }
}

async function undoLastGhostwrite() {
  if (lastEditorSnapshot === null) return toast("Nothing to undo");
  document.getElementById("editorBody").value = lastEditorSnapshot;
  lastEditorSnapshot = null;
  await saveCurrentFile();
  toast("Reverted last AI addition");
}

function appendAIOutput() {
  if (!lastAIOutput) return;
  const ed = document.getElementById("editorBody");
  ed.value = (ed.value.trimEnd() + "\n\n" + lastAIOutput).trimStart();
  toast("Inserted into chapter");
}

// ---------------------------------------------------------------------------
// External Research — Clean Segmented Hub -> Dedicated Single-Purpose Pages
// ---------------------------------------------------------------------------
let activeMediaItemId = null;
let workerIsPaused = false;
const RESEARCH_PAGES = ["search", "uploads", "sync", "sources", "substack", "queue", "browse", "reader", "substack-posts"];

function openResearchPage(page) {
  const target = (!page || page === "hub") ? "search" : page;
  RESEARCH_PAGES.forEach(p => {
    const el = document.getElementById("r-page-" + p);
    if (el) el.style.display = p === target ? "flex" : "none";
  });
  const navHighlight = target === "browse" ? "sources" : target === "reader" ? "queue" : target === "substack-posts" ? "substack" : target;
  document.querySelectorAll("#researchNavList .item-card").forEach(c => {
    c.classList.toggle("active", c.dataset.rpage === navHighlight);
  });
  if (target === "sync") loadMediaStats();
  if (target === "queue") loadMediaItems();
  if (target === "substack") loadSubstackFeeds();
  if (target === "uploads") loadInlineUploads();
  mobileShowDetail();
}

async function loadInlineUploads() {
  const el = document.getElementById("inlineUploadsList");
  if (!el) return;
  try {
    const data = await api("/api/uploads");
    const items = data.uploads || [];
    el.innerHTML = items.length ? items.map(u => `
      <div class="media-row">
        <div class="media-row-info">
          <div class="media-row-title">${esc(u.title || u.id)}</div>
          <div class="media-row-meta">${(u.words || 0).toLocaleString()} words · ${esc(u.created_at || "")}</div>
        </div>
        <button class="btn sm" onclick="openAugmentModal('library')">Manage</button>
      </div>
    `).join("") : `<div style="color:var(--muted);font-size:0.84rem;">No uploads yet — click + Upload / Paste Text above.</div>`;
  } catch (e) {
    el.innerHTML = `<div style="color:var(--muted);font-size:0.84rem;">Could not load uploads.</div>`;
  }
}

async function loadMediaStats() {
  const s = await api(`/api/media/stats?series_id=${encodeURIComponent(currentSeriesId)}`);
  workerIsPaused = Boolean(s.paused);
  const t = s.totals || {};
  document.getElementById("syncStatsSummary").textContent =
    `Ready: ${t.ready || 0} · Queued: ${t.queued || 0} · Processing: ${t.processing || 0} · Errors: ${t.error || 0}`;
  document.getElementById("syncVectorSummary").textContent =
    `pgvector Embeddings: ${s.embedded_chunks || 0} / ${s.total_chunks || 0} chunks · Worker: ${workerIsPaused ? "PAUSED" : "RUNNING"}`;
  document.getElementById("workerPauseBtn").textContent = workerIsPaused ? "▶ Resume Worker" : "⏸ Pause Worker";
}

async function runLibrarySync(category) {
  toast("Scanning /srv/media for missed files...");
  const res = await api("/api/media/sync", {
    method: "POST",
    body: JSON.stringify({ series_id: currentSeriesId, category, requeue_errors: true }),
  });
  toast(`Added ${res.added} new, requeued ${res.requeued_errors} failed, skipped ${res.skipped_existing} existing`);
  loadMediaStats();
}

async function retryFailedMedia() {
  const res = await api(`/api/media/retry-failed?series_id=${encodeURIComponent(currentSeriesId)}`, { method: "POST" });
  toast(`Requeued ${res.requeued} failed/stuck items`);
  loadMediaStats();
}

async function toggleWorkerPause() {
  await api(`/api/media/worker-pause?paused=${!workerIsPaused}`, { method: "POST" });
  toast(workerIsPaused ? "Worker resumed" : "Worker paused");
  loadMediaStats();
}

function openMediaFolder(path) {
  openResearchPage("browse");
  browseMedia(path);
}

function mediaBackOrSources() {
  if (!currentMediaPath || !currentMediaPath.includes("/")) {
    openResearchPage("sources");
    return;
  }
  const parts = currentMediaPath.split("/");
  parts.pop();
  browseMedia(parts.join("/"));
}

async function browseMedia(path = "") {
  currentMediaPath = path;
  const heading = document.getElementById("mediaFolderHeading");
  if (heading) heading.textContent = "/srv/media/" + path;
  const q = (document.getElementById("mediaFilter")?.value || "");
  const data = await api(`/api/media/browse?path=${encodeURIComponent(path)}&q=${encodeURIComponent(q)}`);
  const wrap = document.getElementById("mediaList");
  if (!data.entries.length) {
    wrap.innerHTML = `<div style="color:var(--muted);padding:16px;font-size:0.88rem;">No supported files or folders here.</div>`;
    return;
  }
  wrap.innerHTML = data.entries.map(e => {
    if (e.is_dir) {
      return `<div class="media-row clickable" onclick="browseMedia('${e.path.replace(/'/g, "\\'")}')">
        <div class="media-row-info"><div class="media-row-title">📁 ${esc(e.name)}</div><div class="media-row-meta">Folder</div></div>
        <span class="item-chev">›</span>
      </div>`;
    }
    const btnText = e.media_type === "book" ? "📖 Extract" : "🎧 Transcribe";
    return `<div class="media-row">
      <div class="media-row-info">
        <div class="media-row-title">${esc(e.name)}</div>
        <div class="media-row-meta"><span class="pill">${e.media_type}</span>${e.size_mb ? `<span>${e.size_mb} MB</span>` : ""}</div>
      </div>
      <button class="btn primary sm" onclick="ingestMedia('${e.path.replace(/'/g, "\\'")}')">${btnText}</button>
    </div>`;
  }).join("");
}

async function ingestMedia(sourcePath) {
  await api("/api/media/ingest", { method: "POST", body: JSON.stringify({ source_path: sourcePath, series_id: currentSeriesId }) });
  toast("Queued for Whisper transcription & embedding!");
  openResearchPage("queue");
}

async function ingestCurrentFolder() {
  if (!currentMediaPath) return toast("Open a subfolder first");
  if (!confirm(`Queue up to 25 files in /srv/media/${currentMediaPath} for transcription & embedding?`)) return;
  const res = await api("/api/media/ingest-folder", {
    method: "POST",
    body: JSON.stringify({ folder_path: currentMediaPath, series_id: currentSeriesId, max_files: 25 }),
  });
  toast(`Queued ${res.queued_count} files!`);
  openResearchPage("queue");
}

async function loadMediaItems() {
  const data = await api("/api/media/items?series_id=" + encodeURIComponent(currentSeriesId));
  const el = document.getElementById("mediaQueue");
  if (!data.items.length) {
    el.innerHTML = `<div class="media-row"><div class="media-row-info"><div class="media-row-title">No items queued yet</div><div class="media-row-meta">Go back to Media Library to transcribe audiobooks, adult movies, or extract books.</div></div></div>`;
    return;
  }
  el.innerHTML = data.items.map(i => {
    const mins = i.duration_seconds ? `${Math.round(i.duration_seconds / 60)} min` : "";
    return `<div class="media-row ${i.status === "ready" ? "clickable" : ""}" ${i.status === "ready" ? `onclick="viewTranscript(${i.id})"` : ""}>
      <div class="media-row-info">
        <div class="media-row-title">${esc(i.title)}</div>
        <div class="media-row-meta">
          <span class="pill">${i.media_type}</span>
          <span class="pill ${i.status === "ready" ? "pub" : ""}">${i.status}</span>
          <span class="pill">${i.embedded_count}/${i.chunk_count} vectors</span>
          ${mins ? `<span>${mins}</span>` : ""}
        </div>
      </div>
      <div style="display:flex;gap:6px;align-items:center;" onclick="event.stopPropagation()">
        ${i.status === "ready" ? `<button class="btn sm" onclick="viewTranscript(${i.id})">Read</button>` : ""}
        <button class="btn danger sm" onclick="deleteMediaItem(${i.id})">✕</button>
      </div>
    </div>`;
  }).join("");
}

async function viewTranscript(itemId) {
  activeMediaItemId = itemId;
  const d = await api(`/api/media/items/${itemId}`);
  document.getElementById("tvTitle").textContent = d.title;
  document.getElementById("tvMeta").textContent = `${d.media_type} · ${d.embedded_count}/${d.chunk_count} pgvector embeddings · ${d.source_path}`;
  document.getElementById("tvBody").textContent = d.full_text || "(No transcript text yet)";
  openResearchPage("reader");
}

async function distillActiveMedia() {
  if (!activeMediaItemId) return;
  const btn = document.getElementById("tvDistillBtn");
  btn.disabled = true; btn.textContent = "Distilling...";
  try {
    const res = await api("/api/media/distill", {
      method: "POST",
      body: JSON.stringify({ item_id: activeMediaItemId, series_id: currentSeriesId }),
    });
    document.getElementById("tvBody").textContent = `=== SAVED TO ${res.path} ===\n\n${res.notes}`;
    toast("Distilled & saved to Research!");
  } catch (e) {
    toast("Distill error: " + e.message);
  } finally {
    btn.disabled = false; btn.textContent = "🧠 Distill";
  }
}

async function deleteMediaItem(itemId) {
  if (!confirm("Remove this item and its embeddings?")) return;
  await api(`/api/media/items/${itemId}`, { method: "DELETE" });
  loadMediaItems();
}

async function searchResearch() {
  const q = document.getElementById("ragQuery").value.trim();
  if (!q) return;
  const box = document.getElementById("ragResults");
  box.innerHTML = `<div style="color:var(--muted);padding:12px;">🔎 Searching vector index for "${esc(q)}"...</div>`;
  try {
    const data = await api(`/api/research/search?q=${encodeURIComponent(q)}&series_id=${encodeURIComponent(currentSeriesId)}`);
    if (!data.hits || !data.hits.length) {
      box.innerHTML = `<div style="color:var(--muted);padding:12px;">No matching vector excerpts found yet.</div>`;
      return;
    }
    box.innerHTML = data.hits.map(h => `
      <div class="card">
        <div class="media-row-meta"><strong style="color:var(--text);">${esc(h.title)}</strong> <span class="pill">${h.media_type}</span> <span class="pill pub">${Math.round(h.score * 100)}% match</span></div>
        <div style="font-size:0.88rem;line-height:1.65;color:var(--text);white-space:pre-wrap;">${esc(h.content)}</div>
      </div>
    `).join("");
  } catch (e) {
    box.innerHTML = `<div style="color:#f87171;padding:12px;">Vector search error: ${esc(e.message || e)}</div>`;
  }
}

// ---------------------------------------------------------------------------
// Publish & Private GitHub
// ---------------------------------------------------------------------------
async function rebuildPublic() {
  const res = await api("/api/publish/rebuild", { method: "POST" });
  document.getElementById("publishSummary").textContent = JSON.stringify(res.catalog, null, 2);
  toast("Public reader & EPUBs updated!");
}

async function loadBookVisuals() {
  try {
    await _populateChapterSelect("imgChapterSelect");
    const data = await api(`/api/images/list?series_id=${encodeURIComponent(currentSeriesId)}&book_id=${encodeURIComponent(currentBookId || "")}`);
    const teaseEl = document.getElementById("jacketTeaseInput");
    const blurbRo = document.getElementById("jacketBlurbReadonly");
    if (teaseEl) teaseEl.value = data.jacket_tease || "";
    if (blurbRo) blurbRo.textContent = data.blurb || "(No synopsis in outline.md yet)";

    const covBox = document.getElementById("coverPreviewBox");
    if (covBox) {
      covBox.innerHTML = data.cover
        ? `<img src="/api/images/file?path=${encodeURIComponent(data.cover)}&t=${Date.now()}" style="width:180px;height:270px;object-fit:cover;border-radius:10px;box-shadow:0 8px 24px rgba(0,0,0,0.45);" />`
        : `<div style="width:180px;height:270px;border-radius:10px;border:1px dashed var(--border-strong);display:flex;align-items:center;justify-content:center;color:var(--muted);font-size:0.8rem;">No Cover Yet</div>`;
    }

    const gal = document.getElementById("visualGalleryBox");
    if (gal) {
      const items = [...(data.chapters || []), ...(data.custom || [])];
      gal.innerHTML = items.length
        ? items.map(im => `
          <div style="width:180px;background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:6px;">
            <img src="/api/images/file?path=${encodeURIComponent(im.path)}&t=${Date.now()}" style="width:100%;height:100px;object-fit:cover;border-radius:6px;" />
            <div style="display:flex;align-items:center;gap:4px;margin-top:4px;">
              <div style="flex:1;font-size:0.72rem;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;" title="${escAttr(im.name)}">${esc(im.name)}</div>
              <button class="btn danger sm" style="padding:1px 6px;font-size:0.68rem;" onclick="deleteStudioImage('${escAttr(im.path)}')" title="Delete image">🗑️</button>
            </div>
          </div>`).join("")
        : `<div style="font-size:0.8rem;color:var(--muted);">Blank by default — select any chapter above and click '➕ Add Chapter Image (AI)' when you want to add one.</div>`;
    }
  } catch (e) {
    console.warn("loadBookVisuals:", e);
  }
}

async function deleteStudioImage(path) {
  if (!confirm("Delete this image?")) return;
  await api(`/api/images/file?path=${encodeURIComponent(path)}`, { method: "DELETE" });
  toast("Image deleted");
  loadBookVisuals();
}

async function saveBookJacket() {
  if (!currentBookId) return toast("Select a book first");
  await api("/api/books/jacket", {
    method: "POST",
    body: JSON.stringify({
      series_id: currentSeriesId,
      book_id: currentBookId,
      jacket_tease: document.getElementById("jacketTeaseInput")?.value || "",
      ai_generate: false,
    }),
  });
  toast("Saved Jacket Tease!");
  loadBookVisuals();
}

async function aiGenerateBookJacket() {
  if (!currentBookId) return toast("Select a book first");
  toast("AI writing Jacket Tease & Synopsis...");
  const res = await api("/api/books/jacket", {
    method: "POST",
    body: JSON.stringify({
      series_id: currentSeriesId,
      book_id: currentBookId,
      ai_generate: true,
      model: document.getElementById("aiModel")?.value || "chat-large",
    }),
  });
  if (document.getElementById("jacketTeaseInput")) document.getElementById("jacketTeaseInput").value = res.jacket_tease || "";
  if (document.getElementById("jacketBlurbInput")) document.getElementById("jacketBlurbInput").value = res.blurb || "";
  toast("Jacket Tease & Synopsis generated!");
}

async function generateSingleStudioImage(kind) {
  if (!currentBookId) return toast("Select a book first");
  const chapterPath = kind === "chapter" ? (document.getElementById("imgChapterSelect")?.value || "") : "";
  if (kind === "chapter" && !chapterPath) return toast("Select a chapter first");
  toast(`Queued photorealistic ${kind} image (no timeout)...`);
  const res = await api("/api/images/generate-job", {
    method: "POST",
    body: JSON.stringify({
      series_id: currentSeriesId,
      book_id: currentBookId,
      kind,
      chapter_path: chapterPath,
      prompt_override: document.getElementById("imgPromptOverride")?.value || "",
      model: document.getElementById("aiModel")?.value || "chat-large",
    }),
  });
  if (typeof startAutopilotPoll === "function") startAutopilotPoll(res.job_id);
  loadUnifiedJobs();
}

async function generateVisualPack(includeChapters = false) {
  const activeSeries = getActiveSeriesObj();
  const sBooks = activeSeries?.books || [];
  if (!currentBookId || (sBooks.length && !sBooks.some(b => b.book_id === currentBookId))) {
    currentBookId = sBooks[0]?.book_id || "";
    const bSel = document.getElementById("bookSelect");
    if (bSel && currentBookId) bSel.value = currentBookId;
  }
  if (!currentBookId) return toast("Select a book first");
  const msg = includeChapters
    ? "Generate Photorealistic Cover, Jacket Tease, Synopsis AND ALL missing Chapter Illustrations for this book?"
    : "Generate Photorealistic Cover, Jacket Tease & Synopsis for this book? (Chapter illustrations stay blank until you add them.)";
  if (!confirm(msg)) return;
  const res = await api("/api/images/generate-book-pack", {
    method: "POST",
    body: JSON.stringify({
      series_id: currentSeriesId,
      book_id: currentBookId,
      include_chapters: !!includeChapters,
      model: document.getElementById("aiModel")?.value || "chat-large",
    }),
  });
  toast(includeChapters ? "Cover + ALL Chapter Images job started!" : "Cover & Jacket job started!");
  if (typeof startAutopilotPoll === "function") startAutopilotPoll(res.job_id);
  loadUnifiedJobs();
}

function downloadIllustratedPdf() {
  if (!currentBookId) return toast("Select a book first");
  window.open(`/api/books/${encodeURIComponent(currentSeriesId)}/${encodeURIComponent(currentBookId)}/export-pdf`, "_blank");
}

async function publishActiveBook() {
  const bookId = currentBookId || "book-1-the-clean-slate";
  const res = await api("/api/publish/book", {
    method: "POST",
    body: JSON.stringify({ series_id: currentSeriesId, book_id: bookId, publish: true }),
  });
  document.getElementById("publishSummary").textContent = JSON.stringify(res.catalog, null, 2);
  toast(`Published ${bookId} (${res.chapters_updated} chapters + audio) to books.wallage.org.uk!`);
}

async function loadGitStatus() {
  const res = await api(`/api/git/status?series_id=${encodeURIComponent(currentSeriesId)}`);
  const h = document.getElementById("gitRepoHeading");
  const l = document.getElementById("gitRepoLink");
  if (h) h.textContent = `Series GitHub Repo: ${res.repo || currentSeriesId}`;
  if (l && res.url) l.href = res.url;
  const box = document.getElementById("gitStatusBox");
  box.textContent = res.ok
    ? `Private Repo: ${res.repo} (Auto-pull every 60s · Auto-push on every change)\n\n=== Modified ===\n${res.status || "(clean)"}\n\n=== Tags ===\n${res.tags || "(none)"}`
    : `Repo: ${res.repo}\n${res.error || "Not initialized"}`;

  // Render interactive Commit History with Diff + Non-Destructive Revert/Unpick
  let hist = document.getElementById("gitCommitHistory");
  if (!hist && box && box.parentElement) {
    hist = document.createElement("div");
    hist.id = "gitCommitHistory";
    hist.style.cssText = "display:flex;flex-direction:column;gap:6px;margin-top:10px;";
    box.parentElement.appendChild(hist);
  }
  if (hist) {
    if (!res.ok || !res.log) {
      hist.innerHTML = "";
    } else {
      const lines = res.log.split("\n").map(s => s.trim()).filter(Boolean);
      hist.innerHTML = `
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:4px;">
          <strong style="font-size:0.86rem;">Version History (Inspect Diff or Unpick / Revert)</strong>
          <button class="btn sm" onclick="pullSeriesGit()">⬇️ Pull Git Now</button>
        </div>
        ${lines.map(line => {
          const sp = line.indexOf(" ");
          const hash = sp > 0 ? line.slice(0, sp) : line;
          const msg = sp > 0 ? line.slice(sp + 1) : "";
          return `<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;padding:6px 8px;border:1px solid var(--border);border-radius:6px;font-size:0.8rem;">
            <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;"><code>${esc(hash)}</code> ${esc(msg)}</span>
            <div style="display:flex;gap:4px;flex-shrink:0;">
              <button class="btn sm" onclick="viewGitDiff('${escAttr(hash)}')">🔍 Diff</button>
              <button class="btn danger sm" onclick="revertGitCommit('${escAttr(hash)}','${escAttr(msg)}')">↩️ Unpick</button>
            </div>
          </div>`;
        }).join("")}
        <pre id="gitDiffViewer" class="output-box" style="display:none;max-height:280px;margin-top:6px;font-size:0.75rem;"></pre>
      `;
    }
  }
}

async function viewGitDiff(hash) {
  const viewer = document.getElementById("gitDiffViewer");
  const res = await api(`/api/git/diff/${encodeURIComponent(hash)}?series_id=${encodeURIComponent(currentSeriesId)}`);
  if (viewer) {
    viewer.style.display = "block";
    viewer.textContent = `${res.stat}\n\n=== DIFF ===\n${res.diff || "(no textual diff)"}`;
  }
}

async function revertGitCommit(hash, msg) {
  if (!confirm(`Unpick / Revert commit ${hash}?\n\n"${msg}"\n\nThis creates a clean Git revert commit (preserving full history) and pushes to GitHub.`)) return;
  await api("/api/git/revert", {
    method: "POST",
    body: JSON.stringify({ series_id: currentSeriesId, commit_hash: hash }),
  });
  toast(`Reverted commit ${hash} & pushed to GitHub`);
  await refreshSeriesCatalog();
  await loadGitStatus();
}

async function initSeriesGitRepo() {
  toast("Creating/linking private GitHub repo for this series...");
  const res = await api("/api/git/series/init", { method: "POST", body: JSON.stringify({ series_id: currentSeriesId }) });
  toast("Linked private repo: " + res.repo);
  loadGitStatus();
}

async function gitSync() {
  const message = document.getElementById("gitMsg").value.trim() || "InkForge series update";
  const tag = (document.getElementById("gitTag")?.value || "").trim();
  const res = await api("/api/git/sync", { method: "POST", body: JSON.stringify({ series_id: currentSeriesId, message, tag }) });
  toast(res.pushed ? `Pushed to ${res.repo}${res.tag ? " (tag " + res.tag + ")" : ""}!` : "Committed locally");
  if (document.getElementById("gitTag")) document.getElementById("gitTag").value = "";
  loadGitStatus();
}

// ---------------------------------------------------------------------------
// Substack Inspiration Reader & Substack Publishing Formatter
// ---------------------------------------------------------------------------
let currentSubstackPosts = [];
let lastSubstackExport = null;

async function loadSubstackFeeds() {
  const data = await api(`/api/substack/feeds?series_id=${encodeURIComponent(currentSeriesId)}`);
  const wrap = document.getElementById("substackFeedsList");
  const feeds = data.feeds || [];
  if (!feeds.length) {
    wrap.innerHTML = `<div style="color:var(--muted);font-size:0.84rem;">No Substack feeds saved yet. Paste any Substack URL above.</div>`;
    return;
  }
  wrap.innerHTML = feeds.map(f => `
    <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;padding:8px 10px;background:var(--bg);border:1px solid var(--border);border-radius:8px;">
      <a href="#" style="color:var(--text);text-decoration:none;font-weight:500;flex:1;" onclick="readSubstackFeed('${escAttr(f.feed_url)}');return false;">📰 ${esc(f.name)}</a>
      <button class="btn sm" onclick="readSubstackFeed('${escAttr(f.feed_url)}')">Read</button>
      <button class="btn danger sm" onclick="removeSubstackFeed('${escAttr(f.feed_url)}')">✕</button>
    </div>
  `).join("");
}

async function addSubstackFeed() {
  const url = document.getElementById("substackUrlInput").value.trim();
  if (!url) return toast("Enter a Substack URL or handle");
  const res = await api("/api/substack/feeds", { method: "POST", body: JSON.stringify({ series_id: currentSeriesId, url }) });
  document.getElementById("substackUrlInput").value = "";
  await loadSubstackFeeds();
  const added = res.feeds[res.feeds.length - 1];
  if (added) readSubstackFeed(added.feed_url);
}

async function removeSubstackFeed(feedUrl) {
  await api(`/api/substack/feeds?feed_url=${encodeURIComponent(feedUrl)}&series_id=${encodeURIComponent(currentSeriesId)}`, { method: "DELETE" });
  loadSubstackFeeds();
}

async function readSubstackFeed(url) {
  openResearchPage("substack-posts");
  document.getElementById("substackFeedTitle").textContent = "Loading posts...";
  try {
    const data = await api(`/api/substack/fetch?url=${encodeURIComponent(url)}`);
    document.getElementById("substackFeedTitle").textContent = data.title || "Substack Posts";
    currentSubstackPosts = data.posts || [];
    const list = document.getElementById("substackPostsList");
    if (!currentSubstackPosts.length) {
      list.innerHTML = `<div style="color:var(--muted);">No posts found in this feed.</div>`;
      return;
    }
    list.innerHTML = currentSubstackPosts.map((p, idx) => `
      <div style="padding:12px;background:var(--bg);border:1px solid var(--border);border-radius:8px;">
        <div style="font-weight:600;font-size:0.92rem;">${esc(p.title)}</div>
        <div style="font-size:0.74rem;color:var(--muted);margin:2px 0 6px;">${esc(p.pub_date)}</div>
        <div style="font-size:0.83rem;color:var(--muted);line-height:1.5;">${esc(p.preview)}...</div>
        <div style="display:flex;gap:8px;margin-top:8px;flex-wrap:wrap;">
          <button class="btn primary sm" onclick="ingestSubstackPost(${idx})">+ Save to Research RAG</button>
          ${p.link ? `<a class="btn sm" style="text-decoration:none;" href="${escAttr(p.link)}" target="_blank">Open Original ↗</a>` : ""}
        </div>
      </div>
    `).join("");
  } catch (e) {
    document.getElementById("substackFeedTitle").textContent = "Error loading feed";
    toast(e.message);
  }
}

async function ingestSubstackPost(idx) {
  const p = currentSubstackPosts[idx];
  if (!p) return;
  const res = await api("/api/substack/ingest", {
    method: "POST",
    body: JSON.stringify({ series_id: currentSeriesId, title: p.title, link: p.link, text: p.text }),
  });
  toast(`Saved to Research RAG (${res.chunks} chunks)`);
}

async function loadSubstackChapterChoices() {
  const data = await api("/api/series");
  const sel = document.getElementById("substackChapterSelect");
  const opts = [];
  for (const s of data.series) {
    for (const b of s.books) {
      for (const ch of b.chapters) {
        opts.push(`<option value="${s.series_id}/${b.book_id}/chapters/${ch.file}">Bk ${b.book_number} · Ch ${ch.chapter_number}: ${esc(ch.title)}</option>`);
      }
    }
  }
  sel.innerHTML = opts.join("") || `<option value="">No chapters yet</option>`;
}

async function prepareSubstackExport() {
  const path = document.getElementById("substackChapterSelect").value;
  if (!path) return toast("Select a chapter first");
  lastSubstackExport = await api(`/api/substack/export?path=${encodeURIComponent(path)}`);
  document.getElementById("substackPreview").textContent = `${lastSubstackExport.title}\n\n${lastSubstackExport.markdown}`;
  toast("Formatted for Substack!");
}

async function copySubstackRich() {
  if (!lastSubstackExport) await prepareSubstackExport();
  if (!lastSubstackExport) return;
  try {
    const htmlBlob = new Blob([`<h1>${esc(lastSubstackExport.title)}</h1>${lastSubstackExport.html}`], { type: "text/html" });
    const textBlob = new Blob([lastSubstackExport.markdown], { type: "text/plain" });
    await navigator.clipboard.write([new ClipboardItem({ "text/html": htmlBlob, "text/plain": textBlob })]);
    toast("Copied rich HTML — paste directly into Substack!");
  } catch {
    await navigator.clipboard.writeText(lastSubstackExport.markdown);
    toast("Copied Markdown to clipboard");
  }
}

async function copySubstackMd() {
  if (!lastSubstackExport) await prepareSubstackExport();
  if (!lastSubstackExport) return;
  await navigator.clipboard.writeText(`# ${lastSubstackExport.title}\n\n${lastSubstackExport.markdown}`);
  toast("Copied Markdown to clipboard");
}

// ---------------------------------------------------------------------------
// Stage 1 (Idea), Stage 5 (Editorial) & Stage 6 (Reader Review)
// ---------------------------------------------------------------------------
let currentIdeaDocType = "bible";
let lastEditorialOutput = "";

let currentIdeaDocPath = "";

async function loadIdeaDoc(docTypeOrPath) {
  const res = await api(`/api/series/${encodeURIComponent(currentSeriesId)}/plan-docs`);
  const docs = res.docs || [];
  let chosen = null;
  if (docTypeOrPath && docTypeOrPath.includes("/")) {
    chosen = docs.find(d => d.path === docTypeOrPath);
  } else if (docTypeOrPath === "rules") {
    chosen = docs.find(d => d.group === "Ground Rules");
  } else if (docTypeOrPath === "voice") {
    chosen = docs.find(d => d.group === "Voice & Style");
  } else if (docTypeOrPath === "bible") {
    chosen = docs.find(d => d.rel === "series-bible.md");
  }
  if (!chosen) {
    chosen = (currentIdeaDocPath && docs.find(d => d.path === currentIdeaDocPath)) || docs[0] || null;
  }
  currentIdeaDocPath = chosen ? chosen.path : `${currentSeriesId}/series-bible.md`;
  currentIdeaDocType = currentIdeaDocPath.includes("ground-rules") ? "rules" : currentIdeaDocPath.includes("style") ? "voice" : "bible";

  const listEl = document.getElementById("ideaDocList");
  if (listEl) {
    const groups = [
      {
        name: "Series Plan",
        icon: "📖",
        actions: [],
      },
      {
        name: "Ground Rules",
        icon: "⚖️",
        actions: [{ label: "+ Rule", folder: "kb/ground-rules" }],
      },
      {
        name: "Voice & Style",
        icon: "🎭",
        actions: [{ label: "+ Voice", folder: "kb/style" }],
      },
      {
        name: "Ledger & Anchors",
        icon: "🔐",
        actions: [
          { label: "+ Ledger", folder: "kb/timeline" },
          { label: "+ Anchor", folder: "kb/secrets" },
        ],
      },
    ];
    let html = "";
    for (const grp of groups) {
      const gDocs = docs.filter(d => d.group === grp.name);
      const btns = grp.actions
        .map(a => `<button class="btn sm" style="padding:2px 7px;font-size:0.72rem;" onclick="event.stopPropagation();promptNewIdeaDoc('${escAttr(a.folder)}')">${esc(a.label)}</button>`)
        .join(" ");
      html += `<div class="rail-section-label" style="padding:10px 6px 4px;display:flex;align-items:center;justify-content:space-between;gap:6px;">
        <span>${grp.icon} ${esc(grp.name)}</span>
        ${btns ? `<span style="display:flex;gap:4px;">${btns}</span>` : ""}
      </div>`;
      if (!gDocs.length) {
        html += `<div style="color:var(--muted);font-size:0.78rem;padding:4px 10px 8px;">No documents yet.</div>`;
        continue;
      }
      html += gDocs.map(d => `
        <div class="item-card ${d.path === currentIdeaDocPath ? "active" : ""}" onclick="loadIdeaDoc('${escAttr(d.path)}')">
          <div class="item-main">
            <div class="item-title">${esc(d.title)}</div>
            <div class="item-sub">${esc(d.rel)} · ${(d.words || 0).toLocaleString()}w</div>
          </div>
          <span class="item-chev">›</span>
        </div>
      `).join("");
    }
    listEl.innerHTML = html || `<div style="color:var(--muted);padding:10px;">No series documents found.</div>`;
  }

  const hEl = document.getElementById("ideaDocHeading");
  if (hEl) hEl.textContent = chosen ? `${chosen.title} (${chosen.rel})` : "📖 Series Plan";
  mobileShowDetail();

  try {
    const d = await api("/api/files?path=" + encodeURIComponent(currentIdeaDocPath));
    document.getElementById("ideaEditor").value = d.raw || "";
  } catch {
    document.getElementById("ideaEditor").value = "";
  }
}

async function promptNewIdeaDoc(defaultFolder = "") {
  let cleanFolder = defaultFolder;
  if (!cleanFolder) {
    const folder = prompt("Type: ground-rules, style, ledger, or anchor", "ground-rules");
    if (!folder) return;
    const f = folder.trim().toLowerCase();
    if (f.includes("style") || f.includes("voice")) cleanFolder = "kb/style";
    else if (f.includes("ledger") || f.includes("timeline")) cleanFolder = "kb/timeline";
    else if (f.includes("anchor") || f.includes("secret")) cleanFolder = "kb/secrets";
    else cleanFolder = "kb/ground-rules";
  }
  const examples = {
    "kb/ground-rules": "05-medical-accuracy.md",
    "kb/style": "02-dialogue-voice.md",
    "kb/timeline": "master-continuity-ledger.md",
    "kb/secrets": "series-anchors.md",
  };
  const labels = {
    "kb/ground-rules": "Ground Rule",
    "kb/style": "Voice & Style",
    "kb/timeline": "Ledger / Timeline",
    "kb/secrets": "Anchor / Secret",
  };
  const name = prompt(`New ${labels[cleanFolder] || "Series"} document title or filename (e.g. ${examples[cleanFolder] || "doc.md"})`, "");
  if (!name || !name.trim()) return;
  const rawName = name.trim();
  const title = rawName.replace(/\.md$/i, "").replace(/^\d+[-_\s]+/, "").replace(/[-_]+/g, " ").trim() || rawName.replace(/\.md$/i, "");
  let fname = rawName.toLowerCase().replace(/[^a-z0-9._-]+/g, "-").replace(/^-+|-+$/g, "");
  if (!fname) fname = "document";
  if (!fname.endsWith(".md")) fname += ".md";
  const rel = `${currentSeriesId}/${cleanFolder}/${fname}`;
  await api("/api/files", { method: "POST", body: JSON.stringify({ path: rel, raw: `# ${title}\n\n` }) });
  await loadIdeaDoc(rel);
  toast(`Created ${fname}`);
}

async function loadSelectedBookOutline() {
  const bid = document.getElementById("ideaBookSelect")?.value;
  if (!bid) { document.getElementById("ideaEditor").value = ""; return; }
  try {
    const d = await api("/api/files?path=" + encodeURIComponent(`${currentSeriesId}/${bid}/outline.md`));
    document.getElementById("ideaEditor").value = d.raw || "";
  } catch {
    document.getElementById("ideaEditor").value = "";
  }
}

async function saveIdeaDoc() {
  const rel = currentIdeaDocPath || `${currentSeriesId}/series-bible.md`;
  await api("/api/files", { method: "POST", body: JSON.stringify({ path: rel, raw: document.getElementById("ideaEditor").value }) });
  await loadIdeaDoc(rel);
  toast("Saved!");
}

async function seedWholeSeries() {
  const premise = document.getElementById("ideaEditor").value.trim();
  if (!premise) return toast("Write a few sentences of your series premise first!");
  const numBooks = parseInt(prompt("How many books should LiteLLM seed for this series?", "3") || "0", 10);
  if (!numBooks || numBooks < 1) return;
  const btn = document.getElementById("seedSeriesBtn");
  btn.disabled = true; btn.textContent = "Seeding...";
  toast("LiteLLM is seeding Books, Characters, Nested Locations, Relationships & Plotlines...");
  try {
    const res = await api("/api/ai/seed-series", {
      method: "POST",
      body: JSON.stringify({
        series_id: currentSeriesId,
        premise,
        num_books: numBooks,
        model: document.getElementById("aiModel")?.value || "smart",
        skill_ids: workflowStageSkills.stage_1_idea || Array.from(selectedSkillIds),
      }),
    });
    const c = res.counts || {};
    toast(`Seeded ${c.books} books, ${c.characters} characters, ${c.locations} locations, ${c.relationships} relationships, ${c.plotlines} plotlines!`);
    await refreshSeriesCatalog();
    await loadIdeaDoc("bible");
  } catch (e) {
    toast("Seed error: " + e.message);
  } finally {
    btn.disabled = false; btn.textContent = "🌱 Seed Full Series Structure";
  }
}

async function seedBookOutline() {
  const bid = document.getElementById("ideaBookSelect")?.value;
  if (!bid) return toast("Select or create a book first");
  const btn = document.getElementById("seedBookOutlineBtn");
  btn.disabled = true; btn.textContent = "Planning...";
  try {
    await saveIdeaDoc();
    const res = await api("/api/ai/seed-book-outline", {
      method: "POST",
      body: JSON.stringify({
        series_id: currentSeriesId,
        book_id: bid,
        direction: document.getElementById("bookPlanPrompt").value,
        model: document.getElementById("aiModel")?.value || "smart",
      }),
    });
    await loadSelectedBookOutline();
    toast("High-level Act I / II / III Book Outline generated & saved!");
  } catch (e) {
    toast("Book outline error: " + e.message);
  } finally {
    btn.disabled = false; btn.textContent = "✨ Ghostwrite Outline";
  }
}

async function seedChaptersFromBookPlan() {
  const bid = document.getElementById("ideaBookSelect")?.value;
  if (!bid) return toast("Select a book first");
  currentBookId = bid;
  await saveIdeaDoc();
  await aiPlanBookChapters();
}

async function runIdeaAI() {
  const btn = document.getElementById("ideaAiBtn");
  btn.disabled = true; btn.textContent = "Thinking...";
  try {
    const res = await api("/api/ai/run", {
      method: "POST",
      body: JSON.stringify({
        series_id: currentSeriesId,
        mode: "brainstorm",
        instruction: document.getElementById("ideaAiPrompt").value,
        current_text: document.getElementById("ideaEditor").value,
        skill_ids: workflowStageSkills.stage_1_idea || Array.from(selectedSkillIds),
        include_kb: true,
        include_research: true,
      }),
    });
    const ed = document.getElementById("ideaEditor");
    ed.value = (ed.value.trimEnd() + "\n\n" + res.output).trimStart();
    toast("AI concept notes added — tap Save");
  } catch (e) {
    toast("AI error: " + e.message);
  } finally {
    btn.disabled = false; btn.textContent = "Elaborate";
  }
}

async function _populateChapterSelect(selectId) {
  await refreshSeriesCatalog();
  const s = getActiveSeriesObj();
  const sel = document.getElementById(selectId);
  if (!sel || !s) return;
  const books = currentBookId ? s.books.filter(b => b.book_id === currentBookId) : s.books;
  const opts = [];
  for (const b of books) {
    for (const ch of b.chapters) {
      opts.push(`<option value="${s.series_id}/${b.book_id}/chapters/${ch.file}">Bk ${b.book_number} · Ch ${ch.chapter_number}: ${esc(ch.title)}</option>`);
    }
  }
  sel.innerHTML = opts.join("") || `<option value="">No chapters yet</option>`;
}

async function loadEditorialChapters() {
  await _populateChapterSelect("editChapterSelect");
  loadEditorialChapter();
  loadSavedReviews();
}

async function loadEditorialChapter() {
  const path = document.getElementById("editChapterSelect")?.value;
  if (!path) return;
  const d = await api("/api/files?path=" + encodeURIComponent(path));
  const l = d.lint || { word_count: 0, quality_score: 100, finding_count: 0, findings: [] };
  document.getElementById("editLintScore").textContent =
    `${d.meta?.title || path} — ${l.word_count} words · Slop/UK-Voice Score: ${l.quality_score}/100 (${l.finding_count} flags)`;
  document.getElementById("editLintNotes").textContent =
    l.findings.length ? l.findings.slice(0, 6).map(f => `${f.match} (${f.note})`).join(" · ") : "Clean prose — no slop or US-voice flags detected.";
}

async function runEditorialPass(mode) {
  const path = document.getElementById("editChapterSelect")?.value;
  if (!path) return toast("Select a chapter first");
  const d = await api("/api/files?path=" + encodeURIComponent(path));
  document.getElementById("editOutput").textContent = "Running editorial pass with Stage 5 skills...";
  try {
    const instruction = mode === "polish"
      ? "Perform a thorough De-AI line-edit pass (sepia / humanizer / sloptrim). Strip repetitive AI phrasing, enforce sharp British West Midlands voice, tighten dialogue, and return the improved chapter prose."
      : "Perform a rigorous continuity and secrets audit against the Series Bible, Characters, Nested Locations, Relationships, and Secrets Matrix. Flag any knowledge-asymmetry leaks, timeline contradictions, or character inconsistencies.";
    const res = await api("/api/ai/run", {
      method: "POST",
      body: JSON.stringify({
        series_id: currentSeriesId,
        mode,
        instruction,
        current_text: d.body || "",
        skill_ids: workflowStageSkills.stage_5_edit || Array.from(selectedSkillIds),
        include_kb: true,
        include_research: false,
      }),
    });
    lastEditorialOutput = res.output;
    document.getElementById("editOutput").textContent = res.output;
    toast("Editorial pass complete");
  } catch (e) {
    document.getElementById("editOutput").textContent = "Error: " + e.message;
  }
}

async function applyEditorialOutput() {
  const path = document.getElementById("editChapterSelect")?.value;
  if (!path || !lastEditorialOutput) return toast("Run a polish pass first");
  if (!confirm("Replace this chapter's body with the polished output?")) return;
  const d = await api("/api/files?path=" + encodeURIComponent(path));
  await api("/api/files", { method: "POST", body: JSON.stringify({ path, meta: d.meta, body: lastEditorialOutput }) });
  toast("Applied polished draft to chapter!");
  loadEditorialChapter();
}

async function loadReviewChapters() {
  await _populateChapterSelect("reviewChapterSelect");
  loadSavedReviews();
}

let _cachedReviews = [];
let _activeEditorialDetail = null;
let _activeEditorialTab = "narrative";
let _activeReviewPath = "";

async function loadSavedReviews() {
  try {
    const res = await api(`/api/reviews/list?series_id=${encodeURIComponent(currentSeriesId)}&book_id=${encodeURIComponent(currentBookId || "")}`);
    _cachedReviews = res.reviews || [];
    renderSavedReviewLists();
  } catch (e) {
    console.warn("loadSavedReviews:", e);
  }
}

function renderSavedReviewLists() {
  const edBox = document.getElementById("savedEditorialList");
  const rvBox = document.getElementById("savedReviewsList");
  const edCard = document.getElementById("editBookScorecard");
  const rvCard = document.getElementById("reviewBookScorecard");
  const edFilter = document.getElementById("editFilterStyle")?.value || "";
  const rvFilter = document.getElementById("reviewFilterStyle")?.value || "";

  const allEd = _cachedReviews.filter(r => r.type === "editorial_report" || r.filename.startsWith("editor-") || r.filename.startsWith("ed-") || r.filename.includes("editorial"));
  const allRv = _cachedReviews.filter(r => !allEd.includes(r));

  const totalOpenActions = allEd.reduce((acc, r) => acc + (r.open_actions || 0), 0);
  const totalDoneActions = allEd.reduce((acc, r) => acc + (r.completed_actions || 0), 0);
  const scores = allRv.map(r => r.score).filter(s => s !== null && s !== undefined && !isNaN(Number(s))).map(Number);
  const avgScore = scores.length ? (scores.reduce((a, b) => a + b, 0) / scores.length).toFixed(1) : "Pending";

  const ghPath = `${currentBookId || "book"}/reviews/`;
  if (edCard) {
    edCard.innerHTML = `<strong>📘 Book Editorial Scorecard</strong> · Open Editor Actions: <strong style="color:var(--accent);">${totalOpenActions}</strong> (${totalDoneActions} completed) · Avg Reader Score: <strong>${avgScore}${scores.length ? "/10" : ""}</strong> · GitHub: <code>${esc(ghPath)}</code>`;
  }
  if (rvCard) {
    rvCard.innerHTML = `<strong>⭐ Book Reader Scorecard</strong> · Average Score: <strong style="color:var(--accent);">${avgScore}${scores.length ? " / 10" : ""}</strong> (${scores.length}/${allRv.length} styles scored) · Open Editor Actions: <strong>${totalOpenActions}</strong> · GitHub: <code>${esc(ghPath)}</code>`;
  }

  const edItems = edFilter ? allEd.filter(r => r.style === edFilter || (r.style_label || "").toLowerCase().includes(edFilter.toLowerCase())) : allEd;
  const rvItems = rvFilter ? allRv.filter(r => r.style === rvFilter || r.persona === rvFilter) : allRv;

  if (edBox) {
    edBox.innerHTML = edItems.length
      ? edItems.map(r => {
          const activeCls = _activeEditorialDetail?.path === r.path ? "active" : "";
          const stBadge = r.status === "pending"
            ? "⏳ Pending"
            : `📋 ${r.open_actions || 0} open${r.completed_actions ? ` / ${r.completed_actions} done` : ""}`;
          return `<button class="review-chip ${activeCls}" onclick="viewSavedEditorial('${escAttr(r.path)}')" title="${escAttr(r.path)}">
            <strong style="font-size:0.78rem;color:var(--accent);">${esc(r.style_label || r.style || "Editor")}</strong>
            <span style="font-size:0.74rem;color:var(--muted);">${stBadge} · ${(r.chapters_reviewed || []).length} ch(s)</span>
            <span style="font-size:0.68rem;color:var(--muted);opacity:0.8;">${esc(r.filename)}</span>
          </button>`;
        }).join("")
      : `<span style="font-size:0.8rem;color:var(--muted);">No saved editor reports for this filter yet.</span>`;
    if (edItems.length && (!_activeEditorialDetail || !edItems.some(x => x.path === _activeEditorialDetail.path))) {
      viewSavedEditorial(edItems[0].path);
    }
  }

  if (rvBox) {
    rvBox.innerHTML = rvItems.length
      ? rvItems.map(r => {
          const activeCls = _activeReviewPath === r.path ? "active" : "";
          const scBadge = (r.score !== null && r.score !== undefined) ? `⭐ ${r.score}/10` : "⏳ Pending";
          return `<button class="review-chip ${activeCls}" onclick="viewSavedReview('${escAttr(r.path)}', 'reviewOutput')" title="${escAttr(r.path)}">
            <strong style="font-size:0.78rem;color:var(--accent);">👁️ ${esc(r.style_label || r.persona || "Reader")}</strong>
            <span style="font-size:0.74rem;color:var(--muted);">${scBadge} · ${(r.chapters_reviewed || []).length} ch(s)</span>
            <span style="font-size:0.68rem;color:var(--muted);opacity:0.8;">${esc(r.filename)}</span>
          </button>`;
        }).join("")
      : `<span style="font-size:0.8rem;color:var(--muted);">No saved reader reviews for this filter yet.</span>`;
    if (rvItems.length && (!_activeReviewPath || !rvItems.some(x => x.path === _activeReviewPath))) {
      viewSavedReview(rvItems[0].path, "reviewOutput");
    }
  }
}

async function viewSavedEditorial(path) {
  try {
    const detail = await api(`/api/reviews/detail?path=${encodeURIComponent(path)}`);
    _activeEditorialDetail = detail;
    renderSavedReviewLists();
    renderEditorialDetailView();
  } catch (e) {
    toast("Could not load report: " + e.message);
  }
}

function switchEditorialTab(tab) {
  _activeEditorialTab = tab;
  ["narrative", "markup", "redline"].forEach(t => {
    document.getElementById(`edTab-${t}`)?.classList.toggle("active", t === tab);
  });
  renderEditorialDetailView();
}

function renderEditorialDetailView() {
  const el = document.getElementById("editOutput");
  const applyBtn = document.getElementById("edApplySavedBtn");
  const gwAllBtn = document.getElementById("edGhostwriteAllBtn");
  if (!el || !_activeEditorialDetail) return;

  const d = _activeEditorialDetail;
  const diff = d.diff;
  if (applyBtn) {
    applyBtn.style.display = (diff && diff.after_text && !diff.applied) ? "inline-flex" : "none";
  }
  const openMatches = (d.content || "").match(/^\s*[-*]\s+\[\s\]\s+/gm) || [];
  if (gwAllBtn) {
    gwAllBtn.style.display = openMatches.length ? "inline-flex" : "none";
    gwAllBtn.textContent = `🤖 Ghostwrite ALL ${openMatches.length} Open Actions (1-by-1)`;
  }

  if (_activeEditorialTab === "narrative") {
    let html = renderMarkdown(d.content || "(Empty report)");
    html = html.replace(/<li>\s*\[\s\]\s*(.*?)<\/li>/gi, (_, txt) => {
      const clean = txt.replace(/<[^>]+>/g, "").trim();
      const shortMatch = clean.slice(0, 65);
      return `<li style="list-style:none;margin-left:-14px;margin-bottom:8px;">
        <div style="display:flex;gap:8px;align-items:flex-start;justify-content:space-between;background:rgba(255,255,255,0.02);padding:8px 10px;border-radius:8px;border:1px solid var(--border);">
          <label style="display:flex;gap:8px;align-items:flex-start;cursor:pointer;flex:1;">
            <input type="checkbox" onclick="resolveEditorialAction('${escAttr(d.path)}','${escAttr(shortMatch)}')" />
            <span>${txt}</span>
          </label>
          <button class="btn sm" style="flex-shrink:0;" onclick="ghostwriteEditorActions(['${escAttr(shortMatch)}'])" title="Ask the Ghostwriter to fix this single action">✍️ Fix with Ghostwriter</button>
        </div>
      </li>`;
    });
    html = html.replace(/<li>\s*\[[xX]\]\s*(.*?)<\/li>/gi, (_, txt) =>
      `<li style="list-style:none;margin-left:-14px;opacity:0.65;text-decoration:line-through;margin-bottom:4px;">✅ ${txt}</li>`
    );
    el.innerHTML = html;
  } else if (_activeEditorialTab === "markup") {
    if (!diff) {
      el.innerHTML = `<div style="color:var(--muted);">No markup breakdown was saved for this older report. Re-run an Editor Style above to generate a Narrative Markup Effect view.</div>`;
    } else {
      const st = diff.stats || {};
      const statusBadge = diff.applied ? `<span class="pill pub">✅ Applied to Chapter</span>` : `<span class="pill">⏳ Preview (Not Yet Applied)</span>`;
      const banner = `<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:12px;padding-bottom:10px;border-bottom:1px solid var(--border);">
        ${statusBadge}
        <span style="font-size:0.8rem;color:var(--muted);">+${st.added_words || 0} / -${st.removed_words || 0} words · ${st.changed_paragraphs || 0} passages · Lint: ${st.lint_before ?? "?"} → ${st.lint_after ?? "?"}/100</span>
      </div>`;
      el.innerHTML = banner + renderMarkdown(diff.narrative_markup || "No prose changes were made in this pass.");
    }
  } else if (_activeEditorialTab === "redline") {
    if (!diff || !diff.markup_html) {
      el.innerHTML = `<div style="color:var(--muted);">No inline redline available for this report.</div>`;
    } else {
      el.innerHTML = `<div style="font-size:0.78rem;color:var(--muted);margin-bottom:10px;">Red strikethrough = removed · Green underline = added</div>` + diff.markup_html;
    }
  }
}

async function ghostwriteEditorActions(actionItems = ["ALL"]) {
  if (!_activeEditorialDetail?.path) return toast("Select an editor report first");
  const isAll = actionItems.length === 1 && actionItems[0] === "ALL";
  if (isAll && !confirm("Ask the Ghostwriter to process ALL open editor actions in this report sequentially, one at a time?\n\nEach fix updates the chapter, records a Narrative Markup Effect, ticks off the action, and pushes to GitHub.")) return;
  const res = await api("/api/ai/apply-editor-actions", {
    method: "POST",
    body: JSON.stringify({
      series_id: currentSeriesId,
      review_path: _activeEditorialDetail.path,
      action_items: actionItems,
      model: document.getElementById("aiModel")?.value || "smart",
      skill_ids: workflowStageSkills.stage_4_author || Array.from(selectedSkillIds),
    }),
  });
  toast(isAll ? "Ghostwriter batch (1-by-1) started!" : "Ghostwriter fix started!");
  _pollReviewJob(res.job_id, "editLiveBox", async () => {
    await viewSavedEditorial(_activeEditorialDetail.path);
    await loadSavedReviews();
    await loadEditorialChapter();
  });
}

async function resolveEditorialAction(reviewPath, itemMatch) {
  await api("/api/reviews/resolve", {
    method: "POST",
    body: JSON.stringify({ review_path: reviewPath, item_match: itemMatch }),
  });
  toast("Editor action completed & synced to GitHub!");
  await viewSavedEditorial(reviewPath);
  await loadSavedReviews();
}

async function applySavedEditorialDiff() {
  if (!_activeEditorialDetail?.path) return;
  if (!confirm("Apply the saved edits from this editorial report to the chapter?")) return;
  const res = await api("/api/reviews/apply-diff", {
    method: "POST",
    body: JSON.stringify({ review_path: _activeEditorialDetail.path }),
  });
  toast(`Applied edits to ${res.chapter_path} (score ${res.lint?.quality_score || "?"}/100)`);
  await viewSavedEditorial(_activeEditorialDetail.path);
  await loadSavedReviews();
  await loadEditorialChapter();
}

function viewSavedReview(path, targetId) {
  const item = _cachedReviews.find(r => r.path === path);
  const el = document.getElementById(targetId);
  if (!item || !el) return;
  _activeReviewPath = path;
  renderSavedReviewLists();
  el.innerHTML = `<div style="font-size:0.76rem;color:var(--muted);margin-bottom:8px;">📄 ${esc(item.path)} · ${esc(item.style_label || item.persona || "")}</div>`
    + renderMarkdown(item.content || "");
}

async function _pollReviewJob(jobId, liveBoxId, onDone) {
  const box = document.getElementById(liveBoxId);
  if (box) {
    box.style.display = "flex";
    box.innerHTML = `<strong>⏳ Starting...</strong>`;
  }
  const timer = setInterval(async () => {
    try {
      const j = await api(`/api/augment/jobs/${encodeURIComponent(jobId)}`);
      if (box) {
        const thoughtsHtml = (j.thoughts || []).map(t => `<div>${renderMarkdown(t)}</div>`).join("");
        box.innerHTML = `
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
            <strong style="color:var(--accent);">${esc(j.progress || j.status)}</strong>
            <div style="display:flex;gap:6px;align-items:center;">
              ${j.status === "running" ? `<button class="btn danger sm" onclick="cancelAutopilotJob('${escAttr(jobId)}')">⏹ Stop</button>` : ""}
              <span class="pill ${j.status === "done" ? "pub" : ""}">${esc(j.status)}</span>
            </div>
          </div>
          ${thoughtsHtml}
        `;
      }
      if (j.status === "done" || j.status === "error") {
        clearInterval(timer);
        if (j.status === "done") {
          toast(j.progress || "Completed!");
          if (onDone) await onDone(j);
        } else {
          toast("Job error: " + (j.error || "failed"));
        }
      }
    } catch (e) {
      clearInterval(timer);
    }
  }, 2200);
}

async function runEditorialReviewJob(runAll = false) {
  const path = document.getElementById("editChapterSelect")?.value;
  if (!path) return toast("Select a chapter first");
  const style = runAll ? "all" : (document.getElementById("editStyleSelect")?.value || "de_ai_line_edit");
  const res = await api("/api/ai/editorial-review", {
    method: "POST",
    body: JSON.stringify({
      series_id: currentSeriesId,
      chapter_path: path,
      editor_style: style,
      apply_edits: false,
      skill_ids: workflowStageSkills.stage_5_edit || Array.from(selectedSkillIds),
      model: document.getElementById("aiModel")?.value || "chat-large",
    }),
  });
  _pollReviewJob(res.job_id, "editLiveBox", async (j) => {
    await loadSavedReviews();
    if (j.last_report_path) {
      await viewSavedEditorial(j.last_report_path);
    }
  });
}

async function runReaderReviewJob(runAll = false) {
  const path = document.getElementById("reviewChapterSelect")?.value;
  if (!path) return toast("Select a chapter first");
  const persona = runAll ? "all" : (document.getElementById("reviewPersona")?.value || "Crime Thriller & Suburban Noir Fan");
  const res = await api("/api/ai/reader-review-job", {
    method: "POST",
    body: JSON.stringify({
      series_id: currentSeriesId,
      chapter_path: path,
      persona,
      focus: document.getElementById("reviewFocus")?.value || "",
      skill_ids: workflowStageSkills.stage_6_review || Array.from(selectedSkillIds),
      model: document.getElementById("aiModel")?.value || "chat-large",
    }),
  });
  _pollReviewJob(res.job_id, "reviewLiveBox", async (j) => {
    await loadSavedReviews();
    if (j.last_report_path) {
      viewSavedReview(j.last_report_path, "reviewOutput");
    }
  });
}

// ---------------------------------------------------------------------------
// Site-Wide Stored Uploads Library & Targeted Ontology Augmenter
// ---------------------------------------------------------------------------
function openAugmentModal(tab = "upload") {
  document.getElementById("augmentModal").classList.add("open");
  loadStoredUploads();
  switchAugTab(tab);
}
function closeAugmentModal() {
  document.getElementById("augmentModal").classList.remove("open");
}
function switchAugTab(tab) {
  ["upload", "library", "jobs"].forEach(t => {
    document.getElementById(`aug-tab-${t}`)?.classList.toggle("active", t === tab);
    const p = document.getElementById(`aug-pane-${t}`);
    if (p) p.style.display = t === tab ? "flex" : "none";
  });
  if (tab === "library") loadStoredUploads();
  if (tab === "jobs") loadAugmentJobs();
}
function updateAugCount() {
  const txt = document.getElementById("augText").value.trim();
  const words = txt ? txt.split(/\s+/).length : 0;
  document.getElementById("augWordCount").textContent = `${words.toLocaleString()} words`;
}

async function storeUploadOnly() {
  const btn = document.getElementById("augStoreBtn");
  const fd = new FormData();
  fd.append("series_id", currentSeriesId);
  fd.append("title", document.getElementById("augTitle").value.trim());
  fd.append("text", document.getElementById("augText").value);
  const fileInput = document.getElementById("augFiles");
  for (const f of fileInput.files) fd.append("files", f);

  btn.disabled = true; btn.textContent = "Saving...";
  try {
    const r = await fetch("/api/uploads", { method: "POST", body: fd });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || "Upload failed");
    document.getElementById("augTitle").value = "";
    document.getElementById("augText").value = "";
    fileInput.value = "";
    updateAugCount();
    toast(`Stored "${d.title}" (${d.word_count.toLocaleString()} words)!`);
    switchAugTab("library");
  } catch (e) {
    toast("Upload error: " + e.message);
  } finally {
    btn.disabled = false; btn.textContent = "💾 Save to Stored Uploads (Instant)";
  }
}

async function loadStoredUploads() {
  const data = await api(`/api/uploads?series_id=${encodeURIComponent(currentSeriesId)}`);
  const items = data.uploads || [];
  const badge = document.getElementById("storedUploadCount");
  if (badge) badge.textContent = items.length;
  const wrap = document.getElementById("storedUploadsList");
  if (!wrap) return;
  if (!items.length) {
    wrap.innerHTML = `<div style="color:var(--muted);font-size:0.86rem;padding:12px;">No uploads stored yet. Use <strong>1 · Upload & Store</strong> to save character biographies, outlines, or files first.</div>`;
    return;
  }
  wrap.innerHTML = items.map(u => `
    <div class="card" style="padding:14px;gap:10px;" id="upload-card-${escAttr(u.slug)}">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
        <div>
          <strong style="font-size:0.95rem;">📄 ${esc(u.title)}</strong>
          <div style="font-size:0.76rem;color:var(--muted);">${u.word_count.toLocaleString()} words ${u.files?.length ? "· " + esc(u.files.join(", ")) : ""}</div>
        </div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;">
          <button class="btn sm" onclick="openUploadEditor('${escAttr(u.slug)}')" title="Edit stored upload text and resubmit">✏️ Edit</button>
          <button class="btn sm" onclick="deleteStoredUpload('${escAttr(u.slug)}')" title="All details absorbed? Delete this temporary upload while KEEPING everything created in your characters, locations, and books">✓ Done (Delete Upload)</button>
          <button class="btn danger sm" onclick="unpickAndDeleteUpload('${escAttr(u.slug)}','${escAttr(u.title)}')" title="Remove ideas created by this upload across the entire ontology & RAG, then delete upload">🧶 Unpick & Delete</button>
        </div>
      </div>
      <div style="font-size:0.8rem;color:var(--muted);line-height:1.45;">${esc(u.preview)}...</div>
      <div id="upload-editor-${escAttr(u.slug)}" style="display:none;flex-direction:column;gap:8px;padding-top:6px;border-top:1px solid var(--border);"></div>
      <div style="display:flex;gap:6px;flex-wrap:wrap;">
        <button class="btn primary sm" onclick="processStoredUpload('${escAttr(u.slug)}','augment_series')">🌱 Full 6-Pass (incl. Books & Chs)</button>
        <button class="btn primary sm" onclick="processStoredUpload('${escAttr(u.slug)}','books_chapters')" title="Dynamically ADD, CHANGE, MOVE, or DELETE any Book or Chapter based on this upload">📚 Books & Chapters (Add/Edit/Del)</button>
        <button class="btn sm" onclick="processStoredUpload('${escAttr(u.slug)}','characters')">👤 Characters</button>
        <button class="btn sm" onclick="processStoredUpload('${escAttr(u.slug)}','locations')">📍 Locations</button>
        <button class="btn sm" onclick="processStoredUpload('${escAttr(u.slug)}','relationships')">🔗 Relationships</button>
        <button class="btn sm" onclick="processStoredUpload('${escAttr(u.slug)}','plotlines')">🧵 Plotlines</button>
        <button class="btn sm" onclick="processStoredUpload('${escAttr(u.slug)}','augment_book')">📘 Book Plan</button>
        <button class="btn sm" onclick="processStoredUpload('${escAttr(u.slug)}','index_rag')">📚 Index RAG</button>
      </div>
    </div>
  `).join("");
}

async function openUploadEditor(slug) {
  const box = document.getElementById(`upload-editor-${slug}`);
  if (!box) return;
  if (box.style.display === "flex") {
    box.style.display = "none";
    box.innerHTML = "";
    return;
  }
  const data = await api(`/api/uploads/${encodeURIComponent(slug)}?series_id=${encodeURIComponent(currentSeriesId)}`);
  box.style.display = "flex";
  box.innerHTML = `
    <input type="text" id="upload-edit-title-${escAttr(slug)}" value="${escAttr(data.title || slug)}" placeholder="Upload title" />
    <textarea id="upload-edit-body-${escAttr(slug)}" style="min-height:220px;font-family:var(--mono);font-size:0.82rem;resize:vertical;"></textarea>
    <div style="display:flex;gap:6px;flex-wrap:wrap;">
      <button class="btn primary sm" onclick="saveUploadEdit('${escAttr(slug)}')">💾 Save Changes</button>
      <button class="btn primary sm" onclick="saveUploadEdit('${escAttr(slug)}','augment_series')">💾 Save & Run Full 6-Pass</button>
      <button class="btn sm" onclick="saveUploadEdit('${escAttr(slug)}','books_chapters')">💾 Save & Update Books/Chs</button>
      <button class="btn sm" onclick="openUploadEditor('${escAttr(slug)}')">Cancel</button>
    </div>
  `;
  const ta = document.getElementById(`upload-edit-body-${slug}`);
  if (ta) ta.value = data.body || "";
}

async function saveUploadEdit(slug, runTarget = "") {
  const titleEl = document.getElementById(`upload-edit-title-${slug}`);
  const bodyEl = document.getElementById(`upload-edit-body-${slug}`);
  const title = titleEl ? titleEl.value.trim() : "";
  const body = bodyEl ? bodyEl.value : "";
  if (!body.trim()) return toast("Upload text cannot be empty");
  const res = await api(`/api/uploads/${encodeURIComponent(slug)}`, {
    method: "PUT",
    body: JSON.stringify({ series_id: currentSeriesId, title, body }),
  });
  toast(`Saved "${res.title}" (${res.word_count.toLocaleString()} words)`);
  await loadStoredUploads();
  if (runTarget) {
    await processStoredUpload(slug, runTarget);
  }
}

async function runAutopilot(action, persona = "auto") {
  const labels = {
    master_write_book: "MASTER PIPELINE (Active Book Only): Harmonise World -> Plan Chapters (if needed) -> Ghostwrite all undrafted chapters -> AI Editor Review -> AI Reader Score",
    plan_all_books: "AI-plan all chapters across every book in this series",
    ghostwrite_book: "Ghostwrite ALL undrafted chapters in the active Book (or rewrite chapters with open reviews)",
    ensemble_book: "Multi-model compare/contrast & merge across every chapter in the active Book (writes compare reports to kb/reviews/)",
    audiobook_book: "Synthesise natural British MP3 audiobook chapters for the active Book via Kokoro TTS + Audiobookshelf",
    ghostwrite_series: "Ghostwrite ALL undrafted chapters across EVERY Book in this Series",
    ghostwrite_all_series: "Ghostwrite ALL undrafted chapters across EVERY Series in InkForge",
    editorial_book: "Run Stage 5 De-AI, Ground Rules & Dynamic Continuity Polish across every drafted chapter in the active Book",
    editorial_series: "Run Stage 5 Editorial Review across EVERY drafted Book in this Series",
    editorial_all_series: "Run Stage 5 Editorial Review across EVERY Series & Author in InkForge",
    reconcile_series: "Ghost Editor Full Series Reconcile: auto-renumber all books/chapters and reconcile continuity seams across EVERY book & chapter after dynamic adds, deletes, moves, or changes",
    reader_review_book: "Run Stage 6 Simulated Beta Reader Reviews across every drafted chapter in the active Book",
    reader_review_series: "Run Stage 6 Reader Reviews across EVERY drafted Book in this Series",
    reader_review_all_series: "Run Stage 6 Reader Reviews across EVERY Series & Author in InkForge",
    visual_pack_book: "Generate Cover, Jacket Tease, Synopsis & Chapter Illustrations for the active Book",
    visual_pack_series: "Generate Covers, Jacket Tease, Synopsis & Chapter Illustrations for EVERY drafted Book in this Series",
    visual_pack_all_series: "Generate Covers & Chapter Illustrations for EVERY drafted Book across ALL Series",
  };
  if (!confirm(`Start 1-Click Background Job?\n\n${labels[action] || action}\n\nRuns safely in the background (Cloudflare-proof & restartable—already drafted chapters are skipped).`)) return;
  const res = await api("/api/autopilot/run", {
    method: "POST",
    body: JSON.stringify({
      series_id: currentSeriesId,
      book_id: currentBookId || "",
      action,
      persona,
      segments_per_chapter: 4,
      model: document.getElementById("aiModel")?.value || "smart",
    }),
  });
  toast("Autopilot job started!");
  goView("autopilot");
  pollAugmentJob(res.job_id);
}

async function cancelAutopilotJob(jobId) {
  await api(`/api/autopilot/cancel/${encodeURIComponent(jobId)}`, { method: "POST" });
  toast("Stopping job after current step...");
  loadAutopilotJobsPanel();
  loadAugmentJobs();
}

async function dismissAugmentJob(jobId) {
  await api(`/api/augment/jobs/${encodeURIComponent(jobId)}`, { method: "DELETE" });
  toast("Job dismissed");
  loadAutopilotJobsPanel();
  if (document.getElementById("augmentJobsList")) loadAugmentJobs();
}

async function clearCompletedJobs() {
  const res = await api("/api/augment/jobs/clear", { method: "POST" });
  toast(`Cleared ${res.cleared} completed job${res.cleared === 1 ? "" : "s"}`);
  loadAutopilotJobsPanel();
  if (document.getElementById("augmentJobsList")) loadAugmentJobs();
}

async function loadAutopilotJobsPanel() {
  const data = await api("/api/augment/jobs");
  const wrap = document.getElementById("autopilotJobsPanel");
  if (!wrap) return;
  const jobs = data.jobs || [];
  if (!jobs.length) {
    wrap.innerHTML = `<div style="color:var(--muted);font-size:0.86rem;padding:12px;">No background jobs running yet. Tap any 1-Click action above to start.</div>`;
    return;
  }
  const hasCompleted = jobs.some(j => j.status !== "running");
  const toolbar = hasCompleted
    ? `<div style="display:flex;justify-content:flex-end;margin-bottom:6px;"><button class="btn sm" onclick="clearCompletedJobs()">🧹 Clear Completed</button></div>`
    : "";
  wrap.innerHTML = toolbar + jobs.map(j => `
    <div class="card" style="padding:12px;gap:6px;">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
        <strong>${esc(j.title || j.job_id)} <span class="pill">${esc(j.target || "job")}</span></strong>
        <div style="display:flex;gap:6px;align-items:center;">
          ${j.status === "running"
            ? `<button class="btn danger sm" onclick="cancelAutopilotJob('${escAttr(j.job_id)}')">⏹ Stop</button>`
            : `<button class="btn sm" onclick="dismissAugmentJob('${escAttr(j.job_id)}')" title="Mark as read and remove from list">✓ Dismiss</button>`}
          <span class="pill ${j.status === "done" ? "pub" : ""}">${esc(j.status)}</span>
        </div>
      </div>
      <div style="font-size:0.82rem;color:var(--accent);">${esc(j.progress || "")}</div>
      ${j.summary ? `<div class="output-box" style="max-height:160px;">${esc(j.summary)}</div>` : ""}
    </div>
  `).join("");
}

async function runPreGhostwriteHarmonise(scope = "all") {
  if (!confirm("Run Pre-Ghostwrite Harmonisation?\n\nLiteLLM will weave all stitched 'Augmented' sections into seamless, clean, human-readable prose across your Characters, Locations, Relationships, Plotlines & Series Bible (enforcing Ground Rules).")) return;
  const res = await api("/api/ai/harmonise", {
    method: "POST",
    body: JSON.stringify({
      series_id: currentSeriesId,
      scope,
      model: document.getElementById("aiModel")?.value || "planner-deep",
    }),
  });
  toast("Pre-Ghostwrite Harmonisation started in background!");
  openAugmentModal("jobs");
  pollAugmentJob(res.job_id);
}

async function unpickAndDeleteUpload(slug, title) {
  if (!confirm(`Unpick "${title}"?\n\nThis will:\n1. Remove files created exclusively by this upload\n2. Surgically strip its '## Augmented (${title})' sections from existing Characters, Locations, Relationships, Plotlines & Books\n3. Purge its pgvector RAG chunks\n4. Delete the stored upload.`)) return;
  const res = await api(`/api/uploads/${encodeURIComponent(slug)}/unpick?series_id=${encodeURIComponent(currentSeriesId)}`, { method: "POST" });
  toast(res.summary);
  await loadStoredUploads();
  await refreshSeriesCatalog();
  await reloadActiveView();
}

async function deleteStoredUpload(slug) {
  if (!confirm("Delete this stored upload?")) return;
  await api(`/api/uploads/${encodeURIComponent(slug)}?series_id=${encodeURIComponent(currentSeriesId)}`, { method: "DELETE" });
  loadStoredUploads();
}

async function promptEditBook() {
  if (!currentBookId) return toast("Select a book first");
  const curSeries = seriesList.find(s => s.series_id === currentSeriesId);
  const curBook = curSeries?.books?.find(b => b.book_id === currentBookId);
  const newTitle = prompt("New Book Title:", curBook?.title || "");
  if (newTitle === null) return;
  const newNumStr = prompt("Book Number (order in series):", String(curBook?.book_number || 1));
  if (newNumStr === null) return;
  const payload = {};
  if (newTitle.trim()) payload.title = newTitle.trim();
  if (newNumStr.trim() && !isNaN(Number(newNumStr))) payload.book_number = Number(newNumStr);
  await api(`/api/books/${encodeURIComponent(currentSeriesId)}/${encodeURIComponent(currentBookId)}`, {
    method: "PATCH",
    body: JSON.stringify(payload),
  });
  toast("Book updated!");
  await refreshSeriesCatalog();
  await reloadActiveView();
}

async function promptDeleteBook() {
  if (!currentBookId) return toast("Select a book first");
  if (!confirm(`Delete Book "${currentBookId}"?\n\nA full backup snapshot is automatically saved in kb/.trash/ before deletion.`)) return;
  await api(`/api/books/${encodeURIComponent(currentSeriesId)}/${encodeURIComponent(currentBookId)}`, { method: "DELETE" });
  toast(`Deleted book ${currentBookId} (backed up in kb/.trash/)`);
  currentBookId = "";
  currentFilePath = "";
  await refreshSeriesCatalog();
  await reloadActiveView();
}

async function renumberActiveBook() {
  if (!currentBookId) return toast("Select a book first");
  const res = await api(`/api/books/${encodeURIComponent(currentSeriesId)}/${encodeURIComponent(currentBookId)}/renumber`, { method: "POST" });
  toast(`Renumbered ${res.count} chapters cleanly (1..${res.count})`);
  await refreshSeriesCatalog();
  await reloadActiveView();
}

async function promptEditOrMoveChapter() {
  if (!currentFilePath || !currentFilePath.includes("/chapters/")) return toast("Select a chapter first");
  const newTitle = prompt("Chapter Title (leave blank to keep current):", "");
  if (newTitle === null) return;
  const newNumStr = prompt("Chapter Number (leave blank to keep current):", "");
  if (newNumStr === null) return;
  const curSeries = seriesList.find(s => s.series_id === currentSeriesId);
  const bookIds = (curSeries?.books || []).map(b => b.book_id).join(", ");
  const targetBook = prompt(`Move to another Book ID? Leave blank to stay in current book.\nAvailable: ${bookIds}`, "");
  if (targetBook === null) return;
  const payload = { series_id: currentSeriesId, chapter_path: currentFilePath };
  if (newTitle.trim()) payload.title = newTitle.trim();
  if (newNumStr.trim() && !isNaN(Number(newNumStr))) payload.chapter_number = Number(newNumStr);
  if (targetBook.trim()) payload.target_book_id = targetBook.trim();
  const res = await api("/api/chapters", { method: "PATCH", body: JSON.stringify(payload) });
  currentFilePath = res.path;
  toast("Chapter updated!");
  await refreshSeriesCatalog();
  await reloadActiveView();
}

async function promptDeleteCurrentChapter() {
  if (!currentFilePath || !currentFilePath.includes("/chapters/")) return toast("Select a chapter first");
  if (!confirm(`Delete chapter "${currentFilePath}"?\n\nA backup is saved in kb/.trash/ and remaining chapters will auto-renumber.`)) return;
  await api("/api/chapters", {
    method: "DELETE",
    body: JSON.stringify({ series_id: currentSeriesId, chapter_path: currentFilePath, renumber: true }),
  });
  toast("Chapter deleted & remaining chapters renumbered!");
  currentFilePath = "";
  await refreshSeriesCatalog();
  await reloadActiveView();
}

async function processStoredUpload(slug, target) {
  const res = await api(`/api/uploads/${encodeURIComponent(slug)}/process`, {
    method: "POST",
    body: JSON.stringify({
      series_id: currentSeriesId,
      book_id: currentBookId || "",
      target,
      model: document.getElementById("aiModel")?.value || "planner-deep",
    }),
  });
  toast(`Started background job: ${target}`);
  switchAugTab("jobs");
  pollAugmentJob(res.job_id);
}

async function loadAugmentJobs() {
  const data = await api("/api/augment/jobs");
  const wrap = document.getElementById("augmentJobsList");
  if (!wrap) return;
  const jobs = data.jobs || [];
  if (!jobs.length) {
    wrap.innerHTML = `<div style="color:var(--muted);font-size:0.86rem;padding:12px;">No active or recent jobs.</div>`;
    return;
  }
  const hasCompleted = jobs.some(j => j.status !== "running");
  const toolbar = hasCompleted
    ? `<div style="display:flex;justify-content:flex-end;margin-bottom:6px;"><button class="btn sm" onclick="clearCompletedJobs()">🧹 Clear Completed</button></div>`
    : "";
  wrap.innerHTML = toolbar + jobs.map(j => `
    <div class="card" style="padding:12px;gap:6px;">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
        <strong>${esc(j.title || j.job_id)} <span class="pill">${esc(j.target || "augment")}</span></strong>
        <div style="display:flex;gap:6px;align-items:center;">
          ${j.status === "running"
            ? `<button class="btn danger sm" onclick="cancelAutopilotJob('${escAttr(j.job_id)}')">⏹ Stop</button>`
            : `<button class="btn sm" onclick="dismissAugmentJob('${escAttr(j.job_id)}')" title="Mark as read and remove from list">✓ Dismiss</button>`}
          <span class="pill ${j.status === "done" ? "pub" : ""}">${esc(j.status)}</span>
        </div>
      </div>
      <div style="font-size:0.82rem;color:var(--accent);">${esc(j.progress || "")}</div>
      ${j.summary ? `<div class="output-box" style="max-height:150px;">${esc(j.summary)}</div>` : ""}
    </div>
  `).join("");
}

async function pollAugmentJob(jobId) {
  while (true) {
    await new Promise(r => setTimeout(r, 3000));
    try {
      const jd = await api(`/api/augment/jobs/${jobId}`);
      if (document.getElementById("augmentModal").classList.contains("open")) loadAugmentJobs();
      if (currentActiveView === "autopilot") loadAutopilotJobsPanel();
      if (jd.status !== "running") {
        toast(jd.status === "done" ? "Upload processing complete!" : "Job failed: " + jd.error);
        await refreshSeriesCatalog();
        await reloadActiveView();
        break;
      }
    } catch { break; }
  }
}

function esc(s) { return String(s || "").replace(/[&<>]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c])); }
const escapeHtml = esc;
function escAttr(s) { return esc(s).replace(/"/g, "&quot;"); }

// ---------------------------------------------------------------------------
// Top-Level Author Personas (Above Series: Consistent Avatar, Media & Voice)
// ---------------------------------------------------------------------------
let currentAuthorId = "";
let authorsList = [];

async function loadAuthors() {
  try {
    const res = await api("/api/authors");
    authorsList = res.authors || [];
    const sel = document.getElementById("authorSelect");
    if (sel) {
      sel.innerHTML = authorsList.length
        ? authorsList.map(a => `<option value="${escAttr(a.id)}">${esc(a.pen_name)}</option>`).join("")
        : `<option value="">No Authors</option>`;
      if (currentAuthorId && authorsList.some(a => a.id === currentAuthorId)) sel.value = currentAuthorId;
      else if (authorsList.length) currentAuthorId = authorsList[0].id;
    }
    const listEl = document.getElementById("authorList");
    if (listEl) {
      listEl.className = "list-items";
      listEl.innerHTML = authorsList.map(a => `
        <div class="item-card ${a.id === currentAuthorId ? "active" : ""}" onclick="selectAuthor('${escAttr(a.id)}', false, true)">
          <div style="display:flex;gap:10px;align-items:center;min-width:0;flex:1;">
            ${a.avatar_url ? `<img src="${escAttr(a.avatar_url)}" style="width:34px;height:34px;border-radius:50%;object-fit:cover;flex-shrink:0;">` : `<span style="flex-shrink:0;">🎭</span>`}
            <div class="item-main">
              <div class="item-title">${esc(a.pen_name)}</div>
              <div class="item-sub">${esc((a.linked_series || []).join(", ") || "Unlinked")}</div>
            </div>
          </div>
          <span class="item-chev">›</span>
        </div>
      `).join("") || `<div style="color:var(--muted);padding:10px;">Click + Author to create your first pen name.</div>`;
    }
    if (currentAuthorId) await selectAuthor(currentAuthorId);
    syncSeriesAuthorVoice();
  } catch (e) {
    console.warn("Author load warning:", e);
  }
}

let _selectingAuthor = false;

async function onAuthorChange(aid) {
  currentAuthorId = aid;
  renderSeriesSelectForAuthor();
  const a = authorsList.find(x => x.id === aid);
  const linked = Array.isArray(a?.linked_series) ? a.linked_series.filter(Boolean) : [];
  const targetSeries = (linked.length && allSeriesData.some(s => linked.includes(s.series_id)))
    ? (linked.includes(currentSeriesId) ? currentSeriesId : linked.find(id => allSeriesData.some(s => s.series_id === id)))
    : currentSeriesId;
  if (targetSeries && targetSeries !== currentSeriesId) {
    currentSeriesId = targetSeries;
    const sSel = document.getElementById("seriesSelect");
    if (sSel) sSel.value = targetSeries;
    await onSeriesChange(targetSeries);
  }
  if (currentActiveView === "authors" && !_selectingAuthor) {
    await selectAuthor(aid, true);
  }
}

function switchAuthorTab(tab) {
  const isGallery = tab === "gallery";
  document.getElementById("authorTabProfile")?.classList.toggle("active", !isGallery);
  document.getElementById("authorTabGallery")?.classList.toggle("active", isGallery);
  const p = document.getElementById("authorPaneProfile");
  const g = document.getElementById("authorPaneGallery");
  if (p) p.style.display = isGallery ? "none" : "flex";
  if (g) g.style.display = isGallery ? "flex" : "none";
}

function calcAgeFromDob(dobStr, fallbackAge) {
  const s = String(dobStr || "").trim();
  if (s) {
    const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(s);
    if (m) {
      const y = parseInt(m[1], 10), mo = parseInt(m[2], 10), d = parseInt(m[3], 10);
      const now = new Date();
      let age = now.getUTCFullYear() - y;
      if ((now.getUTCMonth() + 1) < mo || ((now.getUTCMonth() + 1) === mo && now.getUTCDate() < d)) age--;
      if (age >= 0 && age <= 120) return String(age);
    }
  }
  return String(fallbackAge || "").trim();
}

function updateAuthorAgeDisplay(fallbackAge) {
  const dob = document.getElementById("authDob")?.value || "";
  const age = calcAgeFromDob(dob, fallbackAge);
  const el = document.getElementById("authAgeCalc");
  if (el) el.textContent = age ? `Age: ${age}` : "Age: —";
}

async function selectAuthor(aid, skipSeriesSync = false, userClicked = false) {
  if (_selectingAuthor) return;
  _selectingAuthor = true;
  try {
    currentAuthorId = aid;
    if (userClicked) mobileShowDetail();
    const sel = document.getElementById("authorSelect");
    if (sel) sel.value = aid;
    document.querySelectorAll("#authorList .item-card").forEach(el => {
      const fn = el.getAttribute("onclick") || "";
      el.classList.toggle("active", fn.includes(`'${aid}'`));
    });
    renderSeriesSelectForAuthor();
    const aObj = authorsList.find(x => x.id === aid);
    if (!skipSeriesSync && aObj && aObj.linked_series && aObj.linked_series.length && !aObj.linked_series.includes(currentSeriesId)) {
      const match = aObj.linked_series.find(id => allSeriesData.some(s => s.series_id === id));
      if (match) {
        currentSeriesId = match;
        const sSel = document.getElementById("seriesSelect");
        if (sSel) sSel.value = match;
        await onSeriesChange(match);
      }
    }
    const data = await api(`/api/authors/${encodeURIComponent(aid)}`);
  const m = data.meta || {};
  const h = m.handles || {};
  document.getElementById("authPenName").value = m.pen_name || aid;
  document.getElementById("authPronouns").value = m.pronouns || "";
  document.getElementById("authDob").value = m.dob || "";
  updateAuthorAgeDisplay(m.age || "");
  document.getElementById("authLocation").value = m.location || "";
  document.getElementById("authLinkedSeries").value = (m.linked_series || []).join(", ");
  document.getElementById("authSubstackName").value = m.substack_name || "";
  document.getElementById("authSubstackUrl").value = m.substack_url || "";
  document.getElementById("authSubstackEmail").value = m.substack_post_email || "";
  document.getElementById("authSubstackSid").value = m.substack_sid || "";
  document.getElementById("authInstagram").value = h.instagram || "";
  document.getElementById("authBluesky").value = h.bluesky || "";
  document.getElementById("authTiktok").value = h.tiktok || "";
  document.getElementById("authWebsite").value = h.website || "";
  document.getElementById("authVoiceTts").value = m.voice_tts_id || "vv_emma";
  document.getElementById("authAvatarSeed").value = m.avatar_seed || 48291037;
  document.getElementById("authVisualDna").value = m.visual_dna_prompt || "";
  document.getElementById("authBody").value = data.body || "";

  const avImg = document.getElementById("authorAvatarImg");
  const avPh = document.getElementById("authorAvatarPlaceholder");
  if (data.avatar_url) {
    avImg.src = data.avatar_url + "?t=" + Date.now();
    avImg.style.display = "block";
    avPh.style.display = "none";
  } else {
    avImg.style.display = "none";
    avPh.style.display = "flex";
  }

  const mediaItems = data.media || [];
  const cntEl = document.getElementById("authorMediaCount");
  if (cntEl) cntEl.textContent = String(mediaItems.length);
  const gal = document.getElementById("authorMediaGallery");
  if (gal) {
    gal.innerHTML = mediaItems.length ? mediaItems.map(item => {
      if (item.kind === "video") {
        return `<div class="card" style="padding:8px;width:240px;"><video controls src="${escAttr(item.url)}" style="width:100%;border-radius:6px;"></video><small>${esc(item.filename)}</small></div>`;
      }
      if (item.kind === "audio") {
        return `<div class="card" style="padding:8px;width:240px;"><audio controls src="${escAttr(item.url)}" style="width:100%;"></audio><small>${esc(item.filename)}</small></div>`;
      }
      return `<div class="card" style="padding:8px;width:180px;"><img src="${escAttr(item.url)}" style="width:100%;height:160px;object-fit:cover;border-radius:6px;"><small>${esc(item.filename)}</small></div>`;
    }).join("") : `<div style="color:var(--muted);padding:12px;">No media uploaded yet.</div>`;
  }
  } finally {
    _selectingAuthor = false;
  }
}

async function saveAuthor() {
  if (!currentAuthorId) return toast("Select or create an author first");
  const linked = document.getElementById("authLinkedSeries").value.split(",").map(s => s.trim()).filter(Boolean);
  await api(`/api/authors/${encodeURIComponent(currentAuthorId)}`, {
    method: "PUT",
    body: JSON.stringify({
      pen_name: document.getElementById("authPenName").value.trim(),
      pronouns: document.getElementById("authPronouns").value.trim(),
      dob: document.getElementById("authDob").value.trim(),
      location: document.getElementById("authLocation").value.trim(),
      linked_series: linked,
      avatar_image: (authorsList.find(a => a.id === currentAuthorId)?.avatar_image) || "author_profile_helena_drake.png",
      avatar_seed: parseInt(document.getElementById("authAvatarSeed").value || "48291037", 10),
      visual_dna_prompt: document.getElementById("authVisualDna").value.trim(),
      voice_tts_id: document.getElementById("authVoiceTts").value,
      substack_name: document.getElementById("authSubstackName").value.trim(),
      substack_url: document.getElementById("authSubstackUrl").value.trim(),
      substack_post_email: document.getElementById("authSubstackEmail").value.trim(),
      substack_sid: document.getElementById("authSubstackSid").value.trim(),
      handles: {
        substack: document.getElementById("authSubstackUrl").value.trim(),
        instagram: document.getElementById("authInstagram").value.trim(),
        bluesky: document.getElementById("authBluesky").value.trim(),
        tiktok: document.getElementById("authTiktok").value.trim(),
        website: document.getElementById("authWebsite").value.trim(),
      },
      body: document.getElementById("authBody").value,
    }),
  });
  toast("Author Persona saved!");
  await loadAuthors();
}

async function promptNewAuthor() {
  const name = prompt("New Pen Name (e.g. Helena Drake):");
  if (!name || !name.trim()) return;
  const created = await api("/api/authors", {
    method: "POST",
    body: JSON.stringify({ pen_name: name.trim(), linked_series: [currentSeriesId].filter(Boolean) }),
  });
  currentAuthorId = created.id;
  await loadAuthors();
  toast(`Created Author Persona: ${name.trim()}`);
}

async function uploadAuthorMedia(input) {
  if (!currentAuthorId || !input.files?.length) return;
  const fd = new FormData();
  fd.append("file", input.files[0]);
  const setAvatar = document.getElementById("authorSetAsAvatar")?.checked ? "true" : "false";
  const r = await fetch(`/api/authors/${encodeURIComponent(currentAuthorId)}/media?set_as_avatar=${setAvatar}`, { method: "POST", body: fd });
  if (!r.ok) return toast("Upload failed");
  input.value = "";
  toast("Media uploaded to Author Persona!");
  await loadAuthors();
}

async function auditionAuthorVoice() {
  const voice = document.getElementById("authVoiceTts")?.value || "vv_emma";
  const btn = document.getElementById("auditionVoiceBtn");
  const orig = btn ? btn.textContent : "";
  if (btn) { btn.disabled = true; btn.textContent = "🔊 Loading..."; }
  toast(`Auditioning ${voice}...`);
  try {
    const res = await api("/api/audio/preview", {
      method: "POST",
      body: JSON.stringify({ voice }),
    });
    const p = document.getElementById("authorAudioPlayer");
    if (p) {
      p.src = res.url + "?t=" + Date.now();
      p.style.display = "block";
      p.play().catch(() => {});
    }
    toast(`Playing ${voice}${res.cached ? " (cached)" : ""}`);
  } catch (e) {
    toast("Voice audition error: " + e.message);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = orig; }
  }
}

function syncSeriesAuthorVoice() {
  const sel = document.getElementById("ttsVoiceSelect");
  if (!sel || !authorsList?.length) return;
  const linked = authorsList.find(a => Array.isArray(a.linked_series) && a.linked_series.includes(currentSeriesId)) || authorsList[0];
  if (linked?.voice_tts_id && Array.from(sel.options).some(o => o.value === linked.voice_tts_id)) {
    sel.value = linked.voice_tts_id;
  }
}

async function narrateAuthorBio() {
  if (!currentAuthorId) return;
  await saveAuthor();
  const v = document.getElementById("authVoiceTts")?.value || "vv_emma";
  toast(`Synthesising Author Bio voice sample via ${v.startsWith("vv_") ? "VibeVoice" : "Kokoro"}...`);
  const res = await api(`/api/authors/${encodeURIComponent(currentAuthorId)}/narrate-bio`, { method: "POST" });
  const p = document.getElementById("authorAudioPlayer");
  if (p) { p.src = res.url + "?t=" + Date.now(); p.style.display = "block"; p.play().catch(() => {}); }
  await selectAuthor(currentAuthorId);
  toast(`Author voice sample ready (${res.voice})!`);
}

function copyAuthorVisualDna() {
  const dna = document.getElementById("authVisualDna")?.value.trim() || "";
  const seed = document.getElementById("authAvatarSeed")?.value.trim() || "48291037";
  const full = `${dna} --seed ${seed}`;
  navigator.clipboard?.writeText(full).then(
    () => toast("Copied locked Visual DNA Prompt & Seed!"),
    () => prompt("Copy Visual DNA Prompt & Seed:", full)
  );
}

async function generateAuthorAvatar() {
  if (!currentAuthorId) return toast("Select an author first");
  await saveAuthor();
  try {
    const res = await api(`/api/authors/${encodeURIComponent(currentAuthorId)}/generate-avatar`, { method: "POST" });
    if (res.ok && res.url) {
      toast("Master Avatar generated!");
      await loadAuthors();
    }
  } catch (e) {
    copyAuthorVisualDna();
    toast("No local image server configured — copied locked Visual DNA Prompt & Seed so you can paste & upload!");
  }
}

loadAuthors();
init();

async function autoPublishSubstack(publishLive) {
  const path = document.getElementById("substackChapterSelect")?.value;
  if (!path) return toast("Select a chapter first");
  if (publishLive && !confirm("Publish this chapter LIVE to Substack subscribers?")) return;
  try {
    const res = await api("/api/substack/publish", {
      method: "POST",
      body: JSON.stringify({
        series_id: currentSeriesId,
        chapter_path: path,
        author_id: currentAuthorId || "",
        publish_live: !!publishLive,
      }),
    });
    document.getElementById("substackPreview").textContent = JSON.stringify(res, null, 2);
    toast(`Substack ${res.status} via ${res.method}!`);
  } catch (e) {
    toast("Substack publish error: " + e.message);
  }
}

let cachedSubstackKit = null;
async function copyKitSection(key) {
  if (!currentAuthorId) return toast("Select an author first");
  try {
    if (!cachedSubstackKit || cachedSubstackKit._aid !== currentAuthorId) {
      cachedSubstackKit = await api(`/api/authors/${encodeURIComponent(currentAuthorId)}/substack-kit`);
      cachedSubstackKit._aid = currentAuthorId;
    }
    const txt = cachedSubstackKit[key] || "";
    const prev = document.getElementById("authorSubstackKitPreview");
    if (prev) prev.textContent = txt || "(Empty section)";
    if (!txt) return toast("Section empty");
    await navigator.clipboard?.writeText(txt);
    toast(`Copied ${key.replace("_", " ")} to clipboard!`);
  } catch (e) {
    toast("Copy kit error: " + e.message);
  }
}

async function pushSubstackWelcome() {
  if (!currentAuthorId) return toast("Select an author first");
  try {
    const res = await api(`/api/substack/push-welcome?author_id=${encodeURIComponent(currentAuthorId)}`, { method: "POST" });
    const prev = document.getElementById("authorSubstackKitPreview");
    if (prev) prev.textContent = `Draft created on Substack: ${res.pub_url}`;
    toast("Start Here Welcome Post pushed to Substack Drafts!");
  } catch (e) {
    toast("Substack welcome push error: " + e.message);
  }
}

// ---------------------------------------------------------------------------
// Unified Background Jobs Screen (Book/Media Creation + Research Workers + Research Queue)
// ---------------------------------------------------------------------------
let currentJobsFilter = "all";
let lastUnifiedJobsData = null;

function setJobsFilter(filter, btnEl) {
  currentJobsFilter = filter;
  document.querySelectorAll("[data-jfilter]").forEach(b => b.classList.toggle("primary", b === btnEl));
  renderUnifiedJobs();
}

async function loadUnifiedJobs(badgeOnly = false) {
  try {
    const scopeSeries = document.getElementById("jobsScopeSeries")?.checked ? currentSeriesId : "";
    const data = await api(`/api/jobs?series_id=${encodeURIComponent(scopeSeries)}`);
    lastUnifiedJobsData = data;
    const badge = document.getElementById("jobsUnreadBadge");
    if (badge) {
      const cnt = data.unread_count || 0;
      badge.textContent = cnt;
      badge.style.display = cnt > 0 ? "inline-block" : "none";
    }
    if (!badgeOnly && currentActiveView === "jobs") {
      renderUnifiedJobs();
      loadJobsSchedules();
    }
  } catch (e) {
    if (!badgeOnly) {
      console.warn("loadUnifiedJobs:", e);
      const box = document.getElementById("unifiedJobsContainer");
      if (box && currentActiveView === "jobs") {
        box.innerHTML = `<div class="card" style="padding:16px;color:#f87171;">Error loading jobs: ${esc(e.message || e)}</div>`;
      }
    }
  }
}

function renderUnifiedJobs() {
  const data = lastUnifiedJobsData;
  if (!data) return;
  const ms = data.media_summary || {};
  const worker = data.worker_jobs || [];
  const studio = data.studio_jobs || [];
  const media = data.media_jobs || [];

  const toggleBtn = document.getElementById("jobsWorkerToggleBtn");
  if (toggleBtn) {
    toggleBtn.textContent = ms.worker_paused ? "▶️ Resume Research Worker" : "⏸️ Pause Research Worker";
  }

  const runningStudio = studio.filter(j => j.status === "running").length;
  const activeCount = runningStudio + (ms.processing || 0);
  const queuedCount = ms.queued || 0;
  const remChunks = Math.max(0, (ms.total_chunks || 0) - (ms.embedded_chunks || 0));
  const errCount = studio.filter(j => ["error", "interrupted"].includes(j.status)).length + (ms.error || 0);
  const strip = document.getElementById("jobsQueueStrip");
  if (strip) {
    // Hide the duplicate static filter button row rendered lower down in index.html
    document.querySelectorAll("[data-jfilter]").forEach(btn => {
      const row = btn.parentElement;
      if (row && row.id !== "jobsQueueStrip") row.style.display = "none";
    });
    const pillBtn = (filterKey, label, color) => {
      const isAct = currentJobsFilter === filterKey;
      const style = isAct
        ? `background:${color};color:#0b0d12;border-color:${color};font-weight:700;cursor:pointer;`
        : `border-color:${color};color:${color};cursor:pointer;background:transparent;`;
      return `<button class="btn sm" data-strip-filter="${filterKey}" style="${style}" onclick="setJobsFilter('${filterKey}', this)">${label}</button>`;
    };
    strip.innerHTML = [
      pillBtn("all", `All`, "#e5e7eb"),
      pillBtn("active", `🟢 Active: ${activeCount.toLocaleString()}`, "#f59e0b"),
      pillBtn("queued", `📥 Queued: ${queuedCount.toLocaleString()}`, "#60a5fa"),
      pillBtn("transcribe", `🎙️ Indexed: ${(ms.ready || 0).toLocaleString()}`, "#4ade80"),
      pillBtn("embed", `🧠 Embed (${remChunks.toLocaleString()} left)`, "#38bdf8"),
      pillBtn("error", `🔴 Errors: ${errCount}`, errCount ? "#f87171" : "#9ca3af"),
      pillBtn("unread", `🔔 Unread: ${data.unread_count || 0}`, (data.unread_count || 0) ? "#fbbf24" : "#9ca3af"),
      `<label style="margin-left:auto;font-size:0.8rem;color:var(--muted);display:flex;align-items:center;gap:6px;cursor:pointer;">
        <input type="checkbox" id="jobsScopeSeriesStrip" ${document.getElementById("jobsScopeSeries")?.checked ? "checked" : ""} onchange="const orig=document.getElementById('jobsScopeSeries');if(orig)orig.checked=this.checked;loadUnifiedJobs();" /> Active series only
      </label>`,
    ].join("");
  }

  const filterItem = item => {
    const st = item.status;
    if (currentJobsFilter === "active") return item._kind !== "worker" && ["running", "processing"].includes(st);
    if (currentJobsFilter === "queued") return st === "queued";
    if (currentJobsFilter === "scheduled") return st === "scheduled" || !!item.depends_on;
    if (currentJobsFilter === "transcribe") return item.job_type === "transcribe" || item.job_type === "extract" || item.job_id === "media-transcriber";
    if (currentJobsFilter === "embed") return item.job_type === "embed" || item.job_id === "research-embedder";
    if (currentJobsFilter === "error") return ["error", "interrupted", "blocked"].includes(st);
    if (currentJobsFilter === "unread") return !item.acknowledged && ["done", "ready", "error", "interrupted"].includes(st);
    return true;
  };

  const studioFiltered = studio.map(j => ({ ...j, _kind: "studio" })).filter(filterItem);
  const workerFiltered = worker.map(w => ({ ...w, _kind: "worker" })).filter(filterItem);
  // In "all" view, show only active/queued/error media rows so finished history never floods the screen
  const mediaFiltered = media.map(m => ({ ...m, _kind: "media" })).filter(m => {
    if (!filterItem(m)) return false;
    if (currentJobsFilter === "all") return ["queued", "processing", "running", "error", "blocked"].includes(m.status);
    return true;
  });

  const box = document.getElementById("unifiedJobsContainer");
  if (!box) return;
  if (!studioFiltered.length && !workerFiltered.length && !mediaFiltered.length) {
    box.innerHTML = `<div class="card" style="padding:18px;color:var(--muted);">Clean — no jobs match this filter.</div>`;
    return;
  }

  const statusColor = st => {
    if (st === "running" || st === "processing") return "#f59e0b";
    if (st === "queued") return "#60a5fa";
    if (st === "scheduled") return "#38bdf8";
    if (st === "paused") return "#a855f7";
    if (st === "done" || st === "ready") return "#4ade80";
    if (st === "error" || st === "interrupted" || st === "blocked") return "#f87171";
    return "#9ca3af";
  };

  const renderCard = item => {
    const isWorker = item._kind === "worker";
    const isStudio = item._kind === "studio";
    const id = item.job_id;
    const mediaId = item.id || id;
    const st = item.status || "unknown";
    const acked = !!item.acknowledged;
    const tag = isWorker
      ? "⚙️ Worker"
      : (isStudio
        ? "🤖 Book / Studio"
        : (item.job_type === "embed"
          ? "🧠 Embed"
          : (item.job_type === "transcribe" ? "🎙️ Transcribe" : "📄 Extract")));
    const progressLine = item.progress || `Chunks: ${item.embedded_chunks || 0}/${item.total_chunks || item.chunk_count || 0} embedded`;
    const depBadge = item.depends_on_title
      ? `<span class="pill" style="font-size:0.7rem;color:#38bdf8;border-color:#38bdf8;">↳ Depends on: ${escapeHtml(item.depends_on_title)}</span>`
      : "";
    const pctBar = (typeof item.pct === "number")
      ? `<div style="height:6px;background:rgba(255,255,255,0.08);border-radius:4px;overflow:hidden;margin-top:4px;"><div style="height:100%;width:${Math.min(100, Math.max(0, item.pct))}%;background:${statusColor(st)};"></div></div>`
      : "";
    const detailText = item.error ? `ERROR: ${item.error}\n${item.summary || ""}` : (item.summary || item.source_path || "");

    return `
      <div class="card" style="padding:14px 16px;gap:8px;opacity:${acked ? "0.68" : "1"};border-left:4px solid ${statusColor(st)};">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;">
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
            <span class="pill" style="font-size:0.72rem;">${tag}</span>
            <strong>${escapeHtml(item.title || id)}</strong>
            <span class="pill" style="font-size:0.72rem;color:${statusColor(st)};border-color:${statusColor(st)};">${escapeHtml(st.toUpperCase())}</span>
            ${depBadge}
            ${item.series_id ? `<span style="font-size:0.74rem;color:var(--muted);">${escapeHtml(item.series_id)}</span>` : ""}
            ${acked ? `<span style="font-size:0.72rem;color:var(--muted);">✓ Read</span>` : ""}
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap;">
            ${isWorker ? `<button class="btn sm" onclick="toggleWorkerFromJobs()">${item.worker_paused ? "▶️ Resume" : "⏸️ Pause"}</button>` : ""}
            ${isStudio && st === "running" ? `<button class="btn danger sm" onclick="cancelAutopilot('${id}');setTimeout(loadUnifiedJobs,600)">⏹ Stop</button>` : ""}
            ${isStudio && item.can_resume ? `<button class="btn primary sm" onclick="resumeStudioJob('${id}')">▶️ Resume</button>` : ""}
            ${!isWorker && !isStudio && st === "error" ? `<button class="btn primary sm" onclick="retryMediaJob('${mediaId}')">🔄 Retry</button>` : ""}
            ${!isWorker && !acked && ["done", "ready", "error", "interrupted"].includes(st) ? `<button class="btn sm" onclick="acknowledgeJob('${item._kind}', '${mediaId}')">✓ Mark Read</button>` : ""}
            ${isStudio && st !== "running" ? `<button class="btn sm" onclick="dismissStudioJob('${id}')">✕</button>` : ""}
          </div>
        </div>
        <div style="font-size:0.82rem;color:var(--muted);">${escapeHtml(progressLine)}${pctBar}</div>
        ${detailText ? `<details ${item.error ? "open" : ""}><summary style="cursor:pointer;font-size:0.78rem;color:var(--accent);">View output / details</summary><pre style="white-space:pre-wrap;font-size:0.76rem;margin:6px 0 0;max-height:220px;overflow:auto;background:rgba(0,0,0,0.22);padding:8px;border-radius:6px;">${escapeHtml(detailText)}</pre></details>` : ""}
      </div>
    `;
  };

  const section = (title, subtitle, color, items) => items.length ? `
    <div style="display:flex;flex-direction:column;gap:8px;padding:10px 12px;border:1px solid ${color}44;border-left:4px solid ${color};border-radius:10px;background:rgba(255,255,255,0.015);">
      <div style="display:flex;justify-content:space-between;align-items:baseline;flex-wrap:wrap;gap:6px;">
        <strong style="font-size:0.86rem;letter-spacing:0.04em;text-transform:uppercase;color:${color};">${title} (${items.length})</strong>
        <span style="font-size:0.76rem;color:var(--muted);">${subtitle}</span>
      </div>
      ${items.map(renderCard).join("")}
    </div>` : "";

  box.innerHTML = [
    section("⚡ Active Book & Media Jobs", "Ghostwriting, Ensemble, Editorial, Reader, Audio, Images, Avatars & Videos", "#f59e0b", studioFiltered),
    section("🌐 Site-Wide Research Workers", "Global Research Transcriber & pgvector Embedder (independent of books)", "#38bdf8", workerFiltered),
    section("🔬 Research Ingestion Queue", "Transcriptions, Extractions & Embeddings — queued, active, or errored only", "#60a5fa", mediaFiltered),
  ].filter(Boolean).join("");
}

async function acknowledgeJob(kind, id) {
  await api(`/api/jobs/${encodeURIComponent(kind)}/${encodeURIComponent(id)}/ack`, { method: "POST" });
  loadUnifiedJobs();
}

async function acknowledgeAllJobs() {
  await api("/api/jobs/ack-all", { method: "POST" });
  toast("All finished/errored jobs marked as read");
  loadUnifiedJobs();
}

async function retryMediaJob(id) {
  await api(`/api/jobs/media/${encodeURIComponent(id)}/retry`, { method: "POST" });
  toast("Re-queued media item for worker");
  loadUnifiedJobs();
}

async function resumeStudioJob(id) {
  const res = await api(`/api/jobs/studio/${encodeURIComponent(id)}/resume`, { method: "POST" });
  toast(`Resumed job (${res.job_id})`);
  loadUnifiedJobs();
}

async function dismissStudioJob(id) {
  await api(`/api/augment/jobs/${encodeURIComponent(id)}`, { method: "DELETE" });
  loadUnifiedJobs();
}

async function toggleWorkerFromJobs() {
  const paused = lastUnifiedJobsData?.media_summary?.worker_paused;
  await api(paused ? "/api/media/worker/resume" : "/api/media/worker/pause", { method: "POST" });
  loadUnifiedJobs();
}

async function recoverInterruptedJobs() {
  const res = await api("/api/jobs/recover", { method: "POST" });
  if (res.recovered > 0) {
    toast(`Recovered & restarted ${res.recovered} interrupted job(s)`);
  } else {
    toast("No interrupted jobs to recover");
  }
  loadUnifiedJobs();
}

async function loadJobsSchedules() {
  const wrap = document.getElementById("jobsSchedulerPanel");
  if (!wrap || currentActiveView !== "jobs") return;
  try {
    const data = await api("/api/schedules");
    const list = data.schedules || [];
    const actionLabels = {
      editorial_book: "✍️ Editorial Polish",
      reader_review_book: "👀 Reader Review",
      audiobook_book: "🎧 Audiobook TTS",
      ghostwrite_book: "🖋️ Ghostwrite",
      master_write_book: "🚀 Master Write",
    };
    const rowsHtml = list.map(sc => {
      const win = `${sc.window_start_utc || sc.time_utc || "01:00"}–${sc.window_end_utc || "06:00"}`;
      const scope = (sc.series_id || "ALL") === "ALL" ? "🌐 ALL Series (Oldest Reviewed First)" : `${sc.series_id}${sc.book_id ? " / " + sc.book_id : " (All Books)"}`;
      return `
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;padding:8px 10px;border:1px solid var(--border);border-radius:8px;background:rgba(255,255,255,0.02);font-size:0.82rem;">
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <span class="pill" style="font-size:0.72rem;color:${sc.enabled ? "#4ade80" : "#94a3b8"};border-color:${sc.enabled ? "#4ade80" : "#475569"};">${sc.enabled ? "ACTIVE" : "PAUSED"}</span>
          <strong>${escapeHtml(sc.name)}</strong>
          <span class="pill" style="font-size:0.72rem;">${escapeHtml(actionLabels[sc.action] || sc.action)}</span>
          <span style="color:var(--muted);">🕒 Window ${escapeHtml(win)} UTC · ${escapeHtml(scope)}</span>
          ${sc.last_target ? `<span style="font-size:0.74rem;color:var(--accent);">Last target: ${escapeHtml(sc.last_target)}</span>` : ""}
        </div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;">
          <button class="btn primary sm" onclick="runScheduleNow('${escAttr(sc.id)}')">▶ Run Next Priority Book</button>
          <button class="btn sm" onclick="toggleSchedule('${escAttr(sc.id)}', ${!sc.enabled})">${sc.enabled ? "⏸ Pause" : "▶ Enable"}</button>
          <button class="btn danger sm" onclick="deleteSchedule('${escAttr(sc.id)}')">🗑️</button>
        </div>
      </div>`;
    }).join("") || `<div style="color:var(--muted);font-size:0.82rem;">No recurring schedules configured.</div>`;

    const edQueue = (data.priority_preview?.editorial || []).map((b, i) => `${i + 1}. ${b.series_id}/${b.book_id} (${b.last_reviewed_at ? b.last_reviewed_at.slice(0, 10) : "NEVER"})`).join(" · ");
    const rvQueue = (data.priority_preview?.reader || []).map((b, i) => `${i + 1}. ${b.series_id}/${b.book_id} (${b.last_reviewed_at ? b.last_reviewed_at.slice(0, 10) : "NEVER"})`).join(" · ");

    wrap.innerHTML = `
      <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
        <div>
          <strong style="font-size:0.95rem;">⏰ Windowed Cross-Series Priority Scheduler</strong>
          <span style="font-size:0.78rem;color:var(--muted);margin-left:8px;">Server clock: ${escapeHtml(data.server_utc || "")}</span>
        </div>
        <button class="btn proc sm" onclick="cleanupAllJobErrors()">🧹 Clean Up All Job Errors</button>
      </div>
      <div style="font-size:0.76rem;color:var(--muted);line-height:1.45;">
        <div><strong>Next Editorial Priority:</strong> ${escapeHtml(edQueue || "None pending")}</div>
        <div><strong>Next Reader Priority:</strong> ${escapeHtml(rvQueue || "None pending")}</div>
      </div>
      <div style="display:flex;flex-direction:column;gap:6px;">${rowsHtml}</div>
      <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;padding-top:6px;border-top:1px solid var(--border);font-size:0.8rem;">
        <input id="schedName" placeholder="Schedule name" style="width:155px;" />
        <select id="schedAction" style="width:auto;">
          <option value="editorial_book">✍️ Editorial Polish</option>
          <option value="reader_review_book" selected>👀 Reader Review (All 5)</option>
          <option value="audiobook_book">🎧 Audiobook TTS</option>
          <option value="ghostwrite_book">🖋️ Ghostwrite</option>
          <option value="master_write_book">🚀 Master Write</option>
        </select>
        <select id="schedSeries" style="width:auto;">
          <option value="ALL" selected>🌐 ALL Series (By Last Reviewed)</option>
          <option value="${escAttr(currentSeriesId || 'suburban-secrets')}">Current Series Only</option>
        </select>
        <input id="schedStart" value="01:00" placeholder="Start UTC" style="width:72px;" title="Window Start (HH:MM UTC)" />
        <input id="schedEnd" value="06:00" placeholder="End UTC" style="width:72px;" title="Window End (HH:MM UTC)" />
        <button class="btn primary sm" onclick="createSchedule()">+ Add Windowed Schedule</button>
      </div>
    `;
  } catch (e) {
    wrap.innerHTML = `<div style="color:var(--muted);font-size:0.82rem;">Scheduler unavailable: ${escapeHtml(e.message)}</div>`;
  }
}

async function cleanupAllJobErrors() {
  const res = await api("/api/jobs/cleanup-errors", { method: "POST" });
  toast(`Cleaned ${res.cleaned_studio_jobs} studio errors & requeued ${res.requeued_media_items} media items!`);
  loadUnifiedJobs();
  loadJobsSchedules();
}

async function createSchedule() {
  const name = (document.getElementById("schedName")?.value || "").trim() || "Windowed Job";
  const action = document.getElementById("schedAction")?.value || "reader_review_book";
  const series_id = document.getElementById("schedSeries")?.value || "ALL";
  const window_start_utc = (document.getElementById("schedStart")?.value || "01:00").trim();
  const window_end_utc = (document.getElementById("schedEnd")?.value || "06:00").trim();
  await api("/api/schedules", {
    method: "POST",
    body: JSON.stringify({ name, action, series_id, book_id: "", window_start_utc, window_end_utc, enabled: true }),
  });
  toast(`Scheduled "${name}" (${window_start_utc}–${window_end_utc} UTC)`);
  loadJobsSchedules();
}

async function toggleSchedule(id, enabled) {
  await api(`/api/schedules/${encodeURIComponent(id)}`, {
    method: "PATCH",
    body: JSON.stringify({ enabled }),
  });
  loadJobsSchedules();
}

async function runScheduleNow(id) {
  const res = await api(`/api/schedules/${encodeURIComponent(id)}/run`, { method: "POST" });
  toast(`Triggered scheduled job (${res.job_id})`);
  loadUnifiedJobs();
}

async function deleteSchedule(id) {
  await api(`/api/schedules/${encodeURIComponent(id)}`, { method: "DELETE" });
  loadJobsSchedules();
}

// ---------------------------------------------------------------------------
// InkForge Assistant (general-purpose agent chat)
// ---------------------------------------------------------------------------
let chatHistory = [];
let chatBusy = false;

function toggleChat(forceOpen) {
  const panel = document.getElementById("chatPanel");
  if (!panel) return;
  const open = typeof forceOpen === "boolean" ? forceOpen : !panel.classList.contains("open");
  panel.classList.toggle("open", open);
  if (open) {
    initChat();
    setTimeout(() => document.getElementById("chatInput")?.focus(), 50);
  }
}

async function initChat() {
  if (!chatHistory.length) {
    try { chatHistory = JSON.parse(localStorage.getItem("inkforgeChat") || "[]"); } catch { chatHistory = []; }
  }
  const sel = document.getElementById("chatModel");
  if (sel && !sel.options.length) {
    let models = ["chat-large", "planner-deep", "author-deep", "chat-medium", "chat-small"];
    try {
      const res = await api("/api/llm/models");
      if (res.models?.length) models = res.models.filter(m => !/embed|classifier/i.test(m));
    } catch {}
    const saved = localStorage.getItem("inkforgeChatModel") || "chat-large";
    sel.innerHTML = models.map(m => `<option value="${escAttr(m)}" ${m === saved ? "selected" : ""}>${esc(m)}</option>`).join("");
  }
  renderChat();
}

function saveChatModel() {
  localStorage.setItem("inkforgeChatModel", document.getElementById("chatModel")?.value || "chat-large");
}

function clearChat() {
  chatHistory = [];
  localStorage.removeItem("inkforgeChat");
  renderChat();
}

function renderChat(extraHtml = "") {
  const log = document.getElementById("chatLog");
  if (!log) return;
  if (!chatHistory.length && !extraHtml) {
    log.innerHTML = `<div class="chat-msg assistant">Hi! I can drive the whole studio for you. Try:<br>• <em>Create a new author called Helena Drake</em><br>• <em>Add a character "Smith, Jane" to the active series</em><br>• <em>What jobs are failing? Restart them.</em><br>• <em>Search research for "coercive control"</em></div>`;
    return;
  }
  log.innerHTML = chatHistory.map(m => {
    if (m.role === "user") return `<div class="chat-msg user">${esc(m.content)}</div>`;
    const steps = (m.steps || []).map(s => `<div>${s.ok ? "✓" : "✗"} ${esc(s.summary)}</div>`).join("");
    const pend = (m.pending || []).map((p, i) => `<button class="btn danger sm" onclick="confirmChatAction(${chatHistory.indexOf(m)},${i})">Confirm ${esc(p.method)} ${esc(p.path)}</button>`).join(" ");
    return `<div class="chat-msg assistant">${renderMarkdown(m.content)}${steps ? `<div class="chat-steps">${steps}</div>` : ""}${pend ? `<div style="margin-top:8px;display:flex;gap:6px;flex-wrap:wrap;">${pend}</div>` : ""}</div>`;
  }).join("") + extraHtml;
  log.scrollTop = log.scrollHeight;
}

async function sendChat() {
  if (chatBusy) return;
  const input = document.getElementById("chatInput");
  const text = (input?.value || "").trim();
  if (!text) return;
  input.value = "";
  chatHistory.push({ role: "user", content: text });
  chatBusy = true;
  const btn = document.getElementById("chatSendBtn");
  if (btn) btn.disabled = true;
  renderChat(`<div class="chat-msg assistant" style="color:var(--muted);">⏳ Working...</div>`);
  const ctx = {
    view: currentActiveView,
    author_id: document.getElementById("authorSelect")?.value || "",
    series_id: currentSeriesId,
    book_id: currentBookId,
  };
  try {
    const res = await api("/api/chat", {
      method: "POST",
      body: JSON.stringify({
        model: document.getElementById("chatModel")?.value || "chat-large",
        messages: chatHistory.map(m => ({ role: m.role, content: m.content })),
        context: ctx,
      }),
    });
    chatHistory.push({ role: "assistant", content: res.reply, steps: res.steps, pending: res.pending_confirmations });
    if (res.changed) {
      try { await refreshSeriesCatalog(); } catch {}
      try { await reloadActiveView(); } catch {}
    }
  } catch (e) {
    chatHistory.push({ role: "assistant", content: `⚠️ ${e.message || e}` });
  }
  chatBusy = false;
  if (btn) btn.disabled = false;
  localStorage.setItem("inkforgeChat", JSON.stringify(chatHistory.slice(-40)));
  renderChat();
}

async function confirmChatAction(msgIdx, pendIdx) {
  const m = chatHistory[msgIdx];
  const p = m?.pending?.[pendIdx];
  if (!p) return;
  if (!confirm(`Really run ${p.method} ${p.path}?`)) return;
  try {
    const res = await api("/api/chat/confirm", { method: "POST", body: JSON.stringify(p) });
    m.pending.splice(pendIdx, 1);
    chatHistory.push({ role: "assistant", content: (res.ok ? "✅ Done: " : "⚠️ Failed: ") + "`" + p.method + " " + p.path + "`\n\n" + String(res.result || "").slice(0, 400) });
    try { await refreshSeriesCatalog(); } catch {}
    try { await reloadActiveView(); } catch {}
  } catch (e) {
    chatHistory.push({ role: "assistant", content: `⚠️ ${e.message || e}` });
  }
  localStorage.setItem("inkforgeChat", JSON.stringify(chatHistory.slice(-40)));
  renderChat();
}

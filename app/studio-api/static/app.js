let allSeriesData = [];
let currentSeriesId = "suburban-secrets";
let currentBookId = ""; // "" = All Books in Series, or specific book_id
let currentActiveView = "characters";
let currentFilePath = null;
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
  characters: "Characters",
  locations: "Locations",
  relationships: "Relationships",
  plotlines: "Plotlines",
  research: "External Research",
  authoring: "AI Authoring",
  publish: "Publish & GitHub",
};

function goView(v) {
  currentActiveView = v;
  document.querySelectorAll(".rail-btn").forEach(b => b.classList.toggle("active", b.dataset.view === v));
  document.querySelectorAll(".bnav-btn").forEach(b => b.classList.toggle("active", b.dataset.bnav === v));
  document.querySelectorAll(".view").forEach(vw => vw.classList.remove("active"));
  const target = document.getElementById("view-" + v);
  if (target) target.classList.add("active");
  document.getElementById("mobileSectionTitle").textContent = VIEW_TITLES[v] || v;
  mobileBackToList();
  toggleMobileRail(false);
  if (isMobile() && v === "authoring") document.getElementById("aiDrawer").classList.add("hidden");
  if (["characters", "locations", "relationships", "plotlines"].includes(v)) loadEntities(v);
  if (v === "research") { browseMedia(currentMediaPath); loadMediaItems(); loadSubstackFeeds(); }
  if (v === "authoring") loadSeries();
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
  await loadEntities("characters");
  await loadEntities("locations");
}

function getActiveSeriesObj() {
  return allSeriesData.find(s => s.series_id === currentSeriesId) || allSeriesData[0] || null;
}

async function refreshSeriesCatalog() {
  const data = await api("/api/series");
  allSeriesData = data.series || [];
  if (!allSeriesData.some(s => s.series_id === currentSeriesId) && allSeriesData.length) {
    currentSeriesId = allSeriesData[0].series_id;
  }
  const sSel = document.getElementById("seriesSelect");
  sSel.innerHTML = allSeriesData.map(s =>
    `<option value="${escAttr(s.series_id)}" ${s.series_id === currentSeriesId ? "selected" : ""}>${esc(s.title)}</option>`
  ).join("");

  const activeSeries = getActiveSeriesObj();
  document.getElementById("seriesNameLabel").textContent = activeSeries ? activeSeries.title : "InkForge";

  const books = activeSeries ? (activeSeries.books || []) : [];
  if (currentBookId && !books.some(b => b.book_id === currentBookId)) {
    currentBookId = "";
  }
  const bSel = document.getElementById("bookSelect");
  bSel.innerHTML = `<option value="">All Books in Series (${books.length})</option>` +
    books.map(b =>
      `<option value="${escAttr(b.book_id)}" ${b.book_id === currentBookId ? "selected" : ""}>Book ${b.book_number}: ${esc(b.title)}</option>`
    ).join("");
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
  await reloadActiveView();
  toast("Switched series");
}

async function onBookChange(newBookId) {
  currentBookId = newBookId;
  await reloadActiveView();
}

async function reloadActiveView() {
  if (["characters", "locations", "relationships", "plotlines"].includes(currentActiveView)) {
    await loadEntities(currentActiveView);
  } else if (currentActiveView === "authoring") {
    await loadSeries();
  } else if (currentActiveView === "research") {
    loadMediaItems(); loadSubstackFeeds();
  } else if (currentActiveView === "publish") {
    loadSubstackChapterChoices();
  }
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

  wrap.innerHTML = visibleItems.map(it => {
    const active = it.id === activeEntityId[kind] ? "active" : "";
    let title = it.meta.name || it.meta.title || it.id;
    let sub = it.meta.role || it.meta.scope || "";
    if (kind === "relationships") {
      title = `${it.meta.character_a || "?"} ↔ ${it.meta.character_b || "?"}`;
      sub = it.meta.public_bond || "";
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

function renderEntityDetail(kind, item, isNew = false) {
  const container = document.getElementById("detail-" + kind);
  if (!item) {
    container.innerHTML = `<div style="color:var(--muted);padding:40px 0;">Select an item on the left or click <strong>+ Add</strong>.</div>`;
    return;
  }
  const m = item.meta || {};
  let fieldsHtml = "";
  let heading = isNew ? `New ${kind.slice(0, -1)}` : (m.name || m.title || `${m.character_a || ""} ↔ ${m.character_b || ""}`);

  if (kind === "characters") {
    fieldsHtml = `
      <div class="field"><label>Name</label><input id="f_name" value="${escAttr(m.name)}" /></div>
      <div class="field"><label>Age</label><input id="f_age" value="${escAttr(m.age)}" /></div>
      <div class="field full"><label>Role</label><input id="f_role" value="${escAttr(m.role)}" /></div>
      <div class="field full"><label>Public Face</label><input id="f_public_face" value="${escAttr(m.public_face)}" /></div>
      <div class="field full"><label>Secret Life / Desires</label><input id="f_secret_life" value="${escAttr(m.secret_life)}" /></div>
      <div class="field"><label>Voice & Mannerisms</label><input id="f_voice" value="${escAttr(m.voice)}" /></div>
      <div class="field"><label>Character Arc</label><input id="f_arc" value="${escAttr(m.arc)}" /></div>
    `;
  } else if (kind === "locations") {
    const parentOpts = `<option value="">(Top-Level Location)</option>` +
      entityStore.locations
        .filter(l => l.id !== item.id)
        .map(l => `<option value="${l.id}" ${m.parent_id === l.id ? "selected" : ""}>${esc(l.meta.name || l.id)}</option>`)
        .join("");
    fieldsHtml = `
      <div class="field"><label>Location Name</label><input id="f_name" value="${escAttr(m.name)}" /></div>
      <div class="field"><label>Inside Location (Parent)</label><select id="f_parent_id">${parentOpts}</select></div>
      <div class="field"><label>Type (Suburb, Street, Building, Room...)</label><input id="f_location_type" value="${escAttr(m.location_type)}" /></div>
      <div class="field"><label>Atmosphere & Sensory Feel</label><input id="f_atmosphere" value="${escAttr(m.atmosphere)}" /></div>
      <div class="field full"><label>Secrets / Leverage Hidden Here</label><input id="f_secrets_here" value="${escAttr(m.secrets_here)}" /></div>
    `;
  } else if (kind === "relationships") {
    fieldsHtml = `
      <div class="field"><label>Character A</label><input id="f_character_a" value="${escAttr(m.character_a)}" /></div>
      <div class="field"><label>Character B</label><input id="f_character_b" value="${escAttr(m.character_b)}" /></div>
      <div class="field full"><label>Public Bond</label><input id="f_public_bond" value="${escAttr(m.public_bond)}" /></div>
      <div class="field full"><label>Secret Dynamic / Tension</label><input id="f_secret_dynamic" value="${escAttr(m.secret_dynamic)}" /></div>
      <div class="field full"><label>Power Balance & Leverage Shift</label><input id="f_power_balance" value="${escAttr(m.power_balance)}" /></div>
    `;
  } else if (kind === "plotlines") {
    const activeSeries = getActiveSeriesObj();
    const sBooks = activeSeries ? (activeSeries.books || []) : [];
    const selectedBooks = new Set(String(m.books || "").split(",").map(s => s.trim()).filter(Boolean));
    const bookChecksHtml = sBooks.length
      ? sBooks.map(b => `<label class="book-check-pill"><input type="checkbox" class="plot-book-chk" value="${escAttr(b.book_id)}" ${selectedBooks.has(b.book_id) ? "checked" : ""} /> Bk ${b.book_number}: ${esc(b.title)}</label>`).join("")
      : `<span style="color:var(--muted);font-size:0.82rem;">No books in this series yet.</span>`;
    fieldsHtml = `
      <div class="field full"><label>Plotline / Thread Title</label><input id="f_title" value="${escAttr(m.title)}" /></div>
      <div class="field"><label>Scope (Series / Book / Subplot)</label><input id="f_scope" value="${escAttr(m.scope)}" /></div>
      <div class="field"><label>Status</label>
        <select id="f_status">
          <option value="active" ${m.status === "active" ? "selected" : ""}>Active</option>
          <option value="planned" ${m.status === "planned" ? "selected" : ""}>Planned</option>
          <option value="resolved" ${m.status === "resolved" ? "selected" : ""}>Resolved</option>
        </select>
      </div>
      <div class="field full"><label>Vertical Span — Books This Thread Cuts Across</label><div class="book-checks">${bookChecksHtml}</div></div>
      <div class="field"><label>Horizontal — Characters Involved</label><input id="f_characters" value="${escAttr(m.characters)}" /></div>
      <div class="field"><label>Horizontal — Locations Involved</label><input id="f_locations" value="${escAttr(m.locations)}" /></div>
      <div class="field"><label>First Appears</label><input id="f_first_appears" value="${escAttr(m.first_appears)}" /></div>
      <div class="field"><label>Payoff / Climax</label><input id="f_payoff" value="${escAttr(m.payoff)}" /></div>
    `;
  }

  const addChildBtn = (kind === "locations" && item.id)
    ? `<button class="btn sm" onclick="newEntity('locations', '${item.id}')">+ Add Inside Here</button>`
    : "";

  container.innerHTML = `
    <div class="detail-top">
      <h2>${esc(heading)}</h2>
      <div style="display:flex;gap:8px;">
        ${addChildBtn}
        ${item.id ? `<button class="btn danger sm" onclick="deleteEntity('${kind}','${item.id}')">Delete</button>` : ""}
        <button class="btn primary" onclick="saveEntity('${kind}', '${item.id || ""}')">Save</button>
      </div>
    </div>

    <div class="form-grid">${fieldsHtml}</div>

    <div class="field full">
      <label>Detailed Notes, Backstory & Elaboration</label>
      <textarea id="f_body" rows="10">${esc(item.body || "")}</textarea>
    </div>

    <div class="ai-bar">
      <div style="font-size:0.8rem;font-weight:600;color:var(--accent);">✨ Elaborate with AI (uses your active skills & full Story World)</div>
      <div class="ai-bar-row">
        <input id="elab_prompt_${kind}" style="flex:1;" value="Deepen this with authentic British details, hidden contradictions, sensory specifics, and dramatic hooks for Books 1-3." />
        <button id="elab_btn_${kind}" class="btn primary" onclick="elaborateEntity('${kind}')">Elaborate</button>
      </div>
    </div>
  `;
}

function collectEntityMeta(kind) {
  const fieldsByKind = {
    characters: ["name", "age", "role", "public_face", "secret_life", "voice", "arc"],
    locations: ["name", "parent_id", "location_type", "atmosphere", "secrets_here"],
    relationships: ["character_a", "character_b", "public_bond", "secret_dynamic", "power_balance"],
    plotlines: ["title", "scope", "status", "characters", "locations", "first_appears", "payoff"],
  };
  const meta = {};
  for (const f of fieldsByKind[kind]) {
    const el = document.getElementById("f_" + f);
    if (el) meta[f] = el.value.trim();
  }
  if (kind === "plotlines") {
    const checked = Array.from(document.querySelectorAll(".plot-book-chk:checked")).map(c => c.value);
    meta.books = checked.join(", ");
  }
  return meta;
}

async function saveEntity(kind, existingId) {
  const meta = collectEntityMeta(kind);
  const body = document.getElementById("f_body").value;
  const res = await api(`/api/entities/${kind}`, {
    method: "POST",
    body: JSON.stringify({ series_id: currentSeriesId, id: existingId || null, meta, body }),
  });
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

async function elaborateEntity(kind) {
  const btn = document.getElementById("elab_btn_" + kind);
  btn.disabled = true; btn.textContent = "Thinking...";
  try {
    const meta = collectEntityMeta(kind);
    const body = document.getElementById("f_body").value;
    const instruction = document.getElementById("elab_prompt_" + kind).value;
    const res = await api("/api/ai/elaborate", {
      method: "POST",
      body: JSON.stringify({
        series_id: currentSeriesId,
        kind,
        meta,
        body,
        instruction,
        skill_ids: Array.from(selectedSkillIds),
      }),
    });
    const ta = document.getElementById("f_body");
    ta.value = (ta.value.trimEnd() + "\n\n" + res.output).trimStart();
    toast("AI elaboration added — click Save to keep it");
  } catch (e) {
    toast("AI error: " + e.message);
  } finally {
    btn.disabled = false; btn.textContent = "Elaborate";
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

function openSkillsModal() {
  document.getElementById("skillsModal").classList.add("open");
  renderSkillsModal();
}
function closeSkillsModal() {
  document.getElementById("skillsModal").classList.remove("open");
  document.getElementById("selectedSkillCount").textContent = selectedSkillIds.size;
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

function appendAIOutput() {
  if (!lastAIOutput) return;
  const ed = document.getElementById("editorBody");
  ed.value = (ed.value.trimEnd() + "\n\n" + lastAIOutput).trimStart();
  toast("Inserted into chapter");
}

// ---------------------------------------------------------------------------
// External Research (/srv/media)
// ---------------------------------------------------------------------------
async function browseMedia(path = "") {
  currentMediaPath = path;
  document.getElementById("mediaPath").value = "/srv/media/" + path;
  const q = document.getElementById("mediaFilter").value || "";
  const data = await api(`/api/media/browse?path=${encodeURIComponent(path)}&q=${encodeURIComponent(q)}`);
  document.getElementById("mediaList").innerHTML = `<table><thead><tr><th>Name</th><th>Type</th><th></th></tr></thead><tbody>` +
    data.entries.map(e => `<tr>
      <td>${e.is_dir ? `<a href="#" style="color:var(--accent);text-decoration:none;" onclick="browseMedia('${e.path.replace(/'/g, "\\'")}');return false;">📁 ${esc(e.name)}</a>` : esc(e.name)}</td>
      <td><span class="pill">${e.media_type}${e.size_mb ? ` · ${e.size_mb}MB` : ""}</span></td>
      <td>${e.is_dir ? "" : `<button class="btn sm" onclick="ingestMedia('${e.path.replace(/'/g, "\\'")}')">Ingest</button>`}</td>
    </tr>`).join("") + `</tbody></table>`;
}

function mediaUp() {
  if (!currentMediaPath) return;
  const parts = currentMediaPath.split("/"); parts.pop();
  browseMedia(parts.join("/"));
}

async function ingestMedia(sourcePath) {
  await api("/api/media/ingest", { method: "POST", body: JSON.stringify({ source_path: sourcePath, series_id: currentSeriesId }) });
  toast("Queued for extraction / Whisper transcription");
  loadMediaItems();
}

async function loadMediaItems() {
  const data = await api("/api/media/items?series_id=" + encodeURIComponent(currentSeriesId));
  const el = document.getElementById("mediaQueue");
  if (!data.items.length) { el.innerHTML = `<div style="color:var(--muted);font-size:0.84rem;">No research files queued yet.</div>`; return; }
  el.innerHTML = `<table><thead><tr><th>Title</th><th>Type</th><th>Status</th><th>Chunks</th></tr></thead><tbody>` +
    data.items.map(i => `<tr>
      <td>${esc(i.title)}</td>
      <td><span class="pill">${i.media_type}</span></td>
      <td><span class="pill ${i.status === "ready" ? "pub" : ""}">${i.status}</span></td>
      <td>${i.chunk_count || 0}</td>
    </tr>`).join("") + `</tbody></table>`;
}

async function searchResearch() {
  const q = document.getElementById("ragQuery").value.trim();
  if (!q) return;
  const data = await api(`/api/research/search?q=${encodeURIComponent(q)}&series_id=${encodeURIComponent(currentSeriesId)}`);
  const box = document.getElementById("ragResults");
  if (!data.hits.length) { box.textContent = "No matching excerpts found yet."; return; }
  box.textContent = data.hits.map(h => `[${h.title} (${h.media_type}) · ${h.score.toFixed(2)}]\n${h.content}\n`).join("\n---\n");
}

// ---------------------------------------------------------------------------
// Publish & Private GitHub
// ---------------------------------------------------------------------------
async function rebuildPublic() {
  const res = await api("/api/publish/rebuild", { method: "POST" });
  document.getElementById("publishSummary").textContent = JSON.stringify(res.catalog, null, 2);
  toast("Public reader & EPUBs updated!");
}

async function loadGitStatus() {
  const res = await api("/api/git/status");
  document.getElementById("gitStatusBox").textContent =
    `Repo: ${res.repo}\n\n=== Changes ===\n${res.status || "(clean)"}\n\n=== Recent Commits ===\n${res.log || ""}`;
}

async function gitSync() {
  const message = document.getElementById("gitMsg").value.trim() || "InkForge update";
  const res = await api("/api/git/sync", { method: "POST", body: JSON.stringify({ message }) });
  toast(res.pushed ? "Committed & pushed to private GitHub!" : "Committed locally");
  loadGitStatus();
}

// ---------------------------------------------------------------------------
// Substack Inspiration Reader & Substack Publishing Formatter
// ---------------------------------------------------------------------------
let currentSubstackPosts = [];
let lastSubstackExport = null;

function switchResearchSubtab(tab) {
  document.getElementById("subtab-media-btn").classList.toggle("active", tab === "media");
  document.getElementById("subtab-substack-btn").classList.toggle("active", tab === "substack");
  document.getElementById("research-media-pane").style.display = tab === "media" ? "grid" : "none";
  document.getElementById("research-substack-pane").style.display = tab === "substack" ? "grid" : "none";
  if (tab === "substack") loadSubstackFeeds();
}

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

function esc(s) { return String(s || "").replace(/[&<>]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c])); }
function escAttr(s) { return esc(s).replace(/"/g, "&quot;"); }

init();

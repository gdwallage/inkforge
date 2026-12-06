let currentSeriesId = "suburban-secrets";
let currentBookId = "book-1-bedside-manners";
let currentFilePath = null;
let currentMeta = {};
let currentKbPath = null;
let currentMediaPath = "";
let lastAIOutput = "";
let allSkills = [];

function toast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.style.display = "block";
  setTimeout(() => { el.style.display = "none"; }, 3200);
}

document.querySelectorAll(".nav-tabs button").forEach(btn => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".nav-tabs button").forEach(b => b.classList.remove("active"));
    document.querySelectorAll(".view").forEach(v => v.classList.remove("active"));
    btn.classList.add("active");
    document.getElementById("tab-" + btn.dataset.tab).classList.add("active");
    if (btn.dataset.tab === "media") { browseMedia(currentMediaPath); loadMediaItems(); }
    if (btn.dataset.tab === "publish") { loadGitStatus(); }
  });
});

async function api(url, opts = {}) {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data.detail || "API error");
  return data;
}

async function init() {
  try {
    const me = await api("/api/me");
    document.getElementById("userBadge").textContent = me.username;
    if (me.public_url) document.getElementById("publicLink").href = me.public_url;
  } catch {}

  try {
    const llm = await api("/api/llm/models");
    document.getElementById("llmDot").classList.toggle("ok", llm.online);
    const sel = document.getElementById("aiModel");
    sel.innerHTML = `<option value="smart">Smart Route (by Heat)</option>` +
      llm.models.map(m => `<option value="${m}">${m}</option>`).join("");
  } catch {}

  await loadSeries();
  await loadSkills();
}

async function loadSeries() {
  const data = await api("/api/series");
  const tree = document.getElementById("bookTree");
  const kbTree = document.getElementById("kbTree");
  tree.innerHTML = "";
  kbTree.innerHTML = "";

  for (const s of data.series) {
    currentSeriesId = s.series_id;
    const sh = document.createElement("div");
    sh.innerHTML = `<div style="font-weight:700;margin-bottom:6px;color:#f59e0b;">${s.title}</div>`;
    tree.appendChild(sh);

    // Series Bible in KB tab
    addKbItem(kbTree, `${s.series_id}/series-bible.md`, "series-bible.md");
    for (const kbf of s.kb_files) {
      addKbItem(kbTree, `${s.series_id}/kb/${kbf}`, kbf);
    }

    for (const b of s.books) {
      const bh = document.createElement("div");
      bh.style.marginTop = "10px";
      bh.innerHTML = `<div class="tree-item" onclick="openFile('${s.series_id}/${b.book_id}/outline.md', '${b.book_id}')">
        <span><strong>Bk ${b.book_number}:</strong> ${b.title}</span>
        <span class="pill ${b.published ? 'pub' : ''}">${b.published ? 'PUB' : b.total_words + 'w'}</span>
      </div>`;
      tree.appendChild(bh);

      for (const ch of b.chapters) {
        const chPath = `${s.series_id}/${b.book_id}/chapters/${ch.file}`;
        const row = document.createElement("div");
        row.className = "tree-item" + (chPath === currentFilePath ? " active" : "");
        row.style.paddingLeft = "18px";
        row.innerHTML = `<span>Ch ${ch.chapter_number}: ${ch.title}</span>
          <span class="pill ${ch.published ? 'pub' : ''}">${ch.published ? 'PUB' : ch.word_count + 'w'}</span>`;
        row.onclick = () => openFile(chPath, b.book_id);
        tree.appendChild(row);
      }
    }
  }
  if (!currentFilePath) {
    openFile("suburban-secrets/book-1-bedside-manners/chapters/01-the-glovebox.md", "book-1-bedside-manners").catch(() => {});
  }
}

function addKbItem(container, fullPath, label) {
  const d = document.createElement("div");
  d.className = "tree-item" + (fullPath === currentKbPath ? " active" : "");
  d.textContent = label;
  d.onclick = () => openKbFile(fullPath);
  container.appendChild(d);
}

async function openFile(path, bookId) {
  currentFilePath = path;
  if (bookId) currentBookId = bookId;
  const data = await api("/api/files?path=" + encodeURIComponent(path));
  currentMeta = data.meta || {};
  document.getElementById("activeFileLabel").textContent = path;
  document.getElementById("editorBody").value = data.body || "";
  document.getElementById("metaPov").value = currentMeta.pov || "";
  document.getElementById("metaHeat").value = String(currentMeta.heat_level ?? 1);
  document.getElementById("metaPublished").checked = Boolean(currentMeta.published);
  renderLint(data.lint);
  loadSeries();
}

function renderLint(lint) {
  if (!lint) return;
  document.getElementById("lintSummary").textContent =
    `Words: ${lint.word_count} | Slop/UK-Voice Score: ${lint.quality_score}/100 (${lint.finding_count} notes)`;
  document.getElementById("lintDetails").textContent =
    lint.findings.slice(0, 3).map(f => `${f.match} (${f.note})`).join(" · ");
}

async function saveCurrentFile() {
  if (!currentFilePath) return;
  currentMeta.pov = document.getElementById("metaPov").value;
  currentMeta.heat_level = parseInt(document.getElementById("metaHeat").value, 10);
  currentMeta.published = document.getElementById("metaPublished").checked;
  const body = document.getElementById("editorBody").value;
  const res = await api("/api/files", {
    method: "POST",
    body: JSON.stringify({ path: currentFilePath, meta: currentMeta, body }),
  });
  renderLint(res.lint);
  toast("Saved " + currentFilePath);
  loadSeries();
}

async function promptNewChapter() {
  const num = parseInt(prompt("Chapter number?", "2") || "0", 10);
  if (!num) return;
  const title = prompt("Chapter title?", "New Chapter");
  if (!title) return;
  const res = await api("/api/chapters", {
    method: "POST",
    body: JSON.stringify({ series_id: currentSeriesId, book_id: currentBookId, chapter_number: num, title }),
  });
  toast("Created " + res.path);
  await loadSeries();
  openFile(res.path, currentBookId);
}

async function openKbFile(path) {
  currentKbPath = path;
  const data = await api("/api/files?path=" + encodeURIComponent(path));
  document.getElementById("kbFileLabel").textContent = path;
  document.getElementById("kbBody").value = data.raw || "";
}

async function saveKbFile() {
  if (!currentKbPath) return;
  await api("/api/files", {
    method: "POST",
    body: JSON.stringify({ path: currentKbPath, raw: document.getElementById("kbBody").value }),
  });
  toast("Saved KB file");
}

async function loadSkills() {
  const data = await api("/api/skills");
  allSkills = data.skills || [];
  const picker = document.getElementById("aiSkillPicker");
  const defaultChecked = new Set(["uk-midlands-realism/SKILL.md", "crime-vice-research/SKILL.md", "intimacy-erotica-craft/SKILL.md"]);
  picker.innerHTML = allSkills.map(s => `
    <label class="skill-chk">
      <input type="checkbox" value="${s.id}" ${defaultChecked.has(s.id) ? "checked" : ""} />
      <span><strong>${s.name}</strong> <span style="color:var(--muted);">(${s.source})</span></span>
    </label>
  `).join("");

  const wrap = document.getElementById("skillsTableWrap");
  wrap.innerHTML = `<table>
    <thead><tr><th>Skill</th><th>Source</th><th>Description</th></tr></thead>
    <tbody>${allSkills.map(s => `
      <tr style="cursor:pointer;" onclick="loadSkillIntoEditor('${s.id.replace(/'/g, "\\'")}')">
        <td><strong>${s.name}</strong></td>
        <td><span class="pill">${s.source}</span></td>
        <td style="color:var(--muted);">${s.description || ""}</td>
      </tr>`).join("")}
    </tbody>
  </table>`;
}

function loadSkillIntoEditor(id) {
  const s = allSkills.find(x => x.id === id);
  if (!s) return;
  document.getElementById("skillName").value = s.name;
  document.getElementById("skillDesc").value = s.description;
  document.getElementById("skillBody").value = s.body;
}

async function saveCustomSkill() {
  const name = document.getElementById("skillName").value.trim();
  const description = document.getElementById("skillDesc").value.trim();
  const body = document.getElementById("skillBody").value;
  if (!name) return toast("Enter a skill slug name");
  await api("/api/skills/custom", { method: "POST", body: JSON.stringify({ name, description, body }) });
  toast("Saved custom skill: " + name);
  loadSkills();
}

async function runAI() {
  const btn = document.getElementById("runAiBtn");
  btn.disabled = true; btn.textContent = "Generating...";
  const skillIds = Array.from(document.querySelectorAll("#aiSkillPicker input:checked")).map(i => i.value);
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
        skill_ids: skillIds,
        include_kb: document.getElementById("aiIncludeKb").checked,
        include_research: document.getElementById("aiIncludeResearch").checked,
      }),
    });
    lastAIOutput = res.output;
    document.getElementById("aiOutput").textContent = res.output;
    document.getElementById("aiMeta").textContent = `${res.model_used} · score ${res.lint.quality_score}/100`;
  } catch (e) {
    document.getElementById("aiOutput").textContent = "Error: " + e.message;
  } finally {
    btn.disabled = false; btn.textContent = "Run AI";
  }
}

function appendAIOutput() {
  if (!lastAIOutput) return;
  const ed = document.getElementById("editorBody");
  ed.value = (ed.value.trimEnd() + "\n\n" + lastAIOutput).trimStart();
  toast("Appended AI output to draft");
}

async function browseMedia(path = "") {
  currentMediaPath = path;
  document.getElementById("mediaPath").value = "/srv/media/" + path;
  const q = document.getElementById("mediaFilter").value || "";
  const data = await api(`/api/media/browse?path=${encodeURIComponent(path)}&q=${encodeURIComponent(q)}`);
  const list = document.getElementById("mediaList");
  list.innerHTML = `<table><thead><tr><th>Name</th><th>Type</th><th>Action</th></tr></thead><tbody>` +
    data.entries.map(e => `<tr>
      <td>${e.is_dir ? `<a href="#" style="color:#f59e0b;text-decoration:none;" onclick="browseMedia('${e.path.replace(/'/g, "\\'")}');return false;">📁 ${e.name}</a>` : e.name}</td>
      <td><span class="pill">${e.media_type}${e.size_mb ? ` · ${e.size_mb}MB` : ""}</span></td>
      <td>${e.is_dir ? "" : `<button class="btn" style="padding:2px 8px;" onclick="ingestMedia('${e.path.replace(/'/g, "\\'")}')">Ingest</button>`}</td>
    </tr>`).join("") + `</tbody></table>`;
}

function mediaUp() {
  if (!currentMediaPath) return;
  const parts = currentMediaPath.split("/");
  parts.pop();
  browseMedia(parts.join("/"));
}

async function ingestMedia(sourcePath) {
  await api("/api/media/ingest", {
    method: "POST",
    body: JSON.stringify({ source_path: sourcePath, series_id: currentSeriesId }),
  });
  toast("Queued for extraction/transcription");
  loadMediaItems();
}

async function loadMediaItems() {
  const data = await api("/api/media/items?series_id=" + encodeURIComponent(currentSeriesId));
  const el = document.getElementById("mediaQueue");
  if (!data.items.length) { el.innerHTML = `<div style="color:var(--muted);font-size:0.83rem;">No media ingested yet. Browse /srv/media on the left and click Ingest.</div>`; return; }
  el.innerHTML = `<table><thead><tr><th>Title</th><th>Type</th><th>Status</th><th>Chunks</th></tr></thead><tbody>` +
    data.items.map(i => `<tr>
      <td title="${i.source_path}">${i.title}</td>
      <td><span class="pill">${i.media_type}</span></td>
      <td><span class="pill ${i.status === 'ready' ? 'pub' : ''}">${i.status}</span></td>
      <td>${i.chunk_count || 0}</td>
    </tr>`).join("") + `</tbody></table>`;
}

async function searchResearch() {
  const q = document.getElementById("ragQuery").value.trim();
  if (!q) return;
  const data = await api(`/api/research/search?q=${encodeURIComponent(q)}&series_id=${encodeURIComponent(currentSeriesId)}`);
  const box = document.getElementById("ragResults");
  if (!data.hits.length) { box.textContent = "No matching research chunks found yet."; return; }
  box.textContent = data.hits.map(h => `[${h.title} (${h.media_type}) · score ${h.score.toFixed(2)}]\n${h.content}\n`).join("\n---\n");
}

async function rebuildPublic() {
  const res = await api("/api/publish/rebuild", { method: "POST" });
  document.getElementById("publishSummary").textContent = JSON.stringify(res.catalog, null, 2);
  toast("Public reader & EPUBs rebuilt!");
}

async function loadGitStatus() {
  const res = await api("/api/git/status");
  document.getElementById("gitStatusBox").textContent =
    `Repo: ${res.repo}\n\n=== Modified ===\n${res.status || "(clean)"}\n\n=== Recent Commits ===\n${res.log || ""}`;
}

async function gitSync() {
  const message = document.getElementById("gitMsg").value.trim() || "InkForge update";
  const res = await api("/api/git/sync", { method: "POST", body: JSON.stringify({ message }) });
  toast(res.pushed ? "Committed & pushed to private GitHub!" : "Committed locally");
  loadGitStatus();
}

init();

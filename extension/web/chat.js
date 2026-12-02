"use strict";
// Claude chat window: talks to chatserver.py on 127.0.0.1 with a per-session token.

const token = new URLSearchParams(location.search).get("t") || "";
const $ = (id) => document.getElementById(id);
const thread = $("thread"), scroller = $("scroll"), input = $("input"), sendBtn = $("send");
const opts = { selection: true, document: false };
let busy = false, docKind = null, stateTimer = null, mode = "ask", modeKnown = false;

const MODES = {
  ask: { label: "Ask before edits", desc: "Claude asks you before it changes your document.",
         icon: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3 5 6v5c0 4.5 3 8.4 7 10 4-1.6 7-5.5 7-10V6Z"/><path d="m9 12 2 2 4-4"/></svg>' },
  auto: { label: "Edit automatically", desc: "Claude changes your document without asking.",
          icon: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M13 2 4 14h7l-1 8 9-12h-7Z"/></svg>' },
  chat: { label: "Chat only", desc: "Claude answers here but can't change your document.",
          icon: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a8 8 0 0 1-11.6 7.1L4 20l1-4.6A8 8 0 1 1 21 12Z"/></svg>' },
};
const MODE_ORDER = ["ask", "auto", "chat"];

const SUGGESTIONS = {
  text: [
    ["Improve the selected text", "Improve the writing of my selection.", false],
    ["Fix spelling and grammar", "Fix the spelling and grammar of my selection.", false],
    ["Summarize this document", "Summarize this document in a few bullet points.", true],
    ["Suggest a better title", "Suggest three better titles for this document.", true],
  ],
  presentation: [
    ["Tighten this slide's wording", "Rewrite the selected text to be shorter and punchier.", false],
    ["Write speaker notes for this slide", "Write short speaker notes for the current slide.", true],
    ["Summarize the deck", "Summarize this presentation in a few bullet points.", true],
    ["What slide should come next?", "Suggest a title and bullet points for a slide that should come next.", true],
  ],
  spreadsheet: [
    ["Explain the selected cells", "Explain what the selected cells show.", false],
    ["Help me write a formula", "Help me write a formula for the selected cells. Ask me what I need if it's unclear.", false],
    ["Summarize this sheet", "Summarize what this sheet contains and any notable patterns.", true],
    ["Spot problems in the data", "Look for problems or inconsistencies in this sheet's data.", true],
  ],
};
SUGGESTIONS.drawing = SUGGESTIONS.presentation;
const WHAT = { text: "this document", presentation: "this presentation", spreadsheet: "this spreadsheet", drawing: "this drawing" };

// ---------- server calls

async function api(path, body) {
  const r = await fetch(path, {
    method: body === undefined ? "GET" : "POST",
    headers: { "X-Token": token, "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || `HTTP ${r.status}`);
  return data;
}

// ---------- look & document state

let lookApplied = false, thinkingAnim = "pulse";
function thinkingClass() { return thinkingAnim === "none" ? "thinking" : `thinking anim-${thinkingAnim}`; }
function applyLook(look) {
  if (lookApplied) return;
  lookApplied = true;
  const prefersDark = matchMedia("(prefers-color-scheme: dark)").matches;
  const dark = look.theme === "dark" || (look.theme !== "light" && prefersDark);
  document.documentElement.dataset.theme = dark ? "dark" : "light";
  const colors = Object.assign({}, look.colors || {}, dark ? look.colors_dark || {} : {});
  for (const [k, v] of Object.entries(colors)) document.documentElement.style.setProperty(`--${k}`, v);
  if (look.font) document.documentElement.style.setProperty("--font", look.font);
  if (look.response_font) document.documentElement.style.setProperty("--response-font", look.response_font);
  $("name").textContent = look.name || "Claude";
  document.title = look.name || "Claude";
  if (look.greeting) $("greeting").dataset.custom = look.greeting;
  if (["spin", "pulse", "none"].includes(look.thinking_animation)) thinkingAnim = look.thinking_animation;
}

async function refreshState() {
  try {
    const s = await api("/api/state");
    applyLook(s.look);
    if (!modeKnown && s.mode) { modeKnown = true; showMode(s.mode); }
    const d = s.doc;
    $("doc").textContent = d.title ? `${d.title} · ${d.line}` : d.line;
    if (d.kind && d.kind !== docKind) { docKind = d.kind; renderSuggestions(); }
  } catch (e) {
    $("doc").textContent = "Not connected to LibreOffice";
  }
}

function renderSuggestions() {
  const kind = SUGGESTIONS[docKind] ? docKind : "text";
  const g = $("greeting");
  g.textContent = g.dataset.custom || `How can I help with ${WHAT[kind]}?`;
  const box = $("suggestions");
  box.textContent = "";
  for (const [label, prompt, whole] of SUGGESTIONS[kind]) {
    const b = document.createElement("button");
    b.className = "suggestion"; b.textContent = label;
    b.onclick = () => send(prompt, { shown: label, document: whole || opts.document });
    box.appendChild(b);
  }
}

// ---------- markdown (small, safe: escapes everything first)

function esc(s) { return s.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }
function inline(s) {
  s = esc(s);
  s = s.replace(/`([^`]+)`/g, "<code>$1</code>");
  s = s.replace(/\*\*(.+?)\*\*|__(.+?)__/g, (_, a, b) => `<strong>${a || b}</strong>`);
  s = s.replace(/(^|[^\w*])\*(?!\s)(.+?)(?<!\s)\*(?!\w)/g, "$1<em>$2</em>");
  s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
  return s;
}
function markdown(src) {
  const lines = src.replace(/\r/g, "").split("\n");
  let html = "", i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (/^```/.test(line)) {
      const buf = []; i++;
      while (i < lines.length && !/^```/.test(lines[i])) buf.push(lines[i++]);
      i++; html += `<pre><code>${esc(buf.join("\n"))}</code></pre>`; continue;
    }
    let m;
    if ((m = line.match(/^(#{1,6})\s+(.*)$/))) { const n = Math.min(m[1].length, 3); html += `<h${n}>${inline(m[2])}</h${n}>`; i++; continue; }
    if (/^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/.test(line)) { html += "<hr>"; i++; continue; }
    if (/^>\s?/.test(line)) {
      const buf = [];
      while (i < lines.length && /^>\s?/.test(lines[i])) buf.push(lines[i++].replace(/^>\s?/, ""));
      html += `<blockquote>${markdown(buf.join("\n"))}</blockquote>`; continue;
    }
    if (/^\s*([-*+•]|\d+[.)])\s+/.test(line)) {
      const ordered = /^\s*\d+[.)]\s+/.test(line), tag = ordered ? "ol" : "ul";
      html += `<${tag}>`;
      while (i < lines.length && /^\s*([-*+•]|\d+[.)])\s+/.test(lines[i])) {
        const indent = lines[i].match(/^\s*/)[0].length;
        const text = lines[i].replace(/^\s*([-*+•]|\d+[.)])\s+/, "");
        html += `<li${indent >= 2 ? ' style="margin-left:1.2em"' : ""}>${inline(text)}</li>`; i++;
      }
      html += `</${tag}>`; continue;
    }
    if (!line.trim()) { i++; continue; }
    const buf = [];
    while (i < lines.length && lines[i].trim() && !/^(```|#{1,6}\s|>\s?|\s*([-*+•]|\d+[.)])\s+)/.test(lines[i])) buf.push(lines[i++]);
    html += `<p>${buf.map(inline).join("<br>")}</p>`;
  }
  return html;
}

// ---------- rendering messages

const ICONS = {
  copy: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15V5a2 2 0 0 1 2-2h10"/></svg>',
};

function scrollDown() { scroller.scrollTop = scroller.scrollHeight; }
function hideEmpty() { $("empty").style.display = "none"; }

function addUser(text) {
  hideEmpty();
  input.placeholder = `Reply to ${$("name").textContent || "Claude"}…`;
  const el = document.createElement("div");
  el.className = "msg user";
  el.innerHTML = '<div class="bubble"></div>';
  el.firstChild.textContent = text;
  thread.appendChild(el); scrollDown();
}

function addAssistant() {
  hideEmpty();
  document.querySelectorAll(".msg.assistant.last").forEach((e) => e.classList.remove("last"));
  const el = document.createElement("div");
  el.className = "msg assistant last";
  el.innerHTML = '<img class="logo" src="/logo?state=thinking" alt=""><div class="body"><div class="status"><span class="label">Thinking…</span></div><div class="md"></div></div>';
  thread.appendChild(el); scrollDown();
  const body = el.querySelector(".body"), status = el.querySelector(".status"), avatar = el.querySelector(".logo");
  let md = el.querySelector(".md");
  avatar.classList.add(thinkingClass());
  const settle = () => { avatar.className = "logo"; avatar.src = "/logo"; };
  let text = "", all = "", segments = 1;
  const cards = {};
  // text after a permission card goes into a new block below it
  const newSegment = () => {
    md.classList.remove("caret");
    md = document.createElement("div"); md.className = "md"; body.appendChild(md);
    text = ""; segments++;
  };
  const showStatus = (label) => {
    status.style.display = ""; status.querySelector(".label").textContent = label;
    body.appendChild(status); scrollDown();
  };
  return {
    tool(name) { showStatus(TOOL_LABELS[name] || "Working on the document…"); },
    block() { if (text) { text += "\n\n"; all += "\n\n"; } },
    delta(t) {
      status.style.display = "none"; text += t; all += t;
      md.innerHTML = markdown(text); md.classList.add("caret"); scrollDown();
    },
    permission(ev) {
      status.style.display = "none";
      const card = permissionCard(ev);
      cards[ev.id] = card;
      body.insertBefore(card, md.nextSibling);
      newSegment(); scrollDown();
      card.querySelector(".pbtn.primary").focus({ preventScroll: true });
    },
    permissionDone(ev) {
      const card = cards[ev.id];
      if (card) settleCard(card, ev.decision);
      showStatus(ev.decision === "allow" ? "Working on the document…" : "Thinking…");
    },
    done(final) {
      settle(); status.remove(); md.classList.remove("caret");
      if (segments === 1 && final) { text = all = final; md.innerHTML = markdown(text); }
      Object.values(cards).forEach((c) => settleCard(c, "deny"));
      const acts = document.createElement("div"); acts.className = "actions";
      const b = document.createElement("button"); b.className = "act"; b.innerHTML = ICONS.copy + "<span>Copy</span>";
      b.onclick = () => copy(all); acts.appendChild(b);
      body.appendChild(acts); scrollDown();
    },
    error(msg) {
      settle(); status.remove(); md.classList.remove("caret");
      Object.values(cards).forEach((c) => settleCard(c, "deny"));
      const e = document.createElement("div"); e.className = "error"; e.textContent = msg;
      body.appendChild(e); scrollDown();
    },
  };
}

const TOOL_LABELS = {
  read_document: "Reading the document…", read_active_document: "Reading the document…",
  get_active_document: "Looking at the document…", get_selection: "Looking at your selection…",
  list_slides: "Reading the slides…", read_sheet: "Reading the sheet…",
  insert_text: "Editing the document…", find_replace: "Editing the document…", edit_slide: "Editing the slide…",
  add_slide: "Adding a slide…", delete_slide: "Deleting a slide…", move_slide: "Moving a slide…",
  write_cells: "Writing cells…", save_active: "Saving…",
  get_presentation_info: "Looking at the design…", list_shapes: "Looking at the slide…",
  export_slide_images: "Looking at the slides…", duplicate_slide: "Duplicating a slide…",
  set_background: "Changing the background…", set_layout: "Changing the layout…",
  set_transition: "Setting transitions…", set_slide_size: "Changing the slide size…",
  add_shape: "Adding a shape…", edit_shape: "Changing a shape…", delete_shape: "Deleting a shape…",
  format_text: "Formatting text…", format_all_text: "Restyling the presentation…",
};

// ---------- permission cards

function permissionCard(ev) {
  const card = document.createElement("div");
  card.className = "perm"; card.dataset.id = ev.id;
  card.innerHTML = '<div class="perm-head"><span class="perm-icon"></span><span class="perm-title"></span></div>' +
    '<pre class="perm-detail"></pre><div class="perm-btns">' +
    '<button type="button" class="pbtn primary" data-d="allow">Allow</button>' +
    '<button type="button" class="pbtn" data-d="always"></button>' +
    '<button type="button" class="pbtn" data-d="deny">Deny</button></div>';
  card.querySelector(".perm-icon").innerHTML = MODES.ask.icon;
  card.querySelector(".perm-title").textContent = ev.title;
  const detail = card.querySelector(".perm-detail");
  if (ev.detail) detail.textContent = ev.detail; else detail.remove();
  const visual = permissionVisual(ev);
  if (visual) card.querySelector(".perm-btns").before(visual);
  card.querySelector('[data-d="always"]').textContent = ev.always_label || "Always allow this";
  card.querySelectorAll(".pbtn").forEach((b) => b.addEventListener("click", async () => {
    card.querySelectorAll(".pbtn").forEach((x) => (x.disabled = true));
    try { await api("/api/permission/answer", { id: ev.id, decision: b.dataset.d }); }
    catch (e) { toast(e.message, true); settleCard(card, "deny"); }
  }));
  card.addEventListener("keydown", (e) => {
    if (e.key === "Escape") { e.preventDefault(); card.querySelector('[data-d="deny"]').click(); }
  });
  return card;
}

// colour swatches (a gradient strip for gradient backgrounds) and a picture preview
function permissionVisual(ev) {
  const colors = (ev.colors || []).filter((c) => CSS.supports("color", c.css));
  if (!colors.length && !ev.image) return null;
  const box = document.createElement("div"); box.className = "perm-visual";
  if (ev.gradient && colors.length >= 2) {
    const strip = document.createElement("span"); strip.className = "perm-gradient";
    strip.style.background = `linear-gradient(90deg, ${colors[0].css}, ${colors[1].css})`;
    strip.title = colors.map((c) => c.label).join(" → ");
    box.appendChild(strip);
  } else {
    for (const c of colors) {
      const sw = document.createElement("span"); sw.className = "perm-swatch";
      const dot = document.createElement("i"); dot.style.background = c.css;
      sw.append(dot, document.createTextNode(c.label));
      box.appendChild(sw);
    }
  }
  if (ev.image && ev.image.startsWith("data:image/")) {
    const img = document.createElement("img"); img.className = "perm-image"; img.src = ev.image; img.alt = "";
    box.appendChild(img);
  }
  return box;
}

function settleCard(card, decision) {
  if (card.classList.contains("settled")) return;
  card.classList.add("settled", decision === "allow" ? "allowed" : "denied");
  const btns = card.querySelector(".perm-btns");
  const note = document.createElement("div"); note.className = "perm-result";
  note.textContent = decision === "allow" ? "Allowed" : "Not allowed";
  btns.replaceWith(note);
  card.querySelector(".perm-visual")?.remove();
  if (document.activeElement === document.body) input.focus();
}

// ---------- mode menu

function showMode(m) {
  if (!MODES[m]) return;
  mode = m;
  $("mode-label").textContent = MODES[m].label;
  $("mode-icon").innerHTML = MODES[m].icon;
  $("mode-btn").dataset.mode = m;
  renderModeMenu();
}
async function setMode(m) {
  const before = mode;
  showMode(m);
  try { await api("/api/mode", { mode: m }); }
  catch (e) { showMode(before); toast(e.message, true); }
}
function renderModeMenu() {
  const menu = $("mode-menu");
  menu.textContent = "";
  for (const key of MODE_ORDER) {
    const b = document.createElement("button");
    b.type = "button"; b.className = "mode-item" + (key === mode ? " on" : ""); b.setAttribute("role", "menuitemradio");
    b.setAttribute("aria-checked", key === mode);
    b.innerHTML = `<span class="mode-icon">${MODES[key].icon}</span><span class="mode-text"><span class="mode-name"></span><span class="mode-desc"></span></span>` +
      '<svg class="check" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="m5 12 5 5 9-10"/></svg>';
    b.querySelector(".mode-name").textContent = MODES[key].label;
    b.querySelector(".mode-desc").textContent = MODES[key].desc;
    b.onclick = () => { setMode(key); toggleMenu(false); input.focus(); };
    menu.appendChild(b);
  }
  const hint = document.createElement("div"); hint.className = "mode-hint"; hint.textContent = "Shift+Tab to switch";
  menu.appendChild(hint);
}
function toggleMenu(open) {
  const menu = $("mode-menu"), btn = $("mode-btn");
  open = open ?? menu.hidden;
  menu.hidden = !open; btn.setAttribute("aria-expanded", open);
  if (open) (menu.querySelector(".mode-item.on") || menu.querySelector(".mode-item")).focus();
}
$("mode-btn").addEventListener("click", (e) => { e.stopPropagation(); toggleMenu(); });
document.addEventListener("click", (e) => { if (!e.target.closest(".mode-wrap")) toggleMenu(false); });
$("mode-menu").addEventListener("keydown", (e) => {
  const items = [...$("mode-menu").querySelectorAll(".mode-item")], i = items.indexOf(document.activeElement);
  if (e.key === "Escape") { e.preventDefault(); toggleMenu(false); $("mode-btn").focus(); }
  else if (e.key === "ArrowDown" || e.key === "ArrowUp") {
    e.preventDefault(); items[(i + (e.key === "ArrowDown" ? 1 : items.length - 1)) % items.length].focus();
  }
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Tab" && e.shiftKey && !e.target.closest(".perm, .mode-menu")) {
    e.preventDefault(); setMode(MODE_ORDER[(MODE_ORDER.indexOf(mode) + 1) % MODE_ORDER.length]);
    toast(MODES[mode].label);
  }
});

// ---------- actions

function toast(msg, bad) {
  const t = $("toast"); t.textContent = msg; t.className = "toast show" + (bad ? " bad" : "");
  clearTimeout(toast.timer); toast.timer = setTimeout(() => (t.className = "toast"), 2200);
}
async function copy(text) {
  try { await navigator.clipboard.writeText(text); }
  catch { const ta = document.createElement("textarea"); ta.value = text; document.body.appendChild(ta); ta.select(); document.execCommand("copy"); ta.remove(); }
  toast("Copied");
}

function setBusy(on) {
  busy = on; document.body.classList.toggle("busy", on);
  sendBtn.title = on ? "Stop" : "Send (Enter)";
  updateSend();
}
function updateSend() { sendBtn.disabled = !busy && !input.value.trim(); }

async function send(message, { shown, document: whole } = {}) {
  if (busy || !message.trim()) return;
  addUser(shown || message);
  const view = addAssistant();
  setBusy(true);
  try {
    const r = await fetch("/api/send", {
      method: "POST",
      headers: { "X-Token": token, "Content-Type": "application/json" },
      body: JSON.stringify({ message, options: { selection: opts.selection, document: whole ?? opts.document, mode } }),
    });
    if (!r.ok || !r.body) {
      const d = await r.json().catch(() => ({})); throw new Error(d.error || `HTTP ${r.status}`);
    }
    const reader = r.body.getReader(), dec = new TextDecoder();
    let buf = "", finished = false;
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      let k;
      while ((k = buf.indexOf("\n\n")) >= 0) {
        const chunk = buf.slice(0, k); buf = buf.slice(k + 2);
        if (!chunk.startsWith("data: ")) continue;
        const ev = JSON.parse(chunk.slice(6));
        if (ev.type === "delta") view.delta(ev.text);
        else if (ev.type === "block") view.block();
        else if (ev.type === "tool") view.tool(ev.name);
        else if (ev.type === "permission") view.permission(ev);
        else if (ev.type === "permission_done") view.permissionDone(ev);
        else if (ev.type === "done") { view.done(ev.text); finished = true; }
        else if (ev.type === "error") { view.error(ev.message); finished = true; }
      }
    }
    if (!finished) view.error("The connection to LibreOffice was lost.");
  } catch (e) {
    view.error(e.message);
  } finally {
    setBusy(false); refreshState();
  }
}

// ---------- wiring

$("composer").addEventListener("submit", (e) => {
  e.preventDefault();
  if (busy) { api("/api/stop", {}).catch(() => {}); return; }
  const text = input.value; input.value = ""; autosize(); updateSend(); send(text);
});
input.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); if (!busy) $("composer").requestSubmit(); }
});
function autosize() { input.style.height = "auto"; input.style.height = Math.min(input.scrollHeight, 220) + "px"; }
input.addEventListener("input", () => { autosize(); updateSend(); });
document.querySelectorAll(".pill").forEach((p) => p.addEventListener("click", () => {
  const k = p.dataset.opt; opts[k] = !opts[k]; p.classList.toggle("on", opts[k]);
}));
$("new").addEventListener("click", async () => {
  if (busy) return;
  await api("/api/new", {}).catch(() => {});
  thread.querySelectorAll(".msg").forEach((m) => m.remove());
  $("empty").style.display = ""; input.placeholder = "How can I help you today?"; input.focus();
});

showMode(mode);
refreshState().then(() => { if (!docKind) renderSuggestions(); });
stateTimer = setInterval(() => { if (!document.hidden && !busy) refreshState(); }, 2000);
updateSend();
input.focus();

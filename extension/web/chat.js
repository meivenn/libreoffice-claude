"use strict";
// Claude chat window: talks to chatserver.py on 127.0.0.1 with a per-session token.

const token = new URLSearchParams(location.search).get("t") || "";
const $ = (id) => document.getElementById(id);
const thread = $("thread"), scroller = $("scroll"), input = $("input"), sendBtn = $("send");
const opts = { selection: true, document: false, edit: false };
let busy = false, docKind = null, stateTimer = null;

const SUGGESTIONS = {
  text: [
    ["Improve the selected text", "Improve the writing of my selection. Reply with only the new text.", false],
    ["Fix spelling and grammar", "Fix the spelling and grammar of my selection. Reply with only the corrected text.", false],
    ["Summarize this document", "Summarize this document in a few bullet points.", true],
    ["Suggest a better title", "Suggest three better titles for this document.", true],
  ],
  presentation: [
    ["Tighten this slide's wording", "Rewrite the selected text to be shorter and punchier. Reply with only the new text.", false],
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
  insert: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></svg>',
  replace: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h13l-3-3M20 17H7l3 3"/></svg>',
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
  const md = el.querySelector(".md"), status = el.querySelector(".status"), avatar = el.querySelector(".logo");
  avatar.classList.add(thinkingClass());
  const settle = () => { avatar.className = "logo"; avatar.src = "/logo"; };
  let text = "";
  return {
    tool(name) { status.style.display = ""; status.querySelector(".label").textContent = `Working on the document (${name})…`; },
    block() { if (text) text += "\n\n"; },
    delta(t) {
      status.style.display = "none"; text += t;
      md.innerHTML = markdown(text); md.classList.add("caret"); scrollDown();
    },
    done(final) {
      settle(); status.remove(); md.classList.remove("caret");
      text = final || text; md.innerHTML = markdown(text);
      const acts = document.createElement("div"); acts.className = "actions";
      for (const [key, label, fn] of [["copy", "Copy", () => copy(text)],
                                      ["insert", "Insert", () => apply(text, "cursor")],
                                      ["replace", "Replace selection", () => apply(text, "replace")]]) {
        const b = document.createElement("button"); b.className = "act"; b.innerHTML = ICONS[key] + `<span>${label}</span>`;
        b.onclick = fn; acts.appendChild(b);
      }
      el.querySelector(".body").appendChild(acts); scrollDown();
    },
    error(msg) {
      settle(); status.remove(); md.classList.remove("caret");
      const e = document.createElement("div"); e.className = "error"; e.textContent = msg;
      el.querySelector(".body").appendChild(e); scrollDown();
    },
  };
}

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
async function apply(text, mode) {
  try { const r = await api("/api/apply", { text, mode }); toast(r.message || "Done"); }
  catch (e) { toast(e.message, true); }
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
      body: JSON.stringify({ message, options: { selection: opts.selection, document: whole ?? opts.document, edit: opts.edit } }),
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

refreshState().then(() => { if (!docKind) renderSuggestions(); });
stateTimer = setInterval(() => { if (!document.hidden && !busy) refreshState(); }, 2000);
updateSend();
input.focus();

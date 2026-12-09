"use strict";

const $ = (id) => document.getElementById(id);
const chat = $("chat");
const scroller = $("scroll");
const input = $("input");
const sendBtn = $("sendBtn");

const state = { cwd: "", model: "", sessions: [], id: null, busy: false, approvalRid: null, askShell: true, hasKey: false, tools: [], seq: 0 };

/* ------------------------------------------------------------------ markdown */

const esc = (s) =>
  String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);

function inline(s) {
  return s
    .replace(/`([^`]+)`/g, (_, c) => `<code>${c}</code>`)
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/(^|[^*\w])\*([^*\n]+)\*/g, "$1<em>$2</em>")
    .replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
}

// ponytail: hand-rolled markdown — no deps. Re-renders the whole block per delta, which
// is fine at chat sizes; swap in a worker/incremental renderer only if it ever lags.
function md(src) {
  const lines = String(src).replace(/\r\n/g, "\n").split("\n");
  const out = [];
  let i = 0;
  let list = null;
  const closeList = () => {
    if (list) out.push(`</${list}>`);
    list = null;
  };

  while (i < lines.length) {
    const line = lines[i];

    if (/^\s*```/.test(line)) {
      const lang = line.trim().slice(3).trim();
      const buf = [];
      i++;
      while (i < lines.length && !/^\s*```/.test(lines[i])) buf.push(lines[i++]);
      i++;
      closeList();
      out.push(`<pre class="code" data-lang="${esc(lang)}"><code>${esc(buf.join("\n"))}</code></pre>`);
      continue;
    }

    const heading = line.match(/^(#{1,6})\s+(.*)$/);
    if (heading) {
      closeList();
      const level = Math.min(heading[1].length, 4);
      out.push(`<h${level}>${inline(esc(heading[2]))}</h${level}>`);
      i++;
      continue;
    }

    if (/^\s*(---|\*\*\*|___)\s*$/.test(line)) {
      closeList();
      out.push("<hr>");
      i++;
      continue;
    }

    if (/^\s*>/.test(line)) {
      closeList();
      const buf = [];
      while (i < lines.length && /^\s*>/.test(lines[i])) buf.push(lines[i++].replace(/^\s*>\s?/, ""));
      out.push(`<blockquote>${inline(esc(buf.join(" ")))}</blockquote>`);
      continue;
    }

    if (line.includes("|") && i + 1 < lines.length && /^\s*\|?[\s:|-]+\|[\s:|-]*$/.test(lines[i + 1])) {
      closeList();
      const cells = (row) => row.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
      const head = cells(line);
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].includes("|") && lines[i].trim()) rows.push(cells(lines[i++]));
      out.push(
        `<table><thead><tr>${head.map((c) => `<th>${inline(esc(c))}</th>`).join("")}</tr></thead><tbody>` +
          rows.map((r) => `<tr>${r.map((c) => `<td>${inline(esc(c))}</td>`).join("")}</tr>`).join("") +
          "</tbody></table>"
      );
      continue;
    }

    const item = line.match(/^(\s*)([-*+]|\d+\.)\s+(.*)$/);
    if (item) {
      const ordered = /\d/.test(item[2]);
      const kind = ordered ? "ol" : "ul";
      if (list !== kind) {
        closeList();
        out.push(`<${kind}>`);
        list = kind;
      }
      out.push(`<li>${inline(esc(item[3]))}</li>`);
      i++;
      continue;
    }

    if (!line.trim()) {
      closeList();
      i++;
      continue;
    }

    closeList();
    const buf = [];
    while (i < lines.length && lines[i].trim() && !/^\s*(```|#{1,6}\s|>|([-*+]|\d+\.)\s)/.test(lines[i])) {
      buf.push(lines[i++]);
    }
    if (!buf.length) buf.push(lines[i++]);
    out.push(`<p>${buf.map((l) => inline(esc(l))).join("<br>")}</p>`);
  }
  closeList();
  return out.join("\n");
}

/* ------------------------------------------------------------------ helpers */

const fmtTime = (sec) => {
  const age = Date.now() / 1000 - sec;
  if (age < 60) return "just now";
  if (age < 3600) return `${Math.floor(age / 60)}m ago`;
  if (age < 86400) return `${Math.floor(age / 3600)}h ago`;
  return `${Math.floor(age / 86400)}d ago`;
};

const fmtMs = (ms) => (ms < 1000 ? `${Math.round(ms)}ms` : `${(ms / 1000).toFixed(1)}s`);

const clip = (text, max) =>
  text.length > max ? `${text.slice(0, max)}\n… [${text.length - max} more chars]` : text;

const lastLine = (text) => {
  const rows = text.trimEnd().split("\n").filter((l) => l.trim());
  return rows.length ? rows[rows.length - 1].trim().slice(0, 140) : "";
};

function summarize(name, args) {
  if (!args || typeof args !== "object") return "";
  if (name === "bash") return String(args.command || "");
  if (args.path) {
    if (name === "read" && (args.offset || args.limit)) return `${args.path} · ${args.offset || 1}+${args.limit || ""}`;
    if (name === "write") return `${args.path} · ${String(args.content || "").length} chars`;
    if (name === "edit") return `${args.path} · ${(args.edits || [1]).length} edit(s)`;
    return String(args.path);
  }
  return JSON.stringify(args).slice(0, 120);
}

const nearBottom = () => scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 160;
const scrollToBottom = () => { scroller.scrollTop = scroller.scrollHeight; };
const scrollMaybe = () => { if (nearBottom()) scrollToBottom(); };

function note(text) {
  const el = document.createElement("div");
  el.className = "note";
  el.textContent = text;
  chat.appendChild(el);
  scrollMaybe();
}

/* --------------------------------------------------------------- transcript */

class TurnNode {
  constructor(list, showRole) {
    this.el = document.createElement("div");
    this.el.className = "turn assistant";
    if (showRole) {
      const role = document.createElement("div");
      role.className = "role";
      role.textContent = state.model || "assistant";
      this.el.appendChild(role);
    }
    list.appendChild(this.el);
    this.think = null;
    this.textEl = null;
    this.textRaw = "";
    this.tools = new Map();
  }

  thinking(delta) {
    if (!this.think) {
      const wrap = document.createElement("div");
      wrap.className = "thinking";
      const head = document.createElement("button");
      head.className = "thinking-head";
      head.innerHTML = '<span class="spin"></span><span>Thinking</span><span class="thinking-preview"></span><span class="chev">▶</span>';
      const body = document.createElement("div");
      body.className = "thinking-body";
      head.onclick = () => wrap.classList.toggle("open");
      wrap.append(head, body);
      this.el.appendChild(wrap);
      this.think = { wrap, head, body, raw: "" };
    }
    this.think.raw += delta;
    this.think.body.textContent = this.think.raw;
    this.think.head.querySelector(".thinking-preview").textContent = lastLine(this.think.raw);
    scrollMaybe();
  }

  endThinking() {
    if (!this.think) return;
    const spin = this.think.head.querySelector(".spin");
    if (spin) spin.remove();
    this.think.head.querySelector(".thinking-preview").textContent = `${this.think.raw.length} chars`;
  }

  text(delta) {
    if (!this.textEl) {
      this.textEl = document.createElement("div");
      this.textEl.className = "md";
      this.el.appendChild(this.textEl);
    }
    this.textRaw += delta;
    if (this.raf) return;
    this.raf = requestAnimationFrame(() => {
      this.raf = 0;
      this.textEl.innerHTML = md(this.textRaw);
      scrollMaybe();
    });
  }

  toolStart(ev) {
    const card = document.createElement("div");
    card.className = "tool";
    const head = document.createElement("button");
    head.className = "tool-head";
    head.innerHTML = '<span class="tool-verb"></span><span class="tool-args"></span><span class="tool-meta">…</span><span class="tool-chev">▶</span>';
    head.querySelector(".tool-verb").textContent = ev.name;
    head.querySelector(".tool-args").textContent = summarize(ev.name, ev.args);
    const body = document.createElement("div");
    body.className = "tool-body";
    head.onclick = () => card.classList.toggle("open");
    card.append(head, body);
    this.el.appendChild(card);
    this.tools.set(ev.callId, { card, body, meta: head.querySelector(".tool-meta"), t0: performance.now(), args: ev.args });
    scrollMaybe();
  }

  toolEnd(ev) {
    const tool = this.tools.get(ev.callId);
    if (!tool) return;
    const ms = performance.now() - tool.t0;
    tool.meta.textContent = `${ev.isError ? "error" : "ok"} · ${fmtMs(ms)}`;
    if (ev.isError) {
      tool.card.classList.add("err", "open");
      this.endThinking();
    }

    const argsSec = document.createElement("div");
    argsSec.className = "tool-sec";
    argsSec.innerHTML = '<div class="tool-label">args</div><pre></pre>';
    argsSec.querySelector("pre").textContent = clip(JSON.stringify(tool.args ?? {}, null, 2), 3000);

    const resSec = document.createElement("div");
    resSec.className = "tool-sec";
    resSec.innerHTML = `<div class="tool-label">${ev.isError ? "error" : "result"}</div><pre></pre>`;
    const content = String(ev.content || "").trim();
    resSec.querySelector("pre").textContent = content ? clip(content, 6000) : "(empty)";

    tool.body.append(argsSec, resSec);
    scrollMaybe();
  }

  error(message) {
    const el = document.createElement("div");
    el.className = "err-note";
    el.textContent = message;
    this.el.appendChild(el);
    scrollMaybe();
  }
}

class Transcript {
  constructor(list) {
    this.list = list;
    this.turn = null;
    this.labelShown = false;
  }

  reset() {
    this.turn = null;
    this.labelShown = false;
  }

  turnStart() {
    this.turn = new TurnNode(this.list, !this.labelShown);
    this.labelShown = true;
  }

  current() {
    if (!this.turn) this.turnStart();
    return this.turn;
  }

  user(text) {
    this.reset();
    const el = document.createElement("div");
    el.className = "turn user";
    const bubble = document.createElement("div");
    bubble.className = "bubble";
    bubble.textContent = text;
    el.append(bubble);
    this.list.appendChild(el);
    scrollToBottom();
  }
}

const view = new Transcript(chat);

function handleEvent(ev) {
  switch (ev.type) {
    case "user": view.user(ev.text); break;
    case "agent_start": view.reset(); break;
    case "turn_start": view.turnStart(); break;
    case "thinking_delta": view.current().thinking(ev.text); break;
    case "text_delta": view.current().text(ev.text); break;
    case "turn_end": view.current().endThinking(); break;
    case "tool_start": view.current().toolStart(ev); break;
    case "tool_end": view.current().toolEnd(ev); break;
    case "error": view.current().error(ev.message); break;
    case "context_trimmed": note(`[dropped ${ev.dropped} earlier messages to fit the context window]`); break;
    case "context_usage": setContextMeter(ev.current_tokens, ev.window_tokens); break;
    case "context_compressed":
      setContextMeter(ev.after_tokens, ctxWindow);
      note(compressionNote(ev));
      break;
    case "agent_end":
      view.current().endThinking();
      view.reset();
      if (ev.reason === "aborted") note("[aborted]");
      else if (ev.reason === "max_turns") note("[stopped: max turns reached]");
      break;
  }
}

/* ------------------------------------------------------------------- server */

async function api(path, body) {
  const res = await fetch(path, {
    method: body ? "POST" : "GET",
    headers: body ? { "Content-Type": "application/json", "X-Mini-Agent": "1" } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `${res.status} ${res.statusText}`);
  return data;
}

function renderSessions(sessions) {
  state.sessions = sessions;
  const list = $("sessions");
  list.textContent = "";
  for (const s of sessions) {
    const row = document.createElement("div");
    row.className = "session";
    row.setAttribute("aria-current", String(s.id === state.id));
    row.innerHTML =
      '<button class="session-main"><div class="session-title"></div><div class="session-meta"></div></button>' +
      '<button class="session-del" title="Delete this chat">×</button>';
    row.querySelector(".session-title").textContent = s.title;
    row.querySelector(".session-meta").textContent = `${s.messages} msg${s.messages === 1 ? "" : "s"} · ${fmtTime(s.created)}${s.running ? " · running" : ""}`;
    row.querySelector(".session-main").onclick = () => {
      $("side").classList.remove("open");
      openSession(s.id);
    };
    row.querySelector(".session-del").onclick = (e) => {
      e.stopPropagation();
      deleteSession(s);
    };
    list.appendChild(row);
  }
}

async function deleteSession(s) {
  if (!confirm(`Delete "${s.title}"?\nIts transcript is removed from ~/.mini_agent/sessions.`)) return;
  closeStream();
  await api("/api/session/delete", { session: s.id }).catch(() => {});
  if (state.id === s.id) state.id = null;
  const data = await refreshState();
  const next = data.sessions[0];
  if (next) await openSession(next.id);
  else await newSession();
}

/* --------------------------------------------------------------- workspace */

let wsPaths = [];

function renderWorkspaceChips(paths) {
  wsPaths = paths;
  const box = $("wsRecent");
  box.textContent = "";
  for (const path of paths) {
    if (path === state.cwd) continue;
    const chip = document.createElement("button");
    chip.className = "ws-chip";
    chip.type = "button";
    chip.title = path;
    chip.textContent = path;
    chip.onclick = () => switchWorkspace(path);
    box.appendChild(chip);
  }
}

function openWorkspaceEditor(open) {
  const box = $("wsEdit");
  box.hidden = !open;
  $("wsErr").hidden = true;
  if (!open) return;
  const input = $("wsInput");
  input.value = state.cwd;
  input.title = state.cwd; // the box clips a long path; hovering gives the whole thing
  input.focus();
  input.select();
}

async function switchWorkspace(path) {
  // no local guard here: the server already rejects an empty or non-directory path, and two
  // copies of that rule is how one of them ends up silently doing nothing
  try {
    const data = await api("/api/workspace", { path: String(path || "") });
    closeStream(); // the stream belongs to a session in the old workspace
    openWorkspaceEditor(false);
    state.cwd = data.cwd;
    renderSessions(data.sessions || []);
    renderWorkspaceChips(data.workspaces || []);
    $("cwd").textContent = data.cwd;
    $("cwdSide").textContent = data.cwd;
    $("cwdSide").title = `Switch workspace — ${data.cwd}`;
    $("cwd").title = data.cwd;
    $("emptyCwd").textContent = data.cwd;
    const next = (data.sessions || [])[0];
    if (next) await openSession(next.id);
    else await newSession();
  } catch (err) {
    $("wsErr").textContent = String(err.message || err);
    $("wsErr").hidden = false;
  }
}

async function pickWorkspace() {
  // The dialog is the OS's, opened by the server: the page cannot see a real path, only
  // opaque file handles. While it is up this request is simply pending.
  const btn = $("wsPick");
  const label = btn.textContent;
  btn.disabled = true;
  btn.textContent = "Choosing…";
  $("wsErr").hidden = true;
  try {
    const data = await api("/api/workspace/pick", {});
    if (data.cancelled) return; // the box keeps whatever it had
    $("wsInput").value = data.path;
    $("wsInput").title = data.path;
    await switchWorkspace(data.path);
  } catch (err) {
    $("wsErr").textContent = String(err.message || err);
    $("wsErr").hidden = false;
  } finally {
    btn.disabled = false;
    btn.textContent = label;
  }
}

async function refreshState() {
  const data = await api("/api/state");
  state.cwd = data.cwd;
  state.model = data.model || state.model;
  $("cwd").textContent = data.cwd;
  $("cwdSide").textContent = data.cwd;
  $("cwdSide").title = `Switch workspace — ${data.cwd}`;
  $("cwd").title = data.cwd;
  renderWorkspaceChips(data.workspaces || []);
  $("model").textContent = state.model || "model";
  state.askShell = data.askShell !== false;
  state.hasKey = !!data.hasKey;
  state.tools = data.tools || [];
  $("keyWarn").hidden = state.hasKey;
  $("emptyCwd").textContent = data.cwd;
  renderSessions(data.sessions);
  const current = data.sessions.find((s) => s.id === state.id);
  if (current) $("title").textContent = current.title;
  return data;
}

async function openSession(id) {
  const data = await api(`/api/session?id=${encodeURIComponent(id)}`);
  closeStream();
  state.id = data.session.id;
  state.seq = data.total;
  view.reset();
  chat.textContent = "";
  $("title").textContent = data.session.title;
  localStorage.setItem("mini-agent-session", id);
  const ctx = data.session && data.session.context;
  if (ctx) setContextMeter(ctx.current_tokens, ctx.window_tokens);
  else setContextMeter(null, null);
  renderSessions(state.sessions.map((s) => (s.id === id ? data.session : s)));

  // Only the tail was sent. The rest is one click away rather than a second of blocking render.
  if (data.offset > 0) chat.appendChild(earlierNote(id, data.offset));
  for (const ev of data.events) handleEvent(ev);
  $("empty").hidden = chat.children.length > 0;
  scrollToBottom();
  requestAnimationFrame(scrollToBottom); // markdown lands a frame later and grows the list
  // a turn that outlived its tab: re-attach and catch up from where the log ends
  if (data.session.running) subscribe();
  else setBusy(false);
}

function earlierNote(id, hidden) {
  const el = document.createElement("button");
  el.className = "earlier";
  el.textContent = `↑ ${hidden.toLocaleString()} earlier events not shown — load them`;
  el.onclick = async () => {
    el.remove();
    const full = await api(`/api/session?id=${encodeURIComponent(id)}&tail=all`);
    view.reset();
    chat.textContent = "";
    for (const ev of full.events) handleEvent(ev);
    scrollToBottom();
  };
  return el;
}

async function newSession() {
  if (state.busy) return;
  const data = await api("/api/sessions", { cwd: state.cwd });
  await refreshState();
  await openSession(data.session.id);
  input.focus();
}

/* ---------------------------------------------------------------- send/stop */

function setBusy(busy) {
  state.busy = busy;
  sendBtn.classList.toggle("stop", busy);
  sendBtn.textContent = busy ? "■" : "↑";
  sendBtn.title = busy ? "Stop" : "Send (⏎)";
  sendBtn.disabled = false;
  $("status").textContent = busy ? "working…" : "ready";
  if (busy) startApprovalPolling();
  else stopApprovalPolling();
}

async function send() {
  const prompt = input.value.trim();
  if (!prompt || state.busy || !state.id) return;

  setBusy(true);
  try {
    const res = await api("/api/chat", { session: state.id, prompt, approveShell: state.askShell });
    input.value = "";
    autoGrow();
    $("empty").hidden = true;
    if (res.session) $("title").textContent = res.session.title;
    subscribe();
  } catch (err) {
    setBusy(false);
    view.current().error(String(err.message || err));
  }
}

/* The run happens server-side, so the page just tails the event log. EventSource reconnects
   on its own; `seq` makes a replayed batch harmless and lets a reopened tab catch up. */
let source = null;

function subscribe() {
  if (!state.id) return;
  closeStream();
  setBusy(true);
  const since = state.seq;
  source = new EventSource(`/api/events?session=${encodeURIComponent(state.id)}&since=${since}`);
  source.onmessage = (e) => {
    let ev;
    try {
      ev = JSON.parse(e.data);
    } catch {
      return;
    }
    if (ev.type === "heartbeat") return;
    if (ev.type === "stream_end") {
      closeStream();
      setBusy(false);
      refreshState().catch(() => {});
      return;
    }
    if (typeof ev.seq === "number") {
      if (ev.seq < state.seq) return; // already rendered before the reconnect
      state.seq = ev.seq + 1;
    }
    handleEvent(ev);
    scrollMaybe();
  };
  source.onerror = () => {
    // EventSource retries this URL by itself; `since` makes the replay dedupe cleanly.
    // A hard failure (server gone) surfaces through the open-session notice instead.
    if (source && source.readyState === EventSource.CLOSED) {
      closeStream();
      setBusy(false);
      note("[stream closed — reload to re-attach]");
    }
  };
}

function closeStream() {
  if (source) {
    source.close();
    source = null;
  }
}

async function stop() {
  if (!state.id) return;
  await api("/api/abort", { session: state.id }).catch(() => {});
}

/* ------------------------------------------------------- shell approval flow */

let pollTimer = null;
let approvalEl = null;

function startApprovalPolling() {
  stopApprovalPolling();
  pollTimer = setInterval(checkApproval, 600);
}
function stopApprovalPolling() {
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = null;
  if (approvalEl) {
    approvalEl.remove();
    approvalEl = null;
  }
}

async function checkApproval() {
  if (!state.busy || !state.id || approvalEl) return;
  try {
    const data = await api(`/api/approval?session=${encodeURIComponent(state.id)}`);
    if (data.approval && data.approval.rid !== state.approvalRid) showApproval(data.approval);
  } catch {
    /* transient: next tick */
  }
}

function showApproval(request) {
  state.approvalRid = request.rid;
  const el = document.createElement("div");
  el.className = "approval";
  el.innerHTML =
    '<div class="approval-q">The agent wants to run a shell command</div><code></code>' +
    '<div class="approval-actions"><button class="btn primary">Run</button><button class="btn">Deny</button></div>';
  el.querySelector("code").textContent = request.command;
  const [runBtn, denyBtn] = el.querySelectorAll("button");
  const answer = async (allow) => {
    runBtn.disabled = denyBtn.disabled = true;
    await api("/api/approve", { session: state.id, rid: request.rid, allow }).catch(() => {});
    el.remove();
    approvalEl = null;
    if (!allow) note("[shell command denied]");
  };
  runBtn.onclick = () => answer(true);
  denyBtn.onclick = () => answer(false);
  approvalEl = el;
  chat.appendChild(el);
  scrollToBottom();
}

/* ------------------------------------------------------------------ settings */

const settingsFields = {
  base_url: "setBaseUrl",
  temperature: "setTemp",
  max_tokens: "setMaxTokens",
  max_turns: "setMaxTurns",
  system_prompt: "setSystemPrompt",
  context_window: "setContextWindow",
};

/* The model is a dropdown filled from GET /api/models, with "自定义…" as the escape hatch:
   a gateway that has no /models must still let you type a model name. */
const CUSTOM_MODEL = "__custom__";

function setModelOptions(models, current, placeholder) {
  const sel = $("setModel");
  const list = [];
  for (const name of [current, ...(models || [])]) {
    if (name && !list.includes(name)) list.push(name);
  }
  sel.textContent = "";
  if (placeholder) {
    const loading = document.createElement("option");
    loading.value = "";
    loading.textContent = placeholder;
    loading.disabled = true;
    sel.appendChild(loading);
  }
  for (const name of list) {
    const opt = document.createElement("option");
    opt.value = name;
    opt.textContent = name;
    sel.appendChild(opt);
  }
  const custom = document.createElement("option");
  custom.value = CUSTOM_MODEL;
  custom.textContent = "自定义…";
  sel.appendChild(custom);

  if (placeholder) sel.value = "";
  else if (list.includes(current)) sel.value = current;
  else if (list.length) sel.value = list[0];
  else sel.value = CUSTOM_MODEL; // nothing known at all: make typing the only option
  syncCustomModel();
}

/** Reveal the text box only when "自定义…" is the selection. */
function syncCustomModel() {
  const custom = $("setModel").value === CUSTOM_MODEL;
  $("modelCustomRow").hidden = !custom;
  if (custom) $("setModelCustom").focus({ preventScroll: true });
}

function modelSelectValue() {
  const sel = $("setModel");
  const value = sel.value === CUSTOM_MODEL ? $("setModelCustom").value : sel.value;
  return (value || "").trim() || state.model || "";
}

async function loadModels() {
  const sel = $("setModel");
  const current = modelSelectValue() || state.model || "";
  sel.disabled = true;
  $("refreshModels").disabled = true;
  setModelOptions([current], current, "加载中…");
  try {
    const data = await api("/api/models");
    if (data.ok) {
      setModelOptions(data.models, data.current || current);
      $("modelHint").textContent = `${data.models.length} model${data.models.length === 1 ? "" : "s"} from the endpoint`;
      if (!data.models.length) {
        setNote("接入点没有返回任何模型，可手填名称", "bad");
        $("setModel").value = CUSTOM_MODEL;
        syncCustomModel();
      }
    } else if (data.code === "no_key") {
      // Not an error — nothing is configured yet. Keep the drawer quiet and just say why
      // the list is empty, so the first open does not greet the user with red text.
      $("modelHint").textContent = "save an API key to load the list";
      setModelOptions([current], current);
    } else {
      setNote(`模型列表获取失败：${data.error || data.code}（可手填）`, "bad");
      setModelOptions([current], current);
      $("setModel").value = CUSTOM_MODEL;
      $("setModelCustom").value = current;
      syncCustomModel();
    }
  } catch (err) {
    setNote(`模型列表获取失败：${err.message || err}（可手填）`, "bad");
    setModelOptions([current], current);
    $("setModel").value = CUSTOM_MODEL;
    $("setModelCustom").value = current;
    syncCustomModel();
  } finally {
    sel.disabled = false;
    $("refreshModels").disabled = false;
  }
}

const TOOL_DESC = {
  read: "read a file",
  write: "create / overwrite",
  edit: "exact replace",
  bash: "shell command",
  grep: "search contents",
  find: "match filenames",
  ls: "list a directory",
};

let settingsOpen = false;

function setNote(text, kind) {
  const note = $("setNote");
  note.textContent = text || "";
  note.className = `drawer-note${kind ? ` ${kind}` : ""}`;
}

function renderToolOptions(names, enabled) {
  const box = $("setTools");
  box.textContent = "";
  for (const name of names) {
    const label = document.createElement("label");
    label.className = "tool-opt";
    label.innerHTML = '<input type="checkbox"><span><b></b><i></i></span>';
    label.querySelector("input").checked = enabled.includes(name);
    label.querySelector("b").textContent = name;
    label.querySelector("i").textContent = TOOL_DESC[name] || "";
    label.querySelector("input").onchange = syncAskShell;
    box.appendChild(label);
  }
  syncAskShell();
}

/** The approval switch means nothing without bash, so grey it out with the tool. */
function syncAskShell() {
  const bash = [...$("setTools").querySelectorAll("label")].some(
    (label) => label.querySelector("b").textContent === "bash" && label.querySelector("input").checked
  );
  $("setAskShell").disabled = !bash;
  $("setAskShell").closest(".check").classList.toggle("off", !bash);
}

function fillSettings(s) {
  renderToolOptions(s.toolNames || [], s.tools || []);
  for (const [key, id] of Object.entries(settingsFields)) {
    $(id).value = s[key] === null || s[key] === undefined ? "" : s[key];
  }
  $("setModelCustom").value = "";
  setModelOptions([], s.model || "");
  $("setAskShell").checked = !!s.ask_shell;
  $("setSummarize").checked = !!s.summarize;
  $("setApiKey").value = "";
  $("setApiKey").placeholder = s.hasKey ? `saved ${s.keyHint} — type to replace` : "sk-…";
  $("keyState").textContent = s.hasKey ? s.keyHint : "not set";
  $("setSystemPrompt").dataset.default = s.defaultPrompt;
  $("setNote").title = `stored in ${s.settingsPath}`;
  setNote("");
}

async function openSettings() {
  try {
    fillSettings(await api("/api/settings"));
  } catch (err) {
    setNote(String(err.message || err), "bad");
  }
  loadSkills();
  loadModels();
  settingsOpen = true;
  $("drawer").hidden = false;
  $("setApiKey").focus({ preventScroll: true });
}

function closeSettings() {
  settingsOpen = false;
  $("drawer").hidden = true;
  setNote("");
}

function settingsBody() {
  const body = {};
  for (const [key, id] of Object.entries(settingsFields)) body[key] = $(id).value;
  body.model = modelSelectValue();
  body.ask_shell = $("setAskShell").checked;
  body.summarize = $("setSummarize").checked;
  body.tools = [...$("setTools").querySelectorAll("label")]
    .filter((label) => label.querySelector("input").checked)
    .map((label) => label.querySelector("b").textContent);
  const key = $("setApiKey").value.trim();
  if (key) body.api_key = key; // blank means "keep the saved one"
  return body;
}

async function saveSettings() {
  $("saveBtn").disabled = true;
  setNote("saving…");
  try {
    const data = await api("/api/settings", settingsBody());
    fillSettings(data.settings);
    if (data.settings && data.settings.context_window != null) setContextMeter(ctxCurrent, data.settings.context_window);
    await refreshState();
    setNote("saved · applies to this chat and every new one", "ok");
  } catch (err) {
    setNote(`not saved: ${err.message || err}`, "bad");
  } finally {
    $("saveBtn").disabled = false;
  }
}

async function testSettings() {
  $("testBtn").disabled = true;
  setNote("calling the model…");
  try {
    const data = await api("/api/settings/test", {});
    if (data.ok) setNote(`reachable · ${data.model}${data.reply ? ` → "${data.reply.trim()}"` : ""}`, "ok");
    else setNote(data.error || "failed", "bad");
  } catch (err) {
    setNote(String(err.message || err), "bad");
  } finally {
    $("testBtn").disabled = false;
  }
}

function wireSettings() {
  $("settingsBtn").onclick = () => openSettings();
  $("keyWarn").onclick = () => openSettings();
  $("saveBtn").onclick = () => saveSettings();
  $("testBtn").onclick = () => testSettings();
  $("refreshModels").onclick = () => loadModels();
  $("setModel").onchange = syncCustomModel;
  $("resetPrompt").onclick = () => {
    $("setSystemPrompt").value = $("setSystemPrompt").dataset.default || "";
  };
  $("clearKey").onclick = async () => {
    try {
      await api("/api/settings", { clearKey: true });
      fillSettings(await api("/api/settings"));
      await refreshState();
      setNote("saved key cleared", "ok");
      loadModels(); // the list came from that key; refresh so it reflects "no key"
    } catch (err) {
      setNote(String(err.message || err), "bad");
    }
  };
  for (const el of document.querySelectorAll("[data-close]")) el.onclick = () => closeSettings();
  // Ctrl/⌘+Enter saves from inside the prompt textarea, where ⏎ sends instead
  $("drawer").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) {
      e.preventDefault();
      saveSettings();
    }
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && settingsOpen) {
      e.preventDefault();
      closeSettings();
    }
    if (e.key === "," && (e.metaKey || e.ctrlKey)) {
      e.preventDefault();
      settingsOpen ? closeSettings() : openSettings();
    }
  });
}

/* ------------------------------------------------------------------ skills */

let skillsList = [];

const SKILL_ERR = {
  too_large: "压缩包超过大小上限",
  not_zip: "不是有效的 zip 文件",
  missing_skill_md: "zip 内缺少 SKILL.md",
  missing_name: "SKILL.md 缺少 name 字段",
  bad_frontmatter: "SKILL.md 的 frontmatter 无法解析",
  zip_slip: "压缩包内包含非法路径，已拒绝解压",
  duplicate: "同名 skill 已存在",
  not_found: "没有这个 skill",
};

const skillMsg = (err) => err.message || SKILL_ERR[err.code] || "操作失败";

function fmtBytes(n) {
  if (n == null) return "";
  if (typeof n === "string") return n; // backend may already format it
  if (typeof n !== "number" || Number.isNaN(n)) return "";
  if (n < 1024) return `${n} B`;
  if (n < 1048576) return `${(n / 1024).toFixed(n < 10240 ? 1 : 0)} KB`;
  return `${(n / 1048576).toFixed(1)} MB`;
}

function setSkillNote(text, kind) {
  const el = $("skillNote");
  el.textContent = text || "";
  el.className = `skill-note${kind ? ` ${kind}` : ""}`;
  el.hidden = !text;
}

function setSkillBusy(busy) {
  $("skillDrop").classList.toggle("busy", busy);
  $("skillDropHint").textContent = busy ? "上传中…" : "拖入 .zip，或点击选择";
}

async function apiSkills(path, body) {
  const res = await fetch(path, {
    method: body ? "POST" : "GET",
    headers: body ? { "Content-Type": "application/json", "X-Mini-Agent": "1" } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const err = new Error(data.error || `${res.status} ${res.statusText}`);
    err.code = data.code;
    err.status = res.status;
    throw err;
  }
  return data;
}

function renderSkills(skills) {
  const box = $("skillList");
  box.textContent = "";
  if (!skills || !skills.length) {
    const empty = document.createElement("div");
    empty.className = "skill-empty";
    empty.textContent = "还没有 skill。上传一个 .zip 开始。";
    box.appendChild(empty);
    return;
  }
  for (const s of skills) {
    const item = document.createElement("div");
    item.className = "skill-item" + (s.enabled ? "" : " off");

    const main = document.createElement("div");
    main.className = "skill-main";
    const name = document.createElement("div");
    name.className = "skill-name";
    name.textContent = s.name || "";
    name.title = s.name || "";
    const desc = document.createElement("div");
    desc.className = "skill-desc";
    desc.textContent = s.description || "";
    desc.title = s.description || "";
    const meta = document.createElement("div");
    meta.className = "skill-meta";
    meta.textContent = [
      fmtBytes(s.size),
      s.files != null ? `${s.files} file${s.files === 1 ? "" : "s"}` : "",
      s.version ? `v${s.version}` : "",
    ].filter(Boolean).join(" · ");
    main.append(name, desc, meta);

    const sw = document.createElement("label");
    sw.className = "skill-switch";
    const toggle = document.createElement("input");
    toggle.type = "checkbox";
    toggle.checked = !!s.enabled;
    toggle.setAttribute("role", "switch");
    toggle.setAttribute("aria-label", `${s.enabled ? "停用" : "启用"} ${s.name}`);
    toggle.onchange = () => toggleSkill(s.name, toggle.checked);
    const track = document.createElement("span");
    track.className = "track";
    sw.append(toggle, track);

    const del = document.createElement("button");
    del.className = "skill-del";
    del.textContent = "×";
    del.title = "删除这个 skill";
    del.setAttribute("aria-label", `删除 ${s.name}`);
    del.onclick = () => deleteSkill(s.name);

    item.append(main, sw, del);
    box.appendChild(item);
  }
}

async function loadSkills() {
  try {
    const data = await apiSkills("/api/skills");
    skillsList = data.skills || [];
    renderSkills(skillsList);
  } catch (err) {
    setSkillNote(`加载 skill 列表失败：${skillMsg(err)}`, "bad");
    const box = $("skillList");
    box.textContent = "";
    const retry = document.createElement("button");
    retry.className = "btn";
    retry.textContent = "重试";
    retry.onclick = () => { setSkillNote(""); loadSkills(); };
    box.appendChild(retry);
  }
}

function readZipBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const dataUrl = String(reader.result || "");
      const comma = dataUrl.indexOf(",");
      resolve(comma >= 0 ? dataUrl.slice(comma + 1) : dataUrl);
    };
    reader.onerror = () => reject(new Error("读取文件失败"));
    reader.readAsDataURL(file);
  });
}

async function uploadSkill(file, overwrite) {
  setSkillNote("");
  setSkillBusy(true);
  try {
    const zip = await readZipBase64(file);
    const data = await apiSkills("/api/skills/upload", { zip, overwrite });
    const name = (data.skill && data.skill.name) || "";
    setSkillNote(`已安装「${name}」`, "ok");
    await loadSkills();
    setSkillBusy(false);
  } catch (err) {
    setSkillBusy(false);
    if (err.code === "duplicate" && !overwrite) {
      const name = ((err.message || "").match(/[「『]([^」』]+)[」』]/) || [])[1] || "";
      const msg = name ? `同名 skill「${name}」已存在，是否覆盖？` : "同名 skill 已存在，是否覆盖？";
      if (confirm(msg)) uploadSkill(file, true);
      return;
    }
    setSkillNote(skillMsg(err), "bad");
  }
}

async function toggleSkill(name, enabled) {
  setSkillNote("");
  const prev = skillsList;
  skillsList = prev.map((s) => (s.name === name ? { ...s, enabled } : s));
  renderSkills(skillsList);
  try {
    const data = await apiSkills("/api/skills/enable", { name, enabled });
    skillsList = data.skills || skillsList;
    renderSkills(skillsList);
    setSkillNote(`${enabled ? "已启用" : "已停用"}「${name}」，下一回合起生效`, "ok");
  } catch (err) {
    skillsList = prev;
    renderSkills(skillsList);
    setSkillNote(skillMsg(err), "bad");
  }
}

async function deleteSkill(name) {
  if (!confirm(`删除 skill「${name}」？其目录将从 ~/.mini_agent/skills 移除。`)) return;
  setSkillNote("");
  try {
    await apiSkills("/api/skills/delete", { name });
    await loadSkills();
    setSkillNote(`已删除「${name}」`, "ok");
  } catch (err) {
    setSkillNote(skillMsg(err), "bad");
  }
}

function wireSkills() {
  const drop = $("skillDrop");
  const file = $("skillFile");
  drop.onclick = () => file.click();
  drop.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); file.click(); }
  });
  file.onchange = () => {
    const f = file.files && file.files[0];
    if (f) uploadSkill(f, false);
    file.value = "";
  };
  ["dragenter", "dragover"].forEach((type) =>
    drop.addEventListener(type, (e) => { e.preventDefault(); drop.classList.add("drag"); })
  );
  ["dragleave", "drop"].forEach((type) =>
    drop.addEventListener(type, (e) => { e.preventDefault(); drop.classList.remove("drag"); })
  );
  drop.addEventListener("drop", (e) => {
    const f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
    if (f) uploadSkill(f, false);
  });
}

/* ------------------------------------------------------- context compression */

let ctxCurrent = null;
let ctxWindow = null;

function fmtTokens(n) {
  if (n == null || Number.isNaN(n)) return "";
  if (n < 1000) return String(Math.round(n));
  if (n < 1000000) {
    const v = n / 1000;
    return `${v >= 100 ? v.toFixed(0) : v.toFixed(1).replace(/\.0$/, "")}k`;
  }
  return `${(n / 1000000).toFixed(1).replace(/\.0$/, "")}M`;
}

function setContextMeter(current, window) {
  if (current != null) ctxCurrent = current;
  if (window != null) ctxWindow = window;
  const meter = $("ctxMeter");
  if (current == null || !window || !state.id) {
    meter.hidden = true;
    return;
  }
  const percent = Math.min(100, Math.max(0, (current / window) * 100));
  const level = percent < 60 ? "low" : percent < 80 ? "mid" : "high";
  let pct;
  if (percent <= 0) pct = "0%";
  else if (percent < 1) pct = "<1%";
  else pct = `${Math.round(percent)}%`;
  meter.hidden = false;
  meter.dataset.level = level;
  $("ctxFill").style.width = `${percent}%`;
  $("ctxText").textContent = `${pct} · ${fmtTokens(current)}/${fmtTokens(window)}`;
  meter.title = `上下文占用 ${current} / ${window} tokens`;
}

function compressionNote(ev) {
  const freed = fmtTokens(ev.freed_tokens);
  const before = fmtTokens(ev.before_tokens);
  const after = fmtTokens(ev.after_tokens);
  const levels = ev.levels || [];
  const has1 = levels.includes(1);
  const has2 = levels.includes(2);
  const range = `释放 ${freed} tokens（${before} → ${after}）`;
  if (has1 && !has2) return `[工具输出已截断，${range}]`;
  const how = has1 && has2 ? `工具截断 + ${ev.summarized ? "摘要" : "折叠"}` : ev.summarized ? "LLM 摘要" : "确定性折叠";
  return `[上下文已压缩：${how}，${range}]`;
}

/* ----------------------------------------------------------------------- ui */

function autoGrow() {
  input.style.height = "auto";
  input.style.height = `${Math.min(input.scrollHeight, 200)}px`;
}

const THEME_KEY = "mini-agent-theme";

function themePref() {
  const saved = localStorage.getItem(THEME_KEY);
  return saved === "dark" || saved === "light" ? saved : "system";
}

function paintTheme() {
  const pref = themePref();
  const dark = pref === "dark" || (pref === "system" && matchMedia("(prefers-color-scheme: dark)").matches);
  document.documentElement.dataset.theme = dark ? "dark" : "light";
  for (const btn of document.querySelectorAll("#setTheme button")) {
    btn.setAttribute("aria-pressed", String(btn.dataset.themeOpt === pref));
  }
}

function setTheme(pref) {
  if (pref === "system") localStorage.removeItem(THEME_KEY);
  else localStorage.setItem(THEME_KEY, pref);
  paintTheme();
}

function boot() {
  paintTheme();
  wireSettings();
  wireSkills();

  // quick toggle: flips to the opposite of what is on screen, leaving "system" behind
  $("themeBtn").onclick = () => setTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark");
  for (const btn of document.querySelectorAll("#setTheme button")) {
    btn.onclick = () => setTheme(btn.dataset.themeOpt);
  }
  $("newBtn").onclick = () => newSession();
  $("menuBtn").onclick = () => $("side").classList.toggle("open");

  $("cwdSide").onclick = () => openWorkspaceEditor($("wsEdit").hidden);
  $("wsCancel").onclick = () => openWorkspaceEditor(false);
  $("wsGo").onclick = () => switchWorkspace($("wsInput").value);
  $("wsPick").onclick = () => pickWorkspace();
  $("wsInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      switchWorkspace($("wsInput").value);
    }
    if (e.key === "Escape") {
      e.preventDefault();
      openWorkspaceEditor(false);
    }
  });
  sendBtn.onclick = () => (state.busy ? stop() : send());

  input.addEventListener("input", autoGrow);
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      send();
    }
    if (e.key === "Escape" && state.busy) {
      e.preventDefault();
      stop();
    }
  });

  const samples = [
    "What does this repo do? Walk me through the entry point.",
    "Run the tests and fix what fails.",
    "Find every TODO and summarise them.",
  ];
  for (const text of samples) {
    const chip = document.createElement("button");
    chip.className = "sample";
    chip.textContent = text;
    chip.onclick = () => {
      input.value = text;
      autoGrow();
      input.focus();
    };
    $("samples").appendChild(chip);
  }

  refreshState()
    .then((data) => {
      const saved = localStorage.getItem("mini-agent-session");
      const pick = data.sessions.find((s) => s.id === saved) || data.sessions[0];
      return pick ? openSession(pick.id) : newSession();
    })
    .catch((err) => note(`server: ${err.message}`));
}

boot();

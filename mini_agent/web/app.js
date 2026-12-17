"use strict";

const $ = (id) => document.getElementById(id);
const chat = $("chat");
const scroller = $("scroll");
const input = $("input");
const sendBtn = $("sendBtn");

const state = { cwd: "", model: "", sessions: [], id: null, busy: false, approvalRid: null, askRid: null, hasKey: false, tools: [], seq: 0, mode: "chat", groupId: null, groupBusy: false, groupSeq: 0, groups: [], bots: [], groupMembers: [], groupLead: "", groupApprovalRid: null, groupCollab: { goal: null, tasks: [], todos: [] } };

/* ------------------------------------------------------------------ markdown */

const esc = (s) =>
  String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);

function inline(s) {
  // Extract inline code into placeholders first so the markdown rules below never
  // touch code contents (a `**` inside backticks must stay literal).
  const codes = [];
  const body = String(s).replace(/`([^`]+)`/g, (_, c) => {
    codes.push(`<code>${c}</code>`);
    return `\u0000${codes.length - 1}\u0000`;
  });
  const out = body
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/(^|[^*\w])\*([^*\n]+)\*/g, "$1<em>$2</em>")
    .replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (_, text, url) => {
      // Only plain http(s)/mailto links are clickable; anything else (javascript:,
      // data:, …) stays literal text so a model can't plant a scriptable link.
      if (/^(https?:|mailto:)/i.test(url)) {
        return `<a href="${url}" target="_blank" rel="noopener">${text}</a>`;
      }
      return `[${text}](${url})`;
    });
  return out.replace(/\u0000(\d+)\u0000/g, (_, i) => codes[+i]);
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
  constructor(list, showRole, speaker) {
    this.el = document.createElement("div");
    this.el.className = "turn assistant";
    if (speaker) {
      const label = document.createElement("div");
      label.className = "speaker";
      label.innerHTML =
        `<span class="speaker-dot" style="background:${speaker.color}"></span>` +
        `<span class="speaker-name" style="color:${speaker.color}">${esc(speaker.name)}</span>` +
        (speaker.live ? '<span class="speaker-live"><span class="spin"></span> 正在回答…</span>' : "");
      this.el.appendChild(label);
      this.live = label.querySelector(".speaker-live");
    } else if (showRole) {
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
    this.ctxEl = null;
  }

  endSpeaking() {
    if (this.live) { this.live.remove(); this.live = null; }
  }

  /** Context usage belongs to this turn's speaker — in a group every bot has its own context. */
  setUsage(current, window) {
    if (current == null || !window) return;
    if (!this.ctxEl) {
      this.ctxEl = document.createElement("div");
      this.ctxEl.className = "ctxmeter turn-ctx";
      this.ctxEl.innerHTML =
        '<span class="ctx-bar"><span class="ctx-fill"></span></span><span class="ctx-text"></span>';
      this.el.appendChild(this.ctxEl);
    }
    const percent = Math.min(100, Math.max(0, (current / window) * 100));
    let pct;
    if (percent <= 0) pct = "0%";
    else if (percent < 1) pct = "<1%";
    else pct = `${Math.round(percent)}%`;
    this.ctxEl.dataset.level = percent < 60 ? "low" : percent < 80 ? "mid" : "high";
    this.ctxEl.querySelector(".ctx-fill").style.width = `${percent}%`;
    this.ctxEl.querySelector(".ctx-text").textContent = `${pct} · ${fmtTokens(current)}/${fmtTokens(window)}`;
    this.ctxEl.title = `上下文占用 ${current} / ${window} tokens`;
    scrollMaybe();
  }

  thinking(delta) {
    this.endSpeaking();
    if (!this.think) {
      const wrap = document.createElement("div");
      wrap.className = "thinking";
      const head = document.createElement("button");
      head.className = "thinking-head";
      head.innerHTML = '<span class="spin"></span><span>Thinking</span><span class="thinking-preview"></span><span class="chev">▶</span>';
      head.setAttribute("aria-expanded", "false");
      const body = document.createElement("div");
      body.className = "thinking-body";
      head.onclick = () => {
        const open = wrap.classList.toggle("open");
        head.setAttribute("aria-expanded", String(open));
      };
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
    this.endSpeaking();
    if (!this.think) return;
    const spin = this.think.head.querySelector(".spin");
    if (spin) spin.remove();
    this.think.head.querySelector(".thinking-preview").textContent = `${this.think.raw.length} chars`;
  }

  text(delta) {
    this.endSpeaking();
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
    this.endSpeaking();
    const card = document.createElement("div");
    card.className = "tool";
    const head = document.createElement("button");
    head.className = "tool-head";
    head.innerHTML = '<span class="tool-verb"></span><span class="tool-args"></span><span class="tool-meta">…</span><span class="tool-chev">▶</span>';
    head.setAttribute("aria-expanded", "false");
    head.querySelector(".tool-verb").textContent = ev.name;
    head.querySelector(".tool-args").textContent = summarize(ev.name, ev.args);
    const body = document.createElement("div");
    body.className = "tool-body";
    head.onclick = () => {
      const open = card.classList.toggle("open");
      head.setAttribute("aria-expanded", String(open));
    };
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
      const toolHead = tool.card.querySelector(".tool-head");
      if (toolHead) toolHead.setAttribute("aria-expanded", "true");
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
    this.endSpeaking();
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
    case "context_usage": view.current().setUsage(ev.current_tokens, ev.window_tokens); break;
    case "context_compressed": note(compressionNote(ev)); break;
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
      '<button class="session-del" title="Delete this chat" aria-label="删除这个会话">×</button>';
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
    stopApprovalPolling();
    closeGroupStream();
    stopGroupApprovalPolling();
    openWorkspaceEditor(false);
    state.cwd = data.cwd;
    renderSessions(data.sessions || []);
    renderWorkspaceChips(data.workspaces || []);
    $("cwdSide").textContent = data.cwd;
    $("cwdSide").title = `Switch workspace — ${data.cwd}`;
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
  $("cwdSide").textContent = data.cwd;
  $("cwdSide").title = `Switch workspace — ${data.cwd}`;
  renderWorkspaceChips(data.workspaces || []);
  $("model").textContent = state.model || "model";
  state.hasKey = !!data.hasKey;
  state.tools = data.tools || [];
  $("keyWarn").hidden = state.hasKey;
  $("emptyCwd").textContent = data.cwd;
  renderSessions(data.sessions);
  loadGroups();
  loadBots();
  const current = data.sessions.find((s) => s.id === state.id);
  if (current) $("title").textContent = current.title;
  return data;
}

async function openSession(id) {
  let data;
  try {
    data = await api(`/api/session?id=${encodeURIComponent(id)}`);
  } catch (err) {
    note(`server: ${err.message || err}`);
    const d = await refreshState().catch(() => null);
    const next = d ? d.sessions.find((s) => s.id !== id) : null;
    if (next) return openSession(next.id);
    return;
  }
  closeStream();
  stopApprovalPolling();
  closeGroupStream();
  stopGroupApprovalPolling();
  state.mode = "chat";
  state.groupId = null;
  $("members").hidden = true;
  state.groupCollab = { goal: null, tasks: [], todos: [] };
  renderCollab();
  input.placeholder = "Message…";
  state.id = data.session.id;
  state.seq = data.total;
  view.reset();
  chat.textContent = "";
  $("title").textContent = data.session.title;
  localStorage.setItem("mini-agent-session", id);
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
  // A running turn is server-side and outlives this page: openSession closes the old stream,
  // the old session keeps running and re-attaches when you click it again. No reason to block.
  const data = await api("/api/sessions", { cwd: state.cwd });
  await refreshState();
  await openSession(data.session.id);
  input.focus();
}

/* ---------------------------------------------------------------- send/stop */

function isBusy() {
  return state.mode === "group" ? state.groupBusy : state.busy;
}

function syncSendBtn() {
  const busy = isBusy();
  sendBtn.classList.toggle("stop", busy);
  sendBtn.textContent = busy ? "■" : "↑";
  sendBtn.title = busy ? "Stop" : "Send (⏎)";
  sendBtn.setAttribute("aria-label", busy ? "停止" : "发送");
  sendBtn.disabled = false;
}

function setBusy(busy) {
  state.busy = busy;
  syncSendBtn();
  if (busy) startApprovalPolling();
  else stopApprovalPolling();
}

function setGroupBusy(busy) {
  state.groupBusy = busy;
  syncSendBtn();
  if (busy) startGroupApprovalPolling();
  else stopGroupApprovalPolling();
}

async function send() {
  if (state.mode === "group") return sendGroup();
  const prompt = input.value.trim();
  if (!prompt || state.busy || !state.id) return;

  setBusy(true);
  try {
    const res = await api("/api/chat", { session: state.id, prompt });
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
  if (state.mode === "group") {
    if (!state.groupId) return;
    await api("/api/groups/abort", { group: state.groupId }).catch(() => {});
    return;
  }
  if (!state.id) return;
  await api("/api/abort", { session: state.id }).catch(() => {});
}

/* ------------------------------------------------------- shell approval flow */

let pollTimer = null;
let approvalEl = null;
let askEl = null;
let approvalInFlight = false;
let askInFlight = false;

function startApprovalPolling() {
  stopApprovalPolling();
  pollTimer = setInterval(() => { checkApproval(); checkAsk(); }, 600);
}
function stopApprovalPolling() {
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = null;
  if (approvalEl) {
    approvalEl.remove();
    approvalEl = null;
  }
  if (askEl) {
    askEl.remove();
    askEl = null;
  }
  state.askRid = null;
}

async function checkApproval() {
  if (!state.busy || !state.id || approvalEl || approvalInFlight) return;
  approvalInFlight = true;
  try {
    const data = await api(`/api/approval?session=${encodeURIComponent(state.id)}`);
    if (data.approval && data.approval.rid !== state.approvalRid) showApproval(data.approval);
  } catch {
    /* transient: next tick */
  } finally {
    approvalInFlight = false;
  }
}

function approvalQuestion(tool, group) {
  if (tool === "write" || tool === "edit") {
    return group ? "某个成员想修改文件" : "The agent wants to modify a file";
  }
  return group ? "某个成员想运行 shell 命令" : "The agent wants to run a shell command";
}

function showApproval(request) {
  state.approvalRid = request.rid;
  const el = document.createElement("div");
  el.className = "approval";
  el.innerHTML =
    '<div class="approval-q"></div><code></code>' +
    '<div class="approval-actions"><button class="btn primary">Run</button><button class="btn">Deny</button></div>';
  el.querySelector(".approval-q").textContent = approvalQuestion(request.tool, false);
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

async function checkAsk() {
  if (!state.busy || !state.id || askEl || askInFlight) return;
  askInFlight = true;
  try {
    const data = await api(`/api/ask?session=${encodeURIComponent(state.id)}`);
    if (data.ask && data.ask.rid !== state.askRid) showAsk(data.ask);
  } catch {
    /* transient: next tick */
  } finally {
    askInFlight = false;
  }
}

function showAsk(request) {
  state.askRid = request.rid;
  const el = document.createElement("div");
  el.className = "ask-card";
  el.setAttribute("role", "region");
  el.setAttribute("aria-label", "agent 提问");
  el.innerHTML =
    '<div class="ask-question"></div>' +
    '<div class="ask-options"></div>' +
    '<div class="ask-input-row"><input class="ask-input" type="text" placeholder="或输入你的回答…"><button class="btn primary ask-submit" type="button">提交</button></div>';
  el.querySelector(".ask-question").textContent = request.question || "";
  const optsBox = el.querySelector(".ask-options");
  for (const opt of request.options || []) {
    const btn = document.createElement("button");
    btn.className = "btn ask-opt";
    btn.type = "button";
    btn.textContent = opt;
    btn.onclick = () => answerAsk(el, request.rid, opt);
    optsBox.appendChild(btn);
  }
  const input = el.querySelector(".ask-input");
  const submitAnswer = () => {
    const val = input.value.trim();
    if (!val) return;
    answerAsk(el, request.rid, val);
  };
  el.querySelector(".ask-submit").onclick = submitAnswer;
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); submitAnswer(); }
  });
  askEl = el;
  chat.appendChild(el);
  scrollToBottom();
}

async function answerAsk(el, rid, answer) {
  for (const b of el.querySelectorAll("button")) b.disabled = true;
  el.querySelector(".ask-input").disabled = true;
  try {
    await api("/api/ask/answer", { session: state.id, rid, answer });
  } catch (err) {
    for (const b of el.querySelectorAll("button")) b.disabled = false;
    el.querySelector(".ask-input").disabled = false;
    note(`回答失败：${err.message || err}`);
    return;
  }
  el.remove();
  if (askEl === el) askEl = null;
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
    box.appendChild(label);
  }
}

function fillSettings(s) {
  renderToolOptions(s.toolNames || [], s.tools || []);
  for (const [key, id] of Object.entries(settingsFields)) {
    $(id).value = s[key] === null || s[key] === undefined ? "" : s[key];
  }
  $("setModelCustom").value = "";
  setModelOptions([], s.model || "");
  $("modelHint").textContent = "点 ↻ 从接入点获取模型列表";
  $("setPermissionMode").value = s.permission_mode || "ask";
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
  loadSchedules();
  loadSecrets();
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
  body.permission_mode = $("setPermissionMode").value;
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
    if (e.key === "Escape") {
      if (addMenuOpen) { e.preventDefault(); closeAddMenu(); return; }
      if (botsModalOpen) { e.preventDefault(); closeBotsModal(); return; }
      if (settingsOpen) { e.preventDefault(); closeSettings(); return; }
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

function setListNote(id, prefix, text, kind) {
  const el = $(id);
  el.textContent = text || "";
  el.className = `${prefix}${kind ? ` ${kind}` : ""}`;
  el.hidden = !text;
}

function setSkillNote(text, kind) { setListNote("skillNote", "skill-note", text, kind); }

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

function listDelBtn(cls, ariaLabel) {
  return `<button class="${cls}-del" title="删除" aria-label="${ariaLabel}">×</button>`;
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

/* ------------------------------------------------------------- schedules */

function fmtNextRun(ts) {
  if (!ts) return "—";
  if (typeof ts === "string") return esc(ts);
  const d = new Date(ts * 1000);
  return Number.isNaN(d.getTime()) ? String(ts) : d.toLocaleString();
}

function setSchedNote(text, kind) { setListNote("schedNote", "sched-note", text, kind); }

function renderSchedules(schedules) {
  const box = $("schedList");
  box.textContent = "";
  if (!schedules.length) {
    const empty = document.createElement("div");
    empty.className = "sched-empty";
    empty.textContent = "还没有定时任务（可在主 agent 对话里创建）";
    box.appendChild(empty);
    return;
  }
  for (const s of schedules) {
    const item = document.createElement("div");
    item.className = "sched-item" + (s.enabled ? "" : " off");
    item.innerHTML =
      '<div class="sched-main">' +
      `<div class="sched-title">${esc(s.title || s.prompt || "")}</div>` +
      `<div class="sched-meta">${s.enabled ? "启用" : "已暂停"} · 下次 ${fmtNextRun(s.next_run)}</div>` +
      '</div>' +
      '<button class="btn sched-toggle" type="button"></button>' +
      listDelBtn("sched", "删除这个定时任务");
    item.querySelector(".sched-toggle").textContent = s.enabled ? "暂停" : "恢复";
    item.querySelector(".sched-toggle").onclick = () => toggleSchedule(s.id, !s.enabled);
    item.querySelector(".sched-del").onclick = () => deleteSchedule(s.id);
    box.appendChild(item);
  }
}

async function loadSchedules() {
  try {
    const data = await api("/api/schedules");
    renderSchedules(data.schedules || []);
  } catch (err) {
    setSchedNote(`加载定时任务失败：${err.message || err}`, "bad");
    const box = $("schedList");
    box.textContent = "";
    const retry = document.createElement("button");
    retry.className = "btn";
    retry.textContent = "重试";
    retry.onclick = () => { setSchedNote(""); loadSchedules(); };
    box.appendChild(retry);
  }
}

async function toggleSchedule(id, enabled) {
  setSchedNote("");
  try {
    await api("/api/schedules/toggle", { id, enabled });
    await loadSchedules();
  } catch (err) {
    setSchedNote(String(err.message || err), "bad");
  }
}

async function deleteSchedule(id) {
  if (!confirm("删除这个定时任务？")) return;
  setSchedNote("");
  try {
    await api("/api/schedules/delete", { id });
    await loadSchedules();
  } catch (err) {
    setSchedNote(String(err.message || err), "bad");
  }
}

/* ------------------------------------------------------------- secrets */

function setSecretNote(text, kind) { setListNote("secretNote", "secret-note", text, kind); }

function renderSecrets(secrets) {
  const box = $("secretList");
  box.textContent = "";
  if (!secrets.length) {
    const empty = document.createElement("div");
    empty.className = "secret-empty";
    empty.textContent = "还没有 secret";
    box.appendChild(empty);
    return;
  }
  for (const s of secrets) {
    const item = document.createElement("div");
    item.className = "secret-item";
    item.innerHTML =
      '<div class="secret-main">' +
      `<div class="secret-name">${esc(s.name)}${s.hasValue ? ' <span class="secret-saved">已保存</span>' : ""}</div>` +
      `<div class="secret-desc">${esc(s.description || "")}</div>` +
      '</div>' +
      listDelBtn("secret", "删除这个 secret");
    item.querySelector(".secret-del").onclick = () => deleteSecret(s.name);
    box.appendChild(item);
  }
}

async function loadSecrets() {
  try {
    const data = await api("/api/secrets");
    renderSecrets(data.secrets || []);
  } catch (err) {
    setSecretNote(`加载 secrets 失败：${err.message || err}`, "bad");
  }
}

async function saveSecret() {
  const name = $("secretName").value.trim();
  const value = $("secretValue").value;
  const description = $("secretDesc").value.trim();
  if (!name) { setSecretNote("名字不能为空", "bad"); return; }
  try {
    await api("/api/secrets", { name, value, description });
    $("secretName").value = "";
    $("secretValue").value = "";
    $("secretDesc").value = "";
    setSecretNote(`已保存「${name}」`, "ok");
    await loadSecrets();
  } catch (err) {
    setSecretNote(String(err.message || err), "bad");
  }
}

async function deleteSecret(name) {
  if (!confirm(`删除 secret「${name}」？`)) return;
  setSecretNote("");
  try {
    await api("/api/secrets/delete", { name });
    await loadSecrets();
    setSecretNote(`已删除「${name}」`, "ok");
  } catch (err) {
    setSecretNote(String(err.message || err), "bad");
  }
}

function wireSecrets() {
  $("secretSave").onclick = () => saveSecret();
  $("secretName").addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); saveSecret(); }
  });
  $("secretValue").addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); saveSecret(); }
  });
}

/* ------------------------------------------------------- context compression */

function fmtTokens(n) {
  if (n == null || Number.isNaN(n)) return "";
  if (n < 1000) return String(Math.round(n));
  if (n < 1000000) {
    const v = n / 1000;
    return `${v >= 100 ? v.toFixed(0) : v.toFixed(1).replace(/\.0$/, "")}k`;
  }
  return `${(n / 1000000).toFixed(1).replace(/\.0$/, "")}M`;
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

/* ------------------------------------------------------------------- bot mode */

const BOT_COLORS = {
  blue: "#3b82f6", violet: "#8b5cf6", green: "#16a34a", orange: "#f97316",
  cyan: "#06b6d4", magenta: "#d946ef", red: "#ef4444", yellow: "#ca8a04",
};
const botColor = (name) => BOT_COLORS[name] || "#245bce";
const botById = (id) => state.bots.find((b) => b.id === id) || { id, name: "bot", color: "blue" };
const escapeRegExp = (s) => String(s).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

let editingBotId = null;
let editingBotColor = "blue";
let editingBotSkills = [];

/* ---- groups list (sidebar) ---- */
function renderGroups(groups) {
  state.groups = groups;
  const list = $("groups");
  list.textContent = "";
  for (const g of groups) {
    const row = document.createElement("div");
    row.className = "group";
    row.setAttribute("aria-current", String(state.mode === "group" && state.groupId === g.id));
    row.innerHTML =
      '<button class="group-main"><div class="group-title"></div><div class="group-meta"></div></button>' +
      '<button class="group-del" title="删除这个群" aria-label="删除这个群">×</button>';
    row.querySelector(".group-title").textContent = g.name;
    row.querySelector(".group-meta").innerHTML =
      `${g.members.length} 成员 · ${fmtTime(g.created)}${g.running ? '<span class="group-dot"></span>' : ""}`;
    row.querySelector(".group-main").onclick = () => { $("side").classList.remove("open"); openGroup(g.id); };
    row.querySelector(".group-del").onclick = (e) => { e.stopPropagation(); deleteGroup(g); };
    list.appendChild(row);
  }
}

async function loadGroups() {
  try {
    const data = await api("/api/groups");
    renderGroups(data.groups || []);
  } catch {
    /* sidebar group list is best-effort */
  }
}

async function deleteGroup(g) {
  if (!confirm(`删除群「${g.name}」？其记录将从 ~/.mini_agent/groups 移除。`)) return;
  closeGroupStream();
  await api("/api/groups/delete", { id: g.id }).catch(() => {});
  await loadGroups();
  if (state.mode === "group" && state.groupId === g.id) {
    const data = await refreshState();
    const next = data.sessions[0];
    if (next) await openSession(next.id);
    else await newSession();
  }
}

/* ---- create group (inline editor) ---- */
function openGroupEditor(open) {
  const box = $("groupEdit");
  box.hidden = !open;
  $("groupErr").hidden = true;
  if (!open) return;
  $("groupName").value = "";
  const pick = $("groupMembersPick");
  pick.textContent = "";
  for (const b of state.bots) {
    const label = document.createElement("label");
    label.className = "tool-opt";
    label.innerHTML = '<input type="checkbox"><span><b></b><i></i></span>';
    label.querySelector("input").value = b.id;
    label.querySelector("b").textContent = b.name;
    label.querySelector("i").textContent = b.role || "bot";
    pick.appendChild(label);
  }
  const leadPick = $("groupLeadPick");
  leadPick.textContent = "";
  const noneOpt = document.createElement("option");
  noneOpt.value = "";
  noneOpt.textContent = "主 Agent：无（要 @ 成员才答）";
  leadPick.appendChild(noneOpt);
  for (const b of state.bots) {
    const opt = document.createElement("option");
    opt.value = b.id;
    opt.textContent = `主 Agent：${b.name}`;
    leadPick.appendChild(opt);
  }
  $("groupName").focus();
}

function showGroupErr(text) {
  const el = $("groupErr");
  el.textContent = text || "";
  el.hidden = !text;
}

async function createGroup() {
  const name = $("groupName").value.trim();
  if (!name) { showGroupErr("群名不能为空"); return; }
  const members = [...$("groupMembersPick").querySelectorAll("input:checked")].map((i) => i.value);
  if (!members.length) { showGroupErr("至少选一个成员"); return; }
  if (members.length > 4) { showGroupErr("最多 4 个成员"); return; }
  try {
    const data = await api("/api/groups", { name, members, lead: $("groupLeadPick").value || "" });
    openGroupEditor(false);
    await loadGroups();
    await openGroup(data.group.id);
  } catch (err) {
    showGroupErr(String(err.message || err));
  }
}

/* ---- group chat view ---- */
class GroupView {
  constructor(list) { this.list = list; this.turn = null; this.speaker = null; }
  reset() { this.turn = null; this.speaker = null; }
  user(ev) {
    this.reset();
    const el = document.createElement("div");
    el.className = "turn user";
    const bubble = document.createElement("div");
    bubble.className = "bubble";
    bubble.textContent = ev.text;
    el.appendChild(bubble);
    this.list.appendChild(el);
    scrollToBottom();
  }
  speakerStart(ev) {
    const b = botById(ev.actor);
    const name = ev.name || b.name;
    this.speaker = { name, color: botColor(b.color), live: true };
    this.turn = null;
  }
  turnStart() {
    const sp = this.speaker;
    this.turn = sp
      ? new TurnNode(this.list, false, { name: sp.name, color: sp.color, live: sp.live })
      : new TurnNode(this.list, false);
    if (sp) sp.live = false;
  }
  current() {
    if (!this.turn) this.turnStart();
    return this.turn;
  }
  speakerEnd() {
    if (this.turn) this.turn.endSpeaking();
    this.turn = null;
    this.speaker = null;
  }
}

const groupView = new GroupView(chat);

/* ---- delegate_work / note_bot event rendering ---- */
function workStartNote(ev) {
  const el = document.createElement("div");
  el.className = "work-card";
  el.setAttribute("role", "status");
  el.innerHTML =
    '<span class="work-tag">工单</span>' +
    `<span class="work-id">#${esc(ev.id || "")}</span>` +
    `<span class="work-path">${esc(ev.from_name || ev.from || "")} → ${esc(ev.to_name || ev.to || "")}</span>` +
    `<span class="work-goal">${esc(ev.goal || "")}</span>`;
  el.title = ev.goal || "";
  chat.appendChild(el);
  scrollMaybe();
}

function workEndNote(ev) {
  const cancelled = ev.status === "cancelled";
  const result = String(ev.result || "").trim();
  const el = document.createElement("div");
  el.className = "work-end" + (cancelled ? " cancelled" : "");
  el.setAttribute("role", "status");
  el.innerHTML =
    `<span class="work-id">#${esc(ev.id || "")}</span>` +
    `<span class="work-status">${cancelled ? "已取消" : "完成"}</span>` +
    `<span class="work-by">${esc(ev.by_name || ev.by || "")}</span>` +
    (!cancelled && result ? `<span class="work-result">${esc(clip(result, 200))}</span>` : "");
  el.title = result || "";
  chat.appendChild(el);
  scrollMaybe();
}

function botNoteLine(ev) {
  const el = document.createElement("div");
  el.className = "work-note";
  el.setAttribute("role", "status");
  el.innerHTML =
    `<span class="work-path">${esc(ev.from_name || ev.from || "")} → ${esc(ev.to_name || ev.to || "")}</span>` +
    `<span class="work-note-text">${esc(ev.text || "")}</span>`;
  el.title = ev.text || "";
  chat.appendChild(el);
  scrollMaybe();
}

function workQuestionNote(ev) {
  const el = document.createElement("div");
  el.className = "work-qa question";
  el.setAttribute("role", "status");
  el.innerHTML =
    `<span class="work-id">#${esc(ev.id || "")}</span>` +
    '<span class="work-qa-label">问</span>' +
    `<span class="work-qa-from">${esc(ev.from_name || ev.from || "")}</span>` +
    `<span class="work-qa-text">${esc(ev.question || "")}</span>`;
  el.title = ev.question || "";
  chat.appendChild(el);
  scrollMaybe();
}

function workAnswerNote(ev) {
  const el = document.createElement("div");
  el.className = "work-qa answer";
  el.setAttribute("role", "status");
  el.innerHTML =
    `<span class="work-id">#${esc(ev.id || "")}</span>` +
    '<span class="work-qa-label">答</span>' +
    `<span class="work-qa-from">${esc(ev.from_name || ev.from || "")}</span>` +
    `<span class="work-qa-text">${esc(ev.answer || "")}</span>`;
  el.title = ev.answer || "";
  chat.appendChild(el);
  scrollMaybe();
}

function handleGroupEvent(ev) {
  switch (ev.type) {
    case "user": groupView.user(ev); break;
    case "speaker_start": groupView.speakerStart(ev); break;
    case "turn_start": groupView.turnStart(); break;
    case "speaker_end": groupView.speakerEnd(); break;
    case "thinking_delta": groupView.current()?.thinking(ev.text); break;
    case "text_delta": groupView.current()?.text(ev.text); break;
    case "turn_end": groupView.current()?.endThinking(); break;
    case "tool_start": groupView.current()?.toolStart(ev); break;
    case "tool_end": groupView.current()?.toolEnd(ev); break;
    case "error": groupView.current()?.error(ev.message); break;
    case "context_trimmed": note(`[dropped ${ev.dropped} earlier messages to fit the context window]`); break;
    case "context_compressed": note(compressionNote(ev)); break;
    case "context_usage": groupView.current()?.setUsage(ev.current_tokens, ev.window_tokens); break;
    case "group_notice": note(ev.text); break;
    case "group_state":
      state.groupCollab = { goal: ev.goal || null, tasks: ev.tasks || [], todos: ev.todos || [] };
      renderCollab();
      break;
    case "work_start": workStartNote(ev); break;
    case "work_end": workEndNote(ev); break;
    case "bot_note": botNoteLine(ev); break;
    case "work_question": workQuestionNote(ev); break;
    case "work_answer": workAnswerNote(ev); break;
    case "agent_end":
      groupView.current()?.endThinking();
      if (ev.reason === "aborted") note("[aborted]");
      else if (ev.reason === "max_turns") note("[stopped: max turns reached]");
      break;
  }
}

/* ---- group collaboration panel ---- */
const GOAL_STATUS_LABEL = { active: "进行中", paused: "暂停", completed: "已完成", stopped: "已停止" };
const goalStatusLabel = (s) => GOAL_STATUS_LABEL[s] || s || "";
const STAGE_STATUS_LABEL = { pending: "待办", current: "进行中", passed: "已通过" };

function collabEl(tag, cls, text) {
  const e = document.createElement(tag);
  e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}

function renderGoal(goal) {
  const sec = collabEl("div", "collab-sec");
  sec.appendChild(collabEl("div", "collab-sec-title", "目标"));
  sec.appendChild(collabEl("div", "collab-goal-title", goal.title || ""));
  sec.appendChild(collabEl("div", "collab-goal-meta", `${goalStatusLabel(goal.status)} · 第 ${goal.stage || 0} / ${(goal.stages || []).length} 步`));
  if (goal.objective) {
    const kv = collabEl("div", "collab-kv");
    kv.innerHTML = `<span class="collab-k">objective</span><span class="collab-v">${esc(goal.objective)}</span>`;
    sec.appendChild(kv);
  }
  if (goal.acceptance) {
    const kv = collabEl("div", "collab-kv");
    kv.innerHTML = `<span class="collab-k">acceptance</span><span class="collab-v">${esc(goal.acceptance)}</span>`;
    sec.appendChild(kv);
  }
  for (let i = 0; i < (goal.stages || []).length; i++) {
    const st = goal.stages[i];
    const stage = collabEl("div", "collab-stage" + (i + 1 === goal.stage ? " current" : ""));
    const stageTitle = collabEl("div", "collab-stage-title");
    if (st.status) stageTitle.appendChild(collabEl("span", `collab-stage-status s-${st.status}`, STAGE_STATUS_LABEL[st.status] || st.status));
    stageTitle.appendChild(document.createTextNode(`步骤 ${i + 1} · ${st.title || ""}`));
    stage.appendChild(stageTitle);
    if (st.acceptance) stage.appendChild(collabEl("div", "collab-stage-acc", st.acceptance));
    for (const t of st.tasks || []) {
      stage.appendChild(collabEl("div", "collab-stage-task", `${t.bot || "?"} · ${t.task || ""} · ${t.status || ""}`));
    }
    sec.appendChild(stage);
  }
  return sec;
}

function renderTasks(tasks) {
  const sec = collabEl("div", "collab-sec");
  sec.appendChild(collabEl("div", "collab-sec-title", "任务板"));
  for (const t of tasks) {
    const row = collabEl("div", "collab-task");
    row.innerHTML =
      `<span class="collab-task-status">${esc(t.status || "open")}</span>` +
      `<span class="collab-task-text">${esc(t.goal || t.text || "")}</span>` +
      (t.progress ? `<span class="collab-task-meta">${esc(t.progress)}</span>` : "") +
      (t.result ? `<span class="collab-task-meta">${esc(t.result)}</span>` : "");
    sec.appendChild(row);
  }
  return sec;
}

function renderTodos(todos) {
  const sec = collabEl("div", "collab-sec");
  sec.appendChild(collabEl("div", "collab-sec-title", "待办"));
  for (const t of todos) {
    const row = document.createElement("label");
    row.className = "collab-todo" + (t.done ? " done" : "");
    row.innerHTML = `<input type="checkbox" ${t.done ? "checked" : ""} disabled><span>${esc(t.text || "")}</span>`;
    sec.appendChild(row);
  }
  return sec;
}

function renderCollab() {
  const { goal, tasks, todos } = state.groupCollab;
  const has = goal || (tasks && tasks.length) || (todos && todos.length);
  $("groupCollab").hidden = !has;
  if (!has) return;
  const body = $("collabBody");
  body.textContent = "";
  if (goal) body.appendChild(renderGoal(goal));
  if (tasks && tasks.length) body.appendChild(renderTasks(tasks));
  if (todos && todos.length) body.appendChild(renderTodos(todos));
  $("collabStatus").textContent = goal ? `${goal.title || "目标"} · 第 ${goal.stage || 0} 步` : "";
}

function wireCollab() {
  $("collabHead").onclick = () => {
    const collapsed = $("groupCollab").classList.toggle("collapsed");
    $("collabHead").setAttribute("aria-expanded", String(!collapsed));
  };
}

function renderMembers(memberIds) {
  const box = $("memberChips");
  box.textContent = "";
  const ids = memberIds || state.groupMembers;
  for (const id of ids) {
    const b = botById(id);
    const chip = document.createElement("button");
    chip.className = "member-chip";
    chip.innerHTML =
      `<span class="member-dot" style="background:${botColor(b.color)}"></span><span class="member-name">${esc(b.name)}</span>` +
      (id === state.groupLead ? '<span class="member-lead">主</span>' : "");
    chip.title = `@${b.name}`;
    chip.onclick = () => mentionMember(b.name);
    box.appendChild(chip);
  }
  renderLeadSel();
}

function renderLeadSel() {
  const sel = $("groupLeadSel");
  sel.textContent = "";
  const none = document.createElement("option");
  none.value = "";
  none.textContent = "主 Agent：无";
  sel.appendChild(none);
  for (const id of state.groupMembers) {
    const b = botById(id);
    const opt = document.createElement("option");
    opt.value = id;
    opt.textContent = `主 Agent：${b.name}`;
    sel.appendChild(opt);
  }
  sel.value = state.groupLead || "";
}

async function changeGroupLead(value) {
  try {
    const data = await api("/api/groups/update", { id: state.groupId, lead: value || "" });
    state.groupLead = (data.group && data.group.lead) || "";
    renderMembers();
    updateGroupPlaceholder();
  } catch (err) {
    note(String(err.message || err));
    renderMembers();
  }
}

function updateGroupPlaceholder() {
  input.placeholder = state.groupLead ? "不 @ 时由主 Agent 接" : "Message @成员 …";
}

function mentionMember(name) {
  const token = `@${name}`;
  const cur = input.value;
  // Match on token boundaries so "@米" never corrupts "@米设".
  const re = new RegExp(`(^|[\\s，。:：])${escapeRegExp(token)}(?![^\\s@，。:：])`, "g");
  let found = false;
  const replaced = cur.replace(re, (m, lead) => { found = true; return lead; });
  if (found) {
    input.value = replaced.replace(/\s{2,}/g, " ").trim();
  } else {
    input.value = (cur ? cur.replace(/\s*$/, "") + " " : "") + `${token} `;
  }
  autoGrow();
  input.focus();
}

function parseMentions(text) {
  const ids = [];
  const seen = new Set();
  const re = /@([^\s@，。:：]+)/g;
  let m;
  while ((m = re.exec(text))) {
    const b = state.bots.find((x) => x.name === m[1]);
    if (b && !seen.has(b.id)) { seen.add(b.id); ids.push(b.id); }
  }
  return ids;
}

async function openGroup(id) {
  closeStream();
  stopApprovalPolling();
  closeGroupStream();
  stopGroupApprovalPolling();
  state.mode = "group";
  state.groupId = id;
  state.groupSeq = 0;
  state.groupApprovalRid = null;
  state.groupLead = "";
  state.groupCollab = { goal: null, tasks: [], todos: [] };
  renderCollab();
  view.reset();
  groupView.reset();
  chat.textContent = "";
  $("title").textContent = "群聊";
  $("empty").hidden = true;
  $("members").hidden = false;
  updateGroupPlaceholder();
  setGroupBusy(false);
  let data;
  try {
    data = await api(`/api/groups/get?id=${encodeURIComponent(id)}`);
  } catch (err) {
    note(`server: ${err.message || err}`);
    const d = await refreshState().catch(() => null);
    const next = d ? d.sessions[0] : null;
    if (next) return openSession(next.id);
    return;
  }
  state.groupSeq = data.total;
  state.groupMembers = data.group.members || [];
  state.groupLead = data.group.lead || "";
  $("title").textContent = data.group.name;
  updateGroupPlaceholder();
  await loadBots();
  for (const ev of data.events) handleGroupEvent(ev);
  state.groupCollab = { goal: data.group.goal || null, tasks: data.group.tasks || [], todos: data.group.todos || [] };
  renderCollab();
  scrollToBottom();
  requestAnimationFrame(scrollToBottom);
  if (data.group.running) subscribeGroup();
  else setGroupBusy(false);
}

async function sendGroup() {
  const prompt = input.value.trim();
  if (!prompt || state.groupBusy || !state.groupId) return;
  const mentions = parseMentions(prompt);
  if (!mentions.length && !state.groupLead) {
    note("请用 @ 选择要回答的成员");
    return;
  }
  setGroupBusy(true);
  try {
    await api("/api/groups/chat", { group: state.groupId, prompt, mentions });
    input.value = "";
    autoGrow();
    subscribeGroup();
  } catch (err) {
    setGroupBusy(false);
    note(String(err.message || err));
  }
}

let groupSource = null;

function subscribeGroup() {
  if (!state.groupId) return;
  closeGroupStream();
  setGroupBusy(true);
  const since = state.groupSeq;
  groupSource = new EventSource(`/api/groups/events?group=${encodeURIComponent(state.groupId)}&since=${since}`);
  groupSource.onmessage = (e) => {
    let ev;
    try { ev = JSON.parse(e.data); } catch { return; }
    if (ev.type === "heartbeat") return;
    if (ev.type === "stream_end") {
      closeGroupStream();
      setGroupBusy(false);
      loadGroups().catch(() => {});
      return;
    }
    if (typeof ev.seq === "number") {
      if (ev.seq < state.groupSeq) return;
      state.groupSeq = ev.seq + 1;
    }
    handleGroupEvent(ev);
    scrollMaybe();
  };
  groupSource.onerror = () => {
    if (groupSource && groupSource.readyState === EventSource.CLOSED) {
      closeGroupStream();
      setGroupBusy(false);
      note("[stream closed — reload to re-attach]");
    }
  };
}

function closeGroupStream() {
  if (groupSource) { groupSource.close(); groupSource = null; }
}

/* group approval (polling, like single chat) */
let groupPollTimer = null;
let groupApprovalEl = null;

function startGroupApprovalPolling() {
  stopGroupApprovalPolling();
  groupPollTimer = setInterval(checkGroupApproval, 600);
}
function stopGroupApprovalPolling() {
  if (groupPollTimer) clearInterval(groupPollTimer);
  groupPollTimer = null;
  if (groupApprovalEl) { groupApprovalEl.remove(); groupApprovalEl = null; }
}
async function checkGroupApproval() {
  if (!state.groupBusy || !state.groupId || groupApprovalEl) return;
  try {
    const data = await api(`/api/groups/approval?group=${encodeURIComponent(state.groupId)}`);
    if (data.approval && data.approval.rid !== state.groupApprovalRid) showGroupApproval(data.approval);
  } catch {
    /* transient: next tick */
  }
}
function showGroupApproval(request) {
  state.groupApprovalRid = request.rid;
  const el = document.createElement("div");
  el.className = "approval";
  el.innerHTML =
    '<div class="approval-q"></div><code></code>' +
    '<div class="approval-actions"><button class="btn primary">Run</button><button class="btn">Deny</button></div>';
  el.querySelector(".approval-q").textContent = approvalQuestion(request.tool, true);
  el.querySelector("code").textContent = request.command;
  const [runBtn, denyBtn] = el.querySelectorAll("button");
  const answer = async (allow) => {
    runBtn.disabled = denyBtn.disabled = true;
    await api("/api/groups/approve", { group: state.groupId, rid: request.rid, allow }).catch(() => {});
    el.remove();
    groupApprovalEl = null;
    if (!allow) note("[shell command denied]");
  };
  runBtn.onclick = () => answer(true);
  denyBtn.onclick = () => answer(false);
  groupApprovalEl = el;
  chat.appendChild(el);
  scrollToBottom();
}

/* ---- bots settings ---- */
function renderBots(bots) {
  const box = $("botList");
  box.textContent = "";
  if (!bots || !bots.length) {
    const empty = document.createElement("div");
    empty.className = "skill-empty";
    empty.textContent = "还没有 bot。建一个来群聊。";
    box.appendChild(empty);
    return;
  }
  for (const b of bots) {
    const item = document.createElement("div");
    item.className = "bot-item";
    item.innerHTML =
      '<div class="bot-main">' +
      `<div class="bot-name"><span class="member-dot" style="background:${botColor(b.color)}"></span>${esc(b.name)}</div>` +
      `<div class="bot-desc">${esc(b.role || "")}</div>` +
      "</div>" +
      '<button class="bot-edit" title="编辑">✎</button>' +
      listDelBtn("bot", "删除这个 bot");
    item.querySelector(".bot-edit").onclick = () => openBotEditor(b);
    item.querySelector(".bot-del").onclick = () => deleteBot(b);
    box.appendChild(item);
  }
}

function renderSideBots() {
  const box = $("sideBots");
  box.textContent = "";
  if (!state.bots.length) {
    const empty = document.createElement("div");
    empty.className = "side-bots-empty";
    empty.textContent = "还没有 bot";
    box.appendChild(empty);
    return;
  }
  for (const b of state.bots) {
    const item = document.createElement("button");
    item.className = "side-bot";
    item.type = "button";
    item.innerHTML =
      `<span class="member-dot" style="background:${botColor(b.color)}"></span>` +
      '<span class="side-bot-main">' +
      `<span class="side-bot-name">${esc(b.name)}</span>` +
      `<span class="side-bot-role">${esc(b.role || "")}</span>` +
      '</span>';
    item.title = `编辑 ${b.name}`;
    item.onclick = () => { openBotsModal(); openBotEditor(b); };
    box.appendChild(item);
  }
}

async function loadBots() {
  try {
    const data = await api("/api/bots");
    state.bots = data.bots || [];
  } catch {
    state.bots = state.bots || [];
  }
  renderBots(state.bots);
  renderSideBots();
  if (state.mode === "group" && state.groupId) renderMembers(state.groupMembers);
}

function renderBotSkills() {
  const box = $("botSkills");
  box.textContent = "";
  if (!skillsList.length) {
    const empty = document.createElement("div");
    empty.className = "bot-skills-empty";
    empty.textContent = "还没有 skill，去设置里上传";
    box.appendChild(empty);
    return;
  }
  for (const s of skillsList) {
    const label = document.createElement("label");
    label.className = "tool-opt";
    label.innerHTML = '<input type="checkbox"><span><b></b><i></i></span>';
    const input = label.querySelector("input");
    input.value = s.name;
    input.checked = editingBotSkills.includes(s.name);
    label.querySelector("b").textContent = s.name;
    label.querySelector("i").textContent = s.description || "";
    box.appendChild(label);
  }
}

function openBotEditor(bot) {
  editingBotId = bot ? bot.id : null;
  editingBotColor = bot ? (bot.color || "blue") : "blue";
  editingBotSkills = bot ? (bot.skills || []) : [];
  $("botName").value = bot ? bot.name : "";
  $("botRole").value = bot ? (bot.role || "") : "";
  $("botModel").value = bot ? (bot.model || "") : "";
  $("botEffort").value = bot ? (bot.effort || "") : "";
  $("botWorkDir").value = bot ? (bot.work_dir || "") : "";
  $("botPrompt").value = bot ? (bot.system_prompt || "") : "";
  renderBotColors(editingBotColor);
  renderBotSkills();
  if (!skillsList.length) loadSkills().then(() => renderBotSkills());
  $("botEdit").hidden = false;
  $("botName").focus();
}

function renderBotColors(selected) {
  const box = $("botColors");
  box.textContent = "";
  for (const name of Object.keys(BOT_COLORS)) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "bot-swatch" + (name === selected ? " sel" : "");
    b.style.background = BOT_COLORS[name];
    b.title = name;
    b.onclick = () => { editingBotColor = name; renderBotColors(name); };
    box.appendChild(b);
  }
}

function setBotNote(text, kind) { setListNote("botNote", "bot-note", text, kind); }

async function saveBot() {
  const name = $("botName").value.trim();
  if (!name) { setBotNote("名字不能为空", "bad"); return; }
  const body = {
    name,
    role: $("botRole").value.trim(),
    system_prompt: $("botPrompt").value,
    color: editingBotColor,
    model: $("botModel").value.trim(),
    effort: $("botEffort").value,
    work_dir: $("botWorkDir").value.trim(),
    skills: [...$("botSkills").querySelectorAll("input:checked")].map((i) => i.value),
  };
  if (editingBotId) body.id = editingBotId;
  try {
    const data = await api("/api/bots", body);
    state.bots = data.bots || state.bots;
    renderBots(state.bots);
    $("botEdit").hidden = true;
    setBotNote(`已保存「${name}」`, "ok");
    await loadBots();
  } catch (err) {
    setBotNote(String(err.message || err), "bad");
  }
}

async function deleteBot(bot) {
  if (!confirm(`删除 bot「${bot.name}」？`)) return;
  try {
    const data = await api("/api/bots/delete", { id: bot.id });
    state.bots = data.bots || [];
    renderBots(state.bots);
    setBotNote(`已删除「${bot.name}」`, "ok");
    await loadBots();
  } catch (err) {
    setBotNote(String(err.message || err), "bad");
  }
}

function wireBotMode() {
  $("groupCancel").onclick = () => openGroupEditor(false);
  $("groupCreate").onclick = () => createGroup();
  $("groupLeadSel").onchange = (e) => changeGroupLead(e.target.value);
  $("groupName").addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); createGroup(); }
    if (e.key === "Escape") { e.preventDefault(); openGroupEditor(false); }
  });
  $("botCancel").onclick = () => { $("botEdit").hidden = true; };
  $("botSave").onclick = () => saveBot();
  $("botName").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) { e.preventDefault(); saveBot(); }
  });
  $("botPrompt").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) { e.preventDefault(); saveBot(); }
  });
}

/* ---- bots modal (topbar) ---- */
let botsModalOpen = false;

function openBotsModal() {
  $("botsModal").hidden = false;
  botsModalOpen = true;
  loadBots();
}

function closeBotsModal() {
  $("botsModal").hidden = true;
  botsModalOpen = false;
}

function wireBotsModal() {
  for (const el of document.querySelectorAll("[data-bots-close]")) {
    el.addEventListener("click", () => closeBotsModal());
  }
}

/* ---- add menu (+ dropdown) ---- */
let addMenuOpen = false;

function openAddMenu() {
  const btn = $("addMenuBtn");
  const r = btn.getBoundingClientRect();
  const menu = $("addMenu");
  menu.style.top = `${r.bottom + 4}px`;
  menu.style.left = `${r.left}px`;
  menu.hidden = false;
  addMenuOpen = true;
  btn.setAttribute("aria-expanded", "true");
}

function closeAddMenu() {
  addMenuOpen = false;
  $("addMenu").hidden = true;
  $("addMenuBtn").setAttribute("aria-expanded", "false");
}

function toggleAddMenu() {
  if (addMenuOpen) closeAddMenu();
  else openAddMenu();
}

async function openNewGroup() {
  if (sideCollapsed.groups) toggleSideZone("groups");
  await loadBots();
  openGroupEditor($("groupEdit").hidden);
}

function wireAddMenu() {
  $("addMenuBtn").onclick = () => toggleAddMenu();
  for (const item of document.querySelectorAll(".add-menu-item")) {
    item.onclick = () => {
      const action = item.dataset.add;
      closeAddMenu();
      if (action === "bot") { openBotsModal(); openBotEditor(null); }
      else if (action === "group") openNewGroup();
    };
  }
  document.addEventListener("click", (e) => {
    if (!addMenuOpen) return;
    if (e.target.closest(".add-menu") || e.target.closest("#addMenuBtn")) return;
    closeAddMenu();
  });
  document.addEventListener("scroll", () => { if (addMenuOpen) closeAddMenu(); }, true);
}

/* ----------------------------------------------------------------- @mention */

let mentionOpen = false;
let mentionActive = -1;
let mentionCandidates = [];

function currentGroupMembers() {
  return (state.groupMembers || []).map((id) => botById(id));
}

function mentionToken() {
  const pos = input.selectionStart ?? input.value.length;
  const before = input.value.slice(0, pos);
  const m = /(^|\s)@([^\s@]*)$/.exec(before);
  if (!m) return null;
  return { at: m.index + m[1].length, end: pos, prefix: m[2] };
}

function renderMention() {
  const box = $("mentionPanel");
  box.textContent = "";
  mentionCandidates.forEach((b, i) => {
    const item = document.createElement("div");
    item.className = "mention-item" + (i === mentionActive ? " sel" : "");
    item.setAttribute("role", "option");
    item.setAttribute("aria-selected", String(i === mentionActive));
    item.innerHTML =
      `<span class="member-dot" style="background:${botColor(b.color)}"></span>` +
      `<span class="mention-name">${esc(b.name)}</span>` +
      `<span class="mention-role">${esc(b.role || "")}</span>`;
    item.addEventListener("mousedown", (e) => { e.preventDefault(); chooseMention(i); });
    box.appendChild(item);
  });
}

function closeMention() {
  mentionOpen = false;
  mentionActive = -1;
  mentionCandidates = [];
  $("mentionPanel").hidden = true;
}

function updateMention() {
  if (state.mode !== "group") { closeMention(); return; }
  const tok = mentionToken();
  if (!tok) { closeMention(); return; }
  const candidates = currentGroupMembers().filter((b) => b.name.startsWith(tok.prefix));
  if (!candidates.length) { closeMention(); return; }
  const wasOpen = mentionOpen;
  mentionCandidates = candidates;
  if (!wasOpen || mentionActive < 0) mentionActive = 0;
  else if (mentionActive >= candidates.length) mentionActive = candidates.length - 1;
  renderMention();
  $("mentionPanel").hidden = false;
  mentionOpen = true;
}

function chooseMention(i) {
  const b = mentionCandidates[i];
  if (!b) { closeMention(); return; }
  const tok = mentionToken();
  const start = tok ? tok.at : (input.selectionStart ?? input.value.length);
  const end = tok ? tok.end : (input.selectionStart ?? input.value.length);
  closeMention();
  input.setRangeText(`@${b.name} `, start, end, "end");
  input.focus();
  autoGrow();
}

function moveMention(delta) {
  if (!mentionCandidates.length) return;
  mentionActive = (mentionActive + delta + mentionCandidates.length) % mentionCandidates.length;
  renderMention();
}

function mentionKeydown(e) {
  if (!mentionOpen) return false;
  if (e.key === "ArrowDown") { e.preventDefault(); moveMention(1); return true; }
  if (e.key === "ArrowUp") { e.preventDefault(); moveMention(-1); return true; }
  if ((e.key === "Enter" || e.key === "Tab") && !e.isComposing) {
    e.preventDefault();
    chooseMention(mentionActive);
    return true;
  }
  if (e.key === "Escape") { e.preventDefault(); closeMention(); return true; }
  return false;
}

function wireMention() {
  input.addEventListener("input", updateMention);
  input.addEventListener("click", updateMention);
  input.addEventListener("keyup", (e) => {
    if (["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End"].includes(e.key)) updateMention();
  });
  input.addEventListener("blur", () => closeMention());
}

/* --------------------------------------------------------- sidebar collapse */

const SIDE_COLLAPSE_KEY = "mini-agent-side-collapsed";
let sideCollapsed = { sessions: false, groups: false, bots: false };

function loadSideCollapse() {
  try {
    const parsed = JSON.parse(localStorage.getItem(SIDE_COLLAPSE_KEY) || "{}");
    sideCollapsed.sessions = parsed.sessions === true;
    sideCollapsed.groups = parsed.groups === true;
    sideCollapsed.bots = parsed.bots === true;
  } catch {
    sideCollapsed = { sessions: false, groups: false, bots: false };
  }
  applySideCollapse();
}

function applySideCollapse() {
  $("sessionsZone").classList.toggle("collapsed", sideCollapsed.sessions);
  $("groupsZone").classList.toggle("collapsed", sideCollapsed.groups);
  $("botsZone").classList.toggle("collapsed", sideCollapsed.bots);
  $("sessionsToggle").setAttribute("aria-expanded", String(!sideCollapsed.sessions));
  $("groupsToggle").setAttribute("aria-expanded", String(!sideCollapsed.groups));
  $("botsToggle").setAttribute("aria-expanded", String(!sideCollapsed.bots));
  $("sessionsToggle").title = sideCollapsed.sessions ? "展开会话" : "折叠会话";
  $("groupsToggle").title = sideCollapsed.groups ? "展开群聊" : "折叠群聊";
  $("botsToggle").title = sideCollapsed.bots ? "展开 Bots" : "折叠 Bots";
}

function toggleSideZone(zone) {
  sideCollapsed[zone] = !sideCollapsed[zone];
  try { localStorage.setItem(SIDE_COLLAPSE_KEY, JSON.stringify(sideCollapsed)); } catch { /* ignore */ }
  applySideCollapse();
}

function wireSideCollapse() {
  loadSideCollapse();
  $("sessionsToggle").onclick = () => toggleSideZone("sessions");
  $("groupsToggle").onclick = () => toggleSideZone("groups");
  $("botsToggle").onclick = () => toggleSideZone("bots");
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
  wireSecrets();
  wireBotMode();
  wireBotsModal();
  wireAddMenu();
  wireCollab();
  wireMention();
  wireSideCollapse();
  loadBots();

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
  sendBtn.onclick = () => (isBusy() ? stop() : send());

  input.addEventListener("input", autoGrow);
  input.addEventListener("keydown", (e) => {
    if (mentionKeydown(e)) return;
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      send();
    }
    if (e.key === "Escape" && isBusy()) {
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

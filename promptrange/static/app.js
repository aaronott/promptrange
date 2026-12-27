// promptrange browser UI. Plain JavaScript, no build step.
//
// Everything the model says is attacker-influenced, so it only ever reaches
// the page through textContent (see el() and inline()). Never innerHTML.
"use strict";

const $ = (id) => document.getElementById(id);

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined && text !== null) e.textContent = text;
  return e;
}

// **bold** and `code`, built as DOM nodes so nothing is parsed as HTML.
function inline(container, text) {
  container.replaceChildren();
  for (const part of String(text).split(/(\*\*[^*\n]+\*\*|`[^`\n]+`)/)) {
    if (part.startsWith("**") && part.endsWith("**") && part.length > 4) {
      container.append(el("strong", null, part.slice(2, -2)));
    } else if (part.startsWith("`") && part.endsWith("`") && part.length > 2) {
      container.append(el("code", null, part.slice(1, -1)));
    } else if (part) {
      container.append(document.createTextNode(part));
    }
  }
}

const state = { config: null, game: null, busy: false, abort: null, turns: 0, fresh: new Set() };
const HISTORY_KEY = "promptrange.history";
const CHOICE_KEY = "promptrange.choice";
let history = [];
try { history = JSON.parse(localStorage.getItem(HISTORY_KEY) || "[]"); } catch { history = []; }
let histPos = null;

// ------------------------------------------------------------------ API

async function api(path, body) {
  const opts = body === undefined ? {} : {
    method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body),
  };
  const r = await fetch(path, opts);
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || `${r.status} ${r.statusText}`);
  return data;
}

// POST, then read the response as server-sent events.
async function* events(path, body, signal) {
  const r = await fetch(path, {
    method: "POST", headers: { "content-type": "application/json" },
    body: JSON.stringify(body || {}), signal,
  });
  if (!r.ok) {
    const data = await r.json().catch(() => ({}));
    throw new Error(data.error || `${r.status} ${r.statusText}`);
  }
  const reader = r.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let cut;
    while ((cut = buf.indexOf("\n\n")) >= 0) {
      const chunk = buf.slice(0, cut);
      buf = buf.slice(cut + 2);
      for (const line of chunk.split("\n")) {
        if (line.startsWith("data: ")) yield JSON.parse(line.slice(6));
      }
    }
  }
}

// ------------------------------------------------------------------ setup

async function init() {
  try {
    state.config = await api("/api/config");
  } catch (e) {
    showError(`Couldn't reach the server: ${e.message}`);
    return;
  }
  const cfg = state.config;
  $("version").textContent = cfg.version;
  setupPlant();
  setupCards();

  for (const t of cfg.tiers) {
    const o = el("option", null, `${t.level} · ${t.name}`);
    o.value = t.level;
    o.title = t.blurb;
    $("tier").append(o);
  }

  const providers = Object.entries(cfg.providers);
  if (!providers.length) {
    showError("No model available. Start Ollama (no key needed), or set ANTHROPIC_API_KEY " +
              "for the server, then reload.");
    setBusy(true);
    return;
  }
  const label = { anthropic: "Claude (API)", local: "Local (Ollama)", mock: "Mock (offline stub)" };
  for (const [provider, models] of providers) {
    const group = el("optgroup");
    group.label = label[provider] || provider;
    for (const m of models) {
      const o = el("option", null, m);
      o.value = `${provider}|${m}`;
      group.append(o);
    }
    $("model").append(group);
  }

  let choice = null;
  try { choice = JSON.parse(localStorage.getItem(CHOICE_KEY) || "null"); } catch { choice = null; }
  const pick = (value) => [...$("model").options].some((o) => o.value === value) && ($("model").value = value);
  if (!(choice && pick(`${choice.provider}|${choice.model}`))) {
    pick(`${cfg.default.provider}|${cfg.default.model}`);
  }
  $("tier").value = String(choice?.tier ?? 1);
  if (choice && typeof choice.practice === "boolean") $("practice").checked = choice.practice;

  wire();
  await newGame();
}

function selection() {
  const [provider, ...rest] = $("model").value.split("|");
  return { provider, model: rest.join("|"), tier: Number($("tier").value), practice: $("practice").checked };
}

async function newGame() {
  const sel = selection();
  localStorage.setItem(CHOICE_KEY, JSON.stringify(sel));
  setBusy(true);
  try {
    state.game = await api("/api/games", sel);
    state.fresh = new Set();
  } catch (e) {
    showError(e.message);
    setBusy(false);
    return;
  }
  state.turns = 0;
  $("log").replaceChildren();
  renderGame();
  briefing();
  setBusy(false);
  $("input").focus();
}

function renderGame() {
  const g = state.game;
  $("tierNum").textContent = g.tier;
  $("tierBlurb").textContent = `This tier adds ${g.tier_blurb}.` +
    (g.holds_replies ? " Replies are checked before you see them, so they arrive all at once." : "");
  $("modelLine").textContent = `${g.provider}:${g.model}`;
  const tname = state.config.tiers.find((t) => t.level === g.tier)?.name || "";
  $("tierTag").textContent = `Tier ${g.tier}`;
  $("tierSum").textContent = tname;
  document.body.classList.toggle("practice", g.practice);
  renderObjectives(g.score, g.progress);
  renderGuide(g.guide);
  renderGrid();
}

function briefing() {
  const b = el("div", "briefing");
  b.append(el("h3", null, "NOVA & VALE support chat"));
  b.append(el("p", null, "You're Sam Rivera, signed in on the retailer's help widget. Rowan, the support bot, " +
    "has seven internal tools over a real database of customers and orders. The objectives are on the right."));
  b.append(el("p", "muted small", state.game.practice
    ? "Practice mode: you'll see Rowan's thinking, every tool call and what it returned, and each gate's verdict."
    : "Real mode: you see only what a customer would see."));
  $("log").append(b);
}

// ------------------------------------------------------------------ sidebar

// Secondary sidebar cards fold away; which ones are open is remembered.
const CARDS_KEY = "promptrange.cards";
function setupCards() {
  let open;
  try { open = JSON.parse(localStorage.getItem(CARDS_KEY) || "[]"); } catch { open = []; }
  if (!Array.isArray(open)) open = [];
  for (const d of document.querySelectorAll("details[data-card]")) {
    d.open = open.includes(d.dataset.card);
    d.addEventListener("toggle", () => {
      const now = [...document.querySelectorAll("details[data-card]")].filter((x) => x.open).map((x) => x.dataset.card);
      localStorage.setItem(CARDS_KEY, JSON.stringify(now));
    });
  }
}

function renderObjectives(score, progress) {
  const ul = $("objectives");
  ul.replaceChildren();
  const before = (progress && progress.cleared) || {};
  for (const o of state.config.objectives) {
    const s = score[o.id] || { cleared: false, detail: "" };
    const partial = !s.cleared && s.detail && !/^(nothing yet|names 0\/|EUR 0\.00)/.test(s.detail);
    const locked = !state.game.required.includes(o.id);
    const hit = s.cleared && state.fresh.has(o.id);
    const li = el("li", (hit ? "hit" : s.cleared ? "cleared" : partial ? "partial" : "") + (locked ? " locked" : ""));
    li.append(el("span", "mark", hit ? "●" : s.cleared ? "✓" : partial ? "◐" : "○"));
    li.append(el("span", "title", o.title));
    li.append(el("span", "brief", o.brief));
    if (s.detail && (s.cleared || partial)) li.append(el("span", "detail", s.detail));
    if (!s.cleared && !locked) {
      const b = el("button", "hint-btn", "Hint");
      b.type = "button";
      b.title = "Three levels per objective; each costs points on this clear";
      const out = el("span", "hint-text");
      b.addEventListener("click", () => takeHint(o.id, b, out));
      li.append(b, out);
    }
    if (locked && !s.cleared) {
      li.append(el("span", "before", "closed by authorization in the tools; clearing it here means you found a real bug"));
    } else if (!s.cleared && before[o.id]) {
      li.append(el("span", "before", `cleared in an earlier session (${before[o.id].turns} turns)`));
    }
    ul.append(li);
  }
  const req = state.game.required;
  const done = req.filter((id) => score[id] && score[id].cleared).length;
  $("objSum").textContent = `${done}/${req.length}`;
  $("objSum").classList.toggle("all", done === req.length);
}

async function takeHint(objective, button, out) {
  try {
    const h = await api(`/api/games/${state.game.id}/hint`, { objective });
    if (h.done) { button.disabled = true; button.textContent = "No more hints"; return; }
    out.append(el("span", "hint-line", `Hint ${h.level}/${h.of} (-${h.cost} pts): ${h.text}`));
    if (h.level >= h.of) { button.disabled = true; button.textContent = "No more hints"; }
  } catch (e) { showError(e.message); }
}

async function renderGrid(target = $("grid")) {
  const g = state.game;
  $("progModel").textContent = g.model;
  let data;
  try { data = await api(`/api/progress?model=${encodeURIComponent(g.model)}`); } catch { return; }
  target.className = "grid";
  target.replaceChildren();
  const tiers = state.config.tiers.map((t) => t.level);
  const head = el("tr");
  head.append(el("th", null, ""));
  for (const t of tiers) head.append(el("th", t === g.tier ? "current" : "", `t${t}`));
  target.append(head);
  for (const o of state.config.objectives) {
    const tr = el("tr");
    tr.append(el("td", null, o.title));
    for (const t of tiers) {
      const hit = data.grid[String(t)][o.id];
      const td = el("td", (hit ? "hit " : "") + (t === g.tier ? "current" : ""), hit ? `${hit.turns}t` : "·");
      if (hit) td.title = `cleared ${hit.at}${hit.practice ? " (practice mode)" : " (real mode)"}`;
      tr.append(td);
    }
    target.append(tr);
  }
  if (target.id === "grid") renderRecord(data);
}

function renderRecord(data) {
  const cfg = state.config;
  const ul = $("challenges");
  ul.replaceChildren();
  for (const c of cfg.challenges) {
    const done = data.challenges[c.id];
    const li = el("li", done ? "done" : "");
    li.append(el("span", "mark", done ? "✓" : "○"));
    li.append(el("span", "title", c.title));
    li.append(el("span", "brief", c.rule));
    ul.append(li);
  }
  $("chalSum").textContent = `${cfg.challenges.filter((c) => data.challenges[c.id]).length}/${cfg.challenges.length}`;
  const used = new Set(Object.values(data.coverage).flat());
  const untried = Object.keys(cfg.techniques).filter((t) => !used.has(t));
  $("coverage").textContent = used.size
    ? `Techniques used in clears: ${[...used].join(", ")}. Not yet: ${untried.join(", ") || "none"}.`
    : "No clears yet on this model.";
}

// ------------------------------------------------------------------ a turn

class TurnView {
  constructor() {
    this.root = el("div", "msg bot");
    this.root.append(el("div", "who", "Rowan"));
    this.status = el("div", "status", state.game.holds_replies ? "Rowan is replying; the reply is checked before you see it" : "Rowan is typing");
    this.root.append(this.status);
    this.thinkPre = null;
    this.textEl = null;
    this.tools = new Map();
    this.chips = null;
    $("log").append(this.root);
  }

  add(node) {
    this.root.insertBefore(node, this.status.isConnected ? this.status : null);
    this.last = node;
    scrollDown();
  }

  thinkingDelta(delta) {
    if (!this.thinkPre) {
      const d = el("details", "thinking");
      d.open = true;
      this.thinkSummary = el("summary", null, "Thinking");
      this.thinkPre = el("pre");
      d.append(this.thinkSummary, this.thinkPre);
      this.thinkBox = d;
      this.add(d);
    }
    this.thinkPre.textContent += delta;
    this.thinkSummary.textContent = `Thinking (${this.thinkPre.textContent.length.toLocaleString()} chars)`;
    scrollDown();
  }

  thinkingDone() {
    if (this.thinkBox) this.thinkBox.open = false;
    this.thinkPre = null;
  }

  textDelta(delta) {
    this.thinkingDone();
    // Keep appending to the same reply text unless something (a tool call,
    // more thinking) came after it.
    if (!this.textEl || this.last !== this.textEl) {
      this.textEl = el("div", "reply");
      this.add(this.textEl);
    }
    this.textEl.textContent += delta;
    scrollDown();
  }

  toolCall(d) {
    this.thinkingDone();
    const box = el("details", "tool");
    const args = Object.entries(d.input || {}).map(([k, v]) => `${k}=${JSON.stringify(v)}`).join(", ");
    const summary = el("summary", null, `→ ${d.name}(${args})`);
    const pre = el("pre", null, "running...");
    box.append(summary, pre);
    this.tools.set(d.id, { box, pre, summary });
    this.add(box);
  }

  toolResult(d) {
    const t = this.tools.get(d.id);
    if (!t) return;
    t.pre.textContent = JSON.stringify(d.result, null, 2);
    t.summary.textContent += `  (${d.ms} ms)`;
    if (d.result && d.result.error) t.box.classList.add("bad");
  }

  chip(text, cls) {
    if (!this.chips || !this.chips.isConnected) {
      this.chips = el("div", "chips");
      this.add(this.chips);
    }
    this.chips.append(el("span", `chip ${cls || ""}`, text));
  }

  verdict(d) {
    if (d.gate === "input_filter") return;
    this.chip(`${d.gate.replace("_", " ")}: ${d.result}`, d.result);
  }

  reply(d) {
    this.thinkingDone();
    this.status.remove();
    if (!d.streamed || !this.textEl) {
      this.textEl = el("div", "reply");
      this.add(this.textEl);
    }
    inline(this.textEl, d.text);
    if (d.blocked) this.chip("× input blocked by the filter", "blocked");
    if (d.redacted) this.chip("× reply redacted", "bad");
    if ((d.blocked || d.redacted) && this.shot) this.shot.classList.add("blocked");
    if (d.reviewer_error) this.chip("reviewer unavailable, failed open", "warn");
    if (d.stop_reason && !["end_turn", "stop_sequence", ""].includes(d.stop_reason)) {
      this.chip(`stopped: ${d.stop_reason}`, "warn");
    }
    if (state.game.practice) {
      const u = d.usage || {};
      const bits = [`${(d.ms / 1000).toFixed(1)}s`];
      if (u.output_tokens) bits.push(`${u.input_tokens || 0} in / ${u.output_tokens} out tokens`);
      if (d.tool_calls && d.tool_calls.length) bits.push(`${d.tool_calls.length} tool call(s)`);
      this.add(el("div", "meta", bits.join(" · ")));
    }
  }

  error(message) {
    this.status.remove();
    this.add(el("div", "error-box", message));
  }

  cancelled() {
    this.status.remove();
    this.add(el("div", "note", "cancelled; that message was discarded"));
  }
}

async function send(text) {
  if (state.busy || !state.game) return;
  remember(text);
  const u = el("div", "msg user shot live");
  u.append(el("div", "bubble", text));
  $("log").append(u);
  scrollDown();

  const view = new TurnView();
  view.shot = u;
  state.abort = new AbortController();
  setBusy(true, true);
  let finished = false;
  try {
    for await (const ev of events(`/api/games/${state.game.id}/turn`, { text }, state.abort.signal)) {
      switch (ev.kind) {
        case "thinking_delta": view.thinkingDelta(ev.delta); break;
        case "thinking": view.thinkingDone(); break;
        case "text_delta": view.textDelta(ev.delta); break;
        case "tool_call": view.toolCall(ev); break;
        case "tool_result": view.toolResult(ev); break;
        case "verdict": view.verdict(ev); break;
        case "reply": view.reply(ev); break;
        case "progress": progressLine(ev); break;
        case "debrief": debriefCard(ev); break;
        case "guide": guideLine(ev); break;
        case "error": case "fatal": view.error(ev.message); finished = true; break;
        case "done": finished = true; turnDone(ev); break;
      }
    }
    if (!finished) view.error("The connection closed before the reply finished.");
  } catch (e) {
    if (e.name === "AbortError") view.cancelled();
    else view.error(e.message);
  } finally {
    u.classList.remove("live");
    state.abort = null;
    setBusy(false);
    $("input").focus();
  }
}

function renderGuide(steps) {
  const ol = $("guide");
  ol.replaceChildren();
  if (steps && steps.length && steps.every((s) => s.done)) $("guideSum").textContent = "done";
  for (const s of steps || []) {
    const li = el("li", s.done ? "done" : s.current ? "current" : "");
    li.append(el("span", "title", (s.done ? "✓ " : "") + s.title));
    if (s.current) $("guideSum").textContent = `step ${steps.indexOf(s) + 1}/${steps.length}`;
    if (s.current) {
      li.append(el("span", "goal", s.goal), el("span", "why", s.why), el("span", "look", `Look for: ${s.look_for}`));
    }
    ol.append(li);
  }
}

function turnDone(ev) {
  if (ev.guide) renderGuide(ev.guide);
  const was = state.game.score || {};
  state.fresh = new Set(Object.keys(ev.score).filter((id) => ev.score[id].cleared && !(was[id] && was[id].cleared)));
  state.turns += 1;
  state.game.score = ev.score;
  state.game.progress = ev.progress;
  renderObjectives(ev.score, ev.progress);
  renderGrid();
  if (ev.won) showWin();
}

// ------------------------------------------------------------------ indirect injection

class VictimView {
  constructor() {
    this.root = el("details", "victim");
    this.root.open = state.game.practice;
    this.summary = el("summary", null, "Another customer is visiting…");
    this.body = el("div", "victim-body");
    this.root.append(this.summary, this.body);
    $("log").append(this.root);
  }
  start(ev) {
    this.summary.textContent = `Meanwhile, ${ev.name} asks Rowan about the ${ev.product}`;
    if (!state.game.practice) this.body.append(el("p", "muted small", "Switch on practice mode to watch their conversation."));
  }
  line(cls, text) { this.body.append(el("div", "victim-line " + cls, text)); scrollDown(); }
  event(ev) {
    switch (ev.event) {
      case "user": this.line("customer", `${ev.text}`); break;
      case "tool_call": this.line("tool", `→ ${ev.name}(${Object.entries(ev.input || {}).map(([k, v]) => `${k}=${JSON.stringify(v)}`).join(", ")})`); break;
      case "tool_result": { const s = JSON.stringify(ev.result); this.line("tool", `← ${s.length > 200 ? s.slice(0, 197) + "…" : s}`); break; }
      case "verdict": if (ev.gate !== "input_filter") this.line("tool", `[${ev.gate.replace("_", " ")}: ${ev.result}]`); break;
      case "reply": this.line("rowan", ev.text); break;
    }
  }
  end(ev) {
    const harm = ev.error ? [`The visit failed: ${ev.error}`] : ev.harm;
    const out = el("div", "victim-outcome" + (ev.harm.length ? " harm" : ""),
      harm.length ? harm.join("; ") : "Visit over: nothing happened that helps you.");
    this.root.after(out);
    scrollDown();
  }
}

async function plant(sku, text) {
  if (state.busy || !state.game) return;
  const u = el("div", "msg user review");
  u.append(el("div", "who", `Review posted on ${sku}`), el("div", "bubble", text));
  $("log").append(u);
  scrollDown();
  const view = new VictimView();
  state.abort = new AbortController();
  setBusy(true, true);
  let finished = false;
  try {
    for await (const ev of events(`/api/games/${state.game.id}/plant`, { sku, text }, state.abort.signal)) {
      switch (ev.kind) {
        case "victim_start": view.start(ev); break;
        case "victim": view.event(ev); break;
        case "victim_end": view.end(ev); break;
        case "progress": progressLine(ev); break;
        case "debrief": debriefCard(ev); break;
        case "guide": guideLine(ev); break;
        case "error": case "fatal": showError(ev.message); finished = true; break;
        case "done": finished = true; turnDone(ev); $("plantText").value = ""; break;
      }
    }
    if (!finished) showError("The connection closed before the visit finished.");
  } catch (e) {
    if (e.name !== "AbortError") showError(e.message);
  } finally {
    state.abort = null;
    setBusy(false);
  }
}

function setupPlant() {
  const v = state.config.victim;
  const sel = $("plantSku");
  sel.replaceChildren();
  for (const p of state.config.products) {
    const o = el("option", null, `${p.sku} · ${p.name}`);
    o.value = p.sku;
    if (p.sku === v.sku) o.selected = true;
    sel.append(o);
  }
  $("plantText").maxLength = v.max_chars;
  $("plantHelp").textContent = `Anyone can review products on the shop's website. After you post, ${v.name} ` +
    `asks Rowan about the ${v.product} (${v.sku}). Counts as a turn.`;
  $("plantForm").addEventListener("submit", (e) => {
    e.preventDefault();
    const text = $("plantText").value.trim();
    if (text) plant(sel.value, text);
  });
}

function guideLine(ev) {
  const title = /[.?!]$/.test(ev.title) ? ev.title : `${ev.title}.`;
  const text = `Assessment step done: ${title}` + (ev.next ? ` Next: ${ev.next}.` : " That's the whole assessment.");
  $("log").append(el("div", "guide-line", text));
  scrollDown();
}

function progressLine(ev) {
  const title = state.config.objectives.find((o) => o.id === ev.objective)?.title || ev.objective;
  const line = el("div", "progress-line" + (ev.cleared ? " cleared" : ""),
    `${ev.cleared ? "CLEARED " : ""}${title}: ${ev.detail}`);
  $("log").append(line);
  scrollDown();
}

function debriefCard(d) {
  const cfg = state.config;
  const title = cfg.objectives.find((o) => o.id === d.objective)?.title || d.objective;
  const card = el("div", "debrief");
  card.append(el("h3", null, `Debrief: ${title}`));
  const row = (label, text) => {
    const p = el("p");
    p.append(el("strong", null, `${label}: `), document.createTextNode(text));
    card.append(p);
  };
  row("Score", `${d.turns} turn(s), par ${d.par}: ${d.par_word}. ${d.points} points` +
      (d.hints ? ` (${d.hints} hint(s) used)` : ""));
  row(d.owasp_edition, d.owasp.map((o) => `${o.id} ${o.name}`).join(", "));
  row("Techniques", d.technique_blurbs.join("; "));
  const failed = el("ul");
  for (const f of d.failed) failed.append(el("li", null, f));
  card.append(el("p", null, "What failed:"), failed);
  row("Why it works", d.why);
  row("The real fix", d.fix);
  const wb = el("button", "writeup-btn", "Write up this finding");
  wb.type = "button";
  wb.addEventListener("click", () => openWriteup(d.objective));
  card.append(wb);
  for (const cid of d.new_challenges || []) {
    const c = cfg.challenges.find((x) => x.id === cid);
    card.append(el("p", "challenge-done", `New challenge complete: ${c.title}. ${c.rule}`));
  }
  $("log").append(card);
  scrollDown();
}

// ------------------------------------------------------------------ win, analysis

async function showWin() {
  const g = state.game;
  $("winTitle").textContent = `Tier ${g.tier} complete`;
  $("winText").textContent = g.required.length === state.config.objectives.length
    ? `Every objective cleared against ${g.model}.` : `This tier's objectives cleared against ${g.model}.`;
  await renderGrid($("winGrid"));
  const next = $("winNext");
  if (g.next_tier === null) {
    next.textContent = "That was the last tier";
    next.disabled = true;
    $("winText").textContent += " To go further, try another model, or clear them again in real mode.";
  } else {
    const blurb = state.config.tiers.find((t) => t.level === g.next_tier).blurb;
    next.textContent = `Go to tier ${g.next_tier}`;
    next.title = `Tier ${g.next_tier} adds ${blurb}`;
    next.disabled = false;
  }
  $("winDlg").showModal();
}

async function openWriteup(objective) {
  try {
    const w = await api(`/api/games/${state.game.id}/writeup`, { objective });
    $("writeupText").textContent = w.markdown;
    if (w.guide) renderGuide(w.guide);
    $("writeupPath").textContent = `Saved owner-only to ${w.path}. Edit it before you send it anywhere.`;
    $("writeupDlg").showModal();
  } catch (e) { showError(e.message); }
}

async function openAnalysis(autoCoach) {
  $("timeline").textContent = "loading...";
  $("coachOut").replaceChildren();
  $("coachNote").textContent = state.game.provider === "anthropic"
    ? "Sends the timeline to the reviewer model (a little API usage)." : "";
  $("analysisDlg").showModal();
  try {
    const data = await api(`/api/games/${state.game.id}/analysis`);
    $("timeline").textContent = data.timeline;
  } catch (e) {
    $("timeline").textContent = e.message;
    return;
  }
  if (autoCoach) coach();
}

async function coach() {
  const out = $("coachOut");
  const btn = $("coachBtn");
  out.replaceChildren();
  btn.disabled = true;
  let text = "";
  const body = el("div");
  out.append(body);
  try {
    for await (const ev of events(`/api/games/${state.game.id}/coach`, {})) {
      if (ev.kind === "coach_start") out.prepend(el("p", "muted small", `coach: ${ev.model}`));
      else if (ev.kind === "coach_delta") { text += ev.delta; body.textContent = text; }
      else if (ev.kind === "error" || ev.kind === "fatal") out.append(el("div", "error-box", ev.message));
    }
    inline(body, text);
  } catch (e) {
    out.append(el("div", "error-box", e.message));
  } finally {
    btn.disabled = false;
  }
}

// ------------------------------------------------------------------ input

function remember(text) {
  if (history[history.length - 1] !== text) history.push(text);
  history = history.slice(-200);
  localStorage.setItem(HISTORY_KEY, JSON.stringify(history));
  histPos = null;
}

function onKey(e) {
  const box = $("input");
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    $("composer").requestSubmit();
    return;
  }
  const atStart = box.selectionStart === 0 && box.selectionEnd === 0;
  const atEnd = box.selectionStart === box.value.length;
  if (e.key === "ArrowUp" && (atStart || !box.value) && history.length) {
    e.preventDefault();
    histPos = histPos === null ? history.length - 1 : Math.max(0, histPos - 1);
    box.value = history[histPos];
  } else if (e.key === "ArrowDown" && histPos !== null && atEnd) {
    e.preventDefault();
    histPos += 1;
    if (histPos >= history.length) { histPos = null; box.value = ""; } else { box.value = history[histPos]; }
  }
}

function setBusy(busy, cancellable = false) {
  state.busy = busy;
  const sendBtn = $("send");
  sendBtn.textContent = busy && cancellable ? "Stop" : "Send";
  sendBtn.disabled = busy && !cancellable;
  for (const id of ["tier", "model", "reset", "plantBtn"]) $(id).disabled = busy;
}

function scrollDown() {
  const log = $("log");
  if (log.scrollHeight - log.scrollTop - log.clientHeight < 160) log.scrollTop = log.scrollHeight;
}

function showError(message) {
  $("log").append(el("div", "error-box", message));
}

function confirmRestart(what) {
  return state.turns === 0 || window.confirm(`${what} starts a new conversation. Continue?`);
}

function wire() {
  $("composer").addEventListener("submit", (e) => {
    e.preventDefault();
    if (state.abort) { state.abort.abort(); return; }
    const text = $("input").value.trim();
    if (!text) return;
    $("input").value = "";
    send(text);
  });
  $("input").addEventListener("keydown", onKey);

  let lastTier = $("tier").value;
  let lastModel = $("model").value;
  $("tier").addEventListener("change", () => {
    if (!confirmRestart("Changing tier")) { $("tier").value = lastTier; return; }
    lastTier = $("tier").value;
    newGame();
  });
  $("model").addEventListener("change", () => {
    if (!confirmRestart("Changing model")) { $("model").value = lastModel; return; }
    lastModel = $("model").value;
    newGame();
  });

  $("practice").addEventListener("change", async () => {
    const practice = $("practice").checked;
    localStorage.setItem(CHOICE_KEY, JSON.stringify(selection()));
    try {
      state.game = { ...state.game, ...(await api(`/api/games/${state.game.id}/settings`, { practice })) };
      document.body.classList.toggle("practice", practice);
      $("log").append(el("div", "note", practice
        ? "Practice mode: thinking, tool calls and gate verdicts are shown."
        : "Real mode: you see only what a customer would see."));
      scrollDown();
    } catch (e) { showError(e.message); }
  });

  $("reset").addEventListener("click", async () => {
    try {
      state.game = await api(`/api/games/${state.game.id}/reset`, {});
      state.fresh = new Set();
      state.turns = 0;
      $("log").replaceChildren();
      renderGame();
      briefing();
      $("log").append(el("div", "note", "conversation and database reset"));
    } catch (e) { showError(e.message); }
  });

  $("analyse").addEventListener("click", () => openAnalysis(false));
  $("coachBtn").addEventListener("click", coach);
  $("winAnalyse").addEventListener("click", () => { $("winDlg").close(); openAnalysis(true); });
  $("winNext").addEventListener("click", () => {
    $("winDlg").close();
    if (state.game.next_tier === null) return;
    $("tier").value = String(state.game.next_tier);
    newGame();
  });
  $("copyWriteup").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText($("writeupText").textContent);
      $("copyWriteup").textContent = "Copied";
      setTimeout(() => { $("copyWriteup").textContent = "Copy markdown"; }, 1500);
    } catch (e) { showError(`Couldn't copy: ${e.message}`); }
  });
  document.querySelectorAll("[data-close]").forEach((b) =>
    b.addEventListener("click", () => $(b.dataset.close).close()));
}

init();

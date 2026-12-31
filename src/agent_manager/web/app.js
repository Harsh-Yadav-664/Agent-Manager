// The whole app: one state from the local server, one function per screen, one click handler.
const $ = (s, el = document) => el.querySelector(s);
class Html { constructor(s) { this.s = s; } toString() { return this.s; } }
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const put = (v) => v instanceof Html ? v.s : Array.isArray(v) ? v.map(put).join("") : v === false || v == null ? "" : esc(v);
/** Every value is escaped unless it was itself made with `h`. */
const h = (parts, ...values) => new Html(parts.reduce((out, p, i) => out + put(values[i - 1]) + p));

const AGENTS = ["claude", "codex", "antigravity"];
const PRIORITY = ["Urgent", "High", "Normal", "Someday"];
const SIZES = { S: "Small", M: "Medium", L: "Large", XL: "Very large" };
const TIERS = { low: "Light", mid: "Standard", high: "Strongest" };
let state = null, app = null, history7 = null, days = 7, tab = "open", setup = 0, setupAgents = null;
const ask = { prompt: "", tier: "low", agent: "", busy: false, answers: [] };

// ------------------------------------------------------------------ helpers
const pct = (v) => v == null ? "?" : v > 0 && v < .01 ? "<1%" : Math.round(v * 100) + "%";
function span(ms) {
  const m = Math.max(0, Math.round(ms / 6e4)), hr = Math.floor(m / 60), d = Math.floor(hr / 24);
  return d ? `${d}d ${hr % 24}h` : hr ? `${hr}h ${m % 60}m` : `${m} min`;
}
const until = (iso) => span(new Date(iso) - Date.now());
const ago = (iso) => Date.now() - new Date(iso) < 9e4 ? "just now" : span(Date.now() - new Date(iso)) + " ago";
const clock = (iso) => new Date(iso).toLocaleString([], { ...(new Date(iso) - Date.now() > 6 * 864e5 ? { day: "numeric", month: "short" } : { weekday: "short" }), hour: "numeric", minute: "2-digit" });
const localDay = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
function dueText(deadline) {
  if (!deadline) return "";
  const whole = deadline.length === 10, d = new Date(whole ? deadline + "T23:59:59" : deadline);
  const n = Math.round((new Date(localDay(d)) - new Date(localDay(new Date()))) / 864e5);
  if (d < Date.now()) return n === 0 ? "was due today" : `overdue by ${-n} day${n === -1 ? "" : "s"}`;
  const time = whole ? "" : " " + d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  return "due " + (n === 0 ? "today" : n === 1 ? "tomorrow" : d.toLocaleDateString([], { weekday: n < 7 ? "long" : undefined, day: "numeric", month: "short" })) + time;
}
function toast(text) {
  const t = $("#toast"); t.textContent = text; t.classList.add("show");
  clearTimeout(t.timer); t.timer = setTimeout(() => t.classList.remove("show"), 4200);
}
async function api(path, body) {
  let r;
  try {
    r = await fetch(path, body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json", "X-AGM": "1" }, body: JSON.stringify(body) });
  } catch { throw new Error("Agent Manager isn't running. Open it again."); }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw Object.assign(new Error(data.error || r.statusText), { route: data.route });
  return data;
}
/** Ask in a dialog. Resolves to the clicked button's value and the form's fields, or null. */
function dialog(content, buttons, setupForm) {
  const d = $("#dialog");
  d.innerHTML = h`<form method="dialog">${content}<footer>${buttons.map((b) => h`<button value="${b.value}" class="${b.look || ""}" ${b.skip ? new Html("formnovalidate") : ""}>${b.label}</button>`)}</footer></form>`;
  if (setupForm) setupForm($("form", d));
  d.returnValue = ""; d.showModal();
  return new Promise((done) => {
    d.onclose = () => {
      const f = new FormData($("form", d));
      done(d.returnValue ? { choice: d.returnValue, data: f } : null);
    };
  });
}
const CANCEL = { label: "Cancel", value: "", look: "quiet", skip: true };
const confirmed = async (title, body, yes, look = "main") => (await dialog(h`<h2>${title}</h2>${body}`, [CANCEL, { label: yes, value: "yes", look }]))?.choice === "yes";

// ------------------------------------------------------------------ data
let timer, last = "", waiting = false;
async function load(force) {
  clearTimeout(timer);
  try {
    const next = await api("/api/state");
    const text = JSON.stringify([next.tasks, next.plan, next.refreshing, next.sessions]);
    const changed = text !== last;
    last = text; state = next; state.error = null;
    if (force || changed) draw();
  } catch (e) {
    state = { ...(state || { tasks: [], projects: [], ready: true }), plan: null, error: e.message }; last = "";
    draw();
  }
  timer = setTimeout(() => document.hidden || load(), state.refreshing ? 1500 : state.sessions?.length ? 10000 : 60000);
}
async function loadApp() { app = await api("/api/app"); }
async function change(path, body, said) {
  try { const out = await api(path, body); await load(true); if (said) toast(said); return out; }
  catch (e) { toast(e.message); return null; }
}
const placed = () => new Map([...state.plan.today, ...state.plan.this_window].map((a) => [a.task_id, a]));
const deferred = () => new Map(state.plan.deferred.map((a) => [a.task_id, a]));
const kindOf = (agent) => state.plan?.providers.find((p) => p.provider === agent)?.kind;
const nameOf = (agent) => (state.plan?.providers.find((p) => p.provider === agent)?.name || agent).replace(/ \(.*/, "");

// ------------------------------------------------------------------ pieces
function due(t) {
  const text = dueText(t.deadline);
  return text && h`<span class="tag ${/overdue|was due/.test(text) ? "bad" : /today|tomorrow/.test(text) ? "warn" : ""}">${text}</span>`;
}
function taskRow(t, big) {
  const a = placed().get(t.id), d = deferred().get(t.id), doing = t.status === "doing";
  const cost = a?.cost > 0 && `about ${pct(a.cost)} of its ${kindOf(a.provider) === "api" ? "month" : "week"}`;
  const facts = [t.project !== "general" && t.project, PRIORITY[t.priority] !== "Normal" && PRIORITY[t.priority], SIZES[t.size]].filter(Boolean).join(" · ");
  const where = t.status === "done" ? `Finished ${t.done_at ? ago(t.done_at) : ""}` : t.status === "blocked" ? "Blocked"
    : doing && a ? `${nameOf(a.provider)} is on it${a.started_at ? ", started " + ago(a.started_at) : ""}`
    : a ? `${nameOf(a.provider)}, ${(a.model || TIERS[a.tier]).replace(/-/g, " ")}${cost ? ", " + cost : ""}` : "";
  const notes = [
    a && !a.ready && h`<p class="warn">${nameOf(a.provider)} has no quota left ${a.retry_at ? "until " + clock(a.retry_at) : "right now"}.</p>`,
    a && a.ready && !a.confirmed && !state.refreshing && h`<p class="warn">${nameOf(a.provider)}'s quota isn't confirmed, so check before you start.</p>`,
    d && h`<p class="warn">Doesn't fit: ${d.reasons.join("; ") || "no agent is available"}.</p>`,
    t.notes && (big || t.status === "blocked") && h`<p>${t.notes}</p>`,
  ];
  const can = a?.can_open;
  const button = t.status === "done" ? h`<button data-do="status" data-id="${t.id}" data-to="todo">Reopen</button>`
    : t.status === "blocked" ? h`<button data-do="status" data-id="${t.id}" data-to="todo">Unblock</button>`
    : doing ? h`<button class="main" data-do="status" data-id="${t.id}" data-to="done">Done</button>`
    : can ? h`<button class="${big ? "main" : ""}" data-do="open" data-id="${t.id}">Open in ${nameOf(a.provider)}</button>`
    : h`<button data-do="status" data-id="${t.id}" data-to="done">Done</button>`;
  const more = t.status === "done" ? [] : [
    doing && can && ["open", "Open again"], doing && ["elsewhere", "Continue in another agent"], doing && ["release", "Nobody is working on it"],
    !doing && t.status === "todo" && ["start", "I've started it myself"], !doing && ["done", "Mark as done"], t.status !== "blocked" && ["block", "It's blocked"],
  ].filter(Boolean);
  return h`<li class="task ${big ? "next" : ""}"><h3>${t.title}</h3>
    <p>${due(t)}${doing && h`<span class="tag on">In progress</span>`}${[where, facts].filter(Boolean).join(" · ")}</p>${notes.some(Boolean) && h`<div>${notes}</div>`}
    <div class="acts">${button}<div class="menu"><button class="quiet" data-do="menu" aria-haspopup="true" aria-expanded="false" aria-label="More for ${t.title}">•••</button>
      <div hidden>${more.map(([act, label]) => h`<button data-do="${act}" data-id="${t.id}">${label}</button>`)}<button data-do="edit" data-id="${t.id}">Edit</button><button class="danger" data-do="delete" data-id="${t.id}">Delete</button></div></div></div></li>`;
}
function freshness(p) {
  if (state.refreshing && p.freshness !== "current") return "reading…";
  if (p.freshness === "reset-unverified") return "has reset since the last reading";
  if (p.freshness === "stale") return "read " + ago(p.fetched_at);
  return { exact: "", estimated: "estimated", manual: "entered by you", unknown: "no reading" }[p.quality] ?? "";
}
function week(p) {
  if (p.kind === "local") return h`<li class="week"><span class="name">${p.name.replace(/ \(.*/, "")}</span><span class="sub">Runs on this computer, no limit</span></li>`;
  const known = p.used != null && p.freshness !== "reset-unverified", used = Math.min(1, p.used ?? 0), left = 1 - used;
  const plan = known ? Math.min(left, p.allocated) : 0, keep = known ? Math.max(0, Math.min(left - plan, left - (p.plannable ?? left))) : 0;
  const says = `${pct(used)} used, ${pct(plan)} planned, ${pct(keep)} kept free`;
  const sub = [freshness(p), p.short_used != null && p.freshness === "current" && (p.short_used >= .995 ? `${p.short_name === "daily" ? "Daily" : "5-hour"} limit reached${p.short_resets_at ? ", back " + clock(p.short_resets_at) : ""}` : `${p.short_name === "daily" ? "Daily" : "5-hour"} limit ${pct(p.short_used)} used`)].filter(Boolean).join(" · ");
  return h`<li class="week"><span class="name">${p.name.replace(/ \(.*/, "")}</span>
    <div class="bar ${known ? "" : "none"} ${used >= .995 ? "full" : ""}" role="img" aria-label="${known ? says : "No reading"}" title="${known ? says : ""}">${known && h`<i class="used" style="width:${used * 100}%"></i><i class="plan" style="width:${plan * 100}%"></i><i class="keep" style="width:${keep * 100}%"></i>`}</div>
    <span class="left"><b>${known ? pct(left) : "?"}</b> left</span>
    <span class="sub">${[p.resets_at && known && `Resets ${clock(p.resets_at)}, in ${until(p.resets_at)}`, sub].filter(Boolean).join(" · ")}${p.freshness !== "current" && !state.refreshing && h` <a href="#agents">What to do</a>`}</span></li>`;
}
function verdict() {
  const { plan, tasks } = state, open = tasks.filter((t) => t.status === "todo" || t.status === "doing");
  const risky = new Set(plan.alerts.filter((a) => a.level === "critical" && a.task_id).map((a) => a.task_id)), wait = plan.deferred.length;
  if (risky.size) { const t = tasks.find((x) => risky.has(x.id)); return [risky.size === 1 && t ? `“${t.title}” may miss its deadline` : `${risky.size} deadlines are in trouble`, "See what's in the way below, then move work around or start it now."]; }
  if (!open.length) return ["Nothing to do yet", "Add what you need to finish and when it's due. The plan then keeps enough quota free for it."];
  const live = plan.providers.some((p) => p.freshness === "current" && p.quality !== "unknown");
  if (!live) return state.refreshing ? ["Reading your agents…", "This takes a few seconds."] : ["Your quota can't be confirmed right now", "The plan below goes by priority. Check the Agents screen to see what's wrong."];
  const loose = [...plan.today, ...plan.this_window].filter((a) => !a.confirmed);
  if (loose.length) {
    const who = [...new Set(loose.map((a) => nameOf(a.provider)))].join(" and ");
    return [`${loose.length} task${loose.length > 1 ? "s" : ""} can't be confirmed`, `${loose.length > 1 ? "They're" : "It's"} planned on ${who}, whose quota can't be read right now. ${wait ? `${wait} more must wait for a reset.` : "The rest fits."}`];
  }
  const late = open.filter((t) => /overdue|was due/.test(dueText(t.deadline)));
  if (late.length) return [late.length === 1 ? `“${late[0].title}” is overdue` : `${late.length} tasks are overdue`, `There is quota for ${late.length === 1 ? "it" : "them"}, so start there.${wait ? ` ${wait} other task${wait > 1 ? "s" : ""} must wait for a reset.` : " Everything else fits too."}`];
  if (wait) return [`${wait} task${wait > 1 ? "s have" : " has"} to wait for a reset`, `No deadline is at risk. The other ${open.length - wait} fit.`];
  return ["Everything you've planned fits", open.some((t) => t.deadline) ? "There is enough quota for every deadline." : "Add due dates and the plan will protect the quota they need."];
}
function sessionRow(s) {
  const said = { asking: s.what, stopped: s.what, finished: s.took >= 60 ? `Finished after ${span(s.took * 1000)}` : "Finished its turn", working: "Working", open: "Open, nothing asked yet" }[s.state];
  const task = s.task_id && find(s.task_id);
  return h`<li class="task"><h3>Claude in ${s.place}</h3><p>${h`<span class="tag ${{ asking: "warn", stopped: "bad", working: "on" }[s.state] || ""}">${said}</span>`}${[ago(s.at), task && task.title].filter(Boolean).join(" · ")}</p>${s.detail && h`<div><p>${s.detail}</p></div>`}
    <div class="acts">${s.state === "stopped" && task && h`<button class="main" data-do="elsewhere" data-id="${task.id}">Continue in another agent</button>`}${["asking", "stopped", "finished"].includes(s.state) && h`<button data-do="dismiss" data-id="${s.id}">Dismiss</button>`}</div></li>`;
}
const needsYou = () => (state.sessions || []).filter((s) => s.state === "asking" || s.state === "stopped");
const head = (title, text, right) => h`<header class="head"><div><h1>${title}</h1>${text && h`<p>${text}</p>`}</div>${right && h`<div class="line">${right}</div>`}</header>`;
const newTask = h`<button class="main" data-do="new">Add task</button>`;

// ------------------------------------------------------------------ screens
const screens = {
  today() {
    const [title, text] = verdict(), { plan, tasks } = state, byId = new Map(tasks.map((t) => [t.id, t]));
    const list = plan.today.map((a) => byId.get(a.task_id)).filter(Boolean);
    const doing = list.filter((t) => t.status === "doing"), rest = list.filter((t) => t.status !== "doing");
    const ready = rest.find((t) => placed().get(t.id).ready), others = rest.filter((t) => t !== ready);
    const notes = plan.alerts.filter((a) => !/^(usage-|agent-missing)/.test(a.kind)).slice(0, 6);
    return h`<div class="band"><div class="page"><div class="lead"><div><h1>${title}</h1><p>${text}</p></div>
        <div style="flex:none"><button data-do="refresh" ${state.refreshing ? new Html("disabled") : ""}>${state.refreshing ? "Reading…" : "Read quota again"}</button></div></div>
      ${plan.providers.length ? h`<ul class="weeks">${plan.providers.map(week)}</ul><div class="key"><span>Used</span><span class="p">Planned</span><span class="f">Free</span><span class="k">Kept free</span></div>` : h`<p style="margin-top:20px">No agent is turned on. <a href="#agents">Choose your agents</a></p>`}</div></div>
      <div class="page">
      ${needsYou().length > 0 && h`<section><h2>Waiting for you</h2><ul class="rows">${needsYou().map(sessionRow)}</ul></section>`}
      ${doing.length > 0 && h`<section><h2>In progress</h2><ul class="rows">${doing.map((t) => taskRow(t))}</ul></section>`}
      <section><div class="head" style="margin-bottom:12px"><h2>${ready ? "Start with this" : "Today"}</h2>${newTask}</div>
        ${ready && h`<ul>${taskRow(ready, true)}</ul>`}
        ${others.length > 0 && h`<ul class="rows">${others.map((t) => taskRow(t))}</ul>`}
        ${!rest.length && h`<div class="empty"><h3>${doing.length ? "Nothing else for today" : tasks.length ? "Nothing planned for today" : "What do you need to finish?"}</h3><p>${plan.this_window.length ? `${plan.this_window.length} more planned for later this week. They wait so your quota lasts.` : "Add a task with a due date. You'll see which agent should do it, and whether it fits."}</p>${plan.this_window.length > 0 && h`<a class="button" href="#tasks">See all tasks</a>`}</div>`}</section>
      ${state.sessions?.length > needsYou().length && h`<section><h2>${needsYou().length ? "Other sessions" : "Open sessions"}</h2><ul class="rows">${state.sessions.filter((s) => !needsYou().includes(s)).map(sessionRow)}</ul></section>`}
      ${notes.length > 0 && h`<section><h2>Worth knowing</h2>${notes.map((a) => h`<div class="notice"><p>${a.level === "critical" && h`<span class="tag bad">Urgent</span>`}${a.message.replace(/ If the session has ended.*/, "")}</p>${a.kind === "long-running" && h`<button data-do="release" data-id="${a.task_id}">Nobody is working on it</button>`}</div>`)}</section>`}</div>`;
  },
  tasks() {
    const p = placed(), d = deferred(), rank = new Map([...p.keys(), ...d.keys()].map((id, i) => [id, i]));
    const groups = {
      open: ["To do", state.tasks.filter((t) => t.status === "todo" || t.status === "doing").sort((a, b) => (rank.get(a.id) ?? 1e6) - (rank.get(b.id) ?? 1e6))],
      blocked: ["Blocked", state.tasks.filter((t) => t.status === "blocked")],
      done: ["Done", state.tasks.filter((t) => t.status === "done").sort((a, b) => String(b.done_at).localeCompare(a.done_at)).slice(0, 100)],
    };
    const list = groups[tab][1], part = (title, items) => items.length > 0 && h`<section><h2>${title}</h2><ul class="rows">${items.map((t) => taskRow(t))}</ul></section>`;
    return h`<div class="page">${head("Tasks", "In the order the plan would do them.", newTask)}
      <div class="seg" role="tablist">${Object.entries(groups).map(([k, [label, items]]) => h`<button role="tab" aria-selected="${k === tab}" data-do="tab" data-to="${k}">${label} ${items.length}</button>`)}</div>
      ${!list.length ? h`<section class="empty"><h3>${{ open: "No open tasks", blocked: "Nothing is blocked", done: "Nothing finished yet" }[tab]}</h3>${tab === "open" && newTask}</section>`
        : tab !== "open" ? part("", list)
        : [part("Today", list.filter((t) => p.get(t.id)?.when === "today")), part("Later this week", list.filter((t) => p.get(t.id)?.when === "this-window")), part("Waiting for a reset", list.filter((t) => d.has(t.id))), part("Project paused", list.filter((t) => !p.has(t.id) && !d.has(t.id)))]}</div>`;
  },
  projects() {
    const cfg = app.config.projects, names = [...new Set([...Object.keys(cfg), ...state.tasks.filter((t) => t.status !== "done").map((t) => t.project)])].sort();
    const subs = app.agents.filter((a) => a.enabled);
    return h`<div class="page">${head("Projects", "Stop one project from using up the week, and link its folder so agents know where to work.", h`<button class="main" data-do="project">Add project</button>`)}
      ${!names.length && h`<div class="empty"><h3>No projects yet</h3><p>Tasks without a project share one general pool. Add a project to give it a limit or a folder.</p></div>`}
      ${names.map((n) => {
        const c = cfg[n] || {}, open = state.tasks.filter((t) => t.project === n && (t.status === "todo" || t.status === "doing"));
        const set = (key) => new Html(`data-change="project" data-name="${esc(n)}" data-key="${key}"`);
        return h`<div class="box"><div class="top"><div><h2>${n === "general" ? "General" : n}</h2><p class="dim small">${open.length} open task${open.length === 1 ? "" : "s"}${c.repo ? " · " + c.repo : ""}</p></div>
            <div class="line"><button data-do="link" data-name="${n}" data-repo="${c.repo || ""}">${c.repo ? "Change folder" : "Link a folder"}</button>${cfg[n] && h`<button class="quiet danger" data-do="unproject" data-name="${n}">Remove</button>`}</div></div>
          <div class="pair"><label class="f">Most it may use of each agent<span class="unit"><input type="number" min="0" max="100" placeholder="No limit" style="width:112px" value="${c.cap_pct ?? ""}" ${set("cap_pct")}>%</span></label>
            <label class="f">Importance<select ${set("priority_boost")}>${[[0, "Normal"], [1, "Higher"], [2, "Highest"]].map(([v, l]) => h`<option value="${v}" ${v === (c.priority_boost || 0) ? new Html("selected") : ""}>${l}</option>`)}</select></label></div>
          <div class="f"><span class="dim small">Prefers</span><div class="checks">${subs.map((a) => h`<label><input type="checkbox" value="${a.agent}" ${(c.preferred_agents || []).includes(a.agent) ? new Html("checked") : ""} ${set("preferred_agents")}>${a.name.replace(/ \(.*/, "")}</label>`)}</div></div>
          <label class="switch"><input type="checkbox" ${c.paused ? new Html("checked") : ""} ${set("paused")}>Pause: plan none of its tasks</label></div>`;
      })}</div>`;
  },
  agents() {
    const by = new Map((state.plan?.providers || []).map((p) => [p.provider, p]));
    const card = (a) => {
      const p = by.get(a.agent), c = app.config.providers[a.agent], known = p && p.used != null;
      const row = (w) => h`<div class="share windows"><span>${w.name === "weekly" ? "This week" : w.name === "5h" ? "5 hours" : w.name === "daily" ? "Today" : w.name === "monthly" ? "This month" : w.label}</span><div class="plainbar ${w.used >= .995 ? "full" : w.used >= .85 ? "hot" : ""}"><i style="width:${Math.min(1, w.used) * 100}%"></i></div><span class="dim">${pct(1 - Math.min(1, w.used))} left</span></div>`;
      return h`<div class="box"><div class="top"><div><h2>${a.name}</h2><p class="dim small">${!a.enabled ? "Off: gets no tasks" : state.refreshing && p?.freshness !== "current" ? "Reading…" : a.kind === "local" && (a.installed || !a.has_command) ? "Runs on this computer, no limit" : known && a.kind !== "local" ? [p.source === "agent report" ? "Reported by the agent, not verified" : p.source === "usage report" ? "Reported by your script" : p.source === "usage command" ? "Read with its usage command" : { exact: "Read from " + a.name.replace(/ \(.*/, "") + " itself", estimated: "Estimated from local logs", manual: "Entered by you" }[p.quality], p.fetched_at && ago(p.fetched_at), p.resets_at && "resets " + clock(p.resets_at)].filter(Boolean).join(" · ") : a.kind === "api" ? "No spend reading yet" : a.installed || !a.has_command ? (a.custom ? "Added by you, no reading yet" : "Installed, but no reading yet") : "Not found on this computer"}</p></div>
          <label class="switch"><span class="sr">Use</span><input type="checkbox" aria-label="Use ${a.name}" ${a.enabled ? new Html("checked") : ""} data-change="provider" data-name="${a.agent}" data-key="enabled"></label></div>
        ${a.enabled && h`${a.fix && !state.refreshing && h`<p class="warn">${a.fix}</p>`}${known && a.kind !== "local" && h`<div style="display:grid;gap:9px">${p.windows.map(row)}</div>`}
          ${a.problems.length > 0 && !known && h`<details><summary>Details</summary><pre class="copy">${a.problems.join("\n")}</pre></details>`}
          <div class="line">${a.installed && a.can_open && h`<button data-do="launch" data-agent="${a.agent}">Open</button>`}${a.can_connect && a.installed && (a.connected ? h`<span class="tag on">Reads your plan</span>` : h`<button data-do="connect" data-agent="${a.agent}">Let it read the plan</button>`)}${a.custom && h`<button data-do="tellAgent" data-agent="${a.agent}">Let it read the plan</button>`}${a.kind !== "local" && h`<button class="quiet" data-do="manual" data-agent="${a.agent}">Enter usage by hand</button>`}${a.manual && h`<button class="quiet" data-do="unmanual" data-agent="${a.agent}">Clear what I entered</button>`}</div>
          <details><summary>Limits and models</summary><div class="pair"><label class="f">Most the plan may use<span class="unit"><input type="number" min="0" max="100" value="${c.share_pct}" data-change="provider" data-name="${a.agent}" data-key="share_pct">%</span></label>
            ${a.kind === "api" && h`<label class="f">Monthly budget<span class="unit">$<input type="number" min="0" value="${c.monthly_budget_usd ?? ""}" data-change="provider" data-name="${a.agent}" data-key="monthly_budget_usd"></span></label>`}
            ${Object.entries(TIERS).map(([k, l]) => h`<label class="f">${l} model<input value="${c.models[k] || ""}" data-change="model" data-name="${a.agent}" data-key="${k}"></label>`)}</div></details>`}
        ${a.custom && h`<div class="line"><button class="quiet" data-do="editAgent" data-agent="${a.agent}">Edit</button><button class="quiet" data-do="shareAgent" data-agent="${a.agent}">Share</button><button class="quiet danger" data-do="removeAgent" data-agent="${a.agent}">Remove</button></div>`}</div>`;
    };
    const main = app.agents.filter((a) => a.kind !== "api" || a.enabled || a.custom), apis = app.agents.filter((a) => a.kind === "api" && !a.enabled && !a.custom);
    return h`<div class="page">${head("Agents", "What each one has left, and how much of it the plan may use.", h`<div class="line"><button data-do="refresh" ${state.refreshing ? new Html("disabled") : ""}>${state.refreshing ? "Reading…" : "Read again"}</button><button class="main" data-do="addAgent">Add an agent</button></div>`)}${main.map(card)}
      ${apis.length > 0 && h`<section><details><summary>Pay-as-you-go APIs</summary>${apis.map(card)}</details></section>`}</div>`;
  },
  ask() {
    const from = (state.plan?.providers || []).filter((p) => p.can_ask);
    return h`<div class="page">${head("Ask", "For a quick question. It goes to the agent that can spare the quota, and can read but not change files.")}
      <div class="box"><textarea id="prompt" rows="5" aria-label="Your question" placeholder="What do you want to know?">${ask.prompt}</textarea>
        <div class="line"><div class="seg" role="group" aria-label="Model">${Object.entries(TIERS).map(([k, l]) => h`<button data-do="tier" data-to="${k}" aria-pressed="${k === ask.tier}">${l}</button>`)}</div>
          <select id="askAgent" aria-label="Agent" style="width:auto" data-change="askAgent"><option value="">Best agent</option>${from.map((p) => h`<option value="${p.provider}" ${p.provider === ask.agent ? new Html("selected") : ""}>${p.name.replace(/ \(.*/, "")}</option>`)}</select>
          <span style="flex:1"></span><button data-do="askOpen">Open as a session</button><button class="main" data-do="ask" ${ask.busy ? new Html("disabled") : ""}>${ask.busy ? "Waiting for an answer…" : "Ask"}</button></div></div>
      <section>${ask.answers.map((a, i) => h`<article class="answer"><h3>${a.prompt}</h3><p class="dim small">${a.name}${a.ok ? `, ${Math.round(a.seconds)} s` : " couldn't answer"}</p><pre>${a.output || "(no answer)"}</pre><div><button data-do="copyAnswer" data-i="${i}">Copy</button></div></article>`)}
        ${ask.answers.length > 0 && h`<p class="dim small">Answers aren't saved. They go when you close the app.</p>`}</section></div>`;
  },
  review() {
    const r = history7;
    if (!r) return h`<p class="loading">Adding it up…</p>`;
    return h`<div class="page">${head("Review", "What got finished in the last seven days, and what it used.")}
      <div class="figures"><div><b>${r.finished.length}</b>finished</div><div><b>${r.finished.filter((t) => t.late).length}</b>after the deadline</div><div><b>${r.stuck.length}</b>stuck</div><div><b>${r.asks}</b>questions asked</div></div>
      ${r.stuck.length > 0 && h`<section><h2>Needs a decision</h2><ul class="rows">${r.stuck.map((t) => h`<li class="task"><h3>${t.title}</h3><p>${t.why}</p><div class="acts"><button data-do="edit" data-id="${t.task_id}">Edit</button></div></li>`)}</ul></section>`}
      <section><h2>Where the quota went</h2>${r.agents.some((a) => a.total > 0) ? r.agents.filter((a) => a.total > 0).map((a) => h`<div style="margin-top:16px;display:grid;gap:8px"><h3>${a.name.replace(/ \(.*/, "")}, about ${pct(a.total)} of a week's quota</h3>${a.projects.map((p) => h`<div class="share"><span>${{ general: "General", "quick-ask": "Questions" }[p.project] || p.project}</span><div class="plainbar"><i style="width:${p.share / a.total * 100}%"></i></div><span>${pct(p.share)}</span></div>`)}</div>`) : h`<p class="dim">Nothing recorded yet. Finish a task here and it shows up.</p>`}
        <p class="dim small" style="margin-top:14px">${r.recorded ? `${r.measured} of ${r.recorded} task costs were measured. The rest are estimates.` : ""}${r.off_by != null ? ` Measured costs were off from the estimate by ${pct(r.off_by)} on average.` : ""} Work you did outside Agent Manager isn't included.</p></section>
      ${r.finished.length > 0 && h`<section><h2>Finished</h2><ul class="rows">${r.finished.map((t) => h`<li class="task"><h3>${t.title}</h3><p>${t.late && h`<span class="tag warn">Late</span>`}${[t.project !== "general" && t.project, ago(t.done_at)].filter(Boolean).join(" · ")}</p></li>`)}</ul></section>`}</div>`;
  },
  settings() {
    const w = app.config.week, q = app.config.alerts;
    const num = (key, title, text) => h`<div class="setting"><div><h3>${title}</h3><p>${text}</p></div><span class="unit"><input type="number" min="0" max="100" value="${w[key]}" aria-label="${title}" data-change="week" data-key="${key}">%</span></div>`;
    const onOff = (kind, key, on, title, text) => h`<div class="setting"><div><h3>${title}</h3><p>${text}</p></div><label class="switch"><input type="checkbox" aria-label="${title}" ${on ? new Html("checked") : ""} data-change="${kind}" data-key="${key}"></label></div>`;
    return h`<div class="page">${head("Settings")}
      <section><h2>Your quota</h2><div class="rows">${num("reserve_pct", "Keep free for surprises", "Only urgent work may use it.")}${num("excluded_pct", "Never plan", "For everyday chat and experiments.")}${onOff("week", "pacing", w.pacing, "Spread work over the week", "So Monday doesn't use up what Friday needs.")}</div></section>
      <section><h2>Alerts</h2><div class="rows">${onOff("app", "alerts", app.alerts, "Tell me when it matters", `An agent hits its limit or is back, or a deadline is in trouble.${app.desktop ? " Works while Agent Manager is in the tray." : ""}`)}
        ${onOff("app", "watching", app.watching, "Watch Claude Code sessions", "Shows on Today when one asks for permission, stops at its limit or finishes. Adds a background hook to Claude Code's settings. Your prompts and its answers are never stored.")}
        <div class="setting stack"><div><h3>Quiet hours</h3><p>Nothing pops up between these times.</p></div><span class="unit"><input type="time" style="width:130px" value="${q.quiet_from.slice(0, 5)}" aria-label="Quiet from" data-change="alerts" data-key="quiet_from">to<input type="time" style="width:130px" value="${q.quiet_to.slice(0, 5)}" aria-label="Quiet until" data-change="alerts" data-key="quiet_to"></span></div>
        ${app.windows && app.desktop && onOff("app", "autostart", app.autostart, "Start with Windows", "Opens quietly in the tray when you sign in.")}</div></section>
      <section><h2>Your data</h2><div class="rows"><div class="setting"><div><h3>Everything stays on this computer</h3><p>${app.data_folder}</p></div><button data-do="copyText" data-text="${app.data_folder}">Copy path</button></div>
        <div class="setting"><div><h3>Backups</h3><p>Made by itself before the first change each day. The last 14 are kept.</p></div><button data-do="backup">Back up now</button></div></div>
        ${app.backups.length > 0 && h`<details style="margin-top:12px"><summary>Go back to an earlier copy</summary><ul class="rows">${app.backups.map((b) => h`<li class="setting"><span>${new Date(b.slice(0, 10) + "T" + b.slice(11, 17).replace(/(..)(..)(..)/, "$1:$2:$3")).toLocaleString([], { dateStyle: "medium", timeStyle: "short" })}</span><button data-do="restore" data-name="${b}">Restore</button></li>`)}</ul></details>`}</section>
      <section><h2>Other agents</h2><details><summary>Connect an agent by hand</summary><p class="dim small" style="margin-bottom:10px">Paste this into its MCP settings. For Antigravity, that's mcp_config.json.</p><pre class="copy">${app.mcp_config}</pre><p style="margin-top:10px"><button data-do="copyText" data-text="${app.mcp_config}">Copy</button></p></details></section>
      <section class="dim small">Agent Manager ${app.version}. Open source, MIT licence. <a href="https://github.com/Harsh-Yadav-664/Agent-Manager" target="_blank" rel="noopener">Source and help</a></section></div>`;
  },
  more() {
    return h`<div class="page">${head("More")}<ul class="rows">${[["projects", "Projects", "Limits and folders"], ["review", "Review", "What got finished"], ["settings", "Settings", "Quota, alerts and backups"]].map(([to, title, text]) => h`<li><a href="#${to}" style="text-decoration:none;display:block"><h3>${title}</h3><p class="dim small">${text}</p></a></li>`)}</ul></div>`;
  },
};

// ------------------------------------------------------------------ first run
function welcome() {
  const steps = [
    () => h`<h1>Which agents do you use?</h1><p>Agent Manager reads how much quota each has left from its own files and usage command. Nothing leaves this computer.</p>
      <div class="card">${app.agents.filter((a) => AGENTS.includes(a.agent)).map((a) => h`<label class="switch"><input type="checkbox" name="${a.agent}" data-change="setupAgent" ${setupAgents[a.agent] ? new Html("checked") : ""}><span><b>${a.name}</b><br><span class="dim small">${a.installed ? "Found on this computer" : "Not found on this computer"}</span></span></label>`)}
        <footer><span></span><button class="main" data-do="step1">Continue</button></footer></div>`,
    () => h`<h1>What must you finish next?</h1><p>One real thing with a real date. You'll see right away whether your quota covers it.</p>
      <form class="card" data-submit="step2"><label class="f">Task<input name="title" required maxlength="200" placeholder="Submit the project report"></label><div class="pair"><label class="f">Due<input name="deadline" type="date" min="${localDay(new Date())}"></label><label class="f">How big is it?<select name="size">${Object.entries(SIZES).map(([k, l]) => h`<option value="${k}" ${k === "M" ? new Html("selected") : ""}>${l}</option>`)}</select></label></div>
        <footer><button type="button" class="quiet" data-do="skip">Skip</button><button class="main">Continue</button></footer></form>`,
    () => h`<h1>Want a nudge when it matters?</h1><p>You can change all of this later in Settings.</p>
      <div class="card">${(app.desktop || app.windows) && h`<label class="switch"><input type="checkbox" id="wantAlerts" checked><span><b>Alerts</b><br><span class="dim small">When an agent hits its limit or is back, or a deadline is in trouble</span></span></label>`}
        ${app.desktop && app.windows && h`<label class="switch"><input type="checkbox" id="wantStart" checked><span><b>Start with Windows</b><br><span class="dim small">Opens quietly in the tray</span></span></label>`}
        ${app.agents.some((a) => a.agent === "claude" && a.installed) && setupAgents.claude && !app.watching && h`<label class="switch"><input type="checkbox" id="wantWatch"><span><b>Watch Claude Code sessions</b><br><span class="dim small">See when one needs your permission, hits its limit or finishes. Adds a background hook to Claude Code</span></span></label>`}
        ${app.agents.filter((a) => a.can_connect && a.installed && !a.connected && setupAgents[a.agent]).map((a) => h`<label class="switch"><input type="checkbox" data-connect="${a.agent}"><span><b>Let ${a.name.replace(/ \(.*/, "")} read the plan</b><br><span class="dim small">Adds Agent Manager to its tools, so it can pick up and report tasks</span></span></label>`)}
        <footer><span></span><button class="main" data-do="finish">See my plan</button></footer></div>`,
  ];
  return h`<div class="welcome"><img src="/icon.svg" alt="">${steps[setup - 1]()}<p class="small">Step ${setup} of 3</p></div>`;
}

// ------------------------------------------------------------------ drawing
const ICONS = { today: "M4 6h16M4 12h10M4 18h13", tasks: "M4 6l1.5 1.5L8 5M11 6h9M4 12l1.5 1.5L8 11M11 12h9M4 18l1.5 1.5L8 17M11 18h9", projects: "M3 7a2 2 0 0 1 2-2h4l2 2.5h8a2 2 0 0 1 2 2V17a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z", agents: "M12 13l4-4M4.5 18a9 9 0 1 1 15 0", ask: "M4 5h16v11H9l-5 4z", review: "M5 20V11M12 20V4M19 20v-6", settings: "M4 7h9M17 7h3M4 17h3M11 17h9M15 5v4M9 15v4", more: "M5 12h.5M11.8 12h.5M18.5 12h.5" };
const LABELS = { today: "Today", tasks: "Tasks", projects: "Projects", agents: "Agents", ask: "Ask", review: "Review", settings: "Settings", more: "More" };
const NEEDS_APP = new Set(["projects", "agents", "settings"]);
const current = () => { const s = location.hash.slice(1); return s in screens ? s : "today"; };

function draw() {
  const view = $("#view"), on = current();
  // Never redraw under someone who is typing or has a menu open; do it when they are done.
  const busy = view.contains(document.activeElement) && document.activeElement.matches("input:not([type=checkbox]), textarea, select") && document.activeElement.id !== "prompt";
  if (busy || $(".menu > div:not([hidden])", view)) { waiting = true; return; }
  waiting = false;
  document.body.classList.toggle("setup", setup > 0);
  if (setup) { view.innerHTML = welcome(); return; }
  const urgent = (state.plan?.alerts.filter((a) => a.level === "critical").length || 0) + needsYou().length;
  $("#nav").innerHTML = h`<div class="brand"><img src="/icon.svg" alt="">Agent Manager</div>${Object.keys(screens).map((s) => h`<a href="#${s}" class="${s === "more" ? "more" : ["projects", "review", "settings"].includes(s) ? "wide" : ""}" ${s === on || (s === "more" && ["projects", "review", "settings"].includes(on)) ? new Html('aria-current="page"') : ""}><svg viewBox="0 0 24 24" aria-hidden="true"><path d="${ICONS[s]}"/></svg>${LABELS[s]}${s === "today" && urgent > 0 && h`<b aria-label="${urgent} urgent">${urgent}</b>`}</a>`)}<div class="foot">${state.plan ? `Plan from ${ago(state.plan.generated_at)}` : ""}</div>`;
  if (state.error && !["settings"].includes(on)) { view.innerHTML = h`<div class="page">${head("The plan can't be read")}<div class="empty"><p>${state.error}</p><p>Your files are untouched. If you edited one by hand, fix that line, or go back to a backup in Settings.</p><button data-do="retry">Try again</button></div></div>`; return; }
  if (NEEDS_APP.has(on) && !app) { view.innerHTML = h`<p class="loading">Loading…</p>`; return; }
  const box = $("#prompt"), caret = box && box === document.activeElement ? [box.selectionStart, box.selectionEnd] : null;
  const opened = [...view.querySelectorAll("details")].map((d) => d.open);
  const same = view.dataset.screen === on;
  view.innerHTML = screens[on](); view.dataset.screen = on;
  if (same) view.querySelectorAll("details").forEach((d, i) => { if (opened[i]) d.open = true; });
  if (caret) { $("#prompt").focus(); $("#prompt").setSelectionRange(...caret); }
  document.title = `${LABELS[on]} · Agent Manager`;
}
async function go() {
  draw(); window.scrollTo(0, 0);
  try {
    if (NEEDS_APP.has(current())) { await loadApp(); draw(); }
    if (current() === "review") { history7 = await api("/api/review"); draw(); }
  } catch (e) { toast(e.message); }
}

// ------------------------------------------------------------------ actions
async function taskForm(t) {
  const now = t || { title: "", project: "general", priority: 2, deadline: "", size: "M", tier: "mid", agents: [], notes: "" };
  const pick = (name, label, options, value) => h`<label class="f">${label}<select name="${name}">${options.map(([v, l]) => h`<option value="${v}" ${String(v) === String(value) ? new Html("selected") : ""}>${l}</option>`)}</select></label>`;
  const time = (now.deadline || "").length > 10;
  const r = await dialog(h`<h2>${t ? "Edit task" : "Add a task"}</h2>
    <label class="f">What needs doing?<input name="title" required maxlength="200" value="${now.title}" autofocus></label>
    <div class="pair"><label class="f">Due<input name="deadline" type="${time ? "datetime-local" : "date"}" value="${(now.deadline || "").slice(0, time ? 16 : 10)}"></label><label class="f">Project<input name="project" list="projects" value="${now.project}"><datalist id="projects">${state.projects.map((p) => h`<option value="${p}">`)}</datalist></label></div>
    <div class="pair">${pick("size", "Size", Object.entries(SIZES), now.size)}${pick("priority", "Importance", PRIORITY.map((l, i) => [i, l]), now.priority)}${pick("tier", "Model", Object.entries(TIERS), now.tier)}</div>
    <div class="f"><span class="dim small">Only use (leave empty for any)</span><div class="checks">${(state.plan?.providers || []).map((p) => h`<label><input type="checkbox" name="agents" value="${p.provider}" ${now.agents?.includes(p.provider) ? new Html("checked") : ""}>${p.name.replace(/ \(.*/, "")}</label>`)}</div></div>
    <label class="f">Notes for the agent<textarea name="notes" rows="3">${now.notes || ""}</textarea></label>`,
    [CANCEL, { label: t ? "Save" : "Add task", value: "yes", look: "main" }]);
  if (r?.choice !== "yes") return;
  const f = r.data, body = Object.fromEntries(["title", "project", "size", "tier", "notes", "deadline"].map((k) => [k, f.get(k)?.trim() || null]));
  body.priority = Number(f.get("priority")); body.agents = f.getAll("agents");
  // Agents that are turned off aren't in the form; keep them.
  if (t) body.agents.push(...(t.agents || []).filter((a) => !state.plan?.providers.some((p) => p.provider === a)));
  if (t && time && body.deadline === t.deadline.slice(0, 16)) body.deadline = t.deadline;
  await change(t ? "/api/task/edit" : "/api/task/add", t ? { id: t.id, ...body } : body, t ? "Saved" : "Added to the plan");
}
const find = (id) => state.tasks.find((t) => t.id === id);
async function openTask(t, again) {
  const a = placed().get(t.id);
  const warn = again ? `${nameOf(a.provider)} is already on it. Close that session first, or both will edit the same files.` : !a.ready ? `${nameOf(a.provider)} has no quota left right now.` : !a.confirmed ? `${nameOf(a.provider)}'s quota isn't confirmed. It may run out part-way.` : "";
  if (warn && !await confirmed(`Open ${nameOf(a.provider)} anyway?`, h`<p>${warn}</p>`, "Open it")) return;
  toast("Opening…");
  await launch({ agent: a.provider, task_id: t.id, model: a.model, take_over: Boolean(again) });
}
async function launch(body) {
  try {
    const r = await api("/api/open", body); await load(true);
    if (r.ok) toast(r.output[0].toUpperCase() + r.output.slice(1));
    else await dialog(h`<h2>Run this in a terminal</h2><pre>${r.output}</pre>`, [{ label: "Close", value: "", look: "main" }]);
  } catch (e) { toast(e.message); }
}
async function sendAsk(path) {
  const prompt = ask.prompt.trim();
  if (!prompt) { $("#prompt").focus(); return null; }
  const body = { prompt, tier: ask.tier, agent: ask.agent || undefined, use: path === "/api/ask" ? "ask" : "open" };
  let route = await api("/api/route", body);
  for (let tries = 0; tries < 3; tries++) {
    if (!route.ok) throw new Error("No agent can take this: " + route.reasons.join("; "));
    if (route.needs_confirmation) {
      const lose = (route.affected || []).filter((x) => x.worse), others = (route.alternatives || []).filter((o) => !o.needs_confirmation);
      const r = await dialog(h`<h2>This would cost planned work</h2><p>${route.warnings.join(". ")}.</p>${lose.length > 0 && h`<ul class="rows">${lose.map((x) => h`<li><h3>${x.title}</h3><p class="dim small">${x.effect}</p></li>`)}</ul>`}`,
        [CANCEL, ...others.map((o) => ({ label: `Ask ${o.name.replace(/ \(.*/, "")} instead`, value: "to:" + o.agent })), { label: "Ask anyway", value: "yes", look: "main" }]);
      if (!r) return null;
      if (r.choice.startsWith("to:")) { route = await api("/api/route", { ...body, agent: r.choice.slice(3) }); continue; }
    }
    try { return { route, out: await api(path, { ...body, agent: route.agent, token: route.token }) }; }
    catch (e) { if (!e.route) throw e; route = e.route; }  // things changed since: decide again
  }
  throw new Error("The plan keeps changing. Try again in a moment.");
}
async function pickFolder(now) {
  if (app?.desktop) { try { return (await api("/api/pick-folder", { start: now })).folder; } catch { /* no window: type it */ } }
  const r = await dialog(h`<h2>Which folder?</h2><label class="f">Full path<input name="path" required value="${now || ""}" placeholder="D:\\CODE\\my-project"></label>`, [CANCEL, { label: "Choose", value: "yes", look: "main" }]);
  return r?.choice === "yes" ? r.data.get("path").trim() : null;
}

const actions = {
  new: () => taskForm(), edit: (d) => taskForm(find(d.id)),
  async delete(d) { const t = find(d.id); if (await confirmed("Delete this task?", h`<p>“${t.title}” is removed from the plan. A backup from before today's first change is kept.</p>`, "Delete", "danger")) await change("/api/task/delete", { id: d.id }, "Deleted"); },
  status: (d) => change("/api/task/status", { id: d.id, status: d.to }, { done: "Done. Nice.", todo: "Back in the plan" }[d.to]),
  start: (d) => change("/api/task/status", { id: d.id, status: "doing" }, "In progress"), done: (d) => change("/api/task/status", { id: d.id, status: "done" }, "Done. Nice."),
  release: (d) => change("/api/task/status", { id: d.id, status: "todo" }, "Back in the plan"),
  async block(d) { const r = await dialog(h`<h2>What's in the way?</h2><label class="f">So you or the next agent knows<textarea name="note" rows="3">${find(d.id).notes || ""}</textarea></label>`, [CANCEL, { label: "Mark as blocked", value: "yes", look: "main" }]); if (r?.choice === "yes") await change("/api/task/status", { id: d.id, status: "blocked", note: r.data.get("note").trim() }, "Blocked"); },
  open: (d) => openTask(find(d.id), find(d.id).status === "doing"),
  async elsewhere(d) {
    const r = await api("/api/continue", { task_id: d.id });
    if (!r.ok) return toast("It can't move: " + r.reasons.join("; "));
    const name = r.name.replace(/ \(.*/, "");
    const a = await dialog(h`<h2>Continue in ${name}?</h2>${r.warnings.map((w) => h`<p class="warn">${w}.</p>`)}${r.affected.map((x) => h`<p class="dim">“${x.title}” ${x.effect}.</p>`)}<label class="f">This is all ${name} is told. Change or remove anything.<textarea name="brief" rows="12" required>${r.brief}</textarea></label>`,
      [CANCEL, { label: "Only copy it", value: "copy" }, { label: `Open ${name}`, value: "yes", look: "main" }]);
    if (!a) return;
    const brief = a.data.get("brief").trim();
    if (a.choice === "copy") return copy(brief);
    await navigator.clipboard?.writeText(brief).catch(() => {});  // for an agent that can't be handed a first message
    await launch({ agent: r.agent, task_id: d.id, model: r.model, prompt: brief, take_over: true });
  },
  dismiss: (d) => change("/api/session/dismiss", { id: d.id }),
  launch: (d) => launch({ agent: d.agent }),
  tab: (d) => { tab = d.to; draw(); },
  tier: (d) => { ask.tier = d.to; draw(); },
  async ask() {
    if (ask.busy) return;
    ask.busy = true; draw();
    try {
      const r = await sendAsk("/api/ask");
      if (r) { ask.answers.unshift({ prompt: ask.prompt.trim(), name: r.route.name.replace(/ \(.*/, ""), ...r.out }); ask.prompt = ""; api("/api/refresh", { agent: r.route.agent }).then(() => load(true), () => {}); }
    } finally { ask.busy = false; draw(); }
  },
  async askOpen() { if (!ask.prompt.trim()) return $("#prompt").focus(); const r = await sendAsk("/api/open"); if (r) { if (r.out.ok) { ask.prompt = ""; draw(); toast(r.out.output); } else await dialog(h`<h2>Run this in a terminal</h2><pre>${r.out.output}</pre>`, [{ label: "Close", value: "", look: "main" }]); } },
  copyAnswer: (d) => copy(ask.answers[d.i].output), copyText: (d) => copy(d.text),
  async refresh() { await api("/api/read", {}); await load(true); },
  retry: () => load(true),
  async project() { const r = await dialog(h`<h2>Add a project</h2><label class="f">Name<input name="name" required maxlength="60" autofocus></label>`, [CANCEL, { label: "Add", value: "yes", look: "main" }]); if (r?.choice === "yes") await save({ projects: { [r.data.get("name").trim()]: { paused: false } } }, "Added"); },
  async unproject(d) { if (await confirmed(`Remove ${d.name}?`, h`<p>Its limit and folder link are removed. Its tasks stay.</p>`, "Remove", "danger")) await save({ projects: { [d.name]: null } }, "Removed"); },
  async link(d) {
    const repo = await pickFolder(d.repo); if (!repo) return;
    if (!await confirmed("Link this folder?", h`<p>${repo}</p><p class="dim">Agent Manager adds a short note to AGENTS.md and CLAUDE.md there, and creates STATUS.md and a PLAN.md it keeps up to date, so agents working in the folder follow the plan.</p>`, "Link it")) return;
    if (await change("/api/link", { project: d.name, repo }, "Linked")) { await loadApp(); draw(); }
  },
  async connect(d) { toast("Connecting…"); await api("/api/connect", { agent: d.agent }); await loadApp(); draw(); toast(`${nameOf(d.agent)} can read your plan in new sessions`); },
  async addAgent() {
    const ready = Object.entries(app.presets).filter(([, p]) => !app.agents.some((a) => a.name === p.name));
    const r = await dialog(h`<h2>Add an agent</h2><p class="dim">Any coding tool, model or paid API you use. It gets its own place in the plan.</p>
      <div class="choices">${ready.map(([k, p]) => h`<button value="${k}">${p.name}</button>`)}<button value="other">Something else</button><button value="shared">Someone shared one with me</button></div>`, [CANCEL]);
    if (!r) return;
    if (r.choice !== "shared") return agentForm(app.presets[r.choice] || {});
    const s = await dialog(h`<h2>Paste what they shared</h2><label class="f">You'll see its commands before anything is added<textarea name="text" rows="8" required></textarea></label>`, [CANCEL, { label: "Look at it", value: "yes", look: "main" }]);
    if (s?.choice === "yes") await agentForm(await api("/api/agent/parse", { text: s.data.get("text") }), null, true);
  },
  async editAgent(d) { const c = app.config.providers[d.agent]; await agentForm({ ...c, name: c.display_name || d.agent }, d.agent); },
  async shareAgent(d) {
    const { text } = await api("/api/agent/share", { id: d.agent });
    const r = await dialog(h`<h2>Share ${nameOf(d.agent)}</h2><p class="dim">Send this to someone who has Agent Manager. They paste it under “Add an agent”. Your usage, budget and tasks aren't in it.</p><pre>${text}</pre>`, [{ label: "Close", value: "", look: "quiet" }, { label: "Copy", value: "yes", look: "main" }]);
    if (r) await copy(text);
  },
  async removeAgent(d) {
    if (!await confirmed(`Remove ${nameOf(d.agent)}?`, h`<p>It gets no more tasks. Tasks that only it could do are open to every agent again. The tool itself isn't touched.</p>`, "Remove", "danger")) return;
    if (await change("/api/agent/remove", { id: d.agent }, "Removed")) { await loadApp(); draw(); }
  },
  async tellAgent(d) {
    const c = app.config.providers[d.agent], own = /^copilot(\s|$)/.test(c.open || "") && `copilot mcp add agent-manager -- ${app.mcp_command}`;
    const r = await dialog(h`<h2>Let ${nameOf(d.agent)} read the plan</h2><p>1. ${own ? "Run this once in a terminal:" : "Paste this into its MCP settings. The exact place differs per tool, so check its help."}</p><pre>${own || app.mcp_config}</pre>
      <p>2. Then tell it: “Use Agent Manager. Your agent name is ${d.agent}.” It can pick up tasks, report them done and say how much it has used.</p>`, [{ label: "Close", value: "", look: "quiet" }, { label: "Copy", value: "yes", look: "main" }]);
    if (r) await copy(own || app.mcp_config);
  },
  async manual(d) {
    const api$ = app.config.providers[d.agent].kind === "api";
    const r = await dialog(h`<h2>How much is used?</h2><p class="dim">Use this when the automatic reading doesn't work. It counts for 24 hours.</p>${api$ ? h`<label class="f">Spent this month in USD<input name="spent_usd" type="number" min="0" step="0.01" required></label>` : h`<div class="pair"><label class="f">Used this week, %<input name="weekly_pct" type="number" min="0" max="100" required></label><label class="f">Week resets<input name="weekly_resets_at" type="datetime-local"></label></div><div class="pair"><label class="f">Used of the 5-hour limit, %<input name="five_hour_pct" type="number" min="0" max="100"></label><label class="f">5-hour limit resets<input name="five_hour_resets_at" type="datetime-local"></label></div>`}`, [CANCEL, { label: "Save", value: "yes", look: "main" }]);
    if (r?.choice === "yes" && await change("/api/manual", { agent: d.agent, ...Object.fromEntries(r.data) }, "Saved")) { await loadApp(); draw(); }
  },
  async unmanual(d) { if (await change("/api/manual", { agent: d.agent, clear: true }, "Cleared")) { await loadApp(); draw(); } },
  async backup() { const r = await api("/api/backup", {}); await loadApp(); draw(); toast(r.name ? "Backed up" : "There's nothing to back up yet"); },
  async restore(d) { if (await confirmed("Go back to this copy?", h`<p>Your tasks, settings and history are replaced with the ones from then. What you have now is backed up first, so you can undo this.</p>`, "Restore")) { await change("/api/restore", { name: d.name }, "Restored"); await loadApp(); draw(); } },
  async step1() { await api("/api/settings", { providers: Object.fromEntries(AGENTS.map((a) => [a, { enabled: Boolean(setupAgents[a]) }])) }); await api("/api/read", {}); setup = 2; draw(); },
  skip() { setup = 3; draw(); },
  async finish() {
    const wanted = { alerts: $("#wantAlerts")?.checked, autostart: $("#wantStart")?.checked, watching: $("#wantWatch")?.checked }, agents = [...document.querySelectorAll("[data-connect]:checked")].map((x) => x.dataset.connect);
    await api("/api/setup", {});
    const failed = [];
    for (const [k, v] of Object.entries(wanted)) if (v) await api("/api/app", { [k]: true }).catch((e) => failed.push(e.message));
    for (const agent of agents) await api("/api/connect", { agent }).catch((e) => failed.push(e.message));
    setup = 0; location.hash = "today"; await load(true); if (failed.length) toast(failed[0]);
  },
};
/** Add or change an agent. After a mistake the form comes back as it was filled in. */
async function agentForm(a, id, shared) {
  let said = "";
  for (;;) {
    const text = (name, label, value, hint, more = "") => h`<label class="f">${label}<input name="${name}" value="${value || ""}" maxlength="500" spellcheck="false" ${new Html(more)}>${hint && h`<span class="hint small">${hint}</span>`}</label>`;
    const r = await dialog(h`<h2>${id ? "Edit " + a.name : shared ? "Add this agent?" : a.name ? "Add " + a.name : "Add an agent"}</h2>${said && h`<p class="bad" role="alert">${said}</p>`}
      ${shared && h`<p class="warn">Agent Manager will run the commands below on this computer. Only add it if you trust who sent it.</p>`}
      ${text("name", "Name", a.name, "", "required")}
      <label class="f">How do you pay for it?<select name="kind">${[["subscription", "Subscription with a limit that resets"], ["api", "Pay for what I use"], ["local", "Nothing, it runs on this computer"]].map(([k, l]) => h`<option value="${k}" ${k === (a.kind || "subscription") ? new Html("selected") : ""}>${l}</option>`)}</select></label>
      <label class="f" data-only="api">Monthly budget in USD<input name="monthly_budget_usd" type="number" min="1" step="any" value="${a.monthly_budget_usd ?? ""}"></label>
      ${text("open", "Command that starts it", a.open, "Leave empty for a website or app you open yourself. {model}, {prompt} and {folder} are filled in for you.")}
      <div class="f"><span class="dim small">Its model names. Fill in only the kinds of work it is good enough for; all empty means any work.</span><div class="pair">${Object.entries(TIERS).map(([k, l]) => text("model_" + k, l, a.models?.[k]))}</div></div>
      <details ${a.ask || a.usage ? new Html("open") : ""}><summary>More: quick questions and automatic usage</summary><div style="display:grid;gap:15px;margin-top:12px">
        ${text("ask", "Command that answers one question", a.ask, "Must not change files. The question is typed in, or goes where {prompt} is.")}
        ${text("usage", "Command that prints its usage", a.usage, "Runs every 10 minutes. The format is in the guide.")}
        <p class="small"><a href="https://github.com/Harsh-Yadav-664/Agent-Manager/blob/main/docs/ADD_AN_AGENT.md" target="_blank" rel="noopener">Guide for connecting a tool</a></p></div></details>`,
      [CANCEL, { label: id ? "Save" : "Add", value: "yes", look: "main" }], (form) => {
        const show = () => form.querySelectorAll("[data-only]").forEach((el) => { el.hidden = el.dataset.only !== form.elements.kind.value; });
        form.elements.kind.addEventListener("change", show); show();
      });
    if (r?.choice !== "yes") return;
    const f = Object.fromEntries(r.data);
    a = { name: f.name, kind: f.kind, open: f.open, ask: f.ask, usage: f.usage, models: Object.fromEntries(Object.keys(TIERS).map((k) => [k, f["model_" + k]])) };
    if (f.kind === "api" && f.monthly_budget_usd) a.monthly_budget_usd = Number(f.monthly_budget_usd);
    try { await api("/api/agent/save", { id: id || undefined, agent: a }); } catch (e) { said = e.message[0].toUpperCase() + e.message.slice(1) + "."; continue; }
    await load(true); await loadApp(); draw(); toast(id ? "Saved" : `${a.name} is in your plan`);
    return;
  }
}
async function copy(text) { try { await navigator.clipboard.writeText(text); toast("Copied"); } catch { toast("Couldn't copy. Select the text instead."); } }
async function save(body, said = "Saved") { const ok = await change("/api/settings", body); await loadApp(); draw(); if (ok) toast(said); }

const changes = {
  week: (d, v) => save({ week: { [d.key]: v } }), alerts: (d, v) => v && save({ alerts: { [d.key]: v } }),
  provider: (d, v) => save({ providers: { [d.name]: { [d.key]: v } } }),
  model: (d, v) => save({ providers: { [d.name]: { models: { ...app.config.providers[d.name].models, [d.key]: v } } } }),
  project: (d, v, el) => save({ projects: { [d.name]: { [d.key]: d.key === "priority_boost" ? Number(v) : d.key === "preferred_agents" ? [...el.closest(".checks").querySelectorAll(":checked")].map((x) => x.value) : v } } }),
  async app(d, v) { try { await api("/api/app", { [d.key]: v }); toast(v ? "Turned on" : "Turned off"); } catch (e) { toast(e.message); } await loadApp(); draw(); },
  askAgent: (d, v) => { ask.agent = v; }, setupAgent: (d, v, el) => { setupAgents[el.name] = v; },
};
function closeMenus(except) {
  let closed = false;
  document.querySelectorAll(".menu > div:not([hidden])").forEach((m) => { if (m !== except) { m.hidden = true; m.previousElementSibling.setAttribute("aria-expanded", "false"); closed = true; } });
  if (closed && waiting && !except) draw();
}
document.addEventListener("click", async (e) => {
  const b = e.target.closest("[data-do]");
  if (b?.dataset.do === "menu") { const m = b.nextElementSibling; closeMenus(m); m.hidden = !m.hidden; b.setAttribute("aria-expanded", String(!m.hidden)); return; }
  const data = b && { ...b.dataset };
  closeMenus();
  if (!b || b.disabled) return;
  b.disabled = true;
  try { await actions[data.do](data); } catch (err) { toast(err.message); } finally { b.disabled = false; }
});
document.addEventListener("change", (e) => {
  const el = e.target, kind = el.dataset?.change; if (!kind) return;
  if (!el.checkValidity()) { toast(el.validationMessage); el.blur(); return draw(); }
  const v = el.type === "checkbox" ? el.checked : el.type === "number" ? (el.value === "" ? null : Number(el.value)) : el.value;
  el.blur(); changes[kind](el.dataset, v, el);
});
document.addEventListener("submit", async (e) => {
  if (e.target.dataset.submit !== "step2") return;
  e.preventDefault(); const f = Object.fromEntries(new FormData(e.target)); document.activeElement?.blur();
  try { await api("/api/task/add", f); setup = 3; draw(); } catch (err) { toast(err.message); }
});
document.addEventListener("input", (e) => { if (e.target.id === "prompt") ask.prompt = e.target.value; });
document.addEventListener("focusout", () => setTimeout(() => waiting && draw()));
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") closeMenus();
  if (e.key === "Enter" && (e.ctrlKey || e.metaKey) && e.target.id === "prompt") actions.ask().catch((err) => toast(err.message));
  const typing = e.target.matches?.("input, textarea, select") || $("#dialog").open || setup;
  if (typing || e.ctrlKey || e.metaKey || e.altKey) return;
  if (e.key === "n") { e.preventDefault(); taskForm(); }
  if (e.key === "/") { e.preventDefault(); location.hash = "ask"; setTimeout(() => $("#prompt")?.focus()); }
});
document.addEventListener("visibilitychange", () => { if (!document.hidden && state) load(); });
window.addEventListener("hashchange", go);

(async () => {
  await load(true);
  if (state.error || state.ready) return go();
  try { await loadApp(); setupAgents = Object.fromEntries(app.agents.map((a) => [a.agent, a.installed])); setup = 1; draw(); } catch (e) { toast(e.message); }
})();

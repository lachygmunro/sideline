const $ = (s, el = document) => el.querySelector(s);
const view = $("#view");
let tab = "upcoming";
let cats = [];

document.querySelectorAll("nav button").forEach((b) => {
  b.onclick = () => {
    document.querySelectorAll("nav button").forEach((x) => x.classList.remove("on"));
    b.classList.add("on");
    tab = b.dataset.tab;
    render();
  };
});

const loginEl = $("#login");
const loginForm = $("#login-form");
const loginErr = $("#login-err");
let loginWait = null;

function authHeader() {
  const raw = sessionStorage.getItem("sideline_auth");
  return raw ? { Authorization: "Basic " + raw } : {};
}

function askLogin() {
  loginErr.textContent = sessionStorage.getItem("sideline_auth")
    ? "Wrong username or password."
    : "";
  loginEl.hidden = false;
  loginForm.user.focus();
  return new Promise((resolve) => {
    loginWait = resolve;
  });
}

loginForm.addEventListener("submit", (e) => {
  e.preventDefault();
  const u = loginForm.user.value.trim();
  const p = loginForm.pass.value;
  sessionStorage.setItem("sideline_auth", btoa(`${u}:${p}`));
  loginEl.hidden = true;
  if (loginWait) loginWait();
  loginWait = null;
});

async function api(path, opt = {}) {
  for (let i = 0; i < 3; i++) {
    const headers = { ...(opt.headers || {}), ...authHeader() };
    const r = await fetch(path, { ...opt, headers });
    if (r.status === 401) {
      await askLogin();
      continue;
    }
    if (!r.ok) {
      const text = await r.text();
      let msg = text;
      try {
        const j = JSON.parse(text);
        msg = j.detail || j.error || text;
      } catch {}
      throw new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
    }
    return r.json();
  }
  throw new Error("Sign-in failed — check AUTH_USER / AUTH_PASS in .env");
}

function when(ts) {
  if (!ts) return "";
  return new Date(ts * 1000).toLocaleString();
}

function badge(st) {
  const cls = st === "done" ? "ok" : st === "recording" || st === "pending" ? "busy" : "err";
  return `<span class="tag ${cls}">${st || "—"}</span>`;
}

async function render() {
  try {
    if (tab === "upcoming") return drawUpcoming(await api("/api/upcoming"));
    if (tab === "follows") return drawFollows(await api("/api/follows"));
    if (tab === "recordings") return drawRecs(await api("/api/recordings"));
    if (tab === "settings") return drawSettings(await api("/api/settings"));
    if (tab === "logs") return drawLogs(await api("/api/logs"));
  } catch (e) {
    view.innerHTML = `<p class="err">${e.message}</p>`;
  }
}

function drawUpcoming(rows) {
  const empty = !rows.length
    ? `<p class="empty muted">No games in the calendar yet. Click <b>Refresh calendar</b>.
       If it stays empty, open <b>Logs</b> — TheSportsDB key <code>3</code> is dead; use <code>123</code> or your premium key in <code>.env</code>.</p>`
    : `<table><thead><tr><th>When</th><th>Event</th><th>Status</th><th>Channel</th></tr></thead>
    <tbody>${rows.map((r) => `<tr>
      <td>${when(r.start_utc)}</td>
      <td>${r.title}<div class="muted">${r.sport.toUpperCase()}</div></td>
      <td>${badge(r.status)}</td>
      <td>${r.channel_name || r.error || ""}</td>
    </tr>`).join("")}</tbody></table>`;
  view.innerHTML = `<div class="row"><h2>Upcoming</h2>
    <button class="primary" id="refresh">Refresh calendar</button></div>
    <p id="calmsg" class="muted"></p>${empty}`;
  $("#refresh").onclick = async () => {
    $("#calmsg").textContent = "Refreshing…";
    try {
      const r = await api("/api/calendar/refresh", { method: "POST" });
      if (r.error) $("#calmsg").textContent = r.error;
    } catch (e) {
      $("#calmsg").textContent = e.message;
      return;
    }
    render();
  };
}

function drawRecs(rows) {
  view.innerHTML = `<h2>Recordings</h2>
    <table><thead><tr><th>When</th><th>Title</th><th>Status</th><th>File</th></tr></thead>
    <tbody>${rows.map((r) => `<tr>
      <td>${when(r.start_utc)}</td><td>${r.title}</td><td>${badge(r.status)}</td>
      <td class="muted">${r.path || r.error || ""}</td>
    </tr>`).join("")}</tbody></table>`;
}

function drawLogs(rows) {
  view.innerHTML = `<h2>Logs</h2>` + rows.map((r) =>
    `<div class="card"><span class="muted">${when(r.ts)}</span> <b>${r.level}</b> ${r.msg}</div>`
  ).join("");
}

function drawSettings(s) {
  view.innerHTML = `<h2>Settings</h2>
    <p class="muted">Edit <code>.env</code> then restart the container. Values below are read-only.</p>
    <div class="card">
      <p><b>Xtream</b> ${s.xtream_base_url || "(not set)"} · user ${s.xtream_username || "—"}
        · password ${s.has_password ? "set" : "missing"} · ext .${s.xtream_stream_ext}</p>
      <p><b>TheSportsDB</b> ${s.tsdb_api_key_set ? "API key set" : "missing TSDB_API_KEY"}</p>
      <p><b>NBA pad</b> ${s.nba_pre_min}/${s.nba_post_min} min · duration ${s.nba_duration_min} min</p>
      <p><b>UFC pad</b> ${s.ufc_pre_min}/${s.ufc_post_min} min · duration ${s.ufc_duration_min} min (prelims + main)</p>
      <p><b>TZ</b> ${s.tz} · <b>media</b> ${s.media_dir}</p>
      <p id="ping"></p>
      <button class="primary" id="pingBtn">Ping Xtream</button>
    </div>`;
  $("#pingBtn").onclick = async () => {
    try {
      const r = await api("/api/xtream/ping");
      $("#ping").innerHTML = `<span class="ok">ok · ${r.status || ""} exp ${r.exp || ""}</span>`;
    } catch (e) {
      $("#ping").innerHTML = `<span class="err">${e.message}</span>`;
    }
  };
}

async function drawFollows(follows) {
  if (!cats.length) {
    try { cats = await api("/api/xtream/categories"); } catch { cats = []; }
  }
  view.innerHTML = `<h2>Follows</h2>
    ${follows.map((f) => followCard(f)).join("")}
    <div class="card">
      <h3>Add follow</h3>
      <div class="row">
        <label class="field">Sport
          <select id="nsport"><option value="nba">NBA</option><option value="ufc">UFC</option></select>
        </label>
        <label class="field">Name
          <input id="nname" placeholder="Boston Celtics" />
        </label>
        <button class="primary" id="add">Add</button>
      </div>
    </div>`;
  $("#add").onclick = async () => {
    await api("/api/follows", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ sport: $("#nsport").value, team_name: $("#nname").value || "UFC", preferred: [], fallback_groups: [] }),
    });
    render();
  };
  follows.forEach((f) => wireFollow(f));
}

function followCard(f) {
  const pref = (f.preferred || []).map((p) => `${p.name || p.stream_id}`).join(", ") || "(none)";
  const groups = (f.fallback_groups || []).join(", ") || "(none)";
  const opts = cats.map((c) => `<option value="${c.id}">${c.name}</option>`).join("");
  return `<div class="card" data-id="${f.id}">
    <div class="row"><b>${f.team_name}</b> <span class="tag">${f.sport}</span>
      <button data-del="${f.id}">Remove</button></div>
    <p class="muted">Preferred: ${pref}</p>
    <p class="muted">Fallback groups: ${groups}</p>
    <div class="row">
      <label class="field">Fallback group
        <select class="gadd">${opts}</select>
      </label>
      <button class="addg">Add group</button>
    </div>
    <div class="row">
      <label class="field">Load streams from group
        <select class="gload">${opts}</select>
      </label>
      <button class="load">Load</button>
    </div>
    <div class="list streams"></div>
  </div>`;
}

function wireFollow(f) {
  const card = $(`.card[data-id="${f.id}"]`);
  $("[data-del]", card).onclick = async () => {
    await api(`/api/follows/${f.id}`, { method: "DELETE" });
    render();
  };
  $(".addg", card).onclick = async () => {
    const gid = $(".gadd", card).value;
    const next = [...new Set([...(f.fallback_groups || []), gid])];
    await saveFollow(f, f.preferred, next);
  };
  $(".load", card).onclick = async () => {
    const gid = $(".gload", card).value;
    const streams = await api(`/api/xtream/categories/${gid}/streams`);
    const box = $(".streams", card);
    box.innerHTML = streams.map((s) =>
      `<div data-sid="${s.stream_id}">${s.name} <span class="muted">${s.stream_id}</span></div>`
    ).join("");
    box.querySelectorAll("div").forEach((el) => {
      el.onclick = async () => {
        const preferred = [...(f.preferred || []), { stream_id: Number(el.dataset.sid), name: el.textContent.trim() }];
        await saveFollow(f, preferred, f.fallback_groups || []);
      };
    });
  };
}

async function saveFollow(f, preferred, fallback_groups) {
  await api(`/api/follows/${f.id}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      sport: f.sport,
      team_name: f.team_name,
      team_id: f.team_id,
      preferred,
      fallback_groups,
    }),
  });
  render();
}

render();
setInterval(() => { if (tab === "upcoming" || tab === "logs") render(); }, 20000);

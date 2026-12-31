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

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function when(ts) {
  if (!ts) return "";
  return new Date(ts * 1000).toLocaleString();
}

function badge(st) {
  const cls = st === "done" ? "ok" : st === "recording" || st === "queued" || st === "pending" ? "busy" : st === "stopped" ? "busy" : "err";
  return `<span class="tag ${cls}">${st || "—"}</span>`;
}

async function stopJob(jobId, btn) {
  if (!jobId) return;
  if (btn) btn.disabled = true;
  try {
    await api(`/api/recordings/${jobId}/stop`, { method: "POST" });
    render();
  } catch (e) {
    if (btn) btn.disabled = false;
    alert(e.message);
  }
}

async function render() {
  try {
    if (tab === "upcoming") return drawUpcoming(await api("/api/upcoming"));
    if (tab === "follows") return drawFollows(await api("/api/follows"));
    if (tab === "guide") {
      const [cats, follows] = await Promise.all([
        api("/api/xtream/categories"),
        api("/api/follows").catch(() => []),
      ]);
      return drawGuide(cats, follows);
    }
    if (tab === "recordings") {
      const [rows, s, cats] = await Promise.all([
        api("/api/recordings"),
        api("/api/settings"),
        api("/api/xtream/categories").catch(() => []),
      ]);
      return drawRecs(rows, s, cats);
    }
    if (tab === "settings") return drawSettings(await api("/api/settings"));
    if (tab === "logs") return drawLogs(await api("/api/logs"));
  } catch (e) {
    view.innerHTML = `<p class="err">${e.message}</p>`;
  }
}

function dayLabel(ts) {
  const d = new Date(ts * 1000);
  const today = new Date();
  const a = new Date(today.getFullYear(), today.getMonth(), today.getDate());
  const b = new Date(d.getFullYear(), d.getMonth(), d.getDate());
  const days = Math.round((b - a) / 86400000);
  const pretty = d.toLocaleDateString(undefined, { weekday: "long", day: "numeric", month: "short" });
  if (days === 0) return "Today";
  if (days === 1) return "Tomorrow";
  return pretty;
}

function intent(r) {
  if (r.status === "recording") return { cls: "busy", text: "Recording now" };
  if (r.status === "queued") return { cls: "busy", text: "Starting…" };
  if (r.channel_name) return { cls: "ok", text: `Will try ${r.channel_name} first` };
  return { cls: "ok", text: "Best match in your channel groups" };
}

function drawUpcoming(rows) {
  const twoWeeks = Date.now() / 1000 + 14 * 86400;
  const soon = rows.filter((r) => r.start_utc <= twoWeeks);
  const later = rows.filter((r) => r.start_utc > twoWeeks);
  const body = !rows.length
    ? `<p class="empty muted">Nothing left to record for the teams you follow. Finished games are on <b>Recordings</b>.
       The free TheSportsDB key only returns a few next events — a premium key in Settings fills the season.</p>`
    : `${section("Upcoming - Next 2 weeks", soon)}${section("Upcoming - Later", later)}`;
  view.innerHTML = `<div class="page-head"><h2>Upcoming</h2>
    <button class="primary" id="refresh">Refresh</button></div>
    <p class="muted page-lead">Record queue, soonest first. <b>Match preview</b> ranks name + EPG in your channel groups without opening a live stream.</p>
    <p id="calmsg" class="muted"></p>${body}`;
  view.querySelectorAll(".stop").forEach((btn) => {
    btn.onclick = () => stopJob(btn.dataset.job, btn);
  });
  view.querySelectorAll(".preview").forEach((btn) => {
    btn.onclick = async () => {
      const card = btn.closest(".event");
      const out = card.querySelector(".preview-out");
      out.textContent = "Scoring names and EPG…";
      btn.disabled = true;
      try {
        const r = await api(`/api/upcoming/${encodeURIComponent(card.dataset.eid)}/match`);
        if (!r.candidates.length) {
          const when = r.start_utc ? new Date(r.start_utc * 1000).toLocaleString() : "tip-off";
          out.textContent = !r.groups
            ? "Add channel groups on Follows first. Matching only looks in those groups."
            : `No name/EPG match for ${when}. Preview looks at the guide at tip-off, not what's on now — many panels only list the next few hours, so try again closer to the game or check Guide on a likely NBA channel.`;
          return;
        }
        out.innerHTML = r.candidates.map((c) =>
          `<div><span class="tag ${c.kind === "preferred" ? "ok" : "busy"}">${c.kind}</span> ${esc(c.name)} <span class="muted">${esc(c.why)}</span></div>`
        ).join("");
      } catch (e) {
        out.textContent = e.message;
      } finally {
        btn.disabled = false;
      }
    };
  });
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

function section(title, rows) {
  if (!rows.length) return "";
  let last = "";
  const parts = [`<h3 class="section-title">${esc(title)}</h3>`];
  for (const r of rows) {
    const day = dayLabel(r.start_utc);
    if (day !== last) {
      parts.push(`<div class="day">${esc(day)}</div>`);
      last = day;
    }
    const st = intent(r);
    const t = new Date(r.start_utc * 1000).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
    const live = r.status === "recording" || r.status === "queued";
    const stopBtn = live && r.job_id
      ? `<button type="button" class="ghost danger stop" data-job="${esc(r.job_id)}">Stop</button>`
      : "";
    parts.push(`<div class="card event" data-eid="${esc(r.id)}">
      <div class="when">${esc(t)}</div>
      <div class="title"><b>${esc(r.title)}</b>
        <div class="hint"><span class="tag ${esc(r.sport)}">${esc(r.sport)}</span>
        <span class="muted">${esc(st.text)}</span></div></div>
      <div class="meta">${badge(r.status === "pending" ? "queued" : r.status)}
        ${stopBtn}
        <button type="button" class="ghost preview">Match preview</button></div>
      <div class="preview-out muted"></div>
    </div>`);
  }
  return parts.join("");
}

function drawRecs(rows, s = {}, cats = []) {
  const where = `<p class="muted page-lead">Saved to <code>D:\\Media\\Sports</code> (container <code>${esc(s.media_dir || "/media")}</code>).
    Example: <code>NBA\\Season 2026\\2026-12-21 Boston Celtics vs Detroit Pistons\\Boston Celtics vs Detroit Pistons.ts</code>
    (MPEG-TS — play in VLC; the name is the programme, extension is <code>.ts</code> not <code>.tst</code>.)</p>`;
  const nflGroup = cats.find((c) => /sports\s*\|\s*nfl/i.test(c.name))
    || cats.find((c) => /nfl/i.test(c.name) && /sport/i.test(c.name))
    || cats.find((c) => /nfl/i.test(c.name));
  const gopts = cats.map((c) =>
    `<option value="${esc(c.id)}" ${nflGroup && c.id === nflGroup.id ? "selected" : ""}>${esc(c.name)}</option>`
  ).join("");
  const test = `<div class="card">
    <h3>Test capture</h3>
    <p class="muted">Uses the same pipe as a scheduled game. Default is 5 minutes on NFL Network so you can confirm a file lands without holding the slot.</p>
    <div class="row">
      <label class="field">Group
        <select id="tgroup">${gopts || "<option value=''>Load Xtream in Settings first</option>"}</select>
      </label>
      <label class="field">Channel
        <select id="tchan"><option value="">List channels…</option></select>
      </label>
      <label class="field">Minutes
        <input id="tmins" type="number" min="1" max="20" value="5" />
      </label>
    </div>
    <label class="field">Title
      <input id="ttitle" value="Buffalo Bills at Green Bay Packers" />
    </label>
    <div class="row">
      <button class="primary" type="button" id="tgo">Record now</button>
      <button type="button" id="tload">List channels</button>
    </div>
    <p id="tmsg" class="muted"></p>
  </div>`;
  const body = !rows.length
    ? `<p class="empty muted">Nothing captured yet. This list fills when a job is recording or finished — Upcoming is the queue, not the library.</p>`
    : `<table><thead><tr><th>When</th><th>Title</th><th>Status</th><th>File</th><th></th></tr></thead>
    <tbody>${rows.map((r) => {
      const live = r.status === "recording" || r.status === "queued";
      const stop = live ? `<button type="button" class="ghost danger stop" data-job="${r.id}">Stop</button>` : "";
      return `<tr>
      <td>${when(r.start_utc)}</td><td>${esc(r.title)}</td><td>${badge(r.status)}</td>
      <td class="muted">${esc(r.path || r.error || "")}</td>
      <td>${stop}</td>
    </tr>`;
    }).join("")}</tbody></table>`;
  view.innerHTML = `<div class="page-head"><h2>Recordings</h2></div>${where}${test}${body}`;
  view.querySelectorAll(".stop").forEach((btn) => {
    btn.onclick = () => stopJob(btn.dataset.job, btn);
  });
  const pickNflNet = (streams) => {
    const box = $("#tchan");
    box.innerHTML = streams.map((x) =>
      `<option value="${x.stream_id}">${esc(x.name)}</option>`
    ).join("") || `<option value="">No channels</option>`;
    const hit = streams.find((x) => /^nfl network$/i.test(x.name || ""))
      || streams.find((x) => /nfl network/i.test(x.name || ""));
    if (hit) box.value = String(hit.stream_id);
  };
  const loadChans = async () => {
    const gid = $("#tgroup").value;
    if (!gid) return;
    $("#tmsg").textContent = "Loading channels…";
    try {
      pickNflNet(await api(`/api/xtream/categories/${encodeURIComponent(gid)}/streams`));
      $("#tmsg").textContent = "";
    } catch (e) {
      $("#tmsg").innerHTML = `<span class="err">${esc(e.message)}</span>`;
    }
  };
  $("#tload").onclick = loadChans;
  $("#tgroup").onchange = loadChans;
  if ($("#tgroup").value) loadChans();
  $("#tgo").onclick = async () => {
    const sid = Number($("#tchan").value);
    const name = $("#tchan").selectedOptions[0]?.textContent || "NFL Network";
    $("#tmsg").textContent = "Starting…";
    try {
      const r = await api("/api/record-now", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          title: $("#ttitle").value,
          duration_min: Number($("#tmins").value) || 5,
          sport: sportFromGroup($("#tgroup").selectedOptions[0]?.textContent || ""),
          stream_id: sid || null,
          category_id: $("#tgroup").value || null,
          group_name: $("#tgroup").selectedOptions[0]?.textContent || "",
          channel_name: name,
        }),
      });
      $("#tmsg").innerHTML = `<span class="ok">Recording ${esc(r.channel_name)} for ${r.minutes} min → ${esc(r.path)}</span>`;
      setTimeout(render, 2500);
    } catch (e) {
      $("#tmsg").innerHTML = `<span class="err">${esc(e.message)}</span>`;
    }
  };
}

function clock(ts) {
  if (!ts) return "";
  return new Date(ts * 1000).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
}

function sportFromGroup(name) {
  const n = (name || "").toLowerCase();
  if (/ufc|mma/.test(n)) return "ufc";
  if (/nba|basket/.test(n)) return "nba";
  if (/nfl/.test(n)) return "nfl";
  return "test";
}

function drawGuide(cats, follows) {
  const followGids = [...new Set((follows || []).flatMap((f) => f.fallback_groups || []).map(String))];
  const followOpts = followGids
    .map((id) => cats.find((c) => String(c.id) === id))
    .filter(Boolean)
    .map((c) => `<option value="${esc(c.id)}">${esc(c.name)}</option>`)
    .join("");
  const allOpts = cats.map((c) => `<option value="${esc(c.id)}">${esc(c.name)}</option>`).join("");
  const pref = followGids[0] || (cats[0] && cats[0].id) || "";
  view.innerHTML = `<div class="page-head"><h2>Guide</h2></div>
    <p class="muted page-lead">Pick a group, then a channel. EPG only — it does not open a live stream. Test record is 1 minute; Stop if it isn't writing.</p>
    <div class="card">
      <div class="row">
        <label class="field">Group
          <select id="ggroup">
            ${followOpts ? `<optgroup label="Your follow groups">${followOpts}</optgroup>` : ""}
            <optgroup label="All groups">${allOpts || "<option value=''>Save Xtream in Settings first</option>"}</optgroup>
          </select>
        </label>
        <label class="field">Channel
          <select id="gchan"><option value="">Choose a group first</option></select>
        </label>
      </div>
      <p id="gmsg" class="muted"></p>
      <div id="gepg"></div>
    </div>`;
  if (pref) $("#ggroup").value = pref;

  const groupName = () => $("#ggroup").selectedOptions[0]?.textContent || "";

  const showEpg = (data, chName) => {
    const nowt = (data.now && data.now.title) || "Nothing listed now";
    const until = data.now ? ` until ${clock(data.now.stop)}` : "";
    const nxt = data.next
      ? `${esc(data.next.title)} <span class="muted">${clock(data.next.start)}</span>`
      : "—";
    const rest = (data.listings || [])
      .filter((x) => !data.now || x.start !== data.now.start)
      .map((x) => `<div>${esc(clock(x.start))}–${esc(clock(x.stop))} · ${esc(x.title)}</div>`)
      .join("");
    $("#gepg").innerHTML = `
      <h3>Now on ${esc(chName)}</h3>
      <p><b>${esc(nowt)}</b><span class="muted">${esc(until)}</span></p>
      <p class="muted">Next: ${nxt}</p>
      ${rest ? `<h3>Also listed</h3>${rest}` : ""}
      <div class="row" style="margin-top:12px">
        <button class="primary" type="button" id="gtest">Test 1 min</button>
      </div>`;
    $("#gtest").onclick = () => testFromGuide({
      stream_id: data.stream_id,
      name: chName,
      title: (data.now && data.now.title) || chName,
      groupName: groupName(),
    });
  };

  const loadChannels = async () => {
    const gid = $("#ggroup").value;
    const box = $("#gchan");
    $("#gepg").innerHTML = "";
    if (!gid) {
      box.innerHTML = `<option value="">Choose a group first</option>`;
      return;
    }
    box.innerHTML = `<option value="">Loading…</option>`;
    $("#gmsg").textContent = "Loading channels…";
    try {
      const streams = await api(`/api/xtream/categories/${encodeURIComponent(gid)}/streams`);
      box.innerHTML = `<option value="">Select a channel</option>` + streams.map((s) =>
        `<option value="${s.stream_id}">${esc(s.name)}</option>`
      ).join("");
      $("#gmsg").textContent = `${streams.length} channels`;
    } catch (e) {
      box.innerHTML = `<option value="">Failed to load</option>`;
      $("#gmsg").innerHTML = `<span class="err">${esc(e.message)}</span>`;
    }
  };

  const loadEpg = async () => {
    const sid = $("#gchan").value;
    const chName = $("#gchan").selectedOptions[0]?.textContent || "";
    $("#gepg").innerHTML = "";
    if (!sid) return;
    $("#gmsg").textContent = "Loading EPG…";
    try {
      const data = await api(`/api/guide?stream_id=${encodeURIComponent(sid)}`);
      $("#gmsg").textContent = "";
      showEpg(data, chName);
    } catch (e) {
      $("#gmsg").innerHTML = `<span class="err">${esc(e.message)}</span>`;
    }
  };

  $("#ggroup").onchange = loadChannels;
  $("#gchan").onchange = loadEpg;
  if ($("#ggroup").value) loadChannels();
}

async function testFromGuide({ stream_id, name, title, groupName }) {
  const btn = $("#gtest");
  if (btn) btn.disabled = true;
  $("#gmsg").textContent = `Starting 1 min on ${name}…`;
  try {
    const r = await api("/api/record-now", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        title,
        duration_min: 1,
        sport: sportFromGroup(groupName),
        stream_id,
        channel_name: name,
        group_name: groupName,
      }),
    });
    $("#gmsg").innerHTML = `<span class="ok">Recording ${esc(r.channel_name)} for ${r.minutes} min. Watch Logs / Recordings — Stop if it isn't writing.</span>`;
  } catch (e) {
    $("#gmsg").innerHTML = `<span class="err">${esc(e.message)}</span>`;
    if (btn) btn.disabled = false;
  }
}

function drawLogs(rows) {
  view.innerHTML = `<div class="page-head"><h2>Logs</h2></div>` + rows.map((r) =>
    `<div class="card"><span class="muted">${when(r.ts)}</span> <b>${r.level}</b> ${r.msg}</div>`
  ).join("");
}

function drawSettings(s) {
  view.innerHTML = `<div class="page-head"><h2>Settings</h2></div>
    <form id="sform" class="card">
      <h3>Xtream</h3>
      <div class="row">
        <label class="field">Panel URL
          <input name="xtream_base_url" value="${esc(s.xtream_base_url)}" placeholder="http://host:port" />
        </label>
        <label class="field">Username
          <input name="xtream_username" value="${esc(s.xtream_username)}" autocomplete="off" />
        </label>
        <label class="field">Password
          <input name="xtream_password" type="password" placeholder="${s.has_password ? "unchanged" : "required"}" autocomplete="new-password" />
        </label>
        <label class="field">Stream ext (blank = auto)
          <input name="xtream_stream_ext" value="${esc(s.xtream_stream_ext || "")}" placeholder="auto — tries ts, then m3u8" />
        </label>
      </div>
      <h3>TheSportsDB</h3>
      <label class="field">API key
        <input name="tsdb_api_key" placeholder="${s.tsdb_api_key_set ? "unchanged" : "123"}" />
      </label>
      <h3>Pads (minutes)</h3>
      <div class="row">
        <label class="field">NBA pre <input type="number" name="nba_pre_min" value="${s.nba_pre_min}" /></label>
        <label class="field">NBA post <input type="number" name="nba_post_min" value="${s.nba_post_min}" /></label>
        <label class="field">NBA length <input type="number" name="nba_duration_min" value="${s.nba_duration_min}" /></label>
      </div>
      <div class="row">
        <label class="field">UFC pre <input type="number" name="ufc_pre_min" value="${s.ufc_pre_min}" /></label>
        <label class="field">UFC post <input type="number" name="ufc_post_min" value="${s.ufc_post_min}" /></label>
        <label class="field">UFC length <input type="number" name="ufc_duration_min" value="${s.ufc_duration_min}" /></label>
      </div>
      <label class="field">Timezone
        <input name="tz" value="${esc(s.tz)}" />
      </label>
      <h3>Smart auto-stop</h3>
      <p class="muted">Near the end, Sideline checks TheSportsDB. If the game is still live it adds 15 minutes (overtime). It does not cut shorter than NBA/UFC length unless you opt in.</p>
      <label class="field"><span><input type="checkbox" id="auto_stop_enabled" ${s.auto_stop_enabled ? "checked" : ""} /> Extend while still in play</span></label>
      <label class="field"><span><input type="checkbox" id="auto_stop_early" ${s.auto_stop_early ? "checked" : ""} /> Stop early on a confirmed final</span></label>
      <label class="field">Max extra minutes
        <input type="number" name="auto_stop_cap_min" value="${s.auto_stop_cap_min}" />
      </label>
      <h3>Channel failover</h3>
      <p class="muted">Rank name + EPG matches in your channel groups. Two failed opens and we move to the next match — we do not keep retrying a dead stream.</p>
      <label class="field"><span><input type="checkbox" id="channel_failover" ${s.channel_failover ? "checked" : ""} /> Try next ranked channel if the first has no video</span></label>
      <label class="field">Max channels to try
        <input type="number" name="max_channel_tries" min="1" max="8" value="${s.max_channel_tries}" />
      </label>
      <p class="muted">Media path ${esc(s.media_dir)} (Docker volume). Web login stays in <code>.env</code>.</p>
      <p id="smsg"></p>
      <div class="row">
        <button class="primary" type="submit">Save</button>
        <button type="button" id="pingBtn">Ping Xtream</button>
      </div>
    </form>`;
  $("#sform").onsubmit = async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    const body = {};
    for (const [k, v] of fd.entries()) {
      if (v === "" && (k === "xtream_password" || k === "tsdb_api_key")) continue;
      body[k] = k.endsWith("_min") ? Number(v) : v;
    }
    body.auto_stop_enabled = $("#auto_stop_enabled").checked ? 1 : 0;
    body.auto_stop_early = $("#auto_stop_early").checked ? 1 : 0;
    body.channel_failover = $("#channel_failover").checked ? 1 : 0;
    body.max_channel_tries = Number($("[name=max_channel_tries]").value);
    try {
      await api("/api/settings", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
      cats = [];
      $("#smsg").innerHTML = `<span class="ok">Saved</span>`;
    } catch (err) {
      $("#smsg").innerHTML = `<span class="err">${err.message}</span>`;
    }
  };
  $("#pingBtn").onclick = async () => {
    try {
      const r = await api("/api/xtream/ping");
      const fmt = Array.isArray(r.allowed_output_formats) && r.allowed_output_formats.length
        ? r.allowed_output_formats.join(", ")
        : "none listed (auto: ts then m3u8)";
      $("#smsg").innerHTML = `<span class="ok">Xtream ok · ${esc(r.status || "")} exp ${esc(r.exp || "")} · formats ${esc(fmt)}</span>`;
    } catch (err) {
      $("#smsg").innerHTML = `<span class="err">${err.message}</span>`;
    }
  };
}

function catName(id) {
  return (cats.find((c) => String(c.id) === String(id)) || {}).name || id;
}

function groupOpts(sport) {
  const n = sport === "ufc" ? /ufc|mma|ppv|fight/i : /nba|basket|sport/i;
  const hit = [];
  const rest = [];
  for (const c of cats) (n.test(c.name) ? hit : rest).push(c);
  return [...hit, ...rest].map((c) => `<option value="${c.id}">${esc(c.name)}</option>`).join("");
}

async function drawFollows(follows) {
  if (!cats.length) {
    try { cats = await api("/api/xtream/categories"); } catch { cats = []; }
  }
  const catWarn = cats.length
    ? ""
    : `<p class="err">No Xtream groups yet — save the panel URL in Settings, ping it, then come back.</p>`;
  view.innerHTML = `<div class="page-head"><h2>Follows</h2></div>${catWarn}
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
  const pref = f.preferred || [];
  const groups = f.fallback_groups || [];
  const opts = groupOpts(f.sport);
  const prefHtml = pref.length
    ? pref.map((p, i) => `<span class="chip">
        ${esc(p.name || p.stream_id)}
        <button type="button" data-rm="${i}">×</button>
      </span>`).join("")
    : `<span class="muted">Optional. If a boosted channel also matches name/EPG, it wins ties.</span>`;
  const gHtml = groups.length
    ? groups.map((gid) => `<span class="chip">${esc(catName(gid))}
        <button type="button" data-rmg="${esc(gid)}">×</button></span>`).join("")
    : `<span class="muted">Add every group that might carry this team (e.g. Sports | NBA and League Pass). Sideline ranks matches in all of them.</span>`;
  return `<div class="card" data-id="${f.id}">
    <div class="row"><b>${esc(f.team_name)}</b> <span class="tag ${esc(f.sport)}">${esc(f.sport)}</span>
      <button class="ghost danger" data-del="${f.id}">Remove follow</button></div>
    <h3>Channel groups</h3>
    <p class="muted">The game is on a channel in these groups. Dead EPG rows are skipped automatically.</p>
    <div class="chips">${gHtml}</div>
    <div class="row">
      <label class="field">Add group
        <select class="gadd">${opts}</select>
      </label>
      <button class="addg">Add</button>
    </div>
    <h3>Boost channels (optional)</h3>
    <div class="chips">${prefHtml}</div>
    <div class="row">
      <label class="field">List a group
        <select class="gload">${opts}</select>
      </label>
      <button class="load">List channels</button>
    </div>
    <input class="sfilter" placeholder="Filter channels…" />
    <div class="list streams"></div>
  </div>`;
}

function wireFollow(f) {
  const card = $(`.card[data-id="${f.id}"]`);
  $("[data-del]", card).onclick = async () => {
    await api(`/api/follows/${f.id}`, { method: "DELETE" });
    render();
  };
  card.querySelectorAll("[data-rm]").forEach((b) => {
    b.onclick = () => {
      const preferred = [...(f.preferred || [])];
      preferred.splice(Number(b.dataset.rm), 1);
      saveFollow(f, preferred, f.fallback_groups || []);
    };
  });
  card.querySelectorAll("[data-rmg]").forEach((b) => {
    b.onclick = () => {
      const next = (f.fallback_groups || []).filter((g) => String(g) !== String(b.dataset.rmg));
      saveFollow(f, f.preferred || [], next);
    };
  });
  $(".addg", card).onclick = async () => {
    const gid = $(".gadd", card).value;
    if (!gid) return;
    const next = [...new Set([...(f.fallback_groups || []).map(String), String(gid)])];
    await saveFollow(f, f.preferred || [], next);
  };
  $(".load", card).onclick = async () => {
    const gid = $(".gload", card).value;
    if (!gid) return;
    const streams = await api(`/api/xtream/categories/${gid}/streams`);
    const box = $(".streams", card);
    const filter = $(".sfilter", card);
    const paint = () => {
      const q = (filter.value || "").toLowerCase();
      box.innerHTML = streams
        .filter((s) => !q || (s.name || "").toLowerCase().includes(q))
        .map((s) => `<div data-sid="${s.stream_id}" data-name="${esc(s.name)}">${esc(s.name)} <span class="muted">${s.stream_id}</span></div>`)
        .join("") || `<div class="muted">No channels match.</div>`;
      box.querySelectorAll("[data-sid]").forEach((el) => {
        el.onclick = async () => {
          const sid = Number(el.dataset.sid);
          const preferred = [...(f.preferred || [])];
          if (preferred.some((p) => Number(p.stream_id) === sid)) return;
          preferred.push({ stream_id: sid, name: el.dataset.name });
          const nextGroups = [...new Set([...(f.fallback_groups || []).map(String), String(gid)])];
          await saveFollow(f, preferred, nextGroups);
        };
      });
    };
    filter.oninput = paint;
    paint();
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

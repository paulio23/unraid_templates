"use strict";
const REFRESH_MS = 10000;
const $ = (id) => document.getElementById(id);
const rows = new Map(); // user id -> table row
let changes = 0; // counts saves, so an older refresh can't overwrite a newer save

async function api(path, body) {
  const options = body && {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  };
  let response;
  try {
    response = await fetch(path, options);
  } catch {
    throw new Error("Plex Limits is not responding. Is the container running?");
  }
  if (response.status === 401) location.href = "login";
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || `Request failed (${response.status}).`);
  return data;
}

function problem(text) {
  $("problem").textContent = text;
  $("problem").hidden = !text;
}

function makeRow(user) {
  const row = $("row").content.firstElementChild.cloneNode(true);
  const [toggle, daily, weekend] = row.querySelectorAll("input");
  Object.assign(row, { toggle, daily, weekend, busy: false });
  toggle.setAttribute("aria-label", `Limits for ${user.name}`);
  daily.setAttribute("aria-label", `Daily minutes for ${user.name}`);
  weekend.setAttribute("aria-label", `Weekend minutes for ${user.name}`);
  for (const input of [toggle, daily, weekend]) {
    input.addEventListener("change", () => save(user.id));
  }
  for (const input of [daily, weekend]) {
    input.addEventListener("keydown", (event) => event.key === "Enter" && input.blur());
  }
  return row;
}

function result(row, text, bad = false) {
  const element = row.querySelector(".result");
  element.textContent = text;
  element.classList.toggle("bad", bad);
}

async function save(id) {
  const row = rows.get(id);
  const { toggle, daily, weekend } = row;
  row.edited = true; // keep what was typed until it is saved
  if (!daily.checkValidity() || !weekend.checkValidity()) {
    return result(row, "Enter 0 to 1440 minutes.", true);
  }
  if (toggle.checked && daily.value === "" && !row.user.allowed_hours) {
    result(row, "Enter a daily limit to turn this on.", true);
    return daily.focus();
  }
  const number = (input) => (input.value === "" ? null : Number(input.value));
  const mine = (row.save = ++changes);
  result(row, "Saving…");
  try {
    const data = await api(`api/users/${encodeURIComponent(id)}`, {
      enabled: toggle.checked, daily_minutes: number(daily), weekend_minutes: number(weekend),
    });
    if (row.save !== mine) return; // changed again meanwhile
    row.edited = false;
    result(row, "Saved");
    setTimeout(() => row.save === mine && !row.edited && result(row, ""), 3000);
    render(data);
  } catch (error) {
    if (row.save === mine) result(row, error.message, true);
  }
}

function describe(user) {
  const used = Math.floor(user.used);
  if (user.limit === null) return `${used} min`;
  const left = Math.max(Math.ceil(user.limit - user.used), 0);
  return `${used} of ${user.limit} min, ${left ? `${left} left` : "time is up"}`;
}

function update(row, user) {
  row.user = user;
  row.querySelector("strong").textContent = user.name;
  row.querySelector(".now").textContent = user.watching
    .map((stream) => (stream.state === "paused" ? `Paused: ${stream.title}` : `Watching ${stream.title}`))
    .join(", ");
  row.querySelector(".hours").textContent = user.allowed_hours && user.enabled
    ? `Allowed ${user.allowed_hours}${user.closed ? " (closed now)" : ""}` : "";
  row.querySelector(".usage span").textContent = describe(user);
  const bar = row.querySelector("progress");
  bar.hidden = user.limit === null;
  bar.max = user.limit || 1;
  bar.value = user.limit ? Math.min(user.used, user.limit) : 1;
  row.classList.toggle("up", user.limit !== null && user.used >= user.limit);
  if (row.edited) return;
  row.toggle.checked = user.enabled;
  // Leave a field alone while someone is typing in it.
  for (const [input, value] of [[row.daily, user.daily_minutes], [row.weekend, user.weekend_minutes]]) {
    if (input !== document.activeElement) input.value = value ?? "";
  }
}

function render(data) {
  const body = $("users");
  if (!rows.size) {
    // Limited users first. The order stays put afterwards, so rows don't move under the pointer.
    data.users.sort((a, b) => b.enabled - a.enabled);
    if (data.users.length) body.replaceChildren();
    else body.querySelector("td").textContent = "No users to show.";
  }
  const seen = new Set();
  for (const user of data.users) {
    seen.add(user.id);
    if (!rows.has(user.id)) {
      rows.set(user.id, makeRow(user));
      body.append(rows.get(user.id));
    }
    update(rows.get(user.id), user);
  }
  if (data.connected) {
    for (const [id, row] of rows) {
      if (!seen.has(id)) {
        row.remove();
        rows.delete(id);
      }
    }
  }
  problem(data.connected ? "" : "Tautulli is not responding, so limits are not being enforced. Check its address and API key in the container settings.");
  $("dryrun").hidden = !data.dry_run;
  const checked = data.last_poll
    ? `Last checked at ${new Date(data.last_poll * 1000).toLocaleTimeString()}. ` : "";
  $("footer").textContent = `${checked}Usage resets at midnight (${data.timezone}). Paused time does not count.`;
}

async function refresh() {
  const before = changes;
  try {
    const data = await api("api/users");
    if (before === changes) render(data);
  } catch (error) {
    problem(error.message);
  }
}

async function loop() {
  if (!document.hidden) await refresh();
  setTimeout(loop, REFRESH_MS);
}
document.addEventListener("visibilitychange", () => document.hidden || refresh());
loop();

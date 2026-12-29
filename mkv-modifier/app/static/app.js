"use strict";

const $ = (selector) => document.querySelector(selector);

const COLUMNS = {
  audio: [["original", "Original"], ["commentary", "Commentary"]],
  subtitles: [["default", "Default"], ["forced", "Forced"], ["original", "Original"], ["hearing_impaired", "Hearing impaired"], ["commentary", "Commentary"]],
};
const ICONS = {
  folder: "M2 5h5l2 2h7v8H2z",
  file: "M4 2h7l3 3v11H4zM7.5 8.5v4l3.5-2z",
};

let folder = "";        // folder shown on the left
let listing = null;
let file = null;        // open file: {path, version, tracks, ...}
let converting = null;   // paths shown on the conversion page, instead of an open file
let edits = {};         // {trackId: {field: value}}, only what differs from the file
let removed = new Set();
let saving = false;
let languageNames = new Map();
const watched = new Map();   // jobs started from this page, for "accept warnings"
const dismissed = new Set();
const jobStates = new Map();
let activePaths = new Set();  // files that are being rewritten right now

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key.includes("-")) node.setAttribute(key, value);
    else node[key] = value;
  }
  node.append(...children);
  return node;
}

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 18 18");
  svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
  path.setAttribute("d", ICONS[name]);
  svg.append(path);
  return svg;
}

// All addresses are relative, so the page also works under a sub-path of a reverse proxy.
async function api(address, body) {
  let response;
  try {
    response = await fetch(address, body && {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
  } catch {
    throw new Error("Cannot reach the server.");
  }
  if (response.status === 401) {
    location.assign("login");
    throw new Error("You are signed out. Sign in again to continue.");
  }
  const data = await response.json().catch(() => null);
  if (!response.ok || !data) throw new Error(data?.error || `The server answered with error ${response.status}.`);
  return data;
}

function showError(error) {
  $("#message").hidden = !error;
  $("#message").textContent = error ? error.message : "";
  if (error) $("#message").scrollIntoView({ block: "nearest" });
}

const join = (...parts) => parts.filter(Boolean).join("/");
const baseName = (path) => path.split("/").pop();
const dirty = () => (removed.size > 0 || Object.keys(edits).length > 0) && !activePaths.has(file.path);
const plural = (count, word) => `${count} ${word}${count === 1 ? "" : "s"}`;

function size(bytes) {
  const units = ["B", "KB", "MB", "GB", "TB"];
  let unit = 0;
  while (bytes >= 1000 && unit < units.length - 1) { bytes /= 1000; unit++; }
  return `${bytes.toFixed(unit > 2 ? 1 : 0)} ${units[unit]}`;
}

/* Browsing */

async function openFolder(path) {
  try {
    listing = await api(`api/browse?path=${encodeURIComponent(path)}`);
    folder = listing.path;
    $("#filter").value = "";
    showError(null);
    renderListing();
  } catch (error) { showError(error); }
}

function renderListing() {
  const crumbs = [el("button", { type: "button", textContent: "Media", onclick: () => openFolder("") })];
  const parts = folder ? folder.split("/") : [];
  parts.forEach((part, i) => {
    crumbs.push("/", el("button", {
      type: "button", textContent: part, onclick: () => openFolder(parts.slice(0, i + 1).join("/")),
    }));
  });
  $("#crumbs").replaceChildren(...crumbs);

  const words = $("#filter").value.toLowerCase().split(/\s+/);
  const matches = (name) => words.every((word) => name.toLowerCase().includes(word));
  const rows = [];
  for (const name of listing.folders.filter(matches)) {
    rows.push(el("li", {}, el("button", { type: "button", onclick: () => openFolder(join(folder, name)) },
      icon("folder"), el("span", { textContent: name }))));
  }
  const convertible = listing.files.filter((f) => canConvert(f.name)).map((f) => join(folder, f.name));
  $("#convert-all").hidden = convertible.length < 2;
  $("#convert-all").textContent = `Convert ${convertible.length} videos to MKV`;
  $("#convert-all").onclick = () => openConversion(convertible);
  for (const { name, size: bytes } of listing.files.filter((f) => matches(f.name))) {
    const path = join(folder, name);
    rows.push(el("li", {}, el("button", {
      type: "button", "aria-current": String(file?.path === path || (converting?.length === 1 && converting[0] === path)),
      onclick: () => (isMkv(name) ? chooseFile(path) : openConversion([path])),
    }, icon("file"), el("span", {}, name, el("small", { textContent: isMkv(name) ? size(bytes) : `${size(bytes)}, ${extension(name)}` })))));
  }
  if (!rows.length) {
    const empty = listing.folders.length + listing.files.length === 0;
    rows.push(el("li", { className: "none", textContent: empty ? "No folders or videos here." : "Nothing matches the filter." }));
  }
  $("#entries").replaceChildren(...rows);
}

/* Editing */

async function mayLeave(path) {
  return !dirty() || path === file.path
    || ask("Discard unsaved changes?", [], `Changes to ${baseName(file.path)} have not been saved.`, "Discard changes");
}

async function chooseFile(path) {
  if (await mayLeave(path)) await loadFile(path);
}

async function loadFile(path) {
  try {
    const info = await api(`api/file?path=${encodeURIComponent(path)}`);
    file = { ...info, path };
    converting = null;
    edits = {};
    removed = new Set();
    showError(null);
    renderEditor();
    renderListing();
    if (matchMedia("(max-width: 860px)").matches) $("#editor").scrollIntoView();
  } catch (error) { showError(error); }
}

function setField(track, field, value) {
  const changes = { ...edits[track.id], [field]: value };
  if (value === track[field]) delete changes[field];
  if (Object.keys(changes).length) edits[track.id] = changes;
  else delete edits[track.id];
  updateSave();
}

const markChanged = (cell, track, field) => cell.classList.toggle("changed", field in (edits[track.id] || {}));
const label = (track) => `${track.type === "audio" ? "Audio" : "Subtitle"} ${track.position}`;
const languageName = (code) => languageNames.get(code) || "";

function describe(track) {
  const channels = { 1: "mono", 2: "stereo", 6: "5.1", 8: "7.1" }[track.channels]
    || (track.channels ? `${track.channels} channels` : "");
  return [track.codec, channels].filter(Boolean).join(", ");
}

function trackRow(track) {
  const row = el("tr", {});
  const name = label(track);
  row.append(el("td", { className: "track" }, name, el("small", { textContent: describe(track) })));

  const hint = el("small", { textContent: languageName(track.language) });
  const language = el("input", {
    type: "text", value: track.language, "aria-label": `Language of ${name}`, autocomplete: "off", spellcheck: false,
  });
  language.setAttribute("list", "languages");
  const languageCell = el("td", { className: "language", "data-label": "Language" }, language, hint);
  language.oninput = () => {
    const code = language.value.trim();
    hint.textContent = languageName(code);
    setField(track, "language", code);
    markChanged(languageCell, track, "language");
  };
  row.append(languageCell);

  const title = el("input", { type: "text", value: track.name, "aria-label": `Name of ${name}` });
  const titleCell = el("td", { className: "name", "data-label": "Name" }, title);
  title.oninput = () => { setField(track, "name", title.value); markChanged(titleCell, track, "name"); };
  row.append(titleCell);

  for (const [field, heading] of COLUMNS[track.type]) {
    const box = el("input", { type: "checkbox", checked: track[field], "aria-label": `${heading}, ${name}` });
    const cell = el("td", { className: "check", "data-label": heading }, box);
    box.onchange = () => { setField(track, field, box.checked); markChanged(cell, track, field); };
    row.append(cell);
  }

  if (track.type === "audio") {
    const button = el("button", { type: "button", textContent: "Remove", "aria-label": `Remove ${name}` });
    button.onclick = () => {
      const gone = !removed.has(track.id);
      if (gone) removed.add(track.id); else removed.delete(track.id);
      button.textContent = gone ? "Keep" : "Remove";
      button.setAttribute("aria-label", `${button.textContent} ${name}`);
      row.classList.toggle("removed", gone);
      row.querySelectorAll("input").forEach((input) => { input.disabled = gone; });
      updateSave();
    };
    row.append(el("td", { className: "remove" }, button));
  }
  return row;
}

function trackTable(type, heading) {
  const tracks = file.tracks.filter((track) => track.type === type);
  tracks.forEach((track, i) => { track.position = i + 1; });
  if (!tracks.length) return [el("h3", { textContent: heading }), el("p", { className: "meta", textContent: "None in this file." })];
  const head = el("tr", {}, el("th", { textContent: "Track" }), el("th", { textContent: "Language" }), el("th", { textContent: "Name" }),
    ...COLUMNS[type].map(([, text]) => el("th", { className: "check", textContent: text })));
  if (type === "audio") head.append(el("th", {}));
  return [el("h3", { textContent: heading }), el("table", {}, el("thead", {}, head), el("tbody", {}, ...tracks.map(trackRow)))];
}

function renderEditor() {
  const video = file.tracks.filter((t) => t.type === "video").map((t) => [t.codec, t.dimensions].filter(Boolean).join(" "));
  const nodes = [
    el("h2", { textContent: baseName(file.path) }),
    el("p", { className: "meta", textContent: [size(file.size), ...video, file.title && `Title: ${file.title}`].filter(Boolean).join(" · ") }),
  ];
  if (file.links > 1) {
    nodes.push(el("p", {
      className: "notice",
      textContent: "This file is hard linked, so it also exists somewhere else, such as a torrent folder. Header changes also change that copy. Removing audio tracks leaves that copy as it is.",
    }));
  }
  nodes.push(el("fieldset", {}, ...trackTable("audio", "Audio"), ...trackTable("subtitles", "Subtitles")));
  nodes.push(el("div", { className: "save" }, el("div", { id: "checks", role: "status", hidden: true }), el("span", {}),
    el("button", { type: "button", className: "undo", textContent: "Undo changes", onclick: renderFresh }),
    el("button", { type: "button", className: "primary", onclick: () => save() })));
  $("#editor").replaceChildren(...nodes);
  updateSave();
}

function renderFresh() {
  edits = {};
  removed = new Set();
  renderEditor();
}

const keptEdits = () => Object.fromEntries(Object.entries(edits).filter(([id]) => !removed.has(Number(id))));

const listed = (items) => (items.length < 2 ? items.join("") : `${items.slice(0, -1).join(", ")} and ${items.at(-1)}`);

// Combinations that are valid but probably not meant. They never stop a save.
function oddCombinations() {
  const tracks = file.tracks.filter((t) => t.position && !removed.has(t.id)).map((t) => ({ ...t, ...edits[t.id] }));
  const subtitles = tracks.filter((t) => t.type === "subtitles");
  const found = [];

  const defaults = subtitles.filter((t) => t.default);
  if (defaults.length > 1) found.push(`${listed(defaults.map(label))} are marked as default. Players usually show only one of them.`);

  const originals = new Map();  // language without its region -> tracks
  for (const track of tracks.filter((t) => t.original)) {
    const code = track.language.split("-")[0].toLowerCase();
    const name = languageName(code) || code;
    if (code !== "und") originals.set(name, [...(originals.get(name) || []), label(track)]);
  }
  if (originals.size > 1) {
    const parts = [...originals].map(([name, labels]) => `${name} (${listed(labels)})`);
    found.push(`Tracks in different languages are marked as original: ${listed(parts)}.`);
  }

  for (const track of subtitles.filter((t) => t.forced && t.hearing_impaired)) {
    found.push(`${label(track)} is marked as both forced and hearing impaired. Forced subtitles usually hold only the foreign dialogue.`);
  }
  return found;
}

function updateSave() {
  const bar = $(".save");
  if (!bar || !file) return;
  const count = Object.values(keptEdits()).reduce((sum, changes) => sum + Object.keys(changes).length, 0);
  const parts = [];
  if (count) parts.push(plural(count, "header change"));
  if (removed.size) parts.push(`${plural(removed.size, "audio track")} to remove`);
  bar.querySelector("span").textContent = parts.join(", ") || "No changes yet.";
  const checks = $("#checks");
  const found = parts.length ? oddCombinations() : [];
  checks.hidden = !found.length;
  if (checks.dataset.shown !== found.join("\n")) {  // rebuilt only on a change, so screen readers do not repeat it
    checks.dataset.shown = found.join("\n");
    checks.replaceChildren(el("strong", { textContent: "Check before saving" }), el("ul", {}, ...found.map((text) => el("li", { textContent: text }))));
  }
  const busy = saving || activePaths.has(file.path);
  $("#editor fieldset").disabled = busy;
  bar.querySelector(".undo").disabled = busy || !parts.length;
  const button = bar.querySelector(".primary");
  button.disabled = busy || !parts.length;
  button.textContent = busy ? "Saving…" : removed.size ? "Save and remove tracks" : "Save changes";
}

function ask(heading, items, text, action) {
  const dialog = $("#confirm");
  dialog.querySelector("h2").textContent = heading;
  dialog.querySelector("ul").replaceChildren(...items.map((item) => el("li", { textContent: item })));
  dialog.querySelector("ul").hidden = !items.length;
  dialog.querySelector("p").textContent = text;
  dialog.querySelector(".danger").textContent = action;
  dialog.returnValue = "no";
  dialog.showModal();
  return new Promise((done) => { dialog.onclose = () => done(dialog.returnValue === "yes"); });
}

async function save() {
  if (removed.size) {
    const audio = file.tracks.filter((t) => t.type === "audio");
    const going = audio.filter((t) => removed.has(t.id));
    const text = "The whole file is rewritten, which can take a few minutes. This cannot be undone."
      + (going.length === audio.length ? " The file will have no audio left." : "");
    const items = going.map((t) => [label(t), languageName(t.language) || t.language, t.name, describe(t)].filter(Boolean).join(", "));
    if (!await ask(`Remove ${plural(going.length, "audio track")}?`, items, text, "Remove")) return;
  }
  await submit({ path: file.path, version: file.version, edits: keptEdits(), remove: [...removed] });
}

async function submit(body) {
  saving = true;
  updateSave();
  try {
    const job = await api("api/save", body);
    watched.set(job.id, body);
    showError(null);
    if (job.state === "error") {
      dismissed.add(job.id);
      throw new Error(job.message);
    }
    await pollJobs();
  } catch (error) { showError(error); }
  saving = false;
  updateSave();
}

/* Converting other videos */

const extension = (name) => name.split(".").pop().toUpperCase();
const isMkv = (name) => extension(name) === "MKV";
const mkvName = (name) => name.replace(/\.[^.]*$/, ".mkv");
const exists = (name) => listing.files.some((f) => f.name === name);
const canConvert = (name) => !isMkv(name) && !exists(mkvName(name));

async function openConversion(paths) {
  if (!await mayLeave(null)) return;
  file = null;
  edits = {};
  removed = new Set();
  converting = paths;
  showError(null);
  renderListing();
  const one = paths.length === 1;
  const names = paths.map(baseName);
  const nodes = [el("h2", { textContent: one ? names[0] : `Convert ${paths.length} videos to MKV` })];
  if (one && !canConvert(names[0])) {
    nodes.push(el("p", { className: "notice", textContent: `${mkvName(names[0])} already exists in this folder, so this video cannot be converted.` }));
    $("#editor").replaceChildren(...nodes);
    return;
  }
  nodes.push(el("p", { className: "meta", textContent: "Video, audio and subtitles are copied, not re-encoded, so the quality stays the same. Each MKV is saved next to its original." }));
  const list = el("ul", { className: "list" });
  if (!one) list.append(...names.map((name) => el("li", { textContent: name })));
  const box = el("input", { type: "checkbox" });
  const button = el("button", { type: "button", className: "primary" });
  const describeButton = () => { button.textContent = box.checked ? `Convert and delete original${one ? "" : "s"}` : one ? "Convert to MKV" : `Convert ${paths.length} videos`; };
  box.onchange = describeButton;
  describeButton();
  button.onclick = () => convert(paths, box.checked, button);
  nodes.push(list,
    el("label", { className: "option" }, box, el("span", {}, `Delete the original${one ? "" : "s"} after converting`)),
    el("p", { className: "meta", textContent: "An original is only deleted if every track and the full length made it into the MKV." }),
    el("div", { className: "save" }, el("span", {}), button));
  $("#editor").replaceChildren(...nodes);
  if (!one) return;
  button.disabled = true;
  try {
    const info = await api(`api/file?path=${encodeURIComponent(paths[0])}`);
    if (converting !== paths) return;
    list.append(...info.tracks.map((track) => el("li", {}, { video: "Video", audio: "Audio", subtitles: "Subtitles" }[track.type] || track.type,
      el("small", { textContent: [describe(track), track.dimensions, track.language !== "und" && (languageName(track.language) || track.language)].filter(Boolean).join(", ") }))));
    button.disabled = false;
  } catch (error) { if (converting === paths) showError(error); }
}

async function convert(paths, deleteOriginal, button) {
  if (deleteOriginal && !await ask(`Convert and delete ${plural(paths.length, "original")}?`, [],
    "Each original is deleted for good once its MKV is complete and checked.", "Convert and delete")) return;
  button.disabled = true;
  const problems = [];
  for (const path of paths) {
    try {
      watched.set((await api("api/convert", { path, delete_original: deleteOriginal })).id, null);
    } catch (error) { problems.push(`${baseName(path)}: ${error.message}`); }
  }
  if (converting === paths) {
    $("#editor").replaceChildren(el("p", { className: "empty", textContent: paths.length === 1 ? "The MKV opens here when it is ready." : "The MKVs appear in the folder as they are finished." }));
  }
  showError(problems.length ? new Error(problems.join(" ")) : null);
  await pollJobs();
}

/* Saves in progress */

const STATES = { queued: "Waiting for another file to finish.", running: "Rewriting the file. The original stays in place until this is complete.", done: "Saved.", cancelled: "Cancelled. The file was not changed." };
const CONVERT_STATES = { queued: STATES.queued, running: "Converting to MKV.", done: "Converted to MKV.", cancelled: "Cancelled. No MKV was made." };

function jobCard(job) {
  const buttons = el("div", {});
  if (job.state === "queued" || job.state === "running") {
    buttons.append(el("button", { type: "button", textContent: "Cancel", onclick: () => api(`api/jobs/${job.id}/cancel`, {}).then(pollJobs).catch(showError) }));
  } else {
    if (job.state === "warnings" && watched.get(job.id)) {
      buttons.append(el("button", {
        type: "button", textContent: "Rewrite anyway",
        onclick: () => { dismissed.add(job.id); submit({ ...watched.get(job.id), accept_warnings: true }); },
      }));
    }
    buttons.append(el("button", { type: "button", textContent: "Dismiss", onclick: () => { dismissed.add(job.id); pollJobs(); } }));
  }
  const card = el("div", { className: `job ${job.state}` }, el("strong", { textContent: baseName(job.path) }), buttons,
    el("p", { textContent: job.message || (job.target ? CONVERT_STATES : STATES)[job.state] }));
  if (job.state === "running") card.append(el("progress", { max: 100, value: job.progress, "aria-label": "Progress" }));
  if (job.warnings.length) card.append(el("ul", {}, ...job.warnings.map((text) => el("li", { textContent: text }))));
  return card;
}

function jobCards(jobs) {
  const queued = jobs.filter((job) => job.state === "queued");
  if (queued.length < 2) return jobs.map(jobCard);
  // A whole folder can be waiting: show those as one line.
  const cancelAll = el("button", { type: "button", textContent: "Cancel all waiting", onclick: async () => {
    try {
      queued.forEach((job) => dismissed.add(job.id));
      for (const job of queued) await api(`api/jobs/${job.id}/cancel`, {});
    } catch (error) { showError(error); }
    pollJobs();
  } });
  return [...jobs.filter((job) => job.state !== "queued").map(jobCard),
    el("div", { className: "job" }, el("strong", { textContent: `${queued.length} more files waiting` }), el("div", {}, cancelAll))];
}

let timer = 0;
let firstPoll = true;

async function pollJobs() {
  clearTimeout(timer);
  let jobs;
  try {
    jobs = await api("api/jobs");
  } catch (error) {
    timer = setTimeout(pollJobs, 5000);
    if (jobStates.size) showError(error);
    return;
  }
  for (const job of jobs) {
    const active = job.state === "queued" || job.state === "running";
    if (firstPoll && !active) dismissed.add(job.id);  // finished before this page was opened
    if (job.state === "done" && jobStates.get(job.id) !== "done" && !firstPoll) {
      if (file?.path === job.path) loadFile(job.path);
      if (job.target && converting?.length === 1 && converting[0] === job.path) loadFile(job.target);
      if (listing) api(`api/browse?path=${encodeURIComponent(folder)}`).then((fresh) => {
        if (fresh.path === folder) { listing = fresh; renderListing(); }
      }).catch(() => {});
      setTimeout(() => { if (!job.warnings.length) { dismissed.add(job.id); pollJobs(); } }, 6000);
    }
    const failed = job.state === "error" || job.state === "cancelled";
    if (failed && jobStates.get(job.id) !== job.state && converting?.length === 1 && converting[0] === job.path) openConversion(converting);
    jobStates.set(job.id, job.state);
  }
  firstPoll = false;
  activePaths = new Set(jobs.filter((job) => job.state === "queued" || job.state === "running").map((job) => job.path));
  updateSave();
  $("#jobs").replaceChildren(...jobCards(jobs.filter((job) => !dismissed.has(job.id))));
  if (activePaths.size) timer = setTimeout(pollJobs, 1000);
}

async function loadLanguages() {
  const { languages, aliases } = await api("api/languages");
  languageNames = new Map(languages);
  for (const [alias, code] of Object.entries(aliases)) languageNames.set(alias, languageNames.get(code));
  $("#languages").replaceChildren(...languages.map(([code, name]) => el("option", { value: code, textContent: `${name} (${code})` })));
}

$("#filter").oninput = renderListing;
addEventListener("beforeunload", (event) => { if (dirty()) event.preventDefault(); });
loadLanguages().catch(showError);
openFolder("");
pollJobs();

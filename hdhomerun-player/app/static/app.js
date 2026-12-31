const $ = (id) => document.getElementById(id);
const video = $("video");
const POLL_MS = 100;
const RETRY_MS = 3000;
const MAX_RETRIES = 3;
const SIGNAL_MS = 2000;
const BARS = [1, 50, 65, 80]; // the lowest signal quality for each bar, in percent

// Tells this tab apart from others. crypto.randomUUID() is missing on pages without HTTPS.
const viewer = [...crypto.getRandomValues(new Uint8Array(16))].map((b) => b.toString(16).padStart(2, "0")).join("");

let channels = [];
let current = null; // number of the chosen channel
let attempt = 0; // goes up with every start or stop, so that older ones give up
let retries = 0;
let hls = null;
let codec = "h264";
let bitrate = null;
let chosenAt = null; // when the channel was chosen, until it plays
const advanced = [...document.querySelectorAll("#advanced select, #advanced input")];

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function api(path, body) {
  let reply;
  try {
    reply = await fetch(path, body && {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
  } catch {
    throw new Error("The server does not respond. Check that the container is running.");
  }
  const data = await reply.json().catch(() => ({}));
  if (!reply.ok) throw new Error(data.error || "Something went wrong. See the container log.");
  return data;
}

function say(text) {
  $("message").textContent = text;
  $("message").hidden = !text;
}

const describe = ({ quality, strength }) =>
  `Signal quality ${quality}%${strength === null ? "" : `, strength ${strength}%`}`;

function signalBars({ quality }) {
  const bars = document.createElement("span");
  bars.className = "bars";
  bars.append(...BARS.map((lowest) => {
    const bar = document.createElement("i");
    bar.classList.toggle("on", quality >= lowest);
    return bar;
  }));
  return bars;
}

function showChannels() {
  const words = $("filter").value.trim().toLowerCase();
  const shown = channels.filter((c) => `${c.number} ${c.name}`.toLowerCase().includes(words));
  $("channels").replaceChildren(...shown.map((c) => {
    const button = document.createElement("button");
    const number = document.createElement("b");
    const name = document.createElement("span");
    number.textContent = c.number;
    name.textContent = c.name;
    button.append(number, name);
    if (c.hd) {
      const hd = document.createElement("small");
      hd.textContent = "HD";
      button.append(hd);
    }
    if (c.signal) {
      const bars = signalBars(c.signal);
      bars.title = `${describe(c.signal)} at the last channel scan`;
      bars.role = "img";
      bars.ariaLabel = bars.title;
      button.append(bars);
    }
    button.setAttribute("aria-current", c.number === current);
    button.onclick = () => choose(c.number);
    const item = document.createElement("li");
    item.append(button);
    return item;
  }));
}

// 1080p at 60 frames a second. A browser says no if the device lacks a chip for H.265.
function playsH265() {
  const type = 'video/mp4; codecs="hvc1.1.6.L123.B0"';
  const source = window.ManagedMediaSource || window.MediaSource;
  return source ? source.isTypeSupported(type) : video.canPlayType(type) !== "";
}

function saved(name) {
  try { return localStorage.getItem(name); } catch { return null; }
}

function save(name, value) {
  try { localStorage.setItem(name, value); } catch { /* private window: applies to this visit only */ }
}

function showQuality(data) {
  const h265 = playsH265();
  $("codec").replaceChildren(new Option("H.264", "h264"));
  if (data.codecs.includes("h265")) {
    const option = new Option(h265 ? "H.265" : "H.265 (not on this device)", "h265");
    option.disabled = !h265;
    $("codec").append(option);
  }
  $("codec-label").hidden = data.codecs.length < 2;
  codec = saved("codec") === "h265" && h265 && data.codecs.includes("h265") ? "h265" : "h264";
  $("codec").value = codec;

  $("bitrate").replaceChildren(...data.bitrates.map((b) => new Option(`${b} Mbps`, b)));
  const chosen = Number(saved("bitrate"));
  bitrate = data.bitrates.includes(chosen) ? chosen : data.bitrate;
  $("bitrate").value = bitrate;
}

function changeQuality() {
  codec = $("codec").value;
  bitrate = Number($("bitrate").value);
  save("codec", codec);
  save("bitrate", bitrate);
  if (current) start(current);
}

const readSetting = (field) => (field.type === "checkbox" ? String(field.checked) : field.value);

function writeSetting(field, value) {
  if (field.type === "checkbox") {
    field.checked = value === "true";
    return;
  }
  const options = [...field.options];
  field.value = (options.find((o) => o.value === value) || options.find((o) => o.defaultSelected)).value;
}

function advancedSettings() {
  return Object.fromEntries(advanced.map((f) => [f.name,
    f.type === "checkbox" ? f.checked : isNaN(f.value) ? f.value : Number(f.value)]));
}

function watchRequest() {
  const { start, ...settings } = advancedSettings();
  return api("api/watch", { viewer, channel: current, codec, bitrate: bitrate ?? undefined, ...settings });
}

function changeAdvanced(event) {
  const field = event.target;
  save(field.name, readSetting(field));
  if (!current || field.name === "start") return; // that one is for the next channel
  if (field.type === "checkbox") watchRequest().catch(() => {}); // changes nothing about the picture
  else start(current);
}

function resetAdvanced() {
  const before = JSON.stringify(advancedSettings());
  for (const field of advanced) {
    writeSetting(field, null);
    save(field.name, readSetting(field));
  }
  if (current && JSON.stringify(advancedSettings()) !== before) start(current);
}

async function loadChannels() {
  try {
    const data = await api("api/channels");
    channels = data.channels;
    showQuality(data);
    $("note").textContent = !channels.length ? "The HDHomeRun has no channels yet. Run a channel scan on it first."
      : data.gpu ? "" : "Converting video on the server's CPU, because no usable Intel graphics were found.";
  } catch (err) {
    $("note").textContent = err.message;
  }
  showChannels();
}

function showSignal(signal) {
  $("signal").hidden = !signal;
  $("signal").replaceChildren(...(signal ? [signalBars(signal), describe(signal)] : []));
}

async function followSignal(mine) {
  const number = current;
  while (mine === attempt) {
    if (!document.hidden) {
      const { signal } = await api(`api/signal/${number}`).catch(() => ({}));
      if (mine === attempt) showSignal(signal);
    }
    await wait(SIGNAL_MS);
  }
}

function unload() {
  showSignal(null);
  if (hls) hls.destroy();
  hls = null;
  video.removeAttribute("src");
  video.load();
}

// The address keeps the channel, so that reloading, bookmarks and the back button work.
function choose(number) {
  if (location.hash === `#${number}`) start(number);
  else location.hash = number;
}

function start(number) {
  retries = 0;
  current = number;
  chosenAt = performance.now();
  const channel = channels.find((c) => c.number === number);
  const label = channel ? `${number} ${channel.name}` : number;
  $("title").textContent = label;
  document.title = label;
  $("stop").hidden = false;
  showChannels();
  connect();
}

function stop() {
  attempt++;
  current = null;
  chosenAt = null;
  unload();
  say("Choose a channel to watch.");
  $("title").textContent = "";
  document.title = "TV";
  $("stop").hidden = true;
  showChannels();
  fetch(`api/leave/${viewer}`, { method: "POST" }).catch(() => {});
}

async function connect() {
  const mine = ++attempt;
  unload();
  say("Tuning…");
  try {
    await watchRequest();
    for (;;) {
      await wait(POLL_MS);
      if (mine !== attempt) return;
      const { state, error } = await api(`api/state/${viewer}?start=${advancedSettings().start}`);
      if (mine !== attempt) return;
      if (state === "error") throw new Error(error);
      if (state === "gone") throw new Error("The channel stopped. Choose it again.");
      if (state === "ready") break;
    }
    play(mine);
    followSignal(mine);
  } catch (err) {
    if (mine === attempt) say(err.message);
  }
}

function play(mine) {
  const address = `stream/${viewer}/index.m3u8`;
  if (window.Hls && Hls.isSupported()) {
    hls = new Hls({ backBufferLength: 60 });
    hls.on(Hls.Events.ERROR, (_, data) => {
      if (!data.fatal) return;
      if (data.type === Hls.ErrorTypes.MEDIA_ERROR && codec === "h265") return leaveH265(mine);
      if (data.type === Hls.ErrorTypes.MEDIA_ERROR && retries++ < MAX_RETRIES) hls.recoverMediaError();
      else reconnect(mine);
    });
    hls.loadSource(address);
    hls.attachMedia(video);
  } else {
    video.src = address; // older iPhones play HLS themselves
    video.onerror = () => {
      if (!video.hasAttribute("src")) return;
      if (codec === "h265" && video.error?.code >= MediaError.MEDIA_ERR_DECODE) leaveH265(mine);
      else reconnect(mine);
    };
  }
  // Browsers can refuse to start with sound, for example after reloading the page.
  video.play().catch((err) => {
    if (mine === attempt && err.name === "NotAllowedError") say("");
  });
}

// Some browsers say they play H.265 and then fail.
function leaveH265(mine) {
  if (mine !== attempt) return;
  $("codec").value = "h264";
  $("note").textContent = "This device could not play H.265, so the player went back to H.264.";
  changeQuality();
}

// The stream broke off: show why if the server knows, and otherwise tune again.
async function reconnect(mine) {
  if (mine !== attempt) return;
  unload();
  say("The picture was interrupted. Tuning again…");
  try {
    const { state, error } = await api(`api/state/${viewer}`);
    if (mine !== attempt) return;
    if (state === "error" && retries >= MAX_RETRIES) return say(error);
  } catch { /* the server may be restarting */ }
  if (retries++ >= MAX_RETRIES) return say("This channel keeps breaking off. Choose it again to retry.");
  await wait(RETRY_MS);
  if (mine === attempt) connect();
}

video.addEventListener("playing", () => {
  say("");
  if (chosenAt === null) return;
  $("took").textContent = `The last channel took ${((performance.now() - chosenAt) / 1000).toFixed(1)} seconds to start.`;
  chosenAt = null;
});
video.addEventListener("timeupdate", () => { if (video.currentTime > 60) retries = 0; });
$("stop").onclick = () => { location.hash = ""; };
$("filter").oninput = showChannels;
$("codec").onchange = changeQuality;
$("bitrate").onchange = changeQuality;
$("reset").onclick = resetAdvanced;
for (const field of advanced) {
  field.onchange = changeAdvanced;
  writeSetting(field, saved(field.name));
}
addEventListener("pagehide", () => navigator.sendBeacon(`api/leave/${viewer}`));
addEventListener("pageshow", (event) => { if (event.persisted && current) start(current); });

function followAddress() {
  const number = decodeURIComponent(location.hash.slice(1));
  if (number) start(number);
  else if (current) stop();
}
addEventListener("hashchange", followAddress);
loadChannels().then(followAddress);

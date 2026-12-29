const $ = (id) => document.getElementById(id);
const video = $("video");
const POLL_MS = 500;
const RETRY_MS = 3000;
const MAX_RETRIES = 3;

// Tells this tab apart from others. crypto.randomUUID() is missing on pages without HTTPS.
const viewer = [...crypto.getRandomValues(new Uint8Array(16))].map((b) => b.toString(16).padStart(2, "0")).join("");

let channels = [];
let current = null; // number of the chosen channel
let attempt = 0; // goes up with every start or stop, so that older ones give up
let retries = 0;
let hls = null;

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
    button.setAttribute("aria-current", c.number === current);
    button.onclick = () => choose(c.number);
    const item = document.createElement("li");
    item.append(button);
    return item;
  }));
}

async function loadChannels() {
  try {
    const data = await api("api/channels");
    channels = data.channels;
    $("note").textContent = !channels.length ? "The HDHomeRun has no channels yet. Run a channel scan on it first."
      : data.gpu ? "" : "Converting video on the server's CPU, because no usable Intel graphics were found.";
  } catch (err) {
    $("note").textContent = err.message;
  }
  showChannels();
}

function unload() {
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
    await api("api/watch", { viewer, channel: current });
    for (;;) {
      await wait(POLL_MS);
      if (mine !== attempt) return;
      const { state, error } = await api(`api/state/${viewer}`);
      if (mine !== attempt) return;
      if (state === "error") throw new Error(error);
      if (state === "gone") throw new Error("The channel stopped. Choose it again.");
      if (state === "ready") break;
    }
    play(mine);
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
      if (data.type === Hls.ErrorTypes.MEDIA_ERROR && retries++ < MAX_RETRIES) hls.recoverMediaError();
      else reconnect(mine);
    });
    hls.loadSource(address);
    hls.attachMedia(video);
  } else {
    video.src = address; // older iPhones play HLS themselves
    video.onerror = () => video.hasAttribute("src") && reconnect(mine);
  }
  // Browsers can refuse to start with sound, for example after reloading the page.
  video.play().catch((err) => {
    if (mine === attempt && err.name === "NotAllowedError") say("");
  });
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

video.addEventListener("playing", () => say(""));
video.addEventListener("timeupdate", () => { if (video.currentTime > 60) retries = 0; });
$("stop").onclick = () => { location.hash = ""; };
$("filter").oninput = showChannels;
addEventListener("pagehide", () => navigator.sendBeacon(`api/leave/${viewer}`));
addEventListener("pageshow", (event) => { if (event.persisted && current) start(current); });

function followAddress() {
  const number = decodeURIComponent(location.hash.slice(1));
  if (number) start(number);
  else if (current) stop();
}
addEventListener("hashchange", followAddress);
loadChannels().then(followAddress);

// Phone batch upload (M4-06). Per file, one after another, each on its own (a failure never stops the
// others): SHA-256 on the phone -> session from the server -> bytes straight to Cloud Storage in chunks
// (resumable: after any error the server asks Cloud Storage how much it holds and the upload continues
// from there) -> complete (server checks size, probes, writes the manifest last) -> processing status.
"use strict";

const HASH_SLICE = 8 * 1024 * 1024;
const CHUNK = 16 * 1024 * 1024; // a multiple of 256 KiB, as Cloud Storage requires
const MAX_TRIES = 10; // consecutive transient failures per file
const STATUS_EVERY = 30000;
const HISTORY_KEY = "jinni-uploads";

const $ = (s) => document.querySelector(s);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const mib = (n) => (n / 1048576).toFixed(0);

const STATES = { // processing states from the server -> [text, css class]
  not_uploaded: ["Not uploaded", "warn"],
  waiting_for_intake: ["Uploaded · waiting for processing to start", ""],
  delayed: ["Uploaded · processing has not started yet", "warn"],
  intake_accepted: ["Processing started", "ok"],
  intake_duplicate: ["Already processed before (same video)", "ok"],
  intake_rejected: ["Refused by the cloud check", "bad"],
  intake_conflict: ["Refused: conflicts with another video", "bad"],
  uploaded: ["Uploaded · checking", ""],
  processing: ["Processing", "ok"],
  queued: ["Processing · queued", "ok"],
  rejected: ["Edit rejected at review", "warn"],
  running: ["Processing", "ok"],
  waiting: ["Processing · waiting for reviewed editing decisions", "ok"],
  awaiting_approval: ["Edit ready for approval", "ok"],
  approved: ["Approved", "ok"],
  failed: ["Processing stopped", "bad"],
  retired: ["Stopped (retired)", "warn"],
};

async function api(method, path, body) {
  const r = await fetch(path, {
    method, credentials: "same-origin",
    headers: body ? { "Content-Type": "application/json" } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  let data = null;
  try { data = await r.json(); } catch (e) { /* not JSON */ }
  if (!r.ok) {
    const err = new Error((data && data.detail) || `HTTP ${r.status}`);
    err.status = r.status;
    err.permanent = r.status >= 400 && r.status < 500 && r.status !== 408 && r.status !== 429;
    throw err;
  }
  return data;
}

function history() {
  try { return JSON.parse(localStorage.getItem(HISTORY_KEY) || "[]"); } catch (e) { return []; }
}
function remember(video, name) {
  try {
    const h = history().filter((x) => x.video !== video);
    h.unshift({ video, name, at: Date.now() });
    localStorage.setItem(HISTORY_KEY, JSON.stringify(h.slice(0, 30)));
  } catch (e) { /* private mode: status still works while the page is open */ }
}

class Item { // one file's card
  constructor(file, parent) {
    this.file = file;
    this.el = document.createElement("li");
    this.el.innerHTML = `<div class="name"></div><div class="meta"></div><div class="bar"><i></i></div><div class="state"></div>`;
    this.el.querySelector(".name").textContent = file.name || "video";
    this.el.querySelector(".meta").textContent = file.size ? `${mib(file.size)} MiB` : "";
    parent.appendChild(this.el);
  }
  progress(frac) { this.el.querySelector(".bar i").style.width = `${Math.min(100, frac * 100).toFixed(1)}%`; }
  say(text, cls = "") { const s = this.el.querySelector(".state"); s.textContent = text; s.className = `state ${cls}`; }
  button(label, onclick) {
    let b = this.el.querySelector("button");
    if (!b) { b = document.createElement("button"); this.el.appendChild(b); }
    b.textContent = label; b.onclick = onclick;
  }
  noButton() { const b = this.el.querySelector("button"); if (b) b.remove(); }
}

async function hashFile(file, item) {
  const h = new Sha256();
  for (let off = 0; off < file.size; off += HASH_SLICE) {
    const buf = new Uint8Array(await file.slice(off, off + HASH_SLICE).arrayBuffer());
    h.update(buf);
    item.progress((off + buf.length) / file.size);
    item.say(`Checking the file… ${Math.floor((100 * (off + buf.length)) / file.size)}%`);
  }
  return h.digest();
}

function putChunk(url, blob, start, size, onProgress) { // -> {status}; XHR for upload progress
  return new Promise((resolve) => {
    const x = new XMLHttpRequest();
    x.open("PUT", url);
    x.setRequestHeader("Content-Range", `bytes ${start}-${start + blob.size - 1}/${size}`);
    x.upload.onprogress = (e) => onProgress(start + e.loaded);
    x.onload = () => resolve({ status: x.status });
    x.onerror = () => resolve({ status: 0 }); // network dropped (or CORS hid the answer)
    x.ontimeout = () => resolve({ status: 0 });
    x.timeout = 10 * 60 * 1000;
    x.send(blob);
  });
}

async function send(item, file, sha, s) {
  let offset = s.offset, url = s.session_url, fails = 0;
  while (offset < file.size) {
    const blob = file.slice(offset, Math.min(offset + CHUNK, file.size));
    const show = (done) => { item.progress(done / file.size); item.say(`Uploading… ${mib(done)} / ${mib(file.size)} MiB`); };
    show(offset);
    const r = await putChunk(url, blob, offset, file.size, show);
    if (r.status === 200 || r.status === 201) { offset = file.size; break; }
    if (r.status === 412) throw Object.assign(new Error("already stored"), { stored: true });
    if (r.status === 404 || r.status === 410) { // session expired: begin again (a new session)
      const again = await api("POST", "/api/uploads", { name: file.name, size: file.size, sha256: sha });
      if (again.status !== "upload") return again.status;
      url = again.session_url; offset = again.offset; continue;
    }
    if (r.status !== 308) { // network trouble, 429, 5xx: wait, then ask where Cloud Storage stands
      if (++fails > MAX_TRIES) throw new Error("the network kept failing; open this page again later to continue");
      const wait = Math.min(60, 2 ** (fails - 1)) * (0.5 + Math.random() / 2);
      item.say(`Connection problem; retrying in ${wait.toFixed(0)} s (try ${fails}/${MAX_TRIES})`, "warn");
      await sleep(wait * 1000);
    }
    // the stored offset is what counts (a 308 may hold less than was sent)
    const o = await withRetry(() => api("GET", `/api/uploads/${sha}/offset`));
    if (o.gone) { url = null; const again = await api("POST", "/api/uploads", { name: file.name, size: file.size, sha256: sha });
      if (again.status !== "upload") return again.status; url = again.session_url; offset = again.offset; continue; }
    if (o.offset > offset) fails = 0;
    offset = o.offset;
  }
  return "sent";
}

async function withRetry(fn) {
  for (let i = 0; ; i++) {
    try { return await fn(); } catch (e) {
      if (e.permanent || i >= MAX_TRIES) throw e;
      await sleep(Math.min(60, 2 ** i) * 1000);
    }
  }
}

async function uploadOne(item) {
  const file = item.file;
  if (!file.size) { item.say("This file is empty", "bad"); return; }
  const sha = await hashFile(file, item);
  const video = sha.slice(0, 32);
  item.progress(0);
  item.say("Preparing upload…");
  let s = await withRetry(() => api("POST", "/api/uploads", { name: file.name, size: file.size, sha256: sha }));
  if (s.status === "upload") {
    try {
      const r = await send(item, file, sha, s);
      if (r === "already_uploaded") s.status = r;
    } catch (e) { if (!e.stored) throw e; }
  }
  if (s.status !== "already_uploaded") {
    item.progress(1);
    item.say("Verifying on the server…");
    s = await withRetry(() => api("POST", `/api/uploads/${sha}/complete`));
  }
  item.progress(1);
  item.say(s.status === "already_uploaded" ? "Already uploaded before · not processed again" : "Uploaded", "ok");
  remember(video, file.name);
  watch(item, video);
}

const watching = new Map(); // video -> item
function watch(item, video) { watching.set(video, item); refresh(); }

async function refresh() {
  const ids = [...new Set([...watching.keys(), ...history().map((h) => h.video)])];
  if (!ids.length) return;
  let rows;
  try { rows = await api("GET", `/api/status?ids=${ids.join(",")}`); } catch (e) { return; }
  for (const row of rows) {
    const [text, cls] = STATES[row.state] || [row.state, ""];
    const detail = row.detail ? ` · ${row.detail}` : "";
    for (const item of [watching.get(row.video_id), historyItems.get(row.video_id)]) {
      if (!item) continue;
      item.say(`${text}${row.step ? ` (${row.step})` : ""}${detail}`, cls);
      if (row.state === "delayed") item.button("Start processing now", () => startNow(item, row.video_id));
      else item.noButton();
    }
  }
}

async function startNow(item, video) {
  item.say("Starting… (checking the whole file can take a few minutes)");
  item.noButton();
  try { await api("POST", `/api/videos/${video}/start`); } catch (e) { item.say(`Could not start: ${e.message}`, "bad"); return; }
  refresh();
}

const historyItems = new Map();
function showHistory() {
  const h = history();
  if (!h.length) return;
  $("#earlier").hidden = false;
  for (const x of h) {
    if (historyItems.has(x.video)) continue;
    const it = new Item({ name: x.name, size: 0 }, $("#history"));
    it.el.querySelector(".bar").remove();
    it.el.querySelector(".meta").textContent = `uploaded ${new Date(x.at).toLocaleString()}`;
    historyItems.set(x.video, it);
  }
}

async function run(files) {
  let lock = null;
  try { lock = await navigator.wakeLock.request("screen"); } catch (e) { /* not supported */ }
  const items = files.map((f) => new Item(f, $("#list")));
  items.forEach((it) => it.say("Waiting…"));
  for (const item of items) { // one at a time: the phone's bandwidth goes to one video
    try { await uploadOne(item); } catch (e) {
      item.say(`Failed: ${e.message}`, "bad"); // the next file still goes
      item.button("Try again", () => { item.noButton(); uploadOne(item).catch((x) => item.say(`Failed: ${x.message}`, "bad")); });
    }
  }
  if (lock) lock.release().catch(() => {});
}

$("#files").addEventListener("change", (e) => {
  const files = [...e.target.files];
  e.target.value = "";
  if (files.length) run(files);
});
api("GET", "/api/me").then((m) => { $("#me").textContent = m.email; }).catch(() => { $("#me").textContent = "not signed in"; });
showHistory();
refresh();
setInterval(refresh, STATUS_EVERY);

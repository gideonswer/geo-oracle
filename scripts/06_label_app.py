"""
Geo Oracle - Step 06: a small local web app for labelling landslide candidates.

Shows each candidate three ways, with its outline drawn on top:
    1. Sentinel-2 before the monsoon (its own year)
    2. Sentinel-2 after the monsoon (its own year)
    3. Esri high-resolution imagery as it looks today

Keyboard:  Y = landslide   N = not a landslide   U = unsure
           Right / Left arrow = next / previous   (typing in Notes is safe)

Labels are saved instantly to data/review/labels.csv. Labels you already made in
QGIS are imported the first time the app starts.

Usage (inside the activated .venv, after step 05):
    python scripts/06_label_app.py
Then it opens http://localhost:8765 in your browser. Stop it with Ctrl+C.
"""

from __future__ import annotations

import csv
import json
import os
import sys
import threading
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

ROOT = Path(__file__).resolve().parents[1]
REVIEW_DIR = ROOT / "data" / "review"
SNAP_DIR = REVIEW_DIR / "snapshots"
MANIFEST = SNAP_DIR / "manifest.json"
LABELS_CSV = REVIEW_DIR / "labels.csv"
REVIEW_FILE = REVIEW_DIR / "candidates_review.gpkg"
PORT = 8765
VALID_LABELS = {"yes", "no", "unsure", ""}

_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Label storage
# ---------------------------------------------------------------------------
def load_labels() -> dict[str, dict]:
    labels: dict[str, dict] = {}
    if LABELS_CSV.exists():
        with open(LABELS_CSV, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                labels[row["cand_id"]] = row
    return labels


def save_labels(labels: dict[str, dict]) -> None:
    tmp = LABELS_CSV.with_suffix(".tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["cand_id", "label", "notes", "labelled_at"])
        writer.writeheader()
        for row in labels.values():
            if row.get("label") or row.get("notes"):
                writer.writerow({k: row.get(k, "") for k in writer.fieldnames})
    os.replace(tmp, LABELS_CSV)


def import_qgis_labels(labels: dict[str, dict]) -> int:
    """Bring over any labels typed into the QGIS review file earlier."""
    if not REVIEW_FILE.exists():
        return 0
    try:
        import geopandas as gpd
    except ImportError:
        return 0
    added = 0
    for layer in ("candidates", "points"):
        try:
            df = gpd.read_file(REVIEW_FILE, layer=layer, columns=["cand_id", "label", "notes"])
        except Exception:
            continue
        for _, row in df.iterrows():
            label = (row.get("label") or "").strip().lower()
            if label in ("yes", "no", "unsure") and row["cand_id"] not in labels:
                labels[row["cand_id"]] = {
                    "cand_id": row["cand_id"],
                    "label": label,
                    "notes": (row.get("notes") or "").strip(),
                    "labelled_at": "imported from QGIS",
                }
                added += 1
    return added


# ---------------------------------------------------------------------------
# Web server
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    labels: dict[str, dict] = {}
    items: list[dict] = []

    def log_message(self, *args) -> None:  # keep the terminal quiet
        pass

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/":
            self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/api/items":
            payload = {"items": self.items, "labels": self.labels}
            self._send(200, json.dumps(payload).encode("utf-8"), "application/json")
        elif path.startswith("/snapshots/"):
            name = Path(unquote(path[len("/snapshots/"):])).name  # no folder tricks
            file = SNAP_DIR / name
            if file.suffix == ".png" and file.exists():
                self._send(200, file.read_bytes(), "image/png")
            else:
                self._send(404, b"", "text/plain")
        else:
            self._send(404, b"not found", "text/plain")

    def do_POST(self) -> None:
        if urlparse(self.path).path != "/api/label":
            self._send(404, b"not found", "text/plain")
            return
        length = int(self.headers.get("Content-Length", 0))
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
            cand_id = str(data["cand_id"])
            label = str(data.get("label", "")).lower()
            notes = str(data.get("notes", ""))[:200]
        except (ValueError, KeyError):
            self._send(400, b"bad request", "text/plain")
            return
        if label not in VALID_LABELS:
            self._send(400, b"bad label", "text/plain")
            return
        with _lock:
            self.labels[cand_id] = {
                "cand_id": cand_id,
                "label": label,
                "notes": notes,
                "labelled_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            save_labels(self.labels)
        self._send(200, b'{"ok": true}', "application/json")


def main() -> None:
    if not MANIFEST.exists():
        sys.exit("No snapshots yet. Run scripts/05_export_snapshots.py first.")
    Handler.items = json.loads(MANIFEST.read_text(encoding="utf-8"))
    Handler.labels = load_labels()
    imported = import_qgis_labels(Handler.labels)
    if imported:
        save_labels(Handler.labels)
        print(f"Imported {imported} labels from QGIS.")

    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    url = f"http://localhost:{PORT}"
    print(f"Geo Oracle labeller running at {url}  ({len(Handler.items)} candidates)")
    print("Labels save to data/review/labels.csv. Press Ctrl+C here to stop.")
    threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


# ---------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------
PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Geo Oracle - Labeller</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Instrument+Sans:wght@500;600&family=IBM+Plex+Mono:wght@400;500&display=swap" rel="stylesheet">
<style>
  :root { --ink:#0E0F11; --panel:#16181B; --line:#26292E; --bone:#ECE8E1; --stone:#8C8A85;
          --yes:#5FAE7B; --no:#B8532F; --unsure:#C9A45C; }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--ink); color:var(--bone);
         font-family:'Instrument Sans', system-ui, sans-serif; }
  header { display:flex; align-items:center; justify-content:space-between; gap:24px;
           padding:16px 28px; border-bottom:1px solid var(--line); flex-wrap:wrap; }
  .brand { display:flex; align-items:center; gap:12px; font-weight:600; letter-spacing:.22em; font-size:14px; }
  .mono { font-family:'IBM Plex Mono', monospace; }
  .stats { display:flex; gap:18px; font-size:13px; color:var(--stone); align-items:center; flex-wrap:wrap; }
  .stats b { color:var(--bone); font-weight:500; }
  .bar { width:180px; height:6px; background:var(--line); border-radius:3px; overflow:hidden; }
  .bar i { display:block; height:100%; background:var(--bone); width:0; }
  main { max-width:1440px; margin:0 auto; padding:22px 28px 40px; }
  .title { display:flex; justify-content:space-between; align-items:baseline; gap:16px; flex-wrap:wrap; margin-bottom:14px; }
  .title h1 { margin:0; font-size:20px; font-weight:500; }
  .title .meta { font-size:13px; color:var(--stone); }
  .panels { display:grid; grid-template-columns:repeat(3, minmax(0,1fr)); gap:14px; }
  figure { margin:0; background:var(--panel); border:1px solid var(--line); border-radius:6px; overflow:hidden; }
  .frame { position:relative; background:#000; aspect-ratio: var(--ratio, 1); }
  .frame img { position:absolute; inset:0; width:100%; height:100%; object-fit:fill; display:block; }
  .frame svg { position:absolute; inset:0; width:100%; height:100%; pointer-events:none; }
  .frame .missing { position:absolute; inset:0; display:flex; align-items:center; justify-content:center;
                    color:var(--stone); font-size:13px; }
  figcaption { display:flex; justify-content:space-between; padding:10px 12px; font-size:12px; color:var(--stone); }
  figcaption b { color:var(--bone); font-weight:500; }
  .facts { display:grid; grid-template-columns:repeat(6, minmax(0,1fr)); gap:1px; background:var(--line);
           border:1px solid var(--line); border-radius:6px; overflow:hidden; margin:14px 0; }
  .facts div { background:var(--panel); padding:10px 12px; }
  .facts span { display:block; font-size:11px; color:var(--stone); letter-spacing:.06em; text-transform:uppercase; }
  .facts b { font-family:'IBM Plex Mono', monospace; font-weight:500; font-size:15px; }
  .actions { display:flex; gap:12px; align-items:center; flex-wrap:wrap; }
  button { font:inherit; cursor:pointer; border-radius:6px; border:1px solid var(--line);
           background:var(--panel); color:var(--bone); padding:12px 18px; min-height:44px; }
  button:hover { border-color:var(--stone); }
  button.label { min-width:150px; font-weight:600; display:flex; justify-content:space-between; gap:14px; }
  button.label kbd { font-family:'IBM Plex Mono', monospace; font-size:12px; color:var(--stone);
                     border:1px solid var(--line); border-radius:3px; padding:1px 6px; }
  button.yes.on { background:var(--yes); border-color:var(--yes); color:#0E0F11; }
  button.no.on { background:var(--no); border-color:var(--no); color:#0E0F11; }
  button.unsure.on { background:var(--unsure); border-color:var(--unsure); color:#0E0F11; }
  button.on kbd { color:#0E0F11; border-color:rgba(14,15,17,.4); }
  .notes { display:flex; gap:10px; align-items:center; flex:1; min-width:320px; flex-wrap:wrap; }
  .notes input { flex:1; min-width:220px; min-height:44px; background:var(--panel); color:var(--bone);
                 border:1px solid var(--line); border-radius:6px; padding:0 12px; font:inherit; }
  .notes input:focus { outline:none; border-color:var(--stone); }
  .chips { display:flex; gap:6px; flex-wrap:wrap; }
  .chip { padding:6px 10px; min-height:32px; font-size:12px; color:var(--stone); }
  .nav { display:flex; justify-content:space-between; align-items:center; margin-top:18px; gap:12px; flex-wrap:wrap; }
  .nav label { font-size:13px; color:var(--stone); display:flex; gap:8px; align-items:center; }
  .help { font-size:12px; color:var(--stone); }
  a { color:var(--bone); }
  @media (max-width: 900px) { .panels { grid-template-columns:1fr; } .facts { grid-template-columns:repeat(3,1fr); } }
</style>
</head>
<body>
<header>
  <div class="brand">
    <svg viewBox="0 0 120 120" width="26" height="26" aria-hidden="true">
      <defs>
        <clipPath id="u"><polygon points="-30,8.04 150,111.96 150,-40 -30,-40"/></clipPath>
        <clipPath id="l"><polygon points="-30,8.04 150,111.96 150,160 -30,160"/></clipPath>
      </defs>
      <g transform="translate(-4 -1)">
        <circle cx="60" cy="60" r="42" fill="#ECE8E1" clip-path="url(#l)"/>
        <g transform="translate(9 3)"><circle cx="60" cy="60" r="42" fill="#B8532F" clip-path="url(#u)"/></g>
      </g>
    </svg>
    GEO ORACLE <span class="mono" style="letter-spacing:.08em;color:#8C8A85;font-weight:400">/ LABELLER</span>
  </div>
  <div class="stats">
    <span>Labelled <b id="done">0</b> / <b id="total">0</b></span>
    <div class="bar"><i id="progress"></i></div>
    <span>Yes <b id="nyes">0</b></span><span>No <b id="nno">0</b></span><span>Unsure <b id="nunsure">0</b></span>
  </div>
</header>
<main>
  <div class="title">
    <h1 id="heading">Loading...</h1>
    <div class="meta mono" id="position"></div>
  </div>
  <div class="panels">
    <figure><div class="frame" id="f-before"></div>
      <figcaption><b>Before monsoon</b><span class="mono" id="c-before"></span></figcaption></figure>
    <figure><div class="frame" id="f-after"></div>
      <figcaption><b>After monsoon</b><span class="mono" id="c-after"></span></figcaption></figure>
    <figure><div class="frame" id="f-today"></div>
      <figcaption><b>High resolution, today</b><span class="mono">Esri World Imagery</span></figcaption></figure>
  </div>
  <div class="facts">
    <div><span>Area</span><b id="v-area"></b></div>
    <div><span>Slope</span><b id="v-slope"></b></div>
    <div><span>NDVI drop</span><b id="v-dndvi"></b></div>
    <div><span>To road</span><b id="v-road"></b></div>
    <div><span>Near NASA report</span><b id="v-nasa"></b></div>
    <div><span>Location</span><b id="v-loc" style="font-size:13px"></b></div>
  </div>
  <div class="actions">
    <button class="label yes" data-label="yes">Landslide <kbd>Y</kbd></button>
    <button class="label no" data-label="no">Not a landslide <kbd>N</kbd></button>
    <button class="label unsure" data-label="unsure">Unsure <kbd>U</kbd></button>
    <div class="notes">
      <input id="notes" type="text" placeholder="Notes (optional)" aria-label="Notes">
      <div class="chips" id="chips"></div>
    </div>
  </div>
  <div class="nav">
    <div style="display:flex;gap:10px">
      <button id="prev" aria-label="Previous candidate">&larr; Previous</button>
      <button id="next" aria-label="Next candidate">Next &rarr;</button>
      <button id="jump" aria-label="Next unlabelled candidate">Next unlabelled</button>
    </div>
    <label><input type="checkbox" id="only-open"> Show unlabelled only</label>
    <span class="help">Y / N / U to label and move on. Arrow keys to browse. Saved automatically.</span>
  </div>
</main>
<script>
const CHIPS = ["jhum", "mining", "quarry", "road cut", "construction", "riverbank", "cloud", "regrown", "clear scar"];
let items = [], labels = {}, order = [], pos = 0;

function fmt(n, d) { return Number(n).toLocaleString(undefined, {maximumFractionDigits: d, minimumFractionDigits: d}); }

function overlay(item) {
  const [w, s, e, n] = item.bbox;
  const [W, H] = item.size;
  const paths = item.rings.map(r => "M" + r.map(([x, y]) =>
      (((x - w) / (e - w)) * W).toFixed(1) + "," + (((n - y) / (n - s)) * H).toFixed(1)).join("L") + "Z").join(" ");
  return `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-hidden="true">
            <path d="${paths}" fill="none" stroke="#FFE14D" stroke-width="2" vector-effect="non-scaling-stroke"/></svg>`;
}

function frame(id, src, item, alt) {
  const el = document.getElementById(id);
  el.style.setProperty("--ratio", item.size[0] + " / " + item.size[1]);
  el.innerHTML = `<div class="missing">Image not available</div>
                  <img src="${src}" alt="${alt}" onerror="this.remove()">` + overlay(item);
}

function esriUrl(item) {
  const [w, s, e, n] = item.bbox;
  const [W, H] = item.size;
  return "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/export" +
         `?bbox=${w},${s},${e},${n}&bboxSR=4326&imageSR=4326&size=${W*2},${H*2}&format=jpg&f=image`;
}

function rebuildOrder(keepId) {
  const onlyOpen = document.getElementById("only-open").checked;
  order = items.map((_, i) => i).filter(i => !onlyOpen || !(labels[items[i].cand_id] || {}).label);
  if (keepId) { const k = order.findIndex(i => items[i].cand_id === keepId); pos = k >= 0 ? k : Math.min(pos, order.length - 1); }
  pos = Math.max(0, Math.min(pos, order.length - 1));
}

function render() {
  updateStats();
  if (!order.length) { document.getElementById("heading").textContent = "Everything here is labelled."; return; }
  const item = items[order[pos]];
  const lab = labels[item.cand_id] || {};
  document.getElementById("heading").textContent = `Candidate ${item.cand_id}`;
  document.getElementById("position").textContent = `${pos + 1} of ${order.length}  ·  monsoon ${item.year}`;
  frame("f-before", `/snapshots/${encodeURIComponent(item.cand_id)}_before.png`, item, "Sentinel-2 before the monsoon");
  frame("f-after", `/snapshots/${encodeURIComponent(item.cand_id)}_after.png`, item, "Sentinel-2 after the monsoon");
  frame("f-today", esriUrl(item), item, "High-resolution imagery today");
  document.getElementById("c-before").textContent = `Sentinel-2 · Mar–May ${item.year}`;
  document.getElementById("c-after").textContent = `Sentinel-2 · Oct–Dec ${item.year}`;
  document.getElementById("v-area").textContent = fmt(item.area_m2, 0) + " m²";
  document.getElementById("v-slope").textContent = fmt(item.slope_deg, 1) + "°";
  document.getElementById("v-dndvi").textContent = fmt(item.dndvi, 2);
  document.getElementById("v-road").textContent = fmt(item.road_dist_m, 0) + " m";
  document.getElementById("v-nasa").textContent = item.near_nasa_report ? "Yes" : "No";
  document.getElementById("v-loc").innerHTML =
    `<a href="https://www.google.com/maps/@${item.lat},${item.lon},600m/data=!3m1!1e3" target="_blank" rel="noopener">${fmt(item.lat,4)}, ${fmt(item.lon,4)}</a>`;
  document.querySelectorAll("button.label").forEach(b => b.classList.toggle("on", b.dataset.label === lab.label));
  document.getElementById("notes").value = lab.notes || "";
}

function updateStats() {
  const ids = new Set(items.map(i => i.cand_id));
  const vals = Object.values(labels).filter(l => ids.has(l.cand_id) && l.label);
  const count = l => vals.filter(v => v.label === l).length;
  document.getElementById("done").textContent = vals.length;
  document.getElementById("total").textContent = items.length;
  document.getElementById("nyes").textContent = count("yes");
  document.getElementById("nno").textContent = count("no");
  document.getElementById("nunsure").textContent = count("unsure");
  document.getElementById("progress").style.width = (items.length ? 100 * vals.length / items.length : 0) + "%";
}

async function save(label, advance) {
  if (!order.length) return;
  const item = items[order[pos]];
  const notes = document.getElementById("notes").value.trim();
  const current = labels[item.cand_id] || {};
  const body = {cand_id: item.cand_id, label: label ?? current.label ?? "", notes};
  const r = await fetch("/api/label", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
  if (!r.ok) { alert("Could not save. Is the app still running in the terminal?"); return; }
  labels[item.cand_id] = body;
  if (advance) {
    if (document.getElementById("only-open").checked) { rebuildOrder(); }
    else { pos = Math.min(pos + 1, order.length - 1); }
  }
  render();
}

function move(step) { save(undefined, false).then(() => { pos = Math.max(0, Math.min(pos + step, order.length - 1)); render(); }); }

document.querySelectorAll("button.label").forEach(b => b.addEventListener("click", () => save(b.dataset.label, true)));
document.getElementById("prev").addEventListener("click", () => move(-1));
document.getElementById("next").addEventListener("click", () => move(1));
document.getElementById("jump").addEventListener("click", () => {
  const start = pos;
  for (let k = 1; k <= order.length; k++) {
    const p = (start + k) % order.length;
    if (!(labels[items[order[p]].cand_id] || {}).label) { pos = p; render(); return; }
  }
});
document.getElementById("only-open").addEventListener("change", () => { rebuildOrder(items[order[pos]]?.cand_id); render(); });
document.getElementById("notes").addEventListener("change", () => save(undefined, false));

const chips = document.getElementById("chips");
CHIPS.forEach(c => {
  const b = document.createElement("button");
  b.className = "chip"; b.textContent = c; b.type = "button";
  b.addEventListener("click", () => {
    const n = document.getElementById("notes");
    n.value = n.value ? (n.value.includes(c) ? n.value : n.value + ", " + c) : c;
    save(undefined, false);
  });
  chips.appendChild(b);
});

document.addEventListener("keydown", e => {
  if (e.target.tagName === "INPUT" && e.target.type === "text") {
    if (e.key === "Enter" || e.key === "Escape") e.target.blur();
    return;
  }
  const k = e.key.toLowerCase();
  if (k === "y") save("yes", true);
  else if (k === "n") save("no", true);
  else if (k === "u") save("unsure", true);
  else if (e.key === "ArrowRight") move(1);
  else if (e.key === "ArrowLeft") move(-1);
});

fetch("/api/items").then(r => r.json()).then(d => {
  items = d.items; labels = d.labels;
  rebuildOrder();
  const firstOpen = order.findIndex(i => !(labels[items[i].cand_id] || {}).label);
  pos = firstOpen >= 0 ? firstOpen : 0;
  render();
});
</script>
</body>
</html>
"""


if __name__ == "__main__":
    main()

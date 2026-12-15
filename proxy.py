#!/usr/bin/env python3
"""OpenAudioBookProxy.

Sits between the ESPuino and its audio sources. The box talks to this proxy only, so it needs no API token.

 * Speaks the small subset of the Audiobookshelf (ABS) REST API that the ESPuino firmware uses.
 * Source: Audiobookshelf only (the audio is fetched through its API, the library is not mounted).
 * Every audio file is re-encoded on the fly to mono CBR MP3 without tags. With CBR every frame has the same size, so
   the exact length is known in advance (Content-Length) and Range requests work (the encoder starts at the right frame).
 * The only thing stored here is the card assignment (tag -> ABS item id), in DATA_DIR/assignments.json.

Python 3 standard library + ffmpeg/ffprobe only. Plain HTTP, meant for the home network.
"""
import base64, hmac, json, math, os, re, subprocess, sys, threading, time
import urllib.error, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("DATA_DIR", os.path.join(HERE, "data"))
os.makedirs(DATA, exist_ok=True)

# allowed qualities (bit/s, Hz): the frame size must be an integer, otherwise the length is not predictable
PRESETS = [(64000, 24000), (64000, 32000), (96000, 24000), (96000, 32000), (128000, 32000), (128000, 48000)]


class Quality:
    def __init__(self, br, sr):
        assert (br, sr) in PRESETS
        self.br, self.sr = br, sr
        self.frame_samples = 1152 if sr >= 32000 else 576          # MPEG-1 / MPEG-2 Layer III
        self.frame_bytes = (144 if sr >= 32000 else 72) * br // sr

    def size(self, duration):
        return math.ceil(duration * self.sr / self.frame_samples) * self.frame_bytes


def _initial_quality():
    st = _load("settings.json", {})
    pair = (int(st.get("bitrate", os.environ.get("AUDIO_BITRATE", "96000"))), int(st.get("samplerate", os.environ.get("AUDIO_SAMPLERATE", "32000"))))
    return Quality(*(pair if pair in PRESETS else (96000, 32000)))



ABS_URL = os.environ["ABS_URL"].rstrip("/")
ABS_TOKEN = open(os.environ.get("ABS_TOKEN_FILE", "/run/secrets/abs-token"), encoding="utf-8").read().strip()
SECRET = open(os.environ.get("SECRET_FILE", "/run/secrets/proxy-secret"), encoding="utf-8").read().strip()
assert len(SECRET) >= 16, "shared secret must have at least 16 characters"
MAX_ENCODES = int(os.environ.get("MAX_PARALLEL_ENCODES", "4"))
LIB_ID = "proxy"
UUID_RE = re.compile(r"^[0-9a-fA-F-]{36}$")

encode_slots = threading.Semaphore(MAX_ENCODES)
_db_lock = threading.RLock()


def log(msg):
    sys.stderr.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    sys.stderr.flush()


# ---------------------------------------------------------------- persistent data
def _load(name, default):
    try:
        with open(os.path.join(DATA, name), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _save(name, obj):
    tmp = os.path.join(DATA, name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, os.path.join(DATA, name))


QUALITY = _initial_quality()
assignments = _load("assignments.json", {})   # tag -> ABS item id (the only thing stored here)




# ---------------------------------------------------------------- sources
def abs_call(path, method="GET", body=None, timeout=15):
    """Returns (status, parsed json or None)."""
    req = urllib.request.Request(ABS_URL + path, method=method, data=None if body is None else json.dumps(body).encode())
    req.add_header("Authorization", "Bearer " + ABS_TOKEN)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            try:
                return r.status, (json.loads(raw) if raw else None)
            except ValueError:          # e.g. PATCH /api/me/progress answers with the plain text "OK"
                return r.status, None
    except urllib.error.HTTPError as e:
        return e.code, None
    except (urllib.error.URLError, OSError):
        return 502, None


_abs_cache = {}   # id -> (time, item)
_cover_cache = {}  # (id, width) -> jpeg bytes


def item_info(item_id):
    """{"title","author","files":[{"ino","index","duration"}]} from the ABS API, or None."""
    if not UUID_RE.match(item_id):
        return None
    hit = _abs_cache.get(item_id)
    if hit and time.time() - hit[0] < 60:
        return hit[1]
    status, doc = abs_call("/api/items/%s?expanded=1" % item_id)
    if status != 200 or not doc:
        return None
    media = doc.get("media", {})
    files = [{"ino": str(f["ino"]), "index": f.get("index", 0), "duration": float(f.get("duration") or 0)}
             for f in media.get("audioFiles", []) if f.get("ino")]
    files.sort(key=lambda f: f["index"])
    md = media.get("metadata") or {}
    info = {"title": md.get("title", ""), "author": md.get("authorName", ""), "files": files}
    _abs_cache[item_id] = (time.time(), info)
    return info


def search(q, limit=20):
    res, ql = [], q.lower()
    if True:
        st, libs = abs_call("/api/libraries")
        for lib in (libs or {}).get("libraries", []):
            if lib.get("mediaType") != "book":
                continue
            st, doc = abs_call("/api/libraries/%s/search?q=%s&limit=%d" % (lib["id"], urllib.parse.quote(q), limit))
            for hit in (doc or {}).get("book", []):
                li = hit.get("libraryItem", {})
                md = (li.get("media") or {}).get("metadata", {})
                if li.get("id"):
                    res.append({"id": li["id"], "title": md.get("title", ""), "author": md.get("authorName", "")})
    return res[:limit]


# ---------------------------------------------------------------- audio
def start_encoder(item_id, ino, start_s, q):
    cmd = ["nice", "-n", "10", "ffmpeg", "-v", "error"]
    if start_s > 0:
        cmd += ["-ss", "%.6f" % start_s]
    cmd += ["-headers", "Authorization: Bearer %s\r\n" % ABS_TOKEN, "-i", "%s/api/items/%s/file/%s" % (ABS_URL, item_id, ino), "-vn", "-map_metadata", "-1", "-ac", "1", "-ar", str(q.sr), "-c:a", "libmp3lame", "-b:a", str(q.br),
            "-write_xing", "0", "-id3v2_version", "0", "-f", "mp3", "pipe:1"]
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "espuino-proxy"

    def log_message(self, fmt, *args):
        line = fmt % args
        log("%s %s" % (self.address_string(), re.sub(r"([?&]token=)[^&\s\"]*", r"\1***", line)))

    def authorized(self, query):
        """Shared secret: Authorization: Bearer <secret>, ?token=<secret> (audio player) or HTTP Basic (browser, password)."""
        cand = None
        h = self.headers.get("Authorization", "")
        if h.startswith("Bearer "):
            cand = h[7:].strip()
        elif h.startswith("Basic "):
            try:
                cand = base64.b64decode(h[6:]).decode("utf-8").partition(":")[2]
            except Exception:
                cand = None
        elif query.get("token"):
            cand = query["token"][0]
        ok = cand is not None and hmac.compare_digest(cand.encode(), SECRET.encode())
        if not ok:
            time.sleep(0.5)   # slows down guessing
        return ok

    # -- helpers
    def send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_text(self, text, status=200, ctype="text/plain; charset=utf-8"):
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > 1 << 20:
            return {}
        try:
            return json.loads(self.rfile.read(n))
        except ValueError:
            return {}

    def tags_of(self, item_id):
        with _db_lock:
            return [t for t, i in assignments.items() if i == item_id]

    # -- routing
    def do_HEAD(self):
        self.route("GET", head=True)

    def do_GET(self):
        self.route("GET")

    def do_PATCH(self):
        self.route("PATCH")

    def do_POST(self):
        self.route("POST")

    def route(self, method, head=False):
        try:
            u = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(u.query)
            p = u.path
            if p == "/health":
                return self.send_text("ok")
            if not (re.match(r"^/api/items/[A-Za-z0-9_-]+/cover$", p) and method == "GET") and not self.authorized(q):
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="OpenAudioBookProxy"')
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", "12")
                self.end_headers()
                if not head:
                    self.wfile.write(b"unauthorized")
                return
            if p in ("/", "/admin") and method == "GET":
                return self.admin_page()
            if p == "/admin/list" and method == "GET":
                return self.admin_list()
            if p == "/admin/search" and method == "GET":
                return self.admin_search(q)
            if p == "/admin/quality" and method in ("GET", "POST"):
                return self.admin_quality()
            if p == "/admin/assign" and method == "POST":
                return self.admin_assign()
            if p == "/admin/delete" and method == "POST":
                return self.admin_delete()
            if p == "/api/libraries" and method == "GET":
                return self.send_json({"libraries": [{"id": LIB_ID, "name": "ESPuino proxy", "mediaType": "book"}]})
            m = re.match(r"^/api/libraries/([A-Za-z0-9_-]+)/(items|search)$", p)
            if m and method == "GET":
                return self.library(m.group(2), q)
            m = re.match(r"^/api/items/([A-Za-z0-9_-]+)$", p)
            if m and method == "GET":
                return self.item(m.group(1))
            m = re.match(r"^/api/items/([A-Za-z0-9_-]+)/cover$", p)
            if m and method == "GET":
                return self.cover(m.group(1), q, head)
            m = re.match(r"^/api/items/([A-Za-z0-9_-]+)/media$", p)
            if m and method == "PATCH":
                return self.item_media(m.group(1))
            m = re.match(r"^/api/items/([A-Za-z0-9_-]+)/file/([A-Za-z0-9_-]+)$", p)
            if m and method == "GET":
                return self.audio(m.group(1), m.group(2), head)
            m = re.match(r"^/api/me/progress/([A-Za-z0-9_-]+)$", p)
            if m and method in ("GET", "PATCH"):
                return self.item_progress(m.group(1), method)
            self.send_text("not found", 404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # keep the server alive, report to the client
            log("error %s %s: %r" % (method, self.path, e))
            try:
                self.send_text("internal error", 500)
            except Exception:
                pass

    # -- API subset
    def library(self, kind, q):
        if kind == "items":      # tag filter: filter=tags.<base64(tag)>
            flt = (q.get("filter") or [""])[0]
            if flt.startswith("tags."):
                try:
                    tag = base64.b64decode(flt[5:]).decode("utf-8")
                except Exception:
                    tag = None
                with _db_lock:
                    iid = assignments.get(tag) if tag else None
                return self.send_json({"results": [{"id": iid}] if iid else [], "total": 1 if iid else 0})
            return self.send_json({"results": [], "total": 0})
        term = (q.get("q") or [""])[0].strip()
        hits = search(term, int((q.get("limit") or ["20"])[0])) if term else []
        return self.send_json({"book": [{"libraryItem": {"id": h["id"], "media": {"metadata": {"title": h["title"], "authorName": h["author"]}}}} for h in hits]})

    def item(self, item_id):
        info = item_info(item_id)
        if not info:
            return self.send_text("not found", 404)
        q = QUALITY
        files = []
        for f in info["files"]:
            d = f["duration"]
            files.append({"index": f["index"], "ino": f["ino"], "duration": d,
                          "metadata": {"ext": ".mp3", "filename": f["ino"] + ".mp3", "size": q.size(d)}})
        return self.send_json({"id": item_id, "media": {"metadata": {"title": info["title"], "authorName": info["author"]},
                                                        "tags": self.tags_of(item_id), "audioFiles": files}})

    def item_media(self, item_id):
        if not item_info(item_id):
            return self.send_text("not found", 404)
        wanted = [t for t in self.read_json().get("tags", []) if isinstance(t, str) and 0 < len(t) <= 80]
        with _db_lock:
            for t in [t for t, i in assignments.items() if i == item_id and t not in wanted]:
                del assignments[t]
            for t in wanted:
                assignments[t] = item_id
            _save("assignments.json", assignments)
        log("tags of %s: %s" % (item_id, wanted))
        return self.send_json({"updated": True})

    def item_progress(self, item_id, method):
        if not UUID_RE.match(item_id):
            return self.send_text("not found", 404)
        if method == "GET":
            st, doc = abs_call("/api/me/progress/%s" % item_id)
            return self.send_json(doc) if st == 200 and doc else self.send_text("not found" if st == 404 else "upstream error", 404 if st == 404 else 502)
        st, _ = abs_call("/api/me/progress/%s" % item_id, "PATCH", self.read_json())
        return self.send_json({"success": st in (200, 204)}, 200 if st in (200, 204) else 502)

    def cover(self, item_id, q, head):
        """Cover image (JPEG, scaled by ABS), cached in memory. ?w=<pixels> (16..1000, default 200)."""
        if not UUID_RE.match(item_id):
            return self.send_text("not found", 404)
        try:
            w = min(1000, max(16, int((q.get("w") or ["200"])[0])))
        except ValueError:
            w = 200
        key = (item_id, w)
        data = _cover_cache.get(key)
        if data is None:
            req = urllib.request.Request("%s/api/items/%s/cover?width=%d&format=jpeg" % (ABS_URL, item_id, w))
            req.add_header("Authorization", "Bearer " + ABS_TOKEN)
            try:
                with urllib.request.urlopen(req, timeout=15) as r:
                    data = r.read()
            except (urllib.error.URLError, OSError):
                return self.send_text("no cover", 404)
            with _db_lock:
                if len(_cover_cache) > 300:
                    _cover_cache.pop(next(iter(_cover_cache)))
                _cover_cache[key] = data
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=86400")
        self.end_headers()
        if not head:
            self.wfile.write(data)

    def audio(self, item_id, ino, head):
        info = item_info(item_id)
        f = next((x for x in (info or {"files": []})["files"] if x["ino"] == ino), None)
        if not f:
            return self.send_text("not found", 404)
        q = QUALITY   # snapshot: a change in the GUI does not affect running requests
        size = q.size(f["duration"])
        a, b, status = 0, size - 1, 200
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            s, _, e = rng[6:].partition("-")
            try:
                a = int(s) if s else max(0, size - int(e))
                b = min(int(e), size - 1) if (s and e) else size - 1
            except ValueError:
                a, b = 0, size - 1
            if a > b or a >= size:
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % size)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = 206
        length = b - a + 1
        self.send_response(status)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (a, b, size))
        self.end_headers()
        if head:
            return
        k = a // q.frame_bytes
        with encode_slots:
            proc = start_encoder(item_id, f["ino"], k * q.frame_samples / q.sr, q)
            skip, sent = a - k * q.frame_bytes, 0
            try:
                while sent < length:
                    chunk = proc.stdout.read(16384)
                    if not chunk:
                        break
                    if skip:
                        d = min(skip, len(chunk))
                        chunk, skip = chunk[d:], skip - d
                    chunk = chunk[: length - sent]
                    if chunk:
                        self.wfile.write(chunk)
                        sent += len(chunk)
                if sent < length:           # encoder ended early: pad so that Content-Length holds
                    self.wfile.write(b"\0" * (length - sent))
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                proc.kill()
                proc.wait()

    # -- admin GUI
    def admin_page(self):
        self.send_text(ADMIN_HTML, 200, "text/html; charset=utf-8")

    def admin_list(self):
        with _db_lock:
            items = sorted(assignments.items())
        out = []
        for tag, iid in items:
            info = item_info(iid)
            out.append({"tag": tag, "id": iid, "title": info["title"] if info else None, "author": info["author"] if info else ""})
        self.send_json(out)

    def admin_search(self, q):
        term = (q.get("q") or [""])[0].strip()
        self.send_json(search(term, 15) if term else [])

    def admin_assign(self):
        b = self.read_json()
        tag, iid = str(b.get("tag", "")).strip(), str(b.get("id", ""))
        if not tag or len(tag) > 80 or not item_info(iid):
            return self.send_json({"ok": False}, 400)
        with _db_lock:
            assignments[tag] = iid
            _save("assignments.json", assignments)
        self.send_json({"ok": True})

    def admin_quality(self):
        global QUALITY
        if self.command == "GET":
            return self.send_json({"bitrate": QUALITY.br, "samplerate": QUALITY.sr, "presets": [{"bitrate": b, "samplerate": r} for b, r in PRESETS]})
        b = self.read_json()
        pair = (b.get("bitrate"), b.get("samplerate"))
        if pair not in PRESETS:
            return self.send_json({"ok": False}, 400)
        QUALITY = Quality(*pair)
        _save("settings.json", {"bitrate": pair[0], "samplerate": pair[1]})
        log("quality set to %d kbit/s %d Hz" % (pair[0] // 1000, pair[1]))
        self.send_json({"ok": True})

    def admin_delete(self):
        tag = str(self.read_json().get("tag", ""))
        with _db_lock:
            assignments.pop(tag, None)
            _save("assignments.json", assignments)
        self.send_json({"ok": True})


ADMIN_HTML = """<!doctype html><html lang=de><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>OpenAudioBookProxy</title><style>body{font-family:system-ui,sans-serif;max-width:46em;margin:1.5em auto;padding:0 1em}
input,button{font:inherit;padding:.4em .6em}li{margin:.4em 0}small{color:#666}table{border-collapse:collapse;width:100%}td{padding:.35em .5em;border-top:1px solid #ddd}
</style><h1>OpenAudioBookProxy</h1>
<h2>Audioqualit&auml;t</h2><p><select id=qual></select> <span id=qmsg></span><br><small>Gilt f&uuml;r neue Abrufe. Schon auf der Box gespeicherte Offline-Kopien bleiben unver&auml;ndert.</small></p>
<h2>Zugeordnete Karten</h2><table id=list></table>
<h2>Buch suchen und Karte zuordnen</h2>
<p><input id=q placeholder="Titel oder Autor" size=28> <button id=go>Suchen</button></p><ul id=res></ul>
<script>
const $=id=>document.getElementById(id), esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
async function api(u,b){const r=await fetch(u,b?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)}:{});return r.json()}
async function load(){const l=await api('/admin/list');$('list').innerHTML=l.length?l.map(e=>`<tr><td><img src="/api/items/${e.id}/cover?w=64" width=40 height=40 style="object-fit:cover;border-radius:3px;vertical-align:middle" loading=lazy> <code>${esc(e.tag)}</code></td><td>${e.title===null?'<i>nicht in Audiobookshelf</i>':esc(e.title)+' <small>'+esc(e.author)+'</small>'}</td><td><button data-t="${esc(e.tag)}">L&ouml;schen</button></td></tr>`).join(''):'<tr><td>keine</td></tr>';
 document.querySelectorAll('#list button').forEach(b=>b.onclick=async()=>{if(confirm('Zuordnung löschen?')){await api('/admin/delete',{tag:b.dataset.t});load()}})}
$('go').onclick=async()=>{const r=await api('/admin/search?q='+encodeURIComponent($('q').value));
 $('res').innerHTML=r.length?r.map(e=>`<li style="display:flex;gap:.8em;align-items:center"><img src="/api/items/${e.id}/cover?w=96" width=64 height=64 style="object-fit:cover;border-radius:4px;background:#eee" loading=lazy><span>${esc(e.title)} <small>${esc(e.author)}</small><br><input placeholder="espuino:<Karten-ID>" size=34 data-id="${e.id}"> <button data-id="${e.id}">Zuordnen</button></span></li>`).join(''):'<li>nichts gefunden</li>';
 document.querySelectorAll('#res button').forEach(b=>b.onclick=async()=>{const t=document.querySelector('#res input[data-id="'+b.dataset.id+'"]').value.trim();if(!t)return;const r=await api('/admin/assign',{tag:t,id:b.dataset.id});if(r.ok){load();$('res').innerHTML=''}else alert('Fehler')})};
async function loadQ(){const q=await api('/admin/quality');$('qual').innerHTML=q.presets.map(p=>`<option value="${p.bitrate}/${p.samplerate}"${p.bitrate==q.bitrate&&p.samplerate==q.samplerate?' selected':''}>${p.bitrate/1000} kbit/s, ${p.samplerate/1000} kHz, Mono</option>`).join('')}
$('qual').onchange=async()=>{const [b,r]=$('qual').value.split('/').map(Number);const x=await api('/admin/quality',{bitrate:b,samplerate:r});$('qmsg').textContent=x.ok?'gespeichert':'Fehler';setTimeout(()=>$('qmsg').textContent='',2000)};
$('q').onkeydown=e=>{if(e.key==='Enter')$('go').click()};load();loadQ();
</script></html>"""


def main():
    port = int(os.environ.get("PORT", "13390"))
    srv = ThreadingHTTPServer((os.environ.get("LISTEN", "0.0.0.0"), port), Handler)
    srv.daemon_threads = True
    log("listening on :%d, audio %d kbit/s %d Hz mono (frame %d bytes), ABS %s" % (port, QUALITY.br // 1000, QUALITY.sr, QUALITY.frame_bytes, ABS_URL))
    srv.serve_forever()


if __name__ == "__main__":
    main()

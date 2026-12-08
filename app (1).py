"""
IG Repost - mobile-friendly web app.

Open it on your phone, see new videos from your source Instagram account,
tap "AI caption", edit if you like, tap "Post". It publishes to your
destination account as a Reel.

Run locally:   python app.py
Production:    gunicorn app:app --workers 1 --threads 4 --timeout 120
"""
import html
import hmac
import json
import os
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from functools import wraps

import requests
from flask import Flask, Response, jsonify, redirect, request, session

GRAPH = "https://graph.facebook.com/v21.0"
STATE_FILE = os.environ.get("STATE_FILE", "posted.json")
FIELDS = "id,caption,media_type,media_url,thumbnail_url,permalink,timestamp"
REQUIRED = [
    "SRC_IG_USER_ID", "SRC_ACCESS_TOKEN",
    "DST_IG_USER_ID", "DST_ACCESS_TOKEN",
    "APP_PASSWORD",
]

LOCK = threading.Lock()
JOBS = {}
INFLIGHT = set()
FAILS = {}
AUTO = {
    "on": os.environ.get("AUTO_MODE", "off").lower() == "on",
    "last_check": "never",
    "last_msg": "",
}

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or os.urandom(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 30,
)


def missing_settings():
    gone = [k for k in REQUIRED if not os.environ.get(k)]
    if not (os.environ.get("GEMINI_API_KEY") or os.environ.get("ANTHROPIC_API_KEY")):
        gone.append("GEMINI_API_KEY (free) or ANTHROPIC_API_KEY")
    return gone


# ---------------- state ----------------
def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def mark(media_id, status, post_id=None, yt_id=None):
    with LOCK:
        s = load_state()
        s[media_id] = {
            "status": status,
            "post_id": post_id,
            "youtube_id": yt_id,
            "time": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()),
        }
        with open(STATE_FILE, "w") as f:
            json.dump(s, f)


# ---------------- Instagram / Claude helpers ----------------
def check(r):
    """Return JSON or raise a clean error that never contains tokens."""
    if not r.ok:
        try:
            msg = r.json()["error"]["message"]
        except Exception:
            msg = (r.text or "")[:200]
        raise RuntimeError(f"HTTP {r.status_code}: {msg}")
    return r.json()


def list_videos():
    d = check(requests.get(
        f"{GRAPH}/{os.environ['SRC_IG_USER_ID']}/media",
        params={"fields": FIELDS, "limit": 25,
                "access_token": os.environ["SRC_ACCESS_TOKEN"]},
        timeout=30,
    ))
    done = load_state()
    after = os.environ.get("ONLY_AFTER", "")[:10]
    out = []
    for m in d.get("data", []):
        if m.get("media_type") != "VIDEO" or m["id"] in done:
            continue
        if after and m.get("timestamp", "")[:10] < after:
            continue
        out.append({
            "id": m["id"],
            "caption": m.get("caption") or "",
            "thumbnail_url": m.get("thumbnail_url"),
            "permalink": m.get("permalink"),
            "timestamp": m.get("timestamp"),
        })
    return out


def get_media(media_id):
    return check(requests.get(
        f"{GRAPH}/{media_id}",
        params={"fields": FIELDS, "access_token": os.environ["SRC_ACCESS_TOKEN"]},
        timeout=30,
    ))


def generate_caption(original):
    prompt = (
        "I am reposting a video to my own Instagram page. Its original caption is:\n\n"
        f"{original or '(no caption)'}\n\n"
        "Write fresh content. Reply with ONLY valid JSON with these keys:\n"
        '"title": a catchy hook line, max 60 characters,\n'
        '"description": 2-3 short engaging sentences,\n'
        '"hashtags": a list of 8-12 relevant hashtags starting with #.'
    )
    if os.environ.get("GEMINI_API_KEY"):  # free option
        model = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
        d = check(requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            headers={"x-goog-api-key": os.environ["GEMINI_API_KEY"],
                     "content-type": "application/json"},
            json={
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"responseMimeType": "application/json"},
            },
            timeout=60,
        ))
        text = d["candidates"][0]["content"]["parts"][0]["text"]
    else:
        d = check(requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": os.environ["ANTHROPIC_API_KEY"],
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5"),
                "max_tokens": 600,
                "messages": [{"role": "user", "content": prompt}],
            },
            timeout=60,
        ))
        text = d["content"][0]["text"]
    data = json.loads(text[text.index("{"): text.rindex("}") + 1])
    # Instagram has no separate title field: title = first line of caption.
    caption = f"{data['title']}\n\n{data['description']}\n\n{' '.join(data['hashtags'])}"
    return caption[:2200]


def publish_reel(video_url, caption):
    dst = os.environ["DST_IG_USER_ID"]
    tok = os.environ["DST_ACCESS_TOKEN"]
    container = check(requests.post(
        f"{GRAPH}/{dst}/media",
        data={"media_type": "REELS", "video_url": video_url,
              "caption": caption, "access_token": tok},
        timeout=60,
    ))["id"]
    for _ in range(60):
        s = check(requests.get(
            f"{GRAPH}/{container}",
            params={"fields": "status_code", "access_token": tok},
            timeout=30,
        ))
        status = s.get("status_code")
        if status == "FINISHED":
            break
        if status in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram could not process the video ({status})")
        time.sleep(10)
    else:
        raise RuntimeError("Video processing took too long")
    return check(requests.post(
        f"{GRAPH}/{dst}/media_publish",
        data={"creation_id": container, "access_token": tok},
        timeout=60,
    ))["id"]


def youtube_enabled():
    keys = ("YT_CLIENT_ID", "YT_CLIENT_SECRET", "YT_REFRESH_TOKEN")
    return os.environ.get("YT_ENABLED", "off").lower() == "on" and all(os.environ.get(k) for k in keys)


def youtube_token():
    d = check(requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": os.environ["YT_CLIENT_ID"],
            "client_secret": os.environ["YT_CLIENT_SECRET"],
            "refresh_token": os.environ["YT_REFRESH_TOKEN"],
            "grant_type": "refresh_token",
        },
        timeout=30,
    ))
    return d["access_token"]


def upload_youtube(video_url, caption):
    """Upload the video to YouTube. Title = first caption line, rest = description."""
    lines = caption.strip().split("\n", 1)
    title = lines[0].strip()[:100] or "New video"
    description = (lines[1].strip() if len(lines) > 1 else "")[:4900]
    if os.environ.get("YT_SHORTS", "on").lower() == "on" and "#shorts" not in caption.lower():
        description = (description + "\n\n#Shorts").strip()
    tags = [w.lstrip("#").strip(".,!?") for w in caption.split() if w.startswith("#")][:15]

    token = youtube_token()
    meta = {
        "snippet": {"title": title, "description": description, "tags": tags, "categoryId": "22"},
        "status": {
            "privacyStatus": os.environ.get("YT_PRIVACY", "public"),
            "selfDeclaredMadeForKids": False,
        },
    }
    with tempfile.NamedTemporaryFile(suffix=".mp4") as tmp:
        with requests.get(video_url, stream=True, timeout=120) as dl:
            if not dl.ok:
                raise RuntimeError(f"Could not download the video (HTTP {dl.status_code})")
            for chunk in dl.iter_content(1024 * 1024):
                tmp.write(chunk)
        tmp.flush()
        size = os.path.getsize(tmp.name)
        init = requests.post(
            "https://www.googleapis.com/upload/youtube/v3/videos",
            params={"uploadType": "resumable", "part": "snippet,status"},
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Type": "video/mp4",
                "X-Upload-Content-Length": str(size),
            },
            json=meta,
            timeout=60,
        )
        if not init.ok:
            check(init)
        location = init.headers["Location"]
        tmp.seek(0)
        up = requests.put(
            location, data=tmp,
            headers={"Content-Type": "video/mp4", "Content-Length": str(size)},
            timeout=900,
        )
        return check(up)["id"]


def post_everywhere(media_id, m, caption):
    """Instagram first (must work), then YouTube (a YouTube error never undoes the Instagram post)."""
    post_id = publish_reel(m["media_url"], caption)
    yt_id, yt_err = None, None
    if youtube_enabled():
        try:
            yt_id = upload_youtube(m["media_url"], caption)
        except Exception as e:  # noqa: BLE001
            yt_err = f"YouTube: {e}"[:200]
    mark(media_id, "posted", post_id, yt_id)
    return post_id, yt_id, yt_err


def run_job(job_id, media_id, caption):
    try:
        m = get_media(media_id)
        post_id, yt_id, yt_err = post_everywhere(media_id, m, caption)
        JOBS[job_id] = {"status": "done", "post_id": post_id, "youtube_id": yt_id, "youtube_error": yt_err}
    except Exception as e:  # noqa: BLE001
        JOBS[job_id] = {"status": "error", "error": str(e)}
    finally:
        with LOCK:
            INFLIGHT.discard(media_id)


# ---------------- auto mode (runs 24/7 in the background) ----------------
def auto_cycle():
    """Post every NEW video (newer than AUTO_MAX_AGE_MIN) that is not done yet."""
    max_age = int(os.environ.get("AUTO_MAX_AGE_MIN", "60"))
    now = datetime.now(timezone.utc)
    posted = 0
    for v in reversed(list_videos()):  # oldest first
        try:
            ts = datetime.strptime(v.get("timestamp") or "", "%Y-%m-%dT%H:%M:%S%z")
        except ValueError:
            continue
        if (now - ts).total_seconds() / 60 > max_age:
            continue  # too old: leave for manual posting
        with LOCK:
            if v["id"] in INFLIGHT or v["id"] in load_state():
                continue
            INFLIGHT.add(v["id"])
        try:
            m = get_media(v["id"])
            caption = generate_caption(m.get("caption"))
            _, _, yt_err = post_everywhere(v["id"], m, caption)
            if yt_err:
                AUTO["last_msg"] = yt_err
            posted += 1
        except Exception as e:  # noqa: BLE001
            AUTO["last_msg"] = f"Error: {e}"[:200]
            FAILS[v["id"]] = FAILS.get(v["id"], 0) + 1
            if FAILS[v["id"]] >= 3:
                mark(v["id"], "failed")
        finally:
            with LOCK:
                INFLIGHT.discard(v["id"])
    return posted


def auto_worker():
    interval = max(1, int(os.environ.get("AUTO_INTERVAL_MIN", "5")))
    while True:
        if AUTO["on"] and not missing_settings():
            try:
                n = auto_cycle()
                if n:
                    AUTO["last_msg"] = f"Posted {n} video(s)"
            except Exception as e:  # noqa: BLE001
                AUTO["last_msg"] = f"Error: {e}"[:200]
            AUTO["last_check"] = time.strftime("%H:%M UTC", time.gmtime())
        time.sleep(interval * 60)


# ---------------- auth ----------------
def login_required(f):
    @wraps(f)
    def wrapper(*a, **k):
        if not session.get("ok"):
            if request.path.startswith("/api/"):
                return jsonify(error="Not logged in"), 401
            return redirect("/login")
        return f(*a, **k)
    return wrapper


LOGIN_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>IG Repost - Login</title>
<style>
body{margin:0;font-family:system-ui,sans-serif;background:#111;color:#eee;display:grid;place-items:center;min-height:100vh}
form{width:min(340px,88vw);display:grid;gap:12px}
input,button{font-size:18px;padding:14px;border-radius:12px;border:0}
input{background:#222;color:#fff}
button{background:#e1306c;color:#fff;font-weight:600}
.err{color:#ff7b7b;min-height:1.2em}
</style></head><body>
<form method="post"><h2>IG Repost</h2>
<input type="password" name="password" placeholder="Password" autofocus>
<div class="err">__MSG__</div>
<button>Log in</button></form></body></html>"""


@app.route("/login", methods=["GET", "POST"])
def login():
    msg = ""
    if request.method == "POST":
        expected = os.environ.get("APP_PASSWORD", "")
        given = request.form.get("password", "")
        if expected and hmac.compare_digest(given.encode(), expected.encode()):
            session.permanent = True
            session["ok"] = True
            return redirect("/")
        time.sleep(1)
        msg = "Wrong password" if expected else "APP_PASSWORD is not set on the server"
    return LOGIN_HTML.replace("__MSG__", msg)


@app.route("/logout")
def logout():
    session.clear()
    return redirect("/login")


# ---------------- API ----------------
@app.route("/api/videos")
@login_required
def api_videos():
    gone = missing_settings()
    if gone:
        return jsonify(error="Missing settings: " + ", ".join(gone)), 400
    try:
        return jsonify(videos=list_videos())
    except Exception as e:  # noqa: BLE001
        return jsonify(error=str(e)), 502


@app.route("/api/generate", methods=["POST"])
@login_required
def api_generate():
    media_id = (request.get_json(silent=True) or {}).get("id", "")
    try:
        m = get_media(media_id)
        return jsonify(caption=generate_caption(m.get("caption")))
    except Exception as e:  # noqa: BLE001
        return jsonify(error=str(e)), 502


@app.route("/api/post", methods=["POST"])
@login_required
def api_post():
    body = request.get_json(silent=True) or {}
    media_id = str(body.get("id", ""))
    caption = str(body.get("caption", "")).strip()
    if not media_id or not caption:
        return jsonify(error="Caption is required"), 400
    if len(caption) > 2200:
        return jsonify(error="Caption is over 2200 characters"), 400
    with LOCK:
        if media_id in load_state() or media_id in INFLIGHT:
            return jsonify(error="This video was already posted or is posting now"), 409
        INFLIGHT.add(media_id)
    job_id = uuid.uuid4().hex
    JOBS[job_id] = {"status": "processing"}
    threading.Thread(target=run_job, args=(job_id, media_id, caption), daemon=True).start()
    return jsonify(job=job_id)


@app.route("/api/job/<job_id>")
@login_required
def api_job(job_id):
    return jsonify(JOBS.get(job_id, {"status": "error", "error": "Unknown job"}))


@app.route("/api/skip", methods=["POST"])
@login_required
def api_skip():
    media_id = str((request.get_json(silent=True) or {}).get("id", ""))
    if not media_id:
        return jsonify(error="Missing id"), 400
    mark(media_id, "skipped")
    return jsonify(ok=True)


@app.route("/api/history")
@login_required
def api_history():
    items = [{"id": k, **v} for k, v in load_state().items()]
    items.sort(key=lambda x: x.get("time", ""), reverse=True)
    return jsonify(history=items[:20])


@app.route("/api/auto", methods=["GET", "POST"])
@login_required
def api_auto():
    if request.method == "POST":
        AUTO["on"] = bool((request.get_json(silent=True) or {}).get("on"))
    return jsonify(AUTO)


@app.route("/health")
def health():
    return "ok"  # used by a free uptime pinger to keep the server awake


# ---------------- setup helper: finds your Instagram IDs + long token ----------------
SETUP_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Setup helper</title>
<style>
body{margin:0;font-family:system-ui,sans-serif;background:#111;color:#eee;padding:16px;max-width:520px;margin:auto}
input,button{width:100%;font-size:16px;padding:14px;border-radius:12px;border:0;margin:6px 0;box-sizing:border-box}
input{background:#222;color:#fff}button{background:#e1306c;color:#fff;font-weight:600}
.box{background:#1b1b1b;border-radius:12px;padding:12px;margin:10px 0;word-break:break-all;font-size:14px}
.err{color:#ff7b7b}a{color:#9ad}small{color:#999}
</style></head><body>
<h2>Instagram setup helper</h2>
<small>Paste the token from Graph API Explorer. Add App ID and App Secret to get a token that lasts about 60 days.</small>
<form method="post">
<input name="token" placeholder="Token from Graph API Explorer" required>
<input name="app_id" placeholder="App ID (optional but recommended)">
<input name="app_secret" type="password" placeholder="App Secret (optional but recommended)">
<button>Get my IDs and token</button></form>
__OUT__
<p><a href="/">Back to app</a></p></body></html>"""


@app.route("/setup", methods=["GET", "POST"])
@login_required
def setup():
    out = ""
    if request.method == "POST":
        esc = html.escape
        token = request.form.get("token", "").strip()
        app_id = request.form.get("app_id", "").strip()
        secret = request.form.get("app_secret", "").strip()
        try:
            if app_id and secret:
                token = check(requests.get(
                    f"{GRAPH}/oauth/access_token",
                    params={"grant_type": "fb_exchange_token", "client_id": app_id,
                            "client_secret": secret, "fb_exchange_token": token},
                    timeout=30,
                ))["access_token"]
                note = "Long-lived token (about 60 days)"
            else:
                note = "Short token (expires in about 1 hour). Add App ID and Secret for a 60-day token."
            pages = check(requests.get(
                f"{GRAPH}/me/accounts",
                params={"fields": "name,instagram_business_account{id,username}",
                        "access_token": token},
                timeout=30,
            )).get("data", [])
            rows = []
            for p in pages:
                ig = p.get("instagram_business_account")
                if ig:
                    rows.append(f'<div class="box"><b>@{esc(str(ig.get("username", "?")))}</b>'
                                f'<br>Instagram User ID: {esc(str(ig["id"]))}'
                                f'<br><small>Facebook Page: {esc(str(p.get("name", "")))}</small></div>')
            if not rows:
                rows.append('<div class="box err">No Instagram account found. Check that it is Business or '
                            'Creator, linked to a Facebook Page, and that you allowed all permissions.</div>')
            out = ("".join(rows) + f"<div><small>{esc(note)}</small></div>"
                   f'<div class="box">{esc(token)}</div>')
        except Exception as e:  # noqa: BLE001
            out = f'<div class="box err">{html.escape(str(e))}</div>'
    return Response(SETUP_HTML.replace("__OUT__", out), mimetype="text/html")


# ---------------- pages ----------------
@app.route("/manifest.json")
def manifest():
    return jsonify(name="IG Repost", short_name="IG Repost", start_url="/",
                   display="standalone", background_color="#111111",
                   theme_color="#111111")


INDEX_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#111111">
<meta name="apple-mobile-web-app-capable" content="yes">
<link rel="manifest" href="/manifest.json">
<title>IG Repost</title>
<style>
*{box-sizing:border-box}
body{margin:0;font-family:system-ui,sans-serif;background:#111;color:#eee;padding-bottom:60px}
header{position:sticky;top:0;background:#111;display:flex;justify-content:space-between;align-items:center;padding:12px 16px;border-bottom:1px solid #2a2a2a;z-index:2}
h1{font-size:20px;margin:0}h2{font-size:16px;margin:24px 16px 8px;color:#aaa}
main{padding:12px;display:grid;gap:14px}
.card{background:#1b1b1b;border-radius:16px;padding:12px;display:grid;gap:10px}
.thumb{width:100%;max-height:260px;object-fit:cover;border-radius:12px;background:#000}
.orig{font-size:13px;color:#999;max-height:3.6em;overflow:hidden}
textarea{width:100%;font-size:16px;padding:12px;border-radius:12px;border:0;background:#262626;color:#fff;font-family:inherit}
.row{display:flex;gap:8px}
.btn{flex:1;font-size:16px;font-weight:600;padding:14px;border:0;border-radius:12px;background:#333;color:#fff}
.btn.go{background:#e1306c}.btn:disabled{opacity:.5}
.link{background:none;border:0;color:#aaa;font-size:14px;padding:8px}
.status{font-size:14px;color:#9ad;min-height:1.2em}.err{color:#ff7b7b}
.empty{text-align:center;color:#888;padding:40px 0}
.hist{margin:0 16px;font-size:14px;color:#aaa;display:grid;gap:6px}
a{color:#9ad}
.auto{display:flex;justify-content:space-between;align-items:center;gap:8px;margin:10px 12px 0;padding:10px 14px;border-radius:12px;background:#1b1b1b;font-size:14px}
</style></head><body>
<header><h1>IG Repost</h1>
<div><button class="link" id="refresh">Refresh</button><a class="link" href="/logout">Log out</a></div></header>
<div class="auto" id="auto"></div>
<main id="list"><div class="empty">Loading...</div></main>
<h2>Recent activity</h2><div class="hist" id="hist"></div>
<script>
function el(tag, attrs = {}, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === 'class') n.className = v;
    else if (k.startsWith('on')) n.addEventListener(k.slice(2), v);
    else n[k] = v;
  }
  kids.flat().forEach(c => n.append(c));
  return n;
}
async function api(path, opts) {
  const r = await fetch(path, opts);
  if (r.status === 401) { location.href = '/login'; throw new Error('Logged out'); }
  const d = await r.json();
  if (!r.ok) throw new Error(d.error || 'Request failed');
  return d;
}
const post = (p, body) => api(p, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
const sleep = ms => new Promise(r => setTimeout(r, ms));

function card(v) {
  const c = el('article', {class: 'card'});
  const status = el('div', {class: 'status'});
  const say = (t, bad) => { status.textContent = t; status.className = 'status' + (bad ? ' err' : ''); };
  const ta = el('textarea', {rows: 9, placeholder: 'Tap "AI caption" or type your own caption'});
  const gen = el('button', {class: 'btn', textContent: 'AI caption'});
  const go = el('button', {class: 'btn go', textContent: 'Post'});
  const skip = el('button', {class: 'link', textContent: 'Skip this video'});

  gen.onclick = async () => {
    gen.disabled = true; say('Writing caption...');
    try { ta.value = (await post('/api/generate', {id: v.id})).caption; say(''); }
    catch (e) { say(e.message, true); }
    gen.disabled = false;
  };
  go.onclick = async () => {
    if (!ta.value.trim()) return say('Add a caption first', true);
    if (!confirm('Post this to your page?')) return;
    gen.disabled = go.disabled = skip.disabled = true;
    try {
      const {job} = await post('/api/post', {id: v.id, caption: ta.value});
      say('Uploading... this can take a few minutes. Keep this page open.');
      for (;;) {
        await sleep(3000);
        const j = await api('/api/job/' + job);
        if (j.status === 'done') {
          const note = j.youtube_id ? 'Posted to Instagram and YouTube!' : (j.youtube_error ? 'Posted to Instagram. ' + j.youtube_error : 'Posted!');
          c.replaceChildren(el('div', {class: j.youtube_error ? 'status err' : 'status', textContent: note})); loadHistory(); return;
        }
        if (j.status === 'error') throw new Error(j.error);
      }
    } catch (e) { say(e.message, true); gen.disabled = go.disabled = skip.disabled = false; }
  };
  skip.onclick = async () => { await post('/api/skip', {id: v.id}); c.remove(); loadHistory(); };

  c.append(
    v.thumbnail_url ? el('img', {class: 'thumb', src: v.thumbnail_url, loading: 'lazy'}) : '',
    el('div', {class: 'orig', textContent: v.caption || '(no original caption)'}),
    ta, el('div', {class: 'row'}, gen, go), status, skip
  );
  return c;
}

async function load() {
  const list = document.getElementById('list');
  list.replaceChildren(el('div', {class: 'empty', textContent: 'Loading...'}));
  try {
    const {videos} = await api('/api/videos');
    list.replaceChildren(...(videos.length ? videos.map(card) : [el('div', {class: 'empty', textContent: 'No new videos'})]));
  } catch (e) { list.replaceChildren(el('div', {class: 'empty err', textContent: e.message})); }
}
async function loadHistory() {
  try {
    const {history} = await api('/api/history');
    document.getElementById('hist').replaceChildren(...history.map(h => el('div', {textContent: h.time + ' - ' + h.status + (h.youtube_id ? ' (IG + YouTube)' : '')})));
  } catch (e) {}
}
async function loadAuto() {
  try {
    const a = await api('/api/auto');
    const btn = el('button', {class: 'link', textContent: a.on ? 'Pause' : 'Turn on',
      onclick: async () => { await post('/api/auto', {on: !a.on}); loadAuto(); }});
    document.getElementById('auto').replaceChildren(
      el('span', {textContent: 'Auto-post: ' + (a.on ? 'ON' : 'OFF') + ' · checked ' + a.last_check + (a.last_msg ? ' · ' + a.last_msg : '')}),
      btn);
  } catch (e) {}
}
document.getElementById('refresh').onclick = () => { load(); loadHistory(); loadAuto(); };
load(); loadHistory(); loadAuto(); setInterval(loadAuto, 30000);
</script></body></html>"""


@app.route("/")
@login_required
def index():
    return Response(INDEX_HTML, mimetype="text/html")


if os.environ.get("DISABLE_WORKER") != "1":
    threading.Thread(target=auto_worker, daemon=True).start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))

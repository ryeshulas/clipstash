"""Clipstash - share an Instagram/TikTok link from your phone, save the video to your NAS."""
import hashlib
import hmac
import json
import os
import queue
import re
import secrets
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import quote

import yt_dlp
from fastapi import FastAPI, Form, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

APP_VERSION = os.getenv("APP_VERSION", "dev")
DOWNLOAD_DIR = Path(os.getenv("DOWNLOAD_DIR", "/downloads"))
CONFIG_DIR = Path(os.getenv("CONFIG_DIR", "/config"))
APP_PIN = os.getenv("APP_PIN", "").strip()
ORGANIZE = os.getenv("ORGANIZE", "platform").lower()  # platform | flat
MAX_ITEMS = int(os.getenv("MAX_ITEMS", "20"))  # cap for carousels / playlists
HISTORY_LIMIT = 200

STATIC = Path(__file__).parent / "static"
COOKIES = CONFIG_DIR / "cookies.txt"
HISTORY = CONFIG_DIR / "history.json"
YTDLP_ARCHIVE = CONFIG_DIR / "archive.txt"
GDL_ARCHIVE = CONFIG_DIR / "gallery-dl-archive.sqlite3"
TMP_DIR = DOWNLOAD_DIR / ".clipstash-tmp"

CONFIG_DIR.mkdir(parents=True, exist_ok=True)
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------- auth
_secret_file = CONFIG_DIR / "secret.key"
if not _secret_file.exists():
    _secret_file.write_text(secrets.token_hex(32))
SECRET = _secret_file.read_text().strip()
AUTH_COOKIE = "clipstash_auth"
AUTH_TOKEN = hmac.new(SECRET.encode(), APP_PIN.encode(), hashlib.sha256).hexdigest()
OPEN_PATHS = ("/login", "/manifest.webmanifest", "/sw.js", "/icons/", "/healthz")

# ---------------------------------------------------------------- jobs
jobs: dict[str, dict] = {}
order: list[str] = []
lock = threading.Lock()
work: "queue.Queue[str]" = queue.Queue()

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)
PREFERRED = re.compile(r"(instagram\.com|instagr\.am|tiktok\.com|youtube\.com/shorts|youtu\.be|facebook\.com|fb\.watch|x\.com|twitter\.com|threads\.net)", re.I)


def platform_of(url: str) -> str:
    u = url.lower()
    for key, name in (("instagr", "Instagram"), ("tiktok", "TikTok"), ("youtu", "YouTube"),
                      ("facebook", "Facebook"), ("fb.watch", "Facebook"), ("threads", "Threads"),
                      ("x.com", "X"), ("twitter", "X")):
        if key in u:
            return name
    return "Other"


def extract_url(*texts: str | None) -> str | None:
    found = []
    for t in texts:
        if t:
            found += [m.rstrip(").,!?;:]") for m in URL_RE.findall(t)]
    if not found:
        return None
    for u in found:
        if PREFERRED.search(u):
            return u
    return found[0]


def save_history():
    with lock:
        data = [jobs[i] for i in order[:HISTORY_LIMIT]]
    tmp = HISTORY.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    tmp.replace(HISTORY)


def load_history():
    if not HISTORY.exists():
        return
    try:
        data = json.loads(HISTORY.read_text())
    except Exception:
        return
    for j in data:
        jobs[j["id"]] = j
        order.append(j["id"])
        if j["status"] in ("queued", "downloading"):  # interrupted by a restart - resume
            j.update(status="queued", progress=0)
            work.put(j["id"])


def add_job(url: str) -> dict:
    job = {"id": uuid.uuid4().hex[:10], "url": url, "platform": platform_of(url), "status": "queued",
           "progress": 0, "title": "", "files": [], "error": "", "created": time.time(), "finished": None}
    with lock:
        jobs[job["id"]] = job
        order.insert(0, job["id"])
        del order[HISTORY_LIMIT:]
    save_history()
    work.put(job["id"])
    return job


def update(job_id: str, persist: bool = False, **kw):
    with lock:
        if job_id in jobs:
            jobs[job_id].update(kw)
    if persist:
        save_history()


# ---------------------------------------------------------------- downloaders
def ytdlp_template() -> str:
    title = "%(title,description).60B [%(id)s].%(ext)s"
    if ORGANIZE == "flat":
        return "%(extractor_key)s - %(uploader,channel,uploader_id|unknown)s - " + title
    return "%(extractor_key)s/%(uploader,channel,uploader_id|unknown)s/%(upload_date>%Y-%m-%d|undated)s " + title


def run_ytdlp(job_id: str, url: str) -> list[str]:
    saved: list[str] = []

    def hook(d):
        info = d.get("info_dict") or {}
        if info.get("title") and not jobs[job_id]["title"]:
            update(job_id, title=info["title"][:120])
        if d["status"] == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            if total:
                update(job_id, progress=round(d.get("downloaded_bytes", 0) * 100 / total))
        elif d["status"] == "finished":
            update(job_id, progress=100)

    def post_hook(path):
        saved.append(str(Path(path).relative_to(DOWNLOAD_DIR)) if str(path).startswith(str(DOWNLOAD_DIR)) else path)

    opts = {
        "outtmpl": {"default": ytdlp_template()},
        "paths": {"home": str(DOWNLOAD_DIR), "temp": str(TMP_DIR)},
        # Prefer H.264 MP4 so files play everywhere (Plex, phones, TVs)
        "format": "bv*[vcodec^=avc1]+ba[ext=m4a]/bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b",
        "merge_output_format": "mp4",
        "windowsfilenames": True,  # safe names over SMB
        "playlistend": MAX_ITEMS,
        "download_archive": str(YTDLP_ARCHIVE),
        "progress_hooks": [hook],
        "post_hooks": [post_hook],
        "postprocessors": [{"key": "FFmpegMetadata", "add_metadata": True}],
        "retries": 3,
        "concurrent_fragment_downloads": 4,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
    }
    if COOKIES.exists():
        opts["cookiefile"] = str(COOKIES)
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        if info and not jobs[job_id]["title"]:
            update(job_id, title=(info.get("title") or info.get("description") or "")[:120])
    return saved


def run_gallerydl(job_id: str, url: str) -> tuple[list[str], int]:
    """Fallback for photo posts, carousels and slideshows that yt-dlp can't handle."""
    exe = shutil.which("gallery-dl")
    if not exe:
        raise RuntimeError("gallery-dl not installed")
    directory = '["{category!c}"]' if ORGANIZE == "flat" else '["{category!c}", "{username|author[uniqueId]|user[username]|owner_username|\'unknown\'}"]'
    cmd = [exe, "-d", str(DOWNLOAD_DIR), "--download-archive", str(GDL_ARCHIVE),
           "--retries", "2", "--http-timeout", "20",
           "--range", f"1-{MAX_ITEMS}", "-o", f"directory={directory}", url]
    if COOKIES.exists():
        cmd[1:1] = ["--cookies", str(COOKIES)]
    update(job_id, progress=50)
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    saved, skipped = [], 0
    for line in p.stdout.splitlines():
        line = line.strip()
        if line.startswith("# "):
            skipped += 1
        elif line.startswith(str(DOWNLOAD_DIR)):
            saved.append(str(Path(line).relative_to(DOWNLOAD_DIR)))
    if p.returncode != 0 and not saved and not skipped:
        raise RuntimeError((p.stderr.strip().splitlines() or ["gallery-dl failed"])[-1])
    return saved, skipped


def friendly(err: str) -> str:
    e = err.replace("ERROR: ", "").strip()
    low = e.lower()
    if "login" in low or "cookies" in low or "rate-limit" in low or "private" in low:
        return e + " - add an Instagram/TikTok cookies.txt to the config folder (see README)."
    return e[:400]


def worker():
    while True:
        job_id = work.get()
        job = jobs.get(job_id)
        if not job or job["status"] != "queued":
            continue
        update(job_id, status="downloading", progress=0, error="", persist=True)
        url = job["url"]
        try:
            try:
                saved = run_ytdlp(job_id, url)
                if not saved:
                    update(job_id, status="skipped", error="Already saved earlier", progress=100,
                           finished=time.time(), persist=True)
                    continue
            except Exception as ytdlp_err:
                try:
                    saved, skipped = run_gallerydl(job_id, url)
                except Exception:
                    raise ytdlp_err
                if not saved:
                    if skipped:
                        update(job_id, status="skipped", error="Already saved earlier", progress=100,
                               finished=time.time(), persist=True)
                        continue
                    raise ytdlp_err
            update(job_id, status="done", progress=100, files=saved, finished=time.time(), persist=True)
        except Exception as e:  # noqa: BLE001
            update(job_id, status="error", error=friendly(str(e)), finished=time.time(), persist=True)
        finally:
            shutil.rmtree(TMP_DIR, ignore_errors=True)


load_history()
threading.Thread(target=worker, daemon=True).start()

# ---------------------------------------------------------------- web
app = FastAPI(title="Clipstash", docs_url=None, redoc_url=None)


def authed(request: Request) -> bool:
    return not APP_PIN or hmac.compare_digest(request.cookies.get(AUTH_COOKIE, ""), AUTH_TOKEN)


@app.middleware("http")
async def require_pin(request: Request, call_next):
    path = request.url.path
    if APP_PIN and not path.startswith(OPEN_PATHS) and not authed(request):
        if path.startswith("/api/"):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        nxt = path + (("?" + request.url.query) if request.url.query else "")
        return RedirectResponse("/login?next=" + quote(nxt, safe=""), status_code=303)
    return await call_next(request)


@app.get("/", response_class=HTMLResponse)
def index():
    return (STATIC / "index.html").read_text().replace("{{VERSION}}", APP_VERSION)


@app.get("/login", response_class=HTMLResponse)
def login_page(next: str = "/", bad: int = 0):
    html = (STATIC / "login.html").read_text()
    return html.replace("{{NEXT}}", quote(next, safe="/?=&%")).replace("{{BAD}}", "show" if bad else "")


@app.post("/login")
def login(request: Request, pin: str = Form(...), next: str = Form("/")):
    if not next.startswith("/") or next.startswith("//"):
        next = "/"
    if not APP_PIN or hmac.compare_digest(pin.strip(), APP_PIN):
        r = RedirectResponse(next, status_code=303)
        secure = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
        r.set_cookie(AUTH_COOKIE, AUTH_TOKEN, max_age=60 * 60 * 24 * 365, httponly=True, samesite="lax", secure=secure)
        return r
    time.sleep(1.5)  # slow down guessing
    return RedirectResponse("/login?bad=1&next=" + quote(next, safe=""), status_code=303)


@app.get("/share")
def share(title: str | None = None, text: str | None = None, url: str | None = None):
    """Android share-sheet target (see manifest.webmanifest)."""
    link = extract_url(url, text, title)
    if not link:
        return RedirectResponse("/?shared=nolink", status_code=303)
    job = add_job(link)
    return RedirectResponse(f"/?shared={job['id']}", status_code=303)


@app.post("/api/download")
async def api_download(request: Request):
    body = await request.json()
    link = extract_url(body.get("url", ""))
    if not link:
        return JSONResponse({"error": "No link found"}, status_code=400)
    return add_job(link)


@app.get("/api/jobs")
def api_jobs():
    with lock:
        data = [jobs[i] for i in order[:50]]
    return {"jobs": data, "version": APP_VERSION, "ytdlp": yt_dlp.version.__version__,
            "cookies": COOKIES.exists()}


@app.post("/api/jobs/{job_id}/retry")
def api_retry(job_id: str):
    job = jobs.get(job_id)
    if not job:
        return JSONResponse({"error": "not found"}, status_code=404)
    update(job_id, status="queued", progress=0, error="", persist=True)
    work.put(job_id)
    return jobs[job_id]


@app.post("/api/jobs/clear")
def api_clear():
    with lock:
        keep = [i for i in order if jobs[i]["status"] in ("queued", "downloading")]
        for i in order:
            if i not in keep:
                jobs.pop(i, None)
        order[:] = keep
    save_history()
    return {"ok": True}


@app.get("/manifest.webmanifest")
def manifest():
    return FileResponse(STATIC / "manifest.webmanifest", media_type="application/manifest+json")


@app.get("/sw.js")
def sw():
    return FileResponse(STATIC / "sw.js", media_type="application/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/icons/{name}")
def icons(name: str):
    f = STATIC / "icons" / Path(name).name
    return FileResponse(f) if f.exists() else JSONResponse({}, status_code=404)


@app.get("/healthz")
def health():
    return {"ok": True, "version": APP_VERSION}

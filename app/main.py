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
MAX_ITEMS = int(os.getenv("MAX_ITEMS", "20"))
# The NAS folder mounted at /downloads, only used to show full paths in the app
HOST_DOWNLOAD_PATH = (os.getenv("HOST_DOWNLOAD_PATH", "").strip().rstrip("/") or str(DOWNLOAD_DIR))  # cap for carousels / playlists
HISTORY_LIMIT = 200
IMAGE_EXT = ("jpg", "jpeg", "png", "webp", "heic", "heif", "avif", "gif")
AUDIO_EXT = {"m4a", "mp3", "aac", "opus", "ogg", "wav"}
IMAGE_PLATFORMS = {"Instagram", "TikTok", "X", "Threads"}  # posts that can hold photos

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
PREFERRED = re.compile(r"(instagram\.com|instagr\.am|tiktok\.com|youtube\.com/shorts|youtu\.be|facebook\.com|fb\.watch|x\.com|twitter\.com|threads\.net|reddit\.com|redd\.it|imdb\.com)", re.I)


def platform_of(url: str) -> str:
    u = url.lower()
    for key, name in (("instagr", "Instagram"), ("tiktok", "TikTok"), ("youtu", "YouTube"),
                      ("facebook", "Facebook"), ("fb.watch", "Facebook"), ("threads", "Threads"),
                      ("x.com", "X"), ("twitter", "X"), ("reddit", "Reddit"), ("redd.it", "Reddit"), ("imdb.com", "IMDb")):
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


REDDIT_SHORT = re.compile(r"https?://(?:(?:www|old|new|m)\.)?reddit\.com/r/[^/]+/s/\w+|https?://(?:v\.)?redd\.it/\w+", re.I)
BROWSER_UA = ("Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0 Mobile Safari/537.36")


def resolve_url(url: str) -> str:
    """Turn Reddit app share links (reddit.com/r/x/s/..., redd.it, v.redd.it) into the full post URL."""
    if not REDDIT_SHORT.match(url):
        return url
    import urllib.request
    try:
        req = urllib.request.Request(url, headers={"User-Agent": BROWSER_UA})
        with urllib.request.urlopen(req, timeout=15) as r:
            final = r.geturl()
    except Exception:  # noqa: BLE001 - downloaders get the original link and may still cope
        return url
    if "/comments/" in final or "/gallery/" in final:
        return final.split("?")[0]
    return url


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
           "progress": 0, "title": "", "files": [], "error": "", "note": "", "created": time.time(), "finished": None}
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
def ytdlp_template(plat: str = "") -> str:
    title = "%(title,description).60B [%(id)s].%(ext)s"
    if plat == "IMDb":
        return ("IMDb - " if ORGANIZE == "flat" else "IMDb/") + "%(title).80B [%(id)s].%(ext)s"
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
        "outtmpl": {"default": ytdlp_template(platform_of(url))},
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


def run_gallerydl(job_id: str, url: str, images_only: bool = False) -> tuple[list[str], int]:
    """Images from photo posts, carousels and slideshows (and a fallback for anything yt-dlp can't do)."""
    exe = shutil.which("gallery-dl")
    if not exe:
        raise RuntimeError("gallery-dl not installed")
    plat = platform_of(url)  # same folder names as yt-dlp uses
    user = ("{author|'unknown'}" if plat == "Reddit"
            else "{username|author[uniqueId]|author[name]|user[name]|owner_username|'unknown'}")
    directory = json.dumps([plat] if ORGANIZE == "flat" else [plat, user])
    cmd = [exe, "-d", str(DOWNLOAD_DIR), "--download-archive", str(GDL_ARCHIVE),
           "--retries", "2", "--http-timeout", "20",
           "--range", f"1-{MAX_ITEMS}", "-o", f"directory={directory}"]
    if images_only:
        cmd += ["--filter", "extension in " + repr(IMAGE_EXT)]
    if COOKIES.exists():
        cmd += ["--cookies", str(COOKIES)]
    cmd.append(url)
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


class FriendlyError(Exception):
    """Already worded for the user."""


def explain(err: str, url: str = "") -> str | None:
    """A plain-English reason for known failures, or None."""
    low = err.lower()
    is_x = platform_of(url) == "X" or "[twitter]" in low
    if is_x and any(k in low for k in ("unavailable", "nsfw", "login", "authorization", "suspended", "protected", "guest")):
        return ("X post unavailable without login. X hides most posts (and all sensitive or protected ones) from "
                "logged-out visitors - add x.com cookies to cookies.txt (see README) and tap Retry. "
                "Deleted posts can't be saved.")
    if (platform_of(url) == "Reddit" or "[reddit]" in low) and any(
            k in low for k in ("403", "blocked", "nsfw", "over18", "over 18", "login", "forbidden", "429")):
        return ("Reddit refused this one - it's NSFW or Reddit is limiting logged-out downloads. "
                "Add reddit.com cookies to cookies.txt (see README) and tap Retry.")
    if (platform_of(url) == "IMDb" or "[imdb]" in low) and any(k in low for k in ("202", "403", "blocked", "captcha", "forbidden")):
        return ("IMDb's bot check blocked this download. For a photo, long-press it in the IMDb app or browser, "
                "save it and share the image to Clipstash. For a trailer, share its YouTube link instead.")
    if any(k in low for k in ("certain audiences", "available to everyone", "age-restricted",
                              "age restricted", "inappropriate for some users", "sensitive")):
        return ("Age- or audience-restricted post. " +
                ("Your cookies.txt may have expired, or the account isn't 18+ - export fresh cookies and tap Retry."
                 if COOKIES.exists() else "Add a cookies.txt from a logged-in 18+ account (see README), then tap Retry."))
    if "login" in low or "cookies" in low or "rate-limit" in low or "private" in low:
        return err.replace("ERROR: ", "").strip()[:300] + " - add a cookies.txt for this site to the config folder (see README)."
    return None


def friendly(err: str, url: str = "") -> str:
    return explain(err, url) or err.replace("ERROR: ", "").strip()[:400]



def worker():
    while True:
        job_id = work.get()
        job = jobs.get(job_id)
        if not job or job["status"] != "queued":
            continue
        update(job_id, status="downloading", progress=0, error="", note="", persist=True)
        try:
            full = resolve_url(job["url"])
            if full != job["url"]:
                update(job_id, url=full)
            process(job_id, full)
        except Exception as e:  # noqa: BLE001
            msg = str(e) if isinstance(e, FriendlyError) else friendly(str(e), job["url"])
            update(job_id, status="error", error=msg, finished=time.time(), persist=True)
        finally:
            shutil.rmtree(TMP_DIR, ignore_errors=True)


def ext_of(path: str) -> str:
    return Path(path).suffix.lower().lstrip(".")


IMDB_VIDEO = re.compile(r"/(?:video|videoplayer)/(?:embed/)?(vi\d+)", re.I)


def fetch(url: str, binary: bool = False):
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": BROWSER_UA, "Accept-Language": "en-US,en;q=0.9"})
    with urllib.request.urlopen(req, timeout=20) as r:
        if r.status != 200:   # IMDb answers bots with a 202 challenge page
            raise RuntimeError(f"[imdb] HTTP {r.status} - blocked by IMDb's bot check")
        data = r.read()
    return data if binary else data.decode("utf-8", "replace")


def meta(html: str, prop: str) -> str:
    m = (re.search(rf'<meta[^>]+property="{prop}"[^>]+content="([^"]+)"', html)
         or re.search(rf'<meta[^>]+content="([^"]+)"[^>]+property="{prop}"', html))
    import html as h
    return h.unescape(m.group(1)) if m else ""


def run_imdb_image(job_id: str, url: str) -> tuple[list[str], bool]:
    """The photo you're looking at (mediaviewer), or the poster / headshot of a title or name page."""
    page = fetch(url)
    img = meta(page, "og:image")
    if not img:
        raise RuntimeError("[imdb] No image found on this page")
    img = re.sub(r"\._V1_[^/]*?(\.\w+)$", r"._V1_\1", img)   # drop size limits = full resolution
    name = re.sub(r"\s*[-|\u2013\u2014]\s*IMDb\s*$", "", meta(page, "og:title")).strip() or "IMDb image"
    ident = (re.search(r"/(rm\d+)", url) or re.search(r"/((?:tt|nm)\d+)", url))
    ident = ident.group(1) if ident else uuid.uuid4().hex[:8]
    ext = Path(img).suffix.lower() if Path(img).suffix.lower() in (".jpg", ".jpeg", ".png", ".webp") else ".jpg"
    fname = f"{safe_name(name)[:80]} [{ident}]{ext}"
    target = DOWNLOAD_DIR / ("IMDb - " + fname if ORGANIZE == "flat" else Path("IMDb") / fname)
    update(job_id, title=name[:120], progress=50)
    if target.exists():
        return [], True
    target.parent.mkdir(parents=True, exist_ok=True)
    data = fetch(img, binary=True)
    tmp = target.with_suffix(target.suffix + ".part")
    tmp.write_bytes(data)
    tmp.replace(target)
    return [str(target.relative_to(DOWNLOAD_DIR))], False


def process_imdb(job_id: str, url: str):
    m = IMDB_VIDEO.search(url)
    if m:   # trailers and clips
        files = run_ytdlp(job_id, f"https://www.imdb.com/video/{m.group(1)}/")
        if not files:
            return update(job_id, status="skipped", error="Already saved earlier", progress=100,
                          finished=time.time(), persist=True)
    else:   # photos, posters, headshots
        files, already = run_imdb_image(job_id, url.split("?")[0])
        if already:
            return update(job_id, status="skipped", error="Already saved earlier", progress=100,
                          finished=time.time(), persist=True)
    update(job_id, status="done", progress=100, files=files, finished=time.time(), persist=True)


def process(job_id: str, url: str):
    plat = platform_of(url)
    if plat == "IMDb":
        return process_imdb(job_id, url)
    files: list[str] = []
    errors: list[Exception] = []
    yt_skipped = False   # yt-dlp ran fine but saved nothing = video already in the archive
    img_skipped = 0

    # 1) Videos (yt-dlp)
    got_video = False
    had_audio = False
    try:
        vids = run_ytdlp(job_id, url)
        audio = [v for v in vids if ext_of(v) in AUDIO_EXT]
        # TikTok photo slideshows come back as audio only - drop that, the images come next
        for f in audio:
            (DOWNLOAD_DIR / f).unlink(missing_ok=True)
        vids = [v for v in vids if v not in audio]
        files += vids
        got_video = bool(vids)
        had_audio = bool(audio)
        yt_skipped = not vids and not audio
    except Exception as e:  # noqa: BLE001
        errors.append(e)

    # 2) Images (gallery-dl) - photo posts, carousels (incl. mixed photo+video), slideshows
    reel_only = plat == "Instagram" and re.search(r"/reels?/", url)
    want_images = not reel_only and (plat in IMAGE_PLATFORMS or not got_video)
    note = ""
    if want_images:
        update(job_id, progress=50)
        try:
            # images only when yt-dlp already has the video; otherwise let gallery-dl grab everything
            imgs, img_skipped = run_gallerydl(job_id, url, images_only=got_video or yt_skipped or had_audio)
            files += imgs
        except Exception as e:  # noqa: BLE001
            if got_video:
                low = str(e).lower()
                if "login" in low or "cookie" in low or "rate" in low:
                    note = "Video saved. Any photos in this post need Instagram cookies (see README)."
            else:
                errors.append(e)

    if files:
        update(job_id, status="done", progress=100, files=files, note=note, finished=time.time(), persist=True)
    elif yt_skipped or img_skipped:
        update(job_id, status="skipped", error="Already saved earlier", progress=100,
               finished=time.time(), persist=True)
    else:
        if not errors:
            raise FriendlyError("Nothing to save in this post")
        for e in errors:
            if (msg := explain(str(e), url)):
                raise FriendlyError(msg)
        raise FriendlyError(friendly(str(errors[0]), url))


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
        # SameSite=None over HTTPS so the cookie rides along when Android POSTs shared files to /share
        r.set_cookie(AUTH_COOKIE, AUTH_TOKEN, max_age=60 * 60 * 24 * 365, httponly=True,
                     samesite="none" if secure else "lax", secure=secure)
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


def safe_name(name: str) -> str:
    name = Path(name or "").name
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip(" .") or f"shared-{int(time.time())}"
    return name[:150]


async def save_uploads(uploads) -> dict | None:
    """Files shared straight from the phone (Gallery, screenshots, any app that shares the image itself)."""
    uploads = [u for u in uploads if getattr(u, "filename", None)]
    if not uploads:
        return None
    day = time.strftime("%Y-%m-%d")
    folder = DOWNLOAD_DIR / "Phone" / day if ORGANIZE != "flat" else DOWNLOAD_DIR / "Phone"
    folder.mkdir(parents=True, exist_ok=True)
    saved = []
    for up in uploads:
        target = folder / safe_name(up.filename)
        stem, suffix, n = target.stem, target.suffix, 1
        while target.exists():
            target = folder / f"{stem} ({n}){suffix}"
            n += 1
        with open(target, "wb") as out:
            shutil.copyfileobj(up.file, out, 1024 * 1024)
        saved.append(str(target.relative_to(DOWNLOAD_DIR)))
    kinds = [ext_of(f) for f in saved]
    imgs = sum(k in IMAGE_EXT for k in kinds)
    other = len(saved) - imgs
    title = ", ".join(p for p in (f"{imgs} photo{'s' * (imgs != 1)}" if imgs else "",
                                   f"{other} video{'s' * (other != 1)}" if other else "") if p) + " from phone"
    job = {"id": uuid.uuid4().hex[:10], "url": "", "platform": "Phone", "status": "done", "progress": 100,
           "title": title, "files": saved, "error": "", "note": "", "created": time.time(), "finished": time.time()}
    with lock:
        jobs[job["id"]] = job
        order.insert(0, job["id"])
        del order[HISTORY_LIMIT:]
    save_history()
    return job


@app.post("/share")
async def share_post(request: Request):
    """Share target for files and links (Android sends files as multipart POST)."""
    form = await request.form()
    job = await save_uploads(form.getlist("media"))
    link = extract_url(form.get("url"), form.get("text"), form.get("title"))
    if link:
        job = add_job(link)
    if not job:
        return RedirectResponse("/?shared=nolink", status_code=303)
    return RedirectResponse(f"/?shared={job['id']}", status_code=303)


@app.post("/api/upload")
async def api_upload(request: Request):
    form = await request.form()
    job = await save_uploads(form.getlist("media"))
    return job or JSONResponse({"error": "No files"}, status_code=400)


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
            "cookies": COOKIES.exists(), "base": HOST_DOWNLOAD_PATH}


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

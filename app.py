#!/usr/bin/env python3
"""
VideoVault — Web-based Video Downloader
Run: python3 app.py  →  http://localhost:5173
"""

import os, re, threading, webbrowser, uuid
from flask import Flask, request, jsonify, send_from_directory
import yt_dlp

app = Flask(__name__, static_folder="static", static_url_path="")

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
      "AppleWebKit/605.1.15 (KHTML, like Gecko) "
      "Version/17.0 Safari/605.1.15")

BASE_OPTS = {
    "quiet": True,
    "no_warnings": True,
    "socket_timeout": 20,
    "retries": 2,
    "http_headers": {"User-Agent": UA},
}

RES_MAP = {
    "best":  "bestvideo+bestaudio/best",
    "4320p": "bestvideo[height<=4320]+bestaudio/best",
    "2160p": "bestvideo[height<=2160]+bestaudio/best",
    "1440p": "bestvideo[height<=1440]+bestaudio/best",
    "1080p": "bestvideo[height<=1080]+bestaudio/best",
    "720p":  "bestvideo[height<=720]+bestaudio/best",
    "480p":  "bestvideo[height<=480]+bestaudio/best",
    "360p":  "bestvideo[height<=360]+bestaudio/best",
    "240p":  "bestvideo[height<=240]+bestaudio/best",
    "144p":  "bestvideo[height<=144]+bestaudio/best",
    "worst": "worstvideo+worstaudio/worst",
}

# ── Job store ─────────────────────────────────────────────────────────────────
jobs = {}
cancel_flags = set()   # job IDs that have been cancelled
job_lock = threading.Lock()

def new_job(jid):
    with job_lock:
        jobs[jid] = {"status": "starting", "progress": 0,
                     "speed": "", "eta": "", "filename": "",
                     "done_count": 0, "total_count": 0,
                     "log": [], "error": None}

def update_job(jid, **kw):
    with job_lock:
        if jid in jobs:
            jobs[jid].update(kw)

def append_log(jid, msg):
    with job_lock:
        if jid in jobs:
            jobs[jid]["log"].append(msg)

def get_job(jid):
    with job_lock:
        return dict(jobs.get(jid, {}))

def clean(s):
    return re.sub(r"\x1b\[[0-9;]*m", "", s or "").strip()

def fmt_dur(secs):
    if not secs: return ""
    secs = int(secs)
    h, m, s = secs // 3600, (secs % 3600) // 60, secs % 60
    return f"{h}:{m:02}:{s:02}" if h else f"{m}:{s:02}"

def friendly_error(msg):
    if "Sign in" in msg or "bot" in msg.lower() or "cookies" in msg.lower():
        return "YouTube requires sign-in. Try adding browser cookies or use a different video."
    if "Private" in msg: return "This video is private."
    if "unavailable" in msg.lower(): return "Video unavailable or region-locked."
    return msg

def extract_formats(fmts):
    seen, result = set(), []
    for f in fmts:
        ext = f.get("ext", "?")
        res = f.get("resolution") or f.get("format_note", "audio only")
        key = (res, ext)
        if key in seen: continue
        seen.add(key)
        vcodec = f.get("vcodec", "none")
        acodec = f.get("acodec", "none")
        result.append({
            "id": f.get("format_id", "?"), "ext": ext, "res": res,
            "height": f.get("height") or 0, "fps": f.get("fps") or "",
            "tbr": round(f.get("tbr") or 0),
            "has_v": bool(vcodec and vcodec != "none"),
            "has_a": bool(acodec and acodec != "none"),
        })
    result.sort(key=lambda x: -x["tbr"])
    return result


# ── Routes ────────────────────────────────────────────────────────────────────
@app.route("/")
def index():
    return send_from_directory("static", "index.html")


def _is_channel_url(url):
    """Detect YouTube channel / user / handle URLs."""
    import re
    return bool(re.search(
        r'youtube\.com/(@[^/?]+|channel/[^/?]+|user/[^/?]+|c/[^/?]+)',
        url, re.I))

def _normalize_channel_url(url):
    """Append /videos to channel URLs so we get the uploads tab."""
    import re
    url = url.split('?')[0].rstrip('/')
    if not url.endswith('/videos'):
        url += '/videos'
    return url

def _parse_entry(e, idx):
    """Convert a yt-dlp flat entry dict into our simplified format."""
    vid_id = e.get('id', '')
    thumb  = ''
    if e.get('thumbnails'):
        thumb = e['thumbnails'][-1].get('url', '')
    if not thumb:
        thumb = e.get('thumbnail', '')
    if not thumb and vid_id:
        thumb = f'https://i.ytimg.com/vi/{vid_id}/mqdefault.jpg'

    vid_url = (e.get('url') or e.get('webpage_url') or
               (f'https://www.youtube.com/watch?v={vid_id}' if vid_id else ''))

    return {
        'index':    idx,
        'id':       vid_id,
        'url':      vid_url,
        'title':    e.get('title') or e.get('id') or f'Video {idx}',
        'duration': e.get('duration_string') or fmt_dur(e.get('duration')),
        'thumb':    thumb,
        'uploader': e.get('uploader') or e.get('channel') or '',
    }

def _flatten_entries(raw_entries):
    """
    yt-dlp sometimes returns nested entries (channel -> tabs -> videos).
    Walk up to 2 levels deep to collect actual video entries.
    """
    videos = []
    for e in (raw_entries or []):
        if not e:
            continue
        if e.get('_type') == 'playlist' or 'entries' in e:
            # nested tab/playlist — go one level deeper
            for sub in (e.get('entries') or []):
                if sub and sub.get('id'):
                    videos.append(sub)
        elif e.get('id'):
            videos.append(e)
    return videos


@app.route("/api/info", methods=["POST"])
def fetch_info():
    data = request.get_json(force=True)
    url  = (data.get("url") or "").strip()
    if not url:
        return jsonify({"error": "No URL provided"}), 400

    # For channel URLs, force the /videos tab so we get all uploads
    is_channel = _is_channel_url(url)
    fetch_url  = _normalize_channel_url(url) if is_channel else url

    try:
        flat_opts = {
            **BASE_OPTS,
            "extract_flat": True,   # True = fully flatten all nested playlists
            "ignoreerrors": True,
        }
        with yt_dlp.YoutubeDL(flat_opts) as ydl:
            flat = ydl.extract_info(fetch_url, download=False)
    except Exception as e:
        return jsonify({"error": friendly_error(str(e))}), 400

    if flat is None:
        return jsonify({"error": "Could not fetch info — try adding /videos to the URL"}), 400

    # ── Single video ──────────────────────────────────────────
    if "entries" not in flat:
        fmts = extract_formats(flat.get("formats", []))
        return jsonify({
            "type":     "video",
            "title":    flat.get("title", "Unknown"),
            "thumb":    flat.get("thumbnail", ""),
            "duration": flat.get("duration_string") or fmt_dur(flat.get("duration")),
            "uploader": flat.get("uploader") or flat.get("channel", ""),
            "formats":  fmts,
        })

    # ── Playlist / Channel ────────────────────────────────────
    raw      = flat.get("entries") or []
    # Handle nested structure (channel tabs)
    videos   = _flatten_entries(raw)

    # If still nested (e.g. only tab-level entries), try going deeper
    if not videos:
        for tab in raw:
            if tab and tab.get('entries'):
                videos = _flatten_entries(tab['entries'])
                if videos:
                    break

    entries = [_parse_entry(e, i+1) for i, e in enumerate(videos)]

    playlist_title = (flat.get('title') or flat.get('channel') or
                      flat.get('uploader') or 'Playlist')

    return jsonify({
        "type":    "playlist",
        "title":   playlist_title,
        "count":   len(entries),
        "entries": entries,
    })


@app.route("/api/download", methods=["POST"])
def start_download():
    data    = request.get_json(force=True)
    # Accept either a list of URLs or a single URL
    urls    = data.get("urls") or ([data["url"]] if data.get("url") else [])
    fmt     = data.get("format", "best")
    mode    = data.get("mode", "video")
    ext     = data.get("ext", "mp4")
    out_dir = os.path.expanduser(data.get("outDir") or "~/Downloads")

    if not urls:
        return jsonify({"error": "No URLs"}), 400

    jid = str(uuid.uuid4())[:8]
    new_job(jid)
    update_job(jid, total_count=len(urls))
    os.makedirs(out_dir, exist_ok=True)

    if mode == "audio":
        fmt_str   = "bestaudio/best"
        postprocs = [{"key": "FFmpegExtractAudio",
                      "preferredcodec": ext if ext in ("mp3","m4a","opus","flac","wav") else "mp3",
                      "preferredquality": "320"}]
    else:
        fmt_str   = RES_MAP.get(fmt, RES_MAP["best"])
        postprocs = [{"key": "FFmpegVideoConvertor", "preferedformat": ext}]

    total = len(urls)
    done_count   = [0]
    # Track filenames that have finished to detect when BOTH streams of a
    # video/audio pair are done (YouTube sends two "finished" events per video)
    finished_ids = set()

    def progress_hook(d):
        # Raising inside the hook immediately aborts yt-dlp
        if jid in cancel_flags:
            raise Exception("Download cancelled by user")
        status = d.get("status")
        if status == "downloading":
            pct_str = clean(d.get("_percent_str", "0%")).replace("%", "")
            try:   pct = float(pct_str)
            except: pct = 0
            overall = ((done_count[0] + pct / 100) / total) * 100
            update_job(jid, status="downloading",
                       progress=round(overall, 1),
                       speed=clean(d.get("_speed_str", "")),
                       eta=clean(d.get("_eta_str", "")),
                       filename=os.path.basename(d.get("filename", "")))
        elif status == "finished":
            # yt-dlp fires "finished" once per stream (video + audio separately).
            # Use info_dict's 'id' to detect when a full video is truly complete.
            info  = d.get("info_dict", {})
            vid_id = info.get("id") or d.get("filename", "")
            if vid_id in finished_ids:
                # Second stream for this video — the real finish
                finished_ids.discard(vid_id)
                done_count[0] += 1
                title = info.get("title") or os.path.basename(d.get("filename",""))
                update_job(jid, done_count=done_count[0], status="processing")
                append_log(jid, f"✓ [{done_count[0]}/{total}] {title}")
            else:
                # First stream (video-only or audio-only) — wait for second
                finished_ids.add(vid_id)

    ydl_opts = {
        **BASE_OPTS,
        "format":         fmt_str,
        "outtmpl":        os.path.join(out_dir, "%(title)s.%(ext)s"),
        "progress_hooks": [progress_hook],
        "postprocessors": postprocs,
        "ignoreerrors":   True,
        "noplaylist":     True,
    }

    def worker():
        try:
            append_log(jid, f"⬇ Queued {total} video(s)  —  {fmt_str}")
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download(urls)
            if jid in cancel_flags:
                cancel_flags.discard(jid)
                update_job(jid, status="cancelled")
                append_log(jid, "🚫 Download cancelled.")
            else:
                update_job(jid, status="done", progress=100)
                append_log(jid, f"✅ All done! Saved to: {out_dir}")
        except Exception as e:
            msg = str(e)
            if "cancelled" in msg.lower():
                update_job(jid, status="cancelled")
                append_log(jid, "🚫 Download cancelled.")
            else:
                update_job(jid, status="error", error=msg)
                append_log(jid, f"❌ {msg}")
        finally:
            cancel_flags.discard(jid)

    threading.Thread(target=worker, daemon=True).start()
    return jsonify({"job_id": jid})


@app.route("/api/status/<jid>")
def job_status(jid):
    j = get_job(jid)
    if not j:
        return jsonify({"error": "not found"}), 404
    return jsonify(j)


@app.route("/api/cancel/<jid>", methods=["POST"])
def cancel_job(jid):
    cancel_flags.add(jid)
    update_job(jid, status="cancelling")
    append_log(jid, "🚫 Cancelling… (stops after current video finishes)")
    return jsonify({"ok": True})


if __name__ == "__main__":
    print("\n╔══════════════════════════════════════════╗")
    print("║   VideoVault  →  http://localhost:5173   ║")
    print("╚══════════════════════════════════════════╝\n")
    webbrowser.open("http://localhost:5173")
    app.run(port=5173, debug=False, threaded=True)
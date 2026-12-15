import json
import os
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import yt_dlp

PORT = int(os.environ.get("PORT") or os.environ.get("YT_SERVER_PORT", "8787"))
TEMP_DIR = os.path.join(tempfile.gettempdir(), "carvio_yt_server")
os.makedirs(TEMP_DIR, exist_ok=True)

_FILES: dict[str, dict] = {}
_FILES_LOCK = threading.Lock()
_JOBS: dict[str, dict] = {}
_JOBS_LOCK = threading.Lock()


def _cleanup_expired_files():
    while True:
        time.sleep(60)
        now = time.time()
        with _FILES_LOCK:
            expired = [k for k, v in _FILES.items() if now - v["created"] > 900]
            for k in expired:
                path = _FILES.pop(k)["path"]
                try:
                    if os.path.exists(path):
                        os.remove(path)
                except OSError:
                    pass


def _register_file(path: str, mime: str) -> tuple[str, int]:
    token = uuid.uuid4().hex
    size = os.path.getsize(path)
    with _FILES_LOCK:
        _FILES[token] = {"path": path, "mime": mime, "created": time.time()}
    return token, size


def _yt_opts(outtmpl: str, fmt: str, progress_hook=None) -> dict:
    opts = {
        "format": fmt,
        "outtmpl": outtmpl,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "geo_bypass": True,
        "nocheckcertificate": True,
        "js_runtimes": {"node": {}},
        "remote_components": ["ejs:github"],
        "extractor_args": {
            "youtube": {
                "player_client": ["tv_embedded", "web_safari", "ios", "android", "web"],
            }
        },
    }
    cookies_env = os.environ.get("YT_COOKIES", "").strip()
    if cookies_env:
        cookies_path = os.path.join(TEMP_DIR, "cookies.txt")
        if not os.path.exists(cookies_path):
            with open(cookies_path, "w", encoding="utf-8") as cf:
                cf.write(cookies_env)
        opts["cookiefile"] = cookies_path
    if progress_hook is not None:
        opts["progress_hooks"] = [progress_hook]
    return opts


def _format_speed(bps) -> str:
    if not bps or bps <= 0:
        return ""
    if bps >= 1024 * 1024:
        return f"{bps / (1024 * 1024):.1f} MB/s"
    return f"{bps / 1024:.0f} KB/s"


def _run_prepare_job(job_id: str, url: str, media_type: str, quality: str):
    def update_job(**kwargs):
        with _JOBS_LOCK:
            if job_id in _JOBS:
                _JOBS[job_id].update(kwargs)

    try:
        with yt_dlp.YoutubeDL(_yt_opts(os.path.join(TEMP_DIR, f"{job_id}_probe"), "best")) as ydl:
            info = ydl.extract_info(url, download=False)

        title = (info.get("title") or "YouTube Video").strip()
        author = (info.get("uploader") or info.get("channel") or "YouTube").strip()
        duration = int(info.get("duration") or 0)
        thumbnail = info.get("thumbnail") or ""

        update_job(
            status="downloading",
            title=title,
            author=author,
            duration=duration,
            thumbnail=thumbnail,
            progress=0.0,
        )

        if media_type == "audio":
            fmt = "139/bestaudio[ext=m4a]/bestaudio" if quality == "128k" else "140/bestaudio[ext=m4a]/bestaudio"
            outtmpl = os.path.join(TEMP_DIR, f"{job_id}_audio.%(ext)s")

            def on_audio_progress(d):
                if d.get("status") == "downloading":
                    total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                    done = d.get("downloaded_bytes") or 0
                    prog = (done / total) if total > 0 else 0.0
                    size_mb = f"{total / (1024 * 1024):.1f} MB" if total > 0 else ""
                    spd = _format_speed(d.get("speed"))
                    update_job(
                        status="downloading",
                        progress=min(1.0, max(0.0, prog)),
                        size_text=size_mb,
                        speed_text=spd,
                    )

            with yt_dlp.YoutubeDL(_yt_opts(outtmpl, fmt, on_audio_progress)) as ydl:
                res = ydl.extract_info(url, download=True)
                audio_path = ydl.prepare_filename(res)
            ext = os.path.splitext(audio_path)[1].lstrip(".").lower() or "m4a"
            token, size = _register_file(audio_path, "audio/mp4" if ext == "m4a" else "audio/webm")
            update_job(
                status="ready",
                progress=1.0,
                size_text=f"{size / (1024 * 1024):.1f} MB",
                audio_url=f"/file/{token}",
                audio_size=size,
                audio_ext=ext,
            )
            return

        target_height = 1080 if quality == "1080p" else 720
        video_fmt = (
            f"bestvideo[ext=mp4][vcodec^=avc1][height<={target_height}]/"
            f"bestvideo[ext=mp4][height<={target_height}]/"
            f"bestvideo[height<={target_height}]/bestvideo"
        )
        audio_fmt = "140/bestaudio[ext=m4a]/bestaudio"

        v_tmpl = os.path.join(TEMP_DIR, f"{job_id}_video.%(ext)s")
        a_tmpl = os.path.join(TEMP_DIR, f"{job_id}_audio.%(ext)s")

        def on_video_progress(d):
            if d.get("status") == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                done = d.get("downloaded_bytes") or 0
                prog = (done / total) * 0.85 if total > 0 else 0.0
                size_mb = f"{total / (1024 * 1024):.1f} MB" if total > 0 else ""
                spd = _format_speed(d.get("speed"))
                update_job(
                    status="downloading",
                    progress=min(0.85, max(0.0, prog)),
                    size_text=size_mb,
                    speed_text=spd,
                )

        def on_video_audio_progress(d):
            if d.get("status") == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                done = d.get("downloaded_bytes") or 0
                prog = 0.85 + ((done / total) * 0.15 if total > 0 else 0.0)
                spd = _format_speed(d.get("speed"))
                update_job(
                    status="downloading",
                    progress=min(1.0, max(0.85, prog)),
                    speed_text=spd,
                )

        with yt_dlp.YoutubeDL(_yt_opts(v_tmpl, video_fmt, on_video_progress)) as ydl:
            v_res = ydl.extract_info(url, download=True)
            video_path = ydl.prepare_filename(v_res)

        with yt_dlp.YoutubeDL(_yt_opts(a_tmpl, audio_fmt, on_video_audio_progress)) as ydl:
            a_res = ydl.extract_info(url, download=True)
            audio_path = ydl.prepare_filename(a_res)

        v_ext = os.path.splitext(video_path)[1].lstrip(".").lower() or "mp4"
        a_ext = os.path.splitext(audio_path)[1].lstrip(".").lower() or "m4a"
        v_token, v_size = _register_file(video_path, "video/mp4" if v_ext == "mp4" else "video/webm")
        a_token, a_size = _register_file(audio_path, "audio/mp4" if a_ext == "m4a" else "audio/webm")

        update_job(
            status="ready",
            progress=1.0,
            size_text=f"{(v_size + a_size) / (1024 * 1024):.1f} MB",
            video_url=f"/file/{v_token}",
            video_size=v_size,
            video_ext=v_ext,
            audio_url=f"/file/{a_token}",
            audio_size=a_size,
            audio_ext=a_ext,
        )
    except Exception as e:
        update_job(status="error", error=str(e))


def prepare_download(url: str, media_type: str, quality: str) -> dict:
    job_id = uuid.uuid4().hex
    with yt_dlp.YoutubeDL(_yt_opts(os.path.join(TEMP_DIR, f"{job_id}_probe"), "best")) as ydl:
        info = ydl.extract_info(url, download=False)

    title = (info.get("title") or "YouTube Video").strip()
    author = (info.get("uploader") or info.get("channel") or "YouTube").strip()
    duration = int(info.get("duration") or 0)
    thumbnail = info.get("thumbnail") or ""

    if media_type == "audio":
        fmt = "139/bestaudio[ext=m4a]/bestaudio" if quality == "128k" else "140/bestaudio[ext=m4a]/bestaudio"
        outtmpl = os.path.join(TEMP_DIR, f"{job_id}_audio.%(ext)s")
        with yt_dlp.YoutubeDL(_yt_opts(outtmpl, fmt)) as ydl:
            res = ydl.extract_info(url, download=True)
            audio_path = ydl.prepare_filename(res)
        ext = os.path.splitext(audio_path)[1].lstrip(".").lower() or "m4a"
        token, size = _register_file(audio_path, "audio/mp4" if ext == "m4a" else "audio/webm")
        return {
            "title": title,
            "author": author,
            "duration": duration,
            "thumbnail": thumbnail,
            "audio_url": f"/file/{token}",
            "audio_size": size,
            "audio_ext": ext,
        }

    target_height = 1080 if quality == "1080p" else 720
    video_fmt = (
        f"bestvideo[ext=mp4][vcodec^=avc1][height<={target_height}]/"
        f"bestvideo[ext=mp4][height<={target_height}]/"
        f"bestvideo[height<={target_height}]/bestvideo"
    )
    audio_fmt = "140/bestaudio[ext=m4a]/bestaudio"

    v_tmpl = os.path.join(TEMP_DIR, f"{job_id}_video.%(ext)s")
    a_tmpl = os.path.join(TEMP_DIR, f"{job_id}_audio.%(ext)s")

    with yt_dlp.YoutubeDL(_yt_opts(v_tmpl, video_fmt)) as ydl:
        v_res = ydl.extract_info(url, download=True)
        video_path = ydl.prepare_filename(v_res)

    with yt_dlp.YoutubeDL(_yt_opts(a_tmpl, audio_fmt)) as ydl:
        a_res = ydl.extract_info(url, download=True)
        audio_path = ydl.prepare_filename(a_res)

    v_ext = os.path.splitext(video_path)[1].lstrip(".").lower() or "mp4"
    a_ext = os.path.splitext(audio_path)[1].lstrip(".").lower() or "m4a"
    v_token, v_size = _register_file(video_path, "video/mp4" if v_ext == "mp4" else "video/webm")
    a_token, a_size = _register_file(audio_path, "audio/mp4" if a_ext == "m4a" else "audio/webm")

    return {
        "title": title,
        "author": author,
        "duration": duration,
        "thumbnail": thumbnail,
        "video_url": f"/file/{v_token}",
        "video_size": v_size,
        "video_ext": v_ext,
        "audio_url": f"/file/{a_token}",
        "audio_size": a_size,
        "audio_ext": a_ext,
    }


class YtServerHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        print(f"[yt_server] {self.address_string()} - {format % args}", flush=True)

    def _send_json(self, code: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            self._send_json(200, {"status": "ok"})
            return

        if parsed.path == "/start":
            qs = parse_qs(parsed.query)
            url = (qs.get("url") or [""])[0].strip()
            media_type = (qs.get("type") or ["video"])[0].strip().lower()
            quality = (qs.get("quality") or ["720p"])[0].strip().lower()
            if not url:
                self._send_json(400, {"error": "Missing url parameter"})
                return
            job_id = uuid.uuid4().hex
            with _JOBS_LOCK:
                _JOBS[job_id] = {
                    "status": "analyzing",
                    "progress": 0.0,
                    "title": "",
                    "size_text": "",
                    "speed_text": "",
                }
            threading.Thread(
                target=_run_prepare_job,
                args=(job_id, url, media_type, quality),
                daemon=True,
            ).start()
            self._send_json(200, {"job_id": job_id})
            return

        if parsed.path.startswith("/status/"):
            job_id = parsed.path[len("/status/"):].strip()
            with _JOBS_LOCK:
                job = _JOBS.get(job_id)
                payload = dict(job) if job else None
            if not payload:
                self._send_json(404, {"error": "Job not found"})
                return
            self._send_json(200, payload)
            return

        if parsed.path == "/prepare":
            qs = parse_qs(parsed.query)
            url = (qs.get("url") or [""])[0].strip()
            media_type = (qs.get("type") or ["video"])[0].strip().lower()
            quality = (qs.get("quality") or ["720p"])[0].strip().lower()
            if not url:
                self._send_json(400, {"error": "Missing url parameter"})
                return
            try:
                result = prepare_download(url, media_type, quality)
                self._send_json(200, result)
            except Exception as e:
                self._send_json(500, {"error": str(e)})
            return

        if parsed.path.startswith("/file/"):
            token = parsed.path[len("/file/"):].strip()
            with _FILES_LOCK:
                entry = _FILES.get(token)
            if not entry or not os.path.exists(entry["path"]):
                self._send_json(404, {"error": "File not found or expired"})
                return
            path = entry["path"]
            size = os.path.getsize(path)
            range_header = self.headers.get("Range")
            if range_header and range_header.startswith("bytes="):
                spec = range_header[len("bytes="):].strip()
                parts = spec.split("-", 1)
                start = int(parts[0]) if parts[0] else 0
                end = int(parts[1]) if len(parts) > 1 and parts[1] else size - 1
                end = min(end, size - 1)
                length = max(0, end - start + 1)
                self.close_connection = True
                self.send_response(206)
                self.send_header("Content-Type", entry["mime"])
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Content-Length", str(length))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Connection", "close")
                self.end_headers()
                with open(path, "rb") as f:
                    f.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = f.read(min(128 * 1024, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
                self.wfile.flush()
                return

            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", entry["mime"])
            self.send_header("Content-Length", str(size))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Connection", "close")
            self.end_headers()
            with open(path, "rb") as f:
                while True:
                    chunk = f.read(128 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            self.wfile.flush()
            return

        self._send_json(404, {"error": "Not found"})


if __name__ == "__main__":
    threading.Thread(target=_cleanup_expired_files, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), YtServerHandler)
    print(f"Carvio yt-dlp server listening on http://0.0.0.0:{PORT}", flush=True)
    server.serve_forever()

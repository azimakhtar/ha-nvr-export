"""NVR Export: HTTP API + sidebar panel.

POST /api/clip  {"camera": "2" | "CAM 02" | alias, "start": "18:05" | "yesterday 18:05" | ...,
                 "duration": "5m", "end": optional, "title": optional, "upload": true}
  -> queues a job: download from the NVR -> save to /share/nvr_clips -> upload to YouTube
POST /api/join  {"clips": [{"camera": "1", "start": "...", "end": "...", "text": optional}, ...], "title": optional}
                or {"jobs": [ids of saved clips]}  -> one captioned video, joined in order (join.py)
POST /api/jobs/<id>/upload  (send a saved clip or joined video to YouTube)
GET  /api/jobs, /api/cameras, /api/status
POST /api/youtube/connect
GET  /api/preview?camera=2&start=...  (one still frame from the recording)
GET  /api/file/<name>  (play a saved clip)
GET  /api/setup, POST /api/setup/discover|test|save, POST /api/youtube/credentials  (setup screens)
"""
import json
import logging
import os
import shutil
import threading
import time
import subprocess
import traceback
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from queue import Queue
from zoneinfo import ZoneInfo

import requests

import setup as cfg
from join import JoinError, join, range_text
from nvr import NVR, NVRError, probe
from timeparse import TimeError, parse_duration, parse_end, parse_start
from youtube import YouTube, YouTubeError

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("nvr_export")
VERSION = ""  # filled in at start-up from the Supervisor

JOBS_FILE = "/data/jobs.json"
NAMES_FILE = "/data/camera_names.json"  # friendly names set in the panel, by camera number
CLIPS = "/share/nvr_clips"
HERE = os.path.dirname(os.path.abspath(__file__))


opt: dict = {}
TZ = "UTC"
nvr = None  # NVR, once the recorder is set up
yt = YouTube("", "")


def apply_settings():
    """(Re)build the NVR and YouTube clients from the current settings."""
    global opt, TZ, nvr, yt
    old_client = yt.client_id
    opt = cfg.load()
    TZ = (opt.get("timezone") or "").strip() or cfg.ha_timezone() or "UTC"
    try:
        ZoneInfo(TZ)
    except Exception:  # noqa: BLE001
        TZ = "UTC"
    nvr = None
    if cfg.nvr_ready(opt):
        try:
            nvr = NVR(opt["nvr_host"], opt.get("nvr_rtsp_port") or 558, opt["nvr_username"],
                      opt["nvr_password"], opt.get("nvr_http_port") or 80)
        except NVRError as e:
            log.error("%s", e)
    yt = YouTube(opt.get("youtube_client_id"), opt.get("youtube_client_secret"))
    if old_client and yt.client_id and old_client != yt.client_id:
        yt.forget()  # a sign-in belongs to the Google app that made it
    _cams_cache["at"] = 0


def need_nvr():
    if not nvr:
        raise NVRError("The recorder isn't set up yet: open the panel and follow the setup steps")
    return nvr


queue: Queue = Queue()
join_queue: Queue = Queue()  # joining is slow, so it never holds up ordinary clips
nvr_lock = threading.Lock()  # one download at a time
jobs: dict = {}
jobs_lock = threading.Lock()
_cams_cache = {"at": 0, "cams": []}


# ---------- helpers ----------
def cameras():
    if time.time() - _cams_cache["at"] > 600 or not _cams_cache["cams"]:
        _cams_cache["cams"] = need_nvr().cameras()
        _cams_cache["at"] = time.time()
    return _cams_cache["cams"]


def load_names():
    try:
        with open(NAMES_FILE) as f:
            return {str(k): str(v) for k, v in json.load(f).items() if str(v).strip()}
    except (OSError, ValueError):
        return {}


def save_name(number, name):
    names = load_names()
    name = " ".join(str(name or "").split())[:40]
    if name:
        names[str(int(number))] = name
    else:
        names.pop(str(int(number)), None)
    tmp = NAMES_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(names, f, indent=1)
    os.replace(tmp, NAMES_FILE)
    return names


def display_name(cam):
    """'Drive (CAM 02)' when the camera has a friendly name, else 'CAM 02'."""
    label = load_names().get(str(cam["number"]))
    return f"{label} ({cam['name']})" if label else cam["name"]


def aliases():
    """camera_aliases ['driveway=2', 'front door=6'] -> {'driveway': '2', 'front door': '6'}.
    Friendly names set in the panel count as aliases too."""
    out = {v.lower(): k for k, v in load_names().items()}
    for a in opt.get("camera_aliases") or []:
        if "=" in a:
            k, v = a.split("=", 1)
            out[k.strip().lower()] = v.strip()
    return out


def cameras_with_aliases():
    al = aliases()
    out = []
    for c in cameras():
        names = [k for k, v in al.items() if _matches(c, v)]
        label = load_names().get(str(c["number"]), "")
        out.append({**c, "aliases": [n for n in names if n != label.lower()], "label": label})
    return out


def _matches(cam, text):
    s = str(text).strip().lower()
    if cam["name"].lower() == s:
        return True
    rest = s.replace("camera", "").replace("cam", "").replace(" ", "")
    return rest.isdigit() and int(rest) == cam["number"]


def resolve_cameras(value):
    """A list, or text like '2,6', '2 and 6', 'driveway + front door' -> [camera, ...]"""
    if isinstance(value, (list, tuple)):
        parts = [str(v) for v in value]
    else:
        s = str(value or "")
        for sep in (" and ", "+", "&", ";", "|"):
            s = s.replace(sep, ",")
        parts = s.split(",")
    out = []
    for p in (p.strip() for p in parts):
        if p:
            c = resolve_camera(p)
            if c not in out:
                out.append(c)
    if not out:
        raise ValueError("No camera given")
    return out


def resolve_camera(text):
    """'2', 'cam 2', 'CAM 02', a camera's NVR name, or an alias from camera_aliases ('drive=2')."""
    s = str(text or "").strip()
    if not s:
        raise ValueError("No camera given")
    s = aliases().get(s.lower(), s)
    cams = cameras()
    for c in cams:
        if c["name"].lower() == s.lower():
            return c
    rest = s.lower().replace("camera", "").replace("cam", "").replace(" ", "")
    if rest.isdigit():
        n = int(rest)
        for c in cams:
            if c["number"] == n:
                return c
    names = ", ".join(c["name"] for c in cams if c["on"])
    raise ValueError(f"Unknown camera {text!r}. Cameras: {names}")


def save_jobs():
    with jobs_lock:
        recent = sorted(jobs.values(), key=lambda j: j["created"], reverse=True)[:100]
        tmp = JOBS_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(recent, f)
        os.replace(tmp, JOBS_FILE)


def update(job, **kw):
    with jobs_lock:
        job.update(kw)
    save_jobs()


def friendly_error(e):
    """Turn a technical error into one plain sentence for the clips list and notifications."""
    t = str(e)
    low = t.lower()
    if "no picture recorded" in low or "404" in low or "not found" in low or "no recording" in low:
        return "There's no recording on the NVR for that camera and time."
    if "401" in low or "unauthor" in low or "password" in low or "login" in low:
        return "The NVR didn't accept the sign-in. Check the username and password in Settings."
    if "timed out" in low or "timeout" in low:
        return "The NVR took too long to answer. Try again in a minute."
    if "connection" in low or "refused" in low or "unreachable" in low or "reset" in low:
        return "Couldn't reach the NVR. Check it's switched on and on the network, then try again."
    if "quota" in low or "uploadlimitexceeded" in low:
        return "YouTube's daily upload limit has been reached. The clip is saved here; try the upload tomorrow."
    if "youtube" in low or "google" in low or "invalid_grant" in low:
        return "YouTube didn't accept the upload. Reconnect YouTube from the button at the top, then try again."
    if isinstance(e, JoinError) and not low.startswith("ffmpeg"):
        return t
    if "future" in low or "at least 1 second" in low or "limited to" in low:
        return t
    return "Something went wrong getting this clip. Try again, and if it keeps happening, restart the add-on."


PANEL_URL = ""


def notify(title, message, key=None):
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return
    h = {"Authorization": f"Bearer {token}"}
    base = "http://supervisor/core/api/services"
    try:
        body = message + (f"\n\n[Open NVR Export]({PANEL_URL})" if PANEL_URL else "")
        requests.post(f"{base}/persistent_notification/create", headers=h, timeout=10,
                      json={"title": title, "message": body,
                            "notification_id": f"nvr_export_{key or int(time.time())}"})
        svc = (opt.get("notify_service") or "").strip()
        if svc:
            domain, _, name = svc.partition(".")
            requests.post(f"{base}/{domain}/{name}", headers=h, timeout=10,
                          json={"title": title, "message": message})
        requests.post("http://supervisor/core/api/events/nvr_export_done", headers=h, timeout=10,
                      json={"title": title, "message": message})
    except Exception as e:  # noqa: BLE001
        log.warning("Couldn't notify Home Assistant: %s", e)


def make_thumb(path, at):
    """A small picture from the clip for the clips list. Optional: returns '' if it fails."""
    out = path[:-4] + ".jpg"
    try:
        subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y", "-ss", f"{at:.1f}",
                        "-i", path, "-frames:v", "1", "-vf", "scale=320:-2", "-q:v", "5", out],
                       timeout=60, check=True)
        return os.path.basename(out)
    except Exception as e:  # noqa: BLE001
        log.warning("Couldn't make a thumbnail: %s", e)
        return ""


def cleanup():
    days = int(opt.get("keep_days", 7))
    if days <= 0 or not os.path.isdir(CLIPS):
        return
    cutoff = time.time() - days * 86400
    for name in os.listdir(CLIPS):
        p = os.path.join(CLIPS, name)
        if os.path.isfile(p) and os.path.getmtime(p) < cutoff:
            os.remove(p)
            log.info("Removed old clip %s", name)


# ---------- jobs ----------
# Downloads use the NVR's BackupChannel (as Wisenet Viewer), which gives every recorded
# frame. Every clip is checked before it is uploaded (quality_check).
PAD_BEFORE, PAD_AFTER = 3, 2  # seconds fetched either side of the requested clip


def new_jobs(body):
    """One clip per camera, all for the same start..end."""
    cams = resolve_cameras(body.get("cameras") or body.get("camera"))
    made = [new_job({**body, "camera": c["number"]}, cam=c) for c in cams]
    return {"jobs": made, "label": " + ".join(j["label"] for j in made)}


def clip_times(body):
    start = parse_start(body.get("start"), TZ)
    if body.get("end"):
        end = parse_end(body["end"], start, TZ)
    else:
        end = start + parse_duration(body.get("duration") or opt.get("default_duration") or "5m")
    length = end - start
    if length.total_seconds() < 1:
        raise ValueError("The clip must be at least 1 second long")
    if length > timedelta(minutes=int(opt.get("max_duration_minutes", 60))):
        raise ValueError(f"Clips are limited to {opt.get('max_duration_minutes', 60)} minutes (max_duration_minutes)")
    if end > datetime.now(ZoneInfo(TZ)):
        raise ValueError("That clip runs into the future: pick an earlier time or a shorter duration")
    return start, end


def new_job(body, cam=None):
    cam = cam or resolve_camera(body.get("camera"))
    start, end = clip_times(body)
    upload = body.get("upload", opt.get("youtube_upload", True))
    upload = (str(upload).lower() not in ("false", "0", "no", "off") and bool(opt.get("youtube_upload", True))
              and yt.connected)
    label = f"{display_name(cam)} · {when_text(start, end)}"
    job = {"id": uuid.uuid4().hex[:8], "created": time.time(), "camera": cam["name"],
           "channel": cam["channel"], "start": start.isoformat(), "end": end.isoformat(),
           "label": label, "title": (body.get("title") or "").strip() or f"CCTV {label}",
           "upload": upload, "state": "queued", "progress": 0, "message": "Waiting",
           "file": "", "video_url": "", "info": {}}
    with jobs_lock:
        jobs[job["id"]] = job
    save_jobs()
    queue.put(job["id"])
    return job


MAX_JOIN_CLIPS, MAX_JOIN_SECONDS = 30, 600


def new_join(body):
    """One video made of several clips: either saved clips by job id (put in time order), or
    cameras and times, kept in the order given."""
    parts = []
    if body.get("jobs"):
        for jid in dict.fromkeys(body["jobs"]):
            with jobs_lock:
                j = dict(jobs.get(jid) or {})
            if not j.get("file_name") or j.get("kind") == "join" or j.get("state") not in ("done", "check"):
                raise ValueError("Pick clips that have finished downloading")
            parts.append({"camera": j["camera"], "channel": j["channel"], "start": j["start"], "end": j["end"],
                          "file_name": j["file_name"], "first": j["info"].get("first_frame_utc"), "text": ""})
        parts.sort(key=lambda c: datetime.fromisoformat(c["start"]))
    else:
        for c in body.get("clips") or []:
            cam = resolve_camera(c.get("camera"))
            start, end = clip_times(c)
            parts.append({"camera": cam["name"], "channel": cam["channel"], "start": start.isoformat(),
                          "end": end.isoformat(), "text": " ".join(str(c.get("text") or "").split())[:60]})
    if not parts:
        raise ValueError("Pick the clips to join")
    if len(parts) > MAX_JOIN_CLIPS:
        raise ValueError(f"A joined video is limited to {MAX_JOIN_CLIPS} clips")
    times = [(datetime.fromisoformat(c["start"]), datetime.fromisoformat(c["end"])) for c in parts]
    if sum((b - a).total_seconds() for a, b in times) > MAX_JOIN_SECONDS:
        raise ValueError(f"A joined video is limited to {MAX_JOIN_SECONDS // 60} minutes of footage")
    start, end = min(a for a, _ in times), max(b for _, b in times)
    label = f"Joined video · {when_text(start, end)}"
    title = " ".join(str(body.get("title") or "").split())[:80]
    job = {"id": uuid.uuid4().hex[:8], "created": time.time(), "kind": "join", "camera": "", "parts": parts,
           "start": start.isoformat(), "end": end.isoformat(), "label": label, "heading": title,
           "title": title or f"CCTV {label}", "upload": False, "state": "queued", "progress": 0,
           "message": "Waiting", "file": "", "video_url": "", "info": {}}
    with jobs_lock:
        jobs[job["id"]] = job
    save_jobs()
    join_queue.put(job["id"])
    return job


def when_text(start, end):
    """The one way dates are written: 'Sat 12 Dec, 09:38:47 – 09:43:47'."""
    return f"{start:%a} {start.day} {start:%b}, {start:%H:%M:%S} – {end:%H:%M:%S}"


def quality_check(info, cam, want_seconds):
    """(ok, warning). A camera set to record Full frames must come back near its
    frame rate with no long gaps, or the clip is not uploaded."""
    warn = []
    try:
        expect = float(cam.get("fps") or 0)
    except ValueError:
        expect = 0
    full = (cam.get("normal_mode") or "Full").lower().startswith("full")
    ok = True
    if not info.get("width") or not info.get("frames"):
        return False, "The downloaded file has no picture in it."
    if full and expect and info["fps"] < expect * 0.7:
        ok = False
        warn.append(f"It came back at {info['fps']:g} frames a second, but this camera records {expect:g}.")
    if full and info.get("largest_gap", 0) > 1.0:
        ok = False
        warn.append(f"There's a {info['largest_gap']:g} second gap in the video.")
    left = info.get("holes_left", 0)
    if left:
        warn.append(f"{left} short {'gap' if left == 1 else 'gaps'} couldn't be filled after several tries: the picture may smear "
                    "for a moment there.")
    if not full:
        warn.append("This camera only saves about 1 picture a second when nothing is moving "
                    "(a setting on the NVR), so quiet parts look jumpy.")
    if info.get("span", info.get("duration", 0)) < want_seconds * 0.9:
        warn.append(f"The NVR only had {info.get('span', 0):.0f} of the {want_seconds:.0f} seconds you asked for.")
    return ok, " ".join(warn)


def run_job(job):
    start, end = datetime.fromisoformat(job["start"]), datetime.fromisoformat(job["end"])
    os.makedirs(CLIPS, exist_ok=True)
    fname = f"{job['camera'].replace(' ', '')}_{start:%Y-%m-%d_%H%M%S}_{int((end - start).total_seconds())}s.mp4"
    path = os.path.join(CLIPS, fname)
    cam = next((c for c in cameras() if c["channel"] == job["channel"]), {})
    update(job, state="downloading", message="Downloading full quality from the NVR")
    # Fetch a little either side so the first and last requested seconds are always complete
    # (a clip has to begin on a key frame, and those come every ~2 s).
    pad_start = start - timedelta(seconds=PAD_BEFORE)
    pad_end = min(end + timedelta(seconds=PAD_AFTER), datetime.now(ZoneInfo(TZ)))
    with nvr_lock:
        stats = need_nvr().download(job["channel"], pad_start, pad_end, path, codec=cam.get("codec", ""),
                             progress=lambda p: update(job, progress=round(p * (50 if job["upload"] else 100))))
    info = {**probe(path), **stats}
    size_mb = os.path.getsize(path) / 1e6
    thumb = make_thumb(path, min(PAD_BEFORE + 1, max(0, info.get("duration", 0) - 0.5)))
    ok, warn = quality_check(info, cam, (end - start).total_seconds())  # judged on what was asked for
    spec = f"{info['width']}×{info['height']} · {info['fps']:g} fps · {size_mb:.0f} MB"
    update(job, file=f"/share/nvr_clips/{fname}", file_name=fname, thumb=thumb, warning=warn,
           info={**info, "size_mb": round(size_mb, 1)}, spec=spec,
           progress=50 if job["upload"] else 100, message="Saved")
    if not ok:
        update(job, state="check", progress=100,
               message="Saved, but it didn't upload because the video looks incomplete. Play it to check.")
        notify(f"Clip saved: {job['label']}", f"It wasn't uploaded to YouTube because the video looks incomplete. "
               f"{warn}", key=job["id"])
        return
    if not job["upload"]:
        update(job, state="done", message=f"Saved · {spec}")
        notify(f"Clip ready: {job['label']}", "Saved on Home Assistant. Play or download it from NVR Export.",
               key=job["id"])
        return
    upload_job(job)


def description(job):
    start, end = datetime.fromisoformat(job["start"]), datetime.fromisoformat(job["end"])
    times = f"From: {start:%A %d %B %Y %H:%M:%S} ({TZ})\nTo:   {end:%H:%M:%S}\n"
    if job.get("kind") == "join":
        return (f"{times}{len(job['parts'])} recordings joined in order. Captions and title cards were added, "
                "and the video was re-encoded to join them.")
    info = job["info"]
    return (f"Camera: {job['camera']} (NVR channel {job['channel'] + 1})\n{times}"
            f"(includes {PAD_BEFORE}s before and {PAD_AFTER}s after, so nothing at the edges is missed)\n"
            f"Original NVR recording, {info['width']}x{info['height']} {info['codec']} "
            f"{info['fps']} fps, not re-encoded.")


def upload_job(job):
    """Sends a saved clip or joined video to YouTube."""
    update(job, state="uploading", progress=50, message="Uploading to YouTube")
    vid = yt.upload(os.path.join(CLIPS, job["file_name"]), job["title"], description(job),
                    opt.get("youtube_privacy", "private"), opt.get("youtube_playlist_id", ""),
                    progress=lambda p: update(job, progress=50 + round(p * 50)))
    url = f"https://youtu.be/{vid}"
    update(job, state="done", progress=100, video_url=url,
           message="Saved and uploaded to YouTube. YouTube can take a few minutes to show it in full quality.")
    notify(f"Clip ready: {job['label']}", f"Saved on Home Assistant and uploaded to YouTube as a "
           f"{opt.get('youtube_privacy', 'private')} video: {url}", key=job["id"])


def request_upload(job):
    if not yt.connected:
        raise ValueError("Connect YouTube first")
    if job.get("video_url"):
        raise ValueError("That's already on YouTube")
    if not job.get("file_name") or job["state"] not in ("done", "check"):
        raise ValueError("That clip isn't ready yet")
    if not os.path.isfile(os.path.join(CLIPS, job["file_name"])):
        raise ValueError("This clip has been tidied away, so it can't be uploaded")
    update(job, state="uploading", progress=50, message="Waiting to upload", send=True)
    (join_queue if job.get("kind") == "join" else queue).put(job["id"])
    return job


def run_join(job):
    """Fetches each part into a temporary folder and joins them. Saved clips are only ever read."""
    if shutil.disk_usage(CLIPS).free < 3e9:
        raise JoinError("There isn't enough free space on Home Assistant to join a video")
    tmp = os.path.join(CLIPS, f".join-{job['id']}")
    os.makedirs(tmp)
    parts, warn, ready = job["parts"], [], []
    try:
        for i, p in enumerate(parts):
            start, end = datetime.fromisoformat(p["start"]), datetime.fromisoformat(p["end"])
            cam = next((c for c in cameras() if c["channel"] == p["channel"]), {})
            name = load_names().get(str(p["channel"] + 1)) or p["camera"]
            update(job, state="downloading", progress=round(40 * i / len(parts)),
                   message=f"Getting clip {i + 1} of {len(parts)}")
            saved = os.path.join(CLIPS, p["file_name"]) if p.get("file_name") and p.get("first") else ""
            if saved and os.path.isfile(saved):
                path, first = saved, p["first"]
                length = probe(path)["duration"]
            else:
                path = os.path.join(tmp, f"clip{i}.mp4")
                try:
                    with nvr_lock:
                        stats = need_nvr().download(
                            p["channel"], start - timedelta(seconds=PAD_BEFORE),
                            min(end + timedelta(seconds=PAD_AFTER), datetime.now(ZoneInfo(TZ))), path,
                            codec=cam.get("codec", ""))
                except NVRError as e:
                    log.warning("Join %s: %s %s: %s", job["id"], name, p["start"], e)
                    warn.append(f"{name} at {start:%H:%M:%S} is missing. {friendly_error(e)}")
                    continue
                info = {**probe(path), **stats}
                first = info["first_frame_utc"] or (start - timedelta(seconds=PAD_BEFORE)).isoformat()
                length = info["duration"]
                ok, w = quality_check(info, cam, (end - start).total_seconds())
                if not ok:
                    warn.append(f"{name} at {start:%H:%M:%S}: {w}")
            offset = max(0.0, (start - datetime.fromisoformat(first)).total_seconds())
            start = max(start, datetime.fromisoformat(first).astimezone(start.tzinfo))  # keeps the clock right
            end = min(end, start + timedelta(seconds=length - offset))
            if (end - start).total_seconds() < 0.5:
                warn.append(f"{name} at {start:%H:%M:%S} is missing. The NVR kept nothing for that moment.")
                continue
            ready.append({"path": path, "offset": offset, "start": start, "end": end, "camera": name,
                          "text": p.get("text", "")})
        if not ready:
            raise JoinError("There's no recording on the NVR for any of those clips.")
        update(job, state="joining", progress=40, message="Joining the clips into one video")
        a = datetime.fromisoformat(job["start"])
        fname = f"Joined_{a:%Y-%m-%d_%H%M%S}_{job['id']}.mp4"
        path = os.path.join(CLIPS, fname)
        join(ready, path, tmp, title=job.get("heading", ""), progress=lambda p: update(job, progress=40 + round(p * 58)))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    info = probe(path)
    size_mb = os.path.getsize(path) / 1e6
    spec = f"{info['width']}×{info['height']} · {info['duration']:.0f} seconds · {size_mb:.0f} MB"
    update(job, state="check" if warn else "done", progress=100, file=f"/share/nvr_clips/{fname}", file_name=fname,
           thumb=make_thumb(path, 5), info={**info, "size_mb": round(size_mb, 1)}, spec=spec, warning=" ".join(warn),
           message=f"Saved · {spec}")
    notify(f"Video ready: {range_text(ready)}", "Your clips are joined into one video. Play or download it from NVR Export."
           + (f" {' '.join(warn)}" if warn else ""), key=job["id"])


def worker(source, run):
    while True:
        jid = source.get()
        job = jobs.get(jid)
        if not job:
            continue
        try:
            if job.pop("send", False):
                upload_job(job)
            else:
                run(job)
        except Exception as e:  # noqa: BLE001
            if not isinstance(e, (NVRError, YouTubeError, TimeError, JoinError, ValueError)):
                log.error("Job %s crashed:\n%s", jid, traceback.format_exc())
            else:
                log.warning("Job %s failed: %s", jid, e)
            msg = friendly_error(e)
            if job.get("file_name") and isinstance(e, YouTubeError):
                update(job, state="check", message=f"Saved on Home Assistant, but not on YouTube. {msg}")
            else:
                update(job, state="failed", message=msg)
            notify(f"Couldn't {'make' if job.get('kind') == 'join' else 'get'} {'video' if job.get('kind') == 'join' else 'clip'}: {job['label']}", msg, key=job["id"])
        try:
            cleanup()
        except Exception as e:  # noqa: BLE001
            log.warning("Cleanup failed: %s", e)


# ---------- HTTP ----------
class Handler(BaseHTTPRequestHandler):
    server_version = "nvr-export"

    def log_message(self, fmt, *args):  # quieter logs
        if not self.path.startswith("/api/jobs"):
            log.info("%s %s", self.command, self.path)

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else (json.dumps(body) if ctype == "application/json" else body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if "text" in ctype or "json" in ctype else ""))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _file(self, name):
        """Serve a saved clip, with Range support so the browser can play and seek it."""
        if "/" in name or ".." in name or not name.endswith((".mp4", ".jpg")):
            return self._send(400, {"error": "bad name"})
        if name.endswith(".jpg"):
            path = os.path.join(CLIPS, name)
            if not os.path.isfile(path):
                return self._send(404, {"error": "no picture"})
            with open(path, "rb") as f:
                return self._send(200, f.read(), "image/jpeg")
        path = os.path.join(CLIPS, name)
        if not os.path.isfile(path):
            return self._send(404, {"error": "This clip has been tidied away (clips are kept for keep_days days)."})
        size = os.path.getsize(path)
        start, end = 0, size - 1
        rng = self.headers.get("Range", "")
        if rng.startswith("bytes="):
            a, _, b = rng[6:].partition("-")
            start = int(a) if a else max(0, size - int(b))
            end = int(b) if a and b else size - 1
        length = end - start + 1
        self.send_response(206 if rng else 200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if rng:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            left = length
            while left > 0:
                chunk = f.read(min(1 << 20, left))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    break
                left -= len(chunk)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        raw = self.rfile.read(n)
        try:
            return json.loads(raw)
        except ValueError:
            raise ValueError("Body must be JSON")

    def do_GET(self):
        p = self.path.split("?")[0].rstrip("/") or "/"
        try:
            if p in ("/", "/index.html"):
                with open(os.path.join(HERE, "index.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html")
            if p == "/api/jobs":
                with jobs_lock:
                    js = sorted(jobs.values(), key=lambda j: j["created"], reverse=True)[:30]
                return self._send(200, js)
            if p == "/api/preview":
                from urllib.parse import parse_qs, urlparse
                q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
                cam = resolve_camera(q.get("camera"))
                at = parse_start(q.get("start"), TZ)
                if q.get("end"):
                    at = parse_end(q["end"], at, TZ)
                elif q.get("duration"):
                    at = at + parse_duration(q["duration"]) - timedelta(seconds=1)
                try:
                    return self._send(200, need_nvr().frame_at(cam["channel"], at), "image/jpeg")
                except NVRError as e:
                    return self._send(404, {"error": str(e)})
            if p.startswith("/api/file/"):
                return self._file(p.rsplit("/", 1)[1])
            if p.startswith("/api/snapshot/"):
                n = int(p.rsplit("/", 1)[1])
                return self._send(200, need_nvr().snapshot(n - 1), "image/jpeg")
            if p == "/api/cameras":
                return self._send(200, cameras_with_aliases())
            if p == "/api/status":
                return self._send(200, {"youtube": yt.status(), "upload_enabled": bool(opt.get("youtube_upload", True)),
                                        "timezone": TZ, "now": datetime.now(ZoneInfo(TZ)).isoformat(), "version": VERSION,
                                        "default_duration": opt.get("default_duration", "5m"),
                                        "setup": {**cfg.public(opt), "nvr_ready": bool(nvr)}})
            if p == "/api/setup":
                return self._send(200, {**cfg.public(opt), "nvr_ready": bool(nvr), "timezone": TZ})
            return self._send(404, {"error": "not found"})
        except Exception as e:  # noqa: BLE001
            return self._send(500, {"error": str(e)})

    def do_POST(self):
        p = self.path.split("?")[0].rstrip("/")
        try:
            if p == "/api/clip":
                return self._send(200, new_jobs(self._body()))
            if p == "/api/join":
                return self._send(200, new_join(self._body()))
            if p.startswith("/api/jobs/") and p.endswith("/upload"):
                with jobs_lock:
                    job = jobs.get(p.split("/")[3])
                if not job:
                    return self._send(404, {"error": "That clip isn't in the list any more"})
                return self._send(200, request_upload(job))
            if p == "/api/names":
                b = self._body()
                save_name(b.get("number"), b.get("name"))
                return self._send(200, cameras_with_aliases())
            if p.startswith("/api/jobs/") and p.endswith("/note"):
                jid = p.split("/")[3]
                with jobs_lock:
                    job = jobs.get(jid)
                if not job:
                    return self._send(404, {"error": "That clip isn't in the list any more"})
                update(job, note=str(self._body().get("note") or "").strip()[:300])
                return self._send(200, job)
            if p == "/api/youtube/connect":
                return self._send(200, yt.start_sign_in())
            if p == "/api/setup/discover":
                return self._send(200, cfg.discover([opt.get("nvr_host", "")]))
            if p == "/api/setup/test":
                b = self._body()
                pw = b.get("password") or (opt.get("nvr_password") if b.get("host") == opt.get("nvr_host") else "")
                res = cfg.test_connection(b.get("host"), b.get("username"), pw, int(b.get("http_port") or 80))
                if res["ok"]:  # a working login is saved straight away
                    cfg.save(nvr_host=b.get("host").strip(), nvr_username=b.get("username"), nvr_password=pw,
                             nvr_http_port=int(b.get("http_port") or 80), nvr_rtsp_port=res["rtsp_port"])
                    apply_settings()
                return self._send(200, res)
            if p == "/api/setup/save":
                b = self._body()
                cfg.save(**{k: v for k, v in b.items() if k in ("setup_done",)})
                apply_settings()
                return self._send(200, cfg.public(opt))
            if p == "/api/youtube/credentials":
                b = self._body()
                cid, sec = (b.get("client_id") or "").strip(), (b.get("client_secret") or "").strip()
                if not cid.endswith(".apps.googleusercontent.com"):
                    raise ValueError("That doesn't look like a Google client ID: it ends in .apps.googleusercontent.com")
                if not sec and not opt.get("youtube_client_secret"):
                    raise ValueError("Paste the client secret too")
                cfg.save(youtube_client_id=cid, **({"youtube_client_secret": sec} if sec else {}))
                apply_settings()
                return self._send(200, yt.start_sign_in())
            return self._send(404, {"error": "not found"})
        except (ValueError, TimeError, NVRError, YouTubeError) as e:
            return self._send(400, {"error": str(e)})
        except Exception as e:  # noqa: BLE001
            log.error(traceback.format_exc())
            return self._send(500, {"error": str(e)})


def stdin_listener():
    """Home Assistant's hassio.addon_stdin service sends one JSON request per line, e.g.
    {"cameras": "Driveway, Garage", "start": "yesterday 18:05", "duration": "5m"}."""
    import sys
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            body = json.loads(line)
            if isinstance(body, str):
                body = json.loads(body)
            log.info("Request from Home Assistant: %s", new_jobs(body)["label"])
        except Exception as e:  # noqa: BLE001
            log.error("Couldn't run the request from Home Assistant (%s): %s", line[:200], e)
            notify("Couldn't start that clip", f"Home Assistant asked for a clip, but: {friendly_error(e)}")


def main():
    apply_settings()
    threading.Thread(target=stdin_listener, daemon=True).start()
    try:
        with open(JOBS_FILE) as f:
            for j in json.load(f):
                if j["state"] in ("queued", "downloading", "joining", "uploading"):
                    j.update(state="failed", message="This was stopped when the add-on restarted. Ask for it again.")
                jobs[j["id"]] = j
    except (OSError, ValueError):
        pass
    if nvr:
        try:
            d = nvr.device_info()
            log.info("Recorder %s (%s) at %s, %d cameras", d.get("Model"), d.get("FirmwareVersion"),
                     opt["nvr_host"], len(cameras()))
        except Exception as e:  # noqa: BLE001
            log.error("Can't reach the recorder yet: %s", e)
    else:
        log.info("Not set up yet: open NVR Export in the sidebar")
    if os.path.isdir(CLIPS):
        for name in os.listdir(CLIPS):  # left behind if a join was cut off by a restart
            if name.startswith(".join-"):
                shutil.rmtree(os.path.join(CLIPS, name), ignore_errors=True)
    threading.Thread(target=worker, args=(queue, run_job), daemon=True).start()
    threading.Thread(target=worker, args=(join_queue, run_join), daemon=True).start()
    log.info("Listening on :8099, time zone %s, YouTube %s", TZ, "connected" if yt.connected else "not connected")
    global VERSION, PANEL_URL
    VERSION = cfg.addon_version()
    slug = cfg.addon_slug()
    PANEL_URL = f"/hassio/ingress/{slug}" if slug else ""
    ThreadingHTTPServer(("0.0.0.0", 8099), Handler).serve_forever()


if __name__ == "__main__":
    main()

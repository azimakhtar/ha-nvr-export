"""Talks to a Hanwha Wisenet (Samsung) recorder.

- Camera names come from SUNAPI over HTTP (digest login).
- Clips come from the NVR's BackupChannel, requested the way Wisenet Viewer
  exports (see backup.py): every recorded frame, video copied untouched.
- PlaybackChannel (which thins some cameras to key frames) is only used for
  single preview stills.
  Channels count from 0 (CAM 01 = 0).
"""
import json
import logging
import re
import subprocess
import threading
import time
from datetime import datetime, timezone
from urllib.parse import quote

import requests
from requests.auth import HTTPDigestAuth

import backup

_still_slots = threading.BoundedSemaphore(2)  # NVR playback sessions used for preview stills
_still_lock = threading.Lock()
_still_cache = {}

log = logging.getLogger("nvr")


class NVRError(RuntimeError):
    pass


class NVR:
    def __init__(self, host, rtsp_port, username, password, http_port=80):
        if not (host and username and password):
            raise NVRError("The recorder isn't set up yet: open the panel and follow the setup steps")
        self.host, self.rtsp_port, self.http_port = host, int(rtsp_port), int(http_port or 80)
        self.username, self.password = username, password

    @property
    def web(self):
        return f"http://{self.host}:{self.http_port}" if self.http_port != 80 else f"http://{self.host}"

    # ---------- SUNAPI ----------
    def _cgi(self, path):
        r = requests.get(f"{self.web}/stw-cgi/{path}",
                         auth=HTTPDigestAuth(self.username, self.password), timeout=15)
        if r.status_code == 401:
            raise NVRError("The recorder rejected the login: check the username and password in Settings")
        r.raise_for_status()
        out = {}
        for line in r.text.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
        return out

    def snapshot(self, channel):
        """A current JPEG from one camera (via the NVR), for picking cameras."""
        r = requests.get(f"{self.web}/stw-cgi/video.cgi",
                         params={"msubmenu": "snapshot", "action": "view", "Channel": channel},
                         auth=HTTPDigestAuth(self.username, self.password), timeout=15)
        r.raise_for_status()
        if not r.headers.get("Content-Type", "").startswith("image/"):
            raise NVRError("The NVR didn't send a picture")
        return r.content

    def device_info(self):
        return self._cgi("system.cgi?msubmenu=deviceinfo&action=view")

    def cameras(self):
        """[{number: 1, channel: 0, name: 'CAM 01', on: True, resolution: '1920x1080'}]"""
        src = self._cgi("media.cgi?msubmenu=videosource&action=view")
        try:
            rec = self._cgi("recording.cgi?msubmenu=general&action=view")
        except Exception:  # noqa: BLE001 - names are enough
            rec = {}
        try:
            reg = self._cgi("media.cgi?msubmenu=cameraregister&action=view")
        except Exception:  # noqa: BLE001
            reg = {}
        cams = []
        for k, v in src.items():
            m = re.fullmatch(r"Channel\.(\d+)\.Name", k)
            if not m:
                continue
            ch = int(m[1])
            state = src.get(f"Channel.{ch}.State", "")
            cams.append({"number": ch + 1, "channel": ch, "name": v,
                         "on": state.lower() == "on",
                         "resolution": rec.get(f"Channel.{ch}.Resolution", ""),
                         "fps": rec.get(f"Channel.{ch}.FrameRate", ""),
                         "codec": rec.get(f"Channel.{ch}.Codec", ""),
                         "normal_mode": rec.get(f"Channel.{ch}.NormalMode", ""),
                         "event_mode": rec.get(f"Channel.{ch}.EventMode", ""),
                         "profile": rec.get(f"Channel.{ch}.SourceProfile", ""),
                         "mbps": rec.get(f"Channel.{ch}.FullFrameBandWidth", ""),
                         "model": reg.get(f"Channel.{ch}.Model", ""),
                         "ip": reg.get(f"Channel.{ch}.IPAddress", "")})
        return sorted(cams, key=lambda c: c["channel"])

    # ---------- footage ----------
    def playback_url(self, channel, start_utc: datetime, end_utc: datetime, hide=False):
        f = lambda d: d.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")  # noqa: E731
        pw = "***" if hide else quote(self.password, safe="")
        return (f"rtsp://{quote(self.username, safe='')}:{pw}@{self.host}:{self.rtsp_port}"
                f"/PlaybackChannel/{channel}/media.smp/start={f(start_utc)}&end={f(end_utc)}")

    def download(self, channel, start, end, out_path, progress=None, codec=""):
        """Saves start..end of `channel` to out_path (MP4) at full quality, the way
        Wisenet Viewer exports. Returns stats (frames, fps, largest gap, ...)."""
        if not codec:
            codec = next((c["codec"] for c in self.cameras() if c["channel"] == channel), "")
        hevc = "265" in codec or "hevc" in codec.lower()
        try:
            return backup.fetch(self.host, self.rtsp_port, self.username, self.password, channel,
                                start, end, out_path, hevc, progress=progress)
        except backup.BackupError as e:
            raise NVRError(str(e)) from e
        except (OSError, EOFError) as e:
            raise NVRError(f"Lost the connection to the NVR: {e}") from e

    def _pick_streams(self, channel, start, end):
        """The NVR's playback announces every codec it could send (HEVC, H.264,
        MPEG4, MJPEG, several audio types) but only one video track carries the
        recording: the one ffprobe finds a picture size for."""
        r = subprocess.run(["ffprobe", "-v", "error", "-rtsp_transport", "tcp", "-timeout", "20000000",
                            "-show_entries", "stream=index,codec_type,codec_name,width,height,sample_rate",
                            "-of", "json", self.playback_url(channel, start, end)],
                           capture_output=True, text=True, timeout=90)
        try:
            streams = json.loads(r.stdout or "{}").get("streams", [])
        except ValueError:
            streams = []
        video = [s for s in streams if s.get("codec_type") == "video" and s.get("width")]
        audio = [s for s in streams if s.get("codec_type") == "audio" and int(s.get("sample_rate") or 0) > 0]
        if not video:
            raise NVRError("No recording on the NVR for that camera/time")
        best = max(video, key=lambda s: s["width"] * s["height"])
        log.info("Using %s %sx%s (stream %s)%s", best["codec_name"], best["width"], best["height"], best["index"],
                 f" + audio {audio[0]['codec_name']}" if audio else "")
        self._vcodec = best["codec_name"]
        return best["index"], (audio[0]["index"] if audio else None)

    def frame_at(self, channel, at):
        """One JPEG from the recording at `at` (for the preview step).
        The NVR only serves a few playback sessions at once, so stills are
        fetched one or two at a time, retried once, and cached."""
        key = (channel, at.isoformat())
        with _still_lock:
            if key in _still_cache:
                return _still_cache[key]
        last = None
        for attempt in range(2):
            with _still_slots:
                try:
                    jpg = self._frame_at(channel, at)
                    with _still_lock:
                        _still_cache[key] = jpg
                        while len(_still_cache) > 64:
                            _still_cache.pop(next(iter(_still_cache)))
                    return jpg
                except (NVRError, subprocess.TimeoutExpired) as e:
                    last = e
            time.sleep(1.5)
        raise NVRError(str(last) if isinstance(last, NVRError) else "The NVR didn't answer in time")

    def _frame_at(self, channel, at):
        from datetime import timedelta
        end = at + timedelta(seconds=4)
        v, _ = self._pick_streams(channel, at, end)
        r = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error",
                            "-rtsp_transport", "tcp", "-timeout", "20000000",
                            "-i", self.playback_url(channel, at, end), "-map", f"0:{v}",
                            "-frames:v", "1", "-vf", "scale='min(1280,iw)':-2", "-q:v", "4",
                            "-f", "image2", "-c:v", "mjpeg", "pipe:1"],
                           capture_output=True, timeout=60)
        if r.returncode != 0 or len(r.stdout) < 1000:
            raise NVRError("No picture recorded at that time")
        return r.stdout


def probe(path):
    """Width, height, codec, duration and real frame rate of a saved clip."""
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets",
                        "-show_entries", "stream=codec_name,width,height,nb_read_packets:format=duration",
                        "-of", "default=nw=1", path], capture_output=True, text=True, timeout=120)
    info = dict(l.split("=", 1) for l in r.stdout.splitlines() if "=" in l)
    dur = float(info.get("duration", 0) or 0)
    frames = int(info.get("nb_read_packets", 0) or 0)
    return {"codec": info.get("codec_name", ""), "width": int(info.get("width", 0) or 0),
            "height": int(info.get("height", 0) or 0), "duration": dur,
            "frames": frames, "fps": round(frames / dur, 1) if dur > 0 else 0}

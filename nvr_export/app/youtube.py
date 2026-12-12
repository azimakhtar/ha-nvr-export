"""YouTube sign-in (Google's device flow: you type a short code at
google.com/device once) and resumable uploads.

Needs an OAuth client of type "TVs and Limited Input devices" with the
YouTube Data API v3 enabled. The refresh token is kept in /data, which only
this add-on can read.
"""
import json
import logging
import os
import threading
import time

import requests

log = logging.getLogger("youtube")

TOKEN_FILE = "/data/youtube_token.json"
# Device flow only allows the full "youtube" scope (it includes uploading).
SCOPE = "https://www.googleapis.com/auth/youtube"
CHUNK = 16 * 1024 * 1024


class YouTubeError(RuntimeError):
    pass


class YouTube:
    def __init__(self, client_id, client_secret):
        self.client_id, self.client_secret = client_id or "", client_secret or ""
        self._access = None
        self._access_until = 0
        self.pending = None  # {"user_code", "verification_url", "expires"} during sign-in
        self.last_error = ""
        self._lock = threading.Lock()

    # ---------- state ----------
    @property
    def configured(self):
        return bool(self.client_id and self.client_secret)

    def _token(self):
        try:
            with open(TOKEN_FILE) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def forget(self):
        """Drop the saved sign-in (it belongs to the Google app that made it)."""
        self.pending, self._access, self._access_until = None, None, 0
        try:
            os.remove(TOKEN_FILE)
        except OSError:
            pass

    @property
    def connected(self):
        return bool(self._token().get("refresh_token"))

    def status(self):
        t = self._token()
        return {"configured": self.configured, "connected": bool(t.get("refresh_token")),
                "channel": t.get("channel", ""), "pending": self.pending,
                "error": self.last_error}

    # ---------- sign-in ----------
    def start_sign_in(self):
        if not self.configured:
            raise YouTubeError("Add your Google client ID and secret first (YouTube set-up in the panel)")
        r = requests.post("https://oauth2.googleapis.com/device/code",
                          data={"client_id": self.client_id, "scope": SCOPE}, timeout=20)
        if r.status_code != 200:
            raise YouTubeError(f"Google refused the sign-in request: {r.text[:300]}")
        d = r.json()
        self.pending = {"user_code": d["user_code"],
                        "verification_url": d.get("verification_url") or d.get("verification_uri"),
                        "expires": time.time() + int(d.get("expires_in", 1800))}
        self.last_error = ""
        threading.Thread(target=self._poll, args=(d["device_code"], int(d.get("interval", 5))),
                         daemon=True).start()
        return self.pending

    def _poll(self, device_code, interval):
        while self.pending and time.time() < self.pending["expires"]:
            time.sleep(interval)
            r = requests.post("https://oauth2.googleapis.com/token", timeout=20, data={
                "client_id": self.client_id, "client_secret": self.client_secret,
                "device_code": device_code,
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
            d = r.json()
            if r.status_code == 200 and d.get("refresh_token"):
                tok = {"refresh_token": d["refresh_token"]}
                self._access, self._access_until = d["access_token"], time.time() + int(d.get("expires_in", 3600)) - 60
                try:
                    tok["channel"] = self._channel_title()
                except Exception:  # noqa: BLE001
                    tok["channel"] = ""
                fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w") as f:
                    json.dump(tok, f)
                self.pending = None
                log.info("YouTube connected (%s)", tok["channel"])
                return
            err = d.get("error")
            if err == "slow_down":
                interval += 5
            elif err != "authorization_pending":
                self.last_error = f"Sign-in failed: {err or r.text[:200]}"
                self.pending = None
                return
        if self.pending:
            self.last_error = "Sign-in code expired: press Connect again"
            self.pending = None

    def _access_token(self):
        with self._lock:
            if self._access and time.time() < self._access_until:
                return self._access
            rt = self._token().get("refresh_token")
            if not rt:
                raise YouTubeError("YouTube isn't connected yet: open the NVR Export panel and press Connect YouTube")
            r = requests.post("https://oauth2.googleapis.com/token", timeout=20, data={
                "client_id": self.client_id, "client_secret": self.client_secret,
                "refresh_token": rt, "grant_type": "refresh_token"})
            if r.status_code != 200:
                raise YouTubeError(f"YouTube sign-in no longer works ({r.json().get('error', r.status_code)}): press Connect YouTube again")
            d = r.json()
            self._access, self._access_until = d["access_token"], time.time() + int(d.get("expires_in", 3600)) - 60
            return self._access

    def _h(self):
        return {"Authorization": f"Bearer {self._access_token()}"}

    def _channel_title(self):
        r = requests.get("https://www.googleapis.com/youtube/v3/channels",
                         params={"part": "snippet", "mine": "true"}, headers=self._h(), timeout=20)
        items = r.json().get("items") or []
        return items[0]["snippet"]["title"] if items else ""

    # ---------- upload ----------
    def upload(self, path, title, description, privacy="private", playlist_id="", progress=None):
        size = os.path.getsize(path)
        meta = {"snippet": {"title": title[:100], "description": description[:4900],
                            "categoryId": "22", "tags": ["cctv", "nvr"]},
                "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False}}
        r = requests.post("https://www.googleapis.com/upload/youtube/v3/videos",
                          params={"uploadType": "resumable", "part": "snippet,status"},
                          headers={**self._h(), "Content-Type": "application/json; charset=UTF-8",
                                   "X-Upload-Content-Type": "video/mp4",
                                   "X-Upload-Content-Length": str(size)},
                          data=json.dumps(meta), timeout=30)
        if r.status_code != 200 or "Location" not in r.headers:
            raise YouTubeError(_why(r))
        url, sent, tries = r.headers["Location"], 0, 0
        with open(path, "rb") as f:
            while sent < size:
                f.seek(sent)
                chunk = f.read(CHUNK)
                end = sent + len(chunk) - 1
                try:
                    r = requests.put(url, data=chunk, timeout=300, headers={
                        **self._h(), "Content-Length": str(len(chunk)),
                        "Content-Range": f"bytes {sent}-{end}/{size}"})
                except requests.RequestException as e:
                    r, err = None, str(e)
                if r is not None and r.status_code in (200, 201):
                    video_id = r.json()["id"]
                    break
                if r is not None and r.status_code == 308:
                    rng = r.headers.get("Range")
                    sent = int(rng.split("-")[1]) + 1 if rng else 0
                    tries = 0
                    if progress:
                        progress(sent / size)
                    continue
                tries += 1
                if tries > 5 or (r is not None and r.status_code < 500):
                    raise YouTubeError(_why(r) if r is not None else f"Upload failed: {err}")
                time.sleep(2 ** tries)
                # Ask YouTube how much it has before retrying.
                q = requests.put(url, headers={**self._h(), "Content-Range": f"bytes */{size}"}, timeout=30)
                if q.status_code in (200, 201):
                    video_id = q.json()["id"]
                    break
                rng = q.headers.get("Range")
                sent = int(rng.split("-")[1]) + 1 if rng else 0
            else:
                raise YouTubeError("Upload ended without a video id")
        if playlist_id:
            try:
                requests.post("https://www.googleapis.com/youtube/v3/playlistItems",
                              params={"part": "snippet"}, headers=self._h(), timeout=20,
                              json={"snippet": {"playlistId": playlist_id,
                                                "resourceId": {"kind": "youtube#video", "videoId": video_id}}}
                              ).raise_for_status()
            except Exception as e:  # noqa: BLE001 - the video itself is up
                log.warning("Couldn't add to playlist: %s", e)
        return video_id


def _why(r):
    try:
        e = r.json().get("error", {})
        reason = (e.get("errors") or [{}])[0].get("reason", "")
        if reason == "quotaExceeded":
            return "YouTube's daily upload quota is used up (about 6 uploads a day): try again after midnight Pacific time"
        if reason == "uploadLimitExceeded":
            return "This YouTube channel hit its upload limit for today"
        return f"YouTube said: {e.get('message') or r.text[:300]}"
    except ValueError:
        return f"YouTube said: HTTP {r.status_code} {r.text[:300]}"

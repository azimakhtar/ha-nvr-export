"""Full-quality download from a Wisenet NVR, the way Wisenet Viewer exports.

The NVR's ordinary PlaybackChannel stream sends only key frames for some
cameras (e.g. 2560x1920 / 4K ones), whatever their bitrate. Wisenet Viewer
instead asks for:

    DESCRIBE/SETUP/PLAY rtsp://nvr:562/BackupChannel/<ch>/media.smp/session=<n>&overlap=100
    PLAY headers: Require: onvif-replay, Range: clock=<start>Z-<end>Z,
                  Rate-Control: no, Scale: 1.0

and gets every recorded frame, faster than real time. This module does the
same, takes the video out of RTP untouched (H.264 or H.265 NAL units, no
re-encoding), and writes an MP4 with each frame at its recorded time.
"""
import hashlib
import logging
import os
import random
import re
import socket
import struct
import subprocess
import time
from datetime import datetime, timedelta, timezone

log = logging.getLogger("backup")
UA = "Wisenet viewer"
START = b"\x00\x00\x00\x01"
NTP_EPOCH = datetime(1900, 1, 1, tzinfo=timezone.utc)


class BackupError(RuntimeError):
    pass


class _RTSP:
    def __init__(self, host, port, user, password):
        self.user, self.password = user, password
        self.s = socket.create_connection((host, port), timeout=20)
        self.cseq = 0
        self.auth = None
        self.buf = b""

    def _auth_header(self, method, uri):
        if not self.auth:
            return ""
        realm, nonce = self.auth
        ha1 = hashlib.md5(f"{self.user}:{realm}:{self.password}".encode()).hexdigest()
        ha2 = hashlib.md5(f"{method}:{uri}".encode()).hexdigest()
        resp = hashlib.md5(f"{ha1}:{nonce}:{ha2}".encode()).hexdigest()
        return (f'Authorization: Digest username="{self.user}", realm="{realm}", nonce="{nonce}", '
                f'uri="{uri}", response="{resp}"\r\n')

    def _fill(self):
        try:
            d = self.s.recv(262144)
        except (ConnectionResetError, BrokenPipeError):
            d = b""  # the NVR resets the connection when it has sent the whole clip
        if not d:
            raise EOFError
        self.buf += d

    def read_reply(self):
        while True:
            if self.buf[:1] == b"$":  # interleaved data before the reply: skip it
                while len(self.buf) < 4:
                    self._fill()
                n = struct.unpack(">H", self.buf[2:4])[0]
                while len(self.buf) < 4 + n:
                    self._fill()
                self.buf = self.buf[4 + n:]
                continue
            if b"\r\n\r\n" in self.buf:
                break
            self._fill()
        head, _, rest = self.buf.partition(b"\r\n\r\n")
        text = head.decode("latin1")
        m = re.search(r"(?im)^Content-Length:\s*(\d+)", text)
        n = int(m.group(1)) if m else 0
        self.buf = rest
        while len(self.buf) < n:
            self._fill()
        body, self.buf = self.buf[:n], self.buf[n:]
        return text, body.decode("latin1")

    def send(self, method, uri, headers=""):
        self.cseq += 1
        self.s.sendall((f"{method} {uri} RTSP/1.0\r\nCSeq: {self.cseq}\r\n"
                        f"{self._auth_header(method, uri)}User-Agent: {UA}\r\n{headers}\r\n").encode())

    def request(self, method, uri, headers=""):
        for _ in range(2):
            self.send(method, uri, headers)
            text, body = self.read_reply()
            status = text.split("\r\n", 1)[0]
            if " 401 " in status:
                realm = re.search(r'realm="([^"]+)"', text)
                nonce = re.search(r'nonce="([^"]+)"', text)
                if not (realm and nonce):
                    break
                self.auth = (realm.group(1), nonce.group(1))
                continue
            if " 200 " not in status:
                raise BackupError(f"NVR answered {method} with: {status}")
            return text, body
        raise BackupError("The NVR rejected the login (check samsung_nvr_user/password)")

    def close(self):
        try:
            self.s.close()
        except OSError:
            pass


def _clock(d):
    return d.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


class _Depacketizer:
    """RTP payload -> NAL units (RFC 6184 for H.264, RFC 7798 for H.265)."""

    def __init__(self, hevc):
        self.hevc = hevc
        self.fu = None

    def nals(self, p):
        if not p:
            return []
        if self.hevc:
            t = (p[0] >> 1) & 0x3F
            if t == 48:  # aggregation packet
                out, i = [], 2
                while i + 2 <= len(p):
                    n = struct.unpack(">H", p[i:i + 2])[0]
                    out.append(p[i + 2:i + 2 + n])
                    i += 2 + n
                return out
            if t == 49:  # fragmentation unit
                fu = p[2]
                if fu & 0x80:
                    hdr = bytes([(p[0] & 0x81) | ((fu & 0x3F) << 1), p[1]])
                    self.fu = bytearray(hdr + p[3:])
                elif self.fu is not None:
                    self.fu += p[3:]
                if fu & 0x40 and self.fu is not None:
                    n, self.fu = bytes(self.fu), None
                    return [n]
                return []
            return [p]
        t = p[0] & 0x1F
        if t == 24:  # STAP-A
            out, i = [], 1
            while i + 2 <= len(p):
                n = struct.unpack(">H", p[i:i + 2])[0]
                out.append(p[i + 2:i + 2 + n])
                i += 2 + n
            return out
        if t == 28:  # FU-A
            fu = p[1]
            if fu & 0x80:
                self.fu = bytearray([(p[0] & 0xE0) | (fu & 0x1F)]) + p[2:]
            elif self.fu is not None:
                self.fu += p[2:]
            if fu & 0x40 and self.fu is not None:
                n, self.fu = bytes(self.fu), None
                return [n]
            return []
        return [p]

    def is_key(self, nal):
        if self.hevc:
            return 16 <= ((nal[0] >> 1) & 0x3F) <= 21
        return (nal[0] & 0x1F) == 5


def _sdp_parameter_sets(sdp, hevc):
    import base64
    out = []
    keys = ("sprop-vps", "sprop-sps", "sprop-pps") if hevc else ("sprop-parameter-sets",)
    for k in keys:
        m = re.search(rf"{k}=([^;\s]+)", sdp)
        if m:
            for part in m.group(1).split(","):
                try:
                    out.append(base64.b64decode(part + "=" * (-len(part) % 4)))
                except ValueError:
                    pass
    return out


def fetch(host, port, user, password, channel, start, end, out_mp4, hevc, progress=None, work_dir=None):
    """Download start..end of `channel` to out_mp4. Returns stats about the clip."""
    seconds = (end - start).total_seconds()
    work_dir = work_dir or os.path.dirname(out_mp4)
    stem = os.path.join(work_dir, f".dl_{os.getpid()}_{int(time.time())}")
    es_path, ts_path, mkv_path = stem + (".h265" if hevc else ".h264"), stem + ".ts.txt", stem + ".mkv"
    base = f"rtsp://{host}:{port}/BackupChannel/{channel}/media.smp"
    url = f"{base}/session={random.randint(1000000, 9999999)}&overlap=100"
    r = _RTSP(host, port, user, password)
    dep = _Depacketizer(hevc)
    frames, keys, vbytes = 0, 0, 0
    first_ts = prev_ts = None
    wrap = 0
    first_ntp = None
    frame_times = []  # seconds from the first frame
    cur, cur_ts, cur_key = [], None, False
    video_chan = None
    try:
        _, sdp = r.request("DESCRIBE", url, "Accept: application/sdp\r\n")
        controls = re.findall(r"(?m)^a=control:\s*(\S+)", sdp)
        tracks = [c for c in controls if c in ("track0", "track1", "track3")]  # as Wisenet Viewer
        if not tracks:
            raise BackupError("The NVR offered no video for that camera/time")
        session = None
        for c in tracks:
            idx = int(c[5:])
            hdr = f"Transport: RTP/AVP/TCP;unicast;interleaved={2 * idx}-{2 * idx + 1}\r\nRequire: onvif-replay\r\n"
            if session:
                hdr += f"Session: {session}\r\n"
            text, _ = r.request("SETUP", f"{base}/{c}", hdr)
            if not session:
                m = re.search(r"(?im)^Session:\s*([^;\r\n]+)", text)
                session = m.group(1).strip() if m else None
        r.request("PLAY", url, f"Session: {session}\r\nRequire: onvif-replay\r\n"
                               f"Range: clock={_clock(start)}-{_clock(end)}\r\nRate-Control: no\r\nScale: 1.0\r\n")
        log.info("Downloading CAM %02d %s-%s via BackupChannel", channel + 1, _clock(start), _clock(end))

        es = open(es_path, "wb")
        for ps in _sdp_parameter_sets(sdp, hevc):
            es.write(START + ps)

        started = False

        def flush():
            nonlocal frames, keys, vbytes, cur, cur_key, started
            if not cur:
                return
            if not started and not cur_key:  # a clip must begin on a key frame to decode
                cur, cur_key = [], False
                return
            started = True
            data = b"".join(START + n for n in cur)
            if not hevc and (cur[0][0] & 0x1F) != 9:
                # Mark where each H.264 picture begins. When a camera saves only key frames (quiet
                # scenes), they all carry the same number and get merged into a single picture.
                data = START + b"\x09\xf0" + data
            es.write(data)
            vbytes += len(data)
            frames += 1
            keys += 1 if cur_key else 0
            frame_times.append(cur_ts)
            cur, cur_key = [], False

        r.s.settimeout(20)
        last_keepalive = time.time()
        while True:
            if time.time() - last_keepalive > 25:  # keep the NVR session alive on long clips
                r.send("GET_PARAMETER", url, f"Session: {session}\r\n")
                last_keepalive = time.time()
            try:
                while len(r.buf) < 4:
                    r._fill()
            except (EOFError, socket.timeout):
                break
            if r.buf[:1] != b"$":  # an RTSP message (keepalive reply, end of stream)
                try:
                    text, _ = r.read_reply()
                except (EOFError, socket.timeout):
                    break
                if text.startswith(("ANNOUNCE", "TEARDOWN")) or "End-of-Stream" in text:
                    break
                continue
            chan = r.buf[1]
            n = struct.unpack(">H", r.buf[2:4])[0]
            try:
                while len(r.buf) < 4 + n:
                    r._fill()
            except (EOFError, socket.timeout):
                break
            pkt, r.buf = r.buf[4:4 + n], r.buf[4 + n:]
            if chan % 2 or len(pkt) < 12:  # odd channels are RTCP
                continue
            if video_chan is None:
                video_chan = chan
            if chan != video_chan:
                continue
            cc = pkt[0] & 0x0F
            hl = 12 + 4 * cc
            ts = struct.unpack(">I", pkt[4:8])[0]
            if pkt[0] & 0x10 and len(pkt) >= hl + 4:  # header extension: ONVIF replay clock
                prof, ext_words = struct.unpack(">HH", pkt[hl:hl + 4])
                if first_ntp is None and prof == 0xABAC and ext_words >= 2:
                    sec, frac = struct.unpack(">II", pkt[hl + 4:hl + 12])
                    first_ntp = NTP_EPOCH + timedelta(seconds=sec + frac / 2 ** 32)
                hl += 4 + 4 * ext_words
            payload = pkt[hl:]
            if pkt[0] & 0x20 and payload:  # padding
                payload = payload[:-payload[-1]]
            # unwrap the 32-bit 90 kHz clock
            if prev_ts is not None and ts < prev_ts and prev_ts - ts > 2 ** 31:
                wrap += 2 ** 32
            prev_ts = ts
            t = ((ts + wrap) - first_ts) / 90000.0 if first_ts is not None else 0.0
            if first_ts is None:
                first_ts = ts + wrap
            if cur and cur_ts is not None and t != cur_ts:
                flush()
            if t > seconds + 0.5:  # past the end we asked for
                break
            cur_ts = t
            for nal in dep.nals(payload):
                if nal:
                    cur.append(nal)
                    cur_key = cur_key or dep.is_key(nal)
            if pkt[1] & 0x80:  # marker: last packet of this frame
                flush()
            if progress and seconds > 0 and frames % 30 == 0:
                progress(min(t / seconds, 1.0))
        flush()
        es.close()
        try:
            r.send("TEARDOWN", url, f"Session: {session}\r\n")
        except OSError:
            pass
    finally:
        r.close()

    try:
        if frames < 2:
            raise BackupError("No footage came back for that camera/time (is it recorded on the NVR?)")
        # Exact per-frame times (milliseconds) so the MP4 plays at the recorded pace.
        with open(ts_path, "w") as f:
            f.write("# timestamp format v2\n")
            last = None
            for s in frame_times:
                # whole milliseconds (Matroska's resolution); the NVR sometimes stamps two
                # frames with the same time, so keep each at least 1 ms after the last
                ms = round((s - frame_times[0]) * 1000)
                if last is not None and ms <= last:
                    ms = last + 1
                f.write(f"{ms}\n")
                last = ms
        mk = subprocess.run(["mkvmerge", "-q", "-o", mkv_path, "--timestamps", f"0:{ts_path}", es_path],
                            capture_output=True, text=True, timeout=900)
        if mk.returncode not in (0, 1) or not os.path.exists(mkv_path):  # 1 = warnings only
            raise BackupError(f"Could not package the video: {(mk.stdout + mk.stderr).strip()[-300:]}")
        tmp = out_mp4 + ".part.mp4"
        cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-i", mkv_path,
               "-map", "0:v:0", "-c", "copy"] + (["-tag:v", "hvc1"] if hevc else []) + \
              ["-movflags", "+faststart", "-y", tmp]
        ff = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        if ff.returncode != 0 or not os.path.exists(tmp):
            raise BackupError(f"Could not write the MP4: {ff.stderr.strip()[-300:]}")
        os.replace(tmp, out_mp4)
    finally:
        for p in (es_path, ts_path, mkv_path):
            try:
                os.remove(p)
            except OSError:
                pass

    span = frame_times[-1] - frame_times[0] if len(frame_times) > 1 else 0
    gaps = [b - a for a, b in zip(frame_times, frame_times[1:])]
    return {"frames": frames, "key_frames": keys, "span": round(span, 2),
            "fps": round((frames - 1) / span, 1) if span > 0 else 0,
            "largest_gap": round(max(gaps), 3) if gaps else 0,
            "video_mbps": round(vbytes * 8 / span / 1e6, 1) if span > 0 else 0,
            "first_frame_utc": first_ntp.isoformat() if first_ntp else ""}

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

Some recorders leave out a big key frame now and then while sending, although it is on
the disk: the same seconds asked for from another start time come back whole. So every
download is checked for holes, and the missing pictures are fetched again and put back.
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


class _Bits:
    def __init__(self, b):
        b = b.replace(b"\0\0\3", b"\0\0")
        self.v, self.n, self.i = int.from_bytes(b, "big"), len(b) * 8, 0

    def u(self, k):
        self.i += k
        return (self.v >> max(0, self.n - self.i)) & ((1 << k) - 1)

    def ue(self):
        z = 0
        while self.u(1) == 0:
            z += 1
            if z > 32:
                raise ValueError("not an exp-Golomb number")
        return (1 << z) - 1 + (self.u(z) if z else 0)


class _Numbering:
    """Pictures carry a running number. feed() says whether one is missing just before this picture."""

    def __init__(self, hevc):
        self.hevc, self.size, self.want, self.step = hevc, None, None, None
        self.extra, self.out_flag = 0, 0  # H.265 picture parameter set

    def feed(self, nals):
        try:
            return self._h265(nals) if self.hevc else self._h264(nals)
        except ValueError:
            self.want = None
            return False

    def _h265(self, nals):
        for n in nals:
            t = (n[0] >> 1) & 0x3F
            if t == 33:
                b = _Bits(n[2:200])
                b.u(4)
                layers = b.u(3)
                b.u(1 + 96)
                if layers:  # several layers: not something these cameras send
                    self.size = None
                    continue
                b.ue()
                if b.ue() == 3:
                    b.u(1)
                b.ue()
                b.ue()
                if b.u(1):
                    for _ in range(4):
                        b.ue()
                b.ue()
                b.ue()
                self.size = b.ue() + 4
            elif t == 34:
                b = _Bits(n[2:40])
                b.ue()
                b.ue()
                b.u(1)
                self.out_flag, self.extra = b.u(1), b.u(3)
            elif t <= 21 and self.size:
                b = _Bits(n[2:40])
                if not b.u(1):  # a later slice of the same picture
                    continue
                if t >= 16:
                    b.u(1)
                b.ue()
                b.u(self.extra)
                b.ue()
                b.u(self.out_flag)
                num = 0 if t in (19, 20) else b.u(self.size)
                if t >= 16:
                    self.last, self.want = num, "first"
                    return False
                if self.want is None:
                    self.last = num
                    self.want = "next"
                    return False
                step = (num - self.last) % (1 << self.size)
                self.last, first = num, self.want == "first"
                self.want = "next"
                if first and step in (1, 2):  # how far the number moves each picture
                    self.step = min(step, self.step or step)
                return bool(self.step) and step != self.step
        return False

    def _h264(self, nals):
        for n in nals:
            t, ref = n[0] & 31, (n[0] >> 5) & 3
            if t == 7:
                b = _Bits(n[1:600])
                prof = b.u(8)
                b.u(16)
                b.ue()
                if prof in (100, 110, 122, 244):
                    if b.ue() == 3:
                        self.size = None
                        continue
                    b.ue()
                    b.ue()
                    b.u(1)
                    if b.u(1):  # scaling lists: read past them
                        for i in range(8):
                            last = nxt = 8
                            for _ in range((16 if i < 6 else 64) if b.u(1) else 0):
                                if nxt:
                                    v = b.ue()
                                    nxt = (last + ((v + 1) // 2 if v % 2 else -(v // 2))) % 256
                                last = nxt or last
                self.size = b.ue() + 4
            elif t in (1, 5) and self.size:
                b = _Bits(n[1:64])
                if b.ue():  # a later slice of the same picture
                    continue
                b.ue()
                b.ue()
                num, m = b.u(self.size), 1 << self.size
                hole = t == 1 and self.want is not None and num != self.want
                self.want = (num + 1) % m if ref else num
                return hole
        return False


def _read(host, port, user, password, channel, start, end, hevc, on_frame, progress=None):
    """Asks the NVR for start..end once. Calls on_frame(data, key, seconds, clock, hole_before) for every picture."""
    seconds = (end - start).total_seconds()
    base = f"rtsp://{host}:{port}/BackupChannel/{channel}/media.smp"
    url = f"{base}/session={random.randint(1000000, 9999999)}&overlap=100"
    r = _RTSP(host, port, user, password)
    dep = _Depacketizer(hevc)
    number = _Numbering(hevc)
    frames = 0
    first_ts = prev_ts = None
    wrap = 0
    clock = None  # the NVR's own time for this picture
    cur, cur_ts, cur_key, cur_clock = [], None, False, None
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

        number.feed(_sdp_parameter_sets(sdp, hevc))
        started = False

        def flush():
            nonlocal frames, cur, cur_key, started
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
            frames += 1
            on_frame(data, cur_key, cur_ts, cur_clock, number.feed(cur))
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
                if prof == 0xABAC and ext_words >= 2:
                    sec, frac = struct.unpack(">II", pkt[hl + 4:hl + 12])
                    clock = sec + frac / 2 ** 32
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
            if not cur:
                cur_clock = clock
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
        try:
            r.send("TEARDOWN", url, f"Session: {session}\r\n")
        except OSError:
            pass
    finally:
        r.close()
    return _sdp_parameter_sets(sdp, hevc)


# How far before a hole to start each new try. Which pictures the NVR leaves out depends on the start.
TRIES = (3, 21, 9, 33, 5, 14)
SAME = 0.008  # two reads stamp the same picture with the same clock, give or take rounding


def _groups(holes, longest=30):
    """Puts holes that are close together into one re-read."""
    out = []
    for h in sorted(holes):
        if out and h[1] - out[-1][0][0] <= longest:
            out[-1].append(h)
        else:
            out.append([h])
    return out


def _find_holes(index, start_clock):
    """[(clock before, clock after)] where a picture is missing. index: (clock, seconds, offset, size, key, hole)"""
    if not index or any(x[0] is None for x in index):
        return []
    holes = [(a[0], b[0]) for a, b in zip(index, index[1:]) if b[5] and b[0] > a[0]]
    if len(holes) > max(3, len(index) / 3):  # this camera numbers its pictures some other way
        return []
    # A clip starts on a key frame. If the first one was left out, it starts late.
    keys = [x[0] for x in index if x[4]]
    usual = sorted(b - a for a, b in zip(keys, keys[1:]))
    if usual and index[0][0] - start_clock > usual[0] * 1.1 + 0.1:
        holes.insert(0, (start_clock, index[0][0]))
    return holes


def _repair(read, index, start_clock, seconds, progress=None):
    """Fetches the missing pictures. Returns ([(clock, data, key)], holes found, holes left)."""
    holes = _find_holes(index, start_clock)
    found, left, budget = {}, list(holes), max(240.0, seconds * 4)  # seconds of footage we may re-read
    for n, back in enumerate(TRIES):
        for group in _groups(left):
            a, b = group[0][0] - back, group[-1][1] + 1
            if b - a > budget:
                continue
            budget -= b - a
            got = []
            try:
                read(NTP_EPOCH + timedelta(seconds=int(a)), NTP_EPOCH + timedelta(seconds=int(b) + 1),
                     lambda data, key, t, clock, hole: got.append((clock, data, key, hole)) if clock is not None and any(
                         lo - SAME < clock < hi + SAME for lo, hi in group) else None)
            except (BackupError, OSError, EOFError) as e:
                log.warning("Re-read failed: %s", e)
                continue
            for lo, hi in group:
                inside = [x for x in got if lo + SAME < x[0] < hi - SAME]
                after = next((x for x in got if abs(x[0] - hi) <= SAME), None)
                if lo == start_clock:  # a late start: usable only from its first key frame
                    while inside and not inside[0][2]:
                        inside.pop(0)
                # whole only if this read has no hole of its own there
                if inside and after and not after[3] and not any(x[3] for x in inside):
                    for x in inside:
                        found[round(x[0], 3)] = x[:3]
                    left.remove((lo, hi))
                elif lo == start_clock and after and not after[3] and not inside:
                    left.remove((lo, hi))  # nothing was recorded before it
        if progress:
            progress(n + 1)
        if not left:
            break
    return [found[k] for k in sorted(found)], len(holes), len(left)


def fetch(host, port, user, password, channel, start, end, out_mp4, hevc, progress=None, work_dir=None):
    """Download start..end of `channel` to out_mp4. Returns stats about the clip."""
    seconds = (end - start).total_seconds()
    work_dir = work_dir or os.path.dirname(out_mp4)
    stem = os.path.join(work_dir, f".dl_{os.getpid()}_{int(time.time())}")
    es_path, ts_path, mkv_path = stem + (".h265" if hevc else ".h264"), stem + ".ts.txt", stem + ".mkv"
    raw_path = stem + ".raw"
    index = []  # (clock, seconds, offset, size, key, hole before)

    def read(a, b, on_frame, prog=None):
        return _read(host, port, user, password, channel, a, b, hevc, on_frame, prog)

    try:
        with open(raw_path, "wb") as raw:
            def save(data, key, t, clock, hole):
                index.append((clock, t, raw.tell(), len(data), key, hole))
                raw.write(data)
            params = read(start, end, save, (lambda p: progress(p * 0.8)) if progress else None)
        start_clock = (start - NTP_EPOCH).total_seconds()
        extra, holes, left = _repair(read, index, start_clock, seconds,
                                     (lambda n: progress(min(0.99, 0.8 + 0.03 * n))) if progress else None)
        if holes:
            log.info("CAM %02d: the NVR left out pictures in %d places, %d put back", channel + 1, holes, holes - left)
        # everything in time order: (seconds, clock, where the picture is, key)
        order = [(t, c, (off, size), key) for c, t, off, size, key, _ in index]
        if extra:
            t0, c0 = index[0][1], index[0][0]
            anchors = [(c, t) for c, t, *_ in index]
            i = 0
            for c, data, key in extra:
                while i + 1 < len(anchors) and anchors[i + 1][0] < c:
                    i += 1
                ac, at = anchors[i] if anchors[i][0] < c else (c0, t0)
                order.append((at + c - ac, c, data, key))
            order.sort(key=lambda x: x[1])
        frames, keys, vbytes = len(order), sum(1 for x in order if x[3]), 0
        frame_times = [x[0] for x in order]
        with open(raw_path, "rb") as raw, open(es_path, "wb") as es:
            for ps in params:
                es.write(START + ps)
            for _, _, where, _ in order:
                if isinstance(where, tuple):
                    raw.seek(where[0])
                    where = raw.read(where[1])
                es.write(where)
                vbytes += len(where)
        first_clock = order[0][1] if order else None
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
        for p in (raw_path, es_path, ts_path, mkv_path):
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
            "holes_found": holes, "holes_left": left,
            "first_frame_utc": (NTP_EPOCH + timedelta(seconds=first_clock)).isoformat() if first_clock else ""}

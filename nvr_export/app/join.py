"""Joins full-quality clips into one captioned video, in the order they are given.

The picture is never covered: the camera name and a running clock sit in a strip below it, and a
short title card marks every jump in time, so it can't be mistaken for one continuous recording.
The clips themselves are only read. Joining different cameras means re-encoding, so the original
clips stay the better evidence.
"""
import calendar
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor

FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans"
W, H, PIC = 2560, 1440, 1296  # 1440p: a 1296 high picture plus the caption strip
BG = "0x101418"
GAP_CARD = 20       # seconds missing between two clips before a card says so
TITLE_SECS, CARD_SECS = 3.5, 3
# Every piece must carry identical colour tags, or players stumble at each join.
SAME = ",format=yuv420p,setsar=1,setparams=range=tv:colorspace=bt709:color_primaries=bt709:color_trc=bt709"
ENCODE = ["-r", "30", "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "17", "-threads", "2",
          "-pix_fmt", "yuv420p", "-color_range", "tv", "-colorspace", "bt709", "-color_primaries", "bt709",
          "-color_trc", "bt709", "-video_track_timescale", "30000"]


class JoinError(Exception):
    pass


def gap_text(seconds):
    """'About 25 seconds later', 'About 4½ minutes later', 'About 2 hours later'."""
    if seconds < 55:
        return f"About {round(seconds / 5) * 5} seconds later"
    if seconds < 3300:
        halves = max(2, round(seconds / 30))
        n = f"{halves // 2}{'½' if halves % 2 else ''}"
        return f"About {n} minute{'' if halves == 2 else 's'} later"
    hours = round(seconds / 3600)
    return f"About {hours} hour{'' if hours == 1 else 's'} later"


def range_text(clips):
    a, b = min(c["start"] for c in clips), max(c["end"] for c in clips)
    end = f"{b:%H:%M}" if a.date() == b.date() else f"{b.day} {b:%B}, {b:%H:%M}"
    return f"{a.day} {a:%B %Y}, {a:%H:%M} to {end}"


def plan(clips, title=""):
    """Clips with title cards between them. Each clip: path, offset (s), start, end, camera, text."""
    cams = len({c["camera"] for c in clips})
    sub = (f"{len(clips)} recording{'s' if len(clips) > 1 else ''} from {cams} camera{'s' if cams > 1 else ''}, "
           "joined in order")
    out = [{"card": title or range_text(clips), "sub": f"{range_text(clips)}  ·  {sub}" if title else sub,
            "secs": TITLE_SECS}]
    last = None  # the latest moment shown so far
    for c in clips:
        if last is not None:
            gap = (c["start"] - last).total_seconds()
            if gap >= GAP_CARD:
                out.append({"card": gap_text(gap), "sub": "The video jumps ahead here", "secs": CARD_SECS})
            elif gap <= -3:
                out.append({"card": "Going back", "sub": f"To {c['start']:%H:%M:%S}, from the {c['camera']} camera",
                            "secs": CARD_SECS})
        out.append(c)
        last = max(last, c["end"]) if last else c["end"]
    return out


def _run(cmd, timeout):
    try:
        r = subprocess.run(["nice", "-n", "15", "ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error", *cmd],
                           capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise JoinError("Joining the video took too long") from e
    if r.returncode:
        raise JoinError(f"ffmpeg: {r.stderr[-300:]}")


def _text(tmp, name, value):
    path = os.path.join(tmp, name)
    with open(path, "w", encoding="utf-8") as f:
        f.write(value)
    return path


def _draw(path, size, x, y, bold=False, colour="white", clock=False):
    return (f"drawtext=fontfile={FONT}{'-Bold' if bold else ''}.ttf:textfile={path}:fontsize={size}:"
            f"fontcolor={colour}:x={x}:y={y}" + ("" if clock else ":expansion=none"))


def _piece(tmp, i, s):
    out = os.path.join(tmp, f"piece{i:03d}.mp4")
    if "card" in s:
        size = min(96, int(W * 0.9 / max(1, len(s["card"])) / 0.62))  # long titles get smaller, never cut off
        vf = (_draw(_text(tmp, f"{i}a.txt", s["card"]), size, "(w-tw)/2", "h/2-120", bold=True) + ","
              + _draw(_text(tmp, f"{i}b.txt", s["sub"]), min(52, int(W * 0.9 / len(s["sub"]) / 0.58)), "(w-tw)/2", "h/2+40",
                      colour="0xBBBBBB"))
        src = ["-f", "lavfi", "-i", f"color=c={BG}:s={W}x{H}:r=30:d={s['secs']}"]
        secs = s["secs"]
    else:
        secs = (s["end"] - s["start"]).total_seconds()
        base = calendar.timegm(s["start"].timetuple())  # local time as written, so the clock needs no time zone
        left = s["camera"] + (f"  ·  {s['text']}" if s.get("text") else "")
        left = left if len(left) <= 56 else left[:55].rstrip() + "…"
        vf = (f"setpts=PTS-STARTPTS,scale={W}:{PIC}:force_original_aspect_ratio=decrease:flags=lanczos:out_range=tv,"
              f"pad={W}:{H}:(ow-iw)/2:({PIC}-ih)/2:color={BG},setsar=1,"
              + _draw(_text(tmp, f"{i}a.txt", left), 50, 60, PIC + 47, bold=True) + ","
              + _draw(_text(tmp, f"{i}b.txt", f"%{{pts:gmtime:{base}:%d %b %Y   %H\\:%M\\:%S}}"), 44, "w-tw-60", PIC + 50,
                      colour="0xDDDDDD", clock=True))
        src = ["-ss", f"{s['offset']:.3f}", "-t", f"{secs:.3f}", "-i", s["path"]]
    _run([*src, "-vf", vf + SAME, *ENCODE, out], timeout=120 + secs * 20)
    if not os.path.isfile(out) or os.path.getsize(out) < 1000:
        raise JoinError(f"Nothing came out for part {i + 1}")
    return out


def join(clips, out_path, tmp, title="", progress=None):
    """Writes out_path. tmp is an empty folder on the same disk; the caller removes it."""
    parts = plan(clips, title)
    done = 0
    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(_piece, tmp, i, s) for i, s in enumerate(parts)]
        files = []
        try:
            for f in futures:
                files.append(f.result())
                done += 1
                if progress:
                    progress(done / len(parts))
        except Exception:
            for f in futures:
                f.cancel()
            raise
    listing = _text(tmp, "list.txt", "".join(f"file '{f}'\n" for f in files))
    half = os.path.join(tmp, "joined.mp4")
    _run(["-f", "concat", "-safe", "0", "-i", listing, "-c", "copy", "-movflags", "+faststart", half], timeout=600)
    os.replace(half, out_path)

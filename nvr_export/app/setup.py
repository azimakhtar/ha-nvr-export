"""Settings, NVR discovery and the connection test behind the panel's setup screens.

Settings live in /data/settings.json (set from the panel). Values typed into the
add-on's Configuration tab are used as defaults, so either way works.
/data is private to this add-on and is included in Home Assistant backups.
"""
import ipaddress
import json
import logging
import os
import socket
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import requests
from requests.auth import HTTPDigestAuth

log = logging.getLogger("setup")

OPTIONS = "/data/options.json"
SETTINGS = "/data/settings.json"
KEYS = ("nvr_host", "nvr_http_port", "nvr_rtsp_port", "nvr_username", "nvr_password",
        "youtube_client_id", "youtube_client_secret", "setup_done")
SECRET_KEYS = ("nvr_password", "youtube_client_secret")
RTSP_PORTS = (558, 554, 562)  # Wisenet NVR default first


def _read(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def options():
    return _read(OPTIONS)


def load():
    """Configuration-tab options, overridden by what was set in the panel."""
    opt = options()
    s = {**opt, **{k: v for k, v in _read(SETTINGS).items() if v not in (None, "")}}
    s.setdefault("nvr_http_port", 80)
    for k in ("nvr_username", "nvr_password"):
        if str(s.get(k, "")).startswith("!secret"):
            s[k] = ""  # an unresolved secret is as good as not set
    return s


def save(**changes):
    cur = _read(SETTINGS)
    for k, v in changes.items():
        if k in KEYS:
            cur[k] = v
    os.makedirs(os.path.dirname(SETTINGS), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(SETTINGS))
    with os.fdopen(fd, "w") as f:
        json.dump(cur, f, indent=1)
    os.chmod(tmp, 0o600)
    os.replace(tmp, SETTINGS)
    return load()


def public(s):
    """Settings for the panel: never the secrets themselves."""
    out = {k: s.get(k, "") for k in KEYS if k not in SECRET_KEYS}
    out["has_nvr_password"] = bool(s.get("nvr_password"))
    out["has_youtube_secret"] = bool(s.get("youtube_client_secret"))
    return out


def nvr_ready(s):
    return bool(s.get("nvr_host") and s.get("nvr_username") and s.get("nvr_password"))


# ---------- Home Assistant facts ----------
def _supervisor(path):
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return {}
    try:
        r = requests.get(f"http://supervisor{path}", headers={"Authorization": f"Bearer {token}"}, timeout=10)
        return r.json().get("data", {}) if r.ok else {}
    except (requests.RequestException, ValueError):
        return {}


def addon_version():
    return _supervisor("/addons/self/info").get("version") or ""


def addon_slug():
    return _supervisor("/addons/self/info").get("slug") or ""


def ha_timezone():
    return _supervisor("/info").get("timezone") or ""


def local_networks():
    """The LANs Home Assistant is on, e.g. [IPv4Network('192.168.1.0/24')]. Big networks
    are narrowed to the /24 around Home Assistant's own address."""
    nets = []
    for iface in _supervisor("/network/info").get("interfaces", []):
        for addr in (iface.get("ipv4") or {}).get("address", []) or []:
            try:
                ip = ipaddress.ip_interface(addr)
            except ValueError:
                continue
            if ip.version != 4 or ip.ip.is_loopback or ip.ip.is_link_local:
                continue
            net = ip.network if ip.network.prefixlen >= 24 else ipaddress.ip_network(f"{ip.ip}/24", strict=False)
            if net not in nets and str(net.network_address).startswith(("192.168.", "10.", "172.")):
                nets.append(net)
    return nets


# ---------- discovery ----------
def _open(ip, port, timeout=0.5):
    try:
        with socket.create_connection((str(ip), port), timeout=timeout):
            return True
    except OSError:
        return False


def _sunapi(ip, port=80):
    """Wisenet/Hanwha/Samsung devices answer /stw-cgi/ with a Digest login request."""
    try:
        r = requests.get(f"http://{ip}:{port}/stw-cgi/system.cgi?msubmenu=deviceinfo&action=view", timeout=2)
    except requests.RequestException:
        return False
    return r.status_code == 401 and "digest" in r.headers.get("WWW-Authenticate", "").lower()


def discover(extra_hosts=()):
    """Finds Wisenet devices on Home Assistant's network. NVRs come first: they are the ones
    with the recorder ports (558 and similar) open. Returns [{ip, kind, ports, score}]."""
    t0 = time.time()
    hosts = []
    for net in local_networks():
        hosts += [str(h) for h in net.hosts()]
    hosts += [h for h in extra_hosts if h and h not in hosts]
    with ThreadPoolExecutor(128) as ex:
        web = [h for h, ok in zip(hosts, ex.map(lambda h: _open(h, 80), hosts)) if ok]
        sun = [h for h, ok in zip(web, ex.map(_sunapi, web)) if ok]
        found = []
        for h in sun:
            ports = [p for p in RTSP_PORTS if _open(h, p, 0.8)]
            recorder = 558 in ports or 562 in ports
            found.append({"ip": h, "ports": ports, "kind": "Recorder (NVR)" if recorder else "Camera or recorder",
                          "score": 2 if recorder else 1})
    found.sort(key=lambda d: (-d["score"], tuple(int(x) for x in d["ip"].split("."))))
    log.info("Discovery: %d hosts, %d answer on :80, %d Wisenet, %.1fs", len(hosts), len(web), len(found), time.time() - t0)
    return {"networks": [str(n) for n in local_networks()], "devices": found}


# ---------- connection test ----------
def _cgi(host, port, user, pw, path):
    r = requests.get(f"http://{host}:{port}/stw-cgi/{path}", auth=HTTPDigestAuth(user, pw), timeout=15)
    if r.status_code == 401:
        raise PermissionError("Wrong username or password")
    r.raise_for_status()
    return dict(l.split("=", 1) for l in r.text.splitlines() if "=" in l)


def _rtsp_answers(host, port):
    try:
        with socket.create_connection((host, port), timeout=3) as s:
            s.sendall(f"OPTIONS rtsp://{host}:{port}/ RTSP/1.0\r\nCSeq: 1\r\n\r\n".encode())
            s.settimeout(3)
            return s.recv(64).startswith(b"RTSP/1.0")
    except OSError:
        return False


def find_rtsp_port(host, http_port, user, pw):
    try:
        p = _cgi(host, http_port, user, pw, "network.cgi?msubmenu=rtsp&action=view").get("Port")
        if p and _rtsp_answers(host, int(p)):
            return int(p)
    except Exception:  # noqa: BLE001 - older firmware: fall back to trying the usual ports
        pass
    for p in RTSP_PORTS:
        if _rtsp_answers(host, p):
            return p
    return None


def test_connection(host, user, pw, http_port=80):
    """Each step is {name, ok, detail}. Stops at the first step that fails, except the
    export test, which is only a warning (a camera may simply not have recorded then)."""
    from nvr import NVR  # here, not at the top: nvr imports this module's neighbours
    import backup
    steps = []
    out = {"ok": False, "steps": steps}

    def step(name, ok, detail=""):
        steps.append({"name": name, "ok": ok, "detail": detail})
        return ok

    host = (host or "").strip().replace("http://", "").replace("https://", "").strip("/")
    if not step("Reach the recorder", _open(host, http_port, 3), f"{host}:{http_port}" if _open(host, http_port, 3)
                else f"Nothing answers at {host}:{http_port}. Check the address and that it's on the same network."):
        return out
    try:
        info = _cgi(host, http_port, user, pw, "system.cgi?msubmenu=deviceinfo&action=view")
    except PermissionError as e:
        step("Sign in", False, f"{e}. Use the login you use for the recorder's web page.")
        return out
    except Exception as e:  # noqa: BLE001
        step("Sign in", False, f"This doesn't look like a Wisenet recorder: {e}")
        return out
    model = info.get("Model", "")
    step("Sign in", True, f"{model} · firmware {info.get('FirmwareVersion', '?')}")
    out.update(model=model, firmware=info.get("FirmwareVersion", ""), device_type=info.get("DeviceType", ""))
    if info.get("DeviceType") and info["DeviceType"].upper() not in ("NVR", "DVR", "HDVR"):
        step("Recorder check", False, f"That's a {info['DeviceType'].lower()}, not a recorder. Pick the NVR's address instead.")
        return out

    rtsp = find_rtsp_port(host, http_port, user, pw)
    if not step("Video port", bool(rtsp), f"RTSP {rtsp}" if rtsp else "The recorder's video (RTSP) port didn't answer."):
        return out
    out["rtsp_port"] = rtsp

    nvr = NVR(host, rtsp, user, pw, http_port)
    try:
        cams = [c for c in nvr.cameras() if c["on"]]
    except Exception as e:  # noqa: BLE001
        step("Cameras", False, str(e))
        return out
    if not step("Cameras", bool(cams), f"{len(cams)} cameras" if cams else "No cameras are switched on in the recorder."):
        return out
    out["cameras"] = len(cams)
    out["ok"] = True  # good enough to use; the export test below adds confidence

    # Full-quality export: 4 seconds from 10 minutes ago, then 1 hour ago, on up to 3 cameras.
    tried = []
    now = datetime.now(timezone.utc)
    for cam in cams[:3]:
        for ago in (10, 60):
            start = now - timedelta(minutes=ago)
            with tempfile.TemporaryDirectory(dir="/tmp") as d:
                try:
                    st = nvr.download(cam["channel"], start, start + timedelta(seconds=4),
                                      os.path.join(d, "t.mp4"), codec=cam.get("codec", ""))
                except Exception as e:  # noqa: BLE001
                    tried.append(f"{cam['name']}: {e}")
                    continue
            if st.get("frames"):
                step("Full-quality export", True,
                     f"{cam['name']}: {st['frames']} frames in {st['span']:.1f}s ({st['fps']} fps), every frame, not re-encoded")
                out["export_ok"] = True
                return out
    step("Full-quality export", False, "Couldn't fetch a test clip (maybe nothing was recorded at the times tried). "
         "You can still continue. " + (tried[-1][:160] if tried else ""))
    out["export_ok"] = False
    return out

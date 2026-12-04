# MINERS — Bitcoin Lottery: USB ASIC sticks (Blue Fury BF1), your CPU and even
# your phone's browser, playing the solo mining "lottery" on public-pool.io.
#
# Stratum V1: TCP + JSON lines. subscribe -> authorize -> notify (jobs) / set_difficulty.
# From each pool job we build coinbase + merkle root + the 80-byte header; every stick
# gets its own job (midstate + header tail), CPU workers scan nonce stripes of a shared
# job, browser players fetch stripes over HTTP. Found nonces are verified locally and
# submitted to the pool.
#
# Sticks hot-plug at RUNTIME. CPU + browsers use their OWN pool connection (worker
# ".cpu") so the pool can give them a much lower share difficulty than the sticks get.
#
# Configuration lives in config.json (created with defaults on first run).
#
# Run:  python miner.py   (or START_MINING.bat)
# Stop: Ctrl+C
import json
import multiprocessing
import os
import queue
import socket
import struct
import threading
import time
import urllib.request
from collections import deque
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import serial
from serial.tools import list_ports

from bitfury import (
    BF1_VIDPID, OFFSETS, _M, bitfury_decnonce, sha256_midstate,
)

# ---------------------------- configuration ----------------------------
_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(_DIR, "config.json")
STATE_FILE = os.path.join(_DIR, "lottery_best.json")

DEFAULTS = {
    "btc_address": "",                # YOUR bitcoin address (bc1...) — the miner refuses to start without it
    "worker_name": "sticks",          # worker suffix for the USB sticks
    "pool_user": "",                  # leave empty for solo pools that use your address as the
                                      # login (public-pool). Pools with accounts (Braiins, Ocean)
                                      # want their username here instead.
    "pool_host": "public-pool.io",
    "pool_port": 21496,
    "dashboard_port": 8888,
    "suggest_difficulty": 256,        # for the sticks (~2.6 GH/s each)
    "cpu_mining": True,               # no stick? no problem — your CPU plays too
    "cpu_workers": 0,                 # 0 = automatic (CPU cores - 1, at least 1)
    "cpu_suggest_difficulty": 1,      # CPUs are slow; ask the pool for the easiest shares
    "browser_mining": True,           # let phones/tablets/PCs join by pressing PLAY in the dashboard
    "pool_workers": [],               # worker names the pool knows about but this miner does not
                                      # drive — a NerdMiner, someone else's rig on your address.
                                      # Anything listed here shows up in the dashboard too.
    "axeos_devices": [],              # Bitaxe & friends on your network, e.g. ["192.168.1.50"].
                                      # They mine on their own; we only read their status so the
                                      # whole fleet shows up in one dashboard.
}


def _bech32_ok(address: str) -> bool:
    """BIP-173 checksum check for bc1... addresses (typo protection)."""
    charset = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
    gen = [0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3]
    try:
        hrp, data = address.lower().rsplit("1", 1)
        vals = [charset.index(c) for c in data]
    except ValueError:
        return False
    chk = 1
    for v in [ord(x) >> 5 for x in hrp] + [0] + [ord(x) & 31 for x in hrp] + vals:
        b = chk >> 25
        chk = (chk & 0x1FFFFFF) << 5 ^ v
        for i in range(5):
            chk ^= gen[i] if ((b >> i) & 1) else 0
    return chk == 1


def load_config() -> dict:
    """Load config.json; create it with defaults on first run."""
    cfg = dict(DEFAULTS)
    try:
        # utf-8-sig: Windows Notepad saves JSON with a BOM — accept it silently
        with open(CONFIG_FILE, encoding="utf-8-sig") as f:
            cfg.update(json.load(f))
    except FileNotFoundError:
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(DEFAULTS, f, indent=2)
        except OSError:
            pass
    except (OSError, json.JSONDecodeError) as e:
        print(f"[config] cannot read config.json ({e}) — using defaults")
    address = cfg["btc_address"]
    if not address:
        raise SystemExit(
            "\nWelcome to MINERS — Bitcoin Lottery!\n"
            "One thing before you play: open config.json (right-click -> Notepad),\n"
            "put YOUR OWN bitcoin address into \"btc_address\" and start again.\n"
            "The winnings (if lightning ever strikes) go to that address.\n")
    if address.lower().startswith("bc1") and not _bech32_ok(address):
        raise SystemExit(f"config.json: btc_address '{address}' has a BAD checksum (typo?) — refusing to mine")
    return cfg


CFG = load_config()
POOL_HOST = CFG["pool_host"]
POOL_PORT = int(CFG["pool_port"])
BTC_ADDRESS = CFG["btc_address"]
# Solo pools use your bitcoin address as the login; pools with accounts want a
# username. pool_user picks between the two without touching anything else.
POOL_LOGIN = CFG.get("pool_user") or BTC_ADDRESS
WORKER = f"{POOL_LOGIN}.{CFG['worker_name']}"
WORKER_CPU = f"{POOL_LOGIN}.cpu"
DASHBOARD_PORT = int(CFG["dashboard_port"])
DIFF1_TARGET = 0xFFFF * 2**208


def _lan_ip() -> str:
    """Best-effort local LAN address (for the 'open this on your phone' hint)."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))          # no packet is sent; just picks the route
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return ""


# the miner thread writes STATS, the dashboard threads read it — serialising a
# dict while another thread edits it can raise or hand out a half-built list
STATS_LOCK = threading.Lock()
# Last hour of per-device rates, sampled every 30 s, so a freshly opened
# dashboard draws the whole chart instead of starting from a flat zero line.
HISTORY: deque = deque(maxlen=125)          # [{t: ms, m: {name: hs}}]
HISTORY_EVERY = 30
STATS = {
    "start": time.time(),
    "lan": _lan_ip(), "port": DASHBOARD_PORT,
    "pool": {"host": POOL_HOST, "connected": False, "difficulty": 0},
    "address": BTC_ADDRESS,
    "accepted": 0, "rejected": 0,
    "best_alltime": 0.0, "best_session": 0.0,
    "devices": [],   # [{name, port, hs, shares}]  (hs = hashes per second)
    "draws": [],     # recently submitted "tickets": {t, nonce, diff, who}
}

# ---------------------------- browser players ----------------------------
# Any device that opens the dashboard and presses PLAY becomes a hashing player:
# it asks for a nonce stripe (/work), hashes it in JavaScript and reports
# candidates back (/submit). No install, works on phones too.
WEB_LOCK = threading.Lock()
WEB = {
    "job": None,        # (uid, header76 bytes, en2, ntime, job_id, target)
    "stripe": 0,        # next nonce stripe to hand out
    "players": {},      # client id -> {name, hashes, shares, last, start}
    "submits": queue.Queue(),   # (uid, nonce, client) candidates waiting for the pool
}
WEB_STRIPE = 1 << 22    # 4M nonces per request (~10-20 s of browser work)


def web_live_players() -> list[dict]:
    """Browser players seen in the last 30 s, as dashboard device entries."""
    now = time.time()
    out = []
    with WEB_LOCK:
        for cid, p in list(WEB["players"].items()):
            if now - p["last"] > 120:
                del WEB["players"][cid]
                continue
            if now - p["last"] <= 30:
                out.append({"name": p["name"], "port": "browser",
                            "hs": round(p["hashes"] / max(1.0, now - p["start"]), 1),
                            "shares": p["shares"]})
    return out


def load_best() -> None:
    """Load the persistent all-time best "ticket" difficulty."""
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            STATS["best_alltime"] = float(json.load(f).get("best", 0))
    except (OSError, ValueError):
        pass


def save_best() -> None:
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump({"best": STATS["best_alltime"]}, f)
    except OSError:
        pass


# app icon + manifest so "Add to Home Screen" on a phone looks the part
ICON_SVG = ("""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">
<rect width="512" height="512" fill="#070a07"/>
<circle cx="256" cy="256" r="152" fill="#f7931a"/>
<circle cx="256" cy="256" r="152" fill="none" stroke="#ffc832" stroke-width="12" opacity="0.6"/>
<text x="256" y="334" font-family="Consolas,monospace" font-size="216" font-weight="bold"
 fill="#ffffff" text-anchor="middle">&#8383;</text>
</svg>""").encode()

MANIFEST = json.dumps({
    "name": "MINERS — Bitcoin Lottery",
    "short_name": "MINERS",
    "display": "standalone",
    "background_color": "#070a07",
    "theme_color": "#070a07",
    "start_url": "/",
    "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml",
               "purpose": "any maskable"}],
}).encode()


class _DashHandler(BaseHTTPRequestHandler):
    def _send(self, body: bytes, ctype: str, code: int = 200) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):  # noqa: N802 — CORS preflight for /submit
        self._send(b"", "text/plain")

    def do_POST(self):  # noqa: N802 — browser players report hashes and candidates
        if self.path.split("?")[0] != "/submit":
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            msg = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, json.JSONDecodeError):
            self._send(b'{"ok":false}', "application/json", 400)
            return
        cid = str(msg.get("client", ""))[:64]
        with WEB_LOCK:
            player = WEB["players"].get(cid)
            if player is not None:
                player["hashes"] += int(msg.get("hashes", 0) or 0)
                player["last"] = time.time()
        if msg.get("nonce") is not None:
            try:
                WEB["submits"].put_nowait((int(msg["uid"]), int(msg["nonce"]) & _M, cid))
            except queue.Full:
                pass
        self._send(b'{"ok":true}', "application/json")

    def do_GET(self):  # noqa: N802 (name required by http.server)
        path = self.path.split("?")[0]
        if path == "/work":
            self._send(json.dumps(_web_work(self.path)).encode(), "application/json")
            return
        if path == "/stats.json":
            with STATS_LOCK:
                body = json.dumps(STATS).encode()
            ctype = "application/json"
        elif path == "/history.json":
            with STATS_LOCK:
                body = json.dumps(list(HISTORY)).encode()
            ctype = "application/json"
        elif path == "/icon.svg":
            body, ctype = ICON_SVG, "image/svg+xml"
        elif path == "/manifest.json":
            body, ctype = MANIFEST, "application/manifest+json"
        elif path in ("/", "/index.html", "/dashboard.html"):
            try:
                with open(os.path.join(_DIR, "dashboard.html"), "rb") as f:
                    body, ctype = f.read(), "text/html; charset=utf-8"
            except OSError:
                self.send_error(404, "dashboard.html missing next to the miner")
                return
        else:
            self.send_error(404)
            return
        self._send(body, ctype)   # CORS header lets the double-clicked file:// page read it too

    def log_message(self, *args):  # silent — keep the miner output clean
        pass


def _web_work(path: str) -> dict:
    """Hand out one nonce stripe of the current low-difficulty job to a browser player."""
    from urllib.parse import parse_qs, urlparse
    q = parse_qs(urlparse(path).query)
    cid = (q.get("client", [""])[0])[:64]
    name = (q.get("name", ["Browser"])[0])[:40] or "Browser"
    with WEB_LOCK:
        job = WEB["job"]
        if job is None:
            return {"wait": True}
        uid, header, _en2, _ntime, _job_id, target = job
        start = WEB["stripe"]
        WEB["stripe"] = (start + WEB_STRIPE) & _M
        if cid:
            player = WEB["players"].get(cid)
            if player is None:
                WEB["players"][cid] = {"name": f"Browser ({name})", "hashes": 0,
                                       "shares": 0, "last": time.time(), "start": time.time()}
                print(f"[+] Browser ({name}) joined the game")
            else:
                player["last"] = time.time()
                player["name"] = f"Browser ({name})"
    return {"uid": uid, "header": header.hex(), "target": f"{target:064x}",
            "start": start, "count": WEB_STRIPE}


def start_dashboard_server() -> None:
    try:
        srv = ThreadingHTTPServer(("0.0.0.0", DASHBOARD_PORT), _DashHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        print(f"[dashboard] running at http://localhost:{DASHBOARD_PORT} (from your phone: http://PC-IP:{DASHBOARD_PORT})")
    except OSError as e:
        print(f"[dashboard] server failed to start ({e}) — mining continues without it")


def dsha(b: bytes) -> bytes:
    return sha256(sha256(b).digest()).digest()


class Stratum:
    """Minimal Stratum V1 client (TCP + JSON lines)."""

    def __init__(self, host: str, port: int, name: str = "pool") -> None:
        # the name goes into every error, so an outage says WHICH connection broke
        self.name = name
        try:
            self.sock = socket.create_connection((host, port), timeout=30)
        except OSError as e:
            raise ConnectionError(f"{name}: {e}") from e
        self.sock.settimeout(0.05)
        self.buf = b""
        self.msg_id = 0
        self.extranonce1 = ""
        self.extranonce2_size = 4
        self.difficulty = 1.0
        self.job = None          # latest job from the pool
        self.clean = False       # clean_jobs — drop work in progress
        self.pending: dict[int, str] = {}  # request id -> method name
        # request id -> (machine, age of its job when sent), so a rejected ticket
        # can say which machine sent it and how stale the job already was
        self.sent_by: dict[int, tuple[str, float | None]] = {}
        self.job_seen: dict[str, float] = {}  # job id -> when the pool announced it

    def send(self, method: str, params: list, who: str | None = None) -> int:
        self.msg_id += 1
        if who is not None:
            seen = self.job_seen.get(params[1])
            self.sent_by[self.msg_id] = (who, None if seen is None else time.time() - seen)
        line = json.dumps({"id": self.msg_id, "method": method, "params": params}) + "\n"
        try:
            self.sock.sendall(line.encode())
        except OSError as e:
            raise ConnectionError(f"{self.name}: {e}") from e
        self.pending[self.msg_id] = method
        return self.msg_id

    def read(self) -> list[dict]:
        """Return every complete JSON message that has arrived (short poll, no long block)."""
        try:
            data = self.sock.recv(4096)
        except socket.timeout:
            data = None
        except OSError as e:
            raise ConnectionError(f"{self.name}: {e}") from e
        if data is not None:
            if not data:
                raise ConnectionError(f"{self.name}: the pool closed the connection")
            self.buf += data
        messages = []
        while b"\n" in self.buf:
            line, self.buf = self.buf.split(b"\n", 1)
            if line.strip():
                try:
                    messages.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
        return messages

    def handle(self, msg: dict, name: str = "pool") -> None:
        method = msg.get("method")
        if method == "mining.notify":
            p = msg["params"]
            self.job = {
                "job_id": p[0], "prevhash": p[1], "coinb1": p[2], "coinb2": p[3],
                "merkle_branches": p[4], "version": p[5], "nbits": p[6], "ntime": p[7],
            }
            self.clean = bool(p[8])
            self.job_seen[p[0]] = time.time()
            if len(self.job_seen) > 64:                  # keep only recent jobs
                for old in sorted(self.job_seen, key=self.job_seen.get)[:-64]:
                    del self.job_seen[old]
            if self.clean:
                print(f"[{name}] new job {p[0]} (new block — clean start)")
        elif method == "mining.set_difficulty":
            self.difficulty = float(msg["params"][0])
            print(f"[{name}] share difficulty: {self.difficulty}")


def connect_pool(worker: str, diff: float, name: str) -> Stratum:
    """Connect + subscribe + authorize one Stratum session; wait for the first job."""
    st = Stratum(POOL_HOST, POOL_PORT, name)
    st.send("mining.subscribe", ["miners-bitcoin-lottery/1.2"])
    st.send("mining.authorize", [worker, "x"])
    st.send("mining.suggest_difficulty", [diff])
    start = time.time()
    # the pool sometimes takes its time with the first job — 30 s was too tight
    # and cost us a full session teardown (devices included) every few hours
    while (not st.extranonce1 or st.job is None) and time.time() - start < 90:
        for m in st.read():
            if m.get("id") in st.pending:
                method = st.pending.pop(m["id"])
                if method == "mining.subscribe" and m.get("result"):
                    st.extranonce1 = m["result"][1]
                    st.extranonce2_size = m["result"][2]
                    print(f"[{name}] subscribed (extranonce1={st.extranonce1})")
                elif method == "mining.authorize":
                    print(f"[{name}] authorization: {'OK' if m.get('result') else m.get('error')}")
            else:
                st.handle(m, name)
        time.sleep(0.02)
    if st.job is None:
        raise ConnectionError(f"{name} sent no job within 90 s")
    return st


def build_work(st: Stratum, extranonce2: int) -> tuple[bytes, str, str]:
    """Build the 80-byte header (sans nonce) from the pool job. Returns (header76, en2hex, ntime)."""
    j = st.job
    en2 = extranonce2.to_bytes(st.extranonce2_size, "big").hex()
    coinbase = bytes.fromhex(j["coinb1"] + st.extranonce1 + en2 + j["coinb2"])
    merkle = dsha(coinbase)
    for branch in j["merkle_branches"]:
        merkle = dsha(merkle + bytes.fromhex(branch))
    # stratum prevhash quirk: 8 x 4-byte words, each word byte-reversed
    prev = b"".join(
        struct.pack("<I", int(j["prevhash"][i:i + 8], 16)) for i in range(0, 64, 8)
    )
    header76 = (
        struct.pack("<I", int(j["version"], 16))
        + prev
        + merkle
        + struct.pack("<I", int(j["ntime"], 16))
        + struct.pack("<I", int(j["nbits"], 16))
    )
    return header76, en2, j["ntime"]


def bf1_packet(header76: bytes) -> bytes:
    """BF1 work packet: 'W' + 32 B midstate + 12 B header tail (getwork word order)."""
    midstate = struct.pack("<8I", *sha256_midstate(header76[:64]))
    tail = b"".join(header76[i:i + 4][::-1] for i in range(64, 76, 4))
    return b"W" + midstate + tail


# cgminer's BF1WAIT: the chip needs ~1.6 s for a full nonce-range scan; feeding
# it faster truncates scans (measured live: at a 0.8 s pace most jobs found nothing)
BF1_JOB_SECONDS = 1.6


def find_bf1_ports() -> list[str]:
    return [p.device for p in list_ports.comports() if (p.vid, p.pid) == BF1_VIDPID]


def rolling_hs(hits: deque, start: float) -> float:
    """Effective hashrate (H/s) from unique diff-1 hits over the last 15 minutes."""
    now = time.time()
    while hits and now - hits[0] > 900:
        hits.popleft()
    return len(hits) * 2**32 / max(1.0, min(now - start, 900.0))


class Stick:
    """One connected Blue Fury: serial port, jobs in flight, counters."""

    def __init__(self, port: str) -> None:
        self.port = port
        self.name = f"Blue Fury ({port})"
        self.s = serial.Serial(port, 115200, timeout=0.05, write_timeout=2)
        self.s.reset_input_buffer()
        self.s.write(b"R")
        time.sleep(0.5)
        self.s.read(7)
        self.in_flight: list[tuple[bytes, str, str, str]] = []  # last 3 jobs (chip reports old work too)
        self.pending = b""
        self.send_next = True
        self.last_job_t = 0.0
        self.last_frame_t = time.time()
        self.reset_sent = False
        self.hits = deque()      # timestamps of unique diff-1 hits (rolling window)
        self.shares = 0
        self.start = time.time()

    def hs(self) -> float:
        return rolling_hs(self.hits, self.start)

    def close(self) -> None:
        try:
            self.s.close()
        except (OSError, serial.SerialException):
            pass


# ---------------------------- workers the pool sees ----------------------------
# Some miners are deaf to the network — a NerdMiner has no API at all. But if it
# mines to your address, the pool knows about it, so we ask the pool instead.
# That way anything pointed at your address can appear in the dashboard, even
# hardware that tells us nothing directly. (public-pool's API; other pools differ.)
POOL_STATS_API = "https://public-pool.io:40557/api/client/{address}"
POOLW_LOCK = threading.Lock()
POOLW: dict[str, dict] = {}
POOL_RATES: dict[str, float] = {}    # every worker the pool sees -> H/s, for cross-checking
POOL_HISTORY: dict[str, deque] = {}
POOLW_POLL_SECONDS = 60
POOLW_SMOOTH = 20                    # readings kept per worker, so ~20 minutes of them
POOLW_STALE_SECONDS = 900          # a session quiet this long is not in the game any more...
POOLW_SLOW_SECONDS = 6 * 3600      # ...unless it is all that machine has (see poolw_poll_once)


def _seen_seconds_ago(iso: str | None) -> float:
    """How long since the pool last heard from a session. Unknown counts as fresh."""
    if not iso:
        return 0.0
    try:
        from datetime import datetime, timezone
        t = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        return (datetime.now(timezone.utc) - t).total_seconds()
    except Exception:
        return 0.0


def poolw_poll_once(address: str) -> dict[str, float]:
    """What the pool currently credits to each worker name, in H/s (sessions summed)."""
    with urllib.request.urlopen(POOL_STATS_API.format(address=address), timeout=15) as r:
        data = json.loads(r.read().decode("utf-8"))
    agg: dict[str, float] = {}
    # A pool only updates "last seen" when a ticket arrives, and a slow machine
    # sends one rarely: a NerdMiner at ~60 kH/s went quiet for 20 minutes at a
    # time and blinked on and off the dashboard. So a worker with no recent
    # session keeps its most recent one, as long as that is under six hours
    # old - one session, not a sum, so a reconnect's leftover is not doubled.
    latest: dict[str, tuple[float, float]] = {}        # name -> (age, rate)
    for w in data.get("workers", []):
        name = str(w.get("name", "")).strip().lower()
        if not name:
            continue
        age = _seen_seconds_ago(w.get("lastSeen"))
        rate = float(w.get("hashRate") or 0)
        if age <= POOLW_STALE_SECONDS:
            agg[name] = agg.get(name, 0.0) + rate
        elif age <= POOLW_SLOW_SECONDS and (name not in latest or age < latest[name][0]):
            latest[name] = (age, rate)
    for name, (_, rate) in latest.items():
        agg.setdefault(name, rate)
    return agg


def poolw_watch(names: list[str], address: str) -> None:
    # Runs whenever we have an address: the rates are worth having even when
    # nothing is listed for display, because a device that lies about its own
    # speed can be measured against them.
    wanted = {n.strip().lower() for n in names if n.strip()}
    while True:
        try:
            rates = poolw_poll_once(address)
        except Exception:
            rates = None                               # pool unreachable: keep the last reading
        if rates is not None:
            with POOLW_LOCK:
                # A pool works a rate out from the tickets it was sent, so a short
                # window swings wildly on luck alone: the same board read 1068,
                # 852 and 650 GH/s within a day while its true average sat at 903.
                # Averaging our own readings gives a number that matches what the
                # machine is really doing, the way the sticks are already measured.
                for name, hs in rates.items():
                    POOL_HISTORY.setdefault(
                        name, deque(maxlen=POOLW_SMOOTH)).append(hs)
                for name in list(POOL_HISTORY):
                    if name not in rates:
                        del POOL_HISTORY[name]             # worker gone; forget its history
                POOL_RATES.clear()
                POOL_RATES.update({n: sum(h) / len(h) for n, h in POOL_HISTORY.items()})
                rates = POOL_RATES
                POOLW.clear()
                # shares stay None: the pool counts them per address, not per worker
                POOLW.update({n: {"name": f"{n} (via pool)", "port": "pool",
                                  "hs": round(hs, 1), "shares": None}
                              for n, hs in rates.items() if n in wanted})
        time.sleep(POOLW_POLL_SECONDS)


# ---------------------------- AxeOS devices (Bitaxe & friends) ----------------------------
# A Bitaxe talks to the pool by itself — this miner never sends it work. All we
# do is read its status page every few seconds so one dashboard can show the
# whole fleet, old sticks and new silicon side by side.
AXEOS_LOCK = threading.Lock()
AXEOS: dict[str, dict] = {}          # host -> dashboard entry, missing while unreachable
AXEOS_POLL_SECONDS = 10
AXEOS_GONE_SECONDS = 120             # silent this long and the device is really gone


def axeos_poll_once(host: str) -> dict | None:
    """One reading from an AxeOS device, shaped like our own device entries."""
    try:
        with urllib.request.urlopen(f"http://{host}/api/system/info", timeout=6) as r:
            d = json.loads(r.read().decode("utf-8"))
    except Exception:
        return None
    temp = d.get("temp")
    hs = float(d.get("hashRate") or 0) * 1e9                   # AxeOS reports GH/s
    # AxeOS works its own hashrate out from shares over time, and on this
    # firmware that sum goes wrong in BOTH directions: 401 TH/s claimed from a
    # 20 W board one afternoon, a flat 0 the next morning — while the pool was
    # being paid tickets throughout, and the board sat at 20 W and 60 C. So
    # anything far from what the board is built for is simply not believed.
    expected = float(d.get("expectedHashrate") or 0) * 1e9
    if expected > 0 and not (0.1 * expected <= hs <= 3 * expected):
        # Ask the pool first: it counts this device's shares and cannot be
        # fooled by the device's arithmetic, and its (smoothed) rate keeps
        # moving with the machine. Our own last good reading is only the
        # fallback - used first, it froze the board on one number for two
        # weeks (872 GH/s, later 788) while the pool saw ~1,060.
        worker = str(d.get("stratumUser") or "").rsplit(".", 1)[-1].strip().lower()
        with POOLW_LOCK:
            believable = POOL_RATES.get(worker)
        if believable is None:
            with AXEOS_LOCK:
                believable = AXEOS.get(host, {}).get("hs")
        if believable is None:
            return None
        hs = believable
    return {
        "name": f"Bitaxe {d.get('ASICModel', '')}".strip() + f" ({d.get('hostname') or host})",
        "port": host,
        "hs": round(hs, 1),
        "shares": int(d.get("sharesAccepted") or 0),
        "temp": round(float(temp)) if temp not in (None, -1) else None,
        "best": float(d.get("bestSessionDiff") or 0),
        "worker": str(d.get("stratumUser") or "").rsplit(".", 1)[-1].strip().lower(),
    }


def axeos_watch(hosts: list[str]) -> None:
    # One missed answer means nothing — a flaky Wi-Fi drops a request now and
    # then, and dropping the device over it made the fleet total jump between
    # 9 and 1000 GH/s every few seconds. Only give up on a device that has been
    # silent for a while.
    last_seen: dict[str, float] = {}
    best_seen: dict[str, float] = {}
    while True:
        for host in hosts:
            entry = axeos_poll_once(host)
            with AXEOS_LOCK:
                if entry:
                    AXEOS[host] = entry
                    last_seen[host] = time.time()
                elif time.time() - last_seen.get(host, 0) > AXEOS_GONE_SECONDS:
                    # Out of reach over Wi-Fi is not the same as switched off.
                    # If the pool is still being paid tickets by this machine,
                    # it is plainly still in the game and belongs on the board.
                    fallback = _pool_view(AXEOS.get(host))
                    if fallback:
                        AXEOS[host] = fallback
                    else:
                        AXEOS.pop(host, None)
            if entry:
                # These machines send their tickets straight to the pool, so we
                # never see them one by one the way we see our own. What we can
                # see is the device beating its own best, which is the moment
                # worth watching anyway.
                announce_best(entry["name"], entry["best"], best_seen, host)
        time.sleep(AXEOS_POLL_SECONDS)


def _pool_view(entry: dict | None) -> dict | None:
    """The same device as the pool sees it, for when we cannot reach it ourselves."""
    if not entry or not entry.get("worker"):
        return None
    with POOLW_LOCK:
        hs = POOL_RATES.get(entry["worker"])
    if hs is None:
        return None
    name = entry["name"].removesuffix(" (via pool)")
    return {"name": f"{name} (via pool)", "port": "pool", "hs": round(hs, 1),
            "shares": None, "temp": None, "best": entry.get("best", 0.0),
            "worker": entry["worker"]}


def announce_best(who: str, best: float, seen: dict[str, float], key: str) -> None:
    previous = seen.get(key)
    seen[key] = best
    # The first reading only sets the mark: whatever the device did before we
    # started watching is its own history, not something that happened here.
    if previous is None or best <= previous:
        return
    with STATS_LOCK:
        STATS["draws"].insert(0, {"t": int(time.time()), "nonce": None,
                                  "diff": round(best, 3), "who": who})
        del STATS["draws"][30:]
        STATS["best_session"] = max(STATS["best_session"], best)
        record = best > STATS["best_alltime"]
        if record:
            STATS["best_alltime"] = best
    if record:
        save_best()
        print(f"[RECORD] best \"ticket\" so far: diff {best:,.0f} ({who})")
    else:
        print(f"[{who}] new best \"ticket\": diff {best:,.0f}")


# ---------------------------- Butterfly Labs Jalapeno (BFLSC) ----------------------------
# Text protocol per cgminer driver-bflsc.c/h: ZGX identity, ZNX -> "OK" -> 46-byte
# job [45|midstate 32|header tail 12|0xAA] -> "OK:QUEUED", ZOX result poll, ZQX queue
# flush, ZLX temperature. The device queues up to 20 jobs and scans the FULL nonce
# range of each, reporting every diff-1 nonce it finds.
BFL_VIDPID = (0x0403, 0x6014)      # FTDI bridge on BitForce SC devices
BFL_QUEUE_TARGET = 5               # jobs we keep queued on the device (max 20; deeper = staler shares)
BFL_TEMP_PAUSE = 80                # deg C: stop feeding above this, resume 5 below


def _bswap32(n: int) -> int:
    return struct.unpack("<I", struct.pack(">I", n))[0]


class Jalapeno:
    """One BitForce SC device. A dedicated thread speaks the (slow, line-based)
    serial protocol so the main loop never blocks on it: the loop only feeds
    prepared work into work_q and drains nonce candidates from out_q."""

    def __init__(self, port: str) -> None:
        self.port = port
        self.s = serial.Serial(port, 115200, timeout=1, write_timeout=2)
        # unjam a half-finished binary job upload (e.g. after a hard kill): pad it
        # to completion with zeros, let the device spit its error, then start clean
        self.s.write(bytes(64))
        time.sleep(0.3)
        self.s.reset_input_buffer()
        self.s.write(b"ZGX")
        identity = self.s.readline().decode("ascii", "replace").strip()
        if "SHA256" not in identity.upper():
            self.s.close()
            raise ValueError(f"{port} is not a BitForce SC device ({identity!r})")
        self.s.write(b"ZQX")               # empty any leftover device queue
        self.s.readline()
        self.name = f"Jalapeno ({port})"
        self.work_q: queue.Queue = queue.Queue()   # (en2, header76, ntime, job_id)
        self.out_q: queue.Queue = queue.Queue()    # (en2, header76, ntime, job_id, nonce)
        self.jobs: dict[str, tuple] = {}           # midstate hex -> work item in device queue
        self.queued = 0                            # our estimate of the device queue depth
        self.temp: int | None = None               # hotter of the two board sensors (deg C)
        self.hot = False
        self.hits = deque()
        self.shares = 0
        self.start = time.time()
        self.alive = True
        self.flush = False                         # new block: empty the device queue
        self._shutdown = False
        self._last_result_t = time.time()
        self._last_temp_t = 0.0
        self._last_poll_t = 0.0
        threading.Thread(target=self._run, daemon=True).start()

    def hs(self) -> float:
        return rolling_hs(self.hits, self.start)

    def close(self) -> None:
        self._shutdown = True
        try:
            self.s.close()
        except (OSError, serial.SerialException):
            pass

    # --- everything below runs in the device thread ---
    def _line(self) -> str:
        return self.s.readline().decode("ascii", "replace").strip()

    def _queue_job(self, item: tuple) -> bool:
        _en2, header76, _ntime, _job_id = item
        midstate = struct.pack("<8I", *sha256_midstate(header76[:64]))
        tail = b"".join(header76[i:i + 4][::-1] for i in range(64, 76, 4))
        self.s.write(b"ZNX")
        if "OK" not in self._line():
            return False
        self.s.write(bytes([45]) + midstate + tail + bytes([0xAA]))
        reply = self._line()                       # "OK:QUEUED n" or "ERR:QUEUE FULL"
        if "QUEUED" in reply:
            self.jobs[midstate.hex()] = item
            while len(self.jobs) > 40:             # drop the oldest if results went missing
                del self.jobs[next(iter(self.jobs))]
            self.queued += 1
            return True
        if "FULL" in reply:
            self.queued = 20                       # decays as result lines come back
        return False

    def _poll_results(self) -> None:
        self.s.write(b"ZOX")
        lines = []
        while True:
            line = self._line()
            if not line or line == "OK":
                break
            lines.append(line)
        for line in lines:
            # NOTE: "INPROCESS:n" is how many jobs are being HASHED right now (1),
            # NOT the queue depth — we track the depth ourselves (measured live;
            # trusting INPROCESS made us hammer a full queue with ZNX retries)
            if line.startswith(("INPROCESS", "COUNT")):
                continue
            fields = [f.strip() for f in line.split(",")]
            if len(fields) < 3 or len(fields[0]) != 64:
                continue                           # not a result line
            self._last_result_t = time.time()
            item = self.jobs.pop(fields[0].lower(), None)
            self.queued = max(0, self.queued - 1)
            if item is None:
                continue                           # job was flushed / unknown
            en2, header76, ntime, job_id = item
            for f in fields[2:]:
                if len(f) == 8:
                    try:
                        raw = int(f, 16)
                    except ValueError:
                        continue
                    # the nonce hex is in raw header byte order -> swap for the RPC value
                    self.out_q.put((en2, header76, ntime, job_id, _bswap32(raw)))

    def _read_temp(self) -> None:
        self.s.write(b"ZLX")
        line = self._line()                        # e.g. "Temp1: 43, Temp2: 45"
        vals = []
        for part in line.replace(",", " ").split():
            tail = part.split(":")[-1]
            if tail.isdigit():
                vals.append(int(tail))
        if vals:
            self.temp = max(vals)
            if self.temp >= BFL_TEMP_PAUSE and not self.hot:
                self.hot = True
                print(f"[!] {self.name} is hot ({self.temp} degC) — pausing work until it cools")
            elif self.hot and self.temp <= BFL_TEMP_PAUSE - 5:
                self.hot = False
                print(f"[ok] {self.name} cooled down ({self.temp} degC) — resuming")

    def _run(self) -> None:
        try:
            while not self._shutdown:
                if self.flush:
                    self.flush = False
                    # drop work prepared for the old block — and results already
                    # found for it, which would only earn a "stale share"
                    for q in (self.work_q, self.out_q):
                        try:
                            while True:
                                q.get_nowait()
                        except queue.Empty:
                            pass
                    self.s.write(b"ZQX")
                    self._line()
                    self.jobs.clear()
                    self.queued = 0
                while not self.hot and self.queued < BFL_QUEUE_TARGET:
                    try:
                        item = self.work_q.get_nowait()
                    except queue.Empty:
                        break
                    if not self._queue_job(item):
                        self.work_q.put(item)      # keep the work for the next free slot
                        break
                # polling too often disturbs the device mid-scan (it loses valid
                # nonces!) — cgminer waits ~954 ms per job (BAJ_WORK_TIME), so do we
                if time.time() - self._last_poll_t >= 1.0:
                    self._last_poll_t = time.time()
                    self._poll_results()
                if time.time() - self._last_temp_t > 30:
                    self._last_temp_t = time.time()
                    self._read_temp()
                if time.time() - self._last_result_t > 60:
                    raise serial.SerialException("no results for 60 s")
                time.sleep(0.1)
        except (OSError, serial.SerialException):
            pass
        self.alive = False


def find_bfl_ports() -> list[str]:
    return [p.device for p in list_ports.comports() if (p.vid, p.pid) == BFL_VIDPID]


# ---------------------------- CPU mining ----------------------------
def cpu_worker(idx: int, n_workers: int, in_q, out_q) -> None:
    """One CPU worker process: scans its stripe of the nonce space for the current job.

    Every hash is a genuine lottery "ticket" — Python is slow, but the math is real."""
    sha = sha256
    pack = struct.Struct("<I").pack
    job = None          # (uid, header76, target)
    nonce = end = 0
    while True:
        try:
            while True:                       # drain the queue, keep only the newest job
                item = in_q.get_nowait()
                if item is None:
                    return
                job = item
                stripe = (1 << 32) // n_workers
                nonce = idx * stripe
                end = nonce + stripe
        except queue.Empty:
            pass
        if job is None:
            time.sleep(0.2)
            continue
        uid, header, target = job
        batch_end = min(nonce + 20000, end)
        count = 0
        while nonce < batch_end:
            d = sha(sha(header + pack(nonce)).digest()).digest()
            if int.from_bytes(d, "little") <= target:
                out_q.put(("share", uid, nonce))
            nonce += 1
            count += 1
        out_q.put(("hashes", count))
        if nonce >= end:
            job = None                        # stripe exhausted — wait for fresh work


class CpuRig:
    """Manages the CPU worker processes and their jobs."""

    def __init__(self, n_workers: int) -> None:
        self.n = n_workers
        self.name = f"CPU ({n_workers} core{'s' if n_workers > 1 else ''})"
        self.in_qs = [multiprocessing.Queue() for _ in range(n_workers)]
        self.out_q = multiprocessing.Queue()
        self.procs = [
            multiprocessing.Process(target=cpu_worker, args=(i, n_workers, self.in_qs[i], self.out_q),
                                    daemon=True)
            for i in range(n_workers)
        ]
        for p in self.procs:
            p.start()
        self.jobs: dict[int, tuple[bytes, str, str, str, int]] = {}  # uid -> (hdr76, en2, ntime, job_id, target)
        self.uid = 0
        self.hashes = 0
        self.shares = 0
        self.start = time.time()

    def new_job(self, header76: bytes, en2: str, ntime: str, job_id: str, target: int) -> None:
        self.uid += 1
        self.jobs[self.uid] = (header76, en2, ntime, job_id, target)
        for uid in list(self.jobs):
            if uid <= self.uid - 4:           # keep only recent jobs (late shares still valid)
                del self.jobs[uid]
        for q in self.in_qs:
            q.put((self.uid, header76, target))

    def hs(self) -> float:
        return self.hashes / max(1.0, time.time() - self.start)

    def close(self) -> None:
        for q in self.in_qs:
            try:
                q.put(None)
            except (OSError, ValueError):
                pass
        for p in self.procs:
            p.terminate()


def run_session(rig: CpuRig | None) -> None:
    """One pool session: connect, subscribe, then serve sticks + CPU + browsers."""
    STATS["pool"]["connected"] = False
    print(f"Connecting to {POOL_HOST}:{POOL_PORT} ...")
    st = connect_pool(WORKER, float(CFG["suggest_difficulty"]), "pool")
    STATS["pool"]["connected"] = True
    st_cpu = None
    cpu_wanted = rig is not None or bool(CFG.get("browser_mining"))
    # The CPU/browser connection is a spare: nothing the sticks do depends on it,
    # and on a quiet day not a single ticket goes through it. It used to share the
    # sticks' fate - when it dropped, the whole session was torn down, devices and
    # all. Now it is reconnected on its own, in the background, while they mine on.
    cpu_link = {"ready": None, "busy": False, "retry_at": 0.0, "over": False}

    def reconnect_cpu() -> None:
        try:
            conn = connect_pool(WORKER_CPU, float(CFG["cpu_suggest_difficulty"]), "pool/cpu")
            if cpu_link["over"]:
                conn.sock.close()                  # the session ended while we waited
            else:
                cpu_link["ready"] = conn
        except (ConnectionError, OSError) as e:
            print(f"[pool/cpu] not available ({e}) — sticks keep mining, trying again in 60 s")
            cpu_link["retry_at"] = time.time() + 60
        finally:
            cpu_link["busy"] = False

    if cpu_wanted:
        # CPUs and browsers share one low-difficulty connection, separate from the sticks.
        try:
            st_cpu = connect_pool(WORKER_CPU, float(CFG["cpu_suggest_difficulty"]), "pool/cpu")
        except (ConnectionError, OSError) as e:
            print(f"[pool/cpu] not available ({e}) — sticks keep mining, trying again in 60 s")
            cpu_link["retry_at"] = time.time() + 60

    target = int(DIFF1_TARGET / st.difficulty)
    extranonce2 = 0
    en2_cpu = 0
    cpu_diff = cpu_job_id = None
    web_uid = 0
    web_jobs: dict[int, tuple[bytes, str, str, str, int]] = {}
    # carry the totals across pool reconnects — a dropped connection should not
    # make the dashboard look like the session started over
    accepted, rejected = STATS["accepted"], STATS["rejected"]
    seen: set[tuple[str, int]] = set()
    sticks: dict[str, Stick] = {}
    jals: dict[str, Jalapeno] = {}
    bfl_bad: set[str] = set()   # FTDI ports that answered ZGX with something else
    last_scan = 0.0
    last_status = time.time()
    last_job = st.job["job_id"]
    warned_empty = False

    def drop_cpu(e: Exception) -> None:
        nonlocal st_cpu, cpu_job_id, cpu_diff
        print(f"[pool/cpu] lost ({e}) — sticks keep mining, reconnecting it in 30 s")
        try:
            st_cpu.sock.close()
        except OSError:
            pass
        st_cpu = None
        cpu_job_id = cpu_diff = None               # a fresh job goes out once it is back
        web_jobs.clear()                           # old browser work would only be rejected
        with WEB_LOCK:
            WEB["job"] = None
        cpu_link["retry_at"] = time.time() + 30

    def record_ticket(sharediff: float, n: int, who: str) -> None:
        """Common bookkeeping for a submitted share ("ticket")."""
        with STATS_LOCK:
            STATS["best_session"] = max(STATS["best_session"], sharediff)
            new_record = sharediff > STATS["best_alltime"]
            if new_record:
                STATS["best_alltime"] = sharediff
            STATS["draws"].insert(0, {
                "t": int(time.time()), "nonce": f"{n:08X}",
                "diff": round(sharediff, 3), "who": who,
            })
            del STATS["draws"][30:]
        if new_record:
            save_best()
            print(f"[RECORD] best \"ticket\" so far: diff {sharediff:,.0f}")

    print(f"Mining to address {BTC_ADDRESS}. Ctrl+C = quit.")
    try:
        while True:
            # 1) pool messages (both connections)
            for conn, conn_name in ((st, "pool"), (st_cpu, "pool/cpu")):
                if conn is None:
                    continue
                try:
                    messages = conn.read()
                except ConnectionError as e:
                    if conn is st:
                        raise                      # the sticks' own line: full reconnect
                    drop_cpu(e)
                    continue
                for m in messages:
                    if m.get("id") in conn.pending:
                        method = conn.pending.pop(m["id"])
                        if method == "mining.submit":
                            who, age = conn.sent_by.pop(m["id"], ("?", None))
                            if m.get("result"):
                                accepted += 1
                                print(f"[POOL ACCEPTED share #{accepted}] OK")
                            else:
                                rejected += 1
                                age_txt = "unknown" if age is None else f"{age:.1f} s"
                                print(f"[pool rejected share: {m.get('error')}] "
                                      f"from {who}, job age {age_txt}")
                            # STATS gets these under the lock further down the loop
                    else:
                        conn.handle(m, conn_name)
            target = int(DIFF1_TARGET / st.difficulty)

            # new block / new job -> sticks get fresh work right away
            if st.clean or st.job["job_id"] != last_job:
                for stick in sticks.values():
                    stick.send_next = True
                if st.clean:
                    # clean_jobs means the block changed: everything in flight is
                    # worthless now, and submitting it only earns "stale share"
                    for stick in sticks.values():
                        stick.in_flight.clear()
                    for jal in jals.values():
                        jal.flush = True
                last_job = st.job["job_id"]
                st.clean = False

            # the spare connection came back (or is due another try)
            if cpu_wanted and st_cpu is None:
                if cpu_link["ready"] is not None:
                    st_cpu, cpu_link["ready"] = cpu_link["ready"], None
                    print("[pool/cpu] reconnected — CPU/browser players are back in")
                elif not cpu_link["busy"] and time.time() >= cpu_link["retry_at"]:
                    cpu_link["busy"] = True
                    threading.Thread(target=reconnect_cpu, daemon=True).start()

            # CPU + browsers: push a fresh job on job change or difficulty change
            if st_cpu is not None:
                if st_cpu.job["job_id"] != cpu_job_id or st_cpu.difficulty != cpu_diff or st_cpu.clean:
                    cpu_job_id = st_cpu.job["job_id"]
                    cpu_diff = st_cpu.difficulty
                    st_cpu.clean = False
                    cpu_target = int(DIFF1_TARGET / cpu_diff)
                    header76, en2, ntime = build_work(st_cpu, en2_cpu)
                    en2_cpu += 1
                    web_uid += 1
                    if rig is not None:
                        rig.new_job(header76, en2, ntime, cpu_job_id, cpu_target)
                    if CFG.get("browser_mining"):
                        with WEB_LOCK:
                            WEB["job"] = (web_uid, header76, en2, ntime, cpu_job_id, cpu_target)
                            WEB["stripe"] = 0
                            web_jobs[web_uid] = (header76, en2, ntime, cpu_job_id, cpu_target)
                            for old in [u for u in web_jobs if u <= web_uid - 4]:
                                del web_jobs[old]

                # candidates reported by browser players
                try:
                    while True:
                        uid, n, cid = WEB["submits"].get_nowait()
                        stored = web_jobs.get(uid)
                        if stored is None:
                            continue                   # job already too old
                        header76, en2, ntime, job_id, web_target = stored
                        h = dsha(header76 + struct.pack("<I", n))
                        h_int = int.from_bytes(h, "little")
                        if h_int > web_target:
                            continue                   # not a real share, ignore quietly
                        with WEB_LOCK:
                            player = WEB["players"].get(cid)
                            player_name = player["name"] if player else "Browser"
                            if player:
                                player["shares"] += 1
                        st_cpu.send("mining.submit",
                                    [WORKER_CPU, job_id, en2, ntime, f"{n:08x}"], who=player_name)
                        print(f"[share] nonce {n:#010x} sent to pool "
                              f"({player_name}, hash ...{h[::-1].hex()[:16]})")
                        record_ticket(DIFF1_TARGET / h_int, n, player_name)
                except queue.Empty:
                    pass
                except ConnectionError as e:
                    drop_cpu(e)

            if st_cpu is not None and rig is not None:
                # CPU worker results
                try:
                    while True:
                        kind, *rest = rig.out_q.get_nowait()
                        if kind == "hashes":
                            rig.hashes += rest[0]
                        elif kind == "share":
                            uid, n = rest
                            stored = rig.jobs.get(uid)
                            if stored is None:
                                continue          # too old, job long gone
                            header76, en2, ntime, job_id, cpu_target = stored
                            h = dsha(header76 + struct.pack("<I", n))
                            h_int = int.from_bytes(h, "little")
                            if h_int > cpu_target:
                                continue          # safety re-check
                            st_cpu.send("mining.submit",
                                        [WORKER_CPU, job_id, en2, ntime, f"{n:08x}"], who=rig.name)
                            rig.shares += 1
                            print(f"[share] nonce {n:#010x} sent to pool "
                                  f"({rig.name}, hash ...{h[::-1].hex()[:16]})")
                            record_ticket(DIFF1_TARGET / h_int, n, rig.name)
                except queue.Empty:
                    pass
                except ConnectionError as e:
                    drop_cpu(e)

            # 2) hotplug: every 5 s look for newly plugged devices
            if time.time() - last_scan > 5:
                last_scan = time.time()
                for port in find_bf1_ports():
                    if port not in sticks:
                        try:
                            sticks[port] = Stick(port)
                            print(f"[+] {sticks[port].name} joined the game")
                            warned_empty = False
                        except (OSError, serial.SerialException):
                            pass  # port not ready yet — retry on the next scan
                bfl_present = find_bfl_ports()
                bfl_bad.intersection_update(bfl_present)   # unplugged -> forget the verdict
                for port in bfl_present:
                    if port not in jals and port not in bfl_bad:
                        try:
                            jals[port] = Jalapeno(port)
                            print(f"[+] {jals[port].name} joined the game")
                            warned_empty = False
                        except ValueError as e:
                            print(f"[?] {e} — ignoring this port")
                            bfl_bad.add(port)
                        except (OSError, serial.SerialException):
                            pass
                if not sticks and not jals and not warned_empty:
                    if rig is None:
                        print("No miner connected — plug a Blue Fury or a Jalapeno in, it will join automatically.")
                    else:
                        print("No miner connected — the CPU keeps playing; a device joins automatically when plugged.")
                    warned_empty = True

            # 3) serve each stick
            for port, stick in list(sticks.items()):
                try:
                    # a fresh job (every ~1.6 s, or after a reset / new block)
                    if stick.send_next or time.time() - stick.last_job_t > BF1_JOB_SECONDS:
                        header76, en2, ntime = build_work(st, extranonce2)
                        extranonce2 += 1
                        stick.s.write(bf1_packet(header76))
                        stick.in_flight.append((header76, en2, ntime, last_job))
                        del stick.in_flight[:-3]
                        stick.send_next = False
                        stick.last_job_t = time.time()

                    # stick replies
                    data = stick.pending + stick.s.read(7 * 8)
                    if len(data) > len(stick.pending):
                        stick.last_frame_t = time.time()
                        stick.reset_sent = False
                    else:
                        silence = time.time() - stick.last_frame_t
                        if silence > 20 and not stick.reset_sent:
                            print(f"[watchdog] {stick.name} silent for 20 s — sending reset")
                            stick.s.write(b"R")
                            stick.reset_sent = True
                            stick.send_next = True
                        elif silence > 40:
                            raise serial.SerialException("stick not responding")

                    while len(data) >= 7:
                        # frame alignment: a frame starts with 'RR', 'WW' or 'SD';
                        # otherwise shift one byte (late/truncated reply)
                        if data[:2] not in (b"RR", b"WW", b"SD"):
                            data = data[1:]
                            continue
                        frame, data = data[:7], data[7:]
                        if frame[:2] != b"SD" or not stick.in_flight:
                            continue
                        candidate = bitfury_decnonce(struct.unpack("<I", frame[3:7])[0])
                        # the chip double-buffers jobs, so results may belong to older
                        # work — try the candidate against the last 3 jobs
                        for header76, en2, ntime, job_id in reversed(stick.in_flight):
                            hit = False
                            for off in OFFSETS:
                                # chip byte order -> bitcoin nonce = byte-swapped value
                                n = struct.unpack("<I", struct.pack(">I", (candidate + off) & _M))[0]
                                h = dsha(header76 + struct.pack("<I", n))
                                h_int = int.from_bytes(h, "little")
                                if h_int <= DIFF1_TARGET:
                                    hit = True
                                    key = (en2, n)
                                    if key in seen:
                                        continue    # chip repeats result frames — count each hit once
                                    seen.add(key)
                                    stick.hits.append(time.time())
                                    if h_int <= target:
                                        st.send("mining.submit",
                                                [WORKER, job_id, en2, ntime, f"{n:08x}"],
                                                who=stick.name)
                                        stick.shares += 1
                                        print(f"[share] nonce {n:#010x} sent to pool "
                                              f"({stick.name}, hash ...{h[::-1].hex()[:16]})")
                                        record_ticket(DIFF1_TARGET / h_int, n, stick.name)
                            if hit:
                                break
                    stick.pending = data

                except (OSError, serial.SerialException):
                    print(f"[-] {stick.name} lost — unplug & replug it to rejoin")
                    stick.close()
                    del sticks[port]

            # 3b) serve each Jalapeno: keep its thread fed, collect its candidates
            for port, jal in list(jals.items()):
                if not jal.alive:
                    print(f"[-] {jal.name} lost — check power & USB, it rejoins automatically")
                    jal.close()
                    del jals[port]
                    continue
                while jal.work_q.qsize() < 6:
                    header76, en2, ntime = build_work(st, extranonce2)
                    extranonce2 += 1
                    jal.work_q.put((en2, header76, ntime, last_job))
                try:
                    while True:
                        en2, header76, ntime, job_id, n = jal.out_q.get_nowait()
                        key = (en2, n)
                        if key in seen:
                            continue    # device may repeat results — count each once
                        h = dsha(header76 + struct.pack("<I", n))
                        h_int = int.from_bytes(h, "little")
                        if h_int > DIFF1_TARGET:
                            continue    # noise / hardware error, not a real find
                        seen.add(key)
                        jal.hits.append(time.time())
                        if h_int <= target:
                            st.send("mining.submit",
                                    [WORKER, job_id, en2, ntime, f"{n:08x}"], who=jal.name)
                            jal.shares += 1
                            print(f"[share] nonce {n:#010x} sent to pool "
                                  f"({jal.name}, hash ...{h[::-1].hex()[:16]})")
                            record_ticket(DIFF1_TARGET / h_int, n, jal.name)
                except queue.Empty:
                    pass

            # 4) dashboard stats + a status line once per minute
            devices = [
                {"name": v.name, "port": v.port, "hs": round(v.hs(), 1), "shares": v.shares}
                for v in sticks.values()
            ] + [
                {"name": v.name, "port": v.port, "hs": round(v.hs(), 1),
                 "shares": v.shares, "temp": v.temp}
                for v in jals.values()
            ]
            if rig is not None:
                devices.append({"name": rig.name, "port": "—",
                                "hs": round(rig.hs(), 1), "shares": rig.shares})
            with AXEOS_LOCK:
                devices.extend(AXEOS.values())
            with POOLW_LOCK:
                devices.extend(POOLW.values())
            if CFG.get("browser_mining"):
                devices.extend(web_live_players())
            with STATS_LOCK:
                STATS["pool"]["difficulty"] = st.difficulty
                STATS["devices"] = devices
                STATS["accepted"] = accepted
                STATS["rejected"] = rejected
                now_ms = int(time.time() * 1000)
                if not HISTORY or now_ms - HISTORY[-1]["t"] >= HISTORY_EVERY * 1000:
                    HISTORY.append({"t": now_ms, "m": {d["name"]: d["hs"] for d in devices}})
            if len(seen) > 4000:
                seen.clear()   # old jobs never come back; no need to keep the memory
            if time.time() - last_status > 60:
                last_status = time.time()
                total = sum(d["hs"] for d in devices)
                print(f"[status] sticks: {len(sticks)}"
                      + (f" + {len(jals)} Jalapeno" if jals else "")
                      + (f" + {rig.name}" if rig is not None else "")
                      + f", ~{total / 1e9:.3f} GH/s total, "
                        f"accepted: {accepted}, rejected: {rejected}, diff: {st.difficulty}")

            time.sleep(0.02)
    finally:
        cpu_link["over"] = True
        for conn in (st_cpu, cpu_link["ready"]):
            if conn is not None:
                try:
                    conn.sock.close()
                except OSError:
                    pass
        for stick in sticks.values():
            stick.close()
        for jal in jals.values():
            jal.close()
        with WEB_LOCK:
            WEB["job"] = None      # browsers wait until the new session hands out work


def main() -> None:
    """Run forever with self-healing: a pool outage costs a 10 s pause and a fresh
    session; sticks attach/detach on their own at runtime (hotplug)."""
    load_best()
    start_dashboard_server()
    rig = None
    if CFG.get("cpu_mining"):
        n = int(CFG.get("cpu_workers") or 0)
        if n <= 0:
            n = max(1, (os.cpu_count() or 2) - 1)   # leave one core for the human
        rig = CpuRig(n)
        print(f"[cpu] {rig.name} joined the game — every hash is a \"ticket\"")
    hosts = [str(h).strip() for h in (CFG.get("axeos_devices") or []) if str(h).strip()]
    if hosts:
        threading.Thread(target=axeos_watch, args=(hosts,), daemon=True).start()
        print(f"[axeos] watching {', '.join(hosts)} — they mine on their own, "
              f"we only show them")
    pworkers = [str(w).strip() for w in (CFG.get("pool_workers") or []) if str(w).strip()]
    threading.Thread(target=poolw_watch, args=(pworkers, BTC_ADDRESS), daemon=True).start()
    if pworkers:
        print(f"[pool] also showing workers the pool sees: {', '.join(pworkers)}")
    if CFG.get("browser_mining"):
        print(f"[web] browser players welcome — open the dashboard and press PLAY "
              f"(phones: http://PC-IP:{DASHBOARD_PORT})")
    try:
        while True:
            try:
                run_session(rig)
            except KeyboardInterrupt:
                raise
            except (ConnectionError, OSError, serial.SerialException) as e:
                print(f"[watchdog] outage: {e} — retrying in 10 s")
                time.sleep(10)
    finally:
        if rig is not None:
            rig.close()


if __name__ == "__main__":
    multiprocessing.freeze_support()
    try:
        main()
    except KeyboardInterrupt:
        print("\nDone — mining stopped.")

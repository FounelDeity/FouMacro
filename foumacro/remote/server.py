"""HTTP pairing & remote-control server for FouMacro mini.

Supports:
- Anywhere access (cellular data & any Wi-Fi) via an automatic Cloudflare HTTPS Quick Tunnel
- Local Wi-Fi only mode
- Custom URL mode (Tailscale / ngrok / reverse proxy / domain)

Only runs when the user enables it in the Pair Phone dialog (off by default).
Never imports PySide6, never exposes webhooks, server links, or device tokens.
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, urlparse

from .. import __version__
from ..alerts.biomes import LASTS, hexcolour, pretty
from ..core.config import DEFAULTS, PRESETS, _same_kind
from ..core.state import State

log = logging.getLogger("foumacro.remote")

MAX_BODY = 64_000
DEFAULT_CODE_TTL_S = 180
PAIR_FAIL_LIMIT = 5
PAIR_FAIL_WINDOW_S = 60.0

_FALLBACK_TOOLS = (
    ("Strange Controller", "items.sc_enabled"),
    ("Biome Randomizer", "items.br_enabled"),
)
_FALLBACK_SELECTOR = "Biome Selector"

_CF_URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com", re.I)

# Allowlisted settings that FouMacro mini may read and update.
ALLOWED_SETTINGS: tuple[str, ...] = (
    "anti_afk.enabled",
    "anti_afk.every_min",
    "auto_roll.enabled",
    "auto_roll.every_min",
    "biome_watch.enabled",
    "fishing.enabled",
    "fishing.vip",
    "fishing.low_fps",
    "fishing.full_bag_check",
    "fishing.sell_every",
    "fishing.sell_all",
    "fishing.sell_amount",
    "fishing.shop_enabled",
    "items.sc_br_enabled",
    "items.sc_enabled",
    "items.br_enabled",
    "items.sc_every_min",
    "items.br_every_min",
    "items.selector_enabled",
    "items.selector_biome",
    "items.pop_enabled",
    "crafting.enabled",
    "crafting.heavenly_enabled",
    "crafting.turn_min",
    "merchant.enabled",
    "merchant.collect_enabled",
    "merchant.from_chat",
    "merchant.from_cache",
    "aura.keep_enabled",
    "aura.clip_enabled",
    "eden.enabled",
    "eden.walk",
    "chalice.enabled",
    "memory.enabled",
    "fischl.enabled",
    "fischl.vip",
    "fischl.vip_plus",
    "quests.enabled",
    "quests.dismiss",
    "server.auto_reconnect",
    "alerts.enabled",
    "input.dry_run",
    "input.smooth_cursor",
    "performance.mode",
    "watchdog.enabled",
)
_ALLOWED_SET = set(ALLOWED_SETTINGS)


def _default_for(key: str):
    node = DEFAULTS
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def _cloudflared_download_url() -> str:
    if sys.platform == "win32":
        return "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe"
    if sys.platform == "darwin":
        return "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-darwin-amd64.tgz"
    return "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64"


class CloudflareTunnel:
    """Manages an encrypted Cloudflare Quick Tunnel (`*.trycloudflare.com`) for anywhere access."""

    def __init__(self, home: Path | None = None):
        self.home = Path(home) if home is not None else None
        self._lock = threading.RLock()
        self._proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self.state = "stopped"          # stopped | downloading | starting | ready | error
        self.public_url = ""
        self.error = ""
        self._port = 0

    def _bin_dir(self) -> Path:
        if self.home is not None:
            return self.home / "bin"
        return Path(tempfile.gettempdir()) / "foumacro_bin"

    def _binary_name(self) -> str:
        return "cloudflared.exe" if sys.platform == "win32" else "cloudflared"

    def find_binary(self) -> Path | None:
        on_path = shutil.which("cloudflared")
        if on_path:
            return Path(on_path)
        local = self._bin_dir() / self._binary_name()
        if local.is_file() and local.stat().st_size > 1_000_000:
            return local
        if getattr(sys, "frozen", False):
            beside = Path(sys.executable).parent / self._binary_name()
            if beside.is_file():
                return beside
        return None

    def _ensure_binary(self) -> Path:
        found = self.find_binary()
        if found is not None:
            return found
        with self._lock:
            self.state = "downloading"
            self.error = ""
        target_dir = self._bin_dir()
        target_dir.mkdir(parents=True, exist_ok=True)
        dest = target_dir / self._binary_name()
        tmp = dest.with_suffix(".tmp")
        url = _cloudflared_download_url()
        log.info("Downloading cloudflared from %s", url)
        req = urllib.request.Request(url, headers={"User-Agent": f"FouMacro/{__version__}"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp, open(tmp, "wb") as out:
                while not self._stop_event.is_set():
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    out.write(chunk)
            if self._stop_event.is_set():
                tmp.unlink(missing_ok=True)
                raise InterruptedError("Tunnel cancelled")
            if sys.platform != "win32":
                os.chmod(tmp, 0o755)
            os.replace(tmp, dest)
            return dest
        except Exception:
            tmp.unlink(missing_ok=True)
            raise

    def start(self, port: int) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive() and self._port == port:
                return
        self.stop()
        with self._lock:
            self._port = port
            self._stop_event = threading.Event()
            self.state = "starting"
            self.public_url = ""
            self.error = ""
            self._thread = threading.Thread(target=self._run, args=(port, self._stop_event), name="cf-tunnel", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            ev = self._stop_event
            proc = self._proc
            th = self._thread
            self._proc = None
            self._thread = None
            self.state = "stopped"
            self.public_url = ""
            self.error = ""
            self._port = 0
        ev.set()
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if th is not None and th is not threading.current_thread():
            th.join(timeout=1.5)

    def _run(self, port: int, stop_ev: threading.Event) -> None:
        try:
            exe = self._ensure_binary()
            if stop_ev.is_set():
                return
            with self._lock:
                self.state = "starting"
                self.error = ""
            kwargs: dict = {
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
            }
            if sys.platform == "win32":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            proc = subprocess.Popen(
                [str(exe), "tunnel", "--url", f"http://127.0.0.1:{port}", "--no-autoupdate"],
                **kwargs,
            )
            with self._lock:
                if stop_ev.is_set():
                    proc.terminate()
                    return
                self._proc = proc
            if proc.stderr is not None:
                for line in proc.stderr:
                    if stop_ev.is_set():
                        break
                    m = _CF_URL_RE.search(line)
                    if m:
                        url = m.group(0).rstrip("/")
                        with self._lock:
                            self.public_url = url
                            self.state = "ready"
                            self.error = ""
                        log.info("Cloudflare tunnel ready: %s", url)
            rc = proc.wait()
            if not stop_ev.is_set():
                with self._lock:
                    if self.state != "ready":
                        self.state = "error"
                        self.error = f"Tunnel exited unexpectedly (code {rc})."
                    else:
                        self.state = "stopped"
                        self.public_url = ""
        except InterruptedError:
            pass
        except Exception as e:
            if not stop_ev.is_set():
                with self._lock:
                    self.state = "error"
                    self.error = f"Could not start secure tunnel: {e}"
                log.warning("Cloudflare tunnel error: %s", e)


def local_ip() -> str:
    """Best-effort LAN IPv4 address without sending any packets."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except OSError:
        pass
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if ip and not ip.startswith("127."):
            return ip
    except OSError:
        pass
    return "127.0.0.1"


def _clean_base_url(raw: str) -> str:
    text = (raw or "").strip().rstrip("/")
    if not text:
        return ""
    if "://" not in text:
        text = "https://" + text
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/")


def _state_pill(engine) -> tuple[str, str]:
    if getattr(engine.world, "visiting", "") and engine.state is State.RUNNING:
        return "On a trip", "on"
    return {
        State.IDLE: ("Not running", "off"),
        State.STARTING: ("Starting", "on"),
        State.RUNNING: ("Running", "good"),
        State.PAUSED: ("Stopped", "warn"),
        State.RECOVERING: ("Getting unstuck", "warn"),
        State.RECONNECTING: ("Joining", "warn"),
        State.STOPPING: ("Stopping", "warn"),
        State.KILLED: ("Terminated", "off"),
    }[engine.state]


def _headline(app) -> tuple[str, str]:
    e = app.engine
    s = e.state
    if s is State.IDLE:
        if e.machine.why and e.machine.why != "Stopped by you":
            return "Stopped", e.machine.why
        has_win = app.windows.find() is not None if app.windows is not None else False
        return (
            ("Ready when you are", "Press Start, then leave the mouse and keyboard alone")
            if has_win
            else ("Open Sol's RNG to begin", "Join your server in Roblox, then come back here and press Start")
        )
    if s is State.KILLED:
        return "Terminated", "The run has ended and all keys are up. Press Start to begin again"
    if s is State.PAUSED:
        return (
            "Stopped",
            "Press Continue to carry on, or Start to begin again"
            if e.machine.why == "Stopped by you"
            else e.machine.why,
        )
    if s is State.RECOVERING:
        return "Getting unstuck", e.phase
    if s is State.RECONNECTING:
        return (
            e.phase if e.phase.startswith("Going to") else "Taking you back to your server",
            e.step_name or e.phase,
        )
    if s in (State.STARTING, State.STOPPING):
        return ("Starting" if s is State.STARTING else "Stopping"), ""
    if e.queue.active is None and "Waiting for the next" in (e.phase or ""):
        return "All caught up", "The next job starts by itself when it's time"
    return e.phase or "Working", e.step_name


class RemoteServer:
    """Thread-safe HTTP server for pairing and controlling FouMacro from anywhere."""

    def __init__(self, app, host: str = "0.0.0.0"):
        self.app = app
        self.host = host
        self.pc_name = socket.gethostname() or "FouMacro PC"
        self.tunnel = CloudflareTunnel(getattr(app.cfg, "home", None))
        self._lock = threading.RLock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._port = 0
        self._pair_code = ""
        self._pair_expires = 0.0
        self._pair_fails: list[float] = []
        self._enable_tunnel = True
        self.last_error = ""
        self._session_rolls = 0
        self._best_aura: tuple[int, str] | None = None
        try:
            self.app.bus.on("aura", self._on_aura)
            self.app.bus.on("run", self._on_run)
        except Exception:
            pass

    @staticmethod
    def _aura_odds(name: str, biome: str = "") -> int:
        if not name:
            return 0
        try:
            from ..routines.upkeep import odds
            val = odds(name, biome)
            return int(val or 0)
        except Exception:
            return 0

    @staticmethod
    def _is_real_aura(name: str) -> bool:
        clean = (name or "").strip().lower()
        return bool(clean) and clean not in ("_none_", "none", "nothing")

    def _note_aura(self, name: str, biome: str = "") -> None:
        clean = (name or "").strip()
        if not self._is_real_aura(clean):
            return
        score = self._aura_odds(clean, biome)
        with self._lock:
            if self._best_aura is None or score > self._best_aura[0] or (
                score == self._best_aura[0] and not self._best_aura[1]
            ):
                self._best_aura = (score, clean)

    def _on_aura(self, _kind, d) -> None:
        try:
            name = str(d.get("name") or "").strip()
            biome = str(d.get("biome") or getattr(self.app.engine.world, "biome", "") or "")
            if not self._is_real_aura(name):
                return
            self._note_aura(name, biome)
            if d.get("running") or self.app.engine.machine.active:
                with self._lock:
                    self._session_rolls += 1
        except Exception:
            pass

    def _on_run(self, _kind, d) -> None:
        try:
            if d.get("what") == "started":
                with self._lock:
                    self._session_rolls = 0
                    self._best_aura = None
        except Exception:
            pass

    @property
    def running(self) -> bool:
        with self._lock:
            return self._server is not None

    @property
    def port(self) -> int:
        with self._lock:
            if self._server is not None:
                return self._port
        return int(self.app.cfg.get("remote.port") or 8765)

    @property
    def mode(self) -> str:
        m = str(self.app.cfg.get("remote.mode") or "tunnel").strip().lower()
        return m if m in ("tunnel", "lan", "custom") else "tunnel"

    @property
    def local_url(self) -> str:
        return f"http://{local_ip()}:{self.port}"

    @property
    def public_url(self) -> str:
        if self.mode == "custom":
            return _clean_base_url(str(self.app.cfg.get("remote.custom_url") or ""))
        if self.mode == "tunnel":
            return self.tunnel.public_url
        return ""

    @property
    def tunnel_state(self) -> str:
        return self.tunnel.state

    @property
    def tunnel_error(self) -> str:
        return self.tunnel.error

    def start(self, port: int | None = None, enable_tunnel: bool = True) -> bool:
        with self._lock:
            self._enable_tunnel = enable_tunnel
            if self._server is not None:
                self.apply_mode()
                return True
            target_port = int(self.app.cfg.get("remote.port") or 8765) if port is None else int(port)
            try:
                srv = ThreadingHTTPServer((self.host, target_port), self._make_handler())
            except OSError as e:
                self.last_error = f"Could not listen on port {target_port}: {e}"
                log.warning("Remote server failed: %s", self.last_error)
                return False
            srv.daemon_threads = True
            self._server = srv
            self._port = srv.server_address[1]
            self.last_error = ""
            self._thread = threading.Thread(target=srv.serve_forever, name="remote-server", daemon=True)
            self._thread.start()
            if not self._pair_code or time.time() >= self._pair_expires:
                self.new_pairing_code()
            log.info("Remote server listening on %s:%d (mode=%s)", self.host, self._port, self.mode)
        self.apply_mode()
        return True

    def apply_mode(self) -> None:
        if self.running and self._enable_tunnel and self.mode == "tunnel":
            self.tunnel.start(self.port)
        else:
            self.tunnel.stop()

    def retry_tunnel(self) -> None:
        if self.running and self.mode == "tunnel":
            self.tunnel.stop()
            self.tunnel.start(self.port)

    def stop(self) -> None:
        self.tunnel.stop()
        with self._lock:
            srv, th = self._server, self._thread
            self._server = None
            self._thread = None
            self._port = 0
        if srv is not None:
            try:
                srv.shutdown()
            except OSError:
                pass
            try:
                srv.server_close()
            except OSError:
                pass
        if th is not None and th is not threading.current_thread():
            th.join(timeout=1.5)

    def restart(self) -> bool:
        enable_tunnel = self._enable_tunnel
        self.stop()
        return self.start(enable_tunnel=enable_tunnel)

    # ---------------------------------------------------------------- pairing & devices
    def new_pairing_code(self, ttl_s: int = DEFAULT_CODE_TTL_S) -> tuple[str, float]:
        with self._lock:
            self._pair_code = secrets.token_hex(4).upper()
            self._pair_expires = time.time() + max(15, ttl_s)
            return self._pair_code, self._pair_expires

    def pairing_uri(self) -> tuple[str, str, float]:
        with self._lock:
            if not self._pair_code or time.time() >= self._pair_expires:
                self.new_pairing_code()
            code, exp = self._pair_code, self._pair_expires
        loc = self.local_url
        mode = self.mode
        if mode == "tunnel":
            pub = self.public_url
            if not pub:
                return "", code, exp
            uri = f"foumacro://pair?url={quote(pub, safe='')}&local={quote(loc, safe='')}&code={code}"
            return uri, code, exp
        if mode == "custom":
            pub = self.public_url
            if not pub:
                return "", code, exp
            uri = f"foumacro://pair?url={quote(pub, safe='')}&local={quote(loc, safe='')}&code={code}"
            return uri, code, exp
        uri = f"foumacro://pair?url={quote(loc, safe='')}&code={code}"
        return uri, code, exp

    def devices(self) -> list[dict]:
        raw = self.app.cfg.get("remote.devices")
        if not isinstance(raw, list):
            return []
        return [
            {
                "id": str(d.get("id", "")),
                "name": str(d.get("name", "Phone")),
                "paired_at": float(d.get("paired_at", 0) or 0),
                "last_seen": float(d.get("last_seen", 0) or 0),
            }
            for d in raw
            if isinstance(d, dict) and d.get("id") and d.get("token")
        ]

    def remove_device(self, device_id: str) -> bool:
        raw = self.app.cfg.get("remote.devices")
        if not isinstance(raw, list):
            return False
        kept = [d for d in raw if isinstance(d, dict) and d.get("id") != device_id]
        if len(kept) == len(raw):
            return False
        self.app.cfg.set("remote.devices", kept)
        return True

    def clear_devices(self) -> None:
        self.app.cfg.set("remote.devices", [])

    def _is_pair_rate_limited(self) -> bool:
        now = time.monotonic()
        with self._lock:
            self._pair_fails = [t for t in self._pair_fails if now - t < PAIR_FAIL_WINDOW_S]
            return len(self._pair_fails) >= PAIR_FAIL_LIMIT

    def _record_pair_failure(self) -> None:
        with self._lock:
            self._pair_fails.append(time.monotonic())

    def _consume_code(self, code: str) -> bool:
        if not code:
            return False
        with self._lock:
            if not self._pair_code or time.time() >= self._pair_expires:
                return False
            if not hmac.compare_digest(code.strip().upper(), self._pair_code):
                return False
            self._pair_code = ""
            self._pair_expires = 0.0
            self._pair_fails.clear()
            return True

    def _register_device(self, name: str) -> dict:
        now = time.time()
        dev_id = secrets.token_hex(6)
        token = secrets.token_urlsafe(32)
        clean_name = (name or "FouMacro mini").strip()[:48] or "FouMacro mini"
        entry = {
            "id": dev_id,
            "name": clean_name,
            "token": token,
            "paired_at": now,
            "last_seen": now,
        }
        existing = self.app.cfg.get("remote.devices")
        devices = list(existing) if isinstance(existing, list) else []
        devices.append(entry)
        self.app.cfg.set("remote.devices", devices)
        try:
            self.app.bus.emit("remote", what="paired", name=clean_name, device_id=dev_id)
        except Exception:
            pass
        return entry

    def _auth_device(self, header: str) -> dict | None:
        if not header or not header.lower().startswith("bearer "):
            return None
        token = header[7:].strip()
        if not token:
            return None
        raw = self.app.cfg.get("remote.devices")
        if not isinstance(raw, list):
            return None
        found = None
        for d in raw:
            if isinstance(d, dict) and d.get("token") and hmac.compare_digest(token, str(d["token"])):
                found = d
                break
        if found is None:
            return None
        now = time.time()
        if now - float(found.get("last_seen", 0) or 0) >= 15.0:
            updated = [
                ({**d, "last_seen": now} if d.get("id") == found.get("id") else d)
                for d in raw
                if isinstance(d, dict)
            ]
            self.app.cfg.set("remote.devices", updated)
        return found

    # ---------------------------------------------------------------- payloads
    def status_payload(self) -> dict:
        app = self.app
        e = app.engine
        w = e.world
        now = app.clock.now()
        wall = app.clock.wall()

        with w.lock:
            biome = w.biome or ""
            biome_at = w.biome_at
            biome_wall = w.biome_wall
            game_time, game_clock, game_solar_deg, game_solar_pm = w.live_time(now)
            aura = w.aura or ""
            in_menu = bool(w.in_menu)
            visiting = getattr(w, "visiting", "") or ""
            fish_points = w.fish_points
            world_recent = list(w.recent)

        elapsed_s = max(0.0, now - biome_at) if biome and biome_at else 0.0
        duration_s = float(LASTS.get(biome.upper(), 0)) if biome else 0.0
        remaining_s = max(0.0, duration_s - elapsed_s) if duration_s > 0 else 0.0

        seen: set[tuple[int, str]] = set()
        merged: list[tuple[float, str]] = []
        stats_rows: list[tuple[float, str]] = []
        if app.stats is not None:
            try:
                stats_rows = list(app.stats.recent_biomes(3 * 3600))
            except Exception:
                stats_rows = []
        for at, name in sorted([*world_recent, *stats_rows], key=lambda item: item[0], reverse=True):
            if not name:
                continue
            key = (int(round(at)), name.upper())
            if key in seen:
                continue
            seen.add(key)
            merged.append((float(at), name))
            if len(merged) >= 60:
                break

        weather_history = [
            {
                "at": at,
                "biome": name,
                "pretty": pretty(name),
                "color": hexcolour(name),
            }
            for at, name in merged
        ]

        counts: dict[str, int] = {}
        biomes_seen = 0
        report_data: dict = {}
        if self._is_real_aura(aura):
            self._note_aura(aura, biome)
        with self._lock:
            session_rolls = int(self._session_rolls)
            tracked_best = self._best_aura
        world_session_rolls = w.session_rolls()
        world_total_rolls = w.rolls_total

        def _pick_best_aura(rep_auras) -> dict | None:
            candidates: list[tuple[int, str]] = []
            if rep_auras:
                candidates.append((int(rep_auras[0][0]), str(rep_auras[0][1])))
            if tracked_best is not None and self._is_real_aura(tracked_best[1]):
                candidates.append((int(tracked_best[0]), str(tracked_best[1])))
            if self._is_real_aura(aura):
                candidates.append((self._aura_odds(aura, biome), aura))
            if not candidates:
                return None
            candidates.sort(key=lambda t: t[0], reverse=True)
            return {"name": candidates[0][1], "odds": int(candidates[0][0])}

        if app.stats is not None:
            try:
                totals = app.stats.totals("Last run")
                biomes_seen = int(sum(totals["biome"].values()))
                counts = {k: int(v) for k, v in totals["count"].items() if v}
            except Exception:
                pass
            try:
                rep = app.stats.report(app.stats.since("Last run"))
                report_data = {
                    "working_s": round(rep.running_s, 1),
                    "uptime": round(rep.uptime, 3),
                    "fish": int(rep.fish),
                    "fish_per_hour": round(rep.fish_an_hour, 1),
                    "biomes_started": int(sum(rep.biomes.values())),
                    "items_used": int(sum(int(c.get("used", 0)) for c in rep.items.values())),
                    "items_breakdown": {
                        tool: int(c.get("used", 0))
                        for tool, c in rep.items.items()
                        if c.get("used", 0)
                    },
                    "merchants": {k: int(v) for k, v in rep.merchants.items() if v},
                    "best_aura": _pick_best_aura(rep.auras),
                    "rare_rolls": len(rep.auras),
                    "rolls": max(world_session_rolls, session_rolls, len(rep.auras)),
                    "total_rolls": world_total_rolls,
                    "reconnects": int(rep.back),
                    "lost": int(rep.lost),
                    "biome_s": {pretty(b): round(s, 1) for b, s in rep.biome_s.most_common(6)},
                    "timeline": [
                        {
                            "from": round(a, 1),
                            "to": round(b, 1),
                            "biome": bm,
                            "pretty": pretty(bm),
                            "color": hexcolour(bm),
                        }
                        for a, b, bm in rep.timeline[-24:]
                    ],
                }
            except Exception:
                report_data = {}
        if not report_data:
            best = _pick_best_aura(None)
            rolls_val = max(world_session_rolls, session_rolls)
            if best is not None or rolls_val > 0 or world_total_rolls is not None:
                report_data = {
                    "best_aura": best,
                    "rare_rolls": 0,
                    "rolls": rolls_val,
                    "total_rolls": world_total_rolls,
                }

        cooldowns: list[dict] = []
        try:
            try:
                from ..routines.items import SELECTOR, TOOLS
                tool_pairs = [(t, switch) for t, (switch, *_) in TOOLS.items()]
                selector_name = SELECTOR
            except ImportError:
                tool_pairs = list(_FALLBACK_TOOLS)
                selector_name = _FALLBACK_SELECTOR
            tools = [t for t, switch in tool_pairs if app.cfg.get(switch)] if app.cfg.get("items.sc_br_enabled") else []
            if app.cfg.get("items.selector_enabled"):
                tools.append(selector_name)
            for t in tools:
                rem = max(0.0, float(app.cooldowns.remaining(t)))
                rec = app.cooldowns.record(t)
                cooldowns.append({"name": t, "remaining_s": round(rem, 1), "outcome": rec.outcome or ""})
        except Exception:
            pass

        queue_items: list[dict] = []
        try:
            for task in e.queue.waiting()[:5]:
                queue_items.append({
                    "title": task.title,
                    "due_in_s": round(max(0.0, task.due - now), 1),
                    "attempts": task.attempts,
                })
        except Exception:
            pass

        state_label, state_role = _state_pill(e)
        head, detail = _headline(app)
        running_s = max(0.0, now - e.started_at) if e.machine.active and e.started_at else 0.0
        screen = ""
        try:
            screen = app.detector.last.screen
        except Exception:
            pass

        return {
            "pc": self.pc_name,
            "version": __version__,
            "mode": self.mode,
            "state": e.state.value,
            "state_label": state_label,
            "state_role": state_role,
            "active": bool(e.machine.active),
            "headline": head,
            "detail": detail,
            "biome": biome,
            "biome_pretty": pretty(biome) if biome else "No biome yet",
            "biome_color": hexcolour(biome) if biome else "#4f63b0",
            "biome_at": biome_wall,
            "biome_elapsed_s": round(elapsed_s, 1),
            "biome_duration_s": duration_s,
            "biome_remaining_s": round(remaining_s, 1),
            "game_time": game_time,
            "game_clock": game_clock,
            "game_solar_deg": game_solar_deg,
            "game_solar_pm": game_solar_pm,
            "server_time": wall,
            "aura": aura,
            "in_menu": in_menu,
            "visiting": visiting,
            "fish_points": fish_points,
            "running_s": round(running_s, 1),
            "roblox_screen": screen,
            "weather_history": weather_history,
            "stats": {
                "biomes_seen": biomes_seen,
                "counts": counts,
            },
            "report": report_data,
            "cooldowns": cooldowns,
            "queue": queue_items,
        }

    def settings_payload(self) -> dict:
        cfg = self.app.cfg
        values = {k: cfg.get(k) for k in ALLOWED_SETTINGS}
        active_preset = ""
        for name, preset_map in PRESETS.items():
            if all(cfg.get(k) == v for k, v in preset_map.items()):
                active_preset = name
                break
        return {
            "values": values,
            "presets": list(PRESETS.keys()),
            "active_preset": active_preset,
        }

    def apply_settings(self, body: dict) -> tuple[bool, str]:
        cfg = self.app.cfg
        updates: dict = {}
        preset = body.get("preset")
        if preset is not None:
            if preset not in PRESETS:
                return False, f"Unknown preset: {preset}"
            for k, v in PRESETS[preset].items():
                if k in _ALLOWED_SET:
                    updates[k] = v

        raw_updates = body.get("updates")
        if raw_updates is None:
            raw_updates = {k: v for k, v in body.items() if k != "preset"}
        if not isinstance(raw_updates, dict):
            return False, "Invalid updates payload"

        for k, v in raw_updates.items():
            if k not in _ALLOWED_SET:
                return False, f"Setting not allowed: {k}"
            default = _default_for(k)
            if not _same_kind(v, default):
                return False, f"Invalid value type for {k}"
            updates[k] = v

        if updates:
            cfg.update(updates)
        return True, ""

    def run_action(self, action: str) -> tuple[bool, str]:
        name = (action or "").strip().lower()
        if name == "start":
            self.app.start()
        elif name == "stop":
            self.app.stop()
        elif name == "resume":
            self.app.resume()
        elif name in ("terminate", "kill"):
            self.app.terminate()
        else:
            return False, f"Unknown action: {action}"
        return True, ""

    # ---------------------------------------------------------------- HTTP handler
    def _make_handler(self):
        srv = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):  # noqa: A002
                pass

            def _send(self, code: int, data: dict | None = None) -> None:
                body = b"" if data is None else json.dumps(data, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, ngrok-skip-browser-warning")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                if data is not None:
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def _read_json(self) -> dict | None:
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    return None
                if length < 0 or length > MAX_BODY:
                    return None
                if length == 0:
                    return {}
                try:
                    data = json.loads(self.rfile.read(length).decode("utf-8"))
                except (OSError, ValueError):
                    return None
                return data if isinstance(data, dict) else None

            def _require_auth(self) -> dict | None:
                dev = srv._auth_device(self.headers.get("Authorization", ""))
                if dev is None:
                    self._send(401, {"error": "Unauthorized"})
                return dev

            def do_OPTIONS(self) -> None:  # noqa: N802
                self._send(204, None)

            def do_GET(self) -> None:  # noqa: N802
                path = urlparse(self.path).path.rstrip("/") or "/"
                if path == "/ping":
                    self._send(200, {
                        "ok": True,
                        "app": "FouMacro",
                        "version": __version__,
                        "pc": srv.pc_name,
                        "mode": srv.mode,
                    })
                    return
                if path == "/status":
                    if self._require_auth() is None:
                        return
                    self._send(200, srv.status_payload())
                    return
                if path == "/settings":
                    if self._require_auth() is None:
                        return
                    self._send(200, srv.settings_payload())
                    return
                self._send(404, {"error": "Not found"})

            def do_POST(self) -> None:  # noqa: N802
                path = urlparse(self.path).path.rstrip("/") or "/"
                if path == "/pair":
                    if srv._is_pair_rate_limited():
                        self._send(429, {"error": "Too many attempts. Wait a minute and try again."})
                        return
                    body = self._read_json()
                    if body is None:
                        self._send(400, {"error": "Invalid JSON"})
                        return
                    code = str(body.get("code", ""))
                    if not srv._consume_code(code):
                        srv._record_pair_failure()
                        self._send(401, {"error": "Code expired or invalid. Press 'New code' on the PC."})
                        return
                    dev = srv._register_device(str(body.get("name", "")))
                    self._send(200, {
                        "token": dev["token"],
                        "pc": srv.pc_name,
                        "device_id": dev["id"],
                        "version": __version__,
                    })
                    return

                if path == "/settings":
                    if self._require_auth() is None:
                        return
                    body = self._read_json()
                    if body is None:
                        self._send(400, {"error": "Invalid JSON"})
                        return
                    ok, err = srv.apply_settings(body)
                    if not ok:
                        self._send(400, {"error": err})
                        return
                    self._send(200, srv.settings_payload())
                    return

                if path == "/action":
                    if self._require_auth() is None:
                        return
                    body = self._read_json()
                    if body is None:
                        self._send(400, {"error": "Invalid JSON"})
                        return
                    ok, err = srv.run_action(str(body.get("action", "")))
                    if not ok:
                        self._send(400, {"error": err})
                        return
                    self._send(200, {"ok": True, "state": srv.app.engine.state.value})
                    return

                if path == "/unpair":
                    dev = self._require_auth()
                    if dev is None:
                        return
                    srv.remove_device(str(dev.get("id", "")))
                    self._send(200, {"ok": True})
                    return

                self._send(404, {"error": "Not found"})

        return Handler

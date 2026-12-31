"""Puts the parts together. Everything the core needs from outside is made here and passed in."""
from __future__ import annotations

import logging
import sys
from pathlib import Path

from .alerts.alerts import Alerts
from .alerts.biomes import pretty
from .alerts.reporter import Reporter
from .alerts.webhook import WebhookSender
from .core import logbuf
from .core.awake import Awake
from .core.clock import Clock, fine_timer
from .core.config import Config, default_home
from .core.cooldowns import CooldownManager
from .core.engine import Engine, Services
from .core.events import EventBus
from .core.performance import Usage
from .core.state import State
from .core.stats import Stats
from .input.backends import make_backend
from .input.guard import InputGuard
from .input.hotkeys import Hotkeys
from .input.lease import OpenLease, WindowLease
from .input.windows import make_windows
from .reconnect.manager import ReconnectManager
from .reconnect.system import RobloxSystem
from .remote.server import RemoteServer
from .routines import all_routines
from .routines.game import Recovery
from .routines.items import TOOLS
from .routines.merchant import Merchant
from .routines.upkeep import ClipAuras, odds
from .vision.capture import ScreenFrames, png
from .vision.detector import Detector
from .vision.merchantcache import MerchantCache
from .vision.ocr import Ocr
from .vision.recorder import Recorder
from .vision.roi import Points
from .vision.templates import Matcher

log = logging.getLogger("foumacro.app")
SAMPLES_DIR = Path(__file__).resolve().parents[1] / "calibration_samples"


class App:
    """The running program without its window."""

    def __init__(self, home: Path | None = None):
        self.home = Path(home) if home else default_home()
        self.cfg = Config(self.home)
        self.logs = logbuf.setup(self.home)
        if self.cfg.load_error:
            log.warning(self.cfg.load_error)
        self.clock, self.bus, self.usage = Clock(), EventBus(), Usage()
        self.windows, self.frames = make_windows(), ScreenFrames()
        self.points = Points(self.cfg)
        self.matcher = Matcher([self.home / "samples", SAMPLES_DIR], self.points, self.cfg)
        self.ocr = Ocr(self.cfg)
        self.detector = Detector(self.cfg, self.clock, self.windows, self.frames, self.points, self.matcher, self.ocr,
                                 cache=MerchantCache())
        self.lease = self._lease()
        self.guard = InputGuard(make_backend(self.cfg.get("input.dry_run")), self.lease, self.clock)
        self.sender = WebhookSender(self.cfg)
        self.stats = Stats(self.bus, self.clock, self.home, odds)
        self.cooldowns = CooldownManager(self.clock, self.home / "cooldowns.json")
        self.alerts = Alerts(self.cfg, self.bus, self.sender, self.clock, self.picture, self.run_status)
        self.reporter = Reporter(self.cfg, self.bus, self.clock, self.stats, self.alerts)
        self.system = RobloxSystem(self.windows)
        self.reconnector = ReconnectManager(self.cfg, self.bus, self.system, self.windows, self.detector, self.points)
        services = Services(self.windows, self.frames, self.points, self.matcher, self.ocr, self.detector, self.alerts,
                            self.stats, Recovery(), self.reconnector, self.cooldowns)
        self.engine = Engine(self.cfg, self.bus, self.clock, self.guard, self.lease, services, all_routines())
        for r in self.engine.routines:
            if isinstance(r, Merchant):
                r.listen(self.engine)
        self.awake = Awake(self.cfg, self.bus, self.engine)
        self.clips = ClipAuras(self.engine)
        self.hotkeys = Hotkeys(self.cfg.get("hotkeys"), {
            "start": self.start, "stop": self.stop, "resume": self.resume, "kill": self.terminate})
        self.recorder = Recorder(self.cfg, self.engine, self.windows, self.frames, self.home / "recording")
        self.remote = RemoteServer(self)
        self.cfg.on_change(self._changed)

    def _lease(self):
        return OpenLease() if self.cfg.get("input.dry_run") else WindowLease(self.cfg, self.windows)

    def start(self) -> bool:
        """Every task that is on, from the beginning."""
        return self.engine.restart() or self.engine.start()

    def stop(self) -> bool:
        """Halt right now, all keys up. Continue picks up from here."""
        return self.engine.pause("Stopped by you")

    def resume(self) -> bool:
        return self.engine.resume()

    def terminate(self) -> None:
        """End the run for good: all keys up, nothing left in line."""
        self.engine.kill("Terminated by you")

    def _changed(self, key: str, _value) -> None:
        if key.startswith("hotkeys") or key == "*":
            self.hotkeys.bind(self.cfg.get("hotkeys"))
        if key in ("remote.enabled", "remote.port", "remote.mode", "remote.custom_url", "*"):
            if self.cfg.get("remote.enabled"):
                if key == "remote.port" and self.remote.running:
                    self.remote.restart()
                elif not self.remote.running:
                    self.remote.start()
                elif key in ("remote.mode", "remote.custom_url"):
                    self.remote.apply_mode()
            else:
                self.remote.stop()
        if key == "input.dry_run":                  # only takes effect between runs, so nothing is left half pressed
            if self.engine.machine.active:
                self.engine.stop("Practice mode was switched")
            self.guard.release_all()
            self.lease = self._lease()
            self.engine.lease = self.guard.lease = self.lease
            self.guard.backend = make_backend(self.cfg.get("input.dry_run"))

    def picture(self) -> bytes | None:
        """The Roblox window as a PNG for an alert. Only while Roblox is in front, never your desktop."""
        w = self.windows.find()
        if w is None or self.windows.foreground() != w.hwnd:
            return None
        frame = self.detector.frame()
        return None if frame is None else png(frame)

    def run_status(self) -> list[tuple[str, str]]:
        """How the run is going, for the card on Discord."""
        e, wall, now = self.engine, self.clock.wall(), self.clock.now()
        counts = self.stats.totals("Last run")["count"]
        hours = max(self.stats.running_s("Last run") / 3600, 1 / 12)
        doing = "Stopped for now" if e.state is State.PAUSED else ": ".join(p for p in (e.phase, e.step_name) if p) or "Starting"
        out = [("Doing", doing), ("Biome", pretty(e.world.biome) if e.world.biome else "Not known yet")]
        if counts["Fish caught"]:
            out.append(("Fish", f"{int(counts['Fish caught']):,} ({counts['Fish caught'] / hours:,.0f} an hour)"))
        if self.cfg.get("items.sc_br_enabled"):
            left = {t: self.cooldowns.remaining(t) for t, (on, *_) in TOOLS.items() if self.cfg.get(on)}
            out.append(("Biome items", "\n".join(f"{t}: " + (f"<t:{int(wall + s)}:R>" if s > 0 else "ready") for t, s in left.items())))
        nxt = [t for t in e.queue.waiting() if t.due > now]
        if nxt:
            out.append(("Up next", f"{nxt[0].title} <t:{int(wall + nxt[0].due - now)}:R>"))
        return [(n, v) for n, v in out if v]

    def open(self) -> None:
        fine_timer()
        self.sender.start()
        self.engine.start_monitor()
        self.hotkeys.start()
        self.recorder.start()
        if self.cfg.get("remote.enabled"):
            self.remote.start()

    def close(self) -> None:
        self.remote.stop()
        self.hotkeys.stop()
        self.recorder.stop()
        self.engine.shutdown()
        self.sender.stop()


def dpi_aware() -> None:
    """Work in real pixels on every monitor. Has to run before any window or library asks about the screen."""
    if sys.platform != "win32":
        return
    import ctypes
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except (AttributeError, OSError):
        ctypes.windll.shcore.SetProcessDpiAwareness(2)


def only_copy() -> bool:
    """One FouMacro per Windows session: two would fight over the mouse."""
    if sys.platform != "win32":
        return True
    import ctypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateMutexW.restype = ctypes.c_void_p
    only_copy.handle = k.CreateMutexW(None, False, "Local\\FouMacro")
    return ctypes.get_last_error() != 183

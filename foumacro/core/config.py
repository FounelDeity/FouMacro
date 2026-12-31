"""All settings, in one local file. Nothing here ever leaves the PC."""
from __future__ import annotations

import copy
import json
import os
import re
import sys
import threading
import time
from pathlib import Path

BIOME_MODES = ("auto", "off", "post", "everyone", "ids")

DEFAULTS: dict = {
    "setup_done": False,
    "server": {
        "link": "",
        "saved": [],                  # [{"name", "link"}]
        "auto_reconnect": True,
        "method": "browser",          # browser: the https link; direct: hand the link to the Roblox app
        "grace_s": 10,                # after a disconnect, time for Roblox to come back by itself
        "launch_timeout_s": 90,
        "load_timeout_s": 300,
        "max_attempts": 5,
        "fullscreen": True,
        "expect_size": [1920, 1080],
    },
    "alerts": {
        "webhook": "",
        "enabled": False,
        "share_server_link": False,   # put the private server link on biome alerts
        "events": {"biome": True, "merchant": True, "crafting": True, "aura": True, "eden": True, "quests": True,
                   "connection": True, "recovery": True, "run": True, "items": True, "report": True,
                   "milestone": True},
        "report_every_min": 60,
        "bundle_min": 10,             # small news waits this long to go out together. 0: at once
        "report_card": True,          # the drawn picture with the report
        "fun": True,                  # a cheerful line now and then
        "cooldown_s": {"biome": 60, "merchant": 120, "crafting": 0, "aura": 0, "eden": 120, "quests": 0,
                       "connection": 30, "recovery": 60, "run": 0, "items": 0, "report": 0, "milestone": 0},
        "biomes": {},                 # {"GLITCHED": "everyone"}; missing means auto
        "ping_ids": "",
        "screenshots": False,         # attach a picture of the Roblox window to finds
    },
    "input": {
        "focus": "polite",            # polite: wait until you are idle; always: take the front at once
        "idle_s": 6,
        "session": "desktop",         # desktop, or isolated (a second Windows session only FouMacro uses)
        "dry_run": False,
        "pace": 1.0,
        "interact_key": "e",
        "nav_key": "\\",
        "ui_navigation": False,
        "smooth_cursor": True,
        "keep_awake": True,           # while it runs, Windows doesn't sleep or turn the screen off
    },
    "hotkeys": {"start": "F1", "stop": "F2", "resume": "F3", "kill": "F4"},
    "record": False,                  # small pictures of each step, kept on this PC (vision/recorder.py)
    "watchdog": {"enabled": True, "timeout_s": 35, "max_recoveries": 3, "diff": 0.6,
                 "breaker_fixes": 8, "breaker_rest_min": 10},
    "performance": {"mode": "balanced"},           # light, balanced or quick, see core/performance.py
    "vision": {"threshold": 0.8, "ocr": True, "biome_source": "log"},   # log, template or both
    "calibration": {"rois": {}},
    "auto_roll": {"enabled": False, "every_min": 5},
    "anti_afk": {"enabled": True, "every_min": 5},
    "biome_watch": {"enabled": True},
    "fishing": {
        "enabled": False, "vip": False, "low_fps": False, "full_bag_check": True, "sell_every": 0, "sell_all": True, "sell_amount": 10,
        "shop_enabled": False, "shop_items": {}, "routes": {},
    },
    "items": {
        "sc_br_enabled": False, "sc_enabled": True, "br_enabled": True, "sc_every_min": 20, "br_every_min": 35,
        "only_biomes": [],            # change the biome only during these; empty means any
        "hold_biomes": ["GLITCHED", "DREAMSPACE", "CYBERSPACE", "SINGULARITY", "THE RADIANT FOREST"],
        "selector_enabled": False, "selector_biome": "STARFALL",
        "pop_enabled": False, "pop": {},              # {"GLITCHED": {"Heavenly Potion": 1}}
    },
    "crafting": {"enabled": False, "items": [], "turn_min": 60, "heavenly_enabled": False, "vip": False},
    "merchant": {
        "enabled": True, "collect_enabled": False, "from_cache": True, "from_chat": True,
        "teleport_to": ["Jester", "Mari"], "buy": {"Jester": {}, "Mari": {}, "Rin": {}},
    },
    "aura": {"keep_enabled": False, "keep": "", "clip_enabled": False, "clip_min": 500_000_000,
             "clip_keys": "Win+Alt+G", "clip_delay_s": 12},
    "eden": {"enabled": False, "walk": False},
    "chalice": {"enabled": False, "biomes": []},
    "memory": {"enabled": False},
    "fischl": {"enabled": False, "skip": [], "vip": False, "vip_plus": False},
    "quests": {"enabled": False, "kinds": ["aura", "biome", "meditation", "fishing"], "dismiss": False},
    "remote": {
        "enabled": False,
        "port": 8765,
        "mode": "tunnel",             # "tunnel" (anywhere via Cloudflare HTTPS), "lan" (same Wi-Fi), "custom"
        "custom_url": "",
        "devices": [],                # [{"id", "name", "token", "paired_at", "last_seen"}]
    },
    "profiles": {},
}
FREE_KEYS = {"calibration.rois", "alerts.biomes", "fishing.shop_items", "fishing.routes", "items.pop", "merchant.buy",
             "profiles"}              # dicts whose keys are the user's own
PRIVATE = ("alerts.webhook", "alerts.ping_ids", "server.link", "server.saved", "remote.custom_url", "remote.devices")
NOT_IN_PROFILES = ("server", "alerts", "calibration", "hotkeys", "profiles", "setup_done", "input", "performance", "record",
                   "remote")
PRESETS = {     # quick switch: {dotted key: value}
    "Idle": {"fishing.enabled": False, "eden.enabled": False, "merchant.collect_enabled": False,
             "items.sc_br_enabled": False, "crafting.enabled": False, "quests.enabled": False, "memory.enabled": False,
             "anti_afk.enabled": True, "merchant.enabled": True, "server.auto_reconnect": True},
    "Fishing": {"fishing.enabled": True, "eden.enabled": False, "anti_afk.enabled": True, "merchant.enabled": True,
                "server.auto_reconnect": True},
    "Eden": {"fishing.enabled": False, "eden.enabled": True, "anti_afk.enabled": True, "merchant.enabled": True,
             "server.auto_reconnect": True},
}


def default_home() -> Path:
    """FOUMACRO_HOME, else a `userdata` folder beside the app if there is one, else %LOCALAPPDATA%/FouMacro."""
    if os.environ.get("FOUMACRO_HOME"):
        return Path(os.environ["FOUMACRO_HOME"])
    app = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[2]
    beside = app / "userdata"
    if beside.is_dir():
        return beside
    base = os.environ.get("LOCALAPPDATA")
    return Path(base) / "FouMacro" if base else Path.home() / ".foumacro"


def _same_kind(value, like) -> bool:
    if isinstance(like, bool) or isinstance(value, bool):
        return isinstance(value, bool) and isinstance(like, bool)
    if isinstance(like, (int, float)):
        return isinstance(value, (int, float))
    return isinstance(value, type(like))


def merge(defaults: dict, stored: dict, path: str = "") -> dict:
    """`stored` over `defaults`. An unknown key or a value of the wrong type is left out, never trusted."""
    out = copy.deepcopy(defaults)
    if not isinstance(stored, dict):
        return out
    for key, value in stored.items():
        here = f"{path}.{key}" if path else key
        if key not in defaults:
            continue
        if isinstance(defaults[key], dict):
            if here in FREE_KEYS:
                if isinstance(value, dict):
                    out[key] = copy.deepcopy(value)
            else:
                out[key] = merge(defaults[key], value, here)
        elif _same_kind(value, defaults[key]):
            out[key] = copy.deepcopy(value)
    return out


def new_keys(stored):
    """Up to 0.3.1 there was a pause key, and the others sat elsewhere. A key you picked yourself stays."""
    keys = stored.get("hotkeys") if isinstance(stored, dict) else None
    if isinstance(keys, dict) and "pause" in keys:
        old = {"resume": "F7", "kill": "F8"}
        stored["hotkeys"] = {k: v for k, v in keys.items() if k != "pause" and v != old.get(k)}
    return stored


def read_env(path: Path) -> dict[str, str]:
    out = {}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            m = re.match(r"\s*([A-Z_]+)\s*=\s*(.*?)\s*$", line)
            if m and not line.lstrip().startswith("#"):
                out[m.group(1)] = m.group(2).strip("'\"")
    except OSError:
        pass
    return out


class Config:
    """Dotted-key access to config.json. Thread-safe; saves are atomic, so a crash can't leave half a file."""

    ENV = {"FOUMACRO_WEBHOOK": "alerts.webhook", "FOUMACRO_SERVER_LINK": "server.link"}

    def __init__(self, home: Path | None = None):
        self.home = Path(home) if home is not None else None
        self._lock = threading.RLock()
        self._data = copy.deepcopy(DEFAULTS)
        self._env: dict[str, str] = {}
        self._listeners = []
        self.load_error = ""
        if self.home is not None:
            self.home.mkdir(parents=True, exist_ok=True)
            self._load()

    @property
    def path(self) -> Path | None:
        return self.home / "config.json" if self.home else None

    def _load(self) -> None:
        try:
            self._data = merge(DEFAULTS, new_keys(json.loads(self.path.read_text(encoding="utf-8"))))
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            self.load_error = f"config.json could not be read ({type(e).__name__}); defaults are in use"
            try:                                        # keep the broken file, so nothing is lost for good
                os.replace(self.path, self.path.with_suffix(f".broken-{int(time.time())}.json"))
            except OSError:
                pass
        env = read_env(self.home / ".env")
        self._env = {to: env[name] for name, to in self.ENV.items() if env.get(name)}

    def reload(self) -> None:
        """Read the file again: the last fix before a rejoin, in case something in memory went wrong."""
        if self.home is not None:
            with self._lock:
                self._load()
            for fn in list(self._listeners):
                fn("*", None)

    def on_change(self, fn) -> None:
        self._listeners.append(fn)

    def off_change(self, fn) -> None:
        if fn in self._listeners:
            self._listeners.remove(fn)

    def get(self, key: str, default=None):
        with self._lock:
            if key in self._env:
                return self._env[key]
            node = self._data
            for part in key.split("."):
                if not isinstance(node, dict) or part not in node:
                    return default
                node = node[part]
            return copy.deepcopy(node)

    def from_env(self, key: str) -> bool:
        return key in self._env

    def set(self, key: str, value, save: bool = True) -> None:
        with self._lock:
            parts = key.split(".")
            node = self._data
            for part in parts[:-1]:
                node = node.setdefault(part, {})
            if node.get(parts[-1], None) == value and type(node.get(parts[-1])) is type(value):
                return
            node[parts[-1]] = copy.deepcopy(value)
            if save:
                self.save()
        for fn in list(self._listeners):
            fn(key, value)

    def update(self, values: dict) -> None:
        for key, value in values.items():
            self.set(key, value, save=False)
        self.save()

    def snapshot(self) -> dict:
        with self._lock:
            return copy.deepcopy(self._data)

    def save(self) -> None:
        if self.home is None:
            return
        with self._lock:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._data, indent=2, ensure_ascii=False), encoding="utf-8")
            for attempt in range(10):
                try:
                    os.replace(tmp, self.path)
                    return
                except PermissionError:             # an antivirus can hold the file for a moment
                    if attempt == 9:
                        raise
                    time.sleep(0.05)

    # ---------------------------------------------------------------- profiles and sharing
    def save_profile(self, name: str) -> None:
        kept = {k: v for k, v in self.snapshot().items() if k not in NOT_IN_PROFILES}
        self.set("profiles", {**self.get("profiles"), name: kept})

    def load_profile(self, name: str) -> bool:
        stored = self.get("profiles").get(name)
        if not isinstance(stored, dict):
            return False
        with self._lock:
            clean = merge(DEFAULTS, stored)
            for key in stored:
                if key in DEFAULTS and key not in NOT_IN_PROFILES:
                    self._data[key] = clean[key]
            self.save()
        for fn in list(self._listeners):
            fn("*", None)
        return True

    def delete_profile(self, name: str) -> None:
        self.set("profiles", {k: v for k, v in self.get("profiles").items() if k != name})

    def shareable(self) -> dict:
        """Settings a friend can import: no webhook, no server link, no ids, no profiles."""
        data = self.snapshot()
        for key in PRIVATE:
            *areas, name = key.split(".")
            here, plain = data, DEFAULTS
            for area in areas:
                here, plain = here[area], plain[area]
            here[name] = copy.deepcopy(plain[name])
        data["alerts"]["enabled"] = False
        data["setup_done"] = False
        data["profiles"] = {}
        data["fishing"]["routes"] = self.get("fishing.routes")
        return data

    def import_shared(self, data: dict) -> None:
        """A friend's settings over ours, keeping our own webhook, links and ids."""
        with self._lock:
            mine = {key: self.get(key) for key in PRIVATE}
            keep = {"alerts.enabled": self.get("alerts.enabled"), "setup_done": self.get("setup_done"),
                    "profiles": self.get("profiles")}
            self._data = merge(DEFAULTS, data)
            for key, value in {**mine, **keep}.items():
                self.set(key, value, save=False)
            self.save()
        for fn in list(self._listeners):
            fn("*", None)

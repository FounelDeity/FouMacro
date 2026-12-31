"""Roblox's own log on this PC, read only. The game writes its biome and equipped aura there as status lines, which is
quicker and surer than reading them off the screen, and it works while Roblox is behind other windows."""
from __future__ import annotations

import glob
import json
import os
import re
import threading
import time
from pathlib import Path

RPC = "[BloxstrapRPC]"
GAME_OUTPUT = "[FLog::Creator"
LOST = ("Lost connection with reason", "Client has been disconnected with reason", "Disconnection Notification",
        "ID_CONNECTION_LOST", "leaveUGCGameInternal")
JOINED = ("Connection accepted from", "Replicator created for player")
TRAY, JOINING = b"AppState/TrayMode", b"! Joining game"
HANDED_ON = b"Deeplinking NoReload"      # a link opened while Roblox runs: this start only passes it on and ends
OLD_S = 600                 # a log quiet this long says nothing about now
ACTIVE_OLD_S = 3600         # an idling session that already joined can keep its biome/aura for an hour
_TIME_WORDS = {
    "DAYTIME": "Daytime",
    "NIGHTTIME": "Nighttime",
    "DAY": "Daytime",
    "NIGHT": "Nighttime",
    "SUNRISE": "Sunrise",
    "SUNSET": "Sunset",
    "DAWN": "Sunrise",
    "DUSK": "Sunset",
}
_NOT_BIOMES = {"SOL'S RNG", "SOLS RNG", "ROBLOX"}
_decoder = json.JSONDecoder()


def presence(line: str) -> dict | None:
    at = line.find(RPC)
    if at < 0:
        return None
    try:
        payload, _ = _decoder.raw_decode(line[at + len(RPC):].strip())
    except ValueError:
        return None
    if not isinstance(payload, dict) or payload.get("command") != "SetRichPresence":
        return None
    data = payload.get("data")
    return data if isinstance(data, dict) else {}


def clean_biome(name: str) -> str:
    """'(Event) Graveyard' -> 'GRAVEYARD'."""
    return re.sub(r"^\W*EVENT\W*", "", (name or "").upper()).strip()


def parse(line: str) -> list[dict]:
    """What one log line says: biome, aura, menu, joined or lost."""
    out = []
    data = presence(line)
    if data is not None:
        image = data.get("largeImage")
        name = image.get("hoverText") if isinstance(image, dict) else None
        if isinstance(name, str) and name.strip():
            cleaned = clean_biome(name)
            if cleaned in _TIME_WORDS:
                out.append({"kind": "biome", "name": "NORMAL"})
                out.append({"kind": "time", "name": _TIME_WORDS[cleaned]})
            elif cleaned and cleaned not in _NOT_BIOMES:
                out.append({"kind": "biome", "name": cleaned})
        small = data.get("smallImage")
        tname = small.get("hoverText") if isinstance(small, dict) else None
        if isinstance(tname, str) and tname.strip():
            tv = tname.strip()
            if re.search(r"\b(day|daytime|night|nighttime|dawn|dusk|sunrise|sunset)\b|\b\d{1,2}:\d{2}\b", tv, re.I):
                out.append({"kind": "time", "name": tv})
        state = data.get("state")
        if isinstance(state, str):
            m = re.match(r'\s*Equipped\s+(?:"(.*)"|(\S+))\s*$', state)
            if m:
                aura = (m.group(1) if m.group(1) is not None else m.group(2)).strip()
                if aura.lower() in ("_none_", "none"):
                    pass
                elif aura.lower() == "nothing":
                    out.append({"kind": "aura", "name": ""})
                else:
                    out.append({"kind": "aura", "name": aura})
            elif "In Main Menu" in state:
                out.append({"kind": "menu", "on": True})
        return out
    if GAME_OUTPUT in line:             # the game's own prints can say anything
        return out
    if any(k in line for k in LOST):
        m = re.search(r"reason\s*:?\s*(.+)$", line.strip(), re.I)
        out.append({"kind": "lost", "why": (m.group(1) if m else "connection lost")[-100:],
                    "leave": "leaveUGCGameInternal" in line})
    elif any(k in line for k in JOINED):
        out.append({"kind": "joined"})
    return out


def real_times(path) -> tuple[float, int]:
    """(last written, size), asked through the open file. Windows keeps the date and size in the folder listing as they
    were for as long as Roblox has the file open, so there the log of a closed game looks newer than the running one's."""
    with open(path, "rb") as f:
        st = os.fstat(f.fileno())
        return st.st_mtime, st.st_size


def _started(name: str) -> str:
    """The start time in a log's name: 0.751.0.7511605_20261228T130140Z_Player_19C11_last.log"""
    m = re.search(r"_(\d{8}T\d{6})Z?_", name)
    return m.group(1) if m else ""


def folders() -> list[Path]:
    base = os.environ.get("LOCALAPPDATA")
    if not base:
        return []
    return [Path(base) / "Roblox" / "logs",
            *(Path(p) for p in glob.glob(os.path.join(base, "Packages", "ROBLOXCORPORATION.ROBLOX_*", "LocalState", "logs")))]


class LogTail:
    """Follows the newest player log. Lines from before we started set the state but are not news."""

    MAX_FIRST = 8_000_000
    LOOK_S = 5.0
    NEWEST = 12                 # older logs than this many are not even looked at

    def __init__(self, dirs: list[Path] | None = None):
        self.dirs = dirs
        self.path: Path | None = None
        self.pos = 0
        self.tail = ""
        self.connection = ""            # joined, lost or '' (unknown)
        self.joins = 0                  # goes up with every server that is entered
        self.why = ""
        self.in_menu = False
        self.aura = ""
        self._known: set[Path] = set()
        self._tray: dict[str, int] = {}         # tray-only logs, by the size they had
        self._picked_at = -1e9
        self._left: dict[Path, tuple[int, str]] = {}    # how far a log had been read when another took over
        self._lock = threading.Lock()           # the monitor and a rejoin both look
        self._games: set[str] = set()

    def _logs(self) -> list[Path]:
        """Player logs, last written first."""
        found = []
        for d in self.dirs if self.dirs is not None else folders():
            try:
                with os.scandir(d) as it:
                    names = [(_started(e.name), e.stat().st_mtime, e.path) for e in it
                             if e.name.endswith(".log") and "_Player_" in e.name and "CrashHandler" not in e.name]
            except OSError:
                continue
            for _, _, path in sorted(names, reverse=True)[:self.NEWEST]:
                try:
                    found.append((real_times(path)[0], path))
                except OSError:
                    continue
        ahead = time.time() + 60        # stamped while the clock ran ahead: would hide every later one
        return [Path(p) for m, p in sorted(found, reverse=True) if m < ahead and not self._tray_only(p)]

    def _tray_only(self, path: str) -> bool:
        """The tray icon writes a player log of its own that never joins a game."""
        if path in self._games:
            return False
        try:
            size = real_times(path)[1]
            if self._tray.get(path) == size:
                return True
            with open(path, "rb") as f:
                head = f.read(8192)
                tray = (TRAY in head or HANDED_ON in head) and JOINING not in head + f.read()
        except OSError:
            return False
        if not tray and len(head) == 8192:
            self._games.add(path)
        if tray:
            self._tray[path] = size
        return tray

    def _pick(self) -> Path | None:
        """The log to follow. Once following one, only a log that appeared later can replace it, and while we are in a
        game only if that later one has joined a game too (a launcher's short-lived log has not)."""
        logs = self._logs()
        if self.path is not None and self._tray_only(str(self.path)):       # followed one that turned out to be no game
            return next((p for p in logs if p in self._left), logs[0] if logs else self.path)
        if self.path is None or not self.path.exists():
            self._known |= set(logs)
            return logs[0] if logs else None
        for p in logs:
            if p in self._known:
                continue
            if self.connection != "joined" or self._has_joined(p):
                self._known |= set(logs)
                return p
        return self.path

    @staticmethod
    def _has_joined(path: Path) -> bool:
        try:
            data = path.read_bytes()
        except OSError:
            return False
        return any(k.encode() in data for k in JOINED)

    def forget(self) -> None:
        """Before a rejoin: what the old client logged no longer counts."""
        self.connection, self.why, self.in_menu, self.aura = "", "", False, ""

    def poll(self) -> list[dict]:
        with self._lock:
            return self._poll()

    def _poll(self) -> list[dict]:
        now = time.monotonic()
        if self.path is not None and self.connection == "joined" and now - self._picked_at < self.LOOK_S:
            newest = self.path                  # in a game: looking for a newer log can wait a few seconds
        else:
            newest, self._picked_at = self._pick(), now
        if newest is None:
            return []
        first = self.path is None
        if newest != self.path:
            if self.path is not None:
                self._left[self.path] = self.pos, self.tail
            self.path, (self.pos, self.tail) = newest, self._left.get(newest, (0, ""))
            self.forget()
        try:
            written, size = real_times(newest)
            if size < self.pos:
                self.pos, self.tail = 0, ""
            if size == self.pos:
                return []
            with open(newest, "rb") as f:
                f.seek(max(self.pos, size - self.MAX_FIRST) if first else self.pos)
                raw = f.read()
                self.pos = f.tell()
        except OSError:
            return []
        lines = (self.tail + raw.decode("utf-8", "replace")).split("\n")
        self.tail = lines.pop()
        events = [e for line in lines for e in parse(line)]
        for e in events:
            if e["kind"] == "joined":
                self.connection, self.why = "joined", ""
                self.joins += 1
            elif e["kind"] == "lost":
                self.connection, self.why = "lost", e["why"]
            elif e["kind"] == "menu":
                self.in_menu = True
            elif e["kind"] == "aura":
                self.aura, self.in_menu = e["name"], False
        if first:                       # history: only the last biome and aura still hold
            limit = ACTIVE_OLD_S if self.connection == "joined" else OLD_S
            if time.time() - written > limit:
                self.forget()
                return []
            last = {e["kind"]: e for e in events if e["kind"] in ("biome", "aura", "time")}
            return [{**e, "old": True} for e in last.values()]
        return [e for e in events if e["kind"] != "menu"] + (
            [{"kind": "menu", "on": self.in_menu}] if any(e["kind"] in ("menu", "aura") for e in events) else [])

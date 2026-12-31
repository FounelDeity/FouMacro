"""One look at the game: window, connection, what screen is up, and anything new in the log. Sends no input."""
from __future__ import annotations

import collections
import logging
import re
from dataclasses import dataclass, field

import numpy as np

from ..core import performance
from . import looks
from .capture import View, crop
from .ocr import has
from .robloxlog import LogTail

log = logging.getLogger("foumacro.vision")
GONE_S = 12.0           # no window this long: closed, not just redrawing
HUNG_S = 120.0
CHAT_MARGIN = 10         # rows above a new line that are read with it
CHAT_AGAIN_S = 45.0      # the chat is read again after this long even if it looks the same
MERCHANTS = ("Mari", "Jester", "Rin")
_ARRIVED = re.compile(r"(?<![a-z])(mari|jester|rin)\W*(?:has\W*)?ar+iv")


@dataclass
class Snapshot:
    at: float = 0.0
    window: object = None
    screen: str = "closed"              # closed, loading, title, in_game or disconnected
    trouble: str = ""                   # why a rejoin is needed
    events: list = field(default_factory=list)
    small: np.ndarray | None = None     # for the watchdog
    key: tuple = ()                     # changes when the detected state changes
    scan_ms: float = 0.0
    fps: float = 0.0
    start_at: tuple[float, float] | None = None     # the Start button's middle, as fractions
    matches: dict = field(default_factory=dict)


def merchant_in(text: str) -> str | None:
    """The merchant a chat line says has arrived."""
    m = _ARRIVED.search(text.lower().replace("0", "o"))
    return m.group(1).title() if m else None


_CLOCK_RE = re.compile(r"\b([0-2]?\d)\s*[:.;]\s*([0-5]\d)(?:\s*(am|pm))?\b", re.I)
_PHASE_RE = re.compile(r"\b(daytime|nighttime|sunrise|sunset|dawn|dusk|day|night)\b", re.I)
_PLAY_BTN_RE = re.compile(r"^(?:play|start)(?:\s+game)?$", re.I)
_ECO_START_ROI = (0.0, 0.82, 0.35, 0.18)
_ROLLS_INLINE_RE = re.compile(r"\brolls\s*[:=]?\s*([\d][\d,]*(?:\.\d+)?)\s*([kmb])?\b", re.I)
_ROLLS_NUM_RE = re.compile(r"^\s*([\d][\d,]*(?:\.\d+)?)\s*([kmb])?\s*$", re.I)


def _parse_count_token(num_s: str, suffix: str | None) -> int | None:
    try:
        clean = num_s.replace(",", "")
        val = float(clean)
        mult = {"k": 1_000, "m": 1_000_000, "b": 1_000_000_000}.get((suffix or "").lower(), 1)
        out = int(round(val * mult))
        return out if out >= 0 else None
    except ValueError:
        return None


def parse_leaderboard_rolls(lines) -> int | None:
    """Parse cumulative Sol's RNG Rolls count from Roblox PlayerList OCR lines."""
    items: list[tuple[str, float, float]] = []
    for ln in lines or ():
        if isinstance(ln, str):
            items.append((ln.strip(), 0.0, 0.0))
        else:
            items.append(((getattr(ln, "text", "") or "").strip(), float(getattr(ln, "x", 0.0)), float(getattr(ln, "y", 0.0))))

    for text, _, _ in items:
        if not text:
            continue
        m = _ROLLS_INLINE_RE.search(text)
        if m:
            val = _parse_count_token(m.group(1), m.group(2))
            if val is not None:
                return val

    header = next(((tx, hx, hy) for tx, hx, hy in items if re.search(r"\brolls\b", tx, re.I)), None)
    if header is None:
        return None
    _, hx, hy = header
    has_coords = any(x != 0.0 or y != 0.0 for _, x, y in items)
    if has_coords:
        candidates = []
        for text, x, y in items:
            if y <= hy:
                continue
            m = _ROLLS_NUM_RE.match(text)
            if not m:
                continue
            val = _parse_count_token(m.group(1), m.group(2))
            if val is None:
                continue
            candidates.append((abs(x - hx), y - hy, val))
        if not candidates:
            return None
        # Prefer the column closest to the "Rolls" header, then the top row beneath it.
        candidates.sort(key=lambda t: (round(t[0] / 60.0), t[1]))
        return candidates[0][2]

    seen_header = False
    for text, _, _ in items:
        if not seen_header:
            if re.search(r"\brolls\b", text, re.I):
                seen_header = True
            continue
        m = _ROLLS_NUM_RE.match(text)
        if m:
            val = _parse_count_token(m.group(1), m.group(2))
            if val is not None:
                return val
    return None


def parse_game_time(text: str) -> dict | None:
    """Parse Sol's RNG HUD time text into clock ('HH:MM'), phase, and solar elevation."""
    raw = (text or "").strip()
    if not raw:
        return None
    # Tolerate O/o as 0 inside digit-ish sequences like "O7:O4"
    norm = re.sub(r"(?<![A-Za-z])[Oo](?=\d|[:.;])|(?<=\d[:.;])[Oo](?=\d)|(?<=[:.;]\d)[Oo](?![A-Za-z])", "0", raw)
    m = _CLOCK_RE.search(norm)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
        ampm = (m.group(3) or "").lower()
        if ampm == "pm" and hh < 12:
            hh += 12
        elif ampm == "am" and hh == 12:
            hh = 0
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            clock_str = f"{hh:02d}:{mm:02d}"
            mins = hh * 60 + mm
            if 330 <= mins < 420:       # 05:30 - 06:59
                phase = "Sunrise"
            elif 420 <= mins < 1050:    # 07:00 - 17:29
                phase = "Daytime"
            elif 1050 <= mins < 1140:   # 17:30 - 18:59
                phase = "Sunset"
            else:
                phase = "Nighttime"
            # Continuous unwrapped solar angle: 06:00 -> 0°, 12:00 -> +90°, 18:00 -> 180°, 00:00 -> -90°
            hours = mins / 60.0
            is_pm = hours >= 12.0
            solar_deg = (hours - 6.0) * 15.0 if not is_pm else (18.0 - hours) * 15.0
            return {
                "clock": clock_str,
                "phase": phase,
                "solar_deg": round(max(-90.0, min(90.0, solar_deg)), 2),
                "is_pm": is_pm,
            }
    pm = _PHASE_RE.search(raw)
    if pm:
        word = pm.group(1).lower()
        if word in ("day", "daytime"):
            phase = "Daytime"
        elif word in ("night", "nighttime"):
            phase = "Nighttime"
        elif word in ("dawn", "sunrise"):
            phase = "Sunrise"
        else:
            phase = "Sunset"
        return {"clock": "", "phase": phase, "solar_deg": None, "is_pm": None}
    return None


def alike(a: np.ndarray, b: np.ndarray) -> bool:
    """Two pictures of letters (True where there is ink) that say the same."""
    return float((a != b).sum()) < 0.05 * float((a | b).sum())


def new_from(old: np.ndarray, new: np.ndarray) -> int:
    """From which row on `new` says something that `old` didn't: lines were added at the bottom, and may have pushed the others up.
    0 if that isn't what happened, so all of it has to be read."""
    high = len(old)
    rows = np.flatnonzero(old.any(1))
    if not len(rows):
        return 0
    end = int(rows[-1]) + 1                                 # below this there was still room
    if end < high - 12 and alike(old[:end], new[:end]):
        return end
    a, b = old.sum(1).astype(np.float32), new.sum(1).astype(np.float32)         # the rows' ink alone rules nearly everything out
    up = min(range(12, end * 2 // 3), key=lambda d: float(np.abs(a[d:end] - b[:end - d]).mean()), default=0)
    if not up or not old[up:end].any():
        return 0
    return end - up if float((old[up:end] != new[:end - up]).sum()) < 0.12 * float((old[up:end] | new[:end - up]).sum()) else 0


class Detector:
    def __init__(self, cfg, clock, windows, frames, points, matcher, ocr, tail: LogTail | None = None, cache=None):
        self.cfg, self.clock = cfg, clock
        self.windows, self.frames, self.points, self.matcher, self.ocr = windows, frames, points, matcher, ocr
        self.tail = tail if tail is not None else LogTail()
        self.cache = cache                          # MerchantCache, read only
        self._seen_window = -1e9
        self._hung_since = None
        self._blind = False
        self._times = collections.deque(maxlen=20)
        self._chat_at = self._chat_read_at = 0.0
        self._time_at = 0.0
        self._rolls_at = 0.0
        self._start_ocr_at = -1e9
        self._start_ocr_pos: tuple[float, float] | None = None
        self._chat_seen: np.ndarray | None = None
        self._chat_new_from = 0             # only the rows from here down hold new lines. 0: all of them
        self._chat_last: dict[str, float] = {}
        self._disconnect_looks = 0
        self.last = Snapshot()

    @property
    def blind(self) -> bool:
        """Roblox is covered, minimised, loading or gone: there is little to see, so look less often."""
        return self._blind

    def scan(self, world=None, running: bool = False, watch: bool = True) -> Snapshot:
        """`watch`: a step is running, so the watchdog wants a picture. Without one only a few parts are copied."""
        t0 = self.clock.now()
        snap = Snapshot(at=t0, events=self.tail.poll())
        snap.window = w = self.windows.find()
        frame = front = None
        if w is not None:
            self._seen_window = t0
            if not w.minimized and w.size[0] > 0:
                # Behind another window there is nothing of Roblox to see: then only its log counts, and that is free
                front = self.windows.foreground() == w.hwnd
                frame = None if not front else self._grab(w) if running and watch else self.view(w)
        if front and frame is not None:
            if running and watch:               # the watchdog wants the whole picture, nobody else does
                snap.small = looks.small_grey(frame)
            self._read_screen(snap, frame, world, running)
        elif front is False:
            self._disconnect_looks = 0
            snap.screen = "in_game" if self.tail.connection == "joined" and not self.tail.in_menu else "loading"
        elif w is not None:
            snap.screen = "in_game" if self.tail.connection == "joined" else "loading"
        snap.trouble = self._trouble(snap, t0)
        if snap.trouble and w is not None:
            snap.screen = "disconnected"
        if running and self.cache is not None and self.cfg.get("merchant.enabled") and self.cfg.get("merchant.from_cache"):
            snap.events += [{"kind": "merchant", "name": n, "how": "its model loaded"} for n in self.cache.poll()]
        snap.key = (snap.screen, world.biome if world else "", world.aura if world else "")
        self._blind = not front or snap.screen == "loading"
        self._times.append(t0)
        if len(self._times) > 1 and self._times[-1] > self._times[0]:
            snap.fps = (len(self._times) - 1) / (self._times[-1] - self._times[0])
        snap.scan_ms = (self.clock.now() - t0) * 1000
        self.last = snap
        return snap

    def frame(self) -> np.ndarray | None:
        """The whole Roblox window now, or None."""
        w = self.windows.find()
        return None if w is None or w.minimized else self._grab(w)

    def view(self, w=None) -> View | None:
        """The window without copying it: for looks at a few parts of it."""
        w = w or self.windows.find()
        return None if w is None or w.minimized else View(self.frames, w)

    def _grab(self, w) -> np.ndarray | None:
        try:
            return self.frames.client(w)
        except Exception as e:
            log.debug("screen grab failed: %s", e)
            return None

    # ---------------------------------------------------------------- the screen
    def _read_screen(self, snap: Snapshot, frame, world, running: bool) -> None:
        self._disconnect_looks = self._disconnect_looks + 1 if self._disconnected(frame) else 0
        snap.start_at = self.find_start(frame)
        if snap.start_at is not None:
            snap.screen = "title"
        elif self.tail.connection == "joined" and not self.tail.in_menu or self.hud_up(frame):
            snap.screen = "in_game"
        else:
            snap.screen = "loading"
        source = self.cfg.get("vision.biome_source")
        if running and source in ("template", "both") and snap.screen == "in_game":
            name = self._biome_by_banner(frame)
            if name and not any(e["kind"] == "biome" for e in snap.events):
                snap.events.append({"kind": "biome", "name": name})
        if running and snap.screen == "in_game" and self.cfg.get("merchant.enabled") and self.cfg.get("merchant.from_chat"):
            snap.events += self._chat(frame)
        if snap.screen == "in_game" and self.ocr.available and snap.at - self._time_at >= 4.0:
            ev = self._read_game_time(frame, snap.at)
            if ev is not None:
                snap.events.append(ev)
        if snap.screen == "in_game" and self.ocr.available and snap.at - self._rolls_at >= 6.0:
            ev = self._read_rolls(frame, snap.at)
            if ev is not None:
                snap.events.append(ev)

    def find_start(self, frame: np.ndarray) -> tuple[float, float] | None:
        """The Start / Play button: your sample if there is one, else its green lettering."""
        if self.matcher.has("start"):
            m = self.matcher.seen("start", frame, scales=(0.95, 1.0, 1.05))
            if m:
                return m.x, m.y
        roi = self.points.get("title.start")
        above = roi.y - 2.5 * roi.h
        if looks.play_button(crop(frame, roi)) and (above < 0 or not looks.play_button(
                crop(frame, type(roi)(roi.x, above, roi.w, roi.h)))):       # grass is green above as well
            return roi.centre
        if self.tail.aura and not self.tail.in_menu:        # playing already: something blue down there is something else
            self._start_ocr_pos = None
            return None
        h, w = frame.shape[:2]
        pos = looks.play_word(crop(frame, type(roi)(*looks.PLAY_WORD)), w, h)
        if pos is not None:
            return pos
        if performance.eco(self.cfg) and self.ocr.available:
            return self._find_start_ocr(frame, roi)
        return None

    def _find_start_ocr(self, frame: np.ndarray, roi) -> tuple[float, float] | None:
        now = self.clock.now()
        if now - self._start_ocr_at < 2.0:
            return self._start_ocr_pos
        self._start_ocr_at = now
        try:
            scan_roi = type(roi)(*_ECO_START_ROI)
            img = crop(frame, scan_roi)
            if img.size == 0:
                self._start_ocr_pos = None
                return None
            ih, iw = img.shape[:2]
            for ln in self.ocr.read(img, scale=1.5, quick=True):
                if _PLAY_BTN_RE.match((ln.text or "").strip()):
                    self._start_ocr_pos = (
                        float(scan_roi.x + (ln.x / iw) * scan_roi.w),
                        float(scan_roi.y + (ln.y / ih) * scan_roi.h),
                    )
                    return self._start_ocr_pos
        except Exception as e:
            log.debug("Eco Play button OCR failed: %s", e)
        self._start_ocr_pos = None
        return None

    def hud_up(self, frame: np.ndarray) -> bool:
        return self.matcher.has("hud") and self.matcher.seen("hud", frame) is not None

    def _disconnected(self, frame: np.ndarray) -> bool:
        if self.matcher.has("disconnect") and self.matcher.seen("disconnect", frame, scales=(0.9, 1.0, 1.1)):
            return True
        return False

    def _biome_by_banner(self, frame: np.ndarray) -> str | None:
        roi = self.points.get("biome.banner").grown(0.02)
        best, score = None, float(self.cfg.get("vision.threshold"))
        for name in self.matcher.biomes():
            m = self.matcher.match(f"biome_{name.lower().replace(' ', '_')}.png", frame, roi)
            if m and m.score >= score:
                best, score = name, m.score
        return best

    def _read_game_time(self, frame, now: float) -> dict | None:
        self._time_at = now
        try:
            img = crop(frame, self.points.get("hud.time"))
            lines = self.ocr.read(img, scale=1.5, quick=True)
            parsed = parse_game_time(" ".join(ln.text for ln in lines))
            if parsed is None:
                return None
            return {
                "kind": "time",
                "at": now,
                "name": parsed["phase"],
                "clock": parsed["clock"],
                "solar_deg": parsed["solar_deg"],
                "is_pm": parsed["is_pm"],
            }
        except Exception as e:
            log.debug("Reading game time failed: %s", e)
            return None

    def _read_rolls(self, frame, now: float) -> dict | None:
        self._rolls_at = now
        try:
            img = crop(frame, self.points.get("hud.rolls"))
            lines = self.ocr.read(img, scale=1.5, quick=True)
            total = parse_leaderboard_rolls(lines)
            if total is None:
                return None
            return {"kind": "rolls", "at": now, "total": total}
        except Exception as e:
            log.debug("Reading leaderboard rolls failed: %s", e)
            return None

    def _chat(self, frame: np.ndarray) -> list[dict]:
        now = self.clock.now()
        if not self.ocr.available or now - self._chat_at < performance.mode(self.cfg).chat_s:
            return []
        self._chat_at = now
        img = crop(frame, self.points.get("chat.area"))
        if not self._chat_is_new(img, now):
            return []
        out = []
        if self._chat_new_from:                             # the older lines were read before
            img = img[self._chat_new_from:]
        for line in self.ocr.read(img, quick=True)[-4:]:
            who = merchant_in(line.text)
            if who and now - self._chat_last.get(who, -1e9) > 180:
                self._chat_last[who] = now
                out.append({"kind": "merchant", "name": who, "how": "chat"})
        return out

    def _chat_is_new(self, img: np.ndarray, now: float) -> bool:
        """Has a line been added since the last read? Reading is the slowest thing FouMacro does, comparing is not."""
        ink = img.max(-1) > 200                             # letters are bright, some of them coloured
        if float(ink.mean()) < 0.003:
            self._chat_seen = None
            return False                                    # nothing written there
        old, self._chat_seen = self._chat_seen, ink
        known, self._chat_new_from = old is not None and old.shape == ink.shape, 0
        if now - self._chat_read_at < CHAT_AGAIN_S:
            if known and alike(old, ink):
                return False
            row = new_from(old, ink) if known else 0
            if row:                                         # only the lines at the bottom are new
                self._chat_new_from = max(0, row - CHAT_MARGIN)
                return True                                 # the 45 seconds go on: the whole chat still gets its turn
        self._chat_read_at = now
        return True

    # ---------------------------------------------------------------- trouble
    def _trouble(self, snap: Snapshot, now: float) -> str:
        w = snap.window
        if w is None:
            return "" if now - self._seen_window < GONE_S else "Roblox closed"
        if self._disconnect_looks >= 2:
            return "Disconnected (message on screen)"
        if self.tail.connection == "lost":
            return f"Disconnected ({self.tail.why})"
        hung = getattr(self.windows, "hung", lambda h: False)(w.hwnd)
        self._hung_since = (self._hung_since or now) if hung else None
        if hung and now - self._hung_since >= HUNG_S:
            return "Roblox is not responding"
        return ""

    def text(self, key: str, scale: float = 1.0) -> str:
        """Read one named region now."""
        f = self.frame()
        return "" if f is None else self.ocr.text(crop(f, self.points.get(key)), scale)

    def shows(self, key: str, *words: str) -> bool:
        return has(self.text(key), *words)

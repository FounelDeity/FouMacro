"""What the macro believes about the game right now. Reset whenever that belief could be wrong."""
from __future__ import annotations

import threading
from dataclasses import dataclass, field


SOLS_MINS_PER_REAL_S = 5.0
_TIME_WORDS = {"DAYTIME", "NIGHTTIME", "DAY", "NIGHT", "SUNRISE", "SUNSET", "DAWN", "DUSK"}
_NOT_BIOMES = {"SOL'S RNG", "SOLS RNG", "ROBLOX"}


@dataclass
class World:
    biome: str = ""
    biome_at: float = 0.0               # clock.now() when it started
    biome_wall: float = 0.0
    game_time: str = ""                 # e.g. Daytime / Nighttime
    game_clock: str = ""                # e.g. "07:04" from HUD OCR
    game_solar_deg: float | None = None
    game_solar_pm: bool | None = None
    game_time_at: float = 0.0
    game_clock_mins: float | None = None
    game_clock_at: float = 0.0
    game_clock_rate: float = SOLS_MINS_PER_REAL_S
    _pending_clock_mins: float | None = None
    _pending_clock_at: float = 0.0
    aura: str = ""
    in_menu: bool = False
    rolls_total: int | None = None
    rolls_session_base: int | None = None
    _pending_rolls_total: int | None = None
    place: str = "unknown"              # unknown, spawn or fishing_spot
    joined_at: float = 0.0
    fish_points: float | None = None
    recent: list = field(default_factory=list)      # [(wall time, biome)], newest first
    lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    def moved(self, place: str = "unknown") -> None:
        self.place = place

    def fresh_join(self, now: float) -> None:
        self.place, self.joined_at, self.in_menu = "spawn", now, False

    def left_server(self) -> None:
        """Roblox was closed: what comes next has a biome of its own."""
        with self.lock:
            self.biome, self.aura, self.game_time = "", "", ""
            self.game_clock, self.game_solar_deg, self.game_solar_pm = "", None, None
            self.game_clock_mins, self.game_clock_at = None, 0.0
            self.game_clock_rate = SOLS_MINS_PER_REAL_S
            self._pending_clock_mins, self._pending_clock_at = None, 0.0
            self.rolls_total = None
            self.rolls_session_base = None
            self._pending_rolls_total = None

    def set_biome(self, name: str, now: float, wall: float) -> bool:
        """True when it changed."""
        with self.lock:
            cleaned = (name or "").upper().strip()
            if not cleaned or cleaned in _NOT_BIOMES:
                return False
            if cleaned in _TIME_WORDS:
                cleaned = "NORMAL"
            if cleaned == self.biome:
                return False
            self.biome, self.biome_at, self.biome_wall = cleaned, now, wall
            self.recent.insert(0, (wall, cleaned))
            del self.recent[200:]
            return True

    def reset_session_rolls(self) -> None:
        with self.lock:
            self.rolls_session_base = self.rolls_total
            self._pending_rolls_total = None

    def set_rolls_total(self, total: int, now: float = 0.0) -> bool:
        """Update cumulative rolls from Roblox PlayerList OCR with monotonic + 2-strike outlier guard."""
        if total < 0:
            return False
        with self.lock:
            if self.rolls_total is None:
                self.rolls_total = int(total)
                if self.rolls_session_base is None:
                    self.rolls_session_base = int(total)
                self._pending_rolls_total = None
                return True
            diff = int(total) - self.rolls_total
            if diff == 0:
                self._pending_rolls_total = None
                return False
            if 0 < diff <= 600:
                self.rolls_total = int(total)
                self._pending_rolls_total = None
                return True
            if self._pending_rolls_total is not None and abs(int(total) - self._pending_rolls_total) <= 200:
                session_so_far = max(0, self.rolls_total - (self.rolls_session_base or self.rolls_total))
                self.rolls_total = int(total)
                self.rolls_session_base = max(0, int(total) - session_so_far)
                self._pending_rolls_total = None
                return True
            self._pending_rolls_total = int(total)
            return False

    def session_rolls(self) -> int:
        with self.lock:
            if self.rolls_total is None or self.rolls_session_base is None:
                return 0
            return max(0, self.rolls_total - self.rolls_session_base)

    def set_time(
        self,
        name: str,
        now: float,
        clock: str = "",
        solar_deg: float | None = None,
        is_pm: bool | None = None,
    ) -> bool:
        """True when Sol's RNG time-of-day or clock changed. Uses a monotonic rate servo so OCR lag never reverses time."""
        with self.lock:
            changed = False
            parsed_mins: float | None = None
            if clock:
                parts = clock.split(":")
                if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                    hh, mm = int(parts[0]), int(parts[1])
                    if 0 <= hh <= 23 and 0 <= mm <= 59:
                        parsed_mins = float(hh * 60 + mm)

            if parsed_mins is not None:
                if self.game_clock_mins is None:
                    self.game_clock_mins = parsed_mins
                    self.game_clock_at = now
                    self.game_clock_rate = SOLS_MINS_PER_REAL_S
                    self._pending_clock_mins = None
                    if clock != self.game_clock:
                        self.game_clock = clock
                        changed = True
                else:
                    elapsed = max(0.0, now - self.game_clock_at)
                    pred_mins = (self.game_clock_mins + elapsed * self.game_clock_rate) % 1440.0
                    diff = ((parsed_mins - pred_mins + 720.0) % 1440.0) - 720.0
                    self.game_clock_mins = pred_mins
                    self.game_clock_at = now

                    if -30.0 <= diff <= 30.0:
                        self._pending_clock_mins = None
                        if diff < -1.0:
                            # Never reverse! Gently slow down so the game catches up smoothly.
                            self.game_clock_rate = max(2.5, SOLS_MINS_PER_REAL_S + diff * 0.15)
                        elif diff > 1.0:
                            self.game_clock_mins = (pred_mins + diff * 0.35) % 1440.0
                            self.game_clock_rate = min(6.5, SOLS_MINS_PER_REAL_S + diff * 0.10)
                        else:
                            self.game_clock_rate = SOLS_MINS_PER_REAL_S
                        hh, mm = divmod(int(self.game_clock_mins), 60)
                        mono_clock = f"{hh:02d}:{mm:02d}"
                        if mono_clock != self.game_clock:
                            self.game_clock = mono_clock
                            changed = True
                    else:
                        # Large jump (> 30m): require 2 consistent readings before resyncing (guards OCR glitches).
                        if self._pending_clock_mins is not None:
                            p_elapsed = max(0.0, now - self._pending_clock_at)
                            p_expected = (self._pending_clock_mins + p_elapsed * SOLS_MINS_PER_REAL_S) % 1440.0
                            p_diff = ((parsed_mins - p_expected + 720.0) % 1440.0) - 720.0
                            if abs(p_diff) <= 20.0:
                                self.game_clock_mins = parsed_mins
                                self.game_clock_at = now
                                self.game_clock_rate = SOLS_MINS_PER_REAL_S
                                self._pending_clock_mins = None
                                if clock != self.game_clock:
                                    self.game_clock = clock
                                    changed = True
                            else:
                                self._pending_clock_mins = parsed_mins
                                self._pending_clock_at = now
                        else:
                            self._pending_clock_mins = parsed_mins
                            self._pending_clock_at = now
            else:
                if name and name != self.game_time:
                    self.game_time = name
                    changed = True
                if solar_deg is not None and solar_deg != self.game_solar_deg:
                    self.game_solar_deg = solar_deg
                    changed = True
                if is_pm is not None and is_pm != self.game_solar_pm:
                    self.game_solar_pm = is_pm
                    changed = True

            if parsed_mins is not None and self.game_clock_mins is not None:
                phase, _, s_deg, s_pm = self.live_time(now)
                if phase != self.game_time:
                    self.game_time = phase
                    changed = True
                if s_deg is not None and s_deg != self.game_solar_deg:
                    self.game_solar_deg = s_deg
                    changed = True
                if s_pm is not None and s_pm != self.game_solar_pm:
                    self.game_solar_pm = s_pm
                    changed = True

            if changed:
                self.game_time_at = now
            return changed

    def live_time(self, now: float) -> tuple[str, str, float | None, bool | None]:
        """Advance Sol's RNG time at adaptive monotonic rate (~5 in-game min/s) from the last anchor."""
        with self.lock:
            if self.game_clock_mins is not None:
                elapsed = max(0.0, now - self.game_clock_at)
                mins = (self.game_clock_mins + elapsed * self.game_clock_rate) % 1440.0
                hh, mm = divmod(int(mins), 60)
                clock_str = f"{hh:02d}:{mm:02d}"
                if 330 <= mins < 420:       # 05:30 - 06:59
                    phase = "Sunrise"
                elif 420 <= mins < 1050:    # 07:00 - 17:29
                    phase = "Daytime"
                elif 1050 <= mins < 1140:   # 17:30 - 18:59
                    phase = "Sunset"
                else:
                    phase = "Nighttime"
                hours = mins / 60.0
                is_pm = hours >= 12.0
                solar_deg = (hours - 6.0) * 15.0 if not is_pm else (18.0 - hours) * 15.0
                return phase, clock_str, round(max(-90.0, min(90.0, solar_deg)), 2), is_pm
            return self.game_time, self.game_clock, self.game_solar_deg, self.game_solar_pm

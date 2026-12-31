"""Hands and eyes for the routines: click a named button, read a named region, walk a route, use an item.

Every method works through the task's context, so any of them can be stopped at any moment, and through the input
guard, so nothing stays pressed. Where the timings come from is in NOTICE.
"""
from __future__ import annotations

import json
import logging

import numpy as np

from ..core.errors import NeedsRejoin, NotReady, StepFailed
from ..core.tasks import Task, TaskContext
from ..core.token import CancelToken
from ..input.cursor import glide
from ..input.keys import canon
from ..vision import looks
from ..vision.capture import View
from ..vision.ocr import has, is_name, landed, nearly
from ..vision.roi import DATA, Roi
from ..vision.templates import BY_NAME

ROUTES = json.loads((DATA / "routes.json").read_text(encoding="utf-8"))
log = logging.getLogger("foumacro.routines")
CLICK_BY_SAMPLE = {"craft.close": ("craft_close",), "craft.add_all": ("craft_add",), "merchant.buy": ("merchant_buy",),
                   "fishing.button": ("fishing_cast",)}


SEEN_MOVING_S = 0.5             # a walking character has changed the picture well within this
PRESSES = 4
MENU_LOOKS_DIFFERENT = 6.0      # of 255: Roblox's own menu lies dark over everything

USE_TWICE = ("Biome Selector", "Merchant Teleporter")


def route(cfg, name: str, vip: bool = False) -> list:
    """A timed walk [(seconds, 'down'|'up', key)]: your imported one, else the shipped one for VIP / low-FPS."""
    mine = cfg.get("fishing.routes").get(name)
    if isinstance(mine, dict) and mine.get("events"):
        return mine["events"]
    if cfg.get("fishing.low_fps"):
        key = f"{name}_vip_low_fps" if vip else f"{name}_low_fps"
        if key in ROUTES:
            return ROUTES[key]
    return ROUTES.get(f"{name}_vip" if vip else name) or ROUTES[name]


def search_text(name: str) -> str:
    """The game's search box takes a pattern: ^ and $ pin both ends, so only this exact item is found."""
    return "^" + "".join("%" + c if c in "()%.+-*?[]^$" else c for c in name.lower()) + "$"


def bridge(cfg, name: str, vip: bool = False) -> tuple | None:
    """When the shipped walks to Stella, Fischl and the Grail are at the narrow bridge: a little after their first jump."""
    if name not in ("cauldron", "fischl", "grail") or cfg.get("fishing.routes").get(name):
        return None
    at = next((at for at, how, key in route(cfg, name, vip) if how == "down" and key in ("space", " ")), None)
    return None if at is None else (at + 1.0, at + (4.5 if vip else 5.6))


def _third(n: int, i: int) -> int:
    """The i-th of three whole parts that add up to exactly n."""
    i %= 3
    return n * (i + 1) // 3 - n * i // 3


def difference(a: np.ndarray, b: np.ndarray) -> float:
    """How far apart two small grey pictures are, 0 to 255."""
    return float(np.abs(a.astype(np.int16) - b.astype(np.int16)).mean())


class Feet:
    """Notices that the character walks against something, by the scenery standing still, and steps aside."""

    EVERY_S, STUCK_S = 0.2, 0.6
    STEPS = ("d",) * 4 + ("a",) * 9             # to the right first, then back past where it began and on to the left

    def __init__(self, game: "Game"):
        self.g, self.first, self.at, self.looked = game, None, 0.0, -1.0

    def see(self) -> list:
        return looks.scenery([self.g.grab(Roi(*r)) for r in looks.SIDES])

    def look(self) -> float:
        """One look. The seconds it took to get free, else 0."""
        clock = self.g.ctx.clock
        if clock.now() - self.looked < self.EVERY_S:
            return 0.0
        now, self.looked = self.see(), clock.now()
        if self.first is None or not looks.stands_still(self.first, now):
            self.first, self.at = now, clock.now()
            return 0.0
        if clock.now() - self.at < self.STUCK_S:
            return 0.0
        log.info("Something is in the way. Stepping aside")
        for key in self.STEPS:
            self.g.tap(key, 0.14, 0.1)
            before = self.see()
            self.g.ctx.sleep(0.3)
            if not looks.stands_still(before, self.see()):
                lost = clock.now() - 0.3 - self.at
                self.first = None
                log.debug("Free again after %.1f s", lost)
                return lost
        raise StepFailed("Your character got stuck on the way and could not get past")


class Game:
    def __init__(self, ctx):
        self.ctx = ctx
        self.s = ctx.services
        self.guard = ctx.guard
        self.token = ctx.token
        self.picked = False                     # the last tool was seen to be picked before Use

    # ---------------------------------------------------------------- eyes
    def frame(self) -> np.ndarray:
        self.ctx.check()
        f = self.s.detector.frame()
        if f is None:
            raise StepFailed("The Roblox window could not be seen")
        return f

    def view(self) -> View:
        """The window without copying it all, for looking up a sample at its own place."""
        self.ctx.check()
        v = self.s.detector.view()
        if v is None:
            raise StepFailed("The Roblox window could not be seen")
        return v

    def roi(self, key: str) -> Roi:
        return self.s.points.get(key)

    def grab(self, key_or_roi) -> np.ndarray:
        """Just this region, straight from the screen (quicker than a whole frame)."""
        self.ctx.check()
        w = self.s.windows.find()
        if w is None or w.minimized:
            raise StepFailed("The Roblox window is gone")
        roi = self.roi(key_or_roi) if isinstance(key_or_roi, str) else key_or_roi
        return self.s.frames.grab(w.box(roi))

    def read(self, key_or_roi, scale: float = 2.0) -> str:
        return " ".join(q.text for q in self.lines(key_or_roi, scale))

    def lines(self, key_or_roi, scale: float = 1.0) -> list:
        """Text lines, with x and y as fractions of the region."""
        img = self.grab(key_or_roi)
        out = self.s.ocr.read(img, scale)
        h, w = img.shape[:2]
        return [type(q)(q.text, q.x / w, q.y / h, q.left / w, q.right / w) for q in out]

    def need_ocr(self, what: str) -> None:
        if not self.s.ocr.available:
            raise NotReady(f"{what} needs the text reader. Turn on 'Read words on the screen' under Troubleshooting, Screen")

    # ---------------------------------------------------------------- hands
    def _to_px(self, x: float, y: float) -> tuple[int, int]:
        w = self.s.windows.find()
        if w is None:
            raise StepFailed("The Roblox window is gone")
        left, top, cw, ch = w.rect
        return round(left + x * cw), round(top + y * ch)

    def point(self, x: float, y: float) -> None:
        """Glide the mouse to a spot (fractions of the window)."""
        glide(self.ctx, self._to_px(x, y), bool(self.ctx.cfg.get("input.smooth_cursor")))
        self.ctx.pause(0.08)

    def click_at(self, x: float, y: float, settle: float = 0.3) -> None:
        self.point(x, y)
        with self.guard.dragging(self.token, "left"):
            self.ctx.sleep(0.05)
        self.ctx.pause(settle)

    def click(self, key_or_roi, settle: float = 0.3) -> None:
        """Click a region's middle, or where your own sample of that button is seen, if you saved one."""
        if isinstance(key_or_roi, str):
            for name in CLICK_BY_SAMPLE.get(key_or_roi, ()):
                m = self.s.matcher.seen(name, self.view()) if self.s.matcher.has(name) else None
                if m:
                    self.click_at(m.x, m.y, settle)
                    return
            key_or_roi = self.roi(key_or_roi)
        self.click_at(*key_or_roi.centre, settle)

    def await_sample(self, name: str, seconds: float = 3.0) -> None:
        """If you saved this sample, wait until it shows. A miss is only noted: the next step has its own check."""
        if self.s.matcher.has(name) and not self.ctx.wait_for(lambda: self.s.matcher.seen(name, self.view()), seconds, 0.3):
            log.warning("%s did not show up. Its sample may need saving again", BY_NAME[name].label)

    def fast_click(self) -> None:
        """A click where the mouse already is."""
        with self.guard.dragging(self.token, "left"):
            self.ctx.clock.sleep(0.01)

    def tap(self, key: str, hold: float = 0.06, settle: float = 0.08) -> None:
        with self.guard.holding(self.token, key):
            self.ctx.sleep(hold)
        self.ctx.pause(settle)

    def interact(self) -> None:
        """Talk to whoever is in front. With UI navigation on, the menu that opens is walked with the keyboard."""
        self.tap(canon(self.ctx.cfg.get("input.interact_key")), 0.1)

    def type(self, text: str, clear: bool = True) -> None:
        if clear:
            with self.guard.holding(self.token, "ctrl"):
                self.tap("a", 0.02, 0.02)
            for _ in range(3):
                self.tap("backspace", 0.01, 0.01)
        for ch in text:
            self.guard.type_char(self.token, ch)
            self.ctx.sleep(0.03)

    def rest(self) -> None:
        """Park the mouse where nothing reacts to it."""
        self.point(0.94, 0.32)

    def scroll(self, key: str, notches: int) -> None:
        self.point(*self.roi(key).centre)
        for _ in range(abs(notches)):
            self.guard.scroll(self.token, 1 if notches > 0 else -1)
            self.ctx.sleep(0.06)
        self.ctx.pause(0.4)

    # ---------------------------------------------------------------- moving
    def walk(self, events: list, until=None, tight: tuple | None = None) -> None:
        """Play a timed walk against one start time, so small delays don't add up. Keys are up again whatever happens.
        `tight` is a stretch (from, to) with a narrow passage: stuck there, it steps aside and the walk waits for it."""
        clock, down, feet = self.ctx.clock, [], Feet(self) if tight else None
        self.ctx.world.moved()
        first = self.first_keys(events)
        try:
            start = self.set_off(first, down) if first else clock.now()
            for at, how, key in events[len(first):]:
                key = canon(key)
                while True:
                    self.ctx.check()
                    if until is not None and until():
                        return
                    left = start + at - clock.now()
                    if left <= 0:
                        break
                    if feet and tight[0] <= clock.now() - start <= tight[1]:
                        start += feet.look()            # time lost at an obstacle is added to the walk
                    clock.sleep(min(left, 0.01))
                if how == "down":
                    down.append(key)
                    self.guard.down(self.token, key)
                else:
                    self.guard.up(key)
                    if key in down:
                        down.remove(key)
        finally:
            for key in down:
                self.guard.up(key)

    @staticmethod
    def first_keys(events: list) -> list:
        """The keys a walk begins with, if they are held long enough to see whether the character moves."""
        if not events:
            return []
        t0, first = events[0][0], []
        for e in events:
            if e[0] != t0 or e[1] != "down":
                break
            first.append(e)
        keys = {k for _, _, k in first}
        up = min((at for at, how, k in events if how == "up" and k in keys), default=t0)
        return first if t0 == 0 and up >= SEEN_MOVING_S + 0.1 else []

    def set_off(self, first: list, down: list) -> float:
        """Press the walk's first keys and see the character move. The game drops a key pressed while one of its windows is
        still closing: the walk then went on without it and ended somewhere else, often near Jake's shop. Returns the time
        of the press that worked, which the rest of the walk is timed from."""
        clock, eyes = self.ctx.clock, Feet(self)
        for go in range(PRESSES):
            before, at = eyes.see(), clock.now()
            for _, _, key in first:
                key = canon(key)
                down.append(key)
                self.guard.down(self.token, key)
            while clock.now() - at < SEEN_MOVING_S:
                self.ctx.sleep(0.1)
                if not looks.stands_still(before, eyes.see()):      # it moves, or it is too dark to tell
                    if go:
                        log.info("The game took the first key at try %d", go + 1)
                    return at
            if go == PRESSES - 1:
                log.warning("The character doesn't seem to move. Walking on by time alone")
                return at
            for key in list(down):
                self.guard.up(key)
                down.remove(key)
            self.ctx.sleep(0.25)

    def settle(self, most: float = 2.5) -> bool:
        """Wait until the camera has stopped turning. On a slow PC it still is when a window has just been closed."""
        eyes, clock = Feet(self), self.ctx.clock
        end, before = clock.now() + most, eyes.see()
        while clock.now() < end:
            self.ctx.sleep(0.15)
            now = eyes.see()
            if looks.stands_still(before, now) is not False:
                return True
            before = now
        return False

    def small(self) -> np.ndarray:
        return looks.small_grey(self.frame())

    def respawn(self) -> None:
        """Esc, R, Enter: back to the spawn point, the anchor every walk starts from. Each step is looked at, because a
        reset that didn't take used to start the walk from wherever the character stood."""
        self.ctx.step("Resetting to spawn")
        self.ctx.world.moved()
        for go in range(3):
            world = self.small()
            can_tell = float(world.mean()) > 20         # in a pitch-dark biome the dark menu looks like the rest
            self.tap("esc", 0.06, 0)
            up = self.ctx.wait_for(lambda: difference(world, self.small()) >= MENU_LOOKS_DIFFERENT, 1.2, 0.15)
            self.ctx.sleep(0.5)
            menu = self.small()
            self.tap("r", 0.06, 0)
            self.ctx.sleep(0.7)
            self.tap("enter", 0.06, 0)
            began = self.ctx.clock.now()
            gone = up and self.ctx.wait_for(lambda: difference(menu, self.small()) >= MENU_LOOKS_DIFFERENT, 2.0, 0.2)
            self.ctx.sleep(max(0.0, 3.2 - (self.ctx.clock.now() - began)))
            if gone or not can_tell:
                self.ctx.world.place = "spawn"
                return
            log.info("The reset didn't take (try %d): %s", go + 1, "Roblox's menu stayed up" if up else "its menu never came up")
            if up:
                self.tap("esc", 0.06, 0)
                self.ctx.sleep(0.6)
        raise StepFailed("Roblox didn't reset your character. Close any Roblox menu that is open")

    def square_camera(self) -> None:
        """Opening and closing Collection turns the camera to a fixed direction, so a walk always goes the same way."""
        self.ctx.step("Squaring the camera")
        for go in range(3):
            self.click("side.collection", 1.0)
            if self.ctx.wait_for(lambda: looks.collection_open(self.grab("collection.list")), 2.0):
                break
            self.close_popups()
        else:
            raise StepFailed("The Collection menu didn't open, so the camera couldn't be lined up. Check its button under Troubleshooting, Screen")
        for go in range(3):
            self.click("collection.exit", 0.6)
            if not looks.collection_open(self.grab("collection.list")):
                self.settle()
                return
            self.click("chat.toggle", 0.4)              # an open chat can cover Exit
        raise StepFailed("Collection would not close")

    def clear_the_way(self) -> None:
        """Nothing may be open when a walk starts: a shop or talk left up covers the Fish button and swallows keys, and
        Flarg's shop even outlives a reset."""
        for _ in range(3):
            if not self.close_popups():
                return
            self.ctx.pause(0.3)
        if not self.shop_up():
            return
        # After a reset with the shop open its X is dead, but any other menu takes its place
        log.warning("Flarg's shop would not close. Opening the Inventory over it")
        for _ in range(3):
            self.click("side.inventory", 0.6)
            if self.ctx.wait_for(self.inventory_up, 1.5):
                self.close_inventory()
                break
        if self.shop_up():
            raise NeedsRejoin("Flarg's shop is stuck open in the game")

    def shop_up(self) -> bool:
        return looks.shop_open(self.grab("flarg.points"))

    def go(self, name: str, vip: bool = False) -> None:
        """From wherever we are: spawn, square up, walk. A fresh join is at spawn already."""
        self.clear_the_way()
        if self.ctx.world.place != "spawn":
            self.respawn()
        self.square_camera()
        low_fps = bool(self.ctx.cfg.get("fishing.low_fps"))
        if low_fps:
            self.settle(3.5)
        self.ctx.pause(0.85 if low_fps else 0.4)        # straight after Collection the first key can be lost
        self.ctx.step(f"Walking: {name.replace('_', ' ')}")
        self.walk(route(self.ctx.cfg, name, vip), tight=bridge(self.ctx.cfg, name, vip))
        self.ctx.pause(0.4)

    def feel_for(self, there, into: str = "w") -> bool:
        """The walk ended a little off: step along to both sides, up against it again, and try the talk key each time.
        `there` says whether it opened. Also covers a wrong VIP setting, which ends the last stretch 0.6 s short or long."""
        for side, hold in (("d", 0.2), ("d", 0.25), ("a", 0.65), ("a", 0.25), ("d", 0.95), ("a", 1.2)):
            self.ctx.step("Feeling for the right spot")
            self.tap(side, hold, 0.1)
            self.tap(into, 0.3, 0.15)
            self.interact()
            if self.ctx.wait_for(there, 1.6, 0.3):
                return True
        return False

    def look_drag(self, dy: int, times: int) -> None:
        """Tilt the camera with the right mouse button."""
        self.point(0.5, 0.45)
        with self.guard.dragging(self.token, "right"):
            for i in range(times * 3):              # the same turn in smaller steps
                self.guard.nudge(self.token, 0, _third(dy, i))
                self.ctx.sleep(0.007)
        self.ctx.pause(0.5)

    # ---------------------------------------------------------------- talking
    def choice(self, colour: str) -> tuple[float, float] | None:
        roi = self.roi("dialogue.choices")
        at = looks.choice(self.grab(roi), colour)
        return None if at is None else (roi.x + at[0] * roi.w, roi.y + at[1] * roi.h)

    def talking(self) -> bool:
        """Both choices showing, green left of red."""
        g, r = self.choice("green"), self.choice("red")
        return g is not None and r is not None and g[0] < r[0]

    def answered(self) -> bool:
        """The walk to Flarg ends with the talk key. Skip his text until the choices show, pressing it once more if not."""
        for go in range(2):
            if go:
                self.interact()
            for _ in range(2):
                self.click("dialogue.skip", 0.05)
            if self.ctx.wait_for(self.talking, 2, 0.1):
                return True
        return False

    def talk(self, tries: int = 3) -> bool:
        """Press the talk key until choices show, skipping the text."""
        for go in range(tries):
            self.interact()
            self.ctx.pause(0.8 + 0.4 * go)
            if self.s.matcher.has("merchant_dialog") and self.s.matcher.seen("merchant_dialog", self.view()):
                return True
            for _ in range(2):
                if self.talking():
                    return True
                self.click("dialogue.skip", 0.25)
            if self.ctx.wait_for(self.talking, 1.5):
                return True
        return False

    def leave_talk(self, skip: bool = False) -> bool:
        """Press Leave until the talk is gone. True once it is. `skip` first clicks through text still being written."""
        for _ in range(3):
            at = self.choice("red") if self.talking() else None
            if at is None:
                return True
            if skip:
                self.click("dialogue.skip", 0.2)
                at = self.choice("red") if self.talking() else None
                if at is None:
                    return True
            log.debug("Leaving the talk at %.3f, %.3f", *at)
            self.click_at(*at, settle=0.4)
        return not self.talking()

    def press_choice(self, colour: str = "green") -> bool:
        """The coloured choice. With UI navigation on, the keyboard picks it (first choice, then Enter)."""
        if self.ctx.cfg.get("input.ui_navigation"):
            nav = canon(self.ctx.cfg.get("input.nav_key"))
            self.tap(nav, 0.05, 0.25)
            if colour != "green":
                for _ in range(3):
                    self.tap("right", 0.05, 0.1)
            self.tap("enter", 0.05, 0.25)
            self.tap(nav, 0.05, 0.2)
            if not self.talking():
                return True
        at = self.choice(colour)
        if at is None:
            return False
        self.click_at(*at, settle=0.4)
        return True

    # ---------------------------------------------------------------- windows in the way
    def close_popups(self) -> int:
        """Shut whatever is recognised as open. Returns how many were."""
        closed = 0
        state = looks.daily_rewards(self.grab("daily.claim"))
        if state:
            if state == "claim":
                self.click("daily.claim", 1.5)
            self.click("daily.close", 0.6)
            closed += 1
        if self.result():
            self.click("fishing.result_close", 0.4)
            closed += 1
        if looks.shop_open(self.grab("flarg.points")):
            self.click("flarg.close", 0.5)
            closed += 1
        if self.inventory_up():
            self.click("inventory.close", 0.5)
            closed += 1
        if looks.lit_button(self.grab("merchant.buy")) and looks.lit_button(self.grab("merchant.max")):
            self.click("merchant.close", 0.6)
            closed += 1
        if self.talking():
            self.leave_talk()
            closed += 1
        return closed

    def result(self) -> str | None:
        return looks.catch_result(self.grab("fishing.result_title"), self.grab("fishing.result_x"))

    # ---------------------------------------------------------------- the inventory
    def inventory_up(self) -> bool:
        return looks.window_title(self.grab("inventory.title"))

    def open_side(self, key: str) -> None:
        """Open Inventory or Aura Storage by its side button, and wait for the window."""
        if self.inventory_up():
            self.click("inventory.close", 0.5)
        for go in range(4):
            self.click(key, 0.4)
            if self.ctx.wait_for(self.inventory_up, 1.8):
                return
            self.close_popups()
        raise StepFailed("The menu didn't open. Check the side buttons under Troubleshooting, Screen")

    def close_inventory(self) -> None:
        for _ in range(3):
            if not self.inventory_up():
                break
            self.click("inventory.close", 0.5)
        self.rest()

    def find_item(self, name: str) -> str | None:
        """Search the open Inventory for exactly `name`. The slot it is in, or None if there is none left."""
        self.need_ocr("Using items")
        self.click("inventory.items_tab", 0.3)
        missed = 0
        for go in range(3):
            self.click("inventory.search", 0.1)
            self.click("inventory.search", 0.15)
            self.type(search_text(name))
            self.ctx.pause(0.6)
            typed = ""
            for look in range(4):                       # the list is redrawn late on a slow PC
                names = {slot: self.slot_name(slot) for slot in ("inventory.slot1", "inventory.slot2")}
                hit = next((s for s, n in names.items() if is_name(n, name)), None)
                if hit:
                    return hit
                typed = typed or self.read("inventory.search")
                # The search finds only this exact name, so a name with a letter or two misread is still it
                if landed(typed, name) and nearly(names["inventory.slot1"], name):
                    log.debug("%s was read as %r", name, names["inventory.slot1"])
                    return "inventory.slot1"
                self.ctx.sleep(0.35)
            missed += landed(typed, name)
            if missed >= 2:
                return None                     # searched for twice, and nothing has that name
        if missed:
            return None
        raise StepFailed(f"Typing {name} in the inventory's search box didn't work")

    def slot_name(self, slot: str) -> str:
        """The name across the middle of a slot (the xN count sits lower)."""
        return self.read(self.roi(slot).part(0.03, 0.22, 0.94, 0.5), 2.5)

    def use(self, slot: str, amount: int = 1, name: str = "") -> bool:
        """Use `amount` of the item in `slot`. True once the slot visibly changed or a cutscene took the window away."""
        self.click(slot, 0.35)
        self.click("inventory.amount", 0.1)
        self.type(str(amount))
        corner = self.roi(slot).part(0.3, 0.62, 0.7, 0.38)          # the xN count, or nothing once it is gone
        ink = lambda: self.grab(corner).min(axis=-1) > 150
        before = ink()
        if name in USE_TWICE:
            self.click("inventory.use", 0.08)           # the first press is often not taken for these
        self.click("inventory.use", 0.3)

        def changed():
            if not self.inventory_up():
                return True
            now = ink()
            return now.shape != before.shape or int((now != before).sum()) >= max(4, 0.0015 * now.size)
        return bool(self.ctx.wait_for(changed, 5))

    def press_use(self, slot: str, pressing=lambda: None) -> str:
        """Pick the tool in `slot` and press Use, twice, because the game often misses the first. What the panel beside it
        says afterwards. `pressing` is called right before the first press."""
        for _ in range(3):
            self.click(slot, 0.35)
            self.picked = bool(self.ctx.wait_for(lambda: looks.use_live(self.grab("inventory.use")), 1.0, 0.2))
            if self.picked:
                break                                   # Use is only bright while an item is picked
        self.ctx.check()
        pressing()
        self.click("inventory.use", 0.08)
        self.click("inventory.use", 0.6)
        return self.refusal() if self.inventory_up() else ""

    def refusal(self) -> str:
        """The line in which the game says that something is still recharging, wherever it puts it, or ''. Not the chat's."""
        chat = self.roi("chat.area")
        for q in self.lines(Roi(0.0, 0.0, 1.0, 1.0)):
            if has(q.text, "cooldown", "recharging", "ready in") and not (
                    chat.x <= q.x <= chat.x + chat.w and chat.y <= q.y <= chat.y + chat.h):
                return q.text
        return ""

    def use_item(self, name: str, amount: int = 1) -> bool:
        """Open the Inventory, use an item, close it. False if you have none."""
        self.ctx.step(f"Using {name}")
        self.open_side("side.inventory")
        slot = self.find_item(name)
        if slot is None:
            self.close_inventory()
            return False
        used = self.use(slot, amount, name)
        self.close_inventory()
        if not used:
            raise StepFailed(f"{name} could not be used")
        return True


class Recovery:
    """What the watchdog runs when a step is stuck."""

    def menu(self, engine) -> str:
        """Which window of the game is open right now, in words, or ''. Only looks."""
        g = Game(TaskContext(engine, Task("look", "Look", lambda c: None), CancelToken("look"), engine.clock))
        for name, up in (("Flarg's shop", g.shop_up), ("The catch window", g.result), ("The Inventory", g.inventory_up),
                         ("A talk", g.talking), ("Daily rewards", lambda: looks.daily_rewards(g.grab("daily.claim")))):
            if up():
                return name
        return ""

    def run(self, ctx, level: int) -> None:
        g = Game(ctx)
        g.leave_talk()
        g.close_popups()
        if level >= 2:
            g.respawn()

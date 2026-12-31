"""Fishing: walk to the spot, cast, wait for the bite, reel, close the result, again. One catch per task, so anything
more important can take its turn in between.

Where the order of the steps, their waits and the bar reading come from is in NOTICE. The
reel zone has one colour, and it has to be clicked whenever the moving fill has pushed it thin.
"""
from __future__ import annotations

import logging
import re

from ..core.errors import NotReady, StepFailed
from ..vision import looks
from ..vision.ocr import closest, has, number
from .base import Routine
from .game import Game, route

log = logging.getLogger("foumacro.routines")

SHOP_ITEMS = ["Lucky Potion", "Speed Potion", "Wind Essence", "Icicle", "Rainy Bottle", "Haste Potion III",
              "Fortune Potion III", "Gladiator Potion", "Eternal Flame", "Curruptaine", "Hour Glass", "NULL?",
              "Potion of Bound", "Warp Potion", "Heavenly Potion"]
NO_BITE_S = 30.0
X_SHOWS_S = 2.5             # the catch window's X is there about 1.9 s after the reel
SEE_CATCH_S = 5.0
FISH_BUTTON_S = 3.0         # after a catch, the Fish button is back by then
SHOW_CONFIRM_S = 3.0
REEL_S = 10.0
THIN = 20 / 405             # zone narrower than this part of the bar: click
SHOP_EVERY_S = 3600.0
TRIES_BEFORE_SELL = 2


def sells(cfg) -> bool:
    """With both selling settings off, no fish is ever sold."""
    return bool(cfg.get("fishing.full_bag_check") or int(cfg.get("fishing.sell_every")) > 0)


class Fishing(Routine):
    key, title, priority, switch = "fishing", "Fishing", 90, "fishing.enabled"
    moves = False               # it keeps track of its own place
    retry_s = 120.0

    def __init__(self):
        super().__init__()
        self._clear()

    def _clear(self) -> None:
        self.since_sale = 0
        self.dry = 0                    # casts in a row that brought nothing
        self.sell_now = True            # the first walk passes the shop, so it sells what is in the bag
        self.shop_at = 0.0
        self.zoomed = False
        self.trips = 0                  # sale trips since the last fish
        self.stuck_lines = 0            # walks in a row after which the line still would not go out
        self.walk_due = False           # sent to Flarg, or back to the spot
        self.centred = False            # the game sometimes opens the fishing window in the middle of the screen

    def reset(self, engine, now):
        super().reset(engine, now)
        self._clear()

    def rejoined(self, engine, now):
        self.zoomed, self.dry = False, 0

    def every_s(self, cfg):
        return 0.0

    def failed(self, engine, now):
        super().failed(engine, now)
        self.sell_now, self.dry = True, 0

    # ---------------------------------------------------------------- one task
    def run(self, ctx) -> None:
        g = Game(ctx)
        cfg = ctx.cfg
        if ctx.world.place != "fishing_spot" and not self.still_there(g):
            self.walk_to_spot(g)
        self.walk_due = False
        if self.state(g) != "line" and not self.cast(g):
            return
        if not self.wait_bite(g):
            if not ctx.should_yield(urgent=True):
                self.nothing(g)
            return
        self.reel(g)
        landed = self.close_result(g)
        if not ctx.wait_for(lambda: self.state(g) == "fish", FISH_BUTTON_S):
            self.shut_catch(g)                  # its X once more: the window may have been drawn late
        if landed:
            self.dry = self.trips = self.stuck_lines = 0
            self.since_sale += 1
            ctx.engine.bus.emit("count", name="Fish caught", n=1)
        else:
            ctx.engine.bus.emit("count", name="Fish lost", n=1)
        every = int(cfg.get("fishing.sell_every"))
        if every and self.since_sale >= every:
            self.go_sell(ctx, f"{self.since_sale} fish since the last sale")
        elif self.shop_due(ctx):
            self.go_sell(ctx, "Flarg's shop has restocked")

    def still_there(self, g: Game) -> bool:
        """Something else ran, or you stopped for a moment, and the character never left the water: the Fishing window shows
        only there. So fishing goes on, without a reset and a new walk."""
        if self.walk_due or g.ctx.world.place == "spawn":       # just joined or reset: whatever it looks like, it is not the water
            return False
        g.clear_the_way()
        for _ in range(3):
            if not self.at_water(g):
                return False
            g.ctx.pause(0.1)
        log.info("Still at the water, so fishing goes on")
        g.ctx.world.place = "fishing_spot"
        return True

    def go_sell(self, ctx, why: str) -> None:
        self.walk_due = True
        self.trips += 1
        if self.trips > 3:
            self.trips = 0
            raise StepFailed("Nothing caught in three trips. Check the VIP setting under Fishing first")
        self.sell_now = sells(ctx.cfg)
        log.info("Off to Flarg: %s" if self.sell_now or self.shop_due(ctx) else "Walking to the water again: %s", why)
        ctx.world.moved()

    def nothing(self, g: Game) -> None:
        """No bite in time: recast, then walk back, then sell (a full bag looks just like this)."""
        self.dry += 1
        g.ctx.engine.bus.emit("count", name="Casts without a bite", n=1)
        if self.dry == 2:
            log.warning("No bites. Walking back to the spot")
            self.walk_due = True
            g.ctx.world.moved()
        elif self.dry >= 3:
            self.dry = 0
            self.go_sell(g.ctx, "no bites, the bag may be full")

    # ---------------------------------------------------------------- seeing
    def state(self, g: Game) -> str | None:
        """catch, failed, fish (ready to cast), line (line out) or None."""
        got = g.result()
        if got:
            return got
        for centred in (self.centred, not self.centred):
            by_colour = looks.fishing_button(g.grab(self.place(g, "fishing.button", centred)))
            if by_colour and looks.window_body(g.grab(self.place(g, "fishing.window", centred))) \
                    and (not centred or looks.window_edge(g.grab(self.top_edge(g)))):
                if centred != self.centred:
                    log.info("The fishing window is %s", "in the middle of the screen" if centred else "back in its usual place")
                    self.centred = centred
                return by_colour
        m = g.s.matcher
        if m.has("fishing_cast") or m.has("fishing_wait"):      # your own samples, when the colours are unsure
            frame = g.view()
            if m.seen("fishing_cast", frame):
                return "fish"
            if m.seen("fishing_wait", frame):
                return "line"
        return None

    def place(self, g: Game, key: str, centred: bool | None = None):
        """Where a part of the fishing window is now."""
        r = g.roi(key)
        if not (self.centred if centred is None else centred):
            return r
        window = g.roi("fishing.window")
        return type(r)(r.x, r.y + 0.5 - (window.y + window.h / 2), r.w, r.h)

    def top_edge(self, g: Game):
        """A thin strip over the top edge of the window in the middle: 4 lines above it, 8 below, at 1080 high."""
        w = self.place(g, "fishing.window", True)
        return type(w)(w.x + w.w / 10, w.y - 4 / 1080, w.w * 0.8, 12 / 1080)

    def press(self, g: Game, settle: float) -> None:
        """The Fish button, which is Exit while the line is out."""
        g.click(self.place(g, "fishing.button") if self.centred else "fishing.button", settle)

    def bag_full(self, g: Game) -> bool:
        img = g.grab("fishing.full_notice")
        if looks.share(img, "red") < 0.0004 or not g.s.ocr.available:
            return False
        return has(g.s.ocr.text(img), "cannot fish", "inventory space")

    # ---------------------------------------------------------------- doing
    def walk_to_spot(self, g: Game) -> None:
        """Spawn, past Flarg (selling if it is time), then on to the spot. Flarg answering is the proof that the first
        walk ended where it should, so without his answer it starts over instead of walking on into the sea."""
        ctx = g.ctx
        routes = ctx.cfg.get("fishing.routes")
        own_sell, own_fish = routes.get("flarg"), routes.get("fishing_spot")
        vip = bool(ctx.cfg.get("fishing.vip"))
        self.sell_now = sells(ctx.cfg)              # the way leads past him, so every walk sells what is in the bag
        self.shut_catch(g)                          # a catch left open covers the shop and hides the Fishing window
        back = (own_sell or {}).get("returns")
        if own_fish and not own_sell and not self.sell_now:
            g.go("fishing_spot", vip)               # your own walk goes from spawn straight to the spot
        else:
            vip = self.reach_flarg(g, vip, fixed=bool(own_sell))
            self.visit_flarg(g)
            if not g.leave_talk(skip=True):
                raise StepFailed("Flarg's talk would not close")
            g.clear_the_way()
            ctx.pause(0.3)
            if own_fish and not back:
                g.go("fishing_spot", vip)
            else:
                ctx.step("Walking: fishing spot")
                steps = back if back else route(ctx.cfg, "fishing_spot", vip)
                g.walk(steps, until=self.arrived(g, steps))
        ctx.world.place, self.zoomed = "fishing_spot", False
        low_fps = bool(ctx.cfg.get("fishing.low_fps"))
        if not ctx.wait_for(lambda: self.at_water(g), 5 if low_fps else 3):
            nudges = (("w", 0.25), ("a", 0.2), ("d", 0.4)) if low_fps else (("w", 0.2),)
            for key, hold in nudges:
                g.tap(key, hold, 0.4)               # just off the pad: a nudge brings the window up
                if ctx.wait_for(lambda: self.at_water(g), 2):
                    return
            ctx.world.moved()
            raise StepFailed("The fishing window didn't open at the water")

    def reach_flarg(self, g: Game, vip: bool, fixed: bool) -> bool:
        """Walk to Flarg until he answers. Returns the VIP setting that got there."""
        ctx = g.ctx
        low_fps = bool(ctx.cfg.get("fishing.low_fps"))
        tries = (vip, vip, vip) if fixed else (vip, vip, not vip)
        for n, speed in enumerate(tries, 1):
            if speed != vip:
                log.warning("Trying the walk %s VIP instead", "with" if speed else "without")
            g.go("flarg", speed)
            ctx.pause(0.8 if low_fps else 0.3)
            if g.answered():
                if speed != vip:
                    ctx.cfg.set("fishing.vip", speed)
                    log.warning("That worked, so the VIP setting under Fishing is now %s", "on" if speed else "off")
                return speed
            if low_fps or n >= 2:
                # Extra settle, retry talk, optional ledge hop, and feel along the counter for Flarg.
                g.interact()
                ctx.pause(0.5)
                if g.answered():
                    return speed
                g.tap("space", 0.15, 0.1)
                g.tap("w", 0.45, 0.25)
                g.interact()
                if g.answered() or g.feel_for(g.answered, into="w"):
                    if speed != vip:
                        ctx.cfg.set("fishing.vip", speed)
                        log.warning("That worked, so the VIP setting under Fishing is now %s", "on" if speed else "off")
                    return speed
            log.warning("Flarg did not answer (try %d of %d). Starting over from spawn", n, len(tries))
            ctx.world.moved()
        raise StepFailed("Flarg was not reached in three walks")

    def at_water(self, g: Game) -> bool:
        """The window with its blue Fish button. Its red Exit doesn't count: bricks are red too."""
        return self.state(g) == "fish" and not g.shop_up()     # the shop has a blue button in that place

    def arrived(self, g: Game, steps: list):
        """For the walk's last stretch: true as soon as the fishing window is up, so it never walks on over the edge."""
        clock = g.ctx.clock
        last = max((at for at, how, _ in steps if how == "down"), default=0.0)
        began, seen = clock.now(), {"at": 0.0}

        def look() -> bool:
            now = clock.now()
            if now - began < last or now - seen["at"] < 0.1:
                return False
            seen["at"] = now
            return self.at_water(g)
        return look

    def cast(self, g: Game) -> bool:
        """True with the line out. False when something else has to happen first."""
        ctx = g.ctx
        ctx.step("Casting")
        with ctx.guard.holding(ctx.token, "o"):         # zoomed in, the bobber hides the icon
            ctx.sleep(0.2 if self.zoomed else 1.5)
        self.zoomed = True
        g.leave_talk(skip=True)                         # someone talking to us covers the Fish button
        g.clear_the_way()
        for _ in range(3):
            ready = lambda: ctx.wait_for(lambda: self.state(g) == "fish", 2)
            if not ready():
                self.shut_catch(g)
            if not ready():
                ctx.world.moved()                       # never click where no Fish button is seen
                raise StepFailed("The Fish button is not there. Walking back to the water")
            self.press(g, 0.1)
            # Out as soon as Fish is gone. Its red Exit isn't waited for: a red sky or aura behind it can hide that
            if self._gone(ctx, lambda: self.state(g) == "fish", 2):
                ctx.pause(0.5)
                return True
            if self.bag_full(g):
                if not sells(ctx.cfg):
                    raise NotReady("Your bag is full and selling is turned off, so there is no room for more fish")
                if ctx.cfg.get("fishing.full_bag_check"):
                    self.go_sell(ctx, "the bag is full")
                    return False
            g.click("fishing.result_close", 0.3)
        self.dry += 1
        if self.dry >= TRIES_BEFORE_SELL:
            self.dry = 0
            self.stuck_lines += 1
            if self.stuck_lines >= 2 and not sells(ctx.cfg):    # it used to walk back and forth for ever
                self.stuck_lines = 0
                raise NotReady("The line won't go out, even after walking back. Your bag is probably full, and selling is off. "
                               "Turn on selling under Fishing, or sell by hand")
            self.go_sell(ctx, "the line would not go out, the bag may be full")
        return False

    @staticmethod
    def _gone(ctx, there, seconds: float) -> bool:
        """Not there for three looks in a row: one odd look does not count."""
        misses = []

        def look() -> bool:
            misses.append(1) if not there() else misses.clear()
            return len(misses) >= 3
        return bool(ctx.wait_for(look, seconds, 0.1))

    def wait_bite(self, g: Game) -> bool:
        """The icon lights up after having been dark."""
        ctx = g.ctx
        ctx.step("Waiting for a bite")
        ctx.expect_still(NO_BITE_S)
        idle = looks.bite_level(g.grab(self.place(g, "fishing.icon")))
        need, dark = min(244, max(200, idle + 30)), idle < 200
        end = ctx.clock.now() + NO_BITE_S
        while ctx.clock.now() < end:
            level = looks.bite_level(g.grab(self.place(g, "fishing.icon")))
            dark = dark or level < 200
            if dark and level >= need or looks.catch_bar(g.grab(self.place(g, "fishing.catch_bar"))):
                return True
            if g.s.matcher.has("fishing_bite") and g.s.matcher.seen("fishing_bite", g.view()):
                return True
            if ctx.should_yield(urgent=True):           # anything else can wait until this fish is in
                self.press(g, 0.2)                      # Exit: the line comes in
                return False
            ctx.sleep(0.05)
        return False

    def reel(self, g: Game) -> int:
        """Click whenever the zone is thin, until the catch bar has gone. Returns the clicks."""
        ctx = g.ctx
        ctx.step("Reeling in")
        g.point(*self.place(g, "fishing.button").centre)
        if not ctx.wait_for(lambda: looks.catch_bar(g.grab(self.place(g, "fishing.catch_bar"))), 1.5, 0.03):
            return 0
        colour = last = None
        for _ in range(40):                             # two looks that agree
            colour = looks.zone_colour(g.grab(self.place(g, "fishing.bar")))
            if colour and last and max(abs(a - b) for a, b in zip(colour, last)) <= 8:
                break
            last = colour
            ctx.sleep(0.02)
        clicks, gone, began = 0, 0, ctx.clock.now()
        while ctx.clock.now() - began < REEL_S:
            gone = 0 if looks.catch_bar(g.grab(self.place(g, "fishing.catch_bar"))) else gone + 1
            if gone >= 3 and ctx.clock.now() - began >= 1.0:
                break                                   # over: another click could hit the result window
            bar = g.grab(self.place(g, "fishing.bar"))
            thin = max(3, round(THIN * bar.shape[1]))
            if colour is None or looks.zone_width(bar, colour) < thin:
                g.fast_click()
                clicks += 1
                ctx.sleep(0.15 if colour is None else 0.01)
            else:
                ctx.sleep(0.01)
        return clicks

    def close_result(self, g: Game) -> bool:
        """Shut the catch window once its X shows. If the window can't be read, its X is pressed all the same: left open, it
        outlives even a reset, and the game shows no Fishing window under it."""
        ctx = g.ctx
        ctx.step("Closing the catch")
        ctx.pause(0.2)
        g.point(*g.roi("fishing.result_close").centre)
        began, got = ctx.clock.now(), None
        while True:
            got, waited = self.state(g), ctx.clock.now() - began
            if got in ("catch", "failed") or waited > SEE_CATCH_S or (got is None and waited > X_SHOWS_S):
                break
            ctx.sleep(0.05)
        if got in ("fish", "line"):
            return False                                # nothing came up: the fish got away
        if got is None:
            log.debug("The catch window could not be read. Pressing its X anyway")
        self.shut_catch(g)
        return got != "failed"

    def shut_catch(self, g: Game) -> None:
        for _ in range(3):
            g.click("fishing.result_close", 0.3)
            if g.result() is None:
                return

    # ---------------------------------------------------------------- Flarg
    def shop_due(self, ctx) -> bool:
        c = ctx.cfg
        return bool(c.get("fishing.shop_enabled") and c.get("fishing.shop_items") and ctx.clock.now() >= self.shop_at
                    and ctx.services.ocr.available)

    def visit_flarg(self, g: Game) -> None:
        """His choices are showing. Sell, then buy, then leave."""
        ctx = g.ctx
        if not self.sell_now and not self.shop_due(ctx):
            return                                  # the way to the water only leads past him
        ctx.step("Selling at Flarg's shop" if self.sell_now else "Buying at Flarg's shop")
        g.click("dialogue.middle", 0.5)
        g.leave_talk()
        if not ctx.wait_for(lambda: looks.shop_open(g.grab("flarg.points")), 4):
            log.warning("Flarg's shop did not open")
            return
        try:
            if self.sell_now:
                self.sell(g)
            if self.shop_due(ctx):
                self.buy_list(g)
        finally:
            if not ctx.token.cancelled:
                self.leave_shop(g)

    def leave_shop(self, g: Game) -> None:
        for _ in range(3):
            if self.asked(g):
                g.click("flarg.confirm_close", 0.3)     # an open question keeps the shop's X from working
            g.click("flarg.close", 0.5)
            if g.ctx.wait_for(lambda: not looks.shop_open(g.grab("flarg.points")), 1):
                break
            log.warning("Flarg's shop is still open. Closing it again")
        g.leave_talk(skip=True)

    def sell(self, g: Game) -> None:
        """One Sell All for each kind of fish, until the first slot stays empty."""
        ctx = g.ctx
        g.click("flarg.sell_tab", 0.4)
        most = 100 if ctx.cfg.get("fishing.sell_all") else max(1, int(ctx.cfg.get("fishing.sell_amount")))
        sold = 0
        while sold < most and self.fish_left(g):
            if not self.sell_kind(g):
                log.warning("The game did not ask to confirm the sale, so selling stopped")
                break
            sold += 1
        self.sell_now, self.since_sale = False, 0
        log.info("Sold %d kinds of fish", sold)
        if sold:
            ctx.engine.bus.emit("count", name="Sells", n=1)

    @staticmethod
    def fish_left(g: Game) -> bool:
        """Pick the first slot. An empty bag draws no slot there, only flat dark. Looked at three times: a click can be lost."""
        for _ in range(3):
            g.click("flarg.sell_slot1", 0.25)
            if looks.fish_slot(g.grab("flarg.sell_slot1")):
                return True
            g.ctx.pause(0.2)
        return False

    @staticmethod
    def asked(g: Game) -> bool:
        """The green Sell button of the question "are you sure"."""
        return looks.share(g.grab("flarg.sell_confirm"), "green") >= 0.02

    def sell_kind(self, g: Game) -> bool:
        ctx = g.ctx
        for go in range(2):
            if go:
                g.click("flarg.sell_slot1", 0.25)
            g.click("flarg.sell_all", 0.2)
            if not ctx.wait_for(lambda: self.asked(g), SHOW_CONFIRM_S):
                continue
            for _ in range(3):
                g.click("flarg.sell_confirm", 0.3)
                if ctx.wait_for(lambda: not self.asked(g), 1):
                    return True
            g.click("flarg.confirm_close", 0.3)
        return False

    def buy_list(self, g: Game) -> None:
        ctx = g.ctx
        ctx.step("Buying at Flarg's shop")
        for item, amount in ctx.cfg.get("fishing.shop_items").items():
            try:
                self.buy(g, item, int(amount) if str(amount or "").isdigit() else None)
            except StepFailed as e:
                log.warning("%s: %s", item, e)
        self.shop_at = ctx.clock.now() + SHOP_EVERY_S

    def buy(self, g: Game, item: str, amount: int | None) -> bool:
        """Buy one item, checked by name before Purchase and by amount before Confirm."""
        ctx = g.ctx
        g.click("flarg.buy_tab", 0.5)
        roi, hit = g.roi("flarg.buy_grid"), None
        for step in range(5):
            hit = next((q for q in g.lines(roi) if closest(q.text, SHOP_ITEMS) == item), None)
            if hit:
                break
            g.scroll("flarg.buy_grid", -3)
        if hit is None:
            raise StepFailed("not on sale right now")
        g.click_at(roi.x + hit.x * roi.w, roi.y + hit.y * roi.h, 0.5)
        if closest(g.read("flarg.buy_name", 1), SHOP_ITEMS) != item:
            raise StepFailed("the shop did not show it as picked")
        g.click("flarg.purchase", 0.6)
        if not ctx.wait_for(lambda: has(g.read("flarg.confirm_title", 1), "confirm"), 2):
            raise StepFailed("sold out, or not enough fish points")
        try:
            if has(g.read("flarg.confirm_stock", 1), "sold out"):
                raise StepFailed("sold out")
            stock = re.search(r"/\s*([\d,]+)", g.read("flarg.confirm_stock", 2))
            most = int(stock.group(1).replace(",", "")) if stock else None
            want = amount if amount is not None else most
            if not want:
                raise StepFailed("the stock could not be read")
            want = min(want, most or want, 1000)
            if want != 1:
                g.click("flarg.confirm_amount", 0.2)
                g.type(str(want))
                g.tap("enter", 0.05, 0.4)
                if number(g.read("flarg.confirm_amount", 2)) != want:
                    raise StepFailed("the amount box did not take the number")
            g.click("flarg.confirm_buy", 0.8)
            ok = ctx.wait_for(lambda: not has(g.read("flarg.confirm_title", 1), "confirm"), 5)
        finally:
            if not ctx.token.cancelled and has(g.read("flarg.confirm_title", 1), "confirm"):
                g.click("flarg.confirm_close", 0.4)
        if not ok:
            raise StepFailed("the shop did not accept the purchase")
        log.info("Bought %d x %s", want, item)
        ctx.engine.bus.emit("count", name=item, n=want)
        return True

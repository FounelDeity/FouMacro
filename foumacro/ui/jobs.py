"""Every task in plain words: where it lives in the window, what it does, what it needs, and its settings."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QCompleter, QFileDialog, QHBoxLayout, QLineEdit, QMessageBox, QVBoxLayout

from ..alerts.biomes import SHOWN, hexcolour, pretty
from ..routines.ahk import BadScript, parse
from ..routines.crafting import CRAFTABLE
from ..routines.fishing import SHOP_ITEMS
from ..routines.items import DRIVES, POTIONS, TOOLS
from ..routines.merchant import ITEMS, NAMES
from ..routines.places import BOOST, FISCHL_ITEMS, QUEST_KINDS
from ..routines.upkeep import AURAS, odds
from .widgets import Amounts, Bound, Chips, Combo, KeyButton, Lines, Section, ago, button, clear, label

BIOMES = [(b, pretty(b)) for b in SHOWN if b != "NORMAL"]


@dataclass(frozen=True)
class Job:
    key: str
    title: str
    what: str                           # what it does, in one or two sentences
    build: Callable                     # (Panel) -> list of sections
    switch: str = ""
    needs: tuple[str, ...] = ()         # what the player must have
    tip: str = ""
    routine: str = ""                   # the engine's key for it
    job: bool = True                    # False if it only watches
    part: bool = False                  # belongs to the job before it, so it is not counted as one

    @property
    def route(self) -> str:
        return f"farm/{self.key}"


class Panel:
    """What a builder gets to work with."""

    def __init__(self, app, mute=lambda on: None):
        self.app, self.cfg, self.b, self.mute = app, app.cfg, Bound(app.cfg), mute


# ------------------------------------------------------------------------------------------------ builders
def _afk(p):
    s = Section()
    s.row("Jump every", "Roblox disconnects you after 20 minutes without moving", p.b.number("anti_afk.every_min", 1, 18, "min"),
          tip="Every 5 minutes is plenty. If another task is already moving you around, the jump is skipped.")
    return [s]


def _roll(p):
    s = Section()
    s.row("Check the button every", "", p.b.number("auto_roll.every_min", 1, 60, "min"),
          tip="This is only a quick look. As long as Auto Roll is on, nothing gets clicked.")
    return [s]


def _fishing(p):
    b = p.b
    main = Section("Your character")
    main.row("I own the VIP pass", "VIP makes you walk faster, so the route is timed differently", b.switch("fishing.vip"),
             tip="If you keep ending up in the wrong spot, check this first. VIP+ on its own doesn't count.")
    main.row("Low-FPS / potato PC route",
             "For PCs running at 10-20 FPS: wider walk margins, extra ledge hop, and searches around Flarg & the water",
             b.switch("fishing.low_fps"))
    sell = Section("When to sell", "With both of the first two off, your fish are never sold.")
    sell.row("Sell when the bag is full", "Recommended", b.switch("fishing.full_bag_check"),
             tip="The game tells you when your bag is full. FouMacro sees that message and heads over to Flarg.")
    sell.row("Sell after a number of fish", "Goes to sell after this many, full or not. 0 means only when the bag is full",
             b.number("fishing.sell_every", 0, 1000, "fish", 104))
    sell.row("Sell everything", "Turn this off to sell only the first few kinds in the list", b.number("fishing.sell_amount", 1, 100, "kinds", 104),
             b.switch("fishing.sell_all"))
    return [main, sell]


def _flarg(p):
    cfg = p.cfg
    s = Section("Shopping list", "Bought in this order, for as long as your points last.")
    items = Amounts(SHOP_ITEMS, cfg.get("fishing.shop_items"), "Your list is empty. Pick something above and press Add.")
    items.changed.connect(lambda v: cfg.set("fishing.shop_items", v))
    s.add(items)
    return [s]


def _walks(p):
    cfg = p.cfg
    s = Section()
    rows = {}

    def show():
        for key, (row, off, hint) in rows.items():
            mine = cfg.get("fishing.routes").get(key)
            row.say(f"Using your own: {mine['name']}, {mine['events'][-1][0]:.1f} s" if mine else hint)
            off.setVisible(bool(mine))

    def load(key):
        path, _ = QFileDialog.getOpenFileName(s, "Import a route", "", "AutoHotkey script (*.ahk)")
        if not path:
            return
        try:
            got = parse(Path(path).read_text(encoding="utf-8", errors="replace"))
        except (OSError, BadScript) as e:
            QMessageBox.warning(s, "That route could not be imported", str(e))
            return
        cfg.set("fishing.routes", {**cfg.get("fishing.routes"), key: {"name": Path(path).name, **got}})
        show()

    def drop(key):
        cfg.set("fishing.routes", {k: v for k, v in cfg.get("fishing.routes").items() if k != key})
        show()
    for key, title in (("fishing_spot", "From spawn to the water"), ("flarg", "From spawn to Flarg")):
        hint = "Using the built-in route"
        off = button("Use built-in", lambda k=key: drop(k), "quiet")
        rows[key] = (s.row(title, hint, off, button("Import .ahk file", lambda k=key: load(k)), tip=(
            "Only the key presses and pauses are read from the file. The script itself is never run."
            + (" Anything after a line that says ; SELL is used as the way from Flarg to the water." if key == "flarg" else ""))), off, hint)
    show()
    return [s]


def _sc_br(p):
    b, app = p.b, p.app
    s = Section("How often", "These times are kept on your PC. Stopping, starting or rejoining never makes one go early.")
    for tool, (switch, every, least) in TOOLS.items():
        s.row(tool, f"At most once every {least} minutes, because that is the game's own limit", b.number(every, least, 240, "min"), b.switch(switch, tool),
              tip="It counts as used when the biome changes, or when it rolls the same biome again. If nothing happened at all, FouMacro tries again after 5 minutes, then 10, then 20.")
    times = Section("Next use")
    rows = Lines()
    times.add(rows, 4)
    times.add(_left(button("Forget the waits", lambda: (app.cooldowns.clear(), show()), "quiet")), 8)

    def show():
        rows.show_rows([(t, *timer_text(app, t)) for t in TOOLS])
    times.refresh = show
    show()
    return [s, times, _hold(p), _only(p)]


def _left(w):
    line = QHBoxLayout()
    line.addWidget(w)
    line.addStretch(1)
    return line


def timer_text(app, tool: str) -> tuple[str, str]:
    """When an item may be used again, and how the last time went: (words, pill)."""
    m = app.cooldowns
    left, r = m.remaining(tool), m.record(tool)
    if left <= 0:
        return ("Ready", "*good")
    word = {"used": "Used", "unproven": "No effect", "refused": "Recharging", "missing": "None left", "pressed": "Not sure"}.get(r.outcome, "Waiting")
    return f"{word}, again in {ago(left)}", "*on" if r.outcome in ("used", "refused", "") else "*warn"


def _hold(p):
    hold = Section("Biomes to keep", "Nothing is used while one of these is active, so you never roll away a biome you were hoping for.")
    hold.add(p.b.chips("items.hold_biomes", BIOMES, hexcolour), 8)
    return hold


def _only(p):
    only = Section("Only during these", "Leave this empty to use them in every other biome. Pick Normal to only ever change that one.")
    only.add(p.b.chips("items.only_biomes", [("NORMAL", "Normal"), *BIOMES], hexcolour), 8)
    return only


def _selector(p):
    s = Section()
    s.row("Biome to start", "", p.b.combo("items.selector_biome", [(k, pretty(k)) for k in DRIVES], 170),
          tip="Every biome needs its own Drive. Starfall, for example, needs a Radiant Star Drive.")
    return [s, _hold(p)]


def _potions(p):
    cfg = p.cfg
    s = Section("Your potion plan", "Pick a biome, then the potions you want to drink in it.")
    pick = Combo(BIOMES)
    pick.setMinimumWidth(200)
    listed = QVBoxLayout()
    listed.setSpacing(4)

    def draw():
        clear(listed)
        pops = cfg.get("items.pop")
        if not pops:
            listed.addWidget(label("No plan yet. Start by adding a biome.", "dim"))
        for biome, potions in pops.items():
            head = QHBoxLayout()
            head.addWidget(label(pretty(biome), size=11.5, bold=True))
            head.addStretch(1)
            head.addWidget(button("Remove biome", lambda n=biome: drop(n), "quiet"))
            listed.addLayout(head)
            a = Amounts(POTIONS, potions, "No potions for this biome yet.", allow_all=False, most=300)
            a.changed.connect(lambda v, n=biome: cfg.set("items.pop", {**cfg.get("items.pop"), n: v}))
            listed.addWidget(a)

    def add():
        pops = cfg.get("items.pop")
        pops.setdefault(pick.currentData(), {})
        cfg.set("items.pop", pops)
        draw()

    def drop(biome):
        cfg.set("items.pop", {k: v for k, v in cfg.get("items.pop").items() if k != biome})
        draw()
    line = QHBoxLayout()
    line.addWidget(pick)
    line.addWidget(button("Add biome", add))
    line.addStretch(1)
    s.add(line, 8)
    s.add(listed, 12)
    draw()
    return [s]


def _merchants(p):
    b, cfg = p.b, p.cfg
    buy = Section("Going shopping")
    buy.row("Go there and buy for me", "When this is off, you only get told that a merchant is here", b.switch("merchant.collect_enabled"),
            tip="Every trip uses up one Merchant Teleporter from your inventory.")
    who = Chips(NAMES, cfg.get("merchant.teleport_to"))
    who.changed.connect(lambda v: cfg.set("merchant.teleport_to", v))
    line = QHBoxLayout()
    line.setSpacing(16)
    line.addWidget(label("Visit"))
    line.addWidget(who, 1)
    buy.add(line, 8)
    out = [buy]
    for name in NAMES:
        s = Section(f"Buy from {name}")
        a = Amounts(ITEMS[name], cfg.get("merchant.buy").get(name, {}), f"Nothing on the list, so {name} won't be visited.")
        a.changed.connect(lambda v, n=name: cfg.set("merchant.buy", {**cfg.get("merchant.buy"), n: v}))
        s.add(a)
        out.append(s)
    see = Section("How a merchant is spotted")
    see.row("Watch the chat", "Keep the game's chat window open", b.switch("merchant.from_chat"),
            tip="Works while Roblox is in front. If your chat is very busy, turning this off saves the most processor time.")
    see.row("Watch Roblox load the merchant", "Works in the background, once per merchant each time Roblox is opened",
            b.switch("merchant.from_cache"), tip="FouMacro only looks at when Roblox last loaded a merchant. It doesn't change any Roblox files.")
    return [*out, see]


def _crafting(p):
    b = p.b
    which = Section("What to craft", "Pick as many as you like. They take turns.")
    which.add(b.chips("crafting.items", CRAFTABLE), 8)
    s = Section("Taking turns")
    s.row("Always start with Heavenly Potion", "", b.switch("crafting.heavenly_enabled"))
    s.row("Time for each item", "After this, the next item gets its turn", b.number("crafting.turn_min", 5, 1440, "min", 104),
          tip="An hour is a good start. The cauldron keeps adding ingredients during that time.")
    return [which, s]


def _keep_aura(p):
    cfg = p.cfg
    s = Section()
    name = QLineEdit(cfg.get("aura.keep"))
    name.setPlaceholderText("Start typing its name")
    name.setFixedWidth(240)
    done = QCompleter(sorted(AURAS), name)
    done.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
    done.setFilterMode(Qt.MatchFlag.MatchContains)
    name.setCompleter(done)
    row = s.row("Aura to wear", "", name, tip="Choose it from the list that opens while you type. That way the spelling is always right.")

    def keep():
        cfg.set("aura.keep", name.text().strip())
        n = odds(name.text())
        row.say("" if not name.text().strip() else f"1 in {n:,}" if n else "There is no aura with that name. Is it spelled right?",
                "dim" if n else "warn")
    name.editingFinished.connect(keep)
    done.activated.connect(lambda *_: keep())
    keep()
    return [s]


def _clips(p):
    b, cfg = p.b, p.cfg
    s = Section()
    s.row("Record rolls of 1 in", "This rare or rarer", b.number("aura.clip_min", 1, 2_000_000_000, "", 140))
    key = KeyButton(cfg.get("aura.clip_keys"), combos=True)
    key.picked.connect(lambda k: cfg.set("aura.clip_keys", k))
    key.listening.connect(p.mute)
    s.row("Your recorder's shortcut", "Click the button, then press the keys", key,
          tip="Windows has a recorder built in: turn on 'Record what happened' in the Xbox Game Bar, and use Win+Alt+G here.")
    s.row("Wait before recording", "So the whole cutscene ends up in the video", b.number("aura.clip_delay_s", 0, 60, "s"))
    return [s]


def _eden(p):
    s = Section()
    s.row("Walk there and accept the contract", "When this is off, you only get told that Eden is here", p.b.switch("eden.walk"),
          tip="Keep a Portable Crack in your inventory. If the first try fails, the second one needs it.")
    return [s]


def _chalice(p):
    s = Section("Offer during", "Each biome needs its own item in your inventory.")
    s.add(p.b.chips("chalice.biomes", [(k, pretty(k)) for k in BOOST], hexcolour), 8)
    return [s]


def _memory(p):
    return []


def _quests(p):
    b = p.b
    s = Section("Quests to accept", "All of these get done by themselves while other tasks run.")
    s.add(b.chips("quests.kinds", list(QUEST_KINDS.items())), 8)
    more = Section()
    more.row("Throw away the other quests", "When this is off, they stay on the board for you", b.switch("quests.dismiss"),
             tip="This makes room for new quests, but a quest you throw away is gone for good.")
    return [s, more]


def _fischl(p):
    b = p.b
    s = Section("Which cards are yours")
    s.row("I own VIP", "Unlocks one more card", b.switch("fischl.vip"),
          tip="Leave this off if you don't own it. A locked card asks for Robux, and FouMacro never clicks on those.")
    s.row("I own VIP+", "Unlocks two more cards", b.switch("fischl.vip_plus"), tip="Leave this off if you don't own it.")
    skip = Section("Skip these", "Everything you don't pick here is bought with Coins.")
    skip.add(b.chips("fischl.skip", FISCHL_ITEMS), 8)
    return [s, skip]


# ------------------------------------------------------------------------------------------------ the list
READER = "The text reader, which is part of FouMacro"
JOBS = [
    Job("afk", "Stay in the game", "Jumps now and then, so Roblox doesn't disconnect you for standing still.", _afk,
        "anti_afk.enabled", tip="Just leave this on. It takes a second every few minutes.", routine="anti_afk"),
    Job("fishing", "Fishing", "Walks to the water, catches fish and sells them to Flarg when your bag is full. "
        "Then it goes back for more.", _fishing, "fishing.enabled", ("Roblox in front of your other windows",),
        "Fishing fills the time between other tasks. When something else is due, it happens between two fish.", "fishing"),
    Job("flarg", "Flarg's shop", "Spends your fish points at Flarg every time the shop restocks.", _flarg,
        "fishing.shop_enabled", ("Fishing turned on", "Fish points", READER), "Set an amount to 'all' to buy as many as your points allow.", part=True),
    Job("walks", "Walking routes", "The built-in routes suit most people. If yours keeps missing, you can use one you recorded.",
        _walks, tip="Check the VIP setting under Fishing before you change anything here. It's nearly always that.", part=True),
    Job("sc_br", "Change the biome", "Uses the Strange Controller and the Biome Randomizer every time they are ready. The Controller goes first.", _sc_br,
        "items.sc_br_enabled", ("Strange Controllers and Biome Randomizers", READER),
        "The more often the biome changes, the more chances you get at a rare one.", "sc_br"),
    Job("selector", "Pick a biome", "Uses your Biome Selector once an hour to start the biome you want.", _selector,
        "items.selector_enabled", ("A Biome Selector, and the Drive for that biome", READER), "", "selector"),
    Job("potions", "Potions for a biome", "Drinks the potions you chose the moment a biome on your list starts.", _potions,
        "items.pop_enabled", ("The potions, in your inventory", READER),
        "A biome doesn't wait, so this one interrupts whatever is going on. The other task picks up again afterwards.", "pop"),
    Job("chalice", "Chalice boost", "When a biome you picked starts, it walks to the Grail and offers the item for extra luck.",
        _chalice, "chalice.enabled", ("The item for that biome, such as an Icicle for Snowy",),
        "The walk takes about a minute. Every new biome within the same hour adds to the boost.", "chalice"),
    Job("roll", "Keep rolling", "Keeps an eye on the Auto Roll button and turns it back on if it went off.", _roll,
        "auto_roll.enabled", (READER,),
        "It only clicks when the button clearly says OFF, so it can't turn rolling off by accident.", "auto_roll"),
    Job("aura", "Keep my aura on", "Puts your favourite aura back on after a new roll replaced it.", _keep_aura,
        "aura.keep_enabled", ("The aura, in your Aura Storage", READER), "It waits about a minute and a half first, in case you roll again.", "aura"),
    Job("clips", "Record rare rolls", "Presses your recorder's shortcut after a rare roll, so you have it on video.", _clips,
        "aura.clip_enabled", ("A recorder that can save the last minute",), "You get rare rolls on Discord even when this is off.", job=False),
    Job("merchants", "Merchants", "Tells you when Mari, Jester or Rin shows up. It can also go there and buy what's on your list.", _merchants,
        "merchant.enabled", ("Merchant Teleporters, if it should buy for you", READER),
        "Merchants leave after about three minutes, so a visit goes ahead of other tasks.", "merchant", job=False),
    Job("crafting", "Crafting", "Walks to Stella's cauldron, adds the ingredients you have, and crafts the potion.", _crafting,
        "crafting.enabled", ("Ingredients in your inventory", READER),
        "Missing something? The cauldron keeps adding it as you find it, and the next visit tries again.", "crafting"),
    Job("fischl", "Fischl's daily shop", "Visits Fischl once a day and buys his cards with Coins.", _fischl, "fischl.enabled",
        ("Coins", READER), "", "fischl"),
    Job("quests", "Quest Board", "Visits the board once an hour, collects finished quests and accepts new ones.", _quests, "quests.enabled",
        (READER,), "Deliveries and hunting players are left out. You can still do those yourself.", "quests"),
    Job("memory", "Memory Match", "Plays a round at the Memory Match stand every 12 hours.", _memory, "memory.enabled", (READER,),
        "It remembers every card it has seen. If the stand isn't ready, it reads the timer and comes back later.", "memory"),
    Job("eden", "Look for Eden", "Watches the screen for Eden and tells you right away. It can also walk there.", _eden, "eden.enabled",
        ("Roblox in front of your other windows", "Fishing turned off"), "Eden and fishing can't run together, because they need you in different places.", "eden"),
]
BY_KEY = {j.key: j for j in JOBS}
BY_ROUTINE = {j.routine: j for j in JOBS if j.routine}

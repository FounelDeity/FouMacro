"""The window: six places on the left, one calm line on top with what is happening and the buttons that make sense right now,
and the page under it."""
from __future__ import annotations

import sys

from PySide6.QtCore import QEvent, QObject, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QMainWindow, QPushButton, QSizePolicy, QStackedWidget, QVBoxLayout, QWidget

from ..alerts.biomes import hexcolour, pretty
from ..core import performance
from ..core.profiler import span
from ..core.state import State
from . import theme
from .news import News
from .pages.credits import Credits
from .pages.discord import Discord
from .pages.farm import Farm
from .pages.health import Health
from .pages.home import Home
from .pages.hub import Hub, Tab
from .pages.log import Log
from .pages.options import General, Keys, Performance, Share
from .pages.reports import Hour
from .pages.screen import Screen
from .pages.server import Server
from .pages.stats import Stats
from .pair_dialog import PairDialog
from .search import Search
from .status import headline
from .widgets import Switch, button, dot_icon, label
from .wizard import Wizard

PLACES = {      # name in the menu of each place
    "overview": "Home",
    "farm": "Tasks",
    "reports": "Reports",
    "profiles": "Settings",
    "diagnostics": "Troubleshooting",
    "credits": "Credits",
}
RAIL_WIDTH = 204
STRIP_HEIGHT = 76
QUIET_MS = 1500             # between two updates while another window is in front

RUN = {     # the buttons, in the order they stand: title, what it calls, tip
    "kill": ("Terminate", "terminate", "Ends the run: lets go of every key and clears the list of what was next."),
    "start": ("Start", "start", "Starts every task you turned on, from the beginning."),
    "stop": ("Stop", "stop", "Stops at once and lets go of all keys, so you can use your PC. Continue picks up from here."),
    "resume": ("Continue", "resume", "Carries on. The task that was busy starts again from its beginning."),
}


class Bridge(QObject):
    """Engine events come from other threads; a queued signal brings them to the window's own."""

    event = Signal(str, object)


class OneLine(QLabel):
    """Text that ends in dots when there is no room, and shows all of it when pointed at."""

    def __init__(self, role: str = "", size: float = theme.BODY, bold: bool = False):
        super().__init__()
        self.setProperty("role", role)
        self.setFont(theme.ui_font(size, theme.QFont.Weight.DemiBold if bold else theme.QFont.Weight.Normal))
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.whole = ""

    def show_text(self, text: str) -> None:
        if text != self.whole:
            self.whole = text
            self._fit()

    def _fit(self) -> None:
        short = self.fontMetrics().elidedText(self.whole, Qt.TextElideMode.ElideRight, max(20, self.width()))
        self.setText(short)
        self.setToolTip(self.whole if short != self.whole else "")

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        self._fit()


class MainWindow(QMainWindow):
    def __init__(self, app):
        super().__init__()
        self.app = app
        app.reload_ui = self.rebuild
        self.news = News(app)
        self.setWindowTitle("FouMacro")
        self.setWindowIcon(theme.app_icon())
        self.resize(1180, 780)
        self.setMinimumSize(980, 600)
        body = QWidget()
        body.setObjectName("body")
        self.setCentralWidget(body)
        body.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        body.setFocus()                         # else the first line of the menu starts out with a ring around it
        whole = QHBoxLayout(body)
        whole.setContentsMargins(0, 0, 0, 0)
        whole.setSpacing(0)
        whole.addWidget(self._rail())
        box = QVBoxLayout()
        box.setSpacing(0)
        whole.addLayout(box, 1)
        box.addWidget(self._strip())
        self.stack = QStackedWidget()
        box.addWidget(self.stack, 1)
        self.pages: dict[str, QWidget] = {}
        self._build()

        self.bridge = Bridge()
        self.bridge.event.connect(self._event, Qt.ConnectionType.QueuedConnection)
        for kind in ("state", "run", "reconnect"):
            app.bus.on(kind, lambda k, d: self.bridge.event.emit(k, d))
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(self._beat())
        for i, key in enumerate(PLACES, 1):
            QShortcut(QKeySequence(f"Ctrl+{i}"), self, lambda k=key: self.go(k))
        QShortcut(QKeySequence("Ctrl+K"), self, lambda: (self.search.setFocus(), self.search.selectAll()))
        self.refresh()

    # ---------------------------------------------------------------- frame
    def _rail(self) -> QWidget:
        side = QWidget()
        side.setObjectName("menu")
        side.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        side.setFixedWidth(RAIL_WIDTH)
        box = QVBoxLayout(side)
        box.setContentsMargins(12, 20, 12, 14)
        box.setSpacing(3)
        brand = QHBoxLayout()
        brand.setContentsMargins(8, 0, 0, 14)
        brand.setSpacing(10)
        mark = QLabel()
        mark.setPixmap(theme.app_icon(24).pixmap(24, 24))
        brand.addWidget(mark)
        brand.addWidget(label("FouMacro", size=theme.HEAD, bold=True), 1)
        box.addLayout(brand)
        self.search = Search(self)
        box.addWidget(self.search)
        box.addSpacing(10)
        self.nav: dict[str, QPushButton] = {}
        for i, (key, title) in enumerate(PLACES.items(), 1):
            b = button(f"  {title}", lambda k=key: self.go(k), "rail", f"Ctrl+{i}")
            b.setCheckable(True)
            b.setIcon(theme.icon(key))
            b.setIconSize(QSize(18, 18))
            b.setAccessibleName(title)
            self.nav[key] = b
            box.addWidget(b)
        box.addStretch(1)
        pair_btn = button("  Pair phone", self._open_pair, "rail",
                          "Connect FouMacro mini on your phone by scanning a QR code to view your biome, time, weather history, and settings")
        pair_btn.setIcon(theme.icon("phone"))
        pair_btn.setIconSize(QSize(18, 18))
        pair_btn.setAccessibleName("Pair phone")
        box.addWidget(pair_btn)
        eco = QHBoxLayout()
        eco.setContentsMargins(10, 0, 2, 0)
        self.eco = Switch(performance.eco(self.app.cfg), "Eco mode")
        self.eco.toggled.connect(self._eco)
        words = label("Eco mode")
        for w in (words, self.eco):
            w.setToolTip("For laptops and older PCs. Looks at the game less often and uses fewer processor cores.\nFishing stays just as quick.")
        eco.addWidget(words, 1)
        eco.addWidget(self.eco)
        box.addLayout(eco)
        self.usage = button("", lambda: self.go("diagnostics/performance"), "quiet", "What FouMacro uses of your PC right now. Click for the details")
        self.usage.setAccessibleName("What FouMacro uses of your PC")
        box.addWidget(self.usage, 0, Qt.AlignmentFlag.AlignLeft)
        return side

    def _open_pair(self) -> None:
        PairDialog(self.app, self).exec()

    def _eco(self, on: bool) -> None:
        self.app.cfg.set("performance.mode", "light" if on else "balanced")
        self.pace()

    def _beat(self) -> int:
        """Milliseconds between two updates of the window."""
        fast = round(1000 * performance.mode(self.app.cfg).ui_s)
        return fast if self.isActiveWindow() else max(QUIET_MS, 2 * fast)

    def _strip(self) -> QWidget:
        self.strip = QWidget()
        self.strip.setObjectName("strip")
        self.strip.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.strip.setFixedHeight(STRIP_HEIGHT)
        row = QHBoxLayout(self.strip)
        row.setContentsMargins(32, 0, 24, 0)
        row.setSpacing(8)
        words = QVBoxLayout()
        words.setSpacing(1)
        words.addStretch(1)
        self.head = OneLine(size=theme.HERO, bold=True)
        self.detail = OneLine("dim")
        words.addWidget(self.head)
        words.addWidget(self.detail)
        words.addStretch(1)
        row.addLayout(words, 1)
        row.addSpacing(12)
        self.dot = QLabel()
        self.biome = label("")
        for w in (self.dot, self.biome):
            w.setToolTip("The biome you're in right now")
            row.addWidget(w)
        row.addSpacing(12)
        self._dotted = None
        self.run_buttons = {}
        for name, (title, press, tip) in RUN.items():
            b = button("", lambda press=press: self._press(press), "run", tip)
            b.setMinimumWidth(112)
            self.run_buttons[name] = b
            row.addWidget(b)
        return self.strip

    def _build(self) -> None:
        app, go = self.app, self.go
        mute = lambda on: setattr(app.hotkeys, "muted", on)
        self.pages = {
            "overview": Home(app, go, self.news),
            "farm": Farm(app, go, mute),
            "reports": Hub(app.cfg, "reports", [
                Tab("hour", "Hourly report", lambda: Hour(app, go), "alerts.events.report"), Tab("stats", "Stats", lambda: Stats(app)),
                Tab("discord", "Discord messages", lambda: Discord(app, go), "alerts.enabled")], go),
            "profiles": Hub(app.cfg, "profiles", [
                Tab("general", "General", lambda: General(app, self.setup)), Tab("server", "Private server", lambda: Server(app, go)),
                Tab("keys", "Keys", lambda: Keys(app, mute)), Tab("setups", "Profiles", lambda: Share(app))], go),
            "diagnostics": Hub(app.cfg, "diagnostics", [
                Tab("health", "Health check", lambda: Health(app, go)), Tab("performance", "Performance", lambda: Performance(app)),
                Tab("screen", "Screen", lambda: Screen(app, go)), Tab("log", "Log", lambda: Log(app))], go),
            "credits": Credits(app),
        }
        for p in self.pages.values():
            self.stack.addWidget(p)
        self.search.forget()
        self.go("overview")

    def every_page(self):
        """(route, page, where it is in words) of everything there is. Makes what wasn't opened yet."""
        for name, page in self.pages.items():
            place = PLACES[name]
            for key, tab in getattr(page, "tabs", {"": None}).items():
                yield (f"{name}/{key}", page.make(key), f"{place}, {tab.title}") if key else (name, page, place)

    def rebuild(self) -> None:
        """After a saved setup or an import changed many settings at once."""
        here = self.route
        for p in self.pages.values():
            self.stack.removeWidget(p)
            p.deleteLater()
        self._build()
        self.go(here)

    def go(self, route: str) -> None:
        """Open a page, or one of its tabs: 'reports' or 'reports/discord'."""
        name, _, tab = route.partition("/")
        page = self.pages[name]
        self.route = f"{name}/{page.open(tab)}" if hasattr(page, "tabs") else name
        self.stack.setCurrentWidget(page)
        for k, b in self.nav.items():
            b.setChecked(k == name)
        self.refresh()

    @property
    def shown(self) -> QWidget:
        """The page or tab that is open."""
        page = self.pages[self.route.partition("/")[0]]
        return page.page if hasattr(page, "tabs") else page

    # ---------------------------------------------------------------- run controls
    def _press(self, name: str) -> None:
        getattr(self.app, name)()
        self.refresh()

    def refresh(self) -> None:
        with span("Drawing the window"):
            self._refresh()

    def _refresh(self) -> None:
        e, keys = self.app.engine, self.app.cfg.get("hotkeys")
        title, detail = headline(self.app)
        if self.app.cfg.get("input.dry_run"):
            detail = f"Practice mode, no keys are pressed. {detail}"
        self.head.show_text(title)
        self.detail.show_text(detail)
        if e.world.biome != self._dotted:
            self._dotted = e.world.biome
            self.biome.setText(pretty(self._dotted) if self._dotted else "")
            self.dot.setPixmap(dot_icon(hexcolour(self._dotted)).pixmap(10, 10) if self._dotted else theme.QPixmap())
        halted, on = e.state is State.PAUSED, e.machine.active
        can = {"start": not on and e.state is not State.STOPPING, "stop": on and not halted, "resume": halted, "kill": on}
        for name, b in self.run_buttons.items():
            b.setText(f"{RUN[name][0]}   {keys[name]}")
            if b.isHidden() == can[name]:
                b.setVisible(can[name])
            first = name != "kill"
            if b.property("next") != first:         # restyling is the dear part, so only when it changed
                b.setProperty("next", first)
                b.style().unpolish(b)
                b.style().polish(b)
        self.usage.setText(self.app.usage.look().text)
        eco = performance.eco(self.app.cfg)
        if self.eco.isChecked() != eco:
            self.eco.blockSignals(True)
            self.eco.setChecked(eco)
            self.eco.blockSignals(False)
            self.eco.update()
        page = self.stack.currentWidget()
        if hasattr(page, "refresh"):
            page.refresh()

    def _event(self, kind: str, data: dict) -> None:
        for p in self.pages.values():
            if hasattr(p, "on_event"):
                p.on_event(kind, data)
        if not self.isMinimized():
            self.refresh()

    # ---------------------------------------------------------------- setup, and staying out of the way
    def setup(self) -> None:
        w = Wizard(self.app, self)
        w.exec()
        self.rebuild()
        self.raise_()                           # Windows hands the front to another program when the guide closes
        self.activateWindow()
        if w.go_screen:
            self.go("diagnostics/screen")

    def changeEvent(self, e) -> None:
        """Minimised, nothing is drawn or looked up. Behind another window, only now and then."""
        super().changeEvent(e)
        if e.type() in (QEvent.Type.WindowStateChange, QEvent.Type.ActivationChange) and hasattr(self, "timer"):
            self.pace()

    def pace(self) -> None:
        if self.isMinimized():
            if self.timer.isActive():
                self.timer.stop()
                performance.give_back()
        else:
            self.timer.start(self._beat())
            self.refresh()

    def closeEvent(self, e) -> None:
        self.timer.stop()
        self.app.close()
        e.accept()


def make_qt() -> QApplication:
    qt = QApplication.instance() or QApplication(sys.argv[:1])
    qt.setStyle("Fusion")
    qt.setApplicationName("FouMacro")
    qt.setFont(theme.ui_font())
    qt.setStyleSheet(theme.SHEET)
    return qt


def run(app) -> int:
    qt = make_qt()
    w = MainWindow(app)
    w.show()
    app.open()
    if not app.cfg.get("setup_done"):
        QTimer.singleShot(200, w.setup)
    code = qt.exec()
    app.close()
    return code

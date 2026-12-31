"""Colours, type and the style sheet. One flat surface, thin lines, and a single accent: the light blue of Founel's slime. It
always means "on" or "press this". Nothing is shaded, blurred or framed twice, which also makes it cheap to draw."""
from __future__ import annotations

import functools
import sys

from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

from ..vision.roi import DATA

GROUND, PANEL, RAISED, FIELD, LINE = "#181b22", "#1f232c", "#2b303c", "#12141a", "#303642"
EDGE = "#3d4452"
TEXT, DIM, FAINT = "#eceef3", "#b0b7c5", "#8a92a3"
ACCENT, ACCENT_LIGHT, INK = "#8fc9e6", "#b4def2", "#10202b"      # INK is what is written on the accent
GOOD, WARN, BAD = "#84d3a4", "#efb866", "#f28f85"

# The type scale, in points. Weight and space set things apart, never capitals or colour
HERO, TITLE, HEAD, BODY, SMALL = 17, 16, 12, 10.5, 9.75

CJK = ["Yu Gothic UI", "Meiryo", "Microsoft YaHei UI"] if sys.platform == "win32" else []


@functools.cache
def _family() -> str:
    """Atkinson Hyperlegible Next, drawn so that letters can't be mistaken for each other. Comes with the app."""
    name = ""
    for f in sorted((DATA / "fonts").glob("*.ttf")):
        got = QFontDatabase.applicationFontFamilies(QFontDatabase.addApplicationFont(str(f)))
        name = got[0] if got else name
    return name or QFont().defaultFamily()


def ui_font(size: float = BODY, weight=QFont.Weight.Normal) -> QFont:
    f = QFont()
    f.setFamilies([_family(), *CJK])        # named, or Windows searches every font for the Japanese concert names
    f.setPointSizeF(size)
    f.setWeight(weight)
    return f


SHEET = f"""
* {{ color: {TEXT}; }}
QMainWindow, QDialog, #body, #page {{ background: {GROUND}; }}
#menu {{ background: {FIELD}; }}
#strip {{ background: {GROUND}; border-bottom: 1px solid {LINE}; }}
#tasks {{ background: {GROUND}; border-right: 1px solid {LINE}; }}
#card {{ background: transparent; }}
#card[found="true"], #row[found="true"] {{ background: #26394a; border-radius: 6px; }}
#results {{ background: {RAISED}; border: 1px solid {EDGE}; border-radius: 8px; }}
#menurow {{ border-radius: 6px; }}
#menurow:hover {{ background: {PANEL}; }}
#menurow[open="true"] {{ background: {RAISED}; }}
#subnav {{ background: {GROUND}; border-bottom: 1px solid {LINE}; }}
#aside {{ background: transparent; border-left: 1px solid {LINE}; }}
#note {{ background: {PANEL}; border-radius: 6px; }}
QScrollArea {{ background: transparent; border: 0; }}
QScrollArea > QWidget > QWidget {{ background: transparent; }}
QToolTip {{ background: {RAISED}; color: {TEXT}; border: 1px solid {EDGE}; padding: 8px 10px; }}
QLabel[role="dim"] {{ color: {DIM}; }}
QLabel[role="faint"] {{ color: {FAINT}; }}
QLabel[role="good"] {{ color: {GOOD}; }}
QLabel[role="warn"] {{ color: {WARN}; }}
QLabel[role="bad"] {{ color: {BAD}; }}
QLabel[role="accent"] {{ color: {ACCENT}; }}

QPushButton {{ outline: 0; background: {RAISED}; border: 1px solid {RAISED}; border-radius: 6px; padding: 7px 14px; }}
QPushButton:hover {{ background: #363c4a; border-color: #363c4a; }}
QPushButton:pressed {{ background: {PANEL}; }}
QPushButton:disabled {{ color: {FAINT}; background: {PANEL}; border-color: {PANEL}; }}
QPushButton:focus {{ border: 1px solid {ACCENT}; }}
QPushButton[role="main"], QPushButton[role="run"][next="true"] {{ background: {ACCENT}; color: {INK}; border-color: {ACCENT}; font-weight: 600; }}
QPushButton[role="main"]:hover, QPushButton[role="run"][next="true"]:hover {{ background: {ACCENT_LIGHT}; border-color: {ACCENT_LIGHT}; }}
QPushButton[role="main"]:focus, QPushButton[role="run"][next="true"]:focus {{ border: 1px solid #ffffff; }}
QPushButton[role="main"] {{ padding: 8px 20px; }}
QPushButton[role="run"] {{ padding: 9px 18px; font-size: 11pt; }}
QPushButton[role="quiet"] {{ background: transparent; border: 1px solid transparent; color: {DIM}; padding: 6px 9px; }}
QPushButton[role="quiet"]:hover {{ color: {TEXT}; background: {RAISED}; }}
QPushButton[role="quiet"]:disabled {{ color: #5b6271; }}
QPushButton[role="quiet"]:focus {{ border: 1px solid {ACCENT}; }}
QPushButton[role="link"] {{ background: transparent; border: 0; color: {ACCENT}; padding: 3px 0; text-align: left; }}
QPushButton[role="link"]:hover, QPushButton[role="link"]:focus {{ color: {ACCENT_LIGHT}; text-decoration: underline; }}
QPushButton[role="about"] {{ background: transparent; border: 1px solid {EDGE}; border-radius: 8px; color: {FAINT}; padding: 0;
  font-size: 8pt; font-weight: 600; }}
QPushButton[role="about"]:hover, QPushButton[role="about"]:focus {{ color: {TEXT}; border-color: {ACCENT}; }}

QPushButton[role="menu"] {{ background: transparent; border: 1px solid transparent; border-radius: 6px; padding: 6px 9px;
  text-align: left; color: {DIM}; }}
QPushButton[role="menu"]:hover {{ color: {TEXT}; }}
QPushButton[role="menu"]:focus {{ color: {TEXT}; border: 1px solid {ACCENT}; }}
QPushButton[role="menu"]:checked {{ color: {TEXT}; font-weight: 600; }}
QPushButton[role="rail"] {{ background: transparent; border: 1px solid transparent; border-radius: 6px; padding: 8px 10px;
  text-align: left; color: {DIM}; font-size: 11pt; }}
QPushButton[role="rail"]:hover {{ color: {TEXT}; background: {PANEL}; }}
QPushButton[role="rail"]:focus {{ border: 1px solid {ACCENT}; }}
QPushButton[role="rail"]:checked {{ color: {TEXT}; font-weight: 600; background: {RAISED}; }}
QPushButton[role="tab"] {{ background: transparent; border: 0; border-bottom: 2px solid transparent; border-radius: 0;
  padding: 11px 2px 10px 2px; margin: 0 10px; color: {DIM}; }}
QPushButton[role="tab"]:hover, QPushButton[role="tab"]:focus {{ color: {TEXT}; border-bottom: 2px solid {EDGE}; }}
QPushButton[role="tab"]:checked {{ color: {TEXT}; border-bottom: 2px solid {ACCENT}; font-weight: 600; }}
QPushButton[role="choice"] {{ background: {PANEL}; border: 1px solid {PANEL}; border-radius: 8px; }}
QPushButton[role="choice"]:hover {{ background: {RAISED}; border-color: {RAISED}; }}
QPushButton[role="choice"]:focus {{ border: 1px solid {DIM}; }}
QPushButton[role="choice"]:checked {{ border: 1px solid {ACCENT}; }}
QPushButton[role="chip"] {{ background: {PANEL}; border: 1px solid {PANEL}; border-radius: 6px; padding: 5px 11px; color: {DIM}; }}
QPushButton[role="chip"]:hover {{ color: {TEXT}; background: {RAISED}; border-color: {RAISED}; }}
QPushButton[role="chip"]:focus {{ color: {TEXT}; border-color: #ffffff; }}
QPushButton[role="chip"]:checked {{ background: #26394a; color: {TEXT}; border-color: {ACCENT}; }}

QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox, QPlainTextEdit, QTextEdit {{ background: {FIELD}; border: 1px solid {LINE};
  border-radius: 6px; padding: 7px 9px; selection-background-color: #3f6177; }}
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus, QTextEdit:focus {{ border: 1px solid {ACCENT}; }}
QLineEdit:disabled, QSpinBox:disabled {{ color: {FAINT}; }}
#menu QLineEdit {{ background: {GROUND}; border-color: {GROUND}; }}
#menu QLineEdit:focus {{ border-color: {ACCENT}; }}
QSpinBox::up-button, QSpinBox::down-button, QDoubleSpinBox::up-button, QDoubleSpinBox::down-button {{ width: 0; border: 0; }}
QComboBox::drop-down {{ border: 0; width: 22px; }}
QComboBox::down-arrow {{ image: none; }}
QComboBox QAbstractItemView {{ background: {RAISED}; border: 1px solid {EDGE}; selection-background-color: #3f6177;
  outline: 0; padding: 4px; }}
QMenu {{ background: {RAISED}; border: 1px solid {EDGE}; padding: 6px; }}
QMenu::item {{ padding: 7px 18px; border-radius: 5px; }}
QMenu::item:selected {{ background: #3f6177; }}
QMenu::separator {{ height: 1px; background: {EDGE}; margin: 5px 8px; }}
QListWidget {{ background: transparent; border: 0; outline: 0; }}
QListWidget::item {{ padding: 7px 10px; border-radius: 5px; }}
QListWidget::item:selected {{ background: #3f6177; }}
QTreeWidget {{ background: transparent; border: 0; outline: 0; }}
QTreeWidget::item {{ padding: 5px 4px; border-radius: 4px; }}
QTreeWidget::item:hover {{ background: {PANEL}; }}
QTreeWidget::item:selected {{ background: {RAISED}; color: {TEXT}; }}
QTreeWidget::branch:selected, QTreeWidget::branch:hover {{ background: transparent; }}
QSlider::groove:horizontal {{ height: 4px; background: {LINE}; border-radius: 2px; }}
QSlider::sub-page:horizontal {{ background: {ACCENT}; border-radius: 2px; }}
QSlider::handle:horizontal {{ width: 16px; height: 16px; margin: -6px 0; border-radius: 8px; background: {TEXT}; }}
QScrollBar:vertical {{ width: 12px; background: transparent; margin: 2px; }}
QScrollBar::handle:vertical {{ background: {LINE}; border-radius: 4px; min-height: 30px; }}
QScrollBar::handle:vertical:hover {{ background: {FAINT}; }}
QScrollBar::add-line, QScrollBar::sub-line, QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; height: 0; }}
QScrollBar:horizontal {{ height: 0; }}
"""


def app_icon(size: int = 32) -> QIcon:
    """A moon over the horizon."""
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" rx="8" fill="#1d233b"/>'
           '<circle cx="16" cy="14" r="7" fill="#f5d47f"/><path d="M0 22c6-4 10-3 15 0s11 3 17-1v3a8 8 0 0 1-8 8H8a8 8 0 0 1-8-8z" '
           'fill="#4a578c"/></svg>')
    out = QIcon()
    for k in (1, 2):
        pix = QPixmap(size * k, size * k)
        pix.fill(Qt.GlobalColor.transparent)
        p = QPainter(pix)
        QSvgRenderer(QByteArray(svg.encode())).render(p, QRectF(0, 0, size * k, size * k))
        p.end()
        pix.setDevicePixelRatio(k)
        out.addPixmap(pix)
    return out


def mix(a: str, b: str, t: float) -> str:
    """Colour `t` of the way from a to b."""
    x, y = QColor(a), QColor(b)
    return QColor(*(round(p + (q - p) * t) for p, q in ((x.red(), y.red()), (x.green(), y.green()), (x.blue(), y.blue())))).name()


ICONS = {       # thin lines on a 24 x 24 grid
    "overview": '<path d="M4 11l8-7 8 7v9h-5v-6H9v6H4z"/>',
    "farm": '<path d="M4 6l1.5 1.5L8 5M4 12l1.5 1.5L8 11M4 18l1.5 1.5L8 17M12 6.5h8M12 12.5h8M12 18.5h8"/>',
    "reports": '<path d="M4 5h16v11H10l-4 4v-4H4z"/><path d="M8 9h8M8 12h5"/>',
    "profiles": '<path d="M4 7h9M17 7h3M4 17h3M11 17h9"/><circle cx="15" cy="7" r="2"/><circle cx="9" cy="17" r="2"/>',
    "diagnostics": '<path d="M2 12h5l3-7 4 14 3-7h5"/>',
    "credits": '<path d="M12 20s-7-4.3-7-9.5A3.9 3.9 0 0 1 12 8a3.9 3.9 0 0 1 7 2.5C19 15.7 12 20 12 20z"/>',
    "search": '<circle cx="11" cy="11" r="6.5"/><path d="M16 16l5 5"/>',
    "phone": '<rect x="7" y="2.5" width="10" height="19" rx="2"/><path d="M11 18h2"/>',
}


@functools.cache
def icon(name: str, colour: str = DIM, active: str = TEXT, size: int = 20) -> QIcon:
    out = QIcon()
    for state, c in ((QIcon.State.Off, colour), (QIcon.State.On, active)):
        svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="1.8" '
               f'stroke-linecap="round" stroke-linejoin="round">{ICONS[name]}</svg>')
        for k in (1, 2):
            pix = QPixmap(size * k, size * k)
            pix.fill(Qt.GlobalColor.transparent)
            p = QPainter(pix)
            QSvgRenderer(QByteArray(svg.encode())).render(p, QRectF(0, 0, size * k, size * k))
            p.end()
            pix.setDevicePixelRatio(k)
            out.addPixmap(pix, QIcon.Mode.Normal, state)
    return out

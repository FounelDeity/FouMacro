"""QR code pairing dialog for FouMacro mini (supports cellular/anywhere HTTPS tunnel & LAN)."""
from __future__ import annotations

import time

from PySide6.QtCore import QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLineEdit,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..remote.qr import encode_qr
from . import theme
from .widgets import Section, Switch, ago, button, clear, label


class QrWidget(QWidget):
    """Paints a boolean QR matrix crisply on a rounded white card with a 4-module quiet zone."""

    def __init__(self, size: int = 236):
        super().__init__()
        self._matrix: list[list[bool]] = []
        self._placeholder = ""
        self.setFixedSize(size, size)

    def set_text(self, text: str, placeholder: str = "") -> None:
        self._placeholder = placeholder
        if not text:
            self._matrix = []
        else:
            try:
                self._matrix = encode_qr(text)
            except Exception as e:
                self._matrix = []
                self._placeholder = str(e)
        self.update()

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w, h = self.width(), self.height()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#ffffff"))
        p.drawRoundedRect(QRectF(0, 0, w, h), 14, 14)

        if not self._matrix:
            p.setPen(QColor("#141829"))
            p.drawText(
                self.rect().adjusted(16, 16, -16, -16),
                Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
                self._placeholder or "Turn on pairing above\nto show a QR code",
            )
            p.end()
            return

        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        n = len(self._matrix)
        quiet = 4
        total = n + quiet * 2
        cell = min(w, h) / total
        ox = (w - cell * total) / 2.0
        oy = (h - cell * total) / 2.0

        p.setBrush(QColor("#000000"))
        for r, row in enumerate(self._matrix):
            y = oy + (r + quiet) * cell
            for c, dark in enumerate(row):
                if dark:
                    x = ox + (c + quiet) * cell
                    p.drawRect(QRectF(x, y, cell + 0.1, cell + 0.1))
        p.end()


class PairDialog(QDialog):
    """Lets the user pair FouMacro mini on any network (cellular data or Wi-Fi)."""

    MODES = (
        ("tunnel", "Anywhere (Cellular & Wi-Fi)"),
        ("lan", "Local Wi-Fi only"),
        ("custom", "Custom URL (Tailscale / ngrok / domain)"),
    )

    def __init__(self, app, parent=None):
        super().__init__(parent)
        self.app = app
        self.setWindowTitle("Pair phone (FouMacro mini)")
        self.setWindowIcon(theme.app_icon())
        self.setMinimumWidth(560)
        self.resize(580, 740)

        root = QVBoxLayout(self)
        root.setContentsMargins(24, 22, 24, 20)
        root.setSpacing(12)

        root.addWidget(label("Pair to FouMacro mini", size=18, bold=True))
        root.addWidget(label(
            "Open FouMacro mini on your phone, tap Pair, and scan this QR code. "
            "Use Anywhere mode to control your PC over cellular data or any Wi-Fi using an encrypted HTTPS tunnel.",
            "dim", wrap=True,
        ))

        top = Section("Phone remote")
        self.toggle = Switch(bool(app.cfg.get("remote.enabled")), "Enable phone remote access")
        self.toggle.toggled.connect(self._toggle)
        top.row(
            "Enable phone remote access",
            "Off by default. Lets paired phones view your biome, time, weather history, and adjust settings.",
            self.toggle,
        )

        self.mode_combo = QComboBox()
        for key, text in self.MODES:
            self.mode_combo.addItem(text, key)
        current_mode = str(app.cfg.get("remote.mode") or "tunnel")
        idx = self.mode_combo.findData(current_mode)
        self.mode_combo.setCurrentIndex(max(0, idx))
        self.mode_combo.currentIndexChanged.connect(self._mode_changed)
        top.row("Access mode", "Anywhere creates a secure Cloudflare HTTPS tunnel automatically", self.mode_combo)

        self.custom_row = QWidget()
        crow = QHBoxLayout(self.custom_row)
        crow.setContentsMargins(0, 4, 0, 0)
        crow.setSpacing(8)
        self.custom_edit = QLineEdit(str(app.cfg.get("remote.custom_url") or ""))
        self.custom_edit.setPlaceholderText("https://your-pc.ts.net or https://your-tunnel.ngrok-free.app")
        self.custom_edit.editingFinished.connect(self._custom_saved)
        crow.addWidget(self.custom_edit, 1)
        crow.addWidget(button("Save", self._custom_saved))
        top.add(self.custom_row, 2)
        self.custom_row.setVisible(current_mode == "custom")

        status_row = QHBoxLayout()
        status_row.setSpacing(8)
        self.status_lbl = label("", "dim", 9.75, wrap=True)
        self.retry_btn = button("Retry", self._retry_tunnel, "quiet")
        self.retry_btn.setVisible(False)
        status_row.addWidget(self.status_lbl, 1)
        status_row.addWidget(self.retry_btn)
        top.add(status_row, 6)
        root.addWidget(top)

        qr_card = Section("Scan this code")
        qr_row = QHBoxLayout()
        qr_row.setSpacing(18)
        self.qr = QrWidget(248)
        qr_row.addWidget(self.qr)

        info_col = QVBoxLayout()
        info_col.setSpacing(8)
        self.code_lbl = label("", size=16, bold=True)
        self.countdown_lbl = label("", "accent", 10.5, bold=True)
        self.manual_lbl = label("", "dim", 9.5, wrap=True)
        self.manual_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.new_btn = button("New code", self._new_code)
        info_col.addWidget(label("Pairing code", "faint", 9.5))
        info_col.addWidget(self.code_lbl)
        info_col.addWidget(self.countdown_lbl)
        info_col.addSpacing(4)
        info_col.addWidget(self.manual_lbl)
        info_col.addStretch(1)
        info_col.addWidget(self.new_btn, 0, Qt.AlignmentFlag.AlignLeft)
        qr_row.addLayout(info_col, 1)
        qr_card.add(qr_row, 8)
        root.addWidget(qr_card)

        dev_section = Section("Paired phones", "Remove a phone here to revoke its access right away.")
        self.dev_scroll = QScrollArea()
        self.dev_scroll.setWidgetResizable(True)
        self.dev_scroll.setMaximumHeight(130)
        self.dev_host = QWidget()
        self.dev_list = QVBoxLayout(self.dev_host)
        self.dev_list.setContentsMargins(0, 0, 0, 0)
        self.dev_list.setSpacing(6)
        self.dev_scroll.setWidget(self.dev_host)
        dev_section.add(self.dev_scroll, 6)
        root.addWidget(dev_section)

        foot = QHBoxLayout()
        foot.addStretch(1)
        foot.addWidget(button("Done", self.accept))
        root.addLayout(foot)

        self._last_uri = ""
        self._last_placeholder = ""
        self._last_devices: list[tuple[str, str, int]] = []
        self._refresh_qr()
        self._refresh_devices()

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(1000)

    def _toggle(self, on: bool) -> None:
        self.app.cfg.set("remote.enabled", on)
        if on:
            self.app.remote.start()
            self.app.remote.new_pairing_code()
        else:
            self.app.remote.stop()
        self._refresh_qr()

    def _mode_changed(self) -> None:
        mode = self.mode_combo.currentData() or "tunnel"
        self.custom_row.setVisible(mode == "custom")
        self.app.cfg.set("remote.mode", mode)
        self.app.remote.apply_mode()
        self._last_uri = ""
        self._refresh_qr()

    def _custom_saved(self) -> None:
        self.app.cfg.set("remote.custom_url", self.custom_edit.text().strip())
        self._last_uri = ""
        self._refresh_qr()

    def _retry_tunnel(self) -> None:
        self.app.remote.retry_tunnel()
        self._refresh_qr()

    def _new_code(self) -> None:
        self.app.remote.new_pairing_code()
        self._refresh_qr()

    def _remove(self, device_id: str) -> None:
        self.app.remote.remove_device(device_id)
        self._refresh_devices()

    def _set_qr(self, uri: str, placeholder: str = "") -> None:
        if uri != self._last_uri or placeholder != self._last_placeholder:
            self._last_uri = uri
            self._last_placeholder = placeholder
            self.qr.set_text(uri, placeholder)

    def _refresh_qr(self) -> None:
        r = self.app.remote
        enabled = bool(self.app.cfg.get("remote.enabled"))
        self.new_btn.setEnabled(enabled and r.running)
        self.retry_btn.setVisible(False)

        if not enabled:
            self.status_lbl.setText("Remote access is turned off.")
            self.status_lbl.setProperty("role", "dim")
            self._set_qr("", "Turn on remote access above\nto show a QR code")
            self.code_lbl.setText("—")
            self.countdown_lbl.setText("")
            self.manual_lbl.setText("Enable the switch above to generate a pairing QR code.")
            self._restyle(self.status_lbl)
            return

        if not r.running:
            self.status_lbl.setText(r.last_error or "Server is not running.")
            self.status_lbl.setProperty("role", "bad")
            self._set_qr("", "Server stopped")
            self.code_lbl.setText("—")
            self.countdown_lbl.setText("")
            self.manual_lbl.setText(f"Make sure TCP port {r.port} is free.")
            self._restyle(self.status_lbl)
            return

        uri, code, exp = r.pairing_uri()
        mode = r.mode
        left = max(0, int(round(exp - time.time())))

        if mode == "tunnel":
            tstate = r.tunnel_state
            if tstate == "downloading":
                self.status_lbl.setText("Downloading Cloudflare tunnel helper (first time only)...")
                self.status_lbl.setProperty("role", "accent")
                self._set_qr("", "Downloading secure\ntunnel helper...")
                self.code_lbl.setText(code)
                self.countdown_lbl.setText("")
                self.manual_lbl.setText("This happens once and takes a few seconds.")
                self._restyle(self.status_lbl)
                return
            if tstate == "starting" or (tstate == "stopped" and not r.public_url):
                self.status_lbl.setText("Starting encrypted HTTPS tunnel for cellular & anywhere access...")
                self.status_lbl.setProperty("role", "accent")
                self._set_qr("", "Starting secure\nHTTPS tunnel...")
                self.code_lbl.setText(code)
                self.countdown_lbl.setText("")
                self.manual_lbl.setText("Generating your public HTTPS link...")
                self._restyle(self.status_lbl)
                return
            if tstate == "error":
                self.status_lbl.setText(r.tunnel_error or "Secure tunnel failed to start.")
                self.status_lbl.setProperty("role", "bad")
                self.retry_btn.setVisible(True)
                self._set_qr("", "Tunnel failed.\nPress Retry or switch\nto Local Wi-Fi only.")
                self.code_lbl.setText(code)
                self.countdown_lbl.setText("")
                self.manual_lbl.setText(f"Local fallback: {r.local_url}")
                self._restyle(self.status_lbl)
                return
            self.status_lbl.setText(f"Ready anywhere (cellular & Wi-Fi): {r.public_url}")
            self.status_lbl.setProperty("role", "good")
            self._set_qr(uri)
            self.code_lbl.setText(code)
            self.countdown_lbl.setText(f"Expires in {left // 60}:{left % 60:02d}")
            self.manual_lbl.setText(f"URL:\n{r.public_url}\n\nLocal backup:\n{r.local_url}")
            self._restyle(self.status_lbl)
            return

        if mode == "custom":
            if not uri:
                self.status_lbl.setText("Enter your public HTTPS URL above and press Save.")
                self.status_lbl.setProperty("role", "accent")
                self._set_qr("", "Enter a custom URL\nabove to generate\na QR code")
                self.code_lbl.setText(code)
                self.countdown_lbl.setText("")
                self.manual_lbl.setText(f"Local backup: {r.local_url}")
                self._restyle(self.status_lbl)
                return
            self.status_lbl.setText(f"Using custom URL: {r.public_url}")
            self.status_lbl.setProperty("role", "good")
            self._set_qr(uri)
            self.code_lbl.setText(code)
            self.countdown_lbl.setText(f"Expires in {left // 60}:{left % 60:02d}")
            self.manual_lbl.setText(f"URL:\n{r.public_url}\n\nLocal backup:\n{r.local_url}")
            self._restyle(self.status_lbl)
            return

        # LAN mode
        self.status_lbl.setText(f"Local Wi-Fi only ({r.local_url}) — allow Python through Windows Firewall if needed.")
        self.status_lbl.setProperty("role", "good")
        self._set_qr(uri)
        self.code_lbl.setText(code)
        self.countdown_lbl.setText(f"Expires in {left // 60}:{left % 60:02d}")
        self.manual_lbl.setText(f"URL:\n{r.local_url}")
        self._restyle(self.status_lbl)

    def _refresh_devices(self) -> None:
        devs = self.app.remote.devices()
        sig = [(d["id"], d["name"], int(d["last_seen"] // 10)) for d in devs]
        if sig == self._last_devices:
            return
        self._last_devices = sig
        clear(self.dev_list)
        if not devs:
            self.dev_list.addWidget(label("No phones paired yet.", "dim"))
            return
        now = time.time()
        for d in devs:
            row = QHBoxLayout()
            words = QVBoxLayout()
            words.setSpacing(1)
            words.addWidget(label(d["name"], bold=True))
            seen = max(0.0, now - d["last_seen"]) if d["last_seen"] else 0.0
            words.addWidget(label(f"Last seen {ago(seen)} ago" if d["last_seen"] else "Paired just now", "faint", 9.5))
            row.addLayout(words, 1)
            row.addWidget(button("Remove", lambda _=None, did=d["id"]: self._remove(did), "quiet"))
            self.dev_list.addLayout(row)

    @staticmethod
    def _restyle(w: QWidget) -> None:
        w.style().unpolish(w)
        w.style().polish(w)

    def _tick(self) -> None:
        self._refresh_qr()
        self._refresh_devices()

    def closeEvent(self, e) -> None:
        self._timer.stop()
        super().closeEvent(e)

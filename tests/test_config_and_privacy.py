import ast
import json
import logging
from pathlib import Path

import foumacro
from foumacro.core import logbuf
from foumacro.core.config import DEFAULTS, PRESETS, Config

from .fakes import LINK

HOOK = "https://discord.com/api/webhooks/123456789012345678/" + "aB3_" * 17
SRC = Path(foumacro.__file__).parent
FILES = [p for p in SRC.rglob("*.py")]


def imports(path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            yield from (a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            yield node.module


def test_only_the_webhook_can_use_the_network():
    net = ("urllib.request", "urllib.error", "http", "socket", "requests", "aiohttp", "httpx", "websocket", "ftplib",
           "smtplib", "webbrowser", "discord", "PySide6.QtNetwork", "PySide6.QtWebEngine")
    users = {p.relative_to(SRC).as_posix() for p in FILES for name in imports(p)
             if any(name == n or name.startswith(n + ".") for n in net)}
    # merchantcache turns a file path into a file: address; it opens nothing remote
    assert users == {"alerts/webhook.py", "vision/merchantcache.py", "remote/server.py"}
    assert (SRC / "vision/merchantcache.py").read_text().count("urllib.request import pathname2url") == 1


def test_nothing_that_uses_the_network_is_on_from_the_start():
    assert not DEFAULTS["alerts"]["enabled"]
    assert not DEFAULTS["remote"]["enabled"]


def test_no_trace_of_roblox_sign_ins():
    words = ("roblosecurity", "cookies.sqlite", "robloxcookies", "local state", "csrf", "auth.roblox")
    for p in FILES:
        text = p.read_text(encoding="utf-8").lower()
        assert not [w for w in words if w in text], p


def test_settings_round_trip_and_bad_values(tmp_path):
    c = Config(tmp_path)
    c.set("fishing.sell_every", 12)
    c.set("alerts.biomes", {"GLITCHED": "off"})
    again = Config(tmp_path)
    assert again.get("fishing.sell_every") == 12 and again.get("alerts.biomes") == {"GLITCHED": "off"}
    data = json.loads(c.path.read_text())
    data["fishing"]["enabled"] = "yes please"
    data["hotkeys"] = 5
    data["surprise"] = 1
    c.path.write_text(json.dumps(data))
    fixed = Config(tmp_path)
    assert fixed.get("fishing.enabled") is False and fixed.get("hotkeys") == DEFAULTS["hotkeys"]
    assert fixed.get("surprise") is None and fixed.get("fishing.sell_every") == 12


def test_the_old_keys_move_and_your_own_stay(tmp_path):
    old = {"start": "F1", "stop": "F2", "pause": "F6", "resume": "F7", "kill": "F8"}
    (tmp_path / "config.json").write_text(json.dumps({"hotkeys": old}))
    assert Config(tmp_path).get("hotkeys") == {"start": "F1", "stop": "F2", "resume": "F3", "kill": "F4"}
    (tmp_path / "config.json").write_text(json.dumps({"hotkeys": {**old, "kill": "F10"}}))
    c = Config(tmp_path)
    assert c.get("hotkeys.kill") == "F10" and c.get("hotkeys.resume") == "F3"
    c.save()
    c = Config(tmp_path)
    c.set("hotkeys.resume", "F7")
    assert Config(tmp_path).get("hotkeys.resume") == "F7"


def test_a_broken_file_is_kept_aside(tmp_path):
    (tmp_path / "config.json").write_text("{oops")
    c = Config(tmp_path)
    assert c.load_error and c.get("hotkeys.kill") == "F4"
    assert list(tmp_path.glob("config.broken-*.json"))


def test_env_file_wins_and_is_not_copied_into_config(tmp_path):
    (tmp_path / ".env").write_text(f"FOUMACRO_WEBHOOK={HOOK}\n# note\n")
    c = Config(tmp_path)
    assert c.get("alerts.webhook") == HOOK and c.from_env("alerts.webhook")
    c.save()
    assert HOOK not in c.path.read_text()


def test_sharing_leaves_every_private_value_out(tmp_path):
    c = Config(tmp_path / "a")
    c.set("alerts.webhook", HOOK)
    c.set("server.link", LINK)
    c.set("server.saved", [{"name": "mine", "link": LINK}])
    c.set("alerts.ping_ids", "123456789012345678")
    c.set("fishing.enabled", True)
    c.set("remote.devices", [{"id": "d1", "name": "Phone", "token": "secret_phone_token_xyz"}])
    c.set("remote.custom_url", "https://my-private-tunnel.example.com")
    c.save_profile("night")
    text = json.dumps(c.shareable())
    for secret in (HOOK, LINK, "0123456789abcdef", "123456789012345678",
                   "secret_phone_token_xyz", "my-private-tunnel.example.com"):
        assert secret not in text
    friend = Config(tmp_path / "b")
    friend.set("server.link", LINK.replace("0123", "9999"))
    friend.import_shared(json.loads(text))
    assert friend.get("fishing.enabled") and "9999" in friend.get("server.link")


def test_profiles_leave_link_and_webhook_alone(tmp_path):
    c = Config(tmp_path)
    c.set("fishing.enabled", True)
    c.save_profile("fish")
    c.set("fishing.enabled", False)
    c.set("server.link", LINK)
    assert c.load_profile("fish") and c.get("fishing.enabled") and c.get("server.link") == LINK
    assert "server" not in c.get("profiles")["fish"]
    c.delete_profile("fish")
    assert not c.load_profile("fish")


def test_presets_only_name_real_settings(tmp_path):
    c = Config(tmp_path)
    for values in PRESETS.values():
        for key in values:
            assert c.get(key) is not None, key


def test_log_hides_secrets_everywhere(tmp_path):
    buf = logbuf.setup(tmp_path)
    log = logging.getLogger("foumacro.test")
    log.info("posting to %s", HOOK)
    log.info("opening %s", LINK)
    log.info("https://www.roblox.com/games/1?privateServerLinkCode=998877665544")
    try:
        raise ValueError(HOOK)
    except ValueError:
        log.exception("failed")
    buf.export(tmp_path / "out.txt")
    for h in logging.getLogger("foumacro").handlers:
        h.flush()
    for text in ((tmp_path / "out.txt").read_text(), (tmp_path / "logs" / "foumacro.log").read_text()):
        assert "aB3_" not in text and "0123456789abcdef" not in text and "998877665544" not in text
        assert "[hidden]" in text


def test_ring_buffer_gives_only_what_is_new(tmp_path):
    buf = logbuf.setup(None, size=5)
    log = logging.getLogger("foumacro.ring")
    for i in range(8):
        log.info("n%d", i)
    seq, entries = buf.since(6)
    assert seq == 8 and [e.text for e in entries] == ["n6", "n7"]
    assert len(buf.all()) == 5 and len(buf.since(0)[1]) == 5

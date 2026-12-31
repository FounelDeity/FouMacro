"""Tests for the pure-Python QR encoder and local remote-control server."""
from __future__ import annotations

import json
import urllib.error
import urllib.request

from foumacro.core.clock import Clock
from foumacro.core.config import Config
from foumacro.core.cooldowns import CooldownManager
from foumacro.core.events import EventBus
from foumacro.core.state import State
from foumacro.core.world import World
from foumacro.remote.qr import encode_qr
from foumacro.remote.server import RemoteServer
from foumacro.vision.robloxlog import parse


class _FakeQueue:
    active = None

    def waiting(self):
        return []


class _FakeMachine:
    active = False
    why = ""


class _FakeEngine:
    def __init__(self):
        self.world = World()
        self.state = State.IDLE
        self.machine = _FakeMachine()
        self.queue = _FakeQueue()
        self.started_at = 0.0
        self.phase = ""
        self.step_name = ""


class _FakeApp:
    def __init__(self, tmp_path):
        self.cfg = Config(tmp_path)
        self.clock = Clock()
        self.bus = EventBus()
        self.engine = _FakeEngine()
        self.cooldowns = CooldownManager(self.clock)
        self.stats = None
        self.windows = None
        self.detector = None
        self.actions = []

    def start(self):
        self.actions.append("start")
        self.engine.state = State.RUNNING
        self.engine.machine.active = True
        return True

    def stop(self):
        self.actions.append("stop")
        self.engine.state = State.PAUSED
        return True

    def resume(self):
        self.actions.append("resume")
        self.engine.state = State.RUNNING
        return True

    def terminate(self):
        self.actions.append("terminate")
        self.engine.state = State.IDLE
        self.engine.machine.active = False


def _req(url: str, method: str = "GET", body: dict | None = None, token: str = "") -> tuple[int, dict]:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def test_qr_encoder_basic_and_pairing_uri():
    from foumacro.remote.qr import _VERSIONS_M, _build_base_matrix

    for text in (
        "foumacro://pair?host=192.168.1.42&port=8765&code=ABCD1234",
        "foumacro://pair?host=192.168.100.254&port=48765&code=0123456789ABCDEF",
        "foumacro://pair?url=https%3A%2F%2Fsleep-democrat-writings.trycloudflare.com&local=http%3A%2F%2F192.168.100.98%3A8765&code=E6F20E65",
        "hello",
    ):
        m = encode_qr(text)
        n = len(m)
        assert n >= 21 and (n - 17) % 4 == 0
        assert all(len(row) == n for row in m)
        # Top-left finder corners and center
        assert m[0][0] and m[0][6] and m[6][0] and m[6][6] and m[3][3]
        assert not m[1][1] and not m[5][5]
        # Deterministic
        assert m == encode_qr(text)

    # Ensure every version 1..10 has the exact ISO 18004 data+EC capacity
    # (catches dropped alignment patterns on row 6 / col 6 for versions 7..10).
    for v, (total_cw, *_) in _VERSIONS_M.items():
        mat, func = _build_base_matrix(v)
        size = len(mat)
        free = sum(1 for r in range(size) for c in range(size) if not func[r][c])
        expected_rem = 0 if v == 1 or v >= 7 else 7
        assert free - total_cw * 8 == expected_rem, f"v={v}: free={free}, needed={total_cw * 8}"


def test_robloxlog_parses_time_of_day():
    line = (
        '[BloxstrapRPC] {"command":"SetRichPresence","data":'
        '{"largeImage":{"hoverText":"STARFALL"},'
        '"smallImage":{"hoverText":"Nighttime"},'
        '"state":"Equipped \\"Genesis\\""}}'
    )
    events = parse(line)
    assert {"kind": "biome", "name": "STARFALL"} in events
    assert {"kind": "time", "name": "Nighttime"} in events
    assert {"kind": "aura", "name": "Genesis"} in events


def test_remote_server_pair_status_settings_action_unpair(tmp_path):
    app = _FakeApp(tmp_path)
    app.engine.world.set_biome("STARFALL", app.clock.now(), app.clock.wall())
    app.engine.world.set_time("Nighttime", app.clock.now())
    app.engine.world.aura = "Genesis"

    srv = RemoteServer(app, host="127.0.0.1")
    assert srv.start(port=0, enable_tunnel=False)
    base = f"http://127.0.0.1:{srv.port}"
    try:
        # /ping is public
        code, data = _req(f"{base}/ping")
        assert code == 200 and data["ok"] is True

        # /status requires auth
        code, _ = _req(f"{base}/status")
        assert code == 401

        # pairing_uri supports tunnel, custom, and lan modes
        app.cfg.set("remote.mode", "lan")
        lan_uri, pair_code, _ = srv.pairing_uri()
        assert lan_uri.startswith("foumacro://pair?url=") and pair_code in lan_uri

        app.cfg.set("remote.mode", "custom")
        app.cfg.set("remote.custom_url", "https://my-pc.example.com/")
        cust_uri, _, _ = srv.pairing_uri()
        assert "https%3A%2F%2Fmy-pc.example.com" in cust_uri and "local=" in cust_uri

        app.cfg.set("remote.mode", "tunnel")
        assert srv.pairing_uri()[0] == ""
        srv.tunnel.public_url = "https://abc-xyz.trycloudflare.com"
        tun_uri, _, _ = srv.pairing_uri()
        assert "https%3A%2F%2Fabc-xyz.trycloudflare.com" in tun_uri and "local=" in tun_uri
        srv.tunnel.public_url = ""
        app.cfg.set("remote.mode", "lan")

        # /pair works once and rejects reuse
        code, pdata = _req(f"{base}/pair", "POST", {"code": pair_code, "name": "Test Phone"})
        assert code == 200 and pdata["token"]
        token = pdata["token"]

        code, _ = _req(f"{base}/pair", "POST", {"code": pair_code, "name": "Replay"})
        assert code == 401

        # /status returns biome, game_time, weather_history
        code, st = _req(f"{base}/status", token=token)
        assert code == 200
        assert st["biome"] == "STARFALL"
        assert st["biome_pretty"] == "Starfall"
        assert st["game_time"] == "Nighttime"
        assert st["aura"] == "Genesis"
        assert len(st["weather_history"]) == 1

        # /settings GET and POST allowlist
        code, sdata = _req(f"{base}/settings", token=token)
        assert code == 200 and "anti_afk.enabled" in sdata["values"]
        assert "alerts.webhook" not in sdata["values"]
        assert "remote.devices" not in sdata["values"]

        code, sdata = _req(f"{base}/settings", "POST", {"preset": "Fishing"}, token=token)
        assert code == 200 and sdata["values"]["fishing.enabled"] is True
        assert sdata["active_preset"] == "Fishing"

        code, _ = _req(f"{base}/settings", "POST", {"updates": {"alerts.webhook": "https://bad"}}, token=token)
        assert code == 400

        # /action
        code, act = _req(f"{base}/action", "POST", {"action": "start"}, token=token)
        assert code == 200 and act["ok"] is True and act["state"] == "running"
        assert app.actions == ["start"]

        # /unpair revokes token
        code, _ = _req(f"{base}/unpair", "POST", {}, token=token)
        assert code == 200
        code, _ = _req(f"{base}/status", token=token)
        assert code == 401

        # /pair rate limiting (5 failed attempts -> 6th returns 429)
        srv.new_pairing_code()
        for _ in range(4):  # 1 failure already recorded by replay above
            code, _ = _req(f"{base}/pair", "POST", {"code": "BADCODE", "name": "Attacker"})
            assert code == 401
        code, _ = _req(f"{base}/pair", "POST", {"code": "BADCODE", "name": "Attacker"})
        assert code == 429
    finally:
        srv.stop()


def test_parse_game_time_and_world_reset():
    from foumacro.vision.detector import parse_game_time

    p = parse_game_time("07:04")
    assert p == {"clock": "07:04", "phase": "Daytime", "solar_deg": 16.0, "is_pm": False}

    # Tolerates OCR O -> 0 misreads
    assert parse_game_time("O7:O4")["clock"] == "07:04"

    # 12-hour AM/PM and Sunset
    pm = parse_game_time("6:00 PM")
    assert pm["clock"] == "18:00" and pm["phase"] == "Sunset" and pm["is_pm"] is True and pm["solar_deg"] == 0.0

    # Phase-only fallback
    assert parse_game_time("Nighttime") == {"clock": "", "phase": "Nighttime", "solar_deg": None, "is_pm": None}
    assert parse_game_time("nothing here") is None

    # World.set_time, live_time (5 Sol's RNG mins / real s), and left_server reset
    w = World()
    assert w.set_time("Daytime", 10.0, clock="07:04", solar_deg=16.0, is_pm=False)
    assert not w.set_time("Daytime", 10.0, clock="07:04", solar_deg=16.0, is_pm=False)
    assert w.game_clock == "07:04" and w.game_solar_deg == 16.0 and w.game_solar_pm is False
    # 12 real seconds * 5 min/s = +60 min -> 08:04 (+31.0 deg AM)
    phase, clk, deg, is_pm = w.live_time(22.0)
    assert (phase, clk, deg, is_pm) == ("Daytime", "08:04", 31.0, False)
    # Midnight wrap: 23:55 + 2.0 real seconds = +10 min -> 00:05 (large jump needs 2 consistent readings)
    w.set_time("Nighttime", 50.0, clock="23:55", solar_deg=-88.75, is_pm=True)
    w.set_time("Nighttime", 52.0, clock="00:05", solar_deg=-88.75, is_pm=False)
    phase, clk, deg, is_pm = w.live_time(52.0)
    assert (phase, clk, is_pm) == ("Nighttime", "00:05", False)
    assert deg is not None and deg < -85.0

    # Backward -10 min OCR reading NEVER reverses; it slows rate smoothly instead
    w.set_time("Daytime", 100.0, clock="08:00", solar_deg=30.0, is_pm=False)  # 1st outlier ignored
    w.set_time("Daytime", 102.0, clock="08:10", solar_deg=32.5, is_pm=False)  # 2nd reading confirms server hop
    assert w.live_time(102.0)[1] == "08:10"
    w.set_time("Daytime", 106.0, clock="08:20", solar_deg=35.0, is_pm=False)  # expected 08:30 -> -10m behind
    assert w.live_time(106.0)[1] == "08:30" and w.game_clock_rate < 5.0

    # Single huge OCR glitch (e.g., 08:30 -> 18:30) is rejected
    w.set_time("Sunset", 106.0, clock="18:30", solar_deg=0.0, is_pm=True)
    assert w.live_time(106.0)[1] == "08:30"

    w.left_server()
    assert w.game_time == "" and w.game_clock == "" and w.game_solar_deg is None and w.game_solar_pm is None
    assert w.live_time(110.0) == ("", "", None, None)


def test_eco_mode_play_button_ocr_fallback():
    import numpy as np
    from foumacro.vision.detector import Detector
    from foumacro.vision.ocr import Line
    from foumacro.vision.roi import Roi

    class _FakeCfg:
        def __init__(self, mode):
            self.mode = mode
        def get(self, key):
            return self.mode if key == "performance.mode" else None

    class _FakeOcr:
        available = True
        def __init__(self, lines):
            self.lines = lines
            self.calls = 0
        def read(self, img, scale=1.0, quick=False):
            self.calls += 1
            return self.lines

    class _FakePoints:
        def get(self, key):
            return Roi(0.025, 0.888, 0.225, 0.075)

    class _FakeMatcher:
        def has(self, name):
            return False

    class _FakeTail:
        aura = ""
        in_menu = False

    frame = np.zeros((1000, 1000, 3), dtype=np.uint8)
    clock = Clock()

    # Ignored when NOT in Eco mode
    ocr = _FakeOcr([Line("Play", 100.0, 90.0)])
    det = Detector(_FakeCfg("balanced"), clock, None, None, _FakePoints(), _FakeMatcher(), ocr, tail=_FakeTail())
    assert det.find_start(frame) is None and ocr.calls == 0

    # Finds Play button in Eco mode and maps to frame fractions
    det.cfg.mode = "light"
    pos = det.find_start(frame)
    assert pos is not None and ocr.calls == 1
    assert abs(pos[0] - (100.0 / 1000.0)) < 1e-6
    assert abs(pos[1] - (0.82 + (90.0 / 180.0) * 0.18)) < 1e-6

    # Rejects non-Play text like "Players"
    ocr2 = _FakeOcr([Line("Players", 100.0, 90.0)])
    det2 = Detector(_FakeCfg("light"), clock, None, None, _FakePoints(), _FakeMatcher(), ocr2, tail=_FakeTail())
    assert det2.find_start(frame) is None

    # Does not fire when already in-game (aura set, not in menu)
    tail_ingame = _FakeTail()
    tail_ingame.aura = "Genesis"
    ocr3 = _FakeOcr([Line("Start", 100.0, 90.0)])
    det3 = Detector(_FakeCfg("light"), clock, None, None, _FakePoints(), _FakeMatcher(), ocr3, tail=tail_ingame)
    assert det3.find_start(frame) is None and ocr3.calls == 0


def test_biome_time_word_normalization_and_aurora_duration():
    from foumacro.alerts.biomes import LASTS

    line = (
        '[BloxstrapRPC] {"command":"SetRichPresence","data":'
        '{"largeImage":{"hoverText":"DAYTIME"},'
        '"smallImage":{"hoverText":"Sol\'s RNG"},'
        '"state":"Equipped _None_"}}'
    )
    events = parse(line)
    assert {"kind": "biome", "name": "NORMAL"} in events
    assert {"kind": "time", "name": "Daytime"} in events
    # Transient Equipped _None_ is ignored
    assert not any(e["kind"] == "aura" for e in events)

    nothing_line = (
        '[BloxstrapRPC] {"command":"SetRichPresence","data":'
        '{"largeImage":{"hoverText":"Sol\'s RNG"},'
        '"state":"Equipped \\"Nothing\\""}}'
    )
    events2 = parse(nothing_line)
    assert not any(e["kind"] == "biome" for e in events2)
    assert {"kind": "aura", "name": ""} in events2

    w = World()
    assert w.set_biome("NIGHTTIME", 1.0, 100.0)
    assert w.biome == "NORMAL"
    assert not w.set_biome("Sol's RNG", 2.0, 101.0)
    assert w.biome == "NORMAL"
    assert LASTS["AURORA"] == 300


def test_rolls_parser_world_guard_and_best_aura(tmp_path):
    from foumacro.vision.detector import parse_leaderboard_rolls
    from foumacro.vision.ocr import Line

    # Inline form
    assert parse_leaderboard_rolls(["Rolls: 12,345"]) == 12345
    assert parse_leaderboard_rolls(["Rolls 1.2M"]) == 1_200_000
    # PlayerList column form with coordinates
    lines = [
        Line("Players", 40.0, 10.0),
        Line("Rolls", 180.0, 10.0),
        Line("AnemoSkye", 40.0, 38.0),
        Line("45,678", 182.0, 38.0),
        Line("Friend", 40.0, 62.0),
        Line("99,999", 182.0, 62.0),
    ]
    assert parse_leaderboard_rolls(lines) == 45678
    assert parse_leaderboard_rolls(["unrelated", "123"]) is None

    # World monotonic + 2-strike outlier guard
    w = World()
    assert w.set_rolls_total(1000, 1.0)
    assert w.session_rolls() == 0
    assert w.set_rolls_total(1015, 5.0)
    assert w.session_rolls() == 15
    # Single OCR glitch drop ignored
    assert not w.set_rolls_total(500, 6.0)
    assert w.rolls_total == 1015 and w.session_rolls() == 15
    # Single OCR glitch spike (> 600) ignored
    assert not w.set_rolls_total(99999, 7.0)
    assert w.rolls_total == 1015 and w.session_rolls() == 15
    # Confirmed resync preserves session rolls so far
    assert w.set_rolls_total(2500, 8.0) is False  # 1st strike
    assert w.set_rolls_total(2505, 10.0) is True  # 2nd strike confirms
    assert w.rolls_total == 2505 and w.session_rolls() == 15

    w.reset_session_rolls()
    assert w.session_rolls() == 0 and w.rolls_total == 2505

    # RemoteServer tracks unlisted aura like "Gifted" and ignores _None_ / Nothing
    app = _FakeApp(tmp_path)
    app.engine.machine.active = True
    srv = RemoteServer(app, host="127.0.0.1")
    app.bus.emit("aura", name="_None_", biome="NORMAL", running=True)
    app.bus.emit("aura", name="Nothing", biome="NORMAL", running=True)
    assert srv._session_rolls == 0 and srv._best_aura is None

    app.bus.emit("aura", name="Gifted", biome="NORMAL", running=True)
    assert srv._session_rolls == 1 and srv._best_aura == (0, "Gifted")
    app.engine.world.aura = "Gifted"
    app.engine.world.set_rolls_total(1000, 1.0)
    app.engine.world.set_rolls_total(1042, 10.0)
    st = srv.status_payload()
    assert st["report"]["rolls"] == 42
    assert st["report"]["total_rolls"] == 1042
    assert st["report"]["best_aura"] == {"name": "Gifted", "odds": 0}


def test_low_fps_fishing_route_and_setting(tmp_path):
    from foumacro.remote.server import ALLOWED_SETTINGS
    from foumacro.routines.game import route

    assert "fishing.low_fps" in ALLOWED_SETTINGS
    cfg = Config(tmp_path)
    assert cfg.get("fishing.low_fps") is False
    normal_flarg = route(cfg, "flarg", vip=False)
    normal_vip = route(cfg, "flarg", vip=True)

    cfg.set("fishing.low_fps", True)
    low_flarg = route(cfg, "flarg", vip=False)
    low_vip = route(cfg, "flarg", vip=True)
    assert low_flarg[-1][0] > normal_flarg[-1][0]
    assert low_vip[-1][0] > normal_vip[-1][0]
    assert route(cfg, "fishing_spot", vip=False)[-1][0] > 6.625
    assert route(cfg, "fishing_spot", vip=True)[-1][0] > 5.3

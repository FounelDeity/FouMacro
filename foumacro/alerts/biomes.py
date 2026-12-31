"""Biome names, colours and how rare they are to the person waiting for one."""
from __future__ import annotations

COLOURS = {
    "NORMAL": 0xB5BAC1, "WINDY": 0x9ED9FF, "RAINY": 0x4A7BD0, "SNOWY": 0xDCEBFF, "SAND STORM": 0xE0A85A,
    "HELL": 0xC0392B, "STARFALL": 0x6C7BFF, "CORRUPTION": 0x8E44AD, "NULL": 0x8A8A92, "HEAVEN": 0xFFE89A,
    "LOST FOREST": 0x2E8B57, "GLITCHED": 0x3BE37A, "DREAMSPACE": 0xE86AF0, "CYBERSPACE": 0x2FD3FF,
    "SINGULARITY": 0x7B4BD6, "THE RADIANT FOREST": 0xFFF1A8, "GRAVEYARD": 0x5E6B5A, "PUMPKIN MOON": 0xFF7A1A,
    "BLOOD RAIN": 0x8B0A1A, "AURORA": 0x5CF2C2, "うっせぇわ": 0xFF2336, "唱": 0xFFB226, "踊": 0x2DD5FF, "ビバリウム": 0x99D2EB,
    "モンストロ": 0xD742FF,
}
SHOWN = [n for n in COLOURS if n not in ("GRAVEYARD", "PUMPKIN MOON", "BLOOD RAIN")]     # the rest are seasonal
RARE = {"GLITCHED", "DREAMSPACE", "CYBERSPACE"}
CONCERTS = {"うっせぇわ", "唱", "踊", "ビバリウム", "モンストロ"}
UNKNOWN = 0x7F8796
LASTS = {               # seconds, as the game's wiki pages give them
    "WINDY": 120, "SNOWY": 120, "RAINY": 120, "SAND STORM": 650, "HELL": 666, "STARFALL": 650, "HEAVEN": 240, "LOST FOREST": 450,
    "CORRUPTION": 650, "NULL": 99, "SINGULARITY": 1200, "THE RADIANT FOREST": 900, "CYBERSPACE": 720, "DREAMSPACE": 192,
    "GLITCHED": 164, "BLOOD RAIN": 600, "AURORA": 300,
}


def squash(name: str) -> str:
    return "".join((name or "").upper().split())


def known(name: str) -> str:
    """The listed spelling of a biome ('SANDSTORM' -> 'SAND STORM'), or the name as it came."""
    s = squash(name)
    return next((n for n in COLOURS if squash(n) == s), (name or "").upper())


def colour(name: str) -> int:
    return COLOURS.get(known(name), UNKNOWN)


def hexcolour(name: str) -> str:
    return f"#{colour(name):06x}"


def pretty(name: str) -> str:
    n = known(name)
    if n in CONCERTS:
        return f"Ado's Concert ({n})"
    return n.title() if n else "Unknown"


def in_list(name: str, names) -> bool:
    return squash(name) in {squash(n) for n in names}

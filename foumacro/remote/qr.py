"""Pure-Python QR Code encoder (Byte mode, ECC Level M, Versions 1-10).

Zero external dependencies and no network imports so it works anywhere in FouMacro.
"""
from __future__ import annotations

# ECC Level M table for versions 1..10:
# (total_codewords, ec_per_block, g1_blocks, g1_data, g2_blocks, g2_data)
_VERSIONS_M: dict[int, tuple[int, int, int, int, int, int]] = {
    1:  (26,  10, 1, 16, 0,  0),
    2:  (44,  16, 1, 28, 0,  0),
    3:  (70,  26, 1, 44, 0,  0),
    4:  (100, 18, 2, 32, 0,  0),
    5:  (134, 24, 2, 43, 0,  0),
    6:  (172, 16, 4, 27, 0,  0),
    7:  (196, 18, 4, 31, 0,  0),
    8:  (242, 22, 2, 38, 2, 39),
    9:  (292, 22, 3, 36, 2, 37),
    10: (346, 26, 4, 43, 1, 44),
}

# Alignment pattern center coordinates for versions 2..10
_ALIGNMENT: dict[int, list[int]] = {
    2:  [6, 18],
    3:  [6, 22],
    4:  [6, 26],
    5:  [6, 30],
    6:  [6, 34],
    7:  [6, 22, 38],
    8:  [6, 24, 42],
    9:  [6, 26, 46],
    10: [6, 28, 50],
}

# Precomputed 18-bit version info (BCH) for versions 7..10
_VERSION_INFO: dict[int, int] = {
    7:  0x07C94,
    8:  0x085BC,
    9:  0x09A99,
    10: 0x0A4D3,
}

# 15-bit format info for ECC level M (00) and mask 0..7 (already XORed with 0x5412)
def _format_bits(mask: int) -> int:
    data = (0b00 << 3) | (mask & 7)
    rem = data << 10
    for i in range(4, -1, -1):
        if rem & (1 << (i + 10)):
            rem ^= 0x537 << i
    return ((data << 10) | rem) ^ 0x5412


# ---------------------------------------------------------------- GF(256) & Reed-Solomon
def _gf_init() -> tuple[list[int], list[int]]:
    exp = [0] * 512
    log = [0] * 256
    x = 1
    for i in range(255):
        exp[i] = x
        log[x] = i
        x <<= 1
        if x & 0x100:
            x ^= 0x11D
    for i in range(255, 512):
        exp[i] = exp[i - 255]
    return exp, log


_EXP, _LOG = _gf_init()


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _EXP[_LOG[a] + _LOG[b]]


def _rs_generator(degree: int) -> list[int]:
    g = [1]
    for i in range(degree):
        ng = [0] * (len(g) + 1)
        root = _EXP[i]
        for j, coef in enumerate(g):
            ng[j] ^= coef
            ng[j + 1] ^= _gf_mul(coef, root)
        g = ng
    return g


def _rs_remainder(data: list[int], ec_len: int) -> list[int]:
    gen = _rs_generator(ec_len)
    rem = [0] * ec_len
    for byte in data:
        factor = byte ^ rem[0]
        rem = rem[1:] + [0]
        if factor != 0:
            for i in range(ec_len):
                rem[i] ^= _gf_mul(gen[i + 1], factor)
    return rem


# ---------------------------------------------------------------- Data encoding
def _pick_version(byte_len: int) -> int:
    for v, (_, _, g1b, g1d, g2b, g2d) in _VERSIONS_M.items():
        data_cw = g1b * g1d + g2b * g2d
        header_bits = 4 + (8 if v <= 9 else 16)
        max_bytes = (data_cw * 8 - header_bits) // 8
        if byte_len <= max_bytes:
            return v
    raise ValueError(f"QR payload too long ({byte_len} bytes; max 213)")


def _encode_codewords(payload: bytes, version: int) -> list[int]:
    _, ec_len, g1b, g1d, g2b, g2d = _VERSIONS_M[version]
    data_cw = g1b * g1d + g2b * g2d
    capacity_bits = data_cw * 8

    bits: list[int] = []

    def push(val: int, count: int) -> None:
        for i in range(count - 1, -1, -1):
            bits.append((val >> i) & 1)

    push(0b0100, 4)                                 # Byte mode indicator
    push(len(payload), 8 if version <= 9 else 16)   # Character count
    for b in payload:
        push(b, 8)
    push(0, min(4, capacity_bits - len(bits)))      # Terminator
    while len(bits) % 8 != 0:                       # Align to byte boundary
        bits.append(0)

    data = [int("".join(str(b) for b in bits[i:i + 8]), 2) for i in range(0, len(bits), 8)]
    pad_bytes = (0xEC, 0x11)
    idx = 0
    while len(data) < data_cw:
        data.append(pad_bytes[idx % 2])
        idx += 1

    # Split into blocks and compute RS error correction
    blocks: list[list[int]] = []
    ec_blocks: list[list[int]] = []
    pos = 0
    for _ in range(g1b):
        blk = data[pos:pos + g1d]
        blocks.append(blk)
        ec_blocks.append(_rs_remainder(blk, ec_len))
        pos += g1d
    for _ in range(g2b):
        blk = data[pos:pos + g2d]
        blocks.append(blk)
        ec_blocks.append(_rs_remainder(blk, ec_len))
        pos += g2d

    # Interleave data codewords, then EC codewords
    out: list[int] = []
    max_data = max(len(b) for b in blocks)
    for i in range(max_data):
        for blk in blocks:
            if i < len(blk):
                out.append(blk[i])
    for i in range(ec_len):
        for ec in ec_blocks:
            out.append(ec[i])
    return out


# ---------------------------------------------------------------- Matrix construction
def _build_base_matrix(version: int) -> tuple[list[list[int]], list[list[bool]]]:
    size = version * 4 + 17
    mat = [[0] * size for _ in range(size)]
    func = [[False] * size for _ in range(size)]

    def set_func(r: int, c: int, val: int) -> None:
        if 0 <= r < size and 0 <= c < size:
            mat[r][c] = 1 if val else 0
            func[r][c] = True

    def place_finder(top: int, left: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if not (0 <= r < size and 0 <= c < size):
                    continue
                if 0 <= dr <= 6 and 0 <= dc <= 6:
                    dark = (dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4))
                    set_func(r, c, 1 if dark else 0)
                else:
                    set_func(r, c, 0)

    place_finder(0, 0)
    place_finder(0, size - 7)
    place_finder(size - 7, 0)

    # Timing patterns
    for i in range(8, size - 8):
        bit = 1 if i % 2 == 0 else 0
        set_func(6, i, bit)
        set_func(i, 6, bit)

    # Alignment patterns (skip only the 3 corners overlapping finder patterns;
    # centers on row 6 / col 6 overlap the timing pattern and MUST still be drawn)
    coords = _ALIGNMENT.get(version, [])
    finder_corners = {(coords[0], coords[0]), (coords[0], coords[-1]), (coords[-1], coords[0])} if len(coords) >= 2 else set()
    for ar in coords:
        for ac in coords:
            if (ar, ac) in finder_corners:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    dark = max(abs(dr), abs(dc)) != 1
                    set_func(ar + dr, ac + dc, 1 if dark else 0)

    # Reserve format info modules
    for i in range(9):
        if not func[8][i]:
            set_func(8, i, 0)
        if not func[i][8]:
            set_func(i, 8, 0)
    for i in range(8):
        set_func(8, size - 1 - i, 0)
    for i in range(7):
        set_func(size - 1 - i, 8, 0)

    # Dark module (always dark)
    set_func(4 * version + 9, 8, 1)

    # Version info for v >= 7
    if version in _VERSION_INFO:
        vbits = _VERSION_INFO[version]
        for i in range(18):
            bit = (vbits >> i) & 1
            r = i // 3
            c = size - 11 + (i % 3)
            set_func(r, c, bit)
            set_func(c, r, bit)

    return mat, func


def _place_data(mat: list[list[int]], func: list[list[bool]], codewords: list[int]) -> None:
    size = len(mat)
    bits: list[int] = []
    for cw in codewords:
        for i in range(7, -1, -1):
            bits.append((cw >> i) & 1)

    bi = 0
    up = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if up else range(size)
        for r in rows:
            for dc in (0, -1):
                c = col + dc
                if not func[r][c]:
                    mat[r][c] = bits[bi] if bi < len(bits) else 0
                    bi += 1
        up = not up
        col -= 2


def _mask_cond(mask: int, r: int, c: int) -> bool:
    if mask == 0:
        return (r + c) % 2 == 0
    if mask == 1:
        return r % 2 == 0
    if mask == 2:
        return c % 3 == 0
    if mask == 3:
        return (r + c) % 3 == 0
    if mask == 4:
        return (r // 2 + c // 3) % 2 == 0
    if mask == 5:
        return (r * c) % 2 + (r * c) % 3 == 0
    if mask == 6:
        return ((r * c) % 2 + (r * c) % 3) % 2 == 0
    return ((r + c) % 2 + (r * c) % 3) % 2 == 0


def _apply_format(mat: list[list[int]], mask: int) -> None:
    size = len(mat)
    bits = _format_bits(mask)
    for i in range(15):
        bit = (bits >> i) & 1
        # Copy 1: around top-left finder
        if i < 6:
            mat[i][8] = bit
        elif i < 8:
            mat[i + 1][8] = bit
        else:
            mat[size - 15 + i][8] = bit
        # Copy 2: top-right and bottom-left
        if i < 8:
            mat[8][size - 1 - i] = bit
        elif i < 9:
            mat[8][15 - i] = bit
        else:
            mat[8][14 - i] = bit


def _penalty(mat: list[list[int]]) -> int:
    size = len(mat)
    score = 0

    # Rule 1: 5+ consecutive same-color modules in row/col
    for line_is_row in (True, False):
        for i in range(size):
            run = 1
            prev = mat[i][0] if line_is_row else mat[0][i]
            for j in range(1, size):
                cur = mat[i][j] if line_is_row else mat[j][i]
                if cur == prev:
                    run += 1
                else:
                    if run >= 5:
                        score += run - 2
                    run = 1
                    prev = cur
            if run >= 5:
                score += run - 2

    # Rule 2: 2x2 blocks of same color
    for r in range(size - 1):
        for c in range(size - 1):
            v = mat[r][c]
            if v == mat[r][c + 1] == mat[r + 1][c] == mat[r + 1][c + 1]:
                score += 3

    # Rule 3: finder-like patterns 1:1:3:1:1 with 4 light on either side
    p1 = (1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0)
    p2 = (0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1)
    for r in range(size):
        row = mat[r]
        for c in range(size - 10):
            seg = tuple(row[c:c + 11])
            if seg == p1 or seg == p2:
                score += 40
    for c in range(size):
        col = [mat[r][c] for r in range(size)]
        for r in range(size - 10):
            seg = tuple(col[r:r + 11])
            if seg == p1 or seg == p2:
                score += 40

    # Rule 4: dark module balance
    dark = sum(sum(row) for row in mat)
    total = size * size
    pct = (dark * 100) / total
    k = int(abs(pct - 50) // 5)
    score += k * 10
    return score


def encode_qr(text: str) -> list[list[bool]]:
    """Encode a UTF-8 string as a QR Code matrix (True = dark module, no quiet zone)."""
    payload = text.encode("utf-8")
    version = _pick_version(len(payload))
    codewords = _encode_codewords(payload, version)
    base, func = _build_base_matrix(version)
    _place_data(base, func, codewords)

    size = len(base)
    best_mat: list[list[int]] | None = None
    best_score = 10**9
    for mask in range(8):
        cand = [row[:] for row in base]
        for r in range(size):
            for c in range(size):
                if not func[r][c] and _mask_cond(mask, r, c):
                    cand[r][c] ^= 1
        _apply_format(cand, mask)
        s = _penalty(cand)
        if s < best_score:
            best_score = s
            best_mat = cand
    assert best_mat is not None
    return [[bool(cell) for cell in row] for row in best_mat]


def render_ascii(matrix: list[list[bool]], quiet: int = 2) -> str:
    """Render a QR matrix as compact Unicode half-block text for debugging."""
    n = len(matrix)
    padded = [[False] * (n + 2 * quiet) for _ in range(quiet)]
    for row in matrix:
        padded.append([False] * quiet + row + [False] * quiet)
    padded.extend([[False] * (n + 2 * quiet) for _ in range(quiet)])
    lines = []
    for r in range(0, len(padded), 2):
        top = padded[r]
        bot = padded[r + 1] if r + 1 < len(padded) else [False] * len(top)
        line = "".join(
            "█" if t and b else "▀" if t else "▄" if b else " "
            for t, b in zip(top, bot)
        )
        lines.append(line)
    return "\n".join(lines)

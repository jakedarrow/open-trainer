"""Generate a device token, its SHA-256 hash, and a scannable QR code for OpenTrainer.

Pure-Python QR code encoder (ISO/IEC 18004 byte mode, Level M error correction,
versions 1–10) with zero third-party dependencies, rendered in the terminal using
Unicode half-block characters.
"""

import argparse
import hashlib
import secrets
import sys
from urllib.parse import urlencode, urlparse

_VERSION_SPECS = {
    1: (26, 10, 1, 16, 0, 0, ()),
    2: (44, 16, 1, 28, 0, 0, (6, 18)),
    3: (70, 26, 1, 44, 0, 0, (6, 22)),
    4: (100, 18, 2, 32, 0, 0, (6, 26)),
    5: (134, 24, 2, 43, 0, 0, (6, 30)),
    6: (172, 16, 4, 27, 0, 0, (6, 34)),
    7: (196, 18, 4, 31, 0, 0, (6, 22, 38)),
    8: (242, 22, 2, 38, 2, 39, (6, 24, 42)),
    9: (292, 22, 3, 36, 2, 37, (6, 26, 46)),
    10: (346, 26, 4, 43, 1, 44, (6, 28, 50)),
}

_FORMAT_BITS_M = (
    0x5412,
    0x5125,
    0x5E7C,
    0x5B4B,
    0x45F9,
    0x40CE,
    0x4F97,
    0x4AA0,
)

_VERSION_BITS = {
    7: 0x07C94,
    8: 0x085BC,
    9: 0x09A99,
    10: 0x0A4D3,
}


def _gf_mul(a, b):
    res = 0
    for _ in range(8):
        if b & 1:
            res ^= a
        hi = a & 0x80
        a = (a << 1) & 0xFF
        if hi:
            a ^= 0x1D
        b >>= 1
    return res


def _rs_generator(degree):
    poly = [1]
    root = 1
    for _ in range(degree):
        next_poly = [0] * (len(poly) + 1)
        for i, coeff in enumerate(poly):
            next_poly[i] ^= coeff
            next_poly[i + 1] ^= _gf_mul(coeff, root)
        poly = next_poly
        root = _gf_mul(root, 2)
    return poly


def _rs_remainder(data, ec_count):
    gen = _rs_generator(ec_count)
    rem = list(data) + [0] * ec_count
    for i in range(len(data)):
        factor = rem[i]
        if factor != 0:
            for j in range(1, len(gen)):
                rem[i + j] ^= _gf_mul(gen[j], factor)
    return rem[len(data) :]


def _choose_version(byte_len):
    for ver, spec in _VERSION_SPECS.items():
        _, _, b1, d1, b2, d2, _ = spec
        data_capacity = b1 * d1 + b2 * d2
        count_bits = 8 if ver <= 9 else 16
        needed_bits = 4 + count_bits + byte_len * 8
        if needed_bits <= data_capacity * 8:
            return ver
    raise ValueError("Payload too long for QR versions 1-10")


def _encode_data_codewords(payload_bytes, version):
    _, ec_len, b1, d1, b2, d2, _ = _VERSION_SPECS[version]
    total_data = b1 * d1 + b2 * d2
    count_bits = 8 if version <= 9 else 16

    bits = []

    def push(val, width):
        for shift in range(width - 1, -1, -1):
            bits.append((val >> shift) & 1)

    push(0b0100, 4)
    push(len(payload_bytes), count_bits)
    for b in payload_bytes:
        push(b, 8)

    cap_bits = total_data * 8
    term = min(4, cap_bits - len(bits))
    push(0, term)
    while len(bits) % 8 != 0:
        bits.append(0)

    codewords = []
    for i in range(0, len(bits), 8):
        val = 0
        for bit in bits[i : i + 8]:
            val = (val << 1) | bit
        codewords.append(val)

    pad_bytes = (0xEC, 0x11)
    pad_idx = 0
    while len(codewords) < total_data:
        codewords.append(pad_bytes[pad_idx % 2])
        pad_idx += 1

    blocks = []
    pos = 0
    for _ in range(b1):
        blocks.append(codewords[pos : pos + d1])
        pos += d1
    for _ in range(b2):
        blocks.append(codewords[pos : pos + d2])
        pos += d2

    ec_blocks = [_rs_remainder(blk, ec_len) for blk in blocks]

    interleaved = []
    max_data = max(len(b) for b in blocks)
    for i in range(max_data):
        for blk in blocks:
            if i < len(blk):
                interleaved.append(blk[i])
    for i in range(ec_len):
        for ec in ec_blocks:
            interleaved.append(ec[i])
    return interleaved


def _place_finder(grid, reserved, row, col):
    size = len(grid)
    for dr in range(-1, 8):
        for dc in range(-1, 8):
            r, c = row + dr, col + dc
            if not (0 <= r < size and 0 <= c < size):
                continue
            reserved[r][c] = True
            if 0 <= dr <= 6 and 0 <= dc <= 6:
                on_border = dr in (0, 6) or dc in (0, 6)
                in_center = 2 <= dr <= 4 and 2 <= dc <= 4
                grid[r][c] = 1 if (on_border or in_center) else 0
            else:
                grid[r][c] = 0


def _place_alignment(grid, reserved, cr, cc):
    for dr in range(-2, 3):
        for dc in range(-2, 3):
            r, c = cr + dr, cc + dc
            reserved[r][c] = True
            grid[r][c] = 1 if (max(abs(dr), abs(dc)) != 1) else 0


def _apply_format_bits(grid, mask):
    size = len(grid)
    bits = _FORMAT_BITS_M[mask]
    coords_a = [
        (8, 0),
        (8, 1),
        (8, 2),
        (8, 3),
        (8, 4),
        (8, 5),
        (8, 7),
        (8, 8),
        (7, 8),
        (5, 8),
        (4, 8),
        (3, 8),
        (2, 8),
        (1, 8),
        (0, 8),
    ]
    coords_b = [
        (size - 1, 8),
        (size - 2, 8),
        (size - 3, 8),
        (size - 4, 8),
        (size - 5, 8),
        (size - 6, 8),
        (size - 7, 8),
        (8, size - 8),
        (8, size - 7),
        (8, size - 6),
        (8, size - 5),
        (8, size - 4),
        (8, size - 3),
        (8, size - 2),
        (8, size - 1),
    ]
    for i in range(15):
        bit = (bits >> (14 - i)) & 1
        r1, c1 = coords_a[i]
        r2, c2 = coords_b[i]
        grid[r1][c1] = bit
        grid[r2][c2] = bit


def _apply_version_bits(grid, reserved, version):
    if version < 7:
        return
    size = len(grid)
    bits = _VERSION_BITS[version]
    for i in range(18):
        bit = (bits >> i) & 1
        a = i // 3
        b = size - 11 + (i % 3)
        grid[a][b] = bit
        reserved[a][b] = True
        grid[b][a] = bit
        reserved[b][a] = True


def _mask_fn(mask, r, c):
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
        return ((r * c) % 2 + (r * c) % 3) == 0
    if mask == 6:
        return ((r * c) % 2 + (r * c) % 3) % 2 == 0
    return ((r + c) % 2 + (r * c) % 3) % 2 == 0


def _penalty(grid):
    size = len(grid)
    score = 0
    for r in range(size):
        run = 1
        for c in range(1, size):
            if grid[r][c] == grid[r][c - 1]:
                run += 1
                if run == 5:
                    score += 3
                elif run > 5:
                    score += 1
            else:
                run = 1
    for c in range(size):
        run = 1
        for r in range(1, size):
            if grid[r][c] == grid[r - 1][c]:
                run += 1
                if run == 5:
                    score += 3
                elif run > 5:
                    score += 1
            else:
                run = 1
    for r in range(size - 1):
        for c in range(size - 1):
            v = grid[r][c]
            if v == grid[r][c + 1] == grid[r + 1][c] == grid[r + 1][c + 1]:
                score += 3
    dark = sum(sum(row) for row in grid)
    total = size * size
    diff = abs(dark * 20 - total * 10) // total
    score += diff * 10
    return score


def make_qr_matrix(text):
    """Return a 2D list of 0/1 modules representing an ISO/IEC 18004 QR code."""
    payload = text.encode("utf-8")
    version = _choose_version(len(payload))
    size = version * 4 + 17
    grid = [[0] * size for _ in range(size)]
    reserved = [[False] * size for _ in range(size)]

    _place_finder(grid, reserved, 0, 0)
    _place_finder(grid, reserved, 0, size - 7)
    _place_finder(grid, reserved, size - 7, 0)

    centers = _VERSION_SPECS[version][6]
    for r in centers:
        for c in centers:
            if not reserved[r][c]:
                _place_alignment(grid, reserved, r, c)

    for i in range(8, size - 8):
        if not reserved[6][i]:
            grid[6][i] = 1 if i % 2 == 0 else 0
            reserved[6][i] = True
        if not reserved[i][6]:
            grid[i][6] = 1 if i % 2 == 0 else 0
            reserved[i][6] = True

    grid[size - 8][8] = 1
    reserved[size - 8][8] = True
    for i in range(9):
        reserved[8][i] = True
        reserved[i][8] = True
    for i in range(size - 8, size):
        reserved[8][i] = True
        reserved[i][8] = True
    _apply_version_bits(grid, reserved, version)

    codewords = _encode_data_codewords(payload, version)
    bits = [(cw >> shift) & 1 for cw in codewords for shift in range(7, -1, -1)]

    bit_idx = 0
    upward = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for row in rows:
            for dc in (0, -1):
                c = col + dc
                if not reserved[row][c]:
                    grid[row][c] = bits[bit_idx] if bit_idx < len(bits) else 0
                    bit_idx += 1
        upward = not upward
        col -= 2

    best_grid = None
    best_score = None
    for mask in range(8):
        candidate = [row[:] for row in grid]
        for r in range(size):
            for c in range(size):
                if not reserved[r][c] and _mask_fn(mask, r, c):
                    candidate[r][c] ^= 1
        _apply_format_bits(candidate, mask)
        score = _penalty(candidate)
        if best_score is None or score < best_score:
            best_score = score
            best_grid = candidate
    return best_grid


def render_qr_terminal(matrix, quiet_zone=2):
    """Render a QR matrix with Unicode half-blocks (dark modules on light quiet zone)."""
    size = len(matrix)
    full = size + quiet_zone * 2
    padded = [[0] * full for _ in range(full)]
    for r in range(size):
        for c in range(size):
            padded[r + quiet_zone][c + quiet_zone] = matrix[r][c]
    lines = []
    for r in range(0, full, 2):
        top = padded[r]
        bottom = padded[r + 1] if r + 1 < full else [0] * full
        chars = []
        for t, b in zip(top, bottom, strict=True):
            if t == 0 and b == 0:
                chars.append("█")
            elif t == 1 and b == 1:
                chars.append(" ")
            elif t == 0 and b == 1:
                chars.append("▀")
            else:
                chars.append("▄")
        lines.append("".join(chars))
    return "\n".join(lines)


def normalize_server_url(raw_url):
    """Normalize a user-supplied server URL to its bare HTTPS origin."""
    parsed = urlparse(raw_url.strip())
    if (
        parsed.scheme != "https"
        or not parsed.netloc
        or parsed.username
        or parsed.password
    ):
        raise ValueError("Server URL must be an https:// URL without credentials.")
    path = parsed.path.rstrip("/")
    if path in ("", "/v1/health/batches", "/v1/status"):
        return f"https://{parsed.netloc}"
    return f"https://{parsed.netloc}{path}"


def build_pairing_uri(server_url, token):
    base = normalize_server_url(server_url)
    if len(token) < 32 or any(ch.isspace() for ch in token):
        raise ValueError("Device token must be at least 32 non-whitespace characters.")
    return "opentrainer://pair?" + urlencode({"url": base, "token": token})


def generate_token():
    return secrets.token_urlsafe(32)


def token_sha256(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Generate a device token, server hash, and QR code to pair OpenTrainer on iPhone.",
    )
    parser.add_argument(
        "--url",
        required=True,
        help="Your deployed upload server URL (e.g. https://my-trainer.onrender.com).",
    )
    parser.add_argument(
        "--token",
        default=None,
        help="Optional existing device token (at least 32 chars). If omitted, generates a fresh random token.",
    )
    parser.add_argument(
        "--no-qr",
        action="store_true",
        help="Skip printing the terminal QR code.",
    )
    args = parser.parse_args(argv)

    try:
        base_url = normalize_server_url(args.url)
        token = args.token if args.token is not None else generate_token()
        uri = build_pairing_uri(base_url, token)
    except ValueError as exc:
        print(f"trainer pair: {exc}", file=sys.stderr)
        return 2

    digest = token_sha256(token)
    print(
        "1. Set this environment variable on your upload server (never commit the raw token):"
    )
    print(f"   HEALTH_UPLOAD_TOKEN_SHA256={digest}")
    print()
    print(
        "2. Pair OpenTrainer on iPhone by scanning this QR code (or pasting the URL & token):"
    )
    print(f"   Server URL:   {base_url}")
    print(f"   Device token: {token}")
    print(f"   Pairing URI:  {uri}")
    if not args.no_qr:
        print()
        print(render_qr_terminal(make_qr_matrix(uri)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

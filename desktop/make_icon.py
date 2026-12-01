"""Draws desktop/jarvis.ico (a cyan ring on dark navy, like the Jarvis orb) without any image library.

Run once:  python desktop/make_icon.py
"""
import math
import struct
import zlib
from pathlib import Path

OUT = Path(__file__).resolve().parent / "jarvis.ico"


def _pixel(x: float, y: float, size: int) -> tuple[int, int, int, int]:
    c = size / 2
    d = math.hypot(x - c, y - c) / c                     # 0 at centre, 1 at the edge
    if d > 0.98:
        return (0, 0, 0, 0)
    edge = max(0.0, min(1.0, (0.98 - d) * size / 2))      # anti-aliased outer edge
    r, g, b = 6, 16, 30                                   # navy disc
    ring = math.exp(-((d - 0.70) / 0.06) ** 2)            # glowing cyan ring
    core = math.exp(-(d / 0.22) ** 2)                     # bright centre
    glow = min(1.0, ring + core)
    r = int(r + (40 - r) * glow)
    g = int(g + (220 - g) * glow)
    b = int(b + (255 - b) * glow)
    return (r, g, b, int(255 * edge))


def _png(size: int) -> bytes:
    rows = bytearray()
    for y in range(size):
        rows.append(0)
        for x in range(size):
            rows.extend(_pixel(x + 0.5, y + 0.5, size))
    chunk = lambda tag, data: struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))  # noqa: E731
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(rows), 9)) + chunk(b"IEND", b""))


def main() -> None:
    sizes = [16, 32, 48, 256]
    images = [_png(s) for s in sizes]
    header = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    entries = b""
    for s, img in zip(sizes, images):
        entries += struct.pack("<BBBBHHII", s % 256, s % 256, 0, 0, 1, 32, len(img), offset)
        offset += len(img)
    OUT.write_bytes(header + entries + b"".join(images))
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()

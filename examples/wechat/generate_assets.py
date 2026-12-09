"""Rebuild only our two geometric PNG illustrations using the Python standard library.

No third-party photographs, screenshots, trademarks, fonts or other source assets.
Shapes are schematic, not a rendering of Ollama's product interface.
"""

import struct
import zlib
from pathlib import Path


def png(width, height, pixel):
    def chunk(kind, data):
        return (struct.pack("!I", len(data)) + kind + data
                + struct.pack("!I", zlib.crc32(kind + data)))
    rows = b"".join(b"\0" + bytes(v for x in range(width) for v in pixel(x, y))
                    for y in range(height))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack("!2I5B", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows, 9)) + chunk(b"IEND", b""))


def rounded(x, y, left, top, width, height, radius):
    if not (left <= x < left + width and top <= y < top + height):
        return False
    cx = min(max(x, left + radius), left + width - radius - 1)
    cy = min(max(y, top + radius), top + height - radius - 1)
    return (x-cx)**2 + (y-cy)**2 <= radius**2


PAPER, INK, TEAL, CORAL = (246, 244, 237), (26, 49, 66), (33, 126, 128), (219, 116, 85)


def cover(x, y):
    color = PAPER
    if x % 48 == 0 or y % 48 == 0:
        color = (235, 234, 226)
    if (x-1015)**2 + (y-115)**2 < 175**2:
        color = (226, 237, 230)
    if rounded(x, y, 85, 90, 605, 420, 24):
        color = INK
    if rounded(x, y, 115, 120, 545, 360, 12):
        color = (255, 255, 252)
    if 150 <= x < 535 and 155 <= y < 170:
        color = CORAL
    if 150 <= x < 365 and 192 <= y < 200:
        color = (176, 190, 190)
    for row, width in enumerate((330, 390, 270)):
        yy = 245 + row*64
        if rounded(x, y, 150, yy, 100, 32, 8):
            color = TEAL
        if rounded(x, y, 270, yy, width-115, 32, 8):
            color = (222, 236, 231)
    for i in range(3):
        yy = 210 + i*105
        if rounded(x, y, 785, yy, 285, 73, 15):
            color = TEAL if i != 1 else CORAL
        for j in range(i+1):
            if rounded(x, y, 815+j*50, yy+24, 30, 25, 5):
                color = PAPER
    if 720 <= x < 760 and 294 <= y < 306:
        color = INK
    return color


def flow(x, y):
    color = PAPER
    for i in range(3):
        left = 28 + i*263
        if rounded(x, y, left, 45, 217, 190, 15):
            color = INK if i == 2 else TEAL
        if i == 0:
            for row, width in enumerate((145, 110, 145, 80)):
                if left+28 <= x < left+28+width and 80+row*32 <= y < 90+row*32:
                    color = PAPER
        elif i == 1:
            for row in range(3):
                if rounded(x, y, left+25, 75+row*45, 55, 26, 4):
                    color = CORAL
                if rounded(x, y, left+95, 75+row*45, 95, 26, 4):
                    color = PAPER
        elif ((left+49 <= x <= left+164 and abs(y-(210-(x-left)*0.70)) < 7)
              or (left+37 <= x <= left+77 and abs(y-(85+(x-left)*0.85)) < 7)):
            color = (125, 205, 168)
        if i < 2 and left+230 <= x < left+250 and 132 <= y < 143:
            color = CORAL
    return color


if __name__ == "__main__":
    out = Path(__file__).parent / "assets"
    out.mkdir(exist_ok=True)
    (out / "cover.png").write_bytes(png(1200, 600, cover))
    (out / "flow.png").write_bytes(png(800, 280, flow))

"""Draw a title onto a cover PNG with the system FreeType library.

No Python image package is imported. Glyph memory is read only after the
slot's format tag is the FreeType BITMAP tag, and the bitmap is copied out
before the next character replaces it.
"""

import ctypes
import ctypes.util
import hashlib
import os
import struct
import zlib
from pathlib import Path

from .safety import WorkflowError


_WIDTH = 900
_HEIGHT = 500
_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSerifCJK-Regular.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/Library/Fonts/Arial Unicode.ttf",
)
# FT_GLYPH_FORMAT_BITMAP is the fourcc 'bits'. On little-endian the bytes are 'stib'.
_BITMAP_TAG = 0x62697473
_FT_LOAD_RENDER = 4


def _library():
    name = ctypes.util.find_library("freetype") or "/lib/x86_64-linux-gnu/libfreetype.so.6"
    try:
        lib = ctypes.CDLL(name)
    except OSError:
        raise WorkflowError("cover_font_unavailable") from None
    lib.FT_Init_FreeType.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
    lib.FT_Init_FreeType.restype = ctypes.c_int
    lib.FT_New_Face.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long,
                                ctypes.POINTER(ctypes.c_void_p)]
    lib.FT_New_Face.restype = ctypes.c_int
    lib.FT_Set_Pixel_Sizes.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint]
    lib.FT_Set_Pixel_Sizes.restype = ctypes.c_int
    lib.FT_Load_Char.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int]
    lib.FT_Load_Char.restype = ctypes.c_int
    lib.FT_Done_Face.argtypes = [ctypes.c_void_p]
    lib.FT_Done_Face.restype = ctypes.c_int
    lib.FT_Done_FreeType.argtypes = [ctypes.c_void_p]
    lib.FT_Done_FreeType.restype = ctypes.c_int
    return lib


def _font_path():
    raw = os.environ.get("WECHAT_STUDIO_FONT", "")
    if not isinstance(raw, str) or any(char in raw for char in "\x00\n\r"):
        raise WorkflowError("cover_font_unavailable")
    candidates = [raw.strip()] if raw.strip() else []
    candidates.extend(_FONT_CANDIDATES)
    for item in candidates:
        path = Path(item)
        if path.is_symlink():
            continue
        if path.is_file():
            return path
    raise WorkflowError("cover_font_unavailable")


def _i32(address):
    return int.from_bytes(ctypes.string_at(address, 4), "little", signed=True)


def _u32(address):
    return int.from_bytes(ctypes.string_at(address, 4), "little", signed=False)


def _u64(address):
    return int.from_bytes(ctypes.string_at(address, 8), "little", signed=False)


def _glyph(face, code):
    """Copy one rendered glyph. The FreeType slot is overwritten on the next load."""
    slot = _u64(face + 19 * 8)
    if slot < 0x10000:
        raise WorkflowError("cover_font_unavailable")
    if _u32(slot + 144) != _BITMAP_TAG:
        raise WorkflowError("cover_font_unavailable")
    rows = _i32(slot + 152)
    width = _i32(slot + 156)
    pitch = _i32(slot + 160)
    if not -512 <= pitch <= 512 or not 0 <= rows <= 256 or not 0 <= width <= 256:
        raise WorkflowError("cover_font_unavailable")
    bitmap = b""
    if rows and width and pitch:
        buffer = _u64(slot + 168)
        if buffer < 0x10000:
            raise WorkflowError("cover_font_unavailable")
        bitmap = ctypes.string_at(buffer, rows * abs(pitch))
    advance = int.from_bytes(ctypes.string_at(slot + 128, 8), "little", signed=True)
    pixels = advance >> 6
    if not 1 <= pixels <= 128:
        pixels = max(width, 1) + 2
    return {"rows": rows, "width": width, "pitch": pitch, "bitmap": bitmap,
            "left": _i32(slot + 192), "top": _i32(slot + 196), "advance": pixels,
            "code": code}


def _png(rows):
    raw = b"".join(b"\x00" + bytes(row) for row in rows)

    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", _WIDTH, _HEIGHT, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def _wrap(glyphs):
    limit = _WIDTH - 120
    lines, current, used = [], [], 0
    for glyph in glyphs:
        if current and used + glyph["advance"] > limit:
            lines.append(current)
            current, used = [glyph], glyph["advance"]
        else:
            current.append(glyph)
            used += glyph["advance"]
    if current:
        lines.append(current)
    return lines[:3]


def _blit(rows, glyph, origin_x, baseline, ink):
    pitch = glyph["pitch"]
    if not glyph["bitmap"] or pitch == 0:
        return False
    drawn = False
    for gy in range(glyph["rows"]):
        source = gy * pitch if pitch > 0 else (glyph["rows"] - 1 - gy) * abs(pitch)
        py = baseline - glyph["top"] + gy
        if not 0 <= py < _HEIGHT:
            continue
        row = rows[py]
        for gx in range(glyph["width"]):
            alpha = glyph["bitmap"][source + gx]
            if alpha == 0:
                continue
            px = origin_x + glyph["left"] + gx
            if not 0 <= px < _WIDTH:
                continue
            start = px * 3
            for channel in range(3):
                row[start + channel] = (row[start + channel] * (255 - alpha)
                                        + ink[channel] * alpha) // 255
            drawn = True
    return drawn


def render_title_cover(title):
    """Return a 900×500 RGB PNG whose picture is the title, not a solid block."""
    if not isinstance(title, str) or not title.strip():
        raise WorkflowError("cover_title_required")
    text = title.strip()[:32]
    font = _font_path()
    lib = _library()
    library = ctypes.c_void_p()
    face = ctypes.c_void_p()
    if lib.FT_Init_FreeType(ctypes.byref(library)) != 0:
        raise WorkflowError("cover_font_unavailable")
    try:
        if lib.FT_New_Face(library, str(font).encode(), 0, ctypes.byref(face)) != 0:
            raise WorkflowError("cover_font_unavailable")
        try:
            if lib.FT_Set_Pixel_Sizes(face, 0, 48) != 0:
                raise WorkflowError("cover_font_unavailable")
            glyphs = []
            for char in text:
                if lib.FT_Load_Char(face, ord(char), _FT_LOAD_RENDER) != 0:
                    continue
                glyphs.append(_glyph(face.value, ord(char)))
            if not glyphs:
                raise WorkflowError("cover_font_unavailable")
            digest = hashlib.sha256(text.encode()).digest()
            background = (32 + digest[0] % 48, 48 + digest[1] % 40, 64 + digest[2] % 48)
            rows = [bytearray(bytes(background) * _WIDTH) for _ in range(_HEIGHT)]
            lines = _wrap(glyphs)
            line_height = 64
            block = line_height * len(lines)
            baseline = (_HEIGHT - block) // 2 + 48
            ink = (248, 246, 240)
            drawn = False
            for line in lines:
                width = sum(item["advance"] for item in line)
                pen = max(48, (_WIDTH - width) // 2)
                for glyph in line:
                    drawn = _blit(rows, glyph, pen, baseline, ink) or drawn
                    pen += glyph["advance"]
                baseline += line_height
            if not drawn:
                raise WorkflowError("cover_font_unavailable")
            return _png(rows)
        finally:
            lib.FT_Done_Face(face)
    finally:
        lib.FT_Done_FreeType(library)

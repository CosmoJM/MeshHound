"""Just enough PNG reading and GIF writing to turn browser screenshots into the README's outage demo (T-505).

Pure Python, so making the demo needs nothing beyond the browser tests' own extras. Frames share one palette: the
255 most common colours over all frames, and each other colour is drawn as the nearest of those.
"""

from __future__ import annotations

import struct
import zlib
from collections import Counter

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def read_png(data: bytes) -> tuple[int, int, list[tuple[int, int, int]]]:
    """(width, height, RGB pixels row by row) of an 8-bit RGB or RGBA PNG without interlacing."""
    if not data.startswith(PNG_SIGNATURE):
        raise ValueError("not a PNG")
    pos, idat = 8, b""
    width = height = depth = ctype = 0
    while pos < len(data):
        size, kind = struct.unpack(">I4s", data[pos : pos + 8])
        body = data[pos + 8 : pos + 8 + size]
        if kind == b"IHDR":
            width, height, depth, ctype, _, _, interlace = struct.unpack(">IIBBBBB", body)
            if depth != 8 or ctype not in (2, 6) or interlace:
                raise ValueError("only 8-bit RGB or RGBA PNGs without interlacing")
        elif kind == b"IDAT":
            idat += body
        pos += 12 + size
    bpp = 3 if ctype == 2 else 4
    raw = zlib.decompress(idat)
    stride = width * bpp
    prev = bytearray(stride)
    pixels = []
    for y in range(height):
        start = y * (stride + 1)
        kind, line = raw[start], bytearray(raw[start + 1 : start + 1 + stride])
        for i in range(stride):
            a = line[i - bpp] if i >= bpp else 0
            b = prev[i]
            c = prev[i - bpp] if i >= bpp else 0
            if kind == 1:
                line[i] = (line[i] + a) & 0xFF
            elif kind == 2:
                line[i] = (line[i] + b) & 0xFF
            elif kind == 3:
                line[i] = (line[i] + (a + b) // 2) & 0xFF
            elif kind == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 0xFF
        pixels.extend(tuple(line[i : i + 3]) for i in range(0, stride, bpp))
        prev = line
    return width, height, pixels


def palette_for(frames: list[list[tuple[int, int, int]]]) -> list[tuple[int, int, int]]:
    counts: Counter = Counter()
    for f in frames:
        counts.update(f)
    return [c for c, _ in counts.most_common(256)]


def indexer(palette: list[tuple[int, int, int]]):
    """A function from an RGB colour to the index of its nearest palette colour (remembered per colour)."""
    known = {c: i for i, c in enumerate(palette)}

    def index(c: tuple[int, int, int]) -> int:
        i = known.get(c)
        if i is None:
            r, g, b = c
            i = min(
                range(len(palette)),
                key=lambda k: (palette[k][0] - r) ** 2 + (palette[k][1] - g) ** 2 + (palette[k][2] - b) ** 2,
            )
            known[c] = i
        return i

    return index


def lzw(indices: list[int], min_size: int = 8) -> bytes:
    """GIF's variable-length LZW, packed least significant bit first into sub-blocks of at most 255 bytes."""
    clear, end = 1 << min_size, (1 << min_size) + 1
    out = bytearray()
    acc = nbits = 0

    def put(code: int, size: int) -> None:
        nonlocal acc, nbits
        acc |= code << nbits
        nbits += size
        while nbits >= 8:
            out.append(acc & 0xFF)
            acc >>= 8
            nbits -= 8

    table: dict[tuple[int, int], int] = {}
    size, nxt = min_size + 1, end + 1
    put(clear, size)
    prefix = indices[0]
    for k in indices[1:]:
        code = table.get((prefix, k))
        if code is not None:
            prefix = code
            continue
        put(prefix, size)
        if nxt < 4096:
            table[(prefix, k)] = nxt
            if nxt == 1 << size and size < 12:
                size += 1
            nxt += 1
        else:  # the table is full: start again
            put(clear, size)
            table.clear()
            size, nxt = min_size + 1, end + 1
        prefix = k
    put(prefix, size)
    put(end, size)
    if nbits:
        out.append(acc & 0xFF)
    blocks = b"".join(bytes([len(out[i : i + 255])]) + out[i : i + 255] for i in range(0, len(out), 255))
    return bytes([min_size]) + blocks + b"\0"


def write_gif(frames: list[tuple[int, int, list[tuple[int, int, int]]]], delays_cs: list[int]) -> bytes:
    """An endlessly looping GIF of same-size RGB frames, each shown for its delay in hundredths of a second."""
    width, height = frames[0][0], frames[0][1]
    if any((w, h) != (width, height) for w, h, _ in frames):
        raise ValueError("every frame must be the same size")
    palette = palette_for([p for _, _, p in frames])
    palette += [(0, 0, 0)] * (256 - len(palette))
    index = indexer(palette)
    out = bytearray(b"GIF89a" + struct.pack("<HHBBB", width, height, 0xF7, 0, 0))
    out += b"".join(bytes(c) for c in palette)
    out += b"\x21\xff\x0bNETSCAPE2.0\x03\x01\x00\x00\x00"  # loop for ever
    for (_, _, pixels), delay in zip(frames, delays_cs, strict=True):
        out += b"\x21\xf9\x04\x00" + struct.pack("<H", delay) + b"\x00\x00"
        out += b"\x2c" + struct.pack("<HHHHB", 0, 0, width, height, 0)
        out += lzw([index(c) for c in pixels])
    return bytes(out + b"\x3b")

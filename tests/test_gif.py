"""The PNG reader and GIF writer behind the README's outage demo (T-505), checked against a decoder written from the
GIF89a specification."""

import random
import struct
import zlib

import pytest

from tests.gif import lzw, read_png, write_gif


def unlzw(data: bytes) -> list[int]:
    min_size, pos, stream = data[0], 1, b""
    while data[pos]:
        stream += data[pos + 1 : pos + 1 + data[pos]]
        pos += 1 + data[pos]
    clear, end = 1 << min_size, (1 << min_size) + 1
    bits = int.from_bytes(stream, "little")
    at, out = 0, []
    size, nxt, prev, table = min_size + 1, end + 1, None, {}
    while True:
        code = (bits >> at) & ((1 << size) - 1)
        at += size
        if code == clear:
            size, nxt, prev = min_size + 1, end + 1, None
            table = {i: [i] for i in range(clear)}
            continue
        if code == end:
            return out
        if prev is None:
            entry = table[code]
        else:
            entry = table[code] if code < nxt else table[prev] + table[prev][:1]
            if nxt < 4096:
                table[nxt] = table[prev] + entry[:1]
                nxt += 1
                if nxt == 1 << size and size < 12:
                    size += 1
        out += entry
        prev = code


@pytest.mark.parametrize("n, colours", [(1, 1), (7, 3), (5000, 2), (70000, 256)])
def test_lzw_round_trips(n, colours):
    rng = random.Random(n)
    runs = []
    while len(runs) < n:  # screenshots are long runs of one colour with some detail
        runs += [rng.randrange(colours)] * rng.choice((1, 1, 2, 9, 40))
    data = runs[:n]
    assert unlzw(lzw(data)) == data


def png(width, height, rows, filt=0, alpha=False):
    bpp = 4 if alpha else 3
    raw = b"".join(bytes([filt]) + bytes(r) for r in rows)
    assert all(len(r) == width * bpp for r in rows)

    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6 if alpha else 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def test_png_reading_with_and_without_filters():
    assert read_png(png(2, 1, [[1, 2, 3, 4, 5, 6]])) == (2, 1, [(1, 2, 3), (4, 5, 6)])
    assert read_png(png(1, 2, [[9, 9, 9, 255], [1, 1, 1, 255]], alpha=True))[2] == [(9, 9, 9), (1, 1, 1)]
    # Sub filter: each byte adds the one a pixel before it
    assert read_png(png(2, 1, [[10, 20, 30, 1, 1, 1]], filt=1))[2] == [(10, 20, 30), (11, 21, 31)]
    # Up filter: each byte adds the one above it
    assert read_png(png(1, 2, [[5, 5, 5], [1, 2, 3]], filt=2))[2] == [(5, 5, 5), (6, 7, 8)]
    with pytest.raises(ValueError):
        read_png(b"GIF89a")


def test_a_gif_with_two_frames_and_their_delays():
    red, navy = (220, 40, 40), (14, 30, 60)
    a = (3, 2, [red, red, navy, navy, navy, red])
    b = (3, 2, [navy] * 6)
    gif = write_gif([a, b], [150, 300])
    assert gif.startswith(b"GIF89a") and gif.endswith(b"\x3b")
    assert struct.unpack("<HH", gif[6:10]) == (3, 2)
    palette = [tuple(gif[13 + 3 * i : 16 + 3 * i]) for i in range(256)]
    assert b"NETSCAPE2.0" in gif
    frames, pos = [], gif.index(b"\x21\xf9")
    while gif[pos] == 0x21:
        delay = struct.unpack("<H", gif[pos + 4 : pos + 6])[0]
        pos += 8  # graphics control extension
        assert gif[pos] == 0x2C
        pos += 10
        start = pos
        pos += 1
        while gif[pos]:
            pos += 1 + gif[pos]
        pos += 1
        frames.append((delay, [palette[i] for i in unlzw(gif[start:pos])]))
    assert frames == [(150, a[2]), (300, b[2])]


def test_frames_must_match_in_size():
    with pytest.raises(ValueError):
        write_gif([(1, 1, [(0, 0, 0)]), (2, 1, [(0, 0, 0)] * 2)], [1, 1])

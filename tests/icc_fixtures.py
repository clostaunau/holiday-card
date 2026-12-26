"""A minimal Display P3 ICC profile, built from published numbers (#209)."""

from __future__ import annotations

import struct

# Display P3 colorants adapted to D50, and the sRGB transfer curve (ICC type 3).
_COLORANTS = {
    b"rXYZ": (0.515102, 0.241196, -0.001053),
    b"gXYZ": (0.291965, 0.692245, 0.041885),
    b"bXYZ": (0.157153, 0.066559, 0.784073),
}
_D50 = (0.9642, 1.0, 0.8249)
_CURVE = (2.4, 1 / 1.055, 0.055 / 1.055, 1 / 12.92, 0.04045)


def _s15(*values: float) -> bytes:
    return b"".join(struct.pack(">i", round(v * 65536)) for v in values)


def _mluc(text: str) -> bytes:
    raw = text.encode("utf-16-be")
    return b"mluc" + struct.pack(">IIIHHII", 0, 1, 12, 0x656E, 0x5553, len(raw), 28) + raw


def display_p3_profile() -> bytes:
    """An ICC v4 RGB display profile with the Display P3 primaries."""
    curve = b"para" + struct.pack(">IHH", 0, 3, 0) + _s15(*_CURVE)
    tags: dict[bytes, bytes] = {
        b"desc": _mluc("Test Display P3"),
        b"cprt": _mluc("CC0"),
        b"wtpt": b"XYZ " + bytes(4) + _s15(*_D50),
        **{name: b"XYZ " + bytes(4) + _s15(*xyz) for name, xyz in _COLORANTS.items()},
        b"rTRC": curve, b"gTRC": curve, b"bTRC": curve,
    }
    table, body = b"", b""
    offset = 128 + 4 + 12 * len(tags)
    for name, data in tags.items():
        data += bytes(-len(data) % 4)
        table += name + struct.pack(">II", offset + len(body), len(data))
        body += data
    size = offset + len(body)
    header = (
        struct.pack(">I", size) + bytes(4) + struct.pack(">I", 0x04300000)
        + b"mntrRGB XYZ " + struct.pack(">6H", 2026, 1, 1, 0, 0, 0) + b"acsp"
        + bytes(28) + _s15(*_D50) + bytes(48)
    )
    assert len(header) == 128
    return header + struct.pack(">I", len(tags)) + table + body


def p3_to_srgb(rgb: tuple[int, int, int]) -> tuple[int, int, int]:
    """The sRGB value of a Display P3 colour inside the sRGB gamut, by the published matrix."""
    def linear(v: float) -> float:
        return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4

    def encoded(v: float) -> int:
        v = min(1.0, max(0.0, v))
        return round(255 * (v * 12.92 if v <= 0.0031308 else 1.055 * v ** (1 / 2.4) - 0.055))

    r, g, b = (linear(v / 255) for v in rgb)
    return (
        encoded(1.2249401 * r - 0.2249404 * g),
        encoded(-0.0420569 * r + 1.0420571 * g),
        encoded(-0.0196376 * r - 0.0786361 * g + 1.0982735 * b),
    )

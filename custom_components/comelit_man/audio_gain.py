"""G.711 A-law volume scaling for the entrance audio.

The 6701W's entrance audio is very quiet (captured 2026-12-17: median
-59 dBFS, peaks -34 dBFS).  audioop is gone in Python 3.13, so the gain is a
256-entry translate table: decode each A-law code, scale, clamp, re-encode.
"""

from __future__ import annotations


def alaw_decode(byte: int) -> int:
    """Decode one G.711 A-law byte to a 16-bit linear sample."""
    byte ^= 0x55
    exponent = (byte >> 4) & 0x07
    mantissa = byte & 0x0F
    value = (mantissa << 4) + 8 if exponent == 0 else ((mantissa << 4) + 0x108) << (exponent - 1)
    return value if byte & 0x80 else -value


def alaw_encode(sample: int) -> int:
    """Encode one 16-bit linear sample as a G.711 A-law byte."""
    sign = 0x80 if sample >= 0 else 0x00
    magnitude = min(abs(sample), 32767) >> 3
    if magnitude < 32:
        code = magnitude >> 1
    else:
        exponent = magnitude.bit_length() - 5
        code = (exponent << 4) | ((magnitude >> exponent) & 0x0F)
    return (code | sign) ^ 0x55


def alaw_gain_table(gain: float) -> bytes:
    """Return a 256-byte translate table that scales A-law audio by gain."""
    return bytes(alaw_encode(max(-32768, min(32767, round(alaw_decode(b) * gain)))) for b in range(256))


def alaw_gain_table_db(gain_db: float) -> bytes | None:
    """Return the translate table for gain_db, or None for 0 dB (no change)."""
    if gain_db == 0:
        return None
    return alaw_gain_table(10 ** (gain_db / 20))

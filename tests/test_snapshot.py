"""Tests for choosing the ring picture."""

from __future__ import annotations

import io
from unittest.mock import patch

import pytest
from PIL import Image

from custom_components.comelit_man.snapshot import BLACK_THRESHOLD, capture_best_frame, score_jpeg

MODULE = "custom_components.comelit_man.snapshot"


def _jpeg(pixels) -> bytes:
    image = Image.new("L", (32, 32))
    image.putdata(pixels)
    buf = io.BytesIO()
    image.save(buf, "JPEG")
    return buf.getvalue()


class TestScore:
    def test_black_is_below_the_threshold(self):
        assert score_jpeg(_jpeg([0] * 1024)) < BLACK_THRESHOLD

    def test_a_picture_is_above_it(self):
        assert score_jpeg(_jpeg([i // 4 % 256 for i in range(1024)])) > BLACK_THRESHOLD

    def test_unreadable(self):
        assert score_jpeg(b"not a jpeg") == -1.0


async def _capture(frames: list[bytes | None]) -> list[bytes]:
    """Run over scripted frames, scored by their first byte; the call ends after them."""
    left = list(frames)
    stored: list[bytes] = []
    with patch(f"{MODULE}.score_jpeg", side_effect=lambda f: float(f[0])), patch(f"{MODULE}.SNAPSHOT_POLL", 0):
        await capture_best_frame(lambda: left.pop(0), lambda: bool(left), stored.append)
    return stored


class TestCapture:
    @pytest.mark.parametrize(
        ("frames", "stored"),
        [
            ([b"\x01", None, b"\x20"], [b"\x20"]),  # black first frame held back
            ([b"\x20", b"\x21", b"\x40", b"\x10"], [b"\x20", b"\x40"]),  # only clear improvements
            ([b"\x01", b"\x03", b"\x02"], [b"\x03"]),  # dark scene: the best of them, once
            ([None, None], []),
            ([], []),
        ],
    )
    async def test_frames(self, frames, stored):
        assert await _capture(frames) == stored

    async def test_stops_after_the_window(self):
        stored: list[bytes] = []
        with patch(f"{MODULE}.SNAPSHOT_WINDOW", 0.03), patch(f"{MODULE}.SNAPSHOT_POLL", 0.01):
            await capture_best_frame(lambda: None, lambda: True, stored.append)
        assert stored == []

"""Tests for the door-audio A-law gain helpers and RTSP server gain."""

from __future__ import annotations

from custom_components.comelit_man.audio_gain import (
    alaw_decode,
    alaw_encode,
    alaw_gain_table,
    alaw_gain_table_db,
)
from custom_components.comelit_man.const import DEFAULT_DOOR_AUDIO_GAIN
from custom_components.comelit_man.rtsp_server import LocalRtspServer


class TestAlawGain:
    """A-law codec helpers behind the door-audio boost."""

    def test_encode_decode_round_trip(self):
        assert all(alaw_encode(alaw_decode(b)) == b for b in range(256))

    def test_unity_gain_is_identity(self):
        assert alaw_gain_table(1.0) == bytes(range(256))

    def test_zero_db_means_no_table(self):
        assert alaw_gain_table_db(0) is None

    def test_db_converts_to_linear(self):
        assert alaw_gain_table_db(20) == alaw_gain_table(10.0)

    def test_gain_scales_quiet_samples(self):
        table = alaw_gain_table(4.0)
        for code in (0xD4, 0xD7, 0x5D):
            before = alaw_decode(code)
            after = alaw_decode(table[code])
            assert abs(after - 4 * before) <= abs(before)

    def test_gain_clamps_full_scale(self):
        loudest = max(range(256), key=alaw_decode)
        assert alaw_gain_table(4.0)[loudest] == loudest


class TestRtspServerGain:
    """LocalRtspServer applies the configured gain to entrance audio."""

    def test_default_gain_applied(self):
        server = LocalRtspServer()
        payload = bytes(range(160))
        assert server._apply_audio_gain(payload) == payload.translate(alaw_gain_table_db(DEFAULT_DOOR_AUDIO_GAIN))

    def test_set_gain_db(self):
        server = LocalRtspServer()
        server.set_audio_gain_db(12)
        payload = bytes(range(160))
        assert server._apply_audio_gain(payload) == payload.translate(alaw_gain_table_db(12))

    def test_zero_gain_passes_unchanged(self):
        server = LocalRtspServer()
        server.set_audio_gain_db(0)
        payload = bytes(range(160))
        assert server._apply_audio_gain(payload) is payload

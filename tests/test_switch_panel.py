"""Hanging up our own call, and moving to the next entrance panel (issue #5)."""

from __future__ import annotations

import asyncio
import struct
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.comelit_man.button import ComelitSwitchPanelButton
from custom_components.comelit_man.coordinator import ComelitLocalCoordinator
from custom_components.comelit_man.protocol import encode_release, encode_rtpc_link, encode_video_close
from custom_components.comelit_man.video_call import VideoCallSession, _ack_for

OUR = "SB0000061"
ENTRANCE = "SB100001"
TAIL = b"\xff\xff\xff\xff" + OUR.encode() + b"\x00" + ENTRANCE.encode() + b"\x00\x00"
CONN = 0x1000BA61  # wire bytes 61 ba 00 10; the panel answers on e1 ba


def _counter(conn: str) -> int:
    return struct.unpack("<I", bytes.fromhex(conn))[0]


def _session(*, placed: bool = True, media: tuple[int, int] | None = (0x4353, 0x4354)) -> VideoCallSession:
    client = MagicMock(connected=True, send_binary=AsyncMock())
    config = MagicMock(apt_address="SB000006", apt_subaddress=1, caller_address=ENTRANCE)
    session = VideoCallSession(client, config, rtsp_server=MagicMock())
    session._call_placed = placed
    session._media_ids = media
    session._call_counter = CONN
    return session


def _sent(session: VideoCallSession) -> list[bytes]:
    return [c.args[1] for c in session._client.send_binary.await_args_list]


class TestHangUpFrames:
    """Byte-identical to the Android app on a 6741W (2026-12-28), addresses aside."""

    def test_release(self):
        frame = encode_release(OUR, ENTRANCE, _counter("61ba9795"))
        assert frame == bytes.fromhex("401861ba97950003000e0000") + TAIL

    def test_audio_close(self):
        frame = encode_rtpc_link(OUR, ENTRANCE, 0x4353, _counter("61ba9895"), refresh=True)
        assert frame == bytes.fromhex("401861ba9895000a001198020000000053430000") + TAIL

    def test_video_close(self):
        frame = encode_video_close(OUR, ENTRANCE, 0x4354, _counter("61ba9995"))
        assert frame == bytes.fromhex("601861ba9995001a00119402000000005443") + bytes(18) + TAIL


class TestHangUp:
    async def test_stop_hangs_up_our_call(self):
        session = _session()
        session._peer_ack = 0x95
        await session.stop()

        sent = _sent(session)
        assert [f[:2] for f in sent] == [b"\x40\x18", b"\x40\x18", b"\x60\x18"]
        assert [f[4] for f in sent] == [1, 2, 3]  # consecutive sequence numbers
        assert {f[2:4] for f in sent} == {b"\x61\xba"}
        assert {f[5] for f in sent} == {0x95}
        assert session._ended_conn == b"\xe1\xba"

    @pytest.mark.parametrize(("ack", "expected"), [("38", [0x38, 0x39, 0x3A]), ("ff", [0xFF, 0x00, 0x01])])
    async def test_uses_the_sequence_the_panel_expects(self, ack, expected):
        """6701W, 2026-12-29: we were at 39 while the panel still waited for 38."""
        session = _session()
        session._call_counter = _counter("c775396b")
        session._note_peer_frame(bytes.fromhex(f"001847756e{ack}0000"))
        await session.stop()
        sent = _sent(session)
        assert [f[4] for f in sent] == expected
        assert {f[2:4] for f in sent} == {b"\xc7\x75"}

    async def test_only_once(self):
        session = _session()
        await session.stop()
        await session.stop()
        assert len(_sent(session)) == 3

    async def test_a_ring_is_never_hung_up(self):
        session = _session(placed=False)
        session._inbound = True
        await session.stop()
        assert _sent(session) == []

    async def test_without_media_the_release_closes_the_connection(self):
        session = _session(media=None)
        await session.stop()
        (frame,) = _sent(session)
        assert frame[:2] == b"\x60\x18"
        assert frame[8:11] == b"\x00\x0e\x00"

    async def test_dead_connection_is_skipped(self):
        session = _session()
        session._client.connected = False
        await session.stop()
        assert _sent(session) == []

    async def test_a_failed_send_does_not_break_stop(self):
        session = _session()
        session._client.send_binary.side_effect = OSError("gone")
        await session.stop()
        assert not session.active

    async def test_no_answer_frame_after_hanging_up(self):
        session = _session()
        await session.stop()
        session._client.send_binary.reset_mock()
        await session._send_answer_sequence(session._client, MagicMock(), OUR, ENTRANCE, "SB000006", 0, 0)
        session._client.send_binary.assert_not_awaited()


class TestKeepaliveProbe:
    """The panel's check 20 s into a call (6701W, 2026-12-30)."""

    @pytest.mark.parametrize(
        ("frame", "ack"),
        [
            # empty: our own seq, and the panel's seq as it is
            ("4018245b6d390000", "a45b396d"),
            # with data: counted
            ("4018245b6d39000a", "a45b396e"),
            # our connection id without the top bit: the reply still names it
            ("4018c75b6d390000", "475b396d"),
        ],
    )
    def test_ack(self, frame, ack):
        assert _ack_for(bytes.fromhex(frame)) == _counter(ack)


class TestDoorInOurCall:
    async def test_uses_the_sequence_the_panel_expects(self):
        session = _session()
        session._active = True
        session._call_counter = _counter("a45b3a6e")
        session._note_peer_frame(bytes.fromhex("0018245b6d390000"))
        await session.async_open_door_on_ctpp(OUR, ENTRANCE, 1)
        # A second press before the panel acked the first counts on.
        await session.async_open_door_on_ctpp(OUR, ENTRANCE, 1)
        assert [f[2:5].hex() for f in _sent(session)] == ["a45b39", "a45b3a"]

    async def test_a_ring_keeps_its_own_count(self):
        session = _session()
        session._active = True
        session._inbound = True
        session._call_counter = _counter("a45b3a6e")
        session._peer_expects = 0x39
        await session.async_open_door_on_ctpp(OUR, ENTRANCE, 1)
        assert _sent(session)[0][4] == 0x3B


class TestAnsweredRing:
    def _ring(self) -> VideoCallSession:
        session = _session(placed=False, media=None)
        session._active = True
        session._inbound = True
        session._rtp_receiver = MagicMock(stop=AsyncMock())
        return session

    async def test_is_hung_up_with_a_single_frame(self):
        session = self._ring()
        session._drain_answer_reply = AsyncMock(return_value=True)
        assert await session.answer_inbound(wait_audio=False)
        session._client.send_binary.reset_mock()
        await session.stop()
        (frame,) = _sent(session)
        assert frame[:2] == b"\x60\x18"
        assert frame[2:4] == b"\x61\xba"
        assert frame[8:11] == b"\x00\x0e\x00"
        assert frame.endswith(b"SB0000061\x00SB000006\x00\x00")

    async def test_not_when_the_answer_was_not_accepted(self):
        session = self._ring()
        session._drain_answer_reply = AsyncMock(return_value=False)
        assert not await session.answer_inbound(wait_audio=False)
        session._client.send_binary.reset_mock()
        await session.stop()
        assert _sent(session) == []

    async def test_not_after_the_panel_ended_it(self):
        session = self._ring()
        session._call_placed = True
        release = bytes.fromhex("4018e1ba10010003000e0000")
        assert await session._handle_inbound_release(session._client, MagicMock(), release, OUR, ENTRANCE)
        session._client.send_binary.reset_mock()
        await session.stop()
        assert _sent(session) == []


class TestNextCall:
    async def test_frames_of_the_old_call_are_skipped(self):
        old = _session()
        await old.stop()
        new = VideoCallSession(old._client, old._config, previous=old)
        new._call_counter = _counter("2303ef5a")
        frames = [
            bytes.fromhex("0018e1ba95990000"),
            bytes.fromhex("4018e1ba96990008000300490027"),
            bytes.fromhex("2018e1ba959a0000"),
            bytes.fromhex("4018a3035af10002000c"),
        ]
        old._client.read_response = AsyncMock(side_effect=frames)
        assert await new._read_ctpp(old._client, MagicMock()) == frames[3]
        assert new._peer_ack == 0x5B

    async def test_a_first_call_skips_nothing(self):
        session = _session()
        frame = bytes.fromhex("0018e1ba95990000")
        session._client.read_response = AsyncMock(return_value=frame)
        assert await session._read_ctpp(session._client, MagicMock()) == frame

    async def test_other_connections_do_not_change_our_ack(self):
        session = _session()
        session._note_peer_frame(bytes.fromhex("6018b356d3f300100041"))
        assert session._peer_ack is None

    def test_gap_is_logged(self, caplog):
        session = _session()
        session._previous_hung_up_at = time.monotonic()
        with caplog.at_level("INFO"):
            session._log_called_again()
        assert "Called the entrance again 0.0" in caplog.text


def _coordinator(session):
    coord = ComelitLocalCoordinator.__new__(ComelitLocalCoordinator)
    coord._video_start_lock = asyncio.Lock()
    coord._video_session = session
    coord.async_start_video = AsyncMock()
    return coord


class TestSwitchPanel:
    @pytest.mark.parametrize("session", [None, MagicMock(inbound=False, active=True)])
    async def test_calls_the_entrance(self, session):
        coord = _coordinator(session)
        await coord.async_switch_panel()
        coord.async_start_video.assert_awaited_once_with(by_user=True)

    async def test_a_ring_is_not_dropped(self):
        coord = _coordinator(MagicMock(inbound=True, active=True))
        await coord.async_switch_panel()
        coord.async_start_video.assert_not_awaited()

    async def test_ignored_while_a_call_starts(self):
        coord = _coordinator(None)
        async with coord._video_start_lock:
            await coord.async_switch_panel()
        coord.async_start_video.assert_not_awaited()

    async def test_button(self):
        coordinator = MagicMock(async_switch_panel=AsyncMock())
        button = ComelitSwitchPanelButton(coordinator, "entry")
        button.coordinator = coordinator
        assert button._attr_unique_id == "entry_switch_panel"
        await button.async_press()
        coordinator.async_switch_panel.assert_awaited_once_with()
        coordinator.async_switch_panel.side_effect = RuntimeError("no")
        await button.async_press()  # logged, not raised

    async def test_restart_after_an_answered_ring_hangs_up(self):
        order = await self._restart(by_user=False, inbound=True)
        assert order == ["6018", "start"]

    @pytest.mark.parametrize(("by_user", "expected"), [(True, ["4018", "4018", "6018", "start"]), (False, ["start"])])
    async def test_restart(self, by_user, expected):
        """A user's restart hangs up first; an automatic one stays on the same entrance."""
        assert await self._restart(by_user=by_user, inbound=False) == expected

    @pytest.mark.parametrize(
        ("watchers", "expected"),
        [
            (1, ["start"]),  # no hang-up: stays on the panel being watched
            (0, ["4018", "4018", "6018"]),
        ],
    )
    async def test_time_limit(self, watchers, expected):
        """The 2-minute limit moved a watched call to the other panel (6741W, 2026-12-31)."""
        old, order = self._old(inbound=False)
        coord = self._coord(old)
        coord._rtsp_server = MagicMock(client_count=watchers)
        coord._ensure_vip_listener = AsyncMock()
        coord.hass = MagicMock()
        tasks = []
        coord.config_entry = MagicMock()
        coord.config_entry.async_create_background_task = lambda _hass, coro, _name: tasks.append(
            asyncio.ensure_future(coro)
        )
        old._on_timeout = coord._on_video_call_end
        with (
            patch("custom_components.comelit_man.video_call.VIDEO_SESSION_TIMEOUT", 0),
            patch("custom_components.comelit_man.coordinator.VideoCallSession") as new,
        ):
            new.return_value.start = AsyncMock(side_effect=lambda: order.append("start"))
            old._timeout_task = asyncio.create_task(old._auto_timeout_loop())
            await old._timeout_task
            await asyncio.gather(*tasks)
        assert len(tasks) == 1
        assert order == expected
        assert not old.active
        assert coord._video_session is (new.return_value if watchers else None)

    async def test_time_limit_without_an_owner_hangs_up(self):
        old, order = self._old(inbound=False)
        with patch("custom_components.comelit_man.video_call.VIDEO_SESSION_TIMEOUT", 0):
            await old._auto_timeout_loop()
        assert order == ["4018", "4018", "6018"]
        assert not old.active

    def _old(self, *, inbound):
        old = _session(media=None if inbound else (0x4353, 0x4354))
        old._inbound = inbound
        old._active = True
        order = []
        old._client.send_binary.side_effect = lambda _ch, frame: order.append(frame[:2].hex())
        return old, order

    def _coord(self, old):
        coord = _coordinator(old)
        del coord.async_start_video
        coord._config = old._config
        coord._client = old._client
        coord._rtsp_server = None
        coord._vip_listener = None
        coord._video_stopped_by_user = False
        coord._video_ready_event = asyncio.Event()
        coord._pending_inbound_ring = None
        coord._on_stop_video = []
        coord._on_video_state_change = []
        return coord

    async def _restart(self, *, by_user, inbound):
        old, order = self._old(inbound=inbound)
        coord = self._coord(old)
        with patch("custom_components.comelit_man.coordinator.VideoCallSession") as new:
            new.return_value.start = AsyncMock(side_effect=lambda: order.append("start"))
            await coord.async_start_video(by_user=by_user)
        assert new.call_args.kwargs["previous"] is old
        assert coord._video_session is new.return_value
        return order

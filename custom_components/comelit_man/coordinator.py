"""DataUpdateCoordinator for the Comelit Local integration."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from datetime import timedelta
from typing import TYPE_CHECKING

import aiohttp

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .auth import authenticate
from .channels import ChannelType
from .client import IconaBridgeClient
from .config_reader import get_device_config
from .const import (
    CONF_DOOR_AUDIO_GAIN,
    CONF_ENABLE_NOTIFICATIONS,
    DEFAULT_DOOR_AUDIO_GAIN,
    DOMAIN,
    GO2RTC_DOMAIN,
    GO2RTC_FALLBACK_URL,
)
from .ctpp import _CTR_INCR_BOTH, ctpp_register, ctpp_reregister
from .door import open_door
from .exceptions import AuthenticationError, DoorOpenError
from .models import DeviceConfig, Door, PushEvent
from .push import register_push, send_push_keepalive
from .rtsp_server import LocalRtspServer
from .snapshot import capture_best_frame
from .video_call import VideoCallSession
from .vip_listener import VipEventListener

_LOGGER = logging.getLogger(__name__)

UPDATE_INTERVAL = timedelta(seconds=30)

# Retransmits of the same 0x18C0 ring carry the same ring_ts; a genuine new
# ring gets a fresh ts, so exact-key dedup never suppresses a real ring.
RING_DEDUP_WINDOW = 120.0
# A device 0x1840/0x0000 (idle) counts as a missed call only when it follows
# a ring this recently; otherwise it is video-teardown / CTPP-init tail.
MISSED_CALL_WINDOW = 45.0
# How long a viewer waits for a video start that is already in flight.  The
# device's own UDPM negotiation gives up after ~35 s.
VIDEO_START_WAIT = 45.0
# The device's call registration is a lease: re-send REGISTER in place this
# often while idle, and rebuild the whole connection once it is this old
# (registrations expire after ~1 h).  Same cadence as homebridge-comelit-doorbell,
# which keeps rings flowing on the same firmware.
LEASE_REFRESH_INTERVAL = 120.0
LEASE_RECYCLE_AFTER = 50 * 60.0
# The panel only releases a door during a ring for the receiver that answered
# it.  A door open during an unanswered ring answers first, opens in-call, and
# hangs up this long after (unless someone is watching the camera).
DOOR_RING_VIDEO_WAIT = 10.0
DOOR_ANSWER_HANGUP_DELAY = 5.0


def go2rtc_endpoint(hass: HomeAssistant) -> tuple[aiohttp.ClientSession, str]:
    """Return the aiohttp session and base URL for Home Assistant's go2rtc.

    HA's go2rtc integration stores its connection in ``hass.data["go2rtc"]``.
    On OS/Container installs that is the HA-managed server, which has no TCP
    API listener — only a Unix socket with generated credentials — so the
    session it publishes (socket connector + auth header) is the only way in.
    A user-configured ``go2rtc: url:`` is honoured the same way.
    """
    config = hass.data.get(GO2RTC_DOMAIN)
    if config is None:
        return async_get_clientsession(hass), GO2RTC_FALLBACK_URL
    return config.session, str(config.url).rstrip("/")


class ComelitLocalCoordinator(DataUpdateCoordinator[DeviceConfig]):
    """Coordinator that manages the persistent connection and push notifications."""

    # DataUpdateCoordinator types this as ConfigEntry | None; this coordinator
    # is always constructed with one, so narrowing it here removes a dozen
    # union-attr suppressions at the use sites.
    config_entry: ComelitLocalConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ComelitLocalConfigEntry,
        host: str,
        port: int,
        token: str,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
            config_entry=entry,
        )
        self.host = host
        self.port = port
        self.token = token
        self.device_name = entry.title
        self._client: IconaBridgeClient | None = None
        self._config: DeviceConfig | None = None
        self._video_session: VideoCallSession | None = None
        self._video_stopped_by_user: bool = False
        # Prevents concurrent async_start_video calls from racing each other.
        # The device can only handle one CTPP negotiation at a time; a second
        # concurrent call would conflict and fail ~35s later with a UDPM timeout.
        self._video_start_lock: asyncio.Lock = asyncio.Lock()
        # Fires when a video session becomes ready — allows stream_source()
        # to wait briefly instead of returning None while CTPP is in flight.
        self._video_ready_event: asyncio.Event = asyncio.Event()
        self._rtsp_server: LocalRtspServer | None = None
        self._rtsp_url: str | None = None
        self._vip_listener: VipEventListener | None = None
        # LE32 counter sent in the last CTPP init on the shared connection;
        # VIP listener needs it to derive outgoing ACK timestamps
        # (ack_ts = init_ts + 0x01010000, PCAP-verified).
        self._ctpp_init_ts: int = 0
        self._keepalive_task: asyncio.Task[None] | None = None
        self._lease_task: asyncio.Task[None] | None = None
        # Serialises answers: a second press while one is in flight waits for it.
        self._answer_lock: asyncio.Lock = asyncio.Lock()
        # Monotonic time the current TCP connection was established (lease recycle).
        self._connected_mono: float = time.monotonic()
        # Tracks whether we were connected on the last health-check so
        # disconnect / reconnect are logged exactly once per transition.
        self._connection_lost: bool = False
        # Best JPEG from the first seconds of the last ring's video (see
        # _schedule_ring_snapshot); never overwritten by outbound video.
        self._last_ring_snapshot: bytes | None = None
        self._snapshot_task: asyncio.Task[None] | None = None
        # Ring dedup + missed-call state.  Lives here (not in the VIP
        # listener) because the listener is recreated after every video
        # session — listener-local state would be wiped while the device
        # is still retransmitting the ring.
        self._recent_rings: dict[tuple[str, int], float] = {}
        self._last_ring_mono: float | None = None
        self._inbound_answered: bool = False
        # Caller of the passive inbound session's ring; when the session
        # ends with _inbound_answered still False, missed_call fires
        # (outcome-based — the device-signal path in _on_call_idle can't
        # cover the standard flow because passive video holds the CTPP
        # channel far past the 45s window).
        self._pending_inbound_ring: str | None = None
        # Use an insertion-ordered dict to track callbacks (value is always None).
        # This avoids ValueError on removal and preserves iteration order.
        self._push_callbacks: dict[Callable[[PushEvent], None], None] = {}
        # Async callbacks invoked at the top of async_stop_video, before any
        # RTSP client disconnect.  Lets the camera entity tear down HA's
        # Stream worker gracefully so its container_packets iterator ends
        # cleanly instead of raising "Stream ended; no additional packets"
        # on an EOF from our forced socket close.
        self._on_stop_video: dict[Callable[[], Awaitable[None]], None] = {}
        # Async callbacks invoked after video session becomes ready or is
        # fully torn down.  The camera entity uses this to write a fresh
        # HA state (is_streaming True/False) so the frontend card reacts
        # — without it, picture-entity locks to the transport it picked
        # at first stream_source() call and never upgrades from MJPEG.
        self._on_video_state_change: dict[Callable[[], Awaitable[None]], None] = {}

    @property
    def device_config(self) -> DeviceConfig | None:
        """Return the current device configuration."""
        return self._config

    @property
    def rtsp_url(self) -> str | None:
        """Return the persistent RTSP URL (available after setup)."""
        return self._rtsp_url

    @property
    def rtsp_server(self) -> LocalRtspServer | None:
        """Return the persistent RTSP server instance."""
        return self._rtsp_server

    async def _open_ctpp_channels(self, client: IconaBridgeClient, config: DeviceConfig) -> int:
        """Open CTPP + CSPB channels and run the full init handshake.

        Called at setup and reconnect when notifications are enabled. When
        notifications are disabled, CTPP is opened lazily by door/video.

        Returns the init_ts used in the handshake so the VIP listener can
        derive its outgoing ACK timestamps from the same value.
        """
        our_addr = f"{config.apt_address}{config.apt_subaddress}"
        ctpp = await client.open_channel("CTPP", ChannelType.UAUT, extra_data=our_addr)
        await client.open_channel("CSPB", ChannelType.UAUT)
        ts = int(time.time()) & 0xFFFFFFFF
        answers = await ctpp_register(
            client,
            ctpp,
            config.apt_address,
            config.apt_subaddress,
            our_addr,
            ts,
        )
        self._ctpp_init_ts = ts
        _LOGGER.info(
            "CTPP channels opened for VIP events (address=%s, ts=0x%08X, answers=%d)",
            our_addr,
            ts,
            answers,
        )
        return ts

    async def async_setup(self) -> None:
        """Connect, authenticate, fetch config, and register for push."""
        client = IconaBridgeClient(self.host, self.port)
        await client.connect()
        try:
            await authenticate(client, self.token)
            self._config = await get_device_config(client)
            await register_push(client, self._config, self._on_push_event)
        except Exception:
            await client.disconnect()
            raise

        self._client = client
        self._connected_mono = time.monotonic()
        client.set_disconnect_callback(self._on_client_disconnect)

        # Start VIP event listener for doorbell ring detection, unless disabled.
        # The PUSH channel is one-shot FCM registration; actual call events
        # arrive as binary VIP messages on the CTPP channel.
        if self.config_entry.options.get(CONF_ENABLE_NOTIFICATIONS, True):
            try:
                init_ts = await self._open_ctpp_channels(client, self._config)
                vip = VipEventListener(
                    client,
                    self._config,
                    self._on_push_event,
                    init_ts=init_ts,
                    on_inbound_ring=self._on_inbound_ring,
                    on_call_idle=self._on_call_idle,
                )
                await vip.start()
                self._vip_listener = vip
            except Exception:
                _LOGGER.warning("Failed to start VIP event listener", exc_info=True)
        else:
            _LOGGER.info("VIP event listener disabled via options")

        self._start_keepalive()

        # Start persistent RTSP server so go2rtc can connect immediately
        if not self._rtsp_server:
            rtsp = LocalRtspServer()
            rtsp.set_audio_gain_db(self.config_entry.options.get(CONF_DOOR_AUDIO_GAIN, DEFAULT_DOOR_AUDIO_GAIN))
            self._rtsp_url = await rtsp.start()
            self._rtsp_server = rtsp
            _LOGGER.info("Persistent RTSP server started: %s", self._rtsp_url)
            await self._register_go2rtc_stream()

        self.async_set_updated_data(self._config)
        _LOGGER.info(
            "Comelit setup complete: %d doors, %d cameras",
            len(self._config.doors),
            len(self._config.cameras),
        )

    async def _reconnect(self) -> None:
        """Tear down old connection and re-establish everything."""
        self._cancel_keepalive()
        # Stop any active video session before disconnecting — a concurrent
        # session.start() holds a reference to the old client and will hang
        # for READ_TIMEOUT (30s) waiting for channel opens that will never
        # arrive once the TCP socket is closed.
        if self._video_session:
            with contextlib.suppress(Exception):
                await self._video_session.stop(reason="reconnect")
            self._video_session = None
            self._video_ready_event.clear()
            if self._rtsp_server:
                self._rtsp_server.mark_not_ready()
                self._rtsp_server.disconnect_clients()

        if self._vip_listener:
            with contextlib.suppress(Exception):
                await self._vip_listener.stop()
            self._vip_listener = None

        old_client = self._client
        self._client = None
        if old_client:
            try:
                await old_client.disconnect()
            except Exception:
                _LOGGER.debug("Error disconnecting old client", exc_info=True)

        client = IconaBridgeClient(self.host, self.port)
        try:
            await client.connect()
            await authenticate(client, self.token)
            self._config = await get_device_config(client)
            await register_push(client, self._config, self._on_push_event)
        except Exception:
            # Clean up the new client if setup fails partway through
            with contextlib.suppress(Exception):
                await client.disconnect()
            raise

        self._client = client
        self._connected_mono = time.monotonic()
        client.set_disconnect_callback(self._on_client_disconnect)

        if self.config_entry.options.get(CONF_ENABLE_NOTIFICATIONS, True):
            try:
                init_ts = await self._open_ctpp_channels(client, self._config)
                vip = VipEventListener(
                    client,
                    self._config,
                    self._on_push_event,
                    init_ts=init_ts,
                    on_inbound_ring=self._on_inbound_ring,
                    on_call_idle=self._on_call_idle,
                )
                await vip.start()
                self._vip_listener = vip
            except Exception:
                _LOGGER.warning("Failed to start VIP listener on reconnect", exc_info=True)

        self._start_keepalive()
        self._connection_lost = False
        ir.async_delete_issue(self.hass, DOMAIN, "auth_failed")
        _LOGGER.info("Comelit reconnected successfully")

    async def async_shutdown(self) -> None:
        """Disconnect from the device."""
        self._cancel_keepalive()
        await self.async_stop_video()
        if self._vip_listener:
            with contextlib.suppress(Exception):
                await self._vip_listener.stop()
            self._vip_listener = None
        if self._rtsp_server:
            await self._deregister_go2rtc_stream()
            with contextlib.suppress(Exception):
                await self._rtsp_server.stop()
            self._rtsp_server = None
            self._rtsp_url = None
        if self._client:
            await self._client.disconnect()
            self._client = None

    def add_push_callback(self, callback: Callable[[PushEvent], None]) -> Callable[[], None]:
        """Register a push event callback. Returns a callable that removes it."""
        self._push_callbacks[callback] = None

        def _remove() -> None:
            self._push_callbacks.pop(callback, None)

        return _remove

    def add_stop_video_callback(self, callback: Callable[[], Awaitable[None]]) -> Callable[[], None]:
        """Register an async callback invoked when video is stopped."""
        self._on_stop_video[callback] = None

        def _remove() -> None:
            self._on_stop_video.pop(callback, None)

        return _remove

    def add_video_state_change_callback(self, callback: Callable[[], Awaitable[None]]) -> Callable[[], None]:
        """Register an async callback invoked after video becomes ready or stops."""
        self._on_video_state_change[callback] = None

        def _remove() -> None:
            self._on_video_state_change.pop(callback, None)

        return _remove

    async def _notify_video_state_change(self) -> None:
        """Fire all registered video state-change callbacks."""
        for cb in list(self._on_video_state_change):
            try:
                await cb()
            except Exception:
                _LOGGER.exception("Error in video state change callback")

    def _on_push_event(self, event: PushEvent) -> None:
        """Dispatch a push event to all registered callbacks."""
        for cb in list(self._push_callbacks):
            try:
                cb(event)
            except Exception:
                _LOGGER.exception("Error in push callback")

    async def async_open_door(self, door: Door) -> None:
        """Open a door.

        Three paths depending on what CTPP channel is currently open:

        1. Video active — send a single 0x1840/0x000D on the video CTPP channel
           (PCAP-verified Android app behaviour; no new channel or 6-step sequence).
        2. VIP listener has CTPP open (notifications ON, no video) — reuse it,
           fire OPEN_DOOR + CONFIRM directly (~30ms, no init overhead).
        3. No CTPP open (notifications OFF) — open a transient CTPP channel,
           run full init, send commands, close channel.
        """
        if not self._config or not self._client:
            raise RuntimeError("Not connected")
        # A ring's passive video may still be starting: wait for it, since the
        # panel ignores a plain open while it rings.
        if self._video_session is None and self._ring_recent() and self._video_start_lock.locked():
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(DOOR_RING_VIDEO_WAIT):
                    await self._video_ready_event.wait()
        if door.is_actuator is True and self._video_session and self._video_session.active:
            # An actuator always gets its own command.  The in-call open below
            # is the entrance's command: the panel accepts it (door_opened is
            # reported) but an actuator ignores it — issue #5, and the same on
            # a 6741W in homebridge-comelit-doorbell#59.  It is sent inside the
            # call, on the call's channel: a second connection with the same
            # token made a 6741W drop the main one, and the call with it.  A
            # ringing call is not answered first (not needed on a 6741W).
            await self._video_session.async_open_actuator_on_ctpp(
                self._config.apt_address, door.output_index, door.apt_address, door.module_index
            )
            return
        if self._video_session and self._video_session.active:
            answered_for_door = False
            if self._pending_inbound_ring is not None and not self._inbound_answered:
                _LOGGER.info("Door open during an unanswered ring — answering first")
                answered_for_door = await self.async_answer_inbound(wait_audio=False)
            our_addr = f"{self._config.apt_address}{self._config.apt_subaddress}"
            entrance_addr = self._config.caller_address or our_addr
            await self._video_session.async_open_door_on_ctpp(our_addr, entrance_addr, door.output_index)
            if answered_for_door:
                self.config_entry.async_create_background_task(
                    self.hass, self._hangup_after_door_open(), "comelit-door-hangup"
                )
        else:
            try:
                await open_door(self.host, self.port, self.token, self._client, self._config, door)
            except DoorOpenError as err:
                if isinstance(err.__cause__, AuthenticationError):
                    self.config_entry.async_start_reauth(self.hass)
                raise

    async def async_start_video(self, auto_timeout: bool = True, by_user: bool = False) -> VideoCallSession:
        """Start a video call session.

        Concurrent calls are dropped — the device can only negotiate one
        CTPP session at a time and a second concurrent start would conflict
        with the first and fail ~35 s later with a UDPM timeout.

        Args:
            auto_timeout: stop the session after VIDEO_SESSION_TIMEOUT seconds.
            by_user: True when called from an explicit user action (button press).
                     False for auto-restarts from CALL_END / timeout callbacks.
                     Auto-restarts are silently dropped if the user has
                     since stopped video (prevents a stale async_create_task
                     from overriding a user stop and causing an infinite
                     go2rtc reconnect loop).
        """
        if not self._config:
            raise RuntimeError("Not configured")

        if self._video_start_lock.locked():
            _LOGGER.debug("Video start already in progress — skipping duplicate call")
            if self._video_session:
                return self._video_session
            raise RuntimeError("Video start already in progress")

        async with self._video_start_lock:
            if not self._client:
                raise RuntimeError("Not connected")

            # Drop auto-restarts that arrive after the user has stopped video.
            # Race: _on_video_call_end schedules async_start_video() as a task;
            # the user may stop video before the task executes.  Without this
            # check the stale task would reset _video_stopped_by_user and call
            # mark_ready(), causing go2rtc to reconnect into a dead stream.
            if self._video_stopped_by_user and not by_user:
                _LOGGER.debug("Skipping auto-restart — video was stopped by user")
                raise RuntimeError("Video was stopped by user — not auto-restarting")

            # If the TCP connection died (120s receive-loop timeout) before the
            # health-check interval had a chance to reconnect, reconnect now so
            # we don't start a session on a dead socket and wait 30s for UDPM
            # to time out.
            if not self._client.connected:
                _LOGGER.info("Client disconnected — reconnecting before video start")
                try:
                    await self._reconnect()
                except Exception as err:
                    raise RuntimeError(f"Reconnect failed: {err}") from err

            self._video_stopped_by_user = False
            previous = self._video_session
            if previous is not None and not by_user and not previous.inbound:
                # An automatic restart must stay on the entrance being
                # watched; hanging up and calling back moves to the next one.
                previous.skip_hang_up()
            await self.async_stop_video()

            # Pause the VIP listener task so it doesn't consume CTPP messages
            # meant for the video session. The CTPP channel itself stays open
            # and will be reused by the video session directly (no rename needed).
            # The listener task restarts in async_stop_video via _ensure_vip_listener.
            if self._vip_listener:
                with contextlib.suppress(Exception):
                    await self._vip_listener.stop_task()
                self._vip_listener = None

            t0 = time.monotonic()
            _LOGGER.info("Video session starting (CTPP setup)")
            session = VideoCallSession(
                self._client,
                self._config,
                auto_timeout=auto_timeout,
                rtsp_server=self._rtsp_server,
                on_call_end=self._on_video_call_end,
                on_timeout=self._on_video_call_end,
                on_ring=self._on_ring_during_video,
                previous=previous,
            )
            # Publish the session ONLY after start() has completed its
            # readiness gate (first real NAL queued).  Publishing earlier
            # lets HA's stream worker open the RTSP URL while CTPP is
            # still negotiating — it probes a video-less stream, stalls,
            # and takes ~20 s extra to recover once real NALs finally
            # arrive.  The trade-off is a cosmetic "camera does not
            # support play stream service" error logged by Lovelace at
            # the ~2 s mark, because `stream_source()` returns None while
            # CTPP is in flight.  go2rtc's WebRTC path queries the URL
            # through a different code path and is not affected, so the
            # user-visible latency stays at ~3 s.
            try:
                await session.start()
                _LOGGER.info("Video session ready in %.1fs", time.monotonic() - t0)
                if self._rtsp_server and session.rtp_receiver:
                    session.rtp_receiver.attach_backchannel_queue(self._rtsp_server.backchannel_queue)
                self._video_session = session
                self._video_ready_event.set()
                # Unblock PLAY handlers that have been waiting inside the RTSP
                # server for video to actually flow.  Any stream_worker that
                # reconnected during the CTPP handshake is stalled on PLAY
                # (our server holds 200 OK until mark_ready); releasing it here
                # means it transitions straight to reading frames instead of
                # erroring on an empty stream and taking a 10 s HA backoff.
                if self._rtsp_server:
                    self._rtsp_server.mark_ready()
                await self._notify_video_state_change()
                return session
            except Exception:
                await self._ensure_vip_listener()
                raise

    async def async_switch_panel(self) -> None:
        """Show the next entrance panel, like key 2 on the monitor.

        With no call it places one, which the panel answers with the first
        entrance.  During one it hangs up and calls the same address straight
        back: that is all the Comelit app does when swiping between entrances
        on a 6741W (captured 2026-12-28, issue #5).  A ring is never dropped.
        """
        session = self._video_session
        if self._video_start_lock.locked() or (session is not None and session.inbound and session.active):
            _LOGGER.info("Not switching the entrance panel: a ring or a starting call is in progress")
            return
        await self.async_start_video(by_user=True)

    async def async_ensure_video(self) -> bool:
        """Make sure a video session is running for a viewer that just connected.

        The intercom only streams during a call, so opening the camera with
        no session would show nothing.  Starts one when idle, or waits for a
        start already in flight (a second viewer, a ring, the Start button).
        Once started, the session's normal lifecycle applies: it times out
        after VIDEO_SESSION_TIMEOUT and auto-restarts only while watched.

        Returns True only when this call started the session, so the caller
        knows the call is its own to hang up.
        """
        if self._video_session is not None:
            return False
        if self._video_start_lock.locked():
            async with asyncio.timeout(VIDEO_START_WAIT):
                await self._video_ready_event.wait()
            return False
        await self.async_start_video(by_user=True)
        return True

    @property
    def inbound_ring_pending(self) -> bool:
        """Return True while an unanswered doorbell ring owns the session."""
        return self._pending_inbound_ring is not None

    def _on_video_call_end(self) -> None:
        """Called by VideoCallSession when the device sends CALL_END."""
        if self._video_stopped_by_user:
            # The session ended on its own after a stop was requested: clear
            # it, or it lingers and keeps the VIP listener from coming back.
            self.config_entry.async_create_background_task(
                self.hass, self.async_stop_video(), "comelit-clear-ended-video"
            )
            return
        _LOGGER.debug("CALL_END received — scheduling session restart")
        self.config_entry.async_create_background_task(
            self.hass, self._auto_restart_video(), "comelit-auto-restart-video"
        )

    async def _auto_restart_video(self) -> None:
        """Restart video after CALL_END/timeout — but only while watched.

        Restarting unconditionally kept the camera cycling 120s sessions
        forever after every ring.  Someone actively viewing (an RTSP client
        — go2rtc holds one only while a WebRTC/stream consumer exists) gets
        seamless continuity; with no viewers the session ends cleanly and
        the VIP listener takes the CTPP channel back.

        Calls async_start_video() without by_user=True so the call is
        silently dropped if the user has stopped video in the meantime.
        RuntimeError from that path is caught here to avoid HA logging an
        unhandled task exception for a normal, expected situation.
        """
        watchers = self._rtsp_server.client_count if self._rtsp_server else 0
        if watchers == 0:
            _LOGGER.info("Video session ended with no viewers — not restarting")
            await self.async_stop_video()
            return
        try:
            await self.async_start_video()
        except RuntimeError as err:
            _LOGGER.debug("Auto-restart skipped: %s", err)
        except Exception:
            _LOGGER.warning("Auto-restart failed", exc_info=True)

    def _on_inbound_ring(self, entrance_addr: str, ring_ts: int) -> None:
        """Called by VIP listener when device initiates a ring (PREFIX_CALL_INIT).

        Dedups device retransmits by (entrance, ring_ts), then schedules
        async_start_inbound_video as a background task so the inbound
        signaling sequence runs without blocking the VIP listener loop.
        """
        now = time.monotonic()
        key = (entrance_addr, ring_ts)
        seen = self._recent_rings.get(key)
        if seen is not None and now - seen < RING_DEDUP_WINDOW:
            _LOGGER.debug(
                "Inbound ring retransmit ignored (entrance=%s ring_ts=0x%08X)",
                entrance_addr,
                ring_ts,
            )
            return
        self._recent_rings = {k: t for k, t in self._recent_rings.items() if now - t < RING_DEDUP_WINDOW}
        self._recent_rings[key] = now
        self._last_ring_mono = now
        self._inbound_answered = False
        _LOGGER.info("Doorbell ring (entrance=%s ring_ts=0x%08X)", entrance_addr, ring_ts)
        # Fire the ring at once: notifications must not wait ~3+ s for passive
        # video.  The camera stream follows; the image entity refreshes on the
        # later ring_snapshot push.
        self._on_push_event(
            PushEvent(
                event_type="ring",
                apt_address=entrance_addr,
                timestamp=time.time(),
            )
        )
        self.config_entry.async_create_background_task(
            self.hass,
            self.async_start_inbound_video(entrance_addr, ring_ts),
            "comelit-inbound-video",
        )

    def _on_ring_during_video(self, entrance_addr: str, ring_ts: int) -> None:
        """Ring forwarded by the video session's CTPP monitor (listener stopped).

        Fires the ring event without touching the running session — passive
        behavior: video keeps flowing, other stations keep ringing. Shares
        the (entrance, ring_ts) dedup with _on_inbound_ring so device
        retransmits fire at most once.
        """
        now = time.monotonic()
        key = (entrance_addr, ring_ts)
        seen = self._recent_rings.get(key)
        if seen is not None and now - seen < RING_DEDUP_WINDOW:
            return
        self._recent_rings[key] = now
        self._last_ring_mono = now
        self._inbound_answered = False
        self._pending_inbound_ring = entrance_addr
        _LOGGER.info("Ring during active video (entrance=%s ring_ts=0x%08X)", entrance_addr, ring_ts)
        self._on_push_event(
            PushEvent(
                event_type="ring",
                apt_address=entrance_addr,
                timestamp=time.time(),
            )
        )
        if self._video_session is not None:
            self._schedule_ring_snapshot(self._video_session, entrance_addr)

    def _schedule_ring_snapshot(self, session: VideoCallSession, entrance_addr: str) -> None:
        """Pick this ring's picture from its first seconds of video, in the background.

        Each time a better one is stored, a ``ring_snapshot`` push tells the
        image entity.
        """
        if self._snapshot_task is not None:
            self._snapshot_task.cancel()

        def get_frame() -> bytes | None:
            receiver = session.rtp_receiver
            return receiver.latest_frame if receiver is not None else None

        def store(frame: bytes) -> None:
            self._last_ring_snapshot = frame
            self._on_push_event(PushEvent(event_type="ring_snapshot", apt_address=entrance_addr, timestamp=time.time()))

        self._snapshot_task = self.config_entry.async_create_background_task(
            self.hass,
            capture_best_frame(get_frame, lambda: session.active and self._video_session is session, store),
            "comelit-ring-snapshot",
        )

    def _on_call_idle(self, addresses: list[str]) -> None:
        """Called by VIP listener on a device 0x1840/0x0000 (idle) frame.

        Fires missed_call only when the frame follows a recent unanswered
        ring and no video session is running — the same frame also arrives
        as a video-teardown tail and at CTPP init after a device reboot.
        """
        if self._video_session is not None:
            return
        if self._inbound_answered:
            return
        if self._last_ring_mono is None or time.monotonic() - self._last_ring_mono > MISSED_CALL_WINDOW:
            return
        self._last_ring_mono = None
        caller = addresses[0] if addresses else ""
        _LOGGER.info("Missed call detected (caller=%s)", caller)
        self._on_push_event(
            PushEvent(
                event_type="missed_call",
                apt_address=caller,
                timestamp=time.time(),
            )
        )

    async def async_start_inbound_video(self, entrance_addr: str, ring_ts: int) -> None:
        """Start passive video for a device-initiated ring (does not answer).

        On success, fires the ring event after video is ready so automations
        see the camera stream already flowing when the event triggers. Other
        stations keep ringing until answer_inbound() runs (Answer button).
        On failure, fires missed_call and restores the VIP listener.
        """
        if not self._config:
            return
        if self._video_start_lock.locked():
            _LOGGER.debug("Inbound: video start already in progress — skipping ring")
            return

        async with self._video_start_lock:
            if not self._client:
                return
            self._video_stopped_by_user = False
            await self.async_stop_video()

            if self._vip_listener:
                with contextlib.suppress(Exception):
                    await self._vip_listener.stop_task()
                self._vip_listener = None

            session = VideoCallSession(
                self._client,
                self._config,
                auto_timeout=True,
                rtsp_server=self._rtsp_server,
                on_call_end=self._on_video_call_end,
                on_timeout=self._on_video_call_end,
                on_ring=self._on_ring_during_video,
                on_release=self._on_inbound_released,
            )
            try:
                renewal_ack_ts = (self._ctpp_init_ts + _CTR_INCR_BOTH) & 0xFFFFFFFF
                await session.start_inbound(entrance_addr, ring_ts, renewal_ack_ts=renewal_ack_ts)
            except Exception:
                _LOGGER.warning("Inbound call answer failed", exc_info=True)
                # This path fires its own missed_call — clear the ring
                # recency so a later device idle frame doesn't double-fire.
                self._last_ring_mono = None
                self._on_push_event(
                    PushEvent(
                        event_type="missed_call",
                        apt_address=entrance_addr,
                        timestamp=time.time(),
                    )
                )
                await self._ensure_vip_listener()
                return

            if self._rtsp_server and session.rtp_receiver:
                session.rtp_receiver.attach_backchannel_queue(self._rtsp_server.backchannel_queue)
            self._video_session = session
            self._video_ready_event.set()
            if self._rtsp_server:
                self._rtsp_server.mark_ready()
            await self._notify_video_state_change()
            # The ring event already fired on the INVITE (_on_inbound_ring).
            self._pending_inbound_ring = entrance_addr
            self._schedule_ring_snapshot(session, entrance_addr)
            _LOGGER.info("Inbound video ready (entrance=%s)", entrance_addr)

    def _ring_recent(self) -> bool:
        """True when a ring arrived within the missed-call window."""
        return self._last_ring_mono is not None and time.monotonic() - self._last_ring_mono <= MISSED_CALL_WINDOW

    async def _hangup_after_door_open(self) -> None:
        """Hang up a call answered only to open the door, unless someone is watching."""
        await asyncio.sleep(DOOR_ANSWER_HANGUP_DELAY)
        if self._rtsp_server is not None and self._rtsp_server.client_count > 0:
            _LOGGER.debug("Door opened in an answered ring; camera is watched — keeping the call")
            return
        self.request_video_stop()
        await self.async_stop_video()

    async def async_answer_inbound(self, wait_audio: bool = True) -> bool:
        """Answer an active passive inbound call; return True if the device accepted it."""
        async with self._answer_lock:
            if self._inbound_answered:
                return True
            if not (self._video_session and self._video_session.active):
                return False
            accepted = await self._video_session.answer_inbound(wait_audio=wait_audio)
            if accepted:
                self._inbound_answered = True
                self._pending_inbound_ring = None
            return accepted

    def _on_inbound_released(self, cause: int) -> None:
        """The device ended the ring's call (RELEASE): stop the passive session.

        Cause 10 means another receiver (wall monitor, phone, Homebridge)
        answered: that is not a missed call.
        """
        if cause == 10 and not self._inbound_answered:
            _LOGGER.info("Ring answered by another receiver")
            self._pending_inbound_ring = None
            self._last_ring_mono = None
        self.request_video_stop()
        self.config_entry.async_create_background_task(
            self.hass, self._stop_after_release(), "comelit-inbound-released"
        )

    async def _stop_after_release(self) -> None:
        """Stop the released ring's session once it has finished starting.

        The RELEASE can arrive while async_start_inbound_video still holds the
        start lock and has not published the session yet (e.g. a HomeKit view
        answered within seconds); stopping then would find nothing and leave
        the session behind.  Wait for the start to finish, then stop, and make
        sure the VIP listener is back.
        """
        async with self._video_start_lock:
            pass
        await self.async_stop_video()
        await self._ensure_vip_listener()

    async def _register_go2rtc_stream(self) -> None:
        """Register our RTSP stream with go2rtc, enabling backchannel support.

        Talks to HA's own go2rtc (see `go2rtc_endpoint`).  Failures are
        logged at debug level and do not block setup — the integration still
        works without go2rtc (RTSP/HLS only, no WebRTC).
        """
        if not self._rtsp_url:
            return
        name = f"comelit_man_{self.config_entry.entry_id}"
        # Bare URL — go2rtc negotiates the backchannel itself via the
        # `Require: ...backchannel` header on DESCRIBE; the old #backchannel=1
        # source flag is unnecessary with that negotiation in place.
        src = self._rtsp_url
        try:
            session, base_url = go2rtc_endpoint(self.hass)
            async with session.put(
                f"{base_url}/api/streams",
                params={"name": name, "src": src},
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                if resp.status >= 400:
                    # e.g. 401 when go2rtc's API has auth configured — a
                    # static entry in go2rtc.yaml then has to provide the
                    # stream; say so instead of logging false success.
                    _LOGGER.warning(
                        "go2rtc stream registration failed (HTTP %d) — add a static entry '%s: %s' to go2rtc.yaml",
                        resp.status,
                        name,
                        src,
                    )
                else:
                    _LOGGER.debug("Registered go2rtc stream: %s -> %s", name, src)
        except Exception:
            _LOGGER.debug("go2rtc unavailable — backchannel inactive (RTSP/HLS still works)", exc_info=True)

    async def _deregister_go2rtc_stream(self) -> None:
        """Remove our stream registration from go2rtc on shutdown."""
        name = f"comelit_man_{self.config_entry.entry_id}"
        with contextlib.suppress(Exception):
            session, base_url = go2rtc_endpoint(self.hass)
            async with session.delete(
                f"{base_url}/api/streams",
                params={"name": name},
                timeout=aiohttp.ClientTimeout(total=5),
            ):
                pass
            _LOGGER.debug("Deregistered go2rtc stream: %s", name)

    @property
    def last_ring_snapshot(self) -> bytes | None:
        """Return the JPEG snapshot from the most recent inbound ring."""
        return self._last_ring_snapshot

    @property
    def video_stopped_by_user(self) -> bool:
        """Return True if the user explicitly stopped video (not CALL_END)."""
        return self._video_stopped_by_user

    def request_video_stop(self) -> None:
        """Mark that the user explicitly requested video to stop."""
        self._video_stopped_by_user = True

    def _start_keepalive(self) -> None:
        """Start the keepalive and registration-lease tasks (cancels previous ones)."""
        self._cancel_keepalive()
        self._keepalive_task = asyncio.create_task(self._keepalive_loop())
        if self.config_entry.options.get(CONF_ENABLE_NOTIFICATIONS, True):
            self._lease_task = asyncio.create_task(self._lease_loop())

    def _cancel_keepalive(self) -> None:
        """Cancel the keepalive and lease tasks if running."""
        if self._keepalive_task and not self._keepalive_task.done():
            self._keepalive_task.cancel()
        self._keepalive_task = None
        if self._lease_task and not self._lease_task.done():
            self._lease_task.cancel()
        self._lease_task = None

    def _lease_idle(self) -> bool:
        """True when only the VIP listener uses the CTPP channel (no call/video)."""
        return self._vip_listener is not None and self._video_session is None and not self._video_start_lock.locked()

    async def _lease_loop(self) -> None:
        """Keep the device's call registration alive while idle.

        Every LEASE_REFRESH_INTERVAL the REGISTER is re-sent in place on the
        shared CTPP channel (the running listener ACKs the device's answers).
        Once the connection is LEASE_RECYCLE_AFTER old, it is rebuilt from
        scratch in a separate task.  Both wait while a call or video holds the
        CTPP channel -- those re-register on their own.
        """
        while True:
            await asyncio.sleep(LEASE_REFRESH_INTERVAL)
            client = self._client
            config = self._config
            if client is None or not client.connected or config is None:
                return
            if not self._lease_idle():
                continue
            if time.monotonic() - self._connected_mono >= LEASE_RECYCLE_AFTER:
                _LOGGER.debug("Registration lease: recycling the connection")
                self.config_entry.async_create_background_task(
                    self.hass, self._recycle_connection(), "comelit-lease-recycle"
                )
                return
            ctpp = client.get_channel("CTPP")
            if ctpp is None:
                continue
            ts = int(time.time()) & 0xFFFFFFFF
            try:
                await ctpp_reregister(client, ctpp, config.apt_address, config.apt_subaddress, ts)
                self._ctpp_init_ts = ts
                _LOGGER.debug("Registration lease refreshed (ts=0x%08X)", ts)
            except Exception:
                _LOGGER.debug("Registration lease refresh failed", exc_info=True)

    async def _recycle_connection(self) -> None:
        """Rebuild the connection for a fresh registration, unless a call is active."""
        async with self._video_start_lock:
            if self._video_session is not None or self._client is None:
                # A call/video started meanwhile; try again on the next lease.
                self._start_keepalive()
                return
            try:
                await self._reconnect()
            except Exception:
                _LOGGER.warning("Registration lease recycle failed -- health check will retry", exc_info=True)

    async def _keepalive_loop(self) -> None:
        """Send a periodic push-info probe to keep the TCP connection alive.

        The Comelit device sleeps when idle and stops sending TCP traffic.
        Without this probe, the receive-loop 120s timeout fires and triggers
        a full reconnect cycle.  Re-sending push-info every 90s causes the
        device to respond with a JSON ACK, resetting the idle timer.

        If the device is genuinely unreachable (half-open socket), send_json
        raises within 10s (ProtocolError timeout) — the receive-loop will
        also detect the dead connection shortly after and trigger reconnect.
        """
        KEEPALIVE_INTERVAL = 90
        KEEPALIVE_TIMEOUT = 10.0

        while True:
            await asyncio.sleep(KEEPALIVE_INTERVAL)
            if not self._client or not self._client.connected:
                return
            if not self._config:
                return
            try:
                await asyncio.wait_for(
                    send_push_keepalive(self._client, self._config),
                    timeout=KEEPALIVE_TIMEOUT,
                )
                _LOGGER.debug("Keepalive OK")
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOGGER.debug("Keepalive failed — connection may be dead", exc_info=True)
                # Don't force-reconnect here; the receive-loop will detect the
                # dead socket and set client.connected = False within seconds,
                # which the coordinator's health-check will pick up.

    async def _ensure_vip_listener(self) -> None:
        """Start VIP listener if enabled and not already running.

        Reuses the init_ts stored from the most recent _open_ctpp_channels
        call so the restarted listener's outgoing ACKs match the counter
        state the device already has for this CTPP channel.
        """
        if self._vip_listener or not self._config or not self._client:
            return
        if not self.config_entry.options.get(CONF_ENABLE_NOTIFICATIONS, True):
            return
        try:
            vip = VipEventListener(
                self._client,
                self._config,
                self._on_push_event,
                init_ts=self._ctpp_init_ts,
                on_inbound_ring=self._on_inbound_ring,
                on_call_idle=self._on_call_idle,
            )
            await vip.start()
            self._vip_listener = vip
            _LOGGER.debug("VIP event listener restarted")
        except Exception:
            _LOGGER.warning("Failed to restart VIP listener", exc_info=True)

    async def async_stop_video(self) -> None:
        """Stop the active video call session.

        Snapshots _video_session and clears it immediately so a concurrent
        async_stop_video call can't also try to stop the same session
        (previous behaviour raced and crashed with AttributeError when the
        first stop cleared the attribute while the second was awaiting a
        stop-callback).
        """
        session = self._video_session
        if session is None:
            return
        self._video_session = None
        self._video_ready_event.clear()

        # Outcome-based missed call: a passive inbound session is ending and
        # the Answer button was never pressed — the call was missed. Fires
        # here because every session teardown path (timeout, auto-restart,
        # user stop, replacement by a new ring) funnels through this method.
        pending = self._pending_inbound_ring
        self._pending_inbound_ring = None
        if pending is not None and not self._inbound_answered:
            _LOGGER.info("Missed call: passive session ended unanswered (caller=%s)", pending)
            self._on_push_event(
                PushEvent(
                    event_type="missed_call",
                    apt_address=pending,
                    timestamp=time.time(),
                )
            )

        # Tear HA's Stream worker down gracefully FIRST, before any
        # forced RTSP client disconnect.  Stream.stop() joins the
        # worker thread, so its container closes cleanly; without
        # this, disconnect_clients() triggers an EOF mid-read and
        # HA logs "Stream ended; no additional packets" plus a 10 s
        # backoff before the next Start can recover.
        for cb in list(self._on_stop_video):
            try:
                await cb()
            except Exception:
                _LOGGER.exception("Error in stop-video callback")

        await session.stop(reason="user stopped")
        # Block future PLAYs until the next session is ready, and
        # kick any remaining RTSP clients (e.g. go2rtc) so they
        # reconnect fresh against a stream that already has video.
        if self._rtsp_server:
            self._rtsp_server.mark_not_ready()
            self._rtsp_server.disconnect_clients()
        # Restart VIP listener now that video released the CTPP slot.
        # Skip if we're inside async_start_video (lock already held) —
        # start_video will stop VIP again immediately anyway.
        if not self._video_start_lock.locked():
            await self._ensure_vip_listener()
        await self._notify_video_state_change()

    @property
    def video_session(self) -> VideoCallSession | None:
        """Return the active video call session, if any."""
        return self._video_session

    def _on_client_disconnect(self) -> None:
        """Called by the TCP client when the connection drops unexpectedly.

        Schedules an immediate coordinator refresh so _async_update_data runs
        within milliseconds and triggers reconnect, instead of waiting for the
        next 30-second polling interval.
        """
        if self._client is None:
            return  # already shut down
        if not self._connection_lost:
            _LOGGER.warning("Comelit device disconnected — attempting reconnect")
            self._connection_lost = True
        self.config_entry.async_create_background_task(
            self.hass, self.async_request_refresh(), "comelit-reconnect-refresh"
        )

    async def _repair_vip_listener(self) -> None:
        """Bring the VIP listener back if it is missing while no call holds CTPP.

        Without the listener there are no rings, and the lease loop pauses too
        (it waits for an idle listener), so nothing else would restore it.
        """
        if not self.config_entry.options.get(CONF_ENABLE_NOTIFICATIONS, True):
            return
        if self._vip_listener is not None or self._video_start_lock.locked() or not self._client or not self._config:
            return
        session = self._video_session
        if session is not None and session.active:
            return
        _LOGGER.warning("VIP listener was not running — restoring it")
        if session is not None:
            await self.async_stop_video()  # clears the ended session, restarts the listener
        await self._ensure_vip_listener()
        ctpp = self._client.get_channel("CTPP") if self._client else None
        if self._vip_listener is not None and ctpp is not None:
            ts = int(time.time()) & 0xFFFFFFFF
            with contextlib.suppress(Exception):
                await ctpp_reregister(self._client, ctpp, self._config.apt_address, self._config.apt_subaddress, ts)
                self._ctpp_init_ts = ts

    async def _async_update_data(self) -> DeviceConfig:
        """Health-check the connection; reconnect if needed."""
        if self._client and self._client.connected and self._config:
            await self._repair_vip_listener()
            return self._config

        # Connection lost or no config — attempt reconnect.
        # One-shot warning: _on_client_disconnect may have already fired it;
        # set the flag here too for cases where the socket died silently.
        if not self._connection_lost:
            _LOGGER.warning("Comelit device disconnected, attempting reconnect")
            self._connection_lost = True

        try:
            await self._reconnect()
        except AuthenticationError as err:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                "auth_failed",
                is_fixable=False,
                is_persistent=True,
                severity=ir.IssueSeverity.ERROR,
                translation_key="auth_failed",
                translation_placeholders={"name": self.device_name},
            )
            raise ConfigEntryAuthFailed("Authentication failed — update the token") from err
        except Exception as err:
            raise UpdateFailed(f"Reconnect failed: {err}") from err

        # _reconnect() repopulates _config or raises; a None here would be a
        # logic error rather than a runtime condition.
        if self._config is None:
            raise UpdateFailed("Reconnect completed without a device configuration")
        return self._config


type ComelitLocalConfigEntry = ConfigEntry[ComelitLocalCoordinator]

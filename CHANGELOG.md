# Changelog

## 1.10.1-beta.1

- **A watched call stays on the same entrance panel at the 2-minute limit** — it was hung up and called again, which on a system with more than one entrance moves to the next panel (#5). It is now replaced without a hang-up. Not yet confirmed on the second panel
- **Switch Panel is no longer experimental** — confirmed on a 6741W with two entrances, together with both doors and the hang-up (#5)

## 1.10.0

### Features

- **Switch Panel button** (experimental, disabled by default) — for systems with more than one entrance panel, like key 2 on the monitor: it calls the first entrance, and during a call it hangs up and calls straight back, which is what the Comelit app does to show the next one (captured on a 6741W, #5). A ring is never dropped. Not yet confirmed on a real two-panel system
- **Calls placed by Home Assistant are hung up properly** — Stop / Hang up now sends the Comelit app's own hang-up; before, the panel was left to end the call itself. An unanswered ring is left alone, and an automatic restart of a watched call still goes without a hang-up, so it stays on the same entrance
- **Live view and sound from outside the home network** — Home Assistant's STUN/TURN servers are now passed to go2rtc, which otherwise only offers its LAN address. Some networks, mobile ones in particular, still need a TURN server or a VPN: see [Remote viewing](README.md#remote-viewing)

### Bug fixes

- **Video no longer freezes about 40 seconds into a call Home Assistant placed** — the panel checks every call after 20 seconds with an empty frame. The reply counted that frame as a message, so the panel did not accept it and dropped the video
- **Doors open during a call Home Assistant placed** — the command had a wrong sequence number, so the panel could ignore it
- **An answered ring is hung up when it ends** — it was left open, and the panel could refuse the next call for a while
- **Last-ring picture is no longer black** — the first video frame of a ring is often black. The picture is now the best frame of the first 2.5 seconds. Idea and scoring from [superkekko's fork](https://github.com/superkekko/Comelit-intercom-HomeAssistant)
- **Last-ring picture updates when the bell rings during a video call** — the new picture was stored, but Home Assistant was not told

### Other changes

- **Quieter log after an actuator press** — the panel repeats its reply every few seconds until the call ends; the result is now logged once per press (repeats at debug)
- The client no longer needs a running event loop to be created (`time.monotonic()` instead of the loop's clock); no change in Home Assistant

## 1.9.1

### Bug fixes

- **Generic actuators ("Attuatore generico") open during a call** — during a ring or an answered call they got the entrance lock's in-call open, which the panel accepts and an actuator ignores (#5; the same on a 6741W in homebridge-comelit-doorbell#59). They now get their own command, sent inside the call, and a ringing call is not answered first. Confirmed on a 6741W (fw 2.1.0), before and after answering
- **The entrance lock still works after the actuator in the same call** — the panel ends the actuator command's own connection with a RELEASE that looks like the call's. Replies on the actuator's connection are kept apart, so the call goes on, and the log shows the connection of every release
- **Actuators are sent their own module and output** — the actuator frame carried a fixed module 255, output 1 (the panel's built-in actuator). The `module-index` / `output-index` from the panel's `actuator-address-book` are now used; module 255 still gets exactly the same bytes. Not yet tested on an external actuator module
- **Door log line no longer claims success it can't know** — when the panel answers none of the door frames, the log says the open was sent without confirmation instead of "opened successfully"

### Diagnostics

- Each door's addressing (address, output, module, actuator or not) and every entrance panel (id, name, address) are listed; the parsed doors are logged at debug

## 1.9.0

### Features

- **Live idle view** — `idle_mode: live` streams `idle_camera_entity` while the doorbell card is idle (Home Assistant's own `ha-camera-stream`: WebRTC or HLS), instead of a snapshot every `idle_refresh` seconds. It runs only while the card is idle and visible, stops when the app is in the background, on Start call and on a ring, and falls back to snapshots for a camera without stream support. Default stays `snapshot`
- **Start call now carries the door's audio** — on calls Home Assistant places, the 6701W sends the entrance's PCMA on the RTPC1 channel, not RTPC2 with the video. Outbound calls now read both channels, as answered rings already did; before, the audio was dropped and the call was silent
- **Door audio boost option** — the entrance's PCMA is very quiet (median about −59 dBFS on a 6701W), so it is now amplified before it reaches go2rtc: **Settings → Devices & services → Comelit → Configure → Door audio boost**, 0–20 dB, default 6 dB (twice as loud). Loud sounds are clipped at full scale. Applies to answered rings and Start call
- **"View live" is now "📞 Start call"** — clearer that it calls the intercom. `live_button_text` sets a different label

## 1.8.0

### Features

- **Doorbell card idle picture** — new `idle_camera_entity` (with `idle_refresh`, default 5 s) shows another camera's snapshot while nothing rings. The intercom has no picture outside a call, so the idle card used to show only a grey placeholder. The picture loads off-screen first and only refreshes while the card is visible
- **Doorbell card "View live"** — places a video call to the intercom from the idle card, with the door's audio (a 🔊 chip mutes it; `live_sound: false` starts muted), **Open Door** and **Hang up**. The panel does send PCMA on calls Home Assistant places (captured 2026-12-17, 218 frames in 10 s); talking back is not wired yet. Ends after `live_timeout` (default 120 s); `show_live_button: false` hides it
- **Hang up button** — an answered call now has a labelled red Hang up button next to Open Door
- **Card goes idle 10 s after Open Door**, matching the integration ending the call, instead of the stream retry placing a new call

## 1.7.0

### Bug fixes

- **Answering a ring is accepted by the panel** — the answer sent VOICESTATUS with our own address followed by a 2-byte `000c`; a 6701W (fw 2.4.3) never accepted it (no audio channel, the in-call door open ignored). It now sends the 8-byte SETUP_ACK `000c000000000000` on the ring's connection with the panel's current ack, byte-identical to what homebridge-comelit-doorbell sends there (captured 2026-11-24: the panel then sends its media request and VOICESTATUS, other receivers get RELEASE cause 10, and the in-call open trips the gate). The capabilities on a ring use `0x27`, as the Comelit app and that plugin send
- **A ring answered elsewhere is not a missed call** — the panel's RELEASE with cause 10 (another receiver answered) now ends Home Assistant's passive session without firing `missed_call`
- **Answer presses are serialised**, and a call only counts as answered once the panel acknowledged the answer
- **Doorbell card mic hint** — the chip no longer tells users without HA Cloud to "use the cloud URL": on plain http it asks for any https:// address (e.g. a reverse proxy), and on https it says the microphone permission was refused
- **Rings no longer stop after a ring answered elsewhere** — when another receiver answered within seconds (e.g. a HomeKit view with Homebridge's `answer-on-view`), the release arrived while Home Assistant was still starting the ring's video, the stop found nothing, and the ended session stayed behind: the VIP listener never came back and every later ring was missed (seen 2026-11-25). The release now waits for the start to finish before stopping, a session that ends after a stop request is cleared, and the 30 s health check restores a missing VIP listener (and re-registers) whenever no call holds the channel

### New features

- **Unlock during a ring** — opening a door while a ring is unanswered waits for the ring's video (up to 10 s), answers, opens inside the call and hangs up 5 s later unless the camera is being watched. The panel only releases a door during a ring for the receiver that answered it. In-call opens on an incoming call name our apartment as callee (official-app capture via cuchipandy/comelit-cuchicodex)
- **Talk-back in Home Assistant's camera dialog** — on HA 2026.11+ the intercom camera declares two-way audio, so the built-in dialog offers a microphone over WebRTC (Labs "two-way audio" preview)
- **Two config entries at once** — the local RTSP server falls back to a free port when 8557 is taken (e.g. monitor + door station entries)

## 1.6.0

### Bug fixes

- **Doorbell rings reach Home Assistant** — on a 6701W (firmware 2.4.3) no ring frame ever arrived on the integration's CTPP channel, while homebridge-comelit-doorbell, using the *same* user slot, received every ring. Three differences in the registration caused it, all fixed:
  - **Renewal ACKs are derived from the device's frame.** The 4 bytes after the CTPP prefix are the CTP connection id, sequence and ack, not a timestamp. Renewal checks were answered with a fixed `init_ts + 0x01010000`, which only matches the first check after the init; every later one got a stale ACK, the device dropped the registration and rings stopped. Renewals (and the listener's event ACKs) now use `ack_word()`: flip the connection id's top bit, echo the device's ack as our seq, acknowledge its seq + 1
  - **No blind ACK/FIN after the REGISTER.** The VIP registration no longer sends an `0x1800`/`0x1820` pair right after the init (the FIN read as a hang-up of the registration). It ACKs the device's own `0x1860/0x0010` renewal instead, and a ring arriving mid-registration is handed to the listener instead of being swallowed
  - **REGISTER carries its own connection id** (`timestamp & 0xFFFF`) instead of the fixed `0x18C2`; door and video flows keep the old value
- **The empty `0x1860` close from the device is answered with a FIN**, so it stops retransmitting it

### New features

- **Registration lease** — while idle, the REGISTER is re-sent in place every 2 minutes and the connection is rebuilt after 50 minutes (the device expires registrations after about an hour). Both wait while a call or video holds the CTPP channel
- **Ring events fire immediately** — the `ring` event (doorbell event entity, ringing sensor, counters) now fires as soon as the INVITE arrives instead of after passive video is up (~3+ s later). The last-ring image entity refreshes on a separate internal `ring_snapshot` push once its frame is stored

Thanks to [homebridge-comelit-doorbell](https://github.com/zmanuel1234/homebridge-comelit-doorbell) (Apache-2.0), whose working CTP framing on the same firmware showed the way; this is a Python reimplementation, not a code copy.

## 1.5.5

### Bug fixes

- **Live view works in HomeKit and Google Home** — those consumers pull video through `stream_source()` (HomeKit's ffmpeg, HA's HLS worker for Google) rather than the WebRTC offer path, and `stream_source()` returned nothing unless a call was already running, so their live view stayed blank outside a ring. A pull with no session now starts the intercom call, like opening the camera in a dashboard does, and returns the RTSP URL once the session is ready. Since these consumers give no close callback, the call is hung up once no RTSP client has been connected for 10 s (with a 20 s grace for the first client to connect); calls with an unanswered ring are left alone

## 1.5.4

### Maintenance

- **Fork metadata** — the manifest's documentation and issue-tracker links (shown in Home Assistant and HACS) and the code owner now point to the Danimal4326/comelit-man fork; README notes the fork and gives its HACS custom-repository URL

## 1.5.3

### Bug fixes

- **Door open works when the app sub-address differs from the relay output index** — regular-door frames (OPEN/CONFIRM and door_init) now name the sender as apt-address + apt-subaddress, the address our CTPP channel is registered under and the one the Android app uses in its PCAP-verified in-call door open. They previously used apt-address + output-index, which only coincides when both are the same number; on an intercom where Home Assistant sits at sub-address 3 and the gate is output 1, the device silently ignored every open. The relay is still selected by door_init's explicit output-index field. Actuator frames are unchanged (they have no separate relay field)

### New features

- **Opening the camera starts the intercom call** — the intercom only streams during a call, so the camera view (WebRTC) used to connect to an empty stream. A WebRTC offer now starts a video session when none is running, or waits for one already starting; the session then follows its usual 120 s timeout / restart-while-watched lifecycle
- **Closing the camera ends the call** — when the last viewer of a call that the camera view started goes away, the intercom call is hung up after a 5 s grace period instead of running to its 120 s timeout. Calls started by a doorbell ring or the Start button are left alone

## 1.5.2

### Bug fixes

- **WebRTC works with Home Assistant's built-in go2rtc** — stream registration and WebRTC signaling no longer assume go2rtc's API on `127.0.0.1:1984`. The HA-managed go2rtc server (OS/Container) listens only on a Unix socket with generated credentials, so live view failed with `Cannot connect to host 127.0.0.1:1984`. The integration now uses the session and URL HA's `go2rtc` integration publishes (including a user-configured `go2rtc: url:`), falling back to port 1984 only when that integration isn't set up; `go2rtc` is declared as an `after_dependency` so it is ready before stream registration

## 1.5.1

### Bug fixes

- **go2rtc calls use HA's shared aiohttp session** — stream registration no longer creates a standalone `ClientSession`

### Maintenance

- Strict typing hardened: all 12 `type: ignore` suppressions eliminated; mypy strict clean
- Test coverage restored to 100% across all 32 source files (4014/4014 statements, 1064 tests)
- Quality audit re-swept at v1.5.x (Sweep 6); README changelog brought current

## 1.5.0

### New features

- **Dedicated device user** — opt in during setup and the integration creates its own account on the intercom and mints its own token, rather than reusing one that belongs to a phone. The device allows a single listener per identity, so a shared token makes Home Assistant and the Comelit app kick each other off. Verified end to end against a 6701W
- **Lock entities** — each door is now also a lock (`LockEntityFeature.OPEN`) for HomeKit, voice assistants, and the lock card. The door buttons remain, and keep the stop-video-after-open behaviour
- **Ring sensors** — last-ring timestamp and cumulative ring count, both restored across restarts; plus ringing and connectivity binary sensors
- **Per-caller doorbell entities** — created on the first ring from a new call origin, so multi-entrance systems can automate per door; a floor door appears as "Floor call"
- **Broader device support** — address parsing now covers apartment-block numeric addresses and kit-mode dropped prefixes alongside the `SB` form, and the floor-door origin tag is honoured. 6701W behaviour is unchanged
- **Doorbell card** — sections-view sizing via `getGridOptions()`, and the card is now offered in the picker when adding a doorbell entity, prefilled from the same device. The Open Door control accepts a button or a lock entity

### Bug fixes

- **Token auto-extraction was broken** — the backup scan matched `etc/comelit/facerecognitionusers.cfg`, which sorts before the real `users.cfg` and contains no token, so setup with a blank token field failed outright. Verified against the device before and after
- **Video no longer runs forever after a ring** — sessions restart only while something is actually watching, instead of cycling every 120 s until stopped by hand

### Maintenance

- Options changes now reload through `OptionsFlowWithReload`; the config-entry update listener it replaces was deprecated and would have become an error in HA 2026.12
- `DhcpServiceInfo` imported from its canonical location; Lovelace resources accessed through the typed `LOVELACE_DATA` key; platforms use `AddConfigEntryEntitiesCallback`
- Minimum Home Assistant version is now declared in `hacs.json` (2026.2.3)
- `docs/PROTOCOL.md` documents the device's web UI, user table, and identity-minting sequence, with every claim tagged by how it was verified

## 1.4.0

### New features

- **Two-way audio validated end-to-end** — talk-back from the doorbell card to the entrance speaker confirmed live (echo loopback). Mic TX now matches the session's media transport (TCP RTPC channel on inbound calls — the previous UDP-only path was never audible), payloads are burst-smoothed and re-chunked to exact 20 ms frames, and PCMU backchannel audio is converted to A-law
- **Doorbell card is a full answer station** — built-in WebRTC player over HA's native signaling (`camera/webrtc/*`), so streaming works on the local URL and remotely (Nabu Casa TURN); mic captured on HTTPS origins with a clear "mic needs HTTPS" indicator on http; Open Door buttons in both ringing and answered states
- **Backchannel negotiated per ONVIF convention** — main audio m-line carries no direction attribute (go2rtc previously read `a=sendonly` as a client-mic track and never subscribed audio); the mic m-line is advertised only when the client sends `Require: ...backchannel`
- **go2rtc WebSocket signaling with trickle ICE** — the camera provider forwards answers and ICE candidates both directions; HA's native camera player now works against the intercom too
- **Rings during an active video call fire events** — previously dropped by the session's CTPP monitor
- **Real missed-call detection** — `missed_call` fires when a ring's passive session ends unanswered, deduplicated against retransmits
- **Video sessions end when nobody is watching** — no more perpetual 120 s session cycling after every ring
- **RFC 3550/3551 audio pause encoding** — RTP timestamps advance by wall clock across transmission pauses, marker bit set on resume

### Bug fixes

- **Doorbell card vanished on ring** — a display-style toggle bug collapsed the card the moment a ring arrived
- **Inbound-ring dedup** — device `0x18C0` retransmits are deduplicated by `(entrance, ring_ts)`; late retransmits no longer tear down a live session
- **go2rtc stream registration reports failures** — HTTP errors log a warning with the static-entry fallback instead of false success

## 1.2.0

### New features

- **Inbound video auto-starts on ring** — when a visitor presses the doorbell the integration immediately answers and starts the video feed; no manual button press required
- **Audio sender starts with video** — PCMA audio path to the device opens automatically when the inbound video session is established (device requires this for video to flow)
- **go2rtc backchannel stay-alive** — RTSP audio feed now sends silent PCMA at the correct 20 ms cadence between calls so go2rtc's WebRTC session stays connected in the browser; silence is suppressed during live calls to avoid glitches
- **Doorbell card updated** — live video appears immediately on ring (not waiting for Answer); `answer_entity` replaces `start_entity` in the card config; pressing Answer activates two-way audio

### Bug fixes

- **Camera `rtp_receiver` race condition** — `async_camera_image` now captures `rtp_receiver` as a local variable before any `await`; previously the receiver could be set to `None` during the 2 s frame wait, causing `AttributeError: 'NoneType' object has no attribute 'latest_frame'`
- **Duplicate audio sender guard** — `start_audio_sender` is a no-op if the sender task is already running, preventing duplicate audio streams on re-entry
- **VIP listener restored on video start failure** — if `session.start()` raises, `_ensure_vip_listener` is called so the coordinator's CTPP channel stays open for future doorbell events

### Notes

- **Two-way audio (phone → intercom) is a work in progress** — the integration side is wired (Answer button → `answer_inbound()` → PCMA sender + device answer sequence; go2rtc backchannel via RTSP ANNOUNCE/RECORD), but end-to-end mic audio from the companion app to the intercom speaker has not been fully validated. The `webrtc-camera` card must be configured with `microphone: true` and the mic unmuted in the card for audio to flow.

## 1.1.1

### Bug fixes

- **Answer Doorbell button now enabled by default** — `button.<name>_answer_doorbell` is visible without manually enabling it in the entity registry
- **Standard `ring` event type** — `event.<name>_doorbell` now fires `ring` (HA standard for `EventDeviceClass.DOORBELL`) instead of the custom `doorbell_ring` type; automations using `to: "doorbell_ring"` must be updated to `to: "ring"`

## 1.1.0

### New features

- **Inbound call answer** — when a visitor presses the doorbell, the integration automatically answers the call and starts the video feed. An "Answer Doorbell" button entity starts two-way audio. A `missed_call` event fires if the ring times out unanswered.
- **go2rtc two-way audio** — when go2rtc is present, the RTSP stream is registered with `#backchannel=1` so microphone audio from the HA companion app or a WebRTC-capable browser flows back to the intercom speaker (ONVIF Profile T backchannel via ANNOUNCE/RECORD).

### Bug fixes

- Fixed ACK handling for registration renewals arriving during the inbound answer sequence.

## 1.0.2

### Bug fixes

- **`av` version constraint** — relaxed `av>=12.0.0,<13` to `av>=12.0.0`; HA ships `av==16.0.1` which the old upper bound blocked, preventing the integration from loading at all

## 1.0.1

CI and tooling improvements; no user-facing changes.

### CI / tooling

- **Pre-commit hooks** — ruff, mypy, and trailing-whitespace checks run locally before every commit
- **Pinned CI deps** — all test dependencies pinned for reproducible runs; `pytest-homeassistant-custom-component` compat fixes applied
- **mypy strict** — resolved all 37 real type annotation errors; 18 remaining false-positives are HA-stub artefacts (disappear with HA installed)
- **ruff** — resolved all remaining violations (B904, UP040, UP041, SIM, I001, F401)
- **Coverage** — 618 tests, 87% coverage; `client.py` at 99%, `protocol.py` at 100%
- **BOM fix** — stripped UTF-8 BOM from `__init__.py` and `const.py`
- **Gold audit** — all 19 Gold quality-scale rules verified PASS; BL-007 logging hygiene applied

## 1.0.0

First stable release. All Silver-tier HA integration quality-scale rules are met except test coverage (BL-023, tracked).

### Integration quality improvements

- **Reauthentication flow** — token rotation no longer requires deleting and re-adding the integration; use Settings → Integrations → Comelit Man → Re-authenticate
- **Reconfigure flow** — change host, port, or token without removing the integration
- **Entity availability** — camera and doorbell event entities now auto-mark unavailable when the coordinator loses connectivity (inherits `CoordinatorEntity`)
- **Reconnect logging** — disconnected/reconnected transitions logged exactly once per event (edge-detected)
- **Parallel updates** — `PARALLEL_UPDATES = 0` declared on all platform modules per HA quality scale
- **Entity quality** — `EventDeviceClass.DOORBELL` on the doorbell event entity; Start/Stop Video buttons are `DIAGNOSTIC` category and disabled by default; icon translations moved to `icons.json`
- **Shared entity base class** (`entity.py`) — eliminates boilerplate from button, camera, and event files

### HA integration best practices

- **Diagnostics** — `diagnostics.py` endpoint (token redacted)
- **Repair issues** — authentication failures surface a repair prompt in the HA UI
- **DHCP discovery** — device auto-discovered on the local network via hostname pattern
- **Exception translations** — door-open and video-call failures produce translated user-facing messages
- **HA-managed HTTP session** — `async_get_clientsession(hass)` used for token extraction
- **Strict mypy type checking** — full strict mode with `py.typed` marker; enforced in CI
- **FCM cleanup** — `async_remove_entry` unregisters push channel when integration is removed

### CI

- 570 tests, 85% coverage baseline; `pytest-cov` threshold gate in CI
- mypy strict + ruff + hassfest + HACS validation on every push and PR

## 0.1.4.3

- **Rename**: integration domain changed from `comelit_local` to `comelit_man` — all entity IDs, domain references, and Lovelace card URLs updated
- **Feature**: `door_opened` VIP event now exposed as an event type on `event.<name>_doorbell`
- **Fix**: RTSP server binds to fixed port 8557 for static go2rtc configuration

## 0.1.4.2

**Door open fixes:**
- **Fix: standalone door open broken** — ACK pair (`0x1800`/`0x1820`) was sent on all paths; standalone door open must never send it. Added `send_ack=False` parameter to `ctpp_init_sequence`
- **Fix: `read_response_ctpp` was never awaited** — device responses were not drained, leaving stale data in the socket buffer
- **Fix: inverted actuator/door init messages** — swapped ternary caused actuator to send `encode_door_init` and vice versa
- **Fix: missing `await` and wrong class reference** — `open_ctpp_channel` and `_open_door_on_channel` were not awaited; `DeviceConfig` class was passed instead of the config instance
- **Fix: `_CTPP_RESPONSE_MIN_LEN` constant** — replaced magic number `8` in response length guard with a named constant

**Refactor:**
- **Unified door open entry point** — removed `open_door_fast` / `open_door_standalone` / `_open_regular_on_channel` / `_open_actuator_on_channel`; single `open_door` selects fast or standalone path automatically

**Tests:**
- **End-to-end door flow coverage** — new `test_door_flow.py` exercises the full chain with only the TCP client mocked; includes regression test for `send_ack=False`

**Video fixes:**
- **Fix: door open during video triggered CTPP re-establishment** — relay response `0x1840/0x0003` was misclassified as CALL_END; monitor now inspects the sub-field and bare-ACKs relay confirmations
- **Fix: video auto-restarted after door-open ended the call** — user-stopped flag is now set the moment the door button is pressed
- **Fix: `AttributeError` on concurrent `async_stop_video`** — session is now snapshotted and cleared atomically before awaiting stop-callbacks

## 0.1.4.1

- **Fix: door open when notifications are enabled** — restored the full 6-step CTPP sequence that was accidentally simplified in 0.1.4 (added back `encode_door_init` / `encode_actuator_init` between the OPEN/CONFIRM pairs); regular-door and actuator opens now work reliably on the shared CTPP channel
- **Fix: duplicate door_opened warnings** — no longer ACK the `0x1860/0x0003` VIP event; the device retransmits briefly and stops on its own, so the "RETRANSMIT: our previous ACK was not accepted" warnings after each door open are gone

## 0.1.4

> **⚠ Breaking change — entity IDs have changed**
>
> Entity IDs are now derived from the integration's **title** instead of the hardcoded string `"Comelit Intercom"`.
> If you added the integration before this version, your entity IDs may have changed (e.g. from
> `button.comelit_intercom_actuator` to `button.comelit_192_168_1_111_actuator` if no custom name was set).
>
> **Fix:** remove and re-add the integration, giving it a friendly name (e.g. `Front Door`) in the new Name field.
> Entities will then be stable going forward (e.g. `button.front_door_actuator`).

- **Custom integration name** — new optional "Name" field in the config flow sets the integration title and entity prefix; leave blank to use the host IP
- **Options flow** — enable or disable doorbell notifications after setup via Settings → Integrations → Configure without removing and re-adding the integration
- **Reliable doorbell detection** — replaced the FCM-based PUSH mechanism with a persistent CTPP channel listener (VIP events); actual call events are now received as binary messages on the device's local TCP channel, not via cloud FCM
- **Doorbell notification card** — new `comelit-doorbell-card` auto-registered on startup; shows ring alert with Answer/Dismiss buttons and transitions to live stream when answered
- **Door open during active video** — pressing a door button while video is active sends a single message on the existing CTPP channel (PCAP-verified Android app behaviour); no second TCP connection
- **Faster door open** — when notifications are enabled, the CTPP channel is already open so door open skips the init handshake entirely (~30 ms vs ~2 s)
- **Single shared TCP connection** — video signaling, VIP event listening, and door control share the coordinator's TCP connection; eliminates conflicts when the device only accepts one client at a time
- **Door auto-stop** — pressing a door button while video is active automatically stops the video session 10 s later
- **Faster time-to-first-frame** — RTSP `PLAY` response is gated until video RTP is flowing, preventing HA's stream worker from erroring on an empty stream; RTCP Sender Reports eliminate "no reference clock" delays in go2rtc, VLC, and browsers
- **Accurate camera state** — `is_streaming` property reflects the active session so the Lovelace card transitions correctly and go2rtc attaches via WebRTC on the first video session
- **TCP keepalive probe** — push-info re-sent every 90 s keeps the connection alive during idle periods; prevents false reconnect cycles when the device is reachable but quiet

## 0.1.3

- **Video renewal** — inline re-establishment on CALL_END (~30s) without TCP reconnect; video is uninterrupted
- **Custom Lovelace card** — play-button UI auto-registered on HA startup; no manual resource configuration needed
- **Concurrent session protection** — a second video start while one is in progress is immediately rejected, preventing CTPP negotiation conflicts
- **TCP video fallback** — video works via TCP (RTPC2) when UDP is blocked by NAT/firewall
- **Consistent entity naming** — all entities use the `comelit_intercom_` prefix (e.g., `button.comelit_intercom_actuator`, `camera.comelit_intercom_live_feed`)

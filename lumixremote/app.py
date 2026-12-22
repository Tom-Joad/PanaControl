"""Web interface for the LUMIX remote control.

Three strands run side by side:

  * a background thread keeps the registration alive, polls `getstate` every
    few seconds and kicks the stream when it stalls
  * `LiveStream` receives the UDP frames, unchanged
  * FastAPI serves the interface, the MJPEG output and the command routes
  * `MediaManager` lists the cards and downloads files while the media view
    is open

Only one connection to the camera exists, no matter how many browsers watch.

Start:
    python3 -m lumixremote.app
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import os
import pathlib
import signal
import sys
import threading
import time
import tomllib
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import AsyncIterator, Callable
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from . import __version__, dns, logging_setup
from .camera import BadReply, Camera, CameraState, LumixError, NotReachable
from .events import EventSubscriber
from .media import MediaManager
from .stream import LiveStream

log = logging.getLogger("lumixremote.app")

STATIC_DIR = pathlib.Path(__file__).parent / "static"

# Separator in the multipart stream. The header names it without dashes, the
# separator lines in the body carry them; that is what browsers expect.
BOUNDARY = "frame"

# The mode change via recmode takes longer on the device than the five
# seconds httpx uses by default. If it runs into the timeout, the camera does
# not stream and answers the next call with err_busy.
CAMERA_TIMEOUT = 15.0


# ---------------------------------------------------------------------- #
# Configuration
# ---------------------------------------------------------------------- #

@dataclass
class Config:
    """Settings from config.toml, each overridable by an environment variable.

    The environment takes precedence so that a container can run without a
    mounted configuration file.
    """

    camera_ip: str = ""
    device_name: str = "lumix-remote"
    stream_port: int = 49199
    web_host: str = "127.0.0.1"
    web_port: int = 8080
    # Host names besides the ones that can't be taken over (see host_allowed).
    allowed_hosts: tuple[str, ...] = ()
    # Where files from the camera's cards are saved; empty switches that off.
    download_dir: str = ""
    # TCP port the camera reports its events to; 0 switches them off.
    event_port: int = 49198
    # Address the camera reports to, when it is not this machine's own
    # (Docker with port mapping: the host's address).
    event_host: str = ""
    # Variables that replaced a different value from the configuration file.
    overridden: tuple[str, ...] = ()

    @classmethod
    def load(cls, path: pathlib.Path | None = None) -> "Config":
        path = path or pathlib.Path(os.environ.get("LUMIX_CONFIG") or "config.toml")
        data: dict = {}
        if path.exists():
            try:
                with path.open("rb") as fh:
                    data = tomllib.load(fh)
            except (tomllib.TOMLDecodeError, UnicodeDecodeError, OSError) as exc:
                raise SystemExit(f"cannot read {path.name}: {exc}") from exc
        else:
            # Normal in the container, where the settings come from the
            # environment; "starting" stays the first line.
            log.debug("config_file_missing", extra={"path": str(path)})

        def section(name: str) -> dict:
            value = data.get(name, {})
            if not isinstance(value, dict):
                raise SystemExit(f"[{name}] in the configuration must be a table, "
                                 f"got {value!r}")
            return value

        camera, stream, web = section("camera"), section("stream"), section("web")
        media, events = section("media"), section("events")
        overridden: list[str] = []

        def note_override(env: str, table: dict, key: str) -> None:
            if env in os.environ and key in table and os.environ[env] != str(table[key]):
                overridden.append(env)

        def text(env: str, table: dict, key: str, default: str) -> str:
            note_override(env, table, key)
            value = os.environ.get(env, table.get(key, default))
            if not isinstance(value, str):
                raise SystemExit(f"{env} / {key} must be text, got {value!r}")
            return value

        def port(env: str, table: dict, default: int, allow_zero: bool = False) -> int:
            note_override(env, table, "port")
            raw = os.environ.get(env, table.get("port", default))
            try:
                number = int(raw) if not isinstance(raw, bool) else -1
            except (TypeError, ValueError):
                number = -1
            if not (0 if allow_zero else 1) <= number <= 65535:
                lowest = "0 (off) or 1" if allow_zero else "1"
                raise SystemExit(
                    f"{env} must be a port number from {lowest} to 65535, got {raw!r}")
            return number

        if "LUMIX_ALLOWED_HOSTS" in os.environ:
            hosts = os.environ["LUMIX_ALLOWED_HOSTS"].split(",")
        else:
            hosts = web.get("allowed_hosts", [])
            if isinstance(hosts, str):
                hosts = [hosts]
        if not isinstance(hosts, list) or not all(isinstance(h, str) for h in hosts):
            raise SystemExit("allowed_hosts must be a host name or a list of host names, "
                             f"got {hosts!r}")
        # Ports and brackets are removed like from the Host header, or an
        # entry such as "cam.example.com:8443" would never match.
        allowed_hosts = tuple(name for name in map(host_name, hosts) if name)

        cfg = cls(
            camera_ip=text("LUMIX_CAMERA_IP", camera, "ip", "").strip(),
            device_name=text("LUMIX_DEVICE_NAME", camera, "device_name", "lumix-remote"),
            stream_port=port("LUMIX_STREAM_PORT", stream, 49199),
            web_host=text("LUMIX_WEB_HOST", web, "host", "127.0.0.1"),
            web_port=port("LUMIX_WEB_PORT", web, 8080),
            allowed_hosts=allowed_hosts,
            download_dir=text("LUMIX_DOWNLOAD_DIR", media, "download_dir", "").strip(),
            event_port=port("LUMIX_EVENT_PORT", events, 49198, allow_zero=True),
            event_host=text("LUMIX_EVENT_HOST", events, "host", "").strip(),
        )
        cfg.overridden = tuple(overridden)
        if not cfg.camera_ip:
            raise SystemExit(
                "No camera address configured. Either copy config.example.toml "
                "to config.toml and set ip, or set LUMIX_CAMERA_IP."
            )
        return cfg


# ---------------------------------------------------------------------- #
# Exposure values
# ---------------------------------------------------------------------- #

# Standard aperture series in third stops. The computed value is always
# slightly off (1280/256 gives 5.66, the marking says f/5.6), so it is snapped
# to this series, as the camera does on its own display.
FNUMBER_SCALE = (
    1.0, 1.1, 1.2, 1.4, 1.6, 1.8, 2.0, 2.2, 2.5, 2.8, 3.2, 3.5, 4.0, 4.5,
    5.0, 5.6, 6.3, 7.1, 8.0, 9.0, 10.0, 11.0, 13.0, 14.0, 16.0, 18.0, 20.0,
    22.0, 25.0, 29.0, 32.0, 36.0, 40.0, 45.0, 51.0, 57.0, 64.0,
)


def av_to_fnumber(raw: int) -> str:
    """Convert an APEX aperture value into a marked f-number.

    The camera keeps aperture and shutter speed as Av and Tv in steps of
    1/256, with N = 2^(Av/2). Checked on the device: Av 1280 is f/5.6, Av 925
    the f/3.5 of the mounted lens.
    """
    value = 2 ** (raw / 256 / 2)
    snapped = min(FNUMBER_SCALE, key=lambda f: abs(f - value))
    return f"f/{snapped:.1f}" if snapped < 10 else f"f/{snapped:.0f}"


def lens_anchor(lens_reply: str) -> bytes | None:
    """Build the search pattern the aperture follows in the stream header.

    The reply to `getinfo&type=lens` starts with the lens limits in the same
    1/256 encoding. Exactly these two numbers stand in the datagram header
    right before the current aperture, each followed by 0x0100. The header has
    no fixed length, so it is searched rather than computed, as with the JPEG
    start.
    """
    parts = lens_reply.split(",")
    values: list[int] = []
    for part in parts[1:5]:
        if "/" in part:
            try:
                values.append(int(part.split("/")[0]))
            except ValueError:
                return None
    if len(values) < 2 or not all(0 <= v <= 0xFFFF for v in values[:2]):
        return None
    return (values[0].to_bytes(2, "big") + b"\x01\x00"
            + values[1].to_bytes(2, "big") + b"\x01\x00")


def aperture_from_header(header: bytes, anchor: bytes) -> str:
    """Read the current aperture from the stream header. Empty if unclear."""
    if not header or not anchor:
        return ""
    pos = header.find(anchor)
    if pos < 0 or pos + 10 > len(header):
        return ""
    return av_to_fnumber(int.from_bytes(header[pos + 8:pos + 10], "big"))


def values_from_menu(allmenu: str, name: str) -> list[str]:
    """Extract the allowed values of a setting from the camera's menu definition.

    The camera supplies the list itself, so the interface has nothing to guess
    and other models are covered too. Duplicates occur: the same value
    appears in several menu contexts.
    """
    try:
        root = ET.fromstring(allmenu)
    except ET.ParseError:
        return []
    seen: dict[str, None] = {}
    for item in root.iter("item"):
        if item.get("cmd_type") == name and item.get("cmd_mode") == "setsetting":
            value = item.get("cmd_value")
            if value and value != "__value__":
                seen.setdefault(value, None)
    return list(seen)


def focus_from_reply(reply: str) -> dict | None:
    """Lens position from the reply to a focus step.

    `ok,<position>,<maximum>,<?>,<?>,<?>,<mm>/<position>,...`: the pairs at
    the end are the lens's distance scale. The distance is interpolated from
    it and is an estimate, like the scale on a lens barrel.
    """
    parts = [p.strip() for p in reply.split(",")]
    try:
        position, maximum = int(parts[1]), int(parts[2])
    except (IndexError, ValueError):
        return None
    scale: list[tuple[int, int]] = []       # (position, millimetres)
    for part in parts[3:]:
        if "/" in part:
            try:
                mm, pos = (int(v) for v in part.split("/", 1))
            except ValueError:
                continue
            if mm > 0 and pos > 0:
                scale.append((pos, mm))
    scale.sort()
    distance = None
    for (p0, d0), (p1, d1) in zip(scale, scale[1:]):
        if p0 < p1 and p0 <= position <= p1:
            # Distances halve from mark to mark, so interpolate in the log.
            share = (position - p0) / (p1 - p0)
            distance = round(d0 * (d1 / d0) ** share)
            break
    return {"position": position, "max": maximum, "distance_mm": distance}


# ---------------------------------------------------------------------- #
# Connection keeper
# ---------------------------------------------------------------------- #

class Controller:
    """Owns the single camera session and keeps it alive.

    Everything that talks to the camera happens either in this thread or under
    the camera's own lock, so command routes and keepalive cannot interleave.
    """

    TICK = 1.0              # base tick of the loop
    POLL_INTERVAL = 5.0     # getstate as keepalive
    RETRY_DELAY = 5.0       # wait after a failed connection attempt
    CHURN_WINDOW = 45.0     # sessions held this briefly count as a dispute
    CHURN_ALARM = 2         # warn after this many in a row
    BAD_REPLY_LIMIT = 3     # unreadable or busy replies in a row before the session is dropped
    RETRY_MAX = 60.0        # upper limit of the growing wait
    # Minimum gap between two startstream calls, and the grace period after
    # the first. Measured on the device: a second call three seconds after the
    # first is answered with err_busy and takes the session down with it. The
    # camera needs this time to start up.
    RESTART_COOLDOWN = 8.0

    # Settling after the registration. The camera drops into playback mode on
    # its own (measured at 2.3 s), and recmode brings it back. How long that
    # takes varies a lot: once it was ready after 3.3 s, another time recmode
    # was only acknowledged after more than five seconds. A fixed wait never
    # fits, so the code waits for the state, not for the clock.
    SETTLE_POLL = 0.5       # gap between state polls while settling
    SETTLE_STABLE = 2.0     # 'rec' must hold this long without a break
    SETTLE_TIMEOUT = 40.0   # after this, try anyway
    SETTLE_RETRY = 8.0      # gap between two recmode attempts

    # Recording after a lost session. The camera at times stops answering for
    # a minute or two and then refuses the old session; registering again is
    # the only way back, and it ends the running recording. Seen on the
    # device: 'rec' was still 'on' right after the registration and 'off' a
    # few seconds later, with the camera in playback. A recording that ends
    # this soon after a registration was ended by it and is started again;
    # one that ends later was stopped on purpose (on the camera, card full,
    # battery) and stays stopped. Only a recording that was running when the
    # session was lost is resumed, and only after the next registration.
    RESUME_WINDOW = 90.0
    # A recording is resumed only if the camera was silent for less than this
    # when it came back. After a longer outage (switched off during the
    # recording, on again hours later) nobody expects a recording to start by
    # itself.
    RESUME_MAX_OUTAGE = 600.0
    RESUME_TRIES = 3        # per registration
    # After the recording has ended, the camera still drops into playback on
    # its own, seen 6 to 11 s after the registration. A video_recstart before
    # that is refused with err_critical. So the start waits for the drop and
    # for recmode; if no drop comes, it goes ahead after this long in 'rec'.
    RESUME_NO_DROP = 20.0

    # After an acknowledged stop the camera is still busy ending the recording:
    # its 'done' event came about 1.5 s after the command. How long 'rec' stays
    # 'on' is unmeasured, so for this long an 'on' is taken for the recording
    # that was just stopped.
    STOP_GRACE = 5.0

    # Why a recording ended, as the camera reports it in an event. 'done' is
    # the answer to a stop by command and needs no words.
    REC_END_REASONS = {
        "err_UsrStp": "Stopped on the camera",
        "err_SDfull": "The card is full",
        "err_MemFull": "The memory is full",
        "err_SpdInsuf": "The card is too slow",
        "err_Tempa": "The camera is too hot",
        "err_wr": "Write error on the card",
        "err_UpLimit": "The recording limit was reached",
        "err_CrFold": "No folder could be created on the card",
    }

    # Settings of the bar, each set and read back on the device.
    # The shutter is set as an angle, as on the camera in video; the camera
    # names the angles it offers, which it doesn't for shutter speeds.
    BAR_SETTINGS = ("iso", "shtrspeed_angle", "whitebalance", "exposure")

    # Gap between two attempts to read the menu or the lens again, and how
    # often per registration the menu is asked for, which is large.
    READ_AGAIN = 60.0
    MENU_TRIES = 5

    # The media view needs playback. Gap between two playmode attempts.
    PLAYMODE_RETRY = 8.0

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._stop = threading.Event()
        self.camera = Camera(cfg.camera_ip, device_name=cfg.device_name,
                             timeout=CAMERA_TIMEOUT, stop=self._stop)
        self.stream = LiveStream(port=cfg.stream_port, source=cfg.camera_ip)

        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._release_lock = threading.Lock()
        self._released = False

        self._state = CameraState()
        self._status = "connecting"
        self._error = ""
        self._cammode = ""
        self._restarts = 0
        self._last_poll = 0.0
        self._last_restart = 0.0
        self._streaming = False
        self._recmode_tried = False
        self._recmode_error = ""
        self._recmode_at: float | None = None   # when it was last sent
        self._kick_suppressed = False
        self._registered_at = 0.0
        self._churn = 0
        self._refused = 0       # registrations refused in a row
        self._unreachable_since: float | None = None
        # When the camera last answered a state poll; None until the first.
        self._last_seen: float | None = None
        self._bad_replies = 0
        # Whether a recording should be running: set by a start through the
        # app or a recording seen on the camera, cleared by a stop through
        # the app or a recording that ended while the session held.
        self._rec_wanted = False
        # A resume is allowed only for a recording that was running when the
        # session was lost, and only for the registration that follows. A
        # recording started later, or stopped after the window, stays stopped.
        self._resume_armed = False
        # True until the first state poll after a registration: a recording
        # seen running then was running before it, also after a restart of
        # the app, and arms the resume like a lost session does.
        self._first_poll = False
        # Counts stops through the app, so a poll that started before a stop
        # can't bring the ended recording back.
        self._stop_seq = 0
        # When the camera acknowledged the last stop, see STOP_GRACE.
        self._stopped_at: float | None = None
        # Neither playmode nor recmode may reach a camera that records. A
        # start through the app is only known to be a recording once the
        # camera has answered it, so the lock is held over the start, over
        # opening the cards and over every change of mode; the counter tells
        # a change of mode that the state it was decided on is out of date.
        self._mode_lock = threading.Lock()
        self._start_seq = 0
        self._rec_mode_since: float | None = None
        self._rec_off_since: float | None = None
        self._rec_dropped = False
        self._connected_at = 0.0
        self._resumes = 0
        # The settings of the bar: current value and what may be chosen.
        self._settings: dict[str, str] = {}
        self._setting_values: dict[str, list[str]] = {}
        self._setting_turn = 0
        # Lens position, known only after a focus step: the camera has no
        # call that just reads it.
        self._focus: dict | None = None
        # The card slot that was active when the media view was opened.
        self._media_slot = ""
        self._lens_anchor = b""
        # When the lens and the menu were last asked for, see _catch_up.
        self._lens_read_at: float | None = None
        self._menu_read_at: float | None = None
        self._menu_tries = 0
        # The last end of a recording that was not asked for here, for the
        # interface: {"code", "text", "at"}; None after the next start.
        self._rec_end: dict | None = None
        self.events = EventSubscriber(cfg.camera_ip, cfg.event_port, self.on_event,
                                      host=cfg.event_host)
        # The media view is open: the camera stays in playback, no live view
        # is requested and no recording is started.
        self._media = False
        self._last_playmode = 0.0
        # Last known session, so the shutdown can still send stopstream when
        # the connection counts as lost.
        self._stale_session: str | None = None

    # ------------------------------------------------------------------ #

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run, name="lumix-controller", daemon=True
        )
        self._thread.start()
        self.events.start()

    def on_event(self, group: str, value: str) -> None:
        """A report from the camera; called in the event listener's thread.

        Events only add knowledge: why a recording ended, and that the state
        is worth reading now instead of at the next poll. What is recording
        and what gets resumed is still decided from the state query alone.
        """
        if group == "VRec":
            if value == "start":
                with self._lock:
                    self._rec_end = None
            elif value != "done":
                with self._lock:
                    self._rec_end = {
                        "code": value,
                        "text": self.REC_END_REASONS.get(
                            value, f"The camera ended the recording ({value})"),
                        "at": time.time(),
                    }
                log.warning("recording_ended_by_camera", extra={"reason": value})
            # Read the state right away, not up to a poll interval later.
            # Only for these: the Sync reports around a recording come in
            # bursts, at the moment the camera is busiest.
            self._last_poll = 0.0

    def stop(self) -> None:
        """Ordered shutdown. Must run on every path that ends the process.

        Without `stopstream` the camera keeps the remote session occupied and
        answers every later command with err_busy until it is power cycled.
        Called a second time, it waits for the first call and does nothing.
        """
        self._stop.set()
        with self._release_lock:
            if not self._released:
                self._release()
                self._released = True

    def _release(self) -> None:
        if self._thread:
            self._thread.join(timeout=3.0)
        # A session marked as lost is released too. Seen on the device: after
        # an err_busy, session_id was None and stopstream was skipped, which
        # is exactly when the camera needs it.
        if not self.camera.connected and self._stale_session:
            self.camera.session_id = self._stale_session
        try:
            if self.camera.connected:
                log.info("session_releasing")
                self.camera.stop_stream()
        finally:
            self.stream.stop()
            self.camera.close()
            # Last: nothing may stand between the shutdown and stopstream.
            self.events.stop()

    # ------------------------------------------------------------------ #

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                if self.camera.connected:
                    self._maintain()
                    self._stop.wait(self.TICK)
                else:
                    self._establish()
            except NotReachable as exc:
                # Network briefly gone; the session stays.
                self._endure(exc)
            except BadReply as exc:
                self._garbled(exc)
            except LumixError as exc:
                if self._stop.is_set():
                    return
                if exc.reply == "err_busy" and self.camera.connected:
                    # "Busy right now" at first (protocol.md); only when it
                    # goes on, the session is given up.
                    self._garbled(exc)
                    continue
                # The camera answered and refused. That is different; only a
                # fresh attempt helps.
                self._fail(exc)
                self._stop.wait(self._backoff())
            except Exception:
                # A bug or an unexpected reply must not end this thread: the
                # app would stay up without ever reconnecting. The session is
                # left alone, as with a dropout, so a recording isn't at risk.
                log.exception("keeper_error")
                self._stop.wait(self.RETRY_DELAY)

    def _garbled(self, exc: LumixError) -> None:
        """A reply that could not be read, or err_busy: tolerated a few times
        in a row.

        One such reply says nothing about the session, and dropping it
        would end a running recording with the re-registration. Only a
        repeated one counts as a loss. Without a session, it is an ordinary
        failed attempt.
        """
        if self.camera.connected:
            self._bad_replies += 1
        if not self.camera.connected or self._bad_replies >= self.BAD_REPLY_LIMIT:
            self._bad_replies = 0
            self._fail(exc)
            self._stop.wait(self._backoff())
            return
        log.warning("state_query_busy" if exc.reply else "reply_unreadable", extra={
            "count": self._bad_replies, "error": str(exc)})
        self._stop.wait(self.TICK)

    def _endure(self, exc: NotReachable) -> None:
        """Sit out a dropout. The session is never given up over silence.

        Seen on the device: a running recording survives the dropout and only
        dies at the re-registration afterwards. The session stays valid on the
        camera while the network is gone, so it is kept and polling simply
        continues.

        A time limit would gain nothing here either: re-registering is only
        possible when the camera answers. Once it does, the next reply shows
        where things stand: either it accepts the old session, or it refuses
        and the other branch takes over.
        """
        if not self.camera.connected:
            # No session to protect yet: the ordinary connection attempt
            # against a silent camera.
            self._set(status="offline", error=str(exc))
            self._stop.wait(self.RETRY_DELAY)
            return

        if self._unreachable_since is None:
            self._unreachable_since = time.monotonic()
            log.info("camera_unreachable", extra={"error": str(exc)})

        self._stop.wait(self.TICK)

    def _backoff(self) -> float:
        """Wait before the next attempt; grows with repeated losses and with
        every further registration the camera refuses."""
        steps = self._churn + max(self._refused - 1, 0)
        return min(self.RETRY_DELAY * (2 ** min(steps, 10)), self.RETRY_MAX)

    def _establish(self) -> None:
        """Register only. Whether frames may flow is decided by _maintain."""
        # The last error stays until the attempt succeeds; otherwise the
        # reason would flicker away with every retry.
        self._set(status="connecting")
        self.camera.describe()
        # connect() waits for the confirmation on the camera's display. On
        # first contact that can take a while, afterwards it goes through.
        self.camera.connect()
        if self._stop.is_set():
            return      # stop() sends stopstream for the session just granted
        self._streaming = False
        self._registered_at = time.monotonic()
        self._connected_at = self._registered_at
        self._refused = 0
        self._rec_mode_since = None
        self._rec_off_since = None
        self._rec_dropped = False
        self._resumes = 0
        self._first_poll = True
        log.info("registered")
        self._drop_stale_resume()

        # A stream from a lost session keeps running on the camera and makes
        # the next startstream fail with err_busy; the log showed this after
        # every reconnect. So clean up first.
        self.camera.stop_stream()
        self._read_capabilities()
        if not self._media:
            # With the media view open the camera is wanted in playback,
            # where it goes by itself after the registration.
            self._settle()
        self._last_poll = 0.0  # forces an immediate state poll

    def _drop_stale_resume(self) -> None:
        """Forget a recording that was lost too long ago to be resumed.

        The gap is measured from the last state the camera sent, so it covers
        a dropout of the network, a refused session and the time the camera
        needed to answer again alike.
        """
        if self._last_seen is None or not (self._rec_wanted or self._resume_armed):
            return
        outage = time.monotonic() - self._last_seen
        if outage > self.RESUME_MAX_OUTAGE:
            log.info("resume_dropped_long_outage", extra={"outage_s": round(outage)})
            self._rec_wanted = False
            self._resume_armed = False

    def _settle(self) -> None:
        """Wait until the camera has finished its automatic mode change.

        It drops into playback on its own after the registration. Requesting
        the stream before that gets an acknowledged startstream and still not
        a single datagram. So the code waits until 'rec' has held for a while
        without a break.
        """
        started = time.monotonic()
        deadline = started + self.SETTLE_TIMEOUT
        rec_since: float | None = None
        last_recmode = 0.0

        while time.monotonic() < deadline and not self._stop.is_set():
            start_seq = self._start_seq
            state = self.camera.get_state()
            self._last_seen = time.monotonic()
            mode = state.raw.get("cammode", "rec")
            now = time.monotonic()

            if state.recording:
                # The camera is recording; nothing is switched here.
                log.info("settle_skipped_recording")
                self._set(cammode=mode, status="online", error="")
                return

            if mode == "rec":
                if rec_since is None:
                    rec_since = now
                elif now - rec_since >= self.SETTLE_STABLE:
                    log.info("camera_ready", extra={"after_s": round(now - started, 1)})
                    self._set(cammode=mode, status="online", error="")
                    return
            else:
                rec_since = None
                self._set(cammode=mode, status="standby")
                if now - last_recmode >= self.SETTLE_RETRY:
                    last_recmode = now
                    try:
                        if self._change_mode(self.camera.set_rec_mode, start_seq):
                            log.info("recmode_sent", extra={"cammode": mode})
                    except LumixError as exc:
                        # err_critical here only means "already in record mode"
                        log.info("recmode_refused", extra={"error": str(exc)})

            self._stop.wait(self.SETTLE_POLL)

        log.warning("camera_not_ready", extra={"after_s": self.SETTLE_TIMEOUT})

    def _read_capabilities(self) -> None:
        """Fetch the lens limits and the ISO list, once per session each.

        The values come from the camera, so the interface has nothing to guess
        and other models are covered too. If this fails, the rest still runs;
        only the selection fields are missing then.
        """
        if not self._lens_anchor:
            try:
                self._lens_anchor = lens_anchor(self.camera.get_info("lens")) or b""
            except LumixError as exc:
                log.info("lens_unreadable", extra={"error": str(exc)})
        self._read_menu()
        self._menu_tries = 0

    def _read_menu(self) -> None:
        self._menu_read_at = time.monotonic()
        if not self._setting_values.get("iso"):
            # allmenu is about 380 KB and doesn't change, so a reconnect
            # doesn't pull it over the WLAN again every time.
            try:
                menu = self.camera.get_info("allmenu")
                for name in self.BAR_SETTINGS:
                    found = values_from_menu(menu, name)
                    if found:
                        self._setting_values[name] = found
                log.info("iso_values", extra={"count": len(self._setting_values.get("iso", []))})
            except LumixError as exc:
                log.info("menu_unreadable", extra={"error": str(exc)})

    def _catch_up(self) -> None:
        """Read again what failed or changed since the registration. Only
        while nothing records: allmenu keeps the camera busy for a while."""
        now = time.monotonic()
        if (self._menu_read_at is not None and not self._setting_values.get("iso")
                and self._menu_tries < self.MENU_TRIES
                and now - self._menu_read_at >= self.READ_AGAIN):
            self._menu_tries += 1
            self._read_menu()
        # The lens limits are not in the header any more: another lens.
        header = self.stream.latest_header
        if (header and not aperture_from_header(header, self._lens_anchor)
                and (self._lens_read_at is None or now - self._lens_read_at >= self.READ_AGAIN)):
            self._lens_read_at = now
            try:
                self._lens_anchor = lens_anchor(self.camera.get_info("lens")) or b""
            except LumixError as exc:
                log.info("lens_unreadable", extra={"error": str(exc)})

    def _maintain(self) -> None:
        now = time.monotonic()

        if now - self._last_poll >= self.POLL_INTERVAL:
            self._last_poll = now
            self._read_state()

        # In playback mode the camera has no live view to send. A startstream
        # is acknowledged but stays silent. With the media view open, none is
        # wanted either.
        if self._cammode != "rec" or self._media:
            return

        if self._streaming and not self.stream.running:
            # The receiver died (logged there): start it and the stream again.
            self._streaming = False

        if not self._streaming:
            # The first attempt keeps the minimum gap too; otherwise a refused
            # startstream would knock again every second.
            if now - self._last_restart >= self.RESTART_COOLDOWN:
                self._begin_stream()
            return

        if not (self.stream.stalled
                and now - self._last_restart >= self.RESTART_COOLDOWN):
            return

        if self._recording():
            # While recording, the stream is NOT kicked. Reproduced on the
            # device: the kick was refused with err_busy, that counted as a
            # session loss, the code re-registered, and the re-registration
            # aborts the recording. A refusal no longer costs the session, but
            # not knocking at all is the safer way. A missing preview costs
            # less than the footage.
            if not self._kick_suppressed:
                self._kick_suppressed = True
                log.warning("stream_stalled_recording")
            return

        self._kick_suppressed = False
        self._registered_at = 0.0
        self._churn = 0
        self._last_restart = now
        self._restarts += 1
        log.warning("stream_kick", extra={"count": self._restarts})
        try:
            self.camera.start_stream(self.cfg.stream_port)
        except LumixError as exc:
            # A refused kick is NOT a session loss. The camera answered, so
            # the session lives; err_busy only means "busy right now". Seen on
            # the device: treating it as a loss re-registers and aborts the
            # running recording. Only the getstate keepalive decides whether
            # the session is really gone.
            log.warning("stream_kick_refused", extra={"error": str(exc)})

    def _recording(self) -> bool:
        """Is the camera recording, according to the last state read?"""
        with self._lock:
            return self._state.recording

    def _change_mode(self, command: Callable[[], None], start_seq: int) -> bool:
        """Send recmode or playmode, unless a recording was started through
        the app since the state was read that the change is based on."""
        with self._mode_lock:
            if start_seq != self._start_seq:
                self._last_poll = 0.0   # look again before anything is changed
                return False
            command()
            return True

    def _read_state(self) -> None:
        """Poll the camera and decide whether it can stream at all."""
        stop_seq, start_seq = self._stop_seq, self._start_seq
        state = self.camera.get_state()
        # It answered, so a running dropout is over.
        self._unreachable_since = None
        self._last_seen = time.monotonic()
        self._bad_replies = 0
        # If a firmware reports no cammode, assume it is ready to record.
        mode = state.raw.get("cammode", "rec")
        self._set(state=state, cammode=mode)
        # A reply to a poll sent before a stop through the app may still say
        # 'rec=on'; it must not make the ended recording wanted again.
        # The same goes for one sent right after it, see STOP_GRACE.
        stale = stop_seq != self._stop_seq or (
            self._stopped_at is not None
            and self._last_seen - self._stopped_at < self.STOP_GRACE)
        self._follow_recording(state.recording and not stale, mode)

        if self._media and state.recording:
            # Started on the camera itself: the recording comes first.
            log.info("media_closed_recording")
            self._media = False
        if self._media:
            self._hold_playback(mode, start_seq)
            return

        if mode == "rec":
            self._recmode_tried = False
            self._recmode_at = None
            self._recmode_error = ""
            self._read_settings(state.recording)
            if not state.recording:
                self._catch_up()
            self._set(status="online", error="")
            return

        self._streaming = False
        if state.recording:
            # A mode change while recording would abort it. Better to run on
            # without live view than to lose the footage.
            self._set(status="standby",
                      error="Recording, but the camera reports "
                            f"'{mode}'. No mode change while it "
                            "records")
            return

        now = time.monotonic()
        if not self._recmode_tried and (
                self._recmode_at is None or now - self._recmode_at >= self.SETTLE_RETRY):
            # Try once, then leave it: on the DC-GH6 with firmware 3.01,
            # recmode from playback is refused with err_critical, and retries
            # only drive it into err_busy.
            self._recmode_tried = True
            self._recmode_at = now
            try:
                if not self._change_mode(self.camera.set_rec_mode, start_seq):
                    self._recmode_tried = False
                    self._recmode_at = None
                    return
                # The change takes effect at once. Check right away instead
                # of wasting a whole poll interval.
                self._last_poll = 0.0
                self._recmode_error = ""
                log.info("recmode_sent", extra={"cammode": mode})
            except LumixError as exc:
                self._recmode_error = exc.reply
                # Without an answer from the camera it was no refusal. It may
                # have arrived all the same, so the next poll looks first.
                self._recmode_tried = not isinstance(exc, (NotReachable, BadReply))
                log.info("recmode_refused" if self._recmode_tried else "recmode_unanswered",
                         extra={"error": str(exc)})

        reason = f"Camera is in '{mode}' instead of record mode"
        if self._recmode_error == "err_busy":
            # Measured: err_busy doesn't clear by itself. Say so instead of
            # leaving the user guessing.
            reason += ". The mode change is refused with err_busy: switch the "
            reason += "camera off and on again"
        elif self._recmode_error:
            reason += f". Mode change refused: {self._recmode_error}"
        self._set(status="standby", error=reason)

    def _read_settings(self, recording: bool) -> None:
        """Read the bar's settings. While a recording runs only one per poll,
        in turn: every request is one more thing the camera has to answer."""
        names = (*self.BAR_SETTINGS, "focusmode")
        if recording:
            self._setting_turn = (self._setting_turn + 1) % len(names)
            names = (names[self._setting_turn],)
        for name in names:
            try:
                value = self.camera.get_setting(name)
            except NotReachable:
                # Not a refusal: the keeper's handling of a dropout applies,
                # instead of one timeout after the other in here.
                raise
            except LumixError as exc:
                log.debug("setting_unreadable", extra={"setting": name, "error": str(exc)})
                continue
            with self._lock:
                self._settings[name] = value

    def _hold_playback(self, mode: str, start_seq: int) -> None:
        """Keep the camera in playback while the media view is open."""
        if mode == "play":
            self._set(status="media", error="")
            return
        self._set(status="media", error=f"Waiting for playback, the camera is in '{mode}'")
        now = time.monotonic()
        if now - self._last_playmode < self.PLAYMODE_RETRY:
            return
        self._last_playmode = now
        try:
            if self._streaming:
                self.camera.stop_stream()
                self._streaming = False
            if not self._change_mode(self.camera.set_play_mode, start_seq):
                return
            self._last_poll = 0.0   # check right away
            log.info("playmode_sent", extra={"cammode": mode})
        except LumixError as exc:
            log.info("playmode_refused", extra={"error": str(exc)})
            self._set(error=f"The camera refused the change to playback: {exc.reply or exc}")

    # ------------------------------------------------------------------ #
    # Media view
    # ------------------------------------------------------------------ #

    def media_open(self) -> None:
        """Open the media view. Refused while a recording runs or is wanted."""
        if not self.camera.connected:
            raise LumixError("No connection to the camera")
        with self._mode_lock:
            # Waits for a start that is under way: its answer decides.
            if self._recording() or self._rec_wanted:
                raise LumixError("A recording is running: stop it before opening the cards")
            if not self._media:
                # Not when they are open already (a second browser, a run for
                # a script): listing has changed the active slot by then.
                slot = self._state.raw.get("current_sd", "")
                # An SSD in use is listed as the first slot and can't be
                # selected by its own name (protocol.md): nothing to put back.
                self._media_slot = "" if slot == "ssd" else slot
            self._media = True
        self._last_playmode = 0.0
        self._last_poll = 0.0
        log.info("media_opened")

    def media_close(self) -> None:
        """Close the media view; the camera goes back to record mode."""
        if not self._media:
            return
        if self._media_slot and self.camera.connected:
            # Listing the other card changed the active slot; put it back
            # before the camera returns to record mode.
            try:
                if self.camera.get_setting("current_sd") != self._media_slot:
                    self.camera.set_setting("current_sd", self._media_slot)
            except LumixError as exc:
                log.info("slot_not_restored", extra={"error": str(exc)})
        self._media = False
        self._recmode_tried = False
        self._recmode_at = None
        self._recmode_error = ""
        self._last_poll = 0.0
        log.info("media_closed")

    @property
    def media_wanted(self) -> bool:
        return self._media

    @property
    def media_ready(self) -> bool:
        """Can the cards be listed and files be fetched right now?"""
        with self._lock:
            playback = self._cammode == "play"
        return (self._media and playback and self.camera.connected
                and self._unreachable_since is None)

    def media_headers(self) -> dict[str, str]:
        return self.camera.session_headers()

    def content_count(self) -> int:
        return self.camera.content_count()

    def _follow_recording(self, recording: bool, mode: str) -> None:
        """Start a recording again that a re-registration has ended."""
        now = time.monotonic()
        if mode != "rec":
            self._rec_mode_since = None
        elif self._rec_mode_since is None:
            self._rec_mode_since = now

        first_poll, self._first_poll = self._first_poll, False
        if recording:
            # A new recording: the note about the last end is over. A note
            # that just came in belongs to a poll that was still under way.
            with self._lock:
                if self._rec_end and time.time() - self._rec_end["at"] > 3.0:
                    self._rec_end = None
            self._rec_wanted = True
            self._rec_off_since = None
            if first_poll:
                self._resume_armed = True
            elif self._resumes:
                # Started again after the registration, and it runs: ending
                # from now on, it was stopped on purpose.
                self._resume_armed = False
            return
        if not self._rec_wanted:
            return
        if self._rec_off_since is None:
            self._rec_off_since = now
            self._rec_dropped = False
        if mode != "rec":
            self._rec_dropped = True

        since_connect = now - self._connected_at
        if (not self._resume_armed or not self._connected_at
                or since_connect > self.RESUME_WINDOW):
            self._rec_wanted = False
            self._resume_armed = False
            self._rec_off_since = None
            log.info("recording_ended")
            with self._lock:
                if self._rec_end is None:
                    # No event said why (the event port may be blocked).
                    self._rec_end = {"code": "", "at": time.time(),
                                     "text": "The recording ended, not through this app"}
            return

        # recmode is sent by _read_state. 'rec' has to hold for a moment after
        # the camera's own drop into playback, see RESUME_NO_DROP.
        if self._resumes >= self.RESUME_TRIES or mode != "rec":
            return
        steady_since = max(self._rec_mode_since, self._rec_off_since)
        wait = self.SETTLE_STABLE if self._rec_dropped else self.RESUME_NO_DROP
        if now - steady_since < wait:
            return
        self._resumes += 1
        try:
            self.camera.rec_start()
        except LumixError as exc:
            log.warning("recording_resume_refused", extra={
                "attempt": self._resumes, "error": str(exc)})
            return
        log.warning("recording_resumed", extra={
            "attempt": self._resumes, "after_s": round(since_connect, 1)})

    def _not_in_cards(self) -> None:
        """Commands for record mode are refused while the cards are open: what
        they do to a camera in playback, in the middle of a download, is
        unmeasured."""
        if self._media:
            raise LumixError("The cards are open: close them first")

    def autofocus(self) -> None:
        self._not_in_cards()
        self.camera.autofocus()

    def rec_start(self) -> None:
        with self._mode_lock:
            self._not_in_cards()
            self._start_seq += 1
            self._stopped_at = None
            self.camera.rec_start()
            with self._lock:
                self._rec_end = None
            self._rec_wanted = True
            self._resume_armed = False

    def rec_stop(self) -> None:
        # Cleared first: a state poll between the stop and its reply must not
        # take the ended recording for one to resume.
        self._stop_seq += 1
        self._rec_wanted = False
        self._resume_armed = False
        start_seq = self._start_seq
        self.camera.rec_stop()
        # Refused, it raises, and the recording goes on as wanted. Once more
        # here, for a poll that got in between and still said 'on'.
        if start_seq == self._start_seq:
            self._stopped_at = time.monotonic()
            self._rec_wanted = False
            self._resume_armed = False

    def _begin_stream(self) -> None:
        # The receiver must listen before the camera starts sending. The
        # cooldown starts now, so a failed bind is retried only after it.
        self._last_restart = time.monotonic()
        try:
            self.stream.start()
        except OSError:
            # Logged by the receiver and shown by /api/health; the next
            # attempt comes after RESTART_COOLDOWN, e.g. once the port is free.
            return
        time.sleep(0.3)
        self._last_restart = time.monotonic()
        try:
            self.camera.start_stream(self.cfg.stream_port)
        except LumixError as exc:
            # Here too: refused is not lost. The next attempt comes after
            # RESTART_COOLDOWN, the session stays.
            log.warning("startstream_refused", extra={"error": str(exc)})
            return
        self._streaming = True
        log.info("stream_requested", extra={"port": self.cfg.stream_port})

    def _fail(self, exc: LumixError) -> None:
        """Drop the session so the next pass re-registers from scratch.

        If the session keeps dropping shortly after it was set up, something
        else is fighting over the same camera. It holds exactly one remote
        session; a second application takes it over and invalidates ours,
        after which getstate answers with err_critical. Quick retries don't
        help then, they only keep the dispute going, so the wait grows and the
        message says plainly what is happening.
        """
        held = time.monotonic() - self._registered_at if self._registered_at else 0.0
        if self.camera.session_id is None:
            # Nothing was held: the registration itself was refused.
            self._refused += 1
        elif self._registered_at and held < self.CHURN_WINDOW:
            self._churn += 1
        else:
            self._churn = 0
        self._registered_at = 0.0
        # A recording running now is ended by the re-registration that follows.
        self._resume_armed = self._resume_armed or self._rec_wanted

        if self._churn >= self.CHURN_ALARM:
            log.warning("session_churn", extra={
                "count": self._churn + 1, "held_s": round(held),
                "hint": "the camera holds only one remote session: is a second "
                        "instance or the LUMIX app running against it?",
            })
        log.warning("connection_lost", extra={"error": str(exc)})
        self._stale_session = self.camera.session_id or self._stale_session
        self.camera.session_id = None
        self._streaming = False

        detail = str(exc)
        if self._churn >= self.CHURN_ALARM:
            detail += (". The session keeps dropping shortly after it was set "
                       "up. The camera holds only one remote session: is a "
                       "second instance or the LUMIX app running against it?")
        self._set(status="offline", error=detail)

    def _set(self, *, state: CameraState | None = None,
             status: str | None = None, error: str | None = None,
             cammode: str | None = None) -> None:
        with self._lock:
            if state is not None:
                self._state = state
            if status is not None:
                self._status = status
            if error is not None:
                self._error = error
            if cammode is not None:
                self._cammode = cammode

    # ------------------------------------------------------------------ #

    def set_setting(self, name: str, value: str) -> str:
        """Set one of the bar's settings; returns what the camera adopted.

        An acknowledged ok doesn't mean the value applies: the camera snaps to
        what it allows in the current mode (measured: ISO 400 became 800,
        exposure compensation -5 became -3). So the value is read back and
        the read value is returned.
        """
        self._not_in_cards()
        if name not in self.BAR_SETTINGS:
            raise LumixError(f"{name!r} can't be set here")
        allowed = self._setting_values.get(name)
        if allowed and value not in allowed:
            raise LumixError(f"{value!r} is not available for {name} on this camera")
        self.camera.set_setting(name, value)
        time.sleep(0.4)
        actual = self.camera.get_setting(name)
        with self._lock:
            self._settings[name] = actual
        return actual

    def _require_live(self) -> None:
        with self._lock:
            live = self._status == "online"
        if not live or self._media:
            raise LumixError("Only possible with the live view running")

    def touch_focus(self, x: int, y: int) -> None:
        """Touch focus at a point of the picture, 0 to 1000 each way."""
        self._require_live()
        self.camera.touch_focus(x, y)

    def focus_step(self, nearer: bool) -> dict:
        """Move the focus a step; returns the lens position."""
        self._require_live()
        focus = focus_from_reply(self.camera.focus_step(nearer))
        if focus is None:
            raise LumixError("The camera did not report a lens position")
        with self._lock:
            self._focus = focus
        return focus

    # ------------------------------------------------------------------ #
    # Card slots, for the media view
    # ------------------------------------------------------------------ #

    def card_slots(self) -> list[str]:
        """The slots that hold a card; empty on a camera with one slot."""
        with self._lock:
            raw = self._state.raw
        if "current_sd" not in raw:
            return []
        slots = [slot for slot, field in (("sd1", "sd_memory"), ("sd2", "sd2_memory"))
                 if raw.get(field) == "set"]
        # The active one first: no change of slot for its listing.
        return sorted(slots, key=lambda slot: slot != raw.get("current_sd"))

    def select_slot(self, slot: str) -> None:
        """Make a slot the one that listing and downloads refer to."""
        self.camera.set_setting("current_sd", slot)

    def active_slot(self) -> str:
        """The slot the camera has active now; empty when it doesn't say."""
        try:
            return self.camera.get_setting("current_sd")
        except LumixError as exc:
            if exc.reply:
                return ""       # it refuses the question, the session is fine
            raise

    # ------------------------------------------------------------------ #

    def _rec_seconds(self, state: CameraState) -> int | None:
        if not state.recording:
            return None
        try:
            counted = int(state.raw.get("progress_time", ""))
        except ValueError:
            return None
        age = time.monotonic() - self._last_seen if self._last_seen else 0.0
        # While the camera is out of reach the recording goes on; the counter
        # is carried on rather than frozen at the last answer.
        return counted + max(int(age), 0)

    def snapshot_settings(self) -> dict:
        with self._lock:
            return {name: {"value": self._settings.get(name, ""),
                           "values": self._setting_values.get(name, [])}
                    for name in self.BAR_SETTINGS}

    def snapshot(self) -> dict:
        """Current view of the world, safe to serialise at any time."""
        with self._lock:
            state, status, error = self._state, self._status, self._error
            cammode = self._cammode
            focusmode = self._settings.get("focusmode", "")
            anchor = self._lens_anchor
            focus = self._focus
        settings = self.snapshot_settings()
        stats = self.stream.stats
        return {
            "version": __version__,
            "status": status,
            "error": error,
            "cammode": cammode,
            # ISO is in "settings" too; these two stay for scripts that read them.
            "iso": settings["iso"]["value"],
            "iso_values": settings["iso"]["values"],
            "focusmode": focusmode,
            "settings": settings,
            # Known only after a focus step from here.
            "focus": focus,
            "temperature": state.raw.get("temperature", ""),
            "card": state.raw.get("current_sd", ""),
            # The aperture is in no query, only in the datagram header. It
            # can therefore be read, but not set.
            "aperture": aperture_from_header(self.stream.latest_header or b"", anchor),
            "recording": state.recording,
            # Seconds of the running recording, from the camera's own counter
            # plus the time since it was read.
            "rec_seconds": self._rec_seconds(state),
            "rec_end": self._rec_end,
            "events": self.events.subscribed,
            "battery": state.battery,
            "remaining_shots": state.remaining_shots,
            "video_remaining": state.video_remaining,
            "model": self.camera.info.model_number,
            "firmware": self.camera.info.firmware,
            "fps": round(stats.recent_fps, 1),
            "frames": stats.frames,
            "stalled": self.stream.stalled,
            # During a dropout the interface's firewall hint would be wrong,
            # so this case is told apart.
            "unreachable": self._unreachable_since is not None,
            "restarts": self._restarts,
            "stream_port": self.cfg.stream_port,
            # Empty while the UDP receiver is fine.
            "stream_error": self.stream.error,
            "media": self._media,
        }


# ---------------------------------------------------------------------- #
# Web application
# ---------------------------------------------------------------------- #

@contextlib.asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    cfg: Config = getattr(app.state, "config", None) or Config.load()
    app.state.config = cfg
    controller = Controller(cfg)
    app.state.controller = controller
    media = MediaManager(controller, cfg.camera_ip,
                         pathlib.Path(cfg.download_dir) if cfg.download_dir else None)
    app.state.media = media
    controller.start()
    try:
        yield
    finally:
        # Runs on Ctrl+C and on SIGTERM from the container too.
        log.info("shutting_down")
        # The download is told to stop first, so the camera is idle when the
        # session goes; it gets little time, stopstream must not wait for it.
        await run_in_threadpool(media.stop)
        await run_in_threadpool(controller.stop)


# Names a web site can't point at this app. With DNS rebinding, a page whose
# own name was made to resolve to the app's address counts as same-origin:
# it passes the cross-site check, reads /api/status and the live view, and
# starts a recording. IP addresses, localhost, single labels such as "tower"
# and these suffixes can't be registered on the internet; any other name
# (a reverse proxy) is listed in LUMIX_ALLOWED_HOSTS.
LOCAL_SUFFIXES = (".local", ".lan", ".home.arpa", ".internal")


def host_name(host: str) -> str:
    """The name part of a Host header, without port and brackets."""
    host = host.strip().lower()
    if host.startswith("["):
        return host[1:host.find("]")] if "]" in host else host[1:]
    if host.count(":") == 1:
        host = host.rsplit(":", 1)[0]
    return host.rstrip(".")


def host_allowed(host: str, extra: tuple[str, ...] = ()) -> bool:
    name = host_name(host)
    if not name:
        # No Host header: an HTTP/1.0 script, never a browser.
        return True
    if name in extra or name == "localhost" or "." not in name or name.endswith(LOCAL_SUFFIXES):
        return True
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True


class SecurityHeaders:
    """Headers on every response, the live view included.

    A plain ASGI middleware: Starlette's BaseHTTPMiddleware would get in the
    way of the endless MJPEG response. No sniffing a reply into HTML, no
    framing by other pages (a hidden Record button under someone else's
    page), no paths in the Referer, nothing cached from /api/, and the page and
    its files revalidated.
    """

    HEADERS = [
        (b"x-content-type-options", b"nosniff"),
        (b"content-security-policy", b"frame-ancestors 'none'"),
        (b"referrer-policy", b"same-origin"),
    ]

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        host = dict(scope.get("headers") or []).get(b"host", b"").decode("latin-1")
        cfg = getattr(scope["app"].state, "config", None) if "app" in scope else None
        if not host_allowed(host, cfg.allowed_hosts if cfg else ()):
            await send({"type": "http.response.start", "status": 403,
                        "headers": [(b"content-type", b"text/plain; charset=utf-8"), *self.HEADERS]})
            await send({"type": "http.response.body",
                        "body": b"unknown host name: add it to LUMIX_ALLOWED_HOSTS\n"})
            return
        path = scope["path"]
        api = path.startswith("/api/")
        # The page and its files are revalidated on every load (an ETag makes
        # that a cheap 304), so a home-screen app picks up an update at once
        # instead of running an old index.html against new assets.
        revalidate = path == "/" or path.startswith("/static/")

        async def send_with_headers(message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", [])) + self.HEADERS
                if api:
                    headers.append((b"cache-control", b"no-store"))
                elif revalidate:
                    headers.append((b"cache-control", b"no-cache"))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_headers)


# No generated API pages: the routes are listed in the README.
app = FastAPI(title="lumix-remote", lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(SecurityHeaders)
# Stylesheets and fonts of the interface. The fonts are served from here, not
# from a CDN, so no viewer's address goes to a third party.
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def same_origin(request: Request) -> None:
    """Refuse commands a browser sends from another web site.

    The app has no login, so without this any page open in the same browser
    could start or stop a recording. Browsers name the source of a request
    (Sec-Fetch-Site, Origin); scripts such as curl send neither and pass.
    """
    site = request.headers.get("sec-fetch-site", "")
    if site:
        allowed = site in ("same-origin", "none")
    else:
        origin = request.headers.get("origin", "")
        hosts = {request.headers.get("host", ""), request.headers.get("x-forwarded-host", "")}
        allowed = not origin or urlsplit(origin).netloc.lower() in {h.lower() for h in hosts if h}
    if not allowed:
        raise HTTPException(status_code=403, detail="Cross-site request refused")


COMMAND = {"dependencies": [Depends(same_origin)]}


def _controller(request: Request) -> Controller:
    controller: Controller | None = getattr(request.app.state, "controller", None)
    if controller is None:
        raise HTTPException(status_code=503, detail="Control not ready")
    return controller


async def _call(fn: Callable, *args):
    """Run a blocking camera call off the event loop and map its errors."""
    try:
        return await run_in_threadpool(fn, *args)
    except LumixError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


async def _command(fn: Callable[[], None]) -> dict:
    await _call(fn)
    return {"ok": True}


async def _json_object(request: Request) -> dict:
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="Body is not JSON") from None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Body is not an object")
    return payload


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.api_route("/api/status", methods=["GET", "HEAD"])
async def status(request: Request) -> dict:
    return _controller(request).snapshot()


@app.api_route("/api/health", methods=["GET", "HEAD"])
async def health(request: Request) -> JSONResponse:
    """For the container's health check: 503 while the UDP receiver is broken.

    A camera that is off or unreachable is not a fault of the app and stays
    healthy; a live view that can never arrive is.
    """
    error = _controller(request).stream.error
    return JSONResponse({"ok": not error, "error": error},
                        status_code=503 if error else 200)


@app.post("/api/af", **COMMAND)
async def autofocus(request: Request) -> dict:
    return await _command(_controller(request).autofocus)


@app.post("/api/rec/start", **COMMAND)
async def rec_start(request: Request) -> dict:
    return await _command(_controller(request).rec_start)


@app.post("/api/rec/stop", **COMMAND)
async def rec_stop(request: Request) -> dict:
    return await _command(_controller(request).rec_stop)


@app.post("/api/iso", **COMMAND)
async def set_iso(request: Request) -> dict:
    """Set the sensitivity. Reports the value the camera really adopted."""
    payload = await _json_object(request)
    value = str(payload.get("value", "")).strip()
    if not value:
        raise HTTPException(status_code=400, detail="No ISO value given")
    actual = await _call(_controller(request).set_setting, "iso", value)
    return {"ok": True, "iso": actual}


@app.post("/api/setting", **COMMAND)
async def set_setting(request: Request) -> dict:
    """Set ISO, shutter angle, white balance or exposure compensation.

    Reports the value the camera really adopted.
    """
    controller = _controller(request)
    payload = await _json_object(request)
    name, value = payload.get("name"), payload.get("value")
    if not isinstance(name, str) or not isinstance(value, str) or not name or not value:
        raise HTTPException(status_code=400, detail="Give name and value as text")
    actual = await _call(controller.set_setting, name, value)
    return {"ok": True, "name": name, "value": actual}


@app.post("/api/touch", **COMMAND)
async def touch_focus(request: Request) -> dict:
    """Touch focus at `{"x": 0-1000, "y": 0-1000}` of the picture."""
    controller = _controller(request)
    payload = await _json_object(request)
    x, y = payload.get("x"), payload.get("y")
    if not all(isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 1000
               for v in (x, y)):
        raise HTTPException(status_code=400, detail="x and y must be whole numbers from 0 to 1000")
    return await _command(lambda: controller.touch_focus(x, y))


@app.post("/api/focus", **COMMAND)
async def focus_step(request: Request) -> dict:
    """Move the focus a step: `{"direction": "near"}` or `"far"`."""
    controller = _controller(request)
    payload = await _json_object(request)
    direction = payload.get("direction")
    if direction not in ("near", "far"):
        raise HTTPException(status_code=400, detail='direction must be "near" or "far"')
    focus = await _call(controller.focus_step, direction == "near")
    return {"ok": True, "focus": focus}


# ---- Media view: the cards' contents and the downloads ------------------- #

def _media(request: Request) -> MediaManager:
    media: MediaManager | None = getattr(request.app.state, "media", None)
    if media is None:
        raise HTTPException(status_code=503, detail="Control not ready")
    return media


@app.get("/api/media")
async def media_state(request: Request, rev: int | None = None) -> dict:
    """The cards view's state. With `?rev=` set to the revision of the last
    reply, the list of files is left out while it is unchanged."""
    return await run_in_threadpool(_media(request).snapshot, rev)


@app.post("/api/media/open", **COMMAND)
async def media_open(request: Request) -> dict:
    return await _command(_controller(request).media_open)


@app.post("/api/media/close", **COMMAND)
async def media_close(request: Request) -> dict:
    """Close the view. A running download is stopped and continues next time."""
    return await _close_cards(request)


async def _close_cards(request: Request) -> dict:
    controller, media = _controller(request), _media(request)
    # The worker first: the slot is put back only once nothing is being
    # fetched from the other card any more.
    return await _command(lambda: media.close(controller.media_close))


@app.post("/api/media/refresh", **COMMAND)
async def media_refresh(request: Request) -> dict:
    return await _command(_media(request).refresh)


@app.post("/api/media/download", **COMMAND)
async def media_download(request: Request) -> dict:
    """Queue files: `{"ids": [...]}` for some, `{"all": true}` for everything."""
    media = _media(request)
    payload = await _json_object(request)
    ids = payload.get("ids")
    if payload.get("all") is True:
        ids = None
    elif not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
        raise HTTPException(status_code=400, detail="Give ids as a list, or all: true")
    return {"ok": True, "queued": await _call(media.enqueue, ids)}


@app.post("/api/media/sync", status_code=202, **COMMAND)
async def media_sync_start(request: Request) -> dict:
    """For scripts: save everything from the cards that is not in the
    download folder yet. Opens the cards, downloads, and closes them again;
    `GET /api/media/sync` tells how far it is."""
    controller, media = _controller(request), _media(request)
    return await _call(media.start_sync, controller.media_open, controller.media_close)


@app.get("/api/media/sync")
async def media_sync_state(request: Request) -> dict:
    return await run_in_threadpool(_media(request).sync_state)


@app.post("/api/media/sync/cancel", **COMMAND)
async def media_sync_cancel(request: Request) -> dict:
    """End a running run and give the camera back; what was fetched of the
    current file stays as a part file and is continued next time. Without a
    run nothing happens: a cards view somebody has open stays open."""
    if _media(request).sync_state()["status"] != "running":
        return {"ok": True}
    return await _close_cards(request)


@app.post("/api/media/cancel", **COMMAND)
async def media_cancel(request: Request) -> dict:
    return await _command(_media(request).cancel)


@app.get("/api/media/thumb/{item_id}")
async def media_thumb(request: Request, item_id: str) -> Response:
    data = _media(request).thumbnail(item_id)
    if not data:
        raise HTTPException(status_code=404, detail="No thumbnail")
    return Response(content=data, media_type="image/jpeg")


@app.get("/stream.mjpg")
async def stream_mjpeg(request: Request) -> StreamingResponse:
    """Hand the received frames on as multipart/x-mixed-replace.

    The receiver pushes each frame to the viewers' event loop, so an idle
    viewer costs nothing and holds no worker thread: any number of browsers
    may watch while commands still get through.
    """
    controller = _controller(request)
    loop = asyncio.get_running_loop()
    # One slot: a slow viewer skips frames instead of lagging behind.
    latest: asyncio.Queue[bytes] = asyncio.Queue(maxsize=1)

    def hand_over(frame: bytes) -> None:
        if latest.full():
            latest.get_nowait()
        latest.put_nowait(frame)

    def listener(frame: bytes) -> None:
        # Called in the receiver's thread; the queue belongs to the loop.
        # The loop is gone when the server shuts down.
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(hand_over, frame)

    async def frames() -> AsyncIterator[bytes]:
        controller.stream.add_listener(listener)
        try:
            while not await request.is_disconnected():
                try:
                    frame = await asyncio.wait_for(latest.get(), 5.0)
                except asyncio.TimeoutError:
                    # The stream stays open: the interface reports the stall
                    # via /api/status, and the picture returns by itself once
                    # the watchdog has kicked the stream.
                    continue
                yield (
                    f"--{BOUNDARY}\r\n"
                    f"Content-Type: image/jpeg\r\n"
                    f"Content-Length: {len(frame)}\r\n\r\n"
                ).encode("ascii") + frame + b"\r\n"
        finally:
            controller.stream.remove_listener(listener)

    return StreamingResponse(
        frames(),
        media_type=f"multipart/x-mixed-replace; boundary={BOUNDARY}",
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


# ---------------------------------------------------------------------- #

def main() -> int:
    import uvicorn

    # musl fails a lookup when the DNS server answers NXDOMAIN for the IPv6
    # address of a name that has an IPv4 one; see dns.py.
    dns.install()

    # Empty or unknown (a slip in a template's field) must not keep the app
    # from starting.
    asked = os.environ.get("LUMIX_LOG_LEVEL", "").strip().upper()
    level = asked if asked in logging.getLevelNamesMapping() else "INFO"
    logging_setup.configure(level)
    # httpx logs every single request at INFO. During the registration those
    # are dozens of identical lines that bury the camera's actual reply. Only
    # wanted at DEBUG.
    if level != "DEBUG":
        logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        cfg = Config.load()
    except SystemExit as exc:
        log.error("config_invalid", extra={"reason": str(exc)})
        return 1
    app.state.config = cfg
    # The first line: the version and the settings that matter.
    log.info("starting", extra={
        "version": __version__, "camera": cfg.camera_ip,
        "device_name": cfg.device_name, "stream_port": cfg.stream_port,
        "web": f"http://{cfg.web_host}:{cfg.web_port}", "log_level": level,
        "download_dir": cfg.download_dir or "-", "event_port": cfg.event_port,
    })
    if asked and asked != level:
        log.warning("log_level_unknown", extra={"value": asked, "used": level})
    if cfg.overridden:
        # The image sets some of these itself, so whoever mounts a
        # config.toml doesn't see why its value has no effect.
        log.warning("config_overridden_by_environment",
                    extra={"variables": ", ".join(cfg.overridden)})
    # uvicorn repeats a signal after its own shutdown. By default SIGTERM ends
    # the process on the spot, without the release below.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        # The MJPEG stream never ends by itself. Without a deadline, uvicorn
        # would wait for every watching browser on shutdown, and a SIGKILL
        # after that leaves the camera's remote session occupied.
        uvicorn.run(
            app,
            host=cfg.web_host,
            port=cfg.web_port,
            log_level="warning",
            # uvicorn's own lines go through the JSON handler too.
            log_config=None,
            timeout_graceful_shutdown=3,
        )
    finally:
        # A second Ctrl+C makes uvicorn skip the lifespan's shutdown. From
        # here on another signal must not cut the release short.
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        controller: Controller | None = getattr(app.state, "controller", None)
        if controller:
            controller.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

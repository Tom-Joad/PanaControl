"""Listing the camera's cards and downloading files from them.

The protocol is in docs/protocol.md ("Listing and downloading the card's
contents"): a UPnP Browse on port 60606 names the files, a plain HTTP GET on
port 50001 fetches them, and `Range` resumes a broken download.

One worker thread does all of that traffic, one request at a time. Whether
the camera serves two files at once is unmeasured, so it is never asked to.
The state query of the controller keeps running beside it as the keepalive.

A file that is being fetched is called `<name>.<size>.part` in the download
folder and is renamed when it is complete, so a file with its final name is
always whole. A download that stopped for any reason (cancelled, the camera
gone, the container restarted) continues from the part file.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import pathlib
import re
import shutil
import struct
import threading
import time
import xml.etree.ElementTree as ET
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Protocol

import httpx

from .camera import DESCRIPTOR_PORT, LumixError

log = logging.getLogger("lumixremote.media")

CDS_PATH = "/Server0/CDS_control"
SOAP_ACTION = "urn:schemas-upnp-org:service:ContentDirectory:1#Browse"
DLNA_AGENT = "Panasonic MIL DLNA CP UPnP/1.0"
DOWNLOAD_AGENT = "LUMIX Sync"

THUMBNAIL_KINDS = ("CAM_TN", "CAM_LRGTN")
# An unmapped VOLUME is an anonymous Docker volume: it lives in Docker's own
# storage and would fill it with video.
ANONYMOUS_VOLUME = re.compile(r"/volumes/[0-9a-f]{64}/_data$")
# The camera does not send a file of 4 GB or more over Wi-Fi: HEAD, GET and
# every `Range` answer HTTP 404 (DC-GH6, firmware 3.01, `mediaprobe --sizes`,
# 2026-12-05: 0.89 GB was sent, 8.42 GB was not; nothing measured between).
# Such a file is not asked for; the interface points to a card reader.
WIFI_LIMIT = 4 * 1024 ** 3
TOO_LARGE = "4 GB or more: the camera does not send it over Wi-Fi, copy it with a card reader"

# The list of what was saved before, kept in the download folder itself.
SAVED_LIST = "panacontrol-saved.json"
SAVED_FORMAT = "panacontrol-saved/1"


# ------------------------------------------------------------- parsing ---

def browse_envelope(object_id: str, start: int, count: int) -> str:
    """The Browse request exactly as the phone app sends it."""
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
        '<u:Browse xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1" '
        'xmlns:pana="urn:schemas-panasonic-com:pana">'
        f"<ObjectID>{object_id}</ObjectID>"
        "<BrowseFlag>BrowseDirectChildren</BrowseFlag><Filter>*</Filter>"
        f"<StartingIndex>{start}</StartingIndex>"
        f"<RequestedCount>{count}</RequestedCount>"
        "<SortCriteria></SortCriteria>"
        "<pana:X_FromCP>LumixLink2.0</pana:X_FromCP>"
        "</u:Browse></s:Body></s:Envelope>"
    )


def _local(tag: str) -> str:
    """Tag name without its namespace."""
    return tag.rsplit("}", 1)[-1]


@dataclass
class Resource:
    """One <res> of a listed item: an address and what it leads to."""

    url: str
    mime: str = ""
    kind: str = ""           # PANASONIC.COM_PN, e.g. CAM_ORG
    filename: str = ""       # OriginalFileName
    size: str = ""
    duration: str = ""


@dataclass
class Entry:
    """One listed <item> or <container>."""

    id: str
    is_container: bool
    title: str = ""
    date: str = ""
    upnp_class: str = ""
    resources: list[Resource] = field(default_factory=list)


@dataclass
class BrowseResult:
    entries: list[Entry]
    returned: int
    total: int


def parse_protocol_info(value: str) -> tuple[str, str, str]:
    """Split a protocolInfo into (MIME type, kind, original file name).

    The form is `http-get:*:<mime>:<key>=<value>;<key>=<value>`, with the keys
    PANASONIC.COM_PN and OriginalFileName among them.
    """
    parts = value.split(":", 3)
    mime = parts[2] if len(parts) > 2 else ""
    extras = parts[3] if len(parts) > 3 else ""
    fields = dict(p.split("=", 1) for p in extras.split(";") if "=" in p)
    name = fields.get("OriginalFileName", "").strip("'\"")
    return mime, fields.get("PANASONIC.COM_PN", ""), name


def parse_browse(text: str) -> BrowseResult:
    """Read a Browse reply: the envelope and the DIDL-Lite document in it."""
    root = ET.fromstring(text)
    values = {_local(el.tag): (el.text or "") for el in root.iter()}
    didl = values.get("Result", "").strip()
    entries: list[Entry] = []
    if didl:
        for node in ET.fromstring(didl):
            kind = _local(node.tag)
            if kind not in ("item", "container"):
                continue
            entry = Entry(id=node.get("id", ""), is_container=kind == "container")
            for child in node:
                name = _local(child.tag)
                if name == "title":
                    entry.title = child.text or ""
                elif name == "date":
                    entry.date = child.text or ""
                elif name == "class":
                    entry.upnp_class = child.text or ""
                elif name == "res":
                    mime, pn, filename = parse_protocol_info(child.get("protocolInfo", ""))
                    entry.resources.append(Resource(
                        url=(child.text or "").strip(), mime=mime, kind=pn,
                        filename=filename, size=child.get("size", ""),
                        duration=child.get("duration", "")))
            entries.append(entry)

    def number(name: str) -> int:
        try:
            return int(values.get(name, ""))
        except ValueError:
            return -1

    return BrowseResult(entries, number("NumberReturned"), number("TotalMatches"))


def safe_name(name: str, fallback: str) -> str:
    """A file name from the camera, reduced to what is safe in a folder."""
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r"[^A-Za-z0-9._ -]", "_", name).strip(" .")
    return name or fallback


# Times in a QuickTime or MP4 header count seconds from 1904-01-01, in UTC.
MP4_EPOCH = 2082844800
# Anything later is a damaged header, not a recording time (2100-01-01).
LATEST_TIME = 4102444800
# No time zone is further from UTC than this.
WIDEST_OFFSET = datetime.timedelta(hours=14)


def box_header(data: bytes) -> tuple[bytes, int, int] | None:
    """(type, size, header length) of the box that starts `data`.

    A size of 1 means a 64-bit size follows the type; 0 means the box runs to
    the end of the file and is returned as 0.
    """
    if len(data) < 8:
        return None
    size, kind = struct.unpack_from(">I4s", data, 0)
    if size == 1:
        if len(data) < 16:
            return None
        return kind, struct.unpack_from(">Q", data, 8)[0], 16
    return kind, size, 8


def box_times(body: bytes) -> tuple[int, int] | None:
    """Creation and modification time from an mvhd, tkhd or mdhd body."""
    if len(body) >= 20 and body[0] == 1:
        return struct.unpack_from(">QQ", body, 4)
    if len(body) >= 12 and body[0] == 0:
        return struct.unpack_from(">II", body, 4)
    return None


def _find_box(f, start: int, end: int, wanted: bytes) -> tuple[int, int] | None:
    """Where the body of the first `wanted` box between start and end lies."""
    at = start
    for _ in range(256):
        if at + 8 > end:
            return None
        f.seek(at)
        head = box_header(f.read(16))
        if head is None:
            return None
        kind, size, hlen = head
        if size == 0:
            size = end - at
        if size < hlen or at + size > end:
            return None
        if kind == wanted:
            return at + hlen, at + size
        at += size
    return None


def recorded_in_file(path: pathlib.Path) -> float | None:
    """When a clip was recorded, as Unix time, read from its own header.

    The camera writes the start of the recording into `mvhd`, in UTC; the
    `moov` box lies wherever the camera put it, so the boxes are walked.
    None for anything that is not such a file or carries no time.
    """
    try:
        # Unbuffered: a few reads of 16 bytes, each after a seek. A buffer
        # would be filled anew every time, with a megabyte on a network share.
        with path.open("rb", buffering=0) as f:
            moov = _find_box(f, 0, os.fstat(f.fileno()).st_size, b"moov")
            mvhd = moov and _find_box(f, *moov, b"mvhd")
            if not mvhd:
                return None
            f.seek(mvhd[0])
            times = box_times(f.read(20))
    except OSError:
        return None
    if not times or not MP4_EPOCH < times[0] < MP4_EPOCH + LATEST_TIME:
        return None
    return float(times[0] - MP4_EPOCH)


def camera_local_time(text: str) -> float | None:
    """Unix time for a time the camera names by its own clock.

    The DC-GH6 gives no usable offset (`+127:127` was seen in the listing), so
    the text is read in the time zone this program runs in, unless it carries
    an offset that can be one.
    """
    text = text.strip()
    for candidate in (text, text[:19]):
        try:
            when = datetime.datetime.fromisoformat(candidate)
            offset = when.utcoffset()
            if offset is None or abs(offset) <= WIDEST_OFFSET:
                return when.timestamp()
        except (ValueError, OverflowError, OSError):
            continue
    return None


def folder_problem(path: pathlib.Path | None,
                   mountinfo: pathlib.Path = pathlib.Path("/proc/self/mountinfo")) -> str:
    """Why nothing can be saved to this folder; empty when it is fine."""
    if path is None:
        return "No download folder is configured (LUMIX_DOWNLOAD_DIR)"
    if not path.is_dir():
        return f"The download folder {path} does not exist"
    try:
        for line in mountinfo.read_text(encoding="utf-8", errors="replace").splitlines():
            fields = line.split(" ")
            if len(fields) > 4 and fields[4] == str(path) and ANONYMOUS_VOLUME.search(fields[3]):
                return (f"No folder is mapped to {path}: add a path mapping for "
                        "it in the container's settings")
    except OSError:
        pass   # not Linux, or no /proc: nothing to check
    if not os.access(path, os.W_OK | os.X_OK):
        return f"The download folder {path} is not writable for the app"
    return ""


class SavedList:
    """Which files were saved before, by name, size and length.

    The cards keep their files and the download folder is emptied by whoever
    works with the clips, so the folder alone cannot tell a run for a script
    what it has fetched already. The list is a small JSON file in the
    download folder: readable, and editable by hand (remove an entry and the
    file is fetched again). It is read whenever it is needed, never cached.

    A list that is there but cannot be read is never written over: nothing
    is added to it, and no run starts for a script until it is repaired or
    deleted. Taking it for empty would fetch every clip on the cards again.
    """

    def __init__(self, folder: pathlib.Path):
        self.path = folder / SAVED_LIST

    def _load(self) -> list[dict]:
        """The entries; ValueError when the file is there but unreadable."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return [e for e in data["files"]
                    if isinstance(e.get("name"), str) and isinstance(e.get("size"), int)]
        except FileNotFoundError:
            return []
        except (OSError, KeyError, TypeError, AttributeError) as exc:
            raise ValueError(str(exc) or type(exc).__name__) from exc

    def problem(self) -> str:
        """Why the list cannot be used; empty when it is fine or not there."""
        try:
            self._load()
        except ValueError as exc:
            return (f"{SAVED_LIST} in the download folder cannot be read ({exc}): "
                    "correct it or delete it")
        return ""

    @staticmethod
    def _key(entry: dict) -> tuple[str, int, str]:
        return entry["name"], entry["size"], str(entry.get("duration", ""))

    def known(self) -> set[tuple[str, int, str]]:
        """(name, size, length) of every listed file; none while unreadable."""
        try:
            return {self._key(e) for e in self._load()}
        except ValueError as exc:
            log.warning("saved_list_unreadable", extra={"error": str(exc)})
            return set()

    def real_sizes(self) -> dict[tuple[str, int, str], int]:
        """The real size of files the camera lists with a wrong one, as a
        download found it: by name, listed size and length."""
        try:
            return {self._key(e): e["real_size"] for e in self._load()
                    if isinstance(e.get("real_size"), int)}
        except ValueError:
            return {}       # known() says so in the log

    def add(self, files: list[tuple[str, int, str, str]],
            real_sizes: dict[tuple[str, int, str], int] | None = None) -> None:
        """Note each (name, size, length, card) whose first three are not
        listed yet, and the real size where the listed one was wrong."""
        real_sizes = real_sizes or {}
        try:
            entries = self._load()
            known = {self._key(e) for e in entries}
            new = [f for f in dict.fromkeys(files)
                   if (f[1] > 0 or f[:3] in real_sizes) and f[:3] not in known]
            corrected = [e for e in entries
                         if e.get("real_size") != real_sizes.get(self._key(e), e.get("real_size"))]
            if not new and not corrected:
                return
            now = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
            entries += [{"name": name, "size": size, "duration": duration, "card": card, "saved": now}
                        for name, size, duration, card in new]
            for entry in entries:
                if self._key(entry) in real_sizes:
                    entry["real_size"] = real_sizes[self._key(entry)]
            temp = self.path.with_name(self.path.name + ".tmp")
            temp.write_text(json.dumps({"format": SAVED_FORMAT, "files": entries}, indent=1) + "\n",
                            encoding="utf-8")
            os.replace(temp, self.path)
        except (OSError, ValueError) as exc:
            # The download itself worked. A run for a script would fetch the
            # file again, or is refused while the list is unreadable.
            log.warning("saved_list_not_written", extra={"error": str(exc)})


# ---------------------------------------------------------------- files ---

@dataclass
class MediaFile:
    """One file to fetch: the original behind a listed item."""

    url: str
    name: str
    size: int
    kind: str
    # Recording time by the camera's clock, from the listing or the download.
    recorded: str = ""
    # The size comes from a reply for this file, not from the listing.
    size_stated: bool = False


@dataclass
class MediaItem:
    """One entry of the listing as the interface shows it."""

    id: str
    title: str
    files: list[MediaFile]
    # Card slot the item is on ("sd1", "sd2"); empty on a one-slot camera.
    slot: str = ""
    thumb_url: str = ""
    duration: str = ""
    video: bool = False
    # "", "queued", "active", "done" or "failed"
    state: str = ""
    done: int = 0
    error: str = ""
    # The revision in which this item last changed for the interface.
    rev: int = 0
    # Not in the folder, but on the list of what was saved before.
    saved_before: bool = False

    @property
    def size(self) -> int:
        return sum(f.size for f in self.files)

    @property
    def name(self) -> str:
        return ", ".join(f.name for f in self.files) or self.title

    @property
    def too_large(self) -> bool:
        """Does the camera refuse one of the files over Wi-Fi? See WIFI_LIMIT."""
        return any(f.size >= WIFI_LIMIT for f in self.files)


def item_from_entry(entry: Entry) -> MediaItem | None:
    """Turn a listed entry into an item; None for folders and empty entries."""
    if entry.is_container:
        return None
    files: list[MediaFile] = []
    thumb = ""
    duration = ""
    for res in entry.resources:
        if not res.url.startswith("http"):
            continue
        if res.kind in THUMBNAIL_KINDS:
            if res.kind == "CAM_TN" or not thumb:
                thumb = res.url
            continue
        fallback = res.url.rsplit("/", 1)[-1] or f"{entry.id}.bin"
        try:
            size = int(res.size)
        except ValueError:
            size = 0
        files.append(MediaFile(url=res.url, name=safe_name(res.filename, safe_name(fallback, entry.id)),
                               size=size, kind=res.kind or res.mime,
                               recorded=entry.date))
        duration = duration or res.duration
    if not files:
        return None
    return MediaItem(id=entry.id, title=entry.title, files=files, thumb_url=thumb,
                     duration=duration, video="videoItem" in entry.upnp_class)


class Session(Protocol):
    """What the downloader needs from the controller."""

    @property
    def media_wanted(self) -> bool: ...
    @property
    def media_ready(self) -> bool: ...
    def media_headers(self) -> dict[str, str]: ...
    def content_count(self) -> int: ...
    def card_slots(self) -> list[str]: ...
    def select_slot(self, slot: str) -> None: ...
    def active_slot(self) -> str: ...


class NoSpace(LumixError):
    """The download folder is too full for this file; others may still fit."""


class FileRefused(LumixError):
    """The camera refused this one file; others may still be served."""


class Cancelled(Exception):
    """The running download was cancelled or the media view was closed."""


@dataclass
class SyncRun:
    """A run a script started: what it reports, and what it needs meanwhile."""

    status: str = "idle"        # idle, running, done, failed or cancelled
    step: str = ""              # listing or downloading, while it runs
    error: str = ""
    started: float | None = None
    finished: float | None = None
    files: list[dict] = field(default_factory=list)     # filled when it ends
    leave: Callable[[], None] | None = None
    present: set[str] = field(default_factory=set)      # in the folder before
    earlier: set[str] = field(default_factory=set)      # saved before, moved away
    unready_since: float | None = None
    list_failures: int = 0


class MediaManager:
    """Lists the cards and works through the download queue."""

    PAGE = 50                # entries per Browse call, as the phone app
    CHUNK = 256 * 1024
    RETRY_WAIT = 5.0         # between two attempts on the same file
    GIVE_UP_AFTER = 900.0    # without a single new byte
    MAX_RESTARTS = 3         # part files thrown away because no size fits
    INDEX_WAIT = 60.0        # for the camera to build its index
    THUMB_CACHE = 2000
    RESERVE = 64 * 1024 * 1024   # free space kept on the target
    # The listing and the file addresses refer to the active card slot. After
    # a change the listing was read two seconds later on the device.
    SLOT_SETTLE = 2.0
    # A run started by a script: how long the camera may take to reach
    # playback, and how often the listing may fail, before the run gives up.
    SYNC_READY_WAIT = 120.0
    SYNC_LIST_TRIES = 5

    def __init__(self, session: Session, camera_ip: str,
                 folder: pathlib.Path | None,
                 transport: httpx.BaseTransport | None = None):
        self.session = session
        self.camera_ip = camera_ip
        self.folder = folder
        self._http = httpx.Client(
            timeout=httpx.Timeout(30.0, connect=10.0), transport=transport)
        self._cond = threading.Condition()
        self._stop = False
        self._items: dict[str, MediaItem] = {}
        self._listed = False
        self._listing = False
        self._list_error = ""
        self._relist = False
        self._queue: deque[str] = deque()
        self._cancel = False
        # Set while the view is being closed: whatever the worker is doing
        # ends, and nothing new starts.
        self._closed = False
        self._working = False
        # Counts every change the interface has to show (not the progress of
        # a download). Each item remembers the revision of its last change,
        # so a poll gets only the items that changed since the one it knows;
        # `_list_rev` is the last revision in which the list itself changed.
        self._rev = 0
        self._list_rev = 0
        # Counts the resets, so a listing that was under way during one
        # knows that its result is nobody's any more.
        self._generation = 0
        self._folder_checked = 0.0
        # The run a script started, or the last one: see sync_state().
        self._sync = SyncRun()
        self._folder_state: tuple[str, int | None] = ("", None)
        self._thumbs: dict[str, bytes] = {}
        # The slot this thread last made active; None when unknown.
        self._slot: str | None = None
        self._rate: deque[tuple[float, int]] = deque(maxlen=64)
        self._thread = threading.Thread(target=self._run, name="lumix-media", daemon=True)
        self._thread.start()

    # ------------------------------------------------------------------ #
    # Called from the web layer
    # ------------------------------------------------------------------ #

    def stop(self) -> None:
        with self._cond:
            self._stop = True
            self._cond.notify_all()
        # Short: the controller's stopstream comes after this. A request
        # that still hangs ends when its connection is closed.
        self._thread.join(timeout=2.0)
        self._http.close()

    def refresh(self) -> None:
        with self._cond:
            self._relist = True
            self._cond.notify_all()

    def close(self, leave: Callable[[], None], wait: float = 3.0) -> None:
        """Close the media view: stop the download, forget the listing, give
        the worker a moment to let go of the camera, and only then call
        `leave`, which takes the camera out of the media mode."""
        deadline = time.monotonic() + wait
        with self._cond:
            self._closed = True
            if self._sync.status == "running":
                self._end_sync_locked("cancelled", "The cards were closed")
            self._reset_locked()
            self._cond.notify_all()
            while self._working and time.monotonic() < deadline:
                self._cond.wait(0.1)
        try:
            leave()
        finally:
            with self._cond:
                self._closed = False
                self._cond.notify_all()

    # ------------------------------------------------------------------ #
    # A whole run for a script: open the cards, save everything that is
    # not in the folder yet, close the cards again.
    # ------------------------------------------------------------------ #

    def start_sync(self, enter: Callable[[], None], leave: Callable[[], None]) -> dict:
        """Start a run. `enter` puts the camera into the media mode (and
        refuses while it records), `leave` takes it out again at the end."""
        problem = folder_problem(self.folder)
        problem = problem or SavedList(self.folder).problem()
        if problem:
            raise LumixError(problem)
        with self._cond:
            if self._sync.status == "running":
                raise LumixError("A run is already under way")
            if self.busy:
                raise LumixError("A download is already under way")
        enter()
        with self._cond:
            self._sync = SyncRun(status="running", step="listing",
                                 started=time.time(), leave=leave)
            self._relist = True
            self._cond.notify_all()
        log.info("media_sync_started")
        return self.sync_state()

    def sync_state(self) -> dict:
        """The running or the last run. While it runs: how many files are in
        which state and how much is left; once it has ended: every file with
        what became of it."""
        with self._cond:
            run = self._sync
            state = {"status": run.status, "step": run.step, "error": run.error,
                     "started": run.started, "finished": run.finished,
                     "folder": str(self.folder) if self.folder else "",
                     "files": run.files}
            if run.status == "running":
                results = [self._result_locked(i, final=False) for i in self._items.values()]
                state["counts"] = {r: results.count(r) for r in sorted(set(results))}
                _, state["remaining"], state["rate"] = self._progress_locked()
            return state

    def _result_locked(self, item: MediaItem, final: bool) -> str:
        """What became of a file in the run. A finished run knows four
        outcomes besides `saved`; a running one also says what is waiting."""
        if item.state == "" and item.id in self._sync.earlier:
            return "saved_before"
        if item.state == "done":
            return "present" if item.id in self._sync.present else "saved"
        if item.too_large:
            return "too_large"
        if item.state == "failed":
            return "failed"
        return "skipped" if final else item.state or "pending"

    def _end_sync_locked(self, status: str, error: str = "") -> None:
        """Freeze the run's result. Before any reset: it reads the items."""
        run = self._sync
        run.status, run.step, run.error, run.finished = status, "", error, time.time()
        run.files = []
        for i in self._items.values():
            result = self._result_locked(i, final=True)
            run.files.append({"name": i.name, "card": i.slot, "size": i.size, "result": result,
                              "error": TOO_LARGE if result == "too_large" else i.error})
        run.leave = None
        log.info("media_sync_ended", extra={"status": status, "error": error})

    def _sync_job_locked(self):
        """What the run needs done next, if anything; called by the worker."""
        run = self._sync
        if run.status != "running":
            return None
        if not self.session.media_wanted:
            # The controller left the media mode by itself.
            self._end_sync_locked("failed", "The cards were closed: a recording started")
            return None
        if run.step == "downloading" and not self._queue:
            # Decided before asking whether the camera is ready: a download
            # that gave up on a silent camera has to end the run too.
            failed = [i for i in self._items.values() if i.state == "failed"]
            # A failure that is not about a single file empties the queue;
            # what was left then counts as not saved either.
            if failed or any(i.state != "done" and i.id not in run.earlier
                             for i in self._items.values()):
                large = [i for i in self._items.values() if i.too_large and i.state != "done"]
                reason = (failed[0].error if failed
                          else f"{large[0].name}: {TOO_LARGE}" if large
                          else "not every file was saved")
                return lambda: self._finish_sync("failed", reason)
            return lambda: self._finish_sync("done")
        if not self.session.media_ready:
            now = time.monotonic()
            if run.unready_since is None:
                run.unready_since = now
            if run.step == "listing" and now - run.unready_since > self.SYNC_READY_WAIT:
                return lambda: self._finish_sync("failed", "The camera did not reach playback")
            if run.step == "downloading" and now - run.unready_since > self.GIVE_UP_AFTER:
                # Gone between two files; within one, _wait_for_camera gives up.
                return lambda: self._finish_sync("failed", "The camera did not come back")
            return None
        run.unready_since = None
        if run.step == "listing" and self._listed and not self._relist:
            run.present = {i.id for i in self._items.values() if i.state == "done"}
            # What was saved before and moved out of the folder is not
            # fetched again; in the interface it still can be.
            run.earlier = {i.id for i in self._items.values()
                           if i.saved_before and i.state == ""}
            self._enqueue_locked([i for i in self._items if i not in run.earlier])
            run.step = "downloading"
        if run.step == "listing" and run.list_failures >= self.SYNC_LIST_TRIES:
            return lambda: self._finish_sync("failed", self._list_error)
        return None

    def _finish_sync(self, status: str, error: str = "") -> None:
        """End the run and give the camera back; runs in the worker."""
        with self._cond:
            leave = self._sync.leave
            self._end_sync_locked(status, error)
            self._reset_locked()
        if leave:
            try:
                leave()
            except LumixError as exc:
                log.warning("media_sync_leave_failed", extra={"error": str(exc)})

    def _reset_locked(self) -> None:
        self._cancel_locked()
        self._listed = False
        self._list_error = ""
        self._items = {}
        self._thumbs = {}
        self._slot = None
        self._rev += 1
        self._list_rev = self._rev
        self._generation += 1

    def _changed_locked(self, item: MediaItem) -> None:
        """Note that an item looks different now."""
        self._rev += 1
        item.rev = self._rev

    def enqueue(self, ids: list[str] | None) -> int:
        """Queue the given items, or all that are not done yet. Returns how many."""
        problem = folder_problem(self.folder)
        if problem:
            raise LumixError(problem)
        with self._cond:
            if not self._listed:
                raise LumixError("The card has not been listed yet")
            added = self._enqueue_locked(list(self._items) if ids is None else ids)
            self._cond.notify_all()
            return added

    def _enqueue_locked(self, ids: list[str]) -> int:
        added = 0
        for item_id in ids:
            item = self._items.get(item_id)
            if item is None or item.state in ("queued", "active", "done") or item.too_large:
                continue
            item.state, item.error = "queued", ""
            self._changed_locked(item)
            self._queue.append(item_id)
            added += 1
        return added

    def cancel(self) -> None:
        with self._cond:
            if self._sync.status == "running":
                # Somebody is at the interface: the run ends, the view stays.
                self._end_sync_locked("cancelled", "Cancelled in the interface")
            self._cancel_locked()
            self._cond.notify_all()

    def _cancel_locked(self) -> None:
        self._cancel = True
        for item_id in self._queue:
            item = self._items.get(item_id)
            if item and item.state == "queued":
                item.state = ""
                self._changed_locked(item)
        self._queue.clear()

    def thumbnail(self, item_id: str) -> bytes | None:
        with self._cond:
            return self._thumbs.get(item_id)

    @property
    def busy(self) -> bool:
        """Is a download running or waiting?"""
        with self._cond:
            return bool(self._queue) or any(i.state == "active" for i in self._items.values())

    def _folder(self) -> tuple[str, int | None]:
        """(why nothing can be saved, free bytes), looked up every few seconds:
        every viewer asks once a second, and the folder may be a network share."""
        now = time.monotonic()
        if now - self._folder_checked >= 5.0 or not self._folder_checked:
            problem = folder_problem(self.folder)
            free = None
            if not problem:
                try:
                    free = shutil.disk_usage(self.folder).free
                except OSError:
                    pass
            self._folder_state, self._folder_checked = (problem, free), now
        return self._folder_state

    def snapshot(self, known_rev: int | None = None) -> dict:
        """The state for the interface. `known_rev` is the revision of the
        reply the caller already has: it then gets `changed`, only the items
        that look different since, instead of the whole list in `items`. A
        card can hold thousands of files, and a download changes one."""
        problem, free = self._folder()

        def row(i: MediaItem) -> dict:
            return {"id": i.id, "name": i.name, "title": i.title, "size": i.size,
                    "duration": i.duration, "video": i.video, "state": i.state,
                    "slot": i.slot, "done": i.done,
                    "error": TOO_LARGE if i.too_large and i.state != "done" else i.error,
                    "too_large": i.too_large and i.state != "done",
                    "thumb": bool(self._thumbs.get(i.id))}

        with self._cond:
            items = changed = None
            if known_rev is None or not self._list_rev <= known_rev <= self._rev:
                items = [row(i) for i in self._items.values()]
            else:
                changed = [row(i) for i in self._items.values() if i.rev > known_rev]
            pending, remaining, rate = self._progress_locked()
            return {
                "rev": self._rev,
                "changed": changed,
                "progress": {i.id: i.done for i in pending if i.state == "active"},
                "queued_size": sum(i.size for i in pending),
                "wanted": self.session.media_wanted,
                "ready": self.session.media_ready,
                "listed": self._listed,
                "listing": self._listing,
                "list_error": self._list_error,
                "folder_problem": problem,
                "free": free,
                "items": items,
                "active": any(i.state == "active" for i in pending),
                "queued": len(pending),
                "remaining": remaining,
                "rate": rate,
                "eta": round(remaining / rate) if rate > 0 and remaining else None,
            }

    def _progress_locked(self) -> tuple[list[MediaItem], int, float]:
        """(files queued or being fetched, bytes still to come, bytes per second)."""
        pending = [i for i in self._items.values() if i.state in ("queued", "active")]
        return pending, sum(max(i.size - i.done, 0) for i in pending), self._rate_locked()

    def _rate_locked(self) -> float:
        """Bytes per second over the last seconds of the running download."""
        if len(self._rate) < 2:
            return 0.0
        (t0, b0), (t1, b1) = self._rate[0], self._rate[-1]
        if t1 - t0 < 0.5 or time.monotonic() - t1 > 10:
            return 0.0
        return max(b1 - b0, 0) / (t1 - t0)

    # ------------------------------------------------------------------ #
    # Worker
    # ------------------------------------------------------------------ #

    def _run(self) -> None:
        while True:
            with self._cond:
                if self._stop:
                    return
                job = self._next_job_locked()
                if job is None:
                    self._cond.wait(1.0)
                    continue
                self._working = True
            try:
                job()
            except Cancelled:
                pass
            except Exception:
                # A bug here must not end the thread: the view would hang.
                log.exception("media_worker_error")
                time.sleep(self.RETRY_WAIT)
            finally:
                with self._cond:
                    self._working = False
                    self._cond.notify_all()

    def _next_job_locked(self):
        if self._closed:
            return None
        job = self._sync_job_locked()
        if job is not None:
            return job
        if not self.session.media_wanted:
            # The media mode is over, also when the controller ended it by
            # itself (a recording started on the camera): the next view
            # starts fresh.
            if self._listed:
                self._reset_locked()
            return None
        if not self.session.media_ready:
            return None
        if self._relist or not self._listed:
            self._relist = False
            if not self._queue:     # never relist under a running download
                self._listing = True
                return self._list
        if self._queue:
            return self._download_next
        if len(self._thumbs) < self.THUMB_CACHE:
            missing = [i for i in self._items.values()
                       if i.thumb_url and i.id not in self._thumbs]
            # Those on the active slot first: every change of slot costs time.
            missing.sort(key=lambda i: i.slot != self._slot)
            if missing:
                return lambda item=missing[0]: self._fetch_thumbnail(item)
        return None

    # -- listing --

    def _list(self) -> None:
        error = ""
        items: dict[str, MediaItem] = {}
        generation = self._generation
        try:
            self._slot = None
            for slot in self.session.card_slots() or [""]:
                self._use_slot(slot)
                total = self._wait_for_index()
                start = 0
                while start < total:
                    result = self._browse("0", start, min(self.PAGE, total - start))
                    if not result.entries:
                        break
                    for entry in result.entries:
                        item = item_from_entry(entry)
                        if item is not None:
                            # The same number can exist on both cards.
                            item.slot = slot
                            item.id = f"{slot}:{item.id}" if slot else item.id
                            items[item.id] = item
                    start += len(result.entries)
                    if result.total >= 0:
                        total = result.total
                log.info("media_listed", extra={"slot": slot or "-", "items": total})
            self._mark_present(items)
        except (LumixError, httpx.HTTPError, ET.ParseError) as exc:
            error = f"The cards could not be listed: {exc}"
            log.warning("media_list_failed", extra={"error": str(exc)})
        finally:
            with self._cond:
                self._listing = False
        with self._cond:
            if generation != self._generation:
                return      # closed meanwhile: this listing is nobody's
            self._list_error = error
            if not error:
                self._items = items
                self._listed = True
                self._rev += 1
                self._list_rev = self._rev
                # Kept across a refresh; a thumbnail that failed is asked again.
                self._thumbs = {k: v for k, v in self._thumbs.items() if k in items and v}
                self._sync.list_failures = 0
            else:
                self._sync.list_failures += 1
        if error:
            time.sleep(self.RETRY_WAIT)

    def _wait_for_index(self) -> int:
        """Number of files; the camera reports -1 while it builds its index."""
        deadline = time.monotonic() + self.INDEX_WAIT
        while True:
            count = self.session.content_count()
            if count >= 0:
                return count
            if time.monotonic() >= deadline:
                raise LumixError("the camera is still building its index")
            time.sleep(1.0)

    def _browse(self, object_id: str, start: int, count: int) -> BrowseResult:
        url = f"http://{self.camera_ip}:{DESCRIPTOR_PORT}{CDS_PATH}"
        r = self._http.post(url, content=browse_envelope(object_id, start, count).encode(),
                            headers={"Content-Type": 'text/xml; charset="utf-8"',
                                     "SOAPAction": SOAP_ACTION, "User-Agent": DLNA_AGENT})
        if r.status_code != 200:
            raise LumixError(f"listing returned HTTP {r.status_code}")
        return parse_browse(r.text)

    def _mark_present(self, items: dict[str, MediaItem]) -> None:
        """Files that are already whole in the folder count as done, and go
        on the list of what was saved. Files that are on that list but no
        longer in the folder are marked for a run started by a script."""
        if folder_problem(self.folder):
            return
        saved = SavedList(self.folder)
        known, real_sizes = saved.known(), saved.real_sizes()
        present: list[tuple[str, int, str, str]] = []
        for item in items.values():
            for file, key in zip(item.files, self._identity(item)):
                file.size = real_sizes.get(key, file.size)
            identity = self._identity(item)
            if all(self._present(f) for f in item.files):
                item.state, item.done = "done", item.size
                present += [(*key, item.slot) for key in identity]
            else:
                item.saved_before = all(key in known for key in identity)
        saved.add(present)

    @staticmethod
    def _identity(item: MediaItem) -> list[tuple[str, int, str]]:
        """What the list of saved files knows a listed item's files by. Name
        and size alone can repeat (numbering starts over, clips are cut at
        the same size); the length makes a mix-up unlikely."""
        return [(f.name, f.size, item.duration) for f in item.files]

    def _saved_as(self, file: MediaFile) -> tuple[pathlib.Path | None, pathlib.Path]:
        """(where the file is saved whole already, the name a new copy gets).

        A different file of the same name is kept and the new one gets a
        number, so all the numbers in use are looked through."""
        stem, dot, ext = file.name.rpartition(".")
        free: pathlib.Path | None = None
        for n in range(1, 1000):
            name = file.name if n == 1 else f"{stem}-{n}.{ext}" if dot else f"{file.name}-{n}"
            path = self.folder / name
            try:
                if path.stat().st_size == file.size and file.size:
                    return path, path
            except OSError:
                free = free or path
                # The first name alone may be free again: moved away.
                if n > 1:
                    break
        return None, free or self.folder / file.name

    def _present(self, file: MediaFile) -> bool:
        return file.size > 0 and self._saved_as(file)[0] is not None

    def _use_slot(self, slot: str, ask: bool = False) -> None:
        """Make the card slot active that the next requests refer to. With
        `ask` the camera is asked first instead of trusting what was set last."""
        if not slot or (slot == self._slot
                        and (not ask or self.session.active_slot() == slot)):
            return
        with self._cond:
            if self._gone_locked():
                raise Cancelled()
        self.session.select_slot(slot)
        time.sleep(self.SLOT_SETTLE)
        self._slot = slot

    def _fetch_thumbnail(self, item: MediaItem) -> None:
        data = b""
        try:
            self._use_slot(item.slot)
            r = self._http.get(item.thumb_url, headers={
                "User-Agent": DOWNLOAD_AGENT, **self.session.media_headers()})
            if r.status_code == 200:
                data = r.content
        except (httpx.HTTPError, LumixError, Cancelled) as exc:
            log.debug("thumbnail_failed", extra={"error": str(exc)})
        with self._cond:
            if not self._closed and item.id in self._items:
                # An empty entry keeps a broken thumbnail from being asked
                # again before the next refresh.
                self._thumbs[item.id] = data
                self._changed_locked(item)

    # -- download --

    def _download_next(self) -> None:
        with self._cond:
            if not self._queue:
                return
            item = self._items.get(self._queue.popleft())
            if item is None:
                return
            item.state, item.done, item.error = "active", 0, ""
            self._cancel = False
            self._rate.clear()
            self._changed_locked(item)
        started = time.monotonic()
        # As listed: a download may correct a size, and the next listing
        # names the file by the listed one again.
        listed = self._identity(item)
        try:
            base = 0
            for file in item.files:
                self._download_file(item, file, base)
                base += file.size
            real = self._identity(item)
            SavedList(self.folder).add(
                [(*key, item.slot) for key in listed + real],
                {a: b[1] for a, b in zip(listed, real) if a != b})
            with self._cond:
                item.state, item.done = "done", item.size
                self._changed_locked(item)
            log.info("media_downloaded", extra={
                "file": item.name, "bytes": item.size,
                "seconds": round(time.monotonic() - started)})
        except Cancelled:
            with self._cond:
                item.state = ""
                self._changed_locked(item)
            log.info("media_download_cancelled", extra={"file": item.name})
        except (LumixError, OSError) as exc:
            with self._cond:
                item.state, item.error = "failed", str(exc)
                self._changed_locked(item)
                if not isinstance(exc, (NoSpace, FileRefused)):
                    # What comes next would fail the same way.
                    self._cancel_locked()
            log.warning("media_download_failed", extra={"file": item.name, "error": str(exc)})


    def _download_file(self, item: MediaItem, file: MediaFile, base: int) -> None:
        problem = folder_problem(self.folder)
        if problem:
            raise LumixError(problem)
        saved, target = self._saved_as(file)
        if saved:
            self._progress(item, base + file.size)
            return
        part = target.with_name(f"{target.name}.{file.size}.part")
        last_progress = time.monotonic()
        # Without a size in the reply, the one in the listing may be wrong.
        # Then the file is complete where two replies in a row ended by
        # themselves: the second one was asked for what comes after.
        ended_at = -1
        restarts = 0
        leftover = True     # the part file is from an earlier run

        while True:
            self._check_cancel()
            offset = part.stat().st_size if part.exists() else 0
            if file.size and offset > file.size and (leftover or file.size_stated):
                part.unlink()
                offset = 0
            leftover = False
            if file.size and offset == file.size:
                break
            free = shutil.disk_usage(self.folder).free
            if file.size and free < max(file.size - offset, 0) + self.RESERVE:
                raise NoSpace(
                    f"not enough space in the download folder for {file.name}")
            try:
                try:
                    # Both cards may hold a file under the same address, and
                    # the slot can change without this thread (a button on the
                    # camera, a new registration): the wrong clip would be
                    # saved under the right name.
                    self._use_slot(item.slot, ask=True)
                except LumixError as exc:
                    # The session may just be coming back after a dropout;
                    # that is an interruption, not the end of the download.
                    raise httpx.TransportError(f"card slot not selected: {exc}") from exc
                got = self._fetch(item, file, part, offset, base, ended_at)
            except httpx.HTTPError as exc:
                ended_at = -1
                got = part.stat().st_size - offset if part.exists() else 0
                log.info("media_download_interrupted", extra={
                    "file": file.name, "at": offset + max(got, 0), "error": str(exc)})
            else:
                size = part.stat().st_size if part.exists() else 0
                if not file.size:
                    # Size unknown: the reply's end is the file's end.
                    self._correct_size(item, file, size)
                    break
                if offset and not size:
                    restarts += 1
                    if restarts > self.MAX_RESTARTS:
                        raise FileRefused(f"{file.name}: the camera names no size that fits the file")
                elif size and size == ended_at and not file.size_stated:
                    self._correct_size(item, file, size)
                    break
                ended_at = size
            if got > 0:
                last_progress = time.monotonic()
            elif time.monotonic() - last_progress > self.GIVE_UP_AFTER:
                raise LumixError(
                    f"the camera sent nothing for {self.GIVE_UP_AFTER / 60:.0f} minutes")
            if part.exists() and file.size and part.stat().st_size == file.size:
                break
            self._wait_for_camera()

        # The size may have turned out to be another than listed, and a copy
        # of that size may be there already.
        saved, target = self._saved_as(file)
        if saved:
            part.unlink()
            self._progress(item, base + file.size)
            return
        # Before the rename, which keeps the time: a file under its final
        # name counts as saved and is not touched again.
        self._set_recorded_time(part, file)
        os.replace(part, target)
        self._progress(item, base + (file.size or target.stat().st_size))

    @staticmethod
    def _set_recorded_time(path: pathlib.Path, file: MediaFile) -> None:
        """Give the saved file the time it was recorded instead of the time of
        the download. A file without a readable time keeps the latter."""
        when = recorded_in_file(path)
        source = "header"
        if when is None and file.recorded:
            when, source = camera_local_time(file.recorded), "camera"
        if when is None:
            log.info("media_time_unknown", extra={"file": file.name})
            return
        try:
            os.utime(path, (when, when))
        except (OSError, OverflowError, ValueError) as exc:
            log.warning("media_time_not_set", extra={"file": file.name, "error": str(exc)})
            return
        log.debug("media_time_set", extra={"file": file.name, "source": source})

    def _correct_size(self, item: MediaItem, file: MediaFile, size: int) -> None:
        log.info("media_size_corrected", extra={
            "file": file.name, "listed": file.size, "actual": size})
        with self._cond:
            file.size = size
            self._changed_locked(item)

    def _fetch(self, item: MediaItem, file: MediaFile, part: pathlib.Path,
               offset: int, base: int, ended_at: int = -1) -> int:
        """One request; appends to the part file. Returns the bytes received.
        `ended_at` is the length at which the reply before ended by itself."""
        headers = {"User-Agent": DOWNLOAD_AGENT, **self.session.media_headers()}
        if offset:
            headers["Range"] = f"bytes={offset}-"
        received = 0
        with self._http.stream("GET", file.url, headers=headers) as r:
            if offset and r.status_code == 416 and offset == ended_at and not file.size_stated:
                return 0        # nothing comes after: that was all of it
            if offset and r.status_code == 416:
                # The part file reaches past the file's real end: the size in
                # the listing was wrong. Start over; the reply then says it.
                part.unlink(missing_ok=True)
                return 0
            file.recorded = r.headers.get("X-REC_DATE_TIME", "") or file.recorded
            actual = self._size_from(r)
            if actual:
                file.size_stated = True
            if actual and actual != file.size:
                # The reply knows the size better than the listing, where
                # placeholders were seen (for the preview pictures).
                self._correct_size(item, file, actual)
            if offset and r.status_code == 200:
                offset = 0      # the camera ignored Range: start over
            elif offset and (r.status_code != 206 or not r.headers.get(
                    "Content-Range", "").startswith(f"bytes {offset}-")):
                raise FileRefused(f"{file.name}: the camera answered a resumed "
                                  f"download with HTTP {r.status_code}")
            elif not offset and r.status_code != 200:
                raise FileRefused(f"{file.name}: HTTP {r.status_code}")
            with part.open("ab" if offset else "wb") as out:
                for chunk in r.iter_bytes(self.CHUNK):
                    out.write(chunk)
                    received += len(chunk)
                    self._progress(item, base + offset + received)
                    self._check_cancel()
                out.flush()
                os.fsync(out.fileno())
        return received

    @staticmethod
    def _size_from(r: httpx.Response) -> int:
        """The file's whole size as the reply states it; 0 when it doesn't."""
        if r.status_code == 206:
            # Only Content-Range is known to name the whole file here.
            total = r.headers.get("Content-Range", "").rpartition("/")[2]
        else:
            total = r.headers.get("X-FILE_SIZE", "")
        try:
            return int(total)
        except ValueError:
            return 0

    def _progress(self, item: MediaItem, done: int) -> None:
        with self._cond:
            item.done = done
            self._rate.append((time.monotonic(), done))

    def _gone_locked(self) -> bool:
        """Is there nobody left to work for?"""
        return self._stop or self._closed or not self.session.media_wanted

    def _check_cancel(self) -> None:
        with self._cond:
            if self._cancel or self._gone_locked():
                raise Cancelled()

    def _wait_for_camera(self) -> None:
        """Pause before the next attempt, and until the camera is back."""
        self._slot = None       # a camera that was away may have changed it
        deadline = time.monotonic() + self.RETRY_WAIT
        while time.monotonic() < deadline or not self.session.media_ready:
            self._check_cancel()
            if time.monotonic() > deadline + self.GIVE_UP_AFTER:
                raise LumixError("the camera did not come back")
            time.sleep(0.5)

"""Read-only test: where does a clip's recording time come from?

A downloaded file carries the time of the download. This run looks at every
place the camera could name the time a clip was recorded, and answers:

  * Do the replies of the file server carry `Last-Modified` or a `Date`?
  * Does the listing name a date when a single item is asked for?
  * Where in the file is the `moov` box, and how many requests does it take
    to reach it?
  * Which times do `mvhd`, `tkhd` and `mdhd` carry, and is there a time with
    a UTC offset elsewhere in the header (Panasonic's own metadata)?
  * Are those times UTC or the camera's local time?

The last question needs a clip whose recording time is known. With
`--record SECONDS` the run records one short clip first and notes the clock of
this machine around it. Without it nothing is recorded, and nothing on the
camera is changed or deleted either way. The camera is switched to playback,
both card slots are listed, and it is switched back afterwards.

Only one remote session exists per camera: stop PanaControl before the run.

Usage:
    python3 -m lumixremote.timeprobe --ip 192.0.2.10 [--record 5]
"""

from __future__ import annotations

import argparse
import datetime
import logging
import pathlib
import re
import struct
import sys
import time

import httpx

from .camera import DESCRIPTOR_PORT, LumixError
from .media import (CDS_PATH, DLNA_AGENT, DOWNLOAD_AGENT, SOAP_ACTION, Entry,
                    Resource, browse_envelope)
from .mediaprobe import Probe

UTC = datetime.timezone.utc
# Times in a QuickTime or MP4 header count seconds from this day.
EPOCH_1904 = datetime.datetime(1904, 1, 1, tzinfo=UTC)
# Boxes that hold other boxes and are worth walking for times.
CONTAINERS = {b"moov", b"trak", b"mdia", b"udta", b"minf"}
TIMED = {b"mvhd", b"tkhd", b"mdhd"}
# Anything in the header that reads like a date, with or without an offset.
DATE_TEXT = re.compile(
    rb"(?:19|20)\d\d[-:/.]\d\d[-:/.]\d\d[T ]\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:?\d\d)?")
HEAD_BYTES = 256 * 1024
MOOV_LIMIT = 8 * 1024 * 1024
THUMB_LIMIT = 1024 * 1024


# ------------------------------------------------------------- parsing ---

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


def header_time(seconds: int) -> str:
    """A header's seconds since 1904, written as if they were UTC."""
    try:
        return (EPOCH_1904 + datetime.timedelta(seconds=seconds)).strftime(
            "%Y-%m-%dT%H:%M:%S")
    except OverflowError:
        return f"out of range ({seconds})"


def box_times(body: bytes) -> tuple[int, int] | None:
    """Creation and modification time from an mvhd, tkhd or mdhd body."""
    if len(body) < 4:
        return None
    if body[0] == 1:
        if len(body) < 20:
            return None
        return struct.unpack_from(">QQ", body, 4)
    if len(body) < 12:
        return None
    return struct.unpack_from(">II", body, 4)


def walk_times(data: bytes, path: str = "") -> list[dict]:
    """Every timed box and every unknown box below a moov body."""
    found: list[dict] = []
    at = 0
    while at + 8 <= len(data):
        head = box_header(data[at:at + 16])
        if head is None:
            break
        kind, size, hlen = head
        if size == 0:
            size = len(data) - at
        if size < hlen or at + size > len(data):
            break
        body = data[at + hlen:at + size]
        name = f"{path}/{kind.decode('latin-1')}"
        if kind in TIMED:
            times = box_times(body)
            if times:
                found.append({"box": name, "version": body[0],
                              "created_raw": times[0], "modified_raw": times[1],
                              "created": header_time(times[0]),
                              "modified": header_time(times[1])})
        elif kind in CONTAINERS:
            found.extend(walk_times(body, name))
        else:
            found.append({"box": name, "size": size})
        at += size
    return found


def date_texts(data: bytes) -> list[str]:
    """Distinct date-like texts in `data`, in the order they appear."""
    return list(dict.fromkeys(m.decode("ascii") for m in DATE_TEXT.findall(data)))


def metadata_envelope(object_id: str) -> str:
    """Browse for one item's own metadata instead of a folder's children."""
    return browse_envelope(object_id, 0, 1).replace(
        "BrowseDirectChildren", "BrowseMetadata")


# ----------------------------------------------------------------- run ---

class TimeProbe(Probe):
    def __init__(self, ip: str, name: str, port: int, outdir: pathlib.Path,
                 files: int, record: float):
        super().__init__(ip, name, port, outdir, list_max=500, download_mb=0)
        self.files = files
        self.record = record
        self.event_sub_url = None
        self.report["files"] = []

    @staticmethod
    def now() -> str:
        return datetime.datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

    def ranged(self, url: str, start: int, length: int) -> tuple[int, dict, bytes]:
        """`length` bytes from `start`. Reads no further even when the camera
        ignores Range and sends the whole file."""
        headers = {"User-Agent": DOWNLOAD_AGENT, **self.cam._headers(),
                   "Range": f"bytes={start}-{start + length - 1}"}
        data = bytearray()
        with self.http.stream("GET", url, headers=headers) as r:
            if r.status_code in (200, 206):
                for chunk in r.iter_bytes():
                    data.extend(chunk)
                    if len(data) >= length:
                        break
            return r.status_code, dict(r.headers), bytes(data[:length])

    # -- steps --

    def step_record(self) -> None:
        print(f"\n[2] Recording a clip of {self.record:.0f} s as a reference")
        # A fresh registration leaves the camera in playback; recording needs
        # record mode (protocol.md).
        if not self.step_back_to_rec():
            raise LumixError("the camera did not reach record mode")
        before = self.now()
        self.cam.rec_start()
        after = self.now()
        print(f"      start sent {before}, answered {after}")
        time.sleep(self.record)
        stop_before = self.now()
        self.cam.rec_stop()
        stop_after = self.now()
        print(f"      stop  sent {stop_before}, answered {stop_after}")
        self.report["reference"] = {
            "start_sent": before, "start_answered": after,
            "stop_sent": stop_before, "stop_answered": stop_after,
            "local_offset": datetime.datetime.now().astimezone().strftime("%z"),
        }
        for _ in range(20):
            time.sleep(1)
            if not self.cam.get_state().recording:
                break
        time.sleep(3)   # the camera closes the file after the state says "off"

    def step_playback(self) -> None:
        print("\n[3] Asking for playback")
        reply = self.raw(mode="camcmd", value="playmode")
        print(f"      playmode -> {' '.join(reply.split())[:120]}")
        self.watch_mode(10, until="play", hold=1.0)

    def wait_for_index(self) -> str:
        info = ""
        for _ in range(20):
            info = self.raw(mode="get_content_info")
            if "<total_content_number>-1<" not in info:
                break
            time.sleep(1)
        return info

    def list_slot(self) -> list[Entry]:
        got: list[Entry] = []
        start, total = 0, -1
        while start < self.list_max:
            result = self.browse("0", start, 50)
            if result is None or not result.entries:
                break
            got.extend(result.entries)
            total = result.total
            start += len(result.entries)
            if 0 <= total <= start:
                break
            self.cam.get_state()
        return [e for e in got if not e.is_container]

    def step_slots(self) -> None:
        print("\n[4] Both card slots")
        current = self.cam.get_state().raw.get("current_sd", "")
        print(f"      current_sd = {current or '(not named)'}")
        slots = list(dict.fromkeys([current or "sd1", "sd1", "sd2"])) if current else [""]
        try:
            for slot in slots:
                if slot and slot != current:
                    reply = self.raw(mode="setsetting", type="current_sd", value=slot)
                    print(f"      current_sd={slot} -> {' '.join(reply.split())[:80]}")
                    if "<result>ok</result>" not in reply:
                        continue
                    time.sleep(2)
                self.wait_for_index()
                items = self.list_slot()
                dated = sum(1 for e in items if e.date)
                print(f"\n      {slot or 'card'}: {len(items)} files, "
                      f"{dated} with a date in the listing")
                for entry in items[-self.files:]:
                    self.look_at(slot, entry)
                    self.cam.get_state()   # keepalive between the files
        finally:
            if current and self.cam.get_state().raw.get("current_sd") != current:
                reply = self.raw(mode="setsetting", type="current_sd", value=current)
                print(f"\n      current_sd={current} (back) -> {' '.join(reply.split())[:80]}")

    def item_metadata(self, entry: Entry, found: dict) -> None:
        url = f"http://{self.ip}:{DESCRIPTOR_PORT}{CDS_PATH}"
        asked = self.now()
        try:
            r = self.http.post(url, content=metadata_envelope(entry.id).encode(), headers={
                "Content-Type": 'text/xml; charset="utf-8"',
                "SOAPAction": SOAP_ACTION, "User-Agent": DLNA_AGENT})
        except httpx.HTTPError as exc:
            found["metadata"] = f"failed: {exc}"
            print(f"          BrowseMetadata failed: {exc}")
            return
        self.save(f"metadata_{entry.id}.xml", r.text)
        dates = date_texts(r.content)
        found["metadata"] = {"status": r.status_code, "dates": dates,
                             "asked": asked, "headers": dict(r.headers)}
        print(f"          BrowseMetadata -> HTTP {r.status_code}, "
              f"dates: {', '.join(dates) or 'none'}")

    def look_at(self, slot: str, entry: Entry) -> None:
        original = next((r for r in entry.resources if "_TN" not in r.kind
                         and not r.kind.endswith("TN") and r.url), None)
        large = next((r for r in entry.resources if r.kind == "CAM_LRGTN" and r.url), None)
        name = (original.filename if original else "") or entry.title or entry.id
        print(f"\n      -- {name} ({original.size if original else '?'} bytes, "
              f"{original.duration if original else '?'}), listing date: "
              f"{entry.date or 'none'}")
        found: dict = {"slot": slot, "id": entry.id, "name": name,
                       "listing_date": entry.date,
                       "size": original.size if original else "",
                       "duration": original.duration if original else ""}
        self.report["files"].append(found)
        self.item_metadata(entry, found)
        if original:
            try:
                self.file_header(name, original, found)
            except httpx.HTTPError as exc:
                found["error"] = str(exc)
                print(f"          failed: {exc}")
        if large:
            try:
                status, headers, data = self.ranged(large.url, 0, THUMB_LIMIT)
                found["thumbnail"] = {"status": status, "headers": headers,
                                      "bytes": len(data), "exif": b"Exif" in data,
                                      "dates": date_texts(data)}
                print(f"          large thumbnail: {len(data)} bytes, "
                      f"dates: {', '.join(found['thumbnail']['dates']) or 'none'}")
            except httpx.HTTPError as exc:
                found["thumbnail"] = f"failed: {exc}"

    def file_header(self, name: str, res: Resource, found: dict) -> None:
        asked = self.now()
        try:
            head_reply = self.http.head(res.url, headers={
                "User-Agent": DOWNLOAD_AGENT, **self.cam._headers()})
            found["head_request"] = {"status": head_reply.status_code,
                                     "headers": dict(head_reply.headers)}
        except httpx.HTTPError as exc:
            found["head_request"] = f"failed: {exc}"
        status, headers, head = self.ranged(res.url, 0, HEAD_BYTES)
        found["get"] = {"asked": asked, "status": status, "headers": headers}
        print(f"          GET -> HTTP {status}; headers: "
              + "; ".join(f"{k}: {v}" for k, v in headers.items()))
        if status not in (200, 206) or not head:
            return
        self.save(f"{name}.head.bin", head)
        found["head_dates"] = date_texts(head)

        total = 0
        match = re.search(r"/(\d+)\s*$", headers.get("content-range", ""))
        if match:
            total = int(match.group(1))
        elif res.size.isdigit():
            total = int(res.size)

        boxes: list[dict] = []
        requests = 1
        at, moov = 0, None
        while len(boxes) < 64 and (not total or at < total):
            if at + 16 <= len(head):
                raw = head[at:at + 16]
            else:
                _, _, raw = self.ranged(res.url, at, 16)
                requests += 1
            box = box_header(raw)
            if box is None:
                break
            kind, size, _ = box
            boxes.append({"type": kind.decode("latin-1"), "at": at, "size": size})
            if kind == b"moov":
                moov = (at, size)
            if size < 8:      # 0 = to the end of the file, anything else is broken
                break
            at += size
        found["boxes"] = boxes
        found["requests_to_walk"] = requests
        print("          boxes: " + ", ".join(
            f"{b['type']}@{b['at']}+{b['size']}" for b in boxes))
        if moov is None:
            print("          no moov box found")
            return
        at, size = moov
        if at + size <= len(head):
            data = head[at:at + size]
        else:
            _, _, data = self.ranged(res.url, at, min(size, MOOV_LIMIT))
        self.save(f"{name}.moov.bin", data)
        hlen = 16 if data[:4] == b"\x00\x00\x00\x01" else 8
        inner = walk_times(data[hlen:], "/moov")
        found["moov"] = {"at": at, "size": size, "read": len(data), "inner": inner,
                         "dates": date_texts(data)}
        for box in inner:
            if "created" in box:
                print(f"          {box['box']:<22} created {box['created']} "
                      f"modified {box['modified']} (read as UTC)")
        others = [f"{b['box']}+{b['size']}" for b in inner if "size" in b]
        if others:
            print(f"          other boxes: {', '.join(others)}")
        dates = list(dict.fromkeys(found["head_dates"] + found["moov"]["dates"]))
        print(f"          date texts in the header: {', '.join(dates) or 'none'}")

    def step_compare(self) -> None:
        reference = self.report.get("reference")
        if not reference:
            return
        print("\n[5] The reference clip")
        start = datetime.datetime.strptime(
            reference["start_sent"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
        best = None
        for found in self.report["files"]:
            for box in found.get("moov", {}).get("inner", []):
                if box["box"] != "/moov/mvhd":
                    continue
                created = EPOCH_1904 + datetime.timedelta(seconds=box["created_raw"])
                delta = (created - start).total_seconds()
                if best is None or abs(delta) < abs(best[1]):
                    best = (found["name"], delta, box["created"])
        if best is None:
            print("      no mvhd time was read")
            return
        name, delta, created = best
        print(f"      closest: {name}, mvhd created {created}")
        print(f"      start by this machine's clock (UTC): {reference['start_sent']}")
        print(f"      difference: {delta:+.0f} s; this machine's UTC offset "
              f"is {reference['local_offset']}")
        self.report["reference"]["closest"] = {"name": name, "delta_seconds": delta}

    def run(self) -> int:
        self.outdir.mkdir(parents=True, exist_ok=True)
        try:
            print(f"\n[1] Registering with {self.ip} "
                  "(confirm the prompt on the camera if one shows)")
            info = self.cam.describe()
            print(f"      Model: {info.model_number}, firmware {info.firmware}")
            self.report["model"] = info.model_number
            self.report["firmware"] = info.firmware
            self.report["started"] = self.now()
            self.cam.connect()
            self.watch_mode(10)
            if self.cam.get_state().recording:
                print("      A recording is running: stopping here, nothing is changed.")
                return 1
            if self.record > 0:
                self.step_record()
            self.step_playback()
            self.step_slots()
            self.step_compare()
            self.step_back_to_rec()
            return 0
        finally:
            self.finish()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only test of where a clip's recording time can be read")
    parser.add_argument("--ip", required=True, help="the camera's address")
    parser.add_argument("--name", default="lumix-remote",
                        help="connection name as shown on the camera")
    parser.add_argument("--files", type=int, default=4,
                        help="newest files to look at per card slot")
    parser.add_argument("--record", type=float, default=0.0, metavar="SECONDS",
                        help="record one clip of this length first, as a reference "
                             "for the clock (default: record nothing)")
    parser.add_argument("--outdir", type=pathlib.Path,
                        default=pathlib.Path("out/timeprobe"))
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)-7s %(name)s: %(message)s",
    )
    try:
        return TimeProbe(args.ip, args.name, 49199, args.outdir,
                         args.files, args.record).run()
    except LumixError as exc:
        print(f"\nFailed: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nAborted.")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())

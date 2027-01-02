# Changelog

All notable changes to this project are listed here. Versions follow
[semantic versioning](https://semver.org/). A change that needs action when
upgrading (a renamed or removed setting, a changed network or volume setup)
only comes with a new major version.

## [3.10.3] - 2027-01-02

### Security
- Security updates of the distribution packages, picked up by rebuilding the image:
  - `sqlite-libs` 3.54.1-r2 (CVE-2026-154739, CVE-2026-154740)

## [3.10.2] - 2026-12-30

### Changed
- Updated distribution packages, picked up by rebuilding the image:
  - `musl` 1.2.6-r9

## [3.10.1] - 2026-12-29

### Changed
- Updated dependencies:
  - fastapi from 0.168.0 to 0.168.3
  - uvicorn from 0.56.0 to 0.58.0
  - opentelemetry-api from 1.46.1 to 1.46.2
  - starlette from 1.10.0 to 1.11.2
  - linuxserver/baseimage-alpine from `3f24289` to `183f330`

## [3.10.0] - 2026-12-22

### Security
- With `LUMIX_LOG_LEVEL=DEBUG` the log no longer contains the camera's UDN and
  the device name from the registration. The same goes for the diagnostic
  probes.
- Connections to the event port that don't come from the camera are closed at
  once, and a silent one after ten seconds. Any host on the network could tie
  up threads of the app before.

### Fixed
- Opening the cards while a recording is starting can no longer send the
  camera into playback.
- A recording that was started again after a lost session stays stopped when
  it is stopped on the camera.
- A recording stopped in the app is no longer reported as ended elsewhere.
- A single `err_busy` on the state query no longer gives up the session; it
  has to come three times in a row.
- The camera is released when the shutdown itself is cut short and when the
  app is stopped during the registration.
- `recmode` is sent again when a network dropout swallowed the first attempt.
- The active card slot is put back correctly when the cards were opened twice.
- The wait between attempts grows, up to 60 seconds, while the camera refuses
  the registration.
- Browser shortcuts such as Ctrl+F no longer trigger autofocus, full screen or
  a recording, and a right-click no longer moves the focus.
- The live view returns by itself after the app was restarted.
- The aperture returns after a change of lens, and the lists for ISO, shutter,
  EV and white balance after a failed read. Unusual lens data no longer causes
  errors.
- Before each download the camera is asked for the active card slot, so a clip
  from the other card can't be saved under the wrong name.
- One file the camera refuses no longer stops the whole download queue. A file
  whose listed size is wrong is no longer downloaded without end or saved
  again as `-2`, `-3` and so on, and files saved as `<name>-2` count as saved.
- A run started by a script ends as `failed` when the camera stays away for 15
  minutes between two files. The README's example script ends when the app was
  restarted meanwhile.
- A `config.toml` mounted at `/app/config.toml` works without `LUMIX_CONFIG`.
- An empty or unknown `LUMIX_LOG_LEVEL` falls back to `INFO`, and the health
  check follows `LUMIX_WEB_HOST`.
- `run.bat probe` passes its arguments on.
- The probes no longer kick the stream too early, leave a recording running
  after Ctrl+C or leave the card slot changed.

### Changed
- A wrong setting stops the container with an `ERROR:` line instead of
  restarting the app without end.
- A second instance on the same UDP port reports the taken port instead of
  silently sharing it.
- The log names every environment variable that replaces a different value
  from `config.toml`. The precedence is unchanged.
- The changes to the camera session have been tested against a simulated
  camera only.

## [3.9.6] - 2026-12-22

### Changed
- Updated dependencies:
  - fastapi from 0.165.2 to 0.168.0
  - uvicorn from 0.55.0 to 0.56.0
  - idna from 3.21 to 3.22
  - httpx2 from 2.18.0 to 2.18.1
  - linuxserver/baseimage-alpine from `9cf9f19` to `3f24289`

## [3.9.5] - 2026-12-18

### Security
- Security updates of the distribution packages, picked up by rebuilding the image:
  - `busybox-binsh` 1.38.0-r12 (CVE-2026-124747)
  - `busybox` 1.38.0-r13 (CVE-2025-60876, CVE-2026-124747, CVE-2026-38755)
  - `ssl_client` 1.38.0-r12 (CVE-2026-124747)

## [3.9.4] - 2026-12-17

### Security
- Security updates of the distribution packages, picked up by rebuilding the image:
  - `busybox` 1.38.0-r10 (CVE-2026-38753)
  - `sqlite-libs` 3.54.1-r1 (CVE-2026-119586)

## [3.9.3] - 2026-12-16

### Security
- Security updates of the distribution packages, picked up by rebuilding the image:
  - `libcurl` 8.24.0-r0 (CVE-2026-111480, CVE-2026-111481, CVE-2026-111484, CVE-2026-111878, CVE-2026-111950, CVE-2026-111951, CVE-2026-111952, CVE-2026-111954, CVE-2026-124333, CVE-2026-124334, CVE-2026-125700, CVE-2026-125701)

## [3.9.2] - 2026-12-15

### Changed
- Updated dependencies:
  - fastapi from 0.165.0 to 0.165.2
  - idna from 3.20 to 3.21
  - opentelemetry-api from 1.45.3 to 1.46.1
  - httpx2 from 2.17.0 to 2.18.0
  - linuxserver/baseimage-alpine from `76d4271` to `9cf9f19`

## [3.9.1] - 2026-12-13

### Changed
- The services are defined in `/etc/s6-overlay/user-bundles.d`, where the
  linuxserver.io base image on Alpine 3.25 reads them. In the old place
  (`s6-rc.d/user`) the base image skipped its own list of start-up steps
  and no longer logged `[ls.io-init] done.`

## [3.9.0] - 2026-12-12

### Changed
- Updated dependencies:
  - linuxserver/baseimage-alpine from 3.24 to 3.25
- Files of 4 GB or more are no longer asked for: the camera does not send
  them over Wi-Fi (HTTP 404, measured with `mediaprobe --sizes`). The cards
  view marks them "copy it with a card reader", **Download all** leaves them
  out, and a run started by a script saves the rest and reports them as
  `too_large`. Copied into the download folder, such a file counts as saved.

## [3.8.3] - 2026-12-10

### Fixed
- A camera given by a local name (`LUMIX_CAMERA_IP`) is reachable when the DNS
  server answers NXDOMAIN for the IPv6 address, as a Cloudflare Gateway
  override with only an IPv4 address does. The image's C library (musl)
  failed the whole lookup with `Name does not resolve`; PanaControl now
  retries it for IPv4 and IPv6 alone.

## [3.8.2] - 2026-12-10

### Security
- Security updates of the distribution packages, picked up by rebuilding the image:
  - `pyc` 3.14.11-r0 (CVE-2026-115791)
  - `python3-pyc` 3.14.11-r0 (CVE-2026-115791)
  - `python3-pycache-pyc0` 3.14.11-r0 (CVE-2026-115791)
  - `python3` 3.14.11-r0 (CVE-2026-115791)

## [3.8.1] - 2026-12-09

### Security
- Security updates of the distribution packages, picked up by rebuilding the image:
  - `sqlite-libs` 3.54.1-r0 (CVE-2026-119373, CVE-2026-119374, CVE-2026-119379)

## [3.8.0] - 2026-12-05

### Added
- `mediaprobe --sizes` checks how the camera answers for clips of every size,
  without downloading them, and `--slot` picks the card. It looks for the size
  from which a download fails with HTTP 404.

### Docs
- Plainer wording in the README, the Unraid guide and the protocol and phone
  app notes.

## [3.7.4] - 2026-12-04

### Changed
- The container image no longer lets pip check for a newer pip version during
  the build (no update ping).
- `latest` is published only with a release: a manual image build on `main`
  no longer moves it.
- The interface's design tokens follow the current design system (no visible
  change).

## [3.7.3] - 2026-12-03

### Changed
- Updated dependencies:
  - opentelemetry-api from 1.45.2 to 1.45.3

## [3.7.2] - 2026-12-01

### Security
- Security updates of the distribution packages, picked up by rebuilding the image:
  - `busybox` 1.37.0-r32 (CVE-2026-140044)
  - `libcrypto3` 3.5.9-r2 (CVE-2026-124709)
  - `libssl3` 3.5.10-r0 (CVE-2026-107494, CVE-2026-120666, CVE-2026-121482, CVE-2026-84785, CVE-2026-84786)
  - `libssl3` 3.5.9-r2 (CVE-2026-124709)

## [3.7.1] - 2026-11-30

### Changed
- Updated dependencies:
  - httpx from 0.28.1 to 0.29.0
  - linuxserver/baseimage-alpine from `9c6e385` to `9422d2b`
  - uvicorn from 0.54.0 to 0.55.0

## [3.7.0] - 2026-11-29

### Changed
- **A saved clip carries the time it was recorded.** Until now a file from
  the camera had the time of the download as its modification time. The app
  now reads the start of the recording from the clip itself and sets it on
  the saved file. A file without such a time gets the one the camera names
  for it, read in the container's time zone (`TZ`). Files saved before this
  version keep their time.

## [3.6.1] - 2026-11-24

### Security
- Security updates of the distribution packages, picked up by rebuilding the image:
  - `python3` 3.14.10-r2

## [3.6.0] - 2026-11-23

### Added
- **A run started by a script no longer fetches a clip twice.** The app
  keeps a list of what it has saved, `panacontrol-saved.json` in the
  download folder. `POST /api/media/sync` leaves out what is on it, also
  when the file has been moved out of the folder since, and reports it as
  `saved_before`. Files that are in the folder at the first listing go on
  the list too. The interface can still save such a file again; removing
  its entry from the list makes a script run fetch it again.

### Changed
- Updated dependencies:
  - annotated-doc from 0.0.6 to 0.0.7
  - httpx2 from 2.16.0 to 2.16.2
  - linuxserver/baseimage-alpine from `7315b19` to `9c6e385`
  - fastapi from 0.162.5 to 0.165.0
  - pydantic from 2.14.3 to 2.14.4
  - pydantic-core from 2.50.4 to 2.50.5
  - certifi from 2026.10.23 to 2026.11.20

## [3.5.0] - 2026-11-22

### Added
- **Saving the cards from a script.** `POST /api/media/sync` opens the
  cards, saves everything that is not in the download folder yet and closes
  them again; `GET /api/media/sync` tells how far the run is and what each
  file became, `POST /api/media/sync/cancel` ends it. Examples for `curl`
  and PowerShell are in the README.

## [3.4.0] - 2026-11-22

### Added
- **Download what is on the cards.** The new **Cards** view lists the files
  on the camera's cards with preview picture, length and size and saves
  single files or all of them, from both card slots, into the new
  `/downloads` folder. An
  interrupted download continues where it stopped. The camera is in playback
  meanwhile, so the live view and recording pause until the view is closed.
  To use it, map a folder to `/downloads` (Unraid: the new **Downloads**
  path in the template); without it everything works as before and only the
  download is switched off.
- **Why a recording ended.** The camera now reports the start and the end
  of a recording by itself. If one ends without **Stop** being pressed in
  the app (stopped on the camera, card full, card too slow, too hot), the
  picture shows a note with the reason and the time. The camera connects to
  the new TCP port `LUMIX_EVENT_PORT` (49198) for this; with an own address
  on the LAN nothing has to be set, with port mapping see the README.
- **Recording time.** The camera's own counter is shown next to REC.
- **Shutter angle** in the bar, set like ISO and read back from the camera.
- **More** opens what is not needed for every take: exposure compensation
  and white balance to set, the aperture, the frame rate, the camera's
  temperature state and the active card slot to read, and the focus
  controls. The bar itself keeps ISO, shutter, battery and remaining time.
- **Focus steps.** **Far** and **Near** move the focus, with the distance
  the lens reports.
- **Touch focus**, behind a switch that is off after every load: only while
  it is on does a tap on the picture set the focus point.
- `python3 -m lumixremote.mediaprobe`, a read-only test of listing,
  download, events and state on a real camera, and
  `python3 -m lumixremote.appprobe` for live view, recording and settings.

## [3.3.4] - 2026-11-19

### Changed
- Updated dependencies:
  - fastapi from 0.162.0 to 0.162.5
  - annotated-doc from 0.0.5 to 0.0.6

### Security
- Security updates of the distribution packages, picked up by rebuilding the image:
  - `libssl3` 3.5.9-r1 (CVE-2026-107496, CVE-2026-88822, CVE-2026-88823, CVE-2026-95691, CVE-2026-95692)

## [3.3.3] - 2026-11-14

### Fixed
- **The fps reading shows the current frame rate.** It was the average since
  the receiver started, so every pause without frames (a camera dropout, a
  mode change) pulled it down and it crept back up by 0.1 every half minute.
  It is now measured over the last three seconds.

## [3.3.2] - 2026-11-14

### Fixed
- **The top bar no longer starts a row indented.** Between about 760 and
  960px wide the readings and buttons wrapped into a second row that began
  up to 230px from the left edge. They move to the right only where the
  whole bar fits on one line; narrower, every row starts at the left (#64).

### Changed
- The wordmark ends with the red full-stop, as in the other apps; the
  readings and the REC label use the design's text styles (REC is a little
  larger), and the full-screen icon has the design's 1.5px stroke (#65).
- The fonts include Latin Extended, so names with Polish, Turkish or other
  Latin letters keep the interface's typeface (#65).

## [3.3.1] - 2026-11-13

### Fixed
- **A recording is no longer started by itself after a long outage.** The
  automatic restart is armed only if the camera was silent for less than ten
  minutes. A camera that was switched off during a recording and on again
  hours later stays idle. A recording that the camera reported as stopped
  while it answered (for example stopped in the LUMIX app) is not started
  again either.
- **One unreadable reply no longer costs the session.** A broken or
  non-200 reply to the state poll is tolerated up to three times in a row;
  before, one such reply dropped the session, and the re-registration ended a
  running recording.
- **Many open live views no longer block the buttons.** Frames are handed to
  the viewers by the server's event loop instead of one worker thread per
  viewer, so with 40 or more browsers open the stop button and the page still
  answer.
- **A broken live-view receiver is reported.** An occupied UDP port or a
  socket that stops is logged (`udp_bind_failed`, `udp_receiver_failed`),
  shown as `stream_error` in `/api/status`, retried at the next stream start,
  and the container's health check (now `/api/health`) turns unhealthy.
- **The camera's identifier stays out of errors.** Error messages (shown in
  the interface and written to the log) no longer contain the registration
  values (the camera's UDN and the device name); `probe` no longer prints the
  session ID.
- **Invalid settings stop the start with `config_invalid`** instead of a
  traceback: a `config.toml` that is not valid TOML, a section that is not a
  table, and values of the wrong type.
- **A home-screen app picks up an update.** The page and `/static` files are
  sent with `Cache-Control: no-cache` (revalidated with their ETag).

### Docs
- The 3.3.0 entry "A recording you stop on purpose stays stopped" is
  imprecise: registering alone does not arm the restart. It is armed by a
  recording that was running when the session was lost, or one that is seen
  running at the first state poll after a registration, and then applies
  only within 90 seconds of that registration.
- `unraid/README-UNRAID.md` describes installing the template by copying it to
  `/boot/config/plugins/dockerMan/templates-user/` (Unraid no longer has
  template repositories), lists `LUMIX_ALLOWED_HOSTS`, warns that a missing
  `br0` makes Unraid show the network as "none", and no longer shows an old
  start line. The template category is now a valid one.

### Tests
- Tests for the controller loop, the live view, `Controller.stop()`,
  `set_iso`, the settings and the health route.

## [3.3.0] - 2026-11-10

### Added
- **`/api/status` answers `HEAD` and reports the version.** Scripts and
  monitoring can tell which release is running.

### Fixed
- **A recording you stop on purpose stays stopped.** The automatic restart
  now applies only to a recording that was running when the connection was
  lost or when the app registered with the camera (for example after a
  restart of the container), and only for that registration. A recording
  started later, or one stopped on the camera, is no longer started again
  within 90 seconds of a registration. A stop in the app can no longer be
  undone by a status reply that was already on its way.
- **The restart after a second connection loss waits long enough.** The
  timing of the previous registration no longer carries over, so the restart
  waits for the camera's own drop into playback as intended.
- **A timeout is no longer reported as "Mode change refused".** The message
  names the camera's reply only when the camera actually answered.
- **Stop works while the camera records outside record mode.** The button
  stays enabled and the overlay says the recording continues.
- **The live view accepts frames only from the camera.** While the camera
  name can't be resolved, all frames are dropped (before, every sender on
  the network was accepted), and the name is resolved again at each new
  registration.
- **`allowed_hosts` in `config.toml` may be a single name,** and entries
  with a port (`cam.example.com:8443`) match like the host name does.
  Anything else stops the start with `config_invalid`.
- The "Connection lost" text says that the app retries with growing gaps.

### Docs
- The README tag table uses `X.Y.Z` examples; the `3.2.0` changelog heading
  links to its comparison.

## [3.2.0] - 2026-11-09

### Added
- **Full screen for the live view.** The button in the corner of the
  picture, the V key or a double-click or double-tap switch it on and off;
  Esc leaves it. The bar disappears, the red frame and REC stay. The iPhone
  allows real full screen only for videos, so there the bar is hidden.
- **Home screen.** Added to the home screen, the page opens as an app
  without the browser's bars, with the PanaControl icon.
- **The screen stays on in full screen.** Over plain HTTP the browser
  offers no Wake Lock, so a short, silent, muted video plays while full
  screen is on; over HTTPS the Wake Lock is used.

## [3.1.2] - 2026-11-09

### Changed
- Updated dependencies:
  - linuxserver/baseimage-alpine from `d07ad0e` to `7315b19`

## [3.1.1] - 2026-11-03

### Security
- Security updates of the distribution packages, picked up by rebuilding the image:
  - `libexpat` 2.10.0-r0 (CVE-2026-117610, CVE-2026-118370)

## [3.1.0] - 2026-11-01

### Added
- **A recording cut short by a camera outage is started again.** The
  camera at times stops answering for a minute or two and then refuses the
  old session; registering again is the only way back, and it ends the
  running recording. If a recording ends within 90 seconds after such a
  registration, the app waits for the camera's own switch into playback,
  switches it back to record mode and starts the recording again (up to
  three tries). The footage continues in a new file; the log says
  `recording_resumed`. A recording stopped in the app, or one that ends
  later (stopped on the camera, card full, battery), stays stopped.

### Changed
- Updated dependencies:
  - fastapi from 0.161.0 to 0.162.0
  - linuxserver/baseimage-alpine from `52106d1` to `d07ad0e`

## [3.0.4] - 2026-10-28

### Security
- Security updates of the distribution packages, picked up by rebuilding the image:
  - `python3` 3.14.10-r1

## [3.0.3] - 2026-10-27

### Security
- Security updates of the distribution packages, picked up by rebuilding the image:
  - `python3` 3.14.10-r0 (CVE-2026-114583, CVE-2026-115557, CVE-2026-12345)

## [3.0.2] - 2026-10-26

### Changed
- Updated dependencies:
  - fastapi from 0.143.2 to 0.161.0
  - linuxserver/baseimage-alpine from `b661ece` to `52106d1`
  - httpx2 from 2.15.1 to 2.16.0

### Security
- Security updates of the distribution packages, picked up by rebuilding the image:
  - `curl` 8.23.0-r0 (CVE-2026-92392)
  - `libcurl` 8.23.0-r0 (CVE-2026-92392)

## [3.0.1] - 2026-10-22

### Security
- Security updates of the distribution packages, picked up by rebuilding the image:
  - `musl` 1.2.6-r3 (CVE-2026-107891)

## [3.0.0] - 2026-10-20

**Needs action when upgrading** if you open the interface under a host name
other than an IP address, a single word (`tower`) or a `.local`, `.lan`,
`.home.arpa` or `.internal` name: add it to `LUMIX_ALLOWED_HOSTS`.

### Security
- **The interface only answers to host names a web site can't take over.**
  A page whose own name was made to point at the app (DNS rebinding) counted
  as the interface itself: it passed the cross-site check, could read the
  status and the live view and start or stop a recording. Other names now
  get `403`; `LUMIX_ALLOWED_HOSTS` (or `allowed_hosts` in `config.toml`)
  adds names, e.g. for a reverse proxy.
- **The live view only takes frames from the camera's address.** Anyone on
  the network could send a JPEG to the stream port and have it shown as the
  live view, with a made-up aperture.

### Fixed
- The list of stream gaps keeps the last 100; it grew for as long as the app
  ran.

### Docs
- PanaControl is public: the image needs no `docker login`, the Unraid
  template is in Community Applications and updates itself through its
  `TemplateURL`, and the icon comes from there instead of a manual copy.

## [2.1.0] - 2026-10-19

### Changed
- **The log is JSON:** one object per line with `ts` (local time with its
  offset, per `TZ`), `level`, a short `event` name and its details as
  fields, instead of plain text. The first line is `starting` with the
  version and the settings that matter (camera address, device name,
  ports). uvicorn's own lines come out the same way. The camera's own
  name is no longer logged, only model and firmware.
- A bad setting (no camera address, a port that isn't a number) is logged
  as `config_invalid` with the reason.
- The base image moved to the newest `baseimage-alpine:3.24` build, and
  `fastapi` to 0.143.2.

### Security
- Every response says `nosniff` and can't be framed by other pages; API
  replies are never cached. The generated API pages (`/docs`,
  `/openapi.json`) are gone; the routes are listed in the README.

### Fixed
- The diagnostic run (`lumixremote.probe`) releases the camera's session
  however it ends. Stopped with Ctrl+C during the measurement, it used to
  leave the camera locked until it was switched off and on.

### Changed
- `docker-compose.yml` uses the published image and names the container
  `panacontrol`, as the docs do. The service keeps its name, so an
  existing setup replaces its container.

### Docs
- The Unraid guide moved to `unraid/README-UNRAID.md`. `SECURITY.md` no
  longer claims a read-only root file system, which 2.0.0 dropped.

## [2.0.1] - 2026-10-18

### Security
- Commands (autofocus, start and stop recording, ISO) that a browser sends
  from another web site are refused. The app has no login, so any page open
  in the same browser could start or stop a recording. Scripts such as
  `curl` are not affected.

### Fixed
- The app's memory no longer grows while the live view runs: it kept the
  size of every frame received, about 30 a second.
- An unreadable reply from the camera or another unexpected error no longer
  ends the connection keeper; before, the app stayed up but never
  reconnected.
- A broken request body for the ISO setting is answered with 400 instead of
  500, and a port setting that isn't a number stops the start with a clear
  message.

## [2.0.0] - 2026-10-17

**Needs action when upgrading:** remove `--read-only`,
`--cap-drop ALL`, `--cap-add SETUID` and `--cap-add SETGID` from the Extra
Parameters (compose: `read_only`, `cap_drop`, `cap_add`), or the container
doesn't start. See "Upgrading from 1.x" in the README.

### Changed
- **Built on linuxserver.io's `baseimage-alpine`** instead of
  `python:3.14-alpine` with its own entrypoint. s6-overlay starts the app as
  `abc` with `PUID`/`PGID`; `UMASK` and docker mods work as in other
  linuxserver.io images. The log starts with the TomJoad Images banner.
- A missing `LUMIX_CAMERA_IP`, a non-numeric `PUID`/`PGID` or the ID `0`
  stop the container at start with an `ERROR:` line.
- s6 gives the app 20 seconds after `docker stop` to send `stopstream`
  before it would kill it.
- The Unraid template uses `br0` with a fixed IP instead of `host`, and the
  docs recommend an own address on the LAN.
- The web interface follows the Tom Joad Media design: Anton and Archivo,
  served by the app itself, square panels on ink, status as words.
- Interface, log lines, error messages and documentation are in English.
- Images are built for `linux/amd64` only; `arm64` is no longer built.
- No keyboard shortcut stops a recording any more: only a click or tap on
  STOP does. Space still starts a recording, F still focuses.

### Added
- `UMASK` setting.
- The app logs `shutting down` when it ends, so an ordered stop shows in
  the log.

## [1.0.1] - 2026-10-12

### Changed
- The image is based on `python:3.14-alpine` (was `python:3.12-alpine`),
  pinned by digest. CI checks the code on Python 3.14 as well.

## [1.0.0] - 2026-10-03

First versioned release. Existing containers keep working; on Unraid, add
the new settings and Extra Parameters from the template (see the Unraid
guide, `docs/unraid.md`).

### Changed
- The image is based on `python:3.12-alpine` (was `python:3.11-slim`),
  pinned by digest.
- **`PUID` and `PGID`** set the user and group the app runs as (Unraid:
  `99`/`100`). The container starts as root only to switch to them; `0` is
  refused. Before, the app ran as a fixed user with UID 10001.
- **`TZ`** sets the time zone of the log, and every log line now starts with
  date and time. The first line names the version
  (`PanaControl 1.0.0 startet`).
- The compose file and the Unraid template run the container hardened:
  read-only root file system, all capabilities dropped but `SETUID` and
  `SETGID`, `no-new-privileges`. Compose also rotates the container log.
- Images are built and published only for version tags (`v1.0.0`), no longer
  for every push to `main`. Tags: `1.0.0`, `1.0`, `latest`, `sha-...`.
- Dependencies are pinned (`requirements.txt`), Dependabot proposes updates.

### Added
- Every push and pull request runs an import check, `pip-audit`, shellcheck,
  a template check, an image smoke test (settings check, `PUID`/`PGID`, `TZ`,
  web interface, orderly shutdown) and a secret scan.
- Images come with provenance and an SBOM and are scanned with Trivy.
- `SECURITY.md`, `LICENSE` (MIT), issue templates.

## Before 1.0.0

Unversioned development: protocol layer, live view, autofocus, recording,
ISO, the container and the Unraid template.

[3.10.3]: https://github.com/Tom-Joad/PanaControl/compare/v3.10.2...v3.10.3
[3.10.2]: https://github.com/Tom-Joad/PanaControl/compare/v3.10.1...v3.10.2
[3.10.1]: https://github.com/Tom-Joad/PanaControl/compare/v3.10.0...v3.10.1
[3.10.0]: https://github.com/Tom-Joad/PanaControl/compare/v3.9.6...v3.10.0
[3.9.6]: https://github.com/Tom-Joad/PanaControl/compare/v3.9.5...v3.9.6
[3.9.5]: https://github.com/Tom-Joad/PanaControl/compare/v3.9.4...v3.9.5
[3.9.4]: https://github.com/Tom-Joad/PanaControl/compare/v3.9.3...v3.9.4
[3.9.3]: https://github.com/Tom-Joad/PanaControl/compare/v3.9.2...v3.9.3
[3.9.2]: https://github.com/Tom-Joad/PanaControl/compare/v3.9.1...v3.9.2
[3.9.1]: https://github.com/Tom-Joad/PanaControl/compare/v3.9.0...v3.9.1
[3.9.0]: https://github.com/Tom-Joad/PanaControl/compare/v3.8.3...v3.9.0
[3.8.3]: https://github.com/Tom-Joad/PanaControl/compare/v3.8.2...v3.8.3
[3.8.2]: https://github.com/Tom-Joad/PanaControl/compare/v3.8.1...v3.8.2
[3.8.1]: https://github.com/Tom-Joad/PanaControl/compare/v3.8.0...v3.8.1
[3.8.0]: https://github.com/Tom-Joad/PanaControl/compare/v3.7.4...v3.8.0
[3.7.4]: https://github.com/Tom-Joad/PanaControl/compare/v3.7.3...v3.7.4
[3.7.3]: https://github.com/Tom-Joad/PanaControl/compare/v3.7.2...v3.7.3
[3.7.2]: https://github.com/Tom-Joad/PanaControl/compare/v3.7.1...v3.7.2
[3.7.1]: https://github.com/Tom-Joad/PanaControl/compare/v3.7.0...v3.7.1
[3.7.0]: https://github.com/Tom-Joad/PanaControl/compare/v3.6.1...v3.7.0
[3.6.1]: https://github.com/Tom-Joad/PanaControl/compare/v3.6.0...v3.6.1
[3.6.0]: https://github.com/Tom-Joad/PanaControl/compare/v3.5.0...v3.6.0
[3.5.0]: https://github.com/Tom-Joad/PanaControl/compare/v3.4.0...v3.5.0
[3.4.0]: https://github.com/Tom-Joad/PanaControl/compare/v3.3.4...v3.4.0
[3.3.4]: https://github.com/Tom-Joad/PanaControl/compare/v3.3.3...v3.3.4
[3.3.3]: https://github.com/Tom-Joad/PanaControl/compare/v3.3.2...v3.3.3
[3.3.2]: https://github.com/Tom-Joad/PanaControl/compare/v3.3.1...v3.3.2
[3.3.1]: https://github.com/Tom-Joad/PanaControl/compare/v3.3.0...v3.3.1
[3.3.0]: https://github.com/Tom-Joad/PanaControl/compare/v3.2.0...v3.3.0
[3.2.0]: https://github.com/Tom-Joad/PanaControl/compare/v3.1.2...v3.2.0
[3.1.2]: https://github.com/Tom-Joad/PanaControl/compare/v3.1.1...v3.1.2
[3.1.1]: https://github.com/Tom-Joad/PanaControl/compare/v3.1.0...v3.1.1
[3.1.0]: https://github.com/Tom-Joad/PanaControl/compare/v3.0.4...v3.1.0
[3.0.4]: https://github.com/Tom-Joad/PanaControl/compare/v3.0.3...v3.0.4
[3.0.3]: https://github.com/Tom-Joad/PanaControl/compare/v3.0.2...v3.0.3
[3.0.2]: https://github.com/Tom-Joad/PanaControl/compare/v3.0.1...v3.0.2
[3.0.1]: https://github.com/Tom-Joad/PanaControl/compare/v3.0.0...v3.0.1
[3.0.0]: https://github.com/Tom-Joad/PanaControl/compare/v2.1.0...v3.0.0
[2.1.0]: https://github.com/Tom-Joad/PanaControl/compare/v2.0.1...v2.1.0
[2.0.1]: https://github.com/Tom-Joad/PanaControl/releases/tag/v2.0.1

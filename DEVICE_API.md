# Device API

> **Implementing this contract is free.** You may write a client for it, in any
> language and under any licence, open or proprietary. The GPL-3.0 of this
> repository covers its code and documents, not the protocol they describe.

A Wignet device makes two HTTP requests, then sleeps: it fetches its image,
then asks `/schedule` when to come back. Everything else (what is shown, when,
in which colours) is decided by the platform. No API key, login or
authentication header is involved.

## Addresses

| Purpose | Host / URL |
| --- | --- |
| Device image and schedule requests | `api.wignet.app` |
| Owner page, shown in the welcome QR code | `https://app.wignet.app/w/<id>` |
| Owner REST / OpenAPI / MCP, for AI agents | `https://app.wignet.app/api/owner/<id>/…` |

Use the ASCII hostname, without `www`. Devices only call `api.wignet.app`;
they never call the owner host. Both HTTP (80) and HTTPS (443) are served on
it, with no redirect between them.

## The poll

```text
GET http://api.wignet.app/pic/4displayB5.bmp?mac=<device-mac>&w=800&h=480
GET http://api.wignet.app/schedule?mac=<device-mac>&w=800&h=480
```

- `mac` is the device's hardware MAC, URL-encoded. It is the device's
  identity: keep it stable across firmware updates, or the device becomes a
  new one.
- `w` and `h` are the panel buffer's dimensions in its intended orientation.
  The response is a **1-bit BMP**; `.xbm` is also served. Request dimensions
  select and resize the returned image; they do not change the device's
  stored resolution.
- On image `200`, decode and display the image and keep its `ETag`. Send it
  back as `If-None-Match` while the cache is valid. A `304` has no body: keep
  the displayed image, skip the redraw, and still fetch the schedule.
- On a cold boot, do not trust uninitialised RTC or cache state.
- `/schedule` returns JSON with a positive `nextRefreshSec`, in **seconds**.
  Sleep for that long. On a network error or an invalid answer, fall back to a
  logged default interval; do not hard-code your own cadence otherwise.
- On any failure, keep the previous image. Never treat an HTML error page or a
  redirect as image bytes.

Publishing to a device does not wake it: what an agent publishes is shown at
the device's next poll. A device on external power polls every 10 s by
default (the owner's setting); a device on battery polls less often, and also
wakes for display events and alarms.

### Current clients and transport

`esp32/src/config.cpp`:

```cpp
const char *WIGNET_HOST = "api.wignet.app";
const int WIGNET_PORT = 80;
const char *WIGNET_IMAGE_PATH = "/pic/4displayB5.bmp";
const char *WIGNET_SCHEDULE_PATH = "/schedule";
```

`esp32/src/main.cpp` uses `WiFiClient` and builds `http://` URLs in both
`fetchWignetImage()` and `fetchSchedule()`; the Pi client
`raspberry/wignet_client.py` does the same. Setting port 443 alone does not
make them speak HTTPS.

An HTTPS client must use TLS for both requests, verify the server certificate
against a maintained CA bundle (do not pin the leaf certificate: it renews
automatically), and be checked on each board for clock setup, memory,
timeouts and sleep/wake.

## What a device declares on `/schedule`

These parameters go on **`/schedule` only**, never on the image request.
Unknown tokens are ignored; a malformed or newer declaration is logged and
ignored without making `/schedule` fail.

- **Capabilities, `caps=v1:<token>,<token>…`.** They say what the firmware
  can do; the server sends the matching fields. [HARDWARE.md](HARDWARE.md)
  lists every token and when to declare it.
- **Firmware version, `fw=<commit>`** (or `<commit>-dirty.<hash>` for a build
  with uncommitted changes), stamped by `esp32/firmware_version.py`. The Pi
  HDMI client sends the same value from a `VERSION` file written at install
  time by `raspberry-tv/tv_version.py`. The server shows the owner whether the
  firmware is up to date. An absent value clears the stored one.
- **Hardware, `hw=<build target>`**: the PlatformIO environment, e.g.
  `waveshare_photopainter_73e6`.
- **Power** (with `power_report1`): `pwr=ext` (external power) or `pwr=bat`,
  and when known `bat=<0-100>`, `mv=<battery millivolts>`, `chg=1|0`. A device
  on `ext` gets the owner's powered cadence. A device that never sleeps (the
  LCD boards) also declares `stays_awake1` and keeps the powered cadence on
  battery; its `pwr=` then only informs the owner. An absent `pwr` clears the
  previous report; an invalid value is ignored. See [docs/power.md](docs/power.md).
  `slp=1` (with `pwr=bat`): nobody watches the screen (the Wignet TV with its
  TV in standby). The answer's `nextRefreshSec` then skips slide changes and
  the end of a push, and keeps the battery interval and the next event's
  display window.
- **Wi-Fi, `wifi=<URL-encoded JSON>`**, sent by every build: the network in
  use, its signal and the known networks' names, never passwords
  (`{"cur", "rssi", "known"}`). The answer may carry `wifiForget` (`[names]`):
  forget those networks, never the one in use. See [docs/wifi.md](docs/wifi.md).

## What the server answers, by capability

- **Colour e-paper (`spectra6`).** The server renders colour for the device
  and serves WGN6 to an image request that accepts it
  ([docs/wgn6.md](docs/wgn6.md)). Dropping the token switches back to black
  and white.
- **Alarms and sounds (`wake_alarm`, `audio_out`, `sound_list1`,
  `tune_mml1`).** `/schedule` carries an `alarm` object and, with
  `sound_list1`, `soundsRevision` and `sounds`: the next sounds soonest first,
  at most 16 and at most 8 days ahead, each `{occurrenceId, eventId, epoch,
  pushed, sound, volume, fadeInSec, maxDurationSec[, tuneId]}`. A pushed sound
  comes first with `pushed: true` and `epoch` = `serverEpoch`. With
  `tune_mml1` it also carries `tunes`, `{tuneId: MML text}`, each tune sent
  once ([docs/mml.md](docs/mml.md)).
- **Welcome drawn by the device (`welcome_local1`, colour LCDs).** While the
  page is Welcome, `/schedule` carries `welcome`, `{"address", "qrSize",
  "qr"}` (else null), `qr` being the code's `qrSize`² modules as hex, row by
  row, most significant bit first, 1 dark. The device draws Welcome itself and
  does not fetch the image meanwhile ([docs/lcd_2.md](docs/lcd_2.md)).
- **Scenes (`scene1`, only on a screen that redraws in under a second).**
  The device adds its buttons as `&in=a,b` (never the power button). With a
  speaker that plays MML it adds `scene_sound1`, with an accelerometer
  `motion1`, with a speaker `scene_tone1` (a continuous tone), with a power
  button `pwr_short1` (a short press reaches the scene). `/schedule` then
  carries `scene` (`{id, url, etag, slide}` or null), `sceneEvents`
  (`[{seq, name}]`, acknowledged with `&sev=<last seq>`) and `utcOffsetSec`.
  The bundle is `GET /scene/<id>.json` and `GET /scene/<id>/<asset>.bin`
  (`&z=1` asks for a zlib stream); `report` values go to `POST /input`, all
  with `?mac=`. See [docs/scenes.md](docs/scenes.md). With a speaker,
  `scene_volume1`: the manifest may bind the sounds' volume (`"sound":
  {"bind": {"volume": …}}`), mark a sound `"loop": true`, and use the
  `silence` action.
- **Paced scenes (`scene_paced1`, e-paper).** The same `in=`, `sev=`,
  `scene` and `sceneEvents`, and the same `/input`. The manifest has
  `"paced": 1`, a `format` (`bmp1` or `wgn6`) and `pages` (`{page, file,
  bytes, sha256}`), each `GET /scene/<id>/page<n>.bin?mac=`, the bytes
  `/pic` would serve; page 1 is `/pic`. An optional `rd=<ms>` declares the
  board's own full-redraw time; without it the server uses its table. An
  optional `pf=<bytes>` declares the room for a scene's pages in flash: free
  LittleFS plus the pages held in `/paced/` (whole 4 KB blocks), less the
  16 KB the player leaves free. The board keeps every page, page 1 too, and
  the server refuses a scene whose pages exceed it; without it the server
  uses its table (`paced_player.cpp` `pageFlash`, firmware after 6d074ae). When
  a pushed scene ends itself (`end`, a hold), the board posts `"ended":
  true` on `/input` (`events` may be empty): the server ends the push and
  answers `"push_ended": true`, and `/pic` serves the slides again. See
  the platform's `docs/scenes_paced.md` for the rules the board keeps.
- **Events' scenes (`scene_event1`, paced player).** In an event's display
  window `scene` carries `"event": {"id", "at", "until"}` (epochs): the board
  fires `event:start` at `at` and `event:end` at `until`, then stops the
  scene; it plays on battery too, from the window's opening. Every `sounds`
  entry (and `alarm`) whose event shows a scene the board plays carries
  `"scene": {"id", "url", "etag", "until"}`. The board keeps that bundle in
  flash ahead of its time (`/pacedev/<id>.json` and its pages in `/paced/`,
  which `pf=` then leaves out) and, at the entry's time, plays it from flash
  instead of ringing; the sound rings only when the bundle is missing or
  does not load. Without `until` (an older server) the window is the
  sound's: `epoch + fadeInSec + maxDurationSec`. An event's scene that ends
  posts nothing (it is not a push); the board fetches `/pic` again whole.
  `paced_player.cpp` `playEvent`, `keepEvents`; `alarm_clock_hal.cpp`
  `setScenePlayer`.

## RGB / HDMI readers

A full-colour reader (an HDMI TV first) declares itself; nothing is set up on
the server:

```text
GET https://api.wignet.app/schedule?mac=<device-mac>&w=1920&h=1080&caps=v1:rgb,screen_size1,power_report1&pwr=ext&hw=raspberry_pi_hdmi
GET https://api.wignet.app/pic/4displayB5.png?mac=<device-mac>&w=1920&h=1080
```

- `rgb` gives the device the RGB profile; `screen_size1` makes this poll's
  `w`/`h` its buffer size. With `screen_size1`, `screen_corner1` makes `cr=`
  the radius of the panel's corners in those pixels (`&cr=60` on the AMOLED
  1.8"; half the short side for a round screen).
- The PNG is an opaque full sRGB page. `ETag`/`304`, the failure rule and the
  cadence mean the same as for BMP.
- The PNG route answers `406` until the profile is `rgb`. The first page after
  a declaration may still be the previous rendering, scaled; the colour one
  follows at the next poll.
- A reader with speakers adds `wake_alarm,audio_out,sound_list1,tune_mml1`
  and rings the `sounds` list (`raspberry-tv/sound_player.py`).

During an event, image responses (`200` and `304`) carry
`X-Wignet-Event-Occurrence` (an opaque per-occurrence token),
`X-Wignet-Event-Wake-After` (seconds until the event's time) and
`X-Wignet-Event-Window-Remaining` (seconds until the display window ends).
An event is a planned display event, or a push for a while (since
2026-12-10): for a push, `Wake-After` is `0` and the window is what remains of
its duration. They are absent for slides, pushes that replace the slides and
the Welcome page. The HDMI client uses
them to wake the TV over CEC at the event time with the image already
prepared, and to return it to standby 90 s after the window if it found it in
standby. A publication that replaces the slides, or a slide change, is not an
event and does not wake a TV in standby. See [docs/hdmi_tv.md](docs/hdmi_tv.md).

### Video (`video1`)

An RGB reader that declares `video1` may be sent a video. `/pic` then answers
a still page with, on a 200 and on a 304:

- `X-Wignet-Video-Url`: an `http`, `https` or `rtsp` address;
- `X-Wignet-Video-Format`: `mp4`, `hls` or `rtsp`.

The reader plays that stream (H.264 up to 1080p30, AAC sound) over the page,
in a loop, while the headers come, and stops at the first answer without
them. If it cannot play it, the page stays. It must not log the address: it
may hold a password or a token.

## Testing a client

Use a device of your own. Before a release, check on the hardware:

1. One complete image download at the right resolution.
2. An unchanged image answered `304`: no redraw, but a schedule request.
3. A valid `nextRefreshSec`, a real sleep, a wake, and polling again.
4. Cold boot, and a failed request that keeps the previous image.
5. The same identity (and so the same owner page) before and after a reflash.

A route-only check needs no device (the expected answer is **400**,
`missing mac`):

```sh
curl -i http://api.wignet.app/pic/4displayB5.bmp
curl -i http://api.wignet.app/schedule
```

Do not call the API with a made-up MAC: the server registers unknown devices.

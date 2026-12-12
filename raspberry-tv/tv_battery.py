"""The Wignet TV on a battery: a Waveshare UPS HAT (C) under the Pi Zero.

The HAT's cell powers the Pi whenever its USB input is dead.  Wired to the
TV's USB port, that input lives only while the TV is on: TV on, the Pi runs
and charges; TV in standby, it runs on the cell.

- **Sensing.**  The HAT's INA219 (I2C 0x43) measures the cell's voltage and
  current: positive while it charges, negative while it feeds the Pi.  A cell
  feeding the Pi means no USB power: `pwr=bat`.  If the INA219 stops
  answering, the TV's CEC power state stands in for it (on: the USB port is
  live).  Without the HAT the client reports `pwr=ext` as before, unless
  `WIGNET_UPS=cec` (or `on`) says a HAT is there whose INA219 cannot be
  reached (its SDA/SCL pogo pins not touching): CEC alone then tells USB from
  battery, with no level.  CEC goes silent while HDMI is off, so asleep the
  client lights HDMI for a moment every CEC_PEEK seconds to ask the TV
  (Screen.peek): a TV switched on is seen within about a minute.
- **Reporting.**  `pwr=`, `bat=` (a rough LiPo curve), `mv=` and `chg=` go on
  every /schedule.  The server then answers the owner's battery cadence
  rather than the 10 s powered one (docs/power.md), and keeps the history.
- **Low power.**  A Pi Zero has no deep sleep, and this HAT cannot switch it
  off and on again at a set time (no RTC).  On battery, with the TV off and
  nothing to show, the client turns HDMI off (DPMS through fb0's `blank`),
  slows the CPU (`powersave` governor), lets the Wi-Fi radio doze and turns
  the ACT LED off.  Asleep, its polls say `slp=1`: the server's cadence then
  follows the owner's battery interval and the next event alone, not the
  slides, and the client draws nothing until an event or the TV wakes it.
  Any wake of the TV (an event, a sound) undoes all of it first.  Awake,
  Wi-Fi power saving is off: it delays packets, which a video stream shows.
- **Critical level.**  Below `CRITICAL_MV` on battery, /data is synced and
  remounted read-only, so the cut that follows cannot damage it.  USB power
  coming back remounts it read-write.  The HAT's own protection then ends the
  run; restored USB power boots the Pi again.
"""
from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

LOG = logging.getLogger("wignet_tv.battery")

I2C_BUS = "/dev/i2c-1"
I2C_SLAVE = 0x0703          # linux/i2c-dev.h
ADDRESS = 0x43              # the UPS HAT (C)'s INA219, A0/A1 as shipped
REG_CONFIG, REG_SHUNT, REG_BUS = 0x00, 0x01, 0x02
# 32 V bus range, ±320 mV shunt range, 12-bit readings averaged over 32
# samples, both measured continuously: what Waveshare's own example sets.
CONFIG = 0x3EEF
SHUNT_MA_PER_LSB = 0.1      # 10 µV per LSB across the HAT's 0.1 Ω shunt

DISCHARGE_MA = 60   # a cell giving more than this feeds the Pi: no USB power
CHARGE_MA = 20      # a cell taking more than this is charging
CONFIRM = 2         # readings in a row before the power source is said to change
CRITICAL_MV = 3450  # under load; the HAT's protection cuts lower
TICK = 5            # seconds between two readings
CEC_EVERY = 60      # seconds between two CEC power queries on battery
CEC_SENSE = 10      # seconds between two CEC queries when CEC is the only sense
CEC_PEEK = 60       # the same with HDMI off: each query lights HDMI for it
PEEK_TIMEOUT = 5    # CEC answered 0.9 to 1.6 s after HDMI came back (2026-12-12)
PEEK_RETRY = 0.2    # seconds between two queries while CEC is still silent
AWAKE_GRACE = 30    # HDMI stays on this long after what woke it ends

# A single-cell LiPo, millivolts to percent: the same rough curve as the
# ESP32 boards (power_hal.cpp).  Only a level for the owner: the server keeps
# the millivolts for the drain.
CURVE = ((4150, 100), (4050, 90), (3970, 80), (3900, 70), (3840, 60), (3790, 50),
         (3750, 40), (3720, 30), (3690, 20), (3610, 10), (3400, 0))


def percent_for(mv):
    if mv >= CURVE[0][0]:
        return 100
    for (high_mv, high_pct), (low_mv, low_pct) in zip(CURVE, CURVE[1:]):
        if mv >= low_mv:
            return low_pct + (mv - low_mv) * (high_pct - low_pct) // (high_mv - low_mv)
    return 0


class I2CDevice:
    """One I2C device through i2c-dev; no smbus package needed."""

    def __init__(self, bus=I2C_BUS, address=ADDRESS):
        import fcntl
        self.fd = os.open(bus, os.O_RDWR)
        try:
            fcntl.ioctl(self.fd, I2C_SLAVE, address)
        except OSError:
            os.close(self.fd)
            raise

    def read_register(self, register):
        os.write(self.fd, bytes((register,)))
        data = os.read(self.fd, 2)
        if len(data) != 2:
            raise OSError("short I2C read")
        return int.from_bytes(data, "big")

    def write_register(self, register, value):
        os.write(self.fd, bytes((register, value >> 8, value & 0xff)))


@dataclass(frozen=True)
class Reading:
    mv: int
    ma: float


class INA219:
    def __init__(self, device):
        self.device = device

    def configure(self):
        """Set the ranges; False when what answers at the address is not it."""
        self.device.write_register(REG_CONFIG, CONFIG)
        return self.device.read_register(REG_CONFIG) == CONFIG

    def read(self):
        shunt = self.device.read_register(REG_SHUNT)
        if shunt >= 0x8000:
            shunt -= 0x10000
        bus = self.device.read_register(REG_BUS)
        return Reading(mv=(bus >> 3) * 4, ma=shunt * SHUNT_MA_PER_LSB)


@dataclass(frozen=True)
class Report:
    external: bool
    source: str                 # "ups" or "cec"
    mv: int | None = None
    charging: bool | None = None

    @property
    def percent(self):
        return None if self.mv is None else percent_for(self.mv)

    @property
    def critical(self):
        return not self.external and self.mv is not None and self.mv <= CRITICAL_MV

    def query(self):
        """The /schedule fields (backoffice/power.py parse_report)."""
        fields = {"pwr": "ext" if self.external else "bat"}
        if self.mv is not None:
            fields.update(bat=self.percent, mv=self.mv)
        if self.charging is not None:
            fields["chg"] = "1" if self.charging else "0"
        return fields


class Battery:
    """Where the power comes from, from the INA219, else from CEC."""

    def __init__(self, ina, cec, confirm=CONFIRM, clock=time.monotonic):
        self.ina = ina          # None: CEC is the only sense
        self.cec = cec
        self.confirm = confirm
        self.clock = clock
        self.external = None    # the first reading decides at once
        self.streak = 0
        self.failing = False
        self.cec_at = None
        self.peek = None        # with HDMI off: Screen.peek, which lights it for a query

    def sample(self):
        if self.ina is None:
            return self._from_cec()
        try:
            reading = self.ina.read()
        except OSError as exc:
            if not self.failing:
                LOG.warning("UPS HAT unreadable (%s); asking the TV over CEC", exc)
                self.failing = True
            return self._from_cec()
        if self.failing:
            LOG.info("UPS HAT readable again")
            self.failing = False
        external = reading.ma > -DISCHARGE_MA
        if self.external is None or external == self.external:
            self.external = external
            self.streak = 0
        else:
            self.streak += 1
            if self.streak >= self.confirm:
                self.external, self.streak = external, 0
        return Report(self.external, "ups", mv=reading.mv, charging=reading.ma > CHARGE_MA)

    def _from_cec(self):
        # TV on: its USB port is live.  No confirmation needed: CEC is already
        # a settled state, not a noisy current.  Asked every CEC_SENSE seconds
        # at most; in between, None keeps the last report.
        now = self.clock()
        every = CEC_SENSE if self.peek is None else CEC_PEEK
        if self.cec_at is not None and now - self.cec_at < every:
            return None
        self.cec_at = now
        state = self.cec.power_status() if self.peek is None else self.peek(self.cec.power_status)
        if state is None:
            return None
        self.external, self.streak = state == "on", 0
        return Report(self.external, "cec")


def open_battery(cec, bus=I2C_BUS, address=ADDRESS):
    """The HAT's Battery, or None when WIGNET_UPS=off or no HAT answers.

    WIGNET_UPS=on or cec says a HAT is there: if its INA219 does not answer,
    CEC alone tells USB from battery."""
    value = os.environ.get("WIGNET_UPS", "auto").strip().lower()
    if value in ("0", "off", "false", "no"):
        return None
    try:
        ina = INA219(I2CDevice(bus, address))
        if not ina.configure():
            LOG.warning("I2C 0x%02x is not an INA219; no battery", address)
            return None
    except OSError as exc:
        if value in ("1", "on", "true", "yes", "cec"):
            LOG.warning("UPS HAT expected but unreadable (%s): CEC tells USB from battery", exc)
            return Battery(None, cec)
        return None
    LOG.info("UPS HAT found (INA219 at 0x%02x)", address)
    return Battery(ina, cec)


def wifi_power_save(on, runner=subprocess.run):
    """The Wi-Fi radio's power saving, on or off.  Best effort (needs root)."""
    command = ["iw", "dev", "wlan0", "set", "power_save", "on" if on else "off"]
    try:
        result = runner(command, check=False, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as exc:
        LOG.warning("Wi-Fi power saving unchanged (%s)", exc)
        return
    if result.returncode:
        LOG.warning("Wi-Fi power saving unchanged (%s)",
                    (result.stderr or result.stdout).strip())


class Screen:
    """HDMI off, a slow CPU, a dozing Wi-Fi radio and the ACT LED off, and
    back.  Best effort.

    On the Pi Zero (vc4), CEC goes silent while HDMI is powered down
    (measured 2026-12-05, blank 1 and 4 alike; sometimes only after a few
    seconds, 2026-12-12).  `peek` lights HDMI for one CEC query: CEC then
    answers within 1 to 2 s, and the TV in standby stays in standby
    (four tries on the test TV, 2026-12-12).  `hdmi=False` never touches it."""

    def __init__(self, blank="/sys/class/graphics/fb0/blank",
                 governor="/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor", hdmi=True,
                 wifi=wifi_power_save, led="/sys/class/leds/ACT", clock=time.monotonic,
                 pause=time.sleep):
        self.wifi = wifi
        self.blank = Path(blank) if hdmi else None
        self.clock = clock
        self.pause = pause
        self.lock = threading.RLock()   # peek and wake never interleave
        self.dark = False
        self.governor = Path(governor)
        self.previous_governor = None
        self.led = Path(led)
        self.previous_trigger = None

    def _write(self, path, value):
        try:
            path.write_text(value)
            return True
        except OSError as exc:
            LOG.warning("cannot write %s to %s (%s)", value.strip(), path, exc)
            return False

    def sleep(self):
        # 4 = FB_BLANK_POWERDOWN: DPMS off, the HDMI output stops.
        with self.lock:
            if self.blank:
                self.dark = self._write(self.blank, "4")
        self.wifi(True)
        self._led_off()
        try:
            current = self.governor.read_text().strip()
        except OSError:
            return
        if current != "powersave" and self._write(self.governor, "powersave"):
            self.previous_governor = current

    def _led_off(self):
        # The trigger file lists them all, the active one in brackets.
        try:
            listed = (self.led / "trigger").read_text().split()
        except OSError:
            return      # no ACT LED here
        active = next((t[1:-1] for t in listed if t.startswith("[")), None)
        if active and active != "none" and self._write(self.led / "trigger", "none"):
            self.previous_trigger = active
        self._write(self.led / "brightness", "0")

    def _led_on(self):
        if self.previous_trigger:
            self._write(self.led / "trigger", self.previous_trigger)
            self.previous_trigger = None

    def _lit(self, query):
        """HDMI on (it was dark), then `query` until CEC answers."""
        self._write(self.blank, "0")
        start = self.clock()
        state = query()
        while state is None and self.clock() - start < PEEK_TIMEOUT:
            self.pause(PEEK_RETRY)
            state = query()
        return state

    def peek(self, query):
        """`query` (the TV's CEC power status) with HDMI lit for it; HDMI goes
        dark again unless the TV is on.  Plain `query()` when HDMI is not dark."""
        with self.lock:
            if not self.dark:
                return query()
            state = self._lit(query)
            if state != "on":
                self._write(self.blank, "4")
            return state

    def wake(self, ready=None):
        """Everything back.  `ready` (a CEC query): when HDMI was dark, wait
        until CEC answers again, so that a CEC command sent next is heard."""
        with self.lock:
            if self.blank:
                if self.dark and ready is not None:
                    self._lit(ready)
                else:
                    self._write(self.blank, "0")
            self.dark = False
        self.wifi(False)
        if self.previous_governor:
            self._write(self.governor, self.previous_governor)
            self.previous_governor = None
        self._led_on()


def data_mount(state_dir):
    """The mount point holding the state, when it is its own partition (/data)."""
    path = Path(state_dir).resolve()
    for candidate in (path, *path.parents):
        if candidate != Path("/") and os.path.ismount(candidate):
            return str(candidate)
    return None


class BatteryMonitor:
    """Reads the battery every TICK seconds, reports it, saves what it can."""

    def __init__(self, battery, screen, power, cec, poll_now, mount=None,
                 clock=time.monotonic, runner=subprocess.run):
        self.battery = battery
        self.screen = screen
        self.power = power
        self.cec = cec
        self.poll_now = poll_now
        self.mount = mount
        self.clock = clock
        self.runner = runner
        self.lock = threading.Lock()
        self.report = None
        self.asleep = False
        self.awake_until = 0.0
        self.tv_checked_at = None
        self.tv_on = False
        self.read_only = False
        self.stop = threading.Event()

    def query(self):
        """This poll's power fields; plain `pwr=ext` before the first reading.
        `slp=1` while asleep: the server's cadence then skips slide changes."""
        with self.lock:
            report, asleep = self.report, self.asleep
        fields = report.query() if report is not None else {"pwr": "ext"}
        if asleep:
            fields["slp"] = "1"
        return fields

    def keep_awake(self, seconds):
        """HDMI on now and for `seconds` more: the TV is being woken."""
        with self.lock:
            self.awake_until = max(self.awake_until, self.clock() + seconds + AWAKE_GRACE)
            wake = self.asleep
            self.asleep = False
        if wake:
            LOG.info("HDMI back on for the TV")
            self.battery.peek = None
            self.screen.wake(ready=self.cec.power_status)    # before the CEC wake
            self.poll_now.set()     # draw what is current: asleep, nothing was

    def tick(self):
        report = self.battery.sample()
        if report is None:
            return
        with self.lock:
            previous = self.report
            self.report = report
        if previous is None or previous.external != report.external:
            LOG.info("power: %s (%s%s)", "USB" if report.external else "battery", report.source,
                     "" if report.mv is None else f", {report.mv} mV, {report.percent}%")
            if previous is not None:
                self.poll_now.set()    # tell the server now: its cadence changes
        if report.external:
            self._on_usb()
        else:
            self._on_battery(report)

    def _on_usb(self):
        self.tv_checked_at = None
        with self.lock:
            wake = self.asleep
            self.asleep = False
        if wake:
            LOG.info("USB power back: HDMI on")
            self.battery.peek = None
            self.screen.wake()
        if self.read_only and self._remount("rw"):
            self.read_only = False
            LOG.info("%s writable again", self.mount)

    def _on_battery(self, report):
        if report.critical and not self.read_only and self.mount:
            LOG.warning("battery critical (%d mV): %s read-only until USB power returns",
                        report.mv, self.mount)
            self.runner(["sync"], check=False, timeout=30)
            self.read_only = self._remount("ro")
        now = self.clock()
        with self.lock:
            if self.asleep or now < self.awake_until:
                return
        if self.power.busy() or self._tv_is_on(now):
            return
        with self.lock:
            if self.asleep or now < self.awake_until:   # woken meanwhile
                return
            self.asleep = True
        LOG.info("on battery, TV off: %s", "HDMI off, CPU and Wi-Fi powersave"
                 if self.screen.blank else "CPU and Wi-Fi powersave (HDMI kept on)")
        self.screen.sleep()
        if self.screen.blank:
            # CEC is silent with HDMI off: each CEC reading now lights it.
            self.battery.peek = self.screen.peek

    def _tv_is_on(self, now):
        # A TV someone watches keeps its picture even on battery.  Asked at
        # most every CEC_EVERY seconds: a CEC query is not free.
        if self.tv_checked_at is None or now - self.tv_checked_at >= CEC_EVERY:
            self.tv_checked_at = now
            self.tv_on = self.cec.power_status() == "on"
        return self.tv_on

    def _remount(self, mode):
        try:
            result = self.runner(["mount", "-o", f"remount,{mode}", self.mount],
                                 check=False, capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as exc:
            LOG.warning("remount %s %s failed: %s", mode, self.mount, exc)
            return False
        if result.returncode:
            LOG.warning("remount %s %s failed: %s", mode, self.mount,
                        (result.stderr or result.stdout).strip())
            return False
        return True

    def run(self):
        while not self.stop.is_set():
            try:
                self.tick()
            except Exception:   # never let the battery stop the display
                LOG.exception("battery monitor tick failed")
            self.stop.wait(TICK)

    def start(self):
        self.tick()     # the first poll already carries a reading
        thread = threading.Thread(target=self.run, name="wignet-battery", daemon=True)
        thread.start()
        return thread

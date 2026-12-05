#!/usr/bin/env python3
"""Small, optional HDMI-CEC helper for the Wignet TV client.

CEC is deliberately outside the display and network paths.  A television that
does not implement CEC, or disables it in its settings, must still show
Wignet normally.  The first CEC message is Image View On: a few television
implementations ignore a wake request when another CEC message precedes it.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import threading
import time


LOG = logging.getLogger("wignet_tv.cec")
CEC_CTL = "/usr/bin/cec-ctl"
DEFAULT_DEVICE = "/dev/cec0"


_ADDRESS = re.compile(r"\d+\.\d+\.\d+\.\d+")
_PHYSICAL = re.compile(r"Physical Address\s*:\s*(\d+\.\d+\.\d+\.\d+)")


FALLBACK_ADDRESS = "1.0.0.0"
CONFIRM_EVERY = 3       # seconds between two power queries after a wake
CONFIRM_FOR = 30        # seconds a TV may take to start before we give up


def physical_address(status):
    """The Pi's HDMI physical address in cec-ctl's adapter status, or None.

    The TV assigns it from the input the Pi is plugged into (3.0.0.0 on
    HDMI 3); f.f.f.f, not matched here, means none yet."""
    match = _PHYSICAL.search(status or "")
    if match and match.group(1) != "15.15.15.15":
        return match.group(1)
    return None


class CEC:
    """Control a CEC-capable television without making it a client dependency."""

    def __init__(self, enabled: bool, device: str = DEFAULT_DEVICE, runner=subprocess.run,
                 state_path=None, sleep=time.sleep, confirm_in_thread=True):
        self.enabled = enabled
        self.device = device
        self.runner = runner
        # The HDMI input the Pi was last found on, kept until it is found on
        # another: a wake while the TV hides it still names the right input.
        self.state_path = Path(state_path) if state_path else None
        self.sleep = sleep
        self.confirm_in_thread = confirm_in_thread

    def stored_address(self):
        if self.state_path is None:
            return None
        try:
            value = json.loads(self.state_path.read_text()).get("physical_address")
        except (OSError, ValueError, AttributeError):
            return None
        return value if isinstance(value, str) and _ADDRESS.fullmatch(value) else None

    def source_address(self, status):
        """The input to name in Active Source: read now, else the stored one."""
        found = physical_address(status)
        stored = self.stored_address()
        if found is None:
            return stored or FALLBACK_ADDRESS
        if found != stored:
            LOG.info("HDMI input: the Pi is on %s%s", found,
                     f" (was {stored})" if stored else "")
            if self.state_path is not None:
                try:
                    tmp = self.state_path.with_suffix(".tmp")
                    tmp.write_text(json.dumps({"physical_address": found}))
                    os.replace(tmp, self.state_path)
                except OSError as exc:
                    LOG.warning("cannot keep the HDMI input in %s: %s", self.state_path, exc)
        return found

    def _active_source(self, physical):
        # Broadcast, as CEC requires: the TV switches to that input.
        return [CEC_CTL, "--device", self.device, "--to", "15",
                "--active-source", f"phys-addr={physical}"]

    def confirm_source(self, physical):
        """Once the TV says it is on, name our input again; True if it did.

        A TV still starting often drops the first Active Source and stays on
        the input it had: the second one, sent when it answers "on", lands."""
        for _ in range(CONFIRM_FOR // CONFIRM_EVERY):
            self.sleep(CONFIRM_EVERY)
            if self.power_status() == "on":
                try:
                    result = self.runner(self._active_source(physical), check=False,
                                         capture_output=True, text=True, timeout=10)
                except (OSError, subprocess.TimeoutExpired) as exc:
                    LOG.warning("CEC Active Source again failed: %s", exc)
                    return False
                if result.returncode:
                    LOG.warning("CEC Active Source again failed: %s",
                                (result.stderr or result.stdout).strip())
                    return False
                LOG.info("TV on: HDMI input %s selected again", physical)
                return True
        LOG.warning("TV not on %d s after the wake; HDMI input not confirmed", CONFIRM_FOR)
        return False

    @classmethod
    def from_environment(cls, state_dir=None):
        value = os.environ.get("WIGNET_CEC", "on").strip().lower()
        if value in ("1", "on", "true", "yes"):
            enabled = True
        elif value in ("0", "off", "false", "no"):
            enabled = False
        else:
            raise ValueError("WIGNET_CEC must be on or off")
        return cls(enabled, os.environ.get("WIGNET_CEC_DEVICE", DEFAULT_DEVICE),
                   state_path=Path(state_dir) / "cec.json" if state_dir else None)

    def wake_tv(self) -> bool:
        """Ask the TV to leave standby and choose this HDMI input.

        A failure is intentionally non-fatal: HDMI video remains the source of
        truth and many monitors do not expose CEC at all.
        """
        if not self.enabled:
            LOG.info("CEC wake disabled")
            return False
        if not Path(self.device).exists():
            LOG.warning("CEC adapter %s is unavailable; continuing without TV wake", self.device)
            return False
        if not Path(CEC_CTL).is_file():
            LOG.warning("cec-ctl is unavailable; install v4l-utils to enable TV wake")
            return False

        configure = [CEC_CTL, "--device", self.device, "--playback", "--osd-name", "Wignet"]
        image_view_on = [CEC_CTL, "--device", self.device, "--to", "0", "--image-view-on"]
        try:
            # Configure a playback logical address before transmitting.  The
            # wake itself must be the first CEC message sent to the TV.
            commands = [configure, image_view_on, None]
            for index, command in enumerate(commands):
                if command is None:
                    # Active Source names the HDMI input the Pi is on: the
                    # physical address the TV gave it (3.0.0.0 on HDMI 3),
                    # else the one last found, else 1.0.0.0.
                    command = self._active_source(physical)
                result = self.runner(command, check=False, capture_output=True, text=True, timeout=10)
                if result.returncode:
                    detail = (result.stderr or result.stdout).strip()
                    LOG.warning("CEC command failed (%s): %s", " ".join(command[2:]), detail)
                    return False
                if index == 0:
                    physical = self.source_address(result.stdout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            LOG.warning("CEC wake failed: %s", exc)
            return False
        LOG.info("CEC Image View On and Active Source sent (HDMI input %s)", physical)
        if self.confirm_in_thread:
            threading.Thread(target=self.confirm_source, args=(physical,),
                             name="wignet-cec-confirm", daemon=True).start()
        return True

    def power_status(self):
        """The TV's power as "on" or "standby"; None when it cannot be read.

        Asks the TV (logical address 0) for its power status.  "to-on" and
        "to-standby" count as the state the TV is heading to.
        """
        if not self.enabled or not Path(self.device).exists() or not Path(CEC_CTL).is_file():
            return None
        configure = [CEC_CTL, "--device", self.device, "--playback", "--osd-name", "Wignet"]
        query = [CEC_CTL, "--device", self.device, "--to", "0", "--give-device-power-status"]
        try:
            for command in (configure, query):
                result = self.runner(command, check=False, capture_output=True, text=True, timeout=10)
                if result.returncode:
                    LOG.warning("CEC power status unavailable: %s",
                                (result.stderr or result.stdout).strip())
                    return None
        except (OSError, subprocess.TimeoutExpired) as exc:
            LOG.warning("CEC power status failed: %s", exc)
            return None
        match = re.search(r"pwr-state:\s*(on|standby|to-on|to-standby)", result.stdout or "")
        if match is None:
            return None
        return "on" if match.group(1) in ("on", "to-on") else "standby"

    def standby_tv(self) -> bool:
        """Ask the TV to enter standby; the Raspberry Pi keeps running."""
        if not self.enabled:
            LOG.info("CEC standby disabled")
            return False
        if not Path(self.device).exists():
            LOG.warning("CEC adapter %s is unavailable; cannot put TV in standby", self.device)
            return False
        if not Path(CEC_CTL).is_file():
            LOG.warning("cec-ctl is unavailable; install v4l-utils to control TV standby")
            return False

        command = [CEC_CTL, "--device", self.device, "--to", "0", "--standby"]
        try:
            result = self.runner(command, check=False, capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired) as exc:
            LOG.warning("CEC standby failed: %s", exc)
            return False
        if result.returncode:
            detail = (result.stderr or result.stdout).strip()
            LOG.warning("CEC command failed (--standby): %s", detail)
            return False
        LOG.info("CEC Standby sent; Raspberry Pi remains on")
        return True


def main(argv=None):
    parser = argparse.ArgumentParser(description="Control the TV power state over HDMI-CEC.")
    parser.add_argument("action", choices=("standby", "wake", "status"),
                        help="put the TV in standby, wake/select the Wignet HDMI input, or print its power state")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        cec = CEC.from_environment()
    except ValueError as exc:
        LOG.error("CEC configuration error: %s", exc)
        return 2
    if args.action == "status":
        state = cec.power_status()
        print(state or "unknown")
        return 0 if state else 1
    succeeded = cec.standby_tv() if args.action == "standby" else cec.wake_tv()
    return 0 if succeeded else 1


if __name__ == "__main__":
    raise SystemExit(main())

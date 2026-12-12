import threading
from pathlib import Path
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import tv_battery
from tv_battery import INA219, Battery, BatteryMonitor, Reading, Report
from tv_power import TVPower


class FakeINA219Device:
    """Registers of an INA219; `set` stores a reading as the chip would."""

    def __init__(self):
        self.registers = {tv_battery.REG_CONFIG: 0x399F}

    def set(self, mv, ma):
        self.registers[tv_battery.REG_BUS] = (mv // 4) << 3 | 0b010   # CNVR bit set
        self.registers[tv_battery.REG_SHUNT] = round(ma / tv_battery.SHUNT_MA_PER_LSB) & 0xFFFF

    def read_register(self, register):
        return self.registers[register]

    def write_register(self, register, value):
        self.registers[register] = value


class FakeINA:
    def __init__(self, *readings):
        self.readings = list(readings)

    def read(self):
        reading = self.readings.pop(0) if len(self.readings) > 1 else self.readings[0]
        if isinstance(reading, Exception):
            raise reading
        return reading


class FakeCEC:
    def __init__(self, state="standby"):
        self.state, self.queries = state, 0

    def power_status(self):
        self.queries += 1
        return self.state

    def wake_tv(self):
        self.state = "on"
        return True


class FakeScreen:
    blank = "fb0"

    def __init__(self):
        self.calls = []

    def sleep(self):
        self.calls.append("sleep")

    def wake(self, ready=None):
        self.calls.append("wake")

    def peek(self, query):
        self.calls.append("peek")
        return query()


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def ran():
    log = []

    def runner(command, **kwargs):
        log.append(command)
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    return log, runner


ON_BATTERY = Reading(mv=3800, ma=-180.0)
ON_USB = Reading(mv=4100, ma=350.0)


class INA219Test(unittest.TestCase):
    def test_reads_the_cell_voltage_and_signed_current(self):
        device = FakeINA219Device()
        ina = INA219(device)
        self.assertTrue(ina.configure())
        self.assertEqual(device.registers[tv_battery.REG_CONFIG], tv_battery.CONFIG)
        device.set(3812, -183.4)
        self.assertEqual(ina.read(), Reading(mv=3812, ma=-183.4))
        device.set(4096, 420.0)
        self.assertEqual(ina.read(), Reading(mv=4096, ma=420.0))

    def test_something_else_at_the_address_is_not_taken_for_it(self):
        class Other(FakeINA219Device):
            def write_register(self, register, value):
                pass
        self.assertFalse(INA219(Other()).configure())

    def test_percent_follows_the_lipo_curve_and_clamps(self):
        self.assertEqual(tv_battery.percent_for(4200), 100)
        self.assertEqual(tv_battery.percent_for(3790), 50)
        self.assertEqual(tv_battery.percent_for(3770), 45)
        self.assertEqual(tv_battery.percent_for(3300), 0)


class BatteryTest(unittest.TestCase):
    def test_a_discharging_cell_means_battery_after_two_readings(self):
        battery = Battery(FakeINA(ON_USB, ON_BATTERY, ON_BATTERY), FakeCEC())
        self.assertTrue(battery.sample().external)
        self.assertTrue(battery.sample().external)       # one reading is not enough
        report = battery.sample()
        self.assertFalse(report.external)
        self.assertEqual(report.query(), {"pwr": "bat", "bat": 52, "mv": 3800, "chg": "0"})

    def test_the_first_reading_decides_at_once(self):
        report = Battery(FakeINA(ON_BATTERY), FakeCEC()).sample()
        self.assertFalse(report.external)

    def test_a_full_cell_on_usb_is_still_usb(self):
        report = Battery(FakeINA(Reading(mv=4180, ma=-3.0)), FakeCEC()).sample()
        self.assertTrue(report.external)
        self.assertEqual(report.query(), {"pwr": "ext", "bat": 100, "mv": 4180, "chg": "0"})

    def test_cec_stands_in_when_the_hat_stops_answering(self):
        cec, clock = FakeCEC("on"), Clock()
        battery = Battery(FakeINA(OSError("nack")), cec, clock=clock)
        with self.assertLogs("wignet_tv.battery", "WARNING"):
            self.assertEqual(battery.sample(), Report(True, "cec"))
        cec.state = "standby"
        clock.now += tv_battery.CEC_SENSE
        self.assertEqual(battery.sample().query(), {"pwr": "bat"})
        cec.state = None
        clock.now += tv_battery.CEC_SENSE
        self.assertIsNone(battery.sample())             # keep the last report

    def test_cec_alone_when_the_hat_is_said_to_be_there_but_silent(self):
        cec, clock = FakeCEC("standby"), Clock()
        with patch.dict(tv_battery.os.environ, {"WIGNET_UPS": "cec"}):
            with self.assertLogs("wignet_tv.battery", "WARNING"):
                battery = tv_battery.open_battery(cec, bus="/nonexistent/i2c")
        battery.clock = clock
        self.assertEqual(battery.sample().query(), {"pwr": "bat"})
        cec.state = "on"
        self.assertIsNone(battery.sample())             # asked again only later
        self.assertEqual(cec.queries, 1)
        clock.now += tv_battery.CEC_SENSE
        self.assertEqual(battery.sample().query(), {"pwr": "ext"})

    def test_no_hat_means_no_battery(self):
        with patch.dict(tv_battery.os.environ, {"WIGNET_UPS": "auto"}):
            self.assertIsNone(tv_battery.open_battery(FakeCEC(), bus="/nonexistent/i2c"))
        with patch.dict(tv_battery.os.environ, {"WIGNET_UPS": "off"}):
            self.assertIsNone(tv_battery.open_battery(FakeCEC()))


class ScreenTest(unittest.TestCase):
    def test_without_hdmi_only_the_cpu_slows(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            blank, governor = Path(d, "blank"), Path(d, "governor")
            blank.write_text("0"); governor.write_text("ondemand")
            radio = []
            screen = tv_battery.Screen(blank, governor, hdmi=False, wifi=radio.append)
            screen.sleep()
            self.assertEqual((blank.read_text(), governor.read_text()), ("0", "powersave"))
            screen.wake()
            self.assertEqual(governor.read_text(), "ondemand")
            self.assertEqual(radio, [True, False])
            tv_battery.Screen(blank, governor, wifi=radio.append).sleep()
            self.assertEqual(blank.read_text(), "4")

    def test_the_act_led_goes_off_and_gets_its_trigger_back(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            governor, led = Path(d, "governor"), Path(d, "ACT")
            governor.write_text("ondemand")
            led.mkdir()
            (led / "trigger").write_text("none timer heartbeat [actpwr] mmc0\n")
            (led / "brightness").write_text("1")
            screen = tv_battery.Screen(governor=governor, hdmi=False, wifi=lambda on: None, led=led)
            screen.sleep()
            self.assertEqual(((led / "trigger").read_text(), (led / "brightness").read_text()),
                             ("none", "0"))
            screen.wake()
            self.assertEqual((led / "trigger").read_text(), "actpwr")

    def test_no_led_is_no_error(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            governor = Path(d, "governor")
            governor.write_text("ondemand")
            screen = tv_battery.Screen(governor=governor, hdmi=False, wifi=lambda on: None,
                                       led=Path(d, "missing"))
            with self.assertNoLogs("wignet_tv.battery", "WARNING"):
                screen.sleep()      # no ACT LED: nothing to turn off
                screen.wake()


class PeekTest(unittest.TestCase):
    def make(self, d):
        blank, governor = Path(d, "blank"), Path(d, "governor")
        blank.write_text("0"); governor.write_text("ondemand")
        clock = Clock()
        screen = tv_battery.Screen(blank, governor, wifi=lambda on: None, led=Path(d, "none"),
                                   clock=clock, pause=lambda s: setattr(clock, "now", clock.now + s))
        return screen, blank

    def silent_then(self, blank, state, silent=3):
        """CEC: silent while HDMI is dark, then `silent` more queries, then `state`."""
        asked = []

        def query():
            asked.append(blank.read_text())
            if blank.read_text() != "0" or len(asked) <= silent:
                return None
            return state
        return query, asked

    def test_hdmi_is_lit_for_the_query_then_dark_again(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            screen, blank = self.make(d)
            screen.sleep()
            self.assertEqual(blank.read_text(), "4")
            query, asked = self.silent_then(blank, "standby")
            self.assertEqual(screen.peek(query), "standby")
            self.assertEqual(asked, ["0"] * 4)          # lit for every query
            self.assertEqual(blank.read_text(), "4")

    def test_a_tv_found_on_keeps_hdmi_lit(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            screen, blank = self.make(d)
            screen.sleep()
            query, _ = self.silent_then(blank, "on", silent=0)
            self.assertEqual(screen.peek(query), "on")
            self.assertEqual(blank.read_text(), "0")

    def test_cec_that_never_answers_gives_up_after_the_timeout(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            screen, blank = self.make(d)
            screen.sleep()
            self.assertIsNone(screen.peek(lambda: None))
            self.assertEqual(blank.read_text(), "4")
            self.assertGreaterEqual(screen.clock(), 1000 + tv_battery.PEEK_TIMEOUT)

    def test_awake_a_peek_is_a_plain_query(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            screen, blank = self.make(d)
            self.assertEqual(screen.peek(lambda: "standby"), "standby")
            self.assertEqual(blank.read_text(), "0")

    def test_wake_waits_for_cec_before_a_command(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            screen, blank = self.make(d)
            screen.sleep()
            query, asked = self.silent_then(blank, "standby", silent=2)
            screen.wake(ready=query)
            self.assertEqual((blank.read_text(), len(asked)), ("0", 3))
            screen.wake(ready=query)                    # not dark: no wait
            self.assertEqual(len(asked), 3)


class WifiPowerSaveTest(unittest.TestCase):
    def test_sets_the_radio_with_iw(self):
        commands, runner = ran()
        tv_battery.wifi_power_save(False, runner)
        tv_battery.wifi_power_save(True, runner)
        self.assertEqual(commands, [["iw", "dev", "wlan0", "set", "power_save", "off"],
                                    ["iw", "dev", "wlan0", "set", "power_save", "on"]])

    def test_a_failure_is_only_logged(self):
        def missing(command, **kwargs):
            raise FileNotFoundError("iw")
        with self.assertLogs("wignet_tv.battery", "WARNING"):
            tv_battery.wifi_power_save(False, missing)


class MonitorTest(unittest.TestCase):
    def make(self, *readings, tv="standby", mount="/data"):
        self.clock = Clock()
        self.cec = FakeCEC(tv)
        self.screen = FakeScreen()
        self.poll_now = threading.Event()
        self.commands, runner = ran()
        self.power = TVPower(self.cec, clock=self.clock, timer_factory=lambda *a: SimpleNamespace(
            start=lambda: None, cancel=lambda: None, daemon=True))
        battery = Battery(FakeINA(*readings), self.cec, confirm=1)
        monitor = BatteryMonitor(battery, self.screen, self.power, self.cec, self.poll_now,
                                 mount=mount, clock=self.clock, runner=runner)
        self.power.before_wake = monitor.keep_awake
        return monitor

    def test_before_any_reading_the_poll_says_usb(self):
        self.assertEqual(self.make(ON_USB).query(), {"pwr": "ext"})

    def test_on_battery_with_the_tv_off_hdmi_goes_dark_and_the_server_is_told(self):
        monitor = self.make(ON_USB, ON_BATTERY)
        with self.assertLogs("wignet_tv.battery", "INFO"):
            monitor.tick()
            self.assertFalse(self.poll_now.is_set())
            monitor.tick()
        self.assertTrue(self.poll_now.is_set())
        self.assertEqual(monitor.query()["pwr"], "bat")
        self.assertEqual(monitor.query()["slp"], "1")     # the server skips the slides
        self.assertEqual(self.screen.calls, ["sleep"])
        monitor.tick()
        self.assertEqual(self.screen.calls, ["sleep"])    # once

    def test_a_tv_someone_watches_keeps_its_picture_and_cec_is_not_flooded(self):
        monitor = self.make(ON_BATTERY, tv="on")
        with self.assertLogs("wignet_tv.battery", "INFO"):
            for _ in range(5):
                monitor.tick()
        self.assertEqual(self.screen.calls, [])
        self.assertEqual(self.cec.queries, 1)
        self.cec.state = "standby"
        self.clock.now += tv_battery.CEC_EVERY
        monitor.tick()
        self.assertEqual(self.screen.calls, ["sleep"])

    def test_waking_the_tv_turns_hdmi_on_first_and_keeps_it_on(self):
        monitor = self.make(ON_BATTERY)
        with self.assertLogs("wignet_tv.battery", "INFO"):
            monitor.tick()
            self.assertEqual(self.screen.calls, ["sleep"])
            with self.assertLogs("wignet_tv.power", "INFO"):
                self.poll_now.clear()
                self.assertTrue(self.power.wake_tv(hold_seconds=300))
        self.assertEqual(self.screen.calls, ["sleep", "wake"])
        self.assertTrue(self.poll_now.is_set())          # the current page is drawn again
        self.assertNotIn("slp", monitor.query())
        monitor.tick()                                    # the TV is ours: stays on
        self.clock.now += 300 + tv_battery.AWAKE_GRACE
        self.power.owned = False                          # tv_power put it back to standby
        self.cec.state = "standby"
        with self.assertLogs("wignet_tv.battery", "INFO"):
            monitor.tick()
        self.assertEqual(self.screen.calls, ["sleep", "wake", "sleep"])

    def test_cec_only_asleep_asks_the_tv_through_hdmi_once_a_minute(self):
        self.clock = Clock()
        self.cec = FakeCEC("standby")
        self.screen = FakeScreen()
        self.poll_now = threading.Event()
        _, runner = ran()
        power = TVPower(self.cec, clock=self.clock, timer_factory=lambda *a: SimpleNamespace(
            start=lambda: None, cancel=lambda: None, daemon=True))
        battery = Battery(None, self.cec, clock=self.clock)
        monitor = BatteryMonitor(battery, self.screen, power, self.cec, self.poll_now,
                                 mount=None, clock=self.clock, runner=runner)
        with self.assertLogs("wignet_tv.battery", "INFO"):
            monitor.tick()
        self.assertEqual(self.screen.calls, ["sleep"])
        self.assertEqual(battery.peek, self.screen.peek)
        self.clock.now += tv_battery.CEC_SENSE
        monitor.tick()                                    # not yet: once a minute now
        self.assertEqual(self.screen.calls, ["sleep"])
        self.clock.now += tv_battery.CEC_PEEK
        monitor.tick()
        self.assertEqual(self.screen.calls, ["sleep", "peek"])
        self.cec.state = "on"                             # someone switches the TV on
        self.clock.now += tv_battery.CEC_PEEK
        with self.assertLogs("wignet_tv.battery", "INFO"):
            monitor.tick()
        self.assertEqual(self.screen.calls, ["sleep", "peek", "peek", "wake"])
        self.assertIsNone(battery.peek)
        self.assertEqual(monitor.query(), {"pwr": "ext"})

    def test_usb_power_back_turns_hdmi_on(self):
        monitor = self.make(ON_BATTERY, ON_USB)
        with self.assertLogs("wignet_tv.battery", "INFO"):
            monitor.tick()
            monitor.tick()
        self.assertEqual(self.screen.calls, ["sleep", "wake"])
        self.assertEqual(monitor.query()["pwr"], "ext")

    def test_critical_battery_protects_data_until_usb_returns(self):
        low = Reading(mv=3420, ma=-200.0)
        monitor = self.make(low, low, ON_USB)
        with self.assertLogs("wignet_tv.battery", "INFO"):
            monitor.tick()
            monitor.tick()
            monitor.tick()
        self.assertEqual(self.commands, [["sync"], ["mount", "-o", "remount,ro", "/data"],
                                         ["mount", "-o", "remount,rw", "/data"]])

    def test_without_a_data_partition_nothing_is_remounted(self):
        monitor = self.make(Reading(mv=3420, ma=-200.0), mount=None)
        with self.assertLogs("wignet_tv.battery", "INFO"):
            monitor.tick()
        self.assertEqual(self.commands, [])


if __name__ == "__main__":
    unittest.main()

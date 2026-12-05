import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).parent))
import cec


class Result:
    returncode = 0
    stdout = ""
    stderr = ""


class CECTests(unittest.TestCase):
    def test_wake_configures_then_wakes_then_selects_source(self):
        commands = []

        def runner(command, **_):
            commands.append(command)
            return Result()

        with patch.object(cec.Path, "exists", return_value=True), \
             patch.object(cec.Path, "is_file", return_value=True):
            self.assertTrue(cec.CEC(True, "/dev/cec0", runner, confirm_in_thread=False).wake_tv())

        self.assertEqual(commands[0][-3:], ["--playback", "--osd-name", "Wignet"])
        self.assertEqual(commands[1][-3:], ["--to", "0", "--image-view-on"])
        self.assertEqual(commands[2][-4:], ["--to", "15", "--active-source", "phys-addr=1.0.0.0"])

    def test_active_source_names_the_input_the_pi_is_plugged_into(self):
        commands = []

        def runner(command, **_):
            commands.append(command)
            result = Result()
            result.stdout = "\tPhysical Address           : 3.0.0.0\n"
            return result

        with patch.object(cec.Path, "exists", return_value=True), \
             patch.object(cec.Path, "is_file", return_value=True):
            self.assertTrue(cec.CEC(True, "/dev/cec0", runner, confirm_in_thread=False).wake_tv())
        self.assertEqual(commands[2][-2:], ["--active-source", "phys-addr=3.0.0.0"])
        self.assertIsNone(cec.physical_address("Physical Address : f.f.f.f"))
        self.assertIsNone(cec.physical_address("Physical Address : 15.15.15.15"))

    def test_the_input_found_is_kept_until_another_is_found(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "cec.json"
            tv = cec.CEC(True, state_path=path)
            self.assertEqual(tv.source_address("Physical Address : f.f.f.f"), "1.0.0.0")
            with self.assertLogs("wignet_tv.cec", "INFO"):
                self.assertEqual(tv.source_address("Physical Address : 3.0.0.0"), "3.0.0.0")
            # The TV hides it (standby, HDMI off): the stored input stands.
            self.assertEqual(cec.CEC(True, state_path=path).source_address(""), "3.0.0.0")
            with self.assertLogs("wignet_tv.cec", "INFO") as logs:
                self.assertEqual(tv.source_address("Physical Address : 2.0.0.0"), "2.0.0.0")
            self.assertIn("2.0.0.0 (was 3.0.0.0)", logs.output[0])
            self.assertEqual(cec.CEC.from_environment(d).stored_address(), "2.0.0.0")

    def test_the_input_is_named_again_once_the_tv_is_on(self):
        commands, states = [], ["standby", "standby", "on"]

        def runner(command, **_):
            commands.append(command)
            result = Result()
            if "--give-device-power-status" in command:
                result.stdout = f"pwr-state: {states.pop(0)} (0x00)"
            return result

        tv = cec.CEC(True, "/dev/cec0", runner, sleep=lambda s: None)
        with patch.object(cec.Path, "exists", return_value=True), \
             patch.object(cec.Path, "is_file", return_value=True), \
             self.assertLogs("wignet_tv.cec", "INFO"):
            self.assertTrue(tv.confirm_source("3.0.0.0"))
        self.assertEqual(commands[-1][-4:], ["--to", "15", "--active-source", "phys-addr=3.0.0.0"])

    def test_a_tv_that_never_comes_on_is_not_confirmed(self):
        def runner(command, **_):
            result = Result()
            result.stdout = "pwr-state: standby (0x01)"
            return result

        tv = cec.CEC(True, "/dev/cec0", runner, sleep=lambda s: None)
        with patch.object(cec.Path, "exists", return_value=True), \
             patch.object(cec.Path, "is_file", return_value=True), \
             self.assertLogs("wignet_tv.cec", "WARNING"):
            self.assertFalse(tv.confirm_source("3.0.0.0"))

    def test_standby_sends_standby_to_the_tv_without_powering_down_the_pi(self):
        commands = []

        def runner(command, **_):
            commands.append(command)
            return Result()

        with patch.object(cec.Path, "exists", return_value=True), \
             patch.object(cec.Path, "is_file", return_value=True):
            self.assertTrue(cec.CEC(True, "/dev/cec0", runner).standby_tv())

        self.assertEqual(commands, [[cec.CEC_CTL, "--device", "/dev/cec0", "--to", "0", "--standby"]])

    def test_standby_respects_disabled_cec(self):
        self.assertFalse(cec.CEC(False).standby_tv())

    def test_standby_sends_standby_to_the_tv_without_powering_down_the_pi(self):
        commands = []

        def runner(command, **_):
            commands.append(command)
            return Result()

        with patch.object(cec.Path, "exists", return_value=True), \
             patch.object(cec.Path, "is_file", return_value=True):
            self.assertTrue(cec.CEC(True, "/dev/cec0", runner).standby_tv())

        self.assertEqual(commands, [[cec.CEC_CTL, "--device", "/dev/cec0", "--to", "0", "--standby"]])

    def test_standby_respects_disabled_cec(self):
        self.assertFalse(cec.CEC(False).standby_tv())

    def test_missing_adapter_is_non_fatal(self):
        with patch.object(cec.Path, "exists", return_value=False):
            self.assertFalse(cec.CEC(True).wake_tv())

    def test_environment_can_disable_cec(self):
        with patch.dict(os.environ, {"WIGNET_CEC": "off"}, clear=False):
            self.assertFalse(cec.CEC.from_environment().enabled)


if __name__ == "__main__":
    unittest.main()

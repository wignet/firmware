import re
import unittest
from pathlib import Path

import tv_version

HERE = Path(__file__).resolve().parent


class VersionInputsTest(unittest.TestCase):
    def test_every_installed_script_is_an_input(self):
        for installer in ("install.sh", "buildroot/package/wignet-tv/wignet-tv.mk"):
            text = (HERE / installer).read_text()
            names = {name for name in re.findall(r"[\w-]+\.(?:py|sh)\b", text)
                     if (HERE / name).exists()}
            # The installers themselves, and the version script they run.
            names -= {"install.sh", "tv_version.py"}
            self.assertIn("wignet_tv.py", names, installer)
            self.assertEqual(set(), names - set(tv_version.INPUTS), installer)


if __name__ == "__main__":
    unittest.main()

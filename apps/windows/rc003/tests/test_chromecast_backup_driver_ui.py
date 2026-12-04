"""One process per Qt style; real QML and controlled driver boundaries."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class BackupDriverWindowTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows Qt styles")
    def test_fixed_driver_row_states_across_styles_sizes_and_scale(self):
        root = Path(__file__).resolve().parents[1]
        script = (root / "tests" / "fixtures" / "chromecast_backup_driver_ui.py").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as temporary:
            cases = [(style, width, height, scale)
                     for style in ("Basic", "Fusion", "FluentWinUI3")
                     for width, height, scale in ((720, 500, "1"), (640, 480, "1.5"), (1280, 900, "1"))]
            for index, (style, width, height, scale) in enumerate(cases):
                with self.subTest(style=style, size=(width, height), scale=scale):
                    env = dict(os.environ, PYTHONPATH=str(root / "src"), PYTHONUTF8="1",
                               RC003_DISABLE_LIVE_INPUT="1", REMOTE_MIC_DEV_SESSION="0",
                               LOCALAPPDATA=str(Path(temporary) / str(index)), QT_QPA_PLATFORM="offscreen",
                               QT_QUICK_CONTROLS_STYLE=style, PROBE_STYLE=style, PROBE_WIDTH=str(width),
                               PROBE_HEIGHT=str(height), QT_SCALE_FACTOR=scale)
                    completed = subprocess.run([sys.executable, "-c", script], cwd=root, env=env,
                                               capture_output=True, text=True, encoding="utf-8", timeout=35)
                    self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
                    self.assertIn('"placement": "below-diagnostic-log"', completed.stdout)


if __name__ == "__main__":
    unittest.main()

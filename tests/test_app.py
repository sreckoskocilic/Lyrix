import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

RUN_APP = """
import sys
from PySide6.QtGui import QGuiApplication
from lyrix.ui import app

class App(QGuiApplication):
    def exec(self):
        window = self.topLevelWindows()[0]
        assert (window.width(), window.height()) == (640, 500)
        window.resize(700, 520)
        self.processEvents()
        window.close()
        self.processEvents()
        return 0

app.QGuiApplication = App
sys.exit(app.main())
"""


def test_window_opens_cleanly_and_remembers_its_size(tmp_path):
    settings = tmp_path / ".lyrix" / "settings-qt.json"
    settings.parent.mkdir()
    settings.write_text(
        json.dumps(
            {"geometry": {"width": 640, "height": 500, "x": 0, "y": 0}, "sash": 250}
        )
    )
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "GENIUS_TOKEN": "",
        "QT_QPA_PLATFORM": "offscreen",
    }
    result = subprocess.run(
        [sys.executable, "-c", RUN_APP],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert ".qml" not in result.stderr
    saved = json.loads(settings.read_text())
    assert (saved["geometry"]["width"], saved["geometry"]["height"]) == (700, 520)
    assert saved["sash"] == 250

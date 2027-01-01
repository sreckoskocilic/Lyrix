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


PICK_ALBUMS = """
import sys, threading
from PySide6.QtCore import QObject, QTimer
from PySide6.QtGui import QGuiApplication
from lyrix.ui import app

made = []

class Controller(app.Controller):
    def __init__(self, model):
        super().__init__(model)
        made.append(self)

    def _require_genius(self):
        return True

    def _spawn(self, target, *args):
        self.spawned = args
        self._idle()

class App(QGuiApplication):
    def exec(self):
        window, controller = self.topLevelWindows()[0], made[0]
        picker = window.findChild(QObject, "albumPicker")
        albums = [
            {"id": i, "type": t, "name": f"Album {i}", "year": "1999", "stored": i == 2}
            for i, t in ((1, "album"), (2, "album"), (3, "ep"))
        ]
        QTimer.singleShot(5000, lambda: self.exit(3))
        picker.visibleChanged.connect(self.quit)
        worker = threading.Thread(
            target=lambda: controller.albumsFound.emit("Band", albums)
        )
        worker.start()
        assert super().exec() == 0
        worker.join()
        assert picker.property("visible")
        picker.selectAll()
        assert picker.property("chosenCount") == 2
        picker.setProperty("tab", "ep")
        picker.selectAll()
        assert picker.property("chosenCount") == 3
        picker.setProperty("tab", "album")
        picker.selectNone()
        assert picker.property("chosenCount") == 1
        picker.toggle(1)
        picker.accept()
        assert not picker.property("visible")
        assert controller.spawned == ("Band", [albums[0], albums[2]])
        return 0

app.QGuiApplication = App
app.Controller = Controller
sys.exit(app.main())
"""


def run_app(script, home):
    env = {
        **os.environ,
        "HOME": str(home),
        "GENIUS_TOKEN": "",
        "QT_QPA_PLATFORM": "offscreen",
    }
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_album_picker_returns_only_checked_albums(tmp_path):
    result = run_app(PICK_ALBUMS, tmp_path)
    assert result.returncode == 0, result.stderr
    assert ".qml" not in result.stderr


def test_window_opens_cleanly_and_remembers_its_size(tmp_path):
    settings = tmp_path / ".lyrix" / "settings-qt.json"
    settings.parent.mkdir()
    settings.write_text(
        json.dumps(
            {"geometry": {"width": 640, "height": 500, "x": 0, "y": 0}, "sash": 250}
        )
    )
    result = run_app(RUN_APP, tmp_path)
    assert result.returncode == 0, result.stderr
    assert ".qml" not in result.stderr
    saved = json.loads(settings.read_text())
    assert (saved["geometry"]["width"], saved["geometry"]["height"]) == (700, 520)
    assert saved["sash"] == 250

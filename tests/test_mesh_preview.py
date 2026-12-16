import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest

from models.mesh_preview import export_input, load_mesh, read_nodes, source_bytes

ROOT = Path(__file__).resolve().parents[1]
MODEL = "/PREP7\nK,1,0,0,0\nK,2,2,0,0\nL,1,2\nLESIZE,ALL,,,2\nLMESH,ALL\nFINISH\n"
CSV = "3.\n 53.,1.0,0.0,0.0\n 7.,0.0,0.0,-0.5\n 82.,2.0,0.0,0.0\n3.\n"


class FakeRunner:
    def __init__(self, *, export=CSV, log="", mutate=None):
        self.calls = []
        self.export, self.log, self.mutate = export, log, mutate

    def run(self, request):
        self.calls.append(request)
        directory = request.working_directory
        assert request.require_result_file is False
        assert request.number_of_processors == 1
        assert request.timeout_seconds == 120
        assert (directory / "model_source.apdl").is_file()
        assert "SOLVE" not in request.apdl_file.read_text().upper()
        (directory / "mesh_nodes.csv").write_text(self.export)
        out = directory / "mesh_preview.out"
        out.write_text(self.log)
        if self.mutate:
            self.mutate()
        return SimpleNamespace(output_file=out)


class MeshPreviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.model = self.root / "test.apdl"
        self.model.write_text(MODEL)
        self.exe = self.root / "MAPDL.exe"
        self.exe.write_bytes(b"test")
        self.cache = self.root / "cache"

    def read(self, runner, model=None):
        return load_mesh(model or self.model, self.cache, self.exe, runner=runner)

    def test_export_is_preprocessing_only_and_all_nodes(self):
        script = export_input()
        self.assertIn("ALLSEL,ALL", script)
        self.assertIn("CSYS,0", script)
        self.assertIn("NDNEXT", script)
        self.assertNotIn("SOLVE", script)
        self.assertNotIn("LMESH", script)
        fake = FakeRunner()
        result = self.read(fake)
        self.assertEqual(result.nodes, ((7, 0., 0., -.5), (53, 1., 0., 0.), (82, 2., 0., 0.)))
        self.assertFalse(result.cached)
        self.assertEqual(self.model.read_text(), MODEL)
        self.assertTrue(self.read(fake).cached)
        self.assertEqual(len(fake.calls), 1)

    def test_model_and_content_isolate_cache(self):
        fake = FakeRunner()
        self.read(fake)
        other = self.root / "other.apdl"
        other.write_text(MODEL)
        self.read(fake, other)
        self.model.write_text(MODEL + "! edited\n")
        self.read(fake)
        self.assertEqual(len(fake.calls), 3)

    def test_incomplete_duplicate_invalid_and_error_exports_not_cached(self):
        for bad in ("2\n1,0,0,0\n2\n", "2\n1,0,0,0\n1,1,0,0\n2\n",
                    "1\n1,nan,0,0\n1\n", "1\n0,0,0,0\n1\n"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.read(FakeRunner(export=bad))
        with self.assertRaisesRegex(ValueError, "MAPDL meldet Fehler"):
            self.read(FakeRunner(log="*** ERROR ***"))
        self.assertFalse(self.read(FakeRunner()).cached)

    def test_source_change_mid_run_rejected(self):
        with self.assertRaisesRegex(ValueError, "geändert"):
            self.read(FakeRunner(mutate=lambda: self.model.write_text(MODEL + "! changed")))
        self.assertFalse(self.read(FakeRunner()).cached)

    def test_unsafe_automatic_scripts_are_not_executed(self):
        for command in ("/SOLU", "SOLVE", "K,3,3,0,0$SOLVE", "*USE,other",
                        "/INPUT,other,mac", "*IF,1,EQ,1,SOLVE", "RESUME,model,db"):
            with self.subTest(command=command):
                self.model.write_text(MODEL + command + "\n")
                fake = FakeRunner()
                with self.assertRaises(ValueError):
                    self.read(fake)
                self.assertFalse(fake.calls)

    def test_bundled_models_are_accepted(self):
        for model in (*ROOT.glob("Testbruecke*.apdl"), * (ROOT / "examples").glob("*.apdl")):
            with self.subTest(model=model.name):
                self.assertTrue(source_bytes(model))


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
try:
    from PySide6.QtWidgets import QApplication
except ModuleNotFoundError:
    QApplication = None


@unittest.skipIf(QApplication is None, "PySide6 unavailable")
class MeshPreviewGuiTests(unittest.TestCase):
    def test_switch_removes_old_nodes_and_accepts_real_node_only_model(self):
        from gui import ModelGeometryPreview
        from models.model_inspector import ModelInspection
        app = QApplication.instance() or QApplication([])
        widget = ModelGeometryPreview()
        widget.resize(600, 450)
        widget.set_inspection(ModelInspection(Path("old.apdl"), keypoints={1: (0,0,0), 2: (2,0,0)}))
        widget.set_rst_fe_nodes(((53, 1., 0., 0.),), source="MAPDL")
        self.assertEqual(widget._fe_node_source, "MAPDL")
        widget.set_inspection(ModelInspection(Path("new.apdl")))
        self.assertFalse(widget._rst_fe_nodes)
        self.assertFalse(widget._fe_node_source)
        widget.set_rst_fe_nodes(((7, 0., 0., 0.), (82, 2., 0., 0.)), source="MAPDL")
        widget.show()
        app.processEvents()
        widget.grab()
        self.assertTrue(any("Node 7 (MAPDL)" in item[2] for item in widget._load_hover_items))
        widget.close()

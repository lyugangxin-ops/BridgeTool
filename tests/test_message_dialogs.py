"""Headless Qt checks of real message layouts and decision semantics."""
import os
import unittest
from pathlib import Path
import ast

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtWidgets import QApplication, QLabel, QWidget
    from PySide6.QtCore import Qt
    from message_dialogs import MessageDialog, Button, Icon, plain_message, choose_message
    from PySide6.QtCore import QTimer
except ModuleNotFoundError as e:
    if e.name not in ("PySide6", "PySide6.QtWidgets", "PySide6.QtCore"):
        raise
    QApplication = None


class MessageRoutingTests(unittest.TestCase):
    def test_no_native_message_boxes_remain(self):
        names = ("gui.py", "controller.py", "beam_scope_dialog.py", "damping_dialog.py",
                 "lm71_dialog.py", "lm71_queue_dialog.py", "node_speed_scan_dialog.py",
                 "queued_task_dialog.py")
        for filename in names:
            tree = ast.parse((ROOT / filename).read_text(encoding="utf-8"))
            with self.subTest(file=filename):
                self.assertTrue(any(isinstance(n, ast.ImportFrom)
                    and n.module == "message_dialogs"
                    and any(a.name == "MessageBox" for a in n.names)
                    for n in ast.walk(tree)))
                self.assertFalse(any(isinstance(n, ast.ImportFrom)
                    and n.module == "PySide6.QtWidgets"
                    and any(a.name == "QMessageBox" for a in n.names)
                    for n in ast.walk(tree)))
                self.assertFalse(any(isinstance(n, ast.Call) and
                    isinstance(n.func, ast.Name) and n.func.id == "QMessageBox"
                    for n in ast.walk(tree)))
        self.assertNotIn("QMessageBox QLabel", (ROOT / "gui.py").read_text(encoding="utf-8"))


@unittest.skipIf(QApplication is None, "PySide6 unavailable in this test environment")
class MessageLayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.parent = QWidget()
        # Reproduce the original bad native style in isolation. Custom messages
        # must remain independent of it even when opened under a themed window.
        self.parent.setStyleSheet("QMessageBox QLabel { min-width: 220px; max-width: 460px; }")
        self.parent.show()
        self.app.processEvents()

    def tearDown(self):
        self.parent.close()
        self.parent.deleteLater()
        self.app.processEvents()

    def make_dialog(self, text, **kwargs):
        dlg = MessageDialog(self.parent, "FE-Netz", text, **kwargs)
        self.addCleanup(dlg.close)
        dlg.show()
        self.app.processEvents()
        return dlg

    def test_short_and_medium_text_fits(self):
        for text in ("Vorgang abgeschlossen.",
                     "Die Netzverfeinerung ist für dieses Modell noch nicht freigegeben.\n\n"
                     "Sie ist derzeit auf das unveränderte Referenzmodell bruecke_voll.apdl "
                     "beschränkt, da die Knotenbezüge und MASS21-Anbindungen geprüft werden."):
            with self.subTest(text=text):
                dlg = self.make_dialog(text, icon=Icon.Warning)
                icon = dlg.findChild(QLabel, "bridgeMessageIcon")
                self.assertEqual(icon.width(), 40)
                self.assertLess(dlg.message.geometry().left(), 100)
                self.assertLessEqual(dlg.message.geometry().right(), dlg.width() - 10)
                self.assertEqual(dlg.message.toPlainText(), text)
                self.assertEqual(dlg.message.horizontalScrollBar().maximum(), 0)
                self.assertEqual(dlg.message.verticalScrollBar().maximum(), 0)
                self.assertLess(dlg.height(), 280)
                dlg.close()

    def test_long_log_and_paths_are_scrollable(self):
        text = ("FE-Netzprüfung fehlgeschlagen:\n" +
                "C:\\Benutzer\\Test\\" + "A" * 650 + "\\Ergebnis.csv\n" +
                "MAPDL meldet Fehler. Bitte Protokoll prüfen.\n" * 100)
        dlg = self.make_dialog(text, icon=Icon.Critical)
        self.assertEqual(dlg.message.toPlainText(), text)
        self.assertGreater(dlg.message.verticalScrollBar().maximum(), 0)
        self.assertEqual(dlg.message.horizontalScrollBar().maximum(), 0)
        self.assertEqual(dlg.message.wordWrapMode().name, "WrapAtWordBoundaryOrAnywhere")
        self.assertLessEqual(dlg.height(), self.parent.screen().availableGeometry().height())

    def test_choice_cancel_is_safe_and_actual_clicks_return_enum(self):
        choices = ((Button.Yes, "Wechseln"), (Button.No, "Abbrechen"))
        dlg = self.make_dialog("Modell wechseln?", choices=choices, default=Button.No,
                               reject=Button.No, icon=Icon.Question)
        self.assertTrue(dlg.buttons[Button.No].isDefault())
        dlg.reject()
        self.assertEqual(dlg.choice, Button.No)
        dlg = self.make_dialog("Modell wechseln?", choices=choices, default=Button.No,
                               reject=Button.No, icon=Icon.Question)
        dlg.buttons[Button.Yes].click()
        self.assertEqual(dlg.choice, Button.Yes)
        self.assertEqual(plain_message("A < B"), "A < B")

    def test_three_choice_cleanup(self):
        choices = (("safe", "Sicher bereinigen"), ("archive", "Archivieren (RST löschen)"),
                   ("cancel", "Abbrechen"))
        dlg = self.make_dialog("Welche Dateien sollen entfernt werden?", choices=choices,
                               default="cancel", reject="cancel")
        self.assertTrue(dlg.buttons["cancel"].isDefault())
        for button in dlg.buttons.values():
            self.assertLessEqual(button.geometry().right(), dlg.width())
        dlg.buttons["archive"].click()
        self.assertEqual(dlg.choice, "archive")


if __name__ == "__main__":
    unittest.main()

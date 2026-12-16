"""Regression: the same settings inputs must survive all ordinary close paths."""
import ast
import gc
import os
from pathlib import Path
import unittest

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")

try:
    from PySide6.QtCore import Qt, QTimer, Signal
    from PySide6.QtWidgets import (QApplication,QWidget,QDialog,QLineEdit,QCheckBox,
        QFrame,QLabel,QPushButton,QVBoxLayout,QHBoxLayout)
except ModuleNotFoundError as e:
    if e.name not in ("PySide6","PySide6.QtWidgets","PySide6.QtCore"):
        raise
    QApplication=None

ROOT=Path(__file__).resolve().parents[1]


@unittest.skipIf(QApplication is None,"PySide6 unavailable")
class SettingsDialogTests(unittest.TestCase):
    def test_repeat_open_and_close(self):
        app=QApplication.instance() or QApplication([])
        tree=ast.parse((ROOT/"gui.py").read_text(encoding="utf-8"))
        window=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=="BridgeToolWindow")
        method=next(n for n in window.body if isinstance(n,ast.FunctionDef) and n.name=="_show_settings_dialog")
        namespace=globals().copy()
        exec(compile(ast.Module(body=[method],type_ignores=[]),"<settings method>","exec"),namespace)
        class Owner(QWidget):
            result_cleanup_requested=Signal()
            _show_settings_dialog=namespace["_show_settings_dialog"]
            def __init__(self):
                super().__init__()
                self.output_dir_edit=QLineEdit()
                self.auto_cleanup_checkbox=QCheckBox()
                self.keep_db_checkbox=QCheckBox()
                self.keep_out_checkbox=QCheckBox()
                self.locked=False
            def _browse_output_directory(self): pass
            def _apply_dark_title_bar(self, dialog): pass
            def _solver_ui_locked(self): return self.locked
        owner=Owner()
        owner.show()
        observed=[]
        def first():
            observed.append(owner._settings_dialog)
            owner.output_dir_edit.setText("C:/Test/Ergebnisse")
            owner.keep_db_checkbox.setChecked(True)
            owner._settings_dialog.accept()
        QTimer.singleShot(0,first)
        owner._show_settings_dialog()
        gc.collect()
        app.processEvents()
        owner.locked=True
        def second():
            observed.extend([owner._settings_dialog,owner.output_dir_edit.text(),
                             owner.keep_db_checkbox.isChecked(),owner._settings_cleanup_button.isEnabled()])
            owner._settings_dialog.reject()
        QTimer.singleShot(0,second)
        owner._show_settings_dialog()
        owner.locked=False
        def third():
            observed.extend([owner._settings_dialog,owner._settings_cleanup_button.isEnabled()])
            owner._settings_dialog.close()
        QTimer.singleShot(0,third)
        owner._show_settings_dialog()
        self.assertIs(observed[0],observed[1])
        self.assertEqual(observed[2:5],["C:/Test/Ergebnisse",True,False])
        self.assertIs(observed[0],observed[5])
        self.assertTrue(observed[6])
        owner.close()
        owner.deleteLater()

"""Shared parameter inputs: native editors, no accidental wheel changes."""
from PySide6.QtWidgets import QComboBox, QSpinBox, QDoubleSpinBox


def _ignore_wheel(self, event):
    event.ignore()


class NoWheelComboBox(QComboBox):
    """The popup list itself remains scrollable."""
    wheelEvent = _ignore_wheel


# Let Qt own and style its internal editor. Applying a local stylesheet in
# a parentless spinbox constructor can trigger a repolish during reparenting;
# never retain or manipulate that private QLineEdit here.
class NoWheelSpinBox(QSpinBox):
    wheelEvent = _ignore_wheel


class NoWheelDoubleSpinBox(QDoubleSpinBox):
    wheelEvent = _ignore_wheel

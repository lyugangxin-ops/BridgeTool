"""Shared controls for workflow dialogs."""
from PySide6.QtCore import QPointF
from PySide6.QtGui import QColor, QPainter, QPen
from input_controls import NoWheelComboBox, NoWheelDoubleSpinBox


class WorkflowComboBox(NoWheelComboBox):
    """Visible dropdown indicator for the shared workflow stylesheet."""

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor("#444444" if self.isEnabled() else "#AAAAAA"), 1.5))
        x, y = self.width() - 18, self.height() / 2
        painter.drawLine(QPointF(x - 4, y - 2), QPointF(x, y + 2))
        painter.drawLine(QPointF(x, y + 2), QPointF(x + 4, y - 2))
        painter.end()


def themed_spin_box(parent=None):
    return NoWheelDoubleSpinBox(parent)

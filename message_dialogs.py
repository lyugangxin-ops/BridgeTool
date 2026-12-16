"""One size-safe BridgeTool message dialog for all notifications and decisions.

Use real Qt button enums at existing call sites, without relying on the
native QMessageBox's private label/icon layout. Long diagnostics remain
selectable and vertically scrollable; choosing a destructive action still
requires its original explicit confirmation.
"""
from __future__ import annotations

import html
import re

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont, QFontMetrics, QTextOption, QTextDocument
from PySide6.QtWidgets import (
    QApplication, QDialog, QFrame, QHBoxLayout, QLabel, QMessageBox as QtMessageBox,
    QPushButton, QStyle, QTextEdit, QVBoxLayout, QSizePolicy,
)

Button = QtMessageBox.StandardButton
Icon = QtMessageBox.Icon

_STANDARD_LABELS = (
    (Button.Ok, "OK"), (Button.Yes, "Ja"), (Button.No, "Nein"),
    (Button.Cancel, "Abbrechen"), (Button.Close, "Schließen"),
    (Button.Save, "Speichern"), (Button.Discard, "Verwerfen"),
    (Button.Retry, "Erneut versuchen"), (Button.Abort, "Abbrechen"),
    (Button.Ignore, "Ignorieren"), (Button.Apply, "Anwenden"),
    (Button.Open, "Öffnen"), (Button.Reset, "Zurücksetzen"),
    (Button.Help, "Hilfe"), (Button.YesToAll, "Ja, alle"),
    (Button.NoToAll, "Nein, alle"), (Button.SaveAll, "Alle speichern"),
    (Button.RestoreDefaults, "Standardwerte"),
)
_ICONS = {
    Icon.Information: QStyle.StandardPixmap.SP_MessageBoxInformation,
    Icon.Warning: QStyle.StandardPixmap.SP_MessageBoxWarning,
    Icon.Critical: QStyle.StandardPixmap.SP_MessageBoxCritical,
    Icon.Question: QStyle.StandardPixmap.SP_MessageBoxQuestion,
}

def plain_message(text, rich_text=False):
    """Keep diagnostics in plain text, including paths and literal '<'."""
    value = str(text)
    if rich_text:
        value = re.sub(r"(?i)<br\s*/?>", "\n", value)
        value = re.sub(r"(?i)</p\s*>", "\n", value)
        value = re.sub(r"<[^>]+>", "", value)
        value = html.unescape(value)
    return value


class MessageDialog(QDialog):
    def __init__(self, parent, title, text, *, icon=Icon.Information,
                 choices=((Button.Ok, "OK"),), default=Button.Ok,
                 reject=Button.Ok, max_text_width=520, rich_text=False):
        super().__init__(parent)
        self.setObjectName("bridgeMessageDialog")
        self.setWindowTitle(str(title))
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        self.setModal(True)
        self.choice = reject
        self.setFont(QFont("Segoe UI", 10))
        self.setStyleSheet("""
            QDialog#bridgeMessageDialog { background: #FFFFFF; color: #202020; }
            QLabel#bridgeMessageIcon {
                background: transparent; border: none; padding: 0;
                min-width: 40px; max-width: 40px; min-height: 40px; max-height: 40px;
            }
            QTextEdit#bridgeMessageText {
                background: #FFFFFF; color: #202020; border: none; padding: 0;
                font-size: 13px;
            }
            QDialog#bridgeMessageDialog QPushButton {
                color: #202020; background: #FFFFFF; border: 1px solid #C8C8C8;
                border-radius: 7px; padding: 6px 12px; font-size: 13px;
            }
            QDialog#bridgeMessageDialog QPushButton:hover { background: #F2F2F2; }
            QDialog#bridgeMessageDialog QPushButton:pressed { background: #E5E5E5; }
            QDialog#bridgeMessageDialog QPushButton:default { border-color: #858585; }
        """)
        screen = parent.screen() if parent is not None else QApplication.primaryScreen()
        available = screen.availableGeometry() if screen else None
        screen_width = available.width() if available else 1024
        screen_height = available.height() if available else 768
        # Logical pixels; fit within the current monitor even under DPI scaling.
        max_width = max(260, screen_width - 32)
        width = min(max_width, max(430, min(740, int(max_text_width) + 108)))

        outer = QVBoxLayout(self)
        outer.setContentsMargins(18, 18, 18, 16)
        outer.setSpacing(14)
        content = QHBoxLayout()
        content.setSpacing(12)
        indicator = QLabel(self)
        indicator.setObjectName("bridgeMessageIcon")
        indicator.setFixedSize(40, 40)
        indicator.setAlignment(Qt.AlignTop | Qt.AlignHCenter)
        if icon in _ICONS:
            indicator.setPixmap(self.style().standardIcon(_ICONS[icon]).pixmap(36, 36))
        content.addWidget(indicator, 0, Qt.AlignTop)

        message = QTextEdit(self)
        self.message = message
        message.setObjectName("bridgeMessageText")
        message.setReadOnly(True)
        message.setFrameShape(QFrame.Shape.NoFrame)
        message.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        message.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        message.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        message.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        message.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        message.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        message.setPlainText(plain_message(text, rich_text))
        message.document().setDocumentMargin(1)
        message.ensurePolished()
        # Measure the actual laid-out QTextDocument, not a string length estimate.
        # Reserve a scrollbar width up front so long paths wrap safely too.
        text_width = max(100, width - 36 - 40 - 12 - 18)
        # A standalone document is not resized by the hidden QTextEdit viewport.
        # This avoids its default large size hint leaking into short dialogs.
        measured = QTextDocument()
        measured.setDefaultFont(message.font())
        measured.setDefaultTextOption(message.document().defaultTextOption())
        measured.setDocumentMargin(1)
        measured.setPlainText(message.toPlainText())
        measured.setTextWidth(text_width)
        required = int(measured.size().height() + 10)
        text_height = min(max(48, required), max(100, min(440, screen_height - 230)))
        message.setFixedHeight(text_height)
        content.addWidget(message, 1)
        outer.addLayout(content)

        self.buttons = {}
        # Use a vertical button layout when translations/font/DPI need more space.
        metrics = QFontMetrics(self.font())
        needed_width = sum(max(94, metrics.horizontalAdvance(str(label)) + 42)
                           for _, label in choices) + max(0, len(choices) - 1) * 8
        horizontal = needed_width <= width - 36
        button_row = QHBoxLayout() if horizontal else QVBoxLayout()
        button_row.setSpacing(8)
        if horizontal:
            button_row.addStretch(1)
        for key, label in choices:
            button = QPushButton(str(label), self)
            button.setMinimumHeight(36)
            button.setMinimumWidth(max(94, metrics.horizontalAdvance(str(label)) + 40))
            button.setAutoDefault(False)
            button.clicked.connect(lambda _checked=False, value=key: self._choose(value))
            button_row.addWidget(button)
            self.buttons[key] = button
        outer.addLayout(button_row)
        if default in self.buttons:
            button = self.buttons[default]
            button.setDefault(True)
            button.setAutoDefault(True)
            button.setFocus(Qt.FocusReason.OtherFocusReason)
        self.setFixedWidth(width)
        outer.activate()
        self.setFixedHeight(outer.sizeHint().height())
        # Keep the actual Windows titlebar theming centralized in the main window.
        owner = parent
        while owner is not None:
            method = getattr(owner, "_apply_dark_title_bar", None)
            if callable(method):
                QTimer.singleShot(0, lambda fn=method: fn(self))
                break
            owner = owner.parentWidget()

    def _choose(self, value):
        self.choice = value
        self.accept()


def choose_message(parent, title, text, *, choices, default, reject,
                   icon=Icon.Question, max_text_width=520, rich_text=False):
    dialog = MessageDialog(parent, title, text, choices=tuple(choices), default=default,
                           reject=reject, icon=icon, max_text_width=max_text_width,
                           rich_text=rich_text)
    try:
        dialog.exec()
        return dialog.choice
    finally:
        dialog.deleteLater()


def standard_message(parent, title, text, icon=Icon.Information,
                     buttons=Button.Ok, default_button=Button.NoButton,
                     *, max_text_width=520, rich_text=False):
    choices = tuple((key, label) for key, label in _STANDARD_LABELS if buttons & key)
    if not choices:
        choices = ((Button.Ok, "OK"),)
    keys = [key for key, _ in choices]
    if len(keys) == 1:
        reject = keys[0]
    else:
        reject = next((key for key in (Button.Cancel, Button.No, Button.Close, Button.Abort)
                       if key in keys), Button.NoButton)
    default = default_button if default_button in keys else (reject if reject in keys else keys[0])
    return choose_message(parent, title, text, choices=choices, default=default, reject=reject,
                          icon=icon, max_text_width=max_text_width, rich_text=rich_text)


class MessageBox(QtMessageBox):
    """BridgeTool-compatible static API. Enum values are native Qt values."""
    @staticmethod
    def information(parent, title, text, buttons=Button.Ok, defaultButton=Button.NoButton):
        return standard_message(parent, title, text, Icon.Information, buttons, defaultButton)

    @staticmethod
    def warning(parent, title, text, buttons=Button.Ok, defaultButton=Button.NoButton):
        return standard_message(parent, title, text, Icon.Warning, buttons, defaultButton)

    @staticmethod
    def critical(parent, title, text, buttons=Button.Ok, defaultButton=Button.NoButton):
        return standard_message(parent, title, text, Icon.Critical, buttons, defaultButton)

    @staticmethod
    def question(parent, title, text, buttons=Button.Yes | Button.No, defaultButton=Button.NoButton):
        return standard_message(parent, title, text, Icon.Question, buttons, defaultButton)

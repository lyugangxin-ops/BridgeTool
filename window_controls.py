"""Consistent native title bars for full-size BridgeTool windows."""
from PySide6.QtCore import QEvent, QObject, QTimer, Qt, QSettings


def native_window_controls(dialog, *, independent=False):
    """Set native caption controls before the first show; keep QObject ownership.

    Independent windows remain parent-owned but use the normal top-level window
    type. Modal forms keep their existing modality and accept/reject semantics.
    """
    W = Qt.WindowType
    flags = dialog.windowFlags()
    if independent:
        flags = (flags & ~W.WindowType_Mask) | W.Window
    flags = (flags & ~W.WindowContextHelpButtonHint & ~W.MSWindowsFixedSizeDialogHint
             & ~W.FramelessWindowHint)
    flags |= (W.CustomizeWindowHint | W.WindowTitleHint | W.WindowSystemMenuHint
              | W.WindowMinimizeButtonHint | W.WindowMaximizeButtonHint | W.WindowCloseButtonHint)
    dialog.setWindowFlags(flags)


class _HideOnMinimize(QObject):
    """Hide a modeless window after native minimize, retaining its Qt ownership."""

    def __init__(self, dialog):
        super().__init__(dialog)
        self.dialog = dialog
        self.restore_state = Qt.WindowState.WindowNoState
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._finish_minimize)
        dialog.installEventFilter(self)

    def eventFilter(self, watched, event):
        if watched is self.dialog and event.type() == QEvent.Type.WindowStateChange:
            if self.dialog.isMinimized():
                self.restore_state = (event.oldState() & ~Qt.WindowState.WindowMinimized
                                      & ~Qt.WindowState.WindowActive)
                # Run after Qt has processed the native state transition.
                self.timer.start(0)
        return super().eventFilter(watched, event)

    def _finish_minimize(self):
        if not self.dialog.isMinimized():
            return  # Already restored before the deferred event arrived.
        self.dialog.hide()
        # Clear the minimized state while hidden, so the original entry point
        # can use show() and restore the previous normal/maximized geometry.
        self.dialog.setWindowState(self.restore_state)


def hide_on_native_minimize(dialog):
    """Opt in only for persistent modeless dialogs with a reopen entry point."""
    if not hasattr(dialog, '_native_minimize_filter'):
        dialog._native_minimize_filter = _HideOnMinimize(dialog)
    return dialog._native_minimize_filter


class _RememberGeometry(QObject):
    """Store geometry only, not analysis or rendering parameters."""
    def __init__(self, dialog, key):
        super().__init__(dialog)
        self.dialog=dialog; self.key='layout/windows/'+key
        self.settings=QSettings('BridgeTool','BridgeTool')
        saved=self.settings.value(self.key)
        if saved is not None:
            try: dialog.restoreGeometry(saved)
            except (TypeError,RuntimeError): pass
        self.timer=QTimer(self); self.timer.setSingleShot(True); self.timer.setInterval(350)
        self.timer.timeout.connect(self.save)
        dialog.installEventFilter(self)

    def save(self):
        if not self.dialog.isMinimized(): self.settings.setValue(self.key,self.dialog.saveGeometry())

    def eventFilter(self, watched, event):
        if watched is self.dialog:
            if event.type() in (QEvent.Type.Move,QEvent.Type.Resize,QEvent.Type.WindowStateChange):
                self.timer.start()
            elif event.type() in (QEvent.Type.Hide,QEvent.Type.Close): self.save()
        return super().eventFilter(watched,event)


def remember_window_geometry(dialog,key):
    dialog._remember_geometry=_RememberGeometry(dialog,key)


def restore_window(dialog):
    """Reopen an existing modeless window without recreating its task state."""
    if dialog.isMinimized():
        dialog.showNormal()
    else:
        dialog.show()
    dialog.raise_()
    dialog.activateWindow()

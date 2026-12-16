"""Responsive Qt modal preview; only reads saved results in a child process."""
from pathlib import Path
from runtime_paths import project_root, worker_command
from collections import OrderedDict
from PySide6.QtCore import QProcess, QTimer, Qt, QTemporaryDir
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget, QSizePolicy


class ModalPreviewWidget(QWidget):
    def __init__(self,parent=None):
        super().__init__(parent)
        layout=QVBoxLayout(self); layout.setContentsMargins(8,8,8,8)
        self.image=QLabel('Eigenform auswählen'); self.image.setAlignment(Qt.AlignCenter)
        self.image.setWordWrap(True); self.image.setMinimumSize(1,1)
        self.image.setSizePolicy(QSizePolicy.Ignored,QSizePolicy.Ignored)
        self.image.setStyleSheet('background: white; color: #333;')
        layout.addWidget(self.image,1)
        self.status=QLabel(''); self.status.setWordWrap(True); layout.addWidget(self.status)
        self._pixmap=None; self._cache=OrderedDict(); self._wanted=None; self._running=None
        self._temp=QTemporaryDir(); self._process=QProcess(self)
        self._process.setWorkingDirectory(str(project_root()))
        self._process.finished.connect(self._finished); self._process.errorOccurred.connect(self._error)
        self._delay=QTimer(self); self._delay.setSingleShot(True); self._delay.setInterval(180); self._delay.timeout.connect(self._start)
        self._timeout=QTimer(self); self._timeout.setSingleShot(True); self._timeout.setInterval(90000); self._timeout.timeout.connect(self._timed_out)
        self._timedout=False

    def _message(self,text):
        self._pixmap=None; self.image.clear(); self.image.setText(text); self.status.clear()

    def clear_preview(self,text='Eigenform auswählen'):
        self._wanted=None; self._delay.stop(); self._message(text)
        if self._process.state()!=QProcess.NotRunning: self._process.kill()

    def request(self,rst,mode,frequency):
        try:
            p=Path(rst).resolve(); st=p.stat()
            key=(str(p),st.st_size,st.st_mtime_ns,int(mode),float(frequency))
        except OSError as exc:
            self.clear_preview(str(exc)); return
        if key==self._wanted and (self._pixmap is not None or self._running==key or self._delay.isActive()):return
        self._wanted=key
        if key in self._cache:
            self._display(self._cache[key]); self._cache.move_to_end(key); return
        self._message(f'Eigenform {mode} wird aus der RST gelesen …')
        self._delay.start()
        if self._process.state()!=QProcess.NotRunning and self._running!=key:
            self._process.kill()

    def _start(self):
        key=self._wanted
        if key is None or self._process.state()!=QProcess.NotRunning or key in self._cache:return
        if not self._temp.isValid(): self._message('Temporärer Ordner nicht verfügbar.');return
        self._running=key; self._timedout=False
        self._target=Path(self._temp.path())/'preview.png'; self._target.unlink(missing_ok=True)
        program, args = worker_command('models.modal_preview',key[0],str(key[3]),str(key[4]),str(self._target))
        self._process.start(program,args)
        self._timeout.start()

    def _finished(self,code,exit_status):
        self._timeout.stop(); key=self._running; self._running=None
        err=bytes(self._process.readAllStandardError()).decode('utf-8',errors='replace').strip()
        self._process.readAllStandardOutput()
        if key==self._wanted and key is not None:
            pix=QPixmap(str(self._target)) if code==0 and exit_status==QProcess.NormalExit else QPixmap()
            if not pix.isNull():
                self._cache[key]=pix
                while len(self._cache)>12:self._cache.popitem(last=False)
                self._display(pix)
            else:
                self._message('Eigenform konnte nicht angezeigt werden.\n'+('Zeitlimit erreicht.' if self._timedout else (err[-700:] or 'DPF-Vorschau fehlgeschlagen.'))+'\nMAPDL-Anzeige weiterhin verfügbar.')
        elif self._wanted is not None and self._wanted not in self._cache:
            self._delay.start()

    def _error(self,error):
        if error==QProcess.FailedToStart:
            self._timeout.stop(); self._running=None; self._message('Python/DPF-Vorschau konnte nicht gestartet werden.')

    def _timed_out(self):
        self._timedout=True; self._process.kill()

    def _display(self,pix):
        self._pixmap=pix; self.status.setText('RST-Vorschau · normierte Balkenmittellinien (keine Querschnittsdarstellung)'); self._fit()

    def _fit(self):
        if self._pixmap is not None:
            self.image.setPixmap(self._pixmap.scaled(self.image.size(),Qt.KeepAspectRatio,Qt.SmoothTransformation))

    def resizeEvent(self,event):
        super().resizeEvent(event); self._fit()

    def shutdown(self):
        self.clear_preview()
        if self._process.state()!=QProcess.NotRunning:
            self._process.kill(); self._process.waitForFinished(1000)

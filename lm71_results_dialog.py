"""Read-only result browser for the report ribbon; no solver controls."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QHeaderView, QHBoxLayout,
    QLabel, QPushButton, QTabWidget, QTableWidget, QTableWidgetItem, QVBoxLayout)
from input_controls import NoWheelComboBox
from models.lm71_saved_results import HEADERS, TABS, saved_runs, run_label


class LM71ResultsDialog(QDialog):
    def __init__(self, parent, output):
        super().__init__(parent)
        self.setObjectName('workflowDialog')
        self.setWindowTitle('Dynamische Beiwerte · Ergebnisse')
        from window_controls import native_window_controls
        native_window_controls(self, independent=True)
        self.setWindowModality(Qt.WindowModality.NonModal)
        area = self.screen().availableGeometry()
        self.resize(min(1080, area.width()-40), min(480, area.height()-70))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(6)
        self.runs, invalid = saved_runs(output)
        self.selector = NoWheelComboBox()
        for path, summary, _, _ in self.runs:
            self.selector.addItem(run_label(path, summary))
            self.selector.setItemData(self.selector.count()-1, str(path), Qt.ItemDataRole.ToolTipRole)
        if len(self.runs) > 1:
            row = QHBoxLayout()
            row.addWidget(QLabel('Ergebnis'))
            row.addWidget(self.selector, 1)
            layout.addLayout(row)
        else:
            self.selector.hide()
        self.tabs = QTabWidget()
        self.tabs.setObjectName('lm71ResultTabs')
        self.tabs.setStyleSheet('''
            QTabWidget#lm71ResultTabs::pane { border: 1px solid #b7bec6; background: #ffffff; }
            QTabWidget#lm71ResultTabs QTabBar::tab { background: #eeeeee; color: #222222; padding: 6px 12px; border: 1px solid #c8c8c8; margin-right: 2px; border-top-left-radius: 4px; border-top-right-radius: 4px; }
            QTabWidget#lm71ResultTabs QTabBar::tab:selected { background: #ffffff; font-weight: bold; border-bottom-color: #ffffff; }
        ''')
        self.tables = []
        for title, headers in zip(TABS, HEADERS):
            table = QTableWidget(0, len(headers))
            table.setHorizontalHeaderLabels(headers)
            table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch if len(headers)==5 else QHeaderView.ResizeMode.ResizeToContents)
            table.horizontalHeader().setStretchLastSection(True)
            table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
            table.setAlternatingRowColors(True)
            table.verticalHeader().hide()
            self.tabs.addTab(table, title)
            self.tables.append(table)
        layout.addWidget(self.tabs, 1)
        self.notice = QLabel()
        self.notice.setWordWrap(True)
        layout.addWidget(self.notice)
        footer = QHBoxLayout()
        footer.addStretch()
        close = QPushButton('Schließen')
        close.clicked.connect(self.accept)
        footer.addWidget(close)
        layout.addLayout(footer)
        self.invalid = invalid
        self.selector.currentIndexChanged.connect(self._display)
        self._display(0)

    def _display(self, index):
        if not 0 <= index < len(self.runs):
            self.notice.setText('Keine gespeicherten LM71-Ergebnisse verfügbar.' + (f' {self.invalid} Datei(en) nicht lesbar.' if self.invalid else ''))
            return
        path, summary, groups, _ = self.runs[index]
        for table, rows in zip(self.tables, groups):
            table.setRowCount(len(rows))
            for i, row in enumerate(rows):
                for j, value in enumerate(row):
                    item = QTableWidgetItem(value)
                    item.setToolTip(value)
                    table.setItem(i, j, item)
        self.setToolTip(str(path))
        warnings = list(summary.get('uz_warnings') or []) + list(summary.get('section_warnings') or [])
        if warnings or self.invalid:
            self.notice.setText(' · '.join(filter(None, (f'{len(warnings)} Lesehinweis(e)' if warnings else '', f'{self.invalid} Datei(en) nicht lesbar' if self.invalid else ''))))
            self.notice.setToolTip('\n'.join(map(str, warnings)))
            self.notice.show()
        else:
            self.notice.hide()

"""Единые QSS-стили интерфейса PlayTorr."""

from __future__ import annotations

APP_QSS = """
QMainWindow, QDialog {
    background: #0d0e11;
    color: #f2f4f8;
    font-family: "Segoe UI", system-ui, sans-serif;
}
QLabel {
    color: #f2f4f8;
}
QLineEdit {
    background: #0b0c0f;
    color: #f2f4f8;
    border: 1px solid rgba(255,255,255,0.14);
    border-radius: 6px;
    padding: 0 12px;
    height: 38px;
    font-size: 13px;
    selection-background-color: rgba(6,182,212,0.35);
}
QLineEdit:focus {
    border-color: rgba(255,255,255,0.42);
    background: #0f1115;
}
QLineEdit#startInput {
    background: #0d0e11;
    border: 1px solid #2a2e36;
    border-radius: 10px;
    padding: 0 14px;
    min-height: 44px;
    font-size: 13px;
}
QLineEdit#startInput:focus {
    border-color: #5ab0ff;
    background: #101217;
}
QPushButton {
    background: rgba(255,255,255,0.06);
    color: #f2f4f8;
    border: 1px solid rgba(255,255,255,0.14);
    border-radius: 6px;
    padding: 6px 14px;
    font-size: 13px;
    font-weight: 600;
}
QPushButton:hover {
    background: rgba(255,255,255,0.13);
    border-color: rgba(255,255,255,0.28);
    color: #ffffff;
}
QPushButton:pressed {
    background: rgba(255,255,255,0.04);
}
QPushButton:focus {
    border-color: #5ab0ff;
    outline: none;
}
QPushButton:disabled {
    color: #5a606c;
    background: transparent;
    border-color: rgba(255,255,255,0.05);
}
QPushButton#primaryBtn {
    background: #5ab0ff;
    border: 1px solid #5ab0ff;
    color: #0d0e11;
    border-radius: 10px;
    padding: 0 18px;
    font-weight: 700;
}
QPushButton#primaryBtn:hover {
    background: #7cc2ff;
    border-color: #7cc2ff;
    color: #0d0e11;
}
QPushButton#primaryBtn:pressed {
    background: #469de8;
    border-color: #469de8;
}
QPushButton#primaryBtn:focus {
    border: 2px solid #f2f4f8;
    outline: none;
}
QPushButton#actionTileBtn {
    background: rgba(255,255,255,0.05);
    border: 1px solid #2a2e36;
    border-radius: 10px;
    color: #f2f4f8;
    padding: 0 16px;
    font-size: 13px;
    font-weight: 600;
}
QPushButton#actionTileBtn:hover {
    background: rgba(255,255,255,0.10);
    border-color: #3e4451;
    color: #ffffff;
}
QPushButton#actionTileBtn:pressed {
    background: rgba(255,255,255,0.04);
}
QPushButton#actionTileBtn:focus {
    border-color: #5ab0ff;
    background: rgba(90,176,255,0.10);
    outline: none;
}
QPushButton#filterChip {
    background: rgba(255,255,255,0.05);
    border: 1px solid rgba(255,255,255,0.12);
    border-radius: 13px;
    color: #b8bfc9;
    padding: 2px 11px;
    min-height: 24px;
    font-size: 11px;
    font-weight: 600;
}
QPushButton#filterChip:hover {
    background: rgba(255,255,255,0.10);
    border-color: rgba(255,255,255,0.24);
    color: #f2f4f8;
}
QPushButton#filterChip:checked {
    background: rgba(56,189,248,0.18);
    border-color: rgba(56,189,248,0.55);
    color: #e0f2fe;
}
QPushButton#filterChip:focus {
    border-color: #5ab0ff;
    outline: none;
}
QPushButton#dangerBtn {
    background: rgba(239,68,68,0.12);
    border: 1px solid rgba(239,68,68,0.34);
    border-radius: 6px;
    color: #fca5a5;
}
QPushButton#dangerBtn:hover {
    background: rgba(239,68,68,0.22);
    border-color: rgba(239,68,68,0.58);
    color: #fee2e2;
}
QPushButton#dangerBtn:focus {
    border-color: #f87171;
    outline: none;
}
QPushButton#iconBtn {
    background: transparent;
    border: 1px solid transparent;
    border-radius: 9px;
    padding: 0;
    min-width: 34px;
    max-width: 34px;
    min-height: 34px;
    max-height: 34px;
}
QPushButton#iconBtn:hover {
    background: rgba(255,255,255,0.11);
    border-color: rgba(255,255,255,0.09);
}
QPushButton#iconBtn:pressed {
    background: rgba(255,255,255,0.06);
}
QPushButton#iconBtn:focus {
    border-color: #5ab0ff;
    background: rgba(90,176,255,0.12);
    outline: none;
}
QPushButton#iconBtn:disabled {
    background: transparent;
    border-color: transparent;
}
QFrame#sectionCard {
    background: #16181d;
    border: 1px solid #2a2e36;
    border-radius: 12px;
}
QFrame#continueCard {
    background: #16181d;
    border: 1px solid #2a2e36;
    border-radius: 14px;
}
QFrame#emptyDropZone {
    background: #16181d;
    border: 2px dashed #2a2e36;
    border-radius: 14px;
}
QFrame#emptyDropZone:hover {
    background: #191c22;
    border-color: rgba(90, 176, 255, 0.55);
}
QProgressBar#continueProg {
    background: rgba(255,255,255,0.12);
    border: none;
    border-radius: 2px;
    min-height: 5px;
    max-height: 5px;
}
QProgressBar#continueProg::chunk {
    background: #5ab0ff;
    border-radius: 2px;
}
QListWidget {
    background: transparent;
    color: #eef2f7;
    border: none;
    outline: none;
    padding: 2px;
}
QListWidget#historyList:focus {
    border: 1px solid rgba(90,176,255,0.55);
    border-radius: 10px;
}
QListWidget#historyList::item {
    background: #14161a;
    border: 1px solid rgba(255,255,255,0.09);
    border-radius: 8px;
    margin-bottom: 6px;
    padding: 0;
    color: transparent;
}
QListWidget#historyList::item:hover {
    background: #1b1e24;
    border-color: rgba(255,255,255,0.24);
}
QListWidget#historyList::item:selected {
    background: #20242c;
    border-color: rgba(255,255,255,0.36);
}
QListWidget#episodePickerList::item {
    background: #14161a;
    border: 1px solid rgba(255,255,255,0.09);
    border-radius: 8px;
    margin-bottom: 6px;
    padding: 0;
    color: #f2f4f8;
}
QListWidget#episodePickerList::item:hover {
    background: #1b1e24;
    border-color: rgba(255,255,255,0.24);
}
QListWidget#episodePickerList::item:selected {
    background: #20242c;
    border-color: rgba(255,255,255,0.44);
}
QProgressBar#cardProg {
    background: rgba(255,255,255,0.14);
    border: none;
    border-radius: 1px;
    max-height: 3px;
    min-height: 3px;
}
QProgressBar#cardProg::chunk {
    background: #f2f4f8;
    border-radius: 1px;
}
QProgressBar#quotaBar {
    background: rgba(255,255,255,0.10);
    border: none;
    border-radius: 3px;
    max-height: 6px;
    min-height: 6px;
}
QProgressBar#quotaBar::chunk {
    background: #38bdf8;
    border-radius: 3px;
}
QComboBox, QSpinBox {
    background: #0b0c0f;
    color: #f2f4f8;
    border: 1px solid rgba(255,255,255,0.14);
    border-radius: 6px;
    padding: 0 10px;
    min-height: 32px;
    font-size: 13px;
}
QComboBox:hover, QSpinBox:hover {
    border-color: rgba(255,255,255,0.28);
}
QComboBox:focus, QSpinBox:focus {
    border-color: rgba(255,255,255,0.42);
    background: #0f1115;
}
QComboBox::drop-down {
    border: none;
    width: 24px;
}
QComboBox QAbstractItemView {
    background: #14161a;
    color: #f2f4f8;
    border: 1px solid rgba(255,255,255,0.18);
    selection-background-color: rgba(56,189,248,0.28);
    selection-color: #ffffff;
    outline: none;
}
QScrollBar:vertical {
    background: transparent;
    width: 6px;
    margin: 4px 1px 4px 0;
}
QScrollBar::handle:vertical {
    background: rgba(148,163,184,0.32);
    min-height: 28px;
    border-radius: 3px;
}
QScrollBar::handle:vertical:hover {
    background: rgba(148,163,184,0.55);
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
    background: transparent;
    height: 0;
}
QScrollBar:horizontal {
    height: 0;
    background: transparent;
}
QCheckBox {
    color: #e6e9ef;
    spacing: 8px;
    font-size: 13px;
}
QCheckBox::indicator {
    width: 16px;
    height: 16px;
    border-radius: 4px;
    border: 1px solid rgba(255,255,255,0.24);
    background: #0b0c0f;
}
QCheckBox::indicator:hover {
    border-color: rgba(255,255,255,0.50);
}
QCheckBox::indicator:checked {
    background: #06b6d4;
    border-color: #22d3ee;
}
QToolTip {
    background: #14161a;
    color: #f2f4f8;
    border: 1px solid rgba(255,255,255,0.18);
    border-radius: 6px;
    padding: 5px 9px;
    font-size: 12px;
}
"""

MENU_QSS = (
    "QMenu { background: #14161a; color: #f2f4f8; border: 1px solid rgba(255,255,255,0.16); padding: 4px; }"
    "QMenu::item { padding: 6px 18px 6px 12px; border-radius: 4px; }"
    "QMenu::item:selected { background: rgba(56,189,248,0.25); color: #ffffff; }"
    "QMenu::separator { height: 1px; background: rgba(255,255,255,0.10); margin: 4px 8px; }"
)
_MENU_QSS = MENU_QSS

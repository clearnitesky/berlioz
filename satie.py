#!/usr/bin/env python3
"""Satie: write LilyPond exercises with the sheet music beside them.

    satie [FILE.ly]

Preview (Ctrl+Return or F5) saves the file and rebuilds the music. The house
style comes from the book the file belongs to: the nearest folder above it
with a book.toml. F11 shows only the music, for playing from.

The editing area, find bar and dark mode are taken from Edith.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import (
    QEvent, QProcess, QProcessEnvironment, QRect, QRegularExpression, QSettings, QSize,
    Qt, QTimer, Signal,
)
from PySide6.QtGui import (
    QAction, QColor, QFontDatabase, QIcon, QImage, QKeySequence, QPainter,
    QPalette, QShortcut, QSyntaxHighlighter, QTextCharFormat, QTextCursor, QTextDocument,
)
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QFileDialog, QGridLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMainWindow, QMessageBox, QPlainTextEdit, QPushButton, QScrollArea,
    QSplitter, QStyle, QVBoxLayout, QWidget,
)

import berlioz_core as core

APP_NAME = "Satie"
DPI = 300               # sharp enough for a full-screen page
FILE_FILTER = "LilyPond files (*.ly *.ily);;All files (*)"


# ---------------------------------------------------------------------------
# Syntax highlighting
# ---------------------------------------------------------------------------
LILYPOND = re.compile(
    r"""
    (?P<open>%\{)
   |(?P<comment>%.*)
   |(?P<string>"(?:[^"\\]|\\.)*"?)
   |(?P<keyword>\\[A-Za-z]+)
   |(?P<special>\#+['\w.-]*)
   |(?P<note>(?<![\w\\])(?:[a-g](?:isis|eses|is|es|ss|ff|s|f)?[',]*[!?]?|[rRsq])\d*\.*(?!\w))
   |(?P<number>\b\d+\.*)
    """, re.X)

COLOURS = {                 # name: (dark, light)
    "keyword": ("#cc99cd", "#8250df"),
    "string":  ("#a5d68a", "#1a7f37"),
    "comment": ("#7f8c8d", "#6e7781"),
    "number":  ("#f0a868", "#b35900"),
    "special": ("#e06c75", "#cf222e"),
    "note":    ("#61afef", "#0969da"),
}


def is_dark():
    return QApplication.palette().base().color().lightness() < 128


class Highlighter(QSyntaxHighlighter):
    def __init__(self, document, dark):
        super().__init__(document)
        self.fmts = {}
        for name, (d, l) in COLOURS.items():
            f = QTextCharFormat()
            f.setForeground(QColor(d if dark else l))
            f.setFontItalic(name == "comment")
            self.fmts[name] = f

    def _block_comment(self, text, start, search_from):
        end = text.find("%}", search_from)
        self.setCurrentBlockState(1 if end < 0 else 0)
        stop = len(text) if end < 0 else end + 2
        self.setFormat(start, stop - start, self.fmts["comment"])
        return stop

    def highlightBlock(self, text):
        self.setCurrentBlockState(0)
        pos = self._block_comment(text, 0, 0) if self.previousBlockState() == 1 else 0
        while m := LILYPOND.search(text, pos):
            if m.lastgroup == "open":
                pos = self._block_comment(text, m.start(), m.end())
            else:
                self.setFormat(m.start(), m.end() - m.start(), self.fmts[m.lastgroup])
                pos = m.end()


def dark_palette():
    R, G = QPalette.ColorRole, QPalette.ColorGroup
    p = QPalette()
    for role, rgb in {
        R.Window: (45, 45, 45), R.WindowText: (220, 220, 220),
        R.Base: (30, 30, 30), R.AlternateBase: (45, 45, 45),
        R.Text: (220, 220, 220), R.PlaceholderText: (130, 130, 130),
        R.Button: (55, 55, 55), R.ButtonText: (220, 220, 220),
        R.ToolTipBase: (55, 55, 55), R.ToolTipText: (220, 220, 220),
        R.BrightText: (255, 80, 80), R.Link: (90, 160, 230),
        R.Highlight: (60, 110, 170), R.HighlightedText: (255, 255, 255),
    }.items():
        p.setColor(role, QColor(*rgb))
    for role in (R.WindowText, R.Text, R.ButtonText):
        p.setColor(G.Disabled, role, QColor(120, 120, 120))
    return p


def local_paths(mime):
    """Existing local files listed in a drag's mime data (folders are skipped)."""
    if not mime.hasUrls():
        return []
    paths = [u.toLocalFile() for u in mime.urls() if u.isLocalFile()]
    return [p for p in paths if os.path.isfile(p)]


class LineNumberArea(QWidget):
    def __init__(self, editor):
        super().__init__(editor)
        self.editor = editor

    def sizeHint(self):
        return QSize(self.editor.line_number_width(), 0)

    def paintEvent(self, event):
        self.editor.paint_line_numbers(event)


class CodeEdit(QPlainTextEdit):
    filesDropped = Signal(list)         # local file paths dropped on the text

    def __init__(self):
        super().__init__()
        self.show_numbers = True
        self.number_area = LineNumberArea(self)
        self.blockCountChanged.connect(self.update_margin)
        self.updateRequest.connect(self.update_number_area)
        self.cursorPositionChanged.connect(lambda: self.number_area.update())
        self.update_margin()

    def set_line_numbers(self, on):
        self.show_numbers = bool(on)
        self.update_margin()

    def line_number_width(self):
        if not self.show_numbers:
            return 0
        digits = max(3, len(str(self.blockCount())))
        return 14 + self.fontMetrics().horizontalAdvance("9") * digits

    def update_margin(self, *_):
        w = self.line_number_width()
        self.setViewportMargins(w, 0, 0, 0)
        self.number_area.setVisible(self.show_numbers)
        self._place_area()

    def _place_area(self):
        cr = self.contentsRect()
        self.number_area.setGeometry(
            QRect(cr.left(), cr.top(), self.line_number_width(), cr.height()))

    def update_number_area(self, rect, dy):
        if dy:
            self.number_area.scroll(0, dy)
        else:
            self.number_area.update(0, rect.y(), self.number_area.width(), rect.height())
        if rect.contains(self.viewport().rect()):
            self.update_margin()

    # Dropping files opens them instead of pasting their names as text.
    def dragEnterEvent(self, event):
        if local_paths(event.mimeData()):
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event):
        if local_paths(event.mimeData()):
            event.acceptProposedAction()
        else:
            super().dragMoveEvent(event)

    def dropEvent(self, event):
        paths = local_paths(event.mimeData())
        if paths:
            event.acceptProposedAction()
            self.filesDropped.emit(paths)
        else:
            super().dropEvent(event)

    def keyPressEvent(self, event):
        # Home/End: start/end of the current line (Shift extends the selection);
        # Ctrl+Home/End: start/end of the document.
        key = event.key()
        mods = event.modifiers()
        if (key in (Qt.Key_Home, Qt.Key_End)
                and not (mods & (Qt.AltModifier | Qt.MetaModifier))):
            ctrl = bool(mods & Qt.ControlModifier)
            op = QTextCursor.MoveOperation
            if key == Qt.Key_Home:
                move = op.Start if ctrl else op.StartOfLine
            else:
                move = op.End if ctrl else op.EndOfLine
            mode = (QTextCursor.MoveMode.KeepAnchor if mods & Qt.ShiftModifier
                    else QTextCursor.MoveMode.MoveAnchor)
            cur = self.textCursor()
            cur.movePosition(move, mode)
            self.setTextCursor(cur)
            self.ensureCursorVisible()
            return
        super().keyPressEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._place_area()

    def changeEvent(self, event):
        super().changeEvent(event)
        # zooming changes the font, so the gutter width has to follow
        if event.type() == QEvent.FontChange and hasattr(self, "number_area"):
            self.update_margin()

    def paint_line_numbers(self, event):
        painter = QPainter(self.number_area)
        pal = self.palette()
        dim = pal.placeholderText().color()
        painter.fillRect(event.rect(), pal.window().color())
        w = self.number_area.width()
        painter.setPen(dim)
        painter.drawLine(w - 1, event.rect().top(), w - 1, event.rect().bottom())

        block = self.firstVisibleBlock()
        n = block.blockNumber()
        current = self.textCursor().blockNumber()
        top = round(self.blockBoundingGeometry(block).translated(self.contentOffset()).top())
        bottom = top + round(self.blockBoundingRect(block).height())
        fh = self.fontMetrics().height()
        while block.isValid() and top <= event.rect().bottom():
            if block.isVisible() and bottom >= event.rect().top():
                painter.setPen(pal.text().color() if n == current else dim)
                painter.drawText(0, top, w - 7, fh, Qt.AlignRight, str(n + 1))
            block = block.next()
            top = bottom
            bottom = top + round(self.blockBoundingRect(block).height())
            n += 1


class FindBar(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.find_edit = QLineEdit()
        self.find_edit.setPlaceholderText("Find")
        self.replace_edit = QLineEdit()
        self.replace_edit.setPlaceholderText("Replace with")
        self.prev_btn = QPushButton("Previous")
        self.next_btn = QPushButton("Next")
        self.case_box = QCheckBox("Match case")
        self.word_box = QCheckBox("Whole word")
        self.regex_box = QCheckBox("Regex")
        self.close_btn = QPushButton("Close")
        self.replace_btn = QPushButton("Replace")
        self.replace_all_btn = QPushButton("Replace All")
        for b in (self.prev_btn, self.next_btn, self.close_btn,
                  self.replace_btn, self.replace_all_btn):
            b.setAutoDefault(False)

        replace_label = QLabel("Replace:")
        g = QGridLayout(self)
        g.setContentsMargins(6, 4, 6, 4)
        g.addWidget(QLabel("Find:"), 0, 0)
        g.addWidget(self.find_edit, 0, 1)
        g.addWidget(self.prev_btn, 0, 2)
        g.addWidget(self.next_btn, 0, 3)
        g.addWidget(self.case_box, 0, 4)
        g.addWidget(self.word_box, 0, 5)
        g.addWidget(self.regex_box, 0, 6)
        g.addWidget(self.close_btn, 0, 7)
        g.addWidget(replace_label, 1, 0)
        g.addWidget(self.replace_edit, 1, 1)
        g.addWidget(self.replace_btn, 1, 2)
        g.addWidget(self.replace_all_btn, 1, 3)
        g.setColumnStretch(1, 1)
        self._replace_widgets = [replace_label, self.replace_edit,
                                 self.replace_btn, self.replace_all_btn]

        esc = QShortcut(QKeySequence("Escape"), self)
        esc.setContext(Qt.WidgetWithChildrenShortcut)
        esc.activated.connect(self.close_btn.click)
        self.hide()

    def set_replace_visible(self, on):
        for w in self._replace_widgets:
            w.setVisible(on)


# ---------------------------------------------------------------------------
# What LilyPond said
# ---------------------------------------------------------------------------
@dataclass
class Message:
    text: str
    error: bool
    file: Path | None = None
    line: int = 0
    col: int = 0
    code: str = ""          # the line of music it's about


MESSAGE = re.compile(
    r"^(?:(?P<file>.+?):(?P<line>\d+)(?::(?P<col>\d+))?: )?"
    r"(?P<kind>fatal error|programming error|error|warning): (?P<text>.*)$")


def parse_log(log: str, cwd: Path) -> list[Message]:
    lines = log.splitlines()
    out: list[Message] = []
    for i, line in enumerate(lines):
        # "Interpreting music...[8]" can share a line with a message
        m = MESSAGE.match(line)
        if not m:
            m = re.search(r"(?:error|warning): .*$", line)
            if m:
                out.append(Message(m.group(0), m.group(0).startswith("error")))
            continue
        text = m["text"]
        if "no \\version statement" in text:
            continue
        msg = Message(text, "error" in m["kind"])
        if m["file"]:
            msg.file = cwd / m["file"]
            msg.line, msg.col = int(m["line"]), int(m["col"] or 0)
            # LilyPond prints the code split in two at the problem
            code = " ".join(" ".join(lines[i + 1:i + 3]).split())
            msg.code = code if msg.col and not code.startswith("(search path") else ""
        out.append(msg)
    if len(out) > 1:        # only says that the errors above happened
        out = [m for m in out if not m.text.startswith("failed files")]
    return out


# ---------------------------------------------------------------------------
# Building the music in the background
# ---------------------------------------------------------------------------
@dataclass
class Result:
    source: Path
    ok: bool
    images: list[QImage]
    messages: list[Message]
    seconds: float


def book_root(path: Path) -> Path | None:
    try:
        return core.find_root(path.parent)
    except core.BerliozError:
        return None


def lilypond_args(source: Path, root: Path | None, out: Path) -> list[str]:
    """Berlioz's own settings, but only PNGs and at a higher resolution."""
    skip = ("-dseparate-page-formats", "-dresolution")
    args = [f for f in core.LILY_FLAGS if not f.startswith(skip)]
    args += ["-dseparate-page-formats=png", f"-dresolution={DPI}"]
    if root:
        args += ["-I", str(root / core.STYLE_DIR)]
    return [*args, "-I", str(source.parent), "-o", str(out), str(source)]


class Builder(QWidget):
    """Runs LilyPond on one file at a time; a new build replaces a running one."""
    done = Signal(object)           # Result

    def __init__(self, parent):
        super().__init__(parent)
        self.hide()
        self.tmp = Path(tempfile.mkdtemp(prefix="satie-"))
        self.proc = None
        self.count = 0

    def start(self, source: Path, root: Path | None):
        self.stop()
        self.count += 1
        folder = self.tmp / str(self.count)
        folder.mkdir()
        cwd = root or source.parent
        proc = QProcess(self)
        env = QProcessEnvironment.systemEnvironment()
        env.insert("LC_ALL", "C.UTF-8")         # messages in English, to read them
        proc.setProcessEnvironment(env)
        proc.setWorkingDirectory(str(cwd))
        proc.setProcessChannelMode(QProcess.MergedChannels)
        began = time.monotonic()

        def finish(log, ok):
            if proc is not self.proc:
                return
            self.proc = None
            pngs = sorted(folder.glob("music-*.png"),
                          key=lambda p: int(re.sub(r"\D", "", p.stem) or 0))
            images = [im for im in (QImage(str(p)) for p in pngs) if not im.isNull()]
            messages = parse_log(log, cwd)
            if not ok and not any(m.error for m in messages):
                tail = log.strip().splitlines()[-1:] or ["LilyPond stopped unexpectedly"]
                messages.append(Message(tail[0], True))
            shutil.rmtree(folder, ignore_errors=True)
            proc.deleteLater()
            self.done.emit(Result(source, ok, images, messages, time.monotonic() - began))

        def failed(err):
            if err == QProcess.FailedToStart:
                finish("error: LilyPond isn't installed, or isn't on your PATH", False)

        proc.finished.connect(lambda code, status: finish(
            bytes(proc.readAll()).decode("utf-8", "replace"),
            code == 0 and status == QProcess.NormalExit))
        proc.errorOccurred.connect(failed)
        self.proc = proc
        proc.start("lilypond", lilypond_args(source, root, folder / "music"))

    def stop(self):
        proc, self.proc = self.proc, None
        if proc is not None:
            proc.kill()
            proc.waitForFinished(2000)
            proc.deleteLater()

    def close_down(self):
        self.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# The sheet music
# ---------------------------------------------------------------------------
class Sheet(QWidget):
    """Draws the lines of music under each other, as on the book's page."""
    MARGIN = 16
    GAP = DPI / 25.4                # 1 mm, as in style.typ

    def __init__(self):
        super().__init__()
        self.images: list[QImage] = []
        self.scale = 1.0
        self.cache: dict = {}

    def natural(self) -> tuple[float, float]:
        if not self.images:
            return 1, 1
        return (max(i.width() for i in self.images),
                sum(i.height() for i in self.images) + self.GAP * (len(self.images) - 1))

    def set_images(self, images):
        self.images = images
        self.cache.clear()

    def set_scale(self, scale):
        if scale != self.scale:
            self.cache.clear()
        self.scale = scale
        w, h = self.natural()
        self.resize(round(w * scale) + 2 * self.MARGIN, round(h * scale) + 2 * self.MARGIN)
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.fillRect(event.rect(), Qt.white)
        dpr = self.devicePixelRatioF()
        y = float(self.MARGIN)
        for n, im in enumerate(self.images):
            w, h = round(im.width() * self.scale), round(im.height() * self.scale)
            rect = QRect(self.MARGIN, round(y), w, h)
            if rect.intersects(event.rect()):
                if (n, dpr) not in self.cache:
                    self.cache[n, dpr] = im.scaled(
                        max(1, round(w * dpr)), max(1, round(h * dpr)),
                        Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
                p.drawImage(rect, self.cache[n, dpr])
            y += (im.height() + self.GAP) * self.scale


class MusicView(QScrollArea):
    WIDTH, WHOLE = "width", "whole"

    def __init__(self):
        super().__init__()
        self.sheet = Sheet()
        self.setWidget(self.sheet)
        self.setAlignment(Qt.AlignHCenter | Qt.AlignTop)
        pal = self.palette()
        pal.setColor(QPalette.Window, Qt.white)
        self.setPalette(pal)
        self.zoom = self.WIDTH          # or WHOLE, or a number

    def show_images(self, images):
        x, y = self.horizontalScrollBar().value(), self.verticalScrollBar().value()
        self.sheet.set_images(images)
        self.refit()
        self.horizontalScrollBar().setValue(x)
        self.verticalScrollBar().setValue(y)

    def set_zoom(self, zoom):
        self.zoom = zoom
        self.refit()

    def zoom_by(self, factor):
        self.set_zoom(min(4.0, max(0.1, self.sheet.scale * factor)))

    def refit(self):
        if isinstance(self.zoom, float):
            self.sheet.set_scale(self.zoom)
            return
        space, m = self.maximumViewportSize(), 2 * Sheet.MARGIN
        w, h = self.sheet.natural()
        across = max(50, space.width() - m) / w
        down = max(50, space.height() - m) / h
        if self.zoom == self.WHOLE:
            self.sheet.set_scale(min(across, down))
        else:
            if across > down:           # leave room for the scroll bar
                bar = self.style().pixelMetric(QStyle.PM_ScrollBarExtent) + 4
                across = max(50, space.width() - m - bar) / w
            self.sheet.set_scale(across)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if not isinstance(self.zoom, float):
            self.refit()

    def wheelEvent(self, event):
        if event.modifiers() & Qt.ControlModifier:
            self.zoom_by(1.1 if event.angleDelta().y() > 0 else 1 / 1.1)
            event.accept()
        else:
            super().wheelEvent(event)


# ---------------------------------------------------------------------------
# The window
# ---------------------------------------------------------------------------
class Window(QMainWindow):
    orig_palette = None     # the palette Qt started with (set once in main())
    orig_dark = False
    windows: list = []      # every open window

    def __init__(self, path=None):
        super().__init__()
        Window.windows.append(self)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setAcceptDrops(True)
        self.settings = QSettings("berlioz", "satie")
        self.path: Path | None = None
        self.highlighter = None
        self.playing = False
        self.note = ""                  # what the last build came to

        self.text = CodeEdit()
        self.text.filesDropped.connect(self.files_dropped)
        self.text.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        self.text.setTabStopDistance(4 * self.text.fontMetrics().horizontalAdvance(" "))

        self.find_bar = fb = FindBar()
        fb.find_edit.textChanged.connect(self.find_changed)
        fb.find_edit.returnPressed.connect(lambda: self.find_next())
        fb.next_btn.clicked.connect(lambda: self.find_next())
        fb.prev_btn.clicked.connect(lambda: self.find_next(backward=True))
        fb.replace_edit.returnPressed.connect(lambda: self.replace_one())
        fb.replace_btn.clicked.connect(lambda: self.replace_one())
        fb.replace_all_btn.clicked.connect(lambda: self.replace_all())
        fb.close_btn.clicked.connect(lambda: self.hide_find())
        for box in (fb.case_box, fb.word_box, fb.regex_box):
            box.toggled.connect(self.find_changed)

        self.left = self._column(self.text, fb)
        self.banner = QLabel()
        self.banner.setWordWrap(True)
        self.banner.setContentsMargins(8, 4, 8, 4)
        self.music = MusicView()
        self.across = QSplitter(Qt.Horizontal)
        self.across.addWidget(self.left)
        self.across.addWidget(self._column(self.banner, self.music))
        self.across.setSizes([500, 700])

        self.messages = QListWidget()
        self.messages.setWordWrap(True)
        self.messages.itemClicked.connect(self.go_to_message)
        self.messages.itemActivated.connect(self.go_to_message)
        self.messages.hide()
        self.down = QSplitter(Qt.Vertical)
        self.down.addWidget(self.across)
        self.down.addWidget(self.messages)
        self.down.setStretchFactor(0, 1)
        self.down.setSizes([600, 130])
        for s in (self.across, self.down):
            s.setChildrenCollapsible(False)
        self.setCentralWidget(self.down)

        self.pos_label = QLabel()
        self.statusBar().addPermanentWidget(self.pos_label)

        self.builder = Builder(self)
        self.builder.done.connect(self.built)
        self._build_menus()
        self._install_highlighter()
        self.text.document().modificationChanged.connect(self._modified)
        self.text.cursorPositionChanged.connect(self._update_position)

        self.resize(1200, 750)
        if geometry := self.settings.value("geometry"):
            self.restoreGeometry(geometry)
        if across := self.settings.value("across"):
            self.across.restoreState(across)
        self._update_position()
        self._start_blank()
        if path:
            self.load(path)

    @staticmethod
    def _column(*widgets):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        for x in widgets:
            lay.addWidget(x)
        return w

    # ---- menus ----------------------------------------------------------
    def _action(self, menu, label, slot, *shortcuts, checkable=False, icon=None):
        act = QAction(label, self)
        act.setShortcuts([QKeySequence(s) for s in shortcuts])
        act.setCheckable(checkable)
        if icon is not None:
            act.setIcon(icon)
        act.triggered.connect(slot)
        menu.addAction(act)
        self.addAction(act)         # so shortcuts still work with the menus hidden
        return act

    def _build_menus(self):
        bar = self.menuBar()
        f = bar.addMenu("&File")
        self._action(f, "&New", self.new_file, QKeySequence.New)
        self._action(f, "&Open…", self.open_file, QKeySequence.Open)
        f.addSeparator()
        save = self._action(f, "&Save", self.save, QKeySequence.Save,
                            icon=QIcon.fromTheme("document-save"))
        self._action(f, "Save &As…", self.save_as, QKeySequence.SaveAs)
        f.addSeparator()
        self._action(f, "&Quit", self.close, QKeySequence.Quit)

        e = bar.addMenu("&Edit")
        self._action(e, "&Undo", self.text.undo, QKeySequence.Undo)
        self._action(e, "&Redo", self.text.redo, QKeySequence.Redo)
        e.addSeparator()
        self._action(e, "Cu&t", self.text.cut, QKeySequence.Cut)
        self._action(e, "&Copy", self.text.copy, QKeySequence.Copy)
        self._action(e, "&Paste", self.text.paste, QKeySequence.Paste)
        self._action(e, "Select &All", self.text.selectAll, QKeySequence.SelectAll)
        e.addSeparator()
        self._action(e, "&Find…", lambda *_: self.show_find(False), QKeySequence.Find)
        self._action(e, "Find &Next", lambda *_: self.find_next(), QKeySequence.FindNext)
        self._action(e, "Find &Previous", lambda *_: self.find_next(backward=True),
                     QKeySequence.FindPrevious)
        self._action(e, "&Replace…", lambda *_: self.show_find(True), "Ctrl+H")

        v = bar.addMenu("&View")
        wrap = self._action(v, "&Word wrap", self.set_wrap, checkable=True)
        wrap.setChecked(True)
        numbers = self._action(v, "&Line numbers", self.text.set_line_numbers, checkable=True)
        numbers.setChecked(True)
        self.dark_action = self._action(v, "&Dark mode", self.set_dark, checkable=True)
        self.dark_action.setChecked(is_dark())
        self._action(v, "Text &bigger", lambda *_: self.text.zoomIn(), "Ctrl+Shift++")
        self._action(v, "Text &smaller", lambda *_: self.text.zoomOut(), "Ctrl+Shift+-")

        m = bar.addMenu("&Music")
        preview = self._action(m, "&Preview", self.preview, "Ctrl+Return", "Ctrl+Enter", "F5",
                               icon=QIcon.fromTheme("view-refresh"))
        play = self._action(m, "Pla&y mode", self.toggle_play, "F11",
                            icon=QIcon.fromTheme("view-fullscreen"))
        m.addSeparator()
        self._action(m, "Zoom &in", lambda *_: self.music.zoom_by(1.2), "Ctrl++", "Ctrl+=")
        self._action(m, "Zoom &out", lambda *_: self.music.zoom_by(1 / 1.2), "Ctrl+-")
        fit = self._action(m, "Fit &width", lambda *_: self.music.set_zoom(MusicView.WIDTH),
                           "Ctrl+0")
        whole = self._action(m, "Fit w&hole exercise",
                             lambda *_: self.music.set_zoom(MusicView.WHOLE), "Ctrl+9")

        self.tools = tb = self.addToolBar("Tools")
        tb.setMovable(False)
        tb.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        tb.setContextMenuPolicy(Qt.PreventContextMenu)
        tb.addActions([preview, save])
        tb.addSeparator()
        tb.addActions([fit, whole, play])
        preview.setToolTip("Save and rebuild the music (Ctrl+Return or F5)")
        play.setToolTip("Only the music, full screen (F11; Esc to come back)")

        self.esc = QShortcut(QKeySequence("Escape"), self)
        self.esc.activated.connect(self.toggle_play)
        self.esc.setEnabled(False)

    # ---- colours --------------------------------------------------------
    def _install_highlighter(self):
        if self.highlighter:
            self.highlighter.setDocument(None)
            self.highlighter.deleteLater()
        self.highlighter = Highlighter(self.text.document(), is_dark())

    def set_dark(self, on):
        app = QApplication.instance()
        if on:
            app.setPalette(self.orig_palette if self.orig_dark else dark_palette())
        elif not self.orig_dark:
            app.setPalette(self.orig_palette)
        else:                                   # theme was dark: go light
            app.setPalette(app.style().standardPalette())

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.PaletteChange and hasattr(self, "dark_action"):
            self.dark_action.setChecked(is_dark())
            self._install_highlighter()

    # ---- state display --------------------------------------------------
    def _modified(self, *_):
        name = self.path.name if self.path else "Untitled"
        mod = "*" if self.text.document().isModified() else ""
        self.setWindowTitle(f"{mod}{name} – {APP_NAME}")
        self._update_banner()

    def _update_banner(self):
        text = self.note
        if (self.sheet_shown() and self.builder.proc is None
                and self.text.document().isModified()):
            text += "  ·  edited since this preview"
        self.banner.setText(text)

    def sheet_shown(self):
        return bool(self.music.sheet.images)

    def _update_position(self):
        c = self.text.textCursor()
        self.pos_label.setText(f"Line {c.blockNumber() + 1}, Col {c.columnNumber() + 1}")

    def set_wrap(self, on):
        self.text.setLineWrapMode(
            QPlainTextEdit.WidgetWidth if on else QPlainTextEdit.NoWrap)

    # ---- preview --------------------------------------------------------
    def preview(self, *_):
        if (self.path is None or self.text.document().isModified()) and not self.save():
            return
        self.build()

    def target(self, root: Path | None) -> Path | None:
        """The file to engrave. An .ily has no music of its own, so it's shown
        through the exercise last previewed in the same book."""
        if self.path.suffix.lower() != ".ily":
            return self.path
        if root is None:
            return None
        last = Path(self.settings.value("last_exercise", "") or "/")
        if last.is_file() and last.is_relative_to(root):
            return last
        return next(iter(core.music_sources(root)), None)

    def build(self):
        root = book_root(self.path)
        source = self.target(root)
        if source is None:
            self.note = "This file has no music of its own, and there's no exercise to show it with."
            self._update_banner()
            return
        if root and source == self.path:
            self.settings.setValue("last_exercise", str(source))
        self.outside = root is None
        self.builder.start(source, root)
        self.note = f"Building {source.name}…"
        self._update_banner()

    def built(self, res: Result):
        errors = sum(m.error for m in res.messages)
        warnings = len(res.messages) - errors

        def count(n, word):
            return f"{n} {word}{'' if n == 1 else 's'}"
        if res.images:
            self.music.show_images(res.images)
            self.note = f"{res.source.name}  ·  "
            self.note += (f"has errors ({count(errors, 'error')})" if not res.ok
                          else f"built in {res.seconds:.1f} s")
        elif res.ok:
            self.note = f"{res.source.name} built, but there's no music in it"
            self.music.show_images([])
        elif self.sheet_shown():
            self.note = f"Couldn't build {res.source.name}: this music is out of date"
        else:
            self.note = f"Couldn't build {res.source.name}"
        if warnings:
            self.note += f"  ·  {count(warnings, 'warning')}"
        if self.outside:
            self.note += "  ·  not in a book, so no house style"
        self._update_banner()

        self.messages.clear()
        style = self.style()
        for m in res.messages:
            where = ""
            if m.file:
                other = "" if m.file == self.path else f"{m.file.name}, "
                where = f"{other}line {m.line}: "
                where = where[0].upper() + where[1:] if not other else where
            item = QListWidgetItem(
                style.standardIcon(QStyle.SP_MessageBoxCritical if m.error
                                   else QStyle.SP_MessageBoxWarning),
                where + m.text + (f"\n    {m.code}" if m.code else ""))
            item.setData(Qt.UserRole, m)
            self.messages.addItem(item)
        self.messages.setVisible(bool(res.messages) and not self.playing)

    def go_to_message(self, item):
        m = item.data(Qt.UserRole)
        if not m.file:
            return
        if m.file == self.path:
            self.go_to(m.line, m.col)
        elif m.file.is_file():
            self.open_in_new_window(m.file, m.line, m.col)

    def go_to(self, line, col):
        block = self.text.document().findBlockByNumber(line - 1)
        if not block.isValid():
            return
        cur = QTextCursor(block)
        cur.setPosition(block.position() + min(max(col - 1, 0), block.length() - 1))
        self.text.setTextCursor(cur)
        self.text.centerCursor()
        self.text.setFocus()

    # ---- play mode ------------------------------------------------------
    def toggle_play(self, *_):
        self.playing = on = not self.playing
        if on:
            self.before = (self.isMaximized(), self.music.zoom, self.find_bar.isVisible())
        for w in (self.menuBar(), self.tools, self.statusBar(), self.left, self.banner):
            w.setVisible(not on)
        self.messages.setVisible(not on and self.messages.count() > 0)
        self.esc.setEnabled(on)
        if on:
            self.showFullScreen()
            self.music.set_zoom(MusicView.WHOLE)
            self.music.setFocus()
        else:
            maximised, zoom, _ = self.before
            self.showMaximized() if maximised else self.showNormal()
            self.music.set_zoom(zoom)
            self.text.setFocus()

    # ---- find / replace -------------------------------------------------
    def show_find(self, replace=False):
        fb = self.find_bar
        fb.set_replace_visible(replace)
        sel = self.text.textCursor().selectedText()
        if sel and "\u2029" not in sel:      # seed with a one-line selection
            fb.find_edit.setText(sel)
        fb.show()
        fb.find_edit.setFocus()
        fb.find_edit.selectAll()

    def hide_find(self):
        self.find_bar.hide()
        self.text.setFocus()

    def _query(self):
        """Return (query, flags) for the current find-bar settings, or None."""
        fb = self.find_bar
        s = fb.find_edit.text()
        if not s:
            return None
        flags = QTextDocument.FindFlag(0)
        case = fb.case_box.isChecked()
        if case:
            flags |= QTextDocument.FindFlag.FindCaseSensitively
        if fb.regex_box.isChecked():
            pat = rf"\b(?:{s})\b" if fb.word_box.isChecked() else s
            opt = (QRegularExpression.PatternOption.NoPatternOption if case
                   else QRegularExpression.PatternOption.CaseInsensitiveOption)
            rx = QRegularExpression(pat, opt)
            if not rx.isValid():
                self.statusBar().showMessage(f"Invalid regex: {rx.errorString()}")
                return None
            return rx, flags
        if fb.word_box.isChecked():
            flags |= QTextDocument.FindFlag.FindWholeWords
        return s, flags

    def find_next(self, backward=False):
        q = self._query()
        if q is None:
            return False
        query, flags = q
        if backward:
            flags |= QTextDocument.FindFlag.FindBackward
        doc = self.text.document()
        found = doc.find(query, self.text.textCursor(), flags)
        wrapped = False
        if found.isNull() or not found.hasSelection():
            edge = QTextCursor(doc)
            edge.movePosition(QTextCursor.MoveOperation.End if backward
                              else QTextCursor.MoveOperation.Start)
            found = doc.find(query, edge, flags)
            wrapped = True
        if found.isNull() or not found.hasSelection():
            self.statusBar().showMessage("Not found")
            return False
        self.text.setTextCursor(found)
        self.text.ensureCursorVisible()
        self.statusBar().showMessage("Wrapped around" if wrapped else "")
        return True

    def find_changed(self, *_):
        """Incremental search: jump to the first match from the current spot."""
        if not self.find_bar.find_edit.text():
            self.statusBar().clearMessage()
            return
        cur = self.text.textCursor()
        cur.setPosition(cur.selectionStart())      # drop the selection
        self.text.setTextCursor(cur)
        self.find_next()

    def _selection_matches(self):
        """True if the current selection is exactly one match of the query."""
        q = self._query()
        cur = self.text.textCursor()
        if q is None or not cur.hasSelection():
            return False
        doc = self.text.document()
        probe = QTextCursor(doc)
        probe.setPosition(cur.selectionStart())
        m = doc.find(q[0], probe, q[1])
        return (not m.isNull() and m.selectionStart() == cur.selectionStart()
                and m.selectionEnd() == cur.selectionEnd())

    def _replacement(self, query, selected):
        repl = self.find_bar.replace_edit.text()
        if not isinstance(query, QRegularExpression):
            return repl                             # plain search: literal text
        m = query.match(selected.replace("\u2029", "\n"))

        def sub(mm):                                # \1..\9, \n, \t, \\
            c = mm.group(1)
            if c.isdigit():
                return m.captured(int(c))
            return {"n": "\n", "t": "\t", "\\": "\\"}.get(c, mm.group(0))
        return re.sub(r"\\(.)", sub, repl, flags=re.S)

    def replace_one(self):
        q = self._query()
        if q is None:
            return
        if self._selection_matches():
            cur = self.text.textCursor()
            cur.insertText(self._replacement(q[0], cur.selectedText()))
            self.text.setTextCursor(cur)
        self.find_next()

    def replace_all(self):
        q = self._query()
        if q is None:
            return
        query, flags = q
        doc = self.text.document()
        edit = QTextCursor(doc)
        pos = QTextCursor(doc)
        edit.beginEditBlock()                       # one undo step for the lot
        n = 0
        while True:
            found = doc.find(query, pos, flags)
            if found.isNull() or not found.hasSelection():
                break
            found.insertText(self._replacement(query, found.selectedText()))
            pos = found
            n += 1
        edit.endEditBlock()
        self.statusBar().showMessage(
            f"Replaced {n} occurrence{'s' if n != 1 else ''}" if n else "Not found")

    # ---- drag and drop --------------------------------------------------
    # (drops on the text itself are handled by CodeEdit)
    def dragEnterEvent(self, event):
        if local_paths(event.mimeData()):
            event.acceptProposedAction()

    def dropEvent(self, event):
        paths = local_paths(event.mimeData())
        if paths:
            event.acceptProposedAction()
            self.files_dropped(paths)

    def files_dropped(self, paths):
        # let the drop finish before doing any real work
        QTimer.singleShot(0, lambda: [self.open_path(p) for p in paths])

    def open_path(self, p):
        if self.path is None and not self.text.document().isModified():
            self.load(p)
        else:
            self.open_in_new_window(p)

    def open_in_new_window(self, p, line=0, col=0):
        w = Window(p)
        if w.path is None:                  # it couldn't be read
            w.close()
            return
        w.show()
        if line:
            w.go_to(line, col)

    # ---- files ----------------------------------------------------------
    def _start_blank(self):
        self.builder.stop()
        self.path = None
        self.text.setPlainText(core.MUSIC_TEMPLATE)
        self.text.document().setModified(False)
        self._clear_preview("Press Preview to see the music.")

    def _clear_preview(self, note):
        self.music.show_images([])
        self.messages.clear()
        self.messages.hide()
        self.note = note
        self._modified()

    def maybe_save(self):
        """Return True if it's OK to discard or replace the current text."""
        if not self.text.document().isModified():
            return True
        name = self.path.name if self.path else "Untitled"
        r = QMessageBox.question(
            self, APP_NAME, f"Save changes to {name}?",
            QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel, QMessageBox.Save)
        if r == QMessageBox.Save:
            return self.save()
        return r == QMessageBox.Discard

    def folder(self) -> str:
        """Where file dialogs start: beside this file, or the last exercise."""
        if self.path:
            return str(self.path.parent)
        last = Path(self.settings.value("last_exercise", "") or "/")
        return str(last.parent if last.is_file() else Path.cwd())

    def new_file(self, *_):
        if self.maybe_save():
            self._start_blank()

    def open_file(self, *_):
        if not self.maybe_save():
            return
        name, _ = QFileDialog.getOpenFileName(self, "Open", self.folder(), FILE_FILTER)
        if name:
            self.load(name)

    def load(self, name):
        p = Path(name).resolve()
        try:
            data = p.read_bytes().decode("utf-8")
        except FileNotFoundError:
            data = None                     # `satie new.ly` starts a new file
        except (OSError, UnicodeDecodeError) as err:
            QMessageBox.warning(self, APP_NAME, f"Could not open {p.name}:\n{err}")
            return
        self.builder.stop()
        self.path = p
        self.text.setPlainText(core.MUSIC_TEMPLATE if data is None else data)
        self.text.document().setModified(data is None)
        self._clear_preview("Press Preview to save this new file and see the music."
                            if data is None else "")
        if data is not None:
            self.build()

    def save(self, *_):
        return self.save_as() if self.path is None else self._write(self.path)

    def save_as(self, *_):
        start = os.path.join(self.folder(), self.path.name if self.path else "untitled.ly")
        name, _ = QFileDialog.getSaveFileName(self, "Save as", start, FILE_FILTER)
        if not name:
            return False
        p = Path(name)
        if not p.suffix:
            p = p.with_suffix(".ly")
            if p.exists() and QMessageBox.question(
                    self, APP_NAME, f"{p.name} already exists. Replace it?") != QMessageBox.Yes:
                return False
        return self._write(p.resolve())

    def _write(self, p):
        try:
            p.write_text(self.text.toPlainText(), encoding="utf-8")
        except OSError as err:
            QMessageBox.warning(self, APP_NAME, f"Could not save file:\n{err}")
            return False
        self.path = p
        self.text.document().setModified(False)
        self._modified()
        self.statusBar().showMessage(f"Saved {p}", 3000)
        return True

    def closeEvent(self, event):
        if not self.maybe_save():
            event.ignore()
            return
        if not self.playing:
            self.settings.setValue("geometry", self.saveGeometry())
            self.settings.setValue("across", self.across.saveState())
        self.builder.close_down()
        if self in Window.windows:
            Window.windows.remove(self)
        event.accept()


def main():
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setDesktopFileName("satie")
    Window.orig_palette = app.palette()
    Window.orig_dark = is_dark()
    win = Window(sys.argv[1] if len(sys.argv) > 1 else None)
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())

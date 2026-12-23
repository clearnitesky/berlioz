#!/usr/bin/env python3
"""Berlioz desktop app: see and rearrange the book, track progress, build the PDF.

    berlioz-app [BOOK FOLDER]

Pages and music are written in Satie (satie.py), which opens from here. Every
change made here is saved to book.toml straight away.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import traceback
from pathlib import Path

from PySide6.QtCore import QSettings, QSize, Qt, QThread, QTimer, QUrl, Signal, QFileSystemWatcher
from PySide6.QtGui import (QAction, QDesktopServices, QFont, QFontDatabase, QIcon,
                           QKeySequence, QPixmap, QColor, QBrush)
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QComboBox, QDialog, QDialogButtonBox, QFileDialog,
    QFormLayout, QFrame, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QMainWindow, QMenu, QMessageBox, QPlainTextEdit,
    QPushButton, QScrollArea, QSplitter, QStackedWidget, QStyle, QTabWidget, QTextBrowser,
    QToolButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

import berlioz_core as core

SATIE = Path(__file__).resolve().parent / "satie.py"
ITEM_ROLE = Qt.UserRole + 1
THUMB = QSize(42, 59)  # A4 proportions

STATUS_COLOUR = {
    "idea": "#9a9a9a", "draft": "#c0782a", "written": "#b8a32a",
    "proofed": "#4f8fc0", "done": "#3f9a4a",
}


def kind_of(tree_item: QTreeWidgetItem | None) -> str | None:
    if tree_item is None:
        return None
    return tree_item.data(0, ITEM_ROLE).kind


# --------------------------------------------------------------------------
# Building in the background
# --------------------------------------------------------------------------

class BuildThread(QThread):
    line = Signal(str)
    done = Signal(object, str)  # BuildResult or None, error text

    def __init__(self, root: Path, force: bool):
        super().__init__()
        self.root, self.force = root, force

    def run(self):
        try:
            res = core.build(self.root, force_music=self.force, progress=self.line.emit)
            self.done.emit(res, "")
        except core.BerliozError as e:
            self.done.emit(None, str(e))
        except Exception:  # show it in the log rather than crash the app
            self.done.emit(None, traceback.format_exc())


# --------------------------------------------------------------------------
# The outline: chapters and pages, drag to reorder
# --------------------------------------------------------------------------

class OutlineTree(QTreeWidget):
    order_changed = Signal()

    def __init__(self):
        super().__init__()
        self.setColumnCount(2)
        self.setHeaderLabels(["Book", "Status"])
        self.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.header().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.setIconSize(THUMB)
        self.setDragDropMode(QAbstractItemView.InternalMove)
        self.setSelectionMode(QAbstractItemView.SingleSelection)
        self.setDefaultDropAction(Qt.MoveAction)
        self.setAnimated(True)
        self.setUniformRowHeights(False)

    def dropEvent(self, event):
        """Move the row ourselves, so the rules below always apply."""
        dragged = self.currentItem()
        target = self.itemAt(event.position().toPoint())
        where = self.dropIndicatorPosition()
        root = self.invisibleRootItem()
        if dragged is None or target is dragged:
            event.ignore()
            return
        if target is None or where == QAbstractItemView.OnViewport:
            parent, index = root, root.childCount()
        elif where == QAbstractItemView.OnItem:
            parent, index = target, target.childCount()
        else:
            parent = target.parent() or root
            index = parent.indexOfChild(target) + (1 if where == QAbstractItemView.BelowItem else 0)
        # Only pages can go inside a chapter; nothing goes inside a page.
        if parent is not root and (kind_of(parent) != "chapter" or kind_of(dragged) != "page"):
            event.ignore()
            return
        old_parent = dragged.parent() or root
        old_index = old_parent.indexOfChild(dragged)
        if old_parent is parent and old_index < index:
            index -= 1
        expanded = dragged.isExpanded()
        old_parent.takeChild(old_index)
        parent.insertChild(index, dragged)
        dragged.setExpanded(expanded)
        if parent is not root:
            parent.setExpanded(True)
        event.setDropAction(Qt.IgnoreAction)  # we've moved it: Qt mustn't as well
        event.accept()
        self.setCurrentItem(dragged)
        self.order_changed.emit()

    def move_current(self, step: int):
        """Move the selected row up or down among its neighbours (Alt+↑/↓)."""
        item = self.currentItem()
        if item is None:
            return
        parent = item.parent() or self.invisibleRootItem()
        i = parent.indexOfChild(item)
        j = i + step
        if not 0 <= j < parent.childCount():
            return
        expanded = item.isExpanded()
        parent.takeChild(i)
        parent.insertChild(j, item)
        item.setExpanded(expanded)
        self.setCurrentItem(item)
        self.order_changed.emit()


# --------------------------------------------------------------------------
# Details of the selected item
# --------------------------------------------------------------------------

def status_combo() -> QComboBox:
    box = QComboBox()
    box.addItem("(none)", "")
    for s in core.STATUSES:
        box.addItem(f"{core.STATUS_MARK[s]}  {s}", s)
    return box


def set_combo_status(box: QComboBox, status: str):
    i = box.findData(status)
    if i < 0:  # a status typed by hand in book.toml: keep it
        box.addItem(status, status)
        i = box.count() - 1
    box.setCurrentIndex(i)


class DetailsPanel(QStackedWidget):
    """Shows a form for the selected page, chapter or contents page."""
    changed = Signal()                 # something was edited: save
    open_file = Signal(str)            # path within the book
    new_exercise = Signal()
    add_page_here = Signal()

    def __init__(self):
        super().__init__()
        self.item: core.Item | None = None
        self.root: Path | None = None
        self._loading = False

        empty = QLabel("Select a page or chapter on the left.")
        empty.setAlignment(Qt.AlignCenter)
        empty.setStyleSheet("color: gray")
        self.addWidget(empty)

        # Page form
        self.page_form = QWidget()
        f = QFormLayout(self.page_form)
        self.p_title = QLineEdit()
        self.p_status = status_combo()
        # The page's text and its music, all opened the same way
        self.p_files = QListWidget()
        self.p_files.setMaximumHeight(130)
        self.p_files.itemActivated.connect(lambda _: self._open_selected())
        self.b_open = QPushButton("Open in Satie")
        self.b_open.setToolTip("Open the selected file (or double-click it)")
        self.b_open.clicked.connect(self._open_selected)
        b_ex = QPushButton("New exercise…")
        b_ex.setToolTip("Make a new LilyPond file and add it to the end of this page")
        b_ex.clicked.connect(self.new_exercise)
        buttons = QHBoxLayout()
        buttons.addWidget(self.b_open)
        buttons.addWidget(b_ex)
        buttons.addStretch()
        self.p_notes = QPlainTextEdit()
        self.p_notes.setPlaceholderText("Notes to yourself about this page")
        f.addRow("Title", self.p_title)
        f.addRow("Status", self.p_status)
        f.addRow("Files", self.p_files)
        f.addRow("", buttons)
        f.addRow("Notes", self.p_notes)
        self.addWidget(self.page_form)

        # Chapter form
        self.chapter_form = QWidget()
        f = QFormLayout(self.chapter_form)
        self.c_title = QLineEdit()
        self.c_status = status_combo()
        self.c_count = QLabel()
        b_add = QPushButton("Add a page to this chapter…")
        b_add.clicked.connect(self.add_page_here)
        self.c_notes = QPlainTextEdit()
        self.c_notes.setPlaceholderText("Notes to yourself about this chapter")
        f.addRow("Chapter title", self.c_title)
        f.addRow("Status", self.c_status)
        f.addRow("Pages", self.c_count)
        f.addRow("", b_add)
        f.addRow("Notes", self.c_notes)
        self.addWidget(self.chapter_form)

        # Contents form
        self.contents_form = QWidget()
        f = QFormLayout(self.contents_form)
        self.t_title = QLineEdit()
        hint = QLabel("Berlioz makes this page from the chapter titles and the == "
                      "headings on your pages.")
        hint.setWordWrap(True)
        hint.setStyleSheet("color: gray")
        f.addRow("Heading", self.t_title)
        f.addRow("", hint)
        self.addWidget(self.contents_form)

        for w in (self.p_title, self.c_title, self.t_title):
            w.textEdited.connect(self._edited)
        for w in (self.p_status, self.c_status):
            w.currentIndexChanged.connect(self._edited)
        for w in (self.p_notes, self.c_notes):
            w.textChanged.connect(self._edited)

    def show_item(self, item: core.Item | None, root: Path):
        self._loading = True
        self.item, self.root = item, root
        if item is None:
            self.setCurrentIndex(0)
        elif item.kind == "page":
            self.p_title.setText(item.title)
            self.p_title.setPlaceholderText(Path(item.file).stem)
            set_combo_status(self.p_status, item.status)
            self.p_files.clear()        # so the new page's text is selected
            self.refresh_files()
            self.p_notes.setPlainText(item.notes)
            self.setCurrentWidget(self.page_form)
        elif item.kind == "chapter":
            self.c_title.setText(item.title)
            set_combo_status(self.c_status, item.status)
            self.c_count.setText(str(len(item.pages)))
            self.c_notes.setPlainText(item.notes)
            self.setCurrentWidget(self.chapter_form)
        else:
            self.t_title.setText(item.title)
            self.setCurrentWidget(self.contents_form)
        self._loading = False

    def refresh_files(self):
        """List the page's text, then its music, keeping the selected file."""
        current = self.p_files.currentItem()
        selected = current.data(Qt.UserRole) if current else self.item.file
        self.p_files.clear()
        files = [("Text", self.item.file)]
        files += [("Music", ly) for ly in core.music_on_page(self.root, self.item.file)]
        for kind, rel in files:
            it = QListWidgetItem(f"{kind}:  {Path(rel).name}")
            it.setData(Qt.UserRole, rel)
            it.setToolTip(rel)
            if not (self.root / rel).is_file():
                it.setText(it.text() + "   (missing!)")
                it.setForeground(QBrush(QColor("#c03030")))
            self.p_files.addItem(it)
            if rel == selected:
                self.p_files.setCurrentItem(it)
        if self.p_files.currentItem() is None:
            self.p_files.setCurrentRow(0)

    def _open_selected(self):
        it = self.p_files.currentItem()
        if it is not None:
            self.open_file.emit(it.data(Qt.UserRole))

    def _edited(self, *_):
        if self._loading or self.item is None:
            return
        it = self.item
        if it.kind == "page":
            it.title = self.p_title.text()
            it.status = self.p_status.currentData() or ""
            it.notes = self.p_notes.toPlainText()
        elif it.kind == "chapter":
            it.title = self.c_title.text() or "Untitled chapter"
            it.status = self.c_status.currentData() or ""
            it.notes = self.c_notes.toPlainText()
        else:
            it.title = self.t_title.text() or "Contents"
        self.changed.emit()


# --------------------------------------------------------------------------
# Page previews from the last build
# --------------------------------------------------------------------------

class PreviewPane(QScrollArea):
    def __init__(self):
        super().__init__()
        self.setWidgetResizable(True)
        self.inner = QWidget()
        self.layout_ = QVBoxLayout(self.inner)
        self.layout_.setSpacing(14)
        self.setWidget(self.inner)
        self.inner.setStyleSheet("background: #6b6b6b")
        self.labels: list[QLabel] = []
        self.pixmaps: list[QPixmap] = []
        self.empty = QLabel("Build the book to see its pages here.")
        self.empty.setStyleSheet("color: white")
        self.empty.setAlignment(Qt.AlignCenter)
        self.layout_.addWidget(self.empty)

    def load(self, pngs: list[Path]):
        for lab in self.labels:
            lab.deleteLater()
        self.labels, self.pixmaps = [], []
        self.empty.setVisible(not pngs)
        for n, png in enumerate(pngs, start=1):
            pm = QPixmap(str(png))
            lab = QLabel()
            lab.setAlignment(Qt.AlignCenter)
            lab.setToolTip(f"Page {n} of the PDF")
            self.layout_.addWidget(lab)
            self.labels.append(lab)
            self.pixmaps.append(pm)
        self._scale()

    def _scale(self):
        width = max(150, self.viewport().width() - 40)
        for lab, pm in zip(self.labels, self.pixmaps):
            lab.setPixmap(pm.scaledToWidth(width, Qt.SmoothTransformation))

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._scale()

    def show_page(self, page: int):
        if 1 <= page <= len(self.labels):
            QTimer.singleShot(0, lambda: self.verticalScrollBar().setValue(
                self.labels[page - 1].y() - 8))

    def thumbnail(self, page: int) -> QIcon | None:
        if 1 <= page <= len(self.pixmaps):
            return QIcon(self.pixmaps[page - 1].scaled(
                THUMB, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        return None


# --------------------------------------------------------------------------
# Dialogs
# --------------------------------------------------------------------------

class AddPageDialog(QDialog):
    BEFORE, AFTER = "__before__", "__after__"

    def __init__(self, parent, chapters: list[core.Item], preselect: core.Item | None):
        super().__init__(parent)
        self.setWindowTitle("Add a page")
        f = QFormLayout(self)
        self.title = QLineEdit()
        self.template = QComboBox()
        self.template.addItems(list(core.PAGE_TEMPLATES))
        self.place = QComboBox()
        self.place.addItem("Before the chapters (front pages)", self.BEFORE)
        for ch in chapters:
            self.place.addItem(f"Chapter: {ch.title}", ch)
        self.place.addItem("After the chapters (back pages)", self.AFTER)
        if preselect is not None:
            for i in range(self.place.count()):
                if self.place.itemData(i) is preselect:
                    self.place.setCurrentIndex(i)
        f.addRow("Title", self.title)
        f.addRow("Kind", self.template)
        f.addRow("Where", self.place)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        f.addRow(bb)
        self.title.setFocus()


class BookDetailsDialog(QDialog):
    def __init__(self, parent, book: core.Book):
        super().__init__(parent)
        self.book = book
        self.setWindowTitle("Book details")
        self.setMinimumWidth(460)
        f = QFormLayout(self)
        info = book.info
        self.title = QLineEdit(info.get("title", ""))
        self.subtitle = QLineEdit(info.get("subtitle", ""))
        self.author = QLineEdit(info.get("author", ""))
        self.cover = QLineEdit(info.get("cover-image", ""))
        self.cover.setPlaceholderText("No picture: plain coloured cover")
        pick = QPushButton("Choose…")
        pick.clicked.connect(self._pick)
        row = QHBoxLayout()
        row.addWidget(self.cover)
        row.addWidget(pick)
        f.addRow("Title", self.title)
        f.addRow("Subtitle", self.subtitle)
        f.addRow("Author", self.author)
        f.addRow("Cover picture", row)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        f.addRow(bb)

    def _pick(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Cover picture", str(self.book.root / "images"),
            "Pictures (*.jpg *.jpeg *.png *.svg)")
        if not path:
            return
        p = Path(path).resolve()
        try:
            self.cover.setText(str(p.relative_to(self.book.root)))
        except ValueError:
            QMessageBox.information(self, "Berlioz", "Put the picture in the book's images "
                                    "folder first, so the book keeps working if you move it.")

    def apply(self):
        info = self.book.info
        info["title"] = self.title.text().strip() or "Untitled book"
        for key, w in (("subtitle", self.subtitle), ("author", self.author),
                       ("cover-image", self.cover)):
            if w.text().strip():
                info[key] = w.text().strip()
            else:
                info.pop(key, None)


# --------------------------------------------------------------------------
# The main window
# --------------------------------------------------------------------------

class MainWindow(QMainWindow):
    def __init__(self, start: Path | None):
        super().__init__()
        self.settings = QSettings("berlioz", "berlioz")
        self.book: core.Book | None = None
        self.build_thread: BuildThread | None = None
        self._own_write = 0.0
        self._refreshing = False

        self.save_timer = QTimer(self, singleShot=True, interval=400)
        self.save_timer.timeout.connect(self.save_now)
        self.watcher = QFileSystemWatcher(self)
        self.watcher.fileChanged.connect(self._manifest_changed_on_disk)

        self._make_actions()
        self._make_ui()
        self.resize(1300, 820)
        self.restoreGeometry(self.settings.value("geometry", b""))

        last = self.settings.value("last_book", "")
        target = start or (Path(last) if last else None)
        if target:
            self.open_book(target, quiet=start is None)
        self._update_enabled()

    # ---- setup -----------------------------------------------------------

    def _make_actions(self):
        st = self.style()
        a = self.actions_ = {}

        def act(key, text, slot, shortcut=None, icon=None, tip=None):
            action = QAction(text, self)
            if shortcut:
                action.setShortcut(QKeySequence(shortcut))
            if icon is not None:
                action.setIcon(st.standardIcon(icon))
            if tip:
                action.setToolTip(tip)
            action.triggered.connect(slot)
            a[key] = action
            return action

        act("new", "New book…", self.new_book, "Ctrl+N", QStyle.SP_FileIcon)
        act("open", "Open book…", self.choose_book, "Ctrl+O", QStyle.SP_DialogOpenButton)
        act("build", "Build PDF", lambda: self.build(False), "Ctrl+B", QStyle.SP_MediaPlay,
            "Engrave changed music and make the PDF (Ctrl+B)")
        act("rebuild", "Rebuild everything", lambda: self.build(True), "Ctrl+Shift+B",
            tip="Re-engrave all the music, then make the PDF")
        act("pdf", "Open PDF", self.open_pdf, "Ctrl+Shift+O", QStyle.SP_FileDialogContentsView)
        act("folder", "Open book folder", self.open_folder, None, QStyle.SP_DirOpenIcon)
        act("details", "Book details…", self.edit_details)
        act("add_page", "Page…", self.add_page, "Ctrl+Shift+N")
        act("add_chapter", "Chapter…", self.add_chapter)
        act("add_contents", "Contents page", self.add_contents)
        act("remove", "Remove from book", self.remove_item, "Delete",
            QStyle.SP_TrashIcon, "Take the selected item out of the book (files are kept)")
        act("up", "Move up", lambda: self.tree.move_current(-1), "Alt+Up", QStyle.SP_ArrowUp)
        act("down", "Move down", lambda: self.tree.move_current(1), "Alt+Down",
            QStyle.SP_ArrowDown)
        act("editor", "Choose editor for other files…", self.choose_editor)
        act("quit", "Quit", self.close, "Ctrl+Q")

    def _make_ui(self):
        a = self.actions_
        menu = self.menuBar()
        m = menu.addMenu("&Book")
        for k in ("new", "open", "details", "folder"):
            m.addAction(a[k])
        m.addSeparator()
        m.addAction(a["quit"])
        m = menu.addMenu("&Edit")
        self.add_menu = m.addMenu("Add")
        for k in ("add_page", "add_chapter", "add_contents"):
            self.add_menu.addAction(a[k])
        for k in ("remove", "up", "down"):
            m.addAction(a[k])
        m.addSeparator()
        m.addAction(a["editor"])
        m = menu.addMenu("B&uild")
        for k in ("build", "rebuild", "pdf"):
            m.addAction(a[k])

        tb = self.addToolBar("Main")
        tb.setObjectName("main-toolbar")
        tb.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        tb.setMovable(False)
        tb.addAction(a["build"])
        tb.addAction(a["pdf"])
        tb.addSeparator()
        add_button = QToolButton()
        add_button.setText("Add")
        add_button.setIcon(self.style().standardIcon(QStyle.SP_FileDialogNewFolder))
        add_button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        add_button.setPopupMode(QToolButton.InstantPopup)
        add_button.setMenu(self.add_menu)
        self.add_button = add_button
        tb.addWidget(add_button)
        tb.addAction(a["remove"])
        tb.addSeparator()
        tb.addAction(a["folder"])

        # Left: the outline
        self.tree = OutlineTree()
        self.tree.currentItemChanged.connect(self._selection_changed)
        self.tree.order_changed.connect(self._tree_reordered)
        self.tree.itemDoubleClicked.connect(self._double_clicked)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._context_menu)
        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        hint = QLabel("Drag to reorder (or Alt+↑/↓). Double-click a page to edit it.")
        hint.setStyleSheet("color: gray; font-size: 11px")
        hint.setWordWrap(True)
        lv.addWidget(self.tree)
        lv.addWidget(hint)

        # Middle: details
        self.details = DetailsPanel()
        self.details.changed.connect(self._details_changed)
        self.details.open_file.connect(self.open_in_editor)
        self.details.new_exercise.connect(self.new_exercise)
        self.details.add_page_here.connect(self.add_page)

        # Right: tabs
        self.preview = PreviewPane()
        self.where = QTextBrowser()
        self.where.setOpenLinks(False)
        self.where.anchorClicked.connect(self._where_link)
        self.note_edit = QLineEdit()
        self.note_edit.setPlaceholderText("Add a note for next time, then press Enter")
        self.note_edit.returnPressed.connect(self.add_note)
        where_box = QWidget()
        wv = QVBoxLayout(where_box)
        wv.setContentsMargins(0, 0, 0, 0)
        wv.addWidget(self.where)
        wv.addWidget(self.note_edit)

        self.checklist = QListWidget()
        self.checklist.itemChanged.connect(self._checklist_changed)
        self.checklist.setEditTriggers(QAbstractItemView.DoubleClicked)
        check_box = QWidget()
        cv = QVBoxLayout(check_box)
        cv.setContentsMargins(0, 0, 0, 0)
        cv.addWidget(self.checklist)
        row = QHBoxLayout()
        b = QPushButton("Add task")
        b.clicked.connect(self.add_task)
        row.addWidget(b)
        b = QPushButton("Remove task")
        b.clicked.connect(self.remove_task)
        row.addWidget(b)
        row.addStretch()
        cv.addLayout(row)

        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))

        self.tabs = QTabWidget()
        self.tabs.addTab(self.preview, "Pages")
        self.tabs.addTab(where_box, "Where was I?")
        self.tabs.addTab(check_box, "Checklist")
        self.tabs.addTab(self.log, "Build log")

        split = QSplitter()
        split.addWidget(left)
        split.addWidget(self.details)
        split.addWidget(self.tabs)
        split.setSizes([380, 380, 540])
        split.setChildrenCollapsible(False)
        self.split = split

        welcome = QWidget()
        v = QVBoxLayout(welcome)
        v.addStretch()
        t = QLabel("Berlioz")
        f = QFont()
        f.setPointSize(28)
        t.setFont(f)
        t.setAlignment(Qt.AlignCenter)
        v.addWidget(t)
        s = QLabel("Plan and build music books written in Typst and LilyPond.")
        s.setAlignment(Qt.AlignCenter)
        s.setStyleSheet("color: gray")
        v.addWidget(s)
        row = QHBoxLayout()
        row.addStretch()
        for key in ("new", "open"):
            b = QPushButton(a[key].text())
            b.setMinimumWidth(160)
            b.clicked.connect(a[key].trigger)
            row.addWidget(b)
        row.addStretch()
        v.addSpacing(16)
        v.addLayout(row)
        v.addStretch()

        self.stack = QStackedWidget()
        self.stack.addWidget(welcome)
        self.stack.addWidget(split)
        self.setCentralWidget(self.stack)
        self.statusBar()

    def _update_enabled(self):
        has = self.book is not None
        building = self.build_thread is not None
        for k in ("build", "rebuild"):
            self.actions_[k].setEnabled(has and not building)
        for k in ("pdf", "folder", "details", "add_page", "add_chapter", "remove", "up", "down"):
            self.actions_[k].setEnabled(has)
        self.add_button.setEnabled(has)
        self.actions_["add_contents"].setEnabled(
            has and not any(i.kind == "contents" for i in self.book.items))
        self.stack.setCurrentIndex(1 if has else 0)

    # ---- opening books ---------------------------------------------------

    def open_book(self, path: Path, quiet: bool = False):
        try:
            root = core.find_root(path)
            book = core.load_book(root)
        except core.BerliozError as e:
            if not quiet:
                QMessageBox.warning(self, "Berlioz", str(e))
            return
        self.save_now()
        if self.book is not None:
            self.watcher.removePaths(self.watcher.files())
        self.book = book
        self.settings.setValue("last_book", str(root))
        self.watcher.addPath(str(root / core.MANIFEST))
        self.setWindowTitle(f"{book.title} — Berlioz")
        self.log.clear()
        self.preview.load(core.preview_pages(root))
        self.fill_tree()
        self.fill_checklist()
        self.refresh_where()
        self._update_enabled()
        self._status_bar()

    def choose_book(self):
        start = str(self.book.root.parent) if self.book else str(Path.home())
        d = QFileDialog.getExistingDirectory(self, "Open a book folder", start)
        if d:
            self.open_book(Path(d))

    def new_book(self):
        title, ok = QInputDialog.getText(self, "New book", "Title of the new book:")
        if not ok or not title.strip():
            return
        start = str(self.book.root.parent) if self.book else str(Path.home())
        parent = QFileDialog.getExistingDirectory(
            self, "Where should the book's folder go?", start)
        if not parent:
            return
        dest = Path(parent) / core.slugify(title)
        try:
            core.new_book(dest, title.strip())
        except core.BerliozError as e:
            QMessageBox.warning(self, "Berlioz", str(e))
            return
        self.open_book(dest)
        self.statusBar().showMessage(f"New book in {dest}. It starts with sample pages "
                                     "to show how things work.", 10000)

    def _manifest_changed_on_disk(self, path: str):
        # Saving replaces the file, which stops the watch: watch it again.
        QTimer.singleShot(200, lambda: self.watcher.addPath(path))
        try:
            mtime = os.stat(path).st_mtime
        except OSError:
            return
        if self.book is None or abs(mtime - self._own_write) < 0.001:
            return
        self.save_timer.stop()
        self.reload(keep_selection=True)
        self.statusBar().showMessage("book.toml was changed outside Berlioz: reloaded.", 6000)

    def reload(self, keep_selection: bool = True):
        if self.book is None:
            return
        key = self._current_key() if keep_selection else None
        try:
            self.book = core.load_book(self.book.root)
        except core.BerliozError as e:
            QMessageBox.warning(self, "Berlioz", f"Couldn't reload: {e}")
            return
        self.fill_tree(select_key=key)
        self.fill_checklist()
        self.refresh_where()
        self.setWindowTitle(f"{self.book.title} — Berlioz")
        self._update_enabled()

    # ---- the outline -----------------------------------------------------

    def _key(self, item: core.Item) -> str:
        if item.kind == "page":
            return item.file
        if item.kind == "chapter":
            return core.chapter_key(item.title)
        return "contents"

    def _current_key(self) -> str | None:
        cur = self.tree.currentItem()
        return self._key(cur.data(0, ITEM_ROLE)) if cur else None

    def _style_row(self, row: QTreeWidgetItem):
        item: core.Item = row.data(0, ITEM_ROLE)
        font = row.font(0)
        if item.kind == "page":
            row.setText(0, item.title or Path(item.file).stem)
            missing = self.book and not (self.book.root / item.file).is_file()
            row.setForeground(0, QBrush(QColor("#c03030")) if missing else QBrush())
            row.setToolTip(0, item.file + ("  (missing!)" if missing else ""))
            font.setBold(False)
            font.setItalic(False)
        elif item.kind == "chapter":
            row.setText(0, item.title)
            font.setBold(True)
            row.setToolTip(0, f"Chapter with {len(item.pages)} page(s)")
        else:
            row.setText(0, f"≡ {item.title}")
            row.setToolTip(0, "The contents page, made from your headings")
            font.setItalic(True)
        row.setFont(0, font)
        status = item.status
        if item.kind == "contents":
            row.setText(1, "")
        else:
            row.setText(1, f"{core.STATUS_MARK.get(status, '?')} {status}" if status else "")
            row.setForeground(1, QBrush(QColor(STATUS_COLOUR.get(status, "#777"))))
        icon = None
        page = core.page_map(self.book.root).get(self._key(item)) if self.book else None
        if page:
            icon = self.preview.thumbnail(page)
        row.setIcon(0, icon or QIcon())

    def _make_row(self, item: core.Item) -> QTreeWidgetItem:
        row = QTreeWidgetItem()
        row.setData(0, ITEM_ROLE, item)
        flags = Qt.ItemIsSelectable | Qt.ItemIsEnabled | Qt.ItemIsDragEnabled
        if item.kind == "chapter":
            flags |= Qt.ItemIsDropEnabled
        row.setFlags(flags)
        self._style_row(row)
        return row

    def fill_tree(self, select_key: str | None = None):
        self._refreshing = True
        collapsed = {self._key(self.tree.topLevelItem(i).data(0, ITEM_ROLE))
                    for i in range(self.tree.topLevelItemCount())
                    if not self.tree.topLevelItem(i).isExpanded()}
        self.tree.clear()
        select = None
        for item in self.book.items:
            row = self._make_row(item)
            self.tree.addTopLevelItem(row)
            if self._key(item) == select_key:
                select = row
            for p in item.pages:
                child = self._make_row(p)
                row.addChild(child)
                if self._key(p) == select_key:
                    select = child
            row.setExpanded(self._key(item) not in collapsed)
        self._refreshing = False
        self.tree.setCurrentItem(select)
        if select is None:
            self.details.show_item(None, self.book.root)

    def _tree_reordered(self):
        """Read the new order back from the tree into the book, then save."""
        items = []
        root = self.tree.invisibleRootItem()
        for i in range(root.childCount()):
            row = root.child(i)
            item: core.Item = row.data(0, ITEM_ROLE)
            if item.kind == "chapter":
                item.pages = [row.child(j).data(0, ITEM_ROLE) for j in range(row.childCount())]
            elif row.childCount():  # shouldn't happen, but never lose a page
                for j in reversed(range(row.childCount())):
                    root.insertChild(i + 1, row.takeChild(j))
                return self._tree_reordered()
            items.append(item)
        self.book.items = items
        self.schedule_save()
        self.statusBar().showMessage("New order saved. Build to see it in the PDF.", 5000)

    def _selection_changed(self, cur, _prev):
        if self._refreshing:
            return
        item = cur.data(0, ITEM_ROLE) if cur else None
        self.details.show_item(item, self.book.root)
        if item is not None:
            page = core.page_map(self.book.root).get(self._key(item))
            if page:
                self.preview.show_page(page)

    def _details_changed(self):
        cur = self.tree.currentItem()
        if cur:
            self._style_row(cur)
        self.schedule_save()

    def _double_clicked(self, row, _col):
        item = row.data(0, ITEM_ROLE)
        if item.kind == "page":
            self.open_in_editor(item.file)

    def _context_menu(self, pos):
        row = self.tree.itemAt(pos)
        menu = QMenu(self)
        if row and kind_of(row) == "page":
            item = row.data(0, ITEM_ROLE)
            menu.addAction("Open in Satie", lambda: self.open_in_editor(item.file))
            menu.addAction("Show in folder", lambda: self.show_in_folder(item.file))
            menu.addSeparator()
        menu.addMenu(self.add_menu)
        if row:
            menu.addAction(self.actions_["remove"])
        menu.exec(self.tree.viewport().mapToGlobal(pos))

    # ---- adding and removing ---------------------------------------------

    def _selected_chapter(self) -> core.Item | None:
        row = self.tree.currentItem()
        while row is not None:
            if kind_of(row) == "chapter":
                return row.data(0, ITEM_ROLE)
            row = row.parent()
        return None

    def add_page(self):
        chapters = [i for i in self.book.items if i.kind == "chapter"]
        dlg = AddPageDialog(self, chapters, self._selected_chapter())
        if dlg.exec() != QDialog.Accepted or not dlg.title.text().strip():
            return
        title = dlg.title.text().strip()
        place = dlg.place.currentData()
        folder = place.title if isinstance(place, core.Item) else (
            "front" if place == dlg.BEFORE else "back")
        rel = core.new_page_file(self.book.root, core.slugify(folder), title,
                                 dlg.template.currentText())
        page = core.Item(kind="page", file=rel, title=title, status="idea")
        items = self.book.items
        if isinstance(place, core.Item):
            cur = self.tree.currentItem()
            cur_item = cur.data(0, ITEM_ROLE) if cur else None
            if cur_item in place.pages:
                place.pages.insert(place.pages.index(cur_item) + 1, page)
            else:
                place.pages.append(page)
        elif place == dlg.BEFORE:
            first_ch = next((n for n, i in enumerate(items) if i.kind == "chapter"), len(items))
            items.insert(first_ch, page)
        else:
            items.append(page)
        self.save_now()
        self.fill_tree(select_key=rel)
        self.refresh_where()
        self.statusBar().showMessage(f"Made {rel}. Double-click it to start writing.", 8000)

    def add_chapter(self):
        title, ok = QInputDialog.getText(self, "Add a chapter", "Chapter title:")
        if not ok or not title.strip():
            return
        ch = core.Item(kind="chapter", title=title.strip(), status="idea")
        items = self.book.items
        sel = self._selected_chapter()
        if sel is not None:
            items.insert(items.index(sel) + 1, ch)
        else:
            last = max((n for n, i in enumerate(items) if i.kind == "chapter"), default=len(items) - 1)
            items.insert(last + 1, ch)
        self.save_now()
        self.fill_tree(select_key=core.chapter_key(ch.title))
        self._update_enabled()

    def add_contents(self):
        items = self.book.items
        first_ch = next((n for n, i in enumerate(items) if i.kind == "chapter"), len(items))
        items.insert(first_ch, core.Item(kind="contents", title="Contents"))
        self.save_now()
        self.fill_tree(select_key="contents")
        self._update_enabled()

    def remove_item(self):
        row = self.tree.currentItem()
        if row is None:
            return
        item: core.Item = row.data(0, ITEM_ROLE)
        name = item.title or item.file
        extra = ""
        if item.kind == "chapter" and item.pages:
            extra = f" and its {len(item.pages)} page(s)"
        answer = QMessageBox.question(
            self, "Remove from book",
            f"Take “{name}”{extra} out of the book?\n\n"
            "The files stay in the book's folder, so nothing is lost.")
        if answer != QMessageBox.Yes:
            return
        parent = row.parent()
        if parent is None:
            self.book.items.remove(item)
        else:
            parent.data(0, ITEM_ROLE).pages.remove(item)
        self.save_now()
        self.fill_tree()
        self.refresh_where()
        self._update_enabled()

    def new_exercise(self):
        item = self.details.item
        if item is None or item.kind != "page":
            return
        title, ok = QInputDialog.getText(self, "New exercise", "Exercise title:")
        if not ok or not title.strip():
            return
        ch = self._selected_chapter()
        folder = core.slugify(ch.title) if ch else Path(item.file).parent.name or "music"
        try:
            ly = core.new_exercise(self.book.root, item.file, folder, title.strip())
        except OSError as e:
            QMessageBox.warning(self, "Berlioz", f"Couldn't make the exercise: {e}")
            return
        self.details.refresh_files()
        self.open_in_editor(ly)
        self.statusBar().showMessage(
            f"Made {ly} and added it to the end of {item.file}.", 8000)

    # ---- checklist and notes ---------------------------------------------

    def fill_checklist(self):
        self._refreshing = True
        self.checklist.clear()
        for c in self.book.checklist:
            it = QListWidgetItem(c.get("task", ""))
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable | Qt.ItemIsEditable)
            it.setCheckState(Qt.Checked if c.get("done") else Qt.Unchecked)
            self.checklist.addItem(it)
        self._refreshing = False
        self._update_checklist_tab()

    def _checklist_changed(self, _item=None):
        if self._refreshing:
            return
        self.book.checklist = [
            {"task": self.checklist.item(i).text(),
             "done": self.checklist.item(i).checkState() == Qt.Checked}
            for i in range(self.checklist.count()) if self.checklist.item(i).text().strip()]
        self._update_checklist_tab()
        self.schedule_save()

    def _update_checklist_tab(self):
        total = len(self.book.checklist)
        done = sum(1 for c in self.book.checklist if c.get("done"))
        self.tabs.setTabText(2, f"Checklist ({done}/{total})" if total else "Checklist")

    def add_task(self):
        it = QListWidgetItem("New task")
        it.setFlags(it.flags() | Qt.ItemIsUserCheckable | Qt.ItemIsEditable)
        it.setCheckState(Qt.Unchecked)
        self.checklist.addItem(it)
        self.checklist.setCurrentItem(it)
        self.checklist.editItem(it)

    def remove_task(self):
        row = self.checklist.currentRow()
        if row >= 0:
            self.checklist.takeItem(row)
            self._checklist_changed()

    def add_note(self):
        text = self.note_edit.text().strip()
        if text and self.book:
            core.add_note(self.book.root, text)
            self.note_edit.clear()
            self.refresh_where()

    def refresh_where(self):
        if self.book is None:
            return
        b = self.book
        esc = lambda s: (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
        html = []

        counts: dict[str, int] = {}
        unfinished = []
        def tally(item, where=""):
            counts[item.status or "(none)"] = counts.get(item.status or "(none)", 0) + 1
            if item.status != "done":
                unfinished.append((item, where))
        for it in b.items:
            if it.kind == "page":
                tally(it)
            elif it.kind == "chapter":
                if it.status != "done" and it.notes:
                    unfinished.append((it, ""))
                for p in it.pages:
                    tally(p, it.title)

        notes = core.recent_notes(b.root, 8)
        html.append("<h3>Recent notes</h3>")
        if notes:
            html.append("<ul>" + "".join(f"<li>{esc(n)}</li>" for n in notes) + "</ul>")
        else:
            html.append("<p style='color:gray'>None yet. Type one below before you stop "
                        "for the day.</p>")

        problems = core.check_book(b)
        if problems:
            html.append("<h3>Things to look at</h3><ul>")
            html += [f"<li style='color:#b03030'>{esc(p)}</li>" for p in problems]
            html.append("</ul>")

        when = core.last_build_time(b.root)
        html.append("<h3>Since the last build</h3>")
        if when is None:
            html.append("<p>Not built yet.</p>")
        else:
            changed = core.changed_since_build(b.root)
            html.append(f"<p>Last built {when.strftime('%d %b %Y, %H:%M')}.</p>")
            if changed:
                html.append("<p>Changed since then:</p><ul>")
                html += [f"<li><a href='file:///{esc(f)}'>{esc(f)}</a></li>" for f in changed[:20]]
                if len(changed) > 20:
                    html.append(f"<li>…and {len(changed) - 20} more</li>")
                html.append("</ul>")
            else:
                html.append("<p>Nothing has changed.</p>")

        html.append("<h3>Progress</h3><p>")
        order = core.STATUSES + [s for s in counts if s not in core.STATUSES]
        html.append(" &nbsp; ".join(
            f"<span style='color:{STATUS_COLOUR.get(s, '#777')}'>"
            f"{core.STATUS_MARK.get(s, '')} {s}: {counts[s]}</span>"
            for s in order if s in counts))
        html.append("</p>")
        if unfinished:
            html.append("<p>Not done yet:</p><ul>")
            for item, ch in unfinished[:25]:
                label = esc(item.title or item.file)
                if item.kind == "chapter":
                    label = f"<b>Chapter: {label}</b>"
                where = f" <span style='color:gray'>({esc(ch)})</span>" if ch else ""
                st = f" — {esc(item.status)}" if item.status else ""
                note = f"<br><i style='color:gray'>{esc(item.notes)}</i>" if item.notes else ""
                key = esc(self._key(item)).replace("'", "&#39;")
                html.append(f"<li><a href='item:{key}'>{label}</a>{where}{st}{note}</li>")
            html.append("</ul>")
        self.where.setHtml("".join(html))

    def _where_link(self, url: QUrl):
        text = url.toString()
        if text.startswith("item:"):
            self.select_key(text[len("item:"):])
            self.tabs.setCurrentIndex(0)
        else:
            self.open_in_editor(url.path().lstrip("/"))

    def select_key(self, key: str):
        root = self.tree.invisibleRootItem()
        rows = [root.child(i) for i in range(root.childCount())]
        rows += [r.child(j) for r in list(rows) for j in range(r.childCount())]
        for row in rows:
            if self._key(row.data(0, ITEM_ROLE)) == key:
                self.tree.setCurrentItem(row)
                self.tree.scrollToItem(row)
                return

    # ---- files and editors -----------------------------------------------

    def open_in_editor(self, rel: str):
        path = self.book.root / rel
        if not path.exists():
            QMessageBox.warning(self, "Berlioz", f"{rel} doesn't exist.")
            return
        if path.suffix.lower() in (".typ", ".ly", ".ily"):
            subprocess.Popen([sys.executable, str(SATIE), str(path)], cwd=self.book.root,
                             start_new_session=True)
            return
        cmd = self.settings.value("editor", "")
        if cmd:
            try:
                subprocess.Popen([*shlex.split(cmd), str(path)], cwd=self.book.root,
                                 start_new_session=True)
                return
            except OSError as e:
                QMessageBox.warning(self, "Berlioz", f"Couldn't start “{cmd}”: {e}\n\n"
                                    "Opening it with the system's default app instead.")
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def show_in_folder(self, rel: str):
        QDesktopServices.openUrl(QUrl.fromLocalFile(str((self.book.root / rel).parent)))

    def open_folder(self):
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.book.root)))

    def open_pdf(self):
        pdf = self.book.pdf_path
        if pdf.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(pdf)))
        else:
            self.statusBar().showMessage("There's no PDF yet: build the book first.", 5000)

    def choose_editor(self):
        current = self.settings.value("editor", "")
        cmd, ok = QInputDialog.getText(
            self, "Editor",
            "Pages and music open in Satie. Command to open other files with,\n"
            "such as notes.md, e.g.  code   kate   gnome-text-editor\n"
            "Leave empty to use the system's default app.", text=current)
        if ok:
            self.settings.setValue("editor", cmd.strip())

    def edit_details(self):
        dlg = BookDetailsDialog(self, self.book)
        if dlg.exec() == QDialog.Accepted:
            dlg.apply()
            self.save_now()
            self.setWindowTitle(f"{self.book.title} — Berlioz")

    # ---- saving ----------------------------------------------------------

    def schedule_save(self):
        self.save_timer.start()

    def save_now(self):
        self.save_timer.stop()
        if self.book is None:
            return
        try:
            core.save_book(self.book)
            self._own_write = os.stat(self.book.root / core.MANIFEST).st_mtime
        except Exception as e:
            QMessageBox.critical(self, "Berlioz", f"Couldn't save book.toml: {e}")

    # ---- building --------------------------------------------------------

    def build(self, force: bool):
        if self.book is None or self.build_thread is not None:
            return
        self.save_now()
        self.log.clear()
        self.log.appendPlainText("Building…")
        self.statusBar().showMessage("Building…")
        self.build_thread = BuildThread(self.book.root, force)
        self.build_thread.line.connect(self.log.appendPlainText)
        self.build_thread.done.connect(self._build_done)
        self.build_thread.start()
        self._update_enabled()

    def _build_done(self, res, error: str):
        self.build_thread.wait()
        self.build_thread = None
        self._update_enabled()
        if error:
            self.log.appendPlainText("\n" + error)
        if res is not None:
            for line in res.typst_messages:
                self.log.appendPlainText(line)
        if res is not None and res.ok:
            self.log.appendPlainText(f"\nPDF ready: {res.pdf}")
            self.preview.load(core.preview_pages(self.book.root))
            self.fill_tree(select_key=self._current_key())
            n = len(self.preview.labels)
            self.statusBar().showMessage(f"Built: {n} page{'s' if n != 1 else ''}.", 8000)
        else:
            self.log.appendPlainText("\nThe build didn't finish. The first problem is "
                                     "listed above.")
            self.tabs.setCurrentIndex(3)
            self.statusBar().showMessage("Build failed: see the build log.", 8000)
        self.refresh_where()
        self._status_bar()

    def _status_bar(self):
        when = core.last_build_time(self.book.root) if self.book else None
        text = f"Last build: {when.strftime('%d %b %H:%M')}" if when else "Not built yet"
        if not hasattr(self, "_sb_label"):
            self._sb_label = QLabel()
            self.statusBar().addPermanentWidget(self._sb_label)
        self._sb_label.setText(text + "   ")

    # ---- window events ---------------------------------------------------

    def changeEvent(self, e):
        super().changeEvent(e)
        if e.type() == e.Type.ActivationChange and self.isActiveWindow() and self.book:
            # Back from the editor: show what changed, and refresh music lists.
            self.refresh_where()
            if self.details.item is not None and self.details.item.kind == "page":
                self.details.refresh_files()

    def closeEvent(self, e):
        self.save_now()
        if self.build_thread is not None:
            self.build_thread.wait(30000)
        self.settings.setValue("geometry", self.saveGeometry())
        super().closeEvent(e)


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("Berlioz")
    app.setOrganizationName("berlioz")
    start = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    win = MainWindow(start)
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())

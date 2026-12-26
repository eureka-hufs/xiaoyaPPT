#!/usr/bin/env python3
"""Graphical Xiaoya course-material downloader (PyQt5, Windows)."""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import sys
import threading

from PyQt5.QtCore import QCoreApplication, QSize, QStandardPaths, Qt, QThread, QTimer, QUrl, pyqtSignal
from PyQt5.QtGui import QColor, QDesktopServices, QFont, QIcon, QPixmap
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStyle,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

import xiaoya_core as core

class FetchCoursesThread(QThread):
    succeeded = pyqtSignal(object)
    failed = pyqtSignal(str, bool)

    def __init__(self, token: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._token = token

    def run(self) -> None:
        client = None
        try:
            client = core.XiaoyaClient(self._token)
            self.succeeded.emit(core.list_courses(client))
        except core.AuthExpired as exc:
            self.failed.emit(str(exc), True)
        except Exception as exc:  # keep the GUI responsive on unexpected errors
            self.failed.emit(core.safe_error(exc), False)
        finally:
            if client is not None:
                client.close()

class FetchResourcesThread(QThread):
    succeeded = pyqtSignal(str, object)
    failed = pyqtSignal(str, str, bool)

    def __init__(self, token: str, course_id: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._token = token
        self._course_id = course_id

    def run(self) -> None:
        client = None
        try:
            client = core.XiaoyaClient(self._token)
            rows = core.get_course_resources(client, self._course_id)
            self.succeeded.emit(self._course_id, core.build_resource_tree(rows))
        except core.AuthExpired as exc:
            self.failed.emit(self._course_id, str(exc), True)
        except Exception as exc:
            self.failed.emit(self._course_id, core.safe_error(exc), False)
        finally:
            if client is not None:
                client.close()

class DownloadThread(QThread):
    file_started = pyqtSignal(int, int, object)
    bytes_progress = pyqtSignal(int, int)
    file_finished = pyqtSignal(int, object)
    file_failed = pyqtSignal(int, object, str)
    retry_message = pyqtSignal(str)
    completed = pyqtSignal(object)

    def __init__(
        self,
        token: str,
        course: core.Course,
        files: list[core.ResourceFile],
        course_dir: Path,
        *,
        force: bool = False,
        retries: int = 3,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._token = token
        self._course = course
        self._files = files
        self._course_dir = course_dir
        self._force = force
        self._retries = retries
        self.cancel_event = threading.Event()

    def cancel(self) -> None:
        self.cancel_event.set()

    def run(self) -> None:
        client = None
        total = len(self._files)
        summary: dict = {
            "total": total,
            "downloaded": 0,
            "skipped": 0,
            "failed": [],
            "total_bytes": 0,
            "cancelled": False,
            "auth_expired": False,
        }
        try:
            client = core.XiaoyaClient(self._token)
            records = core.read_manifest_records(self._course_dir, self._course)
            for index, item in enumerate(self._files, 1):
                if self.cancel_event.is_set():
                    summary["cancelled"] = True
                    break
                self.file_started.emit(index, total, item)
                try:
                    result = core.download_file(
                        client,
                        item,
                        self._course_dir,
                        force=self._force,
                        retries=self._retries,
                        on_bytes=lambda done, size: self.bytes_progress.emit(done, size),
                        notify=lambda text: self.retry_message.emit(text),
                        cancel_event=self.cancel_event,
                    )
                    records[item.id] = result.record
                    core.write_manifest(self._course_dir, self._course, records.values())
                    if result.skipped:
                        summary["skipped"] += 1
                    else:
                        summary["downloaded"] += 1
                    summary["total_bytes"] += int(result.record["size"])
                    self.file_finished.emit(
                        index,
                        {"item": item, "record": result.record, "skipped": result.skipped},
                    )
                except core.DownloadCancelled:
                    summary["cancelled"] = True
                    break
                except core.AuthExpired as exc:
                    summary["auth_expired"] = True
                    summary["failed"].append((item.id, str(exc)))
                    self.file_failed.emit(index, item, str(exc))
                    break
                except core.XiaoyaError as exc:
                    summary["failed"].append((item.id, str(exc)))
                    self.file_failed.emit(index, item, str(exc))
            if records:
                core.write_manifest(self._course_dir, self._course, records.values())
        except Exception as exc:
            # This covers errors before the per-file loop (e.g. a manifest I/O issue).
            summary["failed"].append(("", core.safe_error(exc)))
        finally:
            if client is not None:
                client.close()
            self.completed.emit(summary)

class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("小雅课程资料下载器")
        self.resize(1080, 760)
        self.setMinimumSize(860, 660)
        icon_path = resource_path("assets/app.ico")
        if icon_path.exists():
            self.setWindowIcon(QIcon(str(icon_path)))

        # Cookie-derived access token for this run only. Never persisted here.
        self.token: str | None = None
        self.courses: list[core.Course] = []
        self.current_course: core.Course | None = None
        self.resource_tree: list[core.ResourceNode] = []
        self._file_items: dict[str, QTreeWidgetItem] = {}
        self._folder_items: list[QTreeWidgetItem] = []
        self._busy = False
        self._loading_courses = False
        self._loading_resources = False
        self._updating_tree = False
        self._closing_pending = False
        self._current_item: core.ResourceFile | None = None
        self._progress_index = 0
        self._courses_thread: FetchCoursesThread | None = None
        self._resources_thread: FetchResourcesThread | None = None
        self._download_thread: DownloadThread | None = None
        self._last_course_dir: Path | None = None

        self._build_ui()
        self._apply_style()
        self._refresh_controls()
        QTimer.singleShot(0, self._bootstrap)

    # ------------------------------------------------------------------ UI
    def _apply_style(self) -> None:
        self.setStyleSheet(
            """
            QMainWindow, QWidget#central { background: #F2F6F8; }
            QLabel { color: #254651; }
            QLabel#sectionTitle { color: #173C48; font-size: 14px; font-weight: 700; }
            QLabel#hint { color: #708692; font-size: 12px; }
            QFrame#card { background: white; border: 1px solid #E0E9EE; border-radius: 14px; }
            QPushButton { font-family: "Microsoft YaHei UI"; }
            QPushButton#primary {
                background: #18A875; color: white; border: none; border-radius: 10px;
                padding: 11px 25px; font-size: 14px; font-weight: 700; min-height: 20px;
            }
            QPushButton#primary:hover { background: #118C60; }
            QPushButton#primary:pressed { background: #0D7651; }
            QPushButton#primary:disabled { background: #BCE1D3; color: #F4FCF9; }
            QPushButton#secondary {
                background: #F9FCFD; color: #31535F; border: 1px solid #D4E1E8;
                border-radius: 8px; padding: 7px 13px; font-size: 12px; font-weight: 600;
            }
            QPushButton#secondary:hover { background: #EAF6F2; border-color: #9FD3C0; color: #117958; }
            QPushButton#secondary:disabled { color: #A8B7BE; background: #F4F7F8; border-color: #E6EDF0; }
            QPushButton#danger {
                background: #FFF3F0; color: #B44734; border: 1px solid #F2C6BC;
                border-radius: 8px; padding: 8px 15px; font-size: 12px; font-weight: 600;
            }
            QPushButton#danger:hover { background: #FFE7E1; }
            QPushButton#danger:disabled { color: #D4B5AE; border-color: #F0DFDA; background: #FCF8F7; }
            QComboBox {
                background: #FBFDFE; border: 1px solid #D3E0E7; border-radius: 9px;
                padding: 9px 13px; font-size: 13px; color: #1D3D49; min-height: 21px;
            }
            QComboBox:hover { border-color: #9ACDBB; }
            QComboBox:focus { border-color: #19A974; }
            QComboBox:disabled { background: #F3F6F7; color: #8CA0A9; }
            QComboBox QAbstractItemView {
                background: white; border: 1px solid #D3E0E7; selection-background-color: #DDF3EB;
                selection-color: #123E32; outline: 0; padding: 4px; font-size: 13px;
            }
            QTreeWidget {
                border: 1px solid #DEE8ED; border-radius: 10px; background: #FCFDFE;
                alternate-background-color: #F6FAFB; outline: 0; font-size: 13px; color: #23444F;
            }
            QTreeWidget::item { padding: 4px 2px; min-height: 24px; }
            QTreeWidget::item:hover { background: #EDF8F4; }
            QTreeWidget::item:selected { background: #D8F2E8; color: #123E32; }
            QHeaderView::section {
                background: #F0F5F7; color: #56707B; border: none; border-bottom: 1px solid #DEE8ED;
                padding: 8px 8px; font-size: 12px; font-weight: 700;
            }
            QLineEdit {
                background: #FBFDFE; border: 1px solid #D3E0E7; border-radius: 8px;
                padding: 8px 10px; font-size: 12px; color: #244550;
            }
            QLineEdit:focus { border-color: #19A974; }
            QLineEdit:disabled { background: #F3F6F7; color: #80959E; }
            QLineEdit#cookieInput {
                background: #F5FBF9; border: 1px solid #A9D8C7; font-size: 13px;
                padding: 9px 11px; color: #173F35;
            }
            QLineEdit#cookieInput:focus { border: 1px solid #18A875; background: white; }
            QLineEdit#cookieInput:disabled { background: #F1F5F4; color: #80959E; }
            QCheckBox { color: #536D78; font-size: 12px; spacing: 7px; }
            QCheckBox::indicator { width: 16px; height: 16px; }
            QCheckBox:disabled { color: #9CADB5; }
            QPlainTextEdit#logView {
                background: #F8FBFC; color: #506A75; border: 1px solid #E2EBEF;
                border-radius: 8px; padding: 6px 8px; font-size: 11px;
            }
            QSplitter#contentSplitter::handle:vertical {
                background: #E8EFF2; height: 4px; border-radius: 2px; margin: 1px 0px;
            }
            QSplitter#contentSplitter::handle:vertical:hover { background: #B9D9CE; }
            QProgressBar {
                background: #E2ECEF; border: none; border-radius: 4px; max-height: 8px; min-height: 8px;
            }
            QProgressBar::chunk { background: #20AD7B; border-radius: 4px; }
            QScrollBar:vertical { background: #F4F8FA; width: 11px; margin: 2px; border-radius: 5px; }
            QScrollBar::handle:vertical { background: #BDD0D8; min-height: 28px; border-radius: 4px; margin: 1px; }
            QScrollBar::handle:vertical:hover { background: #8FBBAC; }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
            QScrollBar:horizontal { background: #F4F8FA; height: 10px; margin: 2px; border-radius: 5px; }
            QScrollBar::handle:horizontal { background: #BDD0D8; min-width: 28px; border-radius: 4px; margin: 1px; }
            QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0px; }
            QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal { background: transparent; }
            """
        )

    def _build_ui(self) -> None:
        central = QWidget()
        central.setObjectName("central")
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(22, 16, 22, 16)
        root.setSpacing(10)

        # Cookie and course selection
        course_card = QFrame()
        course_card.setObjectName("card")
        c_layout = QVBoxLayout(course_card)
        c_layout.setContentsMargins(18, 11, 18, 11)
        c_layout.setSpacing(6)
        c_top = QHBoxLayout()
        c_top.setSpacing(10)
        step1 = QLabel("Cookie 与课程")
        step1.setObjectName("sectionTitle")
        self.course_count_label = QLabel("等待 Cookie")
        self.course_count_label.setObjectName("hint")
        self.connection_label = QLabel("正在启动…")
        self.connection_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        c_top.addWidget(step1)
        c_top.addStretch(1)
        c_top.addWidget(self.connection_label)
        c_top.addWidget(self.course_count_label)
        c_layout.addLayout(c_top)
        cookie_row = QHBoxLayout()
        cookie_row.setSpacing(9)
        cookie_tag = QLabel("小雅 Cookie")
        cookie_tag.setObjectName("hint")
        cookie_row.addWidget(cookie_tag)
        self.cookie_edit = QLineEdit()
        self.cookie_edit.setObjectName("cookieInput")
        self.cookie_edit.setEchoMode(QLineEdit.Password)
        self.cookie_edit.setPlaceholderText("粘贴任意小雅账号的完整 Cookie（或 access-token），每次可换不同账号")
        self.cookie_edit.setClearButtonEnabled(True)
        self.cookie_edit.setMinimumHeight(38)
        self.cookie_edit.setToolTip("直接粘贴浏览器请求头里的 Cookie 值；程序只解析并保存到本次运行的内存中，不写入磁盘")
        self.cookie_edit.returnPressed.connect(self._connect_with_cookie)
        self.show_cookie_check = QCheckBox("显示 Cookie")
        self.show_cookie_check.toggled.connect(
            lambda checked: self.cookie_edit.setEchoMode(
                QLineEdit.Normal if checked else QLineEdit.Password
            )
        )
        self.connect_button = QPushButton("读取课程")
        self.connect_button.setObjectName("primary")
        self.connect_button.setMinimumHeight(38)
        self.connect_button.setToolTip("用输入的 Cookie 建立本次会话，重新读取该账号看到的课程")
        self.connect_button.clicked.connect(self._connect_with_cookie)
        cookie_row.addWidget(self.cookie_edit, 1)
        cookie_row.addWidget(self.show_cookie_check)
        cookie_row.addWidget(self.connect_button)
        c_layout.addLayout(cookie_row)
        c_row = QHBoxLayout()
        c_row.setSpacing(9)
        self.course_combo = QComboBox()
        self.course_combo.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.course_combo.setMinimumHeight(39)
        self.course_combo.setMaxVisibleItems(18)
        self.course_combo.currentIndexChanged.connect(self._on_course_changed)
        self.refresh_button = QPushButton("刷新当前课程")
        self.refresh_button.setObjectName("secondary")
        self.refresh_button.setMinimumHeight(39)
        self.refresh_button.clicked.connect(self._refresh_courses_clicked)
        c_row.addWidget(self.course_combo, 1)
        c_row.addWidget(self.refresh_button)
        c_layout.addLayout(c_row)
        self.course_info_label = QLabel("尚未连接：请粘贴任意小雅账号的 Cookie 后点击“读取课程”。")
        self.course_info_label.setObjectName("hint")
        c_layout.addWidget(self.course_info_label)
        root.addWidget(course_card)

        # Resource selection + resizable log area
        content_card = QFrame()
        content_card.setObjectName("card")
        r_layout = QVBoxLayout(content_card)
        r_layout.setContentsMargins(18, 11, 18, 11)
        r_layout.setSpacing(7)
        r_top = QHBoxLayout()
        step2 = QLabel("选择要下载的资料")
        step2.setObjectName("sectionTitle")
        self.selection_label = QLabel("尚未选择课程")
        self.selection_label.setObjectName("hint")
        r_top.addWidget(step2)
        r_top.addStretch(1)
        r_top.addWidget(self.selection_label)
        r_layout.addLayout(r_top)
        tools = QHBoxLayout()
        tools.setSpacing(7)
        self.recommend_button = QPushButton("推荐选择：PPT / 课件")
        self.select_all_button = QPushButton("全选可选")
        self.clear_button = QPushButton("清空")
        for button in (self.recommend_button, self.select_all_button, self.clear_button):
            button.setObjectName("secondary")
            button.setCursor(Qt.PointingHandCursor)
            tools.addWidget(button)
        self.recommend_button.clicked.connect(self._apply_recommended)
        self.select_all_button.clicked.connect(lambda: self._set_all_allowed(True))
        self.clear_button.clicked.connect(lambda: self._set_all_allowed(False))
        tools.addStretch(1)
        self.restriction_label = QLabel("")
        self.restriction_label.setObjectName("hint")
        tools.addWidget(self.restriction_label)
        r_layout.addLayout(tools)

        self.tree = QTreeWidget()
        self.tree.setColumnCount(3)
        self.tree.setHeaderLabels(["资料名称", "格式", "状态"])
        self.tree.setAlternatingRowColors(True)
        self.tree.setUniformRowHeights(True)
        self.tree.setAnimated(True)
        self.tree.setSelectionMode(QAbstractItemView.NoSelection)
        self.tree.setFocusPolicy(Qt.NoFocus)
        self.tree.setMinimumHeight(50)
        self.tree.setIconSize(QSize(18, 18))
        header_view = self.tree.header()
        header_view.setStretchLastSection(False)
        header_view.setSectionResizeMode(0, QHeaderView.Stretch)
        header_view.setSectionResizeMode(1, QHeaderView.Fixed)
        header_view.setSectionResizeMode(2, QHeaderView.Fixed)
        self.tree.setColumnWidth(1, 84)
        self.tree.setColumnWidth(2, 138)
        self.tree.itemChanged.connect(self._on_tree_item_changed)

        log_panel = QWidget()
        log_panel.setObjectName("logPanel")
        # Keep enough room for both the caption and at least one log line.
        log_panel.setMinimumHeight(64)
        log_layout = QVBoxLayout(log_panel)
        log_layout.setContentsMargins(0, 0, 0, 0)
        log_layout.setSpacing(3)
        log_label = QLabel("运行记录")
        log_label.setObjectName("hint")
        log_layout.addWidget(log_label)
        self.log_view = QPlainTextEdit()
        self.log_view.setObjectName("logView")
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(800)
        self.log_view.setMinimumHeight(44)
        self.log_view.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.log_view.setPlainText("等待操作。选好课程和资料后，点击右下角“开始下载”。")
        log_layout.addWidget(self.log_view, 1)

        self.content_splitter = QSplitter(Qt.Vertical)
        self.content_splitter.setObjectName("contentSplitter")
        self.content_splitter.setHandleWidth(6)
        self.content_splitter.setChildrenCollapsible(False)
        self.content_splitter.addWidget(self.tree)
        self.content_splitter.addWidget(log_panel)
        self.content_splitter.setStretchFactor(0, 4)
        self.content_splitter.setStretchFactor(1, 1)
        self.content_splitter.setSizes([300, 64])
        r_layout.addWidget(self.content_splitter, 1)
        root.addWidget(content_card, 1)

        # Destination
        dest_card = QFrame()
        dest_card.setObjectName("card")
        d_layout = QVBoxLayout(dest_card)
        d_layout.setContentsMargins(18, 11, 18, 11)
        d_layout.setSpacing(7)
        step3 = QLabel("保存位置")
        step3.setObjectName("sectionTitle")
        d_layout.addWidget(step3)
        d_row = QHBoxLayout()
        d_row.setSpacing(8)
        self.dest_edit = QLineEdit()
        downloads = QStandardPaths.writableLocation(QStandardPaths.DownloadLocation)
        default_root = Path(downloads) / "小雅课程资料" if downloads else Path.home() / "Downloads" / "小雅课程资料"
        self.dest_edit.setText(str(default_root))
        self.dest_edit.setPlaceholderText("选择或输入保存文件夹")
        self.dest_edit.setClearButtonEnabled(True)
        self.dest_edit.textChanged.connect(self._update_destination_preview)
        self.browse_button = QPushButton("浏览…")
        self.browse_button.setObjectName("secondary")
        self.browse_button.setMinimumHeight(36)
        self.browse_button.clicked.connect(self._browse_directory)
        d_row.addWidget(self.dest_edit, 1)
        d_row.addWidget(self.browse_button)
        d_layout.addLayout(d_row)
        options = QHBoxLayout()
        options.setSpacing(18)
        self.session_subfolder_check = QCheckBox("按 Cookie 会话区分账号")
        self.session_subfolder_check.setChecked(True)
        self.session_subfolder_check.setToolTip(
            "勾选后保存到：根目录 / 账号_<Cookie指纹> / 课程名 / 原目录 / 文件名。"
            "不同 Cookie 自动分开存放；同一 Cookie 每次映射到同一个文件夹。"
        )
        self.session_subfolder_check.stateChanged.connect(self._update_destination_preview)
        self.course_subfolder_check = QCheckBox("按课程名建子文件夹")
        self.course_subfolder_check.setChecked(True)
        self.course_subfolder_check.setToolTip("勾选后保存到：账号会话目录 / 课程名 / 原始资料目录 / 文件名")
        self.course_subfolder_check.stateChanged.connect(self._update_destination_preview)
        self.force_check = QCheckBox("强制重新下载并覆盖已有同名文件")
        options.addWidget(self.session_subfolder_check)
        options.addWidget(self.course_subfolder_check)
        options.addWidget(self.force_check)
        options.addStretch(1)
        d_layout.addLayout(options)
        self.destination_preview = QLabel("最终目录：选择课程后显示")
        self.destination_preview.setObjectName("hint")
        self.destination_preview.setWordWrap(False)
        self.destination_preview.setTextInteractionFlags(Qt.TextSelectableByMouse)
        d_layout.addWidget(self.destination_preview)
        root.addWidget(dest_card)

        # Bottom actions
        footer = QHBoxLayout()
        footer.setSpacing(10)
        status_box = QVBoxLayout()
        status_box.setSpacing(7)
        self.status_label = QLabel("准备就绪")
        self.status_label.setStyleSheet("color:#47636F; font-size:12px;")
        self.status_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.status_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.progress_bar = QProgressBar()
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setRange(0, 1)
        self.progress_bar.setValue(0)
        self.progress_bar.setFixedHeight(8)
        status_box.addWidget(self.status_label)
        status_box.addWidget(self.progress_bar)
        footer.addLayout(status_box, 1)
        self.open_folder_button = QPushButton("打开保存文件夹")
        self.open_folder_button.setObjectName("secondary")
        self.open_folder_button.clicked.connect(self._open_target_folder)
        self.cancel_button = QPushButton("取消下载")
        self.cancel_button.setObjectName("danger")
        self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self._cancel_download)
        self.download_button = QPushButton("开始下载")
        self.download_button.setObjectName("primary")
        self.download_button.setCursor(Qt.PointingHandCursor)
        self.download_button.clicked.connect(self._start_download)
        footer.addWidget(self.open_folder_button)
        footer.addWidget(self.cancel_button)
        footer.addWidget(self.download_button)
        root.addLayout(footer)

    def _set_connection(self, text: str, state: str) -> None:
        styles = {
            "loading": "color:#9A6800; font-size:12px; font-weight:600; padding:0px;",
            "ok": "color:#087C59; font-size:12px; font-weight:600; padding:0px;",
            "error": "color:#B34C3B; font-size:12px; font-weight:600; padding:0px;",
            "idle": "color:#6D8490; font-size:12px; font-weight:600; padding:0px;",
        }
        self.connection_label.setText("● " + text)
        self.connection_label.setStyleSheet(styles.get(state, styles["idle"]))

    def append_log(self, message: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        self.log_view.appendPlainText(f"{stamp}  {message}")
        self.log_view.verticalScrollBar().setValue(self.log_view.verticalScrollBar().maximum())

    # --------------------------------------------------------- Cookie/courses
    def _bootstrap(self) -> None:
        self.token = None
        self._set_connection("等待 Cookie", "idle")
        self.course_count_label.setText("等待 Cookie")
        self.course_info_label.setText("尚未连接：请粘贴任意小雅账号的 Cookie 后点击“读取课程”。")
        self.status_label.setText("准备就绪：请先粘贴 Cookie。")
        self.course_combo.blockSignals(True)
        self.course_combo.clear()
        self.course_combo.addItem("先粘贴 Cookie 并点击“读取课程”")
        self.course_combo.blockSignals(False)
        self._clear_tree("粘贴任意小雅账号的 Cookie 后，课程与资料会显示在这里。")
        self._refresh_controls()
        self.cookie_edit.setFocus()

    def _begin_new_cookie_session(self, token: str) -> None:
        """Replace the in-memory identity and discard all data from the old one."""
        self.token = token
        self.courses = []
        self.current_course = None
        self.resource_tree = []
        self.cookie_edit.clear()
        if self.show_cookie_check.isChecked():
            self.show_cookie_check.setChecked(False)
        self.course_combo.blockSignals(True)
        self.course_combo.clear()
        self.course_combo.addItem("正在读取该 Cookie 的课程…")
        self.course_combo.blockSignals(False)
        self.course_count_label.setText("正在识别 Cookie…")
        self.course_info_label.setText("正在读取这个 Cookie 对应账号的课程…")
        self._clear_tree("正在读取该 Cookie 对应账号的课程…")
        self._update_destination_preview()
        self.append_log("已接收本次 Cookie，正在重新读取它对应账号的课程。")
        self._start_load_courses()

    def _connect_with_cookie(self) -> None:
        if self._busy or self._loading_courses or self._loading_resources:
            return
        raw = self.cookie_edit.text().strip()
        if not raw:
            if self.token:
                self.append_log("Cookie 输入框为空，刷新本次 Cookie 对应账号的课程。")
                self._start_load_courses()
            else:
                QMessageBox.information(
                    self, "需要 Cookie", "请先粘贴任意小雅账号的完整 Cookie，再点击“读取课程”。"
                )
                self.cookie_edit.setFocus()
            return
        try:
            _cookie_name, token = core.token_from_input(raw)
            if len(token) < 16:
                raise core.XiaoyaError("access-token 长度异常，请确认复制的是完整 Cookie。")
        except core.XiaoyaError as exc:
            QMessageBox.warning(self, "Cookie 无法识别", str(exc))
            self.cookie_edit.setFocus()
            self.cookie_edit.selectAll()
            return
        self._begin_new_cookie_session(token)

    def _handle_auth_expired(self, message: str) -> None:
        self.token = None
        self.courses = []
        self.current_course = None
        self.resource_tree = []
        self.course_combo.blockSignals(True)
        self.course_combo.clear()
        self.course_combo.addItem("Cookie 已失效，请粘贴新的 Cookie 后重新读取")
        self.course_combo.blockSignals(False)
        self._set_connection("Cookie 无效或已过期", "error")
        self.course_count_label.setText("请重新提供 Cookie")
        self.course_info_label.setText("当前 Cookie 无法登录或没有访问权限，请换一个有效的小雅账号 Cookie。")
        self.status_label.setText(message)
        self.append_log("当前 Cookie 无效或已过期，已清除本次会话的课程数据。请粘贴新的 Cookie 重试。")
        self._clear_tree("当前 Cookie 无效或已过期，请在 Cookie 输入框粘贴新的 Cookie。")
        self._update_destination_preview()
        self._refresh_controls()
        self.cookie_edit.setFocus()

    def _refresh_courses_clicked(self) -> None:
        if self._busy or self._loading_courses or self._loading_resources:
            return
        if not self.token:
            self._connect_with_cookie()
            return
        self._start_load_courses()

    def _start_load_courses(self) -> None:
        if not self.token or self._busy or self._loading_courses:
            return
        self._loading_courses = True
        self._loading_resources = False
        self._set_connection("正在连接小雅…", "loading")
        self.course_count_label.setText("正在读取课程…")
        self.course_info_label.setText("正在读取该 Cookie 对应账号的课程列表…")
        self.status_label.setText("正在读取该 Cookie 对应账号的课程列表…")
        self._refresh_controls()
        worker = FetchCoursesThread(self.token, self)
        self._courses_thread = worker
        worker.succeeded.connect(self._on_courses_loaded)
        worker.failed.connect(self._on_courses_failed)
        worker.finished.connect(lambda w=worker: self._retire_fetch_thread(w))
        worker.start()

    def _on_courses_loaded(self, courses: object) -> None:
        self._loading_courses = False
        self.courses = list(courses) if isinstance(courses, list) else []
        self.course_combo.blockSignals(True)
        self.course_combo.clear()
        for course in self.courses:
            prefix = "本学期  ·  " if course.time_flag == 1 else ("往期  ·  " if course.time_flag == 3 else "未开始  ·  ")
            self.course_combo.addItem(prefix + course.display_name)
        if self.courses:
            self.course_combo.setCurrentIndex(0)
        else:
            self.course_combo.addItem("该 Cookie 对应账号暂未看到课程")
        self.course_combo.blockSignals(False)
        self.course_count_label.setText(f"共 {len(self.courses)} 门课程")
        if not self.courses:
            self.current_course = None
            self._set_connection("已连接", "ok")
            self.course_info_label.setText("这个账号下没有可见的课程。")
            self._clear_tree("没有可显示的课程。")
            self._update_destination_preview()
            self._refresh_controls()
            return
        self._set_connection("已连接", "ok")
        self.append_log(f"本次 Cookie 对应的账号：已读取课程列表，共 {len(self.courses)} 门。")
        self._on_course_changed(0)

    def _on_courses_failed(self, message: str, auth_error: bool) -> None:
        self._loading_courses = False
        if auth_error:
            self._handle_auth_expired(message)
            return
        self._set_connection("读取课程失败", "error")
        self.course_info_label.setText("读取课程列表失败，可点击“刷新当前课程”重试，或粘贴新的 Cookie。")
        self.status_label.setText(message)
        self.append_log(f"读取课程失败：{message}")
        self._refresh_controls()
        if not self.courses:
            self._clear_tree("读取失败。请检查网络后点击“刷新当前课程”。")
            self.course_combo.blockSignals(True)
            self.course_combo.clear()
            self.course_combo.addItem("读取失败，请点“刷新当前课程”重试")
            self.course_combo.blockSignals(False)

    def _on_course_changed(self, index: int) -> None:
        if self._busy or self._loading_courses or self._loading_resources or index < 0 or index >= len(self.courses):
            return
        self.current_course = self.courses[index]
        info = " · ".join(x for x in (self.current_course.time_group, self.current_course.term_name, self.current_course.school_name) if x)
        if self.current_course.teacher_names:
            info += f" · 教师：{self.current_course.teacher_names}"
        self.course_info_label.setText(info)
        self._update_destination_preview()
        self._start_load_resources(self.current_course)

    def _start_load_resources(self, course: core.Course) -> None:
        if not self.token or self._busy:
            return
        self._loading_resources = True
        self.resource_tree = []
        self._last_course_dir = None
        self.progress_bar.setRange(0, 1)
        self.progress_bar.setValue(0)
        self.status_label.setText(f"正在读取《{course.name}》的资料…")
        self._clear_tree("正在加载课程资料…")
        self.course_info_label.setText(self.course_info_label.text() + " · 正在读取资料…")
        self._refresh_controls()
        worker = FetchResourcesThread(self.token, course.id, self)
        self._resources_thread = worker
        worker.succeeded.connect(self._on_resources_loaded)
        worker.failed.connect(self._on_resources_failed)
        worker.finished.connect(lambda w=worker: self._retire_fetch_thread(w))
        worker.start()

    def _on_resources_loaded(self, course_id: str, nodes_obj: object) -> None:
        if not self.current_course or self.current_course.id != course_id:
            return
        self._loading_resources = False
        self.resource_tree = list(nodes_obj) if isinstance(nodes_obj, list) else []
        if self.current_course.teacher_names:
            self.course_info_label.setText(
                " · ".join(x for x in (self.current_course.time_group, self.current_course.term_name, self.current_course.school_name, "教师：" + self.current_course.teacher_names) if x)
            )
        else:
            self.course_info_label.setText(
                " · ".join(x for x in (self.current_course.time_group, self.current_course.term_name, self.current_course.school_name) if x)
            )
        self._populate_tree(self.resource_tree)
        files = list(core.iter_files(self.resource_tree))
        allowed = [f for f in files if f.allowed]
        restricted = [f for f in files if not f.allowed]
        if not files:
            self.selection_label.setText("这门课没有可提取的文件")
            self.restriction_label.setText("")
            self._set_tree_placeholder("这门课没有返回可提取的磁盘文件（可能只有作业、视频、测验或资料尚未发布）。")
            self.append_log(f"《{self.current_course.name}》：接口没有返回磁盘文件。")
            self.status_label.setText("没有可提取的资料。可以换一门课程查看。")
            self._refresh_controls()
            return
        self._set_checked_ids(self._recommended_ids())
        if allowed:
            self.status_label.setText("资料已加载。默认推荐已勾选，可按需增减后点击“开始下载”。")
            self.append_log(f"《{self.current_course.name}》：发现 {len(allowed)} 份可选文件，已推荐勾选 {len(self._selected_files())} 份。")
        else:
            self.status_label.setText("这门课没有可提取的资料。")
            self.append_log(f"《{self.current_course.name}》：找到 {len(restricted)} 份文件，但状态都不支持提取。")
        self._refresh_controls()

    def _on_resources_failed(self, course_id: str, message: str, auth_error: bool) -> None:
        if not self.current_course or self.current_course.id != course_id:
            return
        self._loading_resources = False
        if auth_error:
            self._handle_auth_expired(message)
            return
        self._set_tree_placeholder("读取资料失败。请点击“刷新当前课程”或重新选择课程。")
        self.selection_label.setText("读取失败")
        self.status_label.setText(message)
        self.append_log(f"读取《{self.current_course.name}》资料失败：{message}")
        self._refresh_controls()

    # ----------------------------------------------------------- Resource UI
    def _clear_tree(self, message: str = "") -> None:
        self._updating_tree = True
        self.tree.clear()
        self._file_items.clear()
        self._folder_items.clear()
        self._updating_tree = False
        if message:
            self._set_tree_placeholder(message)
        self._update_selection_summary()

    def _set_tree_placeholder(self, text: str) -> None:
        self.tree.clear()
        item = QTreeWidgetItem([text, "", ""])
        item.setFlags(Qt.NoItemFlags)
        item.setForeground(0, QColor("#80959E"))
        self.tree.addTopLevelItem(item)
        self.tree.setFirstItemColumnSpanned(item, True)

    def _populate_tree(self, nodes: list[core.ResourceNode]) -> None:
        self._updating_tree = True
        self.tree.clear()
        self._file_items.clear()
        self._folder_items.clear()
        style = self.style()
        folder_icon = style.standardIcon(QStyle.SP_DirIcon)
        file_icon = style.standardIcon(QStyle.SP_FileIcon)
        file_font = QFont(self.font())

        def add_node(node: core.ResourceNode, parent: QTreeWidgetItem | None) -> QTreeWidgetItem:
            if isinstance(node, core.ResourceFolder):
                status = f"{node.allowed_count}/{node.total_count} 项可选" if node.allowed_count != node.total_count else f"{node.total_count} 项"
                values = [node.name, "文件夹", status]
                item = QTreeWidgetItem(values)
                flags = Qt.ItemIsEnabled | Qt.ItemIsSelectable
                if node.allowed_count > 0:
                    flags |= Qt.ItemIsUserCheckable
                item.setFlags(flags)
                item.setIcon(0, folder_icon)
                font = QFont(file_font)
                font.setBold(True)
                item.setFont(0, font)
                item.setData(0, Qt.UserRole, node)
                item.setToolTip(0, " / ".join(node.path_parts) or node.name)
                if node.allowed_count == 0:
                    for col in range(3):
                        item.setForeground(col, QColor("#8A9DA6"))
                if parent is None:
                    self.tree.addTopLevelItem(item)
                else:
                    parent.addChild(item)
                self._folder_items.append(item)
                for child in node.children:
                    add_node(child, item)
                return item
            # Disk file leaf
            allowed = node.allowed
            status = ("平台可下载" if node.platform_enabled else "可提取") if allowed else "无法提取"
            item = QTreeWidgetItem([node.name, node.format_label, status])
            flags = Qt.ItemIsEnabled | Qt.ItemIsSelectable
            if allowed:
                flags |= Qt.ItemIsUserCheckable
                item.setForeground(2, QColor("#12865F"))
                availability = (
                    "小雅平台已开放下载"
                    if node.platform_enabled
                    else "小雅界面标记为仅可见；旧文件接口仍为本人的已选课程返回原文件。仅供个人复习，请勿传播。"
                )
                tooltip = f"{node.folder_label} / {node.name}\n类型：{node.mimetype or node.format_label}\n{availability}"
            else:
                for col in range(3):
                    item.setForeground(col, QColor("#94A5AD"))
                item.setIcon(0, style.standardIcon(QStyle.SP_MessageBoxWarning))
                tooltip = f"{node.folder_label} / {node.name}\n文件状态不支持提取。"
                item.setText(2, "无法提取")
            item.setFlags(flags)
            if allowed:
                item.setIcon(0, file_icon)
            item.setData(0, Qt.UserRole, node)
            item.setToolTip(0, tooltip)
            item.setToolTip(2, tooltip)
            if parent is None:
                self.tree.addTopLevelItem(item)
            else:
                parent.addChild(item)
            self._file_items[node.id] = item
            return item

        for node in nodes:
            add_node(node, None)
        self.tree.expandAll()
        self._updating_tree = False
        self._recompute_folder_states()

    def _recommended_ids(self) -> set[str]:
        allowed = [f for f in core.iter_files(self.resource_tree) if f.allowed]
        chosen: set[str] = set()
        for item in allowed:
            path_text = " ".join(item.path_parts).lower()
            looks_like_courseware_dir = any(k in path_text for k in ("课件", "讲义", "slides", "ppt"))
            if item.suffix in core.PRESENTATION_SUFFIXES or looks_like_courseware_dir:
                chosen.add(item.id)
        if not chosen:
            chosen = {item.id for item in allowed}
        return chosen

    def _on_tree_item_changed(self, item: QTreeWidgetItem, column: int) -> None:
        if self._updating_tree or column != 0:
            return
        node = item.data(0, Qt.UserRole)
        if node is None:
            return
        self._updating_tree = True
        if isinstance(node, core.ResourceFolder):
            checked = item.checkState(0) != Qt.Unchecked
            for leaf in self._allowed_leaves_under(item):
                leaf.setCheckState(0, Qt.Checked if checked else Qt.Unchecked)
        self._recompute_folder_states()
        self._updating_tree = False
        self._update_selection_summary()
        self._refresh_controls()

    def _allowed_leaves_under(self, folder_item: QTreeWidgetItem) -> list[QTreeWidgetItem]:
        result: list[QTreeWidgetItem] = []
        for i in range(folder_item.childCount()):
            child = folder_item.child(i)
            node = child.data(0, Qt.UserRole)
            if isinstance(node, core.ResourceFolder):
                result.extend(self._allowed_leaves_under(child))
            elif isinstance(node, core.ResourceFile) and node.allowed:
                result.append(child)
        return result

    def _recompute_folder_states(self) -> None:
        was_updating = self._updating_tree
        self._updating_tree = True
        for folder_item in reversed(self._folder_items):
            node = folder_item.data(0, Qt.UserRole)
            if not isinstance(node, core.ResourceFolder) or node.allowed_count == 0:
                continue
            states: list[int] = []
            for i in range(folder_item.childCount()):
                child = folder_item.child(i)
                cnode = child.data(0, Qt.UserRole)
                if isinstance(cnode, core.ResourceFolder) and cnode.allowed_count > 0:
                    states.append(int(child.checkState(0)))
                elif isinstance(cnode, core.ResourceFile) and cnode.allowed:
                    states.append(int(child.checkState(0)))
            if states and all(s == int(Qt.Checked) for s in states):
                folder_item.setCheckState(0, Qt.Checked)
            elif states and all(s == int(Qt.Unchecked) for s in states):
                folder_item.setCheckState(0, Qt.Unchecked)
            else:
                folder_item.setCheckState(0, Qt.PartiallyChecked)
        self._updating_tree = was_updating

    def _set_checked_ids(self, ids: set[str]) -> None:
        self._updating_tree = True
        for node_id, item in self._file_items.items():
            node = item.data(0, Qt.UserRole)
            if isinstance(node, core.ResourceFile) and node.allowed:
                item.setCheckState(0, Qt.Checked if node_id in ids else Qt.Unchecked)
        self._recompute_folder_states()
        self._updating_tree = False
        self._update_selection_summary()

    def _apply_recommended(self) -> None:
        if self._busy or self._loading_resources:
            return
        self._set_checked_ids(self._recommended_ids())
        self._refresh_controls()

    def _set_all_allowed(self, checked: bool) -> None:
        if self._busy or self._loading_resources:
            return
        ids = {n.id for n in self._all_file_nodes() if n.allowed} if checked else set()
        self._set_checked_ids(ids)
        self._refresh_controls()

    def _all_file_nodes(self) -> list[core.ResourceFile]:
        return list(core.iter_files(self.resource_tree))

    def _selected_files(self) -> list[core.ResourceFile]:
        selected: list[core.ResourceFile] = []
        for node in self._all_file_nodes():
            if not node.allowed:
                continue
            item = self._file_items.get(node.id)
            if item is not None and item.checkState(0) == Qt.Checked:
                selected.append(node)
        return selected

    def _update_selection_summary(self) -> None:
        if not hasattr(self, "selection_label"):
            return
        if self.current_course is None or self._loading_resources:
            self.selection_label.setText("尚未选择课程")
            self.restriction_label.setText("")
        elif not self._all_file_nodes():
            self.selection_label.setText("0 份文件")
            self.restriction_label.setText("")
        else:
            allowed = [f for f in self._all_file_nodes() if f.allowed]
            restricted = [f for f in self._all_file_nodes() if not f.allowed]
            selected = self._selected_files()
            self.selection_label.setText(f"已选 {len(selected)} / 可选 {len(allowed)} 份")
            self.restriction_label.setText(f"另有 {len(restricted)} 份无法提取" if restricted else "")
        self._update_download_button_text()

    def _update_download_button_text(self) -> None:
        if not hasattr(self, "download_button"):
            return
        selected = len(self._selected_files()) if self.current_course is not None else 0
        if self._busy:
            self.download_button.setText("正在下载…")
        elif selected:
            self.download_button.setText(f"开始下载（{selected}）")
        else:
            self.download_button.setText("开始下载")

    # ------------------------------------------------------------- Destination
    def _destination_root(self) -> Path:
        raw = self.dest_edit.text().strip().strip('"')
        if not raw:
            raise core.XiaoyaError("请填写或选择保存位置。")
        return Path(os.path.expandvars(raw)).expanduser().resolve()

    def _course_output_dir(self, course: core.Course | None = None) -> Path:
        course = course or self.current_course
        root = self._destination_root()
        if self.session_subfolder_check.isChecked():
            fingerprint = core.token_fingerprint(self.token) if self.token else "未连接"
            root = root / core.sanitize_component(f"账号_{fingerprint}")
        if course is None:
            return root
        return core.course_directory(root, course, self.course_subfolder_check.isChecked()).resolve()

    def _update_destination_preview(self, *_args: object) -> None:
        if not hasattr(self, "destination_preview") or not hasattr(self, "current_course"):
            return
        try:
            if self.current_course is None:
                self.destination_preview.setText("最终目录：选择课程后显示")
            else:
                text = f"最终目录：{self._course_output_dir(self.current_course)}"
                self.destination_preview.setText(text)
                self.destination_preview.setToolTip(text)
        except Exception as exc:
            self.destination_preview.setText(core.safe_error(exc))
        self._refresh_controls()

    def _browse_directory(self) -> None:
        start = self.dest_edit.text().strip()
        if not start or not Path(start).exists():
            start = str(Path.home())
        chosen = QFileDialog.getExistingDirectory(self, "选择保存位置", start)
        if chosen:
            self.dest_edit.setText(chosen)

    def _open_target_folder(self) -> None:
        try:
            target = self._course_output_dir()
        except Exception:
            return
        if target.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    # --------------------------------------------------------------- Controls
    def _refresh_controls(self) -> None:
        if not hasattr(self, "download_button"):
            return
        loading = self._loading_courses or self._loading_resources
        idle_ready = not self._busy and not loading and self.token is not None
        can_enter_cookie = not self._busy and not loading
        self.cookie_edit.setEnabled(can_enter_cookie)
        self.show_cookie_check.setEnabled(can_enter_cookie)
        self.connect_button.setEnabled(can_enter_cookie)
        self.course_combo.setEnabled(idle_ready and bool(self.courses))
        self.refresh_button.setEnabled(idle_ready)
        has_nodes = bool(self._all_file_nodes())
        has_allowed = any(node.allowed for node in self._all_file_nodes())
        for button in (self.recommend_button, self.select_all_button, self.clear_button):
            button.setEnabled(idle_ready and has_allowed)
        self.tree.setEnabled(idle_ready and has_nodes)
        self.dest_edit.setEnabled(not self._busy)
        self.browse_button.setEnabled(not self._busy)
        self.session_subfolder_check.setEnabled(not self._busy)
        self.course_subfolder_check.setEnabled(not self._busy)
        self.force_check.setEnabled(not self._busy)
        selected = len(self._selected_files()) if self.current_course is not None else 0
        self.download_button.setEnabled(idle_ready and selected > 0)
        self.cancel_button.setEnabled(self._busy)
        try:
            target_exists = self.current_course is not None and self._course_output_dir().exists()
        except Exception:
            target_exists = False
        self.open_folder_button.setEnabled(not self._busy and target_exists)
        self._update_download_button_text()

    # ---------------------------------------------------------------- Download
    def _start_download(self) -> None:
        if self._busy or self._loading_resources or not self.token or not self.current_course:
            return
        files = self._selected_files()
        if not files:
            QMessageBox.information(self, "还没有选择资料", "请先勾选至少一份可选取的资料。")
            return
        course = self.current_course
        try:
            course_dir = self._course_output_dir(course)
            if course_dir.exists() and not course_dir.is_dir():
                raise core.XiaoyaError("保存位置被同名文件占用，请选择其他文件夹。")
            course_dir.mkdir(parents=True, exist_ok=True)
        except (core.XiaoyaError, OSError) as exc:
            QMessageBox.warning(self, "无法使用保存位置", core.safe_error(exc))
            return

        self._busy = True
        self._last_course_dir = course_dir
        self._progress_index = 0
        self.progress_bar.setRange(0, len(files))
        self.progress_bar.setValue(0)
        self.log_view.clear()
        self.append_log(f"开始处理 {len(files)} 份资料，保存到：{course_dir}")
        self.status_label.setText(f"准备下载 {len(files)} 份资料…")
        self._refresh_controls()
        worker = DownloadThread(
            self.token, course, files, course_dir,
            force=self.force_check.isChecked(), retries=3, parent=self,
        )
        self._download_thread = worker
        worker.file_started.connect(self._on_file_started)
        worker.bytes_progress.connect(self._on_bytes_progress)
        worker.file_finished.connect(self._on_file_finished)
        worker.file_failed.connect(self._on_file_failed)
        worker.retry_message.connect(lambda msg: self.append_log("  " + msg))
        worker.completed.connect(self._on_download_completed)
        worker.finished.connect(lambda w=worker: self._retire_download_thread(w))
        worker.start()

    def _on_file_started(self, index: int, total: int, item_obj: object) -> None:
        item = item_obj
        if not isinstance(item, core.ResourceFile):
            return
        self._current_item = item
        self._progress_index = index - 1
        self.status_label.setText(f"[{index}/{total}] 正在处理：{item.name}")
        self.append_log(f"[{index}/{total}] 正在处理：{item.name}")

    def _on_bytes_progress(self, done: int, total: int) -> None:
        if self._current_item is None:
            return
        self.status_label.setText(
            f"[{self._progress_index + 1}/{self.progress_bar.maximum()}] 正在下载：{self._current_item.name}  "
            f"{core.human_size(done)} / {core.human_size(total)}"
        )

    def _on_file_finished(self, index: int, payload_obj: object) -> None:
        self.progress_bar.setValue(index)
        self._progress_index = index
        payload = payload_obj if isinstance(payload_obj, dict) else {}
        item = payload.get("item")
        record = payload.get("record") or {}
        if not isinstance(item, core.ResourceFile):
            return
        size_text = core.human_size(int(record.get("size") or 0))
        if payload.get("skipped"):
            self.status_label.setText(f"[{index}/{self.progress_bar.maximum()}] 已存在且校验通过，跳过：{item.name}")
            self.append_log(f"    已存在且校验通过，跳过：{item.name}（{size_text}）")
        else:
            self.status_label.setText(f"[{index}/{self.progress_bar.maximum()}] 完成：{item.name}（{size_text}）")
            self.append_log(
                f"    完成：{item.name} · {size_text} · SHA-256 {str(record.get('sha256',''))[:12]}…"
            )

    def _on_file_failed(self, index: int, item_obj: object, message: str) -> None:
        self.progress_bar.setValue(index)
        self._progress_index = index
        name = item_obj.name if isinstance(item_obj, core.ResourceFile) else "文件"
        self.status_label.setText(f"[{index}/{self.progress_bar.maximum()}] 失败：{name}")
        self.append_log(f"    失败：{name}：{message}")

    def _cancel_download(self) -> None:
        if self._download_thread is not None and self._download_thread.isRunning():
            self._download_thread.cancel()
            self.cancel_button.setEnabled(False)
            self.status_label.setText("正在取消，请稍候…")
            self.append_log("正在取消：当前未完成的 .part 临时文件会被清理。")

    def _on_download_completed(self, summary_obj: object) -> None:
        summary = summary_obj if isinstance(summary_obj, dict) else {}
        self._busy = False
        self._current_item = None
        downloaded = int(summary.get("downloaded") or 0)
        skipped = int(summary.get("skipped") or 0)
        failed = summary.get("failed") if isinstance(summary.get("failed"), list) else []
        total_bytes = int(summary.get("total_bytes") or 0)
        cancelled = bool(summary.get("cancelled"))
        auth_expired = bool(summary.get("auth_expired"))
        if cancelled:
            prefix = "已取消"
        elif auth_expired:
            prefix = "登录已过期，已停止"
        elif failed:
            prefix = "已完成，但有失败"
        else:
            prefix = "全部完成"
        parts = [prefix, f"新下载 {downloaded} 份", f"已存在跳过 {skipped} 份"]
        if failed:
            parts.append(f"失败 {len(failed)} 份")
        if total_bytes:
            parts.append(f"本次校验文件共 {core.human_size(total_bytes)}")
        summary_text = prefix + "：" + "，".join(parts[1:])
        self.status_label.setText(summary_text)
        self.append_log("本次结束：" + summary_text)
        if summary.get("total") and not cancelled and not auth_expired and not failed:
            self.connection_label.setToolTip("最近一次下载已完成")
        self._refresh_controls()
        if auth_expired:
            QTimer.singleShot(0, lambda: self._handle_auth_expired("Cookie 已过期，下载已停止，请粘贴新的 Cookie。"))
        if self._closing_pending:
            QTimer.singleShot(0, self.close)

    def _retire_fetch_thread(self, worker: QThread) -> None:
        if self._courses_thread is worker:
            self._courses_thread = None
        if self._resources_thread is worker:
            self._resources_thread = None
        worker.deleteLater()

    def _retire_download_thread(self, worker: QThread) -> None:
        if self._download_thread is worker:
            self._download_thread = None
        worker.deleteLater()
        if self._closing_pending:
            QTimer.singleShot(0, self.close)

    def closeEvent(self, event) -> None:  # type: ignore[no-untyped-def]
        if self._download_thread is not None and self._download_thread.isRunning():
            if not self._closing_pending:
                reply = QMessageBox.question(
                    self, "正在下载", "还有文件没有完成。确定取消并退出吗？\n已完成的文件会保留，未完成的临时文件会被清理。",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
                )
                if reply == QMessageBox.Yes:
                    self._closing_pending = True
                    self._download_thread.cancel()
                    self.status_label.setText("正在取消并清理临时文件，完成后自动退出…")
            event.ignore()
            return
        # Metadata fetches run in worker threads and may be inside a blocking HTTP request.  
        # main() ends the process with os._exit() after the Qt event loop returns, so closing never leaves a windowless process waiting for a slow network timeout.  
        # Download work, on the other hand, is awaited above so its *.part cleanup and manifest write finish.
        event.accept()

def resource_path(relative: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / relative

def run_self_test(output_file: Path) -> int:
    """Headless check used to validate the packaged EXE's bundled dependencies."""
    result: dict = {"ok": False, "app_version": core.APP_VERSION}
    client = None
    try:
        smoke_cookie = os.environ.get("XIAOYA_SMOKE_COOKIE", "").strip()
        if not smoke_cookie:
            raise core.XiaoyaError("自检需要临时环境变量 XIAOYA_SMOKE_COOKIE；正常界面使用不受影响。")
        _cookie_name, token = core.token_from_input(smoke_cookie)
        client = core.XiaoyaClient(token)
        courses = core.list_courses(client)
        resource_summary = []
        for course in courses:
            files = list(core.iter_files(core.build_resource_tree(core.get_course_resources(client, course.id))))
            if files:
                resource_summary.append({
                    "course_id": course.id,
                    "accessible": sum(f.allowed for f in files),
                    "not_accessible": sum(not f.allowed for f in files),
                    "platform_download_enabled": sum(f.platform_enabled for f in files),
                    "platform_download_disabled": sum(f.download_code == 1 for f in files),
                })
        result.update({"ok": True, "course_count": len(courses), "courses_with_files": resource_summary})
        output_file.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        return 0
    except Exception as exc:
        result["error"] = core.safe_error(exc)
        try:
            output_file.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
        return 1
    finally:
        if client is not None:
            client.close()

def main() -> int:
    if len(sys.argv) >= 3 and sys.argv[1] == "--self-test":
        return run_self_test(Path(sys.argv[2]).expanduser().resolve())
    QCoreApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QCoreApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setApplicationName("小雅课程资料下载器")
    app.setOrganizationName("XiaoyaCourseDownloader")
    app.setFont(QFont("Microsoft YaHei UI", 10))
    icon_path = resource_path("assets/app.ico")
    if icon_path.exists():
        app.setWindowIcon(QIcon(str(icon_path)))
    window = MainWindow()
    window.show()
    exit_code = app.exec_()
    os._exit(exit_code)

if __name__ == "__main__":
    raise SystemExit(main())

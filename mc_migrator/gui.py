from enum import Enum
import html
import os
import queue
import re
import sys
import threading
import time

from .cancellation import CancellationToken, ensure_cancel_token
from .core import redact_secrets

try:
    from PySide6 import QtCore, QtGui, QtWidgets
    HAVE_QT = True
except Exception:
    QtCore = QtGui = QtWidgets = None
    HAVE_QT = False
    raise ImportError("PySide6 is not available")

CONFIRM_TIMEOUT_MS = 60000


class TaskState(str, Enum):
    IDLE = "idle"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"
    COMPLETED = "completed"
    FAILED = "failed"


class VersionFetcher(QtCore.QObject):
    done = QtCore.Signal(list, list)

    def run(self):
        from .versions import fetch_mc_versions
        try:
            releases, all_ids = fetch_mc_versions()
        except Exception:
            releases, all_ids = [], []
        self.done.emit(releases, all_ids)


class BatchApprovalDialog(QtWidgets.QDialog):
    """Centralized Pass-2 batch approval dialog for fork / version-mismatch / uncertain candidates."""

    _CAT_LABEL = {
        "fork": "Fork 模组",
        "version_mismatch": "版本不完全匹配",
        "identity_uncertain": "身份待确认",
        "compatibility_unknown": "兼容性未知",
    }

    def __init__(self, pending_items, warning_text, parent=None, on_stop=None):
        super().__init__(parent)
        self._items = list(pending_items)
        self._on_stop = on_stop
        self.stop_requested = False
        self.setWindowTitle("集中审批待确认模组")
        self.resize(680, 440)
        layout = QtWidgets.QVBoxLayout(self)

        warn_lbl = QtWidgets.QLabel(warning_text)
        warn_lbl.setWordWrap(True)
        warn_lbl.setStyleSheet(
            "background:#fff7ed;border:1px solid #f59e0b;color:#9a3412;"
            "padding:10px;border-radius:6px;font-weight:bold;"
        )
        layout.addWidget(warn_lbl)

        info_lbl = QtWidgets.QLabel(
            "首轮自动迁移已完成。请勾选需要批准安装的具体候选（未勾选项目将保留在未处理列表）："
        )
        info_lbl.setWordWrap(True)
        layout.addWidget(info_lbl)

        self.list_widget = QtWidgets.QListWidget()
        for item in self._items:
            cat_label = self._CAT_LABEL.get(item.category, item.category)
            name = item.local_mod.meta.get("name") or item.local_mod.meta.get("id") or item.source_filename
            text = "[%s] %s (%s)\n    候选: %s -> %s\n    原因: %s" % (
                cat_label, name, item.source_filename,
                item.identity.canonical_key, item.artifact.filename, item.reason,
            )
            lw_item = QtWidgets.QListWidgetItem(text)
            lw_item.setFlags(lw_item.flags() | QtCore.Qt.ItemFlag.ItemIsUserCheckable)
            # All risk candidates default to UNCHECKED so the user actively selects what to install
            lw_item.setCheckState(QtCore.Qt.CheckState.Unchecked)
            self.list_widget.addItem(lw_item)
        layout.addWidget(self.list_widget, 1)

        btn_row = QtWidgets.QHBoxLayout()
        self.select_all_btn = QtWidgets.QPushButton("全选")
        self.select_all_btn.clicked.connect(lambda: self._set_all(QtCore.Qt.CheckState.Checked))
        self.select_none_btn = QtWidgets.QPushButton("全不选")
        self.select_none_btn.clicked.connect(lambda: self._set_all(QtCore.Qt.CheckState.Unchecked))
        self.approve_btn = QtWidgets.QPushButton("批量批准并安装所选")
        self.approve_btn.setDefault(True)
        self.approve_btn.clicked.connect(self.accept)
        self.defer_btn = QtWidgets.QPushButton("全部暂缓")
        self.defer_btn.clicked.connect(self.reject)
        self.stop_task_btn = QtWidgets.QPushButton("停止迁移")
        self.stop_task_btn.setStyleSheet("color:#b91c1c;")
        self.stop_task_btn.clicked.connect(self._request_stop)
        btn_row.addWidget(self.select_all_btn)
        btn_row.addWidget(self.select_none_btn)
        btn_row.addWidget(self.stop_task_btn)
        btn_row.addStretch(1)
        btn_row.addWidget(self.approve_btn)
        btn_row.addWidget(self.defer_btn)
        layout.addLayout(btn_row)

    def _request_stop(self):
        self.stop_requested = True
        if self._on_stop is not None:
            self._on_stop()
        self.reject()

    def _set_all(self, state):
        for i in range(self.list_widget.count()):
            self.list_widget.item(i).setCheckState(state)

    def selected_items(self):
        out = []
        for i, item in enumerate(self._items):
            if self.list_widget.item(i).checkState() == QtCore.Qt.CheckState.Checked:
                out.append(item)
        return out


class MigrateWorker:

    def __init__(self, params, cfg):
        from .core import Logger
        self.params = dict(params)
        self.cfg = cfg
        self.cancel_token = ensure_cancel_token(
            self.params.get("cancel_token")
            or self.params.get("stop_event")
            or getattr(cfg, "cancel_token", None)
        )
        self.params["cancel_token"] = self.cancel_token
        self.params["stop_event"] = self.cancel_token.event
        self.cfg.cancel_token = self.cancel_token
        self.msg_queue = queue.Queue()
        self._ans_event = threading.Event()
        self._answer = False
        self._conf_event = threading.Event()
        self._conf_answer = "skip"
        self._batch_event = threading.Event()
        self._batch_answer = []
        self.cfg.log = Logger(self.log_sink)
        self.cfg.confirm = self.confirm_sync
        self.cfg.on_conflicts = self.conflicts_sync
        self.cfg.approve_batch = None if cfg.auto_yes else self.approve_batch_sync

    def log_sink(self, msg, level="info"):
        self.msg_queue.put(("log", level, msg))

    def confirm_sync(self, prompt):
        if self.cancel_token.is_cancelled():
            return False
        self._ans_event.clear()
        self.msg_queue.put(("confirm", prompt))
        if not self.cancel_token.wait_event(self._ans_event):
            return False
        return bool(self._answer) and not self.cancel_token.is_cancelled()

    def set_answer(self, val):
        self._answer = bool(val)
        self._ans_event.set()

    def approve_batch_sync(self, pending_items, warning):
        if self.cancel_token.is_cancelled():
            return []
        self._batch_event.clear()
        self.msg_queue.put(("approve_batch", pending_items, warning))
        if not self.cancel_token.wait_event(self._batch_event):
            return []
        if self.cancel_token.is_cancelled():
            return []
        return list(self._batch_answer)

    def set_batch_answer(self, chosen):
        self._batch_answer = list(chosen or [])
        self._batch_event.set()

    def conflicts_sync(self, conflicts):
        if self.cancel_token.is_cancelled():
            return "skip"
        self._conf_event.clear()
        self.msg_queue.put(("conflicts", conflicts))
        if not self.cancel_token.wait_event(self._conf_event):
            return "skip"
        if self.cancel_token.is_cancelled():
            return "skip"
        return self._conf_answer

    def set_conflict_answer(self, val):
        self._conf_answer = val
        self._conf_event.set()

    def run(self):
        from .migrator import run_migration
        try:
            report, same_client, src_desc, dst_desc = run_migration(self.params, self.cfg)
            self.msg_queue.put(("done", {"report": report, "same": same_client,
                                         "src_desc": src_desc, "dst_desc": dst_desc}))
        except Exception as e:
            self.msg_queue.put(("fail", redact_secrets(str(e)), getattr(e, "partial_report", None)))


class MainWindow(QtWidgets.QWidget):
    _log_signal = QtCore.Signal(str, str)
    _cancel_dialog_signal = QtCore.Signal()

    def __init__(self):
        super().__init__()
        self.worker = None
        self._worker_thread = None
        self._vf_thread = None
        self.task_state = TaskState.IDLE
        self.cancel_token = None
        self.stop_event = None
        self._active_dialog = None
        self._close_after_stop = False
        self._cancel_dialog_signal.connect(self._close_active_dialog_on_cancel)
        self._vf = None
        self._src_versions = []
        self._target_versions = []
        self._src_vdir = None
        self._dst_vdir = None
        self._mode = None
        self._overwrite_mode = False
        self._mc_releases = []
        self._mc_all = []
        self._loader_touched = False
        self._log_signal.connect(self._render_log)
        self._build_ui()
        self._apply_defaults()
        self._start_version_fetch()

    def _build_ui(self):
        from .core import CHOICE_KEYS, CHOICE_LABELS, LOADERS, LOADER_LABEL

        self.setWindowTitle("MCModMigrator")
        self.resize(820, 640)
        root = QtWidgets.QVBoxLayout(self)

        mode_box = QtWidgets.QGroupBox("迁移模式")
        mode = QtWidgets.QHBoxLayout(mode_box)
        self.c2c_radio = QtWidgets.QRadioButton("客户端")
        self.c2c_radio.setChecked(True)
        self.s2s_radio = QtWidgets.QRadioButton("服务端")
        self.c2c_radio.toggled.connect(self._on_mode_changed)
        self.s2s_radio.toggled.connect(self._on_mode_changed)
        mode.addWidget(self.c2c_radio)
        mode.addWidget(self.s2s_radio)
        mode.addStretch(1)
        root.addWidget(mode_box)

        src_box = QtWidgets.QGroupBox("① 源")
        src_grid = QtWidgets.QGridLayout(src_box)
        self.src_root_edit = QtWidgets.QLineEdit()
        self.src_root_edit.setPlaceholderText(".minecraft 根目录 / versions 下版本隔离目录 / 服务端根目录")
        self.src_browse_btn = QtWidgets.QPushButton("浏览...")
        self.src_browse_btn.clicked.connect(self._pick_src_root)
        self.src_version_combo = QtWidgets.QComboBox()
        self.src_version_combo.setMinimumWidth(320)
        self.src_ver_label = QtWidgets.QLabel("加载器: -")
        self.src_version_label = QtWidgets.QLabel("客户端版本")
        self.src_version_row = QtWidgets.QWidget()
        sr = QtWidgets.QHBoxLayout(self.src_version_row)
        sr.setContentsMargins(0, 0, 0, 0)
        sr.addWidget(self.src_version_combo)
        sr.addWidget(self.src_ver_label)
        sr.addStretch(1)
        src_grid.addWidget(QtWidgets.QLabel("目录"), 0, 0)
        src_grid.addWidget(self.src_root_edit, 0, 1)
        src_grid.addWidget(self.src_browse_btn, 0, 2)
        src_grid.addWidget(self.src_version_label, 1, 0)
        src_grid.addWidget(self.src_version_row, 1, 1)
        src_grid.setColumnStretch(1, 1)
        root.addWidget(src_box)

        dst_box = QtWidgets.QGroupBox("② 目标")
        dst_grid = QtWidgets.QGridLayout(dst_box)
        self.dst_root_edit = QtWidgets.QLineEdit()
        self.dst_browse_btn = QtWidgets.QPushButton("浏览...")
        self.dst_browse_btn.clicked.connect(self._pick_dst_root)
        self.dst_version_combo = QtWidgets.QComboBox()
        self.dst_version_combo.setMinimumWidth(320)
        self.dst_version_label = QtWidgets.QLabel("客户端版本")
        self.dst_client_widget = QtWidgets.QWidget()
        cw = QtWidgets.QHBoxLayout(self.dst_client_widget)
        cw.setContentsMargins(0, 0, 0, 0)
        cw.addWidget(self.dst_version_combo)
        cw.addStretch(1)
        self.dst_server_widget = QtWidgets.QWidget()
        sw = QtWidgets.QHBoxLayout(self.dst_server_widget)
        sw.setContentsMargins(0, 0, 0, 0)
        self.overwrite_radio = QtWidgets.QRadioButton("迁移到新的空服务端")
        self.overwrite_radio.setChecked(True)
        self.overwrite_inplace_radio = QtWidgets.QRadioButton("直接覆盖当前服务端 mods(只更新模组到指定游戏版本)")
        self.overwrite_inplace_radio.toggled.connect(self._on_dst_overwrite_changed)
        sw.addWidget(self.overwrite_radio)
        sw.addWidget(self.overwrite_inplace_radio)
        sw.addStretch(1)
        self.dst_client_widget.hide()

        self.loader_combo = QtWidgets.QComboBox()
        self.loader_combo.setPlaceholderText("请选择目标加载器")
        for l in LOADERS:
            self.loader_combo.addItem(LOADER_LABEL[l], l)
        self.mc_combo = QtWidgets.QComboBox()
        self.mc_combo.setEditable(True)
        self.mc_combo.setMinimumWidth(140)
        if self.mc_combo.lineEdit():
            self.mc_combo.lineEdit().setPlaceholderText("请选择或输入目标 MC 版本")
        self.show_all_chk = QtWidgets.QCheckBox("显示所有版本")
        self.mc_status_label = QtWidgets.QLabel("正在拉取版本列表...")
        self.dst_env_label = QtWidgets.QLabel("")
        self.dst_env_label.setWordWrap(True)

        dst_grid.addWidget(QtWidgets.QLabel("目录"), 0, 0)
        dst_grid.addWidget(self.dst_root_edit, 0, 1)
        dst_grid.addWidget(self.dst_browse_btn, 0, 2)
        dst_grid.addWidget(self.dst_version_label, 1, 0)
        dst_grid.addWidget(self.dst_client_widget, 1, 1)
        dst_grid.addWidget(self.dst_server_widget, 1, 1)
        dst_grid.addWidget(QtWidgets.QLabel("目标加载器"), 2, 0)
        dst_grid.addWidget(self.loader_combo, 2, 1)
        dst_grid.addWidget(QtWidgets.QLabel("目标 MC 版本"), 3, 0)
        dst_grid.addWidget(self.mc_combo, 3, 1)
        dst_grid.addWidget(self.show_all_chk, 3, 2)
        dst_grid.addWidget(self.mc_status_label, 4, 1, 1, 2)
        dst_grid.addWidget(self.dst_env_label, 5, 1, 1, 2)
        dst_grid.setColumnStretch(1, 1)
        root.addWidget(dst_box)

        opt_box = QtWidgets.QGroupBox("③ 选项")
        opt = QtWidgets.QGridLayout(opt_box)
        self.auto_yes_chk = QtWidgets.QCheckBox("自动下载低置信度")
        self.deps_chk = QtWidgets.QCheckBox("自动下载依赖")
        self.deps_chk.setChecked(True)
        self.mods_chk = QtWidgets.QCheckBox("迁移Mod")
        self.mods_chk.setChecked(True)
        opt.addWidget(self.mods_chk, 0, 0)
        opt.addWidget(self.auto_yes_chk, 0, 1)
        opt.addWidget(self.deps_chk, 0, 2)
        self.data_checks = {}
        for i, k in enumerate(CHOICE_KEYS):
            ck = QtWidgets.QCheckBox(CHOICE_LABELS[k])
            ck.setChecked(k != "optional")
            self.data_checks[k] = ck
            if k == "server":
                continue
            opt.addWidget(ck, 1 + i // 3, i % 3)
        self.proxy_chk = QtWidgets.QCheckBox("使用系统代理")
        self.proxy_chk.setChecked(True)
        self.threads_spin = QtWidgets.QSpinBox()
        self.threads_spin.setRange(1, 16)
        self.threads_spin.setValue(4)
        self.threads_spin.setMinimumWidth(72)
        self.threads_spin.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Fixed)
        self.threads_spin.setToolTip("并发下载线程数")
        self.analysis_spin = QtWidgets.QSpinBox()
        self.analysis_spin.setRange(1, 16)
        self.analysis_spin.setValue(8)
        self.analysis_spin.setMinimumWidth(72)
        self.analysis_spin.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Fixed)
        self.analysis_spin.setToolTip("并发分析线程数")
        self.gh_probe_spin = QtWidgets.QSpinBox()
        self.gh_probe_spin.setRange(1, 20)
        self.gh_probe_spin.setValue(3)
        self.gh_probe_spin.setMinimumWidth(72)
        self.gh_probe_spin.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Fixed)
        self.gh_probe_spin.setToolTip("GitHub 单个 Release 最多下载解包验证的候选 JAR 数量（默认 3）")
        self.failures_chk = QtWidgets.QCheckBox("完成后列出详情")
        self.failures_chk.setChecked(True)
        self.ignore_fork_chk = QtWidgets.QCheckBox("忽略Fork版模组")
        self.threads_box = QtWidgets.QWidget()
        tb = QtWidgets.QHBoxLayout(self.threads_box)
        tb.setContentsMargins(0, 0, 0, 0)
        tb.addWidget(QtWidgets.QLabel("下载线程"))
        tb.addWidget(self.threads_spin)
        self.analysis_box = QtWidgets.QWidget()
        ab = QtWidgets.QHBoxLayout(self.analysis_box)
        ab.setContentsMargins(0, 0, 0, 0)
        ab.addWidget(QtWidgets.QLabel("分析线程"))
        ab.addWidget(self.analysis_spin)
        self.gh_probe_box = QtWidgets.QWidget()
        gb = QtWidgets.QHBoxLayout(self.gh_probe_box)
        gb.setContentsMargins(0, 0, 0, 0)
        gb.addWidget(QtWidgets.QLabel("GH探测上限"))
        gb.addWidget(self.gh_probe_spin)
        self.ck_row = QtWidgets.QWidget()
        ck = QtWidgets.QHBoxLayout(self.ck_row)
        ck.setContentsMargins(0, 0, 0, 0)
        ck.addWidget(self.proxy_chk)
        ck.addWidget(self.ignore_fork_chk)
        ck.addWidget(self.failures_chk)
        ck.addWidget(self.data_checks["server"])
        ck.addStretch(1)
        opt.addWidget(self.threads_box, 0, 3)
        opt.addWidget(self.analysis_box, 1, 3)
        opt.addWidget(self.gh_probe_box, 0, 4)
        opt.addWidget(self.ck_row, 2, 2, 1, 4)
        opt.setColumnStretch(3, 1)
        root.addWidget(opt_box)
        bar = QtWidgets.QHBoxLayout()
        self.start_btn = QtWidgets.QPushButton("开始迁移")
        self.start_btn.setDefault(True)
        self.start_btn.clicked.connect(self._start)
        self.stop_btn = QtWidgets.QPushButton("停止")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self._stop)
        self.clear_log_btn = QtWidgets.QPushButton("清空日志")
        self.clear_log_btn.clicked.connect(lambda: self.log_view.clear())
        self.progress = QtWidgets.QProgressBar()
        self.progress.setFixedHeight(18)
        self.progress.setRange(0, 0)
        self.progress.hide()
        bar.addWidget(self.start_btn)
        bar.addWidget(self.stop_btn)
        bar.addWidget(self.clear_log_btn)
        bar.addWidget(self.progress, 1)
        root.addLayout(bar)

        self.log_view = QtWidgets.QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(5000)
        self.log_view.setFont(QtGui.QFont("Consolas", 9))
        root.addWidget(self.log_view, 1)

        self.src_root_edit.textChanged.connect(lambda _: self._refresh_src_versions())
        self.dst_root_edit.textChanged.connect(lambda _: self._refresh_dst_versions())
        self.src_version_combo.currentIndexChanged.connect(self._on_src_version_changed)
        self.dst_version_combo.currentIndexChanged.connect(self._on_dst_version_changed)
        self.loader_combo.activated.connect(lambda _: setattr(self, "_loader_touched", True))
        self.show_all_chk.toggled.connect(lambda _: self._fill_mc_combo())

    def _apply_defaults(self):
        from .core import default_mc_root
        default = default_mc_root()
        self.src_root_edit.setText(default)
        self.dst_root_edit.setText(default)
        self._on_mode_changed()
        
    def _pick_src_root(self):
        d = QtWidgets.QFileDialog.getExistingDirectory(self, "选择源目录",
                                                       self.src_root_edit.text() or os.path.expanduser("~"))
        if d:
            self.src_root_edit.setText(os.path.normpath(d))

    def _pick_dst_root(self):
        d = QtWidgets.QFileDialog.getExistingDirectory(self, "选择目标目录",
                                                       self.dst_root_edit.text() or os.path.expanduser("~"))
        if d:
            self.dst_root_edit.setText(os.path.normpath(d))

    def _on_mode_changed(self):
        new_mode = "s2s" if self.s2s_radio.isChecked() else "c2c"
        if new_mode == self._mode:
            return
        self._mode = new_mode
        s2s = new_mode == "s2s"
        self.src_version_row.setVisible(not s2s)
        self.src_version_label.setVisible(not s2s)
        self.dst_client_widget.setVisible(not s2s)
        self.dst_version_label.setVisible(not s2s)
        self.dst_server_widget.setVisible(s2s)
        self.data_checks["server"].setVisible(s2s)
        self.data_checks["options"].setVisible(not s2s)
        self._refresh_src_versions()
        self._refresh_dst_versions()
        if s2s:
            self._on_dst_overwrite_changed()
        else:
            self._overwrite_mode = False
            self.dst_root_edit.setEnabled(True)
            self.dst_browse_btn.setEnabled(True)
            for ck in self.data_checks.values():
                ck.setEnabled(True)
        self._apply_target_profile()

    def _on_dst_overwrite_changed(self):
        ov = self.overwrite_inplace_radio.isChecked()
        self._overwrite_mode = ov
        self.dst_root_edit.setEnabled(not ov)
        self.dst_browse_btn.setEnabled(not ov)
        for ck in self.data_checks.values():
            ck.setEnabled(not ov)
        if ov:
            self.dst_root_edit.setText(self.src_root_edit.text().strip())

    def _auto_loader_default(self, ldr):
        # Only set default loader when target loader_combo is editable (not locked by a confirmed target instance)
        if ldr and not self._loader_touched and self.loader_combo.isEnabled():
            i = self.loader_combo.findData(ldr)
            if i >= 0:
                self.loader_combo.setCurrentIndex(i)

    def _refresh_src_versions(self):
        from .clients import (is_server_root, list_client_profiles,
                              resolve_version_dir, sniff_server_loader)
        from .core import LOADER_LABEL
        root = self.src_root_edit.text().strip()
        if self._mode != "s2s" and os.path.isdir(root):
            vd = resolve_version_dir(root)
            if vd:
                self._src_vdir = vd
                mc_root, version = vd
                if self.src_root_edit.text().strip() != mc_root:
                    self.src_root_edit.setText(mc_root)
                self._select_profile_by_name(self.src_version_combo, version)
                return
        if os.path.isdir(root) and is_server_root(root) and not self.s2s_radio.isChecked():
            self.s2s_radio.setChecked(True)
            return
        self.src_version_combo.blockSignals(True)
        self.src_version_combo.clear()
        if self._mode == "s2s":
            self._src_versions = []
            self.src_version_combo.setEnabled(False)
            self.src_version_combo.addItem("(服务端根目录，mods 直接在根目录)", None)
            ldr = sniff_server_loader(root)
            self.src_ver_label.setText("加载器: %s" % (LOADER_LABEL[ldr] if ldr else "未识别（请手动选择加载器）"))
            self._auto_loader_default(ldr)
        else:
            self.src_version_combo.setEnabled(True)
            known = self._mc_all or self._mc_releases or None
            profiles = list_client_profiles(root, known_mc_ids=known) if os.path.isdir(root) else []
            self._src_versions = [(p.display_name, p.loader if p.loader_confirmed else None) for p in profiles]
            self.src_version_combo.addItem("非版本隔离", None)
            for p in profiles:
                self.src_version_combo.addItem(p.combo_label(), p)
            self._on_src_version_changed()
        self.src_version_combo.blockSignals(False)

    def _refresh_dst_versions(self):
        from .clients import (is_server_root, list_client_profiles,
                              resolve_version_dir, sniff_server_loader)
        root = self.dst_root_edit.text().strip()
        if self._mode != "s2s" and os.path.isdir(root):
            vd = resolve_version_dir(root)
            if vd:
                self._dst_vdir = vd
                mc_root, version = vd
                if self.dst_root_edit.text().strip() != mc_root:
                    self.dst_root_edit.setText(mc_root)
                self._select_profile_by_name(self.dst_version_combo, version)
                self._apply_target_profile()
                return
        if os.path.isdir(root) and is_server_root(root) and not self.s2s_radio.isChecked():
            self.s2s_radio.setChecked(True)
            return
        self.dst_version_combo.blockSignals(True)
        self.dst_version_combo.clear()
        if self._mode == "s2s":
            self._target_versions = []
            self.dst_version_combo.setEnabled(False)
            self.dst_version_combo.addItem("(服务端根目录，无版本)", None)
            self._auto_loader_default(sniff_server_loader(root))
        else:
            self.dst_version_combo.setEnabled(True)
            known = self._mc_all or self._mc_releases or None
            profiles = list_client_profiles(root, known_mc_ids=known) if os.path.isdir(root) else []
            self._target_versions = [(p.display_name, p.loader if p.loader_confirmed else None) for p in profiles]
            non_iso_label = "非版本隔离" if profiles else "空白目录（仅下载模组到 mods/）"
            self.dst_version_combo.addItem(non_iso_label, None)
            for p in profiles:
                self.dst_version_combo.addItem(p.combo_label(), p)
        self.dst_version_combo.blockSignals(False)
        self._apply_target_profile()

    @staticmethod
    def _select_profile_by_name(combo, version_name):
        for i in range(combo.count()):
            data = combo.itemData(i)
            if data is not None and getattr(data, "display_name", None) == version_name:
                combo.setCurrentIndex(i)
                return True
        return False

    def _on_src_version_changed(self):
        profile = self.src_version_combo.currentData()
        if profile is not None:
            parts = ["加载器: %s" % profile.loader_display()]
            if profile.mc_confirmed:
                parts.append("MC %s" % profile.mc_version)
            self.src_ver_label.setText("  |  ".join(parts))
            if profile.loader_confirmed:
                self._auto_loader_default(profile.loader)
        else:
            self.src_ver_label.setText("加载器: -")

    def _on_dst_version_changed(self):
        self._apply_target_profile()

    def _start_version_fetch(self):
        self._vf = VersionFetcher()
        self._vf.done.connect(self._on_versions_fetched)
        self._vf_thread = threading.Thread(target=self._vf.run,
                                           name="version-fetch", daemon=True)
        self._vf_thread.start()

    def _on_versions_fetched(self, releases, all_ids):
        self._mc_releases, self._mc_all = releases, all_ids
        self._vf_thread = None
        self._fill_mc_combo()
        self.mc_status_label.setText(
            "已拉取 %d 个正式版（勾选『显示所有版本』版本列表中显示快照版本）" % len(releases)
            if releases else "版本列表拉取失败，可手动输入版本号")
        self._apply_target_profile()

    def _fill_mc_combo(self):
        ids = self._mc_all if self.show_all_chk.isChecked() else self._mc_releases
        cur = self.mc_combo.currentText()
        self.mc_combo.blockSignals(True)
        self.mc_combo.clear()
        self.mc_combo.addItems(ids or [])
        if cur:
            i = self.mc_combo.findText(cur)
            if i >= 0:
                self.mc_combo.setCurrentIndex(i)
            else:
                self.mc_combo.setEditText(cur)
        self.mc_combo.blockSignals(False)

    def _set_mc_combo_value(self, val):
        self.mc_combo.blockSignals(True)
        if not val:
            self.mc_combo.setCurrentIndex(-1)
            self.mc_combo.setEditText("")
        else:
            i = self.mc_combo.findText(val)
            if i >= 0:
                self.mc_combo.setCurrentIndex(i)
            else:
                self.mc_combo.setEditText(val)
        self.mc_combo.blockSignals(False)

    def _apply_target_profile(self):
        """
        Bind target loader & MC controls strictly to the selected target ClientProfile (if any).
        - Confirmed fields: auto-filled and locked read-only (no residual state from previous instance).
        - Unknown fields: cleared and unlocked for manual completion.
        - Vanilla or conflicting reliable evidence: both locked and clearly warned (migration blocked).
        - Blank dir / non-isolated shared root / S2S: unlocked for manual selection with clear status.
        """
        from .clients import inspect_client_instance
        if self._mode != "c2c":
            self.loader_combo.setEnabled(True)
            self.mc_combo.setEnabled(True)
            self.show_all_chk.setEnabled(True)
            self.dst_env_label.setStyleSheet("color:#475569;font-size:12px;")
            self.dst_env_label.setText("服务端模式：请手动确认目标加载器与目标 MC 版本")
            return

        selected = self.dst_version_combo.currentData()
        if selected is None:
            # Blank directory OR shared non-isolated .minecraft root
            self.loader_combo.setEnabled(True)
            self.mc_combo.setEnabled(True)
            self.show_all_chk.setEnabled(True)
            if self.loader_combo.currentIndex() < 0:
                self.loader_combo.setCurrentIndex(0)
            if not self.mc_combo.currentText().strip() and self.mc_combo.count() > 0:
                self.mc_combo.setCurrentIndex(0)
            if self._target_versions:
                self.dst_env_label.setStyleSheet("color:#b45309;font-size:12px;")
                self.dst_env_label.setText(
                    "非版本隔离模式：模组将写入共享根目录 mods/，本配置不代表全部实例的唯一运行环境，请手动确认目标版本与加载器"
                )
            else:
                self.dst_env_label.setStyleSheet("color:#0b5cad;font-size:12px;")
                self.dst_env_label.setText(
                    "空白目录下载模式：将按您指定的 MC 版本与加载器下载模组至目标目录 mods/（不修改游戏核心）"
                )
            return

        # Re-inspect on every switch so external file changes or fresh Mojang version list are reflected
        t_root = self.dst_root_edit.text().strip().strip('"')
        known = self._mc_all or self._mc_releases or None
        t_force = bool(self._dst_vdir and selected.display_name == self._dst_vdir[1]
                       and t_root == self._dst_vdir[0].strip().strip('"'))
        profile = inspect_client_instance(
            t_root, selected.display_name, force_isolated=t_force, known_mc_ids=known)
        idx = self.dst_version_combo.currentIndex()
        if idx >= 0:
            self.dst_version_combo.setItemData(idx, profile)

        # Reset residual manual touch flag on instance switch
        self._loader_touched = False

        # Case 1: Reliable metadata conflict -> lock both & block migration
        if profile.has_conflict:
            self._set_mc_combo_value(profile.mc_version or "")
            self.loader_combo.blockSignals(True)
            self.loader_combo.setCurrentIndex(-1)
            self.loader_combo.blockSignals(False)
            self.mc_combo.setEnabled(False)
            self.show_all_chk.setEnabled(False)
            self.loader_combo.setEnabled(False)
            self.dst_env_label.setStyleSheet("color:#b91c1c;font-weight:bold;font-size:12px;")
            self.dst_env_label.setText(
                "已阻止迁移 — 实例可靠元数据存在冲突：%s" % "；".join(profile.conflicts)
            )
            return

        # Case 2: Confirmed pure Vanilla -> lock both & block migration
        if profile.is_vanilla:
            self._set_mc_combo_value(profile.mc_version or "")
            self.loader_combo.blockSignals(True)
            self.loader_combo.setCurrentIndex(-1)
            self.loader_combo.blockSignals(False)
            self.mc_combo.setEnabled(False)
            self.show_all_chk.setEnabled(False)
            self.loader_combo.setEnabled(False)
            self.dst_env_label.setStyleSheet("color:#b91c1c;font-weight:bold;font-size:12px;")
            self.dst_env_label.setText(
                "已阻止迁移 — 目标实例为纯原版 Minecraft %s（未安装模组加载器），请先在启动器安装加载器或改选空白目录"
                % (profile.mc_version or "")
            )
            return

        # Case 3: Normal / partially recognized instance -> lock confirmed fields, unlock ONLY unknown fields
        if profile.mc_confirmed:
            self._set_mc_combo_value(profile.mc_version)
            self.mc_combo.setEnabled(False)
            self.show_all_chk.setEnabled(False)
        else:
            # Clear residual value from previous instance so user explicitly supplies unknown MC version!
            self._set_mc_combo_value("")
            self.mc_combo.setEnabled(True)
            self.show_all_chk.setEnabled(True)

        self.loader_combo.blockSignals(True)
        if profile.loader_confirmed:
            li = self.loader_combo.findData(profile.loader)
            self.loader_combo.setCurrentIndex(li)
            self.loader_combo.setEnabled(False)
        else:
            # Clear residual loader from previous instance so user explicitly selects unknown loader!
            self.loader_combo.setCurrentIndex(-1)
            self.loader_combo.setEnabled(True)
        self.loader_combo.blockSignals(False)

        info_parts = []
        if profile.mc_confirmed:
            info_parts.append("MC %s（已锁定，来源：%s）" % (profile.mc_version, profile.mc_source))
        else:
            hint_txt = ("，弱线索：%s" % profile.mc_hint) if profile.mc_hint else ""
            info_parts.append("MC 版本未知（请手动补充%s）" % hint_txt)
        if profile.loader_confirmed:
            info_parts.append("%s（已锁定，来源：%s）" % (profile.loader_display(), profile.loader_source))
        else:
            info_parts.append("加载器未知（请手动补充）")

        if profile.mc_confirmed and profile.loader_confirmed and not profile.warnings:
            self.dst_env_label.setStyleSheet("color:#166534;font-size:12px;")
        else:
            self.dst_env_label.setStyleSheet("color:#b45309;font-size:12px;")
        msg = "目标实例识别：" + " | ".join(info_parts)
        if profile.warnings:
            msg += "\n提示：" + "；".join(profile.warnings[:2])
        self.dst_env_label.setText(msg)

    def _auto_set_mc_version(self):
        """Backward-compatible alias delegating to unified `_apply_target_profile()`."""
        self._apply_target_profile()

    def _start(self):
        from .clients import TargetConfigError, resolve_target_environment
        mc_root = self.src_root_edit.text().strip().strip('"')
        if not os.path.isdir(mc_root):
            QtWidgets.QMessageBox.warning(self, "错误", "源目录不存在:\n" + mc_root)
            return
        if self._mode == "c2c":
            src_data = self.src_version_combo.currentData()
            if src_data is not None:
                src_version = src_data.display_name
            elif self.src_version_combo.currentIndex() == 0:
                src_version = None
            else:
                QtWidgets.QMessageBox.warning(self, "错误", "请先在源游戏目录下选择客户端版本")
                return
            t_root = self.dst_root_edit.text().strip().strip('"')
            if not os.path.isdir(t_root):
                QtWidgets.QMessageBox.warning(self, "错误", "目标目录不存在:\n" + t_root)
                return
            dst_data = self.dst_version_combo.currentData()
            t_version = dst_data.display_name if dst_data is not None else None
        else:
            src_version = None
            if self._overwrite_mode:
                t_root = mc_root
                t_version = None
                self._log("覆盖模式：直接在源服务端更新 mods（目标 = 源目录）")
            else:
                t_root = self.dst_root_edit.text().strip().strip('"')
                if not os.path.isdir(t_root):
                    QtWidgets.QMessageBox.warning(self, "错误", "目标目录不存在:\n" + t_root)
                    return
                t_version = None

        src_force = bool(src_version and self._src_vdir and src_version == self._src_vdir[1]
                         and mc_root == self._src_vdir[0].strip().strip('"'))
        t_force = bool(self._dst_vdir and t_version == self._dst_vdir[1]
                       and t_root == self._dst_vdir[0].strip().strip('"'))

        t_loader = self.loader_combo.currentData()
        t_mc = self.mc_combo.currentText().strip()
        try:
            target_env = resolve_target_environment(
                t_root, t_version,
                user_mc=t_mc,
                user_loader=t_loader,
                is_server=(self._mode == "s2s"),
                force_isolated=t_force,
                known_mc_ids=(self._mc_all or self._mc_releases or None),
            )
        except TargetConfigError as e:
            QtWidgets.QMessageBox.warning(self, "目标环境校验未通过", str(e))
            return
        t_loader = target_env.loader
        t_mc = target_env.mc_version

        if self._mode == "s2s" and self._overwrite_mode:
            choices = {k: False for k in self.data_checks}
        else:
            choices = {}
            for k, ck in self.data_checks.items():
                # BUG-22: hidden mode-inapplicable options must not take effect
                if self._mode == "s2s" and k == "options":
                    choices[k] = False
                elif self._mode == "c2c" and k == "server":
                    choices[k] = False
                else:
                    choices[k] = ck.isChecked()

        if self._worker_thread is not None and self._worker_thread.is_alive():
            self._log("上一次迁移任务仍在安全收尾，请稍候完成后再启动新任务", "warn")
            return

        from .migrator import RunConfig

        self.cancel_token = CancellationToken()
        self.stop_event = self.cancel_token.event
        self.cancel_token.register_callback(lambda: self._cancel_dialog_signal.emit())
        self._close_after_stop = False

        cfg = RunConfig(
            auto_yes=self.auto_yes_chk.isChecked(),
            skip_deps=not self.deps_chk.isChecked(),
            choices=choices,
            migrate_mods=self.mods_chk.isChecked(),
            use_system_proxy=self.proxy_chk.isChecked(),
            download_threads=self.threads_spin.value(),
            analysis_threads=self.analysis_spin.value(),
            print_failures=self.failures_chk.isChecked(),
            ignore_fork=self.ignore_fork_chk.isChecked(),
            github_probe_limit=self.gh_probe_spin.value(),
            cancel_token=self.cancel_token,
        )
        params = {"src_root": mc_root, "src_version": src_version,
                  "target_root": t_root, "target_version": t_version,
                  "src_force_isolated": src_force,
                  "src_is_server": self._mode == "s2s",
                  "target_force_isolated": t_force,
                  "target_loader": t_loader, "target_mc": t_mc,
                  "stop_event": self.stop_event,
                  "cancel_token": self.cancel_token}

        self.worker = MigrateWorker(params, cfg)
        self._worker_thread = threading.Thread(target=self.worker.run,
                                               name="migrate-worker", daemon=True)
        self._set_task_state(TaskState.RUNNING)
        self._last_log_time = time.time()
        self._dumped = False
        self._poll_timer = QtCore.QTimer(self)
        self._poll_timer.setInterval(100)
        self._poll_timer.timeout.connect(self._poll_messages)
        self._poll_timer.start()
        self._worker_thread.start()

    def _stop(self):
        if self.task_state not in (TaskState.RUNNING, TaskState.STOPPING):
            return
        if self.task_state == TaskState.STOPPING:
            return
        self._set_task_state(TaskState.STOPPING)
        self._log("正在停止……", "warn")
        if self.cancel_token:
            self.cancel_token.cancel("用户点击停止")
        elif self.stop_event:
            self.stop_event.set()
        self._close_active_dialog_on_cancel()

    def _close_active_dialog_on_cancel(self):
        dlg = self._active_dialog
        if dlg is not None:
            try:
                dlg.reject()
            except Exception:
                pass

    def _set_task_state(self, state):
        self.task_state = state
        if state == TaskState.RUNNING:
            self.start_btn.setEnabled(False)
            self.stop_btn.setText("停止")
            self.stop_btn.setEnabled(True)
            self.progress.setVisible(True)
        elif state == TaskState.STOPPING:
            self.start_btn.setEnabled(False)
            self.stop_btn.setText("正在停止……")
            self.stop_btn.setEnabled(False)
            self.progress.setVisible(True)
        else:
            self.start_btn.setEnabled(True)
            self.stop_btn.setText("停止")
            self.stop_btn.setEnabled(False)
            self.progress.setVisible(False)

    def _set_running(self, running):
        self._set_task_state(TaskState.RUNNING if running else TaskState.IDLE)

    def _log(self, msg, level="info"):
        if threading.current_thread() is threading.main_thread():
            self._render_log(msg, level)
        else:
            self._log_signal.emit(msg, level)

    def _render_log(self, msg, level="info"):
        self._last_log_time = time.time()
        color = {"error": "#d32f2f", "warn": "#b45309", "info": "#000000"}.get(level, "#000000")
        self.log_view.appendHtml('<span style="color:%s">%s</span>' % (color, html.escape(msg)))
        sb = self.log_view.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _poll_messages(self):
        if self.worker is None:
            return
        try:
            while True:
                kind, *payload = self.worker.msg_queue.get_nowait()
                if kind == "log":
                    level, msg = payload
                    self._render_log(msg, level)
                elif kind == "confirm":
                    (prompt,) = payload
                    self._show_confirm_dialog(prompt)
                elif kind == "approve_batch":
                    pending_items, warning = payload
                    self._show_batch_approval_dialog(pending_items, warning)
                elif kind == "conflicts":
                    (data,) = payload
                    action = self._show_conflicts_dialog(data)
                    if self.worker:
                        self.worker.set_conflict_answer(action)
                elif kind == "done":
                    (result,) = payload
                    self._poll_timer.stop()
                    self._on_finished(result)
                    return
                elif kind == "fail":
                    err = payload[0]
                    partial = payload[1] if len(payload) > 1 else None
                    self._poll_timer.stop()
                    self._on_failed(err, partial=partial)
                    return
        except queue.Empty:
            pass

    def _show_conflicts_dialog(self, conflicts):
        if self.cancel_token and self.cancel_token.is_cancelled():
            return "skip"
        lines = ["发现依赖-冲突冲突："]
        for item in conflicts[:5]:
            lines.append("%s：被 %s 依赖；与 %s 冲突" % (
                item.get("name") or item.get("mod"),
                "、".join(item.get("dependents", [])[:5]),
                "、".join(item.get("conflicting", [])[:5])))
        if len(conflicts) > 5:
            lines.append("……共 %d 组" % len(conflicts))
        lines.append("")
        lines.append("请选择处理方式：")
        box = QtWidgets.QMessageBox(self)
        box.setWindowTitle("依赖与冲突")
        box.setText("\n".join(lines))
        b1 = box.addButton("删除模组及依赖它的模组", QtWidgets.QMessageBox.ButtonRole.DestructiveRole)
        b2 = box.addButton("删除冲突的模组", QtWidgets.QMessageBox.ButtonRole.DestructiveRole)
        b3 = box.addButton("忽略", QtWidgets.QMessageBox.ButtonRole.RejectRole)
        b_stop = box.addButton("停止迁移", QtWidgets.QMessageBox.ButtonRole.RejectRole)
        self._active_dialog = box
        try:
            box.exec()
        finally:
            self._active_dialog = None
        clicked = box.clickedButton()
        if clicked is b_stop:
            self._stop()
            return "skip"
        if self.cancel_token and self.cancel_token.is_cancelled():
            return "skip"
        if clicked is b1:
            return "delete_c"
        if clicked is b2:
            return "delete_conflicts"
        return "skip"

    def _show_batch_approval_dialog(self, pending_items, warning):
        if self.cancel_token and self.cancel_token.is_cancelled():
            if self.worker:
                self.worker.set_batch_answer([])
            return
        dlg = BatchApprovalDialog(pending_items, warning, self, on_stop=self._stop)
        dlg.setWindowModality(QtCore.Qt.WindowModality.WindowModal)
        dlg.raise_()
        dlg.activateWindow()
        timer = QtCore.QTimer(dlg)
        timer.setSingleShot(True)
        timer.timeout.connect(lambda: (self._render_log("集中审批超时，全部暂缓保留在未处理列表", "warn"),
                                       dlg.reject()))
        timer.start(CONFIRM_TIMEOUT_MS)
        self._active_dialog = dlg
        try:
            ret = dlg.exec()
        finally:
            timer.stop()
            self._active_dialog = None
        cancelled = bool(dlg.stop_requested or (self.cancel_token and self.cancel_token.is_cancelled()))
        chosen = ([] if cancelled else (dlg.selected_items() if ret == QtWidgets.QDialog.DialogCode.Accepted else []))
        if self.worker:
            self.worker.set_batch_answer(chosen)

    def _show_confirm_dialog(self, prompt):
        if self.cancel_token and self.cancel_token.is_cancelled():
            if self.worker:
                self.worker.set_answer(False)
            return
        box = QtWidgets.QMessageBox(
            QtWidgets.QMessageBox.Icon.Question, "确认", prompt,
            QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
            self)
        b_stop = box.addButton("停止迁移", QtWidgets.QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(QtWidgets.QMessageBox.StandardButton.Yes)
        box.setWindowModality(QtCore.Qt.WindowModality.WindowModal)
        box.raise_()
        box.activateWindow()
        timer = QtCore.QTimer(box)
        timer.setSingleShot(True)
        def _on_timeout():
            if self.cancel_token and self.cancel_token.is_cancelled():
                box.reject()
                return
            self._render_log("确认超时，自动按「是」继续", "warn")
            box.done(QtWidgets.QMessageBox.StandardButton.Yes)
        timer.timeout.connect(_on_timeout)
        timer.start(CONFIRM_TIMEOUT_MS)
        self._active_dialog = box
        try:
            ret = box.exec()
        finally:
            timer.stop()
            self._active_dialog = None
        clicked = box.clickedButton()
        if clicked is b_stop:
            self._stop()
            ans = False
        elif self.cancel_token and self.cancel_token.is_cancelled():
            ans = False
        else:
            ans = (ret == QtWidgets.QMessageBox.StandardButton.Yes)
        if self.worker:
            self.worker.set_answer(ans)

    def _finalize_after_worker_exit(self, on_ready):
        if self._worker_thread is not None and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=0.05)
        if self._worker_thread is not None and self._worker_thread.is_alive():
            QtCore.QTimer.singleShot(50, lambda: self._finalize_after_worker_exit(on_ready))
            return
        self._worker_thread = None
        self.worker = None
        on_ready()
        if self._close_after_stop:
            self._close_after_stop = False
            QtCore.QTimer.singleShot(0, self.close)

    def _on_finished(self, result):
        from .migrator import write_report_file
        report, same = result["report"], result["same"]
        is_cancelled = bool(report.get("cancelled") or (self.cancel_token and self.cancel_token.is_cancelled()))

        def _complete_ui():
            self._set_task_state(TaskState.STOPPED if is_cancelled else TaskState.COMPLETED)
            if is_cancelled:
                self._log("\n===== 已停止 =====", "warn")
                self._log("完整迁移成功 %d 个模组" % len(report["ok"]))
                for name, fname in report["ok"]:
                    self._log("  %s -> %s" % (name, fname))
                if report.get("partial_installed"):
                    self._log("已安装主文件但依赖尚未完成 %d 个模组：" % len(report["partial_installed"]), "warn")
                    for name, fname, _src, note in report["partial_installed"]:
                        self._log("  - %s -> %s（%s）" % (name, fname, note), "warn")
                if report.get("cancelled_in_progress"):
                    self._log("执行过程中被取消 %d 个模组" % len(report["cancelled_in_progress"]))
                if report.get("cancelled_not_started"):
                    self._log("因取消未执行 %d 个模组" % len(report["cancelled_not_started"]))
                if report.get("pending_approval_unprocessed"):
                    self._log("尚未处理的待审批项目 %d 个" % len(report["pending_approval_unprocessed"]), "warn")
            else:
                if report.get("partial_completion"):
                    self._log("\n===== 部分完成 =====", "warn")
                else:
                    self._log("\n===== 完成 =====")
                if report.get("checked"):
                    self._log("已检查现有模组 %d 个" % len(report["checked"]))
                    for name, jname in report["checked"]:
                        self._log("  %s（%s）" % (name, jname))
                if report["ok"] or not report.get("checked"):
                    self._log("成功下载 %d 个模组" % len(report["ok"]))
                    for name, fname in report["ok"]:
                        self._log("  %s -> %s" % (name, fname))
            if report.get("data_errors"):
                self._log("数据文件复制失败 %d 项：" % len(report["data_errors"]), "error")
                for derr in report["data_errors"]:
                    ds = (" [存档不完整: %s]" % derr["dataset"]) if derr.get("incomplete_dataset") else ""
                    self._log("  - [%s] %s（%s）%s" % (
                        derr.get("category") or "data", derr.get("path") or "",
                        derr.get("reason") or "", ds), "error")
            if report.get("deferred_big_folders"):
                self._log("暂缓迁移的 >5GB 大目录 %d 个：" % len(report["deferred_big_folders"]), "warn")
                for lbl, _s, _d, sz in report["deferred_big_folders"]:
                    self._log("  - %s（%s）" % (lbl, sz), "warn")
            if report["skipped"]:
                self._log("跳过 %d 个（无法解析）：" % len(report["skipped"]))
                for j, r in sorted(report["skipped"]):
                    self._log("  - %s（%s）" % (j, r))
            if report["manual"]:
                self._log("%d 个模组需要手动处理（详见报告文件）" % len(report["manual"]), "warn")
                for jname, meta, why in report["manual"]:
                    self._log("  - %s（%s）" % (jname, why), "warn")
            try:
                f = write_report_file(report,
                                      result.get("src_desc") or self._src_desc(),
                                      result.get("dst_desc") or self._dst_desc())
                self._log("\n报告已保存: %s" % f)
            except OSError as e:
                self._log("报告保存失败: %s" % e, "error")

        self._finalize_after_worker_exit(_complete_ui)

    def _on_failed(self, err, partial=None):
        from .migrator import write_report_file

        def _fail_ui():
            self._set_task_state(TaskState.FAILED)
            self._log("\n错误: " + err, "error")
            report_notice = ""
            if partial:
                p_report, _p_same, p_src, p_dst = partial
                self._log("已完成的部分成果已保留：成功 %d 个模组" % len(p_report.get("ok", [])), "warn")
                try:
                    f = write_report_file(p_report, p_src or self._src_desc(), p_dst or self._dst_desc())
                    self._log("部分迁移报告已保存: %s" % f, "warn")
                    report_notice = "\n\n已完成的部分成果已保留，部分迁移报告已保存至：\n%s" % f
                except OSError as rep_err:
                    self._log("部分迁移报告保存失败: %s" % rep_err, "error")
                    report_notice = "\n\n部分迁移报告保存失败: %s" % rep_err
            if not self._close_after_stop:
                QtWidgets.QMessageBox.critical(self, "迁移失败", err + report_notice)

        self._finalize_after_worker_exit(_fail_ui)

    def _src_desc(self):
        base = self.src_root_edit.text().strip()
        if self._mode == "s2s":
            return base + " (服务端)"
        idx = self.src_version_combo.currentIndex()
        if self._src_versions and idx > 0:
            return base + "/" + self._src_versions[idx - 1][0]
        return base + "（非隔离）"

    def _dst_desc(self):
        base = self.dst_root_edit.text().strip()
        if self._mode == "s2s":
            return base + " (服务端)"
        t_idx = self.dst_version_combo.currentIndex()
        t = self._target_versions[t_idx - 1][0] if t_idx > 0 else "(根目录)"
        return base + "/" + t

    def closeEvent(self, event):
        if self._worker_thread and self._worker_thread.is_alive():
            if not self._close_after_stop:
                ret = QtWidgets.QMessageBox.question(
                    self, "退出", "迁移仍在进行中，确定停止并退出？",
                    QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
                    QtWidgets.QMessageBox.StandardButton.No)
                if ret != QtWidgets.QMessageBox.StandardButton.Yes:
                    event.ignore()
                    return
                self._close_after_stop = True
                self._log("正在安全停止后台任务后退出，请稍候……", "warn")
                self._stop()
            # Cooperatively wait for worker thread to finish cleanly without abandoning it;
            # once `_finalize_after_worker_exit` sees thread exit, it triggers `self.close()`.
            event.ignore()
            return
        if self._vf_thread and self._vf_thread.is_alive():
            self._vf_thread.join(timeout=2)
        event.accept()


def run_gui(args):
    app = QtWidgets.QApplication(sys.argv)
    try:
        app.setFont(QtGui.QFont("Microsoft YaHei UI", 10))
    except Exception:
        pass
    win = MainWindow()
    win.show()
    sys.exit(app.exec())

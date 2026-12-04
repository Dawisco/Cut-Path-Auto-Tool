"""
Cut Path & Rich Black Prepress Tool — PySide6 Desktop GUI (Stage 1)
-------------------------------------------------------------------
Supports:
  - Double-click launch via Run Cut Path Tool.bat / .command
  - Drag & drop a folder onto the launcher OR directly onto the open app window
  - Input Folder + Output Folder (defaults to <Input Folder>\\Edited)
  - Prefix & Suffix filename control with live preview
  - Multi-page PDF pre-flight dialog (Front/Back, Separate Prints, Alternating F/B)
  - 3-tier trim detection + Fallback Cut Path (W x H, Auto-Match Orientation, 3x3 grid)
  - Dieline safety net & matching spot-rectangle standardization
  - Cut Path layer & Rich Black spot/tone conversion
"""

import os
import sys
import time
import copy
import subprocess
from concurrent.futures import ProcessPoolExecutor, as_completed

from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtGui import QFont, QFontMetrics
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

import prepress_tool as engine

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(SCRIPT_DIR, "config.json")


def open_in_file_manager(folder):
    if sys.platform == "win32":
        os.startfile(folder)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", folder])
    else:
        subprocess.Popen(["xdg-open", folder])


class PathLineEdit(QLineEdit):
    """QLineEdit that displays the tail end of long paths and shows full path on hover."""

    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
        self.textChanged.connect(self._on_text_changed)
        if text:
            self._sync_tooltip(text)
            QTimer.singleShot(0, self.scroll_to_end)

    def _sync_tooltip(self, txt):
        clean = (txt or "").strip()
        if clean:
            self.setToolTip(clean)

    def _on_text_changed(self, txt):
        self._sync_tooltip(txt)
        if not self.hasFocus():
            QTimer.singleShot(0, self.scroll_to_end)

    def setText(self, text):
        super().setText(text)
        self._sync_tooltip(text)
        QTimer.singleShot(0, self.scroll_to_end)

    def scroll_to_end(self):
        if not self.hasFocus():
            self.setCursorPosition(len(self.text()))

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self.setCursorPosition(len(self.text()))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if not self.hasFocus():
            self.setCursorPosition(len(self.text()))


# ---------------------------------------------------------------------------
# Multi-Page Pre-Flight Dialog
# ---------------------------------------------------------------------------

class MultiPageDialog(QDialog):
    def __init__(self, multipage_items, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Multi-Page PDFs Detected")
        self.resize(680, 380)
        self.items = multipage_items
        self.combos = {}

        layout = QVBoxLayout(self)
        info = QLabel(
            "One or more PDFs in this folder contain multiple pages.\n"
            "Choose how each file should be split and named before processing:"
        )
        info.setWordWrap(True)
        layout.addWidget(info)

        # Quick Apply-to-All buttons
        quick_row = QHBoxLayout()
        quick_row.addWidget(QLabel("Apply to all:"))
        for label, mode_key in (
            ("Separate Prints (_1, _2...)", "separate"),
            ("Front / Back (_FRONT, _BACK)", "front_back"),
            ("Alternating F/B (_FRONT_1, _BACK_1...)", "alt_front_back"),
            ("Skip All", "skip"),
        ):
            btn = QPushButton(label)
            btn.clicked.connect(lambda checked=False, mk=mode_key: self._apply_all(mk))
            quick_row.addWidget(btn)
        quick_row.addStretch()
        layout.addLayout(quick_row)

        self.table = QTableWidget(len(multipage_items), 3)
        self.table.setHorizontalHeaderLabels(["File Name", "Pages", "Split Mode"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionMode(QTableWidget.NoSelection)

        for row, item in enumerate(multipage_items):
            pages = item["pages"]
            name_item = QTableWidgetItem(item.get("rel_path", item["name"]))
            name_item.setFlags(name_item.flags() & ~Qt.ItemIsEditable)
            pages_item = QTableWidgetItem(str(pages))
            pages_item.setTextAlignment(Qt.AlignCenter)
            pages_item.setFlags(pages_item.flags() & ~Qt.ItemIsEditable)

            combo = QComboBox()
            combo.addItem("Separate Prints (_1, _2...)", "separate")
            if pages == 2:
                combo.addItem("Front / Back (_FRONT, _BACK)", "front_back")
                combo.setCurrentIndex(1)  # sensible default for 2-page files
            elif pages % 2 == 0 and pages >= 4:
                combo.addItem("Alternating F/B Pairs (_FRONT_1, _BACK_1...)", "alt_front_back")
            combo.addItem("Skip & Flag", "skip")

            self.table.setItem(row, 0, name_item)
            self.table.setItem(row, 1, pages_item)
            self.table.setCellWidget(row, 2, combo)
            self.combos[item["path"]] = combo

        layout.addWidget(self.table)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("Continue Batch")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _apply_all(self, mode_key):
        for combo in self.combos.values():
            idx = combo.findData(mode_key)
            if idx >= 0:
                combo.setCurrentIndex(idx)

    def get_modes(self):
        return {path: combo.currentData() for path, combo in self.combos.items()}


# ---------------------------------------------------------------------------
# Background Batch Worker Thread
# ---------------------------------------------------------------------------

class BatchWorker(QThread):
    progress_max = Signal(int)
    progress_step = Signal(int)
    log_line = Signal(str)
    finished_summary = Signal(str)

    def __init__(self, jobs, pre_skipped, out_dir, cfg, dry_run):
        super().__init__()
        self.jobs = jobs
        self.pre_skipped = pre_skipped
        self.out_dir = out_dir
        self.cfg = cfg
        self.dry_run = dry_run

    def run(self):
        try:
            t0 = time.time()
            total = len(self.jobs)
            self.progress_max.emit(max(1, total))

            mode_lbl = " [DRY RUN]" if self.dry_run else ""
            self.log_line.emit(f"Processing {total} page output(s){mode_lbl} -> {self.out_dir}")

            results = list(self.pre_skipped)
            for ps in self.pre_skipped:
                self.log_line.emit(f"[PRE-CHECK] {ps['status']:7s} | {ps['file']} | {ps['reason']}")

            workers = max(1, min(8, os.cpu_count() or 4))
            if workers > 1 and total > 1:
                with ProcessPoolExecutor(max_workers=min(workers, total)) as ex:
                    futs = [ex.submit(engine.process_single_page_job, job) for job in self.jobs]
                    for i, fut in enumerate(as_completed(futs), 1):
                        res = fut.result()
                        results.append(res)
                        info = res["reason"] if res["reason"] else res["trim_source"]
                        self.progress_step.emit(i)
                        self.log_line.emit(f"[{i}/{total}] {res['status']:7s} | {res['file']} | {info}")
            else:
                for i, job in enumerate(self.jobs, 1):
                    res = engine.process_single_page_job(job)
                    results.append(res)
                    info = res["reason"] if res["reason"] else res["trim_source"]
                    self.progress_step.emit(i)
                    self.log_line.emit(f"[{i}/{total}] {res['status']:7s} | {res['file']} | {info}")

            results.sort(key=lambda r: r["file"])
            elapsed = time.time() - t0
            report_path, review_path = engine.write_batch_reports(
                results, self.out_dir, self.cfg, elapsed, dry_run=self.dry_run
            )

            created = sum(1 for r in results if r["status"] in ("OK", "FLAGGED"))
            flagged_out = sum(1 for r in results if r["status"] == "FLAGGED")
            skipped = sum(1 for r in results if r["status"] in ("SKIPPED", "ERROR"))

            summary = (
                f"Done in {elapsed:.1f}s: {created} created"
                + (f" ({flagged_out} flagged)" if flagged_out else "")
                + f", {skipped} skipped/error."
            )
            self.log_line.emit("")
            self.log_line.emit(summary)
            self.log_line.emit(f"Report: {report_path}")
            if review_path:
                self.log_line.emit(f"Needs Review: {review_path}")
            self.finished_summary.emit(summary)
        except Exception as e:
            self.log_line.emit(f"\nERROR: {e}")
            self.finished_summary.emit(f"Error: {e}")


# ---------------------------------------------------------------------------
# Main Application Window
# ---------------------------------------------------------------------------

class PrepressWindow(QMainWindow):
    def __init__(self, initial_input=""):
        super().__init__()
        self.setWindowTitle("Cut Path & Rich Black Prepress Tool")
        self.setAcceptDrops(True)

        self.cfg = engine.load_config(CONFIG_PATH)
        self.worker = None
        self.sample_filename = None
        self.replace_rows = []

        self.setStyleSheet("""
            QGroupBox {
                border: 1px solid palette(mid);
                border-radius: 5px;
                margin-top: 6px;
                padding-top: 6px;
                font-weight: 700;
            }
            QGroupBox::title {
                subcontrol-origin: margin;
                subcontrol-position: top left;
                left: 10px;
                padding: 0 6px;
                color: #2b6cb0;
                font-weight: 700;
                font-size: 10pt;
            }
            QGroupBox QLabel,
            QGroupBox QCheckBox,
            QGroupBox QLineEdit,
            QGroupBox QPushButton {
                font-weight: 400;
            }
            QLineEdit {
                border: 1.5px solid #1a3a6b;
                border-radius: 3px;
                padding: 2px 6px;
                background-color: palette(base);
                color: palette(text);
            }
            QLineEdit:focus {
                border: 1.5px solid #2b6cb0;
            }
            QLineEdit:disabled {
                border: 1.5px solid #1a3a6b;
                background-color: palette(window);
                color: #808080;
            }
        """)

        self._build_ui(initial_input)
        self._update_output_placeholder()
        self._refresh_sample_filename()

        self.container.adjustSize()
        locked_w = max(self.container.sizeHint().width(), self.container.minimumSizeHint().width()) + 36
        init_h = min(900, max(820, self.container.sizeHint().height() + 24))
        self.setFixedWidth(locked_w)
        self.setMinimumHeight(660)
        self.resize(locked_w, init_h)
        QTimer.singleShot(0, self._update_output_placeholder)

    def _build_ui(self, initial_input):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setCentralWidget(scroll)

        self.container = QWidget()
        scroll.setWidget(self.container)
        main = QVBoxLayout(self.container)
        main.setSpacing(7)
        main.setContentsMargins(10, 10, 10, 10)

        # --- 1. Folders & Naming ---
        fn_group = QGroupBox("Folders && Output Naming")
        fn_layout = QGridLayout(fn_group)

        fn_layout.addWidget(QLabel("Input Folder:"), 0, 0)
        self.input_edit = PathLineEdit(initial_input)
        self.input_edit.setPlaceholderText("Select or drag & drop a folder of PDFs here...")
        self.input_edit.textChanged.connect(self._on_input_changed)
        fn_layout.addWidget(self.input_edit, 0, 1)
        self.btn_in_browse = QPushButton("Browse...")
        self.btn_in_browse.clicked.connect(self._browse_input)
        fn_layout.addWidget(self.btn_in_browse, 0, 2)
        self.btn_in_open = QPushButton("Open Input Folder")
        self.btn_in_open.clicked.connect(self._open_input_folder)
        fn_layout.addWidget(self.btn_in_open, 0, 3)

        fn_layout.addWidget(QLabel("Output Folder:"), 1, 0)
        self.output_edit = PathLineEdit()
        self.output_edit.textChanged.connect(self._update_output_placeholder)
        self.output_edit.textChanged.connect(self._refresh_sample_filename)
        fn_layout.addWidget(self.output_edit, 1, 1)
        btn_out_browse = QPushButton("Browse...")
        btn_out_browse.clicked.connect(self._browse_output)
        fn_layout.addWidget(btn_out_browse, 1, 2)
        btn_out_open = QPushButton("Open Output Folder")
        btn_out_open.clicked.connect(self._open_output_folder)
        fn_layout.addWidget(btn_out_open, 1, 3)

        self.subfolders_chk = QCheckBox("Apply to Subfolders (mirrors folder structure in Output Folder)")
        self.subfolders_chk.setChecked(self.cfg.get("include_subfolders", False))
        self.subfolders_chk.toggled.connect(self._refresh_sample_filename)
        fn_layout.addWidget(self.subfolders_chk, 2, 0, 1, 4)

        name_row = QHBoxLayout()
        name_row.addWidget(QLabel("Prefix:"))
        self.prefix_edit = QLineEdit(self.cfg.get("output_prefix", ""))
        self.prefix_edit.setFixedWidth(120)
        self.prefix_edit.textChanged.connect(self._update_name_preview)
        name_row.addWidget(self.prefix_edit)

        name_row.addSpacing(14)
        name_row.addWidget(QLabel("Suffix:"))
        self.suffix_edit = QLineEdit(self.cfg.get("output_suffix", ""))
        self.suffix_edit.setFixedWidth(120)
        self.suffix_edit.textChanged.connect(self._update_name_preview)
        name_row.addWidget(self.suffix_edit)
        name_row.addStretch(1)

        fn_layout.addLayout(name_row, 3, 0, 1, 4)

        self.replace_rows_layout = QVBoxLayout()
        self.replace_rows_layout.setSpacing(4)
        self.replace_rows_layout.setContentsMargins(0, 0, 0, 0)
        self._add_replace_row(is_first=True)
        fn_layout.addLayout(self.replace_rows_layout, 4, 0, 1, 4)

        self.preview_lbl = QLabel("")
        self.preview_lbl.setStyleSheet("color: #b8c0cc;")
        self.preview_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        fn_layout.addWidget(self.preview_lbl, 5, 0, 1, 4)
        main.addWidget(fn_group)

        # --- 2. Page, Marks & Safety ---
        pm_group = QGroupBox("Page, Marks && Safety")
        pm_layout = QVBoxLayout(pm_group)

        pm_row1 = QHBoxLayout()
        pm_row1.addWidget(QLabel("Bleed (inches):"))
        self.bleed_edit = QLineEdit(str(self.cfg.get("bleed_inches", 0.25)))
        self.bleed_edit.setFixedWidth(70)
        pm_row1.addWidget(self.bleed_edit)
        pm_row1.addSpacing(18)

        self.remove_crops_chk = QCheckBox("Detect && delete crop / registration marks")
        self.remove_crops_chk.setChecked(self.cfg.get("remove_crop_marks", True))
        pm_row1.addWidget(self.remove_crops_chk)
        pm_row1.addStretch()
        pm_layout.addLayout(pm_row1)

        self.dieline_chk = QCheckBox(
            "Dieline safety net (skip && flag custom dielines; standardize matching spot rectangles)"
        )
        self.dieline_chk.setChecked(self.cfg.get("dieline_guardrail", True))
        pm_layout.addWidget(self.dieline_chk)

        marks_cfg = self.cfg.get("trim_marks", {})
        marks_row = QHBoxLayout()
        self.add_marks_chk = QCheckBox("Add Trim Marks")
        self.add_marks_chk.setChecked(marks_cfg.get("enabled", True))
        marks_row.addWidget(self.add_marks_chk)
        marks_row.addSpacing(14)

        marks_row.addWidget(QLabel("Offset (in):"))
        self.marks_offset_edit = QLineEdit(str(marks_cfg.get("offset_inches", 0.25)))
        self.marks_offset_edit.setFixedWidth(55)
        marks_row.addWidget(self.marks_offset_edit)
        marks_row.addSpacing(10)

        marks_row.addWidget(QLabel("Length (in):"))
        self.marks_length_edit = QLineEdit(str(marks_cfg.get("length_inches", 0.25)))
        self.marks_length_edit.setFixedWidth(55)
        marks_row.addWidget(self.marks_length_edit)
        marks_row.addSpacing(10)

        marks_row.addWidget(QLabel("Weight (pt):"))
        self.marks_weight_edit = QLineEdit(str(marks_cfg.get("weight_pt", 0.25)))
        self.marks_weight_edit.setFixedWidth(55)
        marks_row.addWidget(self.marks_weight_edit)
        marks_row.addStretch()

        self.add_marks_chk.toggled.connect(self._toggle_marks_fields)
        self._toggle_marks_fields(self.add_marks_chk.isChecked())
        pm_layout.addLayout(marks_row)
        main.addWidget(pm_group)

        # --- 3. Fallback Cut Path (Artboard-Only Files) ---
        fb_cfg = self.cfg.get("fallback_cut", {})
        self.fb_group = QGroupBox("Fallback Cut Path (when no crop marks or TrimBox exist)")
        self.fb_group.setCheckable(True)
        self.fb_group.setChecked(fb_cfg.get("enabled", False))
        fb_layout = QHBoxLayout(self.fb_group)

        fb_left = QVBoxLayout()
        mode_is_inset = (fb_cfg.get("mode", "inset_bleed") == "inset_bleed")
        self.fb_inset_radio = QRadioButton("Inset by Bleed (artboard already includes bleed)")
        self.fb_fixed_radio = QRadioButton("Fixed Size (W x H + Placement)")
        self.fb_inset_radio.setChecked(mode_is_inset)
        self.fb_fixed_radio.setChecked(not mode_is_inset)
        fb_left.addWidget(self.fb_inset_radio)
        fb_left.addWidget(self.fb_fixed_radio)

        size_row = QHBoxLayout()
        size_row.addWidget(QLabel("Width (in):"))
        self.fb_w_edit = QLineEdit(str(fb_cfg.get("width_inches", 0.0)))
        self.fb_w_edit.setFixedWidth(70)
        size_row.addWidget(self.fb_w_edit)
        size_row.addSpacing(10)
        size_row.addWidget(QLabel("Height (in):"))
        self.fb_h_edit = QLineEdit(str(fb_cfg.get("height_inches", 0.0)))
        self.fb_h_edit.setFixedWidth(70)
        size_row.addWidget(self.fb_h_edit)
        size_row.addStretch()
        fb_left.addLayout(size_row)

        self.fb_orient_chk = QCheckBox("Auto-Match Orientation (swap W && H for landscape/portrait)")
        self.fb_orient_chk.setChecked(fb_cfg.get("auto_match_orientation", True))
        fb_left.addWidget(self.fb_orient_chk)

        self.anchor_label = QLabel("")
        self.anchor_label.setStyleSheet("color: #808080;")
        fb_left.addWidget(self.anchor_label)
        fb_left.addStretch()
        fb_layout.addLayout(fb_left)
        fb_layout.addSpacing(28)

        # 3x3 Placement Grid
        grid_wrap = QVBoxLayout()
        grid_title = QLabel("Placement:")
        grid_title.setAlignment(Qt.AlignCenter)
        grid_wrap.addWidget(grid_title)

        grid = QGridLayout()
        grid.setSpacing(3)
        self.anchor_group = QButtonGroup(self)
        self.anchor_group.setExclusive(True)
        anchor_defs = [
            ("top_left", "↖", "Top-Left"), ("top_center", "↑", "Top-Center"), ("top_right", "↗", "Top-Right"),
            ("middle_left", "←", "Middle-Left"), ("center", "●", "Center"), ("middle_right", "→", "Middle-Right"),
            ("bottom_left", "↙", "Bottom-Left"), ("bottom_center", "↓", "Bottom-Center"), ("bottom_right", "↘", "Bottom-Right"),
        ]
        saved_anchor = fb_cfg.get("anchor", "center")
        self.anchor_buttons = {}
        for idx, (key, glyph, label) in enumerate(anchor_defs):
            btn = QPushButton(glyph)
            btn.setCheckable(True)
            btn.setFixedSize(30, 30)
            btn.setToolTip(label)
            btn.setProperty("anchor_key", key)
            btn.setProperty("anchor_label", label)
            if key == saved_anchor:
                btn.setChecked(True)
                self.anchor_label.setText(f"Anchor: {label}")
            btn.clicked.connect(lambda checked=False, lbl=label: self.anchor_label.setText(f"Anchor: {lbl}"))
            self.anchor_group.addButton(btn, idx)
            self.anchor_buttons[key] = btn
            grid.addWidget(btn, idx // 3, idx % 3)

        grid_wrap.addLayout(grid)
        fb_layout.addLayout(grid_wrap)
        fb_layout.addStretch(1)

        self.fb_fixed_radio.toggled.connect(self._toggle_fb_mode_fields)
        self.fb_group.toggled.connect(self._toggle_fb_mode_fields)
        self._toggle_fb_mode_fields()
        main.addWidget(self.fb_group)

        # --- 4. Cut Path Layer ---
        cut_cfg = self.cfg.get("cut_path", {})
        self.cut_group = QGroupBox("Cut Path Layer")
        self.cut_group.setCheckable(True)
        self.cut_group.setChecked(cut_cfg.get("enabled", True))
        cut_layout = QVBoxLayout(self.cut_group)

        crow1 = QHBoxLayout()
        crow1.addWidget(QLabel("Layer Name:"))
        self.cut_layer_edit = QLineEdit(cut_cfg.get("layer_name", "cut"))
        self.cut_layer_edit.setFixedWidth(95)
        crow1.addWidget(self.cut_layer_edit)
        crow1.addSpacing(12)
        crow1.addWidget(QLabel("Spot Name:"))
        self.cut_spot_edit = QLineEdit(cut_cfg.get("spot_name", "cut"))
        self.cut_spot_edit.setFixedWidth(110)
        crow1.addWidget(self.cut_spot_edit)
        crow1.addSpacing(12)
        crow1.addWidget(QLabel("Stroke (pt):"))
        self.cut_stroke_edit = QLineEdit(str(cut_cfg.get("stroke_pt", 2.0)))
        self.cut_stroke_edit.setFixedWidth(60)
        crow1.addWidget(self.cut_stroke_edit)
        crow1.addStretch()
        cut_layout.addLayout(crow1)

        crow2 = QHBoxLayout()
        crow2.addWidget(QLabel("CMYK (%):"))
        self.cut_cmyk_edits = []
        for lbl, val in zip(("C", "M", "Y", "K"), cut_cfg.get("cmyk", [100, 0, 0, 0])):
            crow2.addWidget(QLabel(f"{lbl}:"))
            ed = QLineEdit(str(val))
            ed.setFixedWidth(48)
            self.cut_cmyk_edits.append(ed)
            crow2.addWidget(ed)
            crow2.addSpacing(6)
        self.cut_overprint_chk = QCheckBox("Overprint Stroke")
        self.cut_overprint_chk.setChecked(cut_cfg.get("overprint", True))
        crow2.addWidget(self.cut_overprint_chk)
        crow2.addStretch()
        cut_layout.addLayout(crow2)
        main.addWidget(self.cut_group)

        # --- 5. Rich Black Vector Conversion ---
        rb_cfg = self.cfg.get("rich_black", {})
        self.rb_group = QGroupBox("Rich Black Vector Conversion")
        self.rb_group.setCheckable(True)
        self.rb_group.setChecked(rb_cfg.get("enabled", True))
        rb_layout = QVBoxLayout(self.rb_group)

        rrow1 = QHBoxLayout()
        rrow1.addWidget(QLabel("Spot Name:"))
        self.rb_spot_edit = QLineEdit(rb_cfg.get("spot_name", "Rich Black"))
        self.rb_spot_edit.setFixedWidth(130)
        rrow1.addWidget(self.rb_spot_edit)
        rrow1.addSpacing(14)
        rrow1.addWidget(QLabel("CMYK Formula (%):"))
        self.rb_cmyk_edits = []
        for lbl, val in zip(("C", "M", "Y", "K"), rb_cfg.get("cmyk", [60, 40, 40, 100])):
            rrow1.addWidget(QLabel(f"{lbl}:"))
            ed = QLineEdit(str(val))
            ed.setFixedWidth(48)
            self.rb_cmyk_edits.append(ed)
            rrow1.addWidget(ed)
            rrow1.addSpacing(4)
        rrow1.addStretch()
        rb_layout.addLayout(rrow1)

        self.rb_tones_chk = QCheckBox(
            "Keep percentages for black/gray tones (e.g., 90%, 65%, 40% -> Rich Black at same %)"
        )
        self.rb_tones_chk.setChecked(rb_cfg.get("convert_k_tones", True))
        rb_layout.addWidget(self.rb_tones_chk)
        main.addWidget(self.rb_group)

        # --- 6. Actions, Progress & Log ---
        btn_row = QHBoxLayout()
        self.run_btn = QPushButton("Go")
        self.run_btn.setMinimumHeight(34)
        self.run_btn.setMinimumWidth(100)
        self.run_btn.setStyleSheet("""
            QPushButton {
                background-color: #1b6e35;
                color: #ffffff;
                font-weight: 700;
                padding: 6px 16px;
                border-radius: 4px;
                border: 1px solid #134d25;
            }
            QPushButton:hover { background-color: #15572a; }
            QPushButton:pressed { background-color: #104421; }
            QPushButton:disabled { background-color: #7aa387; color: #e2e8f0; border-color: #6b9177; }
        """)
        self.run_btn.clicked.connect(lambda: self._start_run(dry_run=False))
        btn_row.addWidget(self.run_btn)

        self.dry_btn = QPushButton("Scan Files for Issues")
        self.dry_btn.setMinimumHeight(34)
        self.dry_btn.setStyleSheet("""
            QPushButton {
                background-color: #f4c430;
                color: #111111;
                font-weight: 700;
                padding: 6px 16px;
                border-radius: 4px;
                border: 1px solid #c29816;
            }
            QPushButton:hover { background-color: #e0b020; }
            QPushButton:pressed { background-color: #c99c18; }
            QPushButton:disabled { background-color: #e8dca8; color: #666666; border-color: #cfc38f; }
        """)
        self.dry_btn.clicked.connect(lambda: self._start_run(dry_run=True))
        btn_row.addWidget(self.dry_btn)

        btn_row.addSpacing(120)

        self.save_btn = QPushButton("Save Defaults")
        self.save_btn.setMinimumHeight(34)
        self.save_btn.setStyleSheet("""
            QPushButton {
                background-color: #2b6cb0;
                color: #ffffff;
                font-weight: 700;
                padding: 6px 16px;
                border-radius: 4px;
                border: 1px solid #1e4f85;
            }
            QPushButton:hover { background-color: #235a96; }
            QPushButton:pressed { background-color: #1c4a7d; }
            QPushButton:disabled { background-color: #8fb0d4; color: #e2e8f0; border-color: #7a9bbd; }
        """)
        self.save_btn.clicked.connect(self._save_defaults)
        btn_row.addWidget(self.save_btn)
        btn_row.addStretch()
        main.addLayout(btn_row)

        self.progress = QProgressBar()
        self.progress.setValue(0)
        main.addWidget(self.progress)

        self.status_lbl = QLabel("Ready")
        main.addWidget(self.status_lbl)

        self.log_box = QPlainTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setMinimumHeight(140)
        self.log_box.setFont(QFont("Consolas", 9))
        main.addWidget(self.log_box, 1)

    # --- Drag & Drop Support ---

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        urls = event.mimeData().urls()
        if not urls:
            return
        local = urls[0].toLocalFile()
        if os.path.isdir(local):
            self.input_edit.setText(local)
        elif os.path.isfile(local) and local.lower().endswith(".pdf"):
            self.input_edit.setText(os.path.dirname(local))

    # --- Folder & Naming Helpers ---

    def _browse_input(self):
        start = self.input_edit.text().strip() or os.path.expanduser("~/Desktop")
        chosen = QFileDialog.getExistingDirectory(self, "Select Input Folder Containing PDFs", start)
        if chosen:
            self.input_edit.setText(chosen)

    def _browse_output(self):
        start = self._resolved_output_dir() or os.path.expanduser("~/Desktop")
        chosen = QFileDialog.getExistingDirectory(self, "Select Output Folder", start)
        if chosen:
            self.output_edit.setText(chosen)

    def _resolved_output_dir(self):
        in_dir = self.input_edit.text().strip().strip('"')
        out_dir = self.output_edit.text().strip().strip('"')
        if out_dir:
            return out_dir
        if in_dir:
            return engine.resolve_output_dir(in_dir, "", self.cfg)
        return ""

    def _update_output_placeholder(self):
        in_dir = self.input_edit.text().strip().strip('"')
        explicit_out = self.output_edit.text().strip()
        if in_dir:
            default_out = engine.resolve_output_dir(in_dir, "", self.cfg)
            full_ph = f"Default: {default_out}"
            avail_w = max(160, self.output_edit.width() - 16)
            elided = QFontMetrics(self.output_edit.font()).elidedText(full_ph, Qt.ElideLeft, avail_w)
            self.output_edit.setPlaceholderText(elided)
            if not explicit_out:
                self.output_edit.setToolTip(default_out)
        else:
            self.output_edit.setPlaceholderText("Default: <Input Folder>\\Edited")
            if not explicit_out:
                self.output_edit.setToolTip("")

    def _add_replace_row(self, is_first=False):
        row_widget = QWidget()
        row_lay = QHBoxLayout(row_widget)
        row_lay.setContentsMargins(0, 0, 0, 0)
        row_lay.setSpacing(6)

        if is_first:
            action_btn = QPushButton("+")
            action_btn.setFixedSize(24, 24)
            action_btn.setToolTip("Add another Replace / With row")
            action_btn.clicked.connect(lambda: self._add_replace_row(is_first=False))
        else:
            action_btn = QPushButton("-")
            action_btn.setFixedSize(24, 24)
            action_btn.setToolTip("Remove this Replace / With row")
            action_btn.clicked.connect(lambda checked=False, rw=row_widget: self._remove_replace_row(rw))
        row_lay.addWidget(action_btn)

        row_lay.addWidget(QLabel("Replace This:"))
        find_edit = QLineEdit()
        find_edit.setFixedWidth(145)
        find_edit.setToolTip(
            "Exact text to find (case-sensitive). Tip: use * as a wildcard (e.g. _* strips from the first _ to the end)"
        )
        find_edit.textChanged.connect(self._update_name_preview)
        row_lay.addWidget(find_edit)

        row_lay.addSpacing(8)
        row_lay.addWidget(QLabel("With This:"))
        with_edit = QLineEdit()
        with_edit.setFixedWidth(145)
        with_edit.setToolTip("Replacement text (leave blank to delete matched text)")
        with_edit.textChanged.connect(self._update_name_preview)
        row_lay.addWidget(with_edit)
        row_lay.addStretch(1)

        self.replace_rows_layout.addWidget(row_widget)
        self.replace_rows.append((row_widget, find_edit, with_edit))
        self._update_name_preview()

    def _remove_replace_row(self, row_widget):
        self.replace_rows = [r for r in self.replace_rows if r[0] is not row_widget]
        self.replace_rows_layout.removeWidget(row_widget)
        row_widget.deleteLater()
        self._update_name_preview()

    def _on_input_changed(self):
        self._update_output_placeholder()
        self._refresh_sample_filename()

    def _refresh_sample_filename(self, *_args):
        in_dir = self.input_edit.text().strip().strip('"')
        out_dir = self._resolved_output_dir()
        sample = None
        if in_dir and os.path.isdir(in_dir):
            excl_norm = os.path.normcase(os.path.abspath(out_dir)) if out_dir else None
            if self.subfolders_chk.isChecked():
                for dirpath, dirnames, filenames in os.walk(in_dir):
                    dirnames[:] = sorted(
                        d for d in dirnames
                        if not excl_norm or os.path.normcase(os.path.abspath(os.path.join(dirpath, d))) != excl_norm
                    )
                    for name in sorted(filenames):
                        if name.lower().endswith(".pdf"):
                            sample = name
                            break
                    if sample:
                        break
            else:
                for name in sorted(os.listdir(in_dir)):
                    if name.lower().endswith(".pdf") and os.path.isfile(os.path.join(in_dir, name)):
                        sample = name
                        break
        self.sample_filename = sample
        self._update_name_preview()

    def _update_name_preview(self):
        if not hasattr(self, "preview_lbl"):
            return
        pre = self.prefix_edit.text()
        suf = self.suffix_edit.text()
        rules = [(f.text(), w.text()) for _, f, w in self.replace_rows if f.text()]
        src_name = self.sample_filename or "FileName.pdf"
        stem, _ = os.path.splitext(src_name)
        mod_stem = engine.apply_text_replacements(stem, rules)

        if not mod_stem.strip():
            self.preview_lbl.setStyleSheet("color: #f4c430;")
            self.preview_lbl.setText(f"Preview: {src_name}  →  [EMPTY FILENAME — WILL BE SKIPPED]")
            self.preview_lbl.setToolTip(f"{src_name} → [EMPTY FILENAME — WILL BE SKIPPED]")
        else:
            out_single = engine.build_output_filename(mod_stem, prefix=pre, suffix=suf)
            self.preview_lbl.setStyleSheet("color: #b8c0cc;")
            self.preview_lbl.setText(f"Preview: {src_name}  →  {out_single}")
            self.preview_lbl.setToolTip(f"{src_name} → {out_single}")

    def _open_input_folder(self):
        folder = self.input_edit.text().strip().strip('"')
        if folder and os.path.isdir(folder):
            open_in_file_manager(folder)
        else:
            QMessageBox.information(self, "Open Input Folder", "Please select a valid Input Folder first.")

    def _open_output_folder(self):
        folder = self._resolved_output_dir()
        if folder and os.path.isdir(folder):
            open_in_file_manager(folder)
        else:
            QMessageBox.information(
                self,
                "Open Output Folder",
                "Output Folder does not exist yet (it will be created when you run a batch).",
            )

    # --- Config & Batch Launch ---

    def _toggle_fb_mode_fields(self, *_args):
        fixed_active = self.fb_group.isChecked() and self.fb_fixed_radio.isChecked()
        self.fb_w_edit.setEnabled(fixed_active)
        self.fb_h_edit.setEnabled(fixed_active)
        self.fb_orient_chk.setEnabled(fixed_active)
        for btn in self.anchor_buttons.values():
            btn.setEnabled(fixed_active)

    def _toggle_marks_fields(self, checked):
        self.marks_offset_edit.setEnabled(checked)
        self.marks_length_edit.setEnabled(checked)
        self.marks_weight_edit.setEnabled(checked)

    def _collect_config(self):
        cfg = copy.deepcopy(self.cfg)
        try:
            cfg["output_prefix"] = self.prefix_edit.text()
            cfg["output_suffix"] = self.suffix_edit.text()
            cfg["include_subfolders"] = self.subfolders_chk.isChecked()
            cfg.pop("replace_find", None)
            cfg.pop("replace_with", None)
            cfg["replace_rules"] = [(f.text(), w.text()) for _, f, w in self.replace_rows if f.text()]
            cfg["bleed_inches"] = float(self.bleed_edit.text())
            cfg["remove_crop_marks"] = self.remove_crops_chk.isChecked()
            cfg["dieline_guardrail"] = self.dieline_chk.isChecked()
            cfg.pop("cropbox_matches_trim", None)
            cfg["trim_marks"] = {
                "enabled": self.add_marks_chk.isChecked(),
                "layer_name": self.cfg.get("trim_marks", {}).get("layer_name", "Marks"),
                "offset_inches": float(self.marks_offset_edit.text()),
                "length_inches": float(self.marks_length_edit.text()),
                "weight_pt": float(self.marks_weight_edit.text()),
            }

            checked_btn = self.anchor_group.checkedButton()
            anchor_key = checked_btn.property("anchor_key") if checked_btn else "center"
            cfg["fallback_cut"] = {
                "enabled": self.fb_group.isChecked(),
                "mode": "inset_bleed" if self.fb_inset_radio.isChecked() else "fixed_size",
                "width_inches": float(self.fb_w_edit.text() or 0.0),
                "height_inches": float(self.fb_h_edit.text() or 0.0),
                "auto_match_orientation": self.fb_orient_chk.isChecked(),
                "anchor": anchor_key,
            }

            cfg["cut_path"]["enabled"] = self.cut_group.isChecked()
            cfg["cut_path"]["layer_name"] = self.cut_layer_edit.text().strip() or "cut"
            cfg["cut_path"]["spot_name"] = self.cut_spot_edit.text().strip() or "cut"
            cfg["cut_path"]["stroke_pt"] = float(self.cut_stroke_edit.text())
            cfg["cut_path"]["cmyk"] = [float(ed.text()) for ed in self.cut_cmyk_edits]
            cfg["cut_path"]["overprint"] = self.cut_overprint_chk.isChecked()

            cfg["rich_black"]["enabled"] = self.rb_group.isChecked()
            cfg["rich_black"]["spot_name"] = self.rb_spot_edit.text().strip() or "Rich Black"
            cfg["rich_black"]["cmyk"] = [float(ed.text()) for ed in self.rb_cmyk_edits]
            cfg["rich_black"]["convert_k_tones"] = self.rb_tones_chk.isChecked()
        except ValueError as e:
            QMessageBox.critical(
                self,
                "Invalid Setting",
                f"Please check your numeric fields (Bleed, Width, Height, Stroke, CMYK).\n\nDetails: {e}",
            )
            return None
        return cfg

    def _save_defaults(self):
        cfg = self._collect_config()
        if cfg is None:
            return
        to_save = copy.deepcopy(cfg)
        to_save.pop("replace_rules", None)
        to_save.pop("replace_find", None)
        to_save.pop("replace_with", None)
        engine.save_config(to_save, CONFIG_PATH)
        self.cfg = to_save
        self.log_box.appendPlainText("Saved current settings as defaults to config.json.")

    def _start_run(self, dry_run=False):
        if self.worker and self.worker.isRunning():
            return

        in_dir = self.input_edit.text().strip().strip('"')
        if not in_dir or not os.path.isdir(in_dir):
            QMessageBox.warning(self, "No Input Folder", "Please select a valid Input Folder containing PDFs.")
            return

        cfg = self._collect_config()
        if cfg is None:
            return

        out_dir = self._resolved_output_dir()
        if (
            os.path.normcase(os.path.abspath(out_dir)) == os.path.normcase(os.path.abspath(in_dir))
            and not cfg["output_prefix"]
            and not cfg["output_suffix"]
        ):
            QMessageBox.warning(
                self,
                "Overwrite Protection",
                "Output Folder matches Input Folder while both Prefix and Suffix are blank.\n\n"
                "Please choose a different Output Folder or enter a Prefix/Suffix so originals are not overwritten.",
            )
            return

        self.log_box.clear()
        self.status_lbl.setText("Scanning PDFs...")
        QApplication.processEvents()

        scanned, _ = engine.scan_input_pdfs(
            [in_dir],
            include_subfolders=cfg["include_subfolders"],
            exclude_dir=out_dir,
        )
        if not scanned:
            self.status_lbl.setText("No PDF files found in Input Folder.")
            self.log_box.appendPlainText("No .pdf files found in the selected Input Folder.")
            return

        # Pre-flight dialog if any multi-page PDFs exist
        multipage = [item for item in scanned if item["pages"] > 1]
        multipage_modes = {}
        if multipage:
            dlg = MultiPageDialog(multipage, self)
            if dlg.exec() != QDialog.Accepted:
                self.status_lbl.setText("Batch cancelled.")
                return
            multipage_modes = dlg.get_modes()

        jobs, pre_skipped = engine.build_batch_jobs(scanned, out_dir, cfg, multipage_modes, dry_run=dry_run)
        if not jobs and not pre_skipped:
            self.status_lbl.setText("Nothing to process.")
            return

        self.run_btn.setEnabled(False)
        self.dry_btn.setEnabled(False)
        self.progress.setValue(0)
        self.status_lbl.setText("Starting batch...")

        self.worker = BatchWorker(jobs, pre_skipped, out_dir, cfg, dry_run)
        self.worker.progress_max.connect(self.progress.setMaximum)
        self.worker.progress_step.connect(self._on_progress_step)
        self.worker.log_line.connect(self.log_box.appendPlainText)
        self.worker.finished_summary.connect(self._on_finished)
        self.worker.start()

    def _on_progress_step(self, val):
        self.progress.setValue(val)
        self.status_lbl.setText(f"Processing {val} / {self.progress.maximum()}...")

    def _on_finished(self, summary):
        self.status_lbl.setText(summary)
        self.run_btn.setEnabled(True)
        self.dry_btn.setEnabled(True)


def main():
    initial_input = ""
    if len(sys.argv) > 1:
        arg = sys.argv[1].strip().strip('"')
        if os.path.isdir(arg):
            initial_input = arg
        elif os.path.isfile(arg):
            initial_input = os.path.dirname(arg)

    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    win = PrepressWindow(initial_input=initial_input)
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()

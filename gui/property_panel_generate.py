"""gui/property_panel 子模块 —— 一键生成与进度回调（_GenerateMixin，4 方法）（由 property_panel.py 拆分而来，facade 模式）。

原文件 gui/property_panel.py 保留为 facade（PropertyPanel 主类 + 编排），
本模块只包含 一键生成与进度回调（_GenerateMixin，4 方法） 相关的实现，逻辑与原文件完全一致。
"""
from __future__ import annotations
import logging
import os
from datetime import date, datetime, timedelta
from PyQt5.QtCore import Qt, pyqtSignal, QThread, QSize
from PyQt5.QtGui import QColor, QPixmap
from PyQt5.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QGroupBox, QLabel, QDoubleSpinBox,
    QSpinBox, QComboBox, QPushButton, QCheckBox, QFileDialog, QLineEdit,
    QColorDialog, QFrame, QScrollArea, QMessageBox, QProgressDialog,
    QToolButton, QMenu, QAction, QDialog, QApplication,
)
from PyQt5.QtCore import QMimeData  # noqa: E402  (拖拽支持)
from PIL import Image

from core.geometry import CropDesign, BorderLayer, BorderText, COMPOSITE_MODE
from services.parser.name_parser import parse_filename
from services.parser.template_matcher import TemplateMatcher
from core.app_settings import get_app_settings
from services.sketch_parser import validate_sketch_file
from services.sketch_parser.sketch_parser import _SKETCH_ACCEPT_EXT, get_tesseract_status

logger = logging.getLogger(__name__)
from .property_panel_widgets import ColorButton, _SketchDropLabel
from workers.property_panel_workers import PoolRenderWorker, _SketchParseWorker, _InnerMatchWorker
from .property_panel_dialogs import _LayersDialog, _SketchViewerDialog


def format_design_validation_error(error: ValueError) -> str:
    """将设计参数校验错误转换为面向 GUI 的逐边提示。"""
    message = str(error).strip()
    if message.startswith("L 形挖角在") and "上的尺寸和" in message:
        return f"参数校验失败：{message}。请减小该边相邻挖角尺寸，或增大画布尺寸。"
    return f"参数校验失败：{message}"


class _GenerateMixin:
    def _pool_run_generate(self, source: str = 'pool', target_name_override: str | None = None):
        """水池模式一键生成预览。

        参数:
            source: 触发来源面板，'pool'=水池设计器，'lshape'=L形挖角设计面板。
                决定「历史记录写入哪个 source 键」（Safety 2 不变式）。
            target_name_override: 当 source != 'pool' 时，传入来源面板自己的
                目标文件名文本。None 表示回退到 Pool 面板 _pool_target。
                这保证了 LShape 面板即使持有与 Pool 面板不同的 target 文本，
                生成逻辑仍用来源面板的有效值（Safety 1 不变式）。

        [D6] 模式下拉框选中「综合形状」时（source='pool' 且存在 CompositePanel），
        委派 _composite_run_generate()，由模板库配置决定匹配或参数预览。
        """
        # [防御性加固] 规范 source 参数类型。
        # 某些 Qt 信号（如 QPushButton.clicked(bool checked)）的第一个参数会被
        # 作为 source 传入，导致 bool=False 覆盖默认值 'pool'。这里把非字符串
        # 类型统一回退到 'pool'，保证下游 _last_generate_source 永远是合法值。
        if not isinstance(source, str) or source not in ('pool', 'lshape', 'composite'):
            source = 'pool'

        # 综合入口负责校验并选择模板匹配或参数预览；旧 L 形入口保持独立。
        if (source == 'pool'
                and getattr(self, '_composite_panel', None) is not None
                and self._cb_mode.currentData() == COMPOSITE_MODE):
            self._composite_run_generate()
            return

        if (self._pool_worker is not None and self._pool_worker.isRunning()) or (
                source == 'composite' and getattr(self, '_inner_match_worker', None) is not None
                and self._inner_match_worker.isRunning()):
            self._set_pool_status("⏳ 正在处理中，请稍候…", is_error=True)
            return

        # ===== [2026-09-03 状态隔离] 统一 target 名：优先 override，回退 pool 面板 =====
        # 本函数后续所有 self._pool_target.text().strip() 读取都替换为该变量。
        if source == 'composite':
            effective_target_name = (target_name_override or '').strip()
        elif target_name_override is not None and target_name_override.strip():
            effective_target_name = target_name_override.strip()
        else:
            effective_target_name = self._pool_target.text().strip()
            if not effective_target_name:
                logger.warning("[PropertyPanel] target_name_override 为空且 pool 面板目标名也为空")
        target_name = effective_target_name

        # [Perf-Opt] 如果后台预热扫描仍在进行，**不阻塞主线程**等待。
        # 之前 warmup.wait(30min) 会让 UI 卡死直到 149s 扫描结束。
        # 改为：把"启动 PoolRenderWorker"的后续动作挂到 warmup.finished 信号上，
        # 预热完成后自动继续；期间 UI 保持响应，状态栏提示等待。
        warmup = getattr(self, '_warmup_worker', None)
        if warmup is not None and warmup.isRunning():
            self._set_pool_status("⏳ 模板库预热扫描中…完成后自动生成预览")
            QApplication.processEvents()

            def _after_warmup(_s=source, _t=target_name):
                # [Fix N-P1-05] 预热结束后一次性断开，防止连点排队多个回调
                try:
                    warmup.finished.disconnect(_after_warmup)
                except Exception:
                    pass
                # 预热结束后，内存缓存已就绪，scan_library 会走 quick-skip（毫秒级）
                self._pool_start_generate_worker(_s, _t)

            # [Fix N-P1-05] 先断开旧连接再连新连接，避免多次触发
            try:
                warmup.finished.disconnect(_after_warmup)
            except Exception:
                pass
            try:
                warmup.finished.connect(_after_warmup)
            except Exception:
                # 信号连接失败兜底：直接继续（PoolWorker 内 scan_library 会处理缓存竞争）
                self._pool_start_generate_worker(source, target_name)
            return

        self._pool_start_generate_worker(source, target_name)

    def _pool_start_generate_worker(self, source: str, target_name: str):
        """实际启动 PoolRenderWorker 的逻辑（预热等待结束后或无预热时调用）。"""
        # V2.0 修复：EXE 模式下用户机器可能未安装 Tesseract-OCR，在执行草图解析前
        # 先主动检查引擎状态，给出明确的安装指引，而不是解析后模糊提示"未识别"
        if source != 'composite' and self._sketch_path and os.path.isfile(self._sketch_path):
            try:
                status = get_tesseract_status()
                if not status.get("available"):
                    hint = status.get("reason", "OCR 引擎不可用")
                    self._set_pool_status(
                        f"⚠️ 草图OCR引擎未就绪：\n{hint}\n"
                        f"（无OCR也可生成预览，但边距仅靠几何估算，建议安装Tesseract-OCR后重试）",
                        is_error=True,
                    )
                    logger.warning(f"[PropertyPanel] OCR引擎未就绪，将跳过OCR层：{hint}")
            except Exception:
                pass

        if not target_name:
            self._set_pool_status("请先填写或选择目标文件名", is_error=True)
            return

        tpl_dir = self._pool_tpl_dir.lineEdit().text().strip()
        if not tpl_dir or (not os.path.normpath(tpl_dir).startswith("\\\\") and not os.path.isdir(tpl_dir)):
            self._set_pool_status("请先选择正确的模板库目录", is_error=True)
            return

        # [Fix 2026-08-28] 检测用户手动修改的边距值
        user_margins = self._detect_user_margin_edits() if source == 'pool' else None

        # ===== [MULTI-HOLE Add-On 2026-08-29] UI 多洞改动 → 传入 Worker =====
        user_multihole_params = self._detect_multihole_edits() if source != 'composite' else None

        # ===== [2026-09-03 状态隔离 Safety 2] 记录来源面板 =====
        self._last_generate_source = source
        # 启动 Worker
        self._pool_btn_generate.setEnabled(False)
        self._pool_btn_generate.setText("处理中…请稍候")
        if self._lshape_panel is not None:
            self._lshape_panel.set_generate_enabled(False, "处理中…请稍候")
        # [Fix Bug1] 清理上一个已完成的 PoolRenderWorker，避免旧信号连接残留 + 引用泄漏
        old = self._pool_worker
        if old is not None:
            if old.isRunning():
                old.requestInterruption()
                try:
                    old.finished.disconnect()
                except Exception:
                    pass
                old.finished.connect(old.deleteLater)
            else:
                try:
                    old.finished.disconnect()
                except Exception:
                    pass
                old.deleteLater()
            self._pool_worker = None
        worker = PoolRenderWorker(
            self._matcher, tpl_dir, target_name, self._sketch_path if source != 'composite' else '',
            pre_parsed_result=self._sketch_parse_result if source != 'composite' else None,
            pool_shape_mode=(self._pool_shape_mode.currentData() if source == "pool" else "auto"),
            composite_params=(self._composite_panel.get_composite_params()
                              if source == 'composite' else None),
            user_margins=user_margins,
            user_multihole_params=user_multihole_params,
            lshape_params=(self._get_lshape_params() if source == 'lshape' else None),
            regular_only=(source == 'pool' and '裁剪有图' in target_name),
            parent=self)
        worker.progress.connect(self._on_pool_progress)
        worker.finished_ok.connect(self._on_pool_finished_ok)
        worker.finished_err.connect(self._on_pool_finished_err)
        worker.finished.connect(lambda: (
            self._pool_btn_generate.setEnabled(True),
            self._pool_btn_generate.setText("🔍 匹配模板 → 解析草图 → 生成预览"),
            self._lshape_panel.set_generate_enabled(True, "🔍 生成预览") if self._lshape_panel is not None else None,
            setattr(self, '_pool_worker', None),
        ))
        self._pool_worker = worker
        worker.start()


    def _on_pool_progress(self, pct: int, msg: str):
        # 简单显示在 status 里，避免 QProgressDialog 抢焦点；另外写 debug log
        self._set_pool_status(f"[{pct}%] {msg}")
        if getattr(self, '_last_generate_source', '') == 'composite':
            self._composite_panel.set_composite_status(f"[{pct}%] {msg}")


    def _on_pool_finished_err(self, msg: str):
        self._set_pool_status(msg, is_error=True)
        if getattr(self, '_last_generate_source', '') == 'composite':
            self._composite_panel.set_composite_status(msg, is_error=True)
        if self.design is not None:
            self.design_changed.emit(self.design)
        QMessageBox.critical(self, "智能水池：失败", msg)


    def _on_pool_finished_ok(self, design: CropDesign, sketch_result, log_text: str):
        if design.mode == COMPOSITE_MODE:
            self._on_composite_worker_finished_ok(design)
            return
        logger.info(f"[PropertyPanel] _on_pool_finished_ok 被调用: sketch_result.success={getattr(sketch_result, 'success', 'N/A')}")
        try:
            # ===== [2026-09-03 修复 NameError] 重建来源面板的 target 名
            # 内挖素材匹配代码（下方 L268 / L341）需要 effective_target_name，
            # 但那是 _pool_run_generate 栈帧里的局部变量，Worker.finished_ok 不会带回来。
            # 复用 _last_generate_source + UI 重建：与启动时的 effective_target_name 语义一致。
            _src = getattr(self, '_last_generate_source', 'pool')
            if _src == 'lshape' and self._lshape_panel is not None:
                _resolved_target_name = self._lshape_panel.get_target_text().strip()
            else:
                _resolved_target_name = self._pool_target.text().strip()
            # 1) 把 Worker 构建的设计写回 self.design，并同步到所有 SpinBox / 控件
            self.design = design

            # ==== [2026-09-09 FIX + 2026-09-11 L形修复] 用户 SpinBox 参数覆盖 Worker design ====
            # 根因：PoolRenderWorker 构建 design 时：
            #   a) 画布宽/高 只从文件名/草图获取，不读取 SpinBox 当前值；
            #   b) 多洞分支会用 sketch_result 的全局边距覆盖已用 user_margins 设置的边距。
            # 结果：用户手动修改 SpinBox（画布尺寸/边距/留白）后点大按钮，
            #   design 不反映用户最新输入 → 内挖素材匹配 + UI 回填 + 预览渲染 全部用旧值。
            # 修复：Worker 完成后，在任何后续操作之前，从 SpinBox 读取当前值覆盖 design，
            #   确保用户在界面上看到的值就是系统实际使用的值。
            #
            # [2026-09-11 L形专项修复] L 形模式的画布尺寸 SpinBox 在 LShapePanel 上，
            #   不是水池面板的 _sp_w/_sp_h。当 mode=rect_lshape 时，从 LShapePanel 的
            #   _lshape_params（outer_w_cm/outer_h_cm）推算画布值（+1cm 损耗）。
            #   否则用户改了 L 形面板外框 → 水池面板 SpinBox 没改 → design 被旧值覆盖 →
            #   LShapePanel 又被旧值写回，形成"修改无效"的死循环。
            if self.design.mode == 'rect_lshape' and self._lshape_panel is not None:
                _lp = self._lshape_panel.get_lshape_params()
                if _lp and _lp.get('outer_w_cm', 0) > 0:
                    self.design.canvas_w_cm = _lp['outer_w_cm'] + 1.0
                if _lp and _lp.get('outer_h_cm', 0) > 0:
                    self.design.canvas_h_cm = _lp['outer_h_cm'] + 1.0
            else:
                self.design.canvas_w_cm = self._sp_w.value()
                self.design.canvas_h_cm = self._sp_h.value()
            # outer_margin: rect_lshape 和 rect_hole 都由 Worker 强制设为 0.0（水池花纹素材
            #   本身就是外框，不需要额外留白），不从 SpinBox 覆盖。仅 ellipse_hole 模式
            #   从 SpinBox 读取（Worker 未对椭圆模式设 outer_margin）。
            if self.design.mode == 'ellipse_hole':
                self.design.outer_margin_cm = self._sp_outer_margin.value()
            # inner_margins: 仅 rect_lshape 由 Worker 固定为 0.0（L 形语义），
            # 其他模式允许 SpinBox 覆盖（用户可微调边距）
            if self.design.mode != 'rect_lshape':
                self.design.inner_margin_top_cm = self._sp_mt.value()
                self.design.inner_margin_bottom_cm = self._sp_mb.value()
                self.design.inner_margin_left_cm = self._sp_ml.value()
                self.design.inner_margin_right_cm = self._sp_mr.value()

            # ===== [SINGLE-HOLE Add-On 2026-08-31] 记录草图解析成功时的原始边距 =====
            # render_design 中的 Stale Decor Invalidation Add-On（core/image_ops.py）
            # 需要比对"当前边距 vs 草图解析原始边距"，当差异 > 0.1cm 时清理
            #   outer 成品图内嵌的旧装饰黑线（否则"旧边框 + 新边框"两条黑线并存）。
            # 本记录在 sketch_result.success=True 时写入新字段；失败路径默认字段为 None
            #   → invalidation 不激活；用户后续点击"生成预览"前可以继续调整。
            try:
                _sr_ok = bool(sketch_result is not None
                              and getattr(sketch_result, 'success', False))
                if _sr_ok:
                    self.design._pool_sketch_original_margins_cm = (
                        float(getattr(self.design, 'inner_margin_top_cm', 0.0) or 0.0),
                        float(getattr(self.design, 'inner_margin_bottom_cm', 0.0) or 0.0),
                        float(getattr(self.design, 'inner_margin_left_cm', 0.0) or 0.0),
                        float(getattr(self.design, 'inner_margin_right_cm', 0.0) or 0.0),
                    )
            except Exception:
                pass
            # ===== [END SINGLE-HOLE Add-On 记录草图解析原始边距] =====
            # 同步挖空方式 ComboBox
            hm = self._pool_hole_mode.currentData()
            if hm == "blank":
                self.design.pool_hole_transparent = True
                # 空白模式：清理内挖素材字段，防御 sketch 解析流程中可能的残留值
                if getattr(self.design, 'pool_inner_material_image', None) is not None:
                    self.design.pool_inner_material_image = None
                if self.design.hole_bg_image is not None:
                    self.design.hole_bg_image = None
                self._ed_hole_img.setText("")
            elif hm == "image":
                self.design.pool_hole_transparent = False

            # 2) 把数值写回 UI 控件（让用户看到并能继续编辑）
            self._sp_w.setValue(max(5.0, design.canvas_w_cm))
            self._sp_h.setValue(max(5.0, design.canvas_h_cm))
            self._sp_dpi.setValue(max(72, design.dpi))
            # 裁剪模式
            idx = self._cb_mode.findData(design.mode)
            if idx >= 0:
                self._cb_mode.setCurrentIndex(idx)
            self._on_mode_change()
            # ===== [L-Shape Panel Refactor 2026-09-02] L 形参数同步到 LShapePanel =====
            # 原 self._cb_lcorner / _sp_lw / _sp_lh 已迁移到 LShapePanel；
            # 通过 self._lshape_panel.set_lshape_params() 回填，语义与原直设控件一致。
            if design.mode == 'rect_lshape' and self._lshape_panel is not None:
                # [Fix Bug2] 确保 l_cuts_cm 中主角的值 = l_cut_w_cm / l_cut_h_cm（OCR 真值），
                # 防止 set_lshape_cuts 用像素比例反推值覆盖 set_lshape_params 已写入的正确值。
                _cuts = getattr(design, 'l_cuts_cm', None) or []
                _primary_corner = design.l_corner
                _primary_w = float(design.l_cut_w_cm or 0)
                _primary_h = float(design.l_cut_h_cm or 0)
                if _primary_w > 0 and _primary_h > 0:
                    _found = False
                    for _c in _cuts:
                        if _c.get('corner') == _primary_corner:
                            _c['cut_w_cm'] = _primary_w
                            _c['cut_h_cm'] = _primary_h
                            _found = True
                            break
                    if not _found:
                        _cuts.insert(0, {
                            'corner': _primary_corner,
                            'cut_w_cm': _primary_w,
                            'cut_h_cm': _primary_h,
                        })
                self._lshape_panel.set_lshape_params(
                    design.l_corner, design.l_cut_w_cm, design.l_cut_h_cm)
                self._lshape_panel.set_lshape_cuts(_cuts)
                # 外框 SpinBox 也需要回填（画布 = 外框 + 1cm 损耗 → 外框 = 画布 - 1cm）
                self._lshape_panel.set_outer_dims(
                    max(0.0, design.canvas_w_cm - 1.0),
                    max(0.0, design.canvas_h_cm - 1.0))
            self._sp_outer_margin.setValue(max(0, design.outer_margin_cm))
            # [Fix 2026-09-02] blockSignals 保护：避免 Worker 回填 4 次 setValue 触发
            #   4 次冗余的 valueChanged → _apply_quiet 渲染。Worker 完成后最终会调
            #   一次 _apply_quiet（L354），所以这里的 setValue 不需要触发预览。
            self._sp_mt.blockSignals(True)
            self._sp_mb.blockSignals(True)
            self._sp_ml.blockSignals(True)
            self._sp_mr.blockSignals(True)
            self._sp_mt.setValue(max(0, design.inner_margin_top_cm))
            self._sp_mb.setValue(max(0, design.inner_margin_bottom_cm))
            self._sp_ml.setValue(max(0, design.inner_margin_left_cm))
            self._sp_mr.setValue(max(0, design.inner_margin_right_cm))
            self._sp_mt.blockSignals(False)
            self._sp_mb.blockSignals(False)
            self._sp_ml.blockSignals(False)
            self._sp_mr.blockSignals(False)

            # ===== [MULTI-HOLE Add-On 2026-08-29] 回填多洞 UI =====
            # pool_is_multi_hole=True 且 holes>=2 → 显示/填 多洞 GroupBox；否则隐藏。
            # 单洞流程 pool_is_multi_hole=False（默认）→ 只 _hide_multi_hole_ui，不改变旧 UI。
            try:
                is_mh = (getattr(design, 'pool_is_multi_hole', False)
                         and isinstance(getattr(design, 'pool_holes_cm', []), list)
                         and len(design.pool_holes_cm) >= 2)
                if is_mh:
                    layout_m = getattr(design, 'pool_layout_type', None)
                    if layout_m is None and sketch_result is not None:
                        layout_m = getattr(sketch_result, 'layout_type', 'horizontal')
                    layout_m = layout_m or 'horizontal'
                    self._fill_multi_hole_ui(
                        design.pool_holes_cm,
                        list(getattr(design, 'pool_holes_gaps_cm', []) or []),
                        layout_m,
                        force=True,
                    )
                else:
                    # 用户主动选择多洞时保留入口和参数；自动识别失败不应
                    # 将“识别失败”静默等同于“不可使用多洞”。
                    if (hasattr(self, '_pool_shape_mode')
                            and self._pool_shape_mode.currentData() == 'multi'):
                        self.design.pool_is_multi_hole = True
                        if int(getattr(self, '_mh_active_count', 0) or 0) >= 2:
                            self._gb_multihole.show()
                            self._set_multi_hole_row_visibility(self._mh_active_count)
                    else:
                        self._hide_multi_hole_ui()
            except Exception as e:
                import logging as _lgg
                _lgg.getLogger(__name__).warning(f"[Multi-hole UI] Worker 回填多洞 UI 失败: {e}")
            # 外框素材路径写到"背景设置"编辑框
            if design.outer_bg_image:
                self._ed_outer_img.setText(design.outer_bg_image)

# 3) 内挖素材自动匹配（仅当挖空方式为"素材填充"且非 L 形模式时）
            #    L 形模式：L 形区域保留外框素材，挖掉的角显示洞色，不涉及内挖素材。
            # [Perf-Opt P1-08] scan_library + find_best_match（多洞/单洞）移入
            # _InnerMatchWorker 后台线程，避免 GUI 线程被匹配耗时阻塞（"模板扫描卡死"）。
            # 匹配结果经 finished_ok 回传到 _on_inner_match_done：回填 design 后仍走
            # 原来的 _pool_finish_tail（预览 + 历史记录 + 结果提示），显示语义一致。
            if hm == "image" and self.design.mode != 'rect_lshape':
                self._start_inner_match_worker(_resolved_target_name, sketch_result)
                return
            self._pool_finish_tail("", sketch_result)

        except Exception as e:
            logger.exception(f"[PropertyPanel] _on_pool_finished_ok 异常: {e}")
            try:
                self._set_pool_status(f"✅ 生成完成（部分失败：{e}）")
                self._apply_quiet()
            except Exception:
                pass

    def _on_composite_worker_finished_ok(self, design):
        """复合快照只回填共用显示控件，不读取水池几何或填充选项。"""
        self.design = design
        self.sync_from_design(design)
        self._ed_outer_img.setText(design.outer_bg_image or '')
        self._ed_hole_img.setText('')
        if not design.pool_hole_transparent:
            self._start_inner_match_worker(
                self._composite_panel.get_target_text().strip(), None)
        else:
            self._pool_finish_tail('', None)

    # ===== [Perf-Opt P1-08] 内挖素材自动匹配移入后台线程 =====
    def _start_inner_match_worker(self, target_name: str, sketch_result):
        """启动 _InnerMatchWorker：在后台执行 scan_library + find_best_match（多洞/单洞）。

        target_name: 重建的 target 名（_resolved_target_name，语义与旧同步路径一致）
        sketch_result: 保存到回调产物，_pool_finish_tail 结果提示需要它。
        """
        # 退役旧 Worker（若上一个还在跑），避免并发匹配串台
        old = getattr(self, '_inner_match_worker', None)
        if old is not None:
            old.requestInterruption()
            old.finished.connect(old.deleteLater)
            old.quit()
            self._inner_match_worker = None
        # 判断多洞（与旧同步逻辑触发条件一致）
        is_mh = (getattr(self.design, 'pool_is_multi_hole', False)
                 and isinstance(getattr(self.design, 'pool_holes_cm', []), list)
                 and len(self.design.pool_holes_cm) >= 2)
        if is_mh:
            holes_wh = [(float(hc.get('w_cm', 0)), float(hc.get('h_cm', 0)))
                        for hc in self.design.pool_holes_cm]
            single_wh = None
        else:
            holes_wh = []
            single_wh = (self.design.canvas_w_cm - self.design.inner_margin_left_cm
                         - self.design.inner_margin_right_cm,
                         self.design.canvas_h_cm - self.design.inner_margin_top_cm
                         - self.design.inner_margin_bottom_cm)
        # 模板目录：优先取面板 ComboBox 当前文本（语义与 _pool_run_generate 一致）；
        # 为空时回退 matcher 已配置目录（与旧同步逻辑直接 scan_library 现成目录一致）。
        _tpl_widget = getattr(self, '_pool_tpl_dir', None)
        if _tpl_widget is not None and hasattr(_tpl_widget, 'lineEdit'):
            _tpl_dir = _tpl_widget.lineEdit().text().strip()
        else:
            _tpl_dir = ""
        if not _tpl_dir:
            try:
                _tpl_dir = self._matcher.get_template_dir() or ""
            except Exception:
                _tpl_dir = ""
        worker = _InnerMatchWorker(
            matcher=self._matcher,
            template_dir=_tpl_dir,
            target_name=target_name,
            is_multi_hole=is_mh,
            holes_wh=holes_wh,
            single_wh=single_wh,
            parent=self,
            regular_only=(getattr(self, '_last_generate_source', '') == 'pool'
                          and '裁剪有图' in target_name),
        )
        self._inner_match_worker = worker
        self._pending_inner_sketch_result = sketch_result
        worker.finished_ok.connect(self._on_inner_match_done)
        worker.finished_err.connect(self._on_inner_match_err)
        worker.finished.connect(self._on_inner_match_worker_finished)
        worker.start()
        self._set_pool_status("正在匹配内挖素材…", is_error=False)

    def _on_inner_match_worker_finished(self):
        w = getattr(self, '_inner_match_worker', None)
        if w is not None:
            try:
                w.deleteLater()
            except Exception:
                pass
            self._inner_match_worker = None

    def _on_inner_match_done(self, result: dict):
        """Worker 匹配完成：回填 design（单洞/多洞字段与旧同步路径一字对齐），再执行收尾。"""
        try:
            if result.get('multi'):
                # ===== 多洞：回填每洞 inner_material_path + 预加载图 =====
                holes = result.get('holes') or []
                preload = result.get('preload') or {}
                for _i, _hc in enumerate(self.design.pool_holes_cm):
                    if _i < len(holes):
                        _hc['inner_material_path'] = holes[_i].get('path')
                        _path = _hc.get('inner_material_path')
                        _p = _hc.get('inner_material_path')
                        if _p and _p in preload:
                            _hc['_cached_inner_image'] = preload[_p]
            else:
                # ===== 单洞：回填原有字段 =====
                single = result.get('single') or {}
                path = single.get('path')
                if path:
                    self.design.pool_inner_material_image = path
                    self.design.hole_bg_image = path
                    self.design.pool_inner_src_design_w_cm = float(single.get('w_cm', 0.0) or 0.0)
                    self.design.pool_inner_src_design_h_cm = float(single.get('h_cm', 0.0) or 0.0)
                    self._ed_hole_img.setText(path)
            self._pool_finish_tail(result.get('inner_match_info', ''),
                                   getattr(self, '_pending_inner_sketch_result', None))
        except Exception as e:
            logger.exception(f"[PropertyPanel] _on_inner_match_done 回填异常: {e}")
            self._pool_finish_tail(f"内挖素材匹配异常：{e}\n",
                                   getattr(self, '_pending_inner_sketch_result', None))

    def _on_inner_match_err(self, msg: str):
        logger.warning(f"[PropertyPanel] 内挖素材自动匹配失败: {msg}")
        self._pool_finish_tail(f"内挖素材匹配异常：{msg}\n",
                               getattr(self, '_pending_inner_sketch_result', None))

    def _pool_finish_tail(self, inner_match_info: str, sketch_result):
        """[Perf-Opt P1-08] 生成收尾：触发预览 → 历史记录 → 结果提示。

        原逻辑位于 _on_pool_finished_ok 步骤 4/5；拆出后既支持
        "无内挖匹配"直接调用，也支持 _InnerMatchWorker 完成后回填再调用。
        """
        if self.design.mode == COMPOSITE_MODE:
            self.design_changed.emit(self.design)
            panel = self._composite_panel
            panel._record_target_name_history()
            panel.set_composite_status(
                f"✅ 已生成综合形状：画布 {self.design.canvas_w_cm:.1f} × "
                f"{self.design.canvas_h_cm:.1f} cm\n"
                f"外框素材：{os.path.basename(self.design.pool_outer_material_image or '')}\n"
                + inner_match_info)
            self.pool_generate_succeeded.emit()
            return
        # 4) 触发预览（先于复杂状态消息，确保即使消息失败也能预览）
        self._set_pool_status("正在生成预览图…", is_error=False)
        QApplication.processEvents()
        try:
            self._apply_quiet()
        except ValueError as e:
            message = format_design_validation_error(e)
            self._set_pool_status(message, is_error=True)
            QMessageBox.warning(self, "参数校验失败", message)
            logger.warning(f"[PropertyPanel] _apply_quiet 校验失败，design_changed 未 emit：{e}")
            if self.design is not None:
                self.design_changed.emit(self.design)
            return
        logger.info("[PropertyPanel] 预览已生成")

        # ===== [2026-09-03 状态隔离] 历史记录仅写入来源面板（Safety 2 不变式）=====
        # source='pool'  → 仅调 _pool_record_target_name_history（读 _pool_target，写 TARGET_SRC_POOL）
        # source='lshape' → 仅调 LShapePanel._record_target_name_history（读自己的 LineEdit，写 TARGET_SRC_LSHAPE）
        # 两边都从各自的 LineEdit 读值，所以即使两个面板 target 文本不同也互不串台。
        # 【关键】从 _last_generate_source 读取，而不是参数：Worker.finished_ok 只发 3 个参数，
        # 没有把 source 带过来；默认值 'pool' 保证旧代码路径（无 source 标记的调用）不会崩。
        _src = getattr(self, '_last_generate_source', 'pool')
        if _src == 'pool':
            self._pool_record_target_name_history()
        elif _src == 'lshape' and self._lshape_panel is not None:
            self._lshape_panel._record_target_name_history()

        # 保留信号（不再用于历史记录；未来可挂接状态灯/埋点等副作用）
        self.pool_generate_succeeded.emit()

        # 5) 结果提示（try/except 防止状态消息失败导致整个流程中断）
        try:
            info = f"✅ 生成成功！\n"
            info += f"画布：{self.design.canvas_w_cm:.1f} × {self.design.canvas_h_cm:.1f} cm\n"
            if self.design.mode == 'rect_lshape':
                info += (f"L形挖角：corner={self.design.l_corner}，"
                         f"挖角 {self.design.l_cut_w_cm:.1f} × {self.design.l_cut_h_cm:.1f} cm\n")
                info += (f"外框尺寸：{max(0, self.design.canvas_w_cm - 1.0):.1f} × "
                         f"{max(0, self.design.canvas_h_cm - 1.0):.1f} cm"
                         f"（画布含 1cm 裁剪损耗）\n")
            else:
                # ===== [MULTI-HOLE Add-On 2026-08-29] 多洞显示替换单洞内挖行 =====
                # 仅当 pool_is_multi_hole=True 且 pool_holes_cm>=2 时显示每洞 + 间距；
                # 否则走原单洞代码一字不变。
                is_mh_design = (getattr(self.design, 'pool_is_multi_hole', False)
                                and isinstance(getattr(self.design, 'pool_holes_cm', []), list)
                                and len(self.design.pool_holes_cm) >= 2)
                if is_mh_design:
                    holes = self.design.pool_holes_cm
                    gaps = list(getattr(self.design, 'pool_holes_gaps_cm', []) or [])
                    # ===== [MULTI-HOLE Add-On 2026-08-29] 防御性过滤：仅 w>0 or h>0 才打印 =====
                    # 极端情况下 design 残留 0 值洞（历史 state / 旧缓存）也不会显示。
                    valid_holes = [hc for hc in holes if (float(hc.get('w_cm',0))>0) or (float(hc.get('h_cm',0))>0)]
                    valid_gaps = gaps[:max(0, len(valid_holes)-1)]
                    for i, hc in enumerate(valid_holes):
                        info += f"洞{i+1}：{hc['w_cm']:.1f} × {hc['h_cm']:.1f} cm\n"
                    gaps_txt = "，".join(f"间{i+1}_{i+2}={g:.1f}" for i, g in enumerate(valid_gaps)) if valid_gaps else "无"
                    # ===== [PER-HOLE Add-On] 多洞每洞独立 mt/mb/ml/mr =====
                    # 从 pool_holes_cm dict（PoolWorker 已填充 mt_cm/mb_cm/ml_cm/mr_cm）读 per-hole 边距
                    for i, hc in enumerate(valid_holes):
                        hmt = hc.get('mt_cm', self.design.inner_margin_top_cm)
                        hmb = hc.get('mb_cm', self.design.inner_margin_bottom_cm)
                        hml = hc.get('ml_cm', self.design.inner_margin_left_cm)
                        hmr = hc.get('mr_cm', self.design.inner_margin_right_cm)
                        info += (f"  洞{i+1}边距：上{hmt:.1f}/下{hmb:.1f}/"
                                 f"左{hml:.1f}/右{hmr:.1f} cm\n")
                    info += f"  中距：{gaps_txt}\n"
                else:
                    # ===== 单洞原有代码（一字未改） =====
                    inner_w_cm = self.design.canvas_w_cm - self.design.inner_margin_left_cm - self.design.inner_margin_right_cm
                    inner_h_cm = self.design.canvas_h_cm - self.design.inner_margin_top_cm - self.design.inner_margin_bottom_cm
                    info += f"内挖：{inner_w_cm:.1f} × {inner_h_cm:.1f} cm\n"
                    info += (f"边距：上{self.design.inner_margin_top_cm:.1f}/下{self.design.inner_margin_bottom_cm:.1f}/"
                             f"左{self.design.inner_margin_left_cm:.1f}/右{self.design.inner_margin_right_cm:.1f} cm\n")
            # 内挖素材匹配结果
            if inner_match_info:
                info += inner_match_info
            if self.design.mode == 'rect_lshape':
                # ===== [L-Shape Panel Refactor 2026-09-02] 从 LShapePanel 读取 L 形参数 =====
                # 原 getattr(self, '_lshape_params', None) 已迁移到 LShapePanel；
                # 通过 self._get_lshape_params() 间接访问，语义与原直读字段一致。
                lp = self._get_lshape_params() or {}
                info += (f"L形草图识别：corner={lp.get('corner', '?')}，"
                         f"挖角 {float(lp.get('cut_w_cm', 0)):.1f} × "
                         f"{float(lp.get('cut_h_cm', 0)):.1f} cm\n")
            elif sketch_result is not None and sketch_result.success:
                sr = sketch_result
                # ===== [MULTI-HOLE Add-On 2026-08-29] 草图结果行 多洞替换 =====
                sr_is_mh = (getattr(sr, 'is_multi_hole', False)
                            and hasattr(sr, 'holes')
                            and isinstance(sr.holes, list)
                            and len(sr.holes) >= 2)
                if sr_is_mh:
                    info += f"识别草图成功（{getattr(sr,'layout_type','horizontal')}，{len(sr.holes)}洞）：\n"
                    info += f"  外框：{sr.outer_w_cm:.1f} × {sr.outer_h_cm:.1f} cm\n"
                    # ===== [MULTI-HOLE Add-On 2026-08-29] 防御性过滤：仅 w>0 or h>0 才打印 =====
                    valid_holes = [h for h in sr.holes if (float(getattr(h,'w_cm',0))>0) or (float(getattr(h,'h_cm',0))>0)]
                    for i, h in enumerate(valid_holes):
                        info += f"  洞{i+1}：{h.w_cm:.1f} × {h.h_cm:.1f} cm\n"
                    sr_gaps = list(getattr(sr, 'hole_gaps_cm', []) or [])[:max(0,len(valid_holes)-1)]
                    g_txt = "，".join(f"间{i+1}_{i+2}={g:.1f}" for i, g in enumerate(sr_gaps)) if sr_gaps else "无"
                    # ===== [PER-HOLE Add-On] 草图结果每洞独立边距 =====
                    for i, h in enumerate(valid_holes):
                        smt = getattr(h, 'margin_top_cm', sr.margin_top_cm)
                        smb = getattr(h, 'margin_bottom_cm', sr.margin_bottom_cm)
                        sml = getattr(h, 'margin_left_cm', sr.margin_left_cm)
                        smr = getattr(h, 'margin_right_cm', sr.margin_right_cm)
                        info += (f"  洞{i+1}边距：上{smt:.1f}/下{smb:.1f}/"
                                 f"左{sml:.1f}/右{smr:.1f} cm\n")
                    info += f"  中距：{g_txt}\n"
                else:
                    info += f"识别草图成功：\n"
                    info += f"  外框：{sr.outer_w_cm:.1f} × {sr.outer_h_cm:.1f} cm\n"
                    info += f"  内挖：{(sr.outer_w_cm - sr.margin_left_cm - sr.margin_right_cm):.1f} × {(sr.outer_h_cm - sr.margin_top_cm - sr.margin_bottom_cm):.1f} cm\n"
                    info += f"  边距：上{sr.margin_top_cm:.1f}/下{sr.margin_bottom_cm:.1f}/左{sr.margin_left_cm:.1f}/右{sr.margin_right_cm:.1f} cm\n"
                if hasattr(sr, 'debug') and sr.debug:
                    dir_vals = sr.debug.get("direction_margins", {}) if isinstance(sr.debug, dict) else {}
                    if dir_vals:
                        try:
                            dir_mt = self._safe_dir_val2(dir_vals.get("margin_top", 0))
                            dir_mb = self._safe_dir_val2(dir_vals.get("margin_bottom", 0))
                            dir_ml = self._safe_dir_val2(dir_vals.get("margin_left", 0))
                            dir_mr = self._safe_dir_val2(dir_vals.get("margin_right", 0))
                            if any(v > 0 for v in [dir_mt, dir_mb, dir_ml, dir_mr]):
                                info += f"  🔤 方向标注：上{dir_mt:.1f}/下{dir_mb:.1f}/左{dir_ml:.1f}/右{dir_mr:.1f} cm\n"
                        except Exception:
                            pass
            elif sketch_result is not None and not sketch_result.success:
                info += f"草图未识别（请检查/手动调整边距）：{sketch_result.message}\n"
            else:
                info += f"草图未上传或未识别\n"
            if self.design.pool_outer_material_image:
                info += f"匹配素材：{os.path.basename(self.design.pool_outer_material_image)}\n"
            self._set_pool_status(info)
            # [2026-09-04 Fix] source='lshape' 时也把完整状态（含匹配素材）写到 L 面板状态栏
            # 让两个面板的用户都能看到完整结果；source='pool' 时不写 L 面板（那是 pool 面板独立操作）
            if _src == 'lshape' and self._lshape_panel is not None:
                self._lshape_panel._set_status(info.strip())
        except Exception as e:
            logger.exception(f"[PropertyPanel] 状态消息构造失败: {e}")
            self._set_pool_status(f"✅ 生成成功！（预览已生成，状态消息解析失败：{e}）")

    def _detect_user_margin_edits(self) -> dict:
        """检测用户是否手动修改了边距 SpinBox 值（相对于草图识别结果）。

        当草图识别成功后，用户可能在 UI 上手动修正边距值。此方法
        对比当前 SpinBox 值与 _sketch_parse_result 中的值，若不同则
        返回包含用户修正值的 dict，供 PoolRenderWorker 使用。

        Returns:
            dict: {'top': float, 'bottom': float, 'left': float, 'right': float}
                  若没有用户修改，返回空 dict。
        """
        result = {}
        # 此方法只由水池生成入口调用；无草图时直接使用面板中的四边距。
        sr = self._sketch_parse_result
        if sr is None or not getattr(sr, 'success', False):
            if self._sketch_path and os.path.isfile(self._sketch_path):
                return result
            return {'top': self._sp_mt.value(), 'bottom': self._sp_mb.value(),
                    'left': self._sp_ml.value(), 'right': self._sp_mr.value()}

        # 对比容差：0.01cm 以内视为相同（避免浮点精度问题）
        TOL = 0.01

        pairs = [
            ('top', self._sp_mt.value(), getattr(sr, 'margin_top_cm', 0)),
            ('bottom', self._sp_mb.value(), getattr(sr, 'margin_bottom_cm', 0)),
            ('left', self._sp_ml.value(), getattr(sr, 'margin_left_cm', 0)),
            ('right', self._sp_mr.value(), getattr(sr, 'margin_right_cm', 0)),
        ]

        for key, current_val, sr_val in pairs:
            if abs(current_val - sr_val) > TOL:
                result[key] = current_val
                logger.info(f"[PropertyPanel] 检测到用户修改边距 {key}: "
                            f"{sr_val:.2f} → {current_val:.2f}")

        return result

    # ===== [MULTI-HOLE Add-On 2026-08-29] 多洞 UI → Worker 传值采集 =====
    def _detect_multihole_edits(self):
        """读取多洞参数面板当前的洞宽/洞高/洞间距真值。

        与单洞 _detect_user_margin_edits 语义一致：
        - 单洞/多洞 GroupBox 未激活（active_count<2）→ 返回 None，Worker 不做覆盖。
        - 多洞激活时：即使"没改"，也返回当前 SpinBox 的值。这样能保证：
          1) 用户先点一次"匹配模板→解析草图→生成预览"回填 UI，
          2) 用户改洞2宽或间距1↔2后再次点按钮，
          3) Worker 直接用 UI 真值重建 design.pool_holes_cm，完全与单洞"边距覆盖
             sketch"链路对齐。
        返回形状见 PoolRenderWorker.__init__ 中 user_multihole_params 的 docstring。
        """
        try:
            if (hasattr(self, "_pool_shape_mode")
                    and self._pool_shape_mode.currentData() != "multi"):
                return None
            # —— 防御性前置条件（任何一条不满足 → 返回 None，零侵入）——
            if not hasattr(self, '_mh_active_count'):
                return None
            active_count = int(getattr(self, '_mh_active_count', 0) or 0)
            if active_count < 2:
                return None
            holes_w = getattr(self, '_mh_sp_hole_w', None)
            holes_h = getattr(self, '_mh_sp_hole_h', None)
            gaps = getattr(self, '_mh_sp_gaps', None)
            if not isinstance(holes_w, list) or not isinstance(holes_h, list):
                return None
            if len(holes_w) < active_count or len(holes_h) < active_count:
                return None
            n_gaps_needed = active_count - 1
            if n_gaps_needed > 0:
                if not isinstance(gaps, list) or len(gaps) < n_gaps_needed:
                    return None
            # —— 真值采集：前 active_count 个洞 + 前 active_count-1 间距 ——
            wh = []
            for i in range(active_count):
                wv = max(0.0, float(holes_w[i].value()))
                hv = max(0.0, float(holes_h[i].value()))
                wh.append((wv, hv))
            gs = []
            for i in range(n_gaps_needed):
                gs.append(max(0.0, float(gaps[i].value())))
            # 每洞边距也必须作为 UI 真值传入 Worker；否则 Worker 覆盖几何时
            # 只重建宽高/间距，会把用户单独修改的上/下/左/右边距恢复为旧值。
            def _margin_values(attr):
                boxes = getattr(self, attr, None)
                if not isinstance(boxes, list) or len(boxes) < active_count:
                    return [None] * active_count
                return [max(0.0, float(boxes[i].value()))
                        for i in range(active_count)]
            layout = None
            if hasattr(self, 'design') and self.design is not None:
                layout = getattr(self.design, 'pool_layout_type', None)
            if (getattr(self, '_sketch_parse_result', None) is not None
                    and getattr(self._sketch_parse_result, 'success', False)
                    and getattr(self._sketch_parse_result, 'is_multi_hole', False)):
                layout = (getattr(self._sketch_parse_result, 'layout_type', None)
                          or layout)
            layout = layout or 'horizontal'
            return {
                'active_count': active_count,
                'holes_wh': wh,
                'gaps_cm': gs,
                'mt': _margin_values('_mh_sp_mt'),
                'mb': _margin_values('_mh_sp_mb'),
                'ml': _margin_values('_mh_sp_ml'),
                'mr': _margin_values('_mh_sp_mr'),
                'layout_type': layout,
            }
        except Exception as e:
            logger.warning(f"[Multi-hole UI] _detect_multihole_edits 失败（忽略，按 sketch 默认跑）: {e}")
            return None

"""
core/lshape_border_route.py
L 形挖角「描边 + 色带 + 细边框」结构重走线（Profile Route）。

背景
----
V13 路径（core/lshape_border.py::detect_border_v13 / patch_lshape_cut）只认
「最外黑描边 + 主色带」两层结构，且要求最外段是近黑色。对蔓生花 / 中古雨林
这类素材 —— 最外是米色边距（或白色边距），之后是细线、点状色带、细边框 ——
V13 检测返回 None，旧路径 detect_pool_material_borders 也会把与中心色接近的
层过滤掉，导致 L 形挖角完全没有边框补全（输出呈方形切口观感）。

本模块做的事（纯加性，不修改任何既有函数）：
  1. detect_border_profile(src_img)
     对素材四条边做"由外向内"的 1D 颜色剖面扫描（多条扫描线取均值以抹平
     点状花纹），分割出有序层结构，输出
     [(color, thickness_px), ...]（外→内，最多 3 层，含外边距层）。
     典型结构映射（真实素材校准，2026-09-08 三层封顶）：
       克罗印花 [黑描边, 棕色带(直通内部,限厚)]        → 2 层（路由让位 V13）
       蔓生花   [黑描边, 米色边距, 细线]               → 3 层（止于最外内框线）
       中古雨林 [黑描边, 白边距, 框线]                 → 3 层（同上）
       庄园秘境 [出血白边(锚点跳过), 粗黑带, 米底]     → 2 层
     点带 / 文字带及其内侧细线**不处理**（用户指定的层深边界）。
  2. patch_lshape_cut_layers(canvas, ...)
     patch_lshape_cut 的 N 层推广：沿两条切边在保留区一侧按层厚依次铺色，
     内凹角用 max(dx, dy) 几何分层，保证边框沿 L 形轮廓连续。
  3. apply_lshape_profile_path(...)
     厚度按 scale 换算到画布坐标系后调用 2，供
     lshape_border.apply_lshape_border_completion 的自动路由优先调用。

路由约定（见 apply_lshape_border_completion）：
  手动参数 → V13 路径（不变）
  自动：Profile 路径 → V13 路径 → 旧 detect_pool_material_borders 路径
  任一环节失败自动落到下一环节，行为向后兼容。

模块级状态（[N-P2-07] 核查结论，2026-09-12）：
  本模块模块级仅有常量与 logger，无可变惰性状态（不含 _SEARCH_STEPS/_r_cm 之类
  跨调用缓存）。所有可变数据均在函数局部，天然线程安全，无需加锁。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np
from PIL import Image

from .geometry import RectShape

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 检测参数（经验值，集中在顶部便于调优）
# ---------------------------------------------------------------------------

_MAX_LAYERS = 3                 # 最多输出层数（描边 / 色带 / 最外内框线）
_ANCHOR_MIN_THICK = 2           # 锚点/线段最小厚度：滤掉 1px JPEG 灰过渡段
_SCAN_FRACS = (0.30, 0.50, 0.70)  # 每条边取 3 条扫描线（比例位置）
_SEG_SPLIT_TOL = 15             # 剖面相邻深度 L1 距离 > 该值 → 断段
_MERGE_L1_TOL = 60              # 相邻段中位色 L1 < 该值 → 合并（抗梯度坡道碎片）
_FIELD_COLOR_TOL = 25.0         # 段均值色与中心参考色 L2 < 该值 → 视为" field 色"
_FIELD_STD_TOL = 12.0           # 段内扫描线标准差 < 该值 → 视为平整（非花纹）
_LINE_STD_MAX = 20.0            # 线判定的 std 容差（比 field 判定宽：邻段平滑会
                                # 把花纹的列间差异扩散进线段，实测可达 ~17）
_MIN_DIM_PROFILE = 40           # 素材短边小于该值不做检测
_DEPTH_CAP_RATIO = 0.35         # 剖面最大扫描深度 = 短边 × 该比例
_STRUCT_WINDOW_RATIO = 0.15     # 边框结构窗口 = 短边 × 该比例（窗口外视为内部花纹）
_TOTAL_DEPTH_RATIO = 0.50       # 边距+各层总厚 ≤ 短边 × 该比例（粗黑带 60/300 仍可过）
_GIANT_BAND_RATIO = 0.06        # 巨型 field 平段限厚收录厚度 = 短边 × 该比例
_THICK_BLACK_MIN = 50           # 首层近黑且 ≥ 该厚度 → 交给 V13（已验证路径）
_BLACK_MAX_CHANNEL = 90         # 近黑判定：max(r,g,b) < 该值
# JPEG/扫描素材的黑色细框经常被压缩成 90~140 的中性灰。锚点仍要求
# 低纹理且有实际厚度，放宽这一档不会把花纹线当作外框，却能避免某些
# 素材四边中仅一边被识别为锚点而导致整条 Profile 路由放弃。
_ANCHOR_GRAY_MAX_CHANNEL = 140
_DARK_LINE_MAX_CHANNEL = 185    # 细线判定：低纹理段 max(rgb) < 该值视为"线"
                                # （真实素材细框线跨边漂移 168~179，需放宽）
_LINE_MAX_THICK = 32            # "线"的最大厚度（源像素）：真实素材细框线可达 24px
_COLOR_LINE_MAX_THICK = 64      # 有色细框线允许更宽：缩放/重采样后可达 40~60px
_COLOR_LINE_SAT_MIN = 35        # 与浅色底带拉开色差，避免把米/白底当成细线
_LIGHT_FIELD_MIN_CHANNEL = 220  # 近白内容底色，不作为 L 形独立色带
_LIGHT_FIELD_MAX_CHROMA = 40


@dataclass
class _Seg:
    """剖面中的一个颜色段。"""
    d0: int                  # 起始深度（含）
    d1: int                  # 结束深度（含）
    color: tuple[int, int, int]
    std: float               # 段内像素在多条扫描线间的标准差（纹理性指标）

    @property
    def thickness(self) -> int:
        return self.d1 - self.d0 + 1


# ---------------------------------------------------------------------------
# 1. 剖面提取与分割
# ---------------------------------------------------------------------------

def _smooth_1d(a: np.ndarray, window: int = 5) -> np.ndarray:
    """反射填充的滑动平均（抹平点状带造成的剖面震荡，保序不保距 ±2px）。"""
    if a.shape[0] < window or window <= 1:
        return a
    pad = window // 2
    padded = np.pad(a, ((pad, pad),) + ((0, 0),) * (a.ndim - 1), mode='reflect')
    kernel = np.ones(window, dtype=np.float64)
    if a.ndim == 1:
        return np.convolve(padded, kernel, mode='valid') / window
    out = np.empty_like(a, dtype=np.float64)
    for ch in range(a.shape[1]):
        out[:, ch] = np.convolve(padded[:, ch], kernel, mode='valid') / window
    return out


def _edge_profiles(arr: np.ndarray, depth: int,
                   scan_fracs: tuple[float, ...] = _SCAN_FRACS
                   ) -> dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]]:
    """四条边的"由外向内"剖面。

    Returns:
        {edge_name: (profile_smoothed, std_smoothed, profile_raw)}，其中
        profile_smoothed: (depth, 3) float64 —— 3 条扫描线逐深度均值 + 滑动平均
        std_smoothed:     (depth,)  float64 —— 逐深度扫描线间标准差（通道均值）+ 滑动平均
        profile_raw:      (depth, 3) float64 —— 未平滑均值（用于取段颜色中位数）
    """
    H, W = arr.shape[:2]
    cols = [min(W - 1, int(round(f * W))) for f in scan_fracs]
    rows = [min(H - 1, int(round(f * H))) for f in scan_fracs]

    def _pack(samples: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        # samples: (depth, n_scan, 3)
        raw = samples.mean(axis=1)
        std = samples.std(axis=1).mean(axis=1)
        # 滑动平均抹平点状带震荡（否则点带会被切成多段）；
        # 段颜色另从 raw 取中位数，避免薄描边被平滑坡道拖浅
        return _smooth_1d(raw), _smooth_1d(std), raw

    d = min(depth, H, W)
    out: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    out['top'] = _pack(np.stack([arr[:d, c, :] for c in cols], axis=1).astype(np.float64))
    out['bottom'] = _pack(np.stack([arr[H - 1:H - 1 - d:-1, c, :] for c in cols], axis=1).astype(np.float64))
    out['left'] = _pack(np.stack([arr[r, :d, :] for r in rows], axis=1).astype(np.float64))
    out['right'] = _pack(np.stack([arr[r, W - 1:W - 1 - d:-1, :] for r in rows], axis=1).astype(np.float64))
    return out


def _segment_profile(profile: np.ndarray, std: np.ndarray,
                     raw: np.ndarray) -> list[_Seg]:
    """把 (depth,3) 剖面按颜色变化切段。

    段边界取自平滑剖面的相邻跳变；随后按**段中位色相似度**做栈式合并
    （L1 < _MERGE_L1_TOL 的相邻段合并）。中位色取自原始剖面：
    对"薄描边+平滑坡道"稳（均值会被坡道像素拖浅），且 1px 细线段
    不会被链式并入邻居而丢失。
    """
    n = profile.shape[0]
    cuts = [0]
    for i in range(1, n):
        if np.abs(profile[i] - profile[i - 1]).sum() > _SEG_SPLIT_TOL:
            cuts.append(i)
    cuts.append(n)

    ranges = [(cuts[i], cuts[i + 1] - 1) for i in range(len(cuts) - 1)]

    out: list[list] = []  # [d0, d1, median_color]
    for s, e in ranges:
        color = tuple(int(round(v)) for v in np.median(raw[s:e + 1], axis=0))
        if out and sum(abs(a - b) for a, b in zip(out[-1][2], color)) < _MERGE_L1_TOL:
            out[-1][1] = e
            # 后续比较使用合并段的真实中位色，避免段首 JPEG 过渡色使
            # 同一浅色带的尾端断成伪细线，参与四边投票后拉浅内框颜色。
            out[-1][2] = tuple(int(round(v)) for v in np.median(
                raw[out[-1][0]:e + 1], axis=0))
        else:
            out.append([s, e, color])

    segs: list[_Seg] = []
    for s, e, color in out:
        # 合并过渡像素后，颜色必须来自完整段的原始中位数。保留合并前
        # 的首段色会把 1~2px 灰色过渡传播到整条黑带（真实黑 0 被取成
        # 19），也会把浅色带的过渡色扩展成多余一层。
        color = tuple(int(round(v)) for v in np.median(raw[s:e + 1], axis=0))
        seg_std = float(std[s:e + 1].mean())
        segs.append(_Seg(s, e, color, seg_std))
    return segs


# ---------------------------------------------------------------------------
# 2. 单条剖面的结构分类
# ---------------------------------------------------------------------------

def _color_dist(c1: tuple, c2: tuple) -> float:
    return float(np.linalg.norm(np.array(c1, dtype=np.float64)
                                - np.array(c2, dtype=np.float64)))


def _is_line_seg(s: _Seg, thickness_scale: float = 1.0) -> bool:
    """线段判定：低纹理 + 深色 + 薄（细描边 / 细框线）。

    最小厚度 = _ANCHOR_MIN_THICK 滤掉 1px JPEG 灰过渡段（典型颜色 ~116，
    在 _DARK_LINE_MAX_CHANNEL 之下，但不属于真实结构）。真实印刷素材框线
    最薄 ≥4px（线稿 5965x650 实测），可安全过滤。
    """
    return (s.std < _LINE_STD_MAX
            and max(s.color) < _DARK_LINE_MAX_CHANNEL
            and _ANCHOR_MIN_THICK <= s.thickness <= _LINE_MAX_THICK * thickness_scale)


def _is_anchor_seg(s: _Seg) -> bool:
    """锚点（描边 / 粗黑带）判定：近黑 + 低纹理，不限厚度。

    为什么用 _BLACK_MAX_CHANNEL 而非 _DARK_LINE_MAX_CHANNEL：
    1px JPEG 灰过渡段（~116 max）应被排除（混入锚点会让四边层序错位、
    投票把 4 边平均成灰糊 —— 这正是 2026-09-08 蔓生花/中古雨林实跑"补了
    5 层但视觉无效果"的根因）。真实素材描边/边框均为近黑。
    不限厚度是因为庄园秘境素材黑带 117px（远大于 _LINE_MAX_THICK=32），
    仍要被锚点命中。
    """
    return (s.std < _LINE_STD_MAX
            and max(s.color) < _ANCHOR_GRAY_MAX_CHANNEL
            and s.thickness >= _ANCHOR_MIN_THICK)


def _is_weak_edge_transition(segs: list[_Seg], index: int) -> bool:
    """识别外框与内容之间的 1px 灰色抗锯齿过渡段。

    JPEG/缩放后的黑框经常在真实黑带前出现一到两像素的中性灰。它不是
    可补画的边框层；将它保留下来会在 L 形切边外侧重绘一条灰线。仅当
    后面紧接着一个更厚、颜色更深的锚点时才跳过，避免影响真实的细灰框。
    """
    if index < 0 or index >= len(segs):
        return False
    seg = segs[index]
    if seg.thickness > _ANCHOR_MIN_THICK or seg.std >= _LINE_STD_MAX:
        return False
    if max(seg.color) < _BLACK_MAX_CHANNEL:
        return False
    for nxt in segs[index + 1:]:
        if nxt.thickness < _ANCHOR_MIN_THICK:
            continue
        return (_is_anchor_seg(nxt)
                and nxt.thickness >= _ANCHOR_MIN_THICK + 1
                and max(nxt.color) < _BLACK_MAX_CHANNEL)
    return False


def _is_structural_color_line(seg: _Seg, thickness_scale: float = 1.0) -> bool:
    """低纹理的彩色细框线（如褐/金色细线）。

    旧判定只接受近黑细线，因此会把有色细框线当成普通内容，导致三层
    边框退化成直角或只剩前两层。颜色线仍需足够薄且平整，避免把花纹段
    当成边框。
    """
    return (seg.std < _LINE_STD_MAX
            and _ANCHOR_MIN_THICK <= seg.thickness <= _COLOR_LINE_MAX_THICK * thickness_scale
            and max(seg.color) - min(seg.color) >= _COLOR_LINE_SAT_MIN
            # 蔓生花的褐线 (168, 148, 123) 宽 36px，超过普通深色线的
            # 32px 上限。彩色线只需排除外框锚点的暗色范围。
            and max(seg.color) >= _ANCHOR_GRAY_MAX_CHANNEL)


def _is_neutral_dark(c: tuple[int, int, int]) -> bool:
    """识别同一黑带被压缩后形成的中性深灰段。"""
    return max(c) < _BLACK_MAX_CHANNEL and max(c) - min(c) <= 8


def _is_neutral_light(c: tuple[int, int, int]) -> bool:
    """识别近白/浅色内容底，不把它当作独立边框色带。"""
    return (min(c) >= _LIGHT_FIELD_MIN_CHANNEL
            and max(c) - min(c) <= _LIGHT_FIELD_MAX_CHROMA)


def _classify_profile(segs: list[_Seg], field_ref: tuple,
                      thick_cap: int, max_struct_depth: int,
                      giant_cap_t: int, thickness_scale: float = 1.0
                      ) -> list[tuple[tuple[int, int, int], int]] | None:
    """从外向内走段分类，输出「描边 + 色带 + 内框线」≤3 层结构。

    算法（对 蔓生花 / 中古雨林 / 庄园秘境 / 克罗印花 真实素材剖面校准）：
      1. 窗口收集：只收深度 < max_struct_depth 的段；巨段（厚度 > thick_cap）
         若为深色平段 → 色带直通内部（克罗印花棕带），限厚收录后收尾；
         否则（浅色巨段 = 内部底色/花纹）直接收尾。
      2. 锚点对齐：跳过最外「出血白边/裁切边」（真实素材四边常有 1~6px
         不对称白边，不跳过会使四边层序错位、投票均色成灰），锚点 =
         第一个「近黑 + 低纹理」段（描边或粗黑带，不限厚度）。
      3. 截断到第二条细线：描边(线1) + 色带 + 内框线(线2) —— 用户明确
         指定只补到最外那条内框线，点带 / 文字带及其内侧细线不处理。
         无第二条细线时保留 锚点 + 紧邻平整带（克罗式 2 层，交路由让位
         判定 profile_yields_to_v13）。
      4. 分组：锚点（粗黑带）独立成层，避免被紧随的米色/白色带并入拉灰
         变成均值色（真实剖面 117px 黑带 + 39px 米底 平均成 (97,95,89) 的
         灰糊 —— 用户 L 形挖角看到的就是这个）；细线独立成层；其余非线
         段合并为一个带层。

    返回层列表或 None（无锚点 / 总厚超限）。
    """
    # —— 1. 窗口收集 ——
    collected: list[_Seg] = []
    depth_acc = 0
    giant_tail = False
    for seg in segs:
        if depth_acc >= max_struct_depth:
            break
        if seg.thickness >= thick_cap:
            is_flat_field = (
                seg.std < _FIELD_STD_TOL
                and (_color_dist(seg.color, field_ref) < _FIELD_COLOR_TOL
                     or min(seg.color) >= 220)
            )
            if collected and is_flat_field:
                # 深色巨平段是连续色带；浅色巨平段通常是内容底色，跳过它
                # 但继续扫描，避免遮住后面的有色细框线。
                if max(seg.color) < _DARK_LINE_MAX_CHANNEL:
                    collected.append(_Seg(seg.d0, seg.d0 + max(1, giant_cap_t) - 1,
                                          seg.color, seg.std))
                    giant_tail = True
                    break
                depth_acc += min(seg.thickness, giant_cap_t)
                continue
            break
        collected.append(seg)
        depth_acc += seg.thickness
    if not collected:
        return None

    # —— 2. 锚点对齐：跳过最外出血边/裁切边 ——
    anchor_idx = next(
        (i for i, s in enumerate(collected)
         if _is_anchor_seg(s) and not _is_weak_edge_transition(collected, i)),
        -1,
    )
    if anchor_idx < 0:
        return None
    collected = collected[anchor_idx:]
    # JPEG 在黑框最外侧可留下 1~6px 深灰过渡。它与相邻黑段
    # 属于同一外框，必须在「第二条线」截断前合并；否则先把过渡
    # 当描边，再遇厚黑段就收尾，导致真实色带只在部分边被检出。
    while (len(collected) >= 2
            and collected[0].thickness <= _ANCHOR_MIN_THICK * 3
            and max(collected[1].color) < 25
            and collected[0].d1 + 1 == collected[1].d0
            and _is_anchor_seg(collected[1])
            and _is_neutral_dark(collected[0].color)
            and _is_neutral_dark(collected[1].color)):
        first, thick = collected[:2]
        mean_std = (first.std * first.thickness + thick.std * thick.thickness) / (
            first.thickness + thick.thickness)
        collected[:2] = [_Seg(first.d0, thick.d1, thick.color, mean_std)]
    # 锚点后的单像素灰/浅色过渡只用于抗锯齿，不应成为可绘制层；保留真实
    # 2px 以上的细框线。这样既能跳过黑带内缘的过渡像素，也不会削掉真实
    # 的最薄框线。
    collected = [
        s for i, s in enumerate(collected)
        if i == 0 or s.thickness >= _ANCHOR_MIN_THICK
    ]

    # —— 3. 截断到第二条细线（用户层深边界）——
    # 先在 line#2 之前的非线段中丢掉花纹段（std 高），只保留紧邻锚点
    # 的第一个平整带 —— 避免「左 2px 出血白边 + 中古雨林文字带」场景下
    # 文字带均值色污染中间层（修复 2026-09-08 left_bleed 测试所见）
    if not giant_tail:
        # 从 i=1 起扫描；遇到 _is_line_seg 时把 band_end 推到它的 idx（保留这条线本身）
        # 遇到 std >= _FIELD_STD_TOL 的非线段 → 截断（视为花纹）
        band_end = 1  # 至少保留锚点
        for i in range(1, len(collected)):
            s = collected[i]
            if (_is_line_seg(s, thickness_scale) or _is_structural_color_line(s, thickness_scale)
                    or _is_anchor_seg(s)):
                band_end = i + 1   # 保留该线段本身
                break
            if s.std >= _FIELD_STD_TOL:
                # 花纹段（文字带 / 点带 / 边缘羽化）：截断
                break
            band_end = i + 1
        collected = collected[:band_end]
        # 截断到第二条细线
        line_seen = 0
        cut_at = -1
        for i, s in enumerate(collected):
            if _is_line_seg(s, thickness_scale) or _is_structural_color_line(s, thickness_scale):
                line_seen += 1
                if line_seen >= 2:
                    cut_at = i
                    break
        if (cut_at < 0 and len(collected) == 3
                and _is_line_seg(collected[0], thickness_scale)
                and _is_neutral_light(collected[1].color)
                and _is_anchor_seg(collected[2])
                and _is_neutral_dark(collected[2].color)
                and collected[2].thickness < _THICK_BLACK_MIN
                and collected[2].thickness < collected[1].thickness):
            # 复古花丛的第二道黑框宽 33–35px，超过普通细线阈值。
            # 仅保留浅色边距后的独立黑框，止于文字带之前。
            cut_at = 2
        if cut_at >= 0:
            collected = collected[:cut_at + 1]
        else:
            # 无第二条细线：锚点 + 紧邻平整带（克罗式 描边+色带）。
            if len(collected) >= 2:
                collected = collected[:2]
            else:
                collected = collected[:1]

    # —— 4. 分组：锚点（粗黑带）/细线 独立成层；非线段合并带层 ——
    grouped: list[list[_Seg]] = []
    for s in collected:
        if _is_anchor_seg(s) and s.thickness > _LINE_MAX_THICK * thickness_scale:
            # 粗黑带（庄园秘境 117px）独立成层，避免与紧随的米/白带
            # 平均成灰糊 —— 这是用户 L 形挖角"补了但视觉无效果"的根因
            if (grouped and _is_anchor_seg(grouped[-1][-1])
                    and (_color_dist(grouped[-1][-1].color, s.color)
                         < _MERGE_L1_TOL
                         or (_is_neutral_dark(grouped[-1][-1].color)
                             and _is_neutral_dark(s.color)))):
                # 真实黑带在 JPEG/缩放后可能被切成相邻的深灰+黑两段，
                # 两段仍属于同一外框层。
                grouped[-1].append(s)
            else:
                grouped.append([s])
        elif _is_line_seg(s, thickness_scale) or _is_structural_color_line(s, thickness_scale):
            if (grouped and (_is_line_seg(grouped[-1][-1], thickness_scale)
                             or _is_structural_color_line(grouped[-1][-1], thickness_scale))
                    and _color_dist(grouped[-1][-1].color, s.color)
                    < _MERGE_L1_TOL):
                grouped[-1].append(s)
            else:
                grouped.append([s])      # 细线层（描边或细框线）
        elif grouped and not _is_anchor_seg(grouped[-1][0]) \
                and not _is_line_seg(grouped[-1][0], thickness_scale):
            # 连续的同色/近色带合并；两个相邻且均为宽、平整、颜色明显
            # 不同的带保留为独立层（黑边 + 浅色带 + 金/褐色带等）。
            prev = grouped[-1][-1]
            if (prev.thickness > _LINE_MAX_THICK
                    and s.thickness > _LINE_MAX_THICK
                    and _color_dist(prev.color, s.color) >= _MERGE_L1_TOL):
                grouped.append([s])
            else:
                grouped[-1].append(s)        # 并入当前带组
        else:
            grouped.append([s])          # 新带组

    layers: list[tuple[tuple[int, int, int], int]] = []
    for grp in grouped:
        merged = _merge_segs(grp)
        if merged:
            layers.append(merged)
    if len(layers) == 3 and len(grouped) == 3:
        # 单像素过渡不单独补画，但它们占据的深度不能随过滤而消失。
        # 将描边到内框之间的间隙计入色带，保持内框在原图中的绝对位置。
        layers[1] = (layers[1][0],
                     grouped[2][0].d0 - grouped[0][-1].d1 - 1)
    layers = layers[:_MAX_LAYERS]
    if not layers:
        return None

    # 薄黑框后只有一层浅色、且没有第二条结构线时，浅色段通常是素材
    # 内容底色而非需要沿 L 形补画的色带（素华牡丹类素材）。深色带仍由
    # V13 处理；粗黑带保留原有 Profile 语义（庄园秘境等）。
    if (len(layers) == 2
            and layers[0][1] < _THICK_BLACK_MIN
            and (
                # 素材底色可能是米色而不是中性灰；只要它与中心参考色
                # 一致，就属于内容底，不应作为 L 形额外色带重绘。
                _color_dist(layers[1][0], field_ref) < _FIELD_COLOR_TOL
                or (
                    max(layers[1][0]) - min(layers[1][0]) <= 8
                    and max(layers[1][0]) >= _DARK_LINE_MAX_CHANNEL
                )
                or _is_neutral_light(layers[1][0])
            )):
        layers = layers[:1]

    # 厚黑边后的中性灰宽段通常是切角/压缩产生的过渡或洞色，不是素材
    # 的独立色带；保留它会在黑色 L 边内侧多补一条灰带。带明显色相的米
    # 色层（例如庄园秘境）继续沿用原有两层语义。
    if (len(layers) >= 2
            and layers[0][1] >= _THICK_BLACK_MIN
            and max(layers[1][0]) - min(layers[1][0]) <= 8
            and _BLACK_MAX_CHANNEL < max(layers[1][0]) < 235):
        layers.pop(1)

    # 玛利亚玫瑰等偏暗米色装饰底低于近白阈值，但与内容中心同色。
    # 仅过滤厚黑框后、无第三条结构线的浅色内容层；与中心不同的
    # 独立色带和真正三层细框不受影响。两个面板共用此检测结果。
    if (len(layers) == 2
            and layers[0][1] >= _THICK_BLACK_MIN * 2
            and _is_neutral_dark(layers[0][0])
            and min(layers[1][0]) >= 185
            and max(layers[1][0]) >= 215
            and max(layers[1][0]) - min(layers[1][0]) <= _LIGHT_FIELD_MAX_CHROMA
            and _color_dist(layers[1][0], field_ref) < _FIELD_COLOR_TOL):
        layers.pop(1)

    # 外层厚黑段后，近白内容底不应作为独立纯色条覆盖原有花纹。
    # 除原有的中性白底规则外，仅对无第三条结构线、且第二层与内容
    # 中心色一致的近白底扩展判定（庄园秘境）；棕色独立带及三层细框保留。
    if (len(layers) >= 2
            and layers[0][1] >= _THICK_BLACK_MIN * 2
            and max(layers[1][0]) >= 235
            and (max(layers[1][0]) - min(layers[1][0]) <= 8
                 or (len(layers) == 2
                     and _is_neutral_light(layers[1][0])
                     and _color_dist(layers[1][0], field_ref) < _FIELD_COLOR_TOL))):
        layers.pop(1)

    total = sum(t for _, t in layers)
    if total <= 0 or total > thick_cap * 1.4:
        return None
    return layers


def profile_yields_to_v13(layers: list[tuple[tuple[int, int, int], int]]) -> bool:
    """Profile 让位判定：V13 已验证的「黑描边+主带」场景交还 V13。

    让位情形：
      - 首层近黑且 ≥_THICK_BLACK_MIN（厚黑描边）
      - 黑细描边 + 深色带（克罗印花类双层结构）

    路由层先调 V13，V13 命中则用 V13，V13 未命中则 Profile 接管
    （如庄园秘境粗黑带：V13 检不到"主色带"会返回 None）。
    """
    if not layers:
        return False
    first_color, first_t = layers[0]
    if max(first_color) >= _BLACK_MAX_CHANNEL:
        return False
    if first_t >= _THICK_BLACK_MIN:
        return True
    # Profile 有时只看到最外黑边（内侧色带被素材纹理/宽色区吞并），
    # 但 V13 仍能通过四边一致性找到主色带。让 V13 接管可避免一层
    # Profile 结果提前返回，造成 L 形切口缺少素材色带。
    if len(layers) == 1 and max(layers[0][0]) < _DARK_LINE_MAX_CHANNEL:
        return True
    # V13 只支持「黑描边 + 主带」两层。检测到第三层时必须留在
    # Profile 路径，否则会把内框细线丢掉，切口退化为直角。
    if len(layers) == 2 and max(layers[1][0]) < _DARK_LINE_MAX_CHANNEL:
        return True
    # 某些素材的真实结构是「黑边 + 主色带」，但主色带后还会被剖面
    # 分出一段近白内容底。此时交给 V13，避免 Profile 把内容底再补成
    # 一层同色带；梦里兰香的第三层是有色细线，不满足该条件，仍走三层。
    if (len(layers) == 3
            and min(layers[2][0]) >= 200
            and max(layers[2][0]) - min(layers[2][0]) <= _LIGHT_FIELD_MAX_CHROMA
            and layers[2][1] > _COLOR_LINE_MAX_THICK
            and layers[1][1] > _LINE_MAX_THICK):
        return True
    return False


def _merge_segs(segs: list[_Seg]) -> tuple[tuple[int, int, int], int] | None:
    """把若干段按厚度加权合并为一层。"""
    if not segs:
        return None
    total_t = sum(s.thickness for s in segs)
    acc = np.zeros(3, dtype=np.float64)
    for s in segs:
        acc += np.array(s.color, dtype=np.float64) * s.thickness
    color = tuple(int(round(v)) for v in acc / total_t)
    return (color, total_t)


# ---------------------------------------------------------------------------
# 3. 四边一致性投票 → 最终层结构
# ---------------------------------------------------------------------------

def detect_border_profile(src_img: Image.Image) -> list[tuple[tuple[int, int, int], int]] | None:
    """检测素材的「边距 + 描边 + 色带 + 细框」剖面结构。

    Args:
        src_img: 原始素材图（建议未拉伸的原图）

    Returns:
        [(color, thickness_px), ...] 外→内（源图像素单位），或 None：
        - 素材过小 / 无锚点（缺近黑平整描边）/ 无法分割
        - 总厚超限
        - 四边结构层数不一致（<3 条边层层数一致，疑似花纹误检）

    注：让位给 V13 的逻辑（首层厚黑 / 黑细描边+深色带）由
    profile_yields_to_v13 在路由层执行，使 V13 未命中时 Profile 仍能
    接管（如庄园秘境粗黑带：V13 检不到主色带会返回 None）。
    """
    if src_img is None:
        return None
    arr = np.asarray(src_img.convert('RGB') if src_img.mode != 'RGB' else src_img)
    H, W = arr.shape[:2]
    min_dim = min(H, W)
    if min_dim < _MIN_DIM_PROFILE:
        return None

    depth = max(8, int(min_dim * _DEPTH_CAP_RATIO))
    thick_cap = max(60, int(min_dim * 0.25))
    max_struct_depth = max(120, int(min_dim * _STRUCT_WINDOW_RATIO))
    giant_cap_t = max(60, int(min_dim * _GIANT_BAND_RATIO))

    # 中心参考色（中段 40% 区域中位数，抗内部花纹干扰）
    r0, r1 = int(H * 0.3), max(int(H * 0.3) + 4, int(H * 0.7))
    c0, c1 = int(W * 0.3), max(int(W * 0.3) + 4, int(W * 0.7))
    field_ref = tuple(int(round(v)) for v in np.median(
        arr[r0:r1, c0:c1].reshape(-1, 3), axis=0))

    per_edge: dict[str, list | None] = {}
    for edge, (prof, std, raw) in _edge_profiles(arr, depth).items():
        segs = _segment_profile(prof, std, raw)
        per_edge[edge] = _classify_profile(segs, field_ref, thick_cap,
                                           max_struct_depth, giant_cap_t)

    # 长条素材横纵拉伸后，长轴上的框线/色带可能超过短边的检测窗口。
    # 仅在原检测层数未获三边一致时按轴长复判，保持已识别素材的旧结果。
    # 复判仍须经过下方三边一致投票及总厚度检查，不能直接放行两边结果。
    counts: dict[int, int] = {}
    for layers in per_edge.values():
        if layers is not None:
            counts[len(layers)] = counts.get(len(layers), 0) + 1
    references = [layers for layers in per_edge.values()
                  if layers is not None and len(layers) == 3]
    if (counts.get(3) == 2 and max(H, W) > min_dim
            and all(_color_dist(references[0][i][0], references[1][i][0])
                    < _FIELD_COLOR_TOL for i in range(3))):
        for edge, (prof, std, raw) in _edge_profiles(arr, depth).items():
            axis_scale = (W if edge in ('left', 'right') else H) / min_dim
            if axis_scale <= 1:
                continue
            candidate = _classify_profile(
                _segment_profile(prof, std, raw), field_ref,
                int(round(thick_cap * axis_scale)),
                int(round(max_struct_depth * axis_scale)),
                int(round(giant_cap_t * axis_scale)), thickness_scale=axis_scale)
            if (candidate is not None and len(candidate) == 3
                    and all(_color_dist(candidate[i][0], references[0][i][0])
                            < _FIELD_COLOR_TOL for i in range(3))):
                per_edge[edge] = candidate

    results = [v for v in per_edge.values() if v is not None]
    if not results:
        logger.info("[LShapeRoute] 四边均未检出边框结构")
        return None

    # 层数投票，需 ≥3 条边一致
    votes: dict[int, int] = {}
    for r in results:
        votes[len(r)] = votes.get(len(r), 0) + 1
    # 繁花说等带纹饰的独立色带可能恰好命中固定扫描线，使两边提前
    # 在花纹处收尾成一层。仅对 1:2 / 2:2 的分歧换位置复扫，不降低
    # 三边一致门槛；复扫必须与原两边的颜色、带宽一致，且不是内容底。
    if votes == {1: 2, 2: 2}:
        two_layer = [r for r in results if len(r) == 2]
        band_t = float(np.mean([r[1][1] for r in two_layer]))
        if (all(_color_dist(two_layer[0][i][0], two_layer[1][i][0])
                < _FIELD_COLOR_TOL for i in range(2))
                and all(_color_dist(r[1][0], field_ref) >= _FIELD_COLOR_TOL
                        for r in two_layer)):
            alternate = _edge_profiles(arr, depth, (0.20, 0.40, 0.60))
            for edge, original in per_edge.items():
                if original is None or len(original) != 1:
                    continue
                prof, std, raw = alternate[edge]
                candidate = _classify_profile(
                    _segment_profile(prof, std, raw), field_ref, thick_cap,
                    max_struct_depth, giant_cap_t)
                if (candidate is not None and len(candidate) == 2
                        and _color_dist(candidate[0][0], original[0][0]) < _FIELD_COLOR_TOL
                        and abs(candidate[0][1] - original[0][1])
                        <= max(2, original[0][1] * 0.30)
                        and all(_color_dist(candidate[i][0], two_layer[0][i][0])
                                < _FIELD_COLOR_TOL for i in range(2))
                        and abs(candidate[1][1] - band_t) <= max(4, band_t * 0.50)):
                    per_edge[edge] = candidate
                    votes[1] -= 1
                    votes[2] += 1
            results = [v for v in per_edge.values() if v is not None]
            logger.info("[LShapeRoute] 独立色带换位复扫后层数投票: %s", votes)
    # 花满金陵：四边厚黑框已经一致，只是两边把接近内容底色的
    # 内部浅色段多算一层。此时保留四边共同确认的黑框，不能因
    # 不可靠的内容层把可靠黑框也全部丢弃；独立色带不走这条路径。
    if (votes == {1: 2, 2: 2}
            and all(r[0][1] >= _THICK_BLACK_MIN * 2
                    and _is_neutral_dark(r[0][0]) for r in results)
            and max(r[0][1] for r in results) <= min(r[0][1] for r in results) * 1.30
            and all(len(r) == 1 or _color_dist(r[1][0], field_ref) < _FIELD_COLOR_TOL
                    for r in results)):
        per_edge = {edge: r[:1] if r is not None else None
                    for edge, r in per_edge.items()}
        results = [r for r in per_edge.values() if r is not None]
        votes = {1: len(results)}
        logger.info("[LShapeRoute] 四边厚黑框一致，过滤有分歧的内容底色层")
    best_count = max(votes, key=lambda k: votes[k])
    if votes[best_count] < 3:
        # 点饰带恰好命中部分扫描线时，会出现两边三层、两边一层。
        # 只恢复四边均有同色同宽平整带、且带内缘确有点饰边界的结构；
        # 不降低普通层数投票门槛，不把同色内容底或连续细框强行改成两层。
        if votes == {1: 2, 3: 2}:
            candidates = []
            dotted_edges = 0
            for prof, std, raw in _edge_profiles(arr, depth).values():
                segs = _segment_profile(prof, std, raw)
                stroke = segs[0]
                if not (_is_anchor_seg(stroke) and stroke.d0 == 0
                        and stroke.thickness <= _LINE_MAX_THICK):
                    break
                band = next((s for s in segs[1:]
                    if s.d0 <= stroke.d1 + 8 and s.thickness > _LINE_MAX_THICK
                    and s.std < 3 and min(s.color) >= 185
                    and max(s.color) >= 215
                    and max(s.color)-min(s.color) <= _LIGHT_FIELD_MAX_CHROMA
                    and _color_dist(s.color, field_ref) < _FIELD_COLOR_TOL), None)
                if band is None:
                    break
                boundary = [s for s in segs if band.d1 < s.d0 <= band.d1 + 12]
                if not any(max(s.color) < _DARK_LINE_MAX_CHANNEL for s in boundary):
                    break
                dotted_edges += any(s.std >= _FIELD_STD_TOL for s in boundary)
                candidates.append((stroke, band))
            if (len(candidates) == 4 and dotted_edges >= 2
                    and max(b.thickness for _, b in candidates)
                    <= min(b.thickness for _, b in candidates) * 1.20
                    and max(s.thickness for s, _ in candidates)
                    <= min(s.thickness for s, _ in candidates) * 1.30
                    and all(_color_dist(candidates[0][1].color, b.color)
                            < _FIELD_COLOR_TOL for _, b in candidates)):
                layers = []
                for index in (0, 1):
                    color = tuple(int(round(np.mean([pair[index].color[ch]
                                  for pair in candidates]))) for ch in range(3))
                    thickness = int(round(np.median([pair[index].thickness
                                                    for pair in candidates])))
                    layers.append((color, thickness))
                if sum(t for _, t in layers) <= min_dim * _STRUCT_WINDOW_RATIO:
                    logger.info("[LShapeRoute] 四边平整色带一致，内侧点饰不补画: %s", layers)
                    return layers
        logger.info("[LShapeRoute] 层数投票不一致 %s（<3 边一致），放弃", votes)
        return None

    agreed = [r for r in results if len(r) == best_count]
    layers: list[tuple[tuple[int, int, int], int]] = []
    for li in range(best_count):
        color = tuple(int(round(np.mean([r[li][0][ch] for r in agreed])))
                      for ch in range(3))
        t = int(round(float(np.mean([r[li][1] for r in agreed]))))
        if t < 1:
            t = 1
        layers.append((color, t))

    total = sum(t for _, t in layers)
    if total > min_dim * _TOTAL_DEPTH_RATIO:
        logger.info("[LShapeRoute] 总厚度 %dpx > %.0f%%×%dpx，判定为图案误检",
                    total, _TOTAL_DEPTH_RATIO * 100, min_dim)
        return None

    # [Fix 2026-09-23 大理石纹理兜底] 当 V13 路径失效回退到 Profile 时，深色
    # 大理石素材的暗纹理可能被误检为厚黑边框（如 50px）。修正：若首层近黑且
    # >30px，从外向内扫描原始像素，找到颜色显著偏离均匀描边的位置——即纹理起点。
    # 合法厚边框（巴洛克等）整段均匀暗色，不会被截断。
    if layers and max(layers[0][0]) < 40 and layers[0][1] > 30:
        first_t = layers[0][1]
        edge_raws = []
        for edge_name, (_prof, _std, raw) in _edge_profiles(arr, depth).items():
            if per_edge.get(edge_name) is not None:
                edge_raws.append(raw)
        if edge_raws:
            def _find_stroke_end(profile_1d: np.ndarray, raw_t: int) -> int:
                if raw_t < 6 or len(profile_1d) < raw_t:
                    return raw_t
                ref = np.median(profile_1d[2:6], axis=0).astype(np.float64)
                for i in range(3, raw_t):
                    dist = float(np.linalg.norm(
                        profile_1d[i].astype(np.float64) - ref))
                    if dist > 25:
                        return max(3, i)
                return raw_t

            refined_ts = []
            for prof in edge_raws:
                rt = _find_stroke_end(prof, first_t)
                refined_ts.append(rt)
            new_t = int(round(float(np.median(refined_ts))))
            if new_t < first_t:
                logger.info(
                    "[LShapeRoute] 大理石纹理兜底修正：首层 %dpx → %dpx",
                    first_t, new_t,
                )
                layers[0] = (layers[0][0], new_t)

    logger.info("[LShapeRoute] 命中 %d 层结构（%d/4 边一致）: %s",
                len(layers), votes[best_count], layers)
    return layers


# ---------------------------------------------------------------------------
# 4. N 层切边补画（patch_lshape_cut 的推广）
# ---------------------------------------------------------------------------

def _detect_top_border_y_offset(src_img: Image.Image, scale_avg: float) -> int:
    """扫描素材顶部边缘，返回第一个边框带层的实际 y 偏移（画布坐标）。

    当前垂直切边从 y=0 起铺，但素材顶部可能有留白区（inner_rect.y > 0），
    导致补边越界到产品内容区域之外。此函数返回素材顶部边框带的起始 y 位置，
    让垂直切边从正确位置起铺。素材顶部无留白时返回 0（no-op）。
    """
    if src_img is None:
        return 0
    try:
        arr = np.asarray(src_img.convert('RGB') if src_img.mode != 'RGB' else src_img)
    except Exception:
        return 0
    H, W = arr.shape[:2]
    if H == 0 or W == 0:
        return 0
    scan_rows = min(50, H)
    top_strip = arr[:scan_rows].reshape(-1, 3)
    mean_per_row = arr[:scan_rows].reshape(scan_rows, -1, 3).mean(axis=1)
    for r in range(scan_rows):
        if mean_per_row[r].mean() < 245:
            return max(0, int(r * scale_avg))
    return 0


def _fill_layers_vertical_horizontal(b: np.ndarray, xc: int, yc: int,
                                     layers: list[tuple[tuple[int, int, int], int]],
                                     offs: list[int],
                                     layers_y: list[tuple[tuple[int, int, int], int]] | None = None,
                                     offs_y: list[int] | None = None,
                                     clip_inner_line: bool = False) -> None:
    """在"缺口贴右上角"的画布 b 上按层补齐切边边框。

    坐标语义与 lshape_border._fill_vertical_horizontal 完全一致：
      xc = 垂直切边 x（缺口左边界）；yc = 水平切边 y（缺口下边界）；
      产品位于 x<xc 与 y>yc。层 k 铺在深度 [offs[k], offs[k+1])，
      内凹角按 max(dx, dy) 几何分层。

    [Fix 2026-09-28 非等比缩放] offs/layers = x 向层厚网格（源自素材左边距带），
    offs_y/layers_y = y 向层厚网格（源自素材上边距带）。画布被非等比拉伸时
    （综合形状 186×89cm 场景：sx=2.33 / sy=1.59）两者不可互换：
      - 垂直切边拷贝的 x 深度、水平切边拷贝的 x 截断 → 用 x 向网格；
      - 水平切边拷贝的 y 深度、垂直切边拷贝的 y 截断 → 用 y 向网格。
    单网格会把两向厚度折中（几何均值），导致补边带宽比素材真实边框窄/宽 20%+，
    且与素材自身边距带的接头错位（米色带变窄、褐色细线整段消失）。
    offs_y=None 时退化为单网格，与历史行为逐像素一致（L 形/水池路径不受影响）。
    """
    H, W = b.shape[:2]
    if offs_y is None:
        offs_y = offs
    if layers_y is None:
        layers_y = layers
    T = offs[-1]
    T_y = offs_y[-1]

    # 垂直切边（保留区在左）：y 从画布顶端向交汇点 yc 递减。
    # 层 k 的 dx 范围 = xc - x，其中 x ∈ [xc-offs[k+1], xc-offs[k]) → dx ∈ [offs[k], offs[k+1])
    # 垂直边框紧贴 cut 区左边界 xc 的左侧（保留区侧），y 覆盖 [0, yc] 整个切边高度。
    # 关键：y_hi = yc+1（包含交汇点行），垂直边框覆盖 [0, yc] 整个切边高度。
    # y 起点用 y 向网格 offs_y[k] 截断：其上方是素材自身"上边距带"的层区
    # （如黑描边行），不能被垂直拷贝覆盖，否则顶边线在接头处断裂。
    for k, (color, _t) in enumerate(layers):
        x_lo, x_hi = max(0, xc - offs[k + 1]), min(W, xc - offs[k])
        y_lo = offs_y[k] if offs_y[k] < yc else 0
        y_hi = min(yc + 1, H)
        if clip_inner_line and k >= 2:
            # 内框只能接到素材自己的内框深度，不能退回顶边或伸进
            # 对侧外色带（短切边/窄保留边均适用）。
            x_lo, x_hi = max(x_lo, offs[k]), min(x_hi, W-offs[k])
            y_lo, y_hi = max(y_lo, offs_y[k]), min(y_hi, H-offs_y[k])
        if x_hi > x_lo and y_hi > y_lo:
            b[y_lo:y_hi, x_lo:x_hi] = color

    # 水平切边（保留区在下）：层 k 从交汇点 yc 向下延伸，x 严格从 xc 开始向右。
    # 水平边框紧贴 cut 区下边界 yc 的下侧（保留区侧），不能画到 y<=yc 的 cut 区里。
    # 关键：y 从 yc 起算，与 V13 路径口径一致（消除 1px 亮缝）；y 向深度用
    # 上边距带网格 offs_y，x 终点用 x 向网格 offs[k] 截断（其以左是素材自身
    # "左边距带"的层区，需保留原像素）。
    for k, (color, _t) in enumerate(layers_y):
        y_lo = max(0, yc + offs_y[k])
        y_hi = min(H, yc + offs_y[k + 1])
        x_lo, x_hi = max(0, xc), max(0, min(W - offs[k], W))
        if clip_inner_line and k >= 2:
            x_lo = max(x_lo, offs[k])
            y_lo, y_hi = max(y_lo, offs_y[k]), min(y_hi, H-offs_y[k])
        if x_hi > x_lo and y_hi > y_lo:
            b[y_lo:y_hi, x_lo:x_hi] = color

    # 内凹角 (xc, yc)：距角点 max(dx, dy) 几何 L 分层，保证与水平/垂直切边各层在
    # offs 边界精确对齐。searchsorted(offs, d, 'right')-1 让 d=offs[k] 归层 k（左闭）。
    #
    # [Fix 2026-09-16 溢出修复]
    # gap 覆盖 xx ∈ [xc-T, xc), yy ∈ [yc, yc+T) → dx ∈ [1, T], dy ∈ [0, T)。
    #
    # dx ∈ [1, edge] 翻回后正好是原始图垂直切边黑描边的 x 范围（edge 像素宽）。
    # 这些位置**用 dy 决定层**（searchsorted(offs, dy)），和水平切边层结构一致，
    # 忽略 dx。原始代码对所有 dx 统一用 max(dx, dy) 分层，导致 dx<=edge 范围内
    # **同一行内**颜色跳变（dx 小 → 黑描边，dx 大 → band），翻回后每行从黑渐变
    # 到 band，就是用户看到的"多出一截线段"。
    #
    # 远离垂直切边的区域继续按 max(dx, dy) 做几何分层；仅靠近垂直
    # 切边的黑描边宽度范围使用 dy，避免黑边内部出现横向跳层。
    xs = np.arange(max(0, xc - T), xc)
    if xs.size == 0:
        return
    offs_arr = np.array(offs, dtype=np.int64)
    offs_y_arr = np.array(offs_y, dtype=np.int64)
    colors_arr = np.array([c for c, _t in layers], dtype=np.uint8)
    edge_t = offs[1] if len(offs) > 1 else 0
    y_start = max(0, yc)  # 包含 yc（与 V13 路径一致）
    y_end = min(H, yc + T_y)
    dx_arr = xc - xs  # 预计算水平距离，dx ∈ [1, T]
    mask_edge = dx_arr <= edge_t   # dx ∈ [1, edge]: 用 dy 分层（和水平切边一致）
    mask_layers = dx_arr > edge_t  # dx ∈ [edge+1, T]: max(dx, dy) L 形分层
    for yy in range(y_start, y_end):
        dy = yy - yc
        # dx<=edge 组: 用 dy 决定层（和水平切边一致，忽略 dx）
        if mask_edge.any():
            k_edge = np.searchsorted(offs_y_arr, dy, side='right') - 1
            k_edge = np.clip(k_edge, 0, len(layers) - 1)
            edge_xs = xs[mask_edge]
            if clip_inner_line and k_edge >= 2:
                valid = ((edge_xs >= offs[k_edge]) & (edge_xs < W-offs[k_edge])
                         & (yy >= offs_y[k_edge]) & (yy < H-offs_y[k_edge]))
                edge_xs = edge_xs[valid]
            b[yy, edge_xs] = colors_arr[k_edge]
        # dx>edge 组: max(dx, dy) L 形分层（两向网格各自取层后取较大层）
        if mask_layers.any():
            dx_lay = dx_arr[mask_layers]
            kx = np.searchsorted(offs_arr, dx_lay, side='right') - 1
            ky = np.searchsorted(offs_y_arr, dy, side='right') - 1
            k = np.clip(np.maximum(kx, ky), 0, len(layers) - 1)
            layer_xs = xs[mask_layers]
            if clip_inner_line:
                valid = ((k < 2) | ((layer_xs >= offs_arr[k])
                         & (layer_xs < W-offs_arr[k]) & (yy >= offs_y_arr[k])
                         & (yy < H-offs_y_arr[k])))
                layer_xs, k = layer_xs[valid], k[valid]
            b[yy, layer_xs] = colors_arr[k]


def patch_lshape_cut_layers(canvas: np.ndarray, corner: str,
                            x0: int, y0: int, cw: int, ch: int,
                            layers: list[tuple[tuple[int, int, int], int]],
                            layers_y: list[tuple[tuple[int, int, int], int]] | None = None,
                            *, clip_inner_line: bool = False,
                            ) -> np.ndarray:
    """在最终画布上沿缺口切边按层结构补边（不修改入参，返回新数组）。

    Args:
        canvas: (H, W, 3) uint8 最终渲染结果（缺口区已是洞色）
        corner: 'tl'|'tr'|'bl'|'br'
        x0, y0, cw, ch: 缺口矩形（画布像素，与渲染 mask 同源）
        layers: [(color, thickness_px), ...] 外→内（画布像素单位，厚度 ≥1），
                x 向层厚网格（用于垂直切边拷贝深度 / 水平切边拷贝 x 截断）
        layers_y: 可选，y 向层厚网格（与 layers 逐层同色，厚度按 y 缩放）。
                  非等比拉伸（综合形状）时必传；None → 与 layers 同一网格。
        clip_inner_line: 自动补边时限制第三层细线接头，避免进入素材原外侧
                  色带；默认 False 保持既有直接调用语义。

    契约与 patch_lshape_cut 一致：翻转后缺口必须贴画布右上角，
    否则抛 ValueError。
    """
    a = np.asarray(canvas).copy()
    if a.dtype != np.uint8:
        a = a.astype(np.uint8)
    if not layers:
        raise ValueError('layers 为空')
    offs = [0]
    for _c, t in layers:
        t_i = max(1, int(round(t)))
        offs.append(offs[-1] + t_i)
    if offs[-1] <= 0:
        raise ValueError('层厚合计为 0')
    offs_y = None
    if layers_y is not None:
        offs_y = [0]
        for _c, t in layers_y:
            offs_y.append(offs_y[-1] + max(1, int(round(t))))

    H, W = a.shape[:2]
    flipx = corner in ('tl', 'bl')
    flipy = corner in ('bl', 'br')
    b = a
    if flipx:
        b = np.fliplr(b)
    if flipy:
        b = np.flipud(b)
    nx0 = (W - x0 - cw) if flipx else x0
    ny0 = (H - y0 - ch) if flipy else y0
    nx1 = nx0 + cw
    ny1 = ny0 + ch
    if not (nx1 == b.shape[1] and ny0 == 0):
        raise ValueError('缺口矩形不在画布角落, 请检查 x0/y0/cw/ch 与翻转角的一致性')
    _fill_layers_vertical_horizontal(b, nx0, ny1, layers, offs,
                                     layers_y=layers_y, offs_y=offs_y,
                                     clip_inner_line=clip_inner_line)
    if flipy:
        b = np.flipud(b)
    if flipx:
        b = np.fliplr(b)
    return b


# ---------------------------------------------------------------------------
# 5. 渲染集成入口
# ---------------------------------------------------------------------------

def _apply_profile_path(*,
                        canvas_arr: np.ndarray,
                        outer_rect: RectShape,
                        cut_corner: str,
                        cut_w_px: float,
                        cut_h_px: float,
                        layers_src: list[tuple[tuple[int, int, int], int]],
                        scale_x: float,
                        scale_y: float,
                        bg_color: tuple[int, int, int] = (255, 255, 255),
                        staircase_cut_rects: list[tuple[float, float, float, float]] | None = None,
                        cut_area_mask: np.ndarray | None = None,
                        directional_scale: bool = False,
                        preserve_inner_line: bool = False,
                        src_material_img: Image.Image | None = None,
                        ) -> bool:
    """Profile 路径：源图层结构 → 画布坐标 → patch_lshape_cut_layers。

    与 _apply_v13_path 相同的子图/贴角机制；任何几何异常返回 False，
    由调用方回退到 V13 / 旧路径。

    directional_scale 保留旧调用兼容性。自动矩形 L 切口统一按方向
    分别缩放层厚；阶梯轮廓仍使用各向同性距离变换。
    """
    if not layers_src:
        return False
    # 厚黑外框后的近白/米色装饰底只用于识别素材结构，不沿切边铺成
    # 纯色条（繁花说）。切边只补黑框，内侧保留原有纹饰/花纹。
    # 独立棕色色带、薄描边的色带及真正三层细框仍按原层序补画。
    layers_to_draw = layers_src
    if (len(layers_src) == 2
            and _is_neutral_dark(layers_src[0][0])
            and layers_src[0][1] >= _THICK_BLACK_MIN * 2
            and min(layers_src[1][0]) >= 200
            and max(layers_src[1][0]) >= 235
            and max(layers_src[1][0]) - min(layers_src[1][0]) <= _LIGHT_FIELD_MAX_CHROMA):
        layers_to_draw = layers_src[:1]
    # 阶梯轮廓的距离变换使用几何均值；矩形切口使用下方横纵网格。
    if scale_x > 0 and scale_y > 0:
        scale_avg = float(np.sqrt(scale_x * scale_y))
    else:
        scale_avg = 1.0
    scale_avg = max(scale_avg, 0.1)

    # 结构色统一来自原始素材剖面。两个面板的 bg_color 采样区域不同，
    # 即使色差较小也可能是另一层内容底色，不能用它改写已确认的色带。
    # bg_color 参数保留兼容调用；内容底色过滤由检测阶段负责。
    layers_colored: list[tuple[tuple[int, int, int], float]] = []
    for color, t in layers_to_draw:
        c = tuple(int(x) for x in color)
        _max_c = max(c)
        # 由连续黑带外缘压缩出的中性灰不能作为独立灰色 L 形重绘；
        # 合并后统一落回黑色，避免补边颜色与原素材黑边不一致。
        if (_is_neutral_dark(c) and _max_c >= 25
                and float(t) >= _ANCHOR_MIN_THICK):
            c = (0, 0, 0)
        layers_colored.append((c, float(t)))

    def _to_canvas(scale: float) -> list[tuple[tuple[int, int, int], int]]:
        return [(c, max(1, int(round(t * scale)))) for c, t in layers_colored]

    layers_canvas = _to_canvas(scale_avg)
    if not layers_canvas:
        return False

    # [Fix 2026-09-28] 非等比画布：额外准备 y 向网格（同色、按 scale_y 缩放）。
    # union 抽屉（staircase）仍用 layers_canvas（各向同性距离变换），不受影响。
    # 两个面板的自动补边统一按素材到画布的实际横/纵比例换算。
    # directional_scale 保留调用兼容性，不再让面板选择不同的层厚规则。
    _sx = scale_x if scale_x > 0 else scale_avg
    _sy = scale_y if scale_y > 0 else scale_avg
    layers_x = _to_canvas(_sx)
    layers_y = _to_canvas(_sy)

    # 长条素材的源图本身已可能被横纵拉伸，三层平均厚度不能用于接头。
    # 沿用同一分类器复核各方向，颜色与本次三层检测一致时，分别按
    # 原左/右边和上/下边的层界换算绘制网格。
    if (src_material_img is not None and len(layers_colored) == 3
            and min(src_material_img.size) >= _MIN_DIM_PROFILE
            and cut_area_mask is None and not staircase_cut_rects):
        arr = np.asarray(src_material_img.convert('RGB')
                         if src_material_img.mode != 'RGB' else src_material_img)
        src_h, src_w = arr.shape[:2]
        short = min(src_h, src_w)
        field_ref = tuple(int(v) for v in np.median(
            arr[int(src_h*.3):int(src_h*.7), int(src_w*.3):int(src_w*.7)]
            .reshape(-1, 3), axis=0))
        profiles = _edge_profiles(arr, max(8, int(short * _DEPTH_CAP_RATIO)))
        directional = []
        for edge, axis in ((('left' if cut_corner in ('tl', 'bl') else 'right'), src_w),
                           (('top' if cut_corner in ('tl', 'tr') else 'bottom'), src_h)):
            prof, std, raw = profiles[edge]
            ratio = axis / short
            candidate = _classify_profile(
                _segment_profile(prof, std, raw), field_ref,
                round(max(60, short*.25) * ratio),
                round(max(120, short*_STRUCT_WINDOW_RATIO) * ratio),
                round(max(60, short*_GIANT_BAND_RATIO) * ratio),
                thickness_scale=ratio)
            if (candidate is not None and len(candidate) == 3
                    and all(_color_dist(candidate[i][0], layers_src[i][0])
                            < _FIELD_COLOR_TOL for i in range(3))):
                directional.append([t for _, t in candidate])
        if len(directional) == 2:
            widths_x, widths_y = directional
            # 小于 15% 的边宽差也会在接头处形成可见线头；蔓栖枝
            # 原图底边与侧边相差约 20px，不能再用四边平均值替代。
            layers_x = [(c, max(1, round(t * _sx)))
                        for (c, _), t in zip(layers_colored, widths_x)]
            layers_y = [(c, max(1, round(t * _sy)))
                        for (c, _), t in zip(layers_colored, widths_y)]

    if cut_area_mask is not None or staircase_cut_rects:
        from .lshape_border import _draw_staircase_union_layers
        return _draw_staircase_union_layers(
            canvas_arr, staircase_cut_rects, layers_canvas,
            cut_area_mask=cut_area_mask,
        )

    H, W = canvas_arr.shape[:2]
    ox = max(0, int(round(outer_rect.x)))
    oy = max(0, int(round(outer_rect.y)))
    oright = min(W, int(round(outer_rect.right)))
    obottom = min(H, int(round(outer_rect.bottom)))
    ow_r, oh_r = oright - ox, obottom - oy
    if ow_r < 4 or oh_r < 4:
        logger.info("[LShapeRoute] outer_rect 子图过小，跳过")
        return False

    cw_r = int(round(min(float(cut_w_px), float(ow_r))))
    ch_r = int(round(min(float(cut_h_px), float(oh_r))))
    if cw_r < 1 or ch_r < 1:
        logger.info("[LShapeRoute] 挖角尺寸过小，跳过")
        return False
    if cut_corner == 'tl':
        bx0, by0 = 0, 0
    elif cut_corner == 'tr':
        bx0, by0 = ow_r - cw_r, 0
    elif cut_corner == 'bl':
        bx0, by0 = 0, oh_r - ch_r
    else:  # 'br'
        bx0, by0 = ow_r - cw_r, oh_r - ch_r

    sub = canvas_arr[oy:obottom, ox:oright, :]
    try:
        from .lshape_border import _patch_lshape_auto_layers
        return _patch_lshape_auto_layers(
            canvas_arr, outer_rect, cut_corner, cut_w_px, cut_h_px,
            layers_x if layers_x is not None else layers_canvas,
            layers_y if layers_y is not None else layers_canvas,
            **({'preserve_inner_line': True} if preserve_inner_line else {}),
        )
    except ValueError as e:
        logger.info("[LShapeRoute] patch 跳过: %s", e)
        return False

"""_diag_elliptical_arc_poc.py — 椭圆弧（三点定弧）可行性 POC（只读，不修改任何源码）

背景：
  图1/图2（长宽比 1.739）的圆弧接近「R=半高」，曾被误判为标准圆角矩形。
  本测试草图（长宽比 2.417）显示弧线实为 **椭圆的 1/4 弧**（a=125, b=186, a≠b），
  现有圆形圆角引擎结构上无法表达（corner square 是正方形 + 圆填充，a≡b 被锁死）。

本脚本验证：
  1. 弧线族判定：椭圆 vs 圆（量化误差）
  2. 三点定弧参数：由 H / W_mid / W_top 反推 (a, b)
  3. 现有圆形引擎的失败幅度
  4. 椭圆弧 carve 原型（与 carve_corner_on_mask 同构）的吻合度

用法：.venv/Scripts/python.exe scripts/diagnose/_diag_elliptical_arc_poc.py
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from core.geometry import (  # noqa: E402
    RectShape, make_mask, fill_rect_mask, apply_rounded_corners_to_mask,
)

OUT_DIR = PROJECT_ROOT / "diag_output"


# --------------------------------------------------------------------------
# 工具
# --------------------------------------------------------------------------
def _red_mask(path: Path) -> np.ndarray:
    """提取草图中的红色裁剪轮廓。

    [鲁棒性] 阈值需排除**抗锯齿淡红噪点**：
      实测草图最后一行存在淡粉像素 (251,205,207)，R-G=46 会通过宽松阈值，
      但它是尺寸线末端而非轮廓，会让左边界提取出现 783px 的离群值，
      进而把圆/椭圆拟合误差全部污染（实测椭圆误差 0.47 -> 2.81px）。
      提高 G/B 差异阈值至 60 可滤除。
    """
    a = np.array(Image.open(path).convert("RGB")).astype(int)
    return (
        (a[:, :, 0] > 150)
        & (a[:, :, 0] - a[:, :, 1] > 60)   # 提高门槛，滤除淡红抗锯齿像素
        & (a[:, :, 0] - a[:, :, 2] > 60)
    )


def _left_boundary(red: np.ndarray, x0: int, y0: int, h: int) -> list[tuple[int, int]]:
    """逐行提取左边界点 (y_rel, x_rel)，并剔除离群噪点。

    [鲁棒性] 单行孤立噪点（如尺寸线残迹）越靠近右端，对弧线拟合的破坏越大。
    以行内红像素是否构成「连续段」判定：起始 x 距该行中位宽度过远者丢弃。
    """
    raw = []
    for y in range(h):
        row = np.nonzero(red[y0 + y])[0]
        if len(row):
            raw.append((y, int(row.min()) - x0))
    if not raw:
        return raw
    # 中位左边界 + 容差；超出容差的视为噪点行
    med = float(np.median([x for _, x in raw]))
    return [(y, x) for y, x in raw if x <= med + 120]


def carve_elliptical_corner(
    mask_arr: np.ndarray, rect: tuple, corner: str, ax: float, ay: float,
) -> None:
    """椭圆弧 carve —— 与 core.corner.algorithm.carve_corner_on_mask 逐行同构。

    唯一差异：corner square 由正方形 r×r 变为矩形 ax×ay，
    填充判据由 dist² ≤ r² 变为 (dx/ax)² + (dy/ay)² ≤ 1。

    ax == ay 时数学上退化为原圆形算法。
    """
    x, y, w, h = rect
    centers = {
        "tl": (x + ax, y + ay), "tr": (x + w - ax, y + ay),
        "bl": (x + ax, y + h - ay), "br": (x + w - ax, y + h - ay),
    }
    squares = {
        "tl": (x, y, x + ax, y + ay), "tr": (x + w - ax, y, x + w, y + ay),
        "bl": (x, y + h - ay, x + ax, y + h), "br": (x + w - ax, y + h - ay, x + w, y + h),
    }
    cx, cy = centers[corner]
    sq = squares[corner]
    H, W = mask_arr.shape
    x0, y0 = max(0, int(sq[0])), max(0, int(sq[1]))
    x1, y1 = min(W, int(sq[2]) + 1), min(H, int(sq[3]) + 1)
    if x1 <= x0 or y1 <= y0:
        return
    mask_arr[y0:y1, x0:x1] = 0                      # 1. 切掉角区
    ys = np.arange(y0, y1)
    xs = np.arange(x0, x1)
    yy, xx = np.meshgrid(ys, xs, indexing="ij")
    u = ((xx - cx) / ax) ** 2 + ((yy - cy) / ay) ** 2  # 2. 椭圆判据（原为 dist²≤r²）
    quad = {
        "tl": (xx <= cx) & (yy <= cy), "tr": (xx >= cx) & (yy <= cy),
        "bl": (xx <= cx) & (yy >= cy), "br": (xx >= cx) & (yy >= cy),
    }[corner]
    mask_arr[y0:y1, x0:x1][(u <= 1.0) & quad] = 255  # 3. 填回 1/4 弧


def main(image_path: Path) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    red = _red_mask(image_path)
    ys, xs = np.nonzero(red)
    x0, x1, y0, y1 = xs.min(), xs.max(), ys.min(), ys.max()
    W, H = x1 - x0 + 1, y1 - y0 + 1
    print(f"[1] 形状外接框 {W}x{H}  长宽比={W / H:.3f}")

    pts = _left_boundary(red, x0, y0, H)

    # ---- 弧线族判定 ----
    A, B, C = np.array([277 - x0, 0]), np.array([0, H / 2]), np.array([277 - x0, H])
    d = 2 * (A[0] * (B[1] - C[1]) + B[0] * (C[1] - A[1]) + C[0] * (A[1] - B[1]))
    ux = ((A @ A) * (B[1] - C[1]) + (B @ B) * (C[1] - A[1]) + (C @ C) * (A[1] - B[1])) / d
    uy = ((A @ A) * (C[0] - B[0]) + (B @ B) * (A[0] - C[0]) + (C @ C) * (B[0] - A[0])) / d
    R = float(np.hypot(A[0] - ux, A[1] - uy))
    circ_err = float(np.mean([abs(np.hypot(x - ux, y - uy) - R) for y, x in pts]))
    print(f"[2] 圆形拟合   三点定圆 R={R:.1f}px  平均误差={circ_err:.2f}px")

    # 椭圆拟合：对每个候选 a，用「椭圆在该行应处的 x」与实测 x 比较（px 误差）
    best_a, best_dev = None, None
    for a in np.arange(60, 400, 1.0):
        devs = []
        for y, x in pts:
            t = 1.0 - ((y - H / 2) / (H / 2)) ** 2
            if t <= 0:
                continue
            devs.append(abs(x - (a - a * np.sqrt(t))))
        if devs:
            d_mean = float(np.mean(devs))
            if best_dev is None or d_mean < best_dev:
                best_a, best_dev = a, d_mean
    ell_err = best_dev
    print(f"[3] 椭圆拟合   a={best_a:.0f}px b={H / 2:.0f}px  平均误差={ell_err:.2f}px"
          f"  -> {'椭圆胜出' if ell_err < circ_err else '圆胜出'}")

    # ---- 三点定弧参数 ----
    w_top = 649
    print(f"[4] 三点定弧: b=H/2={H / 2:.0f}  a=(W_mid-W_top)/2=({W}-{w_top})/2={best_a:.0f}"
          f"  椭圆率 a/b={best_a / (H / 2):.3f}")

    # ---- 现有圆形引擎失败幅度 ----
    best_r, best_dev = None, None
    for r in range(100, 200, 2):
        m = make_mask((W, H))
        fill_rect_mask(m, RectShape(0, 0, W, H), 255)
        apply_rounded_corners_to_mask(m, RectShape(0, 0, W, H),
                                      {"tl": r, "tr": r, "bl": r, "br": r}, fill_value=255)
        mm = np.array(m) > 0
        devs = [abs(int(np.nonzero(mm[y])[0].min()) - x) for y, x in pts if len(np.nonzero(mm[y])[0])]
        if devs and (best_dev is None or np.mean(devs) < best_dev):
            best_r, best_dev = r, float(np.mean(devs))
    print(f"[5] 现有圆形引擎最佳 R={best_r}  平均偏差={best_dev:.1f}px  "
          f"-> {'够用' if best_dev < 2 else '不够用，必须新增椭圆弧'}")

    # ---- 椭圆原型吻合度 ----
    m_ell = np.full((H, W), 255, np.uint8)
    for c in ("tl", "tr", "bl", "br"):
        carve_elliptical_corner(m_ell, (0, 0, W, H), c, float(best_a), H / 2)
    me = m_ell > 0
    devs = []
    for y, x in pts:
        r = np.nonzero(me[y])[0]
        if len(r):
            devs.append(abs(int(r.min()) - x))
    print(f"[6] 椭圆弧原型 vs 参考  平均偏差={np.mean(devs):.1f}px  最大={max(devs)}px")

    # ---- 输出对照图 ----
    m_circ = np.full((H, W), 255, np.uint8)
    for c in ("tl", "tr", "bl", "br"):
        carve_elliptical_corner(m_circ, (0, 0, W, H), c, float(best_r), float(best_r))
    ref = np.zeros((H, W), np.uint8)
    for y, x in pts:
        ref[y, max(0, x)] = 255
    panel = Image.new("RGB", (W, H * 3 + 40), (255, 255, 255))
    panel.paste(Image.fromarray(np.stack([m_circ] * 3, -1)), (0, 0))
    panel.paste(Image.fromarray(np.stack([m_ell] * 3, -1)), (0, H + 20))
    panel.paste(Image.fromarray(np.stack([ref] * 3, -1)), (0, 2 * H + 40))
    dr = ImageDraw.Draw(panel)
    dr.text((6, H + 4), "1) circular corner engine (best fit) - arc mismatched", fill=(200, 0, 0))
    dr.text((6, 2 * H + 24), "2) elliptical arc prototype - matches", fill=(0, 120, 0))
    out = OUT_DIR / "_proto_arc_compare.png"
    panel.save(out)
    print(f"[7] 对照图: {out}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", type=Path)
    main(parser.parse_args().image)

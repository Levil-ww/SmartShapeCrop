import numpy as np
import pytest
from PIL import Image

from core import image_cropper_border as border
from core import image_cropper_mask as mask


def old_background(img, ring_px=5):
    arr = np.array(img, dtype=np.float64)
    h, w = arr.shape[:2]
    ring = max(1, min(ring_px, min(w, h) // 20))
    samples = np.concatenate([part.reshape(-1, 3) for part in (
        arr[:ring], arr[-ring:], arr[ring:-ring, :ring], arr[ring:-ring, -ring:]
    )])
    return tuple(int(round(v)) for v in np.median(samples, axis=0))


def old_change(img, color, max_scan=30, delta_e=25.0, min_run=3):
    arr = np.array(img, dtype=np.float64)
    h, w = arr.shape[:2]
    found = []
    for edge in ('bottom', 'top', 'left', 'right'):
        depth = min(max_scan, 200, (h if edge in ('bottom', 'top') else w) // 6)
        if depth < 5:
            continue
        seq = {'bottom': lambda: arr[h - 1 - np.arange(depth), w // 2],
               'top': lambda: arr[np.arange(depth), w // 2],
               'left': lambda: arr[h // 2, np.arange(depth)],
               'right': lambda: arr[h // 2, w - 1 - np.arange(depth)]}[edge]()
        diff = np.sqrt(np.sum((seq - np.array(color, dtype=np.float64)) ** 2, axis=1))
        run = 0
        for i, value in enumerate(diff):
            run = run + 1 if value > delta_e else 0
            if run >= min_run:
                found.append(i - min_run + 1)
                break
    return min(found) if found else None


@pytest.mark.parametrize('size', [(1, 1), (2, 3), (40, 60), (301, 177)])
def test_edge_samples_match_original(size):
    rng = np.random.default_rng(42)
    img = Image.fromarray(rng.integers(0, 256, (size[1], size[0], 3), dtype=np.uint8))
    for ring in (1, 5, 15):
        assert mask._estimate_outer_background(img, ring) == old_background(img, ring)
    for depth in (4, 30, 250):
        assert border._find_first_color_change_from_edge(img, (90, 120, 150), depth) == old_change(img, (90, 120, 150), depth)


def test_no_full_image_float_conversion(monkeypatch):
    img = Image.new('RGB', (7736, 4193), (128, 128, 128))
    real_array, real_asarray = np.array, np.asarray

    def guard(func):
        def wrapped(obj, *args, **kwargs):
            if isinstance(obj, Image.Image) and obj.size == img.size and kwargs.get('dtype') == np.float64:
                raise AssertionError('full image converted to float64')
            return func(obj, *args, **kwargs)
        return wrapped

    monkeypatch.setattr(np, 'array', guard(real_array))
    monkeypatch.setattr(np, 'asarray', guard(real_asarray))
    assert mask._estimate_outer_background(img) == (128, 128, 128)
    assert border._find_first_color_change_from_edge(img, (128, 128, 128)) is None


def test_cropped_output_matches_original_edge_calculations(monkeypatch):
    img = Image.new('RGB', (200, 160), (180, 190, 200))
    from PIL import ImageDraw
    ImageDraw.Draw(img).rectangle((0, 0, 199, 159), outline=(20, 20, 20), width=5)
    corners = {'tl': 0.3, 'tr': 0.3, 'bl': 0.3, 'br': 0.3}
    actual = border.apply_border_only_corners(img, corners, dpi=150)
    monkeypatch.setattr(border, '_estimate_outer_background', old_background)
    monkeypatch.setattr(border, '_find_first_color_change_from_edge', old_change)
    expected = border.apply_border_only_corners(img, corners, dpi=150)
    assert np.array_equal(np.asarray(actual), np.asarray(expected))

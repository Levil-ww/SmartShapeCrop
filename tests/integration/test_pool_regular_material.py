"""水池裁剪目标只能使用定制尺寸常规素材。"""
from PIL import Image

import core  # 初始化兼容导入路径
from services.parser.template_matcher import TemplateMatcher
from services.parser.name_parser import parse_filename
from workers.property_panel_workers import PoolRenderWorker, _InnerMatchWorker


TARGET = '吸水皮革-定制-裁剪有图-白色大理石8;59.3x173CM裁剪有图'


def _library(tmp_path, regular=True):
    names = ['吸水皮革-定制-裁剪有图-白色大理石8;59.3x173CM裁剪有图.jpg',
             '吸水皮革-定制-白色大理石8;60x175CM.jpg',
             '吸水皮革-定制-定制尺寸-白色大理石8;59.3x173CM裁剪有图.jpg']
    if regular:
        names.append('吸水皮革-定制-定制尺寸-白色大理石8;60x175CM.jpg')
    for name in names:
        Image.new('RGB', (10, 10)).save(tmp_path / name)
    matcher = TemplateMatcher()
    matcher.disk_cache_enabled = False
    return matcher


def test_pool_outer_match_only_uses_regular_material(tmp_path):
    worker = PoolRenderWorker(_library(tmp_path), str(tmp_path), TARGET, regular_only=True)
    best = worker._step_match_template(parse_filename(TARGET))
    assert best.filename == '吸水皮革-定制-定制尺寸-白色大理石8;60x175CM.jpg'


def test_pool_outer_match_does_not_fallback_to_cut_image(tmp_path):
    worker = PoolRenderWorker(_library(tmp_path, regular=False), str(tmp_path), TARGET, regular_only=True)
    errors = []
    worker.finished_err.connect(errors.append)
    assert worker._step_match_template(parse_filename(TARGET)) is None
    assert errors and '定制尺寸' in errors[0]


def test_inner_single_and_multi_only_use_regular_material(tmp_path):
    matcher = _library(tmp_path)
    for multi, holes, single in [(False, [], (60, 175)), (True, [(60, 175), (60, 175)], None)]:
        worker = _InnerMatchWorker(matcher, str(tmp_path), TARGET, multi, holes, single,
                                   regular_only=True)
        results = []
        worker.finished_ok.connect(results.append)
        worker.run()
        assert len(results) == 1
        if multi:
            assert all('定制尺寸' in h['path'] and '裁剪有图' not in h['path']
                       for h in results[0]['holes'])
        else:
            assert '定制尺寸' in results[0]['inner_match_info']
            assert '裁剪有图' not in results[0]['inner_match_info']


def test_inner_match_without_regular_material_returns_no_path(tmp_path):
    worker = _InnerMatchWorker(_library(tmp_path, regular=False), str(tmp_path), TARGET,
                               False, [], (60, 175), regular_only=True)
    results = []
    worker.finished_ok.connect(results.append)
    worker.run()
    assert results[0]['single']['path'] is None
    assert '未找到匹配' in results[0]['inner_match_info']

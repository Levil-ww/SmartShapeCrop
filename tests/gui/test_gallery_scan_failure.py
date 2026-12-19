import os
from unittest.mock import patch

import pytest

import core  # 初始化兼容导入
from services.parser.template_matcher import TemplateMatcher
from workers.cropper_workers import AutoMatchWorker


def test_share_failure_preserves_index_and_stops_before_matching(tmp_path, monkeypatch):
    matcher = TemplateMatcher()
    monkeypatch.setattr(matcher, "_cache_path", lambda: str(tmp_path / "index"))
    gallery = tmp_path / "gallery"
    gallery.mkdir()
    (gallery / "戴安娜;44x198cm.jpg").touch()
    matcher.set_template_dir(str(gallery))
    before = set(matcher.scan_library())
    assert before
    matcher._last_full_walk_at = 0
    worker = AutoMatchWorker(str(gallery), "戴安娜;44x198cm四个圆角半径2cm", matcher)
    progress, errors = [], []
    worker.progress.connect(lambda value, msg: progress.append(value))
    worker.finished_err.connect(errors.append)
    with patch.object(os, "scandir", side_effect=OSError(1450, "share unavailable")) as scan:
        worker.run()
    assert 60 not in progress, (progress, scan.call_count)
    assert errors and "1450" in errors[0]
    assert set(matcher._cache) == before
    assert set(matcher._load_disk_cache().entries) == before


def test_empty_gallery_only_scanned_once(tmp_path):
    matcher = TemplateMatcher()
    matcher.disk_cache_enabled = False
    worker = AutoMatchWorker(str(tmp_path), "戴安娜;44x198cm", matcher)
    results = []
    worker.finished_ok.connect(lambda *args: results.append(args))
    with patch.object(os, "scandir", wraps=os.scandir) as scan:
        worker.run()
    assert results and results[0][-1]["total"] == 0
    assert scan.call_count == 1


def test_empty_legacy_cache_rescans_even_with_same_mtime(tmp_path):
    matcher = TemplateMatcher()
    matcher.disk_cache_enabled = False
    matcher.set_template_dir(str(tmp_path))
    (tmp_path / "戴安娜;44x198cm.jpg").touch()
    matcher._subdir_mtimes = {str(tmp_path): os.path.getmtime(tmp_path)}
    assert len(matcher.scan_library()) == 1


@pytest.mark.parametrize("refresh", [False, True])
def test_cancel_while_share_is_blocked(cropper_panel, qapp, tmp_path, refresh):
    from threading import Event
    from PyQt5.QtWidgets import QPushButton

    entered, release = Event(), Event()
    scandir = os.scandir

    def blocked(path):
        entered.set()
        assert release.wait(5)
        return scandir(path)

    panel = cropper_panel
    panel._matcher.disk_cache_enabled = False
    panel._set_template_dir_ui(str(tmp_path))
    panel._ed_target_name.setText("戴安娜;44x198cm")
    with patch.object(os, "scandir", blocked):
        if refresh:
            panel._btn_refresh_gallery.click()
        else:
            panel._auto_match()
        worker = panel._match_worker
        try:
            assert entered.wait(2)
            qapp.processEvents()
            dialog = panel._progress
            panel._match_started -= 15
            panel._update_match_elapsed()
            assert "已用" in dialog.labelText()
            dialog.findChild(QPushButton).click()
            assert not dialog.isVisible()
            assert worker.isInterruptionRequested()
            assert panel._progress is None
        finally:
            release.set()
            assert worker.wait(3000)
    qapp.processEvents()
    assert panel._match_worker is None
    assert panel._lbl_match_log.text() == ("刷新已取消" if refresh else "匹配已取消")
    assert not panel._src_path


def test_subdirectory_error_keeps_last_complete_snapshot(tmp_path):
    gallery = tmp_path / "gallery"
    child = gallery / "sub"
    child.mkdir(parents=True)
    (child / "old.jpg").touch()
    matcher = TemplateMatcher()
    matcher.disk_cache_enabled = False
    matcher.set_template_dir(str(gallery))
    assert set(matcher.scan_library()) == {"old"}
    (gallery / "new.jpg").touch()
    scandir = os.scandir

    def fail_child(path):
        if path == str(child):
            raise PermissionError(path)
        return scandir(path)

    with patch.object(os, "scandir", fail_child), pytest.raises(PermissionError):
        matcher.scan_library(force=True)
    assert set(matcher._cache) == {"old"}
    assert set(matcher.scan_library(force=True)) == {"old", "new"}


def test_restore_network_gallery_defers_io(property_panel, cropper_panel, monkeypatch):
    path = r"\\server\gallery\成品图"
    monkeypatch.setattr(property_panel._app_settings, "get_default_template_dir", lambda: path)
    with patch.object(os.path, "isdir", side_effect=AssertionError("UI network probe")), \
            patch.object(property_panel, "_pool_trigger_warmup") as warmup:
        property_panel._pool_restore_last_template_dir()
        cropper_panel._restore_last_template_dir()
        warmup.assert_not_called()
    assert property_panel._pool_tpl_dir.lineEdit().text() == path
    assert cropper_panel._ed_template_dir.lineEdit().text() == path


def test_match_dialog_finishes_and_selects_source(cropper_panel, qapp, tmp_path, monkeypatch):
    from PIL import Image
    from PyQt5.QtTest import QTest

    panel = cropper_panel
    panel._matcher.disk_cache_enabled = False
    source = tmp_path / "双面格-定制-定制尺寸-戴安娜;44X198CM.jpg"
    Image.new("RGB", (44, 198)).save(source)
    panel._set_template_dir_ui(str(tmp_path))
    panel._ed_target_name.setText("双面格-定制-定制尺寸-戴安娜;44x198CM四个圆角半径2cm")
    previews = []
    monkeypatch.setattr(panel, "_generate_preview", lambda: previews.append(panel._src_path))
    with patch("gui.cropper_panel.QMessageBox.warning") as warning:
        panel._auto_match()
        assert panel._match_worker.wait(3000)
        qapp.processEvents()
        QTest.qWait(200)
        warning.assert_not_called()
    assert panel._progress is None
    assert not panel._match_cancelled
    assert previews == [str(source)]


@pytest.mark.parametrize("refresh", [False, True])
def test_unavailable_gallery_closes_dialog(cropper_panel, qapp, tmp_path, refresh):
    panel = cropper_panel
    panel._matcher.disk_cache_enabled = False
    panel._set_template_dir_ui(str(tmp_path / "missing"))
    panel._ed_target_name.setText("戴安娜;44x198cm")
    with patch("gui.cropper_panel.QMessageBox.critical") as error:
        if refresh:
            panel._btn_refresh_gallery.click()
        else:
            panel._auto_match()
        assert panel._match_worker.wait(3000)
        qapp.processEvents()
        error.assert_called_once()
    assert panel._progress is None
    assert "无法读取模板库" in panel._lbl_match_log.text()


def test_manual_refresh_discovers_new_picture_without_target(cropper_panel, qapp, tmp_path, monkeypatch):
    panel = cropper_panel
    matcher = panel._matcher
    monkeypatch.setattr(matcher, "_cache_path", lambda: str(tmp_path / "index"))
    gallery = tmp_path / "gallery"
    child = gallery / "sub"
    child.mkdir(parents=True)
    (child / "旧图.jpg").touch()
    matcher.set_template_dir(str(gallery))
    assert len(matcher.scan_library()) == 1
    source = child / "双面格-定制-定制尺寸-戴安娜;44X198CM.jpg"
    source.touch()
    assert len(matcher.scan_library()) == 1
    panel._set_template_dir_ui(str(gallery))
    panel._ed_target_name.clear()
    with patch.object(matcher, "find_best_match") as match:
        panel._btn_refresh_gallery.click()
        assert panel._match_worker.wait(3000)
        qapp.processEvents()
        match.assert_not_called()
    assert panel._progress is None
    assert "刷新完成" in panel._lbl_match_log.text()
    assert len(matcher._load_disk_cache().entries) == 2
    best, _ = matcher.find_best_match(source.stem, prefer_size=True)
    assert best.path == str(source)
    assert not panel._src_path

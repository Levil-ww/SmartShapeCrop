"""手选挖角方向应优先于随后到达的草图识别结果。"""
import pytest

from gui.composite_panel import CompositePanel
from gui.lshape_panel import LShapePanel
from services.sketch_parser.composite_sketch_parser import CompositeSketchParseResult


@pytest.fixture(params=[LShapePanel, CompositePanel])
def panel(qapp, request):
    widget = request.param()
    yield widget
    widget.close()


def select_corner(combo, corner):
    index = combo.findData(corner)
    combo.setCurrentIndex(index)
    combo.activated[int].emit(index)


def recognize(panel, corner, second=None):
    cuts = [dict(corner=corner, cut_w_cm=15, cut_h_cm=10)]
    if second:
        cuts.append(dict(corner=second, cut_w_cm=6, cut_h_cm=4))
    result = CompositeSketchParseResult(
        success=True, outer_w_cm=100, outer_h_cm=80, cuts_cm=cuts,
        debug={'cuts_cm': cuts})
    if isinstance(panel, CompositePanel):
        panel._on_composite_parsed(result)
    else:
        panel._apply_lshape_params(corner, 15, 10, result)


def test_manual_direction_survives_recognition(panel):
    select_corner(panel._cb_lcorner, 'tl')
    recognize(panel, 'br')
    assert panel.get_corner() == 'tl'
    assert panel.get_lshape_params()['corner'] == 'tl'
    assert panel.get_cuts_cm() == [dict(corner='tl', cut_w_cm=15, cut_h_cm=10)]


def test_reselect_default_then_replace_sketch(panel):
    select_corner(panel._cb_lcorner, 'br')
    panel.set_sketch_path_for_view('first.png')
    recognize(panel, 'tr')
    assert panel.get_corner() == 'br'
    select_corner(panel._cb_lcorner, 'bl')
    recognize(panel, 'tr')
    assert panel.get_corner() == 'bl'
    panel.set_sketch_path_for_view('second.png')
    recognize(panel, 'tl')
    assert panel.get_corner() == 'tl'
    recognize(panel, 'tr')
    assert panel.get_corner() == 'tr'


def test_manual_second_row_has_priority_without_duplicates(panel):
    select_corner(panel._corner_rows[1][1], 'tl')
    recognize(panel, 'tl', 'br')
    assert [c['corner'] for c in panel.get_cuts_cm()] == ['br', 'tl']
    assert panel.get_corner() == 'br'


def test_manual_staircase_direction(panel):
    panel._set_staircase_mode(True)
    select_corner(panel._stair_corner, 'bl')
    debug = dict(pattern='single_edge_stepped', cuts_cm=[
        dict(anchor='tr', w_cm=15, h_cm=10, offset_x_cm=0, offset_y_cm=0),
        dict(anchor='tr', w_cm=9, h_cm=5, offset_x_cm=0, offset_y_cm=10)])
    result = CompositeSketchParseResult(
        success=True, outer_w_cm=100, outer_h_cm=80,
        debug={'lshape': debug} if isinstance(panel, CompositePanel) else debug)
    if isinstance(panel, CompositePanel):
        panel._on_composite_parsed(result)
    else:
        panel._apply_lshape_params('tr', 15, 15, result)
    assert [r['anchor'] for r in panel.get_cut_rects_cm()] == ['bl', 'bl']


def test_manual_multicorner_stairs_keep_checked_groups(panel):
    control = panel._corner_control
    control.set_staircase_mode(True, multicorner=True)
    box = control._multi_stair_groups['bl']['box']
    box.setChecked(True)
    box.clicked.emit(True)
    recognize(panel, 'br')
    assert control.get_mode() == 'multicorner_staircase'
    assert {k for k, g in control._multi_stair_groups.items()
            if g['box'].isChecked()} == {'tr', 'bl'}


def test_single_stair_direction_survives_standard_result(panel):
    panel._set_staircase_mode(True)
    select_corner(panel._stair_corner, 'bl')
    recognize(panel, 'br')
    assert panel.get_corner() == 'bl'
    assert panel.get_cuts_cm() == [dict(corner='bl', cut_w_cm=15, cut_h_cm=10)]

# A no-via rule area keeps the whole via out, not only its centre: KiCad's DRC reports a via that overlaps the
# area (items_not_allowed), so the model's no-via mask is the area grown by a via radius
from pcbroute.model import Model
from pcbroute.rules import Rules
from tests.test_pad_clearance import setup

AREA = [[5.0, 4.0], [10.0, 4.0], [10.0, 6.0], [5.0, 6.0]]     # 5 x 2 mm, no vias


def test_no_via_area_is_grown_by_a_via_radius(tmp_path):
    cfg, st, b = setup(tmp_path, own=None)
    b['keepouts'] = [{'layers': ['F.Cu', 'B.Cu'], 'net': '', 'name': 'TC', 'pts': [AREA],
                      'notracks': False, 'novias': True, 'priority': 0}]
    m = Model(b, Rules(cfg['project']), b['layers'], cfg['window'], via=(0.35, 0.2))

    def novia(x, y):
        return bool(m.novia[int(round((y - m.ys[0]) / (m.ys[1] - m.ys[0]))), int(round((x - m.xs[0]) / (m.xs[1] - m.xs[0])))])
    assert novia(7.5, 5.0)              # inside
    assert novia(10.15, 5.0)            # centre outside, copper (0.175 radius) overlaps the area
    assert novia(7.5, 3.85)
    assert not novia(10.3, 5.0)         # clear of the area
    assert not novia(7.5, 3.6)

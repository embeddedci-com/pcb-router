# The neck-down rules pcb-router writes into .kicad_dru: a copper pour's own outline must not count as inside the
# courtyard (a pour over the part intersects it, and was filled at the neck-down clearance on the whole board),
# while a track or pad inside still keeps the neck-down clearance, also to the pour.
import json
import os
import subprocess

import pytest

from pcbroute import kicad
from pcbroute.neck import dru, not_zones
from tests.test_example import kicad_ok

needs_kicad = pytest.mark.skipif(not kicad_ok(), reason='needs KiCad')

REGION = {'ref': 'U1', 'box': [15.0, 15.0, 25.0, 25.0], 'w': 0.1, 'c': 0.1}
OLD = ('(version 1)\n(rule "pcbroute neck-down U1"\n  (condition "A.intersectsCourtyard(\'U1\') || B.intersectsCourtyard(\'U1\')")\n'
       '  (constraint track_width (min 0.1mm))\n  (constraint clearance (min 0.1mm)))\n'
       '(rule "own" (condition "A.NetClass == \'HV\'") (constraint clearance (min 0.5mm)))\n')


PER_ITEM = "(A.Type != 'Zone' && A.intersectsCourtyard('U1')) || (B.Type != 'Zone' && B.intersectsCourtyard('U1'))"


def test_a_zone_does_not_count_as_inside():
    t = dru([REGION, dict(REGION, ref='U2', area='pcbroute neck U2')])
    assert PER_ITEM in t
    assert "(A.Type != 'Zone' && A.intersectsArea('pcbroute neck U2')) || (B.Type != 'Zone' && B.intersectsArea('pcbroute neck U2'))" in t


def test_old_rules_are_fixed_and_the_users_kept():
    new = not_zones(OLD)
    assert PER_ITEM in new and '(rule "own" (condition "A.NetClass == \'HV\'")' in new
    assert not_zones(new) == new
    # the version that dropped every pair with a zone
    mid = OLD.replace('"A.intersectsCourtyard(\'U1\') || B.intersectsCourtyard(\'U1\')"',
                      '"(A.intersectsCourtyard(\'U1\') || B.intersectsCourtyard(\'U1\')) && A.Type != \'Zone\' && B.Type != \'Zone\'"')
    assert mid != OLD and not_zones(mid) == new
    assert dru([], OLD).count(PER_ITEM) == 1


BOARD = r'''
import pcbnew, sys
M = pcbnew.FromMM
b = pcbnew.BOARD(); b.SetCopperLayerCount(2)
def net(n):
    ni = pcbnew.NETINFO_ITEM(b, n); b.Add(ni); return ni
gnd, a, c = net('GND'), net('SIG_A'), net('SIG_B')
fp = pcbnew.FOOTPRINT(b); fp.SetFPID(pcbnew.LIB_ID('t', 'BGA')); fp.SetReference('U1'); fp.SetValue('x')
cy = pcbnew.PCB_SHAPE(fp); cy.SetShape(pcbnew.SHAPE_T_RECT); cy.SetLayer(pcbnew.F_CrtYd); cy.SetWidth(M(0.05))
cy.SetStart(pcbnew.VECTOR2I(M(-5), M(-5))); cy.SetEnd(pcbnew.VECTOR2I(M(5), M(5))); fp.Add(cy)
fp.SetPosition(pcbnew.VECTOR2I(M(20), M(20))); b.Add(fp)
for x0, y0, x1, y1 in [(0, 0, 40, 0), (40, 0, 40, 40), (40, 40, 0, 40), (0, 40, 0, 0)]:
    s = pcbnew.PCB_SHAPE(b); s.SetShape(pcbnew.SHAPE_T_SEGMENT); s.SetLayer(pcbnew.Edge_Cuts); s.SetWidth(M(0.1))
    s.SetStart(pcbnew.VECTOR2I(M(x0), M(y0))); s.SetEnd(pcbnew.VECTOR2I(M(x1), M(y1))); b.Add(s)
def trk(n, y, x0, x1):
    t = pcbnew.PCB_TRACK(b); t.SetStart(pcbnew.VECTOR2I(M(x0), M(y))); t.SetEnd(pcbnew.VECTOR2I(M(x1), M(y)))
    t.SetWidth(M(0.1)); t.SetLayer(pcbnew.F_Cu); t.SetNet(n); b.Add(t)
trk(a, 20, 17, 23)          # inside the courtyard
trk(c, 20.2, 17, 23)        # 0.1 mm from SIG_A: legal only with the neck-down clearance
trk(a, 30, 10, 30)          # outside the courtyard
z = pcbnew.ZONE(b); z.SetLayer(pcbnew.F_Cu); z.SetNet(gnd); z.SetLocalClearance(M(0.3)); z.SetMinThickness(M(0.1))
ol = z.Outline(); ol.NewOutline()
for x, y in [(1, 1), (39, 1), (39, 39), (1, 39)]:
    ol.Append(M(x), M(y))
b.Add(z)
pcbnew.SaveBoard(sys.argv[1], b)
'''

GAPS = r'''
import pcbnew, sys, json
b = pcbnew.LoadBoard(sys.argv[1])
pcbnew.ZONE_FILLER(b).Fill(b.Zones())
poly = list(b.Zones())[0].GetFilledPolysList(pcbnew.F_Cu)
out = {}
for t in b.GetTracks():
    s, e = t.GetStart(), t.GetEnd()
    d = min(poly.SquaredDistance(pcbnew.VECTOR2I((s.x * k + e.x * (10 - k)) // 10, s.y), False) for k in range(11)) ** 0.5
    out['%s %.1f' % (t.GetNetname(), pcbnew.ToMM(s.y))] = round(pcbnew.ToMM(d) - pcbnew.ToMM(t.GetWidth()) / 2, 3)
print(json.dumps(out))
'''


@needs_kicad
def test_a_pour_keeps_its_clearance_and_tracks_keep_the_neck_down(tmp_path):
    py, cli = kicad.require_python(None), kicad.require_cli(None)
    d = str(tmp_path)
    pcb = os.path.join(d, 't.kicad_pcb')
    open(os.path.join(d, 'mk.py'), 'w').write(BOARD); open(os.path.join(d, 'gaps.py'), 'w').write(GAPS)
    assert subprocess.run([py, os.path.join(d, 'mk.py'), pcb], capture_output=True).returncode == 0
    json.dump({'meta': {'filename': 't.kicad_pro', 'version': 3},
               'net_settings': {'classes': [{'name': 'Default', 'clearance': 0.2, 'track_width': 0.1, 'via_diameter': 0.6,
                                             'via_drill': 0.3, 'priority': 2147483647}], 'meta': {'version': 4}}},
              open(os.path.join(d, 't.kicad_pro'), 'w'))

    def gaps(rules):
        open(os.path.join(d, 't.kicad_dru'), 'w').write(rules)
        r = subprocess.run([py, os.path.join(d, 'gaps.py'), pcb], capture_output=True, text=True)
        return json.loads(r.stdout.strip().splitlines()[-1])

    def clearance_errors():
        j = os.path.join(d, 'drc.json')
        subprocess.run([cli, 'pcb', 'drc', '--refill-zones', '--format', 'json', '--severity-all', '-o', j, pcb], capture_output=True)
        return [v for v in json.load(open(j))['violations'] if v['type'] == 'clearance']

    # the old rule: the pour comes to 0.1 mm of every track, even far outside the courtyard
    assert max(gaps(OLD).values()) < 0.15
    # the rule pcb-router writes now: the pour keeps its own 0.3 mm from the track outside, and comes to the
    # neck-down clearance of the tracks inside the courtyard ...
    new = gaps(dru([REGION]))
    assert new['SIG_A 30.0'] > 0.29 and new['SIG_A 20.0'] < 0.15 and new['SIG_B 20.2'] < 0.15, new
    # ... and the two tracks 0.1 mm apart inside the courtyard still pass DRC on the neck-down clearance
    assert clearance_errors() == []
    os.remove(os.path.join(d, 't.kicad_dru'))
    assert len(clearance_errors()) == 1             # without the rule they are too close


def test_the_neck_width_is_a_floor_down_to_the_board_minimum():
    # issue #1: the rule asked for tracks of at least the region's width, so DRC flagged the narrower (legal)
    # tracks inside the courtyard: the floor is the board's minimum when that is lower
    w = dict(REGION, w=0.15)
    t = dru([w], min_track=0.1)
    assert '(constraint track_width (min 0.1mm))' in t and '(max ' not in t
    assert '(constraint clearance (min 0.1mm))' in t
    assert '(constraint track_width (min 0.15mm))' in dru([w], min_track=0.2)
    assert '(constraint track_width (min 0.15mm))' in dru([w])
    # no cap: a 0.3 mm power track that enters the courtyard is legal (a cap flagged hundreds on a BGA board)
    assert '(max ' not in dru([w], OLD, min_track=0.1)
    # rules written while the width was a cap are a floor again; the region's own old rule is written anew, once
    capped = OLD.replace('(min 0.1mm))\n  (constraint clearance', '(min 0.09mm) (max 0.1mm))\n  (constraint clearance')
    assert capped != OLD and '(constraint track_width (min 0.09mm))' in not_zones(capped)
    assert '(constraint track_width (min 0.1mm))' in not_zones(OLD.replace('(min 0.1mm))\n  (constraint clearance', '(max 0.1mm))\n  (constraint clearance'))
    assert '(constraint track_width (min 0.1mm))' in not_zones(OLD)
    t = dru([w], OLD, min_track=0.1)
    assert t.count('(rule "pcbroute neck-down U1"') == 1 and '(rule "own"' in t


def test_min_track_comes_from_fab_then_the_project(tmp_path):
    from pcbroute.neck import min_track
    pro = tmp_path / 'p.kicad_pro'
    classes = {'net_settings': {'classes': [{'name': 'Default', 'track_width': 0.2}, {'name': 'Fine', 'track_width': 0.12}]}}
    pro.write_text(json.dumps(dict(classes, board={'design_settings': {'rules': {'min_track_width': 0.09}}})))
    assert min_track({'project': str(pro), 'fab': {'min_track': 0.1}}) == 0.1
    assert min_track({'project': str(pro)}) == 0.09
    pro.write_text(json.dumps(dict(classes, board={'design_settings': {'rules': {'min_track_width': 0.0}}})))
    assert min_track({'project': str(pro)}) == 0.12
    assert min_track({'project': str(tmp_path / 'missing.kicad_pro')}) is None

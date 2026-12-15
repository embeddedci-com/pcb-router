# The placement and routing-hygiene layout rules (pcbroute/quality.py) on synthetic facts: no KiCad needed.
# Each answers a finding of a second review of an RF board: silkscreen off the edge and over pads, courtyards that
# overlap, tall parts next to a U.FL connector, tracks of many widths on one net, diff pairs not coupled or not
# length matched, and a routed board handed over with KiCad DRC errors.
import os

import pytest

from pcbroute import courtyard, layoutrules as LR, quality as Q

from tests.test_layoutrules import facts, pad, rect, trk


def fp(ref, x, y, s=0.5, side='F', value='', fpid='', crtyd=True, **kw):
    f = {'ref': ref, 'value': value, 'fpid': fpid, 'side': side, 'x': x, 'y': y, 'bbox': [x - s, y - s, x + s, y + s],
         'zone_connection': -1, 'crtyd': rect(x - s, y - s, x + s, y + s) if crtyd else [], 'models': [], 'fields': {}}
    f.update(kw)
    return f


def text(ref, txt, x, y, w=1.0, h=1.0, side='F', kind='reference', stroke=0.15):
    return {'ref': ref, 'side': side, 'text': txt, 'h': h, 'stroke': stroke, 'x': x, 'y': y,
            'bbox': [x - w / 2, y - h / 2, x + w / 2, y + h / 2], 'kind': kind}


def only(res, rule):
    return [f for f in res['flags'] if f['rule'] == rule]


def run(f, **kw):
    off = dict(fence=False, pads=False, silk=False, courtyard=False, mating=False, widths=False, diff_pairs=False,
               slivers=False, via_in_pad=False, via_pad=False, geometry=False, assembly=False)
    off.update(kw)
    return LR.check(f, {'layout_rules': off})


# --- silkscreen ------------------------------------------------------------------------------------------------------

def test_silk_off_the_edge_over_pads_and_too_small():
    f = facts(footprints=[fp('R1', 5, 5), fp('C1', 8, 5)])
    f['pads'] = [dict(pad('C1', '1', 'A', 8, 5, s=0.3), mask=[['F', [7.6, 4.6, 8.4, 5.4]]])]
    f['silk'] = [text('R1', 'R1', 5, 6.5),                           # fine
                 text('U9', 'U9', 19.8, 5),                          # half over the right edge (board is 20 wide)
                 text(None, 'LOGO', 30, 5, kind='board'),            # off the board
                 text('X1', 'X1', 8, 5.2),                           # over C1's mask opening
                 text('R2', 'R2', 3, 3, h=0.5, stroke=0.1)]          # too small
    res = run(f, silk={})
    t = [x['text'] for x in only(res, 'silk')]
    assert any('U9' in x and 'cropped' in x for x in t)
    assert any('LOGO' in x and 'off the board' in x for x in t)
    assert any('X1' in x and 'C1.1' in x for x in t)
    assert any('R2' in x and 'minimum' in x for x in t)
    assert not any('"R1"' in x for x in t)
    assert res['silk']['cropped'] == 2 and res['silk']['over_mask'] == 1 and res['silk']['small'] == 1


def test_user_facing_parts_need_a_label():
    f = facts(footprints=[fp('J1', 5, 5), fp('D3', 10, 5, fpid='LED_SMD:LED_0603'), fp('SW1', 15, 5), fp('R1', 3, 3)])
    f['silk'] = [text('J1', 'J1', 5, 6.5), text(None, 'RESET', 15, 7, w=3, kind='board')]
    res = run(f, silk={})
    assert res['silk']['unlabelled'] == ['D3']             # J1 shows its reference, SW1 has a text next to it
    assert run(f, silk={'skip_refs': ['^D3$']})['silk']['unlabelled'] == []


# --- courtyards ------------------------------------------------------------------------------------------------------

def test_courtyard_overlap_and_min_gap():
    f = facts(footprints=[fp('C1', 5, 5), fp('C2', 5.8, 5),           # overlap by 0.2 mm
                          fp('C3', 10, 5), fp('C4', 11.1, 5),         # 0.1 mm apart
                          fp('C5', 15, 5), fp('C6', 15.2, 5, side='B'),   # other side: fine
                          fp('C7', 3, 8, crtyd=False)])
    res = run(f, courtyard={})
    assert res['courtyard']['overlaps'] == [['C1', 'C2']]
    assert [x['severity'] for x in only(res, 'courtyard') if 'courtyards overlap' in x['text']] == ['error']
    assert res['courtyard']['missing'] == ['C7'] and res['courtyard']['close'] == []
    res = run(f, courtyard={'min_gap': 0.25})
    assert res['courtyard']['close'] == [['C3', 'C4']]


def test_courtyard_fixer_keeps_the_gap_when_there_is_room():
    from tests.test_courtyard import board
    plain = courtyard.moves(board(), [('J1', 'R1')])
    spaced = courtyard.moves(board(), [('J1', 'R1')], gap=0.2)
    assert plain[0]['ref'] == spaced[0]['ref'] == 'R1'
    assert spaced[0]['dx'] <= plain[0]['dx'] - 0.15                  # moved further left, 0.2 mm clear of J1
    # no room for the gap (a wall of parts on the left): it still clears the overlap
    b = board()
    b['footprints'].append({'ref': 'U2', 'x': 5.0, 'y': 10.0, 'rot': 0, 'side': 'F', 'crtyd': [4.0, 8.0, 6.9, 12.0], 'locked': True})
    mv = courtyard.moves(b, [('J1', 'R1')], gap=0.5, rotate=False)
    assert mv and mv[0]['ref'] == 'R1'


def test_pad_gap_by_net_and_allowed_overlaps():
    # C148 next to J11: GND to GND 0.10 mm (review); R8 next to J11: +3V3 to GND 0.18 mm (assembly risk)
    f = facts(footprints=[fp('J11', 5, 5, s=1.0), fp('C148', 6.8, 5, s=0.9), fp('R8', 5, 6.85, s=0.9), fp('C1', 12, 5),
                          fp('C2', 13.5, 5), fp('FID1', 12.3, 3, fpid='Fiducial:Fiducial_1mm')],
              min_clearance=0.1)
    f['pads'] = [pad('J11', '2', 'GND', 5.75, 5, s=0.15), pad('C148', '2', 'GND', 6.0, 5, s=0.05),
                 pad('J11', '3', 'GND', 5, 5.7, s=0.1), pad('R8', '1', '+3V3', 5, 6.0, s=0.1),
                 pad('C1', '1', 'A', 12.4, 5, s=0.2), pad('C2', '', '', 12.65, 5, s=0.1, layers=()),   # paste-only
                 pad('C1', '2', 'B', 12.3, 3.4, s=0.2), pad('FID1', '', '', 12.3, 3, s=0.3)]            # fiducial
    res = run(f, courtyard={})
    by = {tuple(g['refs']): g for g in res['courtyard']['pad_gaps']}
    assert set(by) == {('C148', 'J11'), ('J11', 'R8')}
    assert by[('C148', 'J11')]['same_net'] and not by[('J11', 'R8')]['same_net']
    fl = {tuple(x['refs']): x for x in res['flags'] if x['rule'] == 'pad_gap'}
    assert fl[('J11', 'R8')]['impact'] == 'assembly risk' and '+3V3' in fl[('J11', 'R8')]['text'] and 'GND' in fl[('J11', 'R8')]['text']
    assert fl[('C148', 'J11')]['impact'] == 'review' and fl[('C148', 'J11')]['severity'] == 'warning'
    ov = {tuple(x['refs']): x for x in only(res, 'courtyard') if 'overlap' in x['text']}
    assert ov[('C148', 'J11')]['impact'] == 'review' and 'GND' in ov[('C148', 'J11')]['text']
    assert ov[('J11', 'R8')]['impact'] == 'assembly risk'
    res = run(f, courtyard={'allow': [['C148', 'J1[0-9]']], 'pad_gap': 0.15})
    assert res['courtyard']['allowed'] == [['C148', 'J11']] and ['C148', 'J11'] not in res['courtyard']['overlaps']


def test_report_groups_by_impact():
    f = facts(footprints=[fp('J11', 5, 5, s=1.0), fp('R8', 5, 6.85, s=0.9)])
    f['pads'] = [pad('J11', '3', 'GND', 5, 5.7, s=0.1), pad('R8', '1', '+3V3', 5, 6.0, s=0.1)]
    f['silk'] = [text('U9', 'U9', 19.8, 5)]
    L = LR.report_lines(run(f, silk={}, courtyard={}))
    assert 'Assembly risk (2):' in L and 'Cosmetic or review (2):' in L
    assert L.index('Assembly risk (2):') < L.index('Cosmetic or review (2):')


# --- mating clearance ------------------------------------------------------------------------------------------------

def test_tall_parts_next_to_a_ufl(tmp_path):
    step = tmp_path / 'tall.step'
    step.write_text("ISO-10303-21;\nDATA;\n#1=CARTESIAN_POINT('',(-1.,-1.,0.));\n#2=CARTESIAN_POINT('',(1.,1.,2.5));\nENDSEC;\n")
    wrl = tmp_path / 'low.wrl'
    wrl.write_text('#VRML V2.0 utf8\nShape { geometry IndexedFaceSet { coord Coordinate { point [ -0.2 -0.2 0, 0.2 0.2 0.12 ] } } }\n')
    f = facts(board=str(tmp_path / 'b.kicad_pcb'), footprints=[
        fp('J5', 10, 5, value='U.FL', fpid='lib:U.FL_Hirose'),
        fp('L1', 12, 5, models=[{'file': '${KIPRJMOD}/tall.step', 'offset': [0, 0, 0], 'scale': [1, 1, 1], 'rotate': [0, 0, 0]}]),
        fp('C1', 10, 7, models=[{'file': '${KIPRJMOD}/low.wrl', 'offset': [0, 0, 0], 'scale': [1, 1, 1], 'rotate': [0, 0, 0]}]),
        fp('U1', 8, 5, fields={'Height': '1.6 mm'}),
        fp('Q1', 10, 3.2, models=[{'file': 'x/SOT-23_H1.2.step'}]),
        fp('T1', 10.5, 7),                                                  # unknown
        fp('FID1', 9, 6.5, fpid='Fiducial:Fiducial_1mm'),                   # flat, skipped
        fp('L9', 16, 5, fields={'Height': '3'})])                           # tall but far
    res = run(f, mating={})
    assert sorted(t[1] for t in res['mating']['tall']) == ['L1', 'U1']        # Q1 (1.2 mm) is under the 1.5 mm default
    assert res['mating']['heights']['L1'] == (2.5, '3D model')
    assert res['mating']['heights']['C1'][0] == pytest.approx(0.3048, abs=1e-3)       # VRML: 0.1 inch units
    assert res['mating']['unknown'] == [['J5', 'T1']]
    assert all(x['severity'] == 'error' for x in only(res, 'mating') if 'tall' in x['text'])


def test_mating_keepout_reaches_further_on_the_cable_side():
    f = facts(footprints=[fp('J5', 10, 5, value='U.FL', rot=90),
                          fp('U1', 10, 1.0, fields={'Height': '2'}),       # 3.5 mm from the courtyard, above the connector
                          fp('U2', 10, 9.0, fields={'Height': '2'})])      # the same distance below it
    assert not run(f, mating={})['mating']['tall']
    # cable along the footprint's +X; the part is turned 90 degrees, so the cable leaves upwards (-Y) on the board
    res = run(f, mating={'exit': {'J5': 0}})
    assert [t[1] for t in res['mating']['tall']] == ['U1'] and res['mating']['exit']['J5'] == 90.0
    assert 'cable side' in only(res, 'mating')[0]['text']
    assert [t[1] for t in run(f, mating={'exit_angle': 180})['mating']['tall']] == ['U2']


def test_model_rotation_and_paths(tmp_path):
    step = tmp_path / 'm.step'
    step.write_text("#1=CARTESIAN_POINT('',(0.,-3.,0.));\n#2=CARTESIAN_POINT('',(1.,3.,1.));\n")
    m = {'file': str(tmp_path / 'm.wrl'), 'offset': [0, 0, 0.5], 'scale': [1, 1, 1], 'rotate': [90, 0, 0]}
    assert Q.resolve_model(m['file']) == str(step)                          # .wrl asked, .step there
    assert Q.model_height(m) == pytest.approx(3.5)                          # turned on its side: y becomes height
    assert Q.resolve_model('${NO_SUCH_VAR}/x.step') is None
    box = tmp_path / 'box.wrl'
    box.write_text('#VRML V2.0 utf8\nTransform { translation 0 0 0.6339 children Shape { geometry Box { size 1.5 1.5 1.2677 } } }\n')
    assert Q.model_height({'file': str(box)}) == pytest.approx(3.22, abs=0.01)     # Box primitives (0.1 inch units)


# --- widths ----------------------------------------------------------------------------------------------------------

def test_one_width_per_net_except_neck_downs():
    f = facts(netclass={'A': 'PWR', 'B': 'PWR', 'C': 'PWR'}, class_widths={'PWR': {'track': 0.3, 'dp_width': 0.3, 'dp_gap': 0.2}})
    f['pads'] = [pad('U1', '1', 'A', 1, 5), pad('U1', '2', 'B', 1, 7), pad('U1', '3', 'C', 1, 3)]
    f['tracks'] = [trk('A', 'F.Cu', (1, 5), (1.4, 5), w=0.15), trk('A', 'F.Cu', (1.4, 5), (10, 5), w=0.3),   # neck at the pad: fine
                   trk('B', 'F.Cu', (1, 7), (7, 7), w=0.3), trk('B', 'F.Cu', (7, 7), (10, 7), w=0.5),       # two widths
                   trk('C', 'F.Cu', (1, 3), (10, 3), w=0.2)]                                                 # not the class's
    res = run(f, widths={})
    t = {x['net']: x['text'] for x in only(res, 'widths')}
    assert set(t) == {'B', 'C'}
    assert '2 track widths' in t['B'] and 'class says 0.3' in t['C']
    assert not run(f, widths={'max_changes': 1, 'skip_nets': ['^C$']})['flags']


# --- diff pairs ------------------------------------------------------------------------------------------------------

def pair_facts(gap_mid=0.2, extra_n=0.0):
    f = facts(netclass={'D_P': 'USB', 'D_N': 'USB'}, class_widths={'USB': {'track': 0.1, 'dp_width': 0.2, 'dp_gap': 0.2}})
    y_p, y_n = 5.0, 5.4                                 # 0.4 centre to centre: 0.2 edge gap at 0.2 wide
    f['tracks'] = [trk('D_P', 'F.Cu', (2, y_p), (12, y_p), w=0.2),
                   trk('D_N', 'F.Cu', (2, y_n), (6, y_n), w=0.2),
                   trk('D_N', 'F.Cu', (6, y_n), (6, y_p + 0.2 + gap_mid), w=0.2),
                   trk('D_N', 'F.Cu', (6, y_p + 0.2 + gap_mid), (9, y_p + 0.2 + gap_mid), w=0.2),
                   trk('D_N', 'F.Cu', (9, y_p + 0.2 + gap_mid), (9, y_n), w=0.2),
                   trk('D_N', 'F.Cu', (9, y_n), (12 + extra_n, y_n), w=0.2)]
    return f


def test_diff_pair_coupled_and_matched():
    res = run(pair_facts(), diff_pairs={})
    assert not only(res, 'diff_pairs')
    r = res['diff_pairs'][0]
    assert (r['p'], r['n']) == ('D_P', 'D_N') and r['skew'] < 0.01 and r['uncoupled'] < 0.3 and r['measured_gap'] == pytest.approx(0.2)


def test_diff_pair_spacing_not_held_and_skew():
    res = run(pair_facts(gap_mid=0.6, extra_n=1.0), diff_pairs={'max_uncoupled': 2.0, 'length_tol': 0.5})
    t = [x['text'] for x in only(res, 'diff_pairs')]
    assert any('not coupled' in x for x in t)            # 3 mm at a 0.6 mm gap, plus the jogs
    assert any('differ by' in x for x in t)              # N is 1.8 mm longer (the jog and the extra 1 mm)
    res = run(pair_facts(gap_mid=0.6), diff_pairs={'max_uncoupled': 5.0, 'length_tol': 1.0})
    assert not only(res, 'diff_pairs')


def test_diff_pair_width():
    f = pair_facts()
    f['tracks'][0]['w'] = 0.15
    assert any('pair width' in x['text'] for x in only(run(f, diff_pairs={}), 'diff_pairs'))


def test_diff_pairs_listed_by_hand():
    f = pair_facts()
    for t in f['tracks']:
        t['net'] = {'D_P': 'TXP', 'D_N': 'TXN'}[t['net']]
    f['netclass'] = {'TXP': 'USB', 'TXN': 'USB'}
    assert not run(f, diff_pairs={})['diff_pairs']
    assert run(f, diff_pairs={'pairs': [['TXP', 'TXN']]})['diff_pairs'][0]['p'] == 'TXP'


# --- the DRC gate ----------------------------------------------------------------------------------------------------

def test_drc_gate():
    d = {'violations': {'clearance': 2, 'silk_overlap': 5}, 'ours': {'shorting_items': 1}, 'pre': {'clearance': 2},
         'open_ends': 2, 'unconnected_real': 3, 'unconnected_nets': ['/a/X', 'Y']}
    ordinary = {'drc_gate': {'strict': False}}
    g = Q.gate(d, ordinary)
    assert not g['passed'] and g['failures'] == ['1 shorting_items from our copper'] and g['exit_code'] == 3
    assert any('unconnected (X, Y)' in x for x in g['open'])
    clean = dict(d, ours={})
    assert Q.gate(clean, ordinary)['passed']
    assert not Q.gate(clean, {'drc_gate': {'strict': False, 'unconnected': True}})['passed']
    assert Q.gate(d, {'drc_gate': False}) is None
    assert not Q.gate(None)['passed']


def test_drc_gate_strict_profile(tmp_path):
    from pcbroute import drc as D
    pro = tmp_path / 'b.kicad_pro'
    pro.write_text('{"board": {"design_settings": {"rule_severities": {"silk_edge_clearance": "ignore", '
                   '"track_dangling": "warning", "missing_courtyard": "ignore"}}}}')
    assert D.ignored(str(pro)) == ['missing_courtyard', 'silk_edge_clearance']
    assert D.STRICT['track_dangling'] == 'error' and D.STRICT['silk_edge_clearance'] == 'error'

    def v(t, desc, x=1.0, y=2.0):
        return {'type': t, 'items': [{'description': desc, 'pos': {'x': x, 'y': y}}]}
    d = {'violations': {}, 'ours': {}, 'pre': {}, 'open_ends': 0, 'unconnected_real': 1, 'unconnected_nets': ['/SPI_CS']}
    strict = {'violations': {'track_dangling': 2, 'silk_edge_clearance': 3},
              'items': [v('track_dangling', 'Track [GND] on F.Cu, length 0.67 mm'),
                        v('track_dangling', 'Track [/SPI_CS] on B.Cu, length 0.10 mm'),
                        v('silk_edge_clearance', 'Text "U3" on F.Silkscreen')]}
    g = Q.gate(d, None, strict, D.ignored(str(pro)))
    assert not g['passed'] and g['failures'] == ['1 track_dangling (first: GND at 1.00, 2.00)']   # a stub on a routed net
    assert g['open'][0] == '1 dangling ends of partial routes'                                  # SPI_CS is still open
    assert g['strict']['silk_edge_clearance'] == 3 and g['ignored'] == ['missing_courtyard', 'silk_edge_clearance']
    strict['items'] = strict['items'][1:]
    assert Q.gate(d, None, strict)['passed']


def test_report_lines_mention_the_new_checks():
    f = facts(footprints=[fp('C1', 5, 5), fp('C2', 5.8, 5)])
    f['silk'] = [text('U9', 'U9', 19.8, 5)]
    L = '\n'.join(LR.report_lines(run(f, silk={}, courtyard={})))
    assert 'Courtyards: 1 overlap' in L and 'Silkscreen: 1 texts, 1 off the board edge' in L

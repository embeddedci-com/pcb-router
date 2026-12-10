# The layout rules (pcbroute/layoutrules.py, fence.py, Router.set_net_rules) on synthetic boards: no KiCad needed.
# Each rule answers one finding of an outside review of an RF board: other nets in the RF end (regions), data lines
# over split planes (reference), no via fence along RF lines (fence), TX and RX baluns close together with nothing
# between (groups), RF ground pads on thermal reliefs (pads).
import json

import numpy as np
import pytest

from pcbroute import fence as FN, layoutrules as LR
from pcbroute.model import Model
from pcbroute.router import Router
from pcbroute.rules import Rules

LAYERS = ['F.Cu', 'In1.Cu', 'In2.Cu', 'B.Cu']
W, H = 20.0, 10.0


def rect(x0, y0, x1, y1):
    return [[[x0, y0], [x1, y0], [x1, y1], [x0, y1]]]


def zone(net, layer, x0, y0, x1, y1, conn=2, prio=0):
    return {'net': net, 'name': net, 'layer': layer, 'priority': prio, 'outline': [rect(x0, y0, x1, y1)],
            'fill': [rect(x0, y0, x1, y1)], 'pad_connection': conn}


def trk(net, layer, a, b, w=0.1):
    return {'net': net, 'layer': layer, 'a': list(a), 'b': list(b), 'w': w}


def pad(ref, n, net, x, y, s=0.2, layers=('F.Cu',), conn=-1, through=False):
    return {'ref': ref, 'n': n, 'net': net, 'x': x, 'y': y, 'bbox': [x - s, y - s, x + s, y + s], 'through': through,
            'layers': list(layers), 'zone_connection': conn}


def part(ref, x, y, s=0.5, conn=-1):
    return {'ref': ref, 'value': '', 'side': 'F', 'x': x, 'y': y, 'bbox': [x - s, y - s, x + s, y + s], 'zone_connection': conn}


def facts(**kw):
    f = {'layers': LAYERS, 'tracks': [], 'vias': [], 'pads': [], 'footprints': [], 'zones': [], 'rule_areas': [],
         'netclass': {}, 'outline': [rect(0, 0, W, H)], 'clearance': {}, 'via': [0.35, 0.2], 'min_clearance': 0.1,
         'hole_to_hole': 0.25, 'edge_clearance': 0.3}
    f.update(kw)
    return f


def rules(**kw):
    return {'layout_rules': kw}


def flags(res, rule=None):
    return [f for f in res['flags'] if rule is None or f['rule'] == rule]


# --- settings ------------------------------------------------------------------------------------------------------

def test_settings_defaults_and_off():
    S = LR.settings({})
    assert S['fence']['pitch'] == 1.0 and S['pads']['want'] == 'solid' and S['regions'] == []
    assert LR.settings({'layout_rules': False}) is None
    assert LR.settings({'layout_rules': {'fence': False}})['fence'] is False
    rf = LR.rf_sel(S)
    for c in ('RF', 'RF_50', 'RF_DIFF', 'RF_LOOP_100', 'LORA_RF'):
        assert rf('n', c), c
    for c in ('Default', 'PWR', 'RFFE_CTRL', 'SURF'):
        assert not rf('n', c), c
    sel = LR.Sel(['AD_*'], ['^/PPS'])
    assert sel('/x', 'AD_DATA') and sel('/PPS_IN', 'Default') and not sel('/x', 'Default')


# --- regions -------------------------------------------------------------------------------------------------------

def test_region_flags_other_nets_and_lets_rf_and_ground_in():
    f = facts(netclass={'/RF1': 'RF_50', 'GND': 'PWR', '/PPS_IN': 'Default', '+3V3': 'PWR', '+1V3': 'PWR'},
              tracks=[trk('/RF1', 'F.Cu', (1, 1), (8, 1)), trk('GND', 'F.Cu', (1, 2), (8, 2)),
                      trk('/PPS_IN', 'In2.Cu', (2, 3), (12, 3)),       # 6 mm inside the region (x < 8)
                      trk('+3V3', 'B.Cu', (9, 5), (15, 5)),            # outside
                      trk('+1V3', 'B.Cu', (1, 6), (4, 6))],            # allowed by name
              vias=[{'net': '/PPS_IN', 'x': 2, 'y': 3, 'r': 0.175}],
              zones=[zone('+3V3', 'B.Cu', 6, 7, 10, 9)],               # 2 x 2 mm inside
              pads=[pad('U4', '1', '/PPS_IN', 3, 8), pad('U4', '2', 'GND', 3.5, 8)],
              footprints=[part('U4', 3.2, 8)])
    res = LR.check(f, rules(regions=[{'name': 'RF end', 'box': [0, 0, 8, 10], 'allow_nets': ['^GND$', r'^\+1V3']}],
                            fence=False, pads=False))
    txt = '\n'.join(x['text'] for x in flags(res))
    assert 'PPS_IN (class Default) runs 6.0 mm on In2.Cu inside RF end' in txt
    assert '1 via(s) of PPS_IN' in txt
    assert '+3V3 fill (class PWR) covers 4.0 mm2' in txt
    assert 'part U4 sits inside RF end' in txt
    assert 'RF1' not in txt and 'GND' not in txt.replace('(class', '') and '+1V3' not in txt
    reg = res['regions'][0]
    assert {t['net'] for t in reg['tracks']} == {'/PPS_IN'}


def test_region_from_a_rule_area_and_errors():
    f = facts(rule_areas=[{'name': 'analog', 'layers': LAYERS, 'pts': [rect(0, 0, 5, 5)], 'no': []}],
              tracks=[trk('/D0', 'F.Cu', (1, 1), (3, 1))], netclass={'/D0': 'Default'})
    res = LR.check(f, rules(regions=[{'name': 'a', 'rule_area': 'analog', 'allow_classes': ['ANALOG']}], fence=False, pads=False))
    assert len(flags(res, 'region')) == 1
    with pytest.raises(ValueError):
        LR.check(f, rules(regions=[{'name': 'a', 'rule_area': 'nope'}]))
    with pytest.raises(ValueError):
        LR.check(f, rules(regions=[{'name': 'a'}]))


# --- reference -----------------------------------------------------------------------------------------------------

def split_board():
    """In1 under F.Cu: GND on the left (x < 10), the +1V8 island on the right; In2 above B.Cu: solid GND"""
    return facts(netclass={'/D0': 'AD_DATA', '/D1': 'AD_DATA', 'GND': 'PWR', '+1V8': 'PWR'},
                 zones=[zone('GND', 'In1.Cu', 0, 0, 10, H), zone('+1V8', 'In1.Cu', 10.2, 0, W, H, prio=1),
                        zone('GND', 'In2.Cu', 0, 0, W, H)],
                 tracks=[trk('/D0', 'F.Cu', (2, 5), (18, 5)),                # crosses GND | gap | +1V8
                         trk('/D1', 'B.Cu', (2, 7), (18, 7))])               # over solid GND all the way


def test_reference_finds_the_split_and_suggests_a_stitching_cap():
    res = LR.check(split_board(), rules(reference=[{'classes': ['AD_DATA']}], fence=False, pads=False))
    fl = flags(res, 'reference')
    assert fl and all(x['net'] == '/D0' for x in fl)
    txt = '\n'.join(x['text'] for x in fl)
    assert 'over +1V8 (In1.Cu), not ground' in txt and 'stitching cap GND-+1V8' in txt
    assert 'crosses a plane edge on In1.Cu (GND | no copper)' in txt
    lay = res['reference_layers']
    assert lay['F.Cu']['pct'] > 40 and lay['B.Cu']['unreferenced_mm'] == 0
    assert res['reference_ground_layers']['B.Cu'] == ['In2.Cu']        # In2 is solid GND, In1 is split
    assert res['reference_ground_layers']['F.Cu'] == []


def test_reference_both_sides_and_held_crossings():
    # a stripline on In2 between a split In1 and solid GND on B.Cu: 'either' passes it, 'both' does not, and its
    # crossings of the split are listed as held (the solid plane carries the return current)
    f = split_board()
    f['zones'] = [zone('GND', 'In1.Cu', 0, 0, 10, H), zone('+1V8', 'In1.Cu', 10.2, 0, W, H, prio=1),
                  zone('GND', 'B.Cu', 0, 0, W, H)]
    f['tracks'] = [trk('/D0', 'In2.Cu', (2, 5), (18, 5))]
    either = LR.check(f, rules(reference=[{'classes': ['AD_DATA']}], fence=False, pads=False))
    assert not flags(either) and all(x['held'] for x in either['reference'] if x['kind'] == 'crossing')
    assert any(x['kind'] == 'crossing' for x in either['reference'])
    both = LR.check(f, rules(reference=[{'classes': ['AD_DATA'], 'need': 'both'}], fence=False, pads=False))
    assert both['reference_layers']['In2.Cu']['pct'] > 40 and flags(both, 'reference')


def test_reference_skips_parts_and_own_vias():
    f = split_board()
    f['tracks'] = [trk('/D0', 'F.Cu', (12, 5), (18, 5))]             # all over +1V8
    f['footprints'] = [part('U1', 15, 5, s=4)]
    res = LR.check(f, rules(reference=[{'classes': ['AD_DATA'], 'skip_parts': ['U1'], 'skip_margin': 0}], fence=False, pads=False))
    assert not flags(res)
    f['footprints'] = []
    f['vias'] = [{'net': '/D0', 'x': 12, 'y': 5, 'r': 0.2}]
    f['tracks'] = [trk('/D0', 'F.Cu', (12, 5), (12.4, 5))]           # only the stretch into its own via
    assert not flags(LR.check(f, rules(reference=[{'classes': ['AD_DATA']}], fence=False, pads=False)))


# --- fence and groups ----------------------------------------------------------------------------------------------

def rf_board(vias=()):
    return facts(netclass={'/RF1': 'RF_50', 'GND': 'PWR', '/X': 'Default'}, clearance={'/RF1': 0.2, 'GND': 0.1, '/X': 0.1},
                 tracks=[trk('/RF1', 'F.Cu', (2, 5), (14, 5), w=0.3)],
                 zones=[zone('GND', 'In1.Cu', 0, 0, W, H), zone('GND', 'F.Cu', 0, 0, W, H)],
                 vias=[{'net': 'GND', 'x': x, 'y': y, 'r': 0.175} for x, y in vias])


def test_fence_check_and_plan():
    res = LR.check(rf_board(), rules(pads=False))
    fl = flags(res, 'fence')
    assert len(fl) == 1 and '12.0 of 12.0 mm' in fl[0]['text']
    p = FN.plan(rf_board(), rules())
    assert p['net'] == 'GND' and len(p['vias']) >= 20                  # both sides, every mm
    ys = {round(v['y'], 2) for v in p['vias']}
    assert len(ys) == 2 and all(abs(y - 5) >= 0.15 + 0.2 + 0.175 for y in ys)
    # the planned fence passes the check
    fenced = rf_board([(v['x'], v['y']) for v in p['vias']])
    assert not flags(LR.check(fenced, rules(pads=False)), 'fence')
    # nothing placed on top of another net's track (all layers: through vias), nor next to a ground via already there
    f = rf_board([(8, 5.6)])
    f['tracks'].append(trk('/X', 'B.Cu', (2, 4.4), (14, 4.4)))
    p = FN.plan(f, rules())
    assert all(v['y'] > 5 for v in p['vias'])
    assert not any(abs(v['x'] - 8) < 0.5 for v in p['vias'])



def test_fence_keeps_the_whole_via_out_of_a_no_via_area():
    ys = {round(v['y'], 3) for v in FN.plan(rf_board(), rules())['vias']}
    top = max(ys)
    # an area that starts just past the top row's via centres: those vias would reach into it
    f = rf_board()
    f['rule_areas'] = [{'name': 'NV', 'layers': LAYERS, 'pts': [rect(0, top + 0.1, W, top + 1.0)], 'no': ['vias']}]
    p = FN.plan(f, rules())
    assert p['vias'] and all(v['y'] + 0.175 <= top + 0.1 or v['y'] - 0.175 >= top + 1.0 for v in p['vias'])


def test_groups():
    f = facts(pads=[pad('T3', '1', '/TX', 2, 2), pad('T1', '1', '/RX', 5, 2), pad('T1', '2', 'GND', 4, 2)],
              netclass={'/TX': 'RF_50', '/RX': 'RF_50', 'GND': 'PWR'})
    g = {'sets': {'TX': {'refs': ['T3']}, 'RX': {'refs': ['T1']}}, 'min_gap': 5.0}
    res = LR.check(f, rules(groups=g, fence=False, pads=False))
    fl = flags(res, 'groups')
    assert len(fl) == 1 and fl[0]['severity'] == 'error' and 'nothing between them' in fl[0]['text']
    f['vias'] = [{'net': 'GND', 'x': 3.5, 'y': 2, 'r': 0.175}]
    fl = flags(LR.check(f, rules(groups=g, fence=False, pads=False)), 'groups')
    assert fl[0]['severity'] == 'warning'
    g['min_gap'] = 2.0
    assert not flags(LR.check(f, rules(groups=g, fence=False, pads=False)), 'groups')


# --- pads ----------------------------------------------------------------------------------------------------------

def test_rf_ground_pads_solid():
    assert LR.effective_connection(-1, -1, 1) == 1 and LR.effective_connection(2, 1, 1) == 2 and LR.effective_connection(-1, 2, 1) == 2
    f = facts(netclass={'/RF1': 'RF_50', 'GND': 'PWR', '/X': 'Default'},
              zones=[zone('GND', 'F.Cu', 0, 0, W, H, conn=1)],               # the zone: thermal reliefs
              pads=[pad('J7', '1', '/RF1', 1, 1), pad('J7', '2', 'GND', 2, 1),        # thermal (from the zone)
                    pad('T1', '1', '/RF1', 5, 1), pad('T1', '2', 'GND', 6, 1, conn=2),  # solid on the pad
                    pad('D4', '1', '/RF1', 8, 1), pad('D4', '2', 'GND', 9, 1),         # solid on the footprint
                    pad('R1', '1', '/X', 12, 1), pad('R1', '2', 'GND', 13, 1)],        # not an RF part
              footprints=[part('J7', 1.5, 1), part('T1', 5.5, 1), part('D4', 8.5, 1, conn=2), part('R1', 12.5, 1)])
    res = LR.check(f, rules(fence=False))
    assert [x['ref'] for x in flags(res, 'pads')] == ['J7']
    assert res['pads']['checked'] == 3


# --- the router side -----------------------------------------------------------------------------------------------

def router_board(tmp_path):
    pro = {'net_settings': {'classes': [{'name': 'Default', 'clearance': 0.1, 'track_width': 0.1},
                                        {'name': 'RF_50', 'clearance': 0.2, 'track_width': 0.3},
                                        {'name': 'AD_DATA', 'clearance': 0.1, 'track_width': 0.1}],
                            'netclass_patterns': [{'pattern': '/RF*', 'netclass': 'RF_50'}, {'pattern': '/D*', 'netclass': 'AD_DATA'}]},
           'board': {'design_settings': {'rules': {'min_clearance': 0.1, 'min_hole_clearance': 0.2, 'min_hole_to_hole': 0.25,
                                                   'min_copper_edge_clearance': 0.3}}}}
    (tmp_path / 'b.kicad_pro').write_text(json.dumps(pro))
    full = [[0, 0], [W, 0], [W, H], [0, H]]
    b = {'layers': LAYERS, 'edge': [0, 0, W, H], 'outline': [full], 'pads': [
        {'ref': 'U1', 'n': '1', 'net': '/D0', 'x': 1, 'y': 5, 'side': 'F', 'th': False, 'layers': ['F.Cu'], 'fn': '', 'type': ''},
        {'ref': 'J1', 'n': '1', 'net': '/X', 'x': 19, 'y': 5, 'side': 'F', 'th': False, 'layers': ['F.Cu'], 'fn': '', 'type': ''}],
         'shapes': {L: [] for L in LAYERS},
         'zones': [{'layers': ['In1.Cu'], 'net': 'GND', 'name': 'GND', 'pts': [[[0, 0], [10, 0], [10, H], [0, H]]], 'priority': 0},
                   {'layers': ['In1.Cu'], 'net': '+1V8', 'name': '+1V8', 'pts': [[[10.2, 0], [W, 0], [W, H], [10.2, H]]], 'priority': 1},
                   {'layers': ['In2.Cu'], 'net': 'GND', 'name': 'GND', 'pts': [full], 'priority': 0}],
         'keepouts': [], 'footprints': []}
    b['shapes']['F.Cu'].append({'k': 'seg', 'a': [2, 1], 'b': [14, 1], 'r': 0.15, 'net': '/RF1', 'ref': 'trk'})
    R = Rules(str(tmp_path / 'b.kicad_pro'))
    m = Model(b, R, ['F.Cu', 'B.Cu'], [0, 0, W, H], 0.1, (0.35, 0.2))
    return b, R, Router(m, [0, 0, W, H], ['F.Cu', 'B.Cu'])


def at(r, x, y):
    """the router's fine-grid index of (x, y)"""
    m = r.m
    return int(round((y - m.ys[2 * r.cj0]) / m.FG)), int(round((x - m.xs[2 * r.ci0]) / m.FG))


def test_router_masks_follow_the_rules(tmp_path):
    b, R, r = router_board(tmp_path)
    cfg = rules(regions=[{'name': 'RF end', 'box': [12, 6, W, H]}],
                reference=[{'classes': ['AD_DATA'], 'mode': 'require'}])
    rr = LR.router_rules(cfg, b, R.netclass, ['/D0', '/X', '/RF1', 'GND'], ['F.Cu', 'B.Cu'], width=R.width)
    assert set(rr) == {'/D0', '/X'}           # the RF net and ground: no rules
    r.set_net_rules(rr)
    fx, fd, frf = r.fb('/X'), r.fb('/D0'), r.fb('/RF1')
    k = r.li['F.Cu']; kb = r.li['B.Cu']
    j, i = at(r, 16, 8)                       # in the RF end
    assert not fx[k, j, i] and not fx[kb, j, i] and frf[k, j, i]
    j, i = at(r, 15, 4)                       # F.Cu over the +1V8 island (In1), B.Cu over GND (In2)
    assert not fd[k, j, i] and fd[kb, j, i] and fx[k, j, i]
    j, i = at(r, 5, 4)                        # F.Cu over In1 GND
    assert fd[k, j, i]
    j, i = at(r, 8, 1.6)                      # the fence strip along the RF track: other nets keep out
    assert not fx[k, j, i] and not fx[kb, j, i]
    vm = r.viamask('/X')
    cj, ci = j // 2, i // 2
    assert not vm[cj, ci]
    # 'prefer': a cost instead of a keep-out
    b, R, r = router_board(tmp_path)
    cfg = rules(reference=[{'classes': ['AD_DATA'], 'mode': 'prefer', 'cost': 7.0}], fence=False)
    r.set_net_rules(LR.router_rules(cfg, b, R.netclass, ['/D0'], ['F.Cu', 'B.Cu']))
    j, i = at(r, 15, 4)
    assert r.fb('/D0')[k, j, i] and r.net_extra['/D0'][k, j // 2, i // 2] == pytest.approx(7.0)
    assert r.net_extra['/D0'][kb, j // 2, i // 2] == 0


def test_router_routes_around_a_region(tmp_path):
    b, R, r = router_board(tmp_path)
    for n in ('/X',):
        r.set_net(n, 0.1, ['F.Cu'], False)
    cfg = rules(regions=[{'name': 'block', 'box': [8, 3, 12, H]}], fence=False)
    r.set_net_rules(LR.router_rules(cfg, b, R.netclass, ['/X'], ['F.Cu', 'B.Cu'], width=R.width))
    p = r.astar('/X', [('F.Cu', 3, 6)], [('F.Cu', 17, 6)], 1.0)
    assert p is not None and len(p)
    cells = np.asarray(p).reshape(-1, 3)
    xs, ys = r.Xg[cells[:, 1], cells[:, 2]], r.Yg[cells[:, 1], cells[:, 2]]
    assert not ((xs >= 8 - 0.05) & (xs <= 12 + 0.05) & (ys >= 3 - 0.05)).any()      # the track's copper stays out
    assert ys.min() < 3                       # it went round below the block


def test_stage_applies_the_layout_rules(tmp_path):
    """a stage (Ctx) of the mini BGA board with layout_rules: its signal nets get the region keep-out, ground does not,
    and the routes it finds stay out of the region"""
    from tests.test_miniboard import build
    from pcbroute.stage import Ctx, run_scenario
    cfg, b = build(tmp_path)
    cfg['layout_rules'] = {'regions': [{'name': 'quiet', 'box': [8.5, 6.5, 11.0, 10.0]}], 'fence': False}
    st = {'name': 'sig', 'nets': {'match': ['^S\\d$']}, 'rip_stage_nets': False, 'groups': [], 'layers': ['F.Cu', 'In2.Cu', 'B.Cu'],
          'vias': 'all', 'init': ['keep'], 'seeds': [1], 'iters': 20, 'reserve': []}
    ctx = Ctx(cfg, st, [])
    assert set(ctx.r.net_forbid) >= {'S0', 'S1'} and 'GND' not in ctx.r.net_forbid
    res = run_scenario(cfg, st, [], 'keep', 1)
    segs = [(a, bb) for n, ss in res['segs'].items() for L, a, bb in ss]
    assert segs
    for a, bb in segs:
        for t in np.linspace(0, 1, 11):
            x = a[0] + (bb[0] - a[0]) * t; y = a[1] + (bb[1] - a[1]) * t
            assert not (8.5 <= x <= 11.0 and 6.5 <= y <= 10.0), (x, y)


def test_a_net_with_a_pad_in_the_region_pays_instead(tmp_path):
    b, R, r = router_board(tmp_path)
    b['pads'].append({'ref': 'U4', 'n': '1', 'net': '/X', 'x': 16, 'y': 8, 'side': 'F', 'th': False, 'layers': ['F.Cu'], 'fn': '', 'type': ''})
    rr = LR.router_rules(rules(regions=[{'name': 'RF end', 'box': [12, 6, W, H], 'cost': 9.0}], fence=False), b, R.netclass,
                         ['/X'], ['F.Cu', 'B.Cu'], width=R.width)
    assert [c for _, _, c in rr['/X']] == [9.0]
    r.set_net_rules(rr)
    j, i = at(r, 15, 8)
    assert r.fb('/X')[0, j, i] and r.net_extra['/X'][0, j // 2, i // 2] == pytest.approx(9.0)

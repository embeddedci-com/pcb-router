# Electrical awareness in the router (pcbroute/emaware.py): reference planes, widths, the crosstalk evaluation
# against the closed form, and the routing loop moving a victim away from a fast aggressor.
import json, math

import numpy as np
import pytest

from pcbroute import emaware as EA, emodel as E
from pcbroute.nets import is_power
from pcbroute.rules import Rules
from pcbroute.model import Model
from pcbroute.router import Router

LAYERS = ['F.Cu', 'In1.Cu', 'In2.Cu', 'B.Cu']
STACK = E.Stackup([
    {'name': 'F.Cu', 'kind': 'copper', 't': 0.035},
    {'name': 'd1', 'kind': 'dielectric', 't': 0.1, 'er': 4.2},
    {'name': 'In1.Cu', 'kind': 'copper', 't': 0.0175},
    {'name': 'd2', 'kind': 'dielectric', 't': 1.2, 'er': 4.5},
    {'name': 'In2.Cu', 'kind': 'copper', 't': 0.0175},
    {'name': 'd3', 'kind': 'dielectric', 't': 0.1, 'er': 4.2},
    {'name': 'B.Cu', 'kind': 'copper', 't': 0.035}], None, 'test')
W, H = 20.0, 10.0
FULL = [[0, 0], [W, 0], [W, H], [0, H]]


def board(slot=None, tracks=()):
    """a 4-layer board: GND on In1 (with a slot cut out when given), +3V3 on In2; tracks: (net, layer, a, b, w)"""
    gnd = [FULL] if slot is None else [[[0, 0], [W, 0], [W, slot[1]], [0, slot[1]]], [[0, slot[3]], [W, slot[3]], [W, H], [0, H]],
                                       [[0, slot[1]], [slot[0], slot[1]], [slot[0], slot[3]], [0, slot[3]]],
                                       [[slot[2], slot[1]], [W, slot[1]], [W, slot[3]], [slot[2], slot[3]]]]
    shapes = {L: [] for L in LAYERS}
    for n, L, a, b, w in tracks:
        shapes[L].append({'k': 'seg', 'a': list(a), 'b': list(b), 'r': w / 2, 'net': n, 'ref': 'trk'})
    return {'layers': LAYERS, 'shapes': shapes, 'pads': [], 'keepouts': [], 'footprints': [],
            'zones': [{'layers': ['In1.Cu'], 'net': 'GND', 'name': 'GND', 'pts': gnd, 'priority': 0},
                      {'layers': ['In2.Cu'], 'net': '+3V3', 'name': '3V3', 'pts': [FULL], 'priority': 0}],
            'outline': [FULL]}


def planes(b, g=0.05):
    return EA.Planes(b, STACK, 0.0, 0.0, g, int(H / g) + 1, int(W / g) + 1, is_power)


def test_planes_and_lines():
    P = planes(board(slot=(8, 2, 12, 8)))
    assert P.nominal('F.Cu') == ('In1.Cu', None) and P.nominal('B.Cu') == (None, 'In2.Cu')
    assert P.nominal('In2.Cu') == (None, 'In1.Cu')          # B.Cu holds no plane
    ln = P.line('F.Cu')
    assert ln.kind == 'microstrip' and ln.h1 == pytest.approx(0.1)
    gap = P.gap('F.Cu')
    j, i = P.ij(10, 5)
    assert gap[j, i] and not gap[P.ij(3, 5)]
    # over the slot the next plane down is In2, 1.3 mm away
    assert P.height('F.Cu')[j, i] == pytest.approx(1.3) and P.height('F.Cu')[P.ij(3, 5)] == pytest.approx(0.1)


def test_track_cuts_plane():
    """another net's track on the plane layer splits it"""
    P = planes(board(tracks=[('SIG', 'In1.Cu', (10, 0.5), (10, 9.5), 0.2)]))
    assert P.gap('F.Cu')[P.ij(10, 5)] and not P.gap('F.Cu')[P.ij(10.5, 5)]


def test_layer_widths():
    s = EA.settings({'electrical': {'classes': [{'nets': '^D', 'z0': 50}, {'nets': '^PWR', 'current_a': 2.0}]}})
    cl = EA.Classes(s)
    P = planes(board())
    wl = EA.layer_widths(s, cl, P, 'D0', ['F.Cu', 'B.Cu'])
    assert abs(P.line('F.Cu').z0(wl['F.Cu'])[0] - 50) < 0.2 and 0.15 < wl['F.Cu'] < 0.25
    assert EA.layer_widths(s, cl, P, 'X', ['F.Cu']) == {}
    assert EA.layer_widths(s, cl, P, 'PWR', ['F.Cu'])['F.Cu'] == pytest.approx(E.ipc2152_width(2.0, 0.035), abs=1e-3)
    # from a stack-up alone (no planes known): planes on every next layer
    assert EA.layer_widths(s, cl, STACK, 'D0', ['F.Cu'])['F.Cu'] == pytest.approx(wl['F.Cu'], rel=1e-3)


def test_crosstalk_matches_closed_form():
    """two parallel 15 mm tracks: the grid evaluation gives the closed form's NEXT / FEXT"""
    w = 0.18; d = 0.4
    b = board(tracks=[('A', 'F.Cu', (2, 5), (17, 5), w), ('V', 'F.Cu', (2, 5 + d), (17, 5 + d), w)])
    P = planes(b)
    s = EA.settings({'electrical': {'classes': [{'nets': '^V$', 'xtalk': 0.05}, {'nets': '^A$', 'rise_ns': 0.5}]}})
    cl = EA.Classes(s)
    G = EA.geoms_from_board(b, P)
    assert G['V'].length == pytest.approx(15, rel=1e-6)
    ev = EA.evaluate(G, P, s, cl, nets=['V'])['V']
    nx, fx = E.crosstalk(P.line('F.Cu'), w, d, 15.0, 0.5e-9)
    assert ev['aggressor'] == 'A'
    assert ev['xtalk_next'] == pytest.approx(nx, rel=0.1) and ev['xtalk_fext'] == pytest.approx(fx, rel=0.1)
    assert ev['coupled_mm'] == pytest.approx(15, rel=0.05) and not ev['return_breaks']
    assert ev['loop_mm2'] == pytest.approx(15 * 0.1, rel=0.05)
    assert ev['r_mohm'] == pytest.approx(1e3 * E.r_dc(15, w, 0.035), rel=0.01)


def test_return_path_gap_and_via():
    b = board(slot=(8, 2, 12, 8), tracks=[('V', 'F.Cu', (2, 5), (17, 5), 0.15)])
    P = planes(b)
    s = EA.settings({'electrical': {'classes': [{'nets': '^V$'}]}})
    G = EA.geoms_from_board(b, P)
    ev = EA.evaluate(G, P, s, EA.Classes(s), nets=['V'])['V']
    gaps = [x for x in ev['return_breaks'] if x['kind'] == 'gap']
    assert len(gaps) == 1 and gaps[0]['mm'] == pytest.approx(4, abs=0.15)
    assert ev['unreferenced_mm'] == pytest.approx(4, abs=0.15)
    # a via from F.Cu (over GND) to B.Cu (over +3V3) cannot be bridged by a GND via
    g = EA.Geom(); g.cells = {'F.Cu': (np.array([100]), np.array([100]), np.array([0.05])),
                             'B.Cu': (np.array([100]), np.array([101]), np.array([0.05]))}
    g.w = {'F.Cu': 0.15, 'B.Cu': 0.15}; g.vias = [(100, 100, {'F.Cu', 'B.Cu'})]
    brk, area, _ = EA.return_path(g, planes(board()), {}, 1.0)
    assert [x['kind'] for x in brk] == ['via']
    near = {'GND': np.array([[100, 104]])}
    assert EA.return_path(g, planes(board()), near, 1.0)[0]
    b = board()
    b['zones'][1]['net'] = 'GND'
    P = planes(b)
    assert EA.return_path(g, P, {'+3V3': near['GND']}, 1.0)[0]
    assert EA.return_path(g, P, near, 0.15)[0][0]['stitch_mm'] == 0.2
    brk, _, _ = EA.return_path(g, P, near, 0.2)
    assert brk == []
    # Opposite sides of the same physical plane need no stitching.
    b['zones'].pop()
    brk, _, _ = EA.return_path(g, planes(b), {}, 1.0)
    assert brk == []


# ---- in the routing loop ------------------------------------------------------------------------------------
def router_case(tmp_path, em):
    """aggressor A and victim V between pads 0.5 mm apart at both ends: plain routing runs them side by side"""
    pro = {'net_settings': {'classes': [{'name': 'Default', 'clearance': 0.1, 'track_width': 0.15}]},
           'board': {'design_settings': {'rules': {'min_clearance': 0.1, 'min_copper_edge_clearance': 0.3}}}}
    (tmp_path / 'b.kicad_pro').write_text(json.dumps(pro))
    b = board()
    pads = {'A': [(2, 4.75), (18, 4.75)], 'V': [(2, 5.25), (18, 5.25)]}
    for n, ps in pads.items():
        for x, y in ps:
            b['shapes']['F.Cu'].append({'k': 'poly', 'pts': [[x - .1, y - .1], [x + .1, y - .1], [x + .1, y + .1], [x - .1, y + .1]], 'net': n, 'ref': 'P'})
    R = Rules(str(tmp_path / 'b.kicad_pro'))
    m = Model(b, R, ['F.Cu'], (0, 0, W, H), 0.05, (0.35, 0.2))
    r = Router(m, (0, 0, W, H), ['F.Cu'])
    for n in pads:
        r.set_net(n, 0.15, ['F.Cu'], False)
    loop = None
    if em:
        s = EA.settings({'electrical': {'classes': [{'nets': '^V$', 'xtalk': 0.005}, {'nets': '^A$', 'rise_ns': 0.3}]}})
        loop = EA.Loop(r, b, STACK, s, EA.Classes(s, R), is_power, list(pads))
        r.net_cost = loop.cost; r.em = loop
    terms = lambda n: [[('F.Cu', x, y)] for x, y in pads[n]]
    best = r.run(list(pads), terms, iters=40)
    r.restore(best['paths'])
    return r, loop, best


def test_router_moves_victim_away(tmp_path):
    s = EA.settings({'electrical': {'classes': [{'nets': '^V$', 'xtalk': 0.005}, {'nets': '^A$', 'rise_ns': 0.3}]}})
    cl = EA.Classes(s)

    def worst(r):
        P = EA.Planes(board(), STACK, float(r.Xg[0, 0]), float(r.Yg[0, 0]), r.m.G, r.NY, r.NX, is_power)
        G = {n: EA.geom_from_path(p, r.layers, r.m.G, {'F.Cu': 0.15}) for n, p in r.paths.items()}
        x = EA.evaluate(G, P, s, cl, nets=['V'])['V']
        return max(x['xtalk_next'], abs(x['xtalk_fext'])), x
    r0, _, b0 = router_case(tmp_path, False)
    r1, loop, b1 = router_case(tmp_path, True)
    assert b0['score'] == 0 and b1['score'] == 0          # both legal
    x0, e0 = worst(r0); x1, e1 = worst(r1)
    assert x0 > 0.005                                      # plain: side by side, over the budget
    assert x1 <= 0.005 and x1 < x0 / 2, (x0, x1)           # electrical: within it
    assert r1.length('V') > r0.length('V')                # paid for with a detour
    assert b1.get('em', 0) == 0


def test_stage_uses_electrical(tmp_path):
    """a config with `electrical`: the stage's router gets the loop, and z0 nets their widths per layer"""
    from tests.test_miniboard import build, signal_stage
    from pcbroute.stage import Ctx, run_scenario
    cfg, b = build(tmp_path)
    cfg['electrical'] = {'classes': [{'nets': '^S[0-4]$', 'z0': 50, 'xtalk': 0.05, 'rise_ns': 0.5}]}
    st = signal_stage(['F.Cu', 'B.Cu'])
    ctx = Ctx(cfg, st, [])
    assert ctx.em is not None and ctx.r.net_cost == ctx.em.cost and ctx.r.em is ctx.em
    wl = ctx.r.netwl['S0']
    assert set(wl) == {'F.Cu', 'B.Cu'}
    for L, w in wl.items():         # (a default 1.6 mm stack-up: wide tracks, as 50 ohm needs there)
        assert abs(ctx.em.planes.line(L).z0(w)[0] - 50) < 0.5
    assert 'S9' not in ctx.r.netwl or not ctx.r.netwl['S9']
    res = run_scenario(cfg, st, [], 'keep', 1)
    assert res['segs']
    assert Ctx(cfg, dict(st, electrical=False), []).em is None


def test_check_board_report():
    b = board(slot=(8, 2, 12, 8), tracks=[('A', 'F.Cu', (2, 5), (17, 5), 0.18), ('V', 'F.Cu', (2, 5.3), (17, 5.3), 0.18),
                                          ('Q', 'B.Cu', (2, 1), (17, 1), 0.18)])
    s = EA.settings({'electrical': {'classes': [{'nets': '^V$', 'xtalk': 0.01, 'z0': 50}, {'nets': '^A$', 'rise_ns': 0.3}]}})
    res = EA.check_board(b, STACK, s, nets='^Q$')
    assert set(res['nets']) == {'V', 'A', 'Q'}
    v = res['nets']['V']
    assert v['xtalk_over'] and v['aggressor'] == 'A' and v['z0_target'] == 50 and v['return_breaks']
    assert res['stackup']['layers']['F.Cu']['kind'] == 'microstrip' and res['stackup']['layers']['In1.Cu']['planar']
    txt = '\n'.join(EA.check_lines(res))
    assert '| V |' in txt and '**' in txt and 'over their crosstalk budget' in txt


def test_transition_changes_via_location(tmp_path):
    b = board()
    b['zones'][1]['net'] = 'GND'
    for L in LAYERS:
        b['shapes'][L].append(dict(k='circ', ref='via', net='GND', x=10, y=5, r=0.175))
    pro = tmp_path / 'b.kicad_pro'
    pro.write_text(json.dumps({'net_settings': {'classes': [{'name': 'Default'}]}}))
    layers = ['F.Cu', 'B.Cu']
    window = (0, 0, W, H)
    r = Router(Model(b, Rules(str(pro)), layers, window, 0.1), window, layers)
    r.set_net('CLK', 0.15, layers, True)
    s = EA.settings({'electrical': {'classes': [{'nets': '^CLK$', 'rise_ns': 0.5}, {'nets': '^OFF$', 'return': 0}],
                                     'stitch_mm': 0.8}})
    loop = EA.Loop(r, b, STACK, s, EA.Classes(s), is_power, ['CLK'])
    r.em = loop
    r.net_cost = loop.cost
    assert loop.transition_cost('OFF', r.full) == loop.transition_cost('other', r.full) == (None, 0)
    loop.cl.pair('pair:CLK|OFF', 'CLK', 'OFF')
    assert loop.transition_cost('pair:CLK|OFF', r.full)[1] == 24
    assert loop.transition_cost('CLK', r.full)[1] == 24

    def distance(cost):
        s['transition_cost'] = cost
        path = r.astar('CLK', [('F.Cu', 2, 4)], [('B.Cu', 18, 4)], 0, box=(15, 70, 10, 190))
        [(j, i, _)] = EA.geom_from_path(path, layers, 0.1, {}).vias
        return math.hypot(r.Xg[j, i] - 10, r.Yg[j, i] - 5)

    assert distance(0) > 0.8
    assert distance(12) <= 0.80001


def test_transition_pair_masks():
    b = board()
    P = planes(b)
    mask = EA.transition_masks(P, LAYERS, {'GND': np.array([[100, 104]])}, 1)
    b['shapes']['F.Cu'].append(dict(k='circ', ref='via', net='GND', x=5, y=5, through=False))
    assert EA.ground_vias(b, P, is_power) == {}
    assert mask[3, 100, 100]  # F to B, GND to +3V3
    assert not mask[1, 100, 100]  # F to In2, both reference In1
    b['zones'][1]['net'] = 'GND'
    P = planes(b)
    mask = EA.transition_masks(P, LAYERS, {'GND': np.array([[100, 104]])}, 0.2)
    assert not mask[3, 100, 100] and mask[3, 100, 99]


def test_final_board_return_via_needs_both_planes():
    b = board(tracks=[('CLK', 'F.Cu', (2, 5), (10, 5), 0.15),
                      ('CLK', 'B.Cu', (10, 5), (18, 5), 0.15)])
    s = EA.settings({'electrical': {'classes': [{'nets': '^CLK$'}]}})
    for layer in LAYERS:
        for net, x in [('CLK', 10), ('GND', 10.6)]:
            b['shapes'][layer].append(dict(k='circ', ref='via', net=net, x=x, y=5, r=0.175))

    def breaks():
        return EA.check_board(b, STACK, s)['nets']['CLK']['return_breaks']

    [change] = breaks()
    assert change['kind'] == 'via' and change['stitch_mm'] is None
    assert set(change['planes']) == {'GND', '+3V3'}
    b['zones'][1]['net'] = 'GND'
    assert not breaks()
    # A slot under the stitch on In1 leaves the signal via covered but cuts off its return.
    b['zones'][0]['pts'] = board(slot=(10.4, 4, 11, 6))['zones'][0]['pts']
    assert breaks()[0]['kind'] == 'via'
    b['zones'].clear()
    assert not breaks()


def test_return_only_reroute_and_scenario_selection(tmp_path):
    from pcbroute.stage import score
    b = board()
    pro = tmp_path / 'b.kicad_pro'
    pro.write_text(json.dumps({'net_settings': {'classes': [{'name': 'Default'}]}}))
    layers = ['F.Cu', 'B.Cu']
    win = (0, 0, W, H)
    r = Router(Model(b, Rules(pro), layers, win, 0.1), win, layers)
    r.set_net('CLK', 0.15, layers, True)
    s = EA.settings({'electrical': {'classes': [{'nets': '^CLK$'}]}})
    loop = EA.Loop(r, b, STACK, s, EA.Classes(s), is_power, ['CLK'])
    r.paths['CLK'] = [(0, 50, 99), (0, 50, 100), (1, 50, 100), (1, 50, 101)]
    assert loop.after_pass(r, 0) == ({'CLK'}, 12)
    assert loop.transition_cost('CLK', r.full)[1] == 18
    assert loop.after_pass(r, 1, rank_only=True) == ({'CLK'}, 12)
    assert loop.stats['passes'] == 1
    s['transition_cost'] = 0
    assert loop.after_pass(r, 1) == (set(), 0)
    base = dict(failed=[], conflicts=0, nvias=0, length=10, electrical_score=12)
    assert score(dict(base, electrical_score=0, length=12, nvias=5)) < score(base)
    assert score(base) < score(dict(base, electrical_score=0, conflicts=1))


def test_filled_slot_separates_stitch_from_signal():
    b = board(tracks=[('CLK', 'F.Cu', (2, 5), (10, 5), 0.15),
                      ('CLK', 'B.Cu', (10, 5), (18, 5), 0.15)])
    b['zones'][1]['net'] = 'GND'
    s = EA.settings({'electrical': {'classes': [{'nets': '^CLK$'}]}})
    for layer in LAYERS:
        for net, x in [('CLK', 10), ('GND', 10.9)]:
            b['shapes'][layer].append(dict(k='circ', ref='via', net=net, x=x, y=5, r=0.175))
    assert EA.check_board(b, STACK, s)['return_score'] == 0
    b['filled_zones'] = [dict(b['zones'][0], pts=board(slot=(10.55, 0, 10.7, H))['zones'][0]['pts']), b['zones'][1]]
    assert EA.check_board(b, STACK, s)['return_score'] == 12
    b['filled_zones'] = [dict(b['zones'][0], holes=[[[3, 4], [6, 4], [6, 6], [3, 6]]]), b['zones'][1]]
    assert EA.check_board(b, STACK, s)['nets']['CLK']['unreferenced_mm'] == pytest.approx(3, abs=0.1)
    b['filled_zones'] = []
    assert EA.check_board(b, STACK, s)['return_score'] > 12


def test_finish_tie_uses_refill(monkeypatch):
    from pcbroute import __main__ as main, boardedit
    cfg = {'electrical': {'classes': [{'nets': '^CLK$'}]}}
    a = dict(unconnected_real=1, violations={})
    b = dict(a)
    monkeypatch.setattr(boardedit, 'em_check', lambda path, cfg: {'return_score': 12 if path == 'bad' else 0})
    assert main.round_better(b, a, cfg, 'bad', 'good')
    assert not main.round_better(a, b, cfg, 'good', 'bad')
    assert not main.round_better(dict(b, unconnected_real=2), a, cfg, 'bad', 'good')


def test_kicad_refilled_via_antipad(tmp_path):
    import subprocess
    from pathlib import Path
    from pcbroute import boardedit, kicad
    py = kicad.python()
    if not py or subprocess.run([py, '-c', 'import pcbnew'], capture_output=True).returncode:
        pytest.skip('KiCad Python required')
    cfg = {'electrical': {'classes': [{'nets': '^CLK$'}]}}
    spec = dict(layers=4, outline=FULL, edge=[0, 0, W, H], footprints=[],
                vias=[dict(net='GND', x=2, y=2), dict(net='CLK', x=10, y=5)],
                zones=[dict(net='GND', layer=L, pts=FULL) for L in LAYERS[1:3]],
                tracks=[dict(net='CLK', layer='F.Cu', a=[2, 5], b=[10, 5]),
                        dict(net='CLK', layer='B.Cu', a=[10, 5], b=[18, 5])])
    for near in [False, True]:
        if near:
            spec['vias'].append(dict(net='GND', x=10, y=5.85))
        src = tmp_path / 'spec.json'
        dst = tmp_path / 'b.kicad_pcb'
        src.write_text(json.dumps(spec))
        subprocess.run([py, Path(__file__).parents[1] / 'bench/kicad_build.py', src, dst], check=True)
        result = boardedit.em_check(str(dst), cfg)
        assert result['reference_source'] == 'refilled'
        assert result['return_score'] == (0 if near else 12), result['nets']

import json, math
from pcbroute.pairs import find_pairs
from pcbroute.stage import Ctx


def pad(ref, n, net, x, y, L='F.Cu', s=0.15):
    return ({'ref': ref, 'n': n, 'net': net, 'x': x, 'y': y, 'side': L[0], 'th': False, 'layers': [L], 'fn': '', 'type': ''},
            (L, {'k': 'poly', 'pts': [[x - s, y - s], [x + s, y - s], [x + s, y + s], [x - s, y + s]], 'net': net, 'ref': '%s.%s' % (ref, n)}))


def setup(tmp_path, far_layer='F.Cu', obstacle=None):
    pro = {'net_settings': {'classes': [{'name': 'Default', 'clearance': 0.1, 'track_width': 0.1},
                                        {'name': 'DIFF', 'clearance': 0.12, 'track_width': 0.12, 'diff_pair_width': 0.12, 'diff_pair_gap': 0.15}],
                            'netclass_patterns': [{'pattern': 'D_*', 'netclass': 'DIFF'}]},
           'board': {'design_settings': {'rules': {'min_clearance': 0.1, 'min_hole_clearance': 0.2, 'min_hole_to_hole': 0.25,
                                                   'min_copper_edge_clearance': 0.3}}}}
    (tmp_path / 'b.kicad_pro').write_text(json.dumps(pro))
    items = [pad('U1', '1', 'D_P', 5.0, 5.0), pad('U1', '2', 'D_N', 5.0, 5.5),
             pad('J1', '1', 'D_P', 15.0, 9.0, far_layer), pad('J1', '2', 'D_N', 15.0, 9.5, far_layer)]
    layers = ['F.Cu', 'In1.Cu', 'In2.Cu', 'B.Cu']
    shapes = {L: [] for L in layers}
    for p, (L, s) in items:
        shapes[L].append(s)
    if obstacle:
        shapes['F.Cu'].append({'k': 'seg', 'a': obstacle[0], 'b': obstacle[1], 'r': 0.1, 'net': 'X', 'ref': 'trk'})
    b = {'layers': layers, 'edge': [0, 0, 20, 14], 'outline': [[[0, 0], [20, 0], [20, 14], [0, 14]]],
         'pads': [p for p, _ in items], 'shapes': shapes, 'zones': [], 'keepouts': [], 'footprints': [], 'unconnected': []}
    (tmp_path / 'b.json').write_text(json.dumps(b))
    cfg = {'board_json': str(tmp_path / 'b.json'), 'project': str(tmp_path / 'b.kicad_pro'), 'layers': ['F.Cu', 'B.Cu'],
           'window': [0, 0, 20, 14], 'groups': []}
    st = {'name': 't', 'nets': {'match': ['^D_']}, 'layers': ['F.Cu', 'B.Cu'], 'vias': 'all', 'pairs': 'auto', 'reserve': []}
    return cfg, st


def test_find_pairs():
    assert find_pairs(['A_P', 'A_N', 'B+', 'B-', 'C_P'], 'auto') == [('A_P', 'A_N'), ('B+', 'B-')]
    assert find_pairs(['X1', 'X2'], [['X1', 'X2']]) == [('X1', 'X2')]


def test_pair_routed_together(tmp_path):
    cfg, st = setup(tmp_path)
    ctx = Ctx(cfg, st, [])
    assert ctx.pairs_done == [['D_P', 'D_N']], ctx.pairs_failed
    P = [s for s in ctx.out_stubs if s['net'] == 'D_P']; N = [s for s in ctx.out_stubs if s['net'] == 'D_N']
    assert P and N and all(abs(s['w'] - 0.12) < 1e-9 for s in P + N)
    # the gap holds along the tracks (centre spacing = w + gap)
    from shapely.geometry import LineString
    from shapely.ops import unary_union
    gp = unary_union([LineString([s['a'], s['b']]) for s in P]); gn = unary_union([LineString([s['a'], s['b']]) for s in N])
    assert gp.distance(gn) > 0.12 + 0.15 - 0.01
    # no crossing at either end: the straight fan-ins from the pads to their track ends don't cross
    def ends(g):
        cs = [c for line in g.geoms for c in line.coords] if hasattr(g, 'geoms') else list(g.coords)
        return cs[0], cs[-1]
    (pa, pb), (na, nb) = ends(gp), ends(gn)
    assert not LineString([(5.0, 5.0), pa]).intersects(LineString([(5.0, 5.5), na]))
    assert not LineString([(15.0, 9.0), pb]).intersects(LineString([(15.0, 9.5), nb]))
    # each pad is joined to its own track end by a straight stub (checked exactly), so nothing is left to the
    # router: one term, the pair's copper with both pads in it
    for net, pads in (('D_P', [(5.0, 5.0), (15.0, 9.0)]), ('D_N', [(5.0, 5.5), (15.0, 9.5)])):
        T = ctx.terms(net)
        assert len(T) == 1 and all(any(math.dist(q[1:], pd) < 1e-6 for q in T[0]) for pd in pads), T
        assert all(any(math.dist(s['b'], pd) < 1e-6 for s in ctx.out_stubs if s['net'] == net) for pd in pads)


def test_pair_with_via_pair(tmp_path):
    cfg, st = setup(tmp_path, far_layer='B.Cu')
    ctx = Ctx(cfg, st, [])
    assert ctx.pairs_done == [['D_P', 'D_N']], ctx.pairs_failed
    vp = ctx.out_vias['D_P']; vn = ctx.out_vias['D_N']
    assert len(vp) == len(vn) >= 1
    assert math.dist(vp[0], vn[0]) >= 0.2 + 0.25 - 1e-6        # hole to hole


def test_hole_to_hole_applies_to_the_same_net(tmp_path):
    cfg, st = setup(tmp_path)
    ctx = Ctx(cfg, dict(st, pairs=None), [])
    m = ctx.m
    assert m.via_ok(10.0, 3.0, 'D_P')
    m.add_route('D_P', [], [(10.0, 3.0)])
    assert not m.via_ok(10.3, 3.0, 'D_P')            # holes 0.1 mm apart, rule 0.25
    assert m.via_ok(10.5, 3.0, 'D_P')                # 0.3 mm apart
    assert not m.via_free('D_P')[m.fi(10.3, 3.0)]


def _wall_board(tmp_path, with_ids):
    """net A from (2, 12) to (18, 12); a ring of net X tracks walls in the left pad"""
    cfg, st = setup(tmp_path)
    b = json.load(open(cfg['board_json']))
    inp = json.loads(json.dumps(b))
    (tmp_path / 'input.json').write_text(json.dumps(inp))         # the board the run started from: no X tracks
    for p, (L, s) in (pad('R1', '1', 'A', 2.0, 12.0), pad('R2', '1', 'A', 18.0, 12.0),
                      pad('R3', '1', 'X', 1.0, 11.0), pad('R4', '1', 'X', 1.0, 13.5)):
        b['pads'].append(p); b['shapes'][L].append(s)
    for k, (a, c) in enumerate((([1, 11], [3, 11]), ([3, 11], [3, 13.5]), ([3, 13.5], [1, 13.5]), ([1, 13.5], [1, 11]))):
        t = {'k': 'seg', 'a': a, 'b': c, 'r': 0.06, 'net': 'X', 'ref': 'trk'}
        if with_ids:
            t['id'] = 'x%d' % k          # after apply, the copper of the run has board ids like any other
        b['shapes']['F.Cu'].append(t)
    b['unconnected'] = [{'net': 'A', 'items': [{'k': 'pad', 'ref': 'R1', 'n': '1', 'x': 2.0, 'y': 12.0},
                                               {'k': 'pad', 'ref': 'R2', 'n': '1', 'x': 18.0, 'y': 12.0}]}]
    json.dump(b, open(cfg['board_json'], 'w'))
    cfg['layers'] = ['F.Cu']
    return cfg, dict(st, layers=['F.Cu'], vias='none', pairs=None)


def test_diagnose_names_the_blocking_copper(tmp_path):
    from pcbroute.diagnose import diagnose
    cfg, st = _wall_board(tmp_path, False)
    res = diagnose(cfg, st, ['A'], str(tmp_path / 'diag'), lg=lambda *a: None)
    assert [r['reason'] for r in res] == ['copper'] and 'X' in res[0]['detail']
    assert (tmp_path / 'diag').exists() and res[0]['image'].endswith('.png')


def test_diagnose_counts_the_runs_own_copper_as_loose(tmp_path):
    # on a routed board every track has an id: without the input board the ring looks like the board's own
    # copper (enclosed); with it, the ring is copper the run added (copper, X named)
    from pcbroute.diagnose import diagnose
    cfg, st = _wall_board(tmp_path, True)
    res = diagnose(cfg, st, ['A'], str(tmp_path / 'd1'), lg=lambda *a: None)
    assert [r['reason'] for r in res] == ['enclosed']
    res = diagnose(cfg, st, ['A'], str(tmp_path / 'd2'), lg=lambda *a: None, input_board_json=str(tmp_path / 'input.json'))
    assert [r['reason'] for r in res] == ['copper'] and 'X' in res[0]['detail'] and 'this run added' in res[0]['detail']


def test_diagnose_names_a_sealed_pad(tmp_path):
    # U1.1 (net A) sits in a ring of U1 pads of net Y 0.3 mm away: with width 0.1 and clearance 0.1 no track
    # can leave it, and nothing the diagnosis relaxes (loose copper, small parts) changes that
    from pcbroute.diagnose import diagnose
    cfg, st = setup(tmp_path)
    b = json.load(open(cfg['board_json']))
    items = [pad('U1', '1', 'A', 4.0, 7.0), pad('R2', '1', 'A', 16.0, 7.0)]
    k = 2
    for dx in (-0.3, 0, 0.3):
        for dy in (-0.3, 0, 0.3):
            if dx or dy:
                items.append(pad('U1', str(k), 'Y', 4.0 + dx, 7.0 + dy, s=0.12)); k += 1
    for p, (L, s) in items:
        b['pads'].append(p); b['shapes'][L].append(s)
    b['unconnected'] = [{'net': 'A', 'items': [{'k': 'pad', 'ref': 'U1', 'n': '1', 'x': 4.0, 'y': 7.0},
                                               {'k': 'pad', 'ref': 'R2', 'n': '1', 'x': 16.0, 'y': 7.0}]}]
    json.dump(b, open(cfg['board_json'], 'w'))
    cfg['layers'] = ['F.Cu']
    res = diagnose(cfg, dict(st, layers=['F.Cu'], vias='none', pairs=None), ['A'], str(tmp_path / 'diag'), lg=lambda *a: None)
    assert [r['reason'] for r in res] == ['sealed pad'] and res[0]['sealed'] == ['U1.1'], res
    assert 'neckdown' in res[0]['detail'] and 'U1' in res[0]['detail']


def test_diagnose_names_a_pair_crossover(tmp_path):
    # L_P / L_N in a corridor of fixed copper on one layer: at U1 N is below P, at C1/C2 P is below N. The routed N
    # track runs across the corridor, so P can't pass. The diagnosis names the crossover, not the N copper
    from pcbroute.diagnose import diagnose
    cfg, st = setup(tmp_path)
    b = json.load(open(cfg['board_json']))
    items = [pad('U1', '1', 'L_P', 4.0, 7.4), pad('U1', '2', 'L_N', 4.0, 6.6),
             pad('C1', '1', 'L_P', 16.0, 6.6), pad('C2', '1', 'L_N', 16.0, 7.4)]
    for p, (L, s) in items:
        b['pads'].append(p); b['shapes'][L].append(s)
    ring = [[3, 5.8], [17, 5.8], [17, 8.2], [3, 8.2]]
    for k in range(4):
        b['shapes']['F.Cu'].append({'k': 'seg', 'a': ring[k], 'b': ring[(k + 1) % 4], 'r': 0.05, 'net': 'X', 'ref': 'trk', 'id': 'x%d' % k})
    for k, (a, c) in enumerate((([3.0, 6.6], [4.0, 6.6]), ([4.0, 6.6], [16.0, 7.4]), ([16.0, 7.4], [17.0, 7.4]))):
        # N's track runs wall to wall (on a real board its ends sit between balls and caps)
        b['shapes']['F.Cu'].append({'k': 'seg', 'a': a, 'b': c, 'r': 0.05, 'net': 'L_N', 'ref': 'trk', 'id': 'n%d' % k})
    b['unconnected'] = [{'net': 'L_P', 'items': [{'k': 'pad', 'ref': 'U1', 'n': '1', 'x': 4.0, 'y': 7.4},
                                                 {'k': 'pad', 'ref': 'C1', 'n': '1', 'x': 16.0, 'y': 6.6}]}]
    json.dump(b, open(cfg['board_json'], 'w'))
    cfg['layers'] = ['F.Cu']
    res = diagnose(cfg, dict(st, layers=['F.Cu'], vias='none', pairs=None), ['L_P'], str(tmp_path / 'diag'), lg=lambda *a: None)
    assert [r['reason'] for r in res] == ['pair crossover'] and res[0]['pair'] == ['L_P', 'L_N'], res
    assert 'polarity' in res[0]['detail']


def test_tidy_path_takes_out_a_via_at_an_end_and_a_step_down_and_back():
    from pcbroute.pairs import _tidy_path
    # a via right at the end point, no run after it: the via moves back along the run
    got = _tidy_path([('B.Cu', [(28.0, 11.0), (10.0, 11.0)])], [(10.0, 11.0)], 'B.Cu', 'F.Cu', 0.6)
    runs, vias = got
    assert [L for L, _ in runs] == ['B.Cu', 'F.Cu'] and len(vias) == 1 and math.dist(vias[0], (10.6, 11.0)) < 1e-9
    assert runs[0][1][-1] == vias[0] and runs[1][1] == [vias[0], (10.0, 11.0)]
    # a step down and straight back up at the end: dropped, the pair stays on F.Cu
    runs, vias = _tidy_path([('F.Cu', [(30.0, 8.8), (10.83, 8.8)]), ('B.Cu', [(10.83, 8.8), (10.78, 8.8)])],
                            [(10.83, 8.8), (10.78, 8.8)], 'F.Cu', 'F.Cu', 0.6)
    assert vias == [] and [L for L, _ in runs] == ['F.Cu'] and runs[0][1][-1] == (10.78, 8.8)
    # a normal layer change is kept as it is
    runs, vias = _tidy_path([('F.Cu', [(0, 0), (5, 0)]), ('B.Cu', [(5, 0), (9, 0)])], [(5, 0)], 'F.Cu', 'B.Cu', 0.6)
    assert vias == [(5, 0)] and len(runs) == 2
    # too short to move the via back
    assert _tidy_path([('B.Cu', [(10.3, 0), (10.0, 0)])], [(10.0, 0)], 'B.Cu', 'F.Cu', 0.6) == 'unexpected path shape'


def test_disjoint_layer_rules_fall_back_to_separate_nets(tmp_path):
    cfg, st = setup(tmp_path)
    cfg['net_layers'] = {'^D_P$': ['F.Cu'], '^D_N$': ['B.Cu']}
    ctx = Ctx(cfg, st, [])
    assert not ctx.pairs_done and ctx.pairs_failed[0]['why'] == 'no common routing layer'
    assert ctx.r.netlay['D_P'] == {'F.Cu'} and ctx.r.netlay['D_N'] == {'B.Cu'}

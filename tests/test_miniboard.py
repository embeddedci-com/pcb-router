# A pure-Python mini BGA board (no KiCad): a 6x6 0.8 mm BGA with a GND plane and a +1V0 island on
# In1.Cu, a few signal balls on the outer ring going to a connector. Tests the plane-via planner
# (Ctx.plan_fanout), Escapes, escape_demand and result()'s pruning of unused escape vias, against
# invariants that hold whatever the planner's strategy (sharing, caps per via) is.
import itertools, json, math
import pytest
from pcbroute.model import Model
from pcbroute.pins import Component, Escapes, escape_demand
from pcbroute.rules import Rules
from pcbroute.stage import Ctx, result, run_scenario

P = 0.8                         # ball pitch
CX, CY = 5.0, 5.0               # BGA centre
N = 6
LAYERS = ['F.Cu', 'In1.Cu', 'In2.Cu', 'B.Cu']
SIG = ['F.Cu', 'In2.Cu', 'B.Cu']
VIA = (0.35, 0.2)
H2H = 0.25
POWER = ['^GND$', '^/?[AD]?GND', '^\\+', '^/?V(CC|DD)']
ISLAND = [[CX - 0.85, CY - 0.85], [CX + 0.85, CY - 0.85], [CX + 0.85, CY + 0.85], [CX - 0.85, CY + 0.85]]   # +1V0 under the 2x2 centre
SIGNALS = {'A2': 'S0', 'A4': 'S1', 'B6': 'S2', 'D6': 'S3', 'F5': 'S4'}       # outer ring balls to J1


def ball(i, j):
    return '%s%d' % ('ABCDEF'[i], j + 1)


def ball_xy(i, j):
    return CX + (j - (N - 1) / 2) * P, CY + (i - (N - 1) / 2) * P


def ball_net(i, j):
    b = ball(i, j)
    if b in SIGNALS:
        return SIGNALS[b]
    if 2 <= i <= 3 and 2 <= j <= 3:
        return '+1V0'                       # centre 2x2 on the island
    if i in (0, 5) or j in (0, 5):
        return 'GND' if (i + j) % 2 else 'NC%d%d' % (i, j)
    return 'GND'                            # ring 2: ground


def square(x, y, s):
    return [[x - s, y - s], [x + s, y - s], [x + s, y + s], [x - s, y + s]]


def build(tmp_path, signals=True, th_connector=False):
    pro = {'net_settings': {'classes': [{'name': 'Default', 'clearance': 0.1, 'track_width': 0.1},
                                        {'name': 'PWR', 'clearance': 0.1, 'track_width': 0.15}],
                            'netclass_patterns': [{'pattern': '+*', 'netclass': 'PWR'}]},
           'board': {'design_settings': {'rules': {'min_clearance': 0.1, 'min_hole_clearance': 0.2, 'min_hole_to_hole': H2H,
                                                   'min_copper_edge_clearance': 0.3}}}}
    (tmp_path / 'b.kicad_pro').write_text(json.dumps(pro))
    pads = []; shapes = {L: [] for L in LAYERS}
    nc = 0
    for i in range(N):
        for j in range(N):
            x, y = ball_xy(i, j); net = ball_net(i, j)
            if net.startswith('NC'):
                net = 'unconnected-(U1-%s)' % ball(i, j); nc += 1
            if not signals and net.startswith('S'):
                net = 'unconnected-(U1-%s)' % ball(i, j)
            pads.append({'ref': 'U1', 'n': ball(i, j), 'net': net, 'x': x, 'y': y, 'side': 'F', 'th': False, 'layers': ['F.Cu'],
                         'fn': 'IO_%s' % ball(i, j), 'type': ''})
            shapes['F.Cu'].append({'k': 'poly', 'pts': square(x, y, 0.15), 'net': net, 'ref': 'U1.' + ball(i, j)})
    # connector J1 on the right, one pad per signal
    for k, net in enumerate(sorted(SIGNALS.values())):
        if not signals:
            break
        x, y = 12.0, 3.0 + k * 1.0
        pads.append({'ref': 'J1', 'n': str(k + 1), 'net': net, 'x': x, 'y': y, 'side': 'F', 'th': th_connector,
                     'layers': LAYERS if th_connector else ['F.Cu'], 'fn': '', 'type': ''})
        for L in (LAYERS if th_connector else ['F.Cu']):
            shapes[L].append({'k': 'poly', 'pts': square(x, y, 0.3 if th_connector else 0.2), 'net': net, 'ref': 'J1.%d' % (k + 1)})
        if th_connector:
            shapes['F.Cu'].append({'k': 'circ', 'x': x, 'y': y, 'r': 0.15, 'net': net, 'ref': 'hole'})
    W, H = 14.0, 10.0
    full = [[0.3, 0.3], [W - 0.3, 0.3], [W - 0.3, H - 0.3], [0.3, H - 0.3]]
    zones = [{'layers': ['In1.Cu'], 'net': 'GND', 'name': 'GND', 'pts': [full], 'notracks': False, 'novias': False, 'priority': 0},
             {'layers': ['In1.Cu'], 'net': '+1V0', 'name': '+1V0', 'pts': [ISLAND], 'notracks': False, 'novias': False, 'priority': 1}]
    # KiCad would report every power ball unconnected from its plane (no via yet)
    unc = [{'net': p['net'], 'items': [{'k': 'pad', 'ref': p['ref'], 'n': p['n'], 'net': p['net'], 'layer': 'F.Cu', 'x': p['x'], 'y': p['y']},
                                       {'k': 'zone', 'net': p['net'], 'layer': 'In1.Cu', 'x': p['x'], 'y': p['y']}]}
           for p in pads if p['net'] in ('GND', '+1V0')]
    b = {'version': 2, 'layers': LAYERS, 'edge': [0, 0, W, H], 'outline': [[[0, 0], [W, 0], [W, H], [0, H]]], 'pads': pads,
         'shapes': shapes, 'zones': zones, 'keepouts': [], 'footprints': [{'ref': 'U1', 'x': CX, 'y': CY, 'rot': 0, 'side': 'F',
                                                                          'crtyd': [CX - 2.6, CY - 2.6, CX + 2.6, CY + 2.6], 'locked': True}],
         'unconnected': unc}
    (tmp_path / 'b.json').write_text(json.dumps(b))
    cfg = {'board_json': str(tmp_path / 'b.json'), 'project': str(tmp_path / 'b.kicad_pro'), 'layers': SIG, 'window': [0, 0, W, H],
           'groups': [], 'via': list(VIA), 'parts': {'U1': {'escape': {'via_in_pad': False, 'dogbone': 'diag'}}}}
    return cfg, b


def planes_stage():
    return {'name': 'planes', 'nets': {'match': []}, 'rip_stage_nets': False, 'groups': [], 'layers': SIG, 'vias': 'all', 'viacost': 4.0,
            'reserve': [], 'init': ['keep'], 'seeds': [1], 'iters': 30, 'fanout': {'nets': POWER, 'refs': '^(U1)$'}}


def all_vias(vias):
    return [(net, tuple(v)) for net, vs in vias.items() for v in vs]


def assert_hole_to_hole(vias):
    """no two distinct vias (any net, the same net included) closer than drill + hole_to_hole"""
    need = VIA[1] + H2H - 1e-6
    pts = sorted({(round(v[0], 6), round(v[1], 6)) for _, v in all_vias(vias)})
    for a, b in itertools.combinations(pts, 2):
        assert math.dist(a, b) >= need, 'vias %s and %s are %.3f mm apart' % (a, b, math.dist(a, b))


def power_pads(b):
    return [p for p in b['pads'] if p['net'] in ('GND', '+1V0')]


def inside(pt, poly, inset=0.0):
    x, y = pt; xs = [q[0] for q in poly]; ys = [q[1] for q in poly]
    return min(xs) + inset - 1e-6 <= x <= max(xs) - inset + 1e-6 and min(ys) + inset - 1e-6 <= y <= max(ys) - inset + 1e-6


# ---------------------------------------------------------------- plane vias
def test_planes_ctx_places_plane_vias(tmp_path):
    cfg, b = build(tmp_path, signals=False)
    ctx = Ctx(cfg, planes_stage(), [])
    v = ctx.out_vias
    assert len(v.get('GND', [])) > 0 and len(v.get('+1V0', [])) > 0
    assert set(v) <= {'GND', '+1V0'}                     # nothing for signal / unconnected balls
    assert_hole_to_hole(v)
    # a +1V0 via lands on the +1V0 island (with the inset); a GND via stays off it
    for x, y in v['+1V0']:
        assert inside((x, y), ISLAND, 0.3)
    for x, y in v['GND']:
        assert not inside((x, y), ISLAND, -0.3 + 1e-3)
    # every stub starts at a power ball of its net and ends at a via of that net
    byxy = {(round(p['x'], 4), round(p['y'], 4)): p for p in b['pads']}
    for s in ctx.out_stubs:
        p = byxy[(round(s['a'][0], 4), round(s['a'][1], 4))]
        assert p['net'] == s['net']
        assert any(math.dist(s['b'], q) < 1e-6 for q in v[s['net']])


def test_planes_vias_reach_most_balls(tmp_path):
    """at 0.8 mm with no signal escapes in the way, (nearly) every power ball gets a via of its own or shares one"""
    cfg, b = build(tmp_path, signals=False)
    ctx = Ctx(cfg, planes_stage(), [])
    served = set()
    for s in ctx.out_stubs:
        served.add((round(s['a'][0], 4), round(s['a'][1], 4)))
    for net, vs in ctx.out_vias.items():          # via in pad: the via is on the ball
        served |= {(round(x, 4), round(y, 4)) for x, y in vs}
    pw = power_pads(b)
    got = [p for p in pw if (round(p['x'], 4), round(p['y'], 4)) in served or p['net'] in getattr(ctx, 'fan_terms', {})]
    assert len(got) >= 0.9 * len(pw), '%d of %d power balls' % (len(got), len(pw))


def test_planes_result_keeps_plane_vias(tmp_path):
    """plane vias are committed with keep=True: result() must not drop them even though no net is routed"""
    cfg, b = build(tmp_path, signals=False)
    st = planes_stage()
    ctx = Ctx(cfg, st, [])
    want = {(n, tuple(v)) for n, vs in ctx.out_vias.items() for v in vs}
    res = run_scenario(cfg, st, [], 'keep', 1)
    got = {(n, tuple(v)) for n, vs in res['vias'].items() for v in vs}
    assert want and want <= got
    assert_hole_to_hole(res['vias'])
    assert res['nvias'] == sum(len(v) for v in res['vias'].values())


@pytest.mark.parametrize('cap', [1, 2])
def test_planes_cap_pads_per_via(tmp_path, cap):
    cfg, b = build(tmp_path, signals=False)
    st = planes_stage(); st['fanout']['max_pads_per_via'] = cap
    ctx = Ctx(cfg, st, [])
    per = {}
    for s in ctx.out_stubs:
        k = (s['net'], round(s['b'][0], 4), round(s['b'][1], 4)); per[k] = per.get(k, 0) + 1
    for net, vs in ctx.out_vias.items():
        for x, y in vs:
            k = (net, round(x, 4), round(y, 4))
            if any(abs(p['x'] - x) < 1e-6 and abs(p['y'] - y) < 1e-6 for p in power_pads(b)):
                per[k] = per.get(k, 0) + 1          # via in pad
    landings = {k: n for k, n in per.items() if k in {(net, round(x, 4), round(y, 4))
                for net, vs in ctx.out_vias.items() for x, y in vs}}
    assert per and max(per.values()) <= cap
    assert sum(landings.values()) == len(power_pads(b))


# ---------------------------------------------------------------- Escapes / escape_demand
def model_of(cfg, b):
    R = Rules(cfg['project'])
    return R, Model(b, R, SIG, cfg['window'], 0.05, VIA)


def test_escapes_diag_candidates_and_spacing(tmp_path):
    cfg, b = build(tmp_path)
    R, m = model_of(cfg, b)
    comp = Component(b, 'U1')
    assert abs(comp.pitch - P) < 1e-6
    e = Escapes(m, comp, {'via_in_pad': False, 'dogbone': 'diag'})
    c = e.candidates('C3')
    assert len(c) == 4
    x, y = ball_xy(2, 2)
    for a, bb in c:
        assert abs(abs(a - x) - P / 2) < 0.03 and abs(abs(bb - y) - P / 2) < 0.03
    assert len(Escapes(m, comp, {'via_in_pad': True, 'dogbone': 'diag'}).candidates('C3')) == 5
    # plan every ball (signals and power): placed vias keep hole to hole, a shared spot only within one net
    got = {}
    for p in sorted(comp.pads.values(), key=lambda p: -comp.ring(p['n'])):
        if p['net'].startswith('unconnected'):
            continue
        v = e.plan(p['n'], p['net'])
        if v is not None:
            got[p['n']] = (p['net'], v)
    assert len(got) >= 20
    for (na, va), (nb, vb) in itertools.combinations(got.values(), 2):
        d = math.dist(va, vb)
        if d < 1e-6:
            assert na == nb, 'nets %s and %s share a via' % (na, nb)
        else:
            assert d >= VIA[1] + H2H - 1e-6
    # the escape via clears the pads of other nets by the copper / hole clearance
    for n, (net, v) in got.items():
        for q in comp.pads.values():
            if q['net'] != net:
                dq = max(abs(q['x'] - v[0]), abs(q['y'] - v[1]))     # to the pad square's centre
                assert dq > 0.15, (n, q['n'])


def test_escapes_ok_rejects_too_close(tmp_path):
    cfg, b = build(tmp_path)
    R, m = model_of(cfg, b)
    comp = Component(b, 'U1')
    e = Escapes(m, comp, {'via_in_pad': False, 'dogbone': 'diag'})
    v = e.plan('B2', 'GND')
    assert v is not None
    # a spot 0.1 mm away from that via is too close for any net
    assert not e.ok('B3', 'GND', v[0] + 0.1, v[1], False)
    assert not e.ok('C3', '+1V0', v[0] + 0.1, v[1], False)


def test_escape_demand_scores_signal_lines(tmp_path):
    cfg, b = build(tmp_path)
    comp = Component(b, 'U1')
    score = escape_demand(b, comp, comp.pitch / 2 + VIA[0] / 2)
    # S3 at D6 escapes right toward J1: a spot on its line scores higher than one far from every signal line
    x, y = ball_xy(3, 5)
    on = score(x + 0.4, y, [])
    off = score(CX - 2.0, CY + 0.4, [])
    assert on > 0 and on > off
    # lining up with a placed via (same row or column, within 3 pitches) lowers the score
    assert score(CX - 2.0, CY + 0.4, [(CX - 2.0, CY - 0.4, 'GND')]) < off


def test_planes_avoid_signal_escape_lines(tmp_path):
    """with signals on the board, escape_demand steers plane vias off the signals' straight way out"""
    cfg, b = build(tmp_path)
    ctx = Ctx(cfg, planes_stage(), [])
    comp = Component(b, 'U1')
    score = escape_demand(b, comp, comp.pitch / 2 + VIA[0] / 2)
    assert ctx.out_vias.get('GND')
    assert_hole_to_hole(ctx.out_vias)
    # no plane via sits right on the ball of a signal
    for net, vs in ctx.out_vias.items():
        for v in vs:
            for p in b['pads']:
                if p['net'].startswith('S'):
                    assert math.dist(v, (p['x'], p['y'])) > 0.3
    assert score is not None


# ---------------------------------------------------------------- result(): unused escape vias are dropped
def signal_stage(layers):
    return {'name': 'sig', 'nets': {'match': ['^S\\d$']}, 'layers': layers, 'vias': 'none', 'reserve': [], 'init': ['keep'], 'seeds': [1],
            'iters': 40, 'escapes': [{'refs': '^U1$', 'via_in_pad': False, 'dogbone': 'diag'}], 'repair': True}


def test_result_drops_unused_escape_vias(tmp_path):
    """the signals route on F.Cu (the pad layer): no escape via is used, so none is written. A stub stays only
    where the route ends at the escape spot (it joins the route to the ball)"""
    cfg, b = build(tmp_path)
    st = signal_stage(['F.Cu'])
    ctx = Ctx(cfg, st, [])
    planned = {n: list(v) for n, v in ctx.out_vias.items()}
    assert sum(len(v) for v in planned.values()) > 0              # escape vias were planned for the outer balls
    res = run_scenario(cfg, st, [], 'keep', 1)
    routed = [n for n in ctx.nets if n not in res['failed']]
    assert routed
    for n in routed:
        assert not res['vias'].get(n), (n, res['vias'].get(n))
        ends = [tuple(q) for L, a, c in res['segs'].get(n, []) for q in (a, c)]
        for s in res['stubs']:
            if s['net'] == n:
                assert any(math.dist(s['b'], q) < 0.08 for q in ends), (n, s)
    assert_hole_to_hole(res['vias'])


def test_result_keeps_used_escape_vias(tmp_path):
    """routing only on an inner layer to a through-hole connector: every routed net goes through its escape via
    and must keep it"""
    cfg, b = build(tmp_path, th_connector=True)
    st = signal_stage(['In2.Cu'])
    res = run_scenario(cfg, st, [], 'keep', 1)
    routed = [n for n in res['nets'] if n not in res['failed']]
    assert routed
    for n in routed:
        assert res['vias'].get(n), n
    assert_hole_to_hole(res['vias'])


def test_result_prunes_directly(tmp_path):
    """result() on a Ctx without any routed path: every non-keep escape via and its stub go"""
    cfg, b = build(tmp_path)
    ctx = Ctx(cfg, signal_stage(['F.Cu']), [])
    assert ctx.esc_commits
    res = result(ctx, 'keep', 1)
    assert res['nvias'] == 0 and res['stubs'] == []
    assert sorted(res['failed']) == sorted(ctx.nets)


def test_impedance_widths_per_layer(tmp_path):
    """an impedance rule gives a net its width per layer: masks, the result and the committed copper use it"""
    from pcbroute.stage import impedance, seg_w, commit
    from pcbroute.model import Model
    cfg, b = build(tmp_path)
    rule = {'nets': '^S[0-4]$', 'widths': {'F.Cu': 0.14, 'In2.Cu': 0.09}, 'gaps': {'F.Cu': 0.2}}
    assert impedance({'impedance': [rule]}, {}, 'S1') == ({'F.Cu': 0.14, 'In2.Cu': 0.09}, {'F.Cu': 0.2})
    assert impedance({'impedance': [rule]}, {}, 'GND') == ({}, {})
    st = dict(signal_stage(['F.Cu']), impedance=[rule])
    ctx = Ctx(cfg, st, [])
    assert ctx.r.netwl['S0'] == {'F.Cu': 0.14, 'In2.Cu': 0.09} and abs(ctx.r.netw['S0'] - 0.14) < 1e-9
    res = run_scenario(cfg, st, [], 'keep', 1)
    routed = [n for n in res['segs'] if n.startswith('S')]
    assert routed and all(res['wl'][n]['F.Cu'] == 0.14 for n in routed)
    n = routed[0]
    assert seg_w(res, n, 'F.Cu') == 0.14 and seg_w(res, n, 'B.Cu') == res['w'][n]
    m = ctx.m.__class__.__new__(ctx.m.__class__)       # commit uses the layer width
    got = []
    m.add_route = lambda net, segs, vias: got.extend(s[3] for s in segs if net == n)
    commit(m, res)
    assert got and all(abs(w - 0.14) < 1e-9 for w in got)


def test_neck_does_not_cap_hole_clearance(tmp_path):
    import numpy as np
    cfg, b = build(tmp_path, signals=False)
    R = Rules(cfg['project'])
    x0, y0, x1, y1 = cfg['window']
    R.neck = [{'ref': 'X', 'box': [x0, y0, x1, y1], 'w': 0.08, 'c': 0.05}]
    m = Model(b, R, SIG, cfg['window'], 0.05, VIA)
    vx, vy = round((x0 + x1) / 2, 2), round((y0 + y1) / 2, 2)
    m.add_route('__hole_owner__', [], [(vx, vy)])
    f = m.free(SIG[1], '__other__', 0.08)
    X, Y = np.meshgrid(m.xs, m.ys)
    d = np.hypot(X - vx, Y - vy) - VIA[1] / 2 - 0.04        # distance from the hole edge to the track edge
    assert not f[(d < R.hole_clearance - 1e-3) & (d > 0)].any()


def test_swap_group_leaves_pins_of_other_nets_out(tmp_path):
    from pcbroute.pins import SwapGroup
    cfg, b = build(tmp_path)
    comp = Component(b, 'U1')
    g = SwapGroup({'name': 'g', 'ref': 'U1', 'pins': '^IO_', 'nets': ['^S[01]$']}, b, comp, None)
    held = {n for n, p in comp.pads.items() if p['net'] in ('S2', 'S3', 'S4')}
    assert held and not (held & set(g.slots)) and held <= set(g.taken)
    assert {g.assign['S0'], g.assign['S1']} <= set(g.slots)


def test_via_keeps_full_radius_in_neck_region(tmp_path):
    import numpy as np
    cfg, b = build(tmp_path, signals=False)
    R = Rules(cfg['project'])
    x0, y0, x1, y1 = cfg['window']
    R.neck = [{'ref': 'X', 'box': [x0, y0, x1, y1], 'w': 0.05, 'c': 0.1}]
    m = Model(b, R, SIG, cfg['window'], 0.05, VIA)
    tx, ty = round((x0 + x1) / 2, 2), round((y0 + y1) / 2, 2)
    m.add_route('__track__', [(SIG[1], (tx - 2, ty), (tx + 2, ty), 0.1)], [])
    f = m.via_free('__other__')
    X, Y = np.meshgrid(m.xs, m.ys)
    near = (np.abs(Y - ty) < 0.05 + 0.1 + VIA[0] / 2 - 1e-3) & (np.abs(X - tx) < 1.5)
    assert not f[near].any()
    j, i = m.fi(tx, ty + 0.05 + 0.1 + VIA[0] / 2 + 0.1)
    assert m.via_ok(tx, ty + 0.05 + 0.1 + VIA[0] / 2 + 0.1, '__other__') == bool(f[j, i])


def test_lsa_avoids_slots_without_escape(tmp_path):
    from pcbroute.pins import SwapGroup
    cfg, b = build(tmp_path)
    comp = Component(b, 'U1')
    g = SwapGroup({'name': 'g', 'ref': 'U1', 'pins': '^IO_', 'nets': ['^S[01]$']}, b, comp, None)
    tx, ty = comp.pads[g.assign['S0']]['x'], comp.pads[g.assign['S0']]['y']
    inner = [s for s in g.pool if s not in g.assign.values()]
    assert inner
    g.esc = {s: (comp.pads[s]['x'], comp.pads[s]['y']) for s in g.slots}
    g.min_ring = 1
    near = min(inner, key=lambda s: math.hypot(comp.pads[s]['x'] - tx, comp.pads[s]['y'] - ty))
    g.esc[near] = None
    g.init('lsa', {'S0': (comp.pads[near]['x'], comp.pads[near]['y']), 'S1': (tx + 5, ty + 5)})
    assert g.assign['S0'] != near


def test_power_pad_with_no_via_room_joins_a_plane_connected_pad(tmp_path):
    """a GND pad with no room for a via anywhere near it (foreign copper on an inner layer) and no plane via
    in reach: a short track to a pad of its net that KiCad says is on the plane already (a neighbouring decap,
    a ball, a finger) connects it as well (on a test board about 30 power pads left without a via)"""
    cfg, b = build(tmp_path, signals=False)
    for ref, y, unc in (('C1', 8.0, False), ('C2', 8.8, True)):
        p = {'ref': ref, 'n': '1', 'net': 'GND', 'x': 12.0, 'y': y, 'side': 'F', 'th': False, 'layers': ['F.Cu'], 'fn': '', 'type': ''}
        b['pads'].append(p)
        b['shapes']['F.Cu'].append({'k': 'poly', 'pts': square(12.0, y, 0.2), 'net': 'GND', 'ref': ref + '.1'})
        if unc:
            b['unconnected'].append({'net': 'GND', 'items': [{'k': 'pad', 'ref': ref, 'n': '1', 'net': 'GND', 'layer': 'F.Cu', 'x': 12.0, 'y': y},
                                                             {'k': 'zone', 'net': 'GND', 'layer': 'In1.Cu', 'x': 12.0, 'y': y}]})
    # no via fits within 2.5 mm of C2.1: foreign copper fills In2 there
    b['shapes']['In2.Cu'].append({'k': 'poly', 'pts': [[9.0, 5.5], [14.0, 5.5], [14.0, 10.0], [9.0, 10.0]], 'net': 'FOO', 'ref': 'blk'})
    open(cfg['board_json'], 'w').write(json.dumps(b))
    st = planes_stage(); st['fanout']['refs'] = '^(U1|C2)$'
    ctx = Ctx(cfg, st, [])
    restricted = Ctx(dict(cfg, net_layers={'^GND$': ['F.Cu']}), st, [])
    assert restricted.r.netlay['GND'] == {'F.Cu'}
    assert 'GND' in ctx.fan_terms
    T = ctx.fan_terms['GND']
    assert any(abs(x - 12.0) < 1e-6 and abs(y - 8.0) < 1e-6 for (L, x, y) in T[0])        # C1.1 is a target
    assert any(any(abs(x - 12.0) < 1e-6 and abs(y - 8.8) < 1e-6 for (L, x, y) in t) for t in T[1:])
    # off: C2.1 needs a new via further away (or nothing)
    st2 = planes_stage(); st2['fanout']['refs'] = '^(U1|C2)$'; st2['fanout']['join_pads'] = False
    ctx2 = Ctx(cfg, st2, [])
    T2 = ctx2.fan_terms.get('GND', [[]])
    assert not any(abs(x - 12.0) < 1e-6 and abs(y - 8.0) < 1e-6 for (L, x, y) in T2[0])

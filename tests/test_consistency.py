# Invariants between the parts of the router that must agree, so a change to one of them can't silently
# break the others (each of these has broken once):
#
#   1. grid vs exact check: every point where the routing grid allows a track or a via passes the exact check
#      (check.py), for every net class, inside and outside a neck-down region. A disagreement means routes the
#      stage found are dropped at legalization (on a test board: 16 bus nets for hole clearance, RF pairs for via clearance).
#   2. swap groups: a pin held by a net outside the group is not a slot; a group net's terminals never include
#      a slot pad other than the one the group gives it (on a test board: 12 of 13 group nets had no path after lsa).
#   3. slot keep-outs follow the neck-down width and clearance (on a test board: channels between 0.8 mm slots closed).
#   4. a through via pays for every layer it occupies (astar).
import json, math, random
import numpy as np
import pytest
from pcbroute.check import Checker, new_shapes
from pcbroute.model import Model
from pcbroute.rules import Rules
from tests.test_miniboard import build, SIG, VIA, CX, CY, P, ball_xy

CLASSES = [{'name': 'Default', 'clearance': 0.1, 'track_width': 0.1},
           {'name': 'PWR', 'clearance': 0.15, 'track_width': 0.3},
           {'name': 'CLK', 'clearance': 0.15, 'track_width': 0.18},
           {'name': 'RF', 'clearance': 0.2, 'track_width': 0.11}]
PATTERNS = [{'pattern': '+*', 'netclass': 'PWR'}, {'pattern': 'CLK*', 'netclass': 'CLK'}, {'pattern': 'RF*', 'netclass': 'RF'}]
REGION = [CX - 2.6, CY - 2.6, CX + 2.6, CY + 2.6]          # the BGA courtyard


def board_with_obstacles(tmp_path):
    """the mini BGA board with netclasses of every kind and foreign copper between the balls: vias of an RF
    and a power net on the dog-bone spots, an RF track and a clock track through the ball field"""
    cfg, b = build(tmp_path, signals=False)
    pro = json.loads(open(cfg['project']).read())
    pro['net_settings']['classes'] = CLASSES; pro['net_settings']['netclass_patterns'] = PATTERNS
    open(cfg['project'], 'w').write(json.dumps(pro))
    for k, (net, (i, j)) in enumerate([('RFA', (1, 1)), ('+1V8', (3, 1)), ('RFA', (1, 3)), ('GND', (3, 3))]):
        x, y = ball_xy(i, j); x += P / 2; y += P / 2
        for L in b['layers']:
            b['shapes'][L].append({'k': 'circ', 'x': x, 'y': y, 'r': VIA[0] / 2, 'net': net, 'ref': 'via'})
            b['shapes'][L].append({'k': 'circ', 'x': x, 'y': y, 'r': VIA[1] / 2, 'net': net, 'ref': 'hole'})
    y = ball_xy(4, 0)[1] + P / 2
    b['shapes']['In2.Cu'].append({'k': 'seg', 'a': [1.0, y], 'b': [9.0, y], 'r': 0.05, 'net': 'RFB', 'ref': 'trk'})
    x = ball_xy(0, 4)[0] + P / 2
    b['shapes']['B.Cu'].append({'k': 'seg', 'a': [x, 1.0], 'b': [x, 9.0], 'r': 0.05, 'net': 'CLKB', 'ref': 'trk'})
    return cfg, b


def model_and_checker(cfg, b, neck):
    R = Rules(cfg['project'])
    R.neck = neck
    m = Model(b, R, SIG, cfg['window'], 0.05, VIA)
    C = Checker(b, R, lambda s, L: False, cfg['window'])
    return R, m, C


def sample(mask, m, n, rnd, b=None):
    """n random free points, plus (b given) the free points closest to each obstacle via and track: a grid
    that is off by a little only shows right at the edge of what it allows"""
    J, I = np.nonzero(mask)
    sel = {(int(J[k]), int(I[k])) for k in rnd.sample(range(len(J)), min(n, len(J)))}
    if b is not None and len(J):
        X = m.xs[I]; Y = m.ys[J]
        for L, shp in b['shapes'].items():
            for sh in shp:
                if sh.get('ref') == 'via' and L == b['layers'][0]:
                    d = np.hypot(X - sh['x'], Y - sh['y'])
                elif sh.get('ref') == 'trk':
                    d = np.abs(Y - sh['a'][1]) if sh['a'][1] == sh['b'][1] else np.abs(X - sh['a'][0])
                else:
                    continue
                for k in np.argsort(d)[:25]:
                    sel.add((int(J[k]), int(I[k])))
    return [(float(m.xs[i]), float(m.ys[j])) for j, i in sorted(sel)]


def near_bga(m):
    X, Y = np.meshgrid(m.xs, m.ys)
    return (X > CX - 3.5) & (X < CX + 3.5) & (Y > CY - 3.5) & (Y < CY + 3.5)


@pytest.mark.parametrize('neck', [False, True])
@pytest.mark.parametrize('net', ['SIGX', 'CLKX', 'RFX', '+3V3'])
def test_grid_tracks_pass_the_exact_check(tmp_path, neck, net):
    cfg, b = board_with_obstacles(tmp_path)
    regions = [{'ref': 'U1', 'box': REGION, 'w': 0.1, 'c': 0.1}] if neck else []
    R, m, C = model_and_checker(cfg, b, regions)
    w = R.width(net); rnd = random.Random(1); bad = []
    for L in SIG:
        f = m.free(L, net, w) & near_bga(m)
        for x, y in sample(f, m, 150, rnd, b):
            res = {'segs': {net: [(L, (x, y), (x + 1e-7, y))]}, 'vias': {}, 'stubs': [], 'w': {net: w}}
            errs = C.check(new_shapes([res], b['layers'], VIA, neck=regions))
            bad += [(L, x, y, e['rule'], e['other'], e['d'], e['need']) for e in errs]
    assert not bad, '%d grid points fail the exact check, e.g. %s' % (len(bad), bad[:3])


@pytest.mark.parametrize('neck', [False, True])
@pytest.mark.parametrize('net', ['SIGX', 'CLKX', 'RFX', '+3V3'])
def test_grid_vias_pass_the_exact_check(tmp_path, neck, net):
    cfg, b = board_with_obstacles(tmp_path)
    regions = [{'ref': 'U1', 'box': REGION, 'w': 0.1, 'c': 0.1}] if neck else []
    R, m, C = model_and_checker(cfg, b, regions)
    rnd = random.Random(2); bad = []
    f = m.via_free(net) & near_bga(m)
    pts = sample(f, m, 300, rnd, b)
    assert pts, 'no via spot at all: the test board has no room'
    for x, y in pts:
        res = {'segs': {}, 'vias': {net: [(x, y)]}, 'stubs': [], 'w': {}}
        errs = C.check(new_shapes([res], b['layers'], VIA, neck=regions))
        bad += [(x, y, e['rule'], e['other'], e['d'], e['need']) for e in errs]
        assert m.via_ok(x, y, net), 'via_free and via_ok disagree at %.3f, %.3f' % (x, y)
    assert not bad, '%d via spots fail the exact check, e.g. %s' % (len(bad), bad[:3])


def test_neck_region_opens_channels_between_balls(tmp_path):
    """the point of the neck-down: a power track (0.3 / 0.15) can't pass between two 0.8 mm balls (0.3 mm pads
    here), inside the region it can. Guards against a fix of the above that just drops the caps"""
    cfg, b = board_with_obstacles(tmp_path)
    x0 = ball_xy(2, 0)[0] + P / 2                  # the channel between columns 1 and 2 (no obstacle copper)
    for neck, want in ((False, False), (True, True)):
        regions = [{'ref': 'U1', 'box': REGION, 'w': 0.1, 'c': 0.1}] if neck else []
        R, m, C = model_and_checker(cfg, b, regions)
        f = m.free('F.Cu', '+3V3', R.width('+3V3'))
        j, i = m.fi(x0, ball_xy(2, 0)[1])         # level with a ball row: 0.25 mm to each pad
        assert bool(f[j, i]) == want



def test_hole_by_a_neck_region_keeps_only_the_hole_clearance_outside_it(tmp_path):
    """a foreign via just outside a neck-down region: inside the region its hole gets a larger inflation (the
    clearance added on top is capped there), but outside the region the class clearance applies, and the
    region's inflation on top of it asked more than the hole clearance. A track that clears the via's land by
    its class clearance and the hole by the hole clearance (a gap KiCad allows) was walled off"""
    cfg, b = board_with_obstacles(tmp_path)
    R = Rules(cfg['project'])
    assert R.hole_clearance == 0.2 and R.clearance('+1V8') == 0.15 and R.clearance('SIGX') == 0.1
    vx, vy = 2.0, 2.0                       # a power via, clear of the mini board's ball field
    for L in b['layers']:
        b['shapes'][L].append({'k': 'circ', 'x': vx, 'y': vy, 'r': VIA[0] / 2, 'net': '+1V8', 'ref': 'via'})
        b['shapes'][L].append({'k': 'circ', 'x': vx, 'y': vy, 'r': VIA[1] / 2, 'net': '+1V8', 'ref': 'hole'})
    regions = [{'ref': 'U9', 'box': [0.5, 0.5, 1.95, 3.5], 'w': 0.1, 'c': 0.1}]    # its edge 0.05 mm from the via
    R, m, C = model_and_checker(cfg, b, regions)
    # 0.4 mm right of the via, outside the region: 0.025 mm more than land + class clearance + half width
    # (0.375), 0.05 mm more than hole + hole clearance + half width (0.35)
    x, y = vx + 0.4, vy
    res = {'segs': {'SIGX': [('F.Cu', (x, y), (x + 1e-7, y))]}, 'vias': {}, 'stubs': [], 'w': {'SIGX': 0.1}}
    assert not C.check(new_shapes([res], b['layers'], VIA, neck=regions))
    j, i = m.fi(x, y)
    assert m.NKC[j, i] > 1.0                # outside the region
    assert m.free('F.Cu', 'SIGX', 0.1)[j, i]
    # inside the region the hole clearance still holds: 0.34 mm from the via's centre clears its land by the
    # capped clearance, but a 0.1 mm track there is 0.19 mm from the hole's edge
    x, y = vx - 0.325, vy - 0.1
    j, i = m.fi(x, y)
    assert abs(m.xs[i] - x) < 1e-6 and abs(m.ys[j] - y) < 1e-6
    assert m.NKC[j, i] < 1.0 and not m.free('F.Cu', 'SIGX', 0.1)[j, i]
    res = {'segs': {'SIGX': [('F.Cu', (x, y), (x + 1e-7, y))]}, 'vias': {}, 'stubs': [], 'w': {'SIGX': 0.1}}
    assert [e['rule'] for e in C.check(new_shapes([res], b['layers'], VIA, neck=regions))] == ['hole_clearance']


# ---------------------------------------------------------------- swap groups and slot keep-outs

def test_group_terms_never_use_another_slot(tmp_path):
    """a fan-out stage that takes its terminals from KiCad's unconnected items: a group net moved to another pin
    must not keep its original ball as a terminal"""
    from tests.test_miniboard import build as build_sig
    from pcbroute.stage import Ctx
    cfg, b = build_sig(tmp_path)
    # KiCad reports S0 and S1 unconnected: their balls and their connector pads
    b['unconnected'] = [{'net': n, 'items': [{'k': 'pad', 'ref': p['ref'], 'n': p['n'], 'net': n, 'layer': 'F.Cu', 'x': p['x'], 'y': p['y']}
                                             for p in b['pads'] if p['net'] == n]} for n in ('S0', 'S1')]
    open(cfg['board_json'], 'w').write(json.dumps(b))
    cfg['groups'] = [{'name': 'g', 'ref': 'U1', 'pins': '^IO_', 'nets': ['^S[01]$'], 'fixed': [], 'allow': {}, 'spares': True,
                      'escape': {'via_in_pad': False, 'dogbone': 'diag', 'min_ring': 1}}]
    st = {'name': 'fo', 'nets': {'match': ['^S[01]$'], 'unrouted_only': True}, 'groups': ['g'], 'layers': SIG, 'vias': 'all',
          'reserve': [], 'escapes': [], 'init': ['keep'], 'seeds': [1], 'iters': 5}
    ctx = Ctx(cfg, st, [])
    g = ctx.groups[0]
    a, c = g.assign['S0'], g.assign['S1']
    g.assign['S0'], g.assign['S1'] = c, a                  # swap them, as lsa or a pass would
    slotpts = {(round(g.c.pads[s]['x'], 3), round(g.c.pads[s]['y'], 3)) for s in g.slots}
    for net in ('S0', 'S1'):
        T = ctx.terms(net)
        own = g.assign[net]
        own_pt = (round(g.c.pads[own]['x'], 3), round(g.c.pads[own]['y'], 3))
        for t in T[1:]:                                    # T[0] is the slot terminal the group gives it
            for L, x, y in t:
                assert (round(x, 3), round(y, 3)) not in slotpts - {own_pt}, '%s has another slot as a terminal' % net


def test_slot_keepouts_follow_neck_down(tmp_path):
    """SlotBlocks of a stage with a wide net (0.3 / 0.15): with a neck-down region on the part, the channel
    between two slots stays open for a 0.1 mm track"""
    from tests.test_miniboard import build as build_sig
    from pcbroute.stage import Ctx
    cfg, b = build_sig(tmp_path)
    pro = json.loads(open(cfg['project']).read())
    pro['net_settings']['classes'] = CLASSES; pro['net_settings']['netclass_patterns'] = PATTERNS
    open(cfg['project'], 'w').write(json.dumps(pro))
    cfg['groups'] = [{'name': 'g', 'ref': 'U1', 'pins': '^IO_', 'nets': ['^S[01]$'], 'fixed': [], 'allow': {}, 'spares': True,
                      'escape': {'via_in_pad': False, 'dogbone': 'diag', 'min_ring': 1}}]
    cfg['neck_regions'] = [{'ref': 'U1', 'box': REGION, 'w': 0.1, 'c': 0.1}]
    st = {'name': 'fo', 'nets': {'match': ['^S[01234]$']}, 'groups': ['g'], 'layers': SIG, 'vias': 'all', 'width': 0.3,
          'reserve': [], 'escapes': [], 'init': ['keep'], 'seeds': [1], 'iters': 5}
    ctx = Ctx(cfg, st, [])
    assert ctx.blocks.w <= 0.1 + 1e-9 and ctx.blocks.c <= 0.1 + 1e-9


def test_via_step_pays_for_every_layer():
    """astar: a via onto a free layer at a cell another net uses on a third layer costs more than at a free cell"""
    from pcbroute.astar import _astar
    nl, NY, NX = 3, 5, 9
    FB = np.ones((nl, 2 * NY, 2 * NX), np.uint8); H = np.zeros((nl, NY, NX), np.float32)
    LF = np.ones(nl, np.float32); DM = np.ones((nl, 8), np.float32); VM = np.zeros((NY, NX), np.bool_)
    VM[2, 4] = True
    FB[0, :, 10:] = 0                       # layer 0 ends at column 4: the path must change layer at (2, 4)
    U = np.zeros((nl, NY, NX), np.float32)
    src = np.array([[0, 2, 0]], np.int64)

    def cost(U):
        p = _astar(FB, U, H, LF, DM, VM, True, 5.0, src, np.array([1]), np.array([2]), np.array([8]), 1.0, 0.0, 1.0, True)
        return len(p)
    assert cost(U) > 0
    U2 = U.copy(); U2[2, 2, 4] = 1.0       # a third layer uses the via cell: in hard mode the via is a wall
    assert cost(U2) == 0


def test_fanout_stage_with_groups_neck_and_drc_terms_routes_everything(tmp_path):
    """the combination that broke on a real board: a fan-out stage that takes its terminals from KiCad's
    unconnected list (unrouted_only), swappable pins (lsa moves the nets), a neck-down region on the BGA and a
    wide net in the stage. Every net must route and pass the exact check"""
    from tests.test_miniboard import build as build_sig
    from pcbroute.stage import run_scenario
    from pcbroute.check import violations
    cfg, b = build_sig(tmp_path)
    pro = json.loads(open(cfg['project']).read())
    pro['net_settings']['classes'] = CLASSES; pro['net_settings']['netclass_patterns'] = PATTERNS
    open(cfg['project'], 'w').write(json.dumps(pro))
    sig = ('S0', 'S1', 'S2', 'S3', 'S4')
    b['unconnected'] = [{'net': n, 'items': [{'k': 'pad', 'ref': p['ref'], 'n': p['n'], 'net': n, 'layer': 'F.Cu', 'x': p['x'], 'y': p['y']}
                                             for p in b['pads'] if p['net'] == n]} for n in sig]
    open(cfg['board_json'], 'w').write(json.dumps(b))
    cfg['groups'] = [{'name': 'g', 'ref': 'U1', 'pins': '^IO_', 'nets': ['^S[0-4]$'], 'fixed': [], 'allow': {}, 'spares': True,
                      'escape': {'via_in_pad': False, 'dogbone': 'diag', 'min_ring': 1}}]
    cfg['neck_regions'] = [{'ref': 'U1', 'box': REGION, 'w': 0.1, 'c': 0.1}]
    st = {'name': 'fo', 'nets': {'match': ['^S[0-4]$'], 'unrouted_only': True}, 'groups': ['g'], 'layers': SIG, 'vias': 'all',
          'width': 0.3, 'reserve': [], 'escapes': [], 'init': ['lsa'], 'seeds': [1], 'iters': 60}
    res = run_scenario(cfg, st, [], 'lsa', 1)
    assert res['failed'] == [], res['failed']
    from pcbroute.__main__ import context
    board, skip, R = context(dict(cfg, stages=[st]), [res])     # the board as the result sees it (pins swapped)
    errs = violations(board, R, [res], skip, VIA, cfg['window'])
    assert not errs, errs[:3]


def test_congestion_stamps_follow_neck_down(tmp_path):
    """a wide net's congestion stamp inside a neck-down region uses the region's width and clearance: two
    legal tracks between the balls must not count as a conflict"""
    from tests.test_miniboard import build as build_sig
    from pcbroute.stage import Ctx
    cfg, b = build_sig(tmp_path)
    pro = json.loads(open(cfg['project']).read())
    pro['net_settings']['classes'] = CLASSES; pro['net_settings']['netclass_patterns'] = PATTERNS
    open(cfg['project'], 'w').write(json.dumps(pro))
    cfg['neck_regions'] = [{'ref': 'U1', 'box': REGION, 'w': 0.1, 'c': 0.1}]
    st = {'name': 'fo', 'nets': {'match': ['^S[0-4]$']}, 'groups': [], 'layers': SIG, 'vias': 'all',
          'reserve': [], 'escapes': [], 'init': ['keep'], 'seeds': [1], 'iters': 5}
    r = Ctx(cfg, st, []).r
    r.set_net('+3V3', 0.3, SIG, True)
    jin, iin = r.idx([('F.Cu', CX, CY)])[0][1:]
    jout, iout = r.idx([('F.Cu', 12.0, 8.5)])[0][1:]
    n_in = len(r._stamp_flat('+3V3', [(0, jin, iin)])); n_out = len(r._stamp_flat('+3V3', [(0, jout, iout)]))
    assert n_in < n_out
    # 0.1 + 0.1 inside: a disc of radius 0.2 mm
    assert n_in == len(r._disc(0.2))


def test_later_nets_keep_a_via_spot_at_every_pad(tmp_path):
    """a stage that routes some nets plans one via spot (and stub) next to each SMD pad of the nets it leaves
    for later (a later stage or the finish rounds), on any part type, and makes it expensive for its own nets.
    On a test board flash and pull-up pads were boxed in by inner-layer tracks of earlier stages, with no via spot left"""
    from tests.test_miniboard import build as build_sig
    from pcbroute.stage import Ctx
    cfg, b = build_sig(tmp_path)
    st = {'name': 'fo', 'nets': {'match': ['^S[0-2]$']}, 'groups': [], 'layers': SIG, 'vias': 'all',
          'reserve': [], 'escapes': [], 'init': ['keep'], 'seeds': [1], 'iters': 5}
    ctx = Ctx(cfg, st, [])
    later = set(ctx.pending_nets())
    assert {'S3', 'S4'} <= later and not later & {'S0', 'S1', 'S2', 'GND', '+1V0'}
    spots = {(n, pad): v for n, pad, v in ctx.via_spots}
    for n in ('S3', 'S4'):
        pads = [p for p in b['pads'] if p['net'] == n]
        assert all((n, p['ref'] + '.' + p['n']) in spots for p in pads if p['ref'] != 'U1'), (n, spots)
        # the BGA's balls have their escape plan: no spot there (they would crowd the channels between balls)
        assert not any((n, p['ref'] + '.' + p['n']) in spots for p in pads if p['ref'] == 'U1')
    for (n, pad), (x, y) in spots.items():
        assert ctx.m.via_ok(x, y, n)
        cells = ctx.r.idx([(L, x, y) for L in SIG])
        assert all(ctx.r.B[L, j, i] >= 30.0 for L, j, i in cells)
    # off
    ctx0 = Ctx(cfg, dict(st, via_spot_cost=0), [])
    assert not getattr(ctx0, 'via_spots', []) and float(ctx0.r.B.max()) == 0.0


def test_stage_nets_keep_their_own_via_spot_free_of_the_others(tmp_path):
    """a pad of a net routed in this stage (not on an area array, which has its escape plan) gets a via spot
    the other nets of the stage pay for and its own net doesn't (on a test board the flash pads lost every via spot
    to the other fan-out nets)"""
    from tests.test_miniboard import build as build_sig
    from pcbroute.stage import Ctx
    cfg, b = build_sig(tmp_path)
    st = {'name': 'fo', 'nets': {'match': ['^S[0-2]$']}, 'groups': [], 'layers': SIG, 'vias': 'all',
          'reserve': [], 'escapes': [], 'init': ['keep'], 'seeds': [1], 'iters': 5}
    # a stage without an escape plan for the BGA (the finish rounds): its open balls keep a spot too
    ctx = Ctx(cfg, st, [])
    mine = [(n, pad, v) for n, pad, v in ctx.via_spots if n in ('S0', 'S1', 'S2')]
    assert any(pad.startswith('U1.') for n, pad, v in mine) and any(pad.startswith('J1.') for n, pad, v in mine)
    # with one: not on the BGA (its plan decides)
    st = dict(st, escapes=[{'refs': '^U1$', 'via_in_pad': False, 'dogbone': 'diag'}])
    ctx = Ctx(cfg, st, [])
    mine = [(n, pad, v) for n, pad, v in ctx.via_spots if n in ('S0', 'S1', 'S2')]
    assert mine and all(pad.startswith('J1.') for n, pad, v in mine)       # not on the BGA
    r = ctx.r
    for n, pad, (x, y) in mine:
        C, V = r.own_cost[n]
        cells = r.idx([(L, x, y) for L in SIG])
        assert all(r.B[L, j, i] >= 30.0 for L, j, i in cells)
        own = {tuple(c) for c in C.tolist()}
        assert all((L, j, i) in own for L, j, i in cells.tolist())
    # the exemption is undone after a search: Hc is H + B again
    n = mine[0][0]
    r.route_net(n, ctx.terms(n), 0.0)
    assert np.allclose(r.Hc, r.H + r.B)


def test_planned_via_spots_keep_via_spacing(tmp_path):
    """two pads close together (each of its own net) never get the same or overlapping via spots"""
    from tests.test_miniboard import build as build_sig
    from pcbroute.stage import Ctx
    cfg, b = build_sig(tmp_path)
    st = {'name': 'fo', 'nets': {'match': ['^S0$']}, 'groups': [], 'layers': SIG, 'vias': 'all',
          'reserve': [], 'escapes': [], 'init': ['keep'], 'seeds': [1], 'iters': 5}
    ctx = Ctx(cfg, st, [])
    m = ctx.m; sp = ctx.via_spots
    assert len(sp) >= 4
    for k, (n1, p1, a) in enumerate(sp):
        for n2, p2, c in sp[k + 1:]:
            need = m.via_drill + m.R.hole_to_hole if n1 == n2 else m.via_dia + max(m.R.clearance(n1), m.R.clearance(n2))
            assert math.hypot(a[0] - c[0], a[1] - c[1]) >= need - 1e-9, (p1, p2)


def test_a_reserved_escape_spot_is_free_for_its_own_net(tmp_path):
    """an escape spot kept free for a ball ('__resv__<ref>|<net>', planes stage) blocks every other net and not
    the ball's own net (on a test board a bias net failed every finish round; its only via spot was the one kept for it)"""
    from tests.test_miniboard import build as build_sig
    cfg, b = build_sig(tmp_path)
    R = Rules(cfg['project']); m = Model(b, R, SIG, cfg['window'], 0.05, VIA)
    x, y = ball_xy(0, 1); x += P / 2; y += P / 2          # A2's dog-bone spot (S0)
    assert m.via_ok(x, y, 'S0') and m.via_ok(x, y, 'S1')
    from types import SimpleNamespace
    from pcbroute.stage import Ctx
    Ctx.reserve_spot(SimpleNamespace(m=m, board=b), 'U1', 'S0', x, y)
    assert m.via_ok(x, y, 'S0')
    assert not m.via_ok(x, y, 'S1')
    # and another net's via keeps hole to hole from a via there
    d = VIA[1] + m.R.hole_to_hole - 1e-3
    assert not m.via_ok(x + d, y, 'S1')


@pytest.mark.parametrize('mode,sig_ok,pwr_ok', [(False, False, False), (True, False, True), ('all', True, True)])
def test_router_vias_in_pads_follow_the_fab_rule(tmp_path, mode, sig_ok, pwr_ok):
    """the router may put a net's via anywhere its own copper is, its own pads included: the fab rule decides
    where that is allowed. BGA balls per the part's escape rule (here no via in pad), passives per
    passive_via_in_pad (true: power pads, "all": every pad)"""
    from tests.test_miniboard import build as build_sig, square as sq
    from pcbroute.stage import Ctx
    cfg, b = build_sig(tmp_path)
    for k, (net, y) in enumerate((('S9', 8.0), ('GND', 8.8))):
        b['pads'].append({'ref': 'R1', 'n': str(k + 1), 'net': net, 'x': 12.0, 'y': y, 'side': 'F', 'th': False, 'layers': ['F.Cu'], 'fn': '', 'type': ''})
        b['shapes']['F.Cu'].append({'k': 'poly', 'pts': sq(12.0, y, 0.3), 'net': net, 'ref': 'R1.%d' % (k + 1)})
    open(cfg['board_json'], 'w').write(json.dumps(b))
    cfg['passive_via_in_pad'] = mode
    st = {'name': 'fo', 'nets': {'match': ['^S0$']}, 'groups': [], 'layers': SIG, 'vias': 'all', 'reserve': [], 'escapes': [],
          'init': ['keep'], 'seeds': [1], 'iters': 5, 'via_spot_cost': 0}
    m = Ctx(cfg, st, []).m
    x, y = ball_xy(0, 1)
    assert not m.via_ok(x, y, 'S0')                     # U1: via_in_pad false
    assert m.via_ok(12.0, 8.0, 'S9') == sig_ok
    assert m.via_ok(12.0, 8.8, 'GND') == pwr_ok


def test_an_unused_escape_via_keeps_its_stub_when_the_route_ends_at_the_spot(tmp_path):
    """the route reaches the escape spot on the pad's own layer and stops there: the via goes (not used), the
    stub stays (it is what joins the route to the pad). It goes only when the route reaches the pad itself"""
    from tests.test_miniboard import build as build_sig
    from pcbroute.stage import Ctx, result
    cfg, b = build_sig(tmp_path)
    st = {'name': 'fo', 'nets': {'match': ['^S0$']}, 'groups': [], 'layers': SIG, 'vias': 'all', 'reserve': [], 'escapes': [],
          'init': ['keep'], 'seeds': [1], 'iters': 5, 'via_spot_cost': 0}
    ctx = Ctx(cfg, st, [])
    p = next(q for q in b['pads'] if q['net'] == 'S0' and q['ref'] == 'U1')
    v = (round(p['x'] + P / 2, 4), round(p['y'] + P / 2, 4))
    ctx.commit_escape('S0', p, v)
    r = ctx.r
    J1 = next(q for q in b['pads'] if q['net'] == 'S0' and q['ref'] == 'J1')

    def cells(pts):
        return [tuple(c) for c in r.idx([('F.Cu', x, y) for x, y in pts]).tolist()]
    # F.Cu path from the connector pad to the via spot (not to the ball)
    r.paths['S0'] = cells([(J1['x'] - t * (J1['x'] - v[0]), J1['y'] - t * (J1['y'] - v[1])) for t in np.linspace(0, 1, 200)])
    res = result(ctx, 'keep', 1)
    assert not any(abs(x - v[0]) < 1e-6 and abs(y - v[1]) < 1e-6 for x, y in res['vias'].get('S0', []))
    assert any(s['net'] == 'S0' and abs(s['b'][0] - v[0]) < 1e-6 for s in res['stubs'])
    # the route goes on to the ball itself: the stub is not needed
    r.paths['S0'] = r.paths['S0'] + cells([(v[0] - t * (v[0] - p['x']), v[1] - t * (v[1] - p['y'])) for t in np.linspace(0, 1, 40)])
    res = result(ctx, 'keep', 1)
    assert not any(s['net'] == 'S0' and abs(s['b'][0] - v[0]) < 1e-6 for s in res['stubs'])


def test_net_gap_finds_unjoined_copper():
    from pcbroute.stage import net_gap
    T = [[('F.Cu', 0.0, 0.0)], [('B.Cu', 5.0, 0.0)]]
    segs = [('F.Cu', [0.0, 0.0], [2.0, 0.0]), ('B.Cu', [2.0, 0.0], [5.0, 0.0])]
    assert net_gap(T, segs, [[2.0, 0.0]], [], 0.075) is None                 # a via joins the two layers
    g = net_gap(T, segs, [], [], 0.075)                                       # no via: two clusters
    assert g is not None and g[0] < 0.08
    segs2 = [('F.Cu', [0.0, 0.0], [2.0, 0.0]), ('F.Cu', [2.5, 0.0], [5.0, 0.0])]
    T2 = [[('F.Cu', 0.0, 0.0)], [('F.Cu', 5.0, 0.0)]]
    g = net_gap(T2, segs2, [], [], 0.075)
    assert g is not None and abs(g[0] - 0.5) < 1e-6
    # a stub closes the gap; a T junction onto the middle of a segment joins
    assert net_gap(T2, segs2, [], [{'layer': 'F.Cu', 'a': [2.0, 0.0], 'b': [2.5, 0.0]}], 0.075) is None
    T3 = T2 + [[('F.Cu', 1.0, 3.0)]]
    assert net_gap(T3, segs2 + [('F.Cu', [1.0, 3.0], [1.0, 0.05])], [], [{'layer': 'F.Cu', 'a': [2.0, 0.0], 'b': [2.5, 0.0]}], 0.075) is None
    # terminals that share a point need no copper; a through-hole terminal touches any layer
    assert net_gap([[('F.Cu', 1.0, 1.0)], [('F.Cu', 1.0, 1.0)]], [], [], [], 0.075) is None
    assert net_gap([[('F.Cu', 0.0, 0.0), ('B.Cu', 0.0, 0.0)], [('B.Cu', 3.0, 0.0)]], [('B.Cu', [0.0, 0.0], [3.0, 0.0])], [], [], 0.075) is None


def test_exit_lane_in_front_of_open_pads(tmp_path):
    """on a part with 4 or more pads, the strip outward in front of an open pad costs other nets too; 0: off"""
    from tests.test_miniboard import build as build_sig
    from pcbroute.stage import Ctx
    cfg, b = build_sig(tmp_path)
    st = {'name': 'fo', 'nets': {'match': ['^S[0-2]$']}, 'groups': [], 'layers': SIG, 'vias': 'all',
          'reserve': [], 'escapes': [], 'init': ['keep'], 'seeds': [1], 'iters': 5}
    on = int((Ctx(cfg, st, []).r.B > 0).sum())
    off = int((Ctx(cfg, dict(st, exit_lane=0), []).r.B > 0).sum())
    assert on > off > 0


def test_rejoin_net_takes_its_terminals_from_the_copper_left(tmp_path):
    """a net whose copper was ripped in part (unblock.rejoin) is not in the DRC list of the board before the rip:
    its terminals are the pieces left in the model, so the old stub on its pad is joined, not routed again"""
    from tests.test_miniboard import build as build_sig
    from pcbroute.stage import Ctx
    cfg, b = build_sig(tmp_path)
    b['shapes']['F.Cu'].append({'k': 'seg', 'a': [3.8, 3.0], 'b': [7.0, 3.0], 'r': 0.05, 'net': 'S0', 'ref': 'trk'})
    b['shapes']['F.Cu'].append({'k': 'seg', 'a': [9.0, 5.0], 'b': [10.0, 5.0], 'r': 0.05, 'net': 'S0', 'ref': 'trk'})   # no pad: left out
    b['unconnected'] = []
    open(cfg['board_json'], 'w').write(json.dumps(b))
    st = {'name': 'f', 'nets': {'match': ['^S0$'], 'rejoin': ['S0'], 'unrouted_only': True}, 'layers': SIG, 'vias': 'all',
          'rip_stage_nets': False, 'reserve': [], 'escapes': [], 'init': ['keep'], 'seeds': [1], 'iters': 5}
    ctx = Ctx(cfg, st, [])
    T = ctx.fixed_terms['S0']
    assert len(T) == 2
    stub = max(T, key=len)
    assert any(abs(x - 7.0) < 1e-6 and L == 'F.Cu' for L, x, y in stub)       # the stub's far end is a terminal point
    assert not any(abs(y - 5.0) < 1e-6 for t in T for L, x, y in t)          # the padless piece is not


def _s0_board(tmp_path):
    from tests.test_miniboard import build as build_sig
    cfg, b = build_sig(tmp_path)
    p = next(q for q in b['pads'] if q['net'] == 'S0' and q['ref'] == 'J1')
    # a B.Cu track of the net that runs straight over the F.Cu pad: not joined to it (another layer)
    b['shapes']['B.Cu'].append({'k': 'seg', 'a': [p['x'] - 1.0, p['y']], 'b': [p['x'] + 1.0, p['y']], 'r': 0.05, 'net': 'S0', 'ref': 'trk'})
    return cfg, b, p


def test_a_pad_is_not_on_a_track_of_another_layer_that_crosses_it(tmp_path):
    """KiCad reports the pad and the track as two pieces; the pad's terminal must be the pad, not the track's
    piece (both terminals in one piece make a one-cell 'route' that adds nothing)"""
    from pcbroute.stage import Ctx
    cfg, b, p = _s0_board(tmp_path)
    b['unconnected'] = [{'net': 'S0', 'items': [
        {'k': 'pad', 'ref': 'J1', 'n': p['n'], 'net': 'S0', 'layer': 'F.Cu', 'x': p['x'], 'y': p['y']},
        {'k': 'track', 'net': 'S0', 'layer': 'B.Cu', 'x': p['x'] + 1.0, 'y': p['y']}]}]
    open(cfg['board_json'], 'w').write(json.dumps(b))
    st = {'name': 'f', 'nets': {'match': ['^S0$'], 'unconnected': True}, 'rip_stage_nets': False, 'layers': SIG, 'vias': 'all',
          'reserve': [], 'escapes': [], 'init': ['keep'], 'seeds': [1], 'iters': 5}
    T = Ctx(cfg, st, []).fixed_terms['S0']
    assert len(T) == 2
    pad = [t for t in T if all(L == 'F.Cu' for L, x, y in t)]
    assert pad and all(abs(x - p['x']) < 1e-6 and abs(y - p['y']) < 1e-6 for L, x, y in pad[0])
    assert not set(T[0]) & set(T[1])
    assert any(L == 'B.Cu' and abs(x - p['x'] - 1.0) < 1e-6 for t in T for L, x, y in t)     # the track's piece is the other


def test_fill_points_extend_the_main_terminal_and_a_bare_region_is_its_own(tmp_path):
    """islands_kicad's fill points: grp 'm' (the net's pour near the piece) join the terminal of the item flagged
    main; grp 'p' (a bare fill region) is a terminal of its own; fill points off the stage's layers are dropped"""
    from pcbroute.stage import Ctx
    from pcbroute.drc import canonical
    cfg, b, p = _s0_board(tmp_path)
    fills = [{'k': 'fill', 'net': 'S0', 'layer': 'B.Cu', 'x': 3.0 + 0.3 * k, 'y': 8.0, 'grp': 'm'} for k in range(5)]
    fills += [{'k': 'fill', 'net': 'S0', 'layer': 'In1.Cu', 'x': 3.0, 'y': 9.0, 'grp': 'm'}]
    items = [{'k': 'pad', 'ref': 'J1', 'n': p['n'], 'net': 'S0', 'layer': 'F.Cu', 'x': p['x'], 'y': p['y']},
             {'k': 'track', 'net': 'S0', 'layer': 'B.Cu', 'x': p['x'] + 1.0, 'y': p['y'], 'main': True}] + fills
    b['unconnected'] = canonical(b, [{'net': 'S0', 'items': items}])
    assert sum(1 for i in b['unconnected'][0]['items'] if i.get('main')) == 1     # canonical keeps the flag
    open(cfg['board_json'], 'w').write(json.dumps(b))
    st = {'name': 'f', 'nets': {'match': ['^S0$'], 'unconnected': True}, 'rip_stage_nets': False, 'layers': SIG, 'vias': 'all',
          'reserve': [], 'escapes': [], 'init': ['keep'], 'seeds': [1], 'iters': 5}
    T = Ctx(cfg, st, []).fixed_terms['S0']
    assert len(T) == 2
    main = [t for t in T if ('B.Cu', 3.0, 8.0) in t]
    assert main and any(L == 'B.Cu' and abs(y - p['y']) < 1e-6 for L, x, y in main[0])   # the track's piece, extended
    assert not any(L == 'In1.Cu' for t in T for L, x, y in t)
    # a bare region: its points are a terminal of their own
    b['unconnected'] = [{'net': 'S0', 'items': [dict(f, grp='p') for f in fills[:3]] + [items[1]]}]
    open(cfg['board_json'], 'w').write(json.dumps(b))
    T = Ctx(cfg, st, []).fixed_terms['S0']
    assert len(T) == 2 and any(set(t) == {(f['layer'], f['x'], f['y']) for f in fills[:3]} for t in T)


def test_seg_polydist_is_exact_between_samples():
    """the escape stub check measures the whole stub against a pad: a stub that passes a pad corner between
    the old six samples must still be seen"""
    from pcbroute.pins import seg_polydist
    sq = [[0.0, 0.0], [0.2, 0.0], [0.2, 0.2], [0.0, 0.2]]
    # a 1.7 mm diagonal stub whose closest approach to the square's corner (0.2, 0.2) is 0.035 mm
    import math
    off = 0.035 * math.sqrt(2)
    a = (0.2 + off - 0.85, 0.2 + 0.85); b = (0.2 + off + 0.85, 0.2 - 0.85)
    assert abs(seg_polydist(a[0], a[1], b[0], b[1], sq) - 0.035) < 1e-6
    assert seg_polydist(-1, 0.1, 1, 0.1, sq) == 0.0           # crosses it
    assert seg_polydist(0.05, 0.05, 0.1, 0.1, sq) == 0.0      # inside
    assert abs(seg_polydist(0.5, -1, 0.5, 1, sq) - 0.3) < 1e-9


def test_a_near_via_of_the_net_is_not_the_pads_when_nothing_joins_them(tmp_path):
    """a via of the net 0.9 mm from a pad, on copper KiCad reports apart from the pad: the pad's terminal is the
    pad alone (with the via in it, both terminals share a point and the 'route' is one cell)"""
    from tests.test_miniboard import build as build_sig, LAYERS
    from pcbroute.stage import Ctx
    cfg, b = build_sig(tmp_path)
    p = next(q for q in b['pads'] if q['net'] == 'S0' and q['ref'] == 'J1')
    vx, vy = p['x'] - 0.9, p['y'] + 0.4
    for L in LAYERS:
        b['shapes'][L].append({'k': 'circ', 'x': vx, 'y': vy, 'r': 0.175, 'net': 'S0', 'ref': 'via'})
    b['shapes']['B.Cu'].append({'k': 'seg', 'a': [vx, vy], 'b': [vx - 1.5, vy], 'r': 0.05, 'net': 'S0', 'ref': 'trk'})
    b['unconnected'] = [{'net': 'S0', 'items': [
        {'k': 'pad', 'ref': 'J1', 'n': p['n'], 'net': 'S0', 'layer': 'F.Cu', 'x': p['x'], 'y': p['y']},
        {'k': 'track', 'net': 'S0', 'layer': 'B.Cu', 'x': vx - 1.5, 'y': vy}]}]
    open(cfg['board_json'], 'w').write(json.dumps(b))
    st = {'name': 'f', 'nets': {'match': ['^S0$'], 'unconnected': True}, 'rip_stage_nets': False, 'layers': SIG, 'vias': 'all',
          'reserve': [], 'escapes': [], 'init': ['keep'], 'seeds': [1], 'iters': 5}
    T = Ctx(cfg, st, []).fixed_terms['S0']
    assert len(T) == 2 and not set(T[0]) & set(T[1])
    assert [(L, x, y) for L, x, y in min(T, key=len)] == [('F.Cu', p['x'], p['y'])]


def test_a_named_rejoin_net_that_lost_nothing_goes_by_kicads_list(tmp_path):
    """the plain pass names its net in rejoin (to select it) and rips nothing: the net's terminals are the pair
    KiCad reports, not every piece in the model (a zone net's pieces are joined by its pour, which the model
    doesn't hold: routing all of them never succeeds)"""
    from pcbroute.stage import Ctx
    cfg, b, p = _s0_board(tmp_path)
    b['unconnected'] = [{'net': 'S0', 'items': [
        {'k': 'pad', 'ref': 'J1', 'n': p['n'], 'net': 'S0', 'layer': 'F.Cu', 'x': p['x'], 'y': p['y']},
        {'k': 'track', 'net': 'S0', 'layer': 'B.Cu', 'x': p['x'] + 1.0, 'y': p['y']}]}]
    open(cfg['board_json'], 'w').write(json.dumps(b))
    st = {'name': 'f', 'nets': {'match': ['^S0$'], 'unconnected': True, 'rejoin': ['S0']}, 'rip_stage_nets': False,
          'layers': SIG, 'vias': 'all', 'reserve': [], 'escapes': [], 'init': ['keep'], 'seeds': [1], 'iters': 5}
    T = Ctx(cfg, st, []).fixed_terms['S0']
    assert any(L == 'B.Cu' and abs(x - p['x'] - 1.0) < 1e-6 for t in T for L, x, y in t)
    # selected only through rejoin (a power net the filters drop: 'pulled') and nothing ripped: still KiCad's list
    st['nets'] = dict(st['nets'], exclude=['^S0$'])
    ctx = Ctx(cfg, st, [])
    assert 'S0' in ctx.pulled
    assert any(L == 'B.Cu' and abs(x - p['x'] - 1.0) < 1e-6 for t in ctx.fixed_terms['S0'] for L, x, y in t)
    # ripped by the stage (unblock's auto_rip): the copper left in the model decides, as before
    st['auto_rip'] = [{'items': [{'k': 'seg', 'layer': 'B.Cu', 'a': [p['x'] - 1.0, p['y']], 'b': [p['x'] + 1.0, p['y']], 'net': 'S0'}]}]
    T = Ctx(cfg, st, []).fixed_terms['S0']
    assert not any(L == 'B.Cu' and abs(x - p['x'] - 1.0) < 1e-6 for t in T for L, x, y in t)


def _wire_board():
    """S0 runs pad P1 - a - b - via V - c on B.Cu - d, where a branch leaves to e; a pad P2 at d"""
    def seg(L, a, b, net='S0', **k):
        return dict({'k': 'seg', 'a': list(a), 'b': list(b), 'r': 0.05, 'net': net, 'ref': 'trk', 'locked': False}, **k)
    sq = lambda x, y, r=0.3: [[x - r, y - r], [x + r, y - r], [x + r, y + r], [x - r, y + r]]
    F = [{'k': 'poly', 'pts': sq(0, 0), 'net': 'S0', 'ref': 'P1.1'},
         seg('F.Cu', (0, 0), (2, 0)), seg('F.Cu', (2, 0), (4, 0)), seg('F.Cu', (4, 0), (6, 0)),
         {'k': 'circ', 'x': 6, 'y': 0, 'r': 0.2, 'net': 'S0', 'ref': 'via', 'locked': False}]
    B = [seg('B.Cu', (6, 0), (8, 0)), seg('B.Cu', (8, 0), (10, 0)), seg('B.Cu', (8, 0), (8, 3)),
         {'k': 'circ', 'x': 6, 'y': 0, 'r': 0.2, 'net': 'S0', 'ref': 'via', 'locked': False},
         {'k': 'poly', 'pts': sq(10, 0), 'net': 'S0', 'ref': 'P2.1', 'layer': 'B.Cu'}]
    return {'shapes': {'F.Cu': F, 'B.Cu': B}}


def test_wire_of_grows_a_rip_to_the_ends_of_its_wire():
    from pcbroute.unblock import wire_of
    b = _wire_board()
    got = wire_of(b, [{'k': 'seg', 'layer': 'F.Cu', 'a': [2, 0], 'b': [4, 0], 'net': 'S0'}])
    segs = {(i['layer'], tuple(i['a']), tuple(i['b'])) for i in got if i['k'] == 'seg'}
    # back to the pad on one side; through the via to the branch point on the other; the branches stay
    assert ('F.Cu', (0, 0), (2, 0)) in segs and ('F.Cu', (4, 0), (6, 0)) in segs and ('B.Cu', (6, 0), (8, 0)) in segs
    assert any(i['k'] == 'via' for i in got)
    assert ('B.Cu', (8, 0), (10, 0)) not in segs and ('B.Cu', (8, 0), (8, 3)) not in segs


def test_wire_of_stops_at_locked_copper_an_escape_via_and_power_nets():
    from pcbroute.unblock import wire_of
    b = _wire_board()
    b['shapes']['F.Cu'][1]['locked'] = True                 # P1 - a is locked
    got = wire_of(b, [{'k': 'seg', 'layer': 'F.Cu', 'a': [2, 0], 'b': [4, 0], 'net': 'S0'}])
    assert not any(i['k'] == 'seg' and tuple(i['a']) == (0, 0) for i in got)
    # a via next to a pad of its net is that pad's escape: kept, and nothing beyond it is taken
    b = _wire_board()
    b['shapes']['F.Cu'].append({'k': 'poly', 'pts': [[5.5, 0.4], [6.5, 0.4], [6.5, 1.0], [5.5, 1.0]], 'net': 'S0', 'ref': 'P3.1'})
    got = wire_of(b, [{'k': 'seg', 'layer': 'F.Cu', 'a': [2, 0], 'b': [4, 0], 'net': 'S0'}])
    assert not any(i['k'] == 'via' for i in got) and not any(i.get('layer') == 'B.Cu' for i in got)
    # a power net's rip is not grown (its pads go back to their plane instead)
    b = _wire_board()
    for L in b['shapes']:
        for s in b['shapes'][L]:
            s['net'] = 'GND'
    it = [{'k': 'seg', 'layer': 'F.Cu', 'a': [2, 0], 'b': [4, 0], 'net': 'GND'}]
    assert wire_of(b, it) == it


def test_stricter_third_net_reaches_all_masks(tmp_path):
    """Two closer default-class obstacles leave space. The RF net behind them doesn't."""
    from pcbroute.freemask import FreeMasks
    from pcbroute.viamask import via_free_coarse
    cfg, b = board_with_obstacles(tmp_path)
    b['shapes'] = {L: [] for L in b['layers']}
    R, m, _ = model_and_checker(cfg, b, [])
    fm = FreeMasks(m)
    L = 'F.Cu'
    j, i = m.fi(5, 5)
    for n, distance in [('A', .365), ('B', .366), ('RFA', .37)]:
        m.add_shape(L, dict(k='circ', r=.1, net=n, ref='pad', x=5.1 + distance, y=5))
        expected = n != 'RFA'
        assert m.free(L, 'SIGX', VIA[0])[j, i] == expected
        assert m.free_pts(L, 'SIGX', VIA[0], [j], [i])[0] == expected
        assert fm.free(L, 'SIGX', VIA[0], 0, m.NYF, 0, m.NXF)[j, i] == expected
        assert m.via_ok(5, 5, 'SIGX') == expected
        assert m.via_free('SIGX')[j, i] == expected
        assert via_free_coarse(m, 'SIGX', j, 1, i, 1)[0, 0] == expected

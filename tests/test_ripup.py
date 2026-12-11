# route.json rip_existing (pcbroute/ripup.py): the router may rip up the tracks it reads from the board, for all
# nets, net classes or the nets the checks flag, with KiCad's locked flag and locked nets as the exception. The
# default stays: board copper is fixed. A pure-Python board (no KiCad) with existing tracks that sit in a keep-out
# region or run side by side over a crosstalk budget, which a stage then routes again.
import json, math

import numpy as np
import pytest

from pcbroute import ripup
from pcbroute.stage import Ctx, rip_fn, run_scenario

LAYERS = ['F.Cu', 'In1.Cu', 'In2.Cu', 'B.Cu']
W, H = 20.0, 10.0
PADS = {'A': [(2, 4.75), (18, 4.75)], 'V': [(2, 5.25), (18, 5.25)]}
QUIET = [8.0, 5.05, 12.0, 7.0]              # a keep-out region over V's existing track


def sq(x, y, s=0.1):
    return [[x - s, y - s], [x + s, y - s], [x + s, y + s], [x - s, y + s]]


def build(tmp_path, locked=(), extra_classes=None):
    """two nets, A and V, U1 to J1 along the board, both already routed on F.Cu as straight tracks 0.5 mm apart
    (they carry a uuid, as extract.py gives KiCad's tracks). locked: the nets whose tracks KiCad has locked"""
    classes = [{'name': 'Default', 'clearance': 0.1, 'track_width': 0.15}] + list(extra_classes or [])
    pro = {'net_settings': {'classes': classes, 'netclass_patterns': [{'pattern': 'V', 'netclass': 'FAST'}]},
           'board': {'design_settings': {'rules': {'min_clearance': 0.1, 'min_hole_clearance': 0.2, 'min_hole_to_hole': 0.25,
                                                   'min_copper_edge_clearance': 0.3}}}}
    (tmp_path / 'b.kicad_pro').write_text(json.dumps(pro))
    shapes = {L: [] for L in LAYERS}; pads = []
    for n, ps in PADS.items():
        for k, (x, y) in enumerate(ps):
            ref, num = ('U1', '1' if n == 'A' else '2') if k == 0 else ('J1', '1' if n == 'A' else '2')
            pads.append({'ref': ref, 'n': num, 'net': n, 'x': x, 'y': y, 'side': 'F', 'th': False, 'layers': ['F.Cu'], 'fn': '', 'type': ''})
            shapes['F.Cu'].append({'k': 'poly', 'pts': sq(x, y), 'net': n, 'ref': '%s.%s' % (ref, num)})
        (a, b) = ps
        shapes['F.Cu'].append({'k': 'seg', 'a': list(a), 'b': list(b), 'r': 0.075, 'net': n, 'ref': 'trk',
                               'locked': n in locked, 'id': 'uuid-%s' % n})
    full = [[0, 0], [W, 0], [W, H], [0, H]]
    b = {'version': 5, 'layers': LAYERS, 'edge': [0, 0, W, H], 'outline': [full], 'pads': pads, 'shapes': shapes,
         'zones': [{'layers': ['In1.Cu'], 'net': 'GND', 'name': 'GND', 'pts': [full], 'notracks': False, 'novias': False, 'priority': 0},
                   {'layers': ['In2.Cu'], 'net': 'GND', 'name': 'GND', 'pts': [full], 'notracks': False, 'novias': False, 'priority': 0}],
         'keepouts': [], 'footprints': [{'ref': 'U1', 'x': 2, 'y': 5, 'rot': 0, 'side': 'F', 'crtyd': [1.6, 4.4, 2.4, 5.6], 'locked': True},
                                        {'ref': 'J1', 'x': 18, 'y': 5, 'rot': 0, 'side': 'F', 'crtyd': [17.6, 4.4, 18.4, 5.6], 'locked': True}],
         'unconnected': []}
    (tmp_path / 'b.json').write_text(json.dumps(b))
    cfg = {'board_json': str(tmp_path / 'b.json'), 'project': str(tmp_path / 'b.kicad_pro'), 'layers': ['F.Cu'],
           'window': [0, 0, W, H], 'groups': [], 'via': [0.35, 0.2]}
    return cfg, b


def stage(nets, **kw):
    st = {'name': 'again', 'nets': {'match': nets} if isinstance(nets, list) else nets, 'groups': [], 'layers': ['F.Cu'],
          'vias': 'none', 'init': ['keep'], 'seeds': [1], 'iters': 40, 'reserve': []}
    st.update(kw)
    return st


def board_tracks(ctx, net):
    return [s for s in ctx.m.shapes['F.Cu'] if s['k'] == 'seg' and s['net'] == net and s.get('id')]


def points(res, net, n=11):
    for L, a, b in res['segs'].get(net, []):
        for t in np.linspace(0, 1, n):
            yield L, a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t


def in_box(x, y, box, m=0.0):
    return box[0] - m <= x <= box[2] + m and box[1] - m <= y <= box[3] + m


# ---- settings and the rip filter ---------------------------------------------------------------------------------
def test_settings():
    assert ripup.settings({}) is None and ripup.settings({'rip_existing': False}) is None
    assert ripup.settings({'rip_existing': True})['all']
    s = ripup.settings({'rip_existing': {'classes': 'FAST', 'flagged': True, 'locked': '^GND$'}})
    assert s['classes'] == ['FAST'] and s['flagged'] == ['em', 'layout', 'drc'] and s['locked'] == ['^GND$'] and s['honor_locked']
    # a stage's own value wins, false turns it off there; the flagged nets of the run are inherited
    cfg = {'rip_existing': {'all': True, 'flagged_nets': ['V']}}
    assert ripup.settings(cfg, {'rip_existing': False}) is None
    assert ripup.settings(cfg, {'rip_existing': {'flagged': 'em'}})['flagged_nets'] == ['V']
    assert ripup.settings({'rip_existing': {'enabled': False, 'flagged_nets': ['V']}}) is None
    # protect and protect_classes lock their nets; a class named in classes is ripped all the same
    s = ripup.settings({'rip_existing': True, 'protect': ['^CLK$']})
    assert s['locked'] == ['^CLK$'] and s['locked_classes'] == ['RF']
    pol = ripup.Policy(s, lambda n: 'RF' if n.startswith('RF') else 'Default')
    assert not pol.net_ok('CLK') and not pol.net_ok('RF1') and pol.net_ok('D0')
    pol = ripup.Policy(ripup.settings({'rip_existing': {'classes': ['RF']}}), lambda n: 'RF' if n.startswith('RF') else 'Default')
    assert pol.net_ok('RF1') and not pol.net_ok('D0')
    with pytest.raises(ValueError):
        ripup.settings({'rip_existing': {'flagged': ['spice']}})


def test_rip_filter_keeps_board_tracks_by_default():
    trk = {'k': 'seg', 'a': [0, 0], 'b': [1, 0], 'r': 0.1, 'net': 'A', 'ref': 'trk', 'id': 'u1'}
    new = {'k': 'seg', 'a': [0, 0], 'b': [1, 0], 'r': 0.1, 'net': 'A', 'ref': 'new'}
    via = {'k': 'circ', 'x': 1, 'y': 1, 'r': 0.2, 'net': 'A', 'ref': 'via'}
    hole = {'k': 'circ', 'x': 1, 'y': 1, 'r': 0.1, 'net': 'A', 'ref': 'hole', 'id': 'U1.1'}     # a pad's hole
    rules = [{'nets': ['^A$']}]
    skip = rip_fn(rules)
    assert not skip(trk, 'F.Cu') and skip(new, 'F.Cu') and skip(via, 'F.Cu') and not skip(hole, 'F.Cu')
    pol = ripup.Policy(ripup.settings({'rip_existing': True}))
    skip = rip_fn(rules, pol)
    assert skip(trk, 'F.Cu') and skip(new, 'F.Cu') and skip(via, 'F.Cu') and not skip(hole, 'F.Cu')
    # KiCad's locked flag (tracks and vias), and the locked nets, stay
    assert not skip(dict(trk, locked=True), 'F.Cu') and not skip(dict(via, locked=True), 'F.Cu')
    assert skip(dict(new, locked=True), 'F.Cu')            # (copper of this run has no lock)
    skip = rip_fn(rules, ripup.Policy(ripup.settings({'rip_existing': {'all': True, 'locked': '^A$'}})))
    assert not skip(trk, 'F.Cu') and not skip(via, 'F.Cu') and skip(new, 'F.Cu')
    skip = rip_fn(rules, ripup.Policy(ripup.settings({'rip_existing': {'all': True, 'honor_locked': False}})))
    assert skip(dict(trk, locked=True), 'F.Cu')
    # only the selected nets' tracks; the rule still has to match
    pol = ripup.Policy(ripup.settings({'rip_existing': {'classes': ['FAST']}}), lambda n: 'FAST' if n == 'V' else 'Default')
    assert not rip_fn(rules, pol)(trk, 'F.Cu')
    assert rip_fn([{'nets': ['^V$']}], pol)(dict(trk, net='V'), 'F.Cu')
    assert not rip_fn([], pol)(dict(trk, net='V'), 'F.Cu')
    # an exact item rip (unblock, hotspots) takes a board track too
    assert rip_fn([{'items': [{'k': 'seg', 'layer': 'F.Cu', 'a': [1, 0], 'b': [0, 0], 'net': 'V'}]}], pol)(dict(trk, net='V'), 'F.Cu')


def test_apply_spec(tmp_path):
    cfg, b = build(tmp_path, locked=('A',))
    from pcbroute.rules import Rules
    nc = Rules(cfg['project']).netclass
    assert ripup.apply_spec(dict(cfg, stages=[stage(['^V$'])]), b, nc) is None
    spec = ripup.apply_spec(dict(cfg, stages=[stage(['^V$'], rip_existing={'classes': 'FAST', 'locked': '^A$'})]), b, nc)
    assert spec == {'nets': ['V'], 'locked_nets': ['A'], 'honor_locked': True}


def test_apply_spec_a_net_locked_in_one_stage_but_ripped_in_another(tmp_path):
    """stage one locks V, stage two rips it and routes it again: the apply step must take V's old track, else it
    stays beside the new route. A net every stage locks stays."""
    cfg, b = build(tmp_path)
    from pcbroute.rules import Rules
    nc = Rules(cfg['project']).netclass
    st1 = dict(stage(['^A$'], rip_existing={'all': True, 'locked': '^V$'}), name='one')
    st2 = dict(stage(['^V$'], rip_existing={'all': True}), name='two')
    spec = ripup.apply_spec(dict(cfg, stages=[st1, st2]), b, nc)
    assert spec['nets'] == ['A', 'V'] and spec['locked_nets'] == []
    st2 = dict(st2, rip_existing={'all': True, 'locked': '^V$'})
    assert ripup.apply_spec(dict(cfg, stages=[st1, st2]), b, nc)['locked_nets'] == ['V']


# ---- the flagged nets -----------------------------------------------------------------------------------------------
def test_flagged_from_reports():
    em = {'nets': {'V': {'xtalk_over': True, 'aggressor': 'A'}, 'A': {'xtalk_over': False}}}
    assert list(ripup.flagged_em(em)) == ['V']
    lay = {'flags': [{'rule': 'region', 'severity': 'error', 'net': '/X'}, {'rule': 'reference', 'severity': 'warning', 'net': '/Y'},
                     {'rule': 'courtyard', 'severity': 'error'}, {'rule': 'fence', 'severity': 'error', 'net': '/RF'}]}
    assert ripup.flagged_layout(lay) == {'/X': 'layout: region'}
    pos = {'x': 1, 'y': 1}
    drc = [{'type': 'clearance', 'items': [{'description': 'Track [/D3] on F.Cu, length 2.1 mm', 'pos': pos},
                                           {'description': 'Pad 4 [GND] of U2 on F.Cu', 'pos': pos}]},
           {'type': 'silk_overlap', 'items': [{'description': 'Track [/D4] on F.Cu', 'pos': pos}]},
           {'type': 'shorting_items', 'items': [{'description': 'Via [/D5] on F.Cu - B.Cu', 'pos': pos}]}]
    assert ripup.flagged_drc(drc) == {'/D3': 'drc: clearance', '/D5': 'drc: shorting_items'}


def em_cfg(cfg):
    return dict(cfg, electrical={'classes': [{'nets': '^V$', 'xtalk': 0.005}, {'nets': '^A$', 'rise_ns': 0.3}]})


def test_resolve_runs_em_check(tmp_path):
    cfg, b = build(tmp_path)
    cfg = em_cfg(cfg)
    cfg['rip_existing'] = {'flagged': 'em'}
    found = ripup.resolve(cfg, cfg['board_json'], log=lambda *a: None)
    assert list(found) == ['V'] and cfg['rip_existing']['flagged_nets'] == ['V']
    # asked by a stage only: off at the top, the stage gets the nets
    cfg, b = build(tmp_path)
    cfg = em_cfg(cfg)
    cfg['stages'] = [stage({'flagged': True}, rip_existing={'flagged': ['em']})]
    ripup.resolve(cfg, cfg['board_json'], log=lambda *a: None)
    assert ripup.settings(cfg) is None and ripup.settings(cfg, cfg['stages'][0])['flagged_nets'] == ['V']
    assert ripup.resolve({'rip_existing': True}, cfg['board_json']) == {}         # no checks asked: nothing runs



def test_a_flagged_net_that_may_not_be_ripped_is_not_routed_again(tmp_path):
    # V is flagged (crosstalk), but protect keeps its copper: routing it again would add a second route next to
    # the old one, so it leaves the flagged set
    cfg, b = build(tmp_path)
    cfg = em_cfg(cfg)
    cfg['rip_existing'] = {'flagged': 'em'}
    cfg['protect'] = ['^V$']
    logs = []
    found = ripup.resolve(cfg, cfg['board_json'], log=logs.append)
    assert found == {} and cfg['rip_existing']['flagged_nets'] == []
    assert any('kept as they are' in x for x in logs) and any('protected or locked net' in x for x in logs)
    # every board track of V locked in KiCad: the same
    cfg, b = build(tmp_path, locked=('V',))
    cfg = em_cfg(cfg)
    cfg['rip_existing'] = {'flagged': 'em'}
    assert ripup.resolve(cfg, cfg['board_json'], log=lambda *a: None) == {}
    # honor_locked false: KiCad's lock doesn't hold, V is routed again
    cfg, b = build(tmp_path, locked=('V',))
    cfg = em_cfg(cfg)
    cfg['rip_existing'] = {'flagged': 'em', 'honor_locked': False}
    assert list(ripup.resolve(cfg, cfg['board_json'], log=lambda *a: None)) == ['V']

# ---- the router fixes the board ---------------------------------------------------------------------------------
def test_default_keeps_the_board_tracks(tmp_path):
    cfg, b = build(tmp_path)
    ctx = Ctx(cfg, stage(['^V$']), [])
    assert len(board_tracks(ctx, 'V')) == 1                 # the stage net's own board track stays in the model
    ctx = Ctx(dict(cfg, rip_existing=True), stage(['^V$']), [])
    assert board_tracks(ctx, 'V') == [] and len(board_tracks(ctx, 'A')) == 1      # A is not a stage net


def test_a_stage_without_rip_existing_keeps_earlier_stages_rips(tmp_path):
    """stage one (rip_existing) ripped V's board track; stage two has rip_existing off: its model must not bring
    that track back"""
    cfg, b = build(tmp_path)
    one = dict(stage(['^V$'], rip_existing=True), name='one')
    two = dict(stage(['^A$'], rip_existing=False), name='two')
    cfg = dict(cfg, stages=[one, two])
    prev = [{'stage': 'one', 'nets': ['V'], 'segs': {}, 'vias': {}, 'stubs': []}]
    ctx = Ctx(cfg, two, prev)
    assert board_tracks(ctx, 'V') == []                     # gone, as stage one left it
    assert len(board_tracks(ctx, 'A')) == 1                 # two's own net: board copper fixed without rip_existing


def test_reroutes_a_track_out_of_a_keepout(tmp_path):
    """V's existing track runs through a keep-out region: with rip_existing the stage rips it and routes V around"""
    cfg, b = build(tmp_path)
    cfg['layout_rules'] = {'regions': [{'name': 'quiet', 'box': QUIET}], 'fence': False}
    cfg['rip_existing'] = {'nets': '^V$'}
    st = stage(['^V$'])
    ctx = Ctx(cfg, st, [])
    assert board_tracks(ctx, 'V') == [] and 'V' in ctx.r.net_forbid
    res = run_scenario(cfg, st, [], 'keep', 1)
    assert res['failed'] == [] and res['segs'].get('V')
    for L, x, y in points(res, 'V'):
        assert not in_box(x, y, QUIET), (x, y)
    ends = {tuple(round(v, 3) for v in p) for L, a, bb in res['segs']['V'] for p in (a, bb)}
    assert any(math.dist(e, PADS['V'][0]) < 0.3 for e in ends) and any(math.dist(e, PADS['V'][1]) < 0.3 for e in ends)
    # locked in KiCad: the track stays where it is, whatever rip_existing says
    cfg2, _ = build(tmp_path, locked=('V',))
    cfg2.update(layout_rules=cfg['layout_rules'], rip_existing=cfg['rip_existing'])
    assert len(board_tracks(Ctx(cfg2, st, []), 'V')) == 1
    # a locked net, likewise
    cfg3 = dict(cfg, rip_existing={'all': True, 'locked': '^V$'})
    assert len(board_tracks(Ctx(cfg3, st, []), 'V')) == 1


def test_reroutes_a_crosstalk_victim_the_em_check_flags(tmp_path):
    """V runs 0.5 mm from the fast A along the whole board, over its crosstalk budget. em-check flags V; a stage
    that routes the flagged nets rips V's existing track and routes it away from A (A stays: it is fixed)"""
    from pcbroute import emaware as EA, emodel
    from pcbroute.nets import is_power
    cfg, b = build(tmp_path)
    cfg = em_cfg(cfg)
    cfg['rip_existing'] = {'flagged': ['em']}
    st = stage({'flagged': True}, iters=60)
    ripup.resolve(cfg, cfg['board_json'], log=lambda *a: None)
    assert cfg['rip_existing']['flagged_nets'] == ['V']
    ctx = Ctx(cfg, st, [])
    assert ctx.nets == ['V'] and board_tracks(ctx, 'V') == [] and len(board_tracks(ctx, 'A')) == 1
    res = run_scenario(cfg, st, [], 'keep', 1)
    assert res['failed'] == [] and res['segs'].get('V')
    # the board after: A as it was, V as routed
    after = json.loads(json.dumps(b))
    after['shapes']['F.Cu'] = [s for s in after['shapes']['F.Cu'] if not (s['k'] == 'seg' and s['net'] == 'V')]
    for L, a, bb in res['segs']['V']:
        after['shapes'][L].append({'k': 'seg', 'a': list(a), 'b': list(bb), 'r': 0.075, 'net': 'V', 'ref': 'trk'})
    s = EA.settings(cfg)
    stack = emodel.default_stackup(LAYERS)
    before = EA.check_board(b, stack, s)['nets']['V']
    now = EA.check_board(after, stack, s)['nets']['V']
    worst = lambda v: max(v['xtalk_next'], abs(v['xtalk_fext']))
    assert before['xtalk_over'] and worst(before) > 0.005
    assert not now['xtalk_over'] and worst(now) < worst(before) / 2, (worst(before), worst(now))

# Pairs whose P and N swap sides between the ends (pairs.crosses), the _P_C / _N_C endings of a lane after its AC
# caps, and the diagnosis naming the crossover instead of the copper that boxes one net in
import os

import pytest

from pcbroute.pairs import crosses, find_pairs, mate
from tests.test_example import kicad_ok

HERE = os.path.dirname(os.path.abspath(__file__))
EX = os.path.join(HERE, '..', 'examples', 'fpga-adc', 'board.kicad_pcb')


def pad(x, y):
    return {'x': x, 'y': y}


def test_ac_coupled_lane_is_a_pair():
    nets = ['PCIE_PER0_P_C', 'PCIE_PER0_N_C', 'PCIE_PER0_P', 'PCIE_PER0_N', 'CLK']
    assert sorted(find_pairs(nets, 'auto')) == [('PCIE_PER0_P', 'PCIE_PER0_N'), ('PCIE_PER0_P_C', 'PCIE_PER0_N_C')]
    assert mate('PCIE_PER0_N_C') == ('PCIE_PER0_P_C', 'PCIE_PER0_N_C')
    assert mate('PCIE_PER0_P') == ('PCIE_PER0_P', 'PCIE_PER0_N')
    assert mate('CLK') is None


def test_p_and_n_swap_sides():
    # the issue's layout: at the BGA, N (x 4.2) left of P (x 5.0); at the caps 16 mm below, P (9.5) left of N (10.9)
    assert crosses([pad(5.0, 57.8), pad(9.5, 74.5)], [pad(4.2, 57.8), pad(10.9, 74.5)]) is True


def test_p_and_n_on_the_same_side_do_not_cross():
    assert crosses([pad(5.0, 57.8), pad(10.9, 74.5)], [pad(4.2, 57.8), pad(9.5, 74.5)]) is False


def test_not_two_ends():
    assert crosses([pad(0, 0), pad(10, 0), pad(20, 0)], [pad(0, 1), pad(10, 1)]) is None
    # P and N far apart at an end: not a pair's two ends
    assert crosses([pad(0, 0), pad(10, 0)], [pad(0, 8), pad(10, 8)]) is None


@pytest.mark.skipif(not kicad_ok(), reason='needs KiCad')
def test_the_example_lane_crosses():
    from pcbroute import boardedit
    b = boardedit._extract(EX)
    pads = {}
    for p in b['pads']:
        pads.setdefault(p['net'], []).append(p)
    P, N = mate('PCIE_PER0_P_C')
    assert crosses(pads[P], pads[N]) is True
    P, N = mate('PCIE_PER0_P')
    assert crosses(pads[P], pads[N]) is not True


def test_report_lists_pairs_routed_as_two_nets():
    from pcbroute.__main__ import pairs_md
    rep = {'stages': [{'stage': 'local', 'pairs_failed': [{'pair': ['/USB_DP', '/USB_DM'], 'why': 'no path for the pair'}]},
                      {'stage': 'finish_1', 'pairs_failed': [{'pair': ['/USB_DP', '/USB_DM'], 'why': 'P and N swap sides between the ends'}]},
                      {'stage': 'finish_2', 'pairs_failed': []}]}
    md = '\n'.join(pairs_md(rep))
    assert '## Differential pairs routed as two nets' in md and 'Warning' in md
    assert 'USB_DP / USB_DM: P and N swap sides between the ends (finish_1)' in md and 'crossover' in md
    assert pairs_md({'stages': [{'stage': 'local', 'pairs_failed': []}]}) == []


# ---- pair_crossover: P and N swap sides at a layer change ------------------------------------------------------

def _crossing(tmp_path, far_layer):
    """the pair of tests/test_pairs.py with P and N swapped at J1: P above N at U1, below it at J1"""
    import json
    from tests.test_pairs import setup
    cfg, st = setup(tmp_path, far_layer=far_layer)
    b = json.load(open(cfg['board_json']))
    for p in b['pads']:
        if p['ref'] == 'J1':
            p['net'] = {'D_P': 'D_N', 'D_N': 'D_P'}[p['net']]
    for L in b['shapes']:
        for s in b['shapes'][L]:
            if s.get('ref', '').startswith('J1.'):
                s['net'] = {'D_P': 'D_N', 'D_N': 'D_P'}[s['net']]
    json.dump(b, open(cfg['board_json'], 'w'))
    pads = {}
    for p in b['pads']:
        pads.setdefault(p['net'], []).append(p)
    assert crosses(pads['D_P'], pads['D_N']) is True
    return cfg, st


@pytest.mark.parametrize('far_layer', ['B.Cu', 'F.Cu'])
def test_crossing_pair_falls_back_without_the_option(tmp_path, far_layer):
    from pcbroute.stage import Ctx
    cfg, st = _crossing(tmp_path, far_layer)
    ctx = Ctx(cfg, st, [])
    assert ctx.pairs_done == [] and ctx.pairs_crossover == []
    assert ctx.pairs_failed == [{'pair': ['D_P', 'D_N'], 'why': 'P and N swap sides between the ends'}]


@pytest.mark.parametrize('far_layer', ['B.Cu', 'F.Cu'])
def test_crossing_pair_routes_with_a_via_crossover(tmp_path, far_layer):
    # B.Cu: the pair's own layer change takes the crossover, one via per net. F.Cu: both ends on top and no layer
    # change, so N dives under P on B.Cu (two N vias) while P crosses over on F.Cu
    import math
    from shapely.geometry import LineString
    from shapely.ops import unary_union
    from pcbroute.stage import run_scenario
    from pcbroute.check import violations
    from pcbroute.__main__ import context
    cfg, st = _crossing(tmp_path, far_layer)
    st = dict(st, pair_crossover=True, init=['keep'], seeds=[1], iters=30)
    res = run_scenario(cfg, st, [], 'keep', 1)
    assert res['pairs'] == [['D_P', 'D_N']] and res['pairs_crossover'] == [['D_P', 'D_N']], res['pairs_failed']
    assert res['failed'] == []
    # the crossover vias, at least hole to hole apart
    P = [s for s in res['stubs'] if s['net'] == 'D_P']; N = [s for s in res['stubs'] if s['net'] == 'D_N']
    vs = res['vias'].get('D_P', []) + res['vias'].get('D_N', [])
    assert [len(res['vias'].get(n, [])) for n in ('D_P', 'D_N')] == ([1, 1] if far_layer == 'B.Cu' else [0, 2])
    assert min(math.dist(a, b) for i, a in enumerate(vs) for b in vs[i + 1:]) >= 0.2 + 0.25 - 1e-6
    # coupled: P and N keep the clearance, and most of P runs at the pair's spacing (w + gap) from N
    for L in ('F.Cu', 'B.Cu'):
        gp = [LineString([s['a'], s['b']]) for s in P if s['layer'] == L]
        gn = [LineString([s['a'], s['b']]) for s in N if s['layer'] == L]
        if gp and gn:
                assert unary_union(gp).distance(unary_union(gn)) >= 0.12 + 0.12 - 1e-3
    side = [s for s in P if abs(LineString([s['a'], s['b']]).distance(unary_union([LineString([t['a'], t['b']]) for t in N if t['layer'] == s['layer']])) - 0.27) < 0.01]
    assert sum(math.dist(s['a'], s['b']) for s in side) > 3.0
    # the exact check finds no violation
    board, skip, R = context(dict(cfg, stages=[st]), [res])
    errs = violations(board, R, [res], skip, (0.35, 0.2), cfg['window'])
    assert not errs, errs[:3]
    # each net joins its two pads, P and N swapped on the way (the fan-in ends on a grid point near its track end)
    from pcbroute.stage import net_gap
    for n in ('D_P', 'D_N'):
        terms = [[(p['layers'][0], p['x'], p['y'])] for p in board['pads'] if p['net'] == n]
        assert len(terms) == 2
        assert net_gap(terms, res['segs'].get(n, []), res['vias'].get(n, []), [s for s in res['stubs'] if s['net'] == n], 0.05) is None, n



def test_a_crossover_that_does_not_fit_says_why_for_each_form(tmp_path, monkeypatch):
    # no via fits anywhere: the layer change and the dive both fail, and the reason names both (the last one alone
    # hid why the layer change did not work)
    from pcbroute.model import Model
    from pcbroute.stage import run_scenario
    monkeypatch.setattr(Model, 'via_ok', lambda self, x, y, net: False)
    cfg, st = _crossing(tmp_path, 'B.Cu')
    res = run_scenario(cfg, dict(st, pair_crossover=True, init=['keep'], seeds=[1], iters=5), [], 'keep', 1)
    why = [f['why'] for f in res['pairs_failed'] if f['pair'] == ['D_P', 'D_N']]
    assert why and why[0].startswith('P and N swap sides between the ends, no room for a via crossover (')
    assert 'at a layer change: ' in why[0] and 'N dive: ' in why[0], why[0]


def test_report_lists_pairs_with_a_crossover():
    from pcbroute.__main__ import pairs_md
    rep = {'stages': [{'stage': 'local', 'pairs_failed': [{'pair': ['/L_P', '/L_N'], 'why': 'P and N swap sides between the ends'}]},
                      {'stage': 'finish_1', 'pairs_failed': [], 'pairs_crossover': [['/L_P', '/L_N']]}]}
    md = '\n'.join(pairs_md(rep))
    assert '## Differential pairs with a via crossover' in md and '- L_P / L_N (finish_1)' in md
    assert 'routed as two nets' not in md          # routed together in the end
    rep['stages'][0]['pairs_failed'][0]['pair'] = ['/M_P', '/M_N']
    md = '\n'.join(pairs_md(rep))
    assert 'M_P / M_N: P and N swap sides between the ends (local)' in md and '`pair_crossover: true`' in md

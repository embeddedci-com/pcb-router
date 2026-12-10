# The board-change helpers (pcbroute/boardedit.py, edit_kicad.py): the geometry and the path rules without KiCad,
# then every command on the small real board of tests/realboard.py (needs KiCad).
import asyncio
import json
import os

import pytest

from pcbroute import boardedit as E, edit_kicad as K
from tests import realboard
from tests.test_example import kicad_ok


# --- without KiCad -----------------------------------------------------------------------------------------------

def test_geometry():
    assert K.dseg(0, 1, -1, 0, 1, 0) == pytest.approx(1)
    assert K.dseg(3, 0, -1, 0, 1, 0) == pytest.approx(2)
    assert K.drect(0, 0, -1, -1, 1, 1) == 0 and K.drect(4, 5, 0, 0, 1, 1) == pytest.approx(5)
    assert K.seg_hits_box(-1, 0.5, 2, 0.5, [0, 0, 1, 1]) and not K.seg_hits_box(-1, 2, 2, 2, [0, 0, 1, 1])
    assert K.seg_hits_box(-1, -1, 2, 2, [0, 0, 1, 1])
    assert len(list(K.grid([0, 0, 0.1, 0.05]))) == 6


def test_chain_ends_stops_at_a_branch_and_at_another_pad():
    # a - b - c from the pad, then c branches into d and e; f starts at another part's pad
    items = [('a', [(0, 0), (1, 0)]), ('b', [(1, 0), (2, 0)]), ('c', [(2, 0), (3, 0)]), ('d', [(3, 0), (3, 1)]),
             ('e', [(3, 0), (3, -1)]), ('f', [(5, 0), (6, 0)])]
    assert K.chain_ends(items, ['a'], lambda e: False) == {'a', 'b', 'c'}
    assert K.chain_ends(items, ['a'], lambda e: e == (2, 0)) == {'a', 'b'}


def test_paths_are_checked(tmp_path):
    b = tmp_path / 'b.kicad_pcb'; b.write_text('(kicad_pcb)')
    with pytest.raises(E.EditError, match='copy'):
        E.check_paths(str(b), str(b))
    with pytest.raises(E.EditError, match='.kicad_pcb'):
        E.check_paths(str(b), str(tmp_path / 'x.txt'))
    (tmp_path / '~c.kicad_pcb.lck').write_text('')
    with pytest.raises(E.EditError, match='open in KiCad'):
        E.check_paths(str(b), str(tmp_path / 'c.kicad_pcb'))
    with pytest.raises(E.EditError, match='not found'):
        E.check_paths(str(tmp_path / 'none.kicad_pcb'), str(tmp_path / 'd.kicad_pcb'))
    E.check_paths(str(b), str(tmp_path / 'sub' / 'd.kicad_pcb'))


def test_drc_items_filters_by_type_and_part():
    d = {'violations': [
        {'type': 'clearance', 'items': [{'description': 'Track [A] on F.Cu', 'uuid': 't1'}, {'description': 'Pad 1 [B] of U3 on F.Cu', 'uuid': 'p1'}]},
        {'type': 'shorting_items', 'items': [{'description': 'Via [A] on F.Cu - B.Cu', 'uuid': 'v1'}, {'description': 'Pad 2 [C] of C5', 'uuid': 'p2'}]},
        {'type': 'silk_over_copper', 'items': [{'description': 'Track [A] on F.Cu', 'uuid': 't2'}]}]}
    assert E.drc_items(d)[0] == {'t1', 'v1'}
    ids, why = E.drc_items(d, refs=['U3'])
    assert ids == {'t1'} and why == {'t1': 'clearance'}


def test_footprint_spec(tmp_path):
    lib = tmp_path / 'my.pretty'; lib.mkdir(); (lib / 'X.kicad_mod').write_text('(footprint "X")')
    assert E.footprint_lib(str(lib / 'X.kicad_mod')) == (str(lib), 'X')
    assert E.footprint_lib('%s:X' % lib) == (str(lib), 'X')
    with pytest.raises(E.EditError, match='Library:Name'):
        E.footprint_lib('X')
    with pytest.raises(E.EditError, match='not found'):
        E.footprint_lib('NoSuchLibrary_xyz:X')


# --- on a real board ---------------------------------------------------------------------------------------------

needs_kicad = pytest.mark.skipif(not kicad_ok(), reason='needs KiCad')


@pytest.fixture(scope='module')
def board(tmp_path_factory):
    out = tmp_path_factory.mktemp('edit')
    realboard.build(str(out))
    return str(out / 'board.kicad_pcb')


def _nets_at(b, box):
    r = E.near(b, box)
    return r


NO_VIA_AREA = """	(zone
		(net 0)
		(net_name "")
		(layers "F.Cu" "B.Cu")
		(name "NOVIA")
		(hatch edge 0.5)
		(connect_pads (clearance 0))
		(min_thickness 0.25)
		(keepout (tracks allowed) (vias not_allowed) (pads allowed) (copperpour allowed) (footprints allowed))
		(fill (thermal_gap 0.5) (thermal_bridge_width 0.5))
		(polygon (pts (xy 24 14) (xy 26 14) (xy 26 16) (xy 24 16)))
	)
"""


@needs_kicad
def test_a_no_via_area_keeps_the_whole_via_out(board, tmp_path):
    # the via's centre is outside the area, its copper is not: KiCad's DRC flags it (items_not_allowed)
    txt = open(board).read().rstrip()
    assert txt.endswith(')')
    nb = tmp_path / 'novia.kicad_pcb'
    nb.write_text(txt[:-1] + NO_VIA_AREA + ')\n')
    r = E.viaspot(str(nb), 'N4', [26.1, 15.0, 26.1, 15.0], via=[0.6, 0.3], pads_only=True)
    assert r['free'] == 0 and 'rule area NOVIA' in r['spots'][0]['nearest']
    r = E.viaspot(str(nb), 'N4', [26.5, 15.0, 26.5, 15.0], via=[0.6, 0.3], pads_only=True)
    assert r['free'] == 1
    with pytest.raises(E.EditError, match='rule area NOVIA'):
        E.add_via(str(nb), str(tmp_path / 'out.kicad_pcb'), 'N4', [26.1, 15.0], via=[0.6, 0.3])


@needs_kicad
def test_viaspot_counts_tracks_unless_pads_only(board):
    # the F.Cu SIG track runs along y = 5 from x 17 to 23.2: no N4 via on it, but one once it is ripped
    r = E.viaspot(board, 'N4', [19.9, 4.9, 20.1, 5.1], top=100)
    s = {(p['x'], p['y']): p for p in r['spots']}
    assert s[(20.0, 5.0)]['margin'] < 0 and 'SIG F.Cu' in s[(20.0, 5.0)]['nearest']
    r = E.viaspot(board, 'N4', [19.9, 4.9, 20.1, 5.1], pads_only=True)
    assert all(p['margin'] >= 0 for p in r['spots']) and r['free'] == r['checked']
    # the board edge, and a pad of another net
    r = E.viaspot(board, 'N4', [0.1, 0.1, 0.2, 0.2])
    assert r['free'] == 0 and r['spots'][0]['nearest'] == 'board edge'
    r = E.viaspot(board, 'N4', [7.95, 8.05, 8.05, 8.15], pads_only=True)          # on U1.1 (SIG)
    assert r['free'] == 0 and 'U1.1' in r['spots'][0]['nearest']
    with pytest.raises(E.EditError, match='100 mm2'):
        E.viaspot(board, 'N4', [0, 0, 20, 20])


@needs_kicad
def test_near_lists_what_is_there(board):
    r = E.near(board, [7, 7, 9, 9])
    assert {t['net'] for t in r['tracks']} == {'SIG'} and all(t['uuid'] for t in r['tracks'])
    assert [p['pad'] for p in r['pads']] == ['U1.1'] and len(r['vias']) == 1
    assert {z['name'] for z in r['zones']} == {'GND plane', '+3V3 plane'}


@needs_kicad
def test_a_clashing_track_is_ripped_by_rip_drc(board, tmp_path):
    a, b = str(tmp_path / 'a.kicad_pcb'), str(tmp_path / 'b.kicad_pcb')
    # from U1.4 (N4) straight onto C1.1 (+3V3): a short
    r = E.add_track(board, a, 'N4', 'F.Cu', [[8, realboard.U1[1] + 1.5 * 1.27], [9.2, 15.0]])
    assert r['warnings'] == []
    r = E.rip_drc(a, b)
    assert [(g['net'], g['violation']) for g in r['ripped']] == [('N4', 'shorting_items')]
    log = [json.loads(l) for l in open(tmp_path / E.CHANGES)]
    assert [x['command'] for x in log] == ['add-track', 'rip-drc']


@needs_kicad
def test_a_track_saved_onto_another_net_is_reported(board, tmp_path):
    r = E.add_track(board, str(tmp_path / 'a.kicad_pcb'), 'N4', 'F.Cu', [[18, 3], [18, 7]])     # across the SIG track only
    assert any('saved copper meant for N4 as SIG' in w for w in r['warnings'])


@needs_kicad
def test_add_via_refuses_pads_and_rips_only_when_asked(board, tmp_path):
    o = str(tmp_path / 'v.kicad_pcb')
    with pytest.raises(E.EditError, match='pad U1.1'):
        E.add_via(board, o, 'N4', [8.0, 8.1])
    with pytest.raises(E.EditError, match='pass rip'):
        E.add_via(board, o, 'N4', [20.0, 5.0])
    r = E.add_via(board, o, 'N4', [20.0, 5.0], rip=True)
    assert [(g['kind'], g['net']) for g in r['ripped']] == [('track', 'SIG')]
    # a lone via in the planes: saved with the zones refilled, the planes clear it and it keeps its net (saved
    # over the old fill, KiCad gave it a plane's net; the read-back would warn)
    assert r['warnings'] == []
    assert [v['net'] for v in E.near(o, [19.9, 4.9, 20.1, 5.1])['vias']] == ['N4']
    # with a stub to its pad (U1.4) it keeps its net
    y4 = realboard.U1[1] + 1.5 * 1.27
    r = E.add_via(board, o, 'N4', [6.3, y4], layer='F.Cu', to=[8.0, y4])
    assert r['warnings'] == []
    assert [v['net'] for v in E.near(o, [6.2, y4 - 0.1, 6.4, y4 + 0.1])['vias']] == ['N4']


@needs_kicad
def test_swap_pin_exchange(board, tmp_path):
    o = str(tmp_path / 'p.kicad_pcb')
    with pytest.raises(E.EditError, match='exchange'):
        E.swap_pin(board, o, 'U1', 'N4', '5')
    r = E.swap_pin(board, o, 'U1', 'N4', '5', exchange=True)
    assert [(m['net'], m['from'], m['to']) for m in r['moved']] == [('N4', '4', '5'), ('N5', '5', '4')]
    pads = {p['pad']: p['net'] for p in E.near(o, [5, 5, 15, 15])['pads']}
    assert pads['U1.5'] == 'N4' and pads['U1.4'] == 'N5' and 'gateware' in r['follow_up']


@needs_kicad
def test_move_part_flips_and_rips_its_copper(board, tmp_path):
    o = str(tmp_path / 'm.kicad_pcb')
    r = E.move_part(board, o, 'C2', side='B', by=[0.02, 0])
    assert r['side'] == 'B' and r['at'] == [21.02, 14.0]
    assert [(g['net'], g['layer']) for g in r['ripped']] == [('GND', 'F.Cu')]     # C2.2 - C3.1 track
    with pytest.raises(E.EditError, match='say where'):
        E.move_part(board, o, 'C2')


@needs_kicad
def test_swap_footprint_keeps_the_pad_nets(board, tmp_path):
    try:
        E.footprint_lib('Capacitor_SMD:C_0402_1005Metric')
    except E.EditError:
        pytest.skip("KiCad's footprint library is not installed")
    o = str(tmp_path / 's.kicad_pcb')
    r = E.swap_footprint(board, o, 'C1', 'Capacitor_SMD:C_0402_1005Metric', value='100n 0402')
    assert r['footprint'].endswith('C_0402_1005Metric') and r['value'] == '100n 0402'
    assert {p['pad']: p['net'] for p in r['pads']} == {'1': '+3V3', '2': 'GND'}
    assert r['warnings'] == []


@needs_kicad
def test_mcp_tools(board, tmp_path):
    from pcbroute import mcp_server as M
    res = asyncio.run(M.mcp.call_tool('viaspot', {'board': board, 'net': 'N4', 'box': [19.9, 4.9, 20.1, 5.1], 'pads_only': True}))
    content = res[0] if isinstance(res, tuple) else res
    assert json.loads(content[0].text)['free'] > 0
    M.ROOTS[:] = [str(tmp_path)]
    try:
        from mcp.server.fastmcp.exceptions import ToolError
        with pytest.raises(ToolError, match='outside the folders'):
            asyncio.run(M.mcp.call_tool('rip_drc', {'board': board, 'out': str(tmp_path / 'x.kicad_pcb')}))
    finally:
        M.ROOTS[:] = []


@needs_kicad
def test_cli(board, tmp_path):
    import subprocess, sys
    r = subprocess.run([sys.executable, '-m', 'pcbroute', 'near', board, '7', '7', '9', '9'], capture_output=True, text=True)
    assert r.returncode == 0 and 'U1.1' in r.stdout and 'GND plane' in r.stdout
    r = subprocess.run([sys.executable, '-m', 'pcbroute', 'add-via', board, board, 'N4', '6,6'], capture_output=True, text=True)
    assert r.returncode == 1 and 'copy' in r.stderr

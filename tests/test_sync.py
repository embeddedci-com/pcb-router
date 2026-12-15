# pcb-router sync: carrying a routed copy into the KiCad project (pcbroute/sync.py, schematic.py, sexpr.py).
# The KiCad tests use tests/schproject.py: a small project with a schematic and a board in step.
import json
import os
import shutil
import subprocess

import pytest

from pcbroute import sexpr, sync as S
from pcbroute.schematic import Sheet, carry_pins, set_fields
from tests import schproject as P
from tests.test_example import kicad_ok

needs_kicad = pytest.mark.skipif(not kicad_ok(), reason='needs KiCad')


# --- without KiCad ------------------------------------------------------------------------------------------------

def test_sexpr_splice_keeps_the_rest():
    t = '(a (b "x y") (c 1 2)\n  (d (e "q\\"r")))\n'
    n = sexpr.parse(t)
    assert n.tag == 'a' and n.one('b')[1] == 'x y' and n.one('d').one('e')[1] == 'q"r'
    c = n.one('c')
    out = sexpr.splice(t, [(c.a, c.b, '(c 3 4)')])
    assert out == t.replace('(c 1 2)', '(c 3 4)')


def test_names():
    assert S.escape('unconnected-(U1/A-P3-Pad3)') == 'unconnected-(U1{slash}A-P3-Pad3)'
    assert S.escape('/bus/SIG') == '/bus/SIG'
    assert S.unescape(S.escape('unconnected-(a/b)')) == 'unconnected-(a/b)'
    assert S.free('') and S.free('unconnected-(U1-P3-Pad3)') and not S.free('/SIG')


def test_pin_moves():
    nl = {('U1', '1'): '/A', ('U1', '2'): '/B', ('U1', '3'): 'unconnected-(U1-P3-Pad3)', ('U1', '4'): '/C'}
    fps = [{'ref': 'U1', 'pads': {'1': '/B', '2': '/A', '3': '/C', '4': 'unconnected-(U1-P4-Pad4)'}}]
    assert S.pin_moves(fps, nl) == {('U1', '1'): ('/A', '/B'), ('U1', '2'): ('/B', '/A'), ('U1', '3'): (None, '/C'),
                                    ('U1', '4'): ('/C', None)}


def test_netclass_diff():
    mine = {'classes': [{'name': 'Default', 'clearance': 0.15}, {'name': 'Power', 'track_width': 0.4}],
            'netclass_patterns': [{'netclass': 'Power', 'pattern': 'VCC'}]}
    routed = {'classes': [{'name': 'Default', 'clearance': 0.15}, {'name': 'Power', 'track_width': 0.5}, {'name': 'Fast'}],
              'netclass_patterns': [{'netclass': 'Power', 'pattern': 'VCC'}, {'netclass': 'Fast', 'pattern': '/SIG_*'}]}
    d = S.netclass_diff(mine, routed, ['VCC', '/SIG_A', 'GND'])
    assert d['values'] == [{'class': 'Power', 'field': 'track_width', 'project': 0.4, 'routed': 0.5}]
    assert d['only_routed'] == ['Fast'] and d['only_project'] == []
    assert d['moved'] == [{'net': '/SIG_A', 'project': 'Default', 'routed': 'Fast'}]


def test_new_problems_ignore_noise():
    b = {'drc': {'clearance': 1, 'silk_overlap': 1}, 'unconnected': 2, 'erc': {}, 'parity': {}, 'stored': {}}
    a = {'drc': {'clearance': 1, 'silk_overlap': 3}, 'unconnected': 2, 'erc': {'pin_not_connected': 1}, 'parity': {}, 'stored': {}}
    new = S.new_problems(b, a)
    assert ('drc', 'silk_overlap', 1, 3) in new and ('erc', 'pin_not_connected', 0, 1) in new
    assert S.failing(new) == [('erc', 'pin_not_connected', 0, 1)]


def _sheets(d):
    P.schematic(d)
    return {f: Sheet(f, open(os.path.join(d, f)).read()) for f in ('board.kicad_sch', 'io.kicad_sch')}


def test_carry_pins_moves_labels(tmp_path):
    sh = _sheets(str(tmp_path))
    moves = {('U1', '1'): ('/SIG_A', '/SIG_B'), ('U1', '2'): ('/SIG_B', '/SIG_A'), ('U1', '3'): ('/SIG_C', None),
             ('U1', '7'): (None, '/SIG_C')}
    texts, carried, failed = carry_pins(sh, moves)
    assert failed == [] and len(carried) == 4 and set(texts) == {'board.kicad_sch'}
    new = Sheet('board.kicad_sch', texts['board.kicad_sch'])
    pins = new.pins(new.instances('U1')[0])
    at = {name: p for _, name, p, _ in new.labels}
    ends = {frozenset((a, b)) for a, b, _ in new.wires}

    def reaches(name, pin):     # the label sits on the pin, or a stub joins the two
        p = pins[pin][0]
        return at[name] == p or frozenset((at[name], p)) in ends
    assert reaches('SIG_B', '1') and reaches('SIG_A', '2') and reaches('SIG_C', '7')
    ncs = {p for p, _ in new.ncs}
    assert pins['3'][0] in ncs and pins['7'][0] not in ncs


def test_carry_pins_refuses_a_net_with_no_source(tmp_path):
    sh = _sheets(str(tmp_path))
    # SIG_B is asked onto pin 1, but nothing frees it: not a permutation of the sheet's labels
    texts, carried, failed = carry_pins(sh, {('U1', '1'): ('/SIG_A', '/SIG_B')})
    assert carried == [] and failed and texts == {}


def test_set_fields(tmp_path):
    sh = _sheets(str(tmp_path))
    texts, changes = set_fields(sh, {'C1': {'Value': '1u', 'LCSC': 'C15849', 'MPN': 'X5R-1u'}})
    got = {(c['field'], c['old'], c['new']) for c in changes}
    assert got == {('Value', '100n', '1u'), ('LCSC', 'C14663', 'C15849'), ('MPN', None, 'X5R-1u')}
    t = texts['board.kicad_sch']
    assert '"C15849"' in t and '"X5R-1u"' in t and '"C14663"' not in t
    sexpr.parse(t)


# --- with KiCad ---------------------------------------------------------------------------------------------------

MAKE = r'''
import pcbnew, sys, json
b = pcbnew.LoadBoard(sys.argv[1])
spec = json.loads(sys.argv[2])
def setnet(ref, pad, name):
    n = b.FindNet(name)
    if n is None:
        n = pcbnew.NETINFO_ITEM(b, name); b.Add(n)
    for p in b.FindFootprintByReference(ref).Pads():
        if p.GetNumber() == pad: p.SetNet(n)
for ref, pad, name in spec.get('pads', []):
    setnet(ref, pad, name)
for ref, part in spec.get('parts', {}).items():
    f = b.FindFootprintByReference(ref)
    f.SetFPID(pcbnew.LIB_ID(*part['fpid'].split(':')))
    f.SetValue(part['value'])
    for k, v in part.get('fields', {}).items():
        f.SetField(k, v)
pcbnew.SaveBoard(sys.argv[1], b)
'''


@pytest.fixture(scope='module')
def base(tmp_path_factory):
    d = str(tmp_path_factory.mktemp('syncproj'))
    P.build(os.path.join(d, 'proj'))
    return d


def _routed(base, tmp, spec, pro_edit=None):
    """the project in tmp/proj, and a routed copy of its board in tmp/out changed as spec says"""
    from pcbroute import kicad
    proj = os.path.join(tmp, 'proj')
    shutil.copytree(os.path.join(base, 'proj'), proj)
    out = os.path.join(tmp, 'out'); os.makedirs(out)
    r = os.path.join(out, 'routed.kicad_pcb')
    shutil.copy(os.path.join(proj, 'board.kicad_pcb'), r)
    pro = json.load(open(os.path.join(proj, 'board.kicad_pro')))
    if pro_edit:
        pro_edit(pro)
    json.dump(pro, open(os.path.join(out, 'routed.kicad_pro'), 'w'), indent=2)
    mk = os.path.join(tmp, 'mk.py'); open(mk, 'w').write(MAKE)
    p = subprocess.run([kicad.require_python(None), mk, r, json.dumps(spec)], capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    return proj, r


SWAPS = {'pads': [['U1', '1', '/SIG_B'], ['U1', '2', '/SIG_A'], ['U1', '7', '/SIG_C'], ['U1', '3', 'unconnected-(U1-P3-Pad3)'],
                  ['U2', '1', '/IO_B'], ['U2', '2', '/IO_A']]}


@needs_kicad
def test_pin_swaps_round_trip(base, tmp_path):
    proj, routed = _routed(base, str(tmp_path), SWAPS)
    xdc = os.path.join(proj, 'pins.xdc')
    open(xdc, 'w').write('set_property PACKAGE_PIN 1 [get_ports SIG_A]\nset_property PACKAGE_PIN 2 [get_ports SIG_B]\n'
                         'set_property -dict { PACKAGE_PIN 3 IOSTANDARD LVCMOS33 } [get_ports SIG_C]\n')
    before = open(os.path.join(proj, 'board.kicad_sch')).read()
    r = S.sync(routed, proj, xdc=xdc)
    assert r['ok'], r.get('failures')
    assert r['after']['parity'] == {} and r['baseline']['parity'] == {}
    nl = S.netlist(os.path.join(proj, 'board.kicad_sch'))
    assert nl[('U1', '1')] == '/SIG_B' and nl[('U1', '2')] == '/SIG_A' and nl[('U1', '7')] == '/SIG_C'
    assert nl[('U1', '3')].startswith('unconnected-') and nl[('U2', '1')] == '/IO_B' and nl[('U2', '2')] == '/IO_A'
    assert {(c['ref'], c['pin']) for c in r['pins']['carried']} == {('U1', '1'), ('U1', '2'), ('U1', '3'), ('U1', '7'),
                                                                     ('U2', '1'), ('U2', '2')}
    x = open(xdc).read()
    assert 'PACKAGE_PIN 2 [get_ports SIG_A]' in x and 'PACKAGE_PIN 1 [get_ports SIG_B]' in x and 'PACKAGE_PIN 7 IOSTANDARD' in x
    # the backup holds the files as they were, and the report is next to the routed board
    bk = r['backup']
    assert open(os.path.join(bk, 'board.kicad_sch')).read() == before
    assert os.path.exists(os.path.join(os.path.dirname(routed), 'sync-report.md'))
    assert 'FPGA' in ' '.join(r['todo'])


@needs_kicad
def test_part_swap_from_an_unknown_library(base, tmp_path):
    spec = {'parts': {'C1': {'fpid': 'vendor_parts:C_0402_1005Metric', 'value': '100n 0402', 'fields': {'LCSC': 'C1525'}}}}
    proj, routed = _routed(base, str(tmp_path), spec)
    r = S.sync(routed, proj)
    assert r['ok'], r.get('failures')
    got = {(c['field'], c['new']) for c in r['parts']['fields'] if c['ref'] == 'C1'}
    assert got == {('Footprint', 'board:C_0402_1005Metric'), ('Value', '100n 0402'), ('LCSC', 'C1525')}
    assert os.path.exists(os.path.join(proj, 'board.pretty', 'C_0402_1005Metric.kicad_mod'))
    assert 'board.pretty' in open(os.path.join(proj, 'fp-lib-table')).read()
    assert '(footprint "board:C_0402_1005Metric"' in open(os.path.join(proj, 'board.kicad_pcb')).read()
    assert r['after']['parity'] == {}
    assert any('BOM' in t for t in r['todo'])


@needs_kicad
def test_conflicting_net_classes_keep_the_project(base, tmp_path):
    def edit(pro):
        ns = pro['net_settings']
        ns['classes'][1]['track_width'] = 0.5
        ns['classes'].append(dict(ns['classes'][0], name='Fast'))
        ns['netclass_patterns'].append({'netclass': 'Fast', 'pattern': '/SIG_A'})
    proj, routed = _routed(base, str(tmp_path), {}, edit)
    r = S.sync(routed, proj, validate=False)
    nc = r['netclasses']
    assert nc['moved'] == [{'net': '/SIG_A', 'project': 'Default', 'routed': 'Fast'}]
    assert nc['values'] == [{'class': 'Power', 'field': 'track_width', 'project': 0.4, 'routed': 0.5}]
    ns = json.load(open(os.path.join(proj, 'board.kicad_pro')))['net_settings']
    assert [c['track_width'] for c in ns['classes'] if c['name'] == 'Power'] == [0.4]
    assert 'Fast' in {c['name'] for c in ns['classes']}
    assert ns['netclass_patterns'] == [{'netclass': 'Power', 'pattern': 'VCC'}]
    assert 'conflict' in open(r['report']).read()


@needs_kicad
def test_refuses_an_open_project_and_dry_run_writes_nothing(base, tmp_path):
    proj, routed = _routed(base, str(tmp_path), SWAPS)
    lock = os.path.join(proj, '~board.kicad_sch.lck')
    open(lock, 'w').write('{}')
    with pytest.raises(S.EditError, match='open'):
        S.sync(routed, proj, validate=False)
    os.remove(lock)
    snap = {f: open(os.path.join(proj, f), 'rb').read() for f in os.listdir(proj)}
    r = S.sync(routed, proj, dry_run=True, validate=False)
    assert len(r['pins']['carried']) == 6
    assert {f: open(os.path.join(proj, f), 'rb').read() for f in os.listdir(proj)} == snap


@needs_kicad
def test_missing_final_erc_fails_sync_and_reports_diagnostic(base, tmp_path, monkeypatch):
    proj, routed = _routed(base, str(tmp_path), {})
    clean = dict(drc={}, stored={}, unconnected=0, stored_unconnected=0, parity={}, erc={})
    reports = iter([clean, dict(clean, erc=None, erc_error='no ERC output from KiCad')])
    monkeypatch.setattr(S, 'checks', lambda *args: next(reports))
    result = S.sync(routed, proj)
    assert not result['ok'] and result['failures'] == [('erc', 'final check unavailable', 0, 1)]
    assert 'no ERC output from KiCad' in open(result['report']).read()

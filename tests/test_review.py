"""Failure handling, board isolation and scenario reuse across routing stages."""
import json
import os
from pathlib import Path
from subprocess import CompletedProcess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from pcbroute import __main__ as main, boardedit, drc, hotspot, nets, quality, stage, sync
from tests.test_miniboard import build, signal_stage


def test_requested_strict_drc_requires_report(monkeypatch, tmp_path):
    normal = {'unconnected': [], 'violations': {}, 'items': []}
    calls = []
    def run(board, pro, cli, force=None):
        calls.append(force)
        if force:
            monkeypatch.setattr(drc, 'LAST_ERROR', 'refill failed')
            return None
        return normal

    monkeypatch.setattr(drc, 'drc', run)
    monkeypatch.setattr(boardedit.kicad, 'require_cli', lambda cfg: 'cli')
    board = tmp_path / 'a.kicad_pcb'
    board.with_suffix('.kicad_pro').write_text('{}')
    result = boardedit.drc_gate(str(board))
    assert not result['passed'] and 'refill failed' in result['failures'][0]
    assert 'strict' not in result and calls == [None, drc.STRICT]
    assert boardedit.drc_gate(str(board), {'drc_gate': {'strict': False}})['passed']
    assert calls == [None, drc.STRICT, None]
    assert not quality.gate(normal, {'drc_gate': {'strict': True}}, strict=None)['passed']


@pytest.mark.parametrize('code,report', [(1, '{"violations": [], "unconnected_items": []}'), (0, '{'), (0, '{}')])
def test_bad_drc_output_is_unavailable(tmp_path, monkeypatch, code, report):
    def run(args, **kw):
        Path(args[args.index('-o') + 1]).write_text(report)
        return CompletedProcess(args, code, '', 'check failed')
    monkeypatch.setattr(drc.subprocess, 'run', run)
    monkeypatch.setattr(drc, 'LAST_ERROR', '')
    board = tmp_path / 'a.kicad_pcb'
    board.touch()
    assert drc.drc(str(board), None) is None
    assert 'check failed' in drc.LAST_ERROR


def test_layer_restrictions_include_hotspot_retries(tmp_path):
    cfg, _ = build(tmp_path)
    cfg['net_layers'] = {'^S0$': ['F.Cu']}
    st = signal_stage(['F.Cu', 'B.Cu'])
    st['net_layers'] = {'^S': ['B.Cu', 'F.Cu'], '^S1$': ['B.Cu']}
    r = stage.Ctx(cfg, st, []).r
    assert r.netlay['S0'] == {'F.Cu'} and r.netlay['S1'] == {'B.Cu'}
    with pytest.raises(ValueError, match='S0'):
        r.set_net('S0', layers=[])
    rec = dict(net='S0', kind='blocked', layers=['B.Cu'], blockers=[])
    retry = hotspot.plan(cfg, st, [], {'nets': ['S0']}, {'nets': [rec], 'hotspots': []})[0]
    with pytest.raises(ValueError, match='net_layers.*S0'):
        stage.Ctx(cfg, retry, [])


@pytest.mark.parametrize('code,data', [(1, None), (0, None), (0, '{'), (0, '{}'), (1, 'valid'), (0, 'valid')])
def test_extract_publishes_only_fresh_valid_data(tmp_path, monkeypatch, code, data):
    board = tmp_path / 'board.kicad_pcb'
    board.touch()
    cache = tmp_path / 'board.json'
    old = '{"version":7,"layers":["old"]}'
    cache.write_text(old)
    cfg = dict(board=str(board), board_json=str(cache), drc=False)
    fresh = dict(version=8, layers=['F.Cu'], shapes={'F.Cu': []}, pads=[])
    def extract(args, **kw):
        out = Path(args[-1])
        assert out != cache and not out.exists()
        if data is not None:
            out.write_text(json.dumps(fresh) if data == 'valid' else data)
        return CompletedProcess(args, code, '', 'failed extraction')

    monkeypatch.setattr(main, 'kpy', lambda cfg: 'python')
    monkeypatch.setattr(main.subprocess, 'run', extract)
    if code == 0 and data == 'valid':
        assert main.extract(cfg) == json.loads(cache.read_text()) == dict(fresh, source=str(board))
    else:
        with pytest.raises(SystemExit, match='extract failed'):
            main.extract(cfg)
        assert cache.read_text() == old
    assert set(tmp_path.iterdir()) == {board, cache}


@pytest.mark.parametrize('link', [os.link, os.symlink])
def test_copy_edit_rejects_alias(tmp_path, link):
    board, alias, copy = [str(tmp_path / (x + '.kicad_pcb')) for x in ('board', 'alias', 'copy')]
    Path(board).touch()
    try:
        link(board, alias)
    except OSError as e:
        pytest.skip(str(e))
    with pytest.raises(boardedit.EditError, match='copy'):
        boardedit.check_paths(board, alias)
    boardedit.check_paths(board, copy)
    Path(copy).touch()
    boardedit.check_paths(board, copy)


@pytest.mark.parametrize('patterns', [None, []])
def test_boards_do_not_share_classification(patterns):
    a = dict(layers=['F.Cu', 'In1.Cu', 'B.Cu'], pads=[], zones=[dict(net='CORE', layers=['In1.Cu'])])
    b = dict(a, zones=[])
    try:
        for current in (b, a, b, a):
            if current is a:
                nets.configure(['^CUSTOM$'], a, ['^GND$'])
                assert nets.is_power('CORE') and nets.is_power('CUSTOM') and not nets.is_power('GND')
            else:
                nets.configure(patterns, b)
                assert not nets.is_power('CORE') and not nets.is_power('CUSTOM') and nets.is_power('GND')
    finally:
        nets.configure(None, b)


@pytest.mark.parametrize('missing', ['baseline', 'final'])
def test_missing_erc_is_a_failure(missing):
    a, b = {'erc': {}}, {'erc': {}}
    (a if missing == 'baseline' else b)['erc'] = None
    assert sync.failing(sync.new_problems(a, b)) == [('erc', missing + ' check unavailable', 0, 1)]


def test_sync_stops_before_writes_without_baseline_erc(monkeypatch, tmp_path):
    def run(args, **kw):
        if args[1] == 'pcb':
            Path(args[args.index('-o') + 1]).write_text('{"violations":[],"unconnected_items":[]}')
            return CompletedProcess(args, 0, '', '')
        return CompletedProcess(args, 1, '', 'schematic unreadable')
    monkeypatch.setattr(sync.kicad, 'require_cli', lambda cfg: 'cli')
    monkeypatch.setattr(sync.subprocess, 'run', run)
    for name in ('a.kicad_pcb', 'a.kicad_sch', 'a.kicad_pro', 'routed.kicad_pcb'):
        (tmp_path / name).touch()
    with pytest.raises(boardedit.EditError, match='baseline ERC.*schematic unreadable'):
        sync.sync(str(tmp_path / 'routed.kicad_pcb'), str(tmp_path))
    assert (tmp_path / 'a.kicad_pcb').read_bytes() == b''


def test_repair_stops_when_no_first_net_fits():
    r = Mock(paths={}, netvia={})
    r.route_net.return_value = None
    r.total_len.return_value = 0
    ctx = SimpleNamespace(r=r, nets=['A', 'B', 'C'], terms=lambda n: [])
    stage.repair(ctx, {'repair_tries': 20}, lambda msg: None)
    assert r.route_net.call_count == 3


def test_worker_pool_lifetime(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    pools = []
    def pool(max_workers, mp_context):
        pools.append(ThreadPoolExecutor(max_workers))
        return pools[-1]
    def scenario(cfg, st, results, init, seed, logp):
        return dict(init=init, seed=seed, failed=[], conflicts=0, nvias=0, length=0)
    def run(cfg, args):
        for name in ('one', 'two'):
            main.run_scenarios(cfg, dict(name=name), [], args.jobs, [('keep', 1)])
        raise SystemExit(3)
    monkeypatch.setattr(main, 'ProcessPoolExecutor', pool)
    monkeypatch.setattr(main, 'run_scenario', scenario)
    monkeypatch.setattr(main, '_run', run)
    with pytest.raises(SystemExit):
        main.run({'out': str(tmp_path)}, SimpleNamespace(jobs=2))
    assert len(pools) == 1 and main._WORKERS.get() is None
    with pytest.raises(RuntimeError):
        pools[0].submit(lambda: None)


def test_plain_trials_share_only_unchanged_geometry(tmp_path, monkeypatch):
    boards = [tmp_path / name for name in ('a.kicad_pcb', 'b.kicad_pcb')]
    for board in boards:
        board.touch()
        os.utime(board, (1, 1))
    cfg = dict(out=str(tmp_path), layers=['F.Cu'])
    extracted = []

    def extract(args, **kw):
        extracted.append(args[-2])
        Path(args[-1]).write_text(json.dumps(dict(version=8, layers=['F.Cu'], shapes={'F.Cu': []}, pads=[])))
        return CompletedProcess(args, 0, '', '')

    monkeypatch.setattr(main, 'kpy', lambda cfg: 'python')
    monkeypatch.setattr(main.subprocess, 'run', extract)
    for k, board in enumerate([boards[0], boards[0], boards[1]]):
        pair = dict(net='N', items=[dict(k='pad', x=k, y=0), dict(k='pad', x=10, y=0)])
        d = dict(raw_unconnected=[pair], violations={}, unconnected_nets=['N'])
        c, _, _ = main.trial_setup(cfg, str(board), d, 'N', str(k), pair=pair)
        result = json.loads(Path(c['board_json']).read_text())
        assert result['source'] == str(board) and result['unconnected'] == [pair]
    assert extracted == list(map(str, boards))


def test_repair_tries_distinct_orders_and_keeps_fixed_usage():
    # A fits but blocks B. Trying B first fits both. The fixed net never needs a new stamp.
    class Routes:
        def __init__(self):
            self.paths = {'fixed': [1]}
            self.netvia = {}
            self.tried = []

        def rip(self, n):
            assert n != 'fixed'
            self.paths.pop(n, None)

        def route_net(self, n, terms, pres):
            self.tried.append(n)
            if n == 'B' and 'A' in self.paths:
                return None
            return [2]

        def add_usage(self, n, path, sign):
            assert n != 'fixed'

        def conflicts(self, n):
            return 0

        def total_len(self):
            return len(self.paths)

        def restore(self, paths):
            self.paths = dict(paths)

    r = Routes()
    ctx = SimpleNamespace(r=r, nets=['fixed', 'A', 'B'], terms=lambda n: [])
    stage.repair(ctx, {'repair_tries': 20}, lambda msg: None)
    assert r.tried == ['A', 'B', 'B', 'A']
    assert set(r.paths) == {'A', 'B', 'fixed'}


def test_strict_failure_markdown_does_not_claim_ignored_checks_ran():
    clean = dict(unconnected=0, unconnected_real=0, unconnected_nets=[], violations={}, ours={}, pre={})
    gate = quality.gate(clean, ignored=['track_dangling'], strict_error='tool stopped')
    report = dict(board='in', final='out', unconnected_before=0, stages=[], gate=gate,
                  rounds=[dict(board='out', drc=clean, dangling=[])])
    text = main.report_md(report)
    assert 'tool stopped' in text and 'ran them anyway' not in text


def test_fanout_limit_inherited_by_finish():
    cfg = {'layers': ['F.Cu', 'B.Cu'], 'planes': {'max_pads_per_via': 1, 'max_pads_per_via_gnd': 3}}
    fo = main.finish_stage(cfg)['fanout']
    assert fo['max_pads_per_via'] == 1 and fo['max_pads_per_via_gnd'] == 3
    cfg['finish'] = {'fanout': {'nets': ['^GND$'], 'max_pads_per_via_gnd': 2}}
    fo = main.finish_stage(cfg)['fanout']
    assert fo == {'nets': ['^GND$'], 'max_pads_per_via': 1, 'max_pads_per_via_gnd': 2}

# The MCP server (`pcb-router mcp`): its tools over the files a run writes, and a run's lifecycle. Needs the
# mcp package (pip install -e '.[dev]'); the tools that call KiCad are covered by the e2e test.
import asyncio
import json
import os
import time

import pytest

pytest.importorskip('mcp')
from mcp.server.fastmcp.exceptions import ToolError  # noqa: E402

from pcbroute import mcp_server as M  # noqa: E402

PNG = (b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89'
       b'\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82')


def _call(tool, **args):
    return asyncio.run(M.mcp.call_tool(tool, args))


def _json(res):
    content = res[0] if isinstance(res, tuple) else res
    return json.loads(content[0].text)


@pytest.fixture
def finished(tmp_path):
    """a config and the output folder of a finished run (as `pcb-router run` leaves it)"""
    (tmp_path / 'board.kicad_pcb').write_text('(kicad_pcb)')
    cfg = tmp_path / 'route.json'
    cfg.write_text(json.dumps({'board': 'board.kicad_pcb', 'out': 'out'}))
    out = tmp_path / 'out'
    (out / 'diagnosis').mkdir(parents=True)
    (out / 'diagnosis' / 'diag_X.png').write_bytes(PNG)
    (out / 'main.png').write_bytes(PNG)
    (out / 'board.json').write_text(json.dumps({'pads': [
        {'ref': 'U1', 'n': 'A1', 'net': 'D0', 'fn': 'IO_L1P_T0_34'}, {'ref': 'U1', 'n': 'A2', 'net': 'D1', 'fn': 'IO_L1N_T0_34'},
        {'ref': 'U1', 'n': 'B7', 'net': '', 'fn': 'IO_L9P_T1_34'}]}))
    (out / 'assign.json').write_text(json.dumps({'U1': {'D0': 'A1', 'D1': 'B7'}}))
    (out / 'report.json').write_text(json.dumps({
        'unconnected_before': 50, 'final': str(out / 'routed.kicad_pcb'),
        'stages': [{'stage': 'main', 'nets': 2, 'failed': [], 'conflicts': 0, 'vias': 4, 'length_mm': 10.0,
                    'swap_nets': 1, 'moves': [], 'ripped_items': 0}],
        'rounds': [{'board': str(out / 'routed_0.kicad_pcb'),
                    'drc': {'unconnected': 3, 'unconnected_real': 3, 'unconnected_zone': 2, 'ours': {}, 'pre': {'silk_overlap': 2},
                            'zone_opens': [{'net': 'GND', 'zones': ['zone on F.Cu (corner 1.00, 1.00)', 'zone on B.Cu (corner 9.00, 1.00)']}]}}],
        'diagnosis': [{'net': '/X', 'reason': 'parts', 'detail': 'C5 in the way', 'blockers': ['C5'],
                       'image': str(out / 'diagnosis' / 'diag_X.png')}]}))
    return cfg


def test_tools_and_resources_are_listed():
    names = {t.name for t in asyncio.run(M.mcp.list_tools())}
    assert {'detect', 'plan', 'check_config', 'explain_config', 'write_config', 'run', 'run_status', 'cancel_run',
            'list_runs', 'get_report', 'explain_net', 'pin_map', 'stage_image', 'diagnose'} <= names
    uris = {str(r.uri) for r in asyncio.run(M.mcp.list_resources())}
    assert uris == {'pcb-router://docs/config', 'pcb-router://docs/llm-guide', 'pcb-router://docs/troubleshooting',
                    'pcb-router://schema/route'}
    text = asyncio.run(M.mcp.read_resource('pcb-router://docs/config'))
    assert '# The route config' in list(text)[0].content


def test_server_reports_pcb_router_version():
    # clients show serverInfo.version: pcb-router's own, not the MCP SDK's
    from importlib.metadata import version
    assert M.mcp._mcp_server.version == version('pcb-router')


def test_report_pin_map_and_net(finished):
    rep = _json(_call('get_report', config=str(finished)))
    assert rep['unconnected_after'] == 3 and rep['zone_to_zone_after'] == 2 and rep['pours_not_joined'][0]['net'] == 'GND' and rep['not_zone_to_zone_after'] == 1
    assert rep['summary'][0].startswith('PIN SWAPS: 1 net') and rep['not_finished'][0]['reason'] == 'parts'
    pm = _json(_call('pin_map', config=str(finished)))
    assert pm['swaps'] == [{'ref': 'U1', 'net': 'D1', 'old_pin': 'A2', 'new_pin': 'B7', 'old_function': 'IO_L1N_T0_34',
                            'new_function': 'IO_L9P_T1_34', 'changed': True}]
    assert len(_json(_call('pin_map', config=str(finished), changed_only=False))['swaps']) == 2
    res = _call('explain_net', config=str(finished), net='X')
    content = res[0] if isinstance(res, tuple) else res
    assert json.loads(content[0].text)['blockers'] == ['C5'] and content[1].type == 'image'
    with pytest.raises(ToolError, match='not among the diagnosed nets'):
        _call('explain_net', config=str(finished), net='Y')
    imgs = _call('stage_image', config=str(finished))
    assert 'main' in (imgs[0] if isinstance(imgs, tuple) else imgs)[0].text
    img = _call('stage_image', config=str(finished), name='main')
    assert (img[0] if isinstance(img, tuple) else img)[0].type == 'image'


def test_no_run_yet(tmp_path):
    (tmp_path / 'board.kicad_pcb').write_text('(kicad_pcb)')
    cfg = tmp_path / 'route.json'
    cfg.write_text(json.dumps({'board': 'board.kicad_pcb'}))
    assert _json(_call('run_status', config=str(cfg)))['state'] == 'never run'
    with pytest.raises(ToolError, match='no report'):
        _call('get_report', config=str(cfg))


def test_run_lifecycle_failed_run(tmp_path):
    cfg = tmp_path / 'route.json'
    cfg.write_text(json.dumps({'board': 'nothere.kicad_pcb'}))
    st = _json(_call('run', config=str(cfg)))
    assert st['started']
    for _ in range(100):
        s = _json(_call('run_status', config=str(cfg)))
        if s['state'] != 'running':
            break
        time.sleep(0.1)
    assert s['state'] == 'failed' and any('board not found' in l for l in s['log_tail'])
    assert _json(_call('cancel_run', config=str(cfg)))['cancelled'] is False
    assert any(r['config'] == str(cfg) for r in _json(_call('list_runs'))['runs'])


def test_roots_keep_the_server_inside(tmp_path, finished):
    M.ROOTS[:] = [str(tmp_path / 'elsewhere')]
    try:
        with pytest.raises(ToolError, match='outside the folders'):
            _call('get_report', config=str(finished))
    finally:
        M.ROOTS[:] = []


@pytest.mark.parametrize('case', ['other', 'signal_error', 'timeout', 'success'])
def test_cancel_checks_owner_and_exit(tmp_path, monkeypatch, case):
    from unittest.mock import Mock
    cfg = tmp_path / 'a.json'
    other = tmp_path / 'b.json'
    for f in (cfg, other):
        f.write_text('{"out":"shared"}')
    out = str(tmp_path / 'shared')
    os.mkdir(out)
    state = dict(pid=12345, config=str(cfg), out=out, state='running')
    M._save(out, state)
    proc = Mock(pid=state['pid'])
    proc.poll.return_value = None
    monkeypatch.setitem(M.RUNS, str(cfg), {'proc': proc, 'out': out})
    monkeypatch.setattr(M, '_alive', lambda pid: True)
    send = Mock()
    if os.name == 'nt':
        proc.terminate = send
    else:
        monkeypatch.setattr(os, 'killpg', send)
    if case == 'signal_error':
        send.side_effect = PermissionError('denied')
    if case == 'timeout':
        proc.wait.side_effect = M.subprocess.TimeoutExpired('test', 5)
    if case == 'success':
        assert M.cancel_run(str(cfg))['cancelled']
        assert M._read_json(M._state_file(out))['state'] == 'cancelled'
        proc.wait.assert_called_once()
    else:
        with pytest.raises(ToolError):
            M.cancel_run(str(other if case == 'other' else cfg))
        assert M._read_json(M._state_file(out)) == state
        assert send.call_count == (0 if case == 'other' else 1)

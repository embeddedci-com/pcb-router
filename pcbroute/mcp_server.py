# mcp_server.py : pcb-router as MCP tools for AI agents (`pcb-router mcp`, stdio).
#
# A thin layer over the CLI. Every tool runs the same subcommand as a person would (`python -m pcbroute
# detect|plan|check|explain|run|diagnose`) in a subprocess and reads the files it writes, so the CLI stays the
# reference and anything the server reports is also in the output folder. Runs take minutes to an hour:
# `run` starts one in the background and returns at once; `run_status` follows it from its log.
#
# A run is named by its config (the route.json path): one run per config at a time. Its state survives a
# restart of the server in <out>/mcp-run.json; its log is <out>/run.log. No tool writes the input board.
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time

from mcp.server.fastmcp import FastMCP, Image
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations

from . import cli_extra

INSTRUCTIONS = """pcb-router routes KiCad boards from a JSON intent config (route.json): BGA escapes, a bus between \
two BGAs on inner layers with FPGA pin swaps, BGA power balls to their planes, then finish rounds checked by \
KiCad's own DRC. KiCad 10 must be installed on this computer. The input board is never written: results go to \
the config's output folder (default route-out/ next to route.json).

The loop:
1. detect(board) for the facts (BGAs, banks with pin functions and nets, buses); plan(board) for a starter config.
2. Read the resource pcb-router://docs/config (the route.json reference). Ask the user what only they know: which \
FPGA pins may move (flexible groups) and which must stay (fixed), clock pins (allow), the bus layers. Their \
constraints file (XDC, pin plan) and schematic are the source. With the XDC and the FPGA vendor's package file \
(AMD/Xilinx <device><package>pkg.txt), fpga_swap_groups writes the flexible groups for you, with a reason per pin: \
show the user the fixed pins and ask which other nets are timing-critical (critical=...).
3. write_config(path, config) until it has no errors (it runs check), then explain_config to show the user the stages.
4. run(config): starts in the background (minutes to an hour). Poll run_status every minute or two, not faster.
5. get_report(config): what each stage did, KiCad's counts, what is still unconnected and why. explain_net(config, \
net) shows one open net's diagnosis with a picture of what is in the way. The resource \
pcb-router://docs/troubleshooting says which config key to change for each reason; change one thing and run again \
(stages whose config did not change are reused). When settings stop helping (the same nets left twice), change the \
board between runs, as that doc's section 4 describes: moves, rips, zones and neck-downs in the config; viaspot and \
near to find a free spot and see what is there; decap_check after any placement change (caps carried away from \
their power pins); straighten once the board is at 0 (straight and 45 degree pieces instead of stair-steps); sync to carry the \
finished copy into the user's project (board, schematic pin swaps and part fields, constraints; ask first); add_via, add_track, rip_drc, move_part, swap_footprint and swap_pin \
to write a changed copy (never the input or a board KiCad has open; logged in board-changes.jsonl). Check each \
change with KiCad's DRC (no new violations) and keep a change list next to the board. Never change a board KiCad has open. When the open nets cluster \
in one area, propose smaller packages of the same function for the parts there (the user decides: BOM, \
schematic and constraints must follow).
6. pin_map(config): pin swaps that must go back into the FPGA constraints and the schematic; sync(..., xdc, pinout) \
carries them and checks the new constraints against the package (fpga_pin_check alone does the check). Always tell the user \
about swaps and part moves: they change the design. The result is a draft: the user reviews the copper and runs \
their own DRC in KiCad before ordering."""

mcp = FastMCP('pcb-router', instructions=INSTRUCTIONS, website_url='https://github.com/embeddedci-com/pcb-router')
try:                                        # FastMCP takes no version; without one clients see the MCP SDK's
    from importlib.metadata import version as _version
    mcp._mcp_server.version = _version('pcb-router')
except Exception:
    pass

ROOTS = []          # allowed folders (pcb-router mcp --root); empty: anywhere
RUNS = {}           # config path -> {'proc': Popen, ...} for runs this server started
LOCK = threading.Lock()
READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
WRITE_OUT = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)


# --- paths ---------------------------------------------------------------------------------------------------

def _path(p, what='path', must_exist=True):
    if not p:
        raise ToolError('%s is required' % what)
    p = os.path.abspath(os.path.expanduser(p))
    if ROOTS and not any(p == r or p.startswith(r.rstrip(os.sep) + os.sep) for r in ROOTS):
        raise ToolError('%s %s is outside the folders this server may use (%s)' % (what, p, ', '.join(ROOTS)))
    if must_exist and not os.path.exists(p):
        raise ToolError('%s not found: %s' % (what, p))
    return p


def _load_config(config):
    path = _path(config, 'config')
    try:
        with open(path) as f:
            cfg = json.load(f)
    except ValueError as e:
        raise ToolError('%s is not valid JSON: %s' % (path, e))
    out = cfg.get('out', 'route-out')
    out = out if os.path.isabs(out) else os.path.normpath(os.path.join(os.path.dirname(path), out))
    return path, cfg, out


def _read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


# --- the CLI -------------------------------------------------------------------------------------------------

def _cli_cmd(args):
    return [sys.executable, '-m', 'pcbroute'] + list(args)


def _cli(args, timeout=600, cwd=None):
    """run a pcb-router subcommand to the end: (exit code, stdout, stderr)"""
    try:
        r = subprocess.run(_cli_cmd(args), capture_output=True, text=True, timeout=timeout, cwd=cwd)
    except subprocess.TimeoutExpired:
        raise ToolError('pcb-router %s took longer than %d s' % (args[0], timeout))
    return r.returncode, r.stdout, r.stderr


def _fail(what, code, out, err):
    tail = (err.strip() or out.strip()).splitlines()[-15:]
    raise ToolError('%s failed (exit %d): %s' % (what, code, '\n'.join(tail) or 'no output'))


def _problems(text):
    """`check` output -> [{level, message}]"""
    res = []
    for line in text.splitlines():
        m = re.match(r'^(error|warn)\s+(.*)$', line)
        if m:
            res.append({'level': m.group(1), 'message': m.group(2)})
    return res


# --- facts and config ----------------------------------------------------------------------------------------

@mcp.tool(annotations=READ)
def detect(board: str) -> dict:
    """What pcb-router sees on a KiCad board: the BGAs (pitch, rings, FPGA family, escape need), every BGA's I/O
    banks with each pin's function and net, and the buses (pairs of parts joined by many nets). Use it to write
    route.json. board: path to the .kicad_pcb (its .kicad_pro next to it)."""
    b = _path(board, 'board')
    with tempfile.TemporaryDirectory() as td:
        facts = os.path.join(td, 'facts.json')
        code, out, err = _cli(['detect', b, '--json', facts, '--out', os.path.join(td, 'route-out')])
        if code:
            _fail('detect', code, out, err)
        return _read_json(facts, {})


@mcp.tool(annotations=READ)
def plan(board: str, inner_layers: list[str] | None = None) -> dict:
    """A starter route.json for the board, drafted from what detect finds. Returned, not written: review it with
    the user (flexible pins swap FPGA pins!), then write_config. board: the .kicad_pcb. inner_layers: inner
    signal layers, e.g. ["In2.Cu", "In5.Cu"]; default: the inner layers that are not planes.
    The paths in it are relative to the board's folder: write it there, or fix board/project."""
    b = _path(board, 'board')
    with tempfile.TemporaryDirectory() as td:
        dst = os.path.join(os.path.dirname(b), '.pcb-router-plan-%d.json' % os.getpid())
        args = ['plan', b, '-o', dst, '--out', os.path.join(td, 'route-out')]
        if inner_layers:
            args += ['--inner', ','.join(inner_layers)]
        code, out, err = _cli(args)
        try:
            if code:
                _fail('plan', code, out, err)
            cfg = _read_json(dst, {})
        finally:
            if os.path.exists(dst):
                os.remove(dst)
    notes = [l for l in out.splitlines() if l.startswith('note:')]
    return {'config': cfg, 'notes': notes}


def _check_file(path):
    code, out, err = _cli(['check', path])
    probs = _problems(out)
    if code and not probs:
        _fail('check', code, out, err)
    return {'ok': not any(p['level'] == 'error' for p in probs), 'problems': probs}


@mcp.tool(annotations=READ)
def check_config(config: str) -> dict:
    """Check a route.json against its board: schema, parts, layers, pins, rules. Returns ok (no errors) and every
    problem at once (level error or warn). config: path to the route.json."""
    path, _, _ = _load_config(config)
    return _check_file(path)


@mcp.tool(annotations=READ)
def explain_config(config: str) -> dict:
    """What the config turns into: the stages in order, their nets, layers, swap groups and escapes, in plain
    words. Show it to the user before a long run."""
    path, _, _ = _load_config(config)
    code, out, err = _cli(['explain', path])
    if code:
        _fail('explain', code, out, err)
    return {'stages': out}


@mcp.tool(annotations=WRITE_OUT)
def write_config(path: str, config: dict, write_with_errors: bool = False) -> dict:
    """Write a route.json after checking it against the board. With errors nothing is written (unless
    write_with_errors) and the problems come back; fix them and call again. Paths inside the config (board,
    project, out) are relative to this file's folder. Writes only this file, never the board."""
    dst = _path(path, 'path', must_exist=False)
    if not dst.endswith('.json'):
        raise ToolError('path must be a .json file')
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = os.path.join(os.path.dirname(dst), '.%s.check-%d.json' % (os.path.basename(dst)[:-5], os.getpid()))
    with open(tmp, 'w') as f:
        json.dump(config, f, indent=2)
    try:
        res = _check_file(tmp)
        if res['ok'] or write_with_errors:
            os.replace(tmp, dst)
            res['written'] = dst
        else:
            res['written'] = None
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return res


# --- runs ----------------------------------------------------------------------------------------------------

def _state_file(out):
    return os.path.join(out, 'mcp-run.json')


def _alive(pid):
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _start(kind, path, out, args):
    with LOCK:
        st = _read_json(_state_file(out)) or {}
        if st.get('state') == 'running' and _alive(st.get('pid')):
            raise ToolError('a %s is already running for %s (pid %d): run_status, or cancel_run first'
                            % (st.get('kind', 'run'), path, st['pid']))
        os.makedirs(out, exist_ok=True)
        log = open(os.path.join(out, 'run.log' if kind == 'run' else '%s.log' % kind), 'w')
        kw = {'start_new_session': True} if os.name != 'nt' else \
            {'creationflags': getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)}
        proc = subprocess.Popen(_cli_cmd(args), stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                cwd=os.path.dirname(path), **kw)
        st = {'kind': kind, 'config': path, 'out': out, 'args': args, 'pid': proc.pid, 'state': 'running',
              'started': time.time(), 'log': log.name}
        _save(out, st)
        RUNS[path] = {'proc': proc, 'out': out}

    def wait():
        code = proc.wait()
        log.close()
        with LOCK:
            s = _read_json(_state_file(out)) or st
            if s.get('pid') == proc.pid and s.get('state') == 'running':
                s.update(state='done' if code == 0 else 'failed', exit_code=code, ended=time.time())
                _save(out, s)
    threading.Thread(target=wait, daemon=True).start()
    return st


def _save(out, st):
    tmp = _state_file(out) + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(st, f, indent=1)
    os.replace(tmp, _state_file(out))


def _tail(path, n=20):
    try:
        with open(path, errors='replace') as f:
            return f.read().splitlines()[-n:]
    except OSError:
        return []


RE_STAGE = re.compile(r'^stage (\S+): \d+ scenarios')
RE_AFTER = re.compile(r'^after (\S+): unconnected (\d+) \((\d+) zone-to-zone\)')


def _progress(st):
    """status from the state file and the log: the stage, KiCad's counts per round, elapsed"""
    out = st['out']
    if st.get('state') == 'running' and not _alive(st.get('pid')):
        # the server that started it is gone; judge by what the run left
        rep = os.path.join(out, 'report.json')
        done = os.path.exists(rep) and os.path.getmtime(rep) >= st.get('started', 0)
        st.update(state='done' if done else 'failed', ended=time.time(), exit_code=None)
        _save(out, st)
    lines = _tail(st.get('log', ''), 100000)
    cj = os.path.join(out, 'compiled.json')
    fresh = os.path.exists(cj) and os.path.getmtime(cj) >= st.get('started', 0) - 1
    stages = (_read_json(cj) or {}).get('stages', []) if fresh else []
    names = [s.get('name') for s in stages]
    cur, rounds = None, []
    for l in lines:
        m = RE_STAGE.match(l)
        if m:
            cur = m.group(1)
        m = RE_AFTER.match(l)
        if m:
            rounds.append({'after': m.group(1), 'unconnected': int(m.group(2)), 'zone_to_zone': int(m.group(3))})
    res = {'state': st['state'], 'kind': st.get('kind', 'run'), 'config': st['config'], 'out': out,
           'elapsed_s': round((st.get('ended') or time.time()) - st.get('started', time.time())),
           'current_stage': cur, 'planned_stages': names,
           'stage_index': (names.index(cur) + 1) if cur in names else None,
           'kicad_rounds': rounds, 'log_tail': lines[-15:], 'exit_code': st.get('exit_code')}
    if st['state'] == 'done' and st.get('kind', 'run') == 'run':
        res['result'] = {'board': os.path.join(out, 'routed.kicad_pcb'), 'report': os.path.join(out, 'report.md'),
                         'pin_map': os.path.join(out, 'assign.json')}
    if st['state'] == 'running':
        res['hint'] = 'still running: check again in a minute or two'
    return res


@mcp.tool(annotations=WRITE_OUT)
def run(config: str, stages: list[str] | None = None, redo: bool = False, no_finish: bool = False,
        jobs: int | None = None, reuse_stages: bool = False, resume: bool = False, no_tidy: bool = False) -> dict:
    """Route the board: the config's stages, KiCad DRC, finish rounds, diagnosis and report. Starts in the
    background and returns at once (a run takes minutes to an hour); follow it with run_status. Results go to
    the config's output folder, never to the input board. stages: only these stage names (others reused);
    redo: run them even if nothing changed; no_finish: stop after the stages; jobs: worker processes (default:
    all cores but two); reuse_stages: keep the stage results on disk even after a config or code change (to try
    finish-round changes quickly); resume: also continue the finish phase from its last checkpoint (after a
    stopped or crashed run, or to try a change in the finish code without redoing its finished rounds); no_tidy:
    skip the tidy-up at the end (stubs removed, straighter tracks, 45 degree corners; finish.tidy false)."""
    path, _, out = _load_config(config)
    args = ['run', path]
    if stages:
        args += ['--stages', ','.join(stages)]
    if redo:
        args.append('--redo')
    if no_finish:
        args.append('--no-finish')
    if no_tidy:
        args.append('--no-tidy')
    if reuse_stages:
        args.append('--reuse-stages')
    if resume:
        args.append('--resume')
    if jobs:
        args += ['--jobs', str(int(jobs))]
    _start('run', path, out, args)
    return {'started': True, 'config': path, 'out': out, 'log': os.path.join(out, 'run.log'),
            'next': 'run_status(config) in a minute or two'}


@mcp.tool(annotations=WRITE_OUT)
def diagnose(config: str, board: str) -> dict:
    """Why nets are still unconnected on a routed board (any board, e.g. one edited by hand after a run): each
    net is tried again alone, without loose copper, without small parts. Background job like run; when
    run_status says done, explain_net shows each net."""
    path, _, out = _load_config(config)
    b = _path(board, 'board')
    _start('diagnose', path, out, ['diagnose', path, b])
    return {'started': True, 'config': path, 'out': out, 'next': 'run_status(config), then explain_net'}


@mcp.tool(annotations=READ)
def run_status(config: str) -> dict:
    """Where the last run (or diagnose) of this config stands: state (running, done, failed, cancelled), the
    current stage of the planned ones, KiCad's unconnected count after each round, elapsed seconds and the
    last log lines. Poll every minute or two."""
    path, _, out = _load_config(config)
    st = _read_json(_state_file(out))
    if st and st.get('config') != path:
        return {'state': 'different config', 'out': out}
    if not st:
        if os.path.exists(os.path.join(out, 'report.json')):
            return {'state': 'no run from this server', 'out': out,
                    'hint': 'a report from an earlier run exists: get_report(config)'}
        return {'state': 'never run', 'out': out, 'hint': 'run(config) starts one'}
    return _progress(st)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False))
def cancel_run(config: str) -> dict:
    """Stop the running run (or diagnose) of this config and its worker processes. The output folder keeps
    what finished stages wrote; a later run reuses them."""
    path, _, out = _load_config(config)
    with LOCK:
        st = _read_json(_state_file(out))
        if st and st.get('config') != path:
            raise ToolError('the output folder belongs to a different config')
        if not st or st.get('state') != 'running':
            return {'cancelled': False, 'state': (st or {}).get('state', 'never run')}
        pid = st.get('pid')
        proc = RUNS.get(path, {}).get('proc')
        if not isinstance(pid, int) or pid <= 1 or (proc is not None and proc.pid != pid):
            raise ToolError('cannot verify the running process for this config')
        if not _alive(pid) or (proc is not None and proc.poll() is not None):
            return {'cancelled': False, 'state': _progress(st)['state']}
        try:
            if os.name != 'nt':
                os.killpg(pid, signal.SIGTERM)
            elif proc is not None:
                proc.terminate()
            else:
                os.kill(pid, signal.SIGTERM)
            if proc is not None:
                proc.wait(timeout=5)
            else:
                # The original server may have restarted. We cannot waitpid a non-child.
                deadline = time.monotonic() + 5
                while _alive(pid):
                    if time.monotonic() >= deadline:
                        raise subprocess.TimeoutExpired('cancel_run', 5)
                    time.sleep(0.05)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise ToolError('could not confirm cancellation: %s' % e) from e
        current = _read_json(_state_file(out))
        if current != st:
            raise ToolError('run state changed while cancelling')
        st.update(state='cancelled', ended=time.time())
        _save(out, st)
    return {'cancelled': True, 'state': 'cancelled'}


@mcp.tool(annotations=READ)
def list_runs() -> dict:
    """The runs this server started since it was launched, with their state."""
    res = []
    for path, r in sorted(RUNS.items()):
        st = _read_json(_state_file(r['out']))
        if st and st.get('config') == path:
            p = _progress(st)
            res.append({k: p[k] for k in ('config', 'kind', 'state', 'elapsed_s', 'current_stage', 'out')})
    return {'runs': res}


# --- results -------------------------------------------------------------------------------------------------

def _report(out):
    rep = _read_json(os.path.join(out, 'report.json'))
    if not rep:
        raise ToolError('no report in %s yet: run the config first (run_status says when it is done)' % out)
    return rep


@mcp.tool(annotations=READ)
def get_report(config: str) -> dict:
    """The result of the last finished run: the summary (pin swaps, part moves, KiCad counts), per stage the nets,
    failures, vias, swaps and moves, KiCad's counts per round (violations of our copper against pre-existing), and
    every net still unconnected with its reason. Full text: report.md in the output folder."""
    from .summary import summary_lines, kept_round
    path, _, out = _load_config(config)
    rep = _report(out)
    assign = _read_json(os.path.join(out, 'assign.json'))
    board = _read_json(os.path.join(out, 'board.json'))
    stages = [{k: s.get(k) for k in ('stage', 'nets', 'failed', 'conflicts', 'vias', 'length_mm', 'swap_nets',
                                     'moves', 'ripped_items')} for s in rep.get('stages', [])]
    rounds = []
    for r in rep.get('rounds', []):
        d = r.get('drc') or {}
        rounds.append({'board': os.path.basename(r.get('board', '')), 'unconnected': d.get('unconnected'),
                       'zone_to_zone': d.get('unconnected_zone', 0),
                       'not_zone_to_zone': (d.get('unconnected') or 0) - d.get('unconnected_zone', 0) if d else None,
                       'violations_ours': d.get('ours'),
                       'violations_pre_existing': d.get('pre'), 'discarded': bool(r.get('discarded'))})
    final = kept_round(rep) or {}
    return {'summary': summary_lines(rep, assign, board), 'unconnected_before': rep.get('unconnected_before'),
            'unconnected_after': final.get('unconnected'), 'zone_to_zone_after': final.get('unconnected_zone', 0),
            'not_zone_to_zone_after': (final.get('unconnected') or 0) - final.get('unconnected_zone', 0) if final else None,
            'pours_not_joined': final.get('zone_opens', []),
            'stages': stages, 'rounds': rounds,
            'not_finished': [{k: x.get(k) for k in ('net', 'reason', 'detail', 'blockers')} for x in rep.get('diagnosis', [])],
            'files': {'routed_board': rep.get('final'), 'report_md': os.path.join(out, 'report.md'),
                      'pin_map': os.path.join(out, 'assign.json')}}


def _diagnoses(out):
    """the newest diagnosis per net: report.json's, or diagnosis.json from a later `diagnose`"""
    res = {}
    srcs = [(os.path.join(out, 'report.json'), lambda j: j.get('diagnosis', [])),
            (os.path.join(out, 'diagnosis.json'), lambda j: j)]
    srcs.sort(key=lambda s: os.path.getmtime(s[0]) if os.path.exists(s[0]) else 0)
    for p, get in srcs:
        j = _read_json(p)
        for x in (get(j) if j else None) or []:
            res[x['net']] = x
    return res


@mcp.tool(annotations=READ)
def explain_net(config: str, net: str):
    """Why one net is still unconnected after the last run or diagnose: the reason (congestion, copper with the
    nets in the way, parts with the refs in the way, sealed pad with the pads, pair crossover
    with the pair, enclosed), the blockers, what to change in the config,
    and the picture of the net and what is in the way. net: the net name as in report.md (e.g. "+1V8")."""
    path, _, out = _load_config(config)
    ds = _diagnoses(out)
    if not ds:
        raise ToolError('no diagnosis in %s: nothing is unconnected, or no run has finished' % out)
    hit = ds.get(net) or next((x for k, x in ds.items() if k.split('/')[-1] == net.split('/')[-1]), None)
    if not hit:
        raise ToolError('%s is not among the diagnosed nets: %s' % (net, ', '.join(sorted(ds))))
    info = {k: v for k, v in hit.items() if k != 'image'}
    res = [json.dumps(info, indent=1)]
    img = hit.get('image')
    if img and os.path.exists(img):
        res.append(Image(path=img))
    return res


@mcp.tool(annotations=READ)
def pin_map(config: str, changed_only: bool = True) -> dict:
    """The pin swaps of the last run (assign.json) as a table: part, net, old pin, new pin and both pin functions.
    These must go back into the FPGA constraints (XDC, pin plan) and the schematic before the board is ordered."""
    path, _, out = _load_config(config)
    assign = _read_json(os.path.join(out, 'assign.json'))
    if assign is None:
        raise ToolError('no assign.json in %s: run the config first' % out)
    board = _read_json(os.path.join(out, 'board.json')) or {}
    pads = {}
    for p in board.get('pads', []):
        pads.setdefault(p['ref'], {})[p.get('n')] = p
    orig = {(p['ref'], p['net']): p.get('n') for p in board.get('pads', [])}
    rows = []
    for ref, m in sorted(assign.items()):
        for net, pin in sorted(m.items()):
            old = orig.get((ref, net))
            if changed_only and old == pin:
                continue
            rows.append({'ref': ref, 'net': net, 'old_pin': old, 'new_pin': pin,
                         'old_function': (pads.get(ref, {}).get(old) or {}).get('fn'),
                         'new_function': (pads.get(ref, {}).get(pin) or {}).get('fn'), 'changed': old != pin})
    return {'swaps': rows, 'changed': sum(1 for r in rows if r['changed']), 'file': os.path.join(out, 'assign.json')}


@mcp.tool(annotations=READ)
def stage_image(config: str, name: str | None = None):
    """A picture from the last run: a stage's copper by layer (its stage name, e.g. "main" or "fanout_U1") or
    "stages" (all of them). Without a name, the list of pictures there is."""
    path, _, out = _load_config(config)
    pngs = sorted(f[:-4] for f in os.listdir(out) if f.endswith('.png')) if os.path.isdir(out) else []
    if not name:
        return json.dumps({'images': pngs})
    if name not in pngs:
        raise ToolError('no picture %r in %s: %s' % (name, out, ', '.join(pngs) or 'none yet'))
    return Image(path=os.path.join(out, name + '.png'))


# --- board changes (docs/troubleshooting.md, section 4) -----------------------------------------------------
# Queries, and edits that write a new board file (never the input, never one KiCad has open), each logged in
# board-changes.jsonl next to the file written.

def _edit_config(config):
    """route.json for the edits and queries, read as a run reads it (paths, fab.via): {} without one"""
    from .config import load_edit_config
    if not config:
        return {}
    path = _path(config, 'config')
    try:
        return load_edit_config(path)
    except ValueError as e:
        raise ToolError('%s: %s' % (path, e))


def _edit(fn, *args, config=None, **kw):
    from . import boardedit as E
    cfg = _edit_config(config) or None
    try:
        return fn(*args, cfg=cfg, **kw)
    except E.EditError as e:
        raise ToolError(str(e))


def _out(board, out):
    b = _path(board, 'board')
    o = _path(out, 'out', must_exist=False)
    return b, o


@mcp.tool(annotations=READ)
def viaspot(board: str, net: str, box: list[float], pads_only: bool = False, via: list[float] | None = None,
            neckdown_refs: str | None = None, config: str | None = None, top: int = 12) -> dict:
    """Free spots for a through via of net in box [x0, y0, x1, y1] (mm, at most 100 mm2), best first, on a 0.05 mm
    grid. margin >= 0 is free: the via clears all copper by the clearance both nets' classes ask for (inside the
    courtyard of a neck-down part, the neck-down clearance), the board edge, and rule areas that forbid vias.
    pads_only: tracks and vias don't count (spots that are free once they are ripped). via: [diameter, drill];
    config: route.json for the via size and its neckdown rules."""
    from . import boardedit as E
    return _edit(E.viaspot, _path(board, 'board'), net, box, via=via,
                 pads_only=pads_only, neckdown_refs=neckdown_refs, config=config, top=top)


@mcp.tool(annotations=READ)
def near(board: str, box: list[float], config: str | None = None) -> dict:
    """What is in box [x0, y0, x1, y1] (mm) on every layer: tracks and vias (with uuid, for rip_drc), pads (with pin
    function), parts (side, courtyard), zones and rule areas (with what they forbid). Look before you move a part or
    seed a via there."""
    from . import boardedit as E
    return _edit(E.near, _path(board, 'board'), box, config=config)


@mcp.tool(annotations=READ)
def decap_check(board: str, max_mm: float | None = None, bulk_mm: float | None = None, small_uf: float | None = None,
                config: str | None = None) -> dict:
    """Is every decoupling cap at the power pin it serves? Per cap (two numbered pads: a supply and ground): the
    nearest IC power pin of its supply (same schematic sheet first), the distance, the copper path and its vias. Per
    power pin of a part that is not an area array: the nearest cap. flags: caps up to small_uf (1) further than max_mm
    (3) from their pin, bulk caps past bulk_mm (8, a warning), bare pins, caps at another supply's pin of the same part
    (an LDO's input and output caps swapped: 'mirror'). Caps at a choke or ferrite are noted, not flagged. Run it
    after any placement change."""
    from . import boardedit as E
    cfg = _edit_config(config)
    d = dict(cfg.get('decap') if isinstance(cfg.get('decap'), dict) else {})
    for k, v in (('max_mm', max_mm), ('bulk_mm', bulk_mm), ('small_uf', small_uf)):
        if v is not None:
            d[k] = v
    cfg['decap'] = d
    try:
        return E.decap_check(_path(board, 'board'), cfg=cfg)
    except E.EditError as e:
        raise ToolError(str(e))


@mcp.tool(annotations=READ)
def layout_check(board: str, config: str | None = None, rules: dict | None = None) -> dict:
    """The layout rules of route.json "layout_rules" (or rules, the same object) on a board: copper of nets a keep-out
    region does not allow (RF end, analog corner: allow_classes / allow_nets), stretches of single-ended fast nets
    with no ground on the layers next to them and the plane edges they cross (reference), RF track with no ground via
    close by (fence), part groups closer than min_gap with nothing between them (groups: TX / RX), RF parts' ground
    pads on thermal reliefs (pads), silkscreen off the edge / over pads / too small / missing on user-facing parts
    (silk), courtyard overlaps (courtyard), tall parts next to U.FL connectors (mating), more than one track width
    per net (widths), diff pairs not length matched or not coupled (diff_pairs). flags: one per finding, with a
    location. pcb-router docs config, section Layout rules."""
    from . import boardedit as E
    cfg = _edit_config(config)
    if rules:
        cfg['layout_rules'] = dict(cfg.get('layout_rules') or {}, **rules)
    try:
        return E.layout_check(_path(board, 'board'), cfg=cfg)
    except E.EditError as e:
        raise ToolError(str(e))


@mcp.tool(annotations=WRITE_OUT)
def rip_drc(board: str, out: str, drc: str | None = None, types: list[str] | None = None, refs: list[str] | None = None,
            uuids: list[str] | None = None, config: str | None = None) -> dict:
    """Write out: board without the tracks and vias KiCad's DRC names in clearance, short, hole and mask violations
    (types to choose others), only those touching a pad of refs if given; or exactly the uuids given (near lists
    them). drc: a report from kicad-cli pcb drc --format json; without it the DRC runs here (zones refilled)."""
    from . import boardedit as E
    b, o = _out(board, out)
    return _edit(E.rip_drc, b, o, drc=_path(drc, 'drc') if drc else None, types=types, refs=refs, uuids=uuids, config=config)


@mcp.tool(annotations=WRITE_OUT)
def swap_footprint(board: str, out: str, ref: str, footprint: str, value: str | None = None,
                   nets: dict[str, str] | None = None, at: list[float] | None = None, rot: float | None = None,
                   side: str | None = None, rip_clashes: bool = True, config: str | None = None) -> dict:
    """Write out: board with ref on another footprint (Library:Name from KiCad's library, path/to/lib.pretty:Name, or
    a .kicad_mod file), each pad keeping the net of the old pad with its number; nets {pad: net} for new pads. The
    copper on its old pads is ripped up to a branch or another part's pad, and (rip_clashes) what DRC then finds
    clashing with its new pads. Warns when the courtyard is missing or smaller than the pads. A BOM change: ask the
    user, and check stock and ratings first."""
    from . import boardedit as E
    b, o = _out(board, out)
    return _edit(E.swap_footprint, b, o, ref, footprint, value=value, nets=nets, at=at, rot=rot, side=side,
                 rip_clashes=rip_clashes, config=config)


@mcp.tool(annotations=WRITE_OUT)
def move_part(board: str, out: str, ref: str, at: list[float] | None = None, by: list[float] | None = None,
              rot: float | None = None, side: str | None = None, rip_clashes: bool = True, force: bool = False,
              config: str | None = None) -> dict:
    """Write out: board with ref moved to at [x, y] or by [dx, dy] (mm), turned to rot degrees, or flipped to side
    F / B. The copper on its pads is ripped, and (rip_clashes) what then clashes with it. force moves a locked part.
    For moves the router should repeat on every run, prefer `moves` in route.json."""
    from . import boardedit as E
    b, o = _out(board, out)
    return _edit(E.move_part, b, o, ref, at=at, by=by, rot=rot, side=side, rip_clashes=rip_clashes, force=force, config=config)


@mcp.tool(annotations=WRITE_OUT)
def swap_pin(board: str, out: str, ref: str, net: str, pin: str, exchange: bool = False, config: str | None = None) -> dict:
    """Write out: board with net moved from its pad on ref to pad pin (a free one; exchange swaps two pads' nets), the
    copper on both ripped. Returns the pin functions, and warns when they look like different banks. Ask the user
    first: the schematic, the pin constraints and the gateware must follow."""
    from . import boardedit as E
    b, o = _out(board, out)
    return _edit(E.swap_pin, b, o, ref, net, pin, exchange=exchange, config=config)


@mcp.tool(annotations=WRITE_OUT)
def add_via(board: str, out: str, net: str, at: list[float], layer: str | None = None, to: list[float] | None = None,
            width: float | None = None, via: list[float] | None = None, rip: bool = False, config: str | None = None) -> dict:
    """Write out: board with a through via of net at [x, y] (mm), and a stub to `to` on `layer` when given (e.g. to
    the pad it serves). A pad of another net in the way refuses the spot (viaspot finds free ones); other nets'
    tracks and vias in the way refuse it too, unless rip (they are removed; the finish routes them again)."""
    from . import boardedit as E
    b, o = _out(board, out)
    return _edit(E.add_via, b, o, net, at, via=via, layer=layer, to=to, width=width, rip=rip, config=config)


@mcp.tool(annotations=WRITE_OUT)
def add_track(board: str, out: str, net: str, layer: str, points: list[list[float]], width: float | None = None,
              config: str | None = None) -> dict:
    """Write out: board with a track of net along points [[x, y], ...] (mm) on layer (width: the net class's). Start
    it on copper or a pad of its own net: KiCad gives copper that touches another net and no pad of its own that
    other net when it saves (the result warns). Nothing else is checked: run the DRC (rip_drc, or KiCad)."""
    from . import boardedit as E
    b, o = _out(board, out)
    return _edit(E.add_track, b, o, net, layer, points, width=width, config=config)


@mcp.tool(annotations=WRITE_OUT)
def straighten(board: str, out: str, nets: str | None = None, locked: bool = False, check_drc: bool = True,
               config: str | None = None) -> dict:
    """Write out: board with fewer, straighter tracks. Per net and layer, a run of track between fixed points (pads,
    vias, branches) becomes the fewest 0/45/90 degree pieces that keep the clearances (net classes, holes, board
    edge, rule areas; inside a neck-down region only within it) and are no longer; then its 90 degree corners get
    a 45 degree chamfer where the clearances allow (finish.straighten.chamfer). Pads and vias never move.
    Differential pairs, nets of an impedance rule or an RF net class and finish.straighten.exclude are left alone; locked tracks only
    with locked (the router locks its bus stages' tracks). With check_drc, KiCad's DRC (zones refilled) checks the
    result and puts back every net that got less connected or gained a violation. nets: a regex. Returns segments,
    vias, length and 90 degree corners before and after, corners chamfered, the nets changed, kept back and left alone."""
    from . import boardedit as E
    b, o = _out(board, out)
    r = _edit(E.straighten, b, o, nets=nets, locked=locked, check_drc=check_drc, config=config)
    r.pop('added', None)
    return r


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False))
def sync(routed: str, project: str, xdc: str | None = None, xdc_ref: str | None = None, netclasses: str = 'keep',
         lib: str | None = None, dry_run: bool = False, check: bool = True, config: str | None = None,
         pinout: str | None = None) -> dict:
    """Carry the routed board into the user's KiCad project (changes the project: ask the user first; refused while
    KiCad has it open; every file it changes is backed up next to routed). Checks the project first (KiCad DRC with
    zones refilled and as stored, schematic parity, ERC), copies the board in (zones filled) and the pcb-router
    design rules, carries the pin swaps into the schematic labels (and xdc PACKAGE_PINs), the part changes into the
    symbol fields (footprints from unknown libraries into the project library), renames stale unconnected nets, and
    checks again: ok is false when a check got worse. netclasses: keep (the project's values; conflicts listed) or
    routed. dry_run: the report only. pinout: the FPGA package file (e.g. xc7a35tcsg325pkg.txt): the new XDC is
    checked against it (fpga_pin_check) and nothing is written when that fails. Returns the report (also
    sync-report.md next to routed) with the user's to-do."""
    from .sync import sync as run
    if netclasses not in ('keep', 'routed'):
        raise ToolError('netclasses: keep or routed')
    p = _path(project, 'project')
    return _edit(run, _path(routed, 'routed'), p, xdc=_path(xdc, 'xdc') if xdc else None, xdc_ref=xdc_ref,
                 netclasses=netclasses, lib=lib, dry_run=dry_run, validate=check, config=config,
                 pinout=_path(pinout, 'pinout') if pinout else None)


# --- FPGA pin files ------------------------------------------------------------------------------------------

def _pinout(pinout):
    from .fpga.pinout import read_pinout, UnsupportedPinout
    try:
        return read_pinout(_path(pinout, 'pinout'))
    except UnsupportedPinout as e:
        raise ToolError(str(e))


@mcp.tool(annotations=READ)
def fpga_pinout(pinout: str, banks: list[str] | None = None) -> dict:
    """Read an FPGA package pinout file (AMD/Xilinx <device><package>pkg.txt, e.g. xc7a35tcsg325pkg.txt, from AMD's
    package files page) and return what pcb-router understands of it: per I/O bank the I/O count, type (HR/HP),
    clock-capable balls (MRCC/SRCC) and VREF balls; with banks=["34"], every pin of those banks (ball, name, kind,
    pair, polarity, clock, multi-function roles such as D00/FCS_B/DQS). Intel and Lattice files are not read yet."""
    pkg = _pinout(pinout)
    out = {'package': pkg.summary()}
    if banks:
        out['pins'] = [p.as_dict() for p in pkg.pins.values() if p.bank in banks]
    return out


@mcp.tool(annotations=WRITE_OUT)
def fpga_swap_groups(pinout: str, xdc: str, board: str | None = None, ref: str | None = None,
                     critical: list[str] | None = None, pairs: str = 'fixed', clocks: str = 'fixed',
                     write_to: str | None = None, keep_fixed: bool = True) -> dict:
    """The FPGA pin-swap groups for route.json (parts.<ref>.flexible), generated from the package pinout file, the
    XDC and the board instead of written by hand: one flexible group per I/O bank and I/O standard; fixed: clock
    inputs on clock-capable pins (create_clock, or named like a clock), transceiver and reference-clock pins,
    configuration pins of the XDC's CONFIG_MODE (SPI flash D00-D03, FCS_B, EMCCLK, PUDC_B), VREF pins a bank needs,
    differential pairs, and the ports or nets matching critical (regexes; ask the user which nets are
    timing-critical). Returns flexible (the groups), decisions (every port: fixed or flexible, and why), reserved
    (free pins kept free), not_in_xdc (board nets on FPGA pins the XDC does not name), warnings and errors. Show the
    user the fixed pins and their reasons before a run.
    pinout: the package file. xdc: the constraints. board: the .kicad_pcb (recommended: the groups then name its
    nets and know the free pins; no KiCad needed). ref: the FPGA's reference (default: found by its balls).
    pairs: fixed | move (P on P pins, N on N; the router does not keep partners together, so check after).
    clocks: fixed | allow (other clock-capable pins of the same class in the bank). write_to: a route.json to merge
    the groups into (same-named groups keep their escape settings and bus: entries, and their fixed pins unless
    keep_fixed is false: a designer's fixed pin may have a routing reason no pin rule knows); written only without
    errors."""
    from .fpga.xdc import read_xdc
    from .fpga.groups import generate, merge
    if pairs not in ('fixed', 'move') or clocks not in ('fixed', 'allow'):
        raise ToolError('pairs: fixed or move; clocks: fixed or allow')
    pkg = _pinout(pinout)
    cons = read_xdc(_path(xdc, 'xdc'))
    pads, r = None, ref or 'U1'
    if board:
        from .fpga.board import fpga_pads
        try:
            r, pads = fpga_pads(_path(board, 'board'), pkg, ref)
        except ValueError as e:
            raise ToolError(str(e))
    res = generate(pkg, cons, pads, r, critical=critical or (), pairs=pairs, clocks=clocks)
    if write_to:
        dst = _path(write_to, 'write_to', must_exist=False)
        cfg = _read_json(dst, {}) if os.path.exists(dst) else {}
        cfg, res['changes'] = merge(cfg, res, keep_fixed=keep_fixed)
        if not res['errors']:
            with open(dst, 'w') as f:
                json.dump(cfg, f, indent=2); f.write('\n')
            res['written'] = dst
    return res


@mcp.tool(annotations=READ)
def fpga_pin_check(pinout: str, xdc: str, before: str | None = None, config: str | None = None) -> dict:
    """Check FPGA pin constraints against the package file, fast, before the vendor tool: every port on a real
    ball and no two on one, one VCCO per bank and standards the bank type (HR/HP) supports, VREF pins free where a
    bank needs them, clocks on clock-capable pins (single-ended on the P side), differential pairs on one pair,
    configuration pins untouched. before: the constraints before the pin swaps (then also: every move stays in its
    bank, transceivers and configuration pins unmoved). config: a route.json whose flexible groups' fixed pins must
    keep their ports. Returns ok, errors, warnings, moved. Vivado's pin check remains the final word."""
    from .fpga.xdc import read_xdc
    from .fpga.check import check
    pkg = _pinout(pinout)
    fixed = None
    if config:
        _, cfg, _ = _load_config(config)
        fixed = {b for pc in cfg.get('parts', {}).values() for g in pc.get('flexible', []) for b in g.get('fixed', [])}
    return check(pkg, read_xdc(_path(xdc, 'xdc')), read_xdc(_path(before, 'before')) if before else None, fixed=fixed)


# --- docs ----------------------------------------------------------------------------------------------------

@mcp.resource('pcb-router://docs/config', mime_type='text/markdown',
              description='The route.json reference: every key, its default and what it does')
def doc_config() -> str:
    return cli_extra.read_doc('config')


@mcp.resource('pcb-router://docs/llm-guide', mime_type='text/markdown',
              description='How to write route.json from the board facts with an LLM')
def doc_llm() -> str:
    return cli_extra.read_doc('llm')


@mcp.resource('pcb-router://docs/troubleshooting', mime_type='text/markdown',
              description='Reading a run (report, KiCad counts, pin swaps) and which config key to change for each reason a net is left')
def doc_troubleshooting() -> str:
    return cli_extra.read_doc('troubleshooting')


@mcp.resource('pcb-router://schema/route', mime_type='application/schema+json',
              description='The JSON schema of route.json')
def doc_schema() -> str:
    return cli_extra.read_doc('schema')


@mcp.prompt(description='Set up pcb-router for a board and route it, step by step with the user')
def route_board(board: str, constraints: str = '') -> str:
    return ('Route the KiCad board %s with pcb-router. %s'
            'Follow the loop in the server instructions: detect and plan, read pcb-router://docs/config, ask me what '
            'only I know (flexible and fixed pins, clock pins, bus layers), write_config until it is clean, show '
            'me explain_config, then run and poll run_status. Summarise get_report, explain each net that is still '
            'open (pcb-router://docs/troubleshooting has the fix per reason), and list the pin swaps and part moves I must carry back into the design.'
            % (board, ('The FPGA constraints are in %s. ' % constraints) if constraints else ''))


def main(argv=None):
    """pcb-router-mcp [--root DIR ...]: the same as `pcb-router mcp`"""
    import argparse
    ap = argparse.ArgumentParser(prog='pcb-router-mcp', description='pcb-router as an MCP server (stdio)')
    ap.add_argument('--root', action='append', default=[], help='only boards and configs under this folder (repeatable)')
    serve(roots=ap.parse_args(argv).root)


def serve(roots=None):
    ROOTS[:] = [os.path.abspath(os.path.expanduser(r)) for r in (roots or [])]
    mcp.run()

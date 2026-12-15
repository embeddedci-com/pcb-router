# boardedit.py : the board-change loop's helpers (docs/troubleshooting.md, section 4), for the CLI and the MCP
# server. Queries: viaspot (free spots for a via of a net), near (what is in a box). Edits, always written to a
# new file and never to a board KiCad has open: rip_drc, swap_footprint, move_part, swap_pin, add_via, add_track.
# Each edit appends a line to board-changes.jsonl next to the board it writes, the start of the change list.
# The work is done by edit_kicad.py in KiCad's python.
import json
import os
import re
import subprocess
import sys
import tempfile
import time

from . import kicad

HERE = os.path.dirname(os.path.abspath(__file__))
CHANGES = 'board-changes.jsonl'
# DRC violations whose tracks and vias rip_drc removes by default: copper that touches or crowds other copper
RIP_TYPES = ('shorting_items', 'clearance', 'hole_clearance', 'solder_mask_bridge', 'tracks_crossing',
             'copper_edge_clearance')


class EditError(Exception):
    pass


def lock_file(board):
    """the file KiCad keeps next to a board it has open"""
    d, n = os.path.split(os.path.abspath(board))
    return os.path.join(d, '~%s.lck' % n)


def open_in_kicad(board):
    return os.path.exists(lock_file(board))


def check_paths(board, out):
    """the rules for an edit: the input exists, the output is another file, and KiCad doesn't have it open"""
    if not os.path.exists(board):
        raise EditError('board not found: %s' % board)
    if os.path.exists(out) and os.path.samefile(board, out):
        raise EditError('write the edit to a copy (out must not be the input board %s): the input stays as it was' % board)
    if not out.endswith('.kicad_pcb'):
        raise EditError('out must be a .kicad_pcb file: %s' % out)
    if open_in_kicad(out):
        raise EditError('%s is open in KiCad (%s exists): close it there first, or write to another file' % (out, lock_file(out)))
    os.makedirs(os.path.dirname(os.path.abspath(out)) or '.', exist_ok=True)


def _kicad_python(cfg=None):
    try:
        return kicad.require_python(cfg)
    except SystemExit as e:
        raise EditError(str(e))


def _run(cmd, args, cfg=None, timeout=600):
    py = _kicad_python(cfg)
    with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as f:
        json.dump(args, f)
    try:
        r = subprocess.run([py, os.path.join(HERE, 'edit_kicad.py'), cmd, f.name], capture_output=True, text=True,
                           timeout=timeout)
    finally:
        os.unlink(f.name)
    lines = [l for l in r.stdout.splitlines() if l.startswith('{')]
    if r.returncode or not lines:
        err = [l for l in (r.stderr or '').splitlines() if l.strip() and 'create wxApp' not in l]
        raise EditError((err[-1] if err else 'edit_kicad %s failed (exit %d)' % (cmd, r.returncode)))
    return json.loads(lines[-1])


def _record(out, command, args, res):
    """one line per edit in board-changes.jsonl next to the board written"""
    p = os.path.join(os.path.dirname(os.path.abspath(out)), CHANGES)
    rec = {'time': time.strftime('%Y-%m-%dT%H:%M:%S'), 'command': command, 'input': args.get('board'),
           'output': out, 'args': {k: v for k, v in args.items() if k not in ('board', 'out')},
           'result': {k: v for k, v in res.items() if k != 'pads'}}
    with open(p, 'a') as f:
        f.write(json.dumps(rec) + '\n')
    res['change_log'] = p
    return res


def _box(box):
    x0, y0, x1, y1 = [float(v) for v in box]
    return [min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)]


def _cfg_via(cfg):
    """the via the stages place: fab.via, else the top-level via (load_edit_config resolves the rest), or None"""
    c = cfg or {}
    v = (c.get('fab') or {}).get('via') or c.get('via')
    return [float(x) for x in v] if v else None


def _neckdown(cfg, refs=None, clearance=0.1):
    rules = list((cfg or {}).get('neckdown') or [])
    if refs:
        rules.append({'refs': refs, 'clearance': clearance})
    return rules


# --- queries ---------------------------------------------------------------------------------------------------

def viaspot(board, net, box, via=None, pads_only=False, neckdown_refs=None, neck_clearance=0.1, cfg=None, top=12):
    """free spots for a through via of net in box [x0, y0, x1, y1] (mm), best first. A spot's margin is how far its
    via stays clear of the nearest copper beyond the clearance both nets' classes ask for (inside a neck-down region,
    the region's clearance); >= 0 is free. pads_only: tracks and vias don't count (a spot that is free once they are
    ripped). Rule areas that forbid vias and the board edge count too."""
    if not os.path.exists(board):
        raise EditError('board not found: %s' % board)
    box = _box(box)
    if (box[2] - box[0]) * (box[3] - box[1]) > 100:
        raise EditError('the box is %.0f mm2: give one of 100 mm2 or less, around the pad' % ((box[2] - box[0]) * (box[3] - box[1])))
    args = {'board': board, 'net': net, 'box': box, 'pads_only': pads_only, 'top': top,
            'neckdown': _neckdown(cfg, neckdown_refs, neck_clearance)}
    if via or _cfg_via(cfg):
        args['via'] = [float(v) for v in via] if via else _cfg_via(cfg)
    return _run('viaspot', args, cfg)


def near(board, box, cfg=None):
    """what is in box [x0, y0, x1, y1] (mm): tracks and vias (with their uuid), pads, parts (side, courtyard), zones,
    and rule areas with what they forbid"""
    if not os.path.exists(board):
        raise EditError('board not found: %s' % board)
    return _run('near', {'board': board, 'box': _box(box)}, cfg)


def decap_check(board, cfg=None):
    """is every decoupling cap at the power pin it serves (pcbroute/decap.py)? read-only"""
    from . import decap
    if not os.path.exists(board):
        raise EditError('board not found: %s' % board)
    facts = _run('decap_facts', {'board': board, 'cap_refs': decap.settings(cfg)['cap_refs']}, cfg)
    res = decap.check(facts, cfg)
    res['board'] = board
    return res


def layout_facts(board, cfg=None, fill=True):
    """what the layout rules check (edit_kicad.py layout_facts), zones filled"""
    if not os.path.exists(board):
        raise EditError('board not found: %s' % board)
    return _run('layout_facts', {'board': board, 'fill': fill}, cfg)


def layout_check(board, cfg=None):
    """the layout rules of pcbroute/layoutrules.py (route.json "layout_rules") on a board. read-only"""
    from . import layoutrules
    try:
        res = layoutrules.check(layout_facts(board, cfg), cfg)
    except ValueError as e:
        raise EditError(str(e))
    res['board'] = board
    return res


def em_check(board, cfg=None, nets=None):
    """the electrical report of a board (pcbroute/emaware.py): impedance, worst crosstalk and its aggressor, R,
    return-path breaks and loop area of every net of an `electrical` class, and of the nets matching `nets`.
    read-only"""
    from . import emaware, emodel
    from .nets import configure
    if not os.path.exists(board):
        raise EditError('board not found: %s' % board)
    s = emaware.settings(cfg) or emaware.settings({'electrical': {'classes': []}})
    b = _extract(board, cfg, filled=True)
    configure((cfg or {}).get('power_nets'), b, (cfg or {}).get('signal_nets') or [])
    rules = None
    pro = os.path.splitext(board)[0] + '.kicad_pro'
    if os.path.exists(pro):
        from .rules import Rules
        rules = Rules(pro)
    via = _cfg_via(cfg) or [0.35, 0.2]
    res = emaware.check_board(b, emodel.read_stackup(board), s, rules, nets, via_drill=via[1])
    res['board'] = board
    return res


def dfm(board, cfg=None):
    """the assembly DFM report (hygiene.dfm): pad gaps, vias near and in pads, tall parts at connectors, courtyards,
    fiducials, paste on exposed pads, by impact. read-only"""
    from . import hygiene
    try:
        res = hygiene.dfm(layout_facts(board, cfg), cfg)
    except ValueError as e:
        raise EditError(str(e))
    res['board'] = board
    return res


def fence(board, out=None, cfg=None):
    """ground via fences along the RF tracks (fence.py): the vias planned on board and, when out is given, written to a
    copy (zones refilled). Run KiCad's DRC on the result"""
    from . import fence as FN
    if out:
        check_paths(board, out)
    try:
        res = FN.plan(layout_facts(board, cfg), cfg)
    except ValueError as e:
        raise EditError(str(e))
    res['board'] = board
    if out and res['vias']:
        _copy_rules(board, out, _project(board, cfg))
        args = {'board': board, 'out': out, 'vias': res['vias']}
        r = _run('add_vias', args, cfg)
        res.update(out=out, warnings=r.get('warnings', []))
        _record(out, 'fence', {'board': board, 'out': out, 'vias': len(res['vias'])}, {'added': len(res['vias'])})
        res['change_log'] = os.path.join(os.path.dirname(os.path.abspath(out)), CHANGES)
    return res


# --- edits -----------------------------------------------------------------------------------------------------

def drc_json(board, cfg=None, timeout=900):
    """KiCad's DRC report of board (zones refilled, the board itself untouched) as a dict"""
    try:
        cli = kicad.require_cli(cfg)
    except SystemExit as e:
        raise EditError(str(e))
    td = tempfile.mkdtemp(prefix='pcbroute-drc-')
    out = os.path.join(td, 'drc.json')
    r = subprocess.run([cli, 'pcb', 'drc', '--format', 'json', '--severity-all', '--refill-zones', '-o', out, board],
                       capture_output=True, text=True, timeout=timeout)
    if not os.path.exists(out):
        raise EditError('KiCad DRC failed on %s: %s' % (board, (r.stderr or r.stdout).strip()[-400:]))
    d = json.load(open(out))
    os.remove(out); os.rmdir(td)
    return d


def drc_items(d, types=RIP_TYPES, refs=None):
    """uuids of the tracks and vias in the violations of these types; with refs, only violations that also name a
    pad of one of these parts"""
    pat = re.compile(r'\bof (%s)\b' % '|'.join(re.escape(r) for r in refs)) if refs else None
    ids, why = set(), {}
    for v in d.get('violations', []):
        if v.get('type') not in types:
            continue
        its = v.get('items', [])
        if pat and not any(pat.search(i.get('description', '')) for i in its):
            continue
        for i in its:
            if i.get('description', '').startswith(('Track', 'Via', 'Arc')):
                ids.add(i['uuid']); why.setdefault(i['uuid'], v['type'])
    return ids, why


def rip_drc(board, out, drc=None, types=None, refs=None, uuids=None, cfg=None):
    """remove the tracks and vias KiCad's DRC names (drc: a report from `kicad-cli pcb drc --format json`; without
    it the DRC runs here), in violations of these types (default RIP_TYPES), only those that involve a pad of refs if
    given; or exactly the uuids given. Writes out."""
    check_paths(board, out)
    if uuids:
        ids, why = set(uuids), {}
    else:
        d = json.load(open(drc)) if drc else drc_json(board, cfg)
        ids, why = drc_items(d, tuple(types or RIP_TYPES), refs)
    args = {'board': board, 'out': out, 'uuids': sorted(ids)}
    res = _run('rip', args, cfg)
    for g in res['ripped']:
        g['violation'] = why.get(g['uuid'])
    return _record(out, 'rip-drc', dict(args, types=list(types or RIP_TYPES), refs=refs), res)


def footprint_lib(spec):
    """(library folder, footprint name) for 'Lib:Name' (a library in KiCad's footprint folder, or a .pretty path) or
    a .kicad_mod file"""
    if spec.endswith('.kicad_mod'):
        if not os.path.exists(spec):
            raise EditError('footprint file not found: %s' % spec)
        return os.path.dirname(os.path.abspath(spec)), os.path.basename(spec)[:-len('.kicad_mod')]
    if ':' not in spec:
        raise EditError('give the footprint as Library:Name, path/to/lib.pretty:Name or a .kicad_mod file: %s' % spec)
    lib, name = spec.rsplit(':', 1)
    if os.path.isdir(lib):
        return os.path.abspath(lib), name
    for d in footprint_dirs():
        p = os.path.join(d, lib + '.pretty')
        if os.path.isdir(p):
            return p, name
    raise EditError('footprint library %s not found (looked in %s); give its .pretty folder' % (lib, ', '.join(footprint_dirs()) or 'nothing'))


def footprint_dirs():
    ds = [os.environ[k] for k in sorted(os.environ) if re.fullmatch(r'KICAD\d*_FOOTPRINT_DIR', k)]
    if sys.platform == 'darwin':
        ds.append(kicad.MAC + '/SharedSupport/footprints')
    elif sys.platform.startswith('win'):
        for r in (os.environ.get('ProgramFiles', r'C:\Program Files'),):
            ds += sorted((os.path.join(r, 'KiCad', v, 'share', 'kicad', 'footprints') for v in
                          (os.listdir(os.path.join(r, 'KiCad')) if os.path.isdir(os.path.join(r, 'KiCad')) else [])), reverse=True)
    else:
        ds += ['/usr/share/kicad/footprints', '/usr/local/share/kicad/footprints']
    return [d for d in ds if os.path.isdir(d)]


def _place(command, board, out, ref, footprint=None, at=None, by=None, rot=None, side=None, value=None, nets=None,
           rip_clashes=True, force=False, cfg=None):
    check_paths(board, out)
    if side not in (None, 'F', 'B'):
        raise EditError('side is F or B')
    args = {'board': board, 'out': out, 'ref': ref, 'footprint': footprint_lib(footprint) if footprint else None,
            'at': at, 'by': by, 'rot': rot, 'side': side, 'value': value, 'nets': nets or {}, 'force': force}
    res = _run('place', args, cfg)
    if rip_clashes:
        ids, why = drc_items(drc_json(out, cfg), refs=[ref])
        if ids:
            r2 = _run('rip', {'board': out, 'out': out, 'uuids': sorted(ids)}, cfg)
            for g in r2['ripped']:
                g['violation'] = why.get(g['uuid'])
            res['ripped_clashes'] = r2['ripped']
        else:
            res['ripped_clashes'] = []
    return _record(out, command, args, res)


def swap_footprint(board, out, ref, footprint, value=None, nets=None, at=None, rot=None, side=None, rip_clashes=True,
                   cfg=None):
    """replace ref's footprint (Library:Name, lib.pretty:Name or a .kicad_mod) keeping the net of each pad by number;
    nets {pad: net} for pads the old footprint didn't have (an exposed pad to GND, say). The copper on its old pads is
    ripped up to a branch or another part's pad; with rip_clashes the tracks and vias DRC then finds clashing with
    its new pads go too. Warns when the new courtyard is missing or smaller than the pads."""
    return _place('swap-footprint', board, out, ref, footprint, at=at, rot=rot, side=side, value=value, nets=nets,
                  rip_clashes=rip_clashes, cfg=cfg)


def move_part(board, out, ref, at=None, by=None, rot=None, side=None, rip_clashes=True, force=False, cfg=None):
    """move ref to at [x, y] or by [dx, dy] mm, turn it to rot degrees, or put it on side F / B (a flip, which moves
    can't do), ripping the copper on its pads; with rip_clashes, also what clashes with it at its new place"""
    if at is None and by is None and rot is None and side is None:
        raise EditError('say where: at, by, rot or side')
    return _place('move-part', board, out, ref, at=at, by=by, rot=rot, side=side, rip_clashes=rip_clashes, force=force, cfg=cfg)


def _bank(fn):
    m = re.search(r'_(\d+)$', fn or '')
    return m.group(1) if m else None


def swap_pin(board, out, ref, net, pin, exchange=False, cfg=None):
    """move net from its pad on ref to pad pin (a free one; exchange=True swaps the nets of the two pads), ripping the
    copper on both. The pin functions are returned: the schematic, the pin constraints (XDC or equivalent) and the
    gateware must follow the change."""
    check_paths(board, out)
    args = {'board': board, 'out': out, 'ref': ref, 'net': net, 'pin': str(pin), 'exchange': exchange}
    res = _run('swap_pin', args, cfg)
    m = res['moved'][0]
    if _bank(m['from_function']) != _bank(m['to_function']):
        res['warnings'].append('pin functions %s and %s look like different banks: check the I/O standard and voltage'
                               % (m['from_function'] or '?', m['to_function'] or '?'))
    res['follow_up'] = ('carry the swap into the schematic, the pin constraints (XDC or equivalent) and the gateware: %s'
                        % '; '.join('%s %s -> %s' % (x['net'], x['from'], x['to']) for x in res['moved']))
    return _record(out, 'swap-pin', args, res)


def add_via(board, out, net, at, via=None, layer=None, to=None, width=None, rip=False, cfg=None):
    """a through via of net at [x, y] (mm), and a stub to `to` on `layer` when given. A pad of another net within
    clearance refuses the spot; other nets' tracks and vias in the way refuse it too unless rip (they are removed, and
    the finish routes them again)."""
    check_paths(board, out)
    if to and not layer:
        raise EditError('a stub needs its layer')
    args = {'board': board, 'out': out, 'net': net, 'at': [float(v) for v in at], 'layer': layer,
            'to': [float(v) for v in to] if to else None, 'width': width, 'rip': rip}
    if via or _cfg_via(cfg):
        args['via'] = [float(v) for v in via] if via else _cfg_via(cfg)
    return _record(out, 'add-via', args, _run('add_via', args, cfg))


def add_track(board, out, net, layer, points, width=None, cfg=None):
    """a track of net along points [[x, y], ...] (mm) on layer, e.g. a short path on an inner layer. Nothing is
    checked here: run KiCad's DRC on the result."""
    check_paths(board, out)
    args = {'board': board, 'out': out, 'net': net, 'layer': layer, 'points': [[float(x), float(y)] for x, y in points],
            'width': width}
    return _record(out, 'add-track', args, _run('add_track', args, cfg))


def fill_zones(board, out=None, cfg=None):
    """refill every zone of board and save it (to out, else in place), keeping the .kicad_pro next to it"""
    out = out or board
    if open_in_kicad(out):
        raise EditError('%s is open in KiCad (%s exists): close it there first' % (out, lock_file(out)))
    return _run('fill_zones', {'board': board, 'out': out}, cfg)


# --- straighten ------------------------------------------------------------------------------------------------------

def _extract(board, cfg=None, filled=False):
    py = _kicad_python(cfg)
    with tempfile.TemporaryDirectory(prefix='pcbroute-st-') as td:
        bj = os.path.join(td, 'board.json')
        cmd = [py, os.path.join(HERE, 'extract.py'), board, bj]
        if filled:
            cmd.append('--filled')
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        if r.returncode or not os.path.exists(bj):
            raise EditError('reading %s failed: %s' % (board, (r.stderr or '').strip()[-400:]))
        with open(bj) as f:
            b = json.load(f)
    return b


def stubs(board, out=None, cfg=None, check_drc=True, locked=False):
    """track hygiene (stubs.py): pour stubs and open ends removed, ends beside a small pad extended to its centre,
    short leftovers removed, collinear runs merged. With out: written to a copy (zones refilled), and kept only
    when KiCad's DRC finds nothing more unconnected and no new violation (besides fewer dangling tracks)"""
    from . import stubs as ST
    if out:
        check_paths(board, out)
    facts = layout_facts(board, cfg)
    res = ST.plan(facts, cfg, locked=locked, keep_length=_length_nets(board, cfg, facts))
    res['board'] = board
    if not out or not (res['remove'] or res['add']):
        return res
    project = _project(board, cfg)
    _copy_rules(board, out, project)
    _run('straighten_apply', {'board': board, 'out': out, 'remove': res['remove'], 'add': res['add']}, cfg)
    res['out'] = out
    if check_drc:
        from . import kicad as K
        from .drc import STRICT, drc
        cli = K.require_cli(cfg or {})
        d0, d1 = drc(board, project, cli, force=STRICT), drc(out, project, cli, force=STRICT)
        if d0 is not None and d1 is not None:
            hard = lambda v: {k: n for k, n in v.items() if not k.startswith(SKIP_TYPES)}
            worse = [k for k, n in hard(d1['violations']).items() if n > hard(d0['violations']).get(k, 0)]
            if len(d1['unconnected']) > len(d0['unconnected']):
                worse.append('unconnected %d -> %d' % (len(d0['unconnected']), len(d1['unconnected'])))
            res['drc_before'], res['drc_after'] = d0['violations'], d1['violations']
            res['unconnected'] = [len(d0['unconnected']), len(d1['unconnected'])]
            if worse:
                os.remove(out)
                res['out'] = None
                res['refused'] = worse
                return res
    _record(out, 'stubs', {'board': board, 'out': out}, {k: len(v) for k, v in res.items()
                                                       if k in ('remove', 'add', 'stubs', 'kept', 'snapped', 'short', 'merged')})
    return res


def silk(board, out=None, cfg=None):
    """reference texts moved, shrunk or hidden so that the fab prints them, and user-facing parts' hidden
    references shown (silk.py). With out: written to a copy, with KiCad's silkscreen DRC counts before and after"""
    from . import silk as SK
    if out:
        check_paths(board, out)
    res = SK.plan(layout_facts(board, cfg, fill=False), cfg)
    res['board'] = board
    edits = res['moves'] + res['shown'] + res['hidden']
    if not out or not (edits or res['clip']):
        return res
    project = _project(board, cfg)
    _copy_rules(board, out, project)
    _run('set_silk', {'board': board, 'out': out, 'texts': edits, 'clip': res['clip'], 'fill': False}, cfg)
    res['out'] = out
    from . import kicad as K
    from .drc import STRICT, drc
    cli = K.require_cli(cfg or {})
    keys = ('silk_over_copper', 'silk_overlap', 'silk_edge_clearance', 'text_height', 'text_thickness')
    for tag, bd in (('drc_before', board), ('drc_after', out)):
        d = drc(bd, project, cli, force=STRICT)
        res[tag] = {k: (d or {}).get('violations', {}).get(k, 0) for k in keys} if d else None
    _record(out, 'silk', {'board': board, 'out': out}, {k: len(res[k]) for k in ('moves', 'shown', 'hidden', 'no_room', 'clip')})
    return res


def drc_gate(board, cfg=None):
    """the DRC gate (quality.gate) on any board: KiCad's DRC as the project sets it and with the strict profile"""
    from . import kicad
    from .drc import STRICT, drc, ignored
    from .quality import gate
    pro = _project(board, cfg)
    cli = kicad.require_cli(cfg or {})
    d = drc(board, pro, cli)
    if d is None:
        raise EditError('KiCad DRC failed on %s' % board)
    from .drc import counts
    summ = dict(counts(d), violations=d['violations'])
    options = dict((cfg or {}).get('drc_gate') or {})
    strict = drc(board, pro, cli, force=STRICT) if options.get('strict', True) else None
    from .drc import LAST_ERROR
    g = gate(summ, dict(cfg or {}, drc_gate=options), strict, ignored(pro), strict_error=LAST_ERROR)
    g['project_violations'] = d['violations']
    return g


def _project(board, cfg):
    own = os.path.splitext(board)[0] + '.kicad_pro'
    if os.path.exists(own):
        return own
    p = (cfg or {}).get('project')
    if p and os.path.exists(p):
        return p
    raise EditError('no KiCad project next to %s (%s): its net classes and rules are needed' % (board, own))


def _length_nets(board, cfg, facts):
    """{net: why} of the nets routed to a length that the tidy-up leaves as they are (straighten.excluded)"""
    from .straighten import excluded
    try:
        from .rules import Rules
        rules = Rules(_project(board, cfg), (cfg or {}).get('rules'))
    except Exception:
        rules = None
    nets = sorted({t['net'] for t in facts.get('tracks', []) if t.get('net')})
    return excluded({'shapes': {'_': [{'net': n} for n in nets]}}, cfg, rules)


def _copy_rules(board, out, project):
    """the project file and the custom rules (neck-down) next to the board written, for KiCad's DRC"""
    import shutil
    for src, ext in ((project, '.kicad_pro'), (os.path.splitext(board)[0] + '.kicad_dru', '.kicad_dru'),
                     (os.path.splitext(project)[0] + '.kicad_dru', '.kicad_dru')):
        dst = os.path.splitext(out)[0] + ext
        if src and os.path.exists(src) and not os.path.exists(dst):
            if ext == '.kicad_dru':
                from .neck import not_zones
                with open(src) as f, open(dst, 'w') as g:
                    g.write(not_zones(f.read()))
            else:
                shutil.copy(src, dst)


SKIP_TYPES = ('silk', 'lib_', 'text_', 'courtyards_overlap')


def _drc_counts(d):
    """(unconnected items per net, violations per (type, nets)) of a drc.drc() result"""
    import collections
    from .drc import item
    u = collections.Counter(x['net'] for x in d['unconnected'])
    v = collections.Counter()
    pos = {}
    for x in d['items']:
        if x['type'].startswith(SKIP_TYPES):
            continue
        its = [item(i) for i in x.get('items', [])]
        k = (x['type'], tuple(sorted({i.get('net', '') for i in its})))
        v[k] += 1
        pos.setdefault(k, []).extend((i['x'], i['y']) for i in its)
    upos = {}
    for x in d['unconnected']:
        upos.setdefault(x['net'], []).extend((i['x'], i['y']) for i in x['items'])
    return u, v, pos, upos


def _culprits(d0, d1, plan, near=1.0):
    """the changed nets that made the board worse, and whether anything worse is left unexplained"""
    from shapely.geometry import LineString, Point
    u0, v0, _, _ = _drc_counts(d0)
    u1, v1, pos, upos = _drc_counts(d1)
    changed = set(plan['nets'])
    out, where = set(), []
    for n in u1:
        if u1[n] > u0.get(n, 0):
            if n in changed:
                out.add(n)
            else:
                where += upos.get(n, [])
    for k in v1:
        if v1[k] > v0.get(k, 0):
            hit = set(k[1]) & changed
            if hit:
                out |= hit
            else:
                where += pos.get(k, [])
    lost = False
    if where:
        segs = [(t['net'], LineString([t['a'], t['b']])) for t in plan['add']]
        for x, y in where:
            hit = {n for n, g in segs if g.distance(Point(x, y)) <= near}
            out |= hit
            lost |= not hit
    return out, lost


def straighten(board, out, cfg=None, nets=None, check_drc=True, passes=2, locked=False, log=None):
    """fewer, straighter tracks (straighten.py), written to out; with check_drc, a net that gets less connected or
    adds a DRC violation is put back as it was. Returns the counts before and after and the nets changed"""
    from . import straighten as S
    from .drc import drc
    from .rules import Rules
    check_paths(board, out)
    log = log or (lambda *a: None)
    project = _project(board, cfg)
    R = Rules(project, (cfg or {}).get('rules'))
    cur = board
    b = _extract(cur, cfg)
    R.neck = (cfg or {}).get('neck_regions')
    if R.neck is None:
        from .neck import compile_regions
        R.neck = compile_regions(cfg or {}, b)
    before = S.stats(b)
    ref_areas = None
    if ((cfg or {}).get('layout_rules') or {}).get('reference'):
        # the plane fill next to each layer, as layout-check sees it: a straighter track stays as referenced
        from .layoutrules import reference_areas
        try:
            nets_all = sorted({s['net'] for ss in b['shapes'].values() for s in ss if s.get('net')})
            ref_areas = reference_areas(layout_facts(cur, cfg), cfg, R.netclass, nets_all)
        except Exception as e:
            log('straighten: no reference plane areas (%s)' % e)
    try:
        cli = kicad.require_cli(cfg) if check_drc else None
    except SystemExit as e:
        raise EditError(str(e))
    d0 = drc(cur, project, cli) if check_drc else None
    if check_drc and d0 is None:
        raise EditError('KiCad DRC failed on %s' % board)
    changed, kept_back, excluded, new_tracks = {}, {}, {}, []
    tmp = os.path.splitext(out)[0] + '.straighten-tmp.kicad_pcb'
    for k in range(passes):
        skip = set(kept_back)
        for attempt in range(4):
            p = S.plan(b, R, cfg, nets=nets, skip_nets=skip, locked=locked, ref_areas=ref_areas)
            excluded = p['excluded']
            if not p['nets']:
                break
            log('straighten pass %d: %d nets, %d segments -> %d' % (k + 1, len(p['nets']), sum(x['segments_before'] for x in p['nets'].values()),
                                                                    sum(x['segments_after'] for x in p['nets'].values())))
            _copy_rules(cur, tmp, project)
            _run('straighten_apply', {'board': cur, 'out': tmp, 'remove': p['remove'], 'add': p['add']}, cfg)
            if not check_drc:
                break
            d1 = drc(tmp, project, cli)
            if d1 is None:
                raise EditError('KiCad DRC failed on the straightened board')
            bad, lost = _culprits(d0, d1, p)
            if not bad and not lost:
                break
            if lost and not bad:
                log('straighten pass %d: the board got worse and no net explains it: pass dropped' % (k + 1))
                p = {'nets': {}}
                break
            for n in bad:
                kept_back[n] = 'DRC'
            skip |= bad
            log('straighten: put back %d nets that DRC found worse: %s' % (len(bad), ', '.join(sorted(n.split('/')[-1] for n in bad))))
            p = {'nets': {}}
        if not p['nets']:
            break
        nxt = os.path.splitext(out)[0] + '.straighten-%d.kicad_pcb' % (k + 1)
        os.replace(tmp, nxt); _copy_rules(cur, nxt, project)
        for n, x in p['nets'].items():
            c = changed.setdefault(n, {'segments_before': 0, 'segments_after': 0, 'length_before': 0.0, 'length_after': 0.0,
                                       'chamfered': 0})
            for f in c:
                c[f] = round(c[f] + x.get(f, 0), 3)
        new_tracks += [dict(t, k='seg', stage='straighten') for t in p['add']]
        cur = nxt
        if check_drc:
            d0 = d1
        b = _extract(cur, cfg)
    import shutil
    if cur == board:
        shutil.copy(board, out)
    else:
        os.replace(cur, out)
        for k in range(passes):
            q = os.path.splitext(out)[0] + '.straighten-%d.kicad_pcb' % (k + 1)
            if os.path.exists(q):
                os.remove(q)
    for ext in ('.kicad_pro', '.kicad_dru', '.kicad_prl'):
        for q in [os.path.splitext(out)[0] + '.straighten-%d' % (k + 1) + ext for k in range(passes)] + [os.path.splitext(tmp)[0] + ext]:
            if os.path.exists(q):
                os.remove(q)
    if os.path.exists(tmp):
        os.remove(tmp)
    _copy_rules(board, out, project)
    after = S.stats(_extract(out, cfg)) if changed else before
    res = {'board': board, 'out': out, 'before': before, 'after': after, 'nets_changed': len(changed),
           'chamfered': int(sum(c['chamfered'] for c in changed.values())),
           'changed': changed, 'kept_back': kept_back, 'excluded': excluded, 'added': new_tracks,
           'drc': None if not check_drc else {'unconnected': len(d0['unconnected']), 'violations': d0['violations']}}
    rec = _record(out, 'straighten', {'board': board, 'nets': nets, 'drc': check_drc, 'locked': locked if isinstance(locked, bool) else 'ours'},
                  {k: v for k, v in res.items() if k not in ('changed', 'excluded', 'added')})
    res['change_log'] = rec['change_log']
    return res

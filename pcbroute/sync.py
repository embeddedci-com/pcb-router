# sync.py : carry a routed copy into the real KiCad project (pcb-router sync, MCP sync): the board, its design
# rules and net classes, the pin swaps and part changes into the schematic and the pin constraints, net names, and
# a check of the result against the project as it was. Section 7 of docs/troubleshooting.md as one command.
#
# The project's files are backed up before anything is written; nothing is written while KiCad has the project
# open. Every step compares what is there (the schematic's netlist, the board's pads and parts), so it also carries
# swaps made by hand or by script, not only the router's assign.json.
import fnmatch
import glob
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET

from . import kicad
from .boardedit import EditError, _run

ORDER_FIELDS = ('LCSC', 'MPN', 'Manufacturer', 'Datasheet', 'JLCPCB', 'Mouser', 'DigiKey')
CLASS_FIELDS = ('clearance', 'track_width', 'via_diameter', 'via_drill', 'microvia_diameter', 'microvia_drill',
                'diff_pair_width', 'diff_pair_gap', 'diff_pair_via_gap')
NOISE = ('silk', 'lib_', 'text_', 'footprint_link', 'endpoint_off_grid')     # not a reason to fail a sync


# --- the project --------------------------------------------------------------------------------------------------

def project(d):
    """{'dir', 'pro', 'pcb', 'sch', 'sheets'} of the KiCad project in folder d"""
    d = os.path.abspath(d)
    if os.path.isfile(d) and d.endswith('.kicad_pro'):
        d = os.path.dirname(d)
    pros = sorted(glob.glob(os.path.join(d, '*.kicad_pro')))
    if len(pros) != 1:
        raise EditError('%s: %s' % (d, 'no KiCad project (.kicad_pro) in it' if not pros else
                                    'more than one project: %s; give the .kicad_pro' % ', '.join(map(os.path.basename, pros))))
    base = os.path.splitext(pros[0])[0]
    out = {'dir': d, 'pro': pros[0], 'pcb': base + '.kicad_pcb', 'sch': base + '.kicad_sch', 'name': os.path.basename(base)}
    for k in ('pcb', 'sch'):
        if not os.path.exists(out[k]):
            raise EditError('the project has no %s' % os.path.basename(out[k]))
    out['sheets'] = sorted(set([out['sch']] + glob.glob(os.path.join(d, '**', '*.kicad_sch'), recursive=True)))
    return out


def locks(d):
    """KiCad's lock files in the project folder (an open board, schematic or project)"""
    return sorted(glob.glob(os.path.join(d, '**', '~*.lck'), recursive=True) + glob.glob(os.path.join(d, '**', '*.lck'), recursive=True))


class Backup:
    """a copy of every project file before it is first written"""

    def __init__(self, root, d):
        self.root = root; self.dir = d; self.files = []

    def keep(self, path):
        if path in self.files:
            return
        rel = os.path.relpath(path, self.root)
        dst = os.path.join(self.dir, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if os.path.exists(path):
            shutil.copy2(path, dst)
        self.files.append(path)

    def write(self, path, text, mode='w'):
        self.keep(path)
        with open(path, mode) as f:
            f.write(text)


# --- KiCad's checks -----------------------------------------------------------------------------------------------

class _NoLitter:
    """kicad-cli writes the project's local settings (.kicad_prl) when it opens a project: take away one it made"""

    def __init__(self, path):
        self.prl = os.path.splitext(path)[0] + '.kicad_prl'

    def __enter__(self):
        self.had = os.path.exists(self.prl)

    def __exit__(self, *e):
        if not self.had and os.path.exists(self.prl):
            os.remove(self.prl)


def netlist(sch, cfg=None):
    """{(ref, pin): net} of the schematic (kicad-cli)"""
    with _NoLitter(sch):
        return _netlist(sch, cfg)


def _netlist(sch, cfg=None):
    cli = kicad.require_cli(cfg)
    td = tempfile.mkdtemp(prefix='pcbroute-sync-')
    x = os.path.join(td, 'n.xml')
    r = subprocess.run([cli, 'sch', 'export', 'netlist', '--format', 'kicadxml', '-o', x, sch], capture_output=True, text=True)
    if not os.path.exists(x):
        raise EditError('netlist export of %s failed: %s' % (sch, (r.stderr or r.stdout).strip()[-400:]))
    out = {}
    for n in ET.parse(x).getroot().iter('net'):
        for nd in n.iter('node'):
            out[(nd.get('ref'), nd.get('pin'))] = n.get('name')
    shutil.rmtree(td, ignore_errors=True)
    return out


def _counts(items, key='type'):
    c = {}
    for v in items:
        c[v[key]] = c.get(v[key], 0) + 1
    return c


def checks(p, cfg=None, parity=True):
    """KiCad's DRC with zones refilled (and schematic parity), the DRC of the fills stored in the file, and ERC:
    {'drc': {type: n}, 'unconnected': n, 'parity': {type: n}, 'stored': {type: n}, 'stored_unconnected': n,
    'erc': {type: n}, 'parity_list': [...]}"""
    with _NoLitter(p['pcb']):
        return _checks(p, cfg, parity)


def _checks(p, cfg=None, parity=True):
    cli = kicad.require_cli(cfg)
    td = tempfile.mkdtemp(prefix='pcbroute-sync-')
    out = {}
    try:
        for tag, extra in (('refill', ['--refill-zones'] + (['--schematic-parity'] if parity else [])), ('stored', [])):
            j = os.path.join(td, tag + '.json')
            r = subprocess.run([cli, 'pcb', 'drc', '--format', 'json', '--severity-all', '-o', j] + extra + [p['pcb']],
                               capture_output=True, text=True, timeout=1800)
            if not os.path.exists(j):
                raise EditError('KiCad DRC failed on %s: %s' % (p['pcb'], (r.stderr or r.stdout).strip()[-400:]))
            d = json.load(open(j))
            if tag == 'refill':
                out['drc'] = _counts(d.get('violations', [])); out['unconnected'] = len(d.get('unconnected_items', []))
                out['parity'] = _counts(d.get('schematic_parity', []))
                out['parity_list'] = [{'type': v['type'], 'what': v.get('description', ''),
                                       'items': [i.get('description', '') for i in v.get('items', [])]}
                                      for v in d.get('schematic_parity', [])][:200]
                out['drc_list'] = [{'type': v['type'], 'items': [i.get('description', '') for i in v.get('items', [])]}
                                   for v in d.get('violations', []) if not v['type'].startswith(NOISE)][:200]
            else:
                out['stored'] = _counts(d.get('violations', [])); out['stored_unconnected'] = len(d.get('unconnected_items', []))
        j = os.path.join(td, 'erc.json')
        diagnostic = ''
        try:
            r = subprocess.run([cli, 'sch', 'erc', '--format', 'json', '--severity-all', '-o', j, p['sch']],
                               capture_output=True, text=True, timeout=900)
            diagnostic = (r.stderr or r.stdout or '').strip()[-400:]
            if r.returncode or not os.path.isfile(j):
                raise ValueError('exit %d, no usable report' % r.returncode)
            with open(j) as f:
                d = json.load(f)
            if not isinstance(d, dict) or not isinstance(d.get('sheets'), list):
                raise ValueError('invalid ERC report')
            out['erc'] = _counts([v for sheet in d['sheets'] for v in sheet['violations']])
        except (OSError, subprocess.TimeoutExpired, ValueError, TypeError, KeyError) as e:
            out['erc'] = None
            out['erc_error'] = ('%s %s' % (e, diagnostic)).strip()
    finally:
        shutil.rmtree(td, ignore_errors=True)
    return out


def new_problems(before, after):
    """[(check, type, before, after)] where a count rose; noise (silk, library, off-grid) apart"""
    out = []
    for label, result in (('baseline', before), ('final', after)):
        if result.get('erc') is None:
            out.append(('erc', label + ' check unavailable', 0, 1))
    for k in ('drc', 'stored', 'parity', 'erc'):
        if k == 'erc' and (before.get(k) is None or after.get(k) is None):
            continue
        b, a = before.get(k) or {}, after.get(k) or {}
        for t in sorted(set(a)):
            if a[t] > b.get(t, 0):
                out.append((k, t, b.get(t, 0), a[t]))
    for k in ('unconnected', 'stored_unconnected'):
        if after.get(k, 0) > before.get(k, 0):
            out.append((k, 'unconnected_items', before.get(k, 0), after[k]))
    return out


def failing(problems):
    return [x for x in problems if not x[1].startswith(NOISE)]


# --- net classes --------------------------------------------------------------------------------------------------

def _class_of(ns, net):
    a = ns.get('netclass_assignments') or {}
    if isinstance(a, dict) and net in a:
        v = a[net]
        return v if isinstance(v, str) else (v[0] if v else 'Default')
    for p in ns.get('netclass_patterns') or []:
        if fnmatch.fnmatchcase(net, p.get('pattern', '')) or fnmatch.fnmatchcase(net.split('/')[-1], p.get('pattern', '')):
            return p['netclass']
    return 'Default'


def netclass_diff(mine, routed, nets):
    """differences between the project's net settings and the routing project's: classes with other values,
    classes only one side has, nets in another class"""
    mc = {c['name']: c for c in mine.get('classes', [])}
    rc = {c['name']: c for c in routed.get('classes', [])}
    values = []
    for n in sorted(set(mc) & set(rc)):
        for f in CLASS_FIELDS:
            if f in mc[n] or f in rc[n]:
                a, b = mc[n].get(f), rc[n].get(f)
                if a != b and not (a is not None and b is not None and abs(float(a) - float(b)) < 1e-9):
                    values.append({'class': n, 'field': f, 'project': a, 'routed': b})
    moved = []
    for net in sorted(nets):
        a, b = _class_of(mine, net), _class_of(routed, net)
        if a != b:
            moved.append({'net': net, 'project': a, 'routed': b})
    return {'values': values, 'only_routed': sorted(set(rc) - set(mc)), 'only_project': sorted(set(mc) - set(rc)), 'moved': moved}


# --- names --------------------------------------------------------------------------------------------------------

def escape(net):
    """a netlist name as the board spells it: '/' inside an unconnected-(...) name is {slash}"""
    m = re.match(r'^(unconnected-\()(.*)(\))$', net or '')
    return m.group(1) + m.group(2).replace('/', '{slash}') + m.group(3) if m else net


def unescape(net):
    return (net or '').replace('{slash}', '/')


def free(net):
    return not net or net.startswith('unconnected-(')


def pin_moves(board_fps, nl):
    """{(ref, pin): (schematic net, board net)} where the board put another net on a pin (None: no net)"""
    out = {}
    for f in board_fps:
        for pad, bn in f['pads'].items():
            k = (f['ref'], pad)
            if k not in nl:
                continue
            sn = nl[k]
            if unescape(bn) == sn or (free(bn) and free(sn)):
                continue
            out[k] = (None if free(sn) else sn, None if free(bn) else unescape(bn))
    return out


def _fp_tables(p):
    """the footprint library nicknames the project can resolve: its own fp-lib-table and KiCad's global one, with
    the tables a table names (KiCad 10's global table points at the stock one)"""
    names, seen = set(), set()
    home = os.path.expanduser('~')

    def read(t, depth=0):
        t = os.path.expandvars(t.replace('${KIPRJMOD}', p['dir']))
        if t in seen or depth > 4 or not os.path.isfile(t):
            return
        seen.add(t)
        for m in re.finditer(r'\(lib\s+\(name\s+"?([^")]+?)"?\)\s*\(type\s+"?([^")]+?)"?\)\s*\(uri\s+"?([^")]+?)"?\)', open(t).read()):
            if m.group(2).lower() == 'table':
                read(m.group(3), depth + 1)
            else:
                names.add(m.group(1))
    for t in [os.path.join(p['dir'], 'fp-lib-table')] + glob.glob(os.path.join(home, 'Library', 'Preferences', 'kicad', '*', 'fp-lib-table')) + \
            glob.glob(os.path.join(home, '.config', 'kicad', '*', 'fp-lib-table')) + \
            glob.glob(os.path.join(os.environ.get('APPDATA', home), 'kicad', '*', 'fp-lib-table')):
        read(t)
    return names


def _add_lib(p, bk, lib):
    t = os.path.join(p['dir'], 'fp-lib-table')
    entry = '  (lib (name "%s")(type "KiCad")(uri "${KIPRJMOD}/%s.pretty")(options "")(descr "pcb-router sync"))\n' % (lib, lib)
    if os.path.exists(t):
        s = open(t).read()
        if re.search(r'\(name\s+"?%s"?\)' % re.escape(lib), s):
            return False
        i = s.rstrip().rfind(')')
        bk.write(t, s[:i] + entry + s[i:])
    else:
        bk.write(t, '(fp_lib_table\n  (version 7)\n' + entry + ')\n')
    return True


# --- the sync -----------------------------------------------------------------------------------------------------

def sync(routed, project_dir, xdc=None, xdc_ref=None, netclasses='keep', lib=None, dry_run=False, validate=True,
         cfg=None, log=None, pinout=None):
    """carry routed (a routed .kicad_pcb, with its .kicad_pro / .kicad_dru / assign.json next to it) into the
    project in project_dir. Returns the report (also written as sync-report.md / sync.json next to routed).
    pinout: the FPGA's package file (xc7a35tcsg325pkg.txt): the updated constraints are checked against it
    (banks, VCCO, clocks, pairs, configuration pins) and nothing is written when that check fails"""
    if pinout and not xdc:
        raise EditError('a package pinout checks the constraints file: give it too (--xdc)')
    from .schematic import Sheet, carry_pins, set_fields
    log = log or (lambda *a: None)
    routed = os.path.abspath(routed)
    if not os.path.exists(routed):
        raise EditError('routed board not found: %s' % routed)
    p = project(project_dir)
    if os.path.samefile(routed, p['pcb']):
        raise EditError('the routed board is the project\'s own board: give the routed copy')
    lk = locks(p['dir'])
    if lk:
        raise EditError('KiCad has the project open (%s): close it first' % ', '.join(os.path.relpath(x, p['dir']) for x in lk))
    rdir = os.path.dirname(routed)
    stamp = time.strftime('%Y%m%d-%H%M%S')
    bk = Backup(p['dir'], os.path.join(rdir, 'sync-backup-' + stamp))
    rep = {'routed': routed, 'project': p['dir'], 'dry_run': dry_run, 'backup': bk.dir, 'steps': [], 'todo': []}

    # 1. the baseline
    if validate:
        log('sync: checking the project as it is (DRC, parity, ERC)')
        rep['baseline'] = checks(p, cfg)
        if rep['baseline'].get('erc') is None:
            raise EditError('KiCad baseline ERC failed before sync: ' + rep['baseline'].get('erc_error', 'no report'))
    # 2. what differs: the board's parts and pads against the schematic's netlist
    nl = netlist(p['sch'], cfg)
    facts = _run('sync_facts', {'board': routed}, cfg)
    fps = facts['footprints']
    moves = pin_moves(fps, nl)
    assign = {}
    aj = os.path.join(rdir, 'assign.json')
    if os.path.exists(aj):
        for ref, m in json.load(open(aj)).items():
            for pin in m:
                assign[(ref, str(pin))] = True
    sheets = {os.path.relpath(f, p['dir']): Sheet(os.path.relpath(f, p['dir']), open(f).read()) for f in p['sheets']}
    # 3. pin swaps into the schematic
    texts, carried, failed = carry_pins(sheets, moves, log)
    for c in carried:
        c['source'] = 'assign.json' if (c['ref'], c['pin']) in assign else 'board'
    rep['pins'] = {'carried': carried, 'failed': failed}
    # 4. part fields: Footprint, Value and the order fields, from the board
    exports, models, want = [], {}, {}
    known = _fp_tables(p)
    libname = lib or p['name']
    sch_fp = {}
    for sh in sheets.values():
        for sym in sh.symbols:
            from .schematic import refs_of
            props = {q[1]: q[2] for q in sym.find('property')}
            for r in refs_of(sym):
                sch_fp[r] = props
    for f in fps:
        props = sch_fp.get(f['ref'])
        if props is None or not f['path']:
            continue
        fpid = f['fpid']
        nick, _, name = fpid.partition(':')
        changed = fpid != props.get('Footprint', '') or f['value'] != props.get('Value', '')
        if changed and (not nick or nick not in known):
            # a footprint from outside the libraries the project knows: into the project's own library
            exports.append({'ref': f['ref'], 'lib': libname, 'name': name or nick, 'lib_dir': os.path.join(p['dir'], libname + '.pretty')})
            fpid = '%s:%s' % (libname, name or nick)
            mp = {}
            for m in f['models']:
                if m and not m.startswith('${') and os.path.isabs(m) and os.path.exists(m):
                    dst = os.path.join(p['dir'], libname + '.3dshapes', os.path.basename(m))
                    mp[m] = '${KIPRJMOD}/%s.3dshapes/%s' % (libname, os.path.basename(m))
                    if not dry_run:
                        os.makedirs(os.path.dirname(dst), exist_ok=True); bk.keep(dst); shutil.copy2(m, dst)
            if mp:
                models[f['ref']] = mp
        w = {}
        if fpid != props.get('Footprint', ''):
            w['Footprint'] = fpid
        if f['value'] != props.get('Value', ''):
            w['Value'] = f['value']
        for k, v in f['fields'].items():
            if v and (k in props or k in ORDER_FIELDS) and props.get(k) != v and k not in ('Description',):
                w[k] = v
        if w:
            want[f['ref']] = w
    for name, t in texts.items():
        sheets[name] = Sheet(name, t)
    ftexts, fields = set_fields(sheets, want)
    texts.update(ftexts)
    rep['parts'] = {'fields': fields, 'library': exports, 'models': models}
    # 5. constraints (XDC): a moved net's PACKAGE_PIN follows it
    rep['xdc'] = None
    if xdc:
        refs = {}
        for c in carried:
            refs[c['ref']] = refs.get(c['ref'], 0) + 1
        ref = xdc_ref or (max(refs, key=refs.get) if refs else None)
        old_pin = {c['old']: c['pin'] for c in carried if c['ref'] == ref and c['old']}
        new_pin = {c['new']: c['pin'] for c in carried if c['ref'] == ref and c['new']}
        move = {old_pin[n]: new_pin[n] for n in old_pin if n in new_pin and old_pin[n] != new_pin[n]}
        s = open(xdc).read()
        n = [0]

        def sub(m):
            if m.group(2) in move:
                n[0] += 1
                return m.group(1) + move[m.group(2)]
            return m.group(0)
        s2 = re.sub(r'(PACKAGE_PIN\s+\{?)([A-Za-z]*\d+)\b', sub, s)
        rep['xdc'] = {'file': xdc, 'ref': ref, 'pins_moved': n[0], 'map': move,
                      'not_found': sorted(set(move) - set(re.findall(r'PACKAGE_PIN\s+\{?([A-Za-z]*\d+)\b', s)))}
        if pinout:
            rep['xdc']['pin_check'] = xdc_pin_check(pinout, s, s2, xdc)
            if not rep['xdc']['pin_check']['ok']:
                rep['ok'] = False
                if not dry_run:
                    rep['steps'].append('nothing written: the FPGA pin check of the new constraints failed')
                    return _report(rep, rdir)
        if s2 != s and not dry_run:
            bk.write(os.path.abspath(xdc), s2)
    # 6. net classes and design rules
    rpro = os.path.splitext(routed)[0] + '.kicad_pro'
    mine = json.load(open(p['pro']))
    rep['netclasses'] = None
    if os.path.exists(rpro):
        theirs = json.load(open(rpro))
        nets = {n for n in facts['nets']}
        diff = netclass_diff(mine.get('net_settings', {}), theirs.get('net_settings', {}), nets)
        rep['netclasses'] = dict(diff, mode=netclasses)
        ns = mine.setdefault('net_settings', {})
        if netclasses == 'routed':
            for k in ('classes', 'netclass_patterns', 'netclass_assignments'):
                if k in theirs.get('net_settings', {}):
                    ns[k] = theirs['net_settings'][k]
        else:
            have = {c['name'] for c in ns.get('classes', [])}
            ns.setdefault('classes', []).extend(c for c in theirs.get('net_settings', {}).get('classes', []) if c['name'] not in have)
    rdru = os.path.splitext(routed)[0] + '.kicad_dru'
    pdru = os.path.splitext(p['pro'])[0] + '.kicad_dru'
    rep['rules'] = None
    if os.path.exists(rdru):
        from .neck import not_zones
        theirs = re.findall(r'\(rule "pcbroute[^"]*".*?\n(?=\(rule |\Z)', not_zones(open(rdru).read()) + '\n', flags=re.S)
        cur = open(pdru).read() if os.path.exists(pdru) else '(version 1)\n'
        kept = re.sub(r'\(rule "pcbroute[^"]*".*?\n(?=\(rule |\Z)', '', cur + ('\n' if not cur.endswith('\n') else ''), flags=re.S)
        new = kept.rstrip('\n') + '\n' + ''.join(theirs)
        rep['rules'] = {'file': pdru, 'pcbroute_rules': len(theirs)}
        if not dry_run:
            bk.write(pdru, new)
    if dry_run:
        rep['steps'].append('dry run: nothing written')
        return _report(rep, rdir)
    # 7. write: schematic, board (with the project's own .kicad_pro kept), library, names
    for name, t in texts.items():
        bk.write(os.path.join(p['dir'], name), t)
    bk.keep(p['pcb']); bk.keep(p['pro'])
    pro_bytes = open(p['pro'], 'rb').read()
    shutil.copy2(routed, p['pcb'])
    nl2 = netlist(p['sch'], cfg)
    # stale unconnected-(...) names: the schematic's name, spelled as the board spells it
    pads, rename = [], {}
    byname = {}
    for f in fps:
        for pad, bn in f['pads'].items():
            sn = nl2.get((f['ref'], pad))
            if sn is None or unescape(bn) == sn:
                continue
            if free(bn) or free(sn):
                pads.append({'ref': f['ref'], 'pad': pad, 'net': escape(sn), 'was': bn})
                byname.setdefault(bn, set()).add(escape(sn))
    bnets = {}
    for f in fps:
        for pad, bn in f['pads'].items():
            bnets.setdefault(bn, []).append((f['ref'], pad))
    for old, news in byname.items():
        if len(news) == 1 and old and len([x for x in pads if x['was'] == old]) == len(bnets.get(old, [])):
            rename[old] = next(iter(news))
    single = [x for x in pads if x['was'] not in rename]
    if exports:
        _add_lib(p, bk, libname)
    r = _run('sync_board', {'board': p['pcb'], 'out': p['pcb'], 'export': exports, 'models': models, 'rename': rename,
                            'pads': [{'ref': x['ref'], 'pad': x['pad'], 'net': x['net']} for x in single]}, cfg)
    open(p['pro'], 'wb').write(pro_bytes)
    rep['names'] = {'renamed': rename, 'pads': single}
    # the project file: the net classes chosen above (the board save left it as it was)
    if rep['netclasses'] is not None:
        bk.write(p['pro'], json.dumps(mine, indent=2) + '\n')
    rep['steps'].append('board copied with its zones filled and saved (%s)' % os.path.basename(p['pcb']))
    # 8. the check against the baseline
    if validate:
        log('sync: checking the result (DRC refilled and as stored, parity, ERC)')
        rep['after'] = checks(p, cfg)
        rep['new'] = new_problems(rep['baseline'], rep['after'])
        rep['failures'] = failing(rep['new'])
        if (rep['after'].get('stored_unconnected', 0) > rep['after'].get('unconnected', 0)) or \
                sum(n for t, n in (rep['after'].get('stored') or {}).items() if not t.startswith(NOISE)) > \
                sum(n for t, n in (rep['after'].get('drc') or {}).items() if not t.startswith(NOISE)):
            rep['failures'].append(('stored', 'zone fill out of date', 0, 1))
    rep['ok'] = not rep.get('failures') and not failed
    rep['backed_up'] = [os.path.relpath(f, p['dir']) for f in bk.files]
    return _report(rep, rdir)


def xdc_pin_check(pinout, old_text, new_text, xdc=None):
    """the FPGA pin check (pcbroute.fpga.check) of constraints new_text against old_text"""
    from .fpga.pinout import read_pinout, UnsupportedPinout
    from .fpga.xdc import parse_xdc
    from .fpga.check import check
    try:
        pkg = read_pinout(pinout)
    except (OSError, UnsupportedPinout) as e:
        raise EditError(str(e))
    r = check(pkg, parse_xdc(new_text, xdc), parse_xdc(old_text, xdc))
    return {'pinout': pinout, 'ok': r['ok'], 'errors': r['errors'], 'warnings': r['warnings'], 'moved': len(r['moved'])}


def _report(rep, rdir):
    todo = []
    if rep.get('pins', {}).get('carried'):
        todo += ['run the FPGA vendor tool\'s pin check on the new constraints (user IO, one IO standard per bank, clocks on '
                 'clock-capable pins)', 'change the gateware for the moved pins']
        if not rep.get('xdc'):
            todo.append('update the pin constraints (no constraints file given: --xdc)')
    pc = (rep.get('xdc') or {}).get('pin_check')
    if pc and not pc['ok']:
        todo.insert(0, 'fix the pin constraints: the FPGA pin check failed (see the report); nothing was written')
    if rep.get('pins', {}).get('failed'):
        todo.append('carry the pins listed as not carried by hand')
    if rep.get('parts', {}).get('fields'):
        todo.append('export the BOM and the placement file again')
    nc = rep.get('netclasses') or {}
    if nc.get('values') or nc.get('moved'):
        todo.append('decide the net class differences (kept: %s)' % ('the routing project\'s' if nc.get('mode') == 'routed' else 'yours'))
    rep['todo'] = todo
    json.dump(rep, open(os.path.join(rdir, 'sync.json'), 'w'), indent=1, default=str)
    open(os.path.join(rdir, 'sync-report.md'), 'w').write('\n'.join(report_md(rep)) + '\n')
    rep['report'] = os.path.join(rdir, 'sync-report.md')
    return rep


def report_md(rep):
    L = ['# Sync of the routed board into the project', '', '- routed: `%s`' % rep['routed'], '- project: `%s`' % rep['project']]
    if rep.get('dry_run'):
        L.append('- **dry run**: nothing was written')
    else:
        L.append('- backup of every file changed: `%s` (%s)' % (rep['backup'], ', '.join(rep.get('backed_up', []))))
    if 'ok' in rep:
        L.append('- result: **%s**' % ('OK' if rep['ok'] else 'look at the failures below'))
    pins = rep.get('pins') or {}
    L += ['', '## Pin swaps carried into the schematic', '']
    if pins.get('carried'):
        L += ['| part | pin | was | now | sheet | from |', '|---|---|---|---|---|---|']
        for c in pins['carried']:
            L.append('| %s | %s | %s | %s | %s | %s |' % (c['ref'], c['pin'], c['old'] or '(free)', c['new'] or '(free)', c['sheet'], c['source']))
    else:
        L.append('None.')
    for f in pins.get('failed', []):
        L.append('- **not carried**: %s.%s %s -> %s: %s' % (f['ref'], f['pin'], f['old'], f['new'], f['why']))
    x = rep.get('xdc')
    if x:
        L += ['', 'Constraints `%s` (%s): %d PACKAGE_PIN lines moved%s' % (x['file'], x['ref'], x['pins_moved'],
                                                                          '; pins not in the file: ' + ', '.join(x['not_found']) if x['not_found'] else '')]
    pc = (x or {}).get('pin_check')
    if pc:
        L += ['', 'FPGA pin check against `%s`: **%s** (%d ports moved; banks, VCCO, VREF, clocks on clock-capable pins, pairs, '
              'configuration pins)' % (pc['pinout'], 'OK' if pc['ok'] else 'failed', pc['moved'])]
        L += ['- **%s**' % e for e in pc['errors']] + ['- %s' % w for w in pc['warnings']]
    parts = rep.get('parts') or {}
    L += ['', '## Part changes', '']
    for c in parts.get('fields', []):
        L.append('- %s %s: %s -> %s' % (c['ref'], c['field'], c['old'] if c['old'] is not None else '(none)', c['new']))
    for e in parts.get('library', []):
        L.append('- %s: footprint saved into the project library as %s:%s' % (e['ref'], e['lib'], e['name']))
    for ref, mp in (parts.get('models') or {}).items():
        for a, b in mp.items():
            L.append('- %s: 3D model %s -> %s' % (ref, a, b))
    if not (parts.get('fields') or parts.get('library')):
        L.append('None.')
    nm = rep.get('names') or {}
    if nm.get('renamed') or nm.get('pads'):
        L += ['', '## Net names', '']
        for a, b in (nm.get('renamed') or {}).items():
            L.append('- %s -> %s' % (a, b))
        for x in nm.get('pads') or []:
            L.append('- %s.%s: %s -> %s' % (x['ref'], x['pad'], x['was'] or '(none)', x['net']))
    nc = rep.get('netclasses')
    if nc:
        L += ['', '## Net classes (kept: %s)' % ('the routing project\'s' if nc['mode'] == 'routed' else 'the project\'s own'), '']
        for v in nc['values']:
            L.append('- %s %s: project %s, routing project %s' % (v['class'], v['field'], v['project'], v['routed']))
        if nc['only_routed']:
            L.append('- classes only the routing project has (%s): %s' % ('taken' if nc['mode'] == 'routed' else 'added', ', '.join(nc['only_routed'])))
        for m in nc['moved'][:60]:
            L.append('- **conflict**: %s is in %s in the project, %s in the routing project' % (m['net'], m['project'], m['routed']))
        if not (nc['values'] or nc['only_routed'] or nc['moved']):
            L.append('The same.')
    if rep.get('rules'):
        L += ['', 'Design rules: %d pcb-router rules (neck-down) in `%s`' % (rep['rules']['pcbroute_rules'], rep['rules']['file'])]
    if rep.get('after'):
        b, a = rep['baseline'], rep['after']
        L += ['', '## Checks: before -> after', '', '| check | before | after |', '|---|---|---|']
        s = lambda d: sum((d or {}).values())
        L.append('| DRC, zones refilled: violations | %d | %d |' % (s(b['drc']), s(a['drc'])))
        L.append('| DRC, zones refilled: unconnected | %d | %d |' % (b['unconnected'], a['unconnected']))
        L.append('| DRC of the stored zone fills: violations | %d | %d |' % (s(b['stored']), s(a['stored'])))
        L.append('| schematic parity | %d | %d |' % (s(b['parity']), s(a['parity'])))
        L.append('| ERC | %s | %s |' % (s(b['erc']) if b['erc'] is not None else '-', s(a['erc']) if a['erc'] is not None else '-'))
        if a.get('erc_error'):
            L += ['', 'Final ERC failed. ' + a['erc_error']]
        L += ['', 'New problems (counts that rose; silk, library and off-grid warnings are not failures):', '']
        for k, t, x, y in rep.get('new', []):
            L.append('- %s%s %s: %d -> %d' % ('**' if not t.startswith(NOISE) else '', k, t, x, y) + ('**' if not t.startswith(NOISE) else ''))
        if not rep.get('new'):
            L.append('None.')
        for v in (a.get('parity_list') or [])[:30]:
            L.append('- parity: %s %s' % (v['type'], '; '.join(v['items'])))
    if rep.get('todo'):
        L += ['', '## Still to do', ''] + ['- ' + t for t in rep['todo']]
    return L

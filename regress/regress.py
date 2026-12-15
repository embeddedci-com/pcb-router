# regress.py : route a set of real boards with their routing stripped and compare with a stored baseline.
#
#   python regress/regress.py list                        # the cases, their source and licence
#   python regress/regress.py fetch [--only a,b]          # download the boards at their pinned commits
#   python regress/regress.py run [--only a,b] [--tier quick] [--jobs 8] [--update-baseline]
#   python regress/regress.py table                       # results.md again from the last run
#
# A case is a JSON file in regress/cases/ (or in the folders of --cases / PCB_ROUTER_REGRESS_CASES, for boards
# that must stay private). Each board is fetched at a pinned commit (never committed here), its tracks, vias and
# zone fills are removed (placement, zones and rules stay), and pcb-router routes it with a fixed config. The
# metrics come from KiCad's DRC and the board file itself, the same way for our result, the stripped input and the
# original human routing: unconnected items, DRC errors and warnings by type, via count, track length, run time,
# and the layout-rule / DFM findings when the router has those commands.
#
# The baseline (baseline.json next to the cases) holds the last accepted metrics; a run compares with it and exits
# 1 when a case got worse beyond the tolerances. --update-baseline writes the run's metrics as the new baseline.
import argparse, collections, copy, datetime, glob, hashlib, json, math, os, platform, re, shutil, subprocess, sys, time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
from pcbroute import sexpr  # noqa: E402

SRC = [ROOT]        # the pcb-router checkout the router runs from (--src): `python -m pcbroute` there

KICAD_CLI = os.environ.get('KICAD_CLI') or next(
    (p for p in ('/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli', '/usr/bin/kicad-cli', '/usr/local/bin/kicad-cli')
     if os.path.exists(p)), shutil.which('kicad-cli') or 'kicad-cli')
WORK = os.environ.get('PCB_ROUTER_REGRESS_WORK') or os.path.join(HERE, 'work')
CACHE = os.environ.get('PCB_ROUTER_REGRESS_CACHE') or os.path.join(os.path.expanduser('~'), '.cache', 'pcb-router-regress')

# How much worse a metric may get before it counts as a regression: (absolute, relative); a change counts when it is
# larger than both. A case may override any of them under "tolerances".
TOLERANCES = {
    'unconnected': (0, 0.0),        # any unconnected item more
    'drc_errors': (0, 0.0),         # any DRC error more (all types together; a new type is always listed)
    'drc_warnings': (2, 0.10),
    'vias': (2, 0.10),
    'length_mm': (5.0, 0.05),
    'runtime_s': (30.0, 0.50),
    'layout_errors': (0, 0.0),
    'dfm_blocking': (0, 0.0),
    'dfm_risk': (2, 0.10),
}
LOWER_IS_BETTER = list(TOLERANCES)

# DRC items that depend on the machine (which footprint libraries are installed), not on the board: left out
IGNORE_DRC = ('lib_footprint_issues', 'lib_footprint_mismatch')

# the route.json every case starts from: no cache between runs, so the same seeds give the same result
BASE_ROUTE = {'board': 'board.kicad_pcb', 'project': 'board.kicad_pro', 'out': 'route-out', 'cache': False}


# ------------------------------------------------------------------------------------------------ cases
def case_dirs(extra):
    dirs = [os.path.join(HERE, 'cases')]
    if os.path.isdir(os.path.join(HERE, 'local')):          # git-ignored: private cases on this machine
        dirs.append(os.path.join(HERE, 'local'))
    for d in (extra or []) + [x for x in os.environ.get('PCB_ROUTER_REGRESS_CASES', '').split(os.pathsep) if x]:
        if os.path.isdir(d) and os.path.abspath(d) not in map(os.path.abspath, dirs):
            dirs.append(d)
    return dirs


def load_cases(dirs):
    cases = []
    for d in dirs:
        for p in sorted(glob.glob(os.path.join(d, '*.json'))):
            if os.path.basename(p).startswith('baseline'):
                continue
            c = json.load(open(p))
            c.setdefault('name', os.path.splitext(os.path.basename(p))[0])
            c['_dir'] = d; c['_file'] = p
            c.setdefault('tier', 'full')
            cases.append(c)
    names = [c['name'] for c in cases]
    dup = {n for n in names if names.count(n) > 1}
    if dup:
        sys.exit('duplicate case names: %s' % ', '.join(sorted(dup)))
    return cases


def select(cases, only=None, tier=None):
    if only:
        want = set(only.split(','))
        unknown = want - {c['name'] for c in cases}
        if unknown:
            sys.exit('unknown case(s): %s' % ', '.join(sorted(unknown)))
        cases = [c for c in cases if c['name'] in want]
    if tier:                        # quick < full < large: a tier runs its own cases and the smaller tiers'
        rank = {'quick': 0, 'full': 1, 'large': 2}
        cases = [c for c in cases if rank.get(c['tier'], 1) <= rank[tier]]
    elif not only:
        cases = [c for c in cases if c['tier'] != 'large']     # large boards only when asked for
    return cases


# ------------------------------------------------------------------------------------------------ fetch
def _expand(p):
    return os.path.expanduser(os.path.expandvars(p))


def _sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for b in iter(lambda: f.read(1 << 20), b''):
            h.update(b)
    return h.hexdigest()


def fetch(case, log=print):
    """the case's original files in the cache (downloaded once per commit); returns the folder"""
    src = case['source']
    if 'repo' in src:               # a local git checkout (a private repo): the files at the pinned commit
        repo = os.path.join(case['_dir'], _expand(src['repo']))     # relative to the case file's folder
        d = os.path.join(CACHE, 'local__%s__%s' % (os.path.basename(os.path.realpath(repo)), src['commit'][:12]))
        base = os.path.dirname(src['path'])
        stem = os.path.splitext(src['path'])[0]
        extra = [stem + '.kicad_pro', stem + '.kicad_dru'] + [os.path.join(base, x) for x in src.get('extra', [])] + \
            ([src['route_json']] if src.get('route_json') else [])
        for f in [src['path']] + extra:
            dst = os.path.join(d, f)
            if os.path.exists(dst):
                continue
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            r = subprocess.run(['git', '-C', repo, 'show', '%s:%s' % (src['commit'], f)], capture_output=True)
            if r.returncode:
                if f == src['path']:
                    raise RuntimeError('%s: git show %s:%s in %s: %s' % (case['name'], src['commit'], f, repo, r.stderr.decode()))
                continue
            open(dst, 'wb').write(r.stdout)
        return os.path.join(d, base)
    if 'local' in src:
        d = os.path.dirname(_expand(src['local']))
        if not os.path.exists(_expand(src['local'])):
            raise RuntimeError('%s: %s not found (a local board: set the path or skip the case)' % (case['name'], src['local']))
        return d
    m = re.match(r'https://github\.com/([^/]+)/([^/]+?)(?:\.git)?/?$', src['git'])
    if not m:
        raise RuntimeError('%s: only GitHub sources are supported (%s)' % (case['name'], src['git']))
    owner, repo = m.groups()
    d = os.path.join(CACHE, '%s__%s__%s' % (owner, repo, src['commit'][:12]))
    base = os.path.dirname(src['path'])
    stem = os.path.splitext(src['path'])[0]
    files = [src['path'], stem + '.kicad_pro', stem + '.kicad_dru'] + [os.path.join(base, f) for f in src.get('extra', [])] + \
        ([src['route_json']] if src.get('route_json') else [])
    for f in files:
        dst = os.path.join(d, f)
        if os.path.exists(dst) or os.path.exists(dst + '.missing'):
            continue
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        url = 'https://raw.githubusercontent.com/%s/%s/%s/%s' % (owner, repo, src['commit'], urllib.request.quote(f))
        log('  fetch %s' % url)
        try:
            with urllib.request.urlopen(url, timeout=120) as r, open(dst + '.part', 'wb') as o:
                shutil.copyfileobj(r, o)
        except Exception as e:
            if f == src['path'] or not f.endswith(('.kicad_dru', '.kicad_pro', '.pro')):
                raise RuntimeError('%s: could not fetch %s: %s' % (case['name'], url, e))
            log('  (no %s: %s)' % (f, e)); open(dst + '.missing', 'w').close(); continue
        os.replace(dst + '.part', dst)
    pcb = os.path.join(d, src['path'])
    if src.get('sha256') and _sha256(pcb) != src['sha256']:
        raise RuntimeError('%s: %s does not match the pinned sha256 (got %s)' % (case['name'], src['path'], _sha256(pcb)))
    return os.path.dirname(pcb)


def original(case):
    """(board, project or None) of the case's original files"""
    d = fetch(case)
    src = case['source']
    pcb = os.path.join(d, os.path.basename(_expand(src["local"]) if "local" in src else src["path"]))
    pro = os.path.splitext(pcb)[0] + '.kicad_pro'
    if re.match(r'\s*\(kicad_pcb\s+\(version\s+[1-9]\)', open(pcb, encoding='utf-8').read(200)):
        return legacy(pcb, pro if os.path.exists(pro) else None, os.path.join(WORK, case['name'], 'legacy'))
    return pcb, (pro if os.path.exists(pro) else None)


NUMERIC_NET = re.compile(r'\((net \d+|add_net) (-?\d+(?:\.\d+)?)\)')


def legacy(pcb, pro, d):
    """a KiCad 4/5 board (format version < 6) as KiCad 10 loads it, in <work>/<case>/legacy/: net names that are plain
    numbers quoted (KiCad 10 refuses them), and, without a .kicad_pro, one made from the board's own net classes
    (KiCad 4/5 kept them in the board). The fetched files stay as they are, so their sha256 still holds."""
    os.makedirs(d, exist_ok=True)
    out = os.path.join(d, os.path.basename(pcb))
    text = open(pcb, encoding='utf-8').read()
    open(out, 'w', encoding='utf-8').write(NUMERIC_NET.sub(lambda m: '(%s "%s")' % (m.group(1), m.group(2)), text))
    opro = os.path.splitext(out)[0] + '.kicad_pro'
    if pro:
        shutil.copy(pro, opro)
    else:
        json.dump(legacy_project(text), open(opro, 'w'), indent=1)
    return out, opro


def legacy_project(text):
    """a minimal .kicad_pro from a KiCad 4/5 board's (net_class ...) blocks: the classes with their clearance and
    widths, and one exact-name pattern per net of a class other than Default"""
    classes = []; patterns = []
    for m in re.finditer(r'\(net_class\s+("[^"]*"|\S+)\s+"[^"]*"(.*?)\n\s*\)', text, re.S):
        name = m.group(1).strip('"'); body = m.group(2)

        def num(k, default):
            v = re.search(r'\(%s\s+([\d.]+)\)' % k, body)
            return float(v.group(1)) if v else default
        classes.append({'name': name, 'clearance': num('clearance', 0.2), 'track_width': num('trace_width', 0.25),
                        'via_diameter': num('via_dia', 0.8), 'via_drill': num('via_drill', 0.4),
                        'microvia_diameter': num('uvia_dia', 0.3), 'microvia_drill': num('uvia_drill', 0.1),
                        'diff_pair_width': num('diff_pair_width', 0.2), 'diff_pair_gap': num('diff_pair_gap', 0.25)})
        if name != 'Default':
            for n in re.findall(r'\(add_net\s+("(?:[^"\\]|\\.)*"|[^\s()]+)\)', body):
                n = n[1:-1] if n.startswith('"') else n
                if not set(n) & set('*?['):
                    patterns.append({'pattern': n, 'netclass': name})
    if not any(c['name'] == 'Default' for c in classes):
        classes.insert(0, {'name': 'Default', 'clearance': 0.2, 'track_width': 0.25, 'via_diameter': 0.8, 'via_drill': 0.4})
    return {'meta': {'filename': 'board.kicad_pro', 'version': 3},
            'net_settings': {'classes': classes, 'netclass_patterns': patterns, 'meta': {'version': 4}},
            'board': {'design_settings': {'rules': {}}}}


# ------------------------------------------------------------------------------------------------ strip
def strip(text, zones='fills'):
    """the board without its routing: tracks, arcs and vias removed; zones: 'fills' drops their fill (the outline
    stays, DRC refills it), 'all' removes every copper zone (rule areas stay), 'none' keeps them as they are.
    Teardrop zones always go. Returns (text, counts)"""
    root = sexpr.parse(text)
    edits = []; n = collections.Counter()

    def cut(node):
        a = node.a
        while a > 0 and text[a - 1] in ' \t':           # the node's own indentation and line
            a -= 1
        b = node.b
        if b < len(text) and text[b] == '\n':
            b += 1
        edits.append((a, b, ''))

    for node in root:
        if not isinstance(node, sexpr.Node):
            continue
        if node.tag in ('segment', 'arc', 'via'):
            cut(node); n[node.tag] += 1
        elif node.tag == 'zone':
            keepout = node.one('keepout') is not None
            attr = node.one('attr')
            teardrop = attr is not None and attr.one('teardrop') is not None
            if teardrop or (zones == 'all' and not keepout):
                cut(node); n['zone'] += 1
            elif zones == 'fills':
                for f in node.find('filled_polygon') + node.find('fill_segments'):
                    cut(f); n['zone_fill'] += 1
    return sexpr.splice(text, edits), dict(n)


def prepare(case, wd, log=print):
    """work folder: board.kicad_pcb (stripped) with its project and rules, route.json; returns the route.json path"""
    pcb, pro = original(case)
    os.makedirs(wd, exist_ok=True)
    text = open(pcb, encoding='utf-8').read()
    out, n = strip(text, case.get('strip', {}).get('zones', 'fills'))
    open(os.path.join(wd, 'board.kicad_pcb'), 'w', encoding='utf-8').write(out)
    if pro:
        shutil.copy(pro, os.path.join(wd, 'board.kicad_pro'))
    dru = os.path.splitext(pcb)[0] + '.kicad_dru'
    if os.path.exists(dru):
        shutil.copy(dru, os.path.join(wd, 'board.kicad_dru'))
    route = dict(BASE_ROUTE)
    if not pro:
        route.pop('project')
    rf = case['source'].get('route_json')            # the board's own route.json (in the same repo, at the same commit)
    if rf:
        own = json.load(open(os.path.join(os.path.dirname(pcb), os.path.relpath(rf, os.path.dirname(case['source']['path'])))))
        for k in ('board', 'project', 'out', 'cache', 'comment'):
            own.pop(k, None)
        route.update(own)
    route.update(case.get('route', {}))
    json.dump(route, open(os.path.join(wd, 'route.json'), 'w'), indent=1)
    log('  stripped: %s' % ', '.join('%s %d' % kv for kv in sorted(n.items())))
    return os.path.join(wd, 'route.json'), n


# ------------------------------------------------------------------------------------------------ metrics
def drc(board, timeout=1800):
    """KiCad's DRC with zones refilled: {'unconnected', 'errors': {type: n}, 'warnings': {type: n}}"""
    out = board + '.drc.json'
    r = subprocess.run([KICAD_CLI, 'pcb', 'drc', '--format', 'json', '--severity-all', '--refill-zones', '--units', 'mm',
                        '-o', out, board], capture_output=True, text=True, timeout=timeout)
    if not os.path.exists(out):
        raise RuntimeError('kicad-cli drc failed on %s: %s' % (board, r.stdout + r.stderr))
    d = json.load(open(out))
    err = collections.Counter(); warn = collections.Counter()
    for v in d.get('violations', []):
        if v['type'].startswith(IGNORE_DRC):
            continue
        (err if v.get('severity') == 'error' else warn)[v['type']] += 1
    return {'unconnected': len(d.get('unconnected_items', [])), 'errors': dict(sorted(err.items())),
            'warnings': dict(sorted(warn.items())), 'drc_errors': sum(err.values()), 'drc_warnings': sum(warn.values())}


def _xy(node):
    return float(node[1]), float(node[2])


def _arc_len(a, m, b):
    (x1, y1), (x2, y2), (x3, y3) = a, m, b
    d = 2 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    if abs(d) < 1e-12:
        return math.dist(a, b)
    ux = ((x1 ** 2 + y1 ** 2) * (y2 - y3) + (x2 ** 2 + y2 ** 2) * (y3 - y1) + (x3 ** 2 + y3 ** 2) * (y1 - y2)) / d
    uy = ((x1 ** 2 + y1 ** 2) * (x3 - x2) + (x2 ** 2 + y2 ** 2) * (x1 - x3) + (x3 ** 2 + y3 ** 2) * (x2 - x1)) / d
    r = math.dist((ux, uy), a)
    ang = lambda p: math.atan2(p[1] - uy, p[0] - ux)
    t1, t2, t3 = ang(a), ang(m), ang(b)
    sweep = (t3 - t1) % (2 * math.pi)
    if (t2 - t1) % (2 * math.pi) > sweep:          # the mid point is on the other way round
        sweep = 2 * math.pi - sweep
    return r * sweep


def copper(board):
    """vias, track length (mm, arcs included) and track count by layer, from the board file"""
    root = sexpr.parse(open(board, encoding='utf-8').read())
    vias = 0; length = collections.Counter(); tracks = 0
    for node in root:
        if not isinstance(node, sexpr.Node):
            continue
        if node.tag == 'via':
            vias += 1
        elif node.tag in ('segment', 'arc'):
            tracks += 1
            layer = node.one('layer')[1] if node.one('layer') else '?'
            a, b = _xy(node.one('start')), _xy(node.one('end'))
            length[layer] += _arc_len(a, _xy(node.one('mid')), b) if node.tag == 'arc' else math.dist(a, b)
    return {'vias': vias, 'tracks': tracks, 'length_mm': round(sum(length.values()), 1),
            'length_by_layer': {k: round(v, 1) for k, v in sorted(length.items())}}


def _router_cmds(router):
    try:
        r = subprocess.run(router + ['--help'], cwd=SRC[0], capture_output=True, text=True, timeout=60)
        m = re.search(r'\{([^}]*)\}', r.stdout)
        return set(m.group(1).split(',')) if m else set()
    except Exception:
        return set()


def _flags_summary(r):
    """counts of a layout-check / dfm result by rule, level and impact (whatever of those the flags carry)"""
    flags = r.get('flags') if isinstance(r, dict) else None
    if flags is None:
        return None
    by = lambda k: dict(sorted(collections.Counter(str(f.get(k)) for f in flags if f.get(k) is not None).items()))
    lv = lambda f: f.get('level') or f.get('severity')
    return {'total': len(flags), 'errors': sum(1 for f in flags if lv(f) == 'error'), 'by_rule': by('rule'),
            'by_level': dict(sorted(collections.Counter(str(lv(f)) for f in flags).items())), 'by_impact': by('impact')}


def checks(router, cmds, board, route_json):
    """layout-check and dfm on a board when the router has them: {'layout': summary|None, 'dfm': summary|None}"""
    out = {}
    for cmd, key in (('layout-check', 'layout'), ('dfm', 'dfm')):
        if cmd not in cmds:
            out[key] = None; continue
        r = subprocess.run(router + [cmd, board, '--config', route_json, '--json'], cwd=SRC[0], capture_output=True, text=True, timeout=1800)
        try:
            out[key] = _flags_summary(json.loads(r.stdout))
        except ValueError:
            out[key] = {'failed': (r.stderr or r.stdout)[-400:]}
    return out


def measure(board, router=None, cmds=(), route_json=None):
    m = dict(drc(board)); m.update(copper(board))
    if router and route_json:
        c = checks(router, cmds, board, route_json)
        m['layout'] = c['layout']; m['dfm'] = c['dfm']
        m['layout_errors'] = (c['layout'] or {}).get('errors')
        g = (c['dfm'] or {}).get('by_impact') or {}
        m['dfm_blocking'] = g.get('blocks manufacture', 0) if c['dfm'] and 'by_impact' in c['dfm'] else None
        m['dfm_risk'] = g.get('assembly risk', 0) if c['dfm'] and 'by_impact' in c['dfm'] else None
    return m


# ------------------------------------------------------------------------------------------------ versions
def versions(router):
    v = {}
    try:
        v['pcb_router'] = re.sub(r'^pcb-router ', '', subprocess.run(router + ['--version'], cwd=SRC[0], capture_output=True, text=True, timeout=60).stdout.strip())
    except Exception as e:
        v['pcb_router'] = 'unknown (%s)' % e
    try:
        g = lambda *a: subprocess.run(['git', '-C', SRC[0]] + list(a), capture_output=True, text=True).stdout.strip()
        v['git'] = g('rev-parse', '--short=12', 'HEAD') + (' dirty' if g('status', '--porcelain', '--untracked-files=no') else '')
        v['branch'] = g('rev-parse', '--abbrev-ref', 'HEAD')
    except Exception:
        pass
    try:
        v['kicad'] = subprocess.run([KICAD_CLI, '--version'], capture_output=True, text=True, timeout=60).stdout.strip()
    except Exception as e:
        v['kicad'] = 'unknown (%s)' % e
    v['python'] = platform.python_version()
    v['platform'] = '%s %s %s' % (platform.system(), platform.release(), platform.machine())
    v['cpus'] = os.cpu_count()
    return v


# ------------------------------------------------------------------------------------------------ run
def route_case(case, router, jobs, cmds, log=print, reference=True):
    wd = os.path.join(WORK, case['name'])
    if os.path.exists(os.path.join(wd, 'route-out')):
        shutil.rmtree(os.path.join(wd, 'route-out'))
    rj, stripped = prepare(case, wd, log)
    res = {'name': case['name'], 'tier': case['tier'], 'stripped': stripped}
    log('  input (stripped) ...')
    res['input'] = measure(os.path.join(wd, 'board.kicad_pcb'))
    if reference and case.get('reference', True):
        res['original'] = reference_metrics(case, router, cmds, log)
    log('  pcb-router run (jobs %d) ...' % jobs)
    t0 = time.time()
    with open(os.path.join(wd, 'run.log'), 'w') as lf:
        p = subprocess.run(router + ['run', rj, '--jobs', str(jobs)], cwd=SRC[0], stdout=lf, stderr=subprocess.STDOUT,
                           timeout=case.get('timeout_s', 7200), env=dict(os.environ, PYTHONHASHSEED='0'))
    res['exit'] = p.returncode
    routed = os.path.join(wd, 'route-out', 'routed.kicad_pcb')
    if not os.path.exists(routed):
        res['error'] = 'no routed.kicad_pcb (exit %d): see %s' % (p.returncode, os.path.join(wd, 'run.log'))
        return res
    res['ours'] = measure(routed, router, cmds, rj)
    res['ours']['runtime_s'] = round(time.time() - t0, 1)
    return res


def reference_metrics(case, router, cmds, log=print):
    """the original board's metrics (its human routing), cached by the file's hash and the KiCad version"""
    pcb, pro = original(case)
    key = '%s %s' % (_sha256(pcb)[:16], ','.join(sorted(x for x in ('layout-check', 'dfm') if x in cmds)))
    rd = os.path.join(WORK, case['name'], 'original')
    cp = os.path.join(rd, 'metrics.json')
    if os.path.exists(cp):
        c = json.load(open(cp))
        if c.get('key') == key and c.get('kicad') == _kicad_version():
            return c['metrics']
    log('  original routing ...')
    os.makedirs(rd, exist_ok=True)
    b = os.path.join(rd, 'board.kicad_pcb')
    shutil.copy(pcb, b)
    if pro:
        shutil.copy(pro, os.path.join(rd, 'board.kicad_pro'))
    dru = os.path.splitext(pcb)[0] + '.kicad_dru'
    if os.path.exists(dru):
        shutil.copy(dru, os.path.join(rd, 'board.kicad_dru'))
    m = measure(b, router, cmds, os.path.join(WORK, case['name'], 'route.json'))
    json.dump({'key': key, 'kicad': _kicad_version(), 'metrics': m}, open(cp, 'w'), indent=1)
    return m


_KV = {}


def _kicad_version():
    if 'v' not in _KV:
        try:
            _KV['v'] = subprocess.run([KICAD_CLI, '--version'], capture_output=True, text=True, timeout=60).stdout.strip()
        except Exception:
            _KV['v'] = '?'
    return _KV['v']


# ------------------------------------------------------------------------------------------------ compare
def compare(res, base, tol, flaky=None):
    """[(metric, base, now, verdict)] for one case: verdict 'worse' (beyond tolerance), 'better', or 'same'.
    flaky: the case's known other outcomes, {"unconnected": [7], "why": ...}: a run that lands on one of them is
    'flaky', not a regression (its other metrics differ with it); anything else is compared as usual"""
    rows = []
    if 'ours' not in res:
        return [('routed', 'yes' if base else '-', 'no: ' + res.get('error', ''), 'worse')]
    if not base:
        return [('baseline', '-', 'none', 'new')]
    now, was = res['ours'], base['ours']
    for k in LOWER_IS_BETTER:
        a, b = was.get(k), now.get(k)
        if a is None or b is None:
            continue
        ab, rel = tol.get(k, TOLERANCES[k])
        d = b - a
        lim = max(ab, rel * abs(a))
        v = 'worse' if d > lim else 'better' if d < -lim else 'same'
        rows.append((k, a, b, v))
    for kind in ('errors',):
        new = sorted(set(now.get(kind, {})) - set(was.get(kind, {})))
        if new:
            rows.append(('new DRC %s' % kind, '-', ', '.join('%s %d' % (t, now[kind][t]) for t in new), 'worse'))
    if flaky and now.get('unconnected') != was.get('unconnected') and now.get('unconnected') in flaky.get('unconnected', []):
        rows = [(k, a, b, 'flaky' if v == 'worse' or k == 'unconnected' else v) for k, a, b, v in rows]
    return rows


def is_flaky(res, case):
    """the run landed on one of the case's known flaky outcomes (never recorded as its baseline)"""
    f = case.get('flaky') or {}
    return 'ours' in res and res['ours'].get('unconnected') in f.get('unconnected', [])


def case_tol(case):
    t = dict(TOLERANCES)
    for k, v in case.get('tolerances', {}).items():
        t[k] = tuple(v)
    return t


# ------------------------------------------------------------------------------------------------ tables
def _f(x, nd=0):
    if x is None:
        return '-'
    if isinstance(x, float):
        return ('%.' + str(nd) + 'f') % x
    return str(x)


def table(results, baselines, vers):
    L = ['# pcb-router regression run', '',
         'pcb-router %s (git %s, %s), %s, %s, %d CPUs, %s' % (
             vers.get('pcb_router'), vers.get('git'), vers.get('branch'), vers.get('kicad'), vers.get('platform'),
             vers.get('cpus') or 0, vers.get('date', '')), '',
         'Unconnected / DRC errors / warnings / vias / track length: **ours** (baseline) [original human routing]. '
         'DRC counts are KiCad\'s with zones refilled; the stripped input\'s count is under "in".', '',
         '| case | verdict | unconnected (in) | DRC errors | DRC warnings | vias | length mm | time s | layout err | DFM block/risk |',
         '|---|---|---|---|---|---|---|---|---|---|']
    detail = []
    for r in results:
        b = (baselines.get(r['name']) or {}).get('ours', {})
        o = r.get('original') or {}
        cmp_rows = r.get('compare', [])
        verdict = 'FAIL' if any(v == 'worse' for *_, v in cmp_rows) else 'new' if any(v == 'new' for *_, v in cmp_rows) \
            else 'flaky' if any(v == 'flaky' for *_, v in cmp_rows) else 'better' if any(v == 'better' for *_, v in cmp_rows) else 'ok'
        if 'ours' not in r:
            L.append('| %s | FAIL | %s |  |  |  |  |  |  |  |' % (r['name'], r.get('error', 'not routed')))
            continue
        u = r['ours']
        cell = lambda k, nd=0: '**%s** (%s) [%s]' % (_f(u.get(k), nd), _f(b.get(k), nd), _f(o.get(k), nd))
        L.append('| %s | %s | **%s** (%s) [%s] in %s | %s | %s | %s | %s | %s (%s) | %s | %s/%s |' % (
            r['name'], verdict, _f(u['unconnected']), _f(b.get('unconnected')), _f(o.get('unconnected')),
            _f(r['input']['unconnected']), cell('drc_errors'), cell('drc_warnings'), cell('vias'), cell('length_mm', 0),
            _f(u.get('runtime_s'), 0), _f(b.get('runtime_s'), 0), _f(u.get('layout_errors')),
            _f(u.get('dfm_blocking')), _f(u.get('dfm_risk'))))
        bad = [x for x in cmp_rows if x[3] in ('worse', 'better', 'flaky')]
        if bad:
            detail.append('- **%s**: ' % r['name'] + '; '.join('%s %s -> %s (%s)' % (k, _f(a, 1), _f(c, 1), v) for k, a, c, v in bad))
        new_types = sorted(set(u['errors']) - set(o.get('errors', {}))) if o else []
        if new_types:
            detail.append('- %s: DRC error types the original routing does not have: %s' % (
                r['name'], ', '.join('%s %d' % (t, u['errors'][t]) for t in new_types)))
    if detail:
        L += ['', '## Changes against the baseline', ''] + detail
    L += ['', 'Tolerances (absolute, relative; a change counts when it is larger than both): ' +
          ', '.join('%s %s/%d%%' % (k, _f(a, 1) if isinstance(a, float) else a, round(rel * 100)) for k, (a, rel) in TOLERANCES.items())]
    return '\n'.join(L) + '\n'


# ------------------------------------------------------------------------------------------------ main
BASELINE = ['baseline.json']        # --baseline: another file name, e.g. baseline-ci.json for the GitHub runner


def baseline_path(d):
    return os.path.join(d, BASELINE[0])


def load_baseline(d):
    p = baseline_path(d)
    return json.load(open(p)) if os.path.exists(p) else {'cases': {}}


def main(argv=None):
    ap = argparse.ArgumentParser(description='route real boards with their routing stripped, compare with the baseline')
    ap.add_argument('cmd', choices=['list', 'fetch', 'run', 'table', 'strip'])
    ap.add_argument('--only', help='comma-separated case names')
    ap.add_argument('--tier', choices=['quick', 'full', 'large'], help='quick: the small subset (also run by the GitHub workflow); full (the default): every case but the large ones; large: all')
    ap.add_argument('--cases', action='append', default=[], help='an extra folder of cases (private boards); also '
                    'PCB_ROUTER_REGRESS_CASES. Its baseline.json is kept in that folder')
    ap.add_argument('--jobs', type=int, default=int(os.environ.get('JOBS', 8)), help='pcb-router --jobs (default 8: keep it '
                    'the same between runs that are compared)')
    ap.add_argument('--src', help='route with the pcb-router of another checkout or worktree (python -m pcbroute run there), '
                    'e.g. a branch under test; default: this checkout')
    ap.add_argument('--router', default=None, help='the pcb-router command (default: python -m pcbroute), e.g. "pcb-router" '
                    'for the installed one')
    ap.add_argument('--update-baseline', action='store_true', help='write this run\'s metrics as the new baseline')
    ap.add_argument('--baseline', default='baseline.json', help='the baseline file name in each cases folder (default '
                    'baseline.json, the Mac run; the GitHub workflow uses baseline-ci.json)')
    ap.add_argument('--ignore', default='', help='comma-separated metrics not to compare, e.g. runtime_s on another machine')
    ap.add_argument('--no-reference', action='store_true', help='skip the original routing\'s metrics')
    ap.add_argument('board', nargs='?', help='strip: the board to strip (writes <board>.stripped.kicad_pcb)')
    a = ap.parse_args(argv)
    sys.stdout.reconfigure(line_buffering=True)         # progress shows up in a log file as it happens

    BASELINE[0] = a.baseline
    for k in filter(None, a.ignore.split(',')):
        if k not in TOLERANCES:
            sys.exit('--ignore: unknown metric %s (%s)' % (k, ', '.join(TOLERANCES)))
        LOWER_IS_BETTER.remove(k)
    if a.cmd == 'strip':
        text, n = strip(open(a.board, encoding='utf-8').read())
        out = os.path.splitext(a.board)[0] + '.stripped.kicad_pcb'
        open(out, 'w', encoding='utf-8').write(text)
        print('%s: %s' % (out, n)); return 0
    dirs = case_dirs(a.cases)
    cases = select(load_cases(dirs), a.only, a.tier)
    if a.cmd == 'list':
        for c in cases:
            s = c['source']
            print('%-18s %-5s %-14s %s' % (c['name'], c['tier'], s.get('license', 'private' if 'local' in s else '?'),
                                           s.get('git', s.get('local', '')) + ('@' + s['commit'][:10] if 'commit' in s else '')))
            if c.get('about'):
                print('%18s   %s' % ('', c['about']))
        return 0
    if a.cmd == 'fetch':
        for c in cases:
            print(c['name']); print('  ' + original(c)[0])
        return 0

    os.makedirs(WORK, exist_ok=True)
    if a.cmd == 'table':
        last = json.load(open(os.path.join(WORK, 'results.json')))
        bl = {}
        for d in dirs:
            bl.update(load_baseline(d)['cases'])
        md = table(last['results'], bl, last['versions'])
        open(os.path.join(WORK, 'results.md'), 'w').write(md); print(md); return 0

    if a.src:
        SRC[0] = os.path.abspath(a.src)
    router = a.router.split() if a.router else [sys.executable, '-m', 'pcbroute']
    cmds = _router_cmds(router)
    vers = versions(router)
    vers['date'] = datetime.datetime.now().isoformat(timespec='seconds')
    vers['jobs'] = a.jobs
    print('pcb-router %s (git %s), %s; checks: %s' % (vers['pcb_router'], vers.get('git'), vers['kicad'],
                                                     ', '.join(x for x in ('layout-check', 'dfm') if x in cmds) or 'none'))
    baselines = {d: load_baseline(d) for d in dirs}
    flat = {}
    for d in dirs:
        flat.update(baselines[d]['cases'])
    results = []
    for c in cases:
        print('%s (%s)' % (c['name'], c['tier']))
        try:
            r = route_case(c, router, a.jobs, cmds, reference=not a.no_reference)
        except Exception as e:
            r = {'name': c['name'], 'tier': c['tier'], 'error': str(e)}
        r['compare'] = compare(r, flat.get(c['name']), case_tol(c), c.get('flaky'))
        u = r.get('ours', {})
        print('  -> unconnected %s, DRC errors %s, warnings %s, vias %s, length %s mm, %s s; %s' % (
            u.get('unconnected'), u.get('drc_errors'), u.get('drc_warnings'), u.get('vias'), u.get('length_mm'),
            u.get('runtime_s'), '; '.join('%s %s->%s %s' % (k, _f(x, 1), _f(y, 1), v) for k, x, y, v in r['compare'] if v != 'same') or 'as the baseline'))
        r['_dir'] = c['_dir']; r['_flaky'] = is_flaky(r, c)
        results.append(r)
        json.dump({'versions': vers, 'results': results}, open(os.path.join(WORK, 'results.json'), 'w'), indent=1)
    md = table(results, flat, vers)
    open(os.path.join(WORK, 'results.md'), 'w').write(md)
    print(); print(md)
    print('written: %s' % os.path.join(WORK, 'results.md'))

    if a.update_baseline:
        for d in dirs:
            mine = [r for r in results if r['_dir'] == d and 'ours' in r and not r['_flaky']]
            for r in results:
                if r['_dir'] == d and r.get('_flaky'):
                    print('baseline: %s landed on a known flaky outcome (unconnected %s), kept its baseline' % (r['name'], r['ours']['unconnected']))
            if not mine:
                continue
            b = baselines[d]
            for r in mine:
                b['cases'][r['name']] = {'ours': {k: v for k, v in r['ours'].items()}, 'input': r['input'],
                                         'original': r.get('original'), 'versions': vers}
            json.dump(b, open(baseline_path(d), 'w'), indent=1, sort_keys=True)
            open(baseline_path(d), 'a').write('\n')
            print('baseline updated: %s (%s)' % (baseline_path(d), ', '.join(r['name'] for r in mine)))
        return 0
    worse = [r['name'] for r in results if any(v == 'worse' for *_, v in r['compare'])]
    if worse:
        print('REGRESSIONS: %s' % ', '.join(worse))
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())

# drc.py : KiCad DRC (kicad-cli, zones refilled) on a copy of the board -> unconnected items per net
import json, math, os, re, shutil, subprocess, tempfile

from . import kicad
KICAD_CLI = kicad.cli() or 'kicad-cli'
LAST_ERROR = ''     # what kicad-cli said when it wrote no report
PAT = [('pad', re.compile(r'^Pad (\S+) \[(.*)\] of (\S+) on (\S+)')),
       ('track', re.compile(r'^Track \[(.*)\] on (\S+)')),
       ('via', re.compile(r'^Via \[(.*)\] on')),
       # a zone without a name has none in the text: "Zone [GND] on F.Cu, B.Cu and In1.Cu, priority 0"
       ('zone', re.compile(r"^Zone (?:'(.*)' )?\[(.*?)\] on (.+?)(?:, priority \d+)?$"))]


def item(it):
    d = it['description']; x, y = it['pos']['x'], it['pos']['y']
    for k, rx in PAT:
        m = rx.match(d)
        if not m:
            continue
        if k == 'pad':
            return {'k': k, 'n': m.group(1), 'net': m.group(2), 'ref': m.group(3), 'layer': m.group(4).rstrip(','), 'x': x, 'y': y}
        if k == 'via':
            return {'k': k, 'net': m.group(1), 'x': x, 'y': y}
        if k == 'zone':
            return {'k': k, 'net': m.group(2), 'layer': re.split(r'[, ]', m.group(3))[0], 'x': x, 'y': y,
                    'name': m.group(1) or '', 'layers': m.group(3)}
        return {'k': k, 'net': m.group(1), 'layer': m.group(2).rstrip(','), 'x': x, 'y': y}
    return {'k': 'other', 'net': '', 'x': x, 'y': y, 'd': d}


def zone_only(u):
    """an unconnected item whose ends are all zones: two pours of one net (or two pieces of one pour) that
    nothing joins. drc() refills the zones first, so it is still open after the refill: a real open"""
    return bool(u['items']) and all(i['k'] == 'zone' for i in u['items'])


def zone_text(it):
    """a zone end of an unconnected item, for the report: "zone 'hub' on F.Cu" (KiCad's position of a zone is
    its outline's first corner)"""
    return 'zone%s on %s (corner %.2f, %.2f)' % (" '%s'" % it['name'] if it.get('name') else '',
                                                 it.get('layers') or it.get('layer', '?'), it['x'], it['y'])


def counts(d):
    """the unconnected counts of a drc() result: 'unconnected' (every item), 'unconnected_real' (every item too:
    a zone-to-zone item is still there after the refill, so it is an open like any other), 'unconnected_zone'
    (those zone to zone), 'unconnected_nets' (the nets with an open the finish can route: a pad, track or via
    end), 'zone_open_nets' and 'zone_opens' ([{'net', 'zones': [text]}]: pours of one net nothing joins)"""
    zo = [u for u in d['unconnected'] if zone_only(u)]
    rest = [u for u in d['unconnected'] if not zone_only(u)]
    return {'unconnected': len(d['unconnected']), 'unconnected_real': len(rest) + len(zo), 'unconnected_zone': len(zo),
            'unconnected_nets': sorted({u['net'] for u in rest if u['net']}),
            'zone_open_nets': sorted({u['net'] for u in zo if u['net']}),
            'zone_opens': [{'net': u['net'], 'zones': [zone_text(i) for i in u['items']]} for u in zo]}


def unconnected(board, project, cli=KICAD_CLI):
    """[{'net': n, 'items': [item, item]}] of the board as it is (zones refilled on a copy)"""
    r = drc(board, project, cli)
    return None if r is None else r['unconnected']


STRICT = {'silk_edge_clearance': 'error', 'missing_courtyard': 'error', 'courtyards_overlap': 'error',
          'track_dangling': 'error', 'via_dangling': 'error', 'silk_over_copper': 'warning', 'silk_overlap': 'warning',
          'text_height': 'warning', 'text_thickness': 'warning', 'track_not_centered_on_via': 'warning',
          'shorting_items': 'error', 'tracks_crossing': 'error', 'clearance': 'error', 'unconnected_items': 'error'}


def severities(project):
    """{check: severity} the project sets (board.design_settings.rule_severities of the .kicad_pro)"""
    try:
        return dict(json.load(open(project))['board']['design_settings']['rule_severities'])
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def ignored(project):
    """the DRC checks the project turns off ('ignore')"""
    return sorted(k for k, v in severities(project).items() if v == 'ignore')


def drc(board, project, cli=KICAD_CLI, force=None):
    """{'unconnected': [...], 'violations': {type: count}, 'items': [violation dicts]}. force: {check: severity}
    set on the copy of the project first (STRICT: the checks a project may have turned off, back on)"""
    td = tempfile.mkdtemp(prefix='pcbroute-drc-')
    try:
        shutil.copy(board, os.path.join(td, 'b.kicad_pcb'))
        if project and os.path.exists(project):
            shutil.copy(project, os.path.join(td, 'b.kicad_pro'))
            if force:
                pj = json.load(open(project))
                rs = pj.setdefault('board', {}).setdefault('design_settings', {}).setdefault('rule_severities', {})
                rs.update(force)
                json.dump(pj, open(os.path.join(td, 'b.kicad_pro'), 'w'), indent=2)
        # custom design rules: the ones written next to the board (neck-down), else the project's own
        for d in (os.path.splitext(board)[0] + '.kicad_dru', os.path.splitext(project or '')[0] + '.kicad_dru'):
            if os.path.exists(d):
                from .neck import not_zones         # rules of older runs gave every copper pour the neck-down clearance
                with open(d) as f, open(os.path.join(td, 'b.kicad_dru'), 'w') as g:
                    g.write(not_zones(f.read()))
                break
        out = os.path.join(td, 'drc.json')
        global LAST_ERROR
        try:
            r = subprocess.run([cli, 'pcb', 'drc', '--format', 'json', '--severity-all', '--refill-zones', '-o', out,
                                os.path.join(td, 'b.kicad_pcb')], capture_output=True, text=True)
            LAST_ERROR = (r.stderr or r.stdout or '').strip()[-2000:]
            if r.returncode:
                LAST_ERROR = 'exit %d: %s' % (r.returncode, LAST_ERROR)
                return None
        except OSError as e:
            LAST_ERROR = str(e)
            return None
        if not os.path.exists(out):
            return None
        try:
            with open(out) as f:
                d = json.load(f)
            if not isinstance(d, dict) or not all(isinstance(d.get(k), list) for k in ('violations', 'unconnected_items')):
                raise ValueError('incomplete DRC report')
        except (ValueError, OSError) as e:
            LAST_ERROR = '%s %s' % (e, LAST_ERROR)
            return None
        board_spelling(d, board)
        res = []
        for u in d.get('unconnected_items', []):
            its = [item(i) for i in u['items']]
            net = next((i['net'] for i in its if i['net']), '')
            res.append({'net': net, 'items': its})
        import collections
        v = collections.Counter(x['type'] for x in d.get('violations', []))
        return {'unconnected': res, 'violations': dict(v), 'items': d.get('violations', [])}
    finally:
        shutil.rmtree(td, ignore_errors=True)


# KiCad escapes some characters of a net name in the board file ('/JTAG{slash}TDI', a label "JTAG/TDI" on the
# root sheet) but its DRC report shows the name unescaped ('/JTAG/TDI'). Every pad, track and zone the router
# reads has the board's spelling, so a net named the DRC way had no pads: the finish rounds never routed it and
# diagnose took it for a power net.
ESCAPES = {'{slash}': '/', '{backslash}': '\\', '{colon}': ':', '{dblquote}': '"', '{quote}': "'", '{lt}': '<',
           '{gt}': '>', '{bar}': '|', '{brace}': '{', '{space}': ' ', '{tab}': '\t', '{return}': '\n'}
_NETNAME = re.compile(r'\(net (?:\d+ )?"((?:[^"\\]|\\.)*)"')


def unescape(name):
    for k, v in ESCAPES.items():
        name = name.replace(k, v)
    return name


def escaped_names(board):
    """{name as DRC shows it: name in the board file} for the nets of board whose name KiCad escapes"""
    try:
        txt = open(board, encoding='utf-8', errors='replace').read()
    except OSError:
        return {}
    out = {}
    for m in _NETNAME.finditer(txt):
        n = m.group(1)
        if '{' in n:
            out[unescape(n)] = n
    return out


def board_spelling(report, board):
    """rewrite the net names in the item descriptions of a kicad-cli DRC report (in place) to the board's spelling"""
    names = escaped_names(board)
    if not names:
        return report
    for u in report.get('unconnected_items', []) + report.get('violations', []):
        for it in u.get('items', []):
            d = it.get('description', '')
            for shown, real in names.items():
                if '[' + shown + ']' in d:
                    it['description'] = d = d.replace('[' + shown + ']', '[' + real + ']')
    return report


def _segd(px, py, a, b):
    ax, ay = a; bx, by = b; dx, dy = bx - ax, by - ay; L2 = dx * dx + dy * dy
    t = 0.0 if L2 < 1e-12 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / L2))
    return ((px - ax - t * dx) ** 2 + (py - ay - t * dy) ** 2) ** 0.5


def ours(it, added, tol=2e-3):
    """the added item (record of apply_kicad's report) a DRC item is, or None"""
    d = item(it)
    for r in added:
        if r['net'] != d.get('net'):
            continue
        if d['k'] == 'via' and r['k'] == 'via':
            if abs(r['x'] - d['x']) < tol and abs(r['y'] - d['y']) < tol:
                return r
        elif d['k'] == 'track' and r['k'] != 'via' and r['layer'] == d.get('layer'):
            if _segd(d['x'], d['y'], r['a'], r['b']) < tol:
                return r
    return None


DANGLING = ('track_dangling', 'via_dangling')


def attribute(violations, added, open_nets=()):
    """split KiCad violations into ours (one of the items is copper we added; with its stage) and pre-existing.
    violations: the 'items' of drc(); added: records from apply_kicad's report ({k, net, layer, a, b | x, y, stage}).
    A dangling end of our copper on a net that is still unconnected (open_nets) is a partial route the router keeps
    on purpose (cleanup leaves it for the next pass or the user): counted as open_ends, not as ours.
    Returns {'ours': {type: n}, 'pre': {type: n}, 'open_ends': n, 'ours_by_stage': {stage: {type: n}},
    'ours_list': [...]}"""
    import collections
    open_nets = set(open_nets)
    ends = 0
    by = collections.defaultdict(list)
    for r in added:
        by[r['net']].append(r)
    o = collections.Counter(); p = collections.Counter(); st = collections.defaultdict(collections.Counter); lst = []
    for v in violations:
        hit = None
        for it in v.get('items', []):
            d = item(it)
            hit = ours(it, by.get(d.get('net'), []))
            if hit:
                break
        if hit and v['type'] in DANGLING and hit['net'] in open_nets:
            ends += 1
        elif hit:
            o[v['type']] += 1; st[hit.get('stage', '')][v['type']] += 1
            lst.append({'type': v['type'], 'stage': hit.get('stage', ''), 'net': hit['net'], 'kind': hit['k'],
                        'at': [round(it['pos']['x'], 3), round(it['pos']['y'], 3)],
                        'items': [i['description'] for i in v.get('items', [])]})
        else:
            p[v['type']] += 1
    return {'ours': dict(o), 'pre': dict(p), 'open_ends': ends, 'ours_by_stage': {k: dict(c) for k, c in st.items()}, 'ours_list': lst}


def _inside(x, y, pts):
    c = False; n = len(pts)
    for i in range(n):
        (x1, y1), (x2, y2) = pts[i], pts[(i + 1) % n]
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            c = not c
    return c


def clusters(board, nets):
    """{net: (pad key -> cluster, cluster -> lowest pad (ref, n), [(layer, seg, cluster)], [(via, cluster)])}: the
    pads, tracks and vias of `nets` grouped by what touches what (zones not counted)"""
    from .pins import polydist
    by = {n: {'seg': [], 'via': [], 'pad': []} for n in nets}
    for L, shp in board.get('shapes', {}).items():
        for s in shp:
            n = s.get('net')
            if n not in by:
                continue
            if s['k'] == 'seg':
                by[n]['seg'].append((L, s))
            elif s['k'] == 'circ' and s.get('ref') == 'via':
                by[n]['via'].append((L, s))
            elif s['k'] == 'poly' and s.get('ref') and '.' in s['ref']:
                by[n]['pad'].append((L, s))
    out = {}
    for n, d in by.items():
        segs = d['seg']; vias = {}
        for L, v in d['via']:
            vias.setdefault((round(v['x'], 4), round(v['y'], 4)), v)
        vias = list(vias.values())
        pads = {}
        for L, p in d['pad']:
            pads.setdefault(p['ref'], []).append((L, p))
        pads = list(pads.items())
        N = len(segs) + len(vias) + len(pads); par = list(range(N))

        def f(i):
            while par[i] != i:
                par[i] = par[par[i]]; i = par[i]
            return i

        def u(a, b):
            par[f(a)] = f(b)
        ns, nv = len(segs), len(vias)
        ends = {}
        for k, (L, sg) in enumerate(segs):
            for e in (sg['a'], sg['b']):
                ends.setdefault((L, round(e[0], 3), round(e[1], 3)), []).append(k)
        for ks in ends.values():
            for k in ks[1:]:
                u(k, ks[0])
        for j, v in enumerate(vias):
            for k, (L, sg) in enumerate(segs):
                for e in (sg['a'], sg['b']):
                    if abs(e[0] - v['x']) <= v['r'] and abs(e[1] - v['y']) <= v['r'] and math.hypot(e[0] - v['x'], e[1] - v['y']) <= v['r'] + 1e-3:
                        u(ns + j, k)
        for q, (ref, P) in enumerate(pads):
            for L, p in P:
                xs = [t[0] for t in p['pts']]; ys = [t[1] for t in p['pts']]
                bb = (min(xs) - .01, min(ys) - .01, max(xs) + .01, max(ys) + .01)
                for k, (Ls, sg) in enumerate(segs):
                    if Ls != L:
                        continue
                    for e in (sg['a'], sg['b']):
                        if bb[0] <= e[0] <= bb[2] and bb[1] <= e[1] <= bb[3] and polydist(e[0], e[1], p['pts']) <= 1e-3:
                            u(ns + nv + q, k)
                for j, v in enumerate(vias):
                    if bb[0] <= v['x'] <= bb[2] and bb[1] <= v['y'] <= bb[3] and polydist(v['x'], v['y'], p['pts']) <= 1e-3:
                        u(ns + nv + q, ns + j)
        m = {}; lo = {}; rep = {}
        for k, (L, sg) in enumerate(segs):
            for e in (sg['a'], sg['b']):
                m[('track', L, round(e[0], 3), round(e[1], 3))] = f(k)
        for j, v in enumerate(vias):
            m[('via', round(v['x'], 3), round(v['y'], 3))] = f(ns + j)
        for q, (ref, P) in enumerate(pads):
            r, pn = ref.rsplit('.', 1)
            m[('pad', r, pn)] = c = f(ns + nv + q)
            if c not in lo or (r, pn) < lo[c]:
                lo[c] = (r, pn)
        # a cluster without a pad: its lowest via, else its lowest track end, stands for it
        for j, v in enumerate(vias):
            c = f(ns + j); it = {'k': 'via', 'x': v['x'], 'y': v['y']}
            if c not in lo and (c not in rep or (rep[c]['k'], rep[c]['x'], rep[c]['y']) > ('via', v['x'], v['y'])):
                rep[c] = it
        for k, (L, sg) in enumerate(segs):
            c = f(k)
            if c in lo or (c in rep and rep[c]['k'] == 'via'):
                continue
            for e in (sg['a'], sg['b']):
                if c not in rep or (round(e[0], 4), round(e[1], 4)) < (round(rep[c]['x'], 4), round(rep[c]['y'], 4)):
                    rep[c] = {'k': 'track', 'layer': L, 'x': e[0], 'y': e[1]}
        out[n] = (m, lo, [(L, sg, f(k)) for k, (L, sg) in enumerate(segs)], [(v, f(ns + j)) for j, v in enumerate(vias)], rep)
    return out


def _cluster_of(c, it):
    if c is None:
        return None
    m, lo, segs, vias = c[:4]
    if it['k'] == 'pad':
        return m.get(('pad', it.get('ref'), it.get('n')))
    x, y = it['x'], it['y']
    if it['k'] == 'via':
        for v, k in vias:
            if math.hypot(v['x'] - x, v['y'] - y) <= v['r'] + 1e-3:
                return k
        return None
    if it['k'] == 'track':
        best = None
        for L, sg, k in segs:
            if L != it.get('layer'):
                continue
            (ax, ay), (bx, by) = sg['a'], sg['b']; dx, dy = bx - ax, by - ay; l2 = dx * dx + dy * dy
            t = 0.0 if l2 < 1e-12 else max(0.0, min(1.0, ((x - ax) * dx + (y - ay) * dy) / l2))
            d = math.hypot(x - ax - t * dx, y - ay - t * dy)
            if d <= sg.get('r', 0) + 1e-3 and (best is None or d < best[0]):
                best = (d, k)
        return best and best[1]
    return None


def canonical(board, unconnected):
    """KiCad's unconnected list in a form that doesn't depend on the KiCad build: one build names the pad of an
    open connection, another the track end or via on that pad (on a test board 29 of 150 entries differed between
    10.0.5 and 10.0.8, and every stage after that differed too). A track or via item that lies on a pad of its
    net becomes that pad; the items of an entry and the entries are sorted."""
    polys = {}
    for L, shp in board.get('shapes', {}).items():
        for s in shp:
            if s['k'] == 'poly' and s.get('ref') and s.get('net'):
                polys.setdefault(s['net'], []).append((L, s))
    pads = {(p['ref'], p['n']): p for p in board.get('pads', [])}
    cl = clusters(board, {u['net'] for u in unconnected if u.get('net')})
    pc = board.get('pad_cluster') or {}
    out = []
    for u in unconnected:
        its = []
        for it in u['items']:
            if it['k'] == 'fill':           # sample points of a zone fill (islands_kicad): kept as they are
                its.append(it); continue
            main = it.get('main')
            if it['k'] in ('track', 'via') and it.get('net'):
                for L, s in polys.get(it['net'], []):
                    if (it['k'] == 'via' or L == it.get('layer')) and _inside(it['x'], it['y'], s['pts']):
                        ref, n = s['ref'].rsplit('.', 1)
                        p = pads.get((ref, n))
                        if p is not None:
                            it = {'k': 'pad', 'n': n, 'net': it['net'], 'ref': ref, 'layer': L, 'x': p['x'], 'y': p['y']}
                        break
            c = _cluster_of(cl.get(it.get('net')), it)
            if c is not None and c in cl[it['net']][1]:
                ref, n = cl[it['net']][1][c]          # the cluster's lowest pad stands for it
                if pc.get('%s.%s' % (ref, n)):        # and KiCad's cluster (zones too), when extract gave it
                    ref, n = pc['%s.%s' % (ref, n)].rsplit('.', 1)
                p = pads.get((ref, n))
                if p is not None:
                    it = {'k': 'pad', 'n': n, 'net': it['net'], 'ref': ref, 'layer': it.get('layer', '') if it['k'] == 'pad' and (it.get('ref'), it.get('n')) == (ref, n) else
                          (p.get('layers') or [''])[0], 'x': p['x'], 'y': p['y']}
            elif c is not None and c in cl[it['net']][4]:
                it = dict(cl[it['net']][4][c], net=it['net'])
            its.append(dict(it, main=True) if main else it)
        key = lambda i: (i['k'], i.get('ref') or '', i.get('n') or '', i.get('layer') or '', round(i['x'], 3), round(i['y'], 3))
        out.append(dict(u, items=sorted(its, key=key)))
    ek = lambda u: (u['net'], [(i['k'], i.get('ref') or '', i.get('n') or '', round(i['x'], 3), round(i['y'], 3)) for i in u['items']])
    return sorted(out, key=ek)

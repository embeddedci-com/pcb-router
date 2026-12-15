# quality.py : the placement and routing-hygiene part of the layout rules (route.json "layout_rules"), checked on
# the same facts as layoutrules.py (edit_kicad.py layout_facts):
#   silk        silkscreen text cropped by the board edge, over a solder mask opening, smaller than the fab prints,
#               and user-facing parts (connectors, LEDs, buttons, test points) with no label next to them.
#   courtyard   courtyards that overlap (error), or closer than min_gap (warning; the courtyard fixer aims for it).
#   mating      U.FL / MHF style connectors need room for the plug and the extraction tool: parts taller than
#               max_height within keepout of one. A part's height comes from its Height field, its 3D model (STEP
#               or VRML, the model's scale, rotation and offset applied), or an H<mm> in the model's name.
#   widths      one track width per net (its class's) apart from neck-downs at pads.
#   diff_pairs  P and N of a pair: the class's pair width, coupled at the class's gap, a length-match tolerance and
#               a limit on uncoupled length.
# The DRC gate after routing (dangling, unconnected, shorts) is gate() below, run by __main__ on the routed board.
# Plain python, no pcbnew.
import functools
import math
import os
import re

import numpy as np

SILK = {'min_height': 0.8, 'min_stroke': 0.15, 'edge': True, 'mask': True, 'labels': True, 'label_reach': 3.0,
        'label_refs': r'^(J|P|CN|USB|SW|S|BTN|TP|LED|BT|K)\d', 'label_footprints': r'(?i)(LED|TestPoint|Button|Switch)',
        'skip_refs': []}
COURTYARD = {'min_gap': 0.0, 'missing': True, 'allow': [], 'allow_refs': [], 'pad_gap': 0.2, 'same_net_gap': 0.2}
MATING = {'parts': r'(?i)(U\.?FL|MHF|I-?PEX|W\.FL|AMC|IPX)', 'keepout': 2.0, 'max_height': 1.5, 'unknown': 'warn',
          'exit': {}, 'exit_angle': None, 'exit_keepout': 5.0, 'exit_width': None,
          'skip': r'(?i)(Fiducial|MountingHole|TestPoint|NetTie)', 'model_dirs': []}
WIDTHS = {'max_changes': 0, 'neck_reach': 0.5, 'neck_len': 1.0, 'tol': 0.001, 'skip_nets': [], 'skip_classes': []}
DIFF_PAIRS = {'pairs': 'auto', 'suffixes': None, 'gap_tol': 0.03, 'width_tol': 0.005, 'length_tol': 0.5,
              'max_uncoupled': 3.0, 'step': 0.1, 'per_class': {}, 'return_via': 1.0, 'symmetric': True,
              'fanout_reach': 1.0, 'fanout_max': 1.5, 'fanout_skew': 0.5}
GATE = {'fail_on': ['shorting_items', 'tracks_crossing', 'track_dangling', 'via_dangling', 'clearance',
                    'hole_clearance', 'copper_edge_clearance', 'hole_to_hole'],
        'fail_any': ['shorting_items', 'tracks_crossing', 'track_dangling', 'via_dangling'],
        'strict': True, 'unconnected': False, 'exit_code': 3}
DEFAULTS = {'silk': SILK, 'courtyard': COURTYARD, 'mating': MATING, 'widths': WIDTHS, 'diff_pairs': DIFF_PAIRS}

KICAD_MODELS = ['/Applications/KiCad/KiCad.app/Contents/SharedSupport/3dmodels', '/usr/share/kicad/3dmodels',
                '/usr/local/share/kicad/3dmodels', r'C:\Program Files\KiCad\share\kicad\3dmodels']


def _short(n):
    return n.split('/')[-1] or n


def _list(v):
    return [v] if isinstance(v, str) else list(v or [])


def _flag(out, rule, sev, text, at=None, **kw):
    f = {'rule': rule, 'severity': sev, 'text': text}
    if at is not None:
        f['at'] = [round(at[0], 2), round(at[1], 2)]
    f.update(kw)
    out['flags'].append(f)


IMPACTS = ('blocks manufacture', 'assembly risk', 'review')
IMPACT_NAMES = {'blocks manufacture': 'Blocks manufacture', 'assembly risk': 'Assembly risk',
                'review': 'Cosmetic or review'}
RULE_IMPACT = {'mating': 'assembly risk', 'pad_gap': 'assembly risk'}


def impact(f):
    """what a flag means for the board: blocks manufacture, assembly risk, or cosmetic / review"""
    return f.get('impact') or RULE_IMPACT.get(f['rule'], 'review')


def _box(b):
    from shapely.geometry import box
    return box(*b)


def _poly(rings):
    from .layoutrules import rings_poly
    return rings_poly(rings)


def _cpoly(f):
    """the part's courtyard (its box when it has none)"""
    g = _poly(f['crtyd']) if f.get('crtyd') else None
    return g if g is not None and not g.is_empty else _box(f['bbox'])


def check(facts, S, cls, out):
    """the checks of this module that S (layoutrules.settings) turns on; results into out"""
    if S.get('silk'):
        check_silk(facts, S['silk'], out)
    if S.get('courtyard'):
        check_courtyard(facts, S['courtyard'], out)
    if S.get('mating'):
        check_mating(facts, S['mating'], out)
    if S.get('widths'):
        check_widths(facts, S['widths'], S.get('diff_pairs'), cls, out)
    if S.get('diff_pairs'):
        check_pairs(facts, dict(S['diff_pairs'], ground=S['diff_pairs'].get('ground') or S.get('ground')), cls, out)


# --- silkscreen -----------------------------------------------------------------------------------------------------

def check_silk(facts, C, out):
    from shapely import STRtree
    texts = facts.get('silk', [])
    board = _poly(facts.get('outline') or [])
    masks = {'F': [], 'B': []}
    for p in facts['pads']:
        for side, b in p.get('mask', []):
            masks[side].append((p, _box(b)))
    trees = {s: STRtree([g for _, g in m]) for s, m in masks.items()}
    res = out.setdefault('silk', {'texts': len(texts), 'cropped': 0, 'over_mask': 0, 'small': 0, 'overlap': 0, 'unlabelled': []})
    from shapely.geometry import LineString
    others = {'F': [], 'B': []}          # (owner, geometry): other texts and silkscreen lines (KiCad's silk_overlap)
    for t in texts:
        others[t['side']].append((id(t), t['ref'] or 'board text', _box(t['bbox'])))
    for sh in facts.get('silk_shapes', []):           # a part's own lines count too (KiCad flags them)
        g = LineString([sh['a'], sh['b']]).buffer(sh['w'] / 2) if sh['k'] == 'seg' and sh['a'] != sh['b'] else \
            _box(sh.get('bbox') or (sh['a'] + sh['a']))
        others[sh['side']].append((None, sh['ref'] or 'board', g))
    for t in texts:
        g = _box(t['bbox'])
        name = '%s "%s" (%s side)' % (t['ref'] or 'board text', t['text'], t['side'])
        if C['edge'] and not board.is_empty:
            off = g.difference(board).area
            if off > 0.01 * max(g.area, 1e-6):
                res['cropped'] += 1
                _flag(out, 'silk', 'error', '%s is off the board' % name if off > 0.99 * g.area else
                      '%s runs off the board edge: %.0f %% of it is cropped' % (name, 100 * off / g.area), (t['x'], t['y']), ref=t['ref'], kind=t['kind'])
        if C['mask'] and masks[t['side']]:
            hit = [masks[t['side']][i][0] for i in trees[t['side']].query(g, 'intersects')
                   if masks[t['side']][i][1].intersection(g).area > 0.01]
            if hit:
                res['over_mask'] += 1
                pads = sorted({'%s.%s' % (p['ref'], p['n']) for p in hit})
                _flag(out, 'silk', 'warning', '%s lies over the mask opening of %s: the fab clips it' % (
                    name, ', '.join(pads[:4]) + (' ...' if len(pads) > 4 else '')), (t['x'], t['y']), ref=t['ref'], kind=t['kind'])
        if t['h'] < C['min_height'] - 1e-6 or t['stroke'] < C['min_stroke'] - 1e-6:
            res['small'] += 1
            _flag(out, 'silk', 'warning', '%s is %.2f mm high with a %.2f mm stroke: the minimum is %.2f / %.2f mm' % (
                name, t['h'], t['stroke'], C['min_height'], C['min_stroke']), (t['x'], t['y']), ref=t['ref'], kind=t['kind'])
        if C.get('overlap', True):
            hits = [o for o in others[t['side']] if o[0] != id(t) and o[2].intersection(g).area > 0.01]
            if hits:
                res['overlap'] += 1
                who = sorted({o[1] if o[1] != t['ref'] else 'its own part' for o in hits})
                _flag(out, 'silk', 'warning', '%s overlaps the silkscreen of %s' % (name, ', '.join(who[:4]) + (' ...' if len(who) > 4 else '')),
                      (t['x'], t['y']), ref=t['ref'], kind=t['kind'])
    if C['labels']:
        rx = re.compile(C['label_refs']) if C.get('label_refs') else None
        fx = re.compile(C['label_footprints']) if C.get('label_footprints') else None
        skip = [re.compile(r) for r in _list(C.get('skip_refs'))]
        for f in facts['footprints']:
            if any(r.search(f['ref']) for r in skip):
                continue
            if not ((rx and rx.search(f['ref'])) or (fx and fx.search(f.get('fpid', '')))):
                continue
            if any(t['ref'] == f['ref'] for t in texts):
                continue
            near = _cpoly(f).buffer(C['label_reach'])
            if any(t['kind'] == 'board' and t['side'] == f['side'] and near.intersects(_box(t['bbox'])) for t in texts):
                continue
            res['unlabelled'].append(f['ref'])
            _flag(out, 'silk', 'warning', '%s (%s) is user-facing and has no silkscreen label: show its reference or put '
                  'a text within %.1f mm' % (f['ref'], f.get('value', ''), C['label_reach']), (f['x'], f['y']), ref=f['ref'])


# --- courtyards -----------------------------------------------------------------------------------------------------

FIDUCIAL = re.compile(r'(?i)fiducial')


def copper_pads(facts):
    """the pads that are copper: not paste-only pads (KiCad's 0201 footprints have unnamed F.Paste pads with no net)
    and not fiducials"""
    fid = {f['ref'] for f in facts['footprints'] if FIDUCIAL.search(f.get('fpid', '')) or re.match(r'FID\d', f['ref'])}
    return [p for p in facts['pads'] if p.get('layers', True) and p['ref'] not in fid]


def _pad_geom(p):
    """the pad's copper outline (layout_facts 'poly'), else its box"""
    if p.get('poly'):
        g = _poly(p['poly'])
        if not g.is_empty:
            return g
    return _box(p['bbox'])


def pad_gaps(facts, limit):
    """{(refA, refB): [(gap, netA, netB, padA, padB), ...]} pads of two parts on a shared copper layer closer than
    limit (their boxes), closest first"""
    from shapely import STRtree
    pads = copper_pads(facts)
    boxes = [_pad_geom(p) for p in pads]
    tree = STRtree(boxes)
    out = {}
    for i, p in enumerate(pads):
        for j in tree.query(boxes[i].buffer(limit), 'intersects'):
            j = int(j)
            q = pads[j]
            if j <= i or q['ref'] == p['ref'] or not set(p.get('layers') or ['?']) & set(q.get('layers') or ['?']):
                continue
            d = boxes[i].distance(boxes[j])
            if d < limit - 1e-9:
                a, b = (p, q) if p['ref'] < q['ref'] else (q, p)
                out.setdefault((a['ref'], b['ref']), []).append((round(d, 3), a['net'], b['net'], a['n'], b['n']))
    for v in out.values():
        v.sort()
    return out


def _pair_allowed(C, a, b):
    for pr in C.get('allow') or []:
        x, y = [re.compile(r) for r in pr]
        if (x.fullmatch(a) and y.fullmatch(b)) or (x.fullmatch(b) and y.fullmatch(a)):
            return True
    return any(re.search(r, a) or re.search(r, b) for r in _list(C.get('allow_refs')))


def _gapnote(g):
    d, na, nb, pa, pb = g
    return '%.2f mm %s%s' % (d, _short(na) or '(no net)', '' if na == nb else '/' + (_short(nb) or '(no net)'))


def check_courtyard(facts, C, out):
    """courtyard overlaps (an error unless allowed: allow pairs, allow_refs), and pads of two parts closer than
    pad_gap: different nets an assembly risk, the same net a review note. The nets are in the message"""
    from shapely import STRtree
    fps = facts['footprints']
    polys = [_cpoly(f) for f in fps]
    tree = STRtree(polys)
    res = out.setdefault('courtyard', {'overlaps': [], 'allowed': [], 'close': [], 'missing': [], 'pad_gaps': []})
    if C.get('missing'):
        for f in fps:
            if 'crtyd' in f and not f['crtyd']:         # (facts without courtyards at all: older extracts, tests)
                res['missing'].append(f['ref'])
                _flag(out, 'courtyard', 'warning', '%s has no courtyard: the overlap check uses its outline box' % f['ref'],
                      (f['x'], f['y']), ref=f['ref'], impact='review')
    pg = C.get('pad_gap') or 0.0
    gaps = pad_gaps(facts, max(pg, C.get('same_net_gap') or 0.0)) if pg else {}
    mc = facts.get('min_clearance') or 0.0
    gap = C.get('min_gap') or 0.0
    for i, f in enumerate(fps):
        for j in tree.query(polys[i].buffer(gap) if gap else polys[i], 'intersects'):
            j = int(j)
            if j <= i or fps[j]['side'] != f['side']:
                continue
            a = polys[i].intersection(polys[j]).area
            pr = tuple(sorted((f['ref'], fps[j]['ref'])))
            at = polys[i].intersection(polys[j]).representative_point() if a > 0 else polys[i].centroid
            if a > 1e-4:
                if _pair_allowed(C, *pr):
                    res['allowed'].append(list(pr)); continue
                res['overlaps'].append(list(pr))
                g = gaps.get(pr, [])
                diff = [x for x in g if x[1] != x[2]]
                same = [x for x in g if x[1] == x[2]]
                why = ('; closest pads %s' % ', '.join(_gapnote(x) for x in (diff[:1] + same[:1]))) if g else '; pads clear'
                _flag(out, 'courtyard', 'error', '%s and %s: courtyards overlap (%.3f mm2)%s' % (pr + (a, why)), (at.x, at.y),
                      refs=list(pr), impact='assembly risk' if diff and diff[0][0] < pg else 'review')
            elif gap:
                d = polys[i].distance(polys[j])
                if d < gap - 1e-6:
                    res['close'].append(list(pr))
                    _flag(out, 'courtyard', 'warning', '%s and %s: courtyards %.2f mm apart, the minimum is %.2f mm' % (
                        pr + (d, gap)), (at.x, at.y), refs=list(pr), impact='review')
    fp = {f['ref']: f for f in fps}
    sg = C.get('same_net_gap') or 0.0
    for pr, g in sorted(gaps.items()):
        diff = [x for x in g if x[1] != x[2] and x[0] < pg]
        same = [x for x in g if x[1] == x[2] and x[0] < sg]
        at = fp[pr[0]]['x'], fp[pr[0]]['y']
        if diff:
            x = diff[0]
            res['pad_gaps'].append({'refs': list(pr), 'gap': x[0], 'nets': [x[1], x[2]], 'same_net': False})
            _flag(out, 'pad_gap', 'error', '%s.%s (%s) and %s.%s (%s): pads %.2f mm apart, different nets; the assembly gap is '
                  '%.2f mm' % (pr[0], x[3], _short(x[1]) or '-', pr[1], x[4], _short(x[2]) or '-', x[0], pg), at, refs=list(pr),
                  impact='blocks manufacture' if x[0] < mc - 1e-9 else 'assembly risk')
        elif same:
            x = same[0]
            res['pad_gaps'].append({'refs': list(pr), 'gap': x[0], 'nets': [x[1], x[2]], 'same_net': True})
            _flag(out, 'pad_gap', 'warning', '%s.%s and %s.%s: pads %.2f mm apart, both %s (same net: solder may bridge, '
                  'harmless electrically)' % (pr[0], x[3], pr[1], x[4], x[0], _short(x[1])), at, refs=list(pr), impact='review')


# --- mating clearance -----------------------------------------------------------------------------------------------

def _num(s):
    m = re.search(r'(\d+(?:\.\d+)?)\s*(mm|mil|in)?', str(s))
    if not m:
        return None
    v = float(m.group(1))
    return v * 0.0254 if m.group(2) == 'mil' else v * 25.4 if m.group(2) == 'in' else v


def resolve_model(path, board=None, dirs=()):
    """a 3D model's file on disk (KiCad's ${VAR} paths, the other of .step/.wrl), or None"""
    def sub(m):
        v = m.group(1)
        if v == 'KIPRJMOD' and board:
            return os.path.dirname(board)
        if os.environ.get(v):
            return os.environ[v]
        if re.fullmatch(r'KICAD\d*_3DMODEL_DIR|KISYS3DMOD', v):
            for d in list(dirs) + KICAD_MODELS:
                if os.path.isdir(d):
                    return d
        return m.group(0)
    p = re.sub(r'\$\{(\w+)\}', sub, path)
    if not os.path.isabs(p) and board:
        p = os.path.join(os.path.dirname(board), p)
    stem, ext = os.path.splitext(p)
    for c in [p] + [stem + e for e in ('.step', '.stp', '.STEP', '.wrl', '.WRL') if e.lower() != ext.lower()]:
        if os.path.isfile(c):
            return c
    return None


_STEP_PT = re.compile(r"CARTESIAN_POINT\s*\(\s*'[^']*'\s*,\s*\(\s*([-\d.Ee+]+)\s*,\s*([-\d.Ee+]+)\s*,\s*([-\d.Ee+]+)\s*\)")


@functools.lru_cache(maxsize=512)
def model_box(path):
    """[(x0, y0, z0), (x1, y1, z1)] of a STEP or VRML model in mm, or None"""
    try:
        txt = open(path, 'r', errors='ignore').read()
    except OSError:
        return None
    if path.lower().endswith(('.step', '.stp')):
        pts = np.array([[float(v) for v in m] for m in _STEP_PT.findall(txt)], float)
        unit = 25.4 if re.search(r"CONVERSION_BASED_UNIT\s*\(\s*'INCH'", txt) else 1.0
    else:
        nums = []
        for blk in re.findall(r'point\s*\[([^\]]*)\]', txt):
            nums += [float(v) for v in re.findall(r'[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?', blk)]
        pts = np.array(nums[:len(nums) // 3 * 3], float).reshape(-1, 3)
        if not len(pts):                # primitives: Box { size } placed by the Transform's translation before it
            F = r'([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)'
            tr = [0.0, 0.0, 0.0]; bx = []
            for m in re.finditer(r'translation\s+%s\s+%s\s+%s|Box\s*\{\s*size\s+%s\s+%s\s+%s' % ((F,) * 6), txt):
                if m.group(1) is not None:
                    tr = [float(m.group(k)) for k in (1, 2, 3)]
                else:
                    h = [float(m.group(k)) / 2 for k in (4, 5, 6)]
                    bx += [[tr[0] - h[0], tr[1] - h[1], tr[2] - h[2]], [tr[0] + h[0], tr[1] + h[1], tr[2] + h[2]]]
            pts = np.array(bx, float).reshape(-1, 3)
        unit = 2.54                     # KiCad's VRML models: one unit is 0.1 inch
    if not len(pts):
        return None
    return tuple(pts.min(0) * unit), tuple(pts.max(0) * unit)


def _rot(v, rx, ry, rz):
    x, y, z = v
    for ang, ax in ((rx, 0), (ry, 1), (rz, 2)):
        c, s = math.cos(math.radians(-ang)), math.sin(math.radians(-ang))
        if ax == 0:
            y, z = y * c - z * s, y * s + z * c
        elif ax == 1:
            x, z = x * c + z * s, -x * s + z * c
        else:
            x, y = x * c - y * s, x * s + y * c
    return x, y, z


def model_height(m, board=None, dirs=()):
    """the height above the board of one model entry of layout_facts (scale, rotation, offset applied), or None"""
    p = resolve_model(m.get('path') or m['file'], board, dirs)
    bx = model_box(p) if p else None
    if bx is None:
        return None
    sc, rt, of = m.get('scale', [1, 1, 1]), m.get('rotate', [0, 0, 0]), m.get('offset', [0, 0, 0])
    zs = []
    for cx in (bx[0][0], bx[1][0]):
        for cy in (bx[0][1], bx[1][1]):
            for cz in (bx[0][2], bx[1][2]):
                zs.append(_rot((cx * sc[0], cy * sc[1], cz * sc[2]), *rt)[2] + of[2])
    return max(max(zs), -min(zs), 0.0)


HEIGHT_FIELDS = ('Height', 'height', 'HEIGHT', 'Component Height', 'Height (mm)', 'MaxHeight', 'Max Height')


def part_height(f, board=None, dirs=()):
    """(height mm, where it came from) of a footprint record of layout_facts; (None, None) when unknown"""
    for k in HEIGHT_FIELDS:
        v = (f.get('fields') or {}).get(k)
        if v not in (None, '') and _num(v) is not None:
            return _num(v), 'field %s' % k
    hs = [h for h in (model_height(m, board, dirs) for m in f.get('models', []) if m.get('show', True)) if h is not None]
    if hs:
        return round(float(max(hs)), 3), '3D model'
    for m in f.get('models', []) + [{'file': f.get('fpid', '')}]:
        r = re.search(r'[-_]H(\d+(?:\.\d+)?)(?=[-_.]|$)', os.path.basename(m['file']))
        if r:
            return float(r.group(1)), 'name'
    return None, None


def _pt(x, y):
    from shapely.geometry import Point
    return Point(x, y)


def mating_zone(c, C):
    """(keep-out area, cable direction in board degrees or None) of connector record c. The cable side: exit[ref]
    or exit_angle, degrees in the footprint's own frame (0 = its +X, 90 = its -Y, as KiCad turns parts), turned
    with the part. There the zone reaches exit_keepout from the courtyard, exit_width wide (default the courtyard's
    size plus 2 keepout). A U.FL plug swivels, so the cable side is the one the design routes the cable to"""
    from shapely.geometry import LineString
    cp = _cpoly(c)
    zone = cp.buffer(C['keepout'])
    a = (C.get('exit') or {}).get(c['ref'], C.get('exit_angle'))
    if a is None:
        return zone, None
    ang = math.radians(float(a) + float(c.get('rot') or 0.0))
    dx, dy = math.cos(ang), -math.sin(ang)          # KiCad: y down, angles counter-clockwise on screen
    x0, y0, x1, y1 = cp.bounds
    r = math.hypot(x1 - x0, y1 - y0) / 2
    L = r + C['exit_keepout']
    w = C.get('exit_width') or (2 * r + 2 * C['keepout'])
    strip = LineString([(c['x'], c['y']), (c['x'] + dx * L, c['y'] + dy * L)]).buffer(w / 2, cap_style=2)
    return zone.union(strip), round(math.degrees(ang) % 360, 1)


def check_mating(facts, C, out):
    rx = re.compile(C['parts'])
    fps = facts['footprints']
    conns = [f for f in fps if rx.search(f.get('value', '')) or rx.search(f.get('fpid', ''))]
    res = out.setdefault('mating', {'connectors': [f['ref'] for f in conns], 'tall': [], 'unknown': [], 'heights': {}})
    if not conns:
        return
    board = facts.get('board')
    dirs = _list(C.get('model_dirs'))
    names = {f['ref'] for f in conns}
    skip = re.compile(C['skip']) if C.get('skip') else None
    for c in conns:
        zone, ex = mating_zone(c, C)
        res.setdefault('exit', {})[c['ref']] = ex
        for f in fps:
            if f['ref'] in names or f['side'] != c['side'] or not zone.intersects(_cpoly(f)):
                continue
            if skip and (skip.search(f.get('fpid', '')) or skip.search(f['ref'])):
                continue
            if f['ref'] not in res['heights']:
                res['heights'][f['ref']] = part_height(f, board, dirs)
            h, src = res['heights'][f['ref']]
            d = _cpoly(c).distance(_cpoly(f))
            dc = _cpoly(f).distance(_pt(c['x'], c['y']))
            side = ' on the cable side' if ex is not None and not _cpoly(c).buffer(C['keepout']).intersects(_cpoly(f)) else ''
            if h is None:
                res['unknown'].append([c['ref'], f['ref']])
                if C.get('unknown') in ('warn', 'error'):
                    _flag(out, 'mating', 'warning', '%s is %.1f mm from %s (%s) and its height is unknown: give it a Height '
                          'field or a 3D model' % (f['ref'], d, c['ref'], c.get('value', '')), (f['x'], f['y']),
                          refs=[c['ref'], f['ref']], impact='review')
            elif h > C['max_height'] + 1e-6:
                res['tall'].append([c['ref'], f['ref'], h])
                _flag(out, 'mating', 'error', '%s (%.1f mm tall, from its %s) is %.1f mm from %s (%s), %.1f mm from its centre%s: '
                      'the plug and its extraction tool need %.1f mm clear of parts taller than %.1f mm%s' % (
                          f['ref'], h, src, d, c['ref'], c.get('value', ''), dc, side, C['keepout'], C['max_height'],
                          ' (%.1f mm on the cable side)' % C['exit_keepout'] if ex is not None else ''),
                      (f['x'], f['y']), refs=[c['ref'], f['ref']])


# --- track widths ---------------------------------------------------------------------------------------------------

def _class_width(facts, cls, n, pair=False):
    cw = (facts.get('class_widths') or {}).get(cls(n)) or {}
    return cw.get('dp_width' if pair else 'track')


def _necks(facts, C):
    """per track: True for a neck-down candidate, a segment up to neck_len long with an end at (within neck_reach
    of) a pad of its net"""
    pads = {}
    for p in facts['pads']:
        if p['net']:
            pads.setdefault(p['net'], []).append(p['bbox'])
    r = C['neck_reach']
    out = []
    for t in facts['tracks']:
        hit = False
        if math.hypot(t['b'][0] - t['a'][0], t['b'][1] - t['a'][1]) > C['neck_len']:
            out.append(False); continue
        for b in pads.get(t['net'], []):
            for x, y in (t['a'], t['b']):
                if b[0] - r <= x <= b[2] + r and b[1] - r <= y <= b[3] + r:
                    hit = True; break
            if hit:
                break
        out.append(hit)
    return out


def check_widths(facts, C, P, cls, out, pair_nets=None):
    from .layoutrules import Sel
    skip = Sel(C.get('skip_classes') or [], C.get('skip_nets') or [])
    if pair_nets is None:
        pair_nets = {n for pr in _pairs(facts, P) for n in pr} if P else set()
    neck = _necks(facts, C)
    per = {}
    for i, t in enumerate(facts['tracks']):
        if not t['net'] or t['net'].startswith('unconnected-') or skip(t['net'], cls(t['net'])):
            continue
        e = per.setdefault(t['net'], {'w': {}, 'neck': {}})
        ln = math.hypot(t['b'][0] - t['a'][0], t['b'][1] - t['a'][1])
        w = round(t['w'] / C['tol']) * C['tol'] if C['tol'] else t['w']
        e['neck' if neck[i] else 'w'].setdefault(round(w, 4), [0.0, t['a']])[0] += ln
    res = out.setdefault('widths', [])
    for n, e in sorted(per.items()):
        want = _class_width(facts, cls, n, n in pair_nets)
        main = dict(e['w'])
        # a neck segment as wide as the net's own widths is ordinary track; a narrower one is a neck-down
        for w, v in e['neck'].items():
            if w not in main and not (want and w < want - C['tol'] / 2) and not any(w < m for m in main):
                main[w] = v
        if not main:
            continue
        ws = sorted(main, key=lambda w: -main[w][0])
        rec = {'net': n, 'class': cls(n), 'class_width': want, 'widths': {str(w): round(main[w][0], 2) for w in ws}}
        res.append(rec)
        if len(ws) - 1 > C['max_changes']:
            _flag(out, 'widths', 'warning', '%s (class %s): %d track widths (%s mm) besides neck-downs at pads; one per '
                  'class is the rule (%s mm)' % (_short(n), cls(n), len(ws), ', '.join('%g' % w for w in ws),
                                                 '%g' % want if want else '?'), main[ws[1]][1], net=n)
        elif want and abs(ws[0] - want) > C['tol'] / 2 + 1e-9:
            _flag(out, 'widths', 'warning', '%s (class %s): its tracks are %g mm, the class says %g mm' % (
                _short(n), cls(n), ws[0], want), main[ws[0]][1], net=n)


# --- differential pairs ---------------------------------------------------------------------------------------------

def _pairs(facts, P):
    from .pairs import find_pairs
    nets = sorted({t['net'] for t in facts['tracks'] if t['net']})
    spec = P.get('pairs', 'auto')
    out = find_pairs(nets, 'auto', P.get('suffixes')) if spec == 'auto' else []
    if isinstance(spec, list):
        out += find_pairs(nets, spec)
    elif isinstance(spec, dict):            # {'auto': true, 'list': [[P, N] ...]}
        out += (find_pairs(nets, 'auto', P.get('suffixes')) if spec.get('auto', True) else []) + find_pairs(nets, spec.get('list', []))
    seen, res = set(), []
    for pr in out:
        if pr not in seen:
            seen.add(pr); res.append(pr)
    return res


def _seg_dist(px, py, segs):
    """distance from each point to the nearest of segs (k, 4) -> (n,), and that segment's width index"""
    if not len(segs):
        return np.full(len(px), np.inf), np.zeros(len(px), int)
    ax, ay, bx, by = segs[:, 0], segs[:, 1], segs[:, 2], segs[:, 3]
    dx, dy = bx - ax, by - ay
    L2 = np.where(dx * dx + dy * dy == 0, 1e-12, dx * dx + dy * dy)
    u = np.clip(((px[:, None] - ax) * dx + (py[:, None] - ay) * dy) / L2, 0, 1)
    d = np.hypot(px[:, None] - ax - u * dx, py[:, None] - ay - u * dy)
    k = d.argmin(1)
    return d[np.arange(len(px)), k], k


def _coupled(mine, other, gap, tol, step, loose=None):
    """(length, coupled length, first uncoupled point, [edge gaps]) of the tracks `mine` against `other` (same layer);
    loose: a list that gets (x, y, length) of every uncoupled sample"""
    tot = cpl = 0.0; at = None; gaps = []
    for t in mine:
        segs = [o for o in other if o['layer'] == t['layer']]
        S = np.array([o['a'] + o['b'] for o in segs], float).reshape(-1, 4)
        W = np.array([o['w'] for o in segs], float)
        (ax, ay), (bx, by) = t['a'], t['b']
        ln = math.hypot(bx - ax, by - ay)
        if ln == 0:
            continue
        k = max(1, int(math.ceil(ln / step)))
        u = (np.arange(k) + 0.5) / k
        x, y = ax + (bx - ax) * u, ay + (by - ay) * u
        d, j = _seg_dist(x, y, S)
        edge = d - t['w'] / 2 - (W[j] / 2 if len(W) else 0)
        ok = np.abs(edge - gap) <= tol
        gaps += [float(e) for e in edge if e < 3 * gap]
        tot += ln; cpl += ln * float(ok.mean())
        if loose is not None:
            loose += [(float(x[i]), float(y[i]), ln / k) for i in np.nonzero(~ok)[0]]
        if at is None and not ok.all():
            i = int(np.nonzero(~ok)[0][0]); at = (float(x[i]), float(y[i]))
    return tot, cpl, at, gaps


def check_pairs(facts, P, cls, out):
    res = out.setdefault('diff_pairs', [])
    by = {}
    for t in facts['tracks']:
        by.setdefault(t['net'], []).append(t)
    for p, n in _pairs(facts, P):
        C = dict(P, **(P.get('per_class') or {}).get(cls(p), {}))
        cw = (facts.get('class_widths') or {}).get(cls(p)) or {}
        gap = C.get('gap') or cw.get('dp_gap'); w = C.get('width') or cw.get('dp_width')
        tp, tn = by.get(p, []), by.get(n, [])
        if not tp or not tn:
            continue
        loose = ([], [])
        lp, cp, ap, gp = _coupled(tp, tn, gap, C['gap_tol'], C['step'], loose[0])
        ln, cn, an, gn = _coupled(tn, tp, gap, C['gap_tol'], C['step'], loose[1])
        unc = max(lp - cp, ln - cn)
        mg = round(float(np.median(gp + gn)), 3) if gp + gn else None
        rec = {'p': p, 'n': n, 'class': cls(p), 'len_p': round(lp, 3), 'len_n': round(ln, 3), 'skew': round(abs(lp - ln), 3),
               'uncoupled': round(unc, 2), 'gap': gap, 'width': w, 'measured_gap': mg}
        res.append(rec)
        name = '%s/%s (class %s)' % (_short(p), _short(n), cls(p))
        if abs(lp - ln) > C['length_tol']:
            _flag(out, 'diff_pairs', 'error', '%s: lengths %.2f and %.2f mm differ by %.2f mm, the tolerance is %.2f mm' % (
                name, lp, ln, abs(lp - ln), C['length_tol']), tp[0]['a'], nets=[p, n])
        if unc > C['max_uncoupled']:
            _flag(out, 'diff_pairs', 'warning', '%s: %.1f mm not coupled at the %.3f mm gap (+-%.3f; %s), the limit is %.1f mm' % (
                name, unc, gap, C['gap_tol'], 'mostly %.3f mm apart' % mg if mg is not None else 'never side by side',
                C['max_uncoupled']), ap or an, nets=[p, n])
        _pair_extras(facts, C, p, n, tp, tn, loose, name, rec, out)
        if w:
            neck = _necks({'pads': facts['pads'], 'tracks': tp + tn}, dict(WIDTHS))
            bad = sorted({t['w'] for t, k in zip(tp + tn, neck) if not k and abs(t['w'] - w) > C['width_tol']})
            if bad:
                rec['bad_widths'] = bad
                _flag(out, 'diff_pairs', 'warning', '%s: track widths %s mm away from the pads, the pair width is %g mm' % (
                    name, ', '.join('%g' % x for x in bad), w), tp[0]['a'], nets=[p, n])


def _pair_extras(facts, C, p, n, tp, tn, loose, name, rec, out):
    """PCIe-style care of a pair: the same vias and the same length per layer on both lines (symmetric), a ground
    return via within return_via of each signal via, and the fan-out at each part (AC caps, connector, BGA) within
    fanout_max mm of uncoupled track inside fanout_reach of its pads"""
    gnd = re.compile(C.get('ground') or r'(^|/)GND')
    vp = [v for v in facts.get('vias', []) if v['net'] == p]
    vn = [v for v in facts.get('vias', []) if v['net'] == n]
    if C.get('symmetric'):
        lay = {}
        for t in tp + tn:
            k = 0 if t['net'] == p else 1
            lay.setdefault(t['layer'], [0.0, 0.0])[k] += math.hypot(t['b'][0] - t['a'][0], t['b'][1] - t['a'][1])
        off = {L: abs(a - b) for L, (a, b) in lay.items() if abs(a - b) > C['length_tol']}
        rec['vias'] = [len(vp), len(vn)]
        if len(vp) != len(vn) or off:
            _flag(out, 'diff_pairs', 'warning', '%s: not symmetric: %s' % (name, '; '.join(
                (['%d and %d vias' % (len(vp), len(vn))] if len(vp) != len(vn) else []) +
                ['%s lengths differ by %.2f mm' % (L, d) for L, d in sorted(off.items())])), tp[0]['a'], nets=[p, n])
    if C.get('return_via') and vp + vn:
        gv = np.array([[v['x'], v['y']] for v in facts.get('vias', []) if gnd.search(v['net'])], float).reshape(-1, 2)
        lone = []
        for v in vp + vn:
            d = np.hypot(gv[:, 0] - v['x'], gv[:, 1] - v['y']) if len(gv) else np.array([np.inf])
            if d.min() > C['return_via'] + v['r']:
                lone.append(v)
        rec['no_return_via'] = len(lone)
        if lone:
            _flag(out, 'diff_pairs', 'warning', '%s: %d of its %d signal vias have no ground return via within %.1f mm' % (
                name, len(lone), len(vp + vn), C['return_via']), (lone[0]['x'], lone[0]['y']), nets=[p, n])
    if C.get('fanout_reach') and (loose[0] or loose[1]):
        # the pads of the pair, in clusters (the P and N caps side by side, a connector's two pins, the balls)
        pads = [q for q in facts['pads'] if q['net'] in (p, n)]
        grp = list(range(len(pads)))

        def root(i):
            while grp[i] != i:
                grp[i] = grp[grp[i]]; i = grp[i]
            return i
        for i in range(len(pads)):
            for j in range(i + 1, len(pads)):
                if math.hypot(pads[i]['x'] - pads[j]['x'], pads[i]['y'] - pads[j]['y']) <= 2 * C['fanout_reach']:
                    grp[root(i)] = root(j)
        parts = {}
        cl = {}
        for i, q in enumerate(pads):
            cl.setdefault(root(i), []).append(q)
        for qs in cl.values():
            parts['/'.join(sorted({q['ref'] for q in qs}))] = [(q['x'], q['y']) for q in qs]
        Ls = [np.array(x, float).reshape(-1, 3) for x in loose]
        bad = []
        for ref, xy in sorted(parts.items()):
            P = np.array(xy, float)
            u = []
            for L in Ls:
                d = np.hypot(L[:, None, 0] - P[None, :, 0], L[:, None, 1] - P[None, :, 1]).min(1) if len(L) else np.zeros(0)
                u.append(float(L[d <= C['fanout_reach'], 2].sum()) if len(L) else 0.0)
            if max(u) > C['fanout_max'] or abs(u[0] - u[1]) > C['fanout_skew']:
                bad.append((ref, u))
        rec['fanout'] = {r: [round(x, 2) for x in u] for r, u in bad}
        for ref, u in bad:
            x, y = parts[ref][0]
            _flag(out, 'diff_pairs', 'warning', '%s: the fan-out at %s leaves the pair gap for %.1f and %.1f mm (within %.1f mm of '
                  'its pads; at most %.1f each, and the same on both lines within %.1f): break out symmetrically and keep the gap '
                  'to the pads' % (name, ref, u[0], u[1], C['fanout_reach'], C['fanout_max'], C['fanout_skew']), (x, y), nets=[p, n])


# --- the DRC gate after routing -------------------------------------------------------------------------------------

def gate(d, cfg=None, strict=None, ignored=(), strict_error=None):
    """the routed board's KiCad DRC against the gate (route.json "drc_gate"): {'passed', 'failures': [text],
    'open': [text], 'strict': {type: n}, 'ignored': [check], 'exit_code'}.
    d: drc_summary with added (ours vs pre-existing). strict: drc() of the same board with drc.STRICT forced on (the
    checks a project may ignore, e.g. silk_edge_clearance, missing_courtyard, dangling tracks as errors).
    Fails on violations of fail_on that our copper caused, and on any of fail_any in the strict run (dangling
    tracks and vias, shorts, crossings, whoever made them), except the dangling ends of nets still unconnected
    (partial routes kept on purpose). What is left open (those ends, every unconnected item: a zone-to-zone one is
    still there after the refill, two pours of one net nothing joins) is listed in 'open', and fails the gate too with drc_gate.unconnected. None when the gate is off"""
    from .drc import item
    G = (cfg or {}).get('drc_gate', {})
    if G is False:
        return None
    G = dict(GATE, **(G if isinstance(G, dict) else {}))
    if d is None:
        return {'passed': False, 'failures': ['KiCad DRC did not run'], 'open': [], 'exit_code': G['exit_code']}
    fails, opn = [], []
    if G['strict'] and not strict:
        fails.append('Strict KiCad DRC failed: ' + (strict_error or 'no report'))
    ours = d.get('ours', d.get('violations', {}))
    for k in G['fail_on']:
        if ours.get(k) and not (strict and k in G['fail_any']):
            fails.append('%d %s%s' % (ours[k], k, ' from our copper' if 'ours' in d else ''))
    res = {'ignored': list(ignored)}
    open_nets = set(d.get('unconnected_nets', []))
    ends = d.get('open_ends', 0)
    if strict:
        res['strict'] = dict(strict['violations'])
        partial = 0
        for k in G['fail_any']:
            its = [v for v in strict['items'] if v['type'] == k]
            if k in ('track_dangling', 'via_dangling'):
                part = [v for v in its if any(item(i).get('net') in open_nets for i in v.get('items', []))]
                its = [v for v in its if v not in part]
                partial += len(part)
            if its:
                at = item(its[0]['items'][0]) if its[0].get('items') else {}
                fails.append('%d %s (first: %s at %.2f, %.2f)' % (len(its), k, _short(at.get('net', '')) or '?',
                                                                  at.get('x', 0), at.get('y', 0)))
        ends = partial
    if ends:
        opn.append('%d dangling ends of partial routes' % ends)
    if d.get('unconnected_real'):
        nets = list(d.get('unconnected_nets', [])) + [n for n in d.get('zone_open_nets', []) if n not in d.get('unconnected_nets', [])]
        opn.append('%d unconnected (%s)' % (d['unconnected_real'], ', '.join(_short(n) for n in nets[:8]) + (' ...' if len(nets) > 8 else '')))
    if G['unconnected']:
        fails += opn
    res.update(passed=not fails, failures=fails, open=opn, exit_code=G['exit_code'])
    return res

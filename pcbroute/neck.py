# neck.py : neck-down regions (F5). Inside an area-array part's courtyard, tracks may be narrower and keep a
# smaller clearance than their netclass asks, so nets of a wide class (clocks, power) can pass between the
# balls. Config (top level):
#   neckdown: [{refs: regex, width: mm, clearance: mm, margin: mm}]  (margin: the region reaches that far past the courtyard)
# compiles to cfg['neck_regions'] = [{ref, box: [x0, y0, x1, y1], w, c}] (the courtyard boxes).
# The rule is geometric, so every consumer agrees without extra data in the results: a piece of track whose
# midpoint lies in a region is at most the region's width, and keeps at least the region's clearance (less
# than its class). Stage results split tracks where they cross a region's edge. The KiCad side gets the same
# rule as a custom design rule (condition: intersects the part's courtyard).


def compile_regions(cfg, board):
    from .unblock import crtyd
    rules = cfg.get('neckdown') or []
    if not rules:
        return []
    import re
    cy = crtyd(board)
    out = []
    for r in rules:
        for ref, (side, box) in sorted(cy.items()):
            if re.fullmatch(r['refs'], ref):
                m = float(r.get('margin', 0.0))
                reg = {'ref': ref, 'box': [round(float(v), 4) for v in (box[0] - m, box[1] - m, box[2] + m, box[3] + m)],
                       'w': r.get('width', 0.1), 'c': r.get('clearance', 0.1)}
                if m > 0:
                    reg['area'] = 'pcbroute neck %s' % ref      # the rule area apply writes (KiCad has no "courtyard + m")
                out.append(reg)
    return out


def inside(box, x, y):
    return box[0] <= x <= box[2] and box[1] <= y <= box[3]


def at(regions, x, y):
    """(width cap, clearance cap) at (x, y), or None"""
    best = None
    for r in regions:
        if inside(r['box'], x, y):
            best = (r['w'], r['c']) if best is None else (min(best[0], r['w']), min(best[1], r['c']))
    return best


def width(regions, a, b, w):
    """the width of a piece of track a-b of base width w"""
    if not regions:
        return w
    k = at(regions, (a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
    return min(w, k[0]) if k else w


def cap(regions, a, b):
    """the clearance cap of a piece of track a-b, or None"""
    if not regions:
        return None
    k = at(regions, (a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
    return k[1] if k else None


def _cuts(a, b, box):
    """parameters t in (0, 1) where a-b crosses the box's edge"""
    out = []
    dx, dy = b[0] - a[0], b[1] - a[1]
    for x in (box[0], box[2]):
        if abs(dx) > 1e-12:
            t = (x - a[0]) / dx
            if 1e-9 < t < 1 - 1e-9 and box[1] - 1e-9 <= a[1] + t * dy <= box[3] + 1e-9:
                out.append(t)
    for y in (box[1], box[3]):
        if abs(dy) > 1e-12:
            t = (y - a[1]) / dy
            if 1e-9 < t < 1 - 1e-9 and box[0] - 1e-9 <= a[0] + t * dx <= box[2] + 1e-9:
                out.append(t)
    return out


def split(regions, segs):
    """[(L, a, b)] with every piece cut where it crosses a region's edge"""
    if not regions:
        return segs
    out = []
    for L, a, b in segs:
        ts = sorted({t for r in regions for t in _cuts(a, b, r['box'])})
        if not ts:
            out.append((L, a, b)); continue
        pts = [tuple(a)] + [(a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])) for t in ts] + [tuple(b)]
        pts = [(round(x, 4), round(y, 4)) for x, y in pts]
        for p, q in zip(pts, pts[1:]):
            if p != q:
                out.append((L, p, q))
    return out


def condition(f, k):
    """an item inside the region; a zone's own outline does not count as inside (a pour over the part intersects
    its courtyard too, and would get the neck-down clearance on the whole board), but a track or pad inside still
    keeps the neck-down clearance to the pour"""
    return "(A.Type != 'Zone' && A.%s('%s')) || (B.Type != 'Zone' && B.%s('%s'))" % (f, k, f, k)


def not_zones(text):
    """pcbroute neck-down rules written before zones were handled (a plain A/B intersects test, or the version that
    dropped every pair with a zone): rewritten to condition(); other rules stay as they are"""
    import re

    def fix(m):
        c = m.group(2)
        q = re.match(r"^\(?A\.(intersects\w+)\('([^']*)'\) \|\| B\.\1\('\2'\)\)?"
                     r"(?: && A\.Type != 'Zone' && B\.Type != 'Zone')?$", c.strip())
        return m.group(1) + condition(q.group(1), q.group(2)) + m.group(3) if q else m.group(0)
    text = re.sub(r'(\(rule "pcbroute[^"]*"\s*\(condition ")([^"]*)(")', fix, text)
    # rules written while the width was a cap ((max w), or (min m) (max w)): a floor again, (min m) else (min w).
    # The router narrows only the tracks between the pads, so a power track that merely enters the courtyard
    # broke the cap (hundreds of false track_width errors under a BGA)
    return re.sub(r'(\(rule "pcbroute neck-down[^"]*"\s*\(condition "[^"]*"\)\s*\(constraint track_width )'
                  r'(?:\(min ([^)]*)\) )?\(max ([^)]*)\)\)',
                  lambda m: '%s(min %s))' % (m.group(1), m.group(2) or m.group(3)), text)

def min_track(cfg):
    """the narrowest track the board allows: fab.min_track, else the project's minimum track width, else its
    narrowest netclass track; None when the project says nothing"""
    m = (cfg.get('fab') or {}).get('min_track')
    if m:
        return float(m)
    import json
    try:
        pro = json.load(open(cfg['project']))
    except (OSError, ValueError, KeyError, TypeError):
        return None
    m = (pro.get('board') or {}).get('design_settings', {}).get('rules', {}).get('min_track_width')
    if m:
        return float(m)
    ws = [c.get('track_width') for c in (pro.get('net_settings') or {}).get('classes', []) if c.get('track_width')]
    return float(min(ws)) if ws else None


def dru(regions, base='', min_track=None):
    """KiCad custom rules (.kicad_dru text): the project's own rules, then one rule per region (see condition).
    A region lets tracks inside go down to its width, or to the board's minimum when that is lower (min_track, see
    min_track()). No cap: the router narrows only the tracks between the pads, and a wider track that enters the
    courtyard is legal (KiCad's clearance check still applies to it)"""
    import re
    # a project that took the routed rules back (pcb-router sync) has the regions' rules already: written anew
    for r in regions:
        base = re.sub(r'\(rule "pcbroute neck-down %s".*?\n(?=\(rule |\Z)' % re.escape(r['ref']), '',
                      base + ('' if base.endswith('\n') else '\n'), flags=re.S)
    lines = [l for l in not_zones(base).splitlines() if l.strip() and not l.strip().startswith('(version')]
    out = ['(version 1)'] + lines
    for r in regions:
        f = 'intersectsArea' if r.get('area') else 'intersectsCourtyard'
        k = r.get('area') or r['ref']
        lo = round(min(float(min_track), float(r['w'])), 4) if min_track else r['w']
        out += ['(rule "pcbroute neck-down %s"' % r['ref'],
                '  (condition "%s")' % condition(f, k),
                '  (constraint track_width (min %smm))' % lo,
                '  (constraint clearance (min %smm)))' % r['c']]
    return '\n'.join(out) + '\n'


# ---- sealed pads: parts whose pads a track of the net class can't leave --------------------------------------
# On a fine-pitch part (a 0.4 mm pitch QFN with 0.2 mm pads and a 0.2 mm track and clearance) a track on a pad's
# axis is exactly the clearance away from the next pads. KiCad accepts that, but the router's grid needs a
# margin on top, and its points are not on the pad's axis, so no point on the pad is free and the net can't
# leave it (on an empty board too). sealed_parts finds those parts from the pad geometry alone and says which
# neck-down width would free them.

def _half_axes(pts, x, y, k=6):
    """the four ways out of a pad along its axes, each as points from the centre out to just past its edge"""
    import numpy as np
    P = np.array(pts, float) - (x, y)
    if len(P) < 3:
        return [[(x, y)]]
    vals, vecs = np.linalg.eigh(P.T @ P)
    out = []
    for u in (vecs[:, 0], vecs[:, 1]):
        for s in (1.0, -1.0):
            t1 = float(np.max(P @ (u * s))) + 0.025
            # from one fine cell out: the cell at the centre is a terminal, free whatever is around it
            out.append([(x + s * u[0] * t, y + s * u[1] * t) for t in np.linspace(0.025, t1, k)])
    return out


def sealed_parts(cfg, board, rules=None):
    """{ref: {'pads': [n, ...], 'width': class width, 'clearance': class clearance, 'max_width': the
    widest track (0.005 mm steps) that leaves every one of them on the grid, or 0}}. Only pads of signal nets with
    two or more pads; pads inside a neckdown region are checked with its width and clearance."""
    import math
    from .nets import is_power as power_net
    from .pins import polydist
    from .rules import Rules
    R = rules or Rules(cfg['project'], cfg.get('rules'))
    regions = cfg.get('neck_regions')
    if regions is None:
        regions = compile_regions(cfg, board)
    M = cfg.get('margin', 0.01); FG = cfg.get('grid', 0.05) / 2
    polys = {}
    for L, ss in board['shapes'].items():
        for s in ss:
            if s['k'] == 'poly' and s.get('ref') and '.' in s['ref']:
                polys.setdefault(L, []).append(s)
    npads = {}          # distinct (part, pad number) per net: two pads of one number are one terminal
    for p in board['pads']:
        npads.setdefault(p['net'], set()).add((p['ref'], p['n']))
    npads = {n: len(v) for n, v in npads.items()}
    found = {}          # (ref, n) -> [sealed?, max width] per pad of that number
    for p in board['pads']:
        net = p['net']
        if p['th'] or not net or power_net(net) or npads.get(net, 0) < 2 or net.startswith('unconnected-'):
            continue
        L = p['layers'][0] if p['layers'] else None
        # the pad's own copper: its shapes that hold its centre (a part may have two pads of one number)
        own = [s for s in polys.get(L, []) if s['ref'] == '%s.%s' % (p['ref'], p['n']) and polydist(p['x'], p['y'], s['pts']) == 0.0]
        if not own:
            continue
        w = R.width(net); c = R.clearance(net)
        k = at(regions, p['x'], p['y'])
        if k:
            w = min(w, k[0]); c = min(c, k[1])
        reach = 1.0 + w + c
        others = [s for s in polys.get(L, []) if s.get('net') != net and
                  min(v[0] for v in s['pts']) < p['x'] + reach and max(v[0] for v in s['pts']) > p['x'] - reach and
                  min(v[1] for v in s['pts']) < p['y'] + reach and max(v[1] for v in s['pts']) > p['y'] - reach]
        if not others:
            continue
        # a track leaves along one of the pad's axes, from the centre out past its edge: the tightest spot on
        # the best of the four ways decides
        best = -1.0
        for half in _half_axes([v for s in own for v in s['pts']], p['x'], p['y']):
            # (a pad's own clearance is not capped by a region: KiCad puts it before the custom rules)
            sl = min(polydist(x, y, s['pts']) - max(c, min(R.clearance(s['net']) if s['net'] else R.min_clearance,
                                                           k[1] if k else 9.0), s.get('cl') or 0.0)
                     for x, y in half for s in others)
            best = max(best, sl)
        hw = best - M - FG / 2          # the half width a track on the grid may have there
        found.setdefault((p['ref'], p['n']), []).append((hw < w / 2 - 1e-9, max(0.0, math.floor(2 * hw / 0.005 + 1e-6) * 0.005), w, c))
    out = {}
    for (ref, n), v in sorted(found.items()):
        if not all(x[0] for x in v):        # another pad of the number has room: the net leaves there
            continue
        mw = round(max(x[1] for x in v), 3); w = max(x[2] for x in v); c = max(x[3] for x in v)
        e = out.setdefault(ref, {'pads': [], 'width': w, 'clearance': c, 'max_width': mw})
        e['pads'].append(n)
        e['width'] = max(e['width'], w); e['clearance'] = max(e['clearance'], c); e['max_width'] = min(e['max_width'], mw)
    return out


def sealed_advice(cfg, board, rules=None):
    """(level, message) per part with sealed pads, for `pcb-router check` and `explain` (nothing without the
    project's net classes)"""
    import os
    from .rules import Rules
    if rules is None and not os.path.exists(cfg.get('project') or ''):
        return []
    R = rules or Rules(cfg['project'], cfg.get('rules'))
    import json
    try:
        bmin = json.load(open(cfg['project'])).get('board', {}).get('design_settings', {}).get('rules', {}).get('min_track_width')
    except (OSError, ValueError, KeyError, TypeError):
        bmin = None
    out = []
    for ref, e in sorted(sealed_parts(cfg, board, R).items()):
        head = ('%s: %d pads (%s) can\'t be left by a %.3g mm track at %.3g mm clearance on the router\'s grid: the '
                'pads around them are too close, and those nets stay unconnected' %
                (ref, len(e['pads']), ', '.join(sorted(e['pads'], key=lambda n: (len(n), n))[:8]) + (' ...' if len(e['pads']) > 8 else ''),
                 e['width'], e['clearance']))
        if e['max_width'] <= 0:
            out.append(('warn', head + '. Even a very narrow track does not fit: a neckdown rule with a smaller clearance, or route them by hand'))
            continue
        tip = ('. A neckdown rule frees them: "neckdown": [{"refs": "%s", "width": %.3g, "clearance": %.3g}] '
               '(tracks %.3g mm wide inside the part\'s courtyard)' % (ref, e['max_width'], e['clearance'], e['max_width']))
        if bmin and e['max_width'] < bmin - 1e-9:
            tip += ', narrower than the board\'s %.3g mm minimum track width: only if your fab allows it' % bmin
        out.append(('warn', head + tip))
    return out

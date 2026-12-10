# fence.py : ground via fences along RF tracks (route.json layout_rules.fence; pcb-router fence, the finish step).
#
# Along both sides of every RF track (the RF netclasses, outside the RF parts' own outlines), a through via of the
# ground net every `pitch` mm, its centre `gap` mm from the track's edge plus the via radius. A spot is used only
# when it keeps every rule to the copper already there (other nets' tracks, pads and vias with the larger netclass
# clearance, hole to hole, the board edge, rule areas without vias), lies in a ground fill on some layer (so the via
# connects), and has no ground via within `pitch` / 2 already. Plain python on the layout facts: the KiCad side only
# adds the vias (edit_kicad.py add_vias).
import math
import re

from . import layoutrules as LR

DEFAULT = {'pitch': 1.0, 'gap': 0.25, 'net': 'GND', 'via': None, 'skip_parts': True, 'layers': None}


def plan(facts, cfg=None):
    """-> {'vias': [{'x', 'y', 'net', 'via'}], 'nets': {rf net: count}, 'refused': n, 'net': ground net, 'via': [d, drill]}"""
    import numpy as np
    import shapely
    from shapely.geometry import Point, box as sbox
    S = LR.settings(cfg) or LR.settings({})
    F = dict(DEFAULT, **(S['fence'] or {}))
    nc = facts.get('netclass', {})
    cls = lambda n: nc.get(n, 'Default')
    sel = LR.Sel(F.get('classes') or [S['rf_classes']], F.get('nets') or [])
    gname = F['net']
    if gname not in nc:
        hits = [n for n in nc if re.search(S['ground'], n)]
        if not hits:
            raise ValueError('fence: no ground net %r on the board' % gname)
        gname = 'GND' if 'GND' in hits else hits[0]
    d, drill = F['via'] or facts.get('via') or [0.35, 0.2]
    r = d / 2
    clr = facts.get('clearance', {})
    cl = lambda n: max(clr.get(n, 0.0), facts.get('min_clearance', 0.1), clr.get(gname, 0.0))
    h2h = facts.get('hole_to_hole', 0.25)
    # obstacles
    segs, pads, holes = [], [], []
    for t in facts['tracks']:
        if t['net'] != gname:
            segs.append((t['a'], t['b'], t['w'] / 2, cl(t['net'])))
    for p in facts['pads']:
        pads.append((sbox(*p['bbox']), cl(p['net']) if p['net'] != gname else 0.05))
    for v in facts['vias']:
        holes.append((v['x'], v['y'], v['r'], v['net']))
    seg_geo = [shapely.LineString([a, b]) if a != b else shapely.Point(a) for a, b, _, _ in segs]
    tree_s = shapely.STRtree(seg_geo) if seg_geo else None
    tree_p = shapely.STRtree([g for g, _ in pads]) if pads else None
    H = np.array([(x, y) for x, y, _, _ in holes], float).reshape(-1, 2)
    outline = LR.rings_poly(facts.get('outline'))
    edge = outline.boundary
    ec = facts.get('edge_clearance', 0.5)
    novia = [LR.rings_poly(a['pts']) for a in facts.get('rule_areas', []) if 'vias' in a.get('no', [])]
    gfill = shapely.union_all([LR.rings_poly(z['fill']) for z in facts['zones'] if z['net'] == gname]) if facts['zones'] else None
    if gfill is not None:
        shapely.prepare(gfill)
    gv = [(x, y) for x, y, _, n in holes if n == gname]
    boxes = []
    if F.get('skip_parts', True):
        rf_refs = {p['ref'] for p in facts['pads'] if p['net'] and sel(p['net'], cls(p['net']))}
        boxes = [f['bbox'] for f in facts['footprints'] if f['ref'] in rf_refs]
    placed, per, refused = [], {}, 0
    why = {}

    def ok(x, y):
        P = Point(x, y)
        if not outline.contains(P) or edge.distance(P) < ec + r:
            return 'edge'
        if any(g.distance(P) < r for g in novia):         # the whole via, not only its centre (KiCad's DRC)
            return 'rule area'
        if gfill is not None and not gfill.contains(P):
            return 'no ground fill'
        if len(H):
            dd = np.hypot(H[:, 0] - x, H[:, 1] - y)
            for k in np.nonzero(dd < 2.0)[0]:
                hx, hy, hr, hn = holes[k]
                if dd[k] < drill + h2h:                     # hole to hole (drills: assume the same as ours)
                    return 'hole to hole'
                if hn != gname and dd[k] < hr + r + cl(hn):
                    return 'via'
        if tree_s is not None:
            for k in tree_s.query(P.buffer(2.0)):
                a, b, hw, c = segs[k]
                if seg_geo[k].distance(P) < hw + r + c:
                    return 'track'
        if tree_p is not None:
            for k in tree_p.query(P.buffer(2.0)):
                g, c = pads[k]
                if g.distance(P) < r + c:
                    return 'pad'
        return None
    placed_xy = []
    for t in facts['tracks']:
        if not sel(t['net'], cls(t['net'])) or (F['layers'] and t['layer'] not in F['layers']):
            continue
        (ax, ay), (bx, by) = t['a'], t['b']
        ln = math.hypot(bx - ax, by - ay)
        if ln < 1e-6:
            continue
        ux, uy = (bx - ax) / ln, (by - ay) / ln
        nx, ny = -uy, ux
        off = t['w'] / 2 + max(F['gap'], cl(t['net'])) + r + 0.01     # a hair over the rule: the spot is rounded to 1 um
        k = max(1, int(round(ln / F['pitch'])))
        for i in range(k + 1):
            s = ln * i / k
            cx, cy = ax + ux * s, ay + uy * s
            if any(b[0] <= cx <= b[2] and b[1] <= cy <= b[3] for b in boxes):
                continue
            for side in (1, -1):
                x, y = round(cx + side * nx * off, 3), round(cy + side * ny * off, 3)
                if any(math.hypot(gx - x, gy - y) < F['pitch'] / 2 for gx, gy in gv):
                    continue                              # a ground via there already
                if any(math.hypot(px - x, py - y) < 0.9 * F['pitch'] for px, py in placed_xy):
                    continue
                bad = ok(x, y)
                if not bad:
                    placed_xy.append((x, y))
                    placed.append({'x': x, 'y': y, 'net': gname, 'via': [d, drill]})
                    per[t['net']] = per.get(t['net'], 0) + 1
                else:
                    refused += 1; why[bad] = why.get(bad, 0) + 1
    return {'vias': placed, 'nets': per, 'refused': refused, 'why': why, 'net': gname, 'via': [d, drill]}

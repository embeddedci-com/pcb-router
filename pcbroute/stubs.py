# stubs.py : track hygiene on a finished board (route.json "finish.stubs", pcb-router stubs). Plain python on the
# layout facts (edit_kicad.py layout_facts: tracks with their uuid, vias, pads with their outline, zone fills).
#   pour stubs   a track end that touches no pad, via or other track of its net goes, segment by segment back to
#                where it branches. That includes a track that runs into its net's copper pour and stops there:
#                KiCad's DRC passes it (the pour connects it) but it serves nothing. A track that is the only way
#                a pad reaches the pour stays, and is reported: that pad wants a via.
#   off-centre   a track that ends beside a small pad (its copper overlaps the pad, its end is not at the centre)
#                is extended to the pad's centre.
#   short        a segment shorter than 2x its width whose removal disconnects nothing goes.
#   collinear    two segments of one net, layer and width that meet end to end in a straight line, with nothing
#                else at the joint, become one.
# Locked tracks stay as they are (all of them with locked=True; a function picks, as the run does for the router's
# own locked copper).
# Nothing here changes what is connected to what: every removal is checked against the net's connectivity
# (pads, vias, tracks and zone fill islands).
import math

DEFAULTS = {'snap_tol': 0.05, 'snap_max': 1.0, 'short_factor': 2.0, 'merge': True, 'snap': True, 'short': True,
            'pour': True}
EPS = 1e-3


def _shp():
    from shapely.geometry import Point, LineString, box
    from shapely import STRtree
    return Point, LineString, box, STRtree


def _pad_geom(p):
    from .quality import _pad_geom as g
    return g(p)


def _fill(facts):
    """{(net, layer): [polygon, ...]} the filled islands of each net's zones"""
    from .layoutrules import rings_poly
    out = {}
    for z in facts.get('zones', []):
        g = rings_poly(z.get('fill') or [])
        if g.is_empty:
            continue
        out.setdefault((z['net'], z['layer']), []).extend(list(getattr(g, 'geoms', [g])))
    return out


class Net:
    """the copper of one net: nodes (segments, vias, pads, fill islands) and what touches what"""

    def __init__(self, net, segs, vias, pads, fills, layers):
        Point, LineString, box, STRtree = _shp()
        self.net = net
        self.nodes = []             # (kind, record, layers, geometry)
        for s in segs:
            self.nodes.append(('seg', s, {s['layer']}, LineString([s['a'], s['b']]).buffer(s['w'] / 2) if s['a'] != s['b']
                               else Point(s['a']).buffer(s['w'] / 2)))
        for v in vias:
            self.nodes.append(('via', v, set(layers), Point(v['x'], v['y']).buffer(v['r'])))
        for p in pads:
            self.nodes.append(('pad', p, set(p.get('layers') or []), _pad_geom(p)))
        for (L, poly) in fills:
            self.nodes.append(('fill', {'layer': L}, {L}, poly))
        self.tree = STRtree([n[3] for n in self.nodes])
        self.adj = [set() for _ in self.nodes]
        for i, n in enumerate(self.nodes):
            for j in self.tree.query(n[3], 'intersects'):
                j = int(j)
                if j != i and n[2] & self.nodes[j][2] and not (n[0] == 'fill' and self.nodes[j][0] == 'fill'):
                    kinds = {n[0], self.nodes[j][0]}
                    if kinds in ({'seg'}, {'seg', 'via'}) and not (n[0] == 'seg' and self._joined(n[1], self.nodes[j])) \
                            and not (self.nodes[j][0] == 'seg' and self._joined(self.nodes[j][1], n)):
                        continue            # copper that only overlaps: KiCad joins a track at its ends
                    self.adj[i].add(j)
        self.gone = set()

    @staticmethod
    def _joined(s, other):
        """an end of segment s lies on the copper of node other"""
        Point = _shp()[0]
        return any(other[3].intersects(Point(e).buffer(EPS)) for e in (s['a'], s['b']))

    def comps(self, without=()):
        """component label per node (removed nodes and `without` left out)"""
        skip = self.gone | set(without)
        lab = {}
        k = 0
        for i in range(len(self.nodes)):
            if i in skip or i in lab:
                continue
            st = [i]; lab[i] = k
            while st:
                x = st.pop()
                for y in self.adj[x]:
                    if y not in skip and y not in lab:
                        lab[y] = k; st.append(y)
            k += 1
        return lab

    def pad_partition(self, without=()):
        lab = self.comps(without)
        pads = [i for i, n in enumerate(self.nodes) if n[0] == 'pad']
        groups = {}
        for i in pads:
            groups.setdefault(lab.get(i), set()).add(i)
        return sorted(tuple(sorted(g)) for g in groups.values())

    def at_end(self, i, e):
        """the live nodes (not fill) an end of segment i connects to: a track or via its end point is on, a pad its
        copper overlaps (KiCad connects a track that only overlaps a pad's edge)"""
        s = self.nodes[i][1]
        near = self.at_point(s['layer'], e, s['w'] / 2)
        Point = _shp()[0]
        P = Point(e).buffer(EPS)
        return [j for j in near if j != i and (self.nodes[j][0] == 'pad' or self.nodes[j][3].intersects(P))]

    def at_point(self, L, e, r=0.0):
        """the live nodes (not fill) on layer L whose copper comes within r of point e"""
        Point = _shp()[0]
        P = Point(e).buffer(max(r, EPS))
        return [int(j) for j in self.tree.query(P, 'intersects') if int(j) not in self.gone and self.nodes[int(j)][0] != 'fill'
                and L in self.nodes[int(j)][2] and self.nodes[int(j)][3].intersects(P)]

    def in_fill(self, i, e):
        Point = _shp()[0]
        L = self.nodes[i][1]['layer']
        P = Point(e)
        return any(n[0] == 'fill' and n[1]['layer'] == L and n[3].intersects(P) for k, n in enumerate(self.nodes)
                   if k not in self.gone)


def plan(facts, cfg=None, nets=None, locked=False, keep_length=None):
    """{'remove': [uuid], 'add': [track], 'stubs': [...], 'kept': [...], 'snapped': [...], 'short': [...],
    'merged': [...]}: the edits that tidy the tracks of facts (all nets, or `nets`). Locked tracks stay unless
    locked is True, or a function of the track that says True. keep_length: nets routed to a length (differential
    pairs, impedance and RF nets, as straighten.excluded gives them): their dead stubs still go, but their ends are
    not moved to a pad centre, their short pieces stay and their runs are not merged"""
    keep_length = keep_length or {}
    st = ((cfg or {}).get('finish') or {}).get('stubs')
    C = dict(DEFAULTS, **(st if isinstance(st, dict) else {}))
    fills = _fill(facts)
    layers = facts.get('layers') or sorted({t['layer'] for t in facts['tracks']})
    by = {}
    for t in facts['tracks']:
        if t.get('net') and (nets is None or t['net'] in nets):
            by.setdefault(t['net'], {'segs': [], 'vias': [], 'pads': []})['segs'].append(t)
    for v in facts['vias']:
        if v['net'] in by:
            by[v['net']]['vias'].append(v)
    from .quality import copper_pads
    for p in copper_pads(facts):
        if p['net'] in by:
            by[p['net']]['pads'].append(p)
    out = {'remove': [], 'add': [], 'stubs': [], 'kept': [], 'snapped': [], 'short': [], 'merged': []}
    for n, d in sorted(by.items()):
        fl = [(L, g) for (nn, L), gs in fills.items() if nn == n for g in gs]
        N = Net(n, d['segs'], d['vias'], d['pads'], fl, layers)
        _tidy(N, dict(C, snap=False, short=False, merge=False) if n in keep_length else C, out, locked)
    return out


def _len(s):
    return math.hypot(s['b'][0] - s['a'][0], s['b'][1] - s['a'][1])


def _rec(s, **kw):
    r = {'net': s['net'], 'layer': s['layer'], 'a': s['a'], 'b': s['b'], 'w': s['w']}
    r.update(kw)
    return r


def _tidy(N, C, out, locked=False):
    lk = locked if callable(locked) else (lambda s: bool(locked))
    segs = [i for i, n in enumerate(N.nodes) if n[0] == 'seg' and not n[1].get('arc')     # arcs stay as they are
            and not (n[1].get('locked') and not lk(n[1]))]
    base = N.pad_partition()

    def drop(i, why, lst, **kw):
        N.gone.add(i)
        s = N.nodes[i][1]
        if s.get('id'):
            out['remove'].append(s['id'])
        else:                       # a segment this plan added (a merge): it is simply not added
            out['add'] = [t for t in out['add'] if t is not s]
        lst.append(_rec(s, why=why, **kw))

    # 1 pour stubs and open ends, back to the branch (and short leftovers, which can hide a stub's end)
    kept = set()
    changed = True
    while changed:
        changed = False
        if C['short']:
            changed = _short(N, C, segs, base, out, drop)
        if C['pour']:
            for i in segs:
                if i in N.gone or i in kept:
                    continue
                s = N.nodes[i][1]
                for e in (s['a'], s['b']):
                    if N.at_end(i, e):
                        continue
                    kind = 'pour' if N.in_fill(i, e) else 'open'
                    if N.pad_partition([i]) != base:
                        kept.add(i)
                        out['kept'].append(_rec(s, end=e, why='the only way its pads reach the pour: give the pad a via'
                                                if kind == 'pour' else 'removing it disconnects a pad'))
                    else:
                        drop(i, kind, out['stubs'], end=e)
                        changed = True
                    break
    # 2 ends beside a small pad: extend to its centre
    if C['snap']:
        for i in segs:
            if i in N.gone:
                continue
            s = N.nodes[i][1]
            for e in (s['a'], s['b']):
                for j in N.at_end(i, e):
                    if N.nodes[j][0] != 'pad':
                        continue
                    p = N.nodes[j][1]
                    b = p['bbox']
                    if max(b[2] - b[0], b[3] - b[1]) > C['snap_max']:
                        continue
                    c = [p['x'], p['y']]
                    if math.hypot(e[0] - c[0], e[1] - c[1]) <= C['snap_tol']:
                        continue
                    if any(N.nodes[k][0] == 'seg' and _touches_point(N.nodes[k][1], c) for k in N.at_end(i, e) if k != j) or \
                            _touches_point(s, c, tol=C['snap_tol']):
                        continue
                    t = {'net': s['net'], 'layer': s['layer'], 'a': list(e), 'b': c, 'w': s['w']}
                    out['add'].append(t)
                    out['snapped'].append(_rec(s, end=e, pad='%s.%s' % (p['ref'], p['n']),
                                               off=round(math.hypot(e[0] - c[0], e[1] - c[1]), 3)))
    # 4 collinear runs
    if C['merge']:
        _merge(N, segs, out)


def _short(N, C, segs, base, out, drop):
    """segments shorter than short_factor x their width that add no connection: they lie wholly on one pad or via
    (and are not the piece that brings a track to its centre)"""
    did = False
    for i in segs:
        if i in N.gone:
            continue
        s = N.nodes[i][1]
        if _len(s) >= C['short_factor'] * s['w']:
            continue
        both = {j for j in set(N.at_end(i, s['a'])) & set(N.at_end(i, s['b'])) if N.nodes[j][0] in ('pad', 'via')
                and N.nodes[j][3].contains(N.nodes[i][3])}         # lies wholly on one pad or via
        if any(_centre_of(N.nodes[j], e, C['snap_tol']) for j in N.at_end(i, s['a']) + N.at_end(i, s['b'])
               for e in (s['a'], s['b'])):
            continue                # the piece that brings a track to a pad's or via's centre
        if both and N.pad_partition([i]) == base:
            drop(i, 'short', out['short']); did = True
    return did


def _centre_of(node, e, tol):
    kind, r = node[0], node[1]
    if kind not in ('pad', 'via'):
        return False
    return math.hypot(e[0] - r['x'], e[1] - r['y']) <= tol


def _touches_point(s, c, tol=EPS):
    from .quality import _seg_dist
    import numpy as np
    d, _ = _seg_dist(np.array([c[0]]), np.array([c[1]]), np.array([s['a'] + s['b']], float))
    return float(d[0]) <= tol


def _merge(N, segs, out):
    """join two segments that meet end to end in line (same layer and width), nothing else at the joint"""
    cur = {i: N.nodes[i][1] for i in segs if i not in N.gone}
    ends = {}
    for i, s in cur.items():
        for e in (s['a'], s['b']):
            ends.setdefault((round(e[0], 4), round(e[1], 4), s['layer']), []).append(i)
    nk = len(N.nodes)
    for key in sorted(ends):
        ids = [i for i in ends[key] if i in cur]
        if len(ids) != 2:
            continue
        x, y, L = key
        i, j = ids
        s, t = cur[i], cur[j]
        if abs(s['w'] - t['w']) > 1e-6:
            continue
        p = (x, y)
        if [k for k in N.at_point(L, p) if k not in (i, j)]:
            continue
        a = s['a'] if _far(s['a'], p) else s['b']           # the far ends
        b = t['a'] if _far(t['a'], p) else t['b']
        ux, uy = p[0] - a[0], p[1] - a[1]; vx, vy = b[0] - p[0], b[1] - p[1]
        lu, lv = math.hypot(ux, uy), math.hypot(vx, vy)
        if lu < EPS or lv < EPS or abs(ux * vy - uy * vx) > 1e-4 * lu * lv or ux * vx + uy * vy <= 0:
            continue
        m = {'net': s['net'], 'layer': L, 'a': list(a), 'b': list(b), 'w': s['w']}
        for k, r in ((i, s), (j, t)):
            if r.get('id'):
                out['remove'].append(r['id'])
            else:
                out['add'] = [q for q in out['add'] if q is not r]
            if k < len(N.nodes):
                N.gone.add(k)
            del cur[k]
        out['add'].append(m)
        nk += 1
        cur[nk] = m
        for e in (a, b):
            ke = (round(e[0], 4), round(e[1], 4), L)
            ends[ke] = [nk if q in (i, j) else q for q in ends.get(ke, [])]
        out['merged'].append({'net': s['net'], 'layer': L, 'a': list(a), 'b': list(b), 'at': [x, y]})


def _far(e, p):
    return math.hypot(e[0] - p[0], e[1] - p[1]) > EPS


def covered_tracks(facts, tracks):
    """Straight segments whose entire copper, including both round ends, is
    inside one filled island of their own net. Keep a margin for rounding."""
    from shapely.geometry import LineString
    fills = _fill(facts)
    vias = {}
    for v in facts['vias']:
        vias.setdefault(v['net'], []).append(v)
    out = []
    for t in tracks:
        islands = fills.get((t['net'], t['layer']))
        if not islands or t.get('arc') or not t.get('id') or t['a'] == t['b']:
            continue
        # Keep short links that centre the end of a longer track on a via.
        if any(max(math.dist((v['x'], v['y']), t[k]) for k in ('a', 'b')) <= v['r'] + t['w'] / 2 + EPS
               for v in vias.get(t['net'], ())):
            continue
        line = LineString([t['a'], t['b']])
        if any(g.contains(line) and g.boundary.distance(line) > t['w'] / 2 + EPS for g in islands):
            out.append(t)
    return out

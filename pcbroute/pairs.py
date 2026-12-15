# pairs.py : differential pairs routed together. The pair is routed as one fat net along its
# centreline (width 2w + gap, clear of both nets' neighbours) between two breakout points a little
# away from the pads. The centreline is then offset to the P and N tracks; a layer change becomes a
# via pair side by side. The short fan-in from each pad to its track is left to the normal router.
# When P and N swap sides between the ends, `pair_crossover` lets them swap at a layer change (a via
# crossover); without it, or without room, the pair falls back to two separate nets, and the log says so.
import math, re
import numpy as np
from shapely.geometry import LineString, Point
from shapely.ops import substring, unary_union

PAIR_RE = [(r'^(.*)_P$', r'\1_N'), (r'^(.*)_N$', None), (r'^(.*)\+$', r'\1-'), (r'^(.*)P$', r'\1N')]


# pair name endings for pairs: "auto" (config: pair_suffixes). _P_C / _N_C: a lane after its AC coupling caps
SUFFIXES = [['_P', '_N'], ['+', '-'], ['_P_C', '_N_C']]


def mate(n, suffixes=None):
    """(P, N) of the pair n belongs to by its name, or None"""
    for sp, sn in (suffixes or SUFFIXES):
        if n.endswith(sp):
            return n, n[:len(n) - len(sp)] + sn
        if n.endswith(sn):
            return n[:len(n) - len(sn)] + sp, n
    return None


def crosses(pp, pn):
    """pp, pn: the two pads ({'x', 'y'}) of P and of N, two-pad nets. True when P and N swap sides between the
    ends (looking from one end to the other, P is left of N at one end and right of it at the other), so two
    tracks side by side cannot join them without crossing; None when the pads don't form two ends"""
    if len(pp) != 2 or len(pn) != 2:
        return None
    d = lambda a, b: math.hypot(a['x'] - b['x'], a['y'] - b['y'])
    p0, p1 = pp
    n0, n1 = (pn[0], pn[1]) if d(p0, pn[0]) + d(p1, pn[1]) <= d(p0, pn[1]) + d(p1, pn[0]) else (pn[1], pn[0])
    if max(d(p0, n0), d(p1, n1)) >= 0.5 * min(d(p0, p1), d(n0, n1)):
        return None                     # not two ends with P and N close together at each
    dx = (p1['x'] + n1['x'] - p0['x'] - n0['x']) / 2; dy = (p1['y'] + n1['y'] - p0['y'] - n0['y']) / 2

    def side(a, b):
        c = dx * (a['y'] - b['y']) - dy * (a['x'] - b['x'])
        return 0 if abs(c) < 0.2 * d(a, b) * math.hypot(dx, dy) else (1 if c > 0 else -1)
    s0, s1 = side(p0, n0), side(p1, n1)
    if s0 == 0 or s1 == 0:
        return None
    return s0 != s1


def find_pairs(nets, spec, suffixes=None):
    """spec: 'auto' (names ending in a pair of `suffixes`: X_P/X_N, X+/X-) or a list of [P, N] (exact names or regexes)"""
    ns = list(nets); have = set(ns)
    if spec in (None, False, 'off'):
        return []
    if spec == 'auto':
        out = []
        for n in ns:
            for sp, sn in (suffixes or SUFFIXES):
                if n.endswith(sp) and n[:len(n) - len(sp)] + sn in have:
                    out.append((n, n[:len(n) - len(sp)] + sn))
        return out
    out = []
    for p, q in spec:
        P = [n for n in ns if n == p or re.fullmatch(p, n)]
        N = [n for n in ns if n == q or re.fullmatch(q, n)]
        if len(P) == 1 and len(N) == 1:
            out.append((P[0], N[0]))
    return out


def pair_rules(R, net, st):
    c = R.classes.get(R.netclass(net), {})
    w = st.get('pair_width') or c.get('diff_pair_width') or R.width(net)
    g = st.get('pair_gap') or c.get('diff_pair_gap') or R.clearance(net)
    return w, max(g, R.clearance(net))


def _unit(dx, dy):
    d = math.hypot(dx, dy) or 1.0
    return dx / d, dy / d


def plan_pairs(ctx, lg):
    """route the stage's pairs; sets ctx.pair_terms {net: terms} for the fan-in"""
    st = ctx.st; R = ctx.R; m = ctx.m; r = ctx.r
    ctx.pair_terms = {}; ctx.pairs_done = []; ctx.pairs_failed = []; ctx.pairs_crossover = []
    pairs = find_pairs(ctx.nets, st.get('pairs'), ctx.cfg.get('pair_suffixes'))
    for P, N in pairs:
        why = _one(ctx, P, N)
        name = '%s/%s' % (P.split('/')[-1], N.split('/')[-1])
        if why:
            ctx.pairs_failed.append({'pair': [P, N], 'why': why})
            lg('  pair %s: %s, routed as two nets' % (name, why))
        else:
            ctx.pairs_done.append([P, N])
            lg('  pair %s: routed together%s' % (name, ', with a via crossover' if [P, N] in ctx.pairs_crossover else ''))


def _ends(ctx, P, N, couple=3.0):
    """the pair's two ends [(P pad, N pad), (P pad, N pad)]. With two pads per net: each P pad with the nearer
    N pad. With more (an RF pair through a filter: ball, inductor, capacitor), the pair leg is the closest P/N
    couple (two balls side by side) and the couple nearest to it of the rest, whose pads are at most `couple`
    mm apart (the filter's first parts). The other pads are joined to the pair by the normal router."""
    pp = [p for p in ctx.pads.get(P, [])]; pn = [p for p in ctx.pads.get(N, [])]
    if len(pp) < 2 or len(pn) < 2:
        return None
    if len(pp) > 2 or len(pn) > 2:
        d = lambda a, b: math.dist((a['x'], a['y']), (b['x'], b['y']))
        cs = sorted(((d(a, b), i, j) for i, a in enumerate(pp) for j, b in enumerate(pn)), key=lambda t: (t[0], t[1], t[2]))
        _, i0, j0 = cs[0]
        mid = lambda a, b: ((a['x'] + b['x']) / 2, (a['y'] + b['y']) / 2)
        m0 = mid(pp[i0], pn[j0])
        rest = [(math.dist(mid(pp[i], pn[j]), m0), i, j) for dd, i, j in cs[1:] if i != i0 and j != j0 and dd <= couple]
        if not rest:
            return None
        _, i1, j1 = min(rest)
        return [(pp[i0], pn[j0]), (pp[i1], pn[j1])]
    # match each P pad with the nearer N pad
    a, b = pp
    if math.dist((a['x'], a['y']), (pn[0]['x'], pn[0]['y'])) + math.dist((b['x'], b['y']), (pn[1]['x'], pn[1]['y'])) <= \
            math.dist((a['x'], a['y']), (pn[1]['x'], pn[1]['y'])) + math.dist((b['x'], b['y']), (pn[0]['x'], pn[0]['y'])):
        return [(a, pn[0]), (b, pn[1])]
    return [(a, pn[1]), (b, pn[0])]


def _run_len(pts):
    return sum(math.dist(pts[q], pts[q + 1]) for q in range(len(pts) - 1))


def _tidy_path(runs, vias, L0, L1, pull, tiny=0.2):
    """the centre line as runs [(layer, polyline)] with exactly one via between each two, or why not.
    The router's path may change layer right at an end point (a via there and no run after it) or step down
    and straight back up (a run of a few grid steps between two vias, on its way to an end on the first
    layer). The steps back are dropped; a via at an end point moves `pull` mm back along its run, so the run
    on the end's layer gets the rest. L0 / L1: the layers of the start and end points (L1 None: any)."""
    runs = [(L, list(pts)) for L, pts in runs]; vias = list(vias)
    near = lambda a, b: math.dist(a, b) < 1e-6
    if vias and runs and near(vias[0], runs[0][1][0]) and runs[0][0] != L0:          # via at the start point
        runs.insert(0, (L0, [vias[0], vias[0]]))
    if vias and runs and len(vias) == len(runs) and near(vias[-1], runs[-1][1][-1]) and L1 and runs[-1][0] != L1:
        runs.append((L1, [vias[-1], vias[-1]]))                                       # via at the end point
    if len(vias) != len(runs) - 1:
        return 'unexpected path shape'
    # a short step down and back up between two runs on one layer: dropped, the runs joined
    k = 1
    while k < len(runs) - 1:
        if _run_len(runs[k][1]) < tiny and runs[k - 1][0] == runs[k + 1][0]:
            L = runs[k - 1][0]
            pts = []
            for p in runs[k - 1][1] + runs[k + 1][1]:
                if not pts or not near(p, pts[-1]):
                    pts.append(p)
            runs[k - 1:k + 2] = [(L, pts)]
            del vias[k - 1:k + 1]
            k = max(1, k - 1)
        else:
            k += 1
    # a run of (almost) no length at an end, on another layer than its neighbour: the via moves back
    for first in (False, True):
        if len(runs) < 2:
            break
        e, nb = (0, 1) if first else (-1, -2)
        if _run_len(runs[e][1]) >= pull:
            continue
        Ln, pts = runs[nb]
        ls = LineString(pts if not first else pts[::-1])
        if ls.length - pull < tiny:
            return 'unexpected path shape'
        kept = list(substring(ls, 0, ls.length - pull).coords)
        v = tuple(kept[-1])
        end = runs[e][1][-1] if not first else runs[e][1][0]
        if first:
            runs[nb] = (Ln, kept[::-1]); runs[e] = (runs[e][0], [end, v]); vias[0] = v
        else:
            runs[nb] = (Ln, kept); runs[e] = (runs[e][0], [v, end]); vias[-1] = v
    return runs, vias


def _one(ctx, P, N):
    R = ctx.R; m = ctx.m; r = ctx.r; st = ctx.st
    ends = _ends(ctx, P, N)
    if ends is None:
        return 'no two pad couples to route between'
    w, g = pair_rules(R, P, st)
    pseudo = 'pair:%s|%s' % (P, N)
    R._c[pseudo] = R.netclass(P)
    if r.em is not None:
        r.em.cl.pair(pseudo, P, N)
    lay = [L for L in r.layers if L in r.netlay.get(P, r.layers) and L in r.netlay.get(N, r.layers)]
    if not lay:
        return 'no common routing layer'
    # controlled impedance: track width and gap per layer (impedance rules); the centre line is as wide as
    # the widest layer's pair, and each layer's run is offset with its own width and gap
    from .stage import impedance
    wl, gl = impedance(ctx.cfg, st, P)
    WL = {L: wl.get(L, w) for L in lay}; GL = {L: max(gl.get(L, g), R.clearance(P)) for L in lay}
    W = max([2 * WL[L] + GL[L] for L in lay] or [2 * w + g])
    off = (w + g) / 2
    usev = r.netvia.get(P, False) and r.netvia.get(N, False)
    vv0 = max(m.via_dia + max(R.clearance(P), R.clearance(N)), m.via_drill + R.hole_to_hole) + m.M
    r.set_net(pseudo, W, lay, usev)
    if hasattr(m, 'CL') and m.CL.shape[0] != len(m.nets):
        m._cl()
    # breakout points: from the middle of the two pads toward the other end until the fat track fits
    bo = []; lead = []
    for k, (pp, pn) in enumerate(ends):
        o = ends[1 - k]
        cx, cy = (pp['x'] + pn['x']) / 2, (pp['y'] + pn['y']) / 2
        ox, oy = (o[0]['x'] + o[1]['x']) / 2, (o[0]['y'] + o[1]['y']) / 2
        L = next((x for x in pp['layers'] if x in lay), None)
        if L is None:
            return 'pad layer not allowed'
        f = m.free(L, pseudo, W)
        # nearest spot where the fat track fits, preferring the direction of the other end
        D = math.hypot(ox - cx, oy - cy) or 1.0
        hit = None; best = None
        for t in np.arange(0.2, st.get('pair_breakout', 3.0), m.G):
            if best is not None and t > best[0]:
                break
            for k2 in range(24):
                a = k2 * math.pi / 12
                x, y = cx + t * math.cos(a), cy + t * math.sin(a)
                j, i = m.fi(x, y)
                if 0 <= j < m.NYF and 0 <= i < m.NXF and f[j, i]:
                    sc = t + 0.5 * (math.hypot(ox - x, oy - y) - D)
                    if best is None or sc < best[0]:
                        best = (sc, (L, x, y))
        if best is None:
            return 'no room to break out at %s' % pp['ref']
        hit = best[1]
        bo.append(hit)
        # a straight lead out of the breakout, away from the pads: the pair arrives in line with them, so P and N
        # end side by side next to their own pads (arriving at an angle staggers the ends and one net's fan-in
        # has to squeeze past the other's track end)
        ux, uy = _unit(hit[1] - cx, hit[2] - cy)
        ld = None
        for t in (2 * W, W):
            x, y = hit[1] + t * ux, hit[2] + t * uy
            j, i = m.fi(x, y)
            if 0 <= j < m.NYF and 0 <= i < m.NXF and f[j, i]:
                ld = (L, x, y); break
        lead.append(ld)
    def center(term_b):
        """the centre line from end A's breakout to term_b: (runs [(layer, polyline)], vias) or why not"""
        w0 = r.astar_w; r.astar_w = 1.0           # the pair's centre line wants the clean (exact) path shape
        st0 = lead[0] or bo[0]
        tb = [lead[1]] if len(term_b) == 1 and term_b[0] is bo[1] and lead[1] else term_b
        try:
            cells = r.route_net(pseudo, [[st0], tb], 0.0)
        finally:
            r.astar_w = w0
        if cells is None:
            return 'no path for the pair'
        r.paths[pseudo] = cells
        segs = r.segments(pseudo); vias = r.vias(pseudo)
        r.paths.pop(pseudo, None)
        if not segs:
            return 'pair path too short'
        # polylines per layer run
        runs = []
        for L, a, b in segs:
            if runs and runs[-1][0] == L and math.dist(runs[-1][1][-1], a) < 1e-6:
                runs[-1][1].append(tuple(b))
            else:
                runs.append((L, [tuple(a), tuple(b)]))
        got = _tidy_path(runs, [tuple(v) for v in vias], st0[0], tb[0][0] if len(tb) == 1 else None, max(W, vv0))
        if isinstance(got, str):
            return got
        runs, vias = got
        # the leads back to the breakout points, straight
        if st0 is not bo[0] and runs[0][0] == bo[0][0]:
            runs[0] = (runs[0][0], [(bo[0][1], bo[0][2])] + runs[0][1])
        if tb[0] is not term_b[0] and runs[-1][0] == bo[1][0]:
            runs[-1] = (runs[-1][0], runs[-1][1] + [(bo[1][1], bo[1][2])])
        return runs, vias

    # which side is P at the first end, and is it the same at the last end (else the pair is twisted)
    def side(pp, pn, dx, dy):
        # > 0: P lies to the left of N looking along the direction of travel
        c = dx * (pp['y'] - pn['y']) - dy * (pp['x'] - pn['x'])
        return 0 if abs(c) < 0.2 * math.dist((pp['x'], pp['y']), (pn['x'], pn['y'])) else np.sign(c)

    def end_sides(runs):
        (L0, pts0) = runs[0]; (L1, pts1) = runs[-1]
        s0 = side(ends[0][0], ends[0][1], *_unit(pts0[1][0] - pts0[0][0], pts0[1][1] - pts0[0][1]))
        if s0 == 0:         # pads along the first segment: use the breakout direction instead
            cx, cy = (ends[0][0]['x'] + ends[0][1]['x']) / 2, (ends[0][0]['y'] + ends[0][1]['y']) / 2
            s0 = side(ends[0][0], ends[0][1], *_unit(bo[0][1] - cx, bo[0][2] - cy))
        s1 = side(ends[1][0], ends[1][1], *_unit(pts1[-1][0] - pts1[-2][0], pts1[-1][1] - pts1[-2][1]))
        if s1 == 0:
            cx, cy = (ends[1][0]['x'] + ends[1][1]['x']) / 2, (ends[1][0]['y'] + ends[1][1]['y']) / 2
            s1 = side(ends[1][0], ends[1][1], *_unit(cx - bo[1][1], cy - bo[1][2]))
        if s0 == 0 or s1 == 0:
            return 'pads in line with the pair'
        return s0, s1

    got = center([bo[1]])
    if isinstance(got, str):
        return got
    runs, vias = got
    ss = end_sides(runs)
    if isinstance(ss, str):
        return ss
    cross = ss[0] != ss[1]
    if cross and not st.get('pair_crossover', ctx.cfg.get('pair_crossover', False)):
        return 'P and N swap sides between the ends'
    s0 = ss[0]
    sP = 1 if s0 > 0 else -1           # +1: P on the left (shapely: positive offset = left)
    sv = max(max([(WL[L] + GL[L]) / 2 for L in lay] or [off]), (m.via_dia + max(R.clearance(P), R.clearance(N))) / 2, (m.via_drill + R.hole_to_hole) / 2)
    clr = max(R.clearance(P), R.clearance(N)) + m.M
    vv = max(m.via_dia + clr, m.via_drill + R.hole_to_hole + m.M)        # via to via, centres
    # a crossover via sits across the other net's track: this far from the centre line (the other track is
    # oL to the other side of it)
    svx = max(sv, m.via_dia / 2 + max(WL.values() or [w]) / 2 + clr + 2 * m.M - min([(WL[L] + GL[L]) / 2 for L in lay] or [off]))

    def cut(cs, a, b):
        """the polyline cs without its first a and last b mm, or None when too short"""
        ls = LineString(cs)
        if ls.length - a - b < m.G:
            return None
        return list(substring(ls, a, ls.length - b).coords)

    def offset(L, pts, sg):
        cv = LineString(pts).offset_curve(sg * (WL.get(L, w) + GL.get(L, g)) / 2, join_style='mitre', mitre_limit=2.0)
        return list(cv.coords) if cv.geom_type == 'LineString' else [p for gg in cv.geoms for p in gg.coords]

    def build(c, h, dive=None):
        """P and N tracks and vias, per net a list of (layer, polyline) with a via between each two.
        c: the via index of a crossover at a layer change, or None. There N takes its via h mm before the layer
        change, on its own side; P carries on across N's line on the first layer and takes its via h mm after
        the change, on its new side, where N's line was; on the second layer N crosses back over to P's old
        side. Each net crosses the other on another layer.
        dive: (run k, layer) for a crossover inside a run with no layer change: in the middle of its longest
        straight piece N dives to the other layer under P (two vias, 2h apart along the pair, across it), and
        P crosses over N's line on the first layer between them."""
        k0 = c if dive is None else dive[0]
        sd = [sP if c is None and dive is None or k < k0 or (dive is None and k == k0) else -sP for k in range(len(runs))]
        outP = [(L, offset(L, pts, sd[k])) for k, (L, pts) in enumerate(runs)]
        outN = [(L, offset(L, pts, -sd[k])) for k, (L, pts) in enumerate(runs)]
        # via pairs at the layer changes, side by side across the direction of travel
        vP, vN = [], []
        for k, (vx, vy) in enumerate(vias):
            L, pts = runs[k]
            dx, dy = _unit(pts[-1][0] - pts[-2][0], pts[-1][1] - pts[-2][1])
            nx, ny = -dy, dx
            s = sd[k]
            if k != c or dive is not None:
                vP.append((vx + s * nx * sv, vy + s * ny * sv)); vN.append((vx - s * nx * sv, vy - s * ny * sv))
                continue
            p2 = runs[k + 1][1]
            dx2, dy2 = _unit(p2[1][0] - p2[0][0], p2[1][1] - p2[0][1])
            nx2, ny2 = -dy2, dx2
            vN.append((vx - h * dx - s * nx * svx, vy - h * dy - s * ny * svx))
            vP.append((vx + h * dx2 - s * nx2 * svx, vy + h * dy2 - s * ny2 * svx))
            cN = cut(outN[k][1], 0, h); cP = cut(outP[k + 1][1], h, 0)
            if cN is None or cP is None:
                return 'no straight run for the crossover'
            outN[k] = (outN[k][0], cN); outP[k + 1] = (outP[k + 1][0], cP)
        if dive is not None:
            k, Ld = dive
            L, pts = runs[k]
            i = max(range(len(pts) - 1), key=lambda q: math.dist(pts[q], pts[q + 1]))
            if math.dist(pts[i], pts[i + 1]) < 2 * h + 2 * W:
                return 'no straight run for the crossover'
            X = ((pts[i][0] + pts[i + 1][0]) / 2, (pts[i][1] + pts[i + 1][1]) / 2)
            dx, dy = _unit(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1])
            nx, ny = -dy, dx
            pre, post = pts[:i + 1] + [X], [X] + pts[i + 1:]
            s = sP
            v1 = (X[0] - h * dx - s * nx * svx, X[1] - h * dy - s * ny * svx)       # N's side before X
            v2 = (X[0] + h * dx + s * nx * svx, X[1] + h * dy + s * ny * svx)       # N's side after X
            # P crosses over N's line within h/2 of X, so it stays clear of N's track ends at +-h (crossing
            # right at N's ends brings the tracks closer than the gap)
            Pa = cut(offset(L, pre, s), 0, h / 2); Pb = cut(offset(L, post, -s), h / 2, 0)
            Na = cut(offset(L, pre, -s), 0, h); Nb = cut(offset(L, post, s), h, 0)
            if None in (Pa, Pb, Na, Nb):
                return 'no straight run for the crossover'
            outP[k] = (L, Pa + Pb)
            outN[k:k + 1] = [(L, Na), (Ld, []), (L, Nb)]
            vN[k:k] = [v1, v2]
        return outP, outN, vP, vN

    # tracks: offset curves, plus a jog to each via when the vias sit wider than the tracks
    def tracks(out, vs):
        segs = []
        for k, (L, cs) in enumerate(out):
            cs = list(cs)
            if k > 0:
                cs = [vs[k - 1]] + cs
            if k < len(out) - 1:
                cs = cs + [vs[k]]
            segs += [(L, cs[q], cs[q + 1], WL.get(L, w)) for q in range(len(cs) - 1) if math.dist(cs[q], cs[q + 1]) > 1e-6]
        return segs

    def check(tP, tN, vP, vN, crossover):
        """exact check against the model before anything is committed; None when it holds"""
        for net, ts, vs in ((P, tP, vP), (N, tN, vN)):
            for L, a, b, ww in ts:
                n = max(2, int(math.dist(a, b) / (m.FG / 2)))
                PTS = [(a[0] + (b[0] - a[0]) * t / n, a[1] + (b[1] - a[1]) * t / n) for t in range(n + 1)]
                JI = [m.fi(x, y) for x, y in PTS]
                ok = m.free_pts(L, net, ww, [q[0] for q in JI], [q[1] for q in JI])
                if not ok.all():
                    x, y = PTS[int(np.argmin(ok))]
                    return 'offset tracks collide near (%.2f, %.2f) on %s' % (x, y, L)
            for x, y in vs:
                if not m.via_ok(x, y, net):
                    return 'no room for the via pair near (%.2f, %.2f)' % (x, y)
        # P against N: the gap holds by construction except at the jogs; check the minimum distance
        for L in set(t[0] for t in tP):
            gP = [LineString([a, b]).buffer(ww / 2) for LL, a, b, ww in tP if LL == L]
            gN = [LineString([a, b]).buffer(ww / 2) for LL, a, b, ww in tN if LL == L]
            if gP and gN and unary_union(gP).distance(unary_union(gN)) < R.clearance(P) - 1e-3:
                return 'P and N too close on %s' % L
        if crossover:
            # the crossover: each net's vias clear the other's tracks (on every layer) and vias
            for vs, ts in ((vP, tN), (vN, tP)):
                for v in vs:
                    if any(LineString([a, b]).distance(Point(v)) < m.via_dia / 2 + ww / 2 + clr - 1e-3 for L, a, b, ww in ts):
                        return 'no room for the crossover vias near (%.2f, %.2f)' % v
            if any(math.dist(a, b) < vv - 1e-3 for a in vP for b in vN):
                return 'crossover vias too close'
        return None

    if cross:
        # the first layer change from end A that has room; else N dives under P inside a run, on another layer
        h0 = max(vv / 2, m.via_dia / 2 + w / 2 + clr)
        cand = [(c, None) for c in range(len(vias))]
        if usev:
            cand += [(None, (k, Ld)) for k in range(len(runs)) for Ld in lay if Ld != runs[k][0]]
        why = 'no layer change and no vias' if not cand else None
        whys = {}                       # per form, the first reason it failed: the last one alone hid the layer change's
        for c, dive in cand:
            for h in (h0, 1.5 * h0, 2 * h0, 3 * h0):
                got = build(c, h, dive)
                if isinstance(got, str):
                    why = got
                else:
                    outP, outN, vP, vN = got
                    tP, tN = tracks(outP, vP), tracks(outN, vN)
                    why = check(tP, tN, vP, vN, True)
                if why is None:
                    break
                form = 'at a layer change' if dive is None else 'N dive'
                if whys.get(form, 'no straight run for the crossover') == 'no straight run for the crossover':
                    whys[form] = why        # the first reason per form, past runs too short to try
            if why is None:
                break
        if why is not None:
            if whys:
                why = '; '.join('%s: %s' % kv for kv in whys.items())
            return 'P and N swap sides between the ends, no room for a via crossover (%s)' % why
    else:
        outP, outN, vP, vN = build(None, 0)
        tP, tN = tracks(outP, vP), tracks(outN, vN)
        why = check(tP, tN, vP, vN, False)
        if why is not None:
            return why
    # fan-in, where it fits: a straight stub from each track end to its pad, checked exactly. The pads are often
    # at a wider pitch than the pair (USB, 0.5 mm pads, 0.35 mm pair): two fan-ins routed on the grid, with its
    # margin, do not fit side by side there and dive through vias. The rest are routed below (pair_terms).
    direct, stubs = set(), {P: [], N: []}
    for ei, e in enumerate(ends):
        for k, (net, ts) in enumerate(((P, tP), (N, tN))):
            t = ts[0] if ei == 0 else ts[-1]
            L, q = t[0], (t[1] if ei == 0 else t[2])
            pd = e[k]
            if L not in pd['layers']:
                continue
            a, b = (pd['x'], pd['y']), tuple(q)
            if math.dist(a, b) < 1e-6:
                direct.add((k, ei)); continue
            ww = WL.get(L, w)
            n = max(2, int(math.dist(a, b) / (m.FG / 2)))
            JI = [m.fi(b[0] + (a[0] - b[0]) * i / n, b[1] + (a[1] - b[1]) * i / n) for i in range(n + 1)]
            if m.free_pts(L, net, ww, [q_[0] for q_ in JI], [q_[1] for q_ in JI]).all():
                stubs[net].append((L, b, a, ww)); direct.add((k, ei))
    if stubs[P] or stubs[N]:
        for L in set(x[0] for x in stubs[P] + stubs[N]):
            gP = [LineString([a, b]).buffer(ww / 2) for LL, a, b, ww in tP + stubs[P] if LL == L]
            gN = [LineString([a, b]).buffer(ww / 2) for LL, a, b, ww in tN + stubs[N] if LL == L]
            if gP and gN and unary_union(gP).distance(unary_union(gN)) < R.clearance(P) - 1e-3:
                direct = {(k, ei) for k, ei in direct if not any(math.dist(x[2], (ends[ei][k]['x'], ends[ei][k]['y'])) < 1e-6
                                                               for x in stubs[(P, N)[k]])}
                stubs = {P: [], N: []}
                break
    tP, tN = tP + stubs[P], tN + stubs[N]
    for net, ts, vs in ((P, tP, vP), (N, tN, vN)):
        m.add_route(net, [(L, a, b, ww) for L, a, b, ww in ts], vs)
        for L, a, b, ww in ts:
            ctx.out_stubs.append({'net': net, 'layer': L, 'a': list(a), 'b': list(b), 'w': ww})
        ctx.out_vias.setdefault(net, []).extend([list(v) for v in vs])
    if cross:
        ctx.pairs_crossover.append([P, N])
    r.clear_cache()
    # fan-in: each pad to its own track end
    for net, ts, k in ((P, tP, 0), (N, tN, 1)):
        ts = [t for t in ts if t not in stubs[net]]
        a = ts[0]; b = ts[-1]
        tree = [(a[0], a[1][0], a[1][1]), (b[0], b[2][0], b[2][1])]
        T = [tree]
        for ei, e in enumerate(ends):
            p = e[k]
            if (k, ei) in direct:           # joined by its stub: part of the tree
                tree += [(L, p['x'], p['y']) for L in p['layers'] if L in r.layers]
                continue
            T.append([(L, p['x'], p['y']) for L in p['layers'] if L in r.layers])
        used = {id(e[k]) for e in ends}
        for p in ctx.pads.get(net, []):         # pads off the pair leg (a filter's capacitor): joined as usual
            if id(p) not in used:
                T.append([(L, p['x'], p['y']) for L in p['layers'] if L in r.layers])
        ctx.pair_terms[net] = T
    return None

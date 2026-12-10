# islands_kicad.py board.kicad_pcb out.json [net ...] : the pieces of a zone net that are cut off from the rest
# (KiCad python). KiCad's DRC reports such a piece as "zone - zone" with the zone's first corner as the
# position, which says nothing about where it is. Here every zone island, pad, track and via of the net is
# grouped by what touches what; the group with the most pour (then the most pads) is the net's main body, and each other group
# that holds a pad, a via or a track becomes a pair: its item nearest the main body, and the main body's item
# nearest to it, in the shape of drc.item(), so the plain pass can route it end to end. A bare fill region
# (a piece of pour with nothing of the net on it) becomes a pair too, its side given as points inside the fill.
# Each pair also carries points inside the main body's fill near the piece ('fill' items, grp 'm'): a route
# may end anywhere in the net's pour, not only on the one item named (KiCadRoutingTools' plane region joins).
# A piece with pour of its own that overlaps the main body's pour on another layer (two pours of one net, one
# above the other, that share no pad) also carries 'vias': spots where one through via lands in both fills, clear
# of other nets' copper and holes on every layer, roomiest first (--via=dia,drill: the via's size, mm).
# Also importable (groups()): cleanup_kicad's stitching uses the same grouping.
import sys, os, json, math
import pcbnew

T = pcbnew.ToMM


def islands(b, netname):
    out = []        # (layer, unit polyset)
    for z in b.Zones():
        if z.GetNetname() != netname or z.GetIsRuleArea():
            continue
        for L in z.GetLayerSet().CuStack():
            fp = z.GetFilledPolysList(L)
            for i in range(fp.OutlineCount()):
                out.append((L, fp.UnitSet(i)))
    return out


def groups(b, netname, tracks=None, pads=None):
    """(isl, mine, groups, main): isl [(layer, polyset)], mine [item], groups [[index]] (index < len(isl): an
    island, else mine[index - len(isl)]), main: the group with the most pour, then the most pads"""
    cn = b.GetConnectivity()
    tracks = tracks if tracks is not None else list(b.GetTracks())
    pads = pads if pads is not None else [p for f in b.GetFootprints() for p in f.Pads()]
    isl = islands(b, netname)
    mine = [t for t in tracks if t.GetNetname() == netname] + [p for p in pads if p.GetNetname() == netname]
    n0 = len(isl); par = list(range(n0 + len(mine)))

    def find(a):
        while par[a] != a:
            par[a] = par[par[a]]; a = par[a]
        return a
    idx = {it.m_Uuid.AsString(): n0 + k for k, it in enumerate(mine)}
    for k, it in enumerate(mine):
        for o in cn.GetConnectedItems(it):
            j = idx.get(o.m_Uuid.AsString())
            if j is not None:
                par[find(n0 + k)] = find(j)
        is_via = it.Type() == pcbnew.PCB_VIA_T
        if it.GetClass() == 'PAD' or is_via:
            sz = it.GetWidth(pcbnew.F_Cu) if is_via else min(it.GetSize(pcbnew.F_Cu).x, it.GetSize(pcbnew.F_Cu).y)
            pts = [(it.GetPosition(), sz // 2)]
        else:
            pts = [(it.GetStart(), it.GetWidth() // 2), (it.GetEnd(), it.GetWidth() // 2)]
        for j, (L, u) in enumerate(isl):
            if it.IsOnLayer(L) and any(u.Collide(q, r) for q, r in pts):
                par[find(n0 + k)] = find(j)
    gs = {}
    for j in range(n0 + len(mine)):
        gs.setdefault(find(j), []).append(j)
    gs = list(gs.values())
    npad = lambda g: sum(1 for j in g if j >= n0 and mine[j - n0].GetClass() == 'PAD')
    # the main body is the one with the most pour (a plane is the rest of the net even before its pads reach
    # it: a rail whose pads are all still off it), then the most pads (a net without zones)
    area = lambda g: round(sum(isl[j][1].Area() for j in g if j < n0) / 1e12, 1)     # mm2
    main = max(gs, key=lambda g: (area(g), npad(g), len(g))) if gs else []
    return isl, mine, gs, main


def item(it, netname):
    """drc.item()'s shape for a pad, via or track (a track: the end nearest its middle is fine for a terminal)"""
    p = it.GetPosition()
    if it.GetClass() == 'PAD':
        ls = [it.GetBoard().GetLayerName(L) for L in it.GetLayerSet().CuStack()]
        return {'k': 'pad', 'n': it.GetNumber(), 'net': netname, 'ref': it.GetParentFootprint().GetReference(),
                'layer': ls[0] if ls else '', 'x': T(p.x), 'y': T(p.y)}
    if it.Type() == pcbnew.PCB_VIA_T:
        return {'k': 'via', 'net': netname, 'x': T(p.x), 'y': T(p.y)}
    return {'k': 'track', 'net': netname, 'layer': it.GetLayerName(), 'x': T(it.GetStart().x), 'y': T(it.GetStart().y)}


def points(it):
    if it.GetClass() == 'PAD' or it.Type() == pcbnew.PCB_VIA_T:
        return [it.GetPosition()]
    return [it.GetStart(), it.GetEnd()]


FILL_IN = 0.2       # mm: a fill point lies this far inside the fill (a track end there overlaps the pour)
FILL_STEP = 0.3     # mm between fill points
FILL_NEAR = 6.0     # mm: main-body fill points within this of the piece
FILL_MAX = 120      # points per side


def fill_points(b, L, u, near=None, R=FILL_NEAR, cap=FILL_MAX):
    """points inside the filled region u (unit polyset) on layer L, at least FILL_IN from its edge, on a
    FILL_STEP grid; with near (a list of VECTOR2I): only within R of one of them, nearest first"""
    c = pcbnew.SHAPE_POLY_SET(u)
    c.Deflate(pcbnew.FromMM(FILL_IN), pcbnew.CORNER_STRATEGY_ROUND_ALL_CORNERS, pcbnew.FromMM(0.005))
    if c.OutlineCount() == 0:
        return []
    bb = c.BBox(); s = pcbnew.FromMM(FILL_STEP); r = pcbnew.FromMM(R)
    x0, y0, x1, y1 = bb.GetLeft(), bb.GetTop(), bb.GetRight(), bb.GetBottom()
    if near:
        x0 = max(x0, min(q.x for q in near) - r); x1 = min(x1, max(q.x for q in near) + r)
        y0 = max(y0, min(q.y for q in near) - r); y1 = min(y1, max(q.y for q in near) + r)
    out = []
    y = y0 - (y0 % s)
    while y <= y1:
        x = x0 - (x0 % s)
        while x <= x1:
            v = pcbnew.VECTOR2I(int(x), int(y))
            d = min(math.hypot(x - q.x, y - q.y) for q in near) if near else 0
            if d <= r and c.Contains(v):
                out.append((d, v))
            x += s
        y += s
    out.sort(key=lambda e: (e[0], e[1].x, e[1].y))
    name = b.GetLayerName(L)
    return [{'k': 'fill', 'layer': name, 'x': T(v.x), 'y': T(v.y), 'd': round(T(int(d)), 3)} for d, v in out[:cap]]


VIA_CLEAR = 0.2     # mm from a via spot to other nets' copper (KiCad's DRC judges the via in the end)
HOLE_CLEAR = 0.25   # mm between drill edges
VIA_SPOTS = 3


def _segdist(p, a, c):
    dx, dy = c.x - a.x, c.y - a.y; L2 = float(dx * dx + dy * dy)
    t = 0.0 if L2 == 0 else max(0.0, min(1.0, ((p.x - a.x) * dx + (p.y - a.y) * dy) / L2))
    return math.hypot(p.x - a.x - t * dx, p.y - a.y - t * dy)


def obstacles(b, netname, tracks, pads):
    """other nets' copper as (kind, data, half width, drill radius or 0): a via reaches every layer, so all of it
    counts, and the via-keepout rule areas"""
    out = []
    for t in tracks:
        if t.GetNetname() == netname:
            continue
        if t.Type() == pcbnew.PCB_VIA_T:
            out.append(('pt', t.GetPosition(), t.GetWidth(pcbnew.F_Cu) / 2, t.GetDrillValue() / 2))
        else:
            out.append(('seg', (t.GetStart(), t.GetEnd()), t.GetWidth() / 2, 0))
    for p in pads:
        if p.GetNetname() == netname and netname:
            continue
        bb = p.GetBoundingBox()
        r = math.hypot(bb.GetWidth(), bb.GetHeight()) / 2
        out.append(('pt', bb.Centre(), r, p.GetDrillSize().x / 2 if p.HasHole() else 0))
    zones = list(b.Zones()) + [z for f in b.Footprints() for z in f.Zones()]      # footprint rule areas too
    keep = [z for z in zones if z.GetIsRuleArea() and z.GetDoNotAllowVias()]
    return out, keep


def _meets(o, box):
    """an obstacle that reaches into box (x0, y0, x1, y1, in nm)"""
    k, g, r, h = o
    pts = g if k == 'seg' else (g,)
    return min(q.x for q in pts) - r <= box[2] and max(q.x for q in pts) + r >= box[0] and \
        min(q.y for q in pts) - r <= box[3] and max(q.y for q in pts) + r >= box[1]


def room(v, obs, vr, dr):
    """how far a via of radius vr (drill radius dr) at v stays from the obstacles beyond the clearances, in nm"""
    best = float('inf')
    for k, g, r, h in obs:
        d = _segdist(v, g[0], g[1]) if k == 'seg' else math.hypot(v.x - g.x, v.y - g.y)
        best = min(best, d - r - vr - pcbnew.FromMM(VIA_CLEAR))
        if h:
            best = min(best, math.hypot(v.x - g.x, v.y - g.y) - h - dr - pcbnew.FromMM(HOLE_CLEAR))
    return best


def via_spots(b, own, mainf, obs, keep, dia, drill, cap=VIA_SPOTS):
    """[{'x', 'y', 'layers', 'room'}]: spots where a through via of diameter dia (mm) lies inside a fill of the
    piece (own: [(layer, polyset)]) and one of the main body (mainf) on another layer, roomiest first, at least a
    via apart"""
    vr, dr = pcbnew.FromMM(dia / 2), pcbnew.FromMM(drill / 2)
    cands = []
    for La, ua in own:
        for Lb, ub in mainf:
            if La == Lb:
                continue
            c = pcbnew.SHAPE_POLY_SET(ua)
            c.BooleanIntersection(ub)
            if c.OutlineCount() == 0:
                continue
            c.Deflate(vr + pcbnew.FromMM(0.05), pcbnew.CORNER_STRATEGY_ROUND_ALL_CORNERS, pcbnew.FromMM(0.005))
            if c.OutlineCount() == 0:
                continue
            bb = c.BBox()
            # a grid of at most ~900 points over the overlap
            s = max(pcbnew.FromMM(FILL_STEP), int(math.sqrt(max(1, bb.GetWidth() * bb.GetHeight()) / 900.0)))
            m = pcbnew.FromMM(3)
            box = (bb.GetLeft() - m, bb.GetTop() - m, bb.GetRight() + m, bb.GetBottom() + m)
            near = [o for o in obs if _meets(o, box)]
            y = bb.GetTop()
            while y <= bb.GetBottom():
                x = bb.GetLeft()
                while x <= bb.GetRight():
                    v = pcbnew.VECTOR2I(int(x), int(y))
                    if c.Contains(v) and not any(z.Outline().Collide(v, vr) for z in keep):    # the whole via out
                        r = room(v, near, vr, dr)
                        if r >= 0:     # room past 1 mm is no better; then nearer the overlap's middle
                            cands.append((min(r, pcbnew.FromMM(1)), -math.hypot(x - bb.Centre().x, y - bb.Centre().y), v,
                                          (b.GetLayerName(La), b.GetLayerName(Lb))))
                    x += s
                y += s
    cands.sort(key=lambda e: (-e[0], -e[1], e[2].x, e[2].y))
    out = []
    for r, _, v, ls in cands:
        if all(math.hypot(v.x - pcbnew.FromMM(o['x']), v.y - pcbnew.FromMM(o['y'])) >= 2 * vr for o in out):
            out.append({'x': T(v.x), 'y': T(v.y), 'layers': list(ls), 'room': round(T(int(r)), 3)})
        if len(out) >= cap:
            break
    return out


if __name__ == '__main__':
    args = [a for a in sys.argv[1:] if not a.startswith('--')]
    via = next(([float(x) for x in a.split('=', 1)[1].split(',')] for a in sys.argv[1:] if a.startswith('--via=')), [0.35, 0.2])
    b = pcbnew.LoadBoard(args[0])
    pcbnew.ZONE_FILLER(b).Fill(b.Zones()); b.BuildConnectivity()
    want = args[2:] or sorted({z.GetNetname() for z in b.Zones() if z.GetNetname() and not z.GetIsRuleArea()})
    tracks = list(b.GetTracks()); pads = [p for f in b.GetFootprints() for p in f.Pads()]
    out = []
    for netname in want:
        isl, mine, gs, main = groups(b, netname, tracks, pads)
        n0 = len(isl)
        body = [mine[j - n0] for j in main if j >= n0]
        bfill = [isl[j] for j in main if j < n0]
        if not body:
            continue
        obs = None
        for g in gs:
            if g is main:
                continue
            its = [mine[j - n0] for j in g if j >= n0]
            vias = []
            if any(j < n0 for j in g) and bfill:
                if obs is None:
                    obs = obstacles(b, netname, tracks, pads)
                vias = via_spots(b, [isl[j] for j in g if j < n0], bfill, obs[0], obs[1], via[0], via[1])
            if its:
                best = None
                for a in its:
                    for pa in points(a):
                        for c in body:
                            for pc in points(c):
                                dd = math.hypot(pa.x - pc.x, pa.y - pc.y)
                                if best is None or dd < best[0]:
                                    best = (dd, a, c)
                _, a, c = best
                near = [q for x in its for q in points(x)]
                side = [item(a, netname)]
            else:
                # a bare fill region: its points nearest the main body stand for it
                own = [isl[j] for j in g]
                anchors = [q for x in body for q in points(x)]
                pts = []
                for L, u in own:
                    pts += fill_points(b, L, u, anchors, R=1e9, cap=40)
                if not pts:
                    continue
                vv = [pcbnew.VECTOR2I(pcbnew.FromMM(p['x']), pcbnew.FromMM(p['y'])) for p in pts]
                best = None
                for v in vv:
                    for c in body:
                        for pc in points(c):
                            dd = math.hypot(v.x - pc.x, v.y - pc.y)
                            if best is None or dd < best[0]:
                                best = (dd, v, c)
                _, a, c = best
                near = vv[:10]
                side = [dict(p, net=netname, grp='p') for p in pts]
            mf = []
            for L, u in bfill:
                mf += fill_points(b, L, u, near)
            mf.sort(key=lambda p: (p['d'], p['layer'], p['x'], p['y']))
            mf = [dict(p, net=netname, grp='m') for p in mf[:3 * FILL_MAX]]     # all layers: the caller keeps its own
            out.append({'net': netname, 'items': side + [dict(item(c, netname), main=True)] + mf,
                        'dist': round(T(best[0]), 3), 'vias': vias,
                        'pads': sorted('%s.%s' % (x.GetParentFootprint().GetReference(), x.GetNumber()) for x in its if x.GetClass() == 'PAD')})
    json.dump(out, open(args[1], 'w'))
    print('cut-off pieces %d' % len(out))
    sys.stdout.flush(); os._exit(0)

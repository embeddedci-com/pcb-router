# edit_kicad.py <command> <args.json> : board queries and edits for the board-change loop (run with KiCad's python).
# Prints one JSON object on its last line of stdout. The commands that write save to args['out'], never to the
# input; the caller (boardedit.py) checks the paths and KiCad's lock file first.
#   viaspot   free spots for a through via of a net in a box (all copper, or pads only)
#   near      everything in a box, per layer: tracks, vias, pads, parts, zones, rule areas
#   rip       remove tracks and vias by uuid
#   place     move, turn or flip a part, or replace its footprint keeping its pad nets; rips the copper on its pads
#   swap_pin  move a net to another pad of the same part (or exchange two pads' nets); rips the copper on both
#   add_via   a through via (and a stub); refuses a pad in the way, rips other copper in the way when asked
#   add_track a track along points on one layer
# The geometry helpers at the top don't need pcbnew (tests import them).
import json
import math
import os
import re
import sys

STEP = 0.05         # viaspot grid, mm
REACH = 1.5         # copper further than this outside the box can't matter to a via in it, mm


def dseg(px, py, ax, ay, bx, by):
    """distance from (px, py) to the segment a-b"""
    L2 = (bx - ax) ** 2 + (by - ay) ** 2
    u = 0.0 if L2 == 0 else max(0.0, min(1.0, ((px - ax) * (bx - ax) + (py - ay) * (by - ay)) / L2))
    return math.hypot(px - ax - u * (bx - ax), py - ay - u * (by - ay))


def drect(px, py, l, t, r, b):
    """distance from (px, py) to the rectangle (0 inside)"""
    return math.hypot(max(l - px, 0.0, px - r), max(t - py, 0.0, py - b))


def seg_hits_box(ax, ay, bx, by, box):
    """does the segment a-b cross or touch the box (x0, y0, x1, y1)? (Liang-Barsky clipping)"""
    x0, y0, x1, y1 = box
    t0, t1 = 0.0, 1.0
    dx, dy = bx - ax, by - ay
    for p, q in ((-dx, ax - x0), (dx, x1 - ax), (-dy, ay - y0), (dy, y1 - ay)):
        if p == 0:
            if q < 0:
                return False
        else:
            t = q / p
            if p < 0:
                t0 = max(t0, t)
            else:
                t1 = min(t1, t)
            if t0 > t1:
                return False
    return True


def boxes_meet(a, b):
    return not (a[2] < b[0] or a[0] > b[2] or a[3] < b[1] or a[1] > b[3])


def grid(box, step=STEP):
    x0, y0, x1, y1 = box
    nx = int(math.floor((x1 - x0) / step + 1e-6)); ny = int(math.floor((y1 - y0) / step + 1e-6))
    for i in range(nx + 1):
        for j in range(ny + 1):
            yield round(x0 + i * step, 4), round(y0 + j * step, 4)


def chain_ends(items, start, stop_at):
    """the tracks/vias to rip from the copper that touches a pad: start are the items touching it; each is followed
    through ends shared with exactly one more item, until a branch or an end on another part's pad (stop_at(pt)).
    items: [(key, [end points])]. Returns the keys."""
    at = {}
    for k, ends in items:
        for e in ends:
            at.setdefault(e, []).append(k)
    ends_of = dict(items)
    rip, front = set(), list(start)
    while front:
        k = front.pop()
        if k in rip:
            continue
        rip.add(k)
        for e in ends_of[k]:
            if stop_at(e):
                continue
            nb = [u for u in at.get(e, []) if u not in rip]
            if len(nb) == 1:
                front.append(nb[0])
    return rip


# --- with pcbnew -------------------------------------------------------------------------------------------

def main():
    import pcbnew
    cmd, a = sys.argv[1], json.load(open(sys.argv[2]))
    M = 1e6
    T = lambda v: v / M
    V = lambda x, y: pcbnew.VECTOR2I(int(round(x * M)), int(round(y * M)))
    b = pcbnew.LoadBoard(a['board'])
    ds = b.GetDesignSettings()
    GRAVE = []          # removed items stay referenced: freed while KiCad still knows them, they break the bindings
    out = {'warnings': []}

    def short(n):
        return n.split('/')[-1] or n

    # names only: the map's items are proxies the bindings may reuse while iterating, so the net is looked up by name
    names = [str(k) for k in b.GetNetsByName().keys()]

    def find_net(n):
        hits = [n] if n in names else [k for k in names if k and short(k) == n]
        if len(hits) == 1:
            return b.FindNet(hits[0])
        raise SystemExit('net %s not on the board%s' % (n, ' (%d nets end in it: give the full name)' % len(hits) if hits else ''))

    def find_fp(ref):
        f = b.FindFootprintByReference(ref)
        if f is None:
            raise SystemExit('part %s not on the board' % ref)
        return f

    def clearance_of(netname):
        """the clearance the net's class asks for, at least the board's minimum"""
        try:
            c = ds.m_NetSettings.GetEffectiveNetClass(netname).GetClearance()
        except Exception:
            c = 0
        return max(T(c), T(ds.m_MinClearance))

    def copper(t):
        """('via', x, y, r, net, None) or ('seg', ax, ay, bx, by, halfwidth, net, layer) list for a track item"""
        n = t.GetNetname()
        if t.Type() == pcbnew.PCB_VIA_T:
            p = t.GetPosition()
            return [('via', T(p.x), T(p.y), T(t.GetWidth(pcbnew.F_Cu)) / 2, n, None, t)]
        s, e = t.GetStart(), t.GetEnd()
        pts = [s, t.GetMid(), e] if t.Type() == pcbnew.PCB_ARC_T else [s, e]
        return [('seg', (T(p.x), T(p.y)), (T(q.x), T(q.y)), T(t.GetWidth()) / 2, n, t.GetLayerName(), t)
                for p, q in zip(pts, pts[1:])]

    def pad_rec(f, p):
        bb = p.GetBoundingBox()
        circle = p.GetShape(pcbnew.F_Cu if p.IsOnLayer(pcbnew.F_Cu) else pcbnew.B_Cu) == pcbnew.PAD_SHAPE_CIRCLE
        pos = p.GetPosition()
        return {'ref': f.GetReference(), 'pad': p.GetNumber(), 'net': p.GetNetname(), 'x': T(pos.x), 'y': T(pos.y),
                'bbox': [T(bb.GetLeft()), T(bb.GetTop()), T(bb.GetRight()), T(bb.GetBottom())],
                'r': T(p.GetSize(pcbnew.F_Cu).x) / 2 if circle else None,
                'layers': [L for L in ('F.Cu', 'B.Cu') if p.IsOnLayer(b.GetLayerID(L))] or ['inner'],
                'through': p.GetAttribute() in (pcbnew.PAD_ATTRIB_PTH, pcbnew.PAD_ATTRIB_NPTH),
                'clearance': T(p.GetOwnClearance(p.GetPrincipalLayer())), 'fn': p.GetPinFunction()}

    def courtyard(f):
        c = f.GetCourtyard(pcbnew.B_CrtYd if f.IsFlipped() else pcbnew.F_CrtYd)
        if c.OutlineCount() == 0:
            return None, None
        bb = c.BBox()
        return c, [T(bb.GetLeft()), T(bb.GetTop()), T(bb.GetRight()), T(bb.GetBottom())]

    def all_zones():
        """the board's zones and the rule areas drawn inside footprints (not in b.Zones())"""
        return list(b.Zones()) + [z for f in b.Footprints() for z in f.Zones() if z.GetIsRuleArea()]

    def rule_areas():
        for z in all_zones():
            if z.GetIsRuleArea():
                bb = z.GetBoundingBox()
                yield z, [T(bb.GetLeft()), T(bb.GetTop()), T(bb.GetRight()), T(bb.GetBottom())]

    def width_of(netname):
        """the track width of the net's class"""
        try:
            return T(ds.m_NetSettings.GetEffectiveNetClass(netname).GetTrackWidth()) or 0.2
        except Exception:
            return 0.2

    def save():
        """zones refilled first (fabrication plots the stored fill, and a DRC without --refill-zones checks it); the
        .kicad_pro next to out is kept as it was (saving the board rewrites it)"""
        if a.get('fill', True) and list(b.Zones()):
            pcbnew.ZONE_FILLER(b).Fill(b.Zones())
        pro = os.path.splitext(a['out'])[0] + '.kicad_pro'
        keep = open(pro, 'rb').read() if os.path.exists(pro) else None
        b.Save(a['out'])
        if keep is not None:
            with open(pro, 'wb') as f:
                f.write(keep)

    def finish():
        print(json.dumps(out))
        sys.stdout.flush(); os._exit(0)     # no destructor run: the bindings may crash tearing the board down

    # ------------------------------------------------------------------------------------------------ viaspot
    if cmd == 'viaspot':
        net = find_net(a['net']); me = net.GetNetname()
        box = a['box']; d, drill = a.get('via') or [T(ds.GetCurrentViaSize()), T(ds.GetCurrentViaDrill())]
        r = d / 2
        mycl = clearance_of(me)
        far = [box[0] - REACH, box[1] - REACH, box[2] + REACH, box[3] + REACH]
        items = []
        if not a.get('pads_only'):
            for t in b.GetTracks():
                if t.GetNetname() == me:
                    continue
                for c in copper(t):
                    bb = [c[1], c[2], c[1], c[2]] if c[0] == 'via' else \
                        [min(c[1][0], c[2][0]), min(c[1][1], c[2][1]), max(c[1][0], c[2][0]), max(c[1][1], c[2][1])]
                    if boxes_meet(bb, far):
                        items.append((c, max(mycl, T(t.GetOwnClearance(t.GetLayer())))))
        pads = []
        for f in b.GetFootprints():
            for p in f.Pads():
                if p.GetNetname() == me and me:
                    continue
                pr = pad_rec(f, p)
                if boxes_meet(pr['bbox'], far):
                    pads.append((pr, max(mycl, pr['clearance'])))
        neck = []
        for rule in a.get('neckdown') or []:
            for f in b.GetFootprints():
                if re.fullmatch(rule['refs'], f.GetReference()):
                    c, bb = courtyard(f)
                    if c is None:
                        continue
                    m = rule.get('margin', 0.0)
                    neck.append((c, [bb[0] - m, bb[1] - m, bb[2] + m, bb[3] + m], m, rule.get('clearance', 0.1)))
        areas = []
        for z, bb in rule_areas():
            if z.GetDoNotAllowVias() and boxes_meet(bb, far):
                o, segs = z.Outline(), []
                for i in range(o.OutlineCount()):
                    for ch in [o.COutline(i)] + [o.CHole(i, h) for h in range(o.HoleCount(i))]:
                        n = ch.PointCount()
                        for k in range(n):
                            p, q = ch.CPoint(k), ch.CPoint((k + 1) % n)
                            segs.append((p.x / M, p.y / M, q.x / M, q.y / M))
                areas.append((z, bb, segs))
        edge = T(ds.m_CopperEdgeClearance)
        outline = pcbnew.SHAPE_POLY_SET()
        has_outline = b.GetBoardPolygonOutlines(outline, False)
        edges = []          # the outline's (and its holes') segments near the box, mm
        if has_outline:
            for i in range(outline.OutlineCount()):
                chains = [outline.COutline(i)] + [outline.CHole(i, h) for h in range(outline.HoleCount(i))]
                for ch in chains:
                    n = ch.PointCount()
                    for k in range(n):
                        p, q = ch.CPoint(k), ch.CPoint((k + 1) % n)
                        sb = [min(p.x, q.x) / M, min(p.y, q.y) / M, max(p.x, q.x) / M, max(p.y, q.y) / M]
                        if boxes_meet(sb, far):
                            edges.append((p.x / M, p.y / M, q.x / M, q.y / M))
        spots, free = [], 0
        for x, y in grid(box, a.get('step', STEP)):
            P = V(x, y)
            nk = None
            for c, bb, m, ncl in neck:
                if (c.Contains(P) if m == 0 else (bb[0] <= x <= bb[2] and bb[1] <= y <= bb[3])):
                    nk = ncl
                    break
            worst, who = 9.0, ''
            for z, bb, segs in areas:
                if z.Outline().Contains(P):
                    worst, who = -9.0, 'rule area %s (no vias)' % (z.GetZoneName() or '?')
                else:                       # KiCad flags a via that only overlaps the area, so it counts like copper
                    da = min([dseg(x, y, *e) for e in segs] or [9.0]) - r
                    if da < worst:
                        worst, who = da, 'rule area %s (no vias)' % (z.GetZoneName() or '?')
            if has_outline and outline.OutlineCount():
                if not outline.Contains(P):
                    worst, who = -9.0, 'outside the board'
                else:
                    de = min([dseg(x, y, *e) for e in edges] or [9.0]) - r - edge
                    if de < worst:
                        worst, who = de, 'board edge'
            if worst > -9:
                for c, need in items:
                    need = nk if nk is not None else need
                    if c[0] == 'via':
                        dd = math.hypot(x - c[1], y - c[2]) - c[3]
                    else:
                        dd = dseg(x, y, c[1][0], c[1][1], c[2][0], c[2][1]) - c[3]
                    m = dd - r - need
                    if m < worst:
                        worst, who = m, '%s %s' % (short(c[4]) or 'no net', c[5] or 'via')
                for pr, need in pads:
                    need = nk if nk is not None else need
                    dd = math.hypot(x - pr['x'], y - pr['y']) - pr['r'] if pr['r'] else drect(x, y, *pr['bbox'])
                    m = dd - r - need
                    if m < worst:
                        worst, who = m, 'pad %s.%s (%s)' % (pr['ref'], pr['pad'], short(pr['net']) or 'no net')
            free += worst >= 0
            spots.append({'x': x, 'y': y, 'margin': round(worst, 3), 'nearest': who})
        spots.sort(key=lambda s: -s['margin'])
        out.update(net=me, via=[d, drill], clearance=mycl, pads_only=bool(a.get('pads_only')), checked=len(spots),
                   free=free, spots=spots[:a.get('top', 12)])
        finish()

    # ------------------------------------------------------------------------------------------------ near
    if cmd == 'near':
        box = a['box']
        res = {'tracks': [], 'vias': [], 'pads': [], 'parts': [], 'zones': [], 'rule_areas': []}
        for t in b.GetTracks():
            for c in copper(t):
                if c[0] == 'via':
                    if box[0] - c[3] <= c[1] <= box[2] + c[3] and box[1] - c[3] <= c[2] <= box[3] + c[3]:
                        res['vias'].append({'net': short(c[4]), 'at': [round(c[1], 3), round(c[2], 3)], 'd': round(2 * c[3], 3),
                                            'drill': round(T(t.GetDrillValue()), 3), 'uuid': t.m_Uuid.AsString(),
                                            'locked': t.IsLocked()})
                    break
                if seg_hits_box(c[1][0], c[1][1], c[2][0], c[2][1], [box[0] - c[3], box[1] - c[3], box[2] + c[3], box[3] + c[3]]):
                    res['tracks'].append({'net': short(c[4]), 'layer': c[5], 'a': [round(v, 3) for v in c[1]],
                                          'b': [round(v, 3) for v in c[2]], 'w': round(2 * c[3], 3),
                                          'uuid': t.m_Uuid.AsString(), 'locked': t.IsLocked()})
                    break
        for f in b.GetFootprints():
            for p in f.Pads():
                pr = pad_rec(f, p)
                if boxes_meet(pr['bbox'], box):
                    res['pads'].append({'pad': '%s.%s' % (pr['ref'], pr['pad']), 'net': short(pr['net']), 'at': [round(pr['x'], 3), round(pr['y'], 3)],
                                        'size': [round(pr['bbox'][2] - pr['bbox'][0], 3), round(pr['bbox'][3] - pr['bbox'][1], 3)],
                                        'layers': pr['layers'], 'through': pr['through'], 'function': pr['fn']})
            c, bb = courtyard(f)
            if bb is None:
                fb = f.GetBoundingBox(False)
                bb = [T(fb.GetLeft()), T(fb.GetTop()), T(fb.GetRight()), T(fb.GetBottom())]
            if boxes_meet(bb, box):
                pos = f.GetPosition()
                res['parts'].append({'ref': f.GetReference(), 'value': f.GetValue(), 'footprint': f.GetFPIDAsString(),
                                     'side': 'B' if f.IsFlipped() else 'F', 'at': [round(T(pos.x), 3), round(T(pos.y), 3)],
                                     'rot': f.GetOrientationDegrees(), 'courtyard': [round(v, 3) for v in bb],
                                     'locked': f.IsLocked()})
        for z in all_zones():
            zb = z.GetBoundingBox()
            bb = [T(zb.GetLeft()), T(zb.GetTop()), T(zb.GetRight()), T(zb.GetBottom())]
            if not boxes_meet(bb, box):
                continue
            o = z.Outline()
            pts = [V(x, y) for x, y in ((box[0], box[1]), (box[2], box[1]), (box[2], box[3]), (box[0], box[3]),
                                        ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2))]
            covers = sum(1 for P in pts if o.Contains(P))
            layers = [b.GetLayerName(L) for L in z.GetLayerSet().Seq()]
            if z.GetIsRuleArea():
                no = [k for k, g in (('vias', z.GetDoNotAllowVias), ('tracks', z.GetDoNotAllowTracks), ('pads', z.GetDoNotAllowPads),
                                     ('footprints', z.GetDoNotAllowFootprints), ('zone fills', z.GetDoNotAllowZoneFills)) if g()]
                res['rule_areas'].append({'name': z.GetZoneName(), 'layers': layers, 'no': no,
                                          'covers': 'all' if covers == 5 else 'part' if covers else 'edge'})
            else:
                res['zones'].append({'net': short(z.GetNetname()), 'name': z.GetZoneName(), 'layers': layers,
                                     'priority': z.GetAssignedPriority(), 'covers': 'all' if covers == 5 else 'part' if covers else 'edge'})
        out.update(box=box, **res)
        finish()

    # ------------------------------------------------------------------------------------------------ decap_facts
    if cmd == 'decap_facts':
        cap_re = re.compile(a.get('cap_refs') or r'^C[A-Z]*\d+')
        fps, nets = [], set()
        for f in b.GetFootprints():
            pads = []
            for p in f.Pads():
                pr = pad_rec(f, p)
                pads.append({'n': pr['pad'], 'net': pr['net'], 'x': round(pr['x'], 4), 'y': round(pr['y'], 4),
                             'bbox': [round(v, 4) for v in pr['bbox']], 'layers': pr['layers'] if not pr['through'] else ['all'],
                             'type': p.GetPinType(), 'fn': pr['fn']})
                if cap_re.match(f.GetReference()) and pr['net']:
                    nets.add(pr['net'])
            fps.append({'ref': f.GetReference(), 'value': f.GetValue(), 'sheet': f.GetSheetfile(),
                        'side': 'B' if f.IsFlipped() else 'F', 'pads': pads})
        cu = {}
        for t in b.GetTracks():
            n = t.GetNetname()
            if n not in nets:
                continue
            c = cu.setdefault(n, {'segs': [], 'vias': []})
            for x in copper(t):
                if x[0] == 'via':
                    c['vias'].append({'x': round(x[1], 4), 'y': round(x[2], 4)})
                else:
                    c['segs'].append({'a': [round(v, 4) for v in x[1]], 'b': [round(v, 4) for v in x[2]], 'layer': x[5]})
        out.update(footprints=fps, copper=cu)
        finish()

    # ------------------------------------------------------------------------------------------------ layout_facts
    # what layoutrules.py checks: tracks and vias with their netclass, pads with their zone connection, footprints,
    # zones with their fills, rule areas, the stack order. Zones are filled first (as the DRC fills them) unless
    # a['fill'] is false.
    if cmd == 'layout_facts':
        cu = [b.GetLayerName(L) for L in b.GetEnabledLayers().CuStack()]
        if a.get('fill', True):
            pcbnew.ZONE_FILLER(b).Fill(b.Zones())

        def rings(ps):
            """[[outline, hole, hole ...], ...] of a SHAPE_POLY_SET, mm"""
            out_ = []
            for i in range(ps.OutlineCount()):
                ol = ps.Outline(i)
                r = [[[round(T(ol.CPoint(j).x), 4), round(T(ol.CPoint(j).y), 4)] for j in range(ol.PointCount())]]
                for h in range(ps.HoleCount(i)):
                    hl = ps.Hole(i, h)
                    r.append([[round(T(hl.CPoint(j).x), 4), round(T(hl.CPoint(j).y), 4)] for j in range(hl.PointCount())])
                out_.append(r)
            return out_
        classes = {}

        def cls(n):
            if n not in classes:
                try:
                    classes[n] = ds.m_NetSettings.GetEffectiveNetClass(n).GetName()
                except Exception:
                    classes[n] = 'Default'
            return classes[n]
        tr, vi = [], []
        for t in b.GetTracks():
            n = t.GetNetname(); cls(n)
            for c in copper(t):
                if c[0] == 'via':
                    vi.append({'net': n, 'x': round(c[1], 4), 'y': round(c[2], 4), 'r': round(c[3], 4), 'id': t.m_Uuid.AsString()})
                else:
                    tr.append({'net': n, 'layer': c[5], 'a': [round(v, 4) for v in c[1]], 'b': [round(v, 4) for v in c[2]],
                               'w': round(2 * c[3], 4), 'id': t.m_Uuid.AsString(), 'arc': t.Type() == pcbnew.PCB_ARC_T})
        fps, pads, silk, silk_shapes = [], [], [], []
        SILK = {pcbnew.F_SilkS: 'F', pcbnew.B_SilkS: 'B'}

        def silk_rec(t, ref):
            """a visible text on a silkscreen layer: its box, height and stroke, mm"""
            if t.GetLayer() not in SILK or not t.IsVisible():
                return None
            try:
                txt = t.GetShownText(True)
            except TypeError:
                txt = t.GetShownText()
            if not txt.strip():
                return None
            bb = t.GetBoundingBox()
            return {'ref': ref, 'side': SILK[t.GetLayer()], 'text': txt, 'h': round(T(t.GetTextHeight()), 4),
                    'stroke': round(T(t.GetEffectiveTextPenWidth()), 4), 'x': round(T(t.GetPosition().x), 4),
                    'y': round(T(t.GetPosition().y), 4),
                    'bbox': [round(T(v), 4) for v in (bb.GetLeft(), bb.GetTop(), bb.GetRight(), bb.GetBottom())]}

        def shape_rec(g, ref):
            """a silkscreen line, arc, circle or polygon: a segment with its width, else its box"""
            if g.Type() != pcbnew.PCB_SHAPE_T or g.GetLayer() not in SILK:
                return None
            r = {'ref': ref, 'side': SILK[g.GetLayer()], 'w': round(T(g.GetWidth()), 4), 'id': g.m_Uuid.AsString()}
            if g.GetShape() == pcbnew.SHAPE_T_SEGMENT:
                r.update(k='seg', a=[round(T(g.GetStart().x), 4), round(T(g.GetStart().y), 4)],
                         b=[round(T(g.GetEnd().x), 4), round(T(g.GetEnd().y), 4)])
            else:
                bb = g.GetBoundingBox()
                r.update(k='box', bbox=[round(T(v), 4) for v in (bb.GetLeft(), bb.GetTop(), bb.GetRight(), bb.GetBottom())])
            return r

        def mask_of(p):
            """the pad's solder mask openings: [side, [l, t, r, b]] (the pad's box grown by its mask expansion)"""
            res = []
            for L, sd in ((pcbnew.F_Mask, 'F'), (pcbnew.B_Mask, 'B')):
                if p.IsOnLayer(L):
                    try:
                        e = T(p.GetSolderMaskExpansion(L))
                    except TypeError:
                        e = T(p.GetSolderMaskExpansion())
                    bb = p.GetBoundingBox()
                    res.append([sd, [round(T(bb.GetLeft()) - e, 4), round(T(bb.GetTop()) - e, 4),
                                     round(T(bb.GetRight()) + e, 4), round(T(bb.GetBottom()) + e, 4)]])
            return res

        def pad_poly(p):
            """the pad's copper outline on its first copper layer (rings), None if KiCad can't give it"""
            for L in (pcbnew.F_Cu, pcbnew.B_Cu) + tuple(b.GetLayerID(x) for x in cu):
                if p.IsOnLayer(L):
                    try:
                        try:
                            ps = p.GetEffectivePolygon(L, pcbnew.ERROR_INSIDE)
                        except TypeError:
                            ps = p.GetEffectivePolygon(pcbnew.ERROR_INSIDE)
                        return rings(ps)
                    except Exception:
                        return None
            return None

        def paste_of(p):
            """the pad's paste opening: {'side', 'area'} (its outline grown by the paste margin), None without paste"""
            for L, sd in ((pcbnew.F_Paste, 'F'), (pcbnew.B_Paste, 'B')):
                if p.IsOnLayer(L):
                    bb = p.GetBoundingBox()
                    w, h = T(bb.GetWidth()), T(bb.GetHeight())
                    try:
                        m = p.GetSolderPasteMargin(L)
                    except TypeError:
                        m = p.GetSolderPasteMargin()
                    mx, my = (T(m.x), T(m.y)) if hasattr(m, 'x') else (T(m), T(m))
                    return {'side': sd, 'area': round(max(0.0, w + 2 * mx) * max(0.0, h + 2 * my), 4)}
            return None

        def crtyd_rings(f):
            c = f.GetCourtyard(pcbnew.B_CrtYd if f.IsFlipped() else pcbnew.F_CrtYd)
            return rings(c) if c.OutlineCount() else []

        def models_of(f):
            """3D models with their file resolved (env vars expanded), offset, scale and rotation"""
            res = []
            for m in f.Models():
                fn = m.m_Filename
                try:
                    fn = pcbnew.ExpandEnvVarSubstitutions(fn, b.GetProject())
                except Exception:
                    fn = os.path.expandvars(fn)
                res.append({'file': m.m_Filename, 'path': fn, 'show': bool(m.m_Show),
                            'offset': [m.m_Offset.x, m.m_Offset.y, m.m_Offset.z],
                            'scale': [m.m_Scale.x, m.m_Scale.y, m.m_Scale.z],
                            'rotate': [m.m_Rotation.x, m.m_Rotation.y, m.m_Rotation.z]})
            return res
        for f in b.GetFootprints():
            bb = f.GetBoundingBox(False)
            fps.append({'ref': f.GetReference(), 'value': f.GetValue(), 'side': 'B' if f.IsFlipped() else 'F',
                        'x': T(f.GetPosition().x), 'y': T(f.GetPosition().y), 'sheet': f.GetSheetfile(),
                        'bbox': [T(bb.GetLeft()), T(bb.GetTop()), T(bb.GetRight()), T(bb.GetBottom())],
                        'zone_connection': int(f.GetLocalZoneConnection()), 'fpid': str(f.GetFPIDAsString()),
                        'locked': f.IsLocked(), 'crtyd': crtyd_rings(f), 'models': models_of(f), 'rot': f.GetOrientationDegrees(),
                        'fields': {x.GetName(): x.GetText() for x in f.GetFields()
                                   if x.GetName() not in ('Reference', 'Value', 'Footprint', 'Datasheet')}})
            rt = f.Reference()
            rb = rt.GetBoundingBox()
            fps[-1]['ref_text'] = {'side': SILK.get(rt.GetLayer()), 'layer': b.GetLayerName(rt.GetLayer()),
                                   'visible': bool(rt.IsVisible()), 'h': round(T(rt.GetTextHeight()), 4),
                                   'stroke': round(T(rt.GetEffectiveTextPenWidth()), 4), 'angle': rt.GetTextAngleDegrees(),
                                   'x': round(T(rt.GetPosition().x), 4), 'y': round(T(rt.GetPosition().y), 4),
                                   'bbox': [round(T(v), 4) for v in (rb.GetLeft(), rb.GetTop(), rb.GetRight(), rb.GetBottom())]}
            for g in f.GraphicalItems():
                sh = shape_rec(g, f.GetReference())
                if sh:
                    silk_shapes.append(sh)
            for t in [f.Reference(), f.Value()] + [g for g in f.GraphicalItems() if g.Type() == pcbnew.PCB_TEXT_T]:
                s_ = silk_rec(t, f.GetReference())
                if s_:
                    s_['kind'] = 'reference' if t is f.Reference() or s_['text'] == f.GetReference() else \
                        'value' if t is f.Value() else 'text'
                    silk.append(s_)
            for p in f.Pads():
                pr = pad_rec(f, p); cls(pr['net'])
                pads.append({'ref': pr['ref'], 'n': pr['pad'], 'net': pr['net'], 'x': round(pr['x'], 4), 'y': round(pr['y'], 4),
                             'bbox': [round(v, 4) for v in pr['bbox']], 'through': pr['through'],
                             'layers': [L for L in cu if p.IsOnLayer(b.GetLayerID(L))],
                             'zone_connection': int(p.GetLocalZoneConnection()), 'mask': mask_of(p), 'poly': pad_poly(p),
                             'paste': paste_of(p)})
        for t in b.GetDrawings():
            sh = shape_rec(t, None)
            if sh:
                silk_shapes.append(sh)
            if t.Type() in (pcbnew.PCB_TEXT_T, getattr(pcbnew, 'PCB_TEXTBOX_T', -1)):
                s_ = silk_rec(t, None)
                if s_:
                    s_['kind'] = 'board'
                    silk.append(s_)
        zones, areas = [], []
        for z in all_zones():
            layers = [b.GetLayerName(L) for L in z.GetLayerSet().Seq() if b.GetLayerName(L) in cu]
            if z.GetIsRuleArea():
                areas.append({'name': z.GetZoneName(), 'layers': layers, 'pts': rings(z.Outline()),
                              'no': [k for k, g in (('vias', z.GetDoNotAllowVias), ('tracks', z.GetDoNotAllowTracks),
                                                    ('pads', z.GetDoNotAllowPads), ('footprints', z.GetDoNotAllowFootprints),
                                                    ('zone fills', z.GetDoNotAllowZoneFills)) if g()]})
                continue
            cls(z.GetNetname())
            for L in layers:
                zones.append({'net': z.GetNetname(), 'name': z.GetZoneName(), 'layer': L, 'priority': z.GetAssignedPriority(),
                              'outline': rings(z.Outline()), 'fill': rings(z.GetFilledPolysList(b.GetLayerID(L))),
                              'pad_connection': int(z.GetPadConnection())})
        ol = pcbnew.SHAPE_POLY_SET()
        try:
            b.GetBoardPolygonOutlines(ol, True)
        except TypeError:
            b.GetBoardPolygonOutlines(ol)
        cw = {}
        for n in classes:
            try:
                c = ds.m_NetSettings.GetEffectiveNetClass(n)
                cw[classes[n]] = {'track': T(c.GetTrackWidth()), 'dp_width': T(c.GetDiffPairWidth()),
                                  'dp_gap': T(c.GetDiffPairGap())}
            except Exception:
                pass
        out.update(board=os.path.abspath(a['board']), layers=cu, tracks=tr, vias=vi, pads=pads, footprints=fps, zones=zones,
                   rule_areas=areas, silk=silk, silk_shapes=silk_shapes,
                   class_widths=cw,
                   netclass=classes, outline=rings(ol), clearance={n: round(clearance_of(n), 4) for n in classes},
                   via=[T(ds.GetCurrentViaSize()), T(ds.GetCurrentViaDrill())], min_clearance=T(ds.m_MinClearance),
                   hole_to_hole=T(ds.m_HoleToHoleMin), hole_clearance=T(ds.m_HoleClearance),
                   edge_clearance=T(ds.m_CopperEdgeClearance))
        finish()

    # --- edits: the copper of a part's pads ---------------------------------------------------------------------
    tracks = list(b.GetTracks())

    def key(t):
        return t.m_Uuid.AsString()

    def ends(t):
        if t.Type() == pcbnew.PCB_VIA_T:
            p = t.GetPosition()
            return [(round(T(p.x), 4), round(T(p.y), 4))]
        s, e = t.GetStart(), t.GetEnd()
        return [(round(T(s.x), 4), round(T(s.y), 4)), (round(T(e.x), 4), round(T(e.y), 4))]

    def touches(p, t):
        if t.GetNetCode() != p.GetNetCode():
            return False
        if t.Type() != pcbnew.PCB_VIA_T and not p.IsOnLayer(t.GetLayer()):
            return False
        return any(p.HitTest(V(x, y)) for x, y in ends(t))

    def rip_pad_copper(pads, skip_refs):
        """the copper chains that start on these pads, up to a branch or another part's pad of the net"""
        start = [key(t) for p in pads for t in tracks if touches(p, t)]
        others = [(q, q.GetNetCode()) for f in b.GetFootprints() if f.GetReference() not in skip_refs for q in f.Pads()]

        def stop_at(e):
            P = V(*e)
            return any(q.HitTest(P) for q, nc in others if nc)
        by_net = {}
        for t in tracks:
            by_net.setdefault(t.GetNetCode(), []).append(t)
        rip = set()
        for p in pads:
            items = [(key(t), ends(t)) for t in by_net.get(p.GetNetCode(), [])]
            mine = [k for k in start if k in dict(items)]
            rip |= chain_ends(items, mine, stop_at)
        return remove([t for t in tracks if key(t) in rip])

    def remove(items):
        gone = []
        for t in items:
            b.Remove(t); GRAVE.append(t); tracks.remove(t)
            gone.append({'kind': 'via' if t.Type() == pcbnew.PCB_VIA_T else 'track', 'net': short(t.GetNetname()),
                         'layer': None if t.Type() == pcbnew.PCB_VIA_T else t.GetLayerName(), 'uuid': key(t)})
        return gone

    # ------------------------------------------------------------------------------------------------ rip
    if cmd == 'rip':
        want = set(a['uuids'])
        gone = remove([t for t in tracks if key(t) in want])
        out.update(ripped=gone, asked=len(want), missing=sorted(want - {g['uuid'] for g in gone}))
        save(); finish()

    # ------------------------------------------------------------------------------------------------ place
    if cmd == 'place':
        old = find_fp(a['ref'])
        if old.IsLocked() and not a.get('force'):
            raise SystemExit('%s is locked in KiCad; unlock it there, or pass force' % a['ref'])
        ripped = rip_pad_copper(list(old.Pads()), {a['ref']}) if a.get('rip', True) else []
        f = old
        if a.get('footprint'):
            lib, name = a['footprint']
            new = pcbnew.FootprintLoad(lib, name)
            if new is None:
                raise SystemExit('footprint %s not found in %s' % (name, lib))
            pn = {p.GetNumber(): p.GetNetname() for p in old.Pads()}
            new.SetReference(a['ref']); new.SetValue(a.get('value') or old.GetValue())
            b.Add(new)
            if old.IsFlipped():
                new.Flip(new.GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)
            new.SetPosition(old.GetPosition()); new.SetOrientation(old.GetOrientation())
            extra = a.get('nets') or {}
            lost = sorted(set(pn) - {p.GetNumber() for p in new.Pads()}, key=lambda s: (len(s), s))
            for p in new.Pads():
                n = extra.get(p.GetNumber(), pn.get(p.GetNumber()))
                if n:
                    p.SetNet(find_net(n))
            if lost:
                out['warnings'].append('pads of the old footprint with no pad of the same number on the new one: %s (nets %s)'
                                       % (', '.join(lost), ', '.join(sorted({short(pn[k]) for k in lost if pn[k]})) or 'none'))
            b.Remove(old); GRAVE.append(old)
            f = new
        elif a.get('value'):
            f.SetValue(a['value'])
        if a.get('side') and (a['side'] == 'B') != f.IsFlipped():
            f.Flip(f.GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)
        if a.get('at'):
            f.SetPosition(V(*a['at']))
        elif a.get('by'):
            p = f.GetPosition(); f.SetPosition(V(T(p.x) + a['by'][0], T(p.y) + a['by'][1]))
        if a.get('rot') is not None:
            f.SetOrientationDegrees(a['rot'])
        c, bb = courtyard(f)
        pads = [pad_rec(f, p) for p in f.Pads()]
        if pads:
            pb = [min(p['bbox'][0] for p in pads), min(p['bbox'][1] for p in pads), max(p['bbox'][2] for p in pads), max(p['bbox'][3] for p in pads)]
            if bb is None:
                out['warnings'].append('%s has no courtyard: the router and DRC see no keep-out around it; draw one around the pads' % a['ref'])
            elif pb[0] < bb[0] - 1e-3 or pb[1] < bb[1] - 1e-3 or pb[2] > bb[2] + 1e-3 or pb[3] > bb[3] + 1e-3:
                out['warnings'].append('the courtyard of %s is smaller than its pads (courtyard %s, pads %s): converted footprints often '
                                       'outline the body only; redraw it around the pads plus the usual margin'
                                       % (a['ref'], [round(v, 3) for v in bb], [round(v, 3) for v in pb]))
        pos = f.GetPosition()
        out.update(ref=a['ref'], footprint=f.GetFPIDAsString() or (a.get('footprint') or ['', ''])[1], value=f.GetValue(),
                   side='B' if f.IsFlipped() else 'F', at=[round(T(pos.x), 4), round(T(pos.y), 4)], rot=f.GetOrientationDegrees(),
                   pads=[{'pad': p['pad'], 'net': short(p['net'])} for p in pads], ripped=ripped)
        save(); finish()

    # ------------------------------------------------------------------------------------------------ swap_pin
    if cmd == 'swap_pin':
        f = find_fp(a['ref'])
        net = find_net(a['net']); me = net.GetNetname()
        src = [p for p in f.Pads() if p.GetNetname() == me]
        dst = [p for p in f.Pads() if p.GetNumber() == a['pin']]
        if not src:
            raise SystemExit('%s has no pad on net %s' % (a['ref'], short(me)))
        if not dst:
            raise SystemExit('%s has no pad %s' % (a['ref'], a['pin']))
        dst_net = dst[0].GetNetname()
        if dst_net and dst_net != me and not a.get('exchange'):
            raise SystemExit('pad %s.%s is on net %s: pass exchange to swap the two nets, or pick a free pad'
                             % (a['ref'], a['pin'], short(dst_net)))
        if len(src) > 1:
            raise SystemExit('%s has %d pads on %s (%s): a net on several pads is not moved'
                             % (a['ref'], len(src), short(me), ', '.join(p.GetNumber() for p in src)))
        s, d = src[0], dst[0]
        ripped = rip_pad_copper([s, d], {a['ref']})
        old_dst = d.GetNet()
        d.SetNet(net)
        if dst_net and a.get('exchange'):
            s.SetNet(old_dst)
        else:
            s.SetNetCode(0)
        out.update(ref=a['ref'], moved=[{'net': short(me), 'from': s.GetNumber(), 'to': d.GetNumber(),
                                         'from_function': s.GetPinFunction(), 'to_function': d.GetPinFunction()}]
                   + ([{'net': short(dst_net), 'from': d.GetNumber(), 'to': s.GetNumber(),
                        'from_function': d.GetPinFunction(), 'to_function': s.GetPinFunction()}] if dst_net and a.get('exchange') else []),
                   ripped=ripped)
        save(); finish()

    # ------------------------------------------------------------------------------------------------ add_via, add_track
    added = []

    def add_track(layer, p, q, net, w):
        t = pcbnew.PCB_TRACK(b); t.SetStart(V(*p)); t.SetEnd(V(*q)); t.SetWidth(int(round(w * M)))
        t.SetLayer(b.GetLayerID(layer)); t.SetNet(net); b.Add(t); added.append((key(t), net.GetNetname()))

    def check_saved():
        """KiCad gives copper that touches another net's copper, and no pad of its own net, that other net when it
        saves: read the file back and say so"""
        b2 = pcbnew.LoadBoard(a['out'])
        now = {key(t): t.GetNetname() for t in b2.GetTracks()}
        moved = sorted({(want, now[k]) for k, want in added if k in now and now[k] != want})
        for want, got in moved:
            out['warnings'].append('KiCad saved copper meant for %s as %s: it touches %s copper and no pad of %s. Start it on '
                                   'copper or a pad of its own net, and keep it clear of other nets' % (short(want), short(got), short(got), short(want)))

    if cmd == 'add_via':
        net = find_net(a['net']); me = net.GetNetname()
        x, y = a['at']; d, drill = a.get('via') or [T(ds.GetCurrentViaSize()), T(ds.GetCurrentViaDrill())]
        r = d / 2; mycl = clearance_of(me)
        for z, bb in rule_areas():
            if z.GetDoNotAllowVias() and z.Outline().Collide(V(x, y), int(round(r * M))):
                raise SystemExit('no via at (%.3f, %.3f): it reaches into rule area %s, which allows no vias (viaspot finds '
                                 'free spots)' % (x, y, z.GetZoneName() or '?'))
        for f in b.GetFootprints():
            for p in f.Pads():
                if p.GetNetname() == me and me:
                    continue
                pr = pad_rec(f, p)
                dd = math.hypot(x - pr['x'], y - pr['y']) - pr['r'] if pr['r'] else drect(x, y, *pr['bbox'])
                if dd - r - max(mycl, pr['clearance']) < 0:
                    raise SystemExit('no via at (%.3f, %.3f): pad %s.%s (%s) is in the way (viaspot finds free spots)'
                                     % (x, y, pr['ref'], pr['pad'], short(pr['net']) or 'no net'))
        clash = []
        for t in tracks:
            if t.GetNetname() == me:
                continue
            for c in copper(t):
                dd = math.hypot(x - c[1], y - c[2]) - c[3] if c[0] == 'via' else dseg(x, y, c[1][0], c[1][1], c[2][0], c[2][1]) - c[3]
                if dd - r - max(mycl, T(t.GetOwnClearance(t.GetLayer()))) < 0:
                    clash.append(t)
                    break
        if clash and not a.get('rip'):
            raise SystemExit('no via at (%.3f, %.3f): copper of other nets in the way (%s); pass rip to remove it (the finish '
                             'routes those nets again)' % (x, y, ', '.join(sorted({'%s %s' % (short(t.GetNetname()), 'via' if t.Type() == pcbnew.PCB_VIA_T else t.GetLayerName()) for t in clash}))))
        ripped = remove(clash)
        v = pcbnew.PCB_VIA(b); v.SetPosition(V(x, y)); v.SetWidth(int(round(d * M))); v.SetDrill(int(round(drill * M)))
        v.SetViaType(pcbnew.VIATYPE_THROUGH); v.SetNet(net); b.Add(v); added.append((key(v), me))
        if a.get('to'):
            add_track(a['layer'], (x, y), a['to'], net, a.get('width') or width_of(me))
        out.update(net=short(me), at=[x, y], via=[d, drill], stub=a.get('to'), ripped=ripped)
        save(); check_saved(); finish()

    if cmd == 'add_vias':
        # many through vias at once (a via fence), no stubs: the caller (fence.py) picked spots clear of other copper
        for v_ in a['vias']:
            net = find_net(v_['net']); d, drill = v_['via']
            v = pcbnew.PCB_VIA(b); v.SetPosition(V(v_['x'], v_['y'])); v.SetWidth(int(round(d * M))); v.SetDrill(int(round(drill * M)))
            v.SetViaType(pcbnew.VIATYPE_THROUGH); v.SetNet(net); b.Add(v); added.append((key(v), net.GetNetname()))
        out.update(added=len(a['vias']))
        save(); check_saved(); finish()

    if cmd == 'set_silk':
        # reference texts moved, resized or hidden: [{ref, x, y, h, stroke, angle, visible}]
        for e in a['texts']:
            t = find_fp(e['ref']).Reference()
            if 'x' in e:
                t.SetPosition(V(e['x'], e['y']))
            if e.get('h'):
                t.SetTextSize(pcbnew.VECTOR2I(int(round(e['h'] * M)), int(round(e['h'] * M))))
            if e.get('stroke'):
                t.SetTextThickness(int(round(e['stroke'] * M)))
            if e.get('angle') is not None:
                t.SetTextAngleDegrees(e['angle'])
            if 'visible' in e:
                t.SetVisible(bool(e['visible']))
            if e.get('layer'):
                t.SetLayer(b.GetLayerID(e['layer']))
        # silkscreen lines clipped: [{id, pieces: [[[x, y], [x, y]], ...]}] (no pieces: the line goes)
        owners = {}
        for f in b.GetFootprints():
            for g in f.GraphicalItems():
                owners[g.m_Uuid.AsString()] = (f, g)
        for g in b.GetDrawings():
            owners[g.m_Uuid.AsString()] = (None, g)
        clipped = 0
        for e in a.get('clip', []):
            if e['id'] not in owners:
                continue
            f, g = owners[e['id']]
            for pa, pb in e['pieces']:
                n = pcbnew.PCB_SHAPE(f if f is not None else b)
                n.SetShape(pcbnew.SHAPE_T_SEGMENT); n.SetLayer(g.GetLayer()); n.SetWidth(g.GetWidth())
                n.SetStart(V(*pa)); n.SetEnd(V(*pb))
                (f if f is not None else b).Add(n)
            (f if f is not None else b).Remove(g); GRAVE.append(g)
            clipped += 1
        out.update(changed=len(a['texts']), clipped=clipped)
        save(); finish()

    if cmd == 'add_track':
        net = find_net(a['net'])
        pts = a['points']
        if len(pts) < 2:
            raise SystemExit('a track needs two points or more')
        if b.GetLayerID(a['layer']) < 0:
            raise SystemExit('no layer %s on the board' % a['layer'])
        w = a.get('width') or width_of(net.GetNetname())
        for p, q in zip(pts, pts[1:]):
            add_track(a['layer'], p, q, net, w)
        out.update(net=short(net.GetNetname()), layer=a['layer'], segments=len(pts) - 1, width=w)
        save(); check_saved(); finish()

    if cmd == 'straighten_apply':
        # straighten.plan's tracks: these go, those come (same net, layer and width as the run they replace)
        want = set(a['remove'])
        gone = [t for t in tracks if key(t) in want and t.Type() != pcbnew.PCB_VIA_T]
        if len(gone) != len(want):
            raise SystemExit('%d of the tracks to straighten are not on the board' % (len(want) - len(gone)))
        remove(gone)
        nets = {}
        for t in a['add']:
            if t['net'] not in nets:
                nets[t['net']] = find_net(t['net'])
            add_track(t['layer'], t['a'], t['b'], nets[t['net']], t['w'])
        out.update(removed=len(gone), added=len(a['add']))
        save(); check_saved(); finish()

    # ------------------------------------------------------------------------------------------------ sync
    if cmd == 'sync_facts':
        fps = []
        for f in b.GetFootprints():
            fps.append({'ref': f.GetReference(), 'fpid': str(f.GetFPIDAsString()), 'value': f.GetValue(),
                        'path': f.GetPath().AsString(), 'fields': {x.GetName(): x.GetText() for x in f.GetFields()
                                                                   if x.GetName() not in ('Reference', 'Value', 'Footprint')},
                        'pads': {p.GetNumber(): p.GetNetname() for p in f.Pads() if p.GetNumber()},
                        'models': [m.m_Filename for m in f.Models()]})
        out.update(footprints=fps, nets=[str(k) for k in names if k])
        finish()

    if cmd == 'sync_board':
        # part changes carried into the project: footprints saved into the project's library (its nickname on the
        # part), 3D model paths, net names (a whole net renamed, or single pads moved to a net)
        for e in a.get('export', []):
            f = b.FindFootprintByReference(e['ref'])
            os.makedirs(e['lib_dir'], exist_ok=True)      # FootprintLibCreate needs a wx app; FootprintSave does not
            f.SetFPID(pcbnew.LIB_ID(e['lib'], e['name']))
            pcbnew.PCB_IO_MGR.FindPlugin(pcbnew.PCB_IO_MGR.KICAD_SEXP).FootprintSave(e['lib_dir'], f)
        for ref, mp in a.get('models', {}).items():
            f = b.FindFootprintByReference(ref)
            for m in f.Models():
                if m.m_Filename in mp:
                    m.m_Filename = mp[m.m_Filename]
        for old, new in a.get('rename', {}).items():
            n = b.FindNet(old)
            if n is not None and b.FindNet(new) is None:
                n.SetNetname(new)
        made = {}
        for x in a.get('pads', []):
            f = b.FindFootprintByReference(x['ref'])
            n = b.FindNet(x['net']) or made.get(x['net'])
            if n is None:
                n = pcbnew.NETINFO_ITEM(b, x['net']); b.Add(n); made[x['net']] = n
            for p in f.Pads():
                if p.GetNumber() == x['pad']:
                    p.SetNet(n)
        out.update(exported=len(a.get('export', [])), renamed=len(a.get('rename', {})), pads=len(a.get('pads', [])))
        save(); finish()

    if cmd == 'fill_zones':
        out.update(zones=len(list(b.Zones())))
        save(); finish()

    raise SystemExit('unknown command %s' % cmd)


if __name__ == '__main__':
    main()

# extract.py board.kicad_pcb out.json : dump a KiCad board for pcbroute (run with KiCad's python)
# copper shapes per copper layer (pads as polygons, tracks, vias + drill holes), pads with pin
# functions, zones, rule areas and the board outline.
import pcbnew, sys, os, json

b = pcbnew.LoadBoard(sys.argv[1]); M = 1e6
cu = [b.GetLayerName(l) for l in b.GetEnabledLayers().CuStack()]
lid = {n: b.GetLayerID(n) for n in cu}
o = {'version': 8, 'layers': cu, 'shapes': {L: [] for L in cu}, 'pads': [], 'zones': [], 'keepouts': [], 'footprints': []}


def poly(ps):
    out = []
    for i in range(ps.OutlineCount()):
        ol = ps.Outline(i)
        out.append([[ol.CPoint(j).x / M, ol.CPoint(j).y / M] for j in range(ol.PointCount())])
    return out


def fn(p):
    f = p.GetPinFunction() or ''
    return f[:-len(p.GetNumber()) - 1] if f.endswith('_' + p.GetNumber()) else f


def own_clearance(p):
    """the pad's own clearance in mm (the pad's local clearance, else its footprint's), None when neither sets one"""
    try:
        c = p.GetClearanceOverrides(None)
    except Exception:
        try:
            c = p.GetLocalClearance()
        except Exception:
            c = None
    return c / M if c else None


for f in b.Footprints():
    side = 'B' if f.GetLayer() == pcbnew.B_Cu else 'F'
    cy = None
    try:
        cs = f.GetCourtyard(pcbnew.B_CrtYd if side == 'B' else pcbnew.F_CrtYd)
        if cs.OutlineCount():
            bb = cs.BBox(); cy = [bb.GetLeft() / M, bb.GetTop() / M, bb.GetRight() / M, bb.GetBottom() / M]
    except Exception:
        pass
    o['footprints'].append({'ref': f.GetReference(), 'x': f.GetPosition().x / M, 'y': f.GetPosition().y / M,
                            'rot': f.GetOrientationDegrees(), 'side': side, 'crtyd': cy, 'locked': f.IsLocked(),
                            'fpid': str(f.GetFPIDAsString())})
    for p in f.Pads():
        ls = [L for L in cu if p.IsOnLayer(lid[L])]
        pid = f.GetReference() + '.' + p.GetNumber()
        cl = own_clearance(p)       # only when set: boards without one give the same json as before
        for L in ls:
            for pts in poly(p.GetEffectivePolygon(lid[L], pcbnew.ERROR_OUTSIDE)):
                o['shapes'][L].append(dict({'k': 'poly', 'pts': pts, 'net': p.GetNetname(), 'ref': pid}, **({'cl': cl} if cl else {})))
        th = p.GetAttribute() in (pcbnew.PAD_ATTRIB_PTH, pcbnew.PAD_ATTRIB_NPTH)
        o['pads'].append(dict({'ref': f.GetReference(), 'n': p.GetNumber(), 'net': p.GetNetname(), 'x': p.GetPosition().x / M,
                               'y': p.GetPosition().y / M, 'side': side, 'th': th, 'layers': ls,
                               'fn': fn(p), 'type': p.GetPinType()}, **({'cl': cl} if cl else {})))
        if p.GetDrillSizeX() > 0:
            for L in cu:
                o['shapes'][L].append({'k': 'circ', 'x': p.GetPosition().x / M, 'y': p.GetPosition().y / M,
                                       'r': p.GetDrillSizeX() / M / 2, 'net': p.GetNetname(), 'ref': 'hole', 'id': pid})
def _track_key(t):
    """a fixed order for tracks and vias: KiCad saves them in an order that changes between runs (the same board,
    applied twice, gives the same items in a different order), and the router's search breaks ties by input order,
    so the result depended on it"""
    via = t.GetClass() == 'PCB_VIA'
    s, e = t.GetStart(), t.GetEnd()
    return (0 if via else 1, '' if via else b.GetLayerName(t.GetLayer()), t.GetNetname(),
            s.x, s.y, e.x, e.y, t.GetWidth(pcbnew.F_Cu) if via else t.GetWidth(), t.GetClass(), t.m_Uuid.AsString())


for t in sorted(b.GetTracks(), key=_track_key):
    if t.GetClass() == 'PCB_VIA':
        x, y = t.GetPosition().x / M, t.GetPosition().y / M
        through = t.IsOnLayer(lid[cu[0]]) and t.IsOnLayer(lid[cu[-1]])
        for L in cu:
            o['shapes'][L].append({'k': 'circ', 'through': through, 'x': x, 'y': y, 'r': t.GetWidth(pcbnew.F_Cu) / M / 2, 'net': t.GetNetname(), 'ref': 'via',
                                   'locked': t.IsLocked()})
            o['shapes'][L].append({'k': 'circ', 'x': x, 'y': y, 'r': t.GetDrillValue() / M / 2, 'net': t.GetNetname(), 'ref': 'hole',
                                   'locked': t.IsLocked()})
    else:
        L = b.GetLayerName(t.GetLayer())
        if L in o['shapes']:
            o['shapes'][L].append({'k': 'seg', 'a': [t.GetStart().x / M, t.GetStart().y / M], 'b': [t.GetEnd().x / M, t.GetEnd().y / M],
                                   'r': t.GetWidth() / M / 2, 'net': t.GetNetname(), 'ref': 'trk', 'locked': t.IsLocked(),
                                   'id': t.m_Uuid.AsString(), **({'arc': True} if t.GetClass() == 'PCB_ARC' else {})})
# keep-outs drawn inside a footprint (a Tag-Connect's no-via area, a connector's) are not in b.Zones()
for z in list(b.Zones()) + [z for f in b.Footprints() for z in f.Zones() if z.GetIsRuleArea()]:
    e = {'layers': [b.GetLayerName(x) for x in z.GetLayerSet().Seq()], 'net': z.GetNetname(), 'name': z.GetZoneName(),
         'pts': poly(z.Outline()), 'notracks': z.GetIsRuleArea() and z.GetDoNotAllowTracks(),
         'novias': z.GetIsRuleArea() and z.GetDoNotAllowVias(), 'priority': z.GetAssignedPriority()}
    (o['keepouts'] if z.GetIsRuleArea() else o['zones']).append(e)
# solder mask openings drawn on the mask layers (an exposed copper strip for a shield cover, ...): new copper of
# the outer layer on that side, and vias, keep out of them (else KiCad reports solder mask bridges)
mask = {pcbnew.F_Mask: cu[0], pcbnew.B_Mask: cu[-1]}
items = list(b.GetDrawings())
for f in b.Footprints():
    items += list(f.GraphicalItems())
for g in items:
    if g.GetLayer() not in mask or g.GetClass() not in ('PCB_SHAPE', 'FP_SHAPE'):
        continue
    ps = pcbnew.SHAPE_POLY_SET()
    try:
        g.TransformShapeToPolygon(ps, g.GetLayer(), 0, pcbnew.FromMM(0.005), pcbnew.ERROR_OUTSIDE)
    except Exception:
        continue
    if ps.OutlineCount():
        o['keepouts'].append({'layers': [mask[g.GetLayer()]], 'net': '', 'name': 'mask opening', 'pts': poly(ps),
                              'notracks': True, 'novias': False, 'priority': 0, 'mask': True})
ol = pcbnew.SHAPE_POLY_SET()
try:
    b.GetBoardPolygonOutlines(ol, True)
except TypeError:
    b.GetBoardPolygonOutlines(ol)
o['outline'] = poly(ol)
bb = b.GetBoardEdgesBoundingBox()
o['edge'] = [bb.GetLeft() / M, bb.GetTop() / M, bb.GetRight() / M, bb.GetBottom() / M]
# KiCad's own connectivity, zones filled as the DRC fills them: every pad's cluster named by its lowest pad.
# KiCad's unconnected list may name any pad of a cluster joined only through a zone (which one depends on the
# platform's item order); drc.canonical uses this to name each item the same way everywhere.
pcbnew.ZONE_FILLER(b).Fill(b.Zones()); b.BuildConnectivity()
if '--filled' in sys.argv[3:]:
    # Only the post-route electrical check needs filled copper. Preserve islands
    # and interior rings, including empty layers where the entire pour vanished.
    o['filled_zones'] = []
    for z in b.Zones():
        if z.GetIsRuleArea() or not z.GetNetname():
            continue
        for layer in z.GetLayerSet().Seq():
            if b.GetLayerName(layer) not in cu:
                continue
            ps = z.GetFilledPolysList(layer)
            for i, pts in enumerate(poly(ps)):
                holes = []
                for h in range(ps.HoleCount(i)):
                    ring = ps.Hole(i, h)
                    holes.append([[ring.CPoint(j).x / M, ring.CPoint(j).y / M] for j in range(ring.PointCount())])
                o['filled_zones'].append({'net': z.GetNetname(), 'layers': [b.GetLayerName(layer)],
                                          'pts': [pts], 'holes': holes})
cn = b.GetConnectivity(); pc = {}
for f in b.GetFootprints():
    for p in f.Pads():
        k = '%s.%s' % (f.GetReference(), p.GetNumber())
        if not p.GetNetname() or k in pc:
            continue
        grp = [p] + [q for q in cn.GetConnectedPads(p) if q.GetNetname() == p.GetNetname()]
        keys = ['%s.%s' % (q.GetParentFootprint().GetReference(), q.GetNumber()) for q in grp]
        low = min(keys, key=lambda x: tuple(x.rsplit('.', 1)))
        for x in keys:
            pc.setdefault(x, low)
o['pad_cluster'] = pc
json.dump(o, open(sys.argv[2], 'w'))
print('layers', len(cu), 'pads', len(o['pads']), 'zones', len(o['zones']), 'keepouts', len(o['keepouts']))
sys.stdout.flush(); os._exit(0)

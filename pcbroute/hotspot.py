# hotspot.py : a stage (or finish round) left nets failed. Instead of running the whole stage again blindly,
# find WHERE they fail and WHAT is in the way there, act on that, and route again only the nets involved.
#
#   1. map     every failed net is routed alone, then with relaxed obstacles priced by kind (soft costs).
#              The path found and the shapes it crosses name the blockers: power via, signal via, track,
#              bus copper, part. Nets that route alone lost to congestion: the stage's own routes they
#              compete with are recorded. Nets with no path even then are walled in for good ("fixed"),
#              or only by parts that may not move ("design": move them by hand or list them in `movable`).
#              Failures near each other form one hotspot.
#   2. act     per blocker kind:
#                tracks / signal vias -> ripped, their nets routed again with the failed ones
#                power vias           -> ripped, their pads get a new via to the plane (fanout), and new
#                                        vias of other nets stay out of the failed net's corridor
#                parts                -> moved away from the corridor (directed, larger reach)
#                pads on one outer layer, cheaper without vias -> the net stays on that layer
#                congestion           -> the competing nets are routed again together with it
#   3. reroute the involved nets only, against everything else of the result (frozen), and keep the
#              result only if it scores better.
# Fixed / design nets are reported and not tried again by later rounds.
import math, re, os, json
import numpy as np
from .stage import Ctx, item_of, log
from .pins import power_net, polydist
from .unblock import prep, soft_costs, blockers, path_points, shape_bbox, try_move

ATTEMPT_KINDS = ('track', 'via', 'power_via', 'part')


def _short(n):
    return n.split('/')[-1] or n


def kind_of(s, bus):
    if s['k'] == 'poly':
        return 'part'
    if s['net'] in bus:
        return 'bus'
    if s['k'] == 'circ':
        return 'power_via' if power_net(s['net']) else 'via'
    return 'track'


def cost_fn(bus):
    """price of crossing a relaxed shape: power vias are cheap (a new via to the plane is easy), locked
    copper of earlier stages dearer than loose copper, buses nearly a wall"""
    def f(L, s):
        k = kind_of(s, bus); lk = bool(s.get('locked'))
        if k == 'bus':
            return 400.0
        if k == 'part':
            return 60.0
        if k == 'power_via':
            return 8.0 if lk else 4.0
        if k == 'via':
            return 40.0 if lk else 12.0
        return (50.0 if lk else 20.0) * (1 + math.hypot(s['a'][0] - s['b'][0], s['a'][1] - s['b'][1]))
    return f


def _blk(L, s, bus):
    bb = shape_bbox(s)
    d = {'kind': kind_of(s, bus), 'net': s.get('net'), 'layer': L, 'locked': bool(s.get('locked')),
         'at': [round((bb[0] + bb[2]) / 2, 3), round((bb[1] + bb[3]) / 2, 3)]}
    if s['k'] == 'poly':
        d['ref'] = s.get('ref', '').split('.')[0]
    else:
        d['item'] = item_of(s, L)
    return d


def competitors(res, net, pts, near=0.35):
    """nets of the stage result whose copper runs where the failed net's own path wants to go"""
    from .model import segdist
    by = {}
    for L, x, y in pts:
        by.setdefault(L, []).append((x, y))
    P = {L: np.array(v) for L, v in by.items()}
    A = np.array([(x, y) for L, x, y in pts]) if pts else np.zeros((0, 2))
    out = {}
    for n, segs in res.get('segs', {}).items():
        if n == net:
            continue
        for L, a, b in segs:
            Q = P.get(L)
            if Q is None:
                continue
            d = segdist(Q[:, 0], Q[:, 1], a[0], a[1], b[0], b[1])
            if (d < near).any():
                out[n] = out.get(n, 0) + 1
                break
    for n, vs in res.get('vias', {}).items():
        if n == net or n in out or not len(A):
            continue
        for v in vs:
            if (np.hypot(A[:, 0] - v[0], A[:, 1] - v[1]) < near + 0.1).any():
                out[n] = 1
                break
    return sorted(out)


def _cost(bl, fn_bus):
    c = 0.0
    for b in bl:
        c += {'bus': 400, 'part': 60, 'power_via': 6, 'via': 25, 'track': 30}.get(b['kind'], 30)
    return c


def analyze(cfg, st, prev, res, lg=log):
    """the map: one record per failed signal net, clustered into hotspots"""
    from .nets import is_track_rail
    # a supply routed as a track gives way: no signal is ripped for it
    failed = [n for n in res.get('failed', []) if not power_net(n) and not is_track_rail(n)]
    out = {'nets': [], 'hotspots': []}
    ppads = power_pads_left(cfg, st, prev, res) if st.get('fanout') else {}
    if not failed and not ppads:
        return out
    bus = set() if st.get('unlock_buses') else set(cfg.get('bus_nets', []))
    st_a = dict(st, fanout=None)
    base = Ctx(cfg, st_a, prev); prep(base)
    ctxs = {}

    def relaxed(mode):
        if mode not in ctxs:
            c = Ctx(cfg, st_a, prev, relax=mode); prep(c); soft_costs(c, cost_fn=cost_fn(bus))
            ctxs[mode] = c
        return ctxs[mode]
    outer = (cfg['layers'][0], cfg['layers'][-1])
    for n in failed:
        if n not in base.nets:
            continue
        T = base.terms(n)
        rec = {'net': n, 'blockers': [], 'competitors': [], 'path': [], 'layers': None,
               'anchors': [[t[0][1], t[0][2]] for t in T if t]}
        if len(T) < 2:
            rec.update(kind='fixed', detail='fewer than two pieces in the routing window'); out['nets'].append(rec); continue
        p = base.r.route_net(n, T, 0.0)
        if p is not None:
            pts, _ = path_points(base, p)
            rec.update(kind='congestion', path=[[x, y] for L, x, y in pts], competitors=competitors(res, n, pts),
                       detail='routes alone: lost to other nets of the stage')
            if rec['competitors']:
                rec['anchors'] = rec['path'][::max(1, len(pts) // 8)]
            out['nets'].append(rec); continue
        rx = relaxed('all')
        p = rx.r.route_net(n, rx.terms(n), 0.0)
        if p is None:
            ax = relaxed('any')
            p = ax.r.route_net(n, ax.terms(n), 0.0)
            if p is None:
                rec.update(kind='fixed', detail='no path even without loose and locked copper and any part: walled in by '
                           'protected copper (buses, wide or RF tracks), zones, fixed pins or its layer and via limits')
            else:
                bl = [_blk(L, s, bus) for L, s in blockers(ax, n, p, kinds=('poly',))]
                refs = sorted({b['ref'] for b in bl if b.get('ref')})
                pts, _ = path_points(ax, p)
                rec.update(kind='design', blockers=bl, path=[[x, y] for L, x, y in pts],
                           detail='only parts that may not move are in the way: %s. Move them by hand or add them to '
                                  '`movable`' % ', '.join(refs))
                rec['anchors'] = [b['at'] for b in bl] or rec['anchors']
            out['nets'].append(rec); continue
        bl = [_blk(L, s, bus) for L, s in blockers(rx, n, p, kinds=('trk', 'via', 'poly'))]
        pts, _ = path_points(rx, p)
        best = (_cost(bl, bus), bl, pts, None)
        # pads all on one outer layer: is the way without vias cheaper (vias block every layer)?
        pl = {tuple(q['layers']) for q in base.pads.get(n, [])}
        single = next(iter(pl)) if len(pl) == 1 else ()
        if len(single) == 1 and single[0] in outer and single[0] in rx.r.netlay[n] and not any(q['th'] for q in base.pads[n]):
            L1 = single[0]
            w, lay, v, wl = rx.r.netw[n], set(rx.r.netlay[n]), rx.r.netvia[n], rx.r.netwl.get(n)
            rx.r.set_net(n, w, [L1], False, wl)
            p1 = rx.r.route_net(n, [[t for t in tt if t[0] == L1] for tt in rx.terms(n)], 0.0)
            rx.r.set_net(n, w, sorted(lay, key=rx.r.layers.index), v, wl)
            if p1 is not None:
                bl1 = [_blk(L, s, bus) for L, s in blockers(rx, n, p1, kinds=('trk', 'via', 'poly'))]
                if _cost(bl1, bus) < best[0]:
                    pts1, _ = path_points(rx, p1)
                    best = (_cost(bl1, bus), bl1, pts1, [L1])
        _, bl, pts, lay1 = best
        kinds = {}
        for b in bl:
            kinds[b['kind']] = kinds.get(b['kind'], 0) + 1
        rec.update(kind='blocked', blockers=bl, path=[[x, y] for L, x, y in pts], layers=lay1,
                   detail='in the way: ' + ', '.join('%d %s' % (v, k) for k, v in sorted(kinds.items())))
        rec['anchors'] = [b['at'] for b in bl] or rec['anchors']
        out['nets'].append(rec)
    # power / ground pads that still don't reach their plane: the way from the pad to the nearest spots in the
    # plane, with obstacles relaxed, names what is in the way (the fanout then tries the pad again)
    fo = st.get('fanout') or {}
    budget = st.get('hotspot_power_pads', 24)
    for net, pads in ppads.items():
        rx = relaxed('all'); acc = rx.in_plane(net, fo.get('inset', 0.3))
        for p in pads:
            budget -= 1
            if budget < 0:
                break
            pn = '%s.%s' % (p['ref'], p['n'])
            rec = {'net': net, 'pad': pn, 'blockers': [], 'competitors': [], 'path': [], 'layers': None,
                   'anchors': [[p['x'], p['y']]]}
            spots = plane_spots(rx, net, p, acc, fo.get('new_via_reach', 8.0))
            if not spots:
                rec.update(kind='fixed', detail='%s: no free spot in the %s plane within %.1f mm even without loose and locked copper'
                           % (pn, _short(net), fo.get('new_via_reach', 8.0)))
                out['nets'].append(rec); continue
            t = [(L, p['x'], p['y']) for L in p['layers'] if L in rx.layers]
            rx.r.set_net(net, fo.get('route_width', 0.15), rx.layers, True)
            q = rx.r.route_net(net, [[(L, x, y) for (x, y) in spots for L in rx.layers], t], 0.0) if t else None
            if q is None:
                rec.update(kind='fixed', detail='%s: no way to its plane even without loose and locked copper' % pn)
                out['nets'].append(rec); continue
            bl = [_blk(L, s, bus) for L, s in blockers(rx, net, q, kinds=('trk', 'via', 'poly'))]
            bl = [b for b in bl if b['net'] != net]
            pts, _ = path_points(rx, q)
            kinds = {}
            for b in bl:
                kinds[b['kind']] = kinds.get(b['kind'], 0) + 1
            rec.update(kind='blocked' if bl else 'congestion', blockers=bl, path=[[x, y] for L, x, y in pts], power_pad=[p['ref'], p['n']],
                       detail='%s to its plane: ' % pn + (', '.join('%d %s' % (v, k) for k, v in sorted(kinds.items())) or 'nothing in the way'))
            rec['anchors'] = [b['at'] for b in bl] or rec['anchors']
            out['nets'].append(rec)
    if st.get('hotspot_escape_parts', True):
        for rec in out['nets']:
            if rec.get('power_pad') or rec['kind'] not in ('congestion', 'blocked'):
                continue
            try:
                eb = escape_blockers(base, cfg, rec['net'])
            except Exception as e:      # a diagnosis aid: never costs the round
                lg('  escape blockers of %s failed: %r' % (_short(rec['net']), e)); eb = []
            if eb:
                rec['escape_blockers'] = eb
                lg('  %s: ball %s has no free escape spot; on its spots: %s' % (
                    _short(rec['net']), '.'.join(eb[0]['ball']), ', '.join(b['ref'] for b in eb)))
    out['hotspots'] = cluster(out['nets'], base)
    for h in out['hotspots']:
        try:
            h['cut'] = cut_capacity(base, res, h, out['nets'], st.get('hotspot_cut_margin', 2.0))
        except Exception as e:      # a report aid: never costs the round
            lg('  hotspot cut failed: %r' % e); h['cut'] = None
        lg('  hotspot %d at (%.1f, %.1f), %.1f x %.1f mm, %d vias in it: %s; %s' % (
            h['id'], h['center'][0], h['center'][1], h['size'][0], h['size'][1], h['vias'],
            ', '.join('%s %s' % (r.get('pad') or _short(r['net']), r['kind']) for r in out['nets'] if r['net'] in h['nets']),
            ', '.join('%d %s' % (v, k) for k, v in sorted(h['blockers'].items())) or 'no blockers'))
        if h.get('cut'):
            c = h['cut']
            lg('    tightest cut %s-%s: %d tracks must cross (%d nets), room for %d (%s)%s' % (
                tuple(c['at'][0]), tuple(c['at'][1]), c['demand'], c['nets'], c['room'],
                ', '.join('%s %d' % (L, v) for L, v in c['per_layer'].items()),
                ': over capacity, routing again alone will not fit it' if c['demand'] > c['room'] else ''))
    return out


def power_pads_left(cfg, st, prev, res):
    """power / ground pads KiCad still reports unconnected (from the board the stage starts from) that the
    stage's fanout didn't connect: {net: [pad]}"""
    from .unblock import json_board
    b = json_board(cfg, prev, st)
    padby = {(p['ref'], p['n']): p for p in b['pads']}
    fo = st.get('fanout') or {}
    done = set()
    for n, vs in res.get('vias', {}).items():
        for v in vs:
            done.add((n, round(v[0], 2), round(v[1], 2)))
    ends = {}
    for n, sg in res.get('segs', {}).items():
        if power_net(n):
            ends[n] = np.array([q for L, a, b in sg for q in (a, b)] or [[1e9, 1e9]], float)
    for sx in res.get('stubs', []):
        if power_net(sx['net']):
            ends[sx['net']] = np.vstack([ends.get(sx['net'], np.zeros((0, 2))), [sx['a'], sx['b']]])
    out = {}
    for u in b.get('unconnected', []):
        if not u.get('net') or not (power_net(u['net']) or any(re.search(x, u['net']) for x in fo.get('nets', []))):
            continue
        for it in u['items']:
            if it['k'] != 'pad' or (it['ref'], it['n']) not in padby:
                continue
            p = padby[(it['ref'], it['n'])]
            if p['th'] or p in out.get(u['net'], []):
                continue
            # a via of the net the stage added right at / next to the pad: connected now
            if any(math.hypot(v[1] - p['x'], v[2] - p['y']) < 0.45 for v in done if v[0] == u['net']):
                continue
            E = ends.get(u['net'])
            if E is not None and len(E) and (np.hypot(E[:, 0] - p['x'], E[:, 1] - p['y']) < 0.3).any():
                continue        # a route of the stage ends on it
            out.setdefault(u['net'], []).append(p)
    return out


def _ball_escape(ctx, ref, n, net):
    """(escapes, candidate spots, has a free spot) for ball n of area-array part ref, or None when the
    ball needs no escape (outer rings, through hole) or the part has no escape rule"""
    from .stage import Component
    from .pins import Escapes
    p = next((q for q in ctx.pads.get(net, []) if q['ref'] == ref and q['n'] == n), None)
    if p is None or p['th']:
        return None
    pe = ctx.cfg.get('parts', {}).get(ref, {}).get('escape')
    rule = ctx.esc_rule(ref) or pe
    if not rule:
        return None
    comp = ctx.comps.setdefault(ref, Component(ctx.board, ref))
    if comp.ring(n) < rule.get('min_ring', 2):
        return None
    e = Escapes(ctx.m, comp, rule)
    C = e.candidates(n)
    return e, C, any(e.ok(n, net, x, y, False) for x, y in C)


def _ball_way_out(ctx, p, comp, net):
    """ball p has a way out of the array on its own layer with no via: A* (the board's copper as obstacles,
    no present cost) from the ball to a ring one pitch outside the array outline. Such a ball needs no
    escape spot, whatever its ring number (on a test board a ball had a free lane between unused balls, and a part
    was moved off its 'escape spots' for nothing)"""
    r = ctx.r; L = p['layers'][0]
    if L not in getattr(r, 'li', {}):
        return False
    keep = (r.netw.get(net), r.netlay.get(net), r.netvia.get(net), r.netwl.get(net))
    try:
        r.set_net(net, ctx.R.width(net), [L], False)
        x0, y0, x1, y1 = comp.bbox; d = comp.pitch or 1.0
        X0, Y0, X1, Y1 = x0 - d, y0 - d, x1 + d, y1 + d
        st = d / 2; pts = []
        nx = int((X1 - X0) / st) + 1; ny = int((Y1 - Y0) / st) + 1
        for k in range(nx + 1):
            pts += [(L, X0 + k * st, Y0), (L, X0 + k * st, Y1)]
        for k in range(ny + 1):
            pts += [(L, X0, Y0 + k * st), (L, X1, Y0 + k * st)]
        return r.astar(net, [(L, p['x'], p['y'])], pts, 0.0) is not None
    except Exception:
        return False
    finally:
        for dct, v in zip((r.netw, r.netlay, r.netvia, r.netwl), keep):
            if v is None:
                dct.pop(net, None)
            else:
                dct[net] = v


def escape_blockers(ctx, cfg, net):
    """a failed net's ball on an area-array part with no free escape spot: the movable parts whose pads sit
    on its spots (e.g. a pull-up on the other side, right under the ball field). Moving them gives the ball
    a via; the router can't see this, since the net may still route alone between the balls."""
    from .stage import movable
    from .detect import bgas
    big = {b['ref'] for b in bgas(ctx.board, cfg=ctx.cfg)}
    npads = {}
    for q in ctx.board['pads']:
        npads[q['ref']] = npads.get(q['ref'], 0) + 1
    out = []
    for p in ctx.pads.get(net, []):
        if p['ref'] not in big:
            continue
        got = _ball_escape(ctx, p['ref'], p['n'], net)
        if got is None or got[2]:
            continue
        e, C, _ = got
        if _ball_way_out(ctx, p, e.c, net):
            continue            # it leaves the array on its own layer: its spots are not what boxes it in
        cx, cy = e.c.centre()
        need = ctx.m.via_dia / 2 + ctx.R.min_clearance + 0.05
        hit = {}
        for L in ctx.layers:
            for s in ctx.m.shapes.get(L, []):
                r = s.get('ref', '').split('.')[0] if s['k'] == 'poly' else ''
                if not r or r == p['ref'] or r in hit or not movable(cfg, r, npads.get(r, 99)):
                    continue
                for x, y in C:
                    if polydist(x, y, s['pts']) < need:
                        P = np.array(s['pts']); px, py = P.mean(0)
                        ux, uy = px - cx, py - cy; nn = math.hypot(ux, uy) or 1.0
                        hit[r] = {'kind': 'escape_part', 'ref': r, 'at': [round(float(px), 3), round(float(py), 3)],
                                  'ball': [p['ref'], p['n']], 'away': [float(ux / nn), float(uy / nn)]}
                        break
        out += list(hit.values())
    return out


def plane_spots(ctx, net, p, acc, reach, want=8):
    """legal via spots inside the net's plane near pad p (rings of growing radius)"""
    G = ctx.m.G; out = []; r = 0.4
    while r <= reach and len(out) < want:
        k = max(8, int(2 * math.pi * r / 0.3))
        for i in range(k):
            a = 2 * math.pi * i / k
            x = round((p['x'] + r * math.cos(a)) / G) * G; y = round((p['y'] + r * math.sin(a)) / G) * G
            if acc(x, y) and ctx.m.via_ok(x, y, net) and (x, y) not in out:
                out.append((x, y))
        r += 0.3
    return out


def _seg_x(a, b, c, d):
    """segments a-b and c-d meet (touching counts)"""
    def o(p, q, r):
        v = (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
        return 0 if abs(v) < 1e-12 else (1 if v > 0 else -1)

    def on(p, q, r):
        return min(p[0], q[0]) - 1e-9 <= r[0] <= max(p[0], q[0]) + 1e-9 and min(p[1], q[1]) - 1e-9 <= r[1] <= max(p[1], q[1]) + 1e-9
    o1, o2, o3, o4 = o(a, b, c), o(a, b, d), o(c, d, a), o(c, d, b)
    if o1 != o2 and o3 != o4:
        return True
    return (o1 == 0 and on(a, b, c)) or (o2 == 0 and on(a, b, d)) or (o3 == 0 and on(c, d, a)) or (o4 == 0 and on(c, d, b))


def cut_capacity(ctx, res, h, recs, margin=2.0):
    """F6: how many tracks must cross the hotspot, and how many fit. Cuts across the hotspot's long side (at a
    quarter, half, three quarters), each `margin` mm longer than the hotspot on both ends. Room: on every stage
    layer, the free stretches of the cut against the copper the stage does not own (previous stages, parts),
    each holding floor(length / pitch) + 1 tracks of the hotspot's net (width + clearance). Demand: crossings
    of the stage result's tracks, plus one per failed net of the hotspot whose path crosses. The tightest cut
    is returned. A heuristic, not a proof: tracks can pass beyond the cut's ends."""
    x0, y0, x1, y1 = h['bbox']; m = ctx.m
    net = next((n for n in h['nets'] if n in ctx.r.netw), None)
    if net is None:
        return None
    w = ctx.r.netw[net]; wl = ctx.r.netwl.get(net) or {}; cl = ctx.R.clearance(net)
    along_y = (y1 - y0) >= (x1 - x0)
    best = None
    for f in (0.25, 0.5, 0.75):
        if along_y:
            c = y0 + f * (y1 - y0); a, b = (x0 - margin, c), (x1 + margin, c)
        else:
            c = x0 + f * (x1 - x0); a, b = (c, y0 - margin), (c, y1 + margin)
        ln = math.hypot(b[0] - a[0], b[1] - a[1]); k = max(2, int(ln / m.FG) + 1)
        xs = np.linspace(a[0], b[0], k); ys = np.linspace(a[1], b[1], k); step = ln / (k - 1)
        J = np.rint((ys - m.Y0) / m.FG).astype(np.int64); I = np.rint((xs - m.X0) / m.FG).astype(np.int64)
        room = {}
        for L in ctx.layers:
            wL = wl.get(L, w); pitch = wL + cl
            ok = m.free_pts(L, net, wL, J, I)
            e = np.diff(np.concatenate(([0], ok.astype(np.int8), [0])))
            st, en = np.flatnonzero(e == 1), np.flatnonzero(e == -1)
            room[L] = int(sum(int(((q - p - 1) * step + 1e-6) // pitch) + 1 for p, q in zip(st, en)))
        cross = 0; nets = set()
        for n, segs in res.get('segs', {}).items():
            for sg in segs:
                if _seg_x(a, b, sg[1], sg[2]):
                    cross += 1; nets.add(n)
        for r in recs:
            if r['net'] in h['nets'] and not r.get('power_pad'):
                P = r.get('path') or []
                if any(_seg_x(a, b, P[i], P[i + 1]) for i in range(len(P) - 1)):
                    cross += 1; nets.add(r['net'])
        cap = sum(room.values())
        cut = {'at': [[round(a[0], 2), round(a[1], 2)], [round(b[0], 2), round(b[1], 2)]], 'demand': cross,
               'nets': len(nets), 'room': cap, 'per_layer': room}
        if best is None or cut['demand'] - cut['room'] > best['demand'] - best['room']:
            best = cut
    return best


def cluster(recs, ctx, link=2.0):
    """failed nets whose anchors (blockers, or their pads) lie within `link` mm of each other share a hotspot"""
    n = len(recs); par = list(range(n))

    def f(i):
        while par[i] != i:
            par[i] = par[par[i]]; i = par[i]
        return i
    A = [np.array(r['anchors'] or [[0, 0]], dtype=float) for r in recs]
    for i in range(n):
        for j in range(i + 1, n):
            d = np.hypot(A[i][:, None, 0] - A[j][None, :, 0], A[i][:, None, 1] - A[j][None, :, 1]).min()
            if d < link:
                par[f(i)] = f(j)
    groups = {}
    for i in range(n):
        groups.setdefault(f(i), []).append(i)
    vias = np.array([(s['x'], s['y']) for s in ctx.m.shapes[ctx.layers[0]] if s['k'] == 'circ' and s.get('ref') == 'via'] or [[1e9, 1e9]])
    out = []
    for k, idx in enumerate(sorted(groups.values(), key=lambda g: -len(g))):
        P = np.vstack([A[i] for i in idx])
        x0, y0 = P.min(0) - 0.5; x1, y1 = P.max(0) + 0.5
        bk = {}; refs = set()
        for i in idx:
            for b in recs[i]['blockers']:
                bk[b['kind']] = bk.get(b['kind'], 0) + 1
                if b.get('ref'):
                    refs.add(b['ref'])
        inb = int(((vias[:, 0] > x0) & (vias[:, 0] < x1) & (vias[:, 1] > y0) & (vias[:, 1] < y1)).sum())
        out.append({'id': k + 1, 'nets': [recs[i]['net'] for i in idx], 'center': [round((x0 + x1) / 2, 2), round((y0 + y1) / 2, 2)],
                    'bbox': [round(float(v), 2) for v in (x0, y0, x1, y1)], 'size': [round(float(x1 - x0), 1), round(float(y1 - y0), 1)],
                    'vias': inb, 'blockers': bk, 'parts': sorted(refs)})
        for i in idx:
            recs[i]['hotspot'] = k + 1
    return out


def _pads_at(board, pt, net):
    """[ref, n] of the pads of net whose copper contains pt"""
    out = []
    for L, shp in board['shapes'].items():
        for s in shp:
            if s['k'] == 'poly' and s.get('net') == net and s.get('ref') and polydist(pt[0], pt[1], s['pts']) == 0:
                k = s['ref'].split('.', 1)
                if k not in out:
                    out.append(k)
    return out


def _via_pads(board, via, net):
    """pads a via serves (via in pad, or a stub track from the via into the pad) and those stubs"""
    x, y = via
    pads = []; stubs = []
    polys = [(L, s) for L, shp in board['shapes'].items() for s in shp if s['k'] == 'poly' and s.get('net') == net and s.get('ref')]
    for L, s in polys:
        if polydist(x, y, s['pts']) == 0:
            pads.append(s['ref'])
    for L, shp in board['shapes'].items():
        for s in shp:
            if s['k'] != 'seg' or s.get('ref') != 'trk' or s['net'] != net:
                continue
            for e, o in ((s['a'], s['b']), (s['b'], s['a'])):
                if math.hypot(e[0] - x, e[1] - y) < 1e-3:
                    hit = [q['ref'] for PL, q in polys if PL == L and polydist(o[0], o[1], q['pts']) == 0]
                    if hit:
                        pads += hit; stubs.append(item_of(s, L))
    return sorted(set(pads)), stubs


def plan(cfg, st, prev, res, mp, lg=log):
    """the actions for the map: (new stage dict, involved nets, fixed records, action lines) or None"""
    st2 = dict(st)
    rips = []; moves = []; involved = set(); extra = []; keep = []; nl = dict(st.get('net_layers', {})); acts = []
    fixed = [r for r in mp['nets'] if r['kind'] in ('fixed', 'design')]
    board = None
    bus = set() if st.get('unlock_buses') else set(cfg.get('bus_nets', []))
    vr = None
    for r in mp['nets']:
        n = r['net']
        if r['kind'] in ('fixed', 'design'):
            continue
        if r.get('power_pad'):
            if r['power_pad'] not in extra:
                extra.append(list(r['power_pad']))
            if r['kind'] == 'congestion':
                acts.append('%s: try again (nothing in its way when routed alone)' % r['pad'])
        else:
            involved.add(n)
        if r['kind'] == 'congestion' and not r.get('power_pad'):
            involved |= set(r['competitors'])
            if r['competitors']:
                acts.append('%s: route again together with %s' % (_short(n), ', '.join(_short(c) for c in r['competitors'][:6])))
            continue
        if r['layers']:
            nl['^' + re.escape(n) + '$'] = r['layers']
            acts.append('%s: stays on %s (no vias)' % (_short(n), r['layers'][0]))
        pv = False
        for b in r['blockers']:
            if b['kind'] in ('track', 'via'):
                if b['item'] not in rips:
                    rips.append(b['item']); involved.add(b['net'])
                    if b['kind'] == 'track' and power_net(b['net']):
                        # a power stub (pad to its via): the pads it served go back to the fanout
                        if board is None:
                            from .unblock import json_board
                            board = json_board(cfg, prev, st)
                        for e in (b['item'].get('a'), b['item'].get('b')):
                            if e:
                                for p in _pads_at(board, e, b['net']):
                                    if p not in extra:
                                        extra.append(p)
                        pv = True
            elif b['kind'] == 'power_via':
                if b['item'] in rips:
                    continue
                if board is None:
                    from .unblock import json_board
                    board = json_board(cfg, prev, st)
                pads, stubs = _via_pads(board, (b['item']['x'], b['item']['y']), b['net'])
                rips.append(b['item']); rips += [s for s in stubs if s not in rips]
                extra += [p.split('.', 1) for p in pads if p.split('.', 1) not in extra]
                pv = True
        if pv:
            if vr is None:
                vr = 0.35 / 2 + 0.1 + 0.06
                if 'via' in cfg:
                    vr = cfg['via'][0] / 2 + 0.1 + 0.06
            keep.append({'pts': r['path'][::2], 'r': vr, 'nets': [n]})
        nb = {}
        for b in r['blockers']:
            nb[b['kind']] = nb.get(b['kind'], 0) + 1
        if nb.get('track') or nb.get('via') or nb.get('power_via'):
            acts.append('%s: rip %s in its way%s' % (r.get('pad') or _short(n), ', '.join('%d %s' % (v, k) for k, v in sorted(nb.items()) if k != 'part'),
                                                     ' and keep new vias out of its corridor' if pv else ''))
    # parts: moved away from the corridors that run through them
    stm = dict(st, auto_rip=list(st.get('auto_rip', [])) + ([{'items': rips, 'why': ['hotspot']}] if rips else []))
    tried = set()
    for r in mp['nets']:
        if r['kind'] != 'blocked':
            continue
        for b in r['blockers']:
            ref = b.get('ref')
            if b['kind'] != 'part' or not ref or ref in tried or len(tried) >= st.get('hotspot_moves', 4):
                continue
            tried.add(ref)
            P = np.array(r['path']) if r['path'] else np.array([b['at']])
            d = np.hypot(P[:, 0] - b['at'][0], P[:, 1] - b['at'][1])
            near = P[d < 1.5] if (d < 1.5).any() else P[[int(d.argmin())]]
            ux, uy = b['at'][0] - near[:, 0].mean(), b['at'][1] - near[:, 1].mean()
            nn = math.hypot(ux, uy) or 1.0
            mv, its, still = try_move(cfg, dict(stm, auto_moves=list(st.get('auto_moves', [])) + moves), prev, ref, [r['net']],
                                      max_r=st.get('hotspot_move_max', cfg.get('move_max', 1.5) * 1.7), prefer=(ux / nn, uy / nn), tries=st.get('hotspot_move_tries', 6))
            if mv:
                moves.append(mv); rips += [i for i in its if i not in rips]
                for i in its:
                    if not power_net(i['net']):
                        involved.add(i['net'])
                acts.append('%s: move %s by (%.2f, %.2f) mm%s' % (_short(r['net']), ref, mv['dx'], mv['dy'], ', turned %d deg' % mv['rot'] if mv.get('rot') else ''))
            else:
                acts.append('%s: %s has no spot to move to' % (_short(r['net']), ref))
    # the failed net's own small parts (a pull-up, a series resistor): turned or nudged, so the pad that faces
    # the net's way gets free (on a test board a flash chip select opened by turning its pull-up 180 degrees)
    from .stage import movable
    own_tried = 0
    if board is None:
        from .unblock import json_board
        board = json_board(cfg, prev, st)
    npads = {}
    for p in board['pads']:
        npads[p['ref']] = npads.get(p['ref'], 0) + 1
    for r in mp['nets']:
        if r['kind'] != 'blocked' or own_tried >= st.get('hotspot_own_parts', 3):
            continue
        for ref in sorted({p['ref'] for p in board['pads'] if p['net'] == r['net']}):
            if ref in tried or npads.get(ref, 99) > cfg.get('rotate_max_pads', 4) or not movable(cfg, ref, npads.get(ref, 99)):
                continue
            tried.add(ref); own_tried += 1
            mv, its, still = try_move(cfg, dict(stm, auto_moves=list(st.get('auto_moves', [])) + moves), prev, ref, [r['net']],
                                      max_r=st.get('hotspot_move_max', cfg.get('move_max', 1.5) * 1.7), tries=st.get('hotspot_move_tries', 6))
            if mv:
                moves.append(mv); rips += [i for i in its if i not in rips]
                for i in its:
                    if not power_net(i['net']):
                        involved.add(i['net'])
                acts.append('%s: its own part %s moved by (%.2f, %.2f) mm%s' % (_short(r['net']), ref, mv['dx'], mv['dy'],
                                                                               ', turned %d deg' % mv['rot'] if mv.get('rot') else ''))
            if own_tried >= st.get('hotspot_own_parts', 3):
                break
    # parts on the escape spots of a failed net's ball: moved (out of the ball field) until the ball has a spot
    for r in mp['nets']:
        for b in r.get('escape_blockers', []):
            ref = b['ref']
            if ref in tried or len(tried) >= st.get('hotspot_moves', 4):
                continue
            tried.add(ref)
            ball, net = b['ball'], r['net']

            def judge(c2, ball=ball, net=net):
                g = _ball_escape(c2, ball[0], ball[1], net)
                return g is not None and g[2]
            def clear(rel, ball=ball, net=net):
                g = _ball_escape(rel, ball[0], ball[1], net)       # the spots that are fine without the part
                if g is None:
                    return None
                e, C, _ = g
                return [(x, y) for x, y in C if e.ok(ball[1], net, x, y, False)], rel.m.via_dia / 2 + rel.R.min_clearance + 0.02
            mv, its, _ = try_move(cfg, dict(stm, auto_moves=list(st.get('auto_moves', [])) + moves), prev, ref, [net],
                                  max_r=st.get('hotspot_move_max', cfg.get('move_max', 1.5) * 1.7), prefer=tuple(b['away']),
                                  tries=6, judge=judge, keep_clear=clear)
            if mv:
                moves.append(mv); rips += [i for i in its if i not in rips]; involved.add(net)
                for i in its:
                    if not power_net(i['net']):
                        involved.add(i['net'])
                acts.append('%s: move %s by (%.2f, %.2f) mm%s, off the escape spots of %s' % (
                    _short(net), ref, mv['dx'], mv['dy'], ', turned %d deg' % mv['rot'] if mv.get('rot') else '', '.'.join(ball)))
            else:
                acts.append('%s: %s (on the escape spots of %s) has no spot to move to' % (_short(net), ref, '.'.join(ball)))
    # re-negotiate each hotspot window: every signal net of this stage whose copper runs through it is routed
    # again together with the failed nets there, instead of only the nets one blocker names
    ren = renegotiate(cfg, st, res, mp, involved)
    if ren:
        involved |= ren
        acts.append('re-negotiate the hotspot windows: %d more nets of this stage routed again with them (%s)' % (
            len(ren), ', '.join(_short(n) for n in sorted(ren)[:8]) + (' ...' if len(ren) > 8 else '')))
    involved = {n for n in involved if n and not power_net(n)}
    if not (ren or rips or moves or keep or extra or nl != st.get('net_layers', {}) or any(r['kind'] == 'congestion' and r['competitors'] for r in mp['nets'])):
        return None
    if rips:
        st2['auto_rip'] = list(st.get('auto_rip', [])) + [{'items': rips, 'why': ['hotspot'] + sorted(involved)}]
    if moves:
        st2['auto_moves'] = list(st.get('auto_moves', [])) + moves
    if keep:
        st2['via_keepout'] = list(st.get('via_keepout', [])) + keep
    if nl:
        st2['net_layers'] = nl
    if extra and st.get('fanout'):
        fo = dict(st['fanout']); fo['extra_pads'] = [list(e) for e in fo.get('extra_pads', [])] + [list(e) for e in extra]
        st2['fanout'] = fo
    elif extra:
        acts.append('note: %d power pads lose their via and this stage has no fanout; the finish rounds reconnect them' % len(extra))
    sel = dict(st['nets'])
    sel['match'] = list(sel.get('match', [])) + ['^' + re.escape(n) + '$' for n in sorted(involved)]
    # nets of other stages: only the items ripped here go, the rest of their copper stays and is joined
    foreign = sorted(set(involved) - set(res.get('nets', [])))
    if foreign:
        sel['rejoin'] = sorted(set(sel.get('rejoin', [])) | set(foreign))
    st2['nets'] = sel
    for a in acts:
        lg('  hotspot action: ' + a)
    return st2, sorted(involved), fixed, acts


def _crosses(a, b, box):
    """segment a-b touches the box (x0, y0, x1, y1) (Liang-Barsky clip)"""
    x0, y0, x1, y1 = box; t0, t1 = 0.0, 1.0
    dx, dy = b[0] - a[0], b[1] - a[1]
    for p, q in ((-dx, a[0] - x0), (dx, x1 - a[0]), (-dy, a[1] - y0), (dy, y1 - a[1])):
        if abs(p) < 1e-12:
            if q < 0:
                return False
            continue
        t = q / p
        if p < 0:
            t0 = max(t0, t)
        else:
            t1 = min(t1, t)
        if t0 > t1:
            return False
    return True


def renegotiate(cfg, st, res, mp, involved):
    """the signal nets of this stage's result with copper in a hotspot window (its box + `hotspot_margin`)
    that holds a failed signal net still worth trying; protected nets, power nets and nets already involved
    stay out. At most `hotspot_renegotiate_max` nets (nearest windows first); 0 / false turns it off."""
    cap = st.get('hotspot_renegotiate_max', 40)
    if not st.get('hotspot_renegotiate', True) or not cap:
        return set()
    live = {r['net'] for r in mp['nets'] if r['kind'] not in ('fixed', 'design') and not r.get('power_pad')}
    prot = [re.compile(x) for x in cfg.get('protect', [])]
    mg = st.get('hotspot_margin', 0.5)
    swap = {n for a in res.get('assign', {}).values() for n in a.get('map', {})}   # would reroute the whole stage
    out = set()
    for h in sorted(mp.get('hotspots', []), key=lambda h: h['size'][0] * h['size'][1]):
        if not live & set(h['nets']):
            continue
        x0, y0, x1, y1 = h['bbox']; box = (x0 - mg, y0 - mg, x1 + mg, y1 + mg)
        for n in list(dict.fromkeys(list(res.get('segs', {})) + list(res.get('vias', {})))):
            segs = res.get('segs', {}).get(n, [])
            if n in involved or n in out or n in swap or power_net(n) or any(p.search(n) for p in prot):
                continue
            hit = any(_crosses(sg[1], sg[2], box) for sg in segs) or \
                any(box[0] <= v[0] <= box[2] and box[1] <= v[1] <= box[3] for v in res.get('vias', {}).get(n, []))
            if hit:
                out.add(n)
                for pr in res.get('pairs', []):         # a pair is routed again as a pair
                    if n in pr:
                        out |= set(pr) - set(involved)
            if len(out) >= cap:
                return out
    return out


def merge(res, inv, b2):
    """the frozen part of res (everything but the involved nets) plus the local reroute b2"""
    out = dict(b2)
    for k in ('segs', 'vias'):
        d = {n: list(v) for n, v in res.get(k, {}).items() if n not in inv}
        for n, v in b2.get(k, {}).items():
            d.setdefault(n, []).extend(v)
        out[k] = d
    out['w'] = dict({n: v for n, v in res.get('w', {}).items() if n not in inv}, **b2.get('w', {}))
    out['wl'] = dict({n: v for n, v in res.get('wl', {}).items() if n not in inv}, **b2.get('wl', {}))
    L = {n: v for n, v in res.get('lengths', {}).items() if n not in inv}
    for n, v in b2.get('lengths', {}).items():
        L[n] = L.get(n, 0) + v
    out['lengths'] = L
    out['stubs'] = [s for s in res.get('stubs', []) if s['net'] not in inv] + list(b2.get('stubs', []))
    nets = [n for n in res['nets'] if n not in inv]
    out['nets'] = nets + [n for n in b2['nets'] if n not in nets]
    out['failed'] = list(b2['failed']) + [n for n in res['failed'] if n not in inv and n not in b2['failed']]
    out['length'] = sum(L.values()); out['nvias'] = sum(len(v) for v in out['vias'].values())
    out['assign'] = res.get('assign', {}); out['init'] = res['init']; out['seed'] = res['seed']
    out['stage'] = res['stage']
    out['rejoined'] = sorted(set(res.get('rejoined', [])) | set(b2.get('rejoined', [])))
    pairs = [list(p) for p in res.get('pairs', []) if not set(p) & inv]
    out['pairs'] = pairs + [list(p) for p in b2.get('pairs', []) if list(p) not in pairs]
    cr = [list(p) for p in res.get('pairs_crossover', []) if not set(p) & inv]
    out['pairs_crossover'] = cr + [list(p) for p in b2.get('pairs_crossover', []) if list(p) not in cr]
    out['pairs_failed'] = [f for f in res.get('pairs_failed', []) if not set(f['pair']) & inv] + list(b2.get('pairs_failed', []))
    return out


def frozen(res, inv):
    f = dict(res)
    for k in ('segs', 'vias', 'w', 'wl', 'lengths'):
        f[k] = {n: v for n, v in res.get(k, {}).items() if n not in inv}
    f['stubs'] = [s for s in res.get('stubs', []) if s['net'] not in inv]
    f['nets'] = [n for n in res['nets'] if n not in inv and n not in res['failed']]
    f['failed'] = []; f['moves'] = []; f['auto_rip'] = []
    f['stage'] = res['stage'] + '~frozen'
    return f


def hotspot_round(cfg, st, prev, res, jobs, run_scenarios, k=0, lg=log):
    """map -> act -> reroute the involved nets. Returns (result or None, stage dict, map)"""
    import time
    t0 = time.time()
    if st.get('fanout') and 'power_left' not in res:
        res['power_left'] = sum(len(v) for v in power_pads_left(cfg, st, prev, res).values())
    lg('stage %s: hotspot round %d: %d nets failed, %d power pads off their plane' % (st['name'], k + 1, len(res['failed']), res.get('power_left', 0)))
    mp = analyze(cfg, st, prev, res, lg)
    if not mp['nets']:
        return None, st, mp
    pl = plan(cfg, st, prev, res, mp, lg)
    for r in mp['nets']:
        if r['kind'] in ('fixed', 'design'):
            lg('  hotspot: %s %s: %s' % (r.get('pad') or _short(r['net']), r['kind'], r['detail']))
    if pl is None:
        lg('  hotspot: nothing to act on (%.0fs)' % (time.time() - t0))
        return None, st, mp
    st2, inv, fixed, acts = pl
    mp['actions'] = acts
    groups_nets = {n for a in res.get('assign', {}).values() for n in a['map']}
    scen = [(res['init'], s) for s in sorted({res['seed'], res['seed'] + 10, res['seed'] + 20})]
    if res.get('conflicts') or (st.get('groups') and set(inv) & groups_nets):
        # swap groups or overlaps involved: the whole stage again with the actions
        lg('  hotspot: route the whole stage again (%d nets involved)' % len(inv))
        b2 = run_scenarios(cfg, st2, prev, jobs, scen)
    else:
        lg('  hotspot: route %d involved nets again, the rest of the result stays: %s' % (
            len(inv), ', '.join(_short(n) for n in inv[:15]) + (' ...' if len(inv) > 15 else '')))
        fz = frozen(res, set(inv))
        sel = dict(st2['nets']); sel['only'] = list(inv)
        stl = dict(st2, nets=sel, groups=[], auto_moves=st2.get('auto_moves', []))
        if stl.get('fanout'):
            stl['fanout'] = dict(stl['fanout'], only_extra=True)
        b2 = run_scenarios(cfg, stl, list(prev) + [fz], jobs, scen)
        b2 = merge(res, set(inv), b2)
    b2['fixed'] = [{'net': r['net'], 'kind': r['kind'], 'detail': r['detail'], 'pad': r.get('pad')} for r in fixed]
    if st.get('fanout'):
        b2['power_left'] = sum(len(v) for v in power_pads_left(cfg, st2, prev, b2).values())
    lg('  hotspot round %d: failed %d -> %d, power pads off their plane %d -> %d (%.0fs)' % (
        k + 1, len(res['failed']), len(b2['failed']), res.get('power_left', 0), b2.get('power_left', 0), time.time() - t0))
    return b2, st2, mp


def save_map(cfg, name, maps):
    p = os.path.join(cfg['out'], 'hotspots_%s.json' % name)
    json.dump(maps, open(p, 'w'), indent=1, default=str)
    return p

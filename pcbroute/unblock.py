# unblock.py : before a stage routes, every net is tried alone. A net that cannot get through even
# then is walled in by copper or parts that are not part of the problem. This finds them and
#   1. rips loose tracks and vias of other nets in the way (their nets are routed again in the same stage:
#      signal nets join it, power pads go back to its fan-out; see rejoin()),
#   2. moves small 2-pin parts (resistors, capacitors, ...) whose pads are in the way, a little, to a
#      spot where their pads and courtyard fit; their copper is ripped and reconnected the same way.
#   2b. names one blocker by test: the copper of one other net near an end of the blocked net (named_blocker).
# Locked copper and copper of earlier stages is never touched.
import math, re
import numpy as np
from .stage import Ctx, item_of, attached, log
from .pins import polydist
from .rules import item_clearance


def path_points(ctx, cells):
    r = ctx.r; out = []
    for L, j, i in cells:
        x, y = ctx.m.cxy(j + r.cj0, i + r.ci0)
        out.append((r.layers[L], x, y))
    vias = {(x, y) for (L, x, y), (L2, x2, y2) in zip(out, out[1:]) if L != L2}
    return out, vias


def shape_dist(s, X, Y):
    from .model import segdist
    if s['k'] == 'circ':
        return np.hypot(X - s['x'], Y - s['y']) - s['r']
    if s['k'] == 'seg':
        return segdist(X, Y, s['a'][0], s['a'][1], s['b'][0], s['b'][1]) - s['r']
    pts = s['pts']
    return np.array([polydist(x, y, pts) for x, y in zip(X, Y)])


def blockers(ctx, net, cells, kinds=('trk', 'via', 'poly')):
    """relaxed shapes the found path runs through (with clearance)"""
    pts, vias = path_points(ctx, cells)
    w = ctx.r.netw.get(net, 0.1); R = ctx.R; m = ctx.m
    by = {}
    for L, x, y in pts:
        by.setdefault(L, []).append((x, y))
    VX = np.array([v[0] for v in vias]); VY = np.array([v[1] for v in vias])
    out = []
    for L, s in ctx.relaxed:
        kind = 'poly' if s['k'] == 'poly' else s.get('ref')
        if kind not in kinds:
            continue
        need = max(R.clearance(net), item_clearance(R, s)) + 1e-3
        hit = False
        P = by.get(L)
        if P:
            X = np.array([p[0] for p in P]); Y = np.array([p[1] for p in P])
            bb = shape_bbox(s)
            sel = (X > bb[0] - 1) & (X < bb[2] + 1) & (Y > bb[1] - 1) & (Y < bb[3] + 1)
            if sel.any() and (shape_dist(s, X[sel], Y[sel]) < w / 2 + need).any():
                hit = True
        if not hit and len(VX) and (s['k'] != 'poly' or True):
            bb = shape_bbox(s)
            sel = (VX > bb[0] - 1) & (VX < bb[2] + 1) & (VY > bb[1] - 1) & (VY < bb[3] + 1)
            if sel.any() and (shape_dist(s, VX[sel], VY[sel]) < m.via_dia / 2 + need).any():
                hit = True
        if hit:
            out.append((L, s))
    return out


def wire_of(board, items, tol=0.01, escape=1.0, max_len=40.0):
    """the ripped items of signal nets grown along their own loose copper to the ends of the wire they are part of:
    a pad of the net, a branch point (three or more tracks meet), locked copper, or a via within escape mm of a pad
    of the net (the pad's escape stays). A rip of only the bits in a blocked net's way leaves the ripped net's cut
    ends at that spot, so its rejoin needs the very gap the blocked net needs; the whole wire is free to go
    another way. At most max_len mm of track is added per net"""
    from .pins import power_net
    key = lambda P: (round(P[0] / tol), round(P[1] / tol))
    out = list(items)
    seen = {(i['k'], i.get('layer'), tuple(i['a']), tuple(i['b'])) if i['k'] == 'seg' else ('via', round(i['x'], 4), round(i['y'], 4))
            for i in items}
    for n in sorted({i['net'] for i in items if i.get('net') and not power_net(i['net'])}):
        segs = {}; locked_pts = set(); pads = []; vias = {}
        for L, shp in board['shapes'].items():
            for sh in shp:
                if sh.get('net') != n:
                    continue
                if sh['k'] == 'seg' and sh.get('ref') == 'trk':
                    if sh.get('locked') or sh.get('id'):
                        locked_pts |= {(L, key(sh['a'])), (L, key(sh['b']))}
                    else:
                        segs.setdefault((L, key(sh['a'])), []).append(sh); segs.setdefault((L, key(sh['b'])), []).append(sh)
                elif sh['k'] == 'circ' and sh.get('ref') == 'via':
                    vias[key((sh['x'], sh['y']))] = sh
                elif sh['k'] == 'poly' and '.' in str(sh.get('ref', '')):
                    pads.append((L, sh['pts']))
        near_pad = lambda x, y, r=0.0, L=None: any((L is None or L == pl) and polydist(x, y, pts) <= r + tol for pl, pts in pads)
        todo = []
        for i in items:
            if i.get('net') != n:
                continue
            if i['k'] == 'seg':
                todo += [(i['layer'], tuple(i['a'])), (i['layer'], tuple(i['b']))]
            else:
                todo += [(L, (i['x'], i['y'])) for L in board['shapes']]
        added = 0.0
        while todo and added < max_len:
            L, P = todo.pop()
            k = key(P)
            if near_pad(P[0], P[1], 0.0, L) or (L, k) in locked_pts:
                continue
            v = vias.get(k)
            if v is not None and (v.get('locked') or v.get('id') or near_pad(v['x'], v['y'], escape)):
                continue
            here = segs.get((L, k), [])
            if len(here) >= 3:
                continue                # a branch point: the branches stay
            if v is not None:
                vk = ('via', round(v['x'], 4), round(v['y'], 4))
                if vk not in seen:
                    if sum(len(segs.get((L2, k), [])) for L2 in board['shapes']) >= 3:
                        continue        # tracks of several layers meet at the via: a branch point
                    seen.add(vk); out.append(item_of(v, L))
                    todo += [(L2, P) for L2 in board['shapes'] if L2 != L]
            for sh in here:
                sk = ('seg', L, tuple(sh['a']), tuple(sh['b']))
                if sk in seen:
                    continue
                seen.add(sk); out.append(item_of(sh, L)); added += math.dist(sh['a'], sh['b'])
                far = sh['b'] if key(sh['a']) == k else sh['a']
                todo.append((L, tuple(far)))
    return out


def shape_bbox(s):
    if s['k'] == 'circ':
        return (s['x'] - s['r'], s['y'] - s['r'], s['x'] + s['r'], s['y'] + s['r'])
    if s['k'] == 'seg':
        return (min(s['a'][0], s['b'][0]) - s['r'], min(s['a'][1], s['b'][1]) - s['r'],
                max(s['a'][0], s['b'][0]) + s['r'], max(s['a'][1], s['b'][1]) + s['r'])
    xs = [p[0] for p in s['pts']]; ys = [p[1] for p in s['pts']]
    return (min(xs), min(ys), max(xs), max(ys))


def soft_costs(ctx, cost_via=15.0, cost_power_via=6.0, cost_track=25.0, cost_part=60.0, cost_fn=None):
    """relaxed copper becomes expensive instead of a wall: the search crosses as little of it as it can,
    and prefers stitching vias of power nets (a new via to the plane is easy) over signal tracks.
    cost_fn(layer, shape) -> cost (None: the defaults above) prices each relaxed shape itself."""
    r = ctx.r; R = ctx.R; w = 0.1
    from .pins import power_net
    seen = set()
    for L, s in ctx.relaxed:
        if s['k'] == 'circ':
            key = ('v', round(s['x'], 3), round(s['y'], 3))
            if key in seen:
                continue
            seen.add(key)
            c = cost_power_via if power_net(s['net']) else cost_via
            lays = None
        elif s['k'] == 'poly':
            c = cost_part
            lays = [L] if L in r.li else []
            if not lays:
                continue
        else:
            c = cost_track * (1 + math.hypot(s['a'][0] - s['b'][0], s['a'][1] - s['b'][1]))
            lays = [L] if L in r.li else []
            if not lays:
                continue
        if cost_fn is not None:
            c = cost_fn(L, s)
        x0, y0, x1, y1 = shape_bbox(s); g = 0.5
        j0, i0 = ctx.m.cij(x0 - g, y0 - g); j1, i1 = ctx.m.cij(x1 + g, y1 + g)
        j0 = max(0, j0 - r.cj0); i0 = max(0, i0 - r.ci0); j1 = min(r.NY, j1 - r.cj0 + 1); i1 = min(r.NX, i1 - r.ci0 + 1)
        if j1 <= j0 or i1 <= i0:
            continue
        X = r.Xg[j0:j1, i0:i1]; Y = r.Yg[j0:j1, i0:i1]
        need = w / 2 + max(item_clearance(R, s), 0.1)
        d = shape_dist(s, X.ravel(), Y.ravel()).reshape(X.shape) < need
        for k, LL in enumerate(r.layers):
            if lays is None or LL in lays:
                r.B[k, j0:j1, i0:i1] += c * d
    r.Hc = r.H + r.B


def prep(ctx):
    for g in ctx.groups:
        g.init('keep', ctx.targets())
    if ctx.blocks:
        ctx.blocks.sync()


def alone_failures(ctx, nets=None):
    """the nets that do not route alone. A net this context does not route (e.g. a power net whose pad a
    hotspot record names) can't be judged here and counts as failing, so a move is never accepted on it."""
    prep(ctx)
    return [n for n in (nets or ctx.nets) if n not in ctx.fixed_terms or ctx.r.route_net(n, ctx.terms(n), 0.0) is None]


def crtyd(board):
    """courtyard boxes per footprint (from the board, else pads + 0.25 mm)"""
    out = {}
    pads = {}
    for p in board['pads']:
        pads.setdefault(p['ref'], []).append(p)
    for f in board['footprints']:
        if f.get('crtyd'):
            out[f['ref']] = (f['side'], list(f['crtyd']))
        elif f['ref'] in pads:
            ps = pads[f['ref']]
            out[f['ref']] = (f['side'], [min(p['x'] for p in ps) - 0.5, min(p['y'] for p in ps) - 0.5,
                                         max(p['x'] for p in ps) + 0.5, max(p['y'] for p in ps) + 0.5])
    return out



def order_candidates(cands, prefer=None):
    """trial (dx, dy, rot) of a part, in the order try_move tries them: offsets in the preferred direction
    first; turns in place right after the first one or two (sorted in with the offsets they come after dozens
    of them and the few tries never reach one; a 180 degree turn of a 2-pin part swaps which pad faces where)"""
    cands = list(cands)
    if prefer is not None:
        ux, uy = prefer
        cands.sort(key=lambda d: (-(d[0] * ux + d[1] * uy) / max(1e-9, math.hypot(d[0], d[1])) if (d[0], d[1]) != (0.0, 0.0) else 0.0, d[2] != 0))
    turns = sorted((c for c in cands if c[:2] == (0.0, 0.0) and c[2]), key=lambda c: {180: 0, 90: 1, 270: 2}.get(c[2], 3))
    rest = [c for c in cands if c not in turns]
    k = 1 if prefer is None else 2
    return rest[:k] + turns + rest[k:]

def try_move(cfg, st, prev, ref, bad, max_r=None, prefer=None, tries=8, judge=None, keep_clear=None):
    """small offsets of ref where its pads and courtyard fit and the bad nets route alone.
    prefer: (ux, uy), try offsets in that direction first (away from the way the bad nets need).
    judge(ctx): instead of the bad nets routing alone, the test a trial context must pass (e.g. a ball
    gets an escape spot back).
    keep_clear(rel) -> (points, r): a cheap filter before any trial context: the part's pads after the move
    must leave at least one of the points (computed on the context without the part) clear by r"""
    st = dict(st, fanout=None)         # the trial contexts don't need the plane vias (slow)
    rel = Ctx(cfg, st, prev, relax=('part', ref))
    b = rel.board; m = rel.m; R = rel.R
    cy = crtyd(b); side, box0 = cy[ref]
    others = [(r, bx) for r, (sd, bx) in cy.items() if r != ref and sd == side]
    pads0 = [(L, s['pts'], s['net']) for L, shp in b['shapes'].items() for s in shp
             if s['k'] == 'poly' and s.get('ref', '').startswith(ref + '.')]
    # small parts may also turn (90 / 180 / 270): pads and courtyard as they are after the turn
    npads = sum(1 for p in b['pads'] if p['ref'] == ref)
    rots = [0] + ([90, 180, 270] if cfg.get('rotate', False) and npads <= cfg.get('rotate_max_pads', 4) else [])
    shapes = {0: (box0, pads0)}
    if len(rots) > 1:
        import copy
        from .stage import move_part
        sub = {'pads': [dict(p) for p in b['pads'] if p['ref'] == ref], 'footprints': [dict(f) for f in b['footprints'] if f['ref'] == ref],
               'shapes': {L: [copy.deepcopy(s) for s in shp if s['k'] == 'poly' and s.get('ref', '').startswith(ref + '.')] for L, shp in b['shapes'].items()}}
        for rot in rots[1:]:
            t = copy.deepcopy(sub); move_part(t, ref, 0, 0, rot)
            ps = t['pads']
            bx = list(crtyd(t)[ref][1]) if t['footprints'] else [min(p['x'] for p in ps) - 0.5, min(p['y'] for p in ps) - 0.5,
                                                                  max(p['x'] for p in ps) + 0.5, max(p['y'] for p in ps) + 0.5]
            shapes[rot] = (bx, [(L, s['pts'], s['net']) for L, shp in t['shapes'].items() for s in shp])

    fcache = {}

    def fits(dx, dy, rot=0):
        box, pads = shapes[rot]
        x0, y0, x1, y1 = box[0] + dx, box[1] + dy, box[2] + dx, box[3] + dy
        for r, (a0, b0, a1, b1) in others:
            if x0 < a1 and a0 < x1 and y0 < b1 and b0 < y1:
                ov = (min(x1, a1) - max(x0, a0)) * (min(y1, b1) - max(y0, b0))
                if ov > 0.02:
                    return False
        for L, pts, net in pads:
            if L not in m.F:
                continue
            f = fcache.get((L, net))
            if f is None:
                f = fcache[(L, net)] = m.free(L, net, 0.0)      # the same for every offset
            xs = [p[0] for p in pts]; ys = [p[1] for p in pts]
            for x in np.arange(min(xs), max(xs) + 1e-6, 0.05):
                for y in np.arange(min(ys), max(ys) + 1e-6, 0.05):
                    if polydist(x, y, pts) > 0:
                        continue
                    j, i = m.fi(x + dx, y + dy)
                    if not (0 <= j < m.NYF and 0 <= i < m.NXF) or not f[j, i]:
                        return False
        return True
    keep = placement_ok(cfg, b, ref)
    clear = keep_clear(rel) if keep_clear else None

    def leaves_clear(dx, dy, rot):
        if clear is None:
            return True
        pts, r = clear
        return any(all(polydist(x - dx, y - dy, q) >= r for L, q, _ in shapes[rot][1]) for x, y in pts)
    cands = []
    max_r = max_r or cfg.get('move_max', 1.5)
    radii = [0.25, 0.4, 0.55, 0.75, 1.0, 1.25, 1.5]
    while radii[-1] + 0.5 <= max_r + 1e-9:
        radii.append(radii[-1] + 0.5)
    offs = [(0.0, 0.0)]
    for r in radii:
        if r > max_r + 1e-9:
            break
        for k in range(16):
            a = k * math.pi / 8
            offs.append((round(r * math.cos(a) / 0.05) * 0.05, round(r * math.sin(a) / 0.05) * 0.05))
    for rot in rots:
        for dx, dy in offs:
            if (dx, dy) == (0.0, 0.0) and not rot:
                continue
            if keep(dx, dy, rot) and leaves_clear(dx, dy, rot) and fits(dx, dy, rot):
                cands.append((dx, dy, rot))
    cands = order_candidates(cands, prefer)
    for dx, dy, rot in cands[:tries]:
        mv = {'ref': ref, 'dx': dx, 'dy': dy}
        if rot:
            mv['rot'] = rot
        st2 = dict(st, auto_moves=list(st.get('auto_moves', [])) + [mv],
                   auto_rip=list(st.get('auto_rip', [])) + [{'items': [item_of(s, L) for L, s in attached(rel.board, ref)]}])
        c2 = Ctx(cfg, st2, prev)
        if judge is not None:
            if judge(c2):
                return mv, [item_of(s, L) for L, s in attached(json_board(cfg, prev, st), ref)], bad
            continue
        still = alone_failures(c2, bad)
        if len(still) < len(bad):
            return mv, [item_of(s, L) for L, s in attached(json_board(cfg, prev, st), ref)], still
    return None, [], bad


def placement_ok(cfg, board, ref):
    """keep(dx, dy): may ref move by (dx, dy) and still sit where the design wants it?
      placement: {slack: mm, decap_slack: mm, near: [{refs: regex, to: ref, max: mm}]}
    Every pad of ref connects to other pads of its net; the move may make that distance grow by at most
    `slack` (default 1.5 mm), `decap_slack` (0.5) for a capacitor on a power net (a decap must stay at its
    pin). Ground pads don't count (any via reaches the plane). A `near` rule bounds the distance from ref's
    pads to the nearest pad of `to` (e.g. a flash within 12 mm of the FPGA's config pins' part)."""
    from .pins import power_net
    pc = cfg.get('placement', {})
    mine = [p for p in board['pads'] if p['ref'] == ref]
    bynet = {}
    for p in board['pads']:
        if p['ref'] != ref and p.get('net'):
            bynet.setdefault(p['net'], []).append((p['x'], p['y']))
    decap = bool(re.match(r'^C\d', ref)) and any(power_net(p['net']) for p in mine if p.get('net'))
    slack = pc.get('decap_slack', 0.5) if decap else pc.get('slack', 1.5)
    links = []
    for p in mine:
        n = p.get('net')
        if not n or re.search(r'GND', n) or n not in bynet:
            continue
        Q = np.array(bynet[n])
        links.append((p['x'], p['y'], Q, float(np.hypot(Q[:, 0] - p['x'], Q[:, 1] - p['y']).min())))
    rules = []
    for r in pc.get('near', []):
        if re.fullmatch(r['refs'], ref):
            Q = np.array([(q['x'], q['y']) for q in board['pads'] if q['ref'] == r['to']] or [[1e9, 1e9]])
            rules.append((Q, r['max']))

    f0 = next((f for f in board.get('footprints', []) if f['ref'] == ref), None)

    def at(x, y, rot):
        if not rot or f0 is None:
            return x, y
        c, s_ = {90: (0, 1), 180: (-1, 0), 270: (0, -1)}[int(rot) % 360]
        u, v = x - f0['x'], y - f0['y']
        return f0['x'] + c * u + s_ * v, f0['y'] - s_ * u + c * v

    def keep(dx, dy, rot=0):
        for x, y, Q, d0 in links:
            x, y = at(x, y, rot)
            if np.hypot(Q[:, 0] - x - dx, Q[:, 1] - y - dy).min() > d0 + slack + 1e-9:
                return False
        for Q, mx in rules:
            if min(np.hypot(Q[:, 0] - at(p['x'], p['y'], rot)[0] - dx, Q[:, 1] - at(p['x'], p['y'], rot)[1] - dy).min() for p in mine) > mx + 1e-9:
                return False
        return True
    return keep


def json_board(cfg, prev, st):
    import json
    from .stage import move_part
    b = json.load(open(cfg['board_json']))
    for mv in list(cfg.get('moves', [])) + [mv for r in prev for mv in r.get('moves', [])] + list(st.get('auto_moves', [])):
        move_part(b, mv['ref'], mv['dx'], mv['dy'], mv.get('rot', 0))
    return b


def unblock(cfg, st, prev, rounds=4, lg=log):
    """returns (stage with auto_rip / auto_moves, nets still failing alone)"""
    st = dict(st); st.setdefault('auto_rip', []); st.setdefault('auto_moves', [])
    bad = []; rails = []; unlocked = 0
    no_blocker = set()      # nets named_blocker found no single blocker for: not searched again (up to blocker_trials contexts each)
    seen_state = None
    for k in range(rounds):
        state = (len(st['auto_rip']), len(st['auto_moves']))
        if state != seen_state:
            no_blocker = set()  # the board changed since (rips, moves): a net with no single blocker may have one now
            seen_state = state
        ctx = Ctx(cfg, st, prev)
        bad = alone_failures(ctx)
        ctx.r.save_cache('unblock_%s' % st.get('name', 'stage'))
        if not bad:
            if k:
                lg('unblock: every net routes alone now')
            return st, []
        lg('unblock round %d: %d nets cannot route even alone: %s' % (k, len(bad), [n.split('/')[-1] for n in bad]))
        # a supply routed as a track (no zone to land on) gives way: nothing is ripped or moved for it. On a test
        # board a 6-pad rail around a QFN had signals ripped for it 9 times, never routed, and cost 3 signals
        from .nets import is_track_rail
        rails = [n for n in bad if is_track_rail(n)]
        if rails:
            lg('  nothing ripped for %s (supplies routed as tracks give way to the signals)' % ', '.join(n.split('/')[-1] for n in rails))
            bad = [n for n in bad if n not in rails]
            if not bad:
                return st, rails
        # 1. loose copper of other nets
        rx = Ctx(cfg, st, prev, relax='copper'); prep(rx); soft_costs(rx)
        items = []; why = []
        for n in bad:
            p = rx.r.route_net(n, rx.terms(n), 0.0)
            if p is None:
                continue
            bl = blockers(rx, n, p, kinds=('trk', 'via'))
            for L, s in bl:
                it = item_of(s, L)
                if it not in items:
                    items.append(it)
            why.append(n)
        if items and st.get('rip_wire'):
            n0 = len(items); items = wire_of(rx.board, items)
            if len(items) > n0:
                lg('  rip the wires they are part of: %d more items' % (len(items) - n0))
        if items:
            nets = sorted({i['net'] for i in items})
            lg('  rip %d loose items of %s (in the way of %s)' % (len(items), nets, [w.split('/')[-1] for w in why]))
            st['auto_rip'] = st['auto_rip'] + [{'items': items, 'why': why}]
            st = rejoin(st, items, rx.board, lg)
            continue
        # 2. small parts in the way
        rp = Ctx(cfg, st, prev, relax='parts'); prep(rp); soft_costs(rp)
        parts = []
        for n in bad:
            p = rp.r.route_net(n, rp.terms(n), 0.0)
            if p is None:
                lg('  %s: blocked by more than loose copper and small parts' % n.split('/')[-1]); continue
            for L, s in blockers(rp, n, p, kinds=('poly',)):
                ref = s['ref'].split('.')[0]
                if ref not in parts:
                    parts.append(ref)
        moved = False
        for ref in parts:
            mv, its, still = try_move(cfg, st, prev, ref, bad)
            if mv:
                lg('  move %s by (%.2f, %.2f) mm%s' % (ref, mv['dx'], mv['dy'], ', turned %d deg' % mv['rot'] if mv.get('rot') else ''))
                st['auto_moves'] = st['auto_moves'] + [mv]
                st['auto_rip'] = st['auto_rip'] + [{'items': its, 'why': ['move ' + ref]}]
                st = rejoin(st, its, rp.board, lg)
                moved = True
                break
            lg('  %s: no spot found to move it to' % ref)
        # a part move doesn't end the round: the named-blocker step still runs for the nets it wasn't for (on a test
        # board four rounds went to small part moves, and a walled-in reset net's blocker was never looked for)
        # 2b. one named blocker: the copper of one other net near an end of a blocked net. Found by test, not
        # by the relaxed path (which may cross no relaxed shape and still fail in the real masks)
        if st.get('named_blocker', True):
            if moved:
                ctx = Ctx(cfg, st, prev)        # the pads of the moved part are where the move put them
            allow_locked = st.get('unlock', True) and unlocked < st.get('unlock_max', 3)
            pool = Ctx(cfg, st, prev, relax='locked' if allow_locked else 'copper').relaxed
            keep = set() if st.get('unlock_buses') else set(cfg.get('bus_nets', []))
            pool = [(L, s) for L, s in pool if not (s.get('locked') and s['net'] in keep)]      # as in step 3
            got = False
            for n in bad:
                if n not in ctx.fixed_terms or n in no_blocker:
                    continue
                # the net's own pair mate may be ripped near the end even when protected (RF): both are routed
                # again in this stage (on a test board an RF net was boxed in by its mate's track, 0.1 mm too close)
                mate = pair_mate(n, ctx, cfg)
                extra = [] if mate is None else [(L, sh) for L in ctx.m.shapes for sh in ctx.m.shapes[L]
                                                 if sh.get('net') == mate and sh['k'] in ('seg', 'circ') and sh.get('ref') in ('trk', 'via', 'new')
                                                 and not sh.get('id') and (allow_locked or not sh.get('locked'))
                                                 and not any(sh is q for _, q in pool)]
                m, items = named_blocker(cfg, st, prev, ctx, n, pool + extra, near=st.get('blocker_near', 2.5),
                                         tries=st.get('blocker_tries'), trials=st.get('blocker_trials', 16))
                if m is None:
                    no_blocker.add(n)
                    continue
                if any(it.get('locked') for it in items):
                    unlocked += 1
                lg('  %s is blocked by %s: rip %d of its items, both routed again' % (n.split('/')[-1], m.split('/')[-1], len(items)))
                st['auto_rip'] = st['auto_rip'] + [{'items': [{k: v for k, v in it.items() if k != 'locked'} for it in items], 'why': [n]}]
                st = rejoin(st, items, rx.board, lg)
                got = True              # and on to the next blocked net: one per round left a reset net and an LED
                                        # without a turn on a test board (two RF pairs took the four rounds)
            if got:
                continue
        # 3. last resort: copper of earlier stages (locked) is in the way. Rip it and route those nets again in
        # this round too, a few nets per round at most
        if st.get('unlock', True) and unlocked < st.get('unlock_max', 3):
            rl = Ctx(cfg, st, prev, relax='locked'); prep(rl); soft_costs(rl, cost_via=40.0, cost_track=60.0)
            items = []; why = []
            for n in bad:
                p = rl.r.route_net(n, rl.terms(n), 0.0)
                if p is None:
                    continue
                for L, s in blockers(rl, n, p, kinds=('trk', 'via')):
                    it = item_of(s, L)
                    if it not in items:
                        items.append(it)
                why.append(n)
            keep = set() if st.get('unlock_buses') else set(cfg.get('bus_nets', []))
            nets = sorted({i['net'] for i in items} - keep)[:st.get('unlock_max', 3) - unlocked]
            items = [i for i in items if i['net'] in nets]
            if items:
                unlocked += len(nets)
                lg('  unlock: rip %d items of earlier-stage nets %s (in the way of %s); they are routed again'
                   % (len(items), [x.split('/')[-1] for x in nets], [w.split('/')[-1] for w in why]))
                st['auto_rip'] = st['auto_rip'] + [{'items': items, 'why': why, 'unlocked': True}]
                sel = dict(st['nets']); sel['match'] = list(sel.get('match', [])) + ['^' + re.escape(x) + '$' for x in nets]
                st['nets'] = sel
                continue
        break
    return st, bad + rails


def pair_mate(n, ctx, cfg):
    """the other net of n's differential pair (by the pair suffixes), when it has pads here"""
    from .pairs import SUFFIXES
    for sp, sn in (cfg.get('pair_suffixes') or SUFFIXES):
        for a, b in ((sp, sn), (sn, sp)):
            if n.endswith(a):
                m = n[:len(n) - len(a)] + b
                if ctx.pads.get(m):
                    return m
    return None


def named_blocker(cfg, st, prev, ctx, n, pool, near=2.5, cut=2.0, tries=None, max_items=40, max_items_signal=400, trials=16):
    """the one net whose rippable copper (pool: the relaxed shapes) near an end of n keeps n from routing alone:
    each net with copper within `near` mm of an end of n, nearest first (all of them, or at most `tries`, and at
    most `trials` trial contexts in all: a count, not seconds, so a slower machine finds the same blocker), is
    ripped within `cut` mm of the ends, then whole (signal nets only), until n routes alone and the ripped
    signal net still routes with n's new path in place (a swap that only moves the open item is no gain: on a
    test board a rip of an RF net's mate left the mate open instead).
    The nearest net is often not the wall: on a test board the one that opened a walled-in reset net was the eighth.
    A rip of a power net with more than `max_items` items is not tried (a whole GND net was 657 items on a test board); a
    signal net may go whole up to `max_items_signal` (it is routed again in the same stage, and on a test board
    the nets that walled in an LED and a reset net were about 100 items each). Returns (net, rip
    items) or (None, [])"""
    from .pins import power_net
    left = trials
    ends = [(t[0][1], t[0][2]) for t in ctx.terms(n) if t]

    def pts(s):
        return [s['a'], s['b']] if s['k'] == 'seg' else [(s['x'], s['y'])]

    def dist(s):
        from .model import segdist
        if s['k'] == 'seg':
            return min(float(segdist(np.array(x), np.array(y), s['a'][0], s['a'][1], s['b'][0], s['b'][1])) for x, y in ends)
        return min(math.hypot(s['x'] - x, s['y'] - y) for x, y in ends)
    cand = {}
    for L, s in pool:
        if s['net'] == n or s['k'] not in ('seg', 'circ'):
            continue
        d = dist(s)
        if d < near:
            cand[s['net']] = min(d, cand.get(s['net'], 9e9))
    # signal nets first: they are routed again whole in the same stage, while a power net ripped near the end
    # leaves pieces of its copper cut off (on a test board +3V3 ripped for an LED net went from 8 to 20 unconnected
    # items, while a signal net next to it opened the LED as well)
    for m in sorted(cand, key=lambda x: (power_net(x), cand[x]))[:tries]:
        if left <= 0:
            break
        for whole in ((False,) if power_net(m) else (False, True)):
            items = []
            for L, s in pool:
                if s['net'] == m and s['k'] in ('seg', 'circ') and (whole or dist(s) < cut):
                    it = dict(item_of(s, L), locked=bool(s.get('locked')))
                    if it not in items:
                        items.append(it)
            if not items or len(items) > (max_items if power_net(m) else max_items_signal):
                continue
            st2 = dict(st, auto_rip=list(st.get('auto_rip', [])) + [{'items': [{k: v for k, v in it.items() if k != 'locked'} for it in items], 'why': [n]}])
            if left <= 0:
                break
            left -= 1
            c2 = Ctx(cfg, st2, prev); prep(c2)
            p = c2.r.route_net(n, c2.terms(n), 0.0) if n in c2.fixed_terms else None
            if p is None:
                continue
            if m in c2.fixed_terms:
                # the swap check: n's path in place (a wall), the ripped net routes again
                c2.r.paths[n] = p; c2.r.add_usage(n, p, +1)
                if c2.r.route_net(m, c2.terms(m), c2.r.hard_at) is None:
                    continue
            return m, items
    return None, []


def rejoin(st, items, board, lg=log):
    """the nets whose copper unblock rips are routed again in this stage, not left to a later round (the last
    round has none after it, and a round that leaves nets broken is thrown away): signal nets join the stage's
    nets; the pads of a power net that a ripped item ended on go back to the stage's fan-out (extra_pads)"""
    from .pins import power_net
    st = dict(st)
    sig = sorted({i['net'] for i in items if i.get('net') and not power_net(i['net'])})
    if sig:
        sel = dict(st['nets'])
        have = set(sel.get('match', []))
        sel['match'] = list(sel.get('match', [])) + [x for x in ('^' + re.escape(n) + '$' for n in sig) if x not in have]
        sel['rejoin'] = sorted(set(sel.get('rejoin', [])) | set(sig))       # past unrouted_only / exclude filters
        st['nets'] = sel
    pw = {}
    for it in items:
        n = it.get('net')
        if not n or not power_net(n):
            continue
        ends = [tuple(it['a']), tuple(it['b'])] if it['k'] == 'seg' else [(it['x'], it['y'])]
        pw.setdefault(n, []).extend(ends)
    extra = []
    if pw and st.get('fanout'):
        polys = {}
        for L, shp in board['shapes'].items():
            for sh in shp:
                if sh['k'] == 'poly' and sh.get('ref') and '.' in sh['ref'] and sh.get('net') in pw:
                    polys.setdefault(sh['ref'], (sh['net'], []))[1].append(sh['pts'])
        for ref, (n, P) in polys.items():
            if any(polydist(x, y, pts) <= 0.02 for x, y in pw[n] for pts in P):
                r, pin = ref.split('.', 1)
                extra.append([r, pin])
        # a rip in the middle of a power track: the pads behind each cut end, on copper that reaches no via,
        # are off their plane now
        for n in pw:
            for ref in cut_off_pads(board, n, pw[n], [i for i in items if i.get('net') == n]):
                e = ref.split('.', 1)
                if e not in extra:
                    extra.append(e)
        if extra:
            fo = dict(st['fanout'])
            old = [list(e) for e in fo.get('extra_pads', [])]
            fo['extra_pads'] = old + [e for e in extra if e not in old]
            st['fanout'] = fo
    if sig or extra:
        lg('  ripped nets routed again in this stage: %s%s' % (', '.join(n.split('/')[-1] for n in sig),
                                                             (' and %d power pads back to their plane' % len(extra)) if extra else ''))
    return st


def cut_off_pads(board, net, ends, ripped, tol=1e-3):
    """pads of `net` reached from the points `ends` over the net's copper (less the ripped items) when that copper
    reaches no via and no through-hole pad: the pieces a rip cut off from the plane"""
    from .pins import polydist
    q = lambda v: (round(v[0], 3), round(v[1], 3))
    gone = {(i['layer'],) + tuple(sorted((q(i['a']), q(i['b'])))) for i in ripped if i['k'] == 'seg'} | \
           {q((i['x'], i['y'])) for i in ripped if i['k'] != 'seg'}
    segs, vias, pads = [], [], {}
    for L, shp in board['shapes'].items():
        for sh in shp:
            if sh.get('net') != net:
                continue
            if sh['k'] == 'seg' and (L,) + tuple(sorted((q(sh['a']), q(sh['b'])))) not in gone:
                segs.append((L, sh['a'], sh['b']))
            elif sh['k'] == 'circ' and sh.get('ref') == 'via' and q((sh['x'], sh['y'])) not in gone:
                vias.append((sh['x'], sh['y'], sh['r']))
            elif sh['k'] == 'poly' and sh.get('ref') and '.' in sh['ref']:
                pads.setdefault(sh['ref'], []).append((L, sh['pts']))
    out = set()
    for e in ends:
        todo = [(None, e[0], e[1])]; seen = set(); used = set(); got = set(); plane = False
        while todo and not plane:
            L0, x, y = todo.pop()
            k = (L0, round(x, 3), round(y, 3))
            if k in seen:
                continue
            seen.add(k)
            for vx, vy, r in vias:
                if math.hypot(vx - x, vy - y) <= r + tol:
                    plane = True
            for ref, P in pads.items():
                hit = [L for L, pts in P if (L0 is None or L == L0) and polydist(x, y, pts) <= tol]
                if hit and ref not in got:
                    got.add(ref)
                    if len({L for L, _ in P}) > 1:
                        plane = True            # a through-hole pad reaches the plane
                    for L, pts in P:
                        for j, (Ls, a, b) in enumerate(segs):
                            if Ls == L and j not in used and (polydist(a[0], a[1], pts) <= tol or polydist(b[0], b[1], pts) <= tol):
                                used.add(j); todo += [(Ls, a[0], a[1]), (Ls, b[0], b[1])]
            for j, (Ls, a, b) in enumerate(segs):
                if j in used or (L0 is not None and Ls != L0):
                    continue
                if math.hypot(a[0] - x, a[1] - y) <= tol or math.hypot(b[0] - x, b[1] - y) <= tol:
                    used.add(j); todo += [(Ls, a[0], a[1]), (Ls, b[0], b[1])]
        if not plane:
            out |= got
    return sorted(out)


def hotspot_rips(cfg, st, prev, hot, radius=0.45):
    """loose copper of other nets near the cells where routes kept overlapping"""
    if not hot:
        return []
    rx = Ctx(cfg, st, prev, relax='copper')
    items = []
    H = {}
    for L, x, y, nets in hot:
        H.setdefault(L, []).append((x, y))
    allx = np.array([h[1] for h in hot]); ally = np.array([h[2] for h in hot])
    for L, s in rx.relaxed:
        bb = shape_bbox(s)
        if s['k'] == 'circ':
            X, Y = allx, ally
        else:
            P = H.get(L)
            if not P:
                continue
            X = np.array([p[0] for p in P]); Y = np.array([p[1] for p in P])
        sel = (X > bb[0] - radius) & (X < bb[2] + radius) & (Y > bb[1] - radius) & (Y < bb[3] + radius)
        if sel.any() and (shape_dist(s, X[sel], Y[sel]) < radius).any():
            it = item_of(s, L)
            if it not in items:
                items.append(it)
    return items

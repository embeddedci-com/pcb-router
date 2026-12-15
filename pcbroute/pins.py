# pins.py : component pin geometry, escape planning and swap groups
import math, re, random
import numpy as np
from .model import segdist, _polydist_grid
from .rules import item_clearance


def seg_polydist(ax, ay, bx, by, pts):
    """distance from the segment a-b to the polygon pts (0 when they touch or the segment is inside)"""
    if polydist(ax, ay, pts) == 0.0 or polydist(bx, by, pts) == 0.0:
        return 0.0

    def pd(px, py, x0, y0, x1, y1):
        dx, dy = x1 - x0, y1 - y0; L = dx * dx + dy * dy
        u = 0.0 if L == 0 else max(0.0, min(1.0, ((px - x0) * dx + (py - y0) * dy) / L))
        return math.hypot(px - x0 - u * dx, py - y0 - u * dy)

    def cross(x0, y0, x1, y1, x2, y2, x3, y3):
        d = lambda ax_, ay_, bx_, by_, cx_, cy_: (bx_ - ax_) * (cy_ - ay_) - (by_ - ay_) * (cx_ - ax_)
        d1 = d(x2, y2, x3, y3, x0, y0); d2 = d(x2, y2, x3, y3, x1, y1)
        d3 = d(x0, y0, x1, y1, x2, y2); d4 = d(x0, y0, x1, y1, x3, y3)
        return (d1 > 0) != (d2 > 0) and (d3 > 0) != (d4 > 0)
    best = float('inf')
    m = len(pts)
    for k in range(m):
        (x0, y0), (x1, y1) = pts[k], pts[(k + 1) % m]
        if cross(ax, ay, bx, by, x0, y0, x1, y1):
            return 0.0
        best = min(best, pd(ax, ay, x0, y0, x1, y1), pd(bx, by, x0, y0, x1, y1),
                   pd(x0, y0, ax, ay, bx, by), pd(x1, y1, ax, ay, bx, by))
    return best


def polydist(x, y, pts):
    """distance from (x, y) to the polygon pts (0 inside, at most 9): plain floats, no arrays per edge"""
    d2 = 81.0; ins = False; n = len(pts)
    for k in range(n):
        ax, ay = pts[k]; bx, by = pts[(k + 1) % n]
        dx = bx - ax; dy = by - ay; L2 = dx * dx + dy * dy
        t = 0.0 if L2 < 1e-18 else min(1.0, max(0.0, ((x - ax) * dx + (y - ay) * dy) / L2))
        ex = x - ax - t * dx; ey = y - ay - t * dy
        e2 = ex * ex + ey * ey
        if e2 < d2:
            d2 = e2
        if (ay > y) != (by > y) and x < (bx - ax) * (y - ay) / ((by - ay) or 1e-12) + ax:
            ins = not ins
    return 0.0 if ins else math.sqrt(d2)


from .nets import is_power as power_net     # one classifier for the whole package


class Component:
    """pads of one footprint, with grid pitch and ring (1 = outer row) for area-array parts"""

    def __init__(self, board, ref):
        self.ref = ref
        self.pads = {p['n']: p for p in board['pads'] if p['ref'] == ref}
        self.polys = {}
        for L, shp in board['shapes'].items():
            for s in shp:
                if s['k'] == 'poly' and s.get('ref', '').startswith(ref + '.') and s['ref'][len(ref) + 1:] in self.pads:
                    self.polys.setdefault(s['ref'][len(ref) + 1:], []).append((L, s['pts']))
        xy = np.array([(p['x'], p['y']) for p in self.pads.values()])
        if len(xy) > 1:
            d = np.hypot(xy[:, None, 0] - xy[None, :, 0], xy[:, None, 1] - xy[None, :, 1]); d[d < 1e-6] = 9e9
            self.pitch = float(np.median(d.min(axis=1)))
        else:
            self.pitch = 1.0
        self.bbox = (xy[:, 0].min(), xy[:, 1].min(), xy[:, 0].max(), xy[:, 1].max()) if len(xy) else (0, 0, 0, 0)

    def ring(self, n):
        p = self.pads[n]; x0, y0, x1, y1 = self.bbox
        return int(round(min(p['x'] - x0, x1 - p['x'], p['y'] - y0, y1 - p['y']) / self.pitch)) + 1

    def centre(self):
        x0, y0, x1, y1 = self.bbox
        return (x0 + x1) / 2, (y0 + y1) / 2


def pad_cap(opts, net, default=None):
    cap = opts.get('max_pads_per_via', default)
    if re.search('GND|VSS', net):
        cap = opts.get('max_pads_per_via_gnd', cap)
    return cap


class Escapes:
    """Plans escape vias (via in pad, else a dogbone) for pins, jointly: vias keep hole-to-hole and
    copper clearance from each other, from the pads of the part and from the board copper."""

    def __init__(self, model, comp, opts):
        self.m = model; self.c = comp; self.o = opts; self.placed = []      # [(x, y, net)]
        self.stub_w = opts.get('stub_width', 0.12)

    def candidates(self, n, toward=None):
        p = self.c.pads[n]; x, y = p['x'], p['y']; h = self.c.pitch / 2
        out = []
        vip = self.o.get('via_in_pad', True)
        if not getattr(self.m, 'via_in_pad_ok', True):
            vip = False         # fab.via_in_pad off: no via in any pad, whatever the part's rule says
        # via in pad for the whole part (true), for power / ground balls only ("power"), or for balls of
        # ring 3 and deeper only ("inner_rings"), where dogbones have no room
        if vip is True or (vip == 'power' and power_net(p.get('net') or '')) or \
                (vip == 'inner_rings' and self.c.ring(n) >= self.o.get('vip_ring', 3)):
            out.append((x, y))
        mode = self.o.get('dogbone', 'diag')
        if mode == 'diag':
            d = [(x + sx * h, y + sy * h) for sx in (-1, 1) for sy in (-1, 1)]
        elif mode == 'radial':
            rs = self.o.get('radii')
            if rs is None and self.o.get('radii_from_pad'):
                ext = max((math.hypot(a - x, b - y) for L, pts in self.c.polys.get(n, []) for a, b in pts), default=0.3)
                r0 = ext + self.m.via_dia / 2 + 0.05
                rs = [r0 + d for d in self.o.get('radii_extra', [0, 0.1, 0.25, 0.45, 0.7, 1.0, 1.25, 1.5])]
            rs = rs or [0.55, 0.65, 0.8, 1.0]
            d = [(x + r * math.cos(a), y + r * math.sin(a)) for r in rs for a in [k * math.pi / 8 for k in range(16)]]
        else:
            d = []
        if toward is None:
            cx, cy = self.c.centre(); toward = (2 * x - cx, 2 * y - cy)        # away from the part centre
        d.sort(key=lambda c: math.hypot(c[0] - toward[0], c[1] - toward[1]))
        G = self.m.G
        extra = [tuple(c) for c in getattr(self, 'extra', {}).get(n, [])]      # e.g. the pad of a decap under the ball
        return out + [(round(a / G) * G, round(b / G) * G) for a, b in d] + extra

    def ok(self, n, net, x, y, own_pad_excluded):
        m = self.m; R = m.R; p = self.c.pads[n]
        hh = m.via_drill + R.hole_to_hole
        cu = m.via_dia + max(R.clearance(net), R.min_clearance)
        shared = 0
        for (a, b, nn) in self.placed:
            d = math.hypot(a - x, b - y)
            if d < 1e-6 and nn == net and self.o.get('share', True):
                shared += 1     # a via of the same rail already here: the pin shares it (stub only)
                continue
            if d < hh - 1e-6 or (nn != net and d < cu - 1e-6):
                return False
        if shared:
            cap = pad_cap(self.o, net, 4 if re.search('GND|VSS', net) else 2)
            if shared >= cap:
                return False
        # pads of this part (they may be excluded from the model fields)
        for q, lst in self.c.polys.items():
            if q == n:
                continue
            qn = self.c.pads[q]['net']
            if qn == net:
                continue
            need = max(m.via_dia / 2 + max(R.clearance(net), item_clearance(R, self.c.pads[q])), m.via_drill / 2 + R.hole_clearance)
            if math.hypot(self.c.pads[q]['x'] - x, self.c.pads[q]['y'] - y) > 2 * self.c.pitch:
                continue
            for L, pts in lst:
                if polydist(x, y, pts) < need - 1e-6:
                    return False
        if not m.via_ok(x, y, net):
            return False
        if (x, y) != (p['x'], p['y']):
            # dogbone stub on the pad layer
            for L in p['layers']:
                if L not in m.layers:
                    continue
                k = max(2, int(math.hypot(x - p['x'], y - p['y']) / (m.FG / 2)))
                J = []; I = []
                for t in range(k + 1):
                    xx = p['x'] + (x - p['x']) * t / k; yy = p['y'] + (y - p['y']) * t / k
                    if math.hypot(xx - p['x'], yy - p['y']) < 0.2:
                        continue        # inside the own pad
                    j, i = m.fi(xx, yy); J.append(j); I.append(i)
                if J and not m.free_pts(L, net, self.stub_w, J, I).all():
                    return False
                # the part's other pads (left out of the fields): the exact distance from the whole stub, not
                # samples along it (six samples on a 1.7 mm stub missed a pad corner by 0.07 mm), and every pad
                # near the stub, not only those near the via end
                sl = math.hypot(x - p['x'], y - p['y'])
                for q, lst in self.c.polys.items():
                    if q == n or self.c.pads[q]['net'] == net:
                        continue
                    need = self.stub_w / 2 + max(R.clearance(net), item_clearance(R, self.c.pads[q])) - 1e-6
                    for LL, pts in lst:
                        if LL != L:
                            continue
                        if math.hypot(self.c.pads[q]['x'] - p['x'], self.c.pads[q]['y'] - p['y']) > sl + 2 * self.c.pitch + need:
                            continue
                        if seg_polydist(p['x'], p['y'], x, y, pts) < need:
                            return False
        return True

    def plan(self, n, net, toward=None, own_pad_excluded=False, accept=None):
        score = getattr(self, 'score', None)
        best = None
        for x, y in self.candidates(n, toward):
            if accept is not None and not accept(x, y):
                continue
            if self.ok(n, net, x, y, own_pad_excluded):
                if score is None:
                    best = (x, y); break
                s = score(x, y, self.placed)
                if best is None or s < best[0] - 1e-9:
                    best = (s, x, y)
        if best is None:
            return None
        x, y = best[-2:]
        self.placed.append((x, y, net))
        return (x, y)

    def plan_all(self, items, accept=None, passes=3):
        """plan the vias of many pins together (a placement phase, not one pin at a time): the most
        constrained pins first, then improvement passes that take each via out and put it back at its best
        spot given all the others, until nothing improves. items: [(pin, net)]. Returns {pin: (x, y)}.
        Nothing is committed to the model; the vias only check each other through self.placed."""
        score = getattr(self, 'score', None)
        acc = {}
        for n, net in items:
            self.stub_w = getattr(self, 'wof', {}).get(n, self.stub_w)
            acc[n] = [(x, y) for x, y in self.candidates(n) if (accept is None or accept(net)(x, y))
                      and self.ok(n, net, x, y, False)]
        order = sorted(items, key=lambda it: len(acc[it[0]]))
        got = {}
        for n, net in order:
            v = self._best(n, net, acc[n], score)
            if v is not None:
                got[n] = v; self.placed.append((v[0], v[1], net))
        if score is None:
            return got
        for _ in range(passes):
            better = 0
            for n, net in order:
                if n not in got:
                    v = self._best(n, net, acc[n], score)        # room may have opened up
                    if v is not None:
                        got[n] = v; self.placed.append((v[0], v[1], net)); better += 1
                    continue
                cur = got[n]
                self.placed.remove((cur[0], cur[1], net))  # leave the other sharers in place
                s0 = score(cur[0], cur[1], self.placed)
                v = self._best(n, net, acc[n], score)
                if v is not None and v != cur and score(v[0], v[1], self.placed) < s0 - 1e-9:
                    got[n] = v; better += 1
                self.placed.append((got[n][0], got[n][1], net))
            if not better:
                break
        return got

    def plan_match(self, items):
        """escape spots for many signal pins of the part at once: a maximum matching of pins to spots (one pin
        per spot), each pin's spots in its own order of preference, the pins with fewest spots first. Planned
        one by one, an early pin can take the only spot a later neighbour has (four balls share each dogbone
        spot). Returns {pin: (x, y)}; the spots are checked again and put in self.placed one by one (spots
        close to each other, which the matching doesn't see, fall back to plan())."""
        acc = {}
        for n, net in items:
            acc[n] = [(x, y) for x, y in self.candidates(n) if self.ok(n, net, x, y, False)]
        owner = {}

        def take(n, seen):
            for c in acc[n]:
                if c in seen:
                    continue
                seen.add(c)
                if c not in owner or take(owner[c], seen):
                    owner[c] = n
                    return True
            return False
        for n, net in sorted(items, key=lambda it: len(acc[it[0]])):
            take(n, set())
        want = {n: c for c, n in owner.items()}
        got = {}
        for n, net in items:
            v = want.get(n)
            if v is not None and self.ok(n, net, v[0], v[1], False):
                self.placed.append((v[0], v[1], net)); got[n] = v
            else:
                v = self.plan(n, net)
                if v is not None:
                    got[n] = v
        return got

    def _best(self, n, net, cands, score):
        self.stub_w = getattr(self, 'wof', {}).get(n, self.stub_w)
        best = None
        for x, y in cands:
            if not self.ok(n, net, x, y, False):
                continue
            s = score(x, y, self.placed) if score else 0.0
            if best is None or s < best[0] - 1e-9:
                best = (s, x, y)
                if score is None:
                    break
        return None if best is None else (best[1], best[2])


def escape_demand(board, comp, radius):
    """where the signals of an area-array part will need room to get out: each signal ball's straight line
    toward the rest of its net, up to where it leaves the part. Returns score(x, y, placed) for a via spot:
    the escape lines it would sit on, less a bonus for lining up with vias already placed (vias in
    columns or rows leave the channels between them open on every layer)."""
    x0, y0, x1, y1 = comp.bbox; h = comp.pitch
    others = {}
    for p in board['pads']:
        if p['ref'] != comp.ref and p['net']:
            others.setdefault(p['net'], []).append((p['x'], p['y']))
    A = []; B = []
    for n, p in comp.pads.items():
        net = p['net']
        if not net or power_net(net) or net not in others:
            continue
        tx = sum(a for a, b in others[net]) / len(others[net]); ty = sum(b for a, b in others[net]) / len(others[net])
        dx, dy = tx - p['x'], ty - p['y']; d = math.hypot(dx, dy)
        if d < 1e-6:
            continue
        dx /= d; dy /= d
        # distance along (dx, dy) to the edge of the part (+ half a pitch)
        ts = []
        for c, v, lo, hi in ((p['x'], dx, x0 - h / 2, x1 + h / 2), (p['y'], dy, y0 - h / 2, y1 + h / 2)):
            if abs(v) > 1e-9:
                ts.append(((hi if v > 0 else lo) - c) / v)
        t = max(0.0, min(ts)) if ts else 0.0
        A.append((p['x'], p['y'])); B.append((p['x'] + dx * t, p['y'] + dy * t))
    A = np.array(A, dtype=float).reshape(-1, 2); B = np.array(B, dtype=float).reshape(-1, 2)
    AB = B - A; L2 = np.maximum((AB ** 2).sum(1), 1e-12)

    def score(x, y, placed):
        s = 0.0
        if len(A):
            t = np.clip(((x - A[:, 0]) * AB[:, 0] + (y - A[:, 1]) * AB[:, 1]) / L2, 0, 1)
            d = np.hypot(A[:, 0] + t * AB[:, 0] - x, A[:, 1] + t * AB[:, 1] - y)
            s = float(np.clip(1.0 - d / radius, 0, None).sum())
        for a, b, _ in placed:
            if abs(a - x) < 1e-3 or abs(b - y) < 1e-3:
                if math.hypot(a - x, b - y) < 3 * h:
                    s -= 0.25
        return s
    return score


class SwapGroup:
    """Pins of one part that may trade nets. slots: pin -> fixed escape point (x, y) or None (surface pin)."""

    def __init__(self, cfg, board, comp, rules):
        self.name = cfg['name']; self.ref = cfg['ref']; self.c = comp
        fre = re.compile(cfg.get('pins', '.*'))
        self.slots = [n for n, p in comp.pads.items() if fre.search(p.get('fn') or '')]
        self.fixed = set(cfg.get('fixed', []))
        mre = [re.compile(r) for r in cfg.get('nets', [])]
        cur = {n: comp.pads[n]['net'] for n in self.slots}
        hit = {n: net for n, net in cur.items() if any(r.search(net) for r in mre)}
        self.assign = {net: n for n, net in hit.items()}                      # every group net, pinned ones too
        self.movable = sorted(net for n, net in hit.items() if n not in self.fixed)
        self.spares = cfg.get('spares', True)
        taken = {n for n in self.slots if n not in hit and cur[n] and not cur[n].startswith('unconnected')}
        # a pin held by a net outside the group is not a slot: it keeps its net, its pad stays in the model
        # as that net's pad (a slot pad is taken out and only opens for the net assigned to it)
        self.taken = sorted(taken)
        self.slots = [n for n in self.slots if n not in taken]
        self.pool = [n for n in self.slots if n not in self.fixed]    # slots the movable nets may use
        self.allow = {}
        for net, n in self.assign.items():
            if n in self.fixed:
                self.allow[net] = {n}; continue
            ok = set(self.pool)
            for pat, fnre in cfg.get('allow', {}).items():
                if re.search(pat, net):
                    ok = {q for q in ok if re.search(fnre, comp.pads[q].get('fn') or '')}
            if not self.spares:
                ok &= {q for q in self.assign.values() if q not in self.fixed}
            self.allow[net] = ok
        self.min_ring = cfg.get('escape', {}).get('min_ring', 1)
        self.esc = {}           # slot -> escape via (x, y) or None

    def occupied(self):
        return {n: net for net, n in self.assign.items()}

    def free_slots(self, net):
        occ = self.occupied()
        return [n for n in self.allow[net] if n not in occ]

    def can_swap(self, a, b):
        return a in self.movable and b in self.movable and self.assign[b] in self.allow[a] and self.assign[a] in self.allow[b]

    def init(self, how, targets, rnd=None):
        """how: keep | lsa (min total distance, crossing-free for straight lines) | lsa2 (squared) | random"""
        if how == 'keep':
            return
        nets = list(self.movable)
        if not nets:
            return
        slots = sorted(set().union(*[self.allow[n] for n in nets]))
        if how == 'random':
            rnd = rnd or random
            for k in range(len(nets) * 4):
                a, b = rnd.sample(nets, 2)
                if self.can_swap(a, b):
                    self.assign[a], self.assign[b] = self.assign[b], self.assign[a]
            return
        from scipy.optimize import linear_sum_assignment
        C = np.full((len(nets), len(slots)), 1e6)
        for i, net in enumerate(nets):
            tx, ty = targets[net]
            for j, s in enumerate(slots):
                if s in self.allow[net]:
                    ex, ey = self.esc.get(s) or (self.c.pads[s]['x'], self.c.pads[s]['y'])
                    d = math.hypot(ex - tx, ey - ty)
                    C[i, j] = d * d if how == 'lsa2' else d
                    if s in self.esc and self.esc[s] is None and self.c.ring(s) >= self.min_ring:
                        C[i, j] += 1e4      # a ball that needs an escape and has none: only if nothing else is left
        r, c = linear_sum_assignment(C)
        for i, j in zip(r, c):
            self.assign[nets[i]] = slots[j]


class SlotBlocks:
    """Fine-grid keep-outs of the pins of the swap groups (pads are taken out of the model fields):
    every slot pad blocks other nets, an occupied slot also blocks with its escape via and stub."""

    def __init__(self, router, groups, width, clear):
        self.r = router; self.g = groups; self.w = width; self.c = clear
        m = router.m; self.v = 0
        fj0, fi0 = 2 * router.cj0, 2 * router.ci0
        self.fy = m.Y0 + m.FG * (np.arange(router.FH) + fj0); self.fx = m.X0 + m.FG * (np.arange(router.FW) + fi0)
        self.parts = {}         # (group, slot, kind) -> list of (layer index, j0, j1, i0, i1, mask)
        self.cnt = np.zeros((len(router.layers), router.FH, router.FW), np.int16)
        self.cntv = np.zeros((len(router.layers), router.FH, router.FW), np.int16)     # the same for vias (bigger: via size, hole clearance)
        for gr in groups:
            for s in gr.slots:
                for kind in ('pad', 'padv'):
                    self.parts[(gr.name, s, kind)] = self._pad(gr, s, kind == 'padv')
                    self._add((gr.name, s, kind), +1)
        self.occ = set()
        self.sync()

    def _box(self, x0, y0, x1, y1):
        j0 = max(0, int((y0 - self.fy[0]) / self.r.m.FG)); j1 = min(len(self.fy), int((y1 - self.fy[0]) / self.r.m.FG) + 2)
        i0 = max(0, int((x0 - self.fx[0]) / self.r.m.FG)); i1 = min(len(self.fx), int((x1 - self.fx[0]) / self.r.m.FG) + 2)
        return j0, j1, i0, i1

    def _pad(self, gr, s, via=False):
        out = []; m = self.r.m; p = gr.c.pads[s]
        need = self.w / 2 + max(self.c, item_clearance(m.R, p)) + m.M
        if via:
            need = max(m.via_dia / 2 + max(self.c, item_clearance(m.R, p)), m.via_drill / 2 + m.R.hole_clearance) + m.M
        for L, pts in gr.c.polys.get(s, []):
            if L not in self.r.li:
                continue
            xs = [a for a, b in pts]; ys = [b for a, b in pts]
            j0, j1, i0, i1 = self._box(min(xs) - need, min(ys) - need, max(xs) + need, max(ys) + need)
            if j1 <= j0 or i1 <= i0:
                continue
            d = np.minimum(_polydist_grid(np.ascontiguousarray(self.fx[i0:i1], np.float64), np.ascontiguousarray(self.fy[j0:j1], np.float64),
                                          np.asarray(pts, np.float64).reshape(-1, 2)), 9.0)
            out.append((self.r.li[L], j0, j1, i0, i1, d < need))
        return out

    def _esc(self, gr, s, via=False):
        out = []; m = self.r.m; R = m.R; p = gr.c.pads[s]; e = gr.esc.get(s)
        if not e:
            return out
        x, y = e
        rv = max(m.via_dia / 2 + self.c + self.w / 2, m.via_drill / 2 + R.hole_clearance + self.w / 2) + m.M
        if via:     # another via: copper to copper, hole to hole
            rv = max(m.via_dia + self.c, m.via_drill + R.hole_to_hole) + m.M
        j0, j1, i0, i1 = self._box(x - rv, y - rv, x + rv, y + rv)
        d = np.hypot(self.fx[None, i0:i1] - x, self.fy[j0:j1, None] - y) < rv
        for k in range(len(self.r.layers)):
            out.append((k, j0, j1, i0, i1, d))
        if (x, y) != (p['x'], p['y']):
            rs = 0.06 + self.c + (m.via_dia if via else self.w) / 2 + m.M
            j0, j1, i0, i1 = self._box(min(x, p['x']) - rs, min(y, p['y']) - rs, max(x, p['x']) + rs, max(y, p['y']) + rs)
            d = segdist(self.fx[None, i0:i1], self.fy[j0:j1, None], p['x'], p['y'], x, y) < rs
            for L in p['layers']:
                if L in self.r.li:
                    out.append((self.r.li[L], j0, j1, i0, i1, d))
        return out

    def _add(self, key, sgn):
        arr = self.cntv if key[2].endswith('v') else self.cnt
        for k, j0, j1, i0, i1, d in self.parts[key]:
            arr[k, j0:j1, i0:i1] += sgn * d

    def sync(self):
        """update escape keep-outs after the occupancy of slots changed"""
        now = set()
        for gr in self.g:
            for net, s in gr.assign.items():
                now.add((gr.name, s))
        for key in self.occ - now:
            for kind in ('esc', 'escv'):
                self._add((key[0], key[1], kind), -1)
        for key in now - self.occ:
            gr = [g for g in self.g if g.name == key[0]][0]
            for kind in ('esc', 'escv'):
                k = (key[0], key[1], kind)
                if k not in self.parts:
                    self.parts[k] = self._esc(gr, key[1], kind == 'escv')
                self._add(k, +1)
        if now != self.occ:
            self.v += 1
        self.occ = now

    def _own(self, net):
        for gr in self.g:
            if net in gr.assign:
                return (gr.name, gr.assign[net])
        return None

    def key(self, net):
        return (self._own(net), self.v)

    def mask(self, net):
        own = self._own(net)
        blk = self.cnt.copy()
        if own:
            for kind in ('pad', 'esc'):
                for k, j0, j1, i0, i1, d in self.parts.get((own[0], own[1], kind), []):
                    blk[k, j0:j1, i0:i1] -= d
        return blk > 0

    def via_mask(self, net):
        """fine grid (any layer): a via of net may not be centred here"""
        own = self._own(net)
        blk = self.cntv.copy()
        if own:
            for kind in ('padv', 'escv'):
                for k, j0, j1, i0, i1, d in self.parts.get((own[0], own[1], kind), []):
                    blk[k, j0:j1, i0:i1] -= d
        return (blk > 0).any(axis=0)

    def _box_count(self, arr, kinds, net, j0, j1, i0, i1):
        """keep-out count inside the fine box [j0, j1) x [i0, i1) without the net's own slot"""
        blk = arr[:, j0:j1, i0:i1].copy(); own = self._own(net)
        if own:
            for kind in kinds:
                for k, a0, a1, b0, b1, d in self.parts.get((own[0], own[1], kind), []):
                    y0, y1, x0, x1 = max(a0, j0), min(a1, j1), max(b0, i0), min(b1, i1)
                    if y1 > y0 and x1 > x0:
                        blk[k, y0 - j0:y1 - j0, x0 - i0:x1 - i0] -= d[y0 - a0:y1 - a0, x0 - b0:x1 - b0]
        return blk

    def mask_box(self, net, j0, j1, i0, i1):
        """mask(net) inside the fine box [j0, j1) x [i0, i1) only (cheap: no full-window copy)"""
        return self._box_count(self.cnt, ('pad', 'esc'), net, j0, j1, i0, i1) > 0

    def via_mask_box(self, net, j0, j1, i0, i1):
        """via_mask(net) inside the fine box [j0, j1) x [i0, i1) only"""
        return (self._box_count(self.cntv, ('padv', 'escv'), net, j0, j1, i0, i1) > 0).any(axis=0)

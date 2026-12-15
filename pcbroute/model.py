# model.py : clearance fields for grid routing
#
# For every routing layer (plus one combined pseudo layer "_other" with all non-routing copper, used
# for through vias) the model keeps, on a fine grid, the distance to the nearest and second-nearest
# foreign copper and which net it belongs to. free() turns that into "a track of width w of net n
# may have its centreline here" using the netclass clearance of both nets. Drill holes are stored as
# circles inflated so that the hole clearance rule holds.
import math
import numpy as np
from matplotlib.path import Path
from scipy import ndimage
from numba import njit

BIG = 9.0
OTHER = '_other'


def segdist(X, Y, ax, ay, bx, by):
    dx, dy = bx - ax, by - ay
    L2 = dx * dx + dy * dy
    if L2 < 1e-18:
        return np.hypot(X - ax, Y - ay)
    t = np.clip(((X - ax) * dx + (Y - ay) * dy) / L2, 0, 1)
    return np.hypot(X - ax - t * dx, Y - ay - t * dy)


@njit(cache=True)
def _segdist_grid(xs, ys, ax, ay, bx, by):
    """distance from every grid point (ys x xs) to the segment a-b"""
    out = np.empty((ys.shape[0], xs.shape[0]))
    dx = bx - ax; dy = by - ay; L2 = dx * dx + dy * dy
    for j in range(ys.shape[0]):
        y = ys[j]
        for i in range(xs.shape[0]):
            x = xs[i]
            if L2 < 1e-18:
                t = 0.0
            else:
                t = ((x - ax) * dx + (y - ay) * dy) / L2
                t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
            ex = x - ax - t * dx; ey = y - ay - t * dy
            out[j, i] = math.sqrt(ex * ex + ey * ey)
    return out


@njit(cache=True)
def _free_grid(D1, N1, D2, N2, CL, n, c, h, M, edge, eneed, NKH, NKC):
    """Model._free fused with the board-edge test, in one pass: a track of half-width h on net n (clearance c)
    may have its centreline at a point; same arithmetic order as the numpy form, so the same answers.
    NKH / NKC: neck-down caps on the half width and the clearances at each point (BIG outside the regions)"""
    out = np.empty(D1.shape, np.bool_)
    for j in range(D1.shape[0]):
        for i in range(D1.shape[1]):
            if edge[j, i] < eneed:
                out[j, i] = False
                continue
            kh = NKH[j, i]; kc = NKC[j, i]
            hh = h if h < kh else kh
            cc = c if c < kc else kc
            b = N2[j, i]; cb = CL[b]
            cb = cb if cb < kc else kc
            ok2 = D2[j, i] >= (hh + (cc if cc > cb else cb)) + M
            a = N1[j, i]
            if a == n:
                out[j, i] = ok2
            else:
                ca = CL[a]
                ca = ca if ca < kc else kc
                out[j, i] = (D1[j, i] >= (hh + (cc if cc > ca else ca)) + M) and (b == n or ok2)
    return out


@njit(cache=True)
def _polydist_grid(xs, ys, P):
    """distance from every grid point to the polygon P (n x 2), 0 inside (even-odd rule)"""
    n = P.shape[0]
    out = np.empty((ys.shape[0], xs.shape[0]))
    for j in range(ys.shape[0]):
        y = ys[j]
        for i in range(xs.shape[0]):
            x = xs[i]; best = 1e18; ins = False
            for k in range(n):
                ax = P[k, 0]; ay = P[k, 1]; bx = P[(k + 1) % n, 0]; by = P[(k + 1) % n, 1]
                dx = bx - ax; dy = by - ay; L2 = dx * dx + dy * dy
                if L2 < 1e-18:
                    t = 0.0
                else:
                    t = ((x - ax) * dx + (y - ay) * dy) / L2
                    t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
                ex = x - ax - t * dx; ey = y - ay - t * dy
                d2 = ex * ex + ey * ey
                if d2 < best:
                    best = d2
                if (ay > y) != (by > y):
                    den = (by - ay) if by != ay else 1e-12
                    if x < (bx - ax) * (y - ay) / den + ax:
                        ins = not ins
            out[j, i] = 0.0 if ins else math.sqrt(best)
    return out


@njit(cache=True)
def _add_margin(first, owner, second, d, n, clearance, cap):
    # min(d - max(query, obstacle)) = min(min(d) - query, min(d - obstacle)).
    # F handles the first term. Keep the second term for stricter classes only,
    # with a runner-up from a different net so the owner can ignore itself.
    for j in range(d.shape[0]):
        for i in range(d.shape[1]):
            v = d[j, i] - min(clearance, cap[j, i])
            if owner[j, i] == n:
                first[j, i] = min(first[j, i], v)
            elif v < first[j, i]:
                second[j, i] = first[j, i]
                first[j, i] = v
                owner[j, i] = n
            elif v < second[j, i]:
                second[j, i] = v


class Model:
    def __init__(self, board, rules, layers, window, grid=0.05, via=(0.35, 0.2), zone_obstacles=(), margin=0.01,
                 skip=None):
        """board: dict from extract.py. layers: routing layers. window: (x0, y0, x1, y1) mm.
        zone_obstacles: zone names (or 'layer:<name>') whose outlines are solid obstacles.
        skip(shape, layer) -> True drops a board shape (ripped copper)."""
        self.b = board; self.R = rules; self.layers = list(layers); self.G = grid; self.FG = grid / 2
        self.via_dia, self.via_drill = via; self.M = margin
        self.X0, self.Y0, self.X1, self.Y1 = window
        self.NXF = int(round((self.X1 - self.X0) / self.FG)) + 1
        self.NYF = int(round((self.Y1 - self.Y0) / self.FG)) + 1
        self.xs = self.X0 + self.FG * np.arange(self.NXF)
        self.ys = self.Y0 + self.FG * np.arange(self.NYF)
        self.nets = ['<none>']; self.nid = {'<none>': 0}
        self.F = {}
        self.margins = {}
        for L in self.layers + [OTHER]:
            self.F[L] = [np.full((self.NYF, self.NXF), BIG, np.float32), np.zeros((self.NYF, self.NXF), np.int32),
                         np.full((self.NYF, self.NXF), BIG, np.float32), np.zeros((self.NYF, self.NXF), np.int32)]
        self.HO = np.full((self.NYF, self.NXF), BIG, np.float32)     # distance to the nearest hole edge, any net (hole to hole)
        # neck-down regions: caps on a track's half width and on the clearances at a centreline point (before the
        # shapes: a hole's inflation depends on the cap at each point)
        self.NKH = np.full((self.NYF, self.NXF), BIG, np.float32); self.NKC = np.full((self.NYF, self.NXF), BIG, np.float32)
        for r in getattr(rules, 'neck', None) or []:
            x0, y0, x1, y1 = r['box']
            jj = (self.ys >= y0) & (self.ys <= y1); ii = (self.xs >= x0) & (self.xs <= x1)
            sub = np.ix_(jj, ii)
            self.NKH[sub] = np.minimum(self.NKH[sub], r['w'] / 2); self.NKC[sub] = np.minimum(self.NKC[sub], r['c'])
        self.hole_layer = board['layers'][0]
        self.shapes = {L: [] for L in board['layers']}
        for L in board['layers']:
            for s in board['shapes'][L]:
                if skip is not None and skip(s, L):
                    continue
                self.add_shape(L, s)
        # zone outlines that tracks must keep out of: a separate field, vias may go through (the zone refills)
        self.FZ = {}
        zo = set(zone_obstacles)
        for z in board['zones']:
            for L in z['layers']:
                if L in self.F and (z['name'] in zo or ('layer:' + L) in zo):
                    for pts in z['pts']:
                        self.add_zone(L, {'k': 'poly', 'pts': pts, 'net': z['net'], 'ref': 'zone'})
        self.novia = np.zeros((self.NYF, self.NXF), bool)
        for z in board['keepouts']:
            for pts in z['pts']:
                if z['notracks']:
                    for L in z['layers']:
                        self.add_shape(L, {'k': 'poly', 'pts': pts, 'net': '__keepout__', 'ref': 'keepout'})
                if z['novias']:
                    # KiCad flags a via that touches the area, not only one centred in it: grow the area by a via radius
                    P = np.asarray(pts, np.float64).reshape(-1, 2); r = self.via_dia / 2 + self.M
                    jj = np.nonzero((self.ys >= P[:, 1].min() - r) & (self.ys <= P[:, 1].max() + r))[0]
                    ii = np.nonzero((self.xs >= P[:, 0].min() - r) & (self.xs <= P[:, 0].max() + r))[0]
                    if len(jj) and len(ii):
                        d = _polydist_grid(np.ascontiguousarray(self.xs[ii]), np.ascontiguousarray(self.ys[jj]), P)
                        self.novia[jj[0]:jj[-1] + 1, ii[0]:ii[-1] + 1] |= d < r
        # distance to the board outline (inside the board only)
        ins = np.zeros((self.NYF, self.NXF), bool)
        for pts in board['outline']:
            ins ^= self.inside(pts)
        self.edge = self._edge_field(ins, board['outline'])
        self._cl()

    def _edge_field(self, ins, outline):
        """distance to the board outline at each fine point inside the board (0 outside). The pixel distance
        transform is only good to about a cell; near the edge (where the clearance is decided) the distance to
        the outline segments is computed exactly."""
        e = (ndimage.distance_transform_edt(ins) * self.FG).astype(np.float32)
        band = ins & (e < self.R.edge_clearance + 1.0)
        if not band.any():
            return e
        jj, ii = np.nonzero(band)
        X = self.xs[ii]; Y = self.ys[jj]; d = np.full(X.shape, BIG)
        reach = self.R.edge_clearance + 1.0 + 2 * self.FG
        for pts in outline:
            for k in range(len(pts)):
                ax, ay = pts[k]; bx, by = pts[(k + 1) % len(pts)]
                if max(ax, bx) < self.X0 - reach or min(ax, bx) > self.X1 + reach or \
                        max(ay, by) < self.Y0 - reach or min(ay, by) > self.Y1 + reach:
                    continue
                d = np.minimum(d, segdist(X, Y, ax, ay, bx, by))
        e[jj, ii] = np.minimum(d, BIG).astype(np.float32)
        return e

    def edge_need(self, w):
        """the edge distance a centreline sample needs for copper of width w: the rule, the margin, and half a
        fine cell (copper between two samples can come that much closer than either sample)"""
        return self.R.edge_clearance + w / 2 + self.M + self.FG / 2

    # ---- grid helpers -------------------------------------------------
    def fi(self, x, y): return int(round((y - self.Y0) / self.FG)), int(round((x - self.X0) / self.FG))
    def cij(self, x, y): return int(round((y - self.Y0) / self.G)), int(round((x - self.X0) / self.G))
    def cxy(self, j, i): return self.X0 + self.G * i, self.Y0 + self.G * j
    def inside(self, pts):
        X, Y = np.meshgrid(self.xs, self.ys)
        return Path(pts).contains_points(np.c_[X.ravel(), Y.ravel()]).reshape(X.shape)

    def id(self, n):
        if n not in self.nid:
            if n.startswith('__resv__') and '|' in n:
                # an escape spot kept free for a ball's own net ('__resv__<ref>|<net>'): copper of that net as
                # far as clearances go, so the net itself may use the spot and every other net keeps away
                self.nid[n] = self.id(n.split('|', 1)[1])
                return self.nid[n]
            self.nid[n] = len(self.nets); self.nets.append(n)
        return self.nid[n]

    def _cl(self):
        self.CL = np.array([self.R.min_clearance] + [0.0 if n == '__keepout__' else self.R.clearance(n) for n in self.nets[1:]], np.float32)

    def win(self, x0, y0, x1, y1, m=0.8):
        i0 = max(0, int((x0 - m - self.X0) / self.FG)); i1 = min(self.NXF, int((x1 + m - self.X0) / self.FG) + 2)
        j0 = max(0, int((y0 - m - self.Y0) / self.FG)); j1 = min(self.NYF, int((y1 + m - self.Y0) / self.FG) + 2)
        return j0, j1, i0, i1

    def dist(self, s, j0, j1, i0, i1):
        X = self.xs[None, i0:i1]; Y = self.ys[j0:j1, None]
        if s['k'] == 'circ':
            return np.hypot(X - s['x'], Y - s['y']) - s['r']
        xs = np.ascontiguousarray(self.xs[i0:i1], np.float64); ys = np.ascontiguousarray(self.ys[j0:j1], np.float64)
        if s['k'] == 'seg':
            return _segdist_grid(xs, ys, float(s['a'][0]), float(s['a'][1]), float(s['b'][0]), float(s['b'][1])) - s['r']
        d = _polydist_grid(xs, ys, np.asarray(s['pts'], np.float64).reshape(-1, 2))
        return np.minimum(d, BIG)

    # ---- shapes -------------------------------------------------------
    def add_shape(self, L, s, keep=True):
        self.rev = getattr(self, 'rev', 0) + 1      # fields changed (freemask.py keeps masks per rev)
        if keep:
            self.shapes.setdefault(L, []).append(s)
        if L not in self.F and s.get('ref') in ('via', 'hole'):
            return          # through vias/holes are already in the fields of the routing layers
        F = self.F[L] if L in self.F else self.F[OTHER]
        hole_less = None             # (inflation, region clearance, class clearance): a hole by a neck-down region
        if s['k'] == 'circ' and s.get('ref') == 'hole' and L == self.hole_layer:
            j0, j1, i0, i1 = self.win(s['x'] - s['r'], s['y'] - s['r'], s['x'] + s['r'], s['y'] + s['r'])
            if j1 > j0 and i1 > i0:
                X = self.xs[None, i0:i1]; Y = self.ys[j0:j1, None]
                d = (np.hypot(X - s['x'], Y - s['y']) - s['r']).astype(np.float32)
                H = self.HO[j0:j1, i0:i1]; np.minimum(H, d, out=H)
        if s['k'] == 'circ':
            if s.get('ref') == 'hole':
                # hole clearance as an inflated radius (free() adds the class clearance on top)
                # Inside a neck-down region the added clearance is capped (at the region's), but hole
                # clearance is not a copper clearance and is never capped: inflate by the cap there.
                ca = self.R.clearance(s['net']); cmin = ca
                for r in getattr(self.R, 'neck', None) or []:
                    bx = r['box']; e = s['r'] + self.R.hole_clearance
                    if bx[0] - e <= s['x'] <= bx[2] + e and bx[1] - e <= s['y'] <= bx[3] + e:
                        cmin = min(cmin, r['c'])
                # a class clearance at least the hole clearance: the hole itself still is an obstacle (an NPTH hole
                # has no copper of its own that would stand in for it)
                infl = max(0.0, self.R.hole_clearance - cmin)
                if cmin < ca:
                    # the larger inflation only where the cap applies: at each point free() adds that point's
                    # (capped) clearance on top, so outside the region the class clearance plus the region's
                    # inflation would ask more than the hole clearance (and close gaps KiCad allows)
                    hole_less = (infl, cmin, ca)
                s = dict(s, r=s['r'] + infl)
            bb = (s['x'] - s['r'], s['y'] - s['r'], s['x'] + s['r'], s['y'] + s['r'])
        elif s['k'] == 'seg':
            bb = (min(s['a'][0], s['b'][0]) - s['r'], min(s['a'][1], s['b'][1]) - s['r'],
                  max(s['a'][0], s['b'][0]) + s['r'], max(s['a'][1], s['b'][1]) + s['r'])
        else:
            xs = [p[0] for p in s['pts']]; ys = [p[1] for p in s['pts']]; bb = (min(xs), min(ys), max(xs), max(ys))
        # a pad with its own clearance ('cl', larger than its net's class clearance): free() adds the larger of the
        # two nets' class clearances, so the shape is grown by what its own clearance asks more. At a point where a
        # neck-down region caps the clearances, grown by its own clearance less the cap: KiCad's DRC puts a pad's
        # local clearance before custom rules, so the region's rule does not lower it.
        own = s.get('cl') or 0.0
        if own:
            ca = self.R.clearance(s['net'])
            own = own if own > ca else 0.0
        if own:
            bb = (bb[0] - own, bb[1] - own, bb[2] + own, bb[3] + own)
        if bb[2] < self.X0 - 1 or bb[0] > self.X1 + 1 or bb[3] < self.Y0 - 1 or bb[1] > self.Y1 + 1:
            return
        j0, j1, i0, i1 = self.win(*bb)
        if j1 <= j0 or i1 <= i0:
            return
        d = self.dist(s, j0, j1, i0, i1).astype(np.float32); n = self.id(s['net'])
        if own:
            kc = np.minimum(self.NKC[j0:j1, i0:i1], np.float32(ca))
            d -= (np.float32(own) - kc).astype(np.float32)
        if hole_less is not None:
            infl, cmin, ca = hole_less
            kc = np.clip(self.NKC[j0:j1, i0:i1], np.float32(cmin), np.float32(ca))
            d += (np.float32(infl) - np.maximum(np.float32(0.0), np.float32(self.R.hole_clearance) - kc)).astype(np.float32)
        D1, N1, D2, N2 = (a[j0:j1, i0:i1] for a in F)
        clearance = self.R.clearance(self.nets[n])
        if clearance > self.R.min_clearance and self.nets[n] != '__keepout__':
            key = L if L in self.F else OTHER
            if key not in self.margins:
                self.margins[key] = (np.full_like(F[0], BIG), np.zeros_like(F[1]), np.full_like(F[0], BIG))
            sl = (slice(j0, j1), slice(i0, i1))
            _add_margin(*(a[sl] for a in self.margins[key]), d, n, np.float32(clearance), self.NKC[sl])
        same = N1 == n
        D1[same] = np.minimum(D1[same], d[same])
        nb = (~same) & (d < D1)
        D2[nb] = D1[nb]; N2[nb] = N1[nb]; D1[nb] = d[nb]; N1[nb] = n
        rest = (~same) & (~nb) & (d < D2) & (N2 != n)
        D2[rest] = d[rest]; N2[rest] = n
        same2 = (~same) & (~nb) & (N2 == n)
        D2[same2] = np.minimum(D2[same2], d[same2])

    def add_zone(self, L, s):
        self.rev = getattr(self, 'rev', 0) + 1
        if L not in self.FZ:
            self.FZ[L] = [np.full((self.NYF, self.NXF), BIG, np.float32), np.zeros((self.NYF, self.NXF), np.int32)]
        xs = [p[0] for p in s['pts']]; ys = [p[1] for p in s['pts']]
        j0, j1, i0, i1 = self.win(min(xs), min(ys), max(xs), max(ys))
        if j1 <= j0 or i1 <= i0:
            return
        d = self.dist(s, j0, j1, i0, i1).astype(np.float32); n = self.id(s['net'])
        D, N = (a[j0:j1, i0:i1] for a in self.FZ[L])
        nb = d < D
        D[nb] = d[nb]; N[nb] = n

    # ---- free space ---------------------------------------------------
    def apply_margin(self, ok, L, n, w, sl, via=False):
        if L in self.margins:
            first, owner, second = (a[sl] for a in self.margins[L])
            h = np.float32(w / 2) if via else np.minimum(np.float32(w / 2), self.NKH[sl])
            # Allow for subtraction rounding at exact clearance.
            ok &= np.where(owner == n, second, first) >= h + self.M - 1e-7
        return ok

    def _free(self, L, net, w):
        if self.CL.shape[0] != len(self.nets):
            self._cl()
        return self._free_e(L, net, w, -np.inf)

    def _free_e(self, L, net, w, eneed):
        if self.CL.shape[0] != len(self.nets):
            self._cl()
        D1, N1, D2, N2 = self.F[L]
        f4 = np.float32  # the fields and CL are float32 and numpy keeps python scalars weak: compute in float32 too
        ok = _free_grid(D1, N1, D2, N2, self.CL, self.id(net), f4(self.R.clearance(net)), f4(w / 2),
                        f4(self.M), self.edge, f4(eneed), self.NKH, self.NKC)
        return self.apply_margin(ok, L, self.id(net), w, Ellipsis)

    def free(self, L, net, w):
        """fine-grid mask: a track of width w on net may have its centreline here"""
        f = self._free_e(L, net, w, self.edge_need(w))
        if L in self.FZ:
            D, N = self.FZ[L]
            f &= (N == self.id(net)) | (D >= w / 2 + self.R.clearance(net) + self.M)
        return f

    def free_pts(self, L, net, w, J, I):
        """free(L, net, w) at the fine-grid points (J[k], I[k]) only (no whole-board mask); points outside the
        grid are not free"""
        J = np.asarray(J, np.int64); I = np.asarray(I, np.int64)
        ok = (J >= 0) & (J < self.NYF) & (I >= 0) & (I < self.NXF)
        out = np.zeros(len(J), bool)
        if not ok.any():
            return out
        sl = (J[ok], I[ok])
        f = self._free_sub(L, net, w, sl) & (self.edge[sl] >= self.edge_need(w))
        if L in self.FZ:
            D, N = self.FZ[L]
            f &= (N[sl] == self.id(net)) | (D[sl] >= w / 2 + self.R.clearance(net) + self.M)
        out[ok] = f
        return out

    def via_free(self, net):
        """fine-grid mask: a through via of net may be centred here"""
        ok = (self.edge >= self.edge_need(self.via_dia)) & ~self.novia
        if self.CL.shape[0] != len(self.nets):
            self._cl()
        if getattr(self, '_NKH_none', None) is None or self._NKH_none.shape != self.NKH.shape:
            self._NKH_none = np.full_like(self.NKH, BIG)
        f4 = np.float32
        for L in self.layers + [OTHER]:
            # a via keeps its full radius inside a neck-down region (only tracks narrow); the region's
            # clearance applies to it as to everything there (the exact check and KiCad's rule agree)
            D1, N1, D2, N2 = self.F[L]
            fv = _free_grid(D1, N1, D2, N2, self.CL, self.id(net), f4(self.R.clearance(net)), f4(self.via_dia / 2),
                            f4(self.M), self.edge, f4(-np.inf), self._NKH_none, self.NKC)
            self.apply_margin(fv, L, self.id(net), self.via_dia, Ellipsis, via=True)
            ok &= fv & self._hole_free(L, net, (slice(None), slice(None)))
        return ok & (self.HO >= self.via_drill / 2 + self.R.hole_to_hole + self.M)

    def _hole_free(self, L, net, sl, extra=0.0):
        """the drill keeps the hole clearance to foreign copper (netclass clearances don't apply to it)"""
        D1, N1, D2, N2 = (a[sl] for a in self.F[L])
        n = self.id(net); need = self.via_drill / 2 + self.R.hole_clearance + self.M + extra
        return np.where(N1 == n, D2 >= need, (D1 >= need) & ((N2 == n) | (D2 >= need)))

    def via_ok(self, x, y, net):
        """a via at exactly (x, y): the fields hold exact distances at the fine-grid points, and a distance
        changes by at most the step, so the nearest point's values less the offset to it are exact bounds"""
        j, i = self.fi(x, y)
        if not (0 <= j < self.NYF and 0 <= i < self.NXF):
            return False
        off = math.hypot(x - (self.X0 + self.FG * i), y - (self.Y0 + self.FG * j))
        if self.edge[j, i] < self.R.edge_clearance + self.via_dia / 2 + self.M + off or self.novia[j, i]:
            return False
        sl = (slice(j, j + 1), slice(i, i + 1))
        if (self.HO[sl] < self.via_drill / 2 + self.R.hole_to_hole + self.M + off).any():
            return False
        for L in self.layers + [OTHER]:
            sub = Model._free_sub(self, L, net, self.via_dia + 2 * off, sl, via=True) & self._hole_free(L, net, sl, off)
            if not sub.all():
                return False
        return True

    def _free_sub(self, L, net, w, sl, via=False):
        """_free at the points sl, with the neck-down caps: a track's half width and every clearance capped by
        the region's; a via (via=True) keeps its full radius"""
        if self.CL.shape[0] != len(self.nets):
            self._cl()
        D1, N1, D2, N2 = (a[sl] for a in self.F[L])
        n = self.id(net); c = self.R.clearance(net)
        kc = self.NKC[sl]; h = w / 2 if via else np.minimum(w / 2, self.NKH[sl])
        c = np.minimum(c, kc)
        need1 = h + np.maximum(c, np.minimum(self.CL[N1], kc)) + self.M
        need2 = h + np.maximum(c, np.minimum(self.CL[N2], kc)) + self.M
        ok = np.where(N1 == n, D2 >= need2, (D1 >= need1) & ((N2 == n) | (D2 >= need2)))
        return self.apply_margin(ok, L, n, w, sl, via)

    def add_route(self, net, segs, vias, dia=None, drill=None):
        """commit copper: segs [(L, (x,y), (x,y), w)], vias [(x,y)] (through)"""
        dia = dia or self.via_dia; drill = drill or self.via_drill
        for L, a, b, w in segs:
            self.add_shape(L, {'k': 'seg', 'a': list(a), 'b': list(b), 'r': w / 2, 'net': net, 'ref': 'new'})
        for x, y in vias:
            for L in self.b['layers']:
                self.add_shape(L, {'k': 'circ', 'x': x, 'y': y, 'r': dia / 2, 'net': net, 'ref': 'via'})
                self.add_shape(L, {'k': 'circ', 'x': x, 'y': y, 'r': drill / 2, 'net': net, 'ref': 'hole'})

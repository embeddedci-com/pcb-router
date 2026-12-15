# emaware.py : electrical awareness for the router (config key `electrical`): the closed-form models of
# emodel.py turned into routing costs, width choices and a per-net report.
#
#   classes      net classes with a target impedance (z0), a rise time (rise_ns: how fast an aggressor it is),
#                a crosstalk budget (xtalk: the fraction of an aggressor's swing a victim may pick up), a current
#                (current_a, IPC-2152 width at dt_c rise) and a return-path weight
#   widths       per layer: the z0 width over the layer's reference planes, at least the current's width
#   in the loop  (Router.net_cost) a net pays, per cell, for its crosstalk share near the nets it couples with:
#                as a victim of every routed net (their rise time, its budget), and as an aggressor of every
#                victim with a budget (its rise time, their budget). It pays for cells over a gap in its
#                reference plane, and for height over the plane (loop area), the faster its edges the more.
#                After each pass the nets over budget get a higher weight and are routed again (as PathFinder
#                does with overlaps): Router.run asks after_pass
#   report       per net: impedance per layer, worst crosstalk and its aggressor, R, return-path breaks, loop
#                area, current check (evaluate(); `pcb-router em-check` and report.md "Electrical")
#
# Search uses reference-zone outlines less fixed tracks. Post-route checks use KiCad's refilled polygons.
import math, re
from itertools import combinations
import numpy as np

from . import emodel as E

NS = 1e-9
DEFAULTS = {'default_rise_ns': 1.0, 'xtalk_weight': 1.0, 'detour_mm': 10.0, 'gap_cost': 8.0, 'transition_cost': 12.0, 'loop_weight': 2.0,
            'escalate': 1.5, 'patience': 8, 'stitch_mm': 1.0, 'cut_mm': 1.5, 'track_clearance': 0.2}


def settings(cfg):
    """the `electrical` config with defaults, or None when it is not set"""
    e = (cfg or {}).get('electrical')
    if not e:
        return None
    s = dict(DEFAULTS); s.update(e)
    s['classes'] = [dict(c) for c in e.get('classes', [])]
    for c in s['classes']:
        c.setdefault('name', c.get('netclass') or c.get('nets'))
    return s


class Classes:
    """net -> its electrical class (the first one whose `nets` regex or KiCad `netclass` matches)"""

    def __init__(self, s, rules=None):
        self.s = s; self.R = rules; self._c = {}
        self.rx = [(re.compile(c['nets']) if c.get('nets') else None, c) for c in s['classes']]

    def of(self, net):
        if net not in self._c:
            nc = None
            if self.R is not None:
                try:
                    nc = self.R.netclass(net)
                except Exception:
                    nc = None
            self._c[net] = next((c for rx, c in self.rx if (rx is not None and rx.search(net)) or
                                 (c.get('netclass') and c['netclass'] == nc)), None)
        return self._c[net]

    def pair(self, pseudo, p, n):
        """Match the centre line by its members, including anchored net regexes."""
        self._c[pseudo] = self.of(max((p, n), key=self.edge))

    def rise(self, net):
        """rise time (s) of net as an aggressor"""
        c = self.of(net)
        return (c.get('rise_ns') if c and c.get('rise_ns') else self.s['default_rise_ns']) * NS

    def budget(self, net):
        """crosstalk budget of net as a victim, None for no limit"""
        c = self.of(net)
        return c.get('xtalk') if c else None

    def edge(self, net):
        """how much a net's return path matters: 1 at 1 ns, more for faster edges, times the class's `return`"""
        c = self.of(net)
        w = c.get('return', 1.0) if c else 0.0
        return w * min(4.0, max(0.1, NS / self.rise(net)))


# ---- reference planes ---------------------------------------------------------------------------------------
def _raster(points, xs, ys):
    """Even-odd polygon fill. Count the lower endpoint of each edge only."""
    mask = np.zeros((len(ys), len(xs)), bool)
    if len(points) < 3:
        return mask
    x, y = points.T
    x1, y1 = np.roll(x, 1), np.roll(y, 1)
    for j, row in enumerate(ys):
        k = np.flatnonzero((y > row) != (y1 > row))
        cross = x[k] + (row - y[k]) * (x1[k] - x[k]) / (y1[k] - y[k])
        for lo, hi in np.searchsorted(xs, np.sort(cross)).reshape(-1, 2):
            mask[j, lo:hi] = True
    return mask


class Planes:
    """reference-plane coverage of every copper layer on a grid (origin x0, y0, cell g, ny x nx), and the
    line geometry (emodel.Line) of a track on each layer over its planes"""

    def __init__(self, board, stack, x0, y0, g, ny, nx, power, clearance=0.2):
        from matplotlib.path import Path
        self.stack = stack; self.x0, self.y0, self.g, self.ny, self.nx = x0, y0, g, ny, nx
        self.copper = [L for L in stack.copper if L in board['layers']] or list(board['layers'])
        xs = x0 + g * np.arange(nx); ys = y0 + g * np.arange(ny)
        self.filled = 'filled_zones' in board
        self._components = {}
        self.cov = {L: np.zeros((ny, nx), bool) for L in self.copper}
        self.netcov = {L: {} for L in self.copper}      # layer -> net -> coverage (for "same net" at a via)
        for z in board.get('filled_zones', board.get('zones', [])):
            if not z.get('net') or not power(z['net']):
                continue
            for L in z['layers']:
                if L not in self.cov:
                    continue
                for pts in z['pts']:
                    a = np.asarray(pts, float)
                    if len(a) < 3:
                        continue
                    i0 = max(0, int((a[:, 0].min() - x0) / g)); i1 = min(nx, int((a[:, 0].max() - x0) / g) + 2)
                    j0 = max(0, int((a[:, 1].min() - y0) / g)); j1 = min(ny, int((a[:, 1].max() - y0) / g) + 2)
                    if i1 <= i0 or j1 <= j0:
                        continue
                    if self.filled:
                        # KiCad fractures holes into the outline with doubled edges.
                        # Scan crossings once per row instead of testing every point
                        # against thousands of edges on a poured board.
                        m = _raster(a, xs[i0:i1], ys[j0:j1])
                        for hole in z.get('holes', []):
                            m &= ~_raster(np.asarray(hole, float), xs[i0:i1], ys[j0:j1])
                    else:
                        X, Y = np.meshgrid(xs[i0:i1], ys[j0:j1])
                        m = Path(a).contains_points(np.c_[X.ravel(), Y.ravel()]).reshape(X.shape)
                    self.cov[L][j0:j1, i0:i1] |= m
                    nc = self.netcov[L].setdefault(z['net'], np.zeros((ny, nx), bool))
                    nc[j0:j1, i0:i1] |= m
        if self.filled:
            # Keep the nominal references even when refill erased a whole plane.
            # Refill already includes tracks, clearances and keepouts.
            raw = dict(board, shapes={})
            del raw['filled_zones']
            self.planar = Planes(raw, stack, x0, y0, g, ny, nx, power, clearance).planar
            self._h = {}; self._line = {}
            self._antipads(board, power, clearance)
            return
        # other nets' tracks cut slots in a plane layer (a signal routed through a ground plane is a split)
        for L in self.copper:
            if not self.cov[L].any():
                continue
            cut = np.zeros((ny, nx), bool)
            for s in board['shapes'].get(L, []):
                if s.get('k') != 'seg' or power(s.get('net', '')):
                    continue
                _stamp_seg(cut, s['a'], s['b'], s['r'] + clearance, x0, y0, g)
            self.cov[L] &= ~cut
            for n in self.netcov[L]:
                self.netcov[L][n] &= ~cut
        self.planar = {L: bool(self.cov[L].mean() > 0.05) for L in self.copper}     # layers that hold a plane
        self._h = {}; self._line = {}

    def _antipads(self, board, power, clearance):
        """A signal via always clears its reference plane. Ignore just its local
        clearance hole if one continuous pour surrounds it on all sides."""
        from scipy.ndimage import label
        for sh in board['shapes'].get(self.copper[0], []):
            if sh.get('ref') != 'via' or power(sh.get('net', '')):
                continue
            j, i = self.ij(sh['x'], sh['y'])
            radius = (sh['r'] + clearance) / self.g
            r = int(math.ceil(radius)) + 2
            if j < r or i < r or j + r >= self.ny or i + r >= self.nx:
                continue
            sl = (slice(j-r, j+r+1), slice(i-r, i+r+1))
            y, x = np.ogrid[-r:r+1, -r:r+1]
            d = np.hypot(x, y)
            ring = (d >= radius + 1) & (d <= radius + 2)
            for L, nets in self.netcov.items():
                if not self.planar[L]:
                    continue
                for n, mask in nets.items():
                    if not mask[sl][ring].all():
                        continue
                    # Keep component ids from before we patch the antipad. Never
                    # join islands on opposite sides of a slot by filling a via.
                    key = L, n
                    if key not in self._components:
                        self._components[key] = label(mask)[0]
                    ids = self._components[key][sl]
                    group = ids[ring][0]
                    if group and (ids[ring] == group).all():
                        inside = (d < radius + 1) & (ids == 0)
                        ids[inside] = group
                        mask[sl][inside] = True
                        self.cov[L][sl][inside] = True

    def same_island(self, L, n, at, j, i):
        from scipy.ndimage import label
        key = L, n
        if key not in self._components:
            self._components[key] = label(self.netcov[L][n])[0]
        ids = self._components[key]
        return (ids[at] != 0) & (ids[j, i] == ids[at])

    def ij(self, x, y):
        return int(round((y - self.y0) / self.g)), int(round((x - self.x0) / self.g))

    def nominal(self, L):
        """(below, above): the plane layers next to L (one step away in the stack), else the nearest ones"""
        k = self.copper.index(L)
        dn = next((M for M in self.copper[k + 1:] if self.planar[M]), None)
        up = next((M for M in reversed(self.copper[:k]) if self.planar[M]), None)
        return dn, up

    def line(self, L, mask=True):
        """emodel.Line of a track on L over its nominal planes (the width / Z0 / coupling geometry)"""
        if L not in self._line:
            dn, up = self.nominal(L)
            st = self.stack; k = self.copper.index(L); outer = k in (0, len(self.copper) - 1)
            m = st.mask if (outer and mask) else None
            if dn and up and not outer:
                ln = E.Line(L, dn, up, st.gap(L, dn), st.gap(L, up), st.er_between(L, dn), st.er_between(L, up), st.t(L), None)
            elif dn or up:
                r = dn or up
                ln = E.Line(L, r, None, st.gap(L, r), 0.0, st.er_between(L, r), st.er_between(L, r), st.t(L), m)
            else:
                ln = E.Line(L, None, None, float('inf'), 0, 4.3, 4.3, st.t(L), m)
            self._line[L] = ln
        return self._line[L]

    def gap(self, L):
        """cells of L where the track has none of its nominal planes under / over it (a split or a gap)"""
        dn, up = self.nominal(L)
        refs = [M for M in (dn, up) if M]
        if not refs:
            return np.zeros((self.ny, self.nx), bool)
        out = np.ones((self.ny, self.nx), bool)
        for M in refs:
            out &= ~self.cov[M]
        return out

    def height(self, L):
        """per cell: dielectric height (mm) to the nearest layer that covers it (inf where none does)"""
        if L not in self._h:
            k = self.copper.index(L)
            H = np.full((self.ny, self.nx), np.inf)
            for M in self.copper:
                if M == L or not self.planar[M]:
                    continue
                h = self.stack.gap(L, M)
                H = np.where(self.cov[M] & (h < H), h, H)
            self._h[L] = H
        return self._h[L]

    def refnet(self, L, j, i):
        """the plane nets under / over a point of L: set of nets of its nearest covering layers"""
        out = set()
        dn, up = self.nominal(L)
        for M in (dn, up):
            if M and 0 <= j < self.ny and 0 <= i < self.nx:
                out |= {n for n, c in self.netcov[M].items() if c[j, i]}
        return out


def _stamp_seg(grid, a, b, r, x0, y0, g):
    """grid cells within r of segment a-b"""
    ny, nx = grid.shape
    xa, ya = a; xb, yb = b
    i0 = max(0, int((min(xa, xb) - r - x0) / g)); i1 = min(nx, int((max(xa, xb) + r - x0) / g) + 2)
    j0 = max(0, int((min(ya, yb) - r - y0) / g)); j1 = min(ny, int((max(ya, yb) + r - y0) / g) + 2)
    if i1 <= i0 or j1 <= j0:
        return
    X = x0 + g * np.arange(i0, i1)[None, :]; Y = y0 + g * np.arange(j0, j1)[:, None]
    dx, dy = xb - xa, yb - ya; l2 = dx * dx + dy * dy
    t = np.clip(((X - xa) * dx + (Y - ya) * dy) / l2, 0, 1) if l2 > 0 else np.zeros_like(X + Y)
    d2 = (X - xa - t * dx) ** 2 + (Y - ya - t * dy) ** 2
    grid[j0:j1, i0:i1] |= d2 <= r * r


# ---- widths -------------------------------------------------------------------------------------------------
def layer_widths(s, classes, planes_or_stack, net, layers):
    """{layer: width} for net from its class: the z0 width over each layer's planes, and at least the IPC-2152
    width of its current. {} when the class sets neither. planes_or_stack: Planes, or a Stackup (planes taken
    as every copper layer next to the track: what a board without zones in the json can do)"""
    c = classes.of(net)
    if not c or not (c.get('z0') or c.get('current_a')):
        return {}
    out = {}
    for L in layers:
        ln = _line_of(planes_or_stack, L)
        if ln is None:
            continue
        w = ln.width_for(c['z0']) if c.get('z0') and ln.kind != 'none' else 0.0
        if c.get('current_a'):
            w = max(w, E.ipc2152_width(c['current_a'], ln.t, c.get('dt_c', 10.0)))
        if w > 0:
            out[L] = round(w, 4)
    return out


def _line_of(p, L):
    if isinstance(p, Planes):
        return p.line(L) if L in p.copper else None
    st = p
    if L not in st.copper:
        return None
    k = st.copper.index(L); n = len(st.copper)
    dn = st.copper[k + 1] if k + 1 < n else None; up = st.copper[k - 1] if k > 0 else None
    if k in (0, n - 1):
        r = dn or up
        return E.Line(L, r, None, st.gap(L, r), 0, st.er_between(L, r), st.er_between(L, r), st.t(L), st.mask)
    return E.Line(L, dn, up, st.gap(L, dn), st.gap(L, up), st.er_between(L, dn), st.er_between(L, up), st.t(L))


# ---- coupling tables ----------------------------------------------------------------------------------------
class Tables:
    """per (layer, width): coupling as a function of the centre distance in grid cells (index 0 .. cut)"""

    def __init__(self, planes, g, cut_mm):
        self.p = planes; self.g = g; self.cut = max(2, int(math.ceil(cut_mm / g))); self._t = {}

    def get(self, L, w):
        k = (L, round(w, 3))
        if k not in self._t:
            ln = self.p.line(L)
            n = self.cut + 1
            kb = np.zeros(n); kf = np.zeros(n); xpm = np.zeros(n)
            if ln.kind != 'none':
                v = ln.v(w)
                for d in range(n):
                    dd = max(d * self.g, w + 0.03)       # closer than a clearance can't be legal: as at the clearance
                    kl, kc = ln.coupling(w, dd)
                    kb[d] = E.next_sat(kl, kc); kf[d] = (kc - kl) / 2
                    xpm[d] = E.xt_per_mm(ln, w, dd, NS)
                self._t[k] = (kb, kf, xpm, v)
            else:
                self._t[k] = (kb, kf, xpm, E.C0 * 1e3 / 2.0)
        return self._t[k]


def _edt(J, I, ny, nx, cut):
    """distance (cells) from the given cells, in their box grown by cut: (j0, i0, D) with D a float32 array"""
    from scipy.ndimage import distance_transform_edt
    j0 = max(0, int(J.min()) - cut); j1 = min(ny, int(J.max()) + cut + 1)
    i0 = max(0, int(I.min()) - cut); i1 = min(nx, int(I.max()) + cut + 1)
    m = np.ones((j1 - j0, i1 - i0), bool); m[J - j0, I - i0] = False
    return j0, i0, distance_transform_edt(m).astype(np.float32)


# ---- net geometry -------------------------------------------------------------------------------------------
class Geom:
    """a net's copper on a grid: per layer the cells it runs over with the track length each one stands for,
    its width per layer, and its vias as (j, i, layers touched)"""

    def __init__(self):
        self.cells = {}         # layer -> (J, I, DL) int64, int64, float64
        self.w = {}             # layer -> width
        self.vias = []          # (j, i, set of layers)

    @property
    def length(self):
        return float(sum(c[2].sum() for c in self.cells.values()))


def geom_from_path(path, layers, g, widths):
    """Geom of a router path: [(layer index, j, i)] on the router grid. A step's length goes to the cell it
    enters; a layer change at the same cell is a via"""
    G = Geom(); acc = {}
    for k, (L, j, i) in enumerate(path):
        dl = 0.0
        if k:
            pL, pj, pi = path[k - 1]
            if pL == L and max(abs(pj - j), abs(pi - i)) == 1:
                dl = g * (1.414 if (pj != j and pi != i) else 1.0)
            elif pL != L and (pj, pi) == (j, i):
                G.vias.append((j, i, {layers[pL], layers[L]}))
        acc.setdefault(layers[L], []).append((j, i, dl))
    for L, v in acc.items():
        a = np.array(v, float)
        G.cells[L] = (a[:, 0].astype(np.int64), a[:, 1].astype(np.int64), a[:, 2])
        G.w[L] = widths.get(L, 0.1)
    return G


def geoms_from_board(board, planes, nets=None, power=None):
    """Geom of every signal net's tracks and vias of a board json (extract.py), on the planes' grid"""
    out = {}
    g = planes.g; x0, y0 = planes.x0, planes.y0
    for L in planes.copper:
        acc = {}
        for s in board['shapes'].get(L, []):
            n = s.get('net', '')
            if s.get('k') != 'seg' or not n or (nets is not None and n not in nets) or (power and power(n)):
                continue
            (xa, ya), (xb, yb) = s['a'], s['b']
            ln = math.hypot(xb - xa, yb - ya)
            k = max(1, int(math.ceil(ln / (g / 2))))
            t = (np.arange(k) + 0.5) / k
            J = np.rint((ya + t * (yb - ya) - y0) / g).astype(np.int64); I = np.rint((xa + t * (xb - xa) - x0) / g).astype(np.int64)
            ok = (J >= 0) & (J < planes.ny) & (I >= 0) & (I < planes.nx)
            a = acc.setdefault(n, ([], [], [], []))
            a[0].append(J[ok]); a[1].append(I[ok]); a[2].append(np.full(int(ok.sum()), ln / k)); a[3].append((2 * s['r'], ln))
        for n, (J, I, D, W) in acc.items():
            G = out.setdefault(n, Geom())
            J = np.concatenate(J); I = np.concatenate(I); D = np.concatenate(D)
            # cells sampled twice: one entry, the lengths added
            key = J * planes.nx + I
            u, inv = np.unique(key, return_inverse=True)
            G.cells[L] = (u // planes.nx, u % planes.nx, np.bincount(inv, D))
            G.w[L] = sum(w * l for w, l in W) / max(1e-9, sum(l for _, l in W))      # length-weighted width
    L0 = planes.copper[0]
    for s in board['shapes'].get(L0, []):
        if s.get('k') == 'circ' and s.get('ref') == 'via' and s.get('net') in out:
            j, i = planes.ij(s['x'], s['y'])
            G = out[s['net']]
            # the layers the via joins: those where a track of the net reaches it (through vias span every
            # layer; the return current only changes planes between the layers the signal uses)
            r2 = (max(s.get('r', 0.15), g) / g + 1.5) ** 2
            ls = {L for L, (J, I, _) in G.cells.items() if (((J - j) ** 2 + (I - i) ** 2) <= r2).any()}
            G.vias.append((j, i, ls))
    return out


def ground_vias(board, planes, power):
    """Grid positions of fixed through vias, grouped by reference net."""
    out = {}
    for s in board['shapes'].get(planes.copper[0], []):
        n = s.get('net')
        if n and s.get('k') == 'circ' and s.get('ref') == 'via' and s.get('through', True) and power(n):
            j, i = planes.ij(s['x'], s['y'])
            if 0 <= j < planes.ny and 0 <= i < planes.nx:
                out.setdefault(n, []).append((j, i))
    return {n: np.asarray(v, np.int64) for n, v in out.items()}


def _returns(P, a, b, vias, at=None):
    """Possible return paths between two signal layers. Each needs coverage at the
    signal via on both sides. A shared physical plane needs no stitch (None)."""
    for x in filter(None, P.nominal(a)):
        for y in filter(None, P.nominal(b)):
            if x == y:
                yield P.cov[x], P.cov[y], None
                continue
            for n in P.netcov[x].keys() & P.netcov[y].keys() & vias.keys():
                u, v = P.netcov[x][n], P.netcov[y][n]
                j, i = vias[n].T
                ok = u[j, i] & v[j, i]
                if at is not None and P.filled and 0 <= at[0] < P.ny and 0 <= at[1] < P.nx:
                    ok &= P.same_island(x, n, at, j, i) & P.same_island(y, n, at, j, i)
                if ok.any():
                    yield u, v, vias[n][ok]


def transition_masks(P, layers, vias, stitch_mm):
    """One boolean grid per unordered layer pair, shared across classes and search boxes."""
    from scipy.ndimage import distance_transform_edt
    nl = len(layers)
    masks = np.ones((nl * (nl - 1) // 2, P.ny, P.nx), bool)
    for hi, a in enumerate(layers):
        for lo, b in enumerate(layers[:hi]):
            mask = masks[hi * (hi - 1) // 2 + lo]
            for u, v, points in _returns(P, a, b, vias):
                if points is None:
                    mask[u] = False
                else:
                    far = np.ones_like(mask)
                    far[tuple(points.T)] = False
                    mask[u & v & (distance_transform_edt(far) * P.g <= stitch_mm)] = False
    return masks


# ---- evaluation ---------------------------------------------------------------------------------------------
def crosstalk(geoms, planes, tables, classes, victims, cut):
    """worst crosstalk per victim: {net: {'next', 'fext', 'aggressor', 'coupled_mm', 'by': {aggressor: (next, fext, mm)}}}.
    Same-layer coupling only (a broadside neighbour across a plane is shielded; across no plane it is not
    counted yet). NEXT: the coupling over the run, saturating at v tr / 2; FEXT: its sum over the run / (v tr)"""
    ny, nx = planes.ny, planes.nx
    fields = {}         # (aggressor, layer) -> (j0, i0, D)

    def field(m, L):
        k = (m, L)
        if k not in fields:
            J, I, _ = geoms[m].cells[L]
            fields[k] = _edt(J, I, ny, nx, cut)
        return fields[k]
    out = {}
    for n in victims:
        gn = geoms.get(n)
        if gn is None:
            continue
        by = {}
        for L, (J, I, DL) in gn.cells.items():
            kb, kf, _, v = tables.get(L, gn.w[L])
            for m, gm in geoms.items():
                if m == n or L not in gm.cells:
                    continue
                Jm, Im, _ = gm.cells[L]
                # boxes apart by more than the cut: nothing to look up
                if Jm.min() - cut > J.max() or Jm.max() + cut < J.min() or Im.min() - cut > I.max() or Im.max() + cut < I.min():
                    continue
                j0, i0, D = field(m, L)
                jj = J - j0; ii = I - i0
                ok = (jj >= 0) & (jj < D.shape[0]) & (ii >= 0) & (ii < D.shape[1])
                if not ok.any():
                    continue
                d = D[jj[ok], ii[ok]]; dl = DL[ok]
                near = d <= cut
                if not near.any():
                    continue
                di = np.minimum(np.rint(d[near]).astype(np.int64), len(kb) - 1); dl = dl[near]
                tr = classes.rise(m)
                lsat = v * tr / 2
                nxt = min(float(kb[di].max()), float((kb[di] * dl).sum()) / lsat)
                fxt = float((kf[di] * dl).sum()) / (v * tr)
                a = by.setdefault(m, [0.0, 0.0, 0.0])
                a[0] += nxt; a[1] += fxt; a[2] += float(dl[d[near] <= 0.5 / planes.g].sum())     # parallel within 0.5 mm
        if by:
            worst = max(by, key=lambda m: max(by[m][0], abs(by[m][1])))
            out[n] = {'next': by[worst][0], 'fext': by[worst][1], 'aggressor': worst, 'coupled_mm': by[worst][2],
                      'by': {m: tuple(x) for m, x in by.items()}}
        else:
            out[n] = {'next': 0.0, 'fext': 0.0, 'aggressor': None, 'coupled_mm': 0.0, 'by': {}}
    return out


def return_score(breaks, settings, edge):
    """Fixed weights for comparing passes, independent of negotiation escalation."""
    return edge * sum(settings['transition_cost'] if b['kind'] == 'via' else settings['gap_cost'] * b['mm']
                      for b in breaks)


def return_path(geom, planes, gvias, stitch_mm):
    """return-path breaks and the loop-area estimate (mm^2) of one net:
    - gap: a run of cells with none of the layer's planes under it; the return current goes around it, which
      adds about (run length)^2 / 2 of loop area
    - a via without a shared reference plane or a compatible stitching via within
      stitch_mm: the return current finds the nearest one; the loop grows by that distance times the depth
    - along the track: length times the height over its plane"""
    breaks = []; area = 0.0; unref = 0.0
    for L, (J, I, DL) in geom.cells.items():
        H = planes.height(L)
        h = H[J, I]
        fin = np.isfinite(h)
        area += float((DL[fin] * h[fin]).sum())
        gp = planes.gap(L)[J, I]
        if gp.any():
            # runs of gap cells: neighbours on the grid in path order are not known for board geometry, so
            # cluster the gap cells (8-connected) and take each cluster's length
            from scipy.ndimage import label
            m = np.zeros((planes.ny, planes.nx), bool); m[J[gp], I[gp]] = True
            lab, k = label(m, structure=np.ones((3, 3)))
            ids = lab[J[gp], I[gp]]
            for c in range(1, k + 1):
                ln = float(DL[gp][ids == c].sum())
                if ln < 2 * planes.g:
                    continue
                jc, ic = int(np.median(J[gp][ids == c])), int(np.median(I[gp][ids == c]))
                breaks.append({'kind': 'gap', 'layer': L, 'mm': round(ln, 2),
                               'at': [round(planes.x0 + planes.g * ic, 2), round(planes.y0 + planes.g * jc, 2)]})
                area += ln * ln / 2; unref += ln
    if not any(planes.planar.values()):
        return breaks, area, unref
    layers_of = set(geom.cells)
    for j, i, ls in geom.vias:
        ls = ls or layers_of
        if len(ls) < 2:
            continue
        used = sorted(ls & set(planes.copper))
        if len(used) < 2:
            continue
        refs = [planes.refnet(L, j, i) for L in used]
        # A branched via needs continuity between every pair of attached layers.
        d = 0.0
        for a, b in combinations(used, 2):
            nearest = math.inf
            for u, v, points in _returns(planes, a, b, gvias, (j, i)):
                if not (0 <= j < planes.ny and 0 <= i < planes.nx and u[j, i] and v[j, i]):
                    continue
                if points is None:
                    nearest = 0.0
                    break
                nearest = min(nearest, float(np.sqrt(((points - [j, i]) ** 2).sum(1).min())) * planes.g)
            d = max(d, nearest)
        if d > stitch_mm:
            zs = [planes.stack.z(L) for L in ls if L in planes.copper]
            depth = max(zs) - min(zs) if zs else 0.0
            area += (d if math.isfinite(d) else 10.0) * depth
            breaks.append({'kind': 'via', 'layers': sorted(ls), 'stitch_mm': round(d, 2) if math.isfinite(d) else None,
                           'at': [round(planes.x0 + planes.g * i, 2), round(planes.y0 + planes.g * j, 2)],
                           'planes': sorted({n for r in refs for n in r})})
    return breaks, area, unref


def evaluate(geoms, planes, s, classes, nets=None, gvias=None, via_drill=0.2):
    """the per-net report: {net: {...}} for `nets` (default: the nets with a class)"""
    nets = [n for n in (nets if nets is not None else [n for n in geoms if classes.of(n)]) if n in geoms]
    tables = Tables(planes, planes.g, s['cut_mm'])
    cut = tables.cut
    xt = crosstalk(geoms, planes, tables, classes, nets, cut)
    gvias = {} if gvias is None else gvias
    out = {}
    for n in nets:
        G = geoms[n]; c = classes.of(n) or {}
        per = {}
        R = 0.0
        for L, (J, I, DL) in G.cells.items():
            ln = planes.line(L); w = G.w[L]
            z = ln.z0(w)[0] if ln.kind != 'none' else None
            per[L] = {'mm': round(float(DL.sum()), 2), 'w': round(w, 4), 'z0': round(z, 1) if z else None, 'kind': ln.kind}
            R += E.r_dc(float(DL.sum()), w, ln.t)
        if G.vias:
            R += len(G.vias) * E.r_via(planes.stack.thickness, via_drill)
        brk, area, unref = return_path(G, planes, gvias, s['stitch_mm'])
        x = xt.get(n, {})
        e = {'class': c.get('name'), 'length_mm': round(G.length, 2), 'layers': per, 'vias': len(G.vias),
             'r_mohm': round(R * 1e3, 1), 'xtalk_next': round(x.get('next', 0.0), 4), 'xtalk_fext': round(x.get('fext', 0.0), 4),
             'aggressor': x.get('aggressor'), 'coupled_mm': round(x.get('coupled_mm', 0.0), 2),
             'return_breaks': brk, 'unreferenced_mm': round(unref, 2), 'loop_mm2': round(area, 2)}
        zs = [v['z0'] for v in per.values() if v['z0'] and v['mm'] > 0.5]
        if c.get('z0') and zs:
            e['z0_target'] = c['z0']; e['z0_err'] = round(max(abs(z - c['z0']) / c['z0'] for z in zs), 3)
        if c.get('xtalk') is not None:
            e['xtalk_budget'] = c['xtalk']
            e['xtalk_over'] = max(e['xtalk_next'], abs(e['xtalk_fext'])) > c['xtalk']
        if c.get('current_a'):
            wmin = min(v['w'] for v in per.values()) if per else 0.0
            tmin = min(planes.line(L).t for L in per) if per else 0.035
            e['current_a'] = c['current_a']; e['current_max_a'] = round(E.ipc2152_current(wmin, tmin, c.get('dt_c', 10.0)), 3)
            e['current_ok'] = e['current_max_a'] >= c['current_a']
        out[n] = e
    return out


def report_lines(ev, limit=60):
    """the Electrical section of report.md"""
    if not ev:
        return ['No nets of an electrical class.']
    L = ['| net | class | len mm | Z0 (target) | worst xtalk (aggressor) | R mohm | return breaks | loop mm2 |',
         '|---|---|---|---|---|---|---|---|']
    order = sorted(ev, key=lambda n: (not ev[n].get('xtalk_over', False), -max(ev[n]['xtalk_next'], abs(ev[n]['xtalk_fext']))))
    for n in order[:limit]:
        e = ev[n]
        zs = sorted({v['z0'] for v in e['layers'].values() if v['z0']})
        z = '/'.join('%g' % x for x in zs) or '-'
        if e.get('z0_target'):
            z += ' (%g)' % e['z0_target']
        worst = max(e['xtalk_next'], abs(e['xtalk_fext']))
        x = '%.1f %%' % (100 * worst) + (' (%s)' % e['aggressor'].split('/')[-1] if e['aggressor'] else '')
        if e.get('xtalk_over'):
            x = '**%s > %g %%**' % (x, 100 * e['xtalk_budget'])
        br = len(e['return_breaks'])
        L.append('| %s | %s | %.1f | %s | %s | %.0f | %s | %.1f |' % (
            n, e['class'] or '', e['length_mm'], z, x, e['r_mohm'], br if br else '', e['loop_mm2']))
    if len(order) > limit:
        L.append('')
        L.append('%d more in electrical.json.' % (len(order) - limit))
    over = [n for n in ev if ev[n].get('xtalk_over')]
    cur = [n for n in ev if ev[n].get('current_ok') is False]
    L.append('')
    L.append('%d net%s over their crosstalk budget, %d with return-path breaks%s.' % (
        len(over), '' if len(over) == 1 else 's', sum(1 for n in ev if ev[n]['return_breaks']),
        (', %d too narrow for their current' % len(cur)) if cur else ''))
    return L


# ---- in the routing loop ------------------------------------------------------------------------------------
class Loop:
    """Router.net_cost and Router.em: the electrical costs of the nets being routed and the rip-up of the nets
    over their crosstalk budget after each pass"""

    def __init__(self, router, board, stack, s, classes, power, nets, fixed=None):
        """fixed: the copper of other nets that stays in this run ({'shapes': {layer: [shape]}}, the model's shapes:
        the board's tracks, earlier stages' results): aggressors and victims the nets being routed couple with"""
        r = self.r = router
        self.s = s; self.cl = classes; self.power = power
        copper = dict(board, shapes=fixed['shapes']) if fixed is not None else board
        self.planes = Planes(copper, stack, float(r.Xg[0, 0]), float(r.Yg[0, 0]), r.m.G, r.NY, r.NX, power, s['track_clearance'])
        self._copper = copper  # stage fanout may still add fixed return vias before A*
        self._breaks = None
        self.tables = Tables(self.planes, r.m.G, s['cut_mm']); self.cut = self.tables.cut
        self.nets = set(nets)
        self.fixed = {}             # net -> Geom of its fixed copper (only nets with an electrical class matter)
        if fixed is not None:
            want = {sh.get('net') for L, shp in fixed['shapes'].items() for sh in shp if sh.get('k') == 'seg'}
            want = {n for n in want if n and n not in self.nets and not power(n)
                    and (classes.budget(n) is not None or classes.edge(n) > 0)}
            if want:
                self.fixed = geoms_from_board(fixed, self.planes, want, power)
        self.victims = {n for n in nets if classes.budget(n) is not None}
        self.return_mult = {}
        self.mult = {}              # net -> escalation weight (grows while it stays over budget)
        self._static = {}           # net -> (nl, NY, NX) float32 or None
        self._f = {}                # (net, layer) -> (path object, j0, i0, xpm field) of a routed net
        self.best = None; self.since = 0; self.last = {}
        self.stats = {'over': [], 'passes': 0}

    def transition_cost(self, net, box):
        """Additive A* cost only on a layer change with a broken return path."""
        penalty = self.s['transition_cost'] * self.cl.edge(net) * self.return_mult.get(net, 1.0)
        if penalty <= 0 or self.power(net) or not any(self.planes.planar.values()):
            return None, 0.0
        if self._breaks is None:
            vias = ground_vias(self._copper, self.planes, self.power)
            self._breaks = transition_masks(self.planes, self.r.layers, vias, self.s['stitch_mm'])
        j0, j1, i0, i1 = box
        return self._breaks[:, j0:j1, i0:i1], penalty

    # static part: return path and loop area, per net (its class), on the router layers
    def static(self, n):
        if n not in self._static:
            e = self.cl.edge(n)
            if e <= 0:
                self._static[n] = None
            else:
                r = self.r; P = self.planes
                A = np.zeros((len(r.layers), r.NY, r.NX), np.float32)
                for k, L in enumerate(r.layers):
                    if L not in P.copper:
                        continue
                    A[k] += self.s['gap_cost'] * e * self.return_mult.get(n, 1.0) * P.gap(L)
                    H = P.height(L)
                    # loop area per length is the height over the plane (mm): loop_weight per mm of height per cell
                    A[k] += self.s['loop_weight'] * e * np.where(np.isfinite(H), H, 0.0)
                self._static[n] = A
        return self._static[n]

    def _xfield(self, m, L, k):
        """xpm field (crosstalk per mm per 1 ns of rise, by distance) around net m's cells on router layer k
        (a routed net's path, else its fixed copper)"""
        gf = self.fixed.get(m) if m not in self.r.paths else None
        p = gf if gf is not None else self.r.paths.get(m)
        key = (m, L)
        f = self._f.get(key)
        if f is not None and f[0] is p:
            return f
        if gf is not None:
            c = gf.cells.get(L)
            a = np.zeros((0, 3), np.int64) if c is None else np.stack([np.full(len(c[0]), k), c[0], c[1]], 1)
        else:
            a = np.asarray(p, np.int64).reshape(-1, 3)
            a = a[a[:, 0] == k]
        if len(a) == 0:
            f = (p, 0, 0, None)
        else:
            j0, i0, D = _edt(a[:, 1], a[:, 2], self.r.NY, self.r.NX, self.cut)
            w = gf.w.get(L) if gf is not None else self.r.netwl.get(m, {}).get(L) or self.r.netw.get(m)
            _, _, xpm, _ = self.tables.get(L, w or 0.1)
            X = xpm[np.minimum(np.rint(D).astype(np.int64), len(xpm) - 1)].astype(np.float32)
            X[D > self.cut] = 0
            f = (p, j0, i0, X)
        self._f[key] = f
        return f

    def cost(self, net, box):
        """extra cost per cell (added to the history term) of net inside the box, or None"""
        j0, j1, i0, i1 = box
        st = self.static(net)
        bn = self.cl.budget(net); trn = self.cl.rise(net)
        K = self.s['xtalk_weight'] * self.s['detour_mm']
        out = None
        if st is not None:
            out = st[:, j0:j1, i0:i1].copy()
        others = [m for m, p in self.r.paths.items() if p] + [m for m in self.fixed if m not in self.r.paths]
        for m in others:
            if m == net or self.power(m):
                continue
            bm = self.cl.budget(m)
            sc = 0.0
            if bn is not None:          # net as the victim of m
                sc += self.mult.get(net, 1.0) * (NS / self.cl.rise(m)) / bn
            if bm is not None:          # net as the aggressor of m
                sc += self.mult.get(m, 1.0) * (NS / trn) / bm
            if sc <= 0:
                continue
            for k, L in enumerate(self.r.layers):
                _, fj, fi, X = self._xfield(m, L, k)
                if X is None:
                    continue
                a0, a1 = max(j0, fj), min(j1, fj + X.shape[0]); b0, b1 = max(i0, fi), min(i1, fi + X.shape[1])
                if a1 <= a0 or b1 <= b0:
                    continue
                if out is None:
                    out = np.zeros((len(self.r.layers), j1 - j0, i1 - i0), np.float32)
                out[k, a0 - j0:a1 - j0, b0 - i0:b1 - i0] += (K * sc) * X[a0 - fj:a1 - fj, b0 - fi:b1 - fi]
        return out

    def geoms(self):
        r = self.r
        return {n: geom_from_path(p, r.layers, r.m.G, r.netwl.get(n) or {L: r.netw.get(n, 0.1) for L in r.layers})
                for n, p in r.paths.items() if p and not self.power(n)}

    def after_pass(self, r, it, *, rank_only=False):
        """Retry broken return paths and over-budget victims with their worst aggressors.
        Ranking a restored result must not change weights or pass statistics."""
        G = self.geoms()
        redo = set()
        score = 0.0
        if any(self.planes.planar.values()):
            vias = ground_vias(self._copper, self.planes, self.power)
            for n, geom in G.items():
                if not self.cl.edge(n):
                    continue
                breaks, _, _ = return_path(geom, self.planes, vias, self.s['stitch_mm'])
                cost = return_score(breaks, self.s, self.cl.edge(n))
                if cost:
                    score += cost
                    redo.add(n)
                    if not rank_only:
                        self.return_mult[n] = min(64.0, self.return_mult.get(n, 1.0) * self.s['escalate'])
                        self._static.pop(n, None)
        # the fixed copper couples too: a victim next to a fixed aggressor is over budget all the same (only the
        # victim can move), and a fixed victim makes the routed net its aggressor
        G.update({m: g for m, g in self.fixed.items() if m not in G})
        fv = {m for m in self.fixed if self.cl.budget(m) is not None}
        xt = crosstalk(G, self.planes, self.tables, self.cl, [n for n in self.victims | fv if n in G], self.cut)
        over = {}
        for n, x in xt.items():
            b = self.cl.budget(n)
            worst = max(x['next'], abs(x['fext']))
            if worst > b:
                over[n] = (worst / b, x['aggressor'])
        for n, (ratio, agg) in list(over.items()):
            if n not in self.nets and agg not in self.nets:
                del over[n]; continue           # fixed against fixed: nothing this run can change
            if not rank_only:
                self.mult[n] = min(64.0, self.mult.get(n, 1.0) * self.s['escalate'])
            redo |= {x for x in (n, agg) if x in self.nets}
        if not rank_only:
            self.stats['passes'] += 1
            self.last = xt
            self.stats['over'].append(len(over))
        score += sum(min(10.0, ratio) for ratio, _ in over.values())
        return redo, score


# ---- a whole board ------------------------------------------------------------------------------------------
def check_board(board, stack, s, rules=None, nets=None, grid=0.05, via_drill=0.2):
    """the per-net electrical report of a board json (extract.py): the nets of an electrical class, plus the
    nets matching the regex `nets`. -> {'stackup': [...], 'planes': {...}, 'nets': {net: report}}"""
    from .nets import is_power
    xs = [p[0] for o in board.get('outline') or [] for p in o]; ys = [p[1] for o in board.get('outline') or [] for p in o]
    if not xs:
        pts = [s_['a'] for L in board['shapes'] for s_ in board['shapes'][L] if s_.get('k') == 'seg']
        xs = [p[0] for p in pts]; ys = [p[1] for p in pts]
    x0, y0 = min(xs) - 1, min(ys) - 1
    P = Planes(board, stack, x0, y0, grid, int((max(ys) + 1 - y0) / grid) + 1, int((max(xs) + 1 - x0) / grid) + 1,
               is_power, s['track_clearance'])
    cl = Classes(s, rules)
    G = geoms_from_board(board, P, power=is_power)
    want = [n for n in G if cl.of(n)]
    if nets:
        rx = re.compile(nets)
        want += [n for n in G if rx.search(n) and n not in want]
    ev = evaluate(G, P, s, cl, nets=want, gvias=ground_vias(board, P, is_power), via_drill=via_drill)
    score = sum(return_score(v['return_breaks'], s, cl.edge(n)) for n, v in ev.items())
    lines = {}
    for L in P.copper:
        ln = P.line(L)
        lines[L] = {'kind': ln.kind, 'below': ln.below, 'above': ln.above, 'h_mm': round(ln.h, 4) if math.isfinite(ln.h) else None,
                    'planar': P.planar[L]}
    return {'return_score': score, 'reference_source': 'refilled' if P.filled else 'outlines',
            'stackup': {'source': stack.source, 'thickness_mm': round(stack.thickness, 3), 'layers': lines}, 'nets': ev}


def check_lines(res, limit=60):
    """text of check_board's result: the stack-up's lines, then the per-net table"""
    out = ['Stack-up (%s, %.3f mm):' % (res['stackup']['source'], res['stackup']['thickness_mm'])]
    for L, v in res['stackup']['layers'].items():
        out.append('  %-8s %-10s %s%s' % (L, v['kind'], ('h %.3f mm over %s' % (v['h_mm'], '/'.join(x for x in (v['below'], v['above']) if x)))
                                           if v['h_mm'] else '', '  (plane layer)' if v['planar'] else ''))
    out.append('')
    return out + report_lines(res['nets'], limit)

# router.py : negotiated-congestion (PathFinder) grid router on a Model
import math, collections, time, random, hashlib, json, os, glob
from collections.abc import Mapping
import numpy as np
from .native import astar as _astar, reach as _reach, NATIVE
from .viamask import via_free_coarse
from .components import labels as _labels, connected as _connected
from .freemask import FreeMasks

_CODE = None


def _code_key():
    """a hash of the package's code: failure-cache keys from another version of the search are not trusted"""
    global _CODE
    if _CODE is None:
        h = hashlib.sha1(); d = os.path.dirname(os.path.abspath(__file__))
        for f in sorted(os.listdir(d)):
            if f.endswith('.py'):
                h.update(f.encode()); h.update(open(os.path.join(d, f), 'rb').read())
        _CODE = h.hexdigest()
    return _CODE

_EMPTY = np.zeros(0, np.int64)


def _sorted_unique(a):
    """np.unique(a) for an int array: sort and drop repeats (twice as fast as np.unique's hash path here)"""
    a = np.sort(a)
    if len(a) < 2:
        return a
    keep = np.empty(len(a), bool); keep[0] = True
    np.not_equal(a[1:], a[:-1], out=keep[1:])
    return a[keep]


class _LRU:
    """byte-bounded least-recently-used cache of numpy arrays (or tuples of them)"""

    def __init__(self, mb):
        self.d = collections.OrderedDict(); self.cap = int(mb * 2 ** 20); self.bytes = 0

    @staticmethod
    def _size(v):
        return sum(a.nbytes for a in v if a is not None) if isinstance(v, tuple) else v.nbytes

    def get(self, k):
        v = self.d.get(k)
        if v is not None:
            self.d.move_to_end(k)
        return v

    def put(self, k, v):
        if k in self.d:
            self.bytes -= self._size(self.d.pop(k))
        self.d[k] = v; self.bytes += self._size(v)
        while self.bytes > self.cap and len(self.d) > 1:
            self.bytes -= self._size(self.d.popitem(last=False)[1])

    def clear(self):
        self.d.clear(); self.bytes = 0

    def __len__(self):
        return len(self.d)


class _Stamps(Mapping):
    """read-only view net -> set of (layer, j, i) cells of its clearance stamp (kept as flat indices)"""

    def __init__(self, r):
        self.r = r

    def __getitem__(self, net):
        f = self.r._sflat[net]
        L, rem = np.divmod(f, self.r.NY * self.r.NX); j, i = np.divmod(rem, self.r.NX)
        return set(zip(L.tolist(), j.tolist(), i.tolist()))

    def __iter__(self):
        return iter(self.r._sflat)

    def __len__(self):
        return len(self.r._sflat)


class Router:
    # bounded A*: search inside the terminals' box plus max(box_mm, box_frac * span), widened to the
    # whole window when that fails (box_mm None: always the whole window)
    box_mm = 3.0; box_frac = 0.1; box_q = 16; box_full_frac = 0.6
    cache_mb = 128           # base free masks per (net, box), bit-packed; combined masks (one byte per point) get half of that

    def __init__(self, model, window, layers, layer_cost=None, turn=0.35):
        self.m = model; self.layers = list(layers); self.turn = turn
        self.li = {L: k for k, L in enumerate(self.layers)}
        x0, y0, x1, y1 = window
        self.cj0, self.ci0 = model.cij(x0, y0); cj1, ci1 = model.cij(x1, y1)
        self.cj0 = max(0, self.cj0); self.ci0 = max(0, self.ci0)
        cj1 = min(cj1, (model.NYF - 1) // 2); ci1 = min(ci1, (model.NXF - 1) // 2)
        self.NY = cj1 - self.cj0 + 1; self.NX = ci1 - self.ci0 + 1
        self.FH, self.FW = 2 * self.NY + 1, 2 * self.NX + 1
        nl = len(self.layers)
        self.U = np.zeros((nl, self.NY, self.NX), np.float32)
        self.H = np.zeros((nl, self.NY, self.NX), np.float32)      # congestion history
        self.B = np.zeros((nl, self.NY, self.NX), np.float32)      # static cost (regions)
        self.Hc = self.H + self.B
        lc = layer_cost or {}
        self.LF = np.array([lc.get(L, 1.0) for L in self.layers], np.float64)
        self.DM = np.ones((nl, 8), np.float64)       # direction cost per layer (set_layer_dirs)
        self.netw = {}; self.netlay = {}; self.netvia = {}; self.viacost = 6.0
        self.netwl = {}              # net -> {layer: width} (set_net layer_widths)
        self._ck = {}
        self.astar_w = 1.5          # weighted A* (stage key astar_weight)
        self.hard_at = 1e3          # from this present cost on, other nets' cells are walls (no search through them)
        self.novia = np.zeros((self.NY, self.NX), bool)
        self.own_cost = {}           # net -> (cells (n, 3), costs): static cost (in B) this net doesn't pay (its own via spots)
        self.net_forbid = {}         # net -> (fine (nl, FH, FW) bool, coarse via (NY, NX) bool): layout-rule keep-outs
        self.net_extra = {}          # net -> (nl, NY, NX) float32: layout-rule cost on top of Hc (set_net_rules)
        self.net_cost = None         # net_cost(net, box) -> (nl, box h, box w) float32 extra cost per cell, or None
        self.em = None               # em.after_pass(router, it) -> (nets to route again, score): electrical checks (emaware.Loop)
        self.block = None            # object with key(net) and mask(net) -> bool (nl, FH, FW) extra keep-outs
        #                              (optional mask_box / via_mask_box(net, j0, j1, i0, i1): the same inside a fine box)
        self.paths = {}; self._sflat = {}; self._bkey = {}; self._grow = {}
        self._pc = {}                # net -> (path list, flat cell indices, length): passes rescore unchanged paths
        self._fb = {}                # kept for callers that look at its size; masks live in the LRUs below
        self._base = _LRU(self.cache_mb); self._comb = _LRU(self.cache_mb / 2); self._discs = {}; self._nofit = set()
        self._lab = _LRU(self.cache_mb / 2)     # components of the box masks (components.py), same keys as _comb
        self._boxfail = set()                   # mask keys of soft box searches that found nothing
        self._fm = FreeMasks(model)             # free() of nets of one class from a shared mask (freemask.py)
        self.iters = 0; self.anneal_until = None; self.escalations = 0
        self.stats = collections.Counter(); self._failed = set()
        self.known = {}; self.found = {}     # across runs: net -> content keys of failed routes (load_cache / save_cache)
        yy = model.Y0 + model.G * (np.arange(self.NY) + self.cj0); xx = model.X0 + model.G * (np.arange(self.NX) + self.ci0)
        self.Xg, self.Yg = np.meshgrid(xx, yy)

    @property
    def stamps(self):
        return _Stamps(self)

    # ---- configuration ----------------------------------------------------
    def set_net(self, net, width=None, layers=None, vias=False, layer_widths=None):
        """layer_widths {layer: w}: a width per layer (controlled impedance); the stamps use the widest"""
        if layers is not None and not layers:
            raise ValueError('no allowed layers for %s' % net)
        self.netw[net] = width or self.m.R.width(net)
        if layer_widths:
            self.netwl[net] = dict(layer_widths)
            self.netw[net] = max([self.netw[net]] + [v for L, v in layer_widths.items() if L in (layers or self.layers)])
        else:
            self.netwl.pop(net, None)
        self.netlay[net] = set(layers or self.layers)
        self.netvia[net] = bool(vias)

    def _geom_fine(self, g):
        """fine (FH, FW) bool: the router's fine points inside the shapely geometry g"""
        import shapely
        m = self.m
        xs = m.xs[2 * self.ci0:2 * self.ci0 + self.FW]; ys = m.ys[2 * self.cj0:2 * self.cj0 + self.FH]
        out = np.zeros((self.FH, self.FW), bool)
        if g.is_empty:
            return out
        x0, y0, x1, y1 = g.bounds
        i0, i1 = np.searchsorted(xs, x0), np.searchsorted(xs, x1, 'right')
        j0, j1 = np.searchsorted(ys, y0), np.searchsorted(ys, y1, 'right')
        if i1 <= i0 or j1 <= j0:
            return out
        X, Y = np.meshgrid(xs[i0:i1], ys[j0:j1])
        shapely.prepare(g)
        out[j0:j1, i0:i1] = shapely.contains_xy(g, X, Y)
        return out

    def set_net_rules(self, rules):
        """layout rules (layoutrules.router_rules): {net: [(layers, geometry, cost or None)]}. None: a keep-out (no
        track on those layers, no via anywhere in it); a cost: that much extra per cell. Nets with the same rules share
        their masks"""
        shared = {}; geo = {}
        for net, rs in rules.items():
            key = tuple(sorted((tuple(L), id(g), c) for L, g, c in rs))
            if key not in shared:
                FB = None; VM = None; EX = None
                for L, g, c in rs:
                    if id(g) not in geo:
                        geo[id(g)] = self._geom_fine(g)
                    f = geo[id(g)]
                    ks = [self.li[x] for x in L if x in self.li]
                    if not ks:
                        continue
                    if c is None:
                        if FB is None:
                            FB = np.zeros((len(self.layers), self.FH, self.FW), bool); VM = np.zeros((self.NY, self.NX), bool)
                        for k in ks:
                            FB[k] |= f
                        VM |= f[0:2 * self.NY:2, 0:2 * self.NX:2]
                    else:
                        if EX is None:
                            EX = np.zeros((len(self.layers), self.NY, self.NX), np.float32)
                        for k in ks:
                            EX[k][f[0:2 * self.NY:2, 0:2 * self.NX:2]] += c
                shared[key] = (FB, VM, EX)
            FB, VM, EX = shared[key]
            if FB is not None:
                self.net_forbid[net] = (FB, VM)
            if EX is not None:
                self.net_extra[net] = EX
        self.clear_cache()

    def poly_mask(self, pts):
        from matplotlib.path import Path
        return Path(pts).contains_points(np.c_[self.Xg.ravel(), self.Yg.ravel()]).reshape(self.Xg.shape)

    def add_cost(self, mask, cost, layers=None):
        for L in (layers or self.layers):
            self.B[self.li[L]][mask] += cost
        self.Hc = self.H + self.B

    # ---- caches across runs -------------------------------------------------
    cache_dir = None

    def content_key(self, net, terms):
        """a hash of everything that decides whether net can be routed at all: its free space and via mask
        over the whole window (the obstacles), its terminals, width, layers and via setting. Equal keys
        mean the same answer, so a failure stays valid across runs, stages and processes."""
        usev = bool(self.netvia.get(net, False))
        arr, vm = self.masks(net, self.full, usev)
        h = hashlib.sha1(_code_key().encode())       # another search code may find what this one could not
        h.update(np.packbits(np.asarray(arr, bool)).tobytes())
        if usev:
            h.update(np.packbits(np.asarray(vm, bool)).tobytes())
        for t in terms:
            h.update(self.idx(t).tobytes()); h.update(b'|')
        h.update(repr((self.netw.get(net), sorted(self.netwl.get(net, {}).items()), sorted(self.netlay.get(net, self.layers)), usev, self.cj0, self.ci0, self.NY, self.NX,
                       self.m.G)).encode())
        return h.hexdigest()

    def load_cache(self, d):
        """failed-route keys from earlier runs (every nofit_*.json in d)"""
        self.cache_dir = d
        for f in glob.glob(os.path.join(d, 'nofit_*.json')):
            try:
                for n, ks in json.load(open(f)).items():
                    self.known.setdefault(n, set()).update(ks)
            except Exception:
                pass

    def save_cache(self, tag):
        if not self.cache_dir or not self.found:
            return
        os.makedirs(self.cache_dir, exist_ok=True)
        f = os.path.join(self.cache_dir, 'nofit_%s.json' % ''.join(c if c.isalnum() or c in '-_' else '_' for c in tag))
        old = {}
        if os.path.exists(f):
            try:
                old = json.load(open(f))
            except Exception:
                old = {}
        for n, ks in self.found.items():
            prev = old.get(n, [])
            old[n] = (prev + sorted(ks - set(prev)))[-50:]           # the newest 50
        tmp = f + '.%d' % os.getpid()
        json.dump(old, open(tmp, 'w')); os.replace(tmp, f)

    def load_history(self, f):
        """congestion history of an earlier run of the same stage as a warm start (costs only: never changes
        what is legal). Used only when the window matches."""
        try:
            z = np.load(f)
            if tuple(z['win']) == (self.cj0, self.ci0, self.NY, self.NX) and z['H'].shape == self.H.shape:
                self.H = z['H'].astype(np.float32) * float(z['decay']) if 'decay' in z else z['H'].astype(np.float32)
                self.Hc = self.H + self.B
                return True
        except Exception:
            pass
        return False

    def save_history(self, f, decay=0.5):
        os.makedirs(os.path.dirname(f), exist_ok=True)
        tmp = f + '.%d.npz' % os.getpid()
        np.savez_compressed(tmp, H=self.H.astype(np.float16), win=np.array([self.cj0, self.ci0, self.NY, self.NX]), decay=decay)
        os.replace(tmp, f)

    def clear_cache(self):
        self._fb.clear(); self._base.clear(); self._comb.clear(); self._lab.clear(); self._nofit.clear()

    # ---- masks ----------------------------------------------------------
    @property
    def full(self):
        return (0, self.NY, 0, self.NX)

    def _base_masks(self, net, box, usev):
        """model free space of net inside the coarse box (j0, j1, i0, i1): fine (nl, 2nj+1, 2ni+1) uint8 and,
        for via nets, coarse (nj, ni) via mask. Independent of the slot keep-outs, so it survives swaps."""
        j0, j1, i0, i1 = box
        w = self.netw.get(net) or self.m.R.width(net)
        wl = self.netwl.get(net, {})
        lay = frozenset(self.netlay.get(net, self.layers))
        key = (net, box, lay, w, tuple(sorted(wl.items())))
        v = self._base.get(key)
        fj0, fi0 = 2 * (self.cj0 + j0), 2 * (self.ci0 + i0)
        fh, fw = 2 * (j1 - j0) + 1, 2 * (i1 - i0) + 1
        if v is not None and (v[1] is not None or not usev):
            return np.unpackbits(v[0], axis=-1, count=fw), v[1]
        if v is not None:
            arr = np.unpackbits(v[0], axis=-1, count=fw)
        else:
            self.stats['mask_builds'] += 1
            arr = np.zeros((len(self.layers), fh, fw), np.uint8)
            mv, oj, oi = self._model_view(fj0, fh, fi0, fw)
            for k, L in enumerate(self.layers):
                if L not in lay:
                    continue
                f = self._fm.free(L, net, wl.get(L, w), fj0, fh, fi0, fw) if self._fm.usable() else None
                if f is None:
                    f = mv.free(L, net, wl.get(L, w))[oj:oj + fh, oi:oi + fw]
                arr[k, :f.shape[0], :f.shape[1]] = f
            nf = self.net_forbid.get(net)
            if nf is not None:
                blk = nf[0][:, 2 * j0:2 * j0 + fh, 2 * i0:2 * i0 + fw]
                arr[:, :blk.shape[1], :blk.shape[2]][blk] = 0
        vm = None
        if usev:
            nj, ni = j1 - j0, i1 - i0
            mv, oj, oi = self._model_view(fj0, fh, fi0, fw)
            vv = via_free_coarse(mv, net, oj, nj, oi, ni)       # mv.via_free(net)[oj:oj + 2 nj:2, oi:oi + 2 ni:2]
            vm = np.zeros((nj, ni), bool); vm[:vv.shape[0], :vv.shape[1]] = vv
            vm &= ~self.novia[j0:j1, i0:i1]
            nf = self.net_forbid.get(net)
            if nf is not None:
                vm &= ~nf[1][j0:j1, i0:i1]
        self._base.put(key, (v[0] if v is not None else np.packbits(arr, axis=-1), vm))     # 1 bit per point
        return arr, vm

    def _model_view(self, fj0, fh, fi0, fw):
        """the model restricted to a fine-grid box, so free() / via_free() cost the box and not the board:
        a shallow copy of the Model whose per-point fields are views of the box (falls back to the model
        itself for the whole window or when the fields don't look as expected). -> (model, j offset, i offset)"""
        m = self.m
        if fh * fw >= 0.5 * m.NYF * m.NXF:
            return m, fj0, fi0
        try:
            sl = (slice(fj0, fj0 + fh), slice(fi0, fi0 + fw))
            mv = object.__new__(type(m)); mv.__dict__.update(m.__dict__)
            mv.F = {L: [a[sl] for a in arrs] for L, arrs in m.F.items()}
            mv.margins = {L: [a[sl] for a in arrs] for L, arrs in m.margins.items()}
            mv.FZ = {L: [a[sl] for a in arrs] for L, arrs in m.FZ.items()}
            for k in ('edge', 'novia', 'HO', 'NKH', 'NKC'):
                setattr(mv, k, getattr(m, k)[sl])
            mv.NYF, mv.NXF = mv.edge.shape
            for k, v in mv.__dict__.items():      # any other per-point field would silently be the whole board
                if isinstance(v, np.ndarray) and v.ndim == 2 and v.shape == (m.NYF, m.NXF):
                    raise ValueError(k)
            return mv, 0, 0
        except Exception:
            return m, fj0, fi0

    def _block_box(self, net, box, via=False):
        """slot keep-outs of net inside the coarse box: fine (nl, fh, fw) bool, or (fh, fw) any-layer for vias"""
        j0, j1, i0, i1 = box
        fj0, fj1, fi0, fi1 = 2 * j0, 2 * j1 + 1, 2 * i0, 2 * i1 + 1
        b = self.block
        if via:
            if hasattr(b, 'via_mask_box'):
                return b.via_mask_box(net, fj0, fj1, fi0, fi1)
            bm = b.via_mask(net) if hasattr(b, 'via_mask') else b.mask(net).any(axis=0)
            return bm[fj0:fj1, fi0:fi1]
        if hasattr(b, 'mask_box'):
            return b.mask_box(net, fj0, fj1, fi0, fi1)
        return b.mask(net)[:, fj0:fj1, fi0:fi1]

    def _mask_key(self, net, box, usev):
        bkey = self.block.key(net) if self.block else None
        return (net, box, frozenset(self.netlay.get(net, self.layers)), self.netw.get(net), tuple(sorted(self.netwl.get(net, {}).items())), bkey, usev)

    def components(self, net, box, usev, FB, VM):
        """component labels of (FB, VM) = masks(net, box, usev), kept as long as the masks"""
        key = self._mask_key(net, box, usev)
        lab = self._lab.get(key)
        if lab is None:
            self.stats['components'] += 1
            nl, nj, ni = FB.shape[0], (FB.shape[1] - 1) // 2, (FB.shape[2] - 1) // 2
            lab = _labels(FB, VM, bool(usev), nl, nj, ni)
            self._lab.put(key, lab)
        return lab

    def masks(self, net, box, usev):
        """(FB, VM) of net inside box: model free space less the slot keep-outs"""
        key = self._mask_key(net, box, usev)
        v = self._comb.get(key)
        if v is not None:
            return v
        arr, vm = self._base_masks(net, box, usev)      # arr is a fresh array
        if self.block:
            blk = self._block_box(net, box)
            arr[:, :blk.shape[1], :blk.shape[2]][blk] = 0
            if usev:
                bv = self._block_box(net, box, via=True)[0::2, 0::2][:vm.shape[0], :vm.shape[1]]
                vm = vm.copy(); vm[:bv.shape[0], :bv.shape[1]] &= ~bv
        v = (arr, vm)
        self._comb.put(key, v)
        return v

    def fb(self, net):
        """fine-grid free mask of net over the whole window"""
        return self.masks(net, self.full, False)[0]

    def viamask(self, net):
        return self.masks(net, self.full, True)[1]

    def set_layer_dirs(self, dirs, cost=0.5):
        """preferred direction per layer: {layer: 'h' | 'v'}. Steps across it cost (1 + cost), diagonal steps
        (1 + cost / 2); along it as before. Only costs change: a route that has to cross still can."""
        DJ = (-1, -1, 0, 1, 1, 1, 0, -1); DI = (0, 1, 1, 1, 0, -1, -1, -1)
        self.DM[:] = 1.0
        for L, d in (dirs or {}).items():
            if L not in self.li or d not in ('h', 'v'):
                continue
            for k in range(8):
                along = DJ[k] == 0 if d == 'h' else DI[k] == 0
                diag = DJ[k] != 0 and DI[k] != 0
                self.DM[self.li[L], k] = 1.0 if along else (1.0 + cost / 2 if diag else 1.0 + cost)

    # ---- stamps / usage ---------------------------------------------------
    def _disc(self, r):
        r = r / self.m.G - 1e-6; R = int(math.ceil(r))
        return [(dj, di) for dj in range(-R, R + 1) for di in range(-R, R + 1) if dj * dj + di * di < r * r]

    def _disc_arr(self, r):
        if r not in self._discs:
            d = np.array(self._disc(r), np.int64).reshape(-1, 2)
            self._discs[r] = (d[:, 0].copy(), d[:, 1].copy())
        return self._discs[r]

    def _corner(self):
        """a diagonal step runs between two cells and passes up to G (1 - 1/sqrt 2) closer to a point than
        either cell. Via stamps are that much larger, or the exact check finds the hole clearance short (seen:
        0.186 < 0.200 at G 0.05). Track stamps stay: a track pitch of one cell more costs too much room"""
        return self.m.G * (1 - 0.5 ** 0.5) + 0.002

    def _stamp_r(self, net):
        return (self.netw.get(net) or self.m.R.width(net)) + self.m.R.clearance(net)

    def _vstamp_r(self, net, kw=9.0, kc=9.0):
        """kw, kc: the neck-down caps at the via (a via keeps its size there; the tracks next to it narrow,
        and the clearance is the region's)"""
        m = self.m; w = min(self.netw.get(net) or m.R.width(net), kw); c = min(m.R.clearance(net), kc)
        return max(m.via_drill + m.R.hole_to_hole, m.via_drill / 2 + m.R.hole_clearance + w / 2, m.via_dia / 2 + c + w / 2) + max(0.01, self._corner())

    def stamp(self, net):
        return self._disc(self._stamp_r(net))

    def vstamp(self, net):
        return self._disc(self._vstamp_r(net))

    @staticmethod
    def via_cells(cells):
        return [(cells[k][1], cells[k][2]) for k in range(1, len(cells)) if cells[k][0] != cells[k - 1][0] and cells[k][1:] == cells[k - 1][1:]]

    def _flat(self, cells):
        a = np.asarray(cells, np.int64).reshape(-1, 3)
        return (a[:, 0] * self.NY + a[:, 1]) * self.NX + a[:, 2]

    def _neck_grid(self):
        """per router cell: the neck-down (width, clearance) caps, BIG outside every region"""
        if getattr(self, '_nkg', None) is None:
            W = np.full((self.NY, self.NX), 9.0); C = np.full((self.NY, self.NX), 9.0)
            for r in getattr(self.m.R, 'neck', None) or []:
                x0, y0, x1, y1 = r['box']
                inn = (self.Xg >= x0) & (self.Xg <= x1) & (self.Yg >= y0) & (self.Yg <= y1)
                W[inn] = np.minimum(W[inn], r['w']); C[inn] = np.minimum(C[inn], r['c'])
            self._nkg = (W, C, bool((W < 9.0).any()))
        return self._nkg

    def _stamp_flat(self, net, cells):
        """the cells net's path claims: a disc of its stamp radius around every path cell (and the via stamp
        around its vias on every layer). Inside a neck-down region the radius uses the region's width and
        clearance, as the tracks there do, or two legal tracks between balls count as a conflict forever"""
        a = np.asarray(cells, np.int64).reshape(-1, 3)
        W, C, any_neck = self._neck_grid()
        w0 = self.netw.get(net) or self.m.R.width(net); c0 = self.m.R.clearance(net)
        parts = []
        if any_neck:
            kw = np.minimum(W[a[:, 1], a[:, 2]], w0); kc = np.minimum(C[a[:, 1], a[:, 2]], c0)
            groups = {}
            for k, key in enumerate(zip(np.round(kw, 4), np.round(kc, 4))):
                groups.setdefault(key, []).append(k)
            for (w, c), ks in groups.items():
                ks = np.array(ks, np.int64)
                r = self._stamp_r(net) if (w >= w0 - 1e-9 and c >= c0 - 1e-9) else float(w + c)
                dj, di = self._disc_arr(r)
                parts.append(self._spread(a[ks, 0], a[ks, 1], a[ks, 2], dj, di))
        else:
            dj, di = self._disc_arr(self._stamp_r(net))
            parts.append(self._spread(a[:, 0], a[:, 1], a[:, 2], dj, di))
        vc = self.via_cells(cells)
        if vc:
            v = np.array(vc, np.int64).reshape(-1, 2)
            for j, i in v:
                r = self._vstamp_r(net, W[j, i], C[j, i]) if any_neck else self._vstamp_r(net)
                dj, di = self._disc_arr(r)
                vv = np.array([[j, i]], np.int64)
                for k in range(len(self.layers)):
                    parts.append(self._spread(np.full(1, k, np.int64), vv[:, 0], vv[:, 1], dj, di))
        if not parts:
            return _EMPTY           # nothing to lay: a net already in one piece (one terminal) has an empty path
        return _sorted_unique(np.concatenate(parts))

    def _spread(self, L, j, i, dj, di):
        J = j[:, None] + dj[None, :]; I = i[:, None] + di[None, :]
        ok = (J >= 0) & (J < self.NY) & (I >= 0) & (I < self.NX)
        return ((np.broadcast_to(L[:, None], J.shape) * self.NY + J) * self.NX + I)[ok]

    def add_usage(self, net, cells, sgn):
        if sgn > 0:
            self._sflat[net] = self._stamp_flat(net, cells)
        f = self._sflat.get(net, _EMPTY)
        if len(f):
            self.U.reshape(-1)[f] += sgn
        if sgn < 0:
            self._sflat[net] = _EMPTY

    def rip(self, net):
        if net in self.paths:
            self.add_usage(net, None, -1); self.paths.pop(net)

    # ---- search -----------------------------------------------------------
    def idx(self, pts):
        out = []
        for L, x, y in pts:
            if L not in self.li:
                continue
            j, i = self.m.cij(x, y); j -= self.cj0; i -= self.ci0
            if 0 <= j < self.NY and 0 <= i < self.NX:
                out.append((self.li[L], j, i))
        return np.array(sorted(set(out)), np.int64).reshape(-1, 3)

    def net_box(self, net, cells):
        """coarse search box around the cells (window indices) of a net's terminals"""
        if self.box_mm is None or len(cells) == 0:
            return self.full
        jm, jx = int(cells[:, 1].min()), int(cells[:, 1].max()); im, ix = int(cells[:, 2].min()), int(cells[:, 2].max())
        mg = int(math.ceil(max(self.box_mm / self.m.G, self.box_frac * max(jx - jm, ix - im)) * self._grow.get(net, 1)))
        q = self.box_q
        j0 = max(0, (jm - mg) // q * q); j1 = min(self.NY, -(-(jx + mg + 1) // q) * q)
        i0 = max(0, (im - mg) // q * q); i1 = min(self.NX, -(-(ix + mg + 1) // q) * q)
        if (j1 - j0) * (i1 - i0) >= self.box_full_frac * self.NY * self.NX:
            return self.full
        return (j0, j1, i0, i1)

    def _own_via_keepout(self, VM, vias, box):
        """VM without the spots too close to the net's own vias already in its tree (closer than
        hole-to-hole); the via spot itself stays usable (the tree may change layer there again)"""
        j0, j1, i0, i1 = box
        dj, di = self._disc_arr(self.m.via_drill + self.m.R.hole_to_hole + 0.01)
        v = np.array(vias, np.int64).reshape(-1, 2)
        J = (v[:, 0:1] + dj[None, :] - j0).ravel(); I = (v[:, 1:2] + di[None, :] - i0).ravel()
        ok = (J >= 0) & (J < j1 - j0) & (I >= 0) & (I < i1 - i0)
        VM = VM.copy(); VM[J[ok], I[ok]] = False
        k = (v[:, 0] >= j0) & (v[:, 0] < j1) & (v[:, 1] >= i0) & (v[:, 1] < i1)
        VM[v[k, 0] - j0, v[k, 1] - i0] = True
        return VM

    def _search(self, net, S, T, pres, box, vias=None, check=False):
        """check: flood-fill first and skip the search when no target is reachable (a failing search
        explores everything it can reach, the flood fill does that ~20x cheaper)"""
        j0, j1, i0, i1 = box
        if box != self.full:
            S = S[(S[:, 1] >= j0) & (S[:, 1] < j1) & (S[:, 2] >= i0) & (S[:, 2] < i1)]
            T = T[(T[:, 1] >= j0) & (T[:, 1] < j1) & (T[:, 2] >= i0) & (T[:, 2] < i1)]
            if len(S) == 0 or len(T) == 0:
                return None
            off = np.array([0, j0, i0], np.int64); S = S - off; T = T - off
            U = self.U[:, j0:j1, i0:i1]; Hc = self.Hc[:, j0:j1, i0:i1]
            if not NATIVE:          # the native kernels take the box views as they are
                U = np.ascontiguousarray(U); Hc = np.ascontiguousarray(Hc)
            if net in self.own_cost:
                Hc = Hc.copy()      # own_cost is subtracted from the box's Hc below: never from a view of self.Hc
        else:
            off = None; U = self.U; Hc = self.Hc
        usev = self.netvia.get(net, False)
        FB, VM = self.masks(net, box, usev)
        ex = self.net_extra.get(net)
        if ex is not None:            # a new array: own_cost below changes this one, never self.Hc
            Hc = Hc + (ex if off is None else ex[:, j0:j1, i0:i1])
        hard = pres >= self.hard_at
        mk = None
        if box != self.full and not check and not hard:
            # inside a box, where a search failed before with these masks: the components of the masks say
            # "no path" for sure without a search. The via mask before the own-via keep-out (a superset):
            # a "maybe" goes to the A* as before. (Masks change with every swap in a bus stage: labelling
            # every box there costs more than the searches it saves.)
            mk = self._mask_key(net, box, usev)
            if mk in self._boxfail and not _connected(self.components(net, box, usev, FB, VM if usev else np.zeros((1, 1), np.bool_)), S, T):
                self.stats['components_none'] += 1
                return None
        if not usev:
            VM = np.zeros((1, 1), np.bool_)
        elif vias:
            VM = self._own_via_keepout(VM, vias, box)
        if check:
            self.stats['reach'] += 1
            if not _reach(FB, U, VM, usev, S, T[:, 0].copy(), T[:, 1].copy(), T[:, 2].copy(), hard):
                self.stats['reach_none'] += 1
                return None
        self.stats['astar'] += 1
        if self.net_cost is not None:
            ec = self.net_cost(net, box)
            if ec is not None:
                Hc = np.ascontiguousarray(Hc + ec, np.float32)      # a new array: self.Hc stays as it is
        breaks, penalty = self.em.transition_cost(net, box) if usev and self.em is not None else (None, 0.0)
        oc = self.own_cost.get(net)
        if oc is not None:
            C, V = oc
            if off is not None:
                k = (C[:, 1] >= j0) & (C[:, 1] < j1) & (C[:, 2] >= i0) & (C[:, 2] < i1)
                C = C[k] - np.array([0, j0, i0], np.int64); V = V[k]
            np.subtract.at(Hc, (C[:, 0], C[:, 1], C[:, 2]), V)     # restored below when Hc is self.Hc
        try:
            p = _astar(FB, U, Hc, self.LF, self.DM, VM, usev, float(self.viacost), S,
                       T[:, 0].copy(), T[:, 1].copy(), T[:, 2].copy(), float(pres), float(self.turn), float(self.astar_w), hard, breaks, penalty)
        finally:
            if oc is not None and off is None and Hc is self.Hc:
                np.add.at(Hc, (C[:, 0], C[:, 1], C[:, 2]), V)
        if len(p) == 0:
            if mk is not None:
                if len(self._boxfail) > 20000:
                    self._boxfail.clear()
                self._boxfail.add(mk)
            return None
        if off is not None:
            p = p + off
        return p

    def astar(self, net, srcs, dsts, pres, box=None, vias=None):
        """vias: (j, i) window cells of the net's own vias placed so far (new vias keep hole-to-hole from them)"""
        S = self.idx(srcs); T = self.idx(dsts)
        if len(S) == 0 or len(T) == 0:
            return None
        box = box or self.full
        # a flood fill first where a failure is likely and costly: a net that failed before (whole window) and
        # searches where other nets are walls (feasibility checks: most fail, and a failing A* searches everything)
        p = self._search(net, S, T, pres, box, vias, check=(box == self.full and net in self._failed) or pres >= self.hard_at)
        if box != self.full and p is None:
            # nothing inside the box: the whole window
            self.stats['widened'] += 1
            q = self._search(net, S, T, pres, self.full, vias, check=p is None)
            if q is not None:
                p = q
        if p is None:
            self._failed.add(net)
            return None
        return [(int(a), int(b), int(c)) for a, b, c in p.tolist()]

    def route_net(self, net, terms, pres):
        """terms: list of terminals, each a list of (L, x, y) entry points. grows a Steiner-ish tree."""
        terms = [list(t) for t in terms]
        # whether a net can be routed at all depends on its masks and terminals only (costs just pick the path):
        # a net that failed before with the same of both fails again, so don't search the window again
        fk = (net, tuple(tuple(tuple(q) for q in t) for t in terms), self.block.key(net) if self.block else None,
              frozenset(self.netlay.get(net, self.layers)), self.netw.get(net), tuple(sorted(self.netwl.get(net, {}).items())), bool(self.netvia.get(net, False)))
        if fk in self._nofit:
            self.stats['known_fail'] += 1
            return None
        ck = None
        if net in self.known:
            # failed in an earlier run: the same obstacles and terminals fail again, without a search.
            # The key needs full-window masks (expensive): once per (net, terminals, keep-outs) per router
            ck = self._ck.get(fk)
            if ck is None:
                ck = self._ck[fk] = self.content_key(net, terms)
                if len(self._ck) > 20000:
                    self._ck.clear()
            if ck in self.known[net]:
                self.stats['known_fail_cache'] += 1
                self._nofit.add(fk)
                return None
        box = self.net_box(net, self.idx([q for t in terms for q in t]))
        tree = list(terms[0]); cells = []; rest = terms[1:]; vias = []
        while rest:
            if len(rest) > 1:
                # The common two-terminal case needs no distance matrix.
                TP = np.array([(q[1], q[2]) for q in tree], np.float64)

                def dmin(t):
                    P = np.array([(q[1], q[2]) for q in t], np.float64)
                    return float(np.sqrt(((P[:, None, :] - TP[None, :, :]) ** 2).sum(-1).min()))
                rest.sort(key=dmin)
            t = rest.pop(0)
            p = self.astar(net, tree, t, pres, box, vias)
            if p is None and vias:
                # the spacing to the own vias depends on the path taken so far (costs), not only on the masks:
                # without it the result is what it was before (legalize spreads the vias when writing)
                self.stats['own_via_retry'] += 1
                p = self.astar(net, tree, t, pres, box)
            if p is None:
                if pres >= self.hard_at:
                    return None         # walled in by other nets' routes too: not a fact about the masks
                if len(self._nofit) > 10000:
                    self._nofit.clear()
                self._nofit.add(fk)
                if self.cache_dir:
                    self.found.setdefault(net, set()).add(ck or self.content_key(net, terms))
                return None
            cells += p
            if not rest:
                break
            vias += self.via_cells(p)
            tree += [(self.layers[L], *self.m.cxy(j + self.cj0, i + self.ci0)) for L, j, i in p]
            tree += t
        if self.block:
            self._bkey[net] = self.block.key(net)
        return cells

    def legal(self, net):
        """the path of net still clears the slot keep-outs (they change when slot occupants change)"""
        p = self.paths.get(net)
        if not p or not self.block:
            return True
        a = np.asarray(p, np.int64).reshape(-1, 3)
        box = (int(a[:, 1].min()), int(a[:, 1].max()) + 1, int(a[:, 2].min()), int(a[:, 2].max()) + 1)
        blk = self._block_box(net, box); j0, i0 = 2 * box[0], 2 * box[2]
        if blk[a[:, 0], 2 * a[:, 1] - j0, 2 * a[:, 2] - i0].any():
            return False
        b = a[1:]; c = a[:-1]
        st = (b[:, 0] == c[:, 0]) & (np.abs(b[:, 1:] - c[:, 1:]).max(axis=1) == 1)
        if blk[b[st, 0], b[st, 1] + c[st, 1] - j0, b[st, 2] + c[st, 2] - i0].any():
            return False
        vc = self.via_cells(p)
        if vc:
            bv = self._block_box(net, box, via=True); v = np.array(vc, np.int64)
            if bv[2 * v[:, 0] - j0, 2 * v[:, 1] - i0].any():
                return False
        return True

    # ---- overlaps ---------------------------------------------------------------
    def _conf(self):
        """net -> flat indices of its path cells (repeats kept) that another net's stamp also covers"""
        out = {}; Uf = self.U.reshape(-1)
        for n, p in self.paths.items():
            if not p:
                continue
            f = self._path_info(n, p)[0]; own = self._sflat.get(n, _EMPTY)
            k = np.searchsorted(own, f); inown = (k < len(own)) & (own[np.minimum(k, len(own) - 1)] == f) if len(own) else np.zeros(len(f), bool)
            c = f[Uf[f] - inown > 0]
            if len(c):
                out[n] = c
        return out

    def conflicts(self, net):
        p = self.paths.get(net)
        if not p:
            return 0
        f = self._path_info(net, p)[0]; own = self._sflat.get(net, _EMPTY)
        k = np.searchsorted(own, f); inown = (k < len(own)) & (own[np.minimum(k, len(own) - 1)] == f) if len(own) else np.zeros(len(f), bool)
        return int(np.count_nonzero(self.U.reshape(-1)[f] - inown > 0))

    def pairs(self, conf=None):
        conf = self._conf() if conf is None else conf
        pairs = collections.Counter(); cells = 0
        if not conf:
            return pairs, cells
        C = _sorted_unique(np.concatenate(list(conf.values())))
        owner = collections.defaultdict(set)
        for n, st in self._sflat.items():
            for c in np.intersect1d(st, C, assume_unique=True).tolist():
                owner[c].add(n)
        for n, cf in conf.items():
            for c in cf.tolist():
                o = owner.get(c, set()) - {n}
                if o:
                    cells += 1
                    for q in sorted(o):
                        pairs[tuple(sorted((n, q)))] += 1
        return pairs, cells

    def _path_info(self, net, p):
        """(flat cell indices, length) of path p of net, kept while net's path is the same list object
        (paths are replaced, never changed in place; the length check is a guard)"""
        c = self._pc.get(net)
        if c is not None and c[0] is p and c[3] == len(p):
            return c[1], c[2]
        a = np.asarray(p, np.int64).reshape(-1, 3)
        f = (a[:, 0] * self.NY + a[:, 1]) * self.NX + a[:, 2]
        if len(a) < 2:
            ln = 0.0
        else:
            d = np.diff(a, axis=0)
            st = (d[:, 0] == 0) & (np.abs(d[:, 1:]).max(axis=1) == 1)
            diag = (d[:, 1] != 0) & (d[:, 2] != 0)
            ln = float(self.m.G * np.where(diag, 1.414, 1.0)[st].sum())
        if len(self._pc) > 4 * len(self.paths) + 64:
            self._pc = {n: v for n, v in self._pc.items() if self.paths.get(n) is v[0]}
        self._pc[net] = (p, f, ln, len(p))
        return f, ln

    def length(self, net):
        p = self.paths.get(net, [])
        if len(p) < 2:
            return 0.0
        return self._path_info(net, p)[1]

    # ---- PathFinder -----------------------------------------------------------
    def anneal_factor(self, it):
        """scale for the swap / relocation probabilities at pass it: 1 at the start, falling linearly to 0 at
        anneal_until (a pass number, or a fraction of the passes when <= 1; None: no annealing)"""
        a = self.anneal_until
        if a is None or a is False:
            return 1.0
        until = a * self.iters if a <= 1 else a
        if until <= 0:
            return 0.0
        return max(0.0, 1.0 - it / until)

    def run(self, nets, terms, iters=100, on_iter=None, state=None, log=None, pres0=0.5, pmul=1.3, pmax=200.0,
            stall=20, on_stall=None, hist_kick=4.0, stop=None, incremental=True, full_every=10, sample=0.1, warm=2,
            anneal_until=0.6, seed=0, max_stalls=0, stall_freeze=False, yield_nets=()):
        """PathFinder. terms(net) -> terminals. on_iter(router, pairs, failed, it) may change terminals
        (pin swaps) and rip nets. state() -> extra state to keep with the best pass.
        When the best result has not improved for `stall` passes, the cells still shared get a large
        history kick, the present-cost factor drops back so routes can move again, and
        on_stall(router, pairs, failed) may widen the options of the nets involved (vias, layers).
        stop() -> True ends the search early (another scenario already solved the stage).
        incremental: after `warm` full passes a pass reroutes only the nets that overlap, failed, were ripped,
        cross a changed slot keep-out, plus a `sample` fraction of the others; every `full_every` passes
        (and after an escalation) all nets. anneal_until: see anneal_factor (on_iter applies it).
        max_stalls: stop after that many escalations without a new best (0: never).
        stall_freeze: on a stall, instead of dropping the present-cost factor, freeze the nets that overlap
        nothing for the next `stall` passes (only the conflicting and failed nets move); a net that fails twice
        in a row while they are frozen ends the freeze.
        yield_nets: nets that give way to the others (supplies routed as tracks in the finish rounds): routed last
        in every pass, only through cells no other net uses (other nets' routes are walls to them), and a pass
        that leaves one of them failed scores a little better than one that leaves another net failed.
        returns best: dict(score, cells, failed, paths, state, it)."""
        self.iters = iters; self.anneal_until = anneal_until
        rng = random.Random(seed)
        Y = set(yield_nets) & set(nets)
        last = lambda o: [n for n in o if n not in Y] + [n for n in o if n in Y]
        pres = pres0; order = last(nets); best = None; t0 = time.time(); since = 0; self.escalations = 0
        tm = collections.Counter(); force_full = True; conf = {}; routed = 0; it = -1
        stalls = 0; frozen = set(); frozen_until = -1; fails = collections.Counter()
        em_redo = set(); em_best = None; em_since = 0; patience = getattr(self.em, 's', {}).get('patience', 8) if self.em else 0
        for it in range(iters):
            if stop is not None and it and stop():
                if log:
                    log('stopping at %d: another scenario solved the stage' % it)
                break
            ta = time.time()
            full = not incremental or force_full or it < warm or (full_every and it % full_every == 0)
            if full:
                todo = order
            else:
                want = {n for n in nets if n not in self.paths} | set(conf) | (em_redo & set(nets))
                if self.block:
                    for n in nets:
                        if n not in want and n in self.paths and self._bkey.get(n) != self.block.key(n):
                            if self.legal(n):
                                self._bkey[n] = self.block.key(n)
                            else:
                                want.add(n)
                rest = [n for n in nets if n not in want]
                if rest and sample > 0:
                    want |= set(rng.sample(rest, min(len(rest), int(math.ceil(sample * len(rest))))))
                todo = [n for n in order if n in want]
            if frozen and it < frozen_until:
                todo = [n for n in todo if n not in frozen or n not in self.paths]
            force_full = False
            tb = time.time(); tm['select'] += tb - ta
            for net in todo:
                self.rip(net)
                p = self.route_net(net, terms(net), max(pres, self.hard_at) if net in Y else pres)
                if p is None:
                    continue
                self.paths[net] = p; self.add_usage(net, p, +1)
            failed = [n for n in order if n not in self.paths]
            routed += len(todo); tc = time.time(); tm['route'] += tc - tb
            if frozen and it < frozen_until:
                fails = collections.Counter({n: fails[n] + 1 for n in failed})
                if any(k >= 2 for k in fails.values()):
                    frozen = set(); fails.clear()
            pairs, cells = self.pairs()
            score = cells + 1000 * len(failed) - sum(1 for n in failed if n in Y)
            legal = score; em_score = 0.0
            if self.em is not None:
                # electrical: the victims over their crosstalk budget (and their worst aggressors) go again next
                # pass. Passes compare (legal score, electrical score): legality always comes first
                em_redo, em_score = self.em.after_pass(self, it)
                if legal == 0:
                    em_since = 0 if em_best is None or em_score < em_best else em_since + 1
                    em_best = em_score if em_best is None else min(em_best, em_score)
            key = (score, em_score)
            bkey = None if best is None else (best['score'], best.get('em', 0.0))
            since = 0 if best is None or key < bkey else since + 1
            if best is None or key < bkey:
                stalls = 0
            if best is None or key < bkey or (key == bkey and self.total_len() < best['len']):
                best = {'score': score, 'cells': cells, 'failed': list(failed), 'paths': {n: list(p) for n, p in self.paths.items()},
                        'state': state() if state else None, 'it': it, 'len': self.total_len(), 'em': em_score}
            td = time.time(); tm['score'] += td - tc
            if log and (it % 10 == 0 or score == 0):
                log('iter %d failed %d overlap %d pairs %d best %d %.0fs %s (pass %.2fs, %d nets %s)' % (
                    it, len(failed), cells, len(pairs), best['score'], time.time() - t0, [f.split('/')[-1] for f in failed],
                    td - ta, len(todo), 'full' if full else 'incremental'))
            if score == 0 and em_score == 0:
                break
            if self.em is not None and legal == 0 and em_since >= patience:
                if log:
                    log('stopping at %d: legal, electrical score %.2f not better for %d passes' % (it, em_best, patience))
                break
            if on_iter:
                on_iter(self, pairs, failed, it)
            te = time.time(); tm['on_iter'] += te - td
            conf = self._conf()
            if stall and since >= stall:
                stalls += 1
                if max_stalls and stalls >= max_stalls:
                    if log:
                        log('stopping at %d: %d escalations without a better pass (best %d)' % (it, stalls - 1, best['score']))
                    break
                since = 0; self.escalations += 1; force_full = True
                hot = np.unique(np.concatenate(list(conf.values()))) if conf else _EMPTY
                self.H.reshape(-1)[hot] += hist_kick
                for n in conf:
                    self._grow[n] = min(4, self._grow.get(n, 1) * 2)
                if stall_freeze and conf:
                    frozen = {n for n in nets if n in self.paths and n not in conf}; frozen_until = it + 1 + stall
                    fails.clear()
                else:
                    pres = max(pres0, pres / 8)
                if on_stall:
                    on_stall(self, pairs, failed)
                if log:
                    log('stalled at %d: kicked %d hot cells, escalation %d' % (best['score'], len(hot), self.escalations))
            if conf:
                np.add.at(self.H.reshape(-1), np.concatenate(list(conf.values())), 1.0)
            self.Hc = self.H + self.B
            pres = min(pres * pmul, pmax)
            bad = collections.Counter()
            for (a, b), k in pairs.items():
                bad[a] += k; bad[b] += k
            order = last(failed + sorted([n for n in nets if n not in failed], key=lambda n: -bad.get(n, 0)))
            tm['history'] += time.time() - te
        n = it + 1; tt = time.time() - t0
        self.stats.update({'passes': n, 'seconds': tt, 'routed': routed})
        self.stats.update({'t_' + k: v for k, v in tm.items()})
        if log and n:
            log('passes %d in %.1fs (%.2fs/pass, %.1f nets/pass): route %.1fs, score %.1fs, on_iter %.1fs, history %.1fs; '
                'A* %d, widened %d, known failures %d, mask builds %d' % (
                    n, tt, tt / n, routed / n, tm['route'], tm['score'], tm['on_iter'], tm['history'], self.stats['astar'],
                    self.stats['widened'], self.stats['known_fail'], self.stats['mask_builds']))
        return best

    def total_len(self):
        return sum(self.length(n) for n in self.paths)

    def restore(self, paths):
        for n in list(self.paths):
            self.rip(n)
        for n, p in paths.items():
            self.paths[n] = list(p); self.add_usage(n, p, +1)

    # ---- output ---------------------------------------------------------------
    def vias(self, net):
        return [self.m.cxy(j + self.cj0, i + self.ci0) for j, i in self.via_cells(self.paths[net])]

    def segments(self, net):
        """path cells -> merged straight segments [(layer, (x,y), (x,y))]"""
        return self.path_segments(self.paths[net])

    def path_segments(self, p):
        out = []; cur = None
        for k in range(len(p)):
            L, j, i = p[k]; pt = self.m.cxy(j + self.cj0, i + self.ci0); L = self.layers[L]
            if k and (self.layers[p[k - 1][0]] != L or max(abs(p[k - 1][1] - j), abs(p[k - 1][2] - i)) > 1):
                cur = None
            if cur is None:
                cur = [L, pt, pt, None]; out.append(cur); continue
            d = (round((pt[0] - cur[2][0]) / self.m.G), round((pt[1] - cur[2][1]) / self.m.G))
            if cur[3] is None or d == cur[3]:
                cur[2] = pt; cur[3] = d
            else:
                cur = [L, cur[2], pt, d]; out.append(cur)
        return [(L, list(a), list(b)) for L, a, b, _ in out if a != b]

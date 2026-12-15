# freemask.py : Model.free for many nets of the same width and clearance, from one shared mask
#
# free(L, net, w) depends on the net in two ways: its clearance (shared by every net of its netclass) and the
# points whose nearest or second-nearest copper is the net's own (field N1 or N2, clearance owner or zone field equal to
# its id). Away from the net's own copper the mask is the same for every net of the class: the mask of a net
# that has no copper at all. So that mask is computed once per (layer, width, clearance) and each net's mask
# is a copy of it with the tiles that hold its own copper computed exactly. The arithmetic is Model.free's
# (the same kernel on the same float32 values), so the masks are the same, point for point.
#
# The shared masks and the tile index are valid while the model's fields don't change: Model.rev counts the
# shapes and zones added; a new value drops them.
import numpy as np
from numba import njit
from .model import Model, _free_grid

T = 32          # tile side in fine points


@njit(cache=True)
def _tile_nets(N1, N2, NZ, hasz, owner, extra, T):
    """(net ids, tile numbers): every tile where a net appears in N1, N2, the margin owner or NZ, each pair once"""
    NY, NX = N1.shape
    ty = (NY + T - 1) // T; tx = (NX + T - 1) // T
    ids = []; tiles = []
    buf = np.empty(4 * T * T, np.int32)
    for a in range(ty):
        for b in range(tx):
            k = 0; last = -1
            for j in range(a * T, min(NY, a * T + T)):
                for i in range(b * T, min(NX, b * T + T)):
                    v = N1[j, i]
                    if v != last:
                        buf[k] = v; k += 1; last = v
                    v = N2[j, i]
                    if v != last:
                        buf[k] = v; k += 1; last = v
                    if extra:
                        v = owner[j, i]
                        if v != last:
                            buf[k] = v; k += 1; last = v
                    if hasz:
                        v = NZ[j, i]
                        if v != last:
                            buf[k] = v; k += 1; last = v
            s = np.sort(buf[:k])
            for q in range(k):
                if q == 0 or s[q] != s[q - 1]:
                    ids.append(s[q]); tiles.append(a * tx + b)
    return np.array(ids, np.int64), np.array(tiles, np.int64)


class FreeMasks:
    """free(L, net, w) inside a fine box of model m, from shared per-class masks and per-net tile patches"""
    min_frac = 0.125        # boxes smaller than this part of the model use Model.free on the box directly

    def __init__(self, m):
        self.m = m; self.rev = None; self.shared = {}; self.index = {}
        self.stats = {'shared': 0, 'patched': 0, 'direct': 0}

    def usable(self):
        m = self.m
        return type(m).free is Model.free and 'free' not in m.__dict__ and hasattr(m, 'rev')

    def _check_rev(self):
        if self.rev != self.m.rev:
            self.rev = self.m.rev; self.shared.clear(); self.index.clear()

    def _exact(self, L, n, c, w, sl):
        """Model.free(L, net, w)[sl] for the net with id n and clearance c"""
        m = self.m; f4 = np.float32
        D1, N1, D2, N2 = (a[sl] for a in m.F[L])
        f = _free_grid(D1, N1, D2, N2, m.CL, n, f4(c), f4(w / 2), f4(m.M), m.edge[sl], f4(m.edge_need(w)),
                       m.NKH[sl], m.NKC[sl])
        if L in m.FZ:
            D, N = (a[sl] for a in m.FZ[L])
            f &= (N == n) | (D >= w / 2 + c + m.M)
        return m.apply_margin(f, L, n, w, sl)

    def _tiles(self, L):
        """net id -> array of tile numbers holding its copper on L (CSR)"""
        v = self.index.get(L)
        if v is None:
            m = self.m; D1, N1, D2, N2 = m.F[L]
            NZ = m.FZ[L][1] if L in m.FZ else N1
            owner = m.margins[L][1] if L in m.margins else N1
            ids, tiles = _tile_nets(N1, N2, NZ, L in m.FZ, owner, L in m.margins, T)
            o = np.argsort(ids, kind='stable'); ids = ids[o]; tiles = tiles[o]
            v = self.index[L] = (ids, tiles)
        return v

    def free(self, L, net, w, fj0, fh, fi0, fw):
        """Model.free(L, net, w)[fj0:fj0 + fh, fi0:fi0 + fw] (clipped to the model like the slice)"""
        m = self.m
        j1 = min(m.NYF, fj0 + fh); i1 = min(m.NXF, fi0 + fw)
        box = (slice(fj0, j1), slice(fi0, i1))
        if (j1 - fj0) * (i1 - fi0) < self.min_frac * m.NYF * m.NXF:
            self.stats['direct'] += 1
            return None
        self._check_rev()
        n = m.id(net)
        if m.CL.shape[0] != len(m.nets):
            m._cl()
        c = m.R.clearance(net)
        key = (L, np.float32(c), np.float32(w / 2), np.float32(m.edge_need(w)), float(w / 2 + c + m.M))
        g = self.shared.get(key)
        if g is None:
            self.stats['shared'] += 1
            g = self.shared[key] = self._exact(L, -1, c, w, (slice(None), slice(None)))
        out = g[box].copy()
        ids, tiles = self._tiles(L)
        a = np.searchsorted(ids, n); b = np.searchsorted(ids, n, 'right')
        tx = (m.NXF + T - 1) // T
        for t in tiles[a:b].tolist():
            tj0 = (t // tx) * T; ti0 = (t % tx) * T
            r0 = max(tj0, fj0); r1 = min(tj0 + T, j1); c0 = max(ti0, fi0); c1 = min(ti0 + T, i1)
            if r0 >= r1 or c0 >= c1:
                continue
            out[r0 - fj0:r1 - fj0, c0 - fi0:c1 - fi0] = self._exact(L, n, c, w, (slice(r0, r1), slice(c0, c1)))
        self.stats['patched'] += 1
        return out

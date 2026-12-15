# viamask.py : Model.via_free at the coarse routing cells only, in one numba pass per layer
#
# The router needs the via mask at the coarse cells (every other fine point). Model.via_free builds it over
# every fine point: per layer a full free() mask, a hole-clearance mask (numpy, five temporaries) and an
# AND, then the router keeps a quarter of it. Here each layer is one pass over the coarse points that are
# still possible, with the same float32 arithmetic, so the answer is the same at a fraction of the cost.
import numpy as np
from numba import njit
from .model import Model, OTHER


@njit(cache=True)
def _via_init(edge, novia, HO, eneed, hneed, j0, nj, i0, ni):
    """the board-edge, no-via and hole-to-hole tests at fine points (j0 + 2a, i0 + 2b)"""
    out = np.zeros((nj, ni), np.bool_)
    for a in range(nj):
        j = j0 + 2 * a
        for b in range(ni):
            i = i0 + 2 * b
            out[a, b] = edge[j, i] >= eneed and not novia[j, i] and HO[j, i] >= hneed
    return out


@njit(cache=True)
def _via_layer(ok, D1, N1, D2, N2, CL, n, c, h, M, NKC, need, j0, i0):
    """ok &= the via's free test (model._free_grid with no edge test and no cap on the half width: a via keeps
    its size in a neck-down region, only the clearances are the region's) & Model._hole_free on one layer,
    at the points still ok"""
    for a in range(ok.shape[0]):
        j = j0 + 2 * a
        for b in range(ok.shape[1]):
            if not ok[a, b]:
                continue
            i = i0 + 2 * b
            d1 = D1[j, i]; d2 = D2[j, i]; na = N1[j, i]; nb = N2[j, i]
            # the hole keeps the hole clearance to foreign copper
            if na == n:
                if not d2 >= need:
                    ok[a, b] = False
                    continue
            elif not (d1 >= need and (nb == n or d2 >= need)):
                ok[a, b] = False
                continue
            # free(): the copper of the via pad
            kc = NKC[j, i]
            hh = h
            cc = c if c < kc else kc
            cb = CL[nb]
            cb = cb if cb < kc else kc
            ok2 = d2 >= (hh + (cc if cc > cb else cb)) + M
            if na == n:
                ok[a, b] = ok2
            else:
                ca = CL[na]
                ca = ca if ca < kc else kc
                ok[a, b] = (d1 >= (hh + (cc if cc > ca else ca)) + M) and (nb == n or ok2)
    return ok


def via_free_coarse(m, net, j0, nj, i0, ni):
    """m.via_free(net)[j0:j0 + 2 nj:2, i0:i0 + 2 ni:2] (clipped to the grid like the slice)"""
    if type(m).via_free is not Model.via_free or 'via_free' in m.__dict__ or not hasattr(m, 'NKH'):
        return m.via_free(net)[j0:j0 + 2 * nj:2, i0:i0 + 2 * ni:2]     # a model that does it differently
    nj = max(0, min(nj, (m.NYF - j0 + 1) // 2)); ni = max(0, min(ni, (m.NXF - i0 + 1) // 2))
    f4 = np.float32         # the fields are float32 and numpy compares them with python floats in float32
    ok = _via_init(m.edge, m.novia, m.HO, f4(m.edge_need(m.via_dia)), f4(m.via_drill / 2 + m.R.hole_to_hole + m.M),
                   j0, nj, i0, ni)
    n = m.id(net)               # (a new net gets a clearance entry, no field point has it)
    if m.CL.shape[0] != len(m.nets):
        m._cl()
    c = f4(m.R.clearance(net)); h = f4(m.via_dia / 2); M = f4(m.M)
    need = f4(m.via_drill / 2 + m.R.hole_clearance + m.M)
    for L in m.layers + [OTHER]:
        D1, N1, D2, N2 = m.F[L]
        _via_layer(ok, D1, N1, D2, N2, m.CL, n, c, h, M, m.NKC, need, j0, i0)
        m.apply_margin(ok, L, n, m.via_dia, (slice(j0, j0 + 2 * nj, 2), slice(i0, i0 + 2 * ni, 2)), via=True)
    return ok

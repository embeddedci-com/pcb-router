# astar.py : numba A* on a layered grid (8-neighbour moves, turn penalty, vias where VM allows)
import numpy as np, heapq
from numba import njit

DJ = np.array([-1, -1, 0, 1, 1, 1, 0, -1], np.int64)
DI = np.array([0, 1, 1, 1, 0, -1, -1, -1], np.int64)

@njit(cache=True)
def _tfield(NY, NX, tgt_j, tgt_i):
    """octile distance from every cell to the nearest target (two-pass chamfer, exact for 8-neighbour moves
    without obstacles): an admissible heuristic that costs one lookup per push, however many targets"""
    D = np.full((NY, NX), 1e18)
    for t in range(tgt_j.shape[0]):
        D[tgt_j[t], tgt_i[t]] = 0.0
    for j in range(NY):
        for i in range(NX):
            v = D[j, i]
            if i > 0 and D[j, i - 1] + 1.0 < v: v = D[j, i - 1] + 1.0
            if j > 0:
                if D[j - 1, i] + 1.0 < v: v = D[j - 1, i] + 1.0
                if i > 0 and D[j - 1, i - 1] + 1.414 < v: v = D[j - 1, i - 1] + 1.414
                if i < NX - 1 and D[j - 1, i + 1] + 1.414 < v: v = D[j - 1, i + 1] + 1.414
            D[j, i] = v
    for j in range(NY - 1, -1, -1):
        for i in range(NX - 1, -1, -1):
            v = D[j, i]
            if i < NX - 1 and D[j, i + 1] + 1.0 < v: v = D[j, i + 1] + 1.0
            if j < NY - 1:
                if D[j + 1, i] + 1.0 < v: v = D[j + 1, i] + 1.0
                if i < NX - 1 and D[j + 1, i + 1] + 1.414 < v: v = D[j + 1, i + 1] + 1.414
                if i > 0 and D[j + 1, i - 1] + 1.414 < v: v = D[j + 1, i - 1] + 1.414
            D[j, i] = v
    return D


@njit(cache=True)
def _h(j, i, tgt_j, tgt_i, TF):
    """octile distance to the nearest target: a loop for a few targets, the precomputed field for many"""
    if tgt_j.shape[0] <= 16:
        hb = 1e18
        for t in range(tgt_j.shape[0]):
            dj = abs(tgt_j[t] - j); di = abs(tgt_i[t] - i)
            v = max(dj, di) + 0.414 * min(dj, di)
            if v < hb: hb = v
        return hb
    return TF[j, i]


@njit(cache=True)
def _astar(FB, U, H, LF, DM, VM, usevia, viacost, src, tgt_l, tgt_j, tgt_i, pres, turn, w=1.0, hard=False, breaks=None, penalty=0.0):
    """w > 1: weighted A* (paths at most w x the cheapest, far fewer cells expanded; PathFinder negotiates
    through the history costs, it doesn't need optimal paths). hard: cells another net uses are walls.
    DM[L, k]: cost factor of move direction k on layer L (preferred directions; 1 = none)"""
    nl, NY, NX = U.shape
    if tgt_j.shape[0] > 16:
        bb = _tfield(NY, NX, tgt_j, tgt_i)
    else:
        bb = np.zeros((1, 1))
    N = nl * NY * NX
    g = np.full(N, 1e18)
    came = np.full(N, -1, np.int64)
    dirs = np.full(N, -1, np.int8)
    istgt = np.zeros(N, np.bool_)
    for k in range(tgt_l.shape[0]):
        istgt[(tgt_l[k] * NY + tgt_j[k]) * NX + tgt_i[k]] = True
    heap = [(0.0, 0.0, np.int64(0))]
    heap.pop()
    for k in range(src.shape[0]):
        s = (src[k, 0] * NY + src[k, 1]) * NX + src[k, 2]
        if g[s] > 0.0:
            g[s] = 0.0
            heapq.heappush(heap, (w * _h(src[k, 1], src[k, 2], tgt_j, tgt_i, bb), 0.0, s))
    closed = np.zeros(N, np.bool_)
    while len(heap) > 0:
        f, gs, s = heapq.heappop(heap)
        if gs > g[s] + 1e-9 or closed[s]: continue
        closed[s] = True            # never reopened: with w > 1 reopening re-expands the same cells over and over
        if istgt[s]:
            n = 0; c = s
            while c >= 0:
                n += 1; c = came[c]
            out = np.empty((n, 3), np.int64); c = s; k = n - 1
            while c >= 0:
                L = c // (NY * NX); r = c % (NY * NX)
                out[k, 0] = L; out[k, 1] = r // NX; out[k, 2] = r % NX
                k -= 1; c = came[c]
            return out
        L = s // (NY * NX); r = s % (NY * NX); j = r // NX; i = r % NX
        d0 = dirs[s]; lf = LF[L]
        for k in range(8):
            jj = j + DJ[k]; ii = i + DI[k]
            if jj < 0 or jj >= NY or ii < 0 or ii >= NX: continue
            if FB[L, 2 * jj, 2 * ii] == 0 or FB[L, 2 * j + DJ[k], 2 * i + DI[k]] == 0: continue
            if hard and U[L, jj, ii] > 0: continue
            step = 1.414 if (DJ[k] != 0 and DI[k] != 0) else 1.0
            c = step * lf * DM[L, k] * (1.0 + H[L, jj, ii]) * (1.0 + pres * U[L, jj, ii])
            if d0 >= 0 and k != d0:
                a = (k - d0) % 8; b = (d0 - k) % 8; dd = a if a < b else b
                c += turn * (1.0 if dd == 1 else (3.0 if dd == 2 else 8.0))
            ns = (L * NY + jj) * NX + ii; ng = gs + c
            if not closed[ns] and ng < g[ns] - 1e-9:
                g[ns] = ng; came[ns] = s; dirs[ns] = k
                heapq.heappush(heap, (ng + w * _h(jj, ii, tgt_j, tgt_i, bb), ng, ns))
        # One through via is one transition. A zero-length intermediate layer
        # must not let the search bypass the actual pair's return penalty.
        if usevia and VM[j, i] and (breaks is None or d0 >= 0 or came[s] < 0):
            # a through via occupies its cell on every layer: it pays for (and in hard mode is stopped by)
            # the use of that cell on all of them, not just the layer it lands on
            uv = 0.0
            for L3 in range(nl):
                uv += U[L3, j, i]
            for L2 in range(nl):
                if L2 == L: continue
                if hard and uv > 0: continue
                ns = (L2 * NY + j) * NX + i; ng = gs + viacost * (1.0 + H[L2, j, i]) * (1.0 + pres * uv)
                if breaks is not None:
                    hi = max(L, L2)
                    if breaks[hi * (hi - 1) // 2 + min(L, L2), j, i]:
                        ng += penalty
                if not closed[ns] and ng < g[ns] - 1e-9:
                    g[ns] = ng; came[ns] = s; dirs[ns] = -1
                    heapq.heappush(heap, (ng + w * _h(j, i, tgt_j, tgt_i, bb), ng, ns))
    return np.empty((0, 3), np.int64)


@njit(cache=True)
def _reach(FB, U, VM, usevia, src, tgt_l, tgt_j, tgt_i, hard=False):
    """is any target reachable from the sources at all: the same moves and walls as _astar, no costs,
    no heap. A failing _astar explores the same cells with a heap and costs per cell.
    Two flood fills, one from the sources and one backwards from the targets, a cell each in turn: the
    answer is no as soon as either side runs out, yes when they meet. A walled-in target (the usual
    failure) costs its own small pocket, not the sources' whole side of the board.
    A move a -> b needs b free at its fine point, the fine point between a and b free, and b not used by
    another net when hard; a via a -> b (same cell, other layer) needs the via mask there and, when hard,
    the cell unused on every layer. Nothing about a itself: so the backward fill follows the same moves in
    reverse."""
    nl, NY, NX = U.shape
    N = nl * NY * NX
    PL = NY * NX
    fw = np.zeros(N, np.bool_)          # reached from a source
    bw = np.zeros(N, np.bool_)          # reaches a target
    sf = np.empty(N, np.int64); tf = 0
    sb = np.empty(N, np.int64); tb = 0
    for k in range(src.shape[0]):
        s = (src[k, 0] * NY + src[k, 1]) * NX + src[k, 2]
        if not fw[s]:
            fw[s] = True; sf[tf] = s; tf += 1
    for k in range(tgt_l.shape[0]):
        s = (tgt_l[k] * NY + tgt_j[k]) * NX + tgt_i[k]
        if fw[s]:
            return True
        if not bw[s]:
            bw[s] = True; sb[tb] = s; tb += 1
    while tf > 0 and tb > 0:
        # forward: one cell from the sources' side
        tf -= 1; s = sf[tf]
        L = s // PL; r = s % PL; j = r // NX; i = r % NX
        for k in range(8):
            jj = j + DJ[k]; ii = i + DI[k]
            if jj < 0 or jj >= NY or ii < 0 or ii >= NX: continue
            if FB[L, 2 * jj, 2 * ii] == 0 or FB[L, 2 * j + DJ[k], 2 * i + DI[k]] == 0: continue
            if hard and U[L, jj, ii] > 0: continue
            ns = (L * NY + jj) * NX + ii
            if not fw[ns]:
                if bw[ns]:
                    return True
                fw[ns] = True; sf[tf] = ns; tf += 1
        if usevia and VM[j, i]:
            uv = 0.0                # a through via: the use of its cell on every layer (as in _astar)
            for L3 in range(nl):
                uv += U[L3, j, i]
            for L2 in range(nl):
                if L2 == L: continue
                if hard and uv > 0: continue
                ns = (L2 * NY + j) * NX + i
                if not fw[ns]:
                    if bw[ns]:
                        return True
                    fw[ns] = True; sf[tf] = ns; tf += 1
        # backward: one cell from the targets' side. Every move into s needs s itself enterable
        tb -= 1; s = sb[tb]
        L = s // PL; r = s % PL; j = r // NX; i = r % NX
        if not (hard and U[L, j, i] > 0):
            if FB[L, 2 * j, 2 * i] != 0:
                for k in range(8):
                    jj = j - DJ[k]; ii = i - DI[k]        # the cell a move of direction k into s starts from
                    if jj < 0 or jj >= NY or ii < 0 or ii >= NX: continue
                    if FB[L, 2 * jj + DJ[k], 2 * ii + DI[k]] == 0: continue
                    ns = (L * NY + jj) * NX + ii
                    if not bw[ns]:
                        if fw[ns]:
                            return True
                        bw[ns] = True; sb[tb] = ns; tb += 1
            uv = 0.0
            for L3 in range(nl):
                uv += U[L3, j, i]
            if usevia and VM[j, i] and not (hard and uv > 0):
                for L2 in range(nl):
                    if L2 == L: continue
                    ns = (L2 * NY + j) * NX + i
                    if not bw[ns]:
                        if fw[ns]:
                            return True
                        bw[ns] = True; sb[tb] = ns; tb += 1
    return False


@njit(cache=True)
def _reach_fwd(FB, U, VM, usevia, src, tgt_l, tgt_j, tgt_i, hard=False):
    """_reach as a one-sided flood fill from the sources (the reference the tests compare _reach with)"""
    nl, NY, NX = U.shape
    N = nl * NY * NX
    seen = np.zeros(N, np.bool_)
    istgt = np.zeros(N, np.bool_)
    for k in range(tgt_l.shape[0]):
        istgt[(tgt_l[k] * NY + tgt_j[k]) * NX + tgt_i[k]] = True
    st = np.empty(N, np.int64); top = 0
    for k in range(src.shape[0]):
        s = (src[k, 0] * NY + src[k, 1]) * NX + src[k, 2]
        if not seen[s]:
            seen[s] = True; st[top] = s; top += 1
    while top > 0:
        top -= 1; s = st[top]
        if istgt[s]:
            return True
        L = s // (NY * NX); r = s % (NY * NX); j = r // NX; i = r % NX
        for k in range(8):
            jj = j + DJ[k]; ii = i + DI[k]
            if jj < 0 or jj >= NY or ii < 0 or ii >= NX: continue
            if FB[L, 2 * jj, 2 * ii] == 0 or FB[L, 2 * j + DJ[k], 2 * i + DI[k]] == 0: continue
            if hard and U[L, jj, ii] > 0: continue
            ns = (L * NY + jj) * NX + ii
            if not seen[ns]:
                seen[ns] = True; st[top] = ns; top += 1
        if usevia and VM[j, i]:
            uv = 0.0
            for L3 in range(nl):
                uv += U[L3, j, i]
            for L2 in range(nl):
                if L2 == L: continue
                if hard and uv > 0: continue
                ns = (L2 * NY + j) * NX + i
                if not seen[ns]:
                    seen[ns] = True; st[top] = ns; top += 1
    return False

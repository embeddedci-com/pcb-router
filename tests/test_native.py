# The search kernels: the optional Rust extension (pcbroute_native) against the numba versions it replaces,
# and the coarse via mask (viamask.py) against Model.via_free. Same inputs must give the same answers,
# paths included (the router's results depend on the exact path, ties too).
import numpy as np
import pytest
from pcbroute import native
from pcbroute.astar import _astar, _reach, _reach_fwd
from pcbroute.model import Model
from pcbroute.router import Router
from pcbroute.stage import Ctx
from pcbroute.viamask import via_free_coarse
from tests.test_miniboard import build, planes_stage

try:
    import pcbroute_native as NAT
except ImportError:
    NAT = None
need_native = pytest.mark.skipif(NAT is None, reason='pcbroute_native not built (pip install ./native)')


def grid_case(rng, nl=3, ny=30, nx=40, block=0.25, usage=0.2, ntgt=1, nsrc=1, flat=False):
    """a random search problem: free mask with walls, usage, history; flat costs make many exact ties"""
    FB = (rng.random((nl, 2 * ny + 1, 2 * nx + 1)) > block).astype(np.uint8)
    U = (rng.random((nl, ny, nx)) < usage).astype(np.float32) * rng.integers(1, 3, (nl, ny, nx)).astype(np.float32)
    H = np.zeros((nl, ny, nx), np.float32) if flat else (rng.random((nl, ny, nx)) * 2).astype(np.float32)
    LF = np.ones(nl) if flat else 1.0 + rng.random(nl) * 0.5
    DM = np.ones((nl, 8)) if flat else 1.0 + (rng.random((nl, 8)) < 0.5) * 0.5
    VM = rng.random((ny, nx)) < 0.3
    S = np.stack([rng.integers(0, nl, nsrc), rng.integers(0, ny, nsrc), rng.integers(0, nx, nsrc)], 1).astype(np.int64)
    T = np.stack([rng.integers(0, nl, ntgt), rng.integers(0, ny, ntgt), rng.integers(0, nx, ntgt)], 1).astype(np.int64)
    for L, j, i in list(S) + list(T):
        FB[L, 2 * j, 2 * i] = 1
    return FB, U, H, LF, DM, VM, S, T


def cases(n=150):
    rng = np.random.default_rng(7)
    for t in range(n):
        flat = t % 3 == 0
        ntgt = [1, 3, 20, 40][t % 4]           # > 16 targets: the chamfer-field heuristic
        c = grid_case(rng, nl=1 + t % 4, ny=10 + t % 25, nx=12 + (7 * t) % 30, block=[0.1, 0.3, 0.45][t % 3],
                      usage=[0.0, 0.2, 0.5][t % 3], ntgt=ntgt, nsrc=1 + t % 3, flat=flat)
        args = dict(usevia=bool(t % 2), viacost=[6.0, 2.0][t % 2], pres=[0.0, 0.5, 20.0, 1000.0][t % 4],
                    turn=[0.0, 0.35][t % 2], w=[1.0, 1.5, 2.0][t % 3], hard=t % 5 == 0)
        yield c, args


@need_native
def test_native_astar_same_paths():
    nfound = 0
    for (FB, U, H, LF, DM, VM, S, T), a in cases():
        tl, tj, ti = T[:, 0].copy(), T[:, 1].copy(), T[:, 2].copy()
        ref = _astar(FB, U, H, LF, DM, VM, a['usevia'], a['viacost'], S, tl, tj, ti, a['pres'], a['turn'], a['w'], a['hard'])
        got = NAT.astar(FB, U, H, LF, DM, VM, a['usevia'], a['viacost'], S, tl, tj, ti, a['pres'], a['turn'], a['w'], a['hard'])
        assert got.dtype == np.int64 and got.shape == ref.shape and (got == ref).all(), a
        nfound += len(ref) > 0
    assert nfound > 50          # most cases have a path: the comparison isn't only of empty results


def test_reach_both_ways_same_as_one_way():
    """the two-sided flood fill (numba and native) answers as the one-sided one, and as the A*"""
    yes = 0
    for (FB, U, H, LF, DM, VM, S, T), a in cases(300):
        tl, tj, ti = T[:, 0].copy(), T[:, 1].copy(), T[:, 2].copy()
        ref = _reach_fwd(FB, U, VM, a['usevia'], S, tl, tj, ti, a['hard'])
        assert _reach(FB, U, VM, a['usevia'], S, tl, tj, ti, a['hard']) == ref
        if NAT is not None:
            assert NAT.reach(FB, U, VM, a['usevia'], S, tl, tj, ti, a['hard']) == ref
        # and the A* agrees: a path exactly when a target is reachable
        p = _astar(FB, U, H, LF, DM, VM, a['usevia'], a['viacost'], S, tl, tj, ti, a['pres'], a['turn'], a['w'], a['hard'])
        assert (len(p) > 0) == ref
        yes += ref
    assert 20 < yes < 290           # both answers are common


def test_reach_walled_in_target_and_open_field():
    """a target walled in by a ring of blocked fine points, sources in a large open field (and the reverse);
    hard walls of used cells; a target that is a source"""
    nl, ny, nx = 2, 60, 80
    FB = np.ones((nl, 2 * ny + 1, 2 * nx + 1), np.uint8); U = np.zeros((nl, ny, nx), np.float32)
    VM = np.zeros((ny, nx), bool); VM[5, 5] = VM[5, 75] = True
    FB[1, 2 * 30 - 1:2 * 30 + 2, 2 * 40 - 1:2 * 40 + 2] = 0; FB[1, 60, 80] = 1     # the cell's ring of fine points
    S = np.array([[0, 2, 3]], np.int64)
    for usevia in (False, True):
        for tgt in ([1, 30, 40], [1, 10, 10], [0, 59, 79]):
            for hard in (False, True):
                args = (FB, U, VM, usevia, S, np.array([tgt[0]]), np.array([tgt[1]]), np.array([tgt[2]]), hard)
                ref = _reach_fwd(*args)
                assert _reach(*args) == ref
                assert _reach(FB, U, VM, usevia, np.array([tgt], np.int64), np.array([0]), np.array([2]), np.array([3]), hard) \
                    == _reach_fwd(FB, U, VM, usevia, np.array([tgt], np.int64), np.array([0]), np.array([2]), np.array([3]), hard)
                if NAT is not None:
                    assert NAT.reach(*args) == ref
    # a wall of used cells across layer 0, hard: the far side is out of reach unless a via goes round it
    U[0, :, 50] = 1.0
    for usevia in (False, True):
        args = (FB, U, VM, usevia, S, np.array([0]), np.array([30]), np.array([70]), True)
        assert _reach(*args) == _reach_fwd(*args) == usevia
        if NAT is not None:
            assert NAT.reach(*args) == usevia
    assert _reach(FB, U, VM, False, S, np.array([0]), np.array([2]), np.array([3]), True)


@need_native
def test_native_reuses_buffers_across_sizes():
    """the per-thread scratch is reused: a big search, a small one, a big one again give fresh answers"""
    rng = np.random.default_rng(1)
    for ny, nx in [(60, 80), (5, 6), (60, 80), (1, 1), (30, 9)]:
        FB, U, H, LF, DM, VM, S, T = grid_case(rng, nl=2, ny=ny, nx=nx)
        tl, tj, ti = T[:, 0].copy(), T[:, 1].copy(), T[:, 2].copy()
        ref = _astar(FB, U, H, LF, DM, VM, True, 6.0, S, tl, tj, ti, 0.5, 0.35, 1.5, False)
        got = NAT.astar(FB, U, H, LF, DM, VM, True, 6.0, S, tl, tj, ti, 0.5, 0.35, 1.5, False)
        assert (got == ref).all() and got.shape == ref.shape


@need_native
def test_native_refuses_bad_input():
    rng = np.random.default_rng(2)
    FB, U, H, LF, DM, VM, S, T = grid_case(rng)
    tl, tj, ti = T[:, 0].copy(), T[:, 1].copy(), T[:, 2].copy()
    with pytest.raises(ValueError):           # a source outside the grid
        NAT.astar(FB, U, H, LF, DM, VM, True, 6.0, S + 1000, tl, tj, ti, 0.5, 0.35, 1.5, False)
    with pytest.raises(ValueError):           # fb not (layers, 2 ny + 1, 2 nx + 1)
        NAT.reach(FB[:, :-1], U, VM, True, S, tl, tj, ti, False)
    with pytest.raises(TypeError):            # wrong dtype
        NAT.reach(FB.astype(bool), U, VM, True, S, tl, tj, ti, False)
    # the dispatcher gives those to numba instead: a non-contiguous mask still routes
    FBn = np.repeat(FB, 2, axis=2)[:, :, ::2]
    a = (FB, U, H, LF, DM, VM, True, 6.0, S, tl, tj, ti, 0.5, 0.35, 1.5, False)
    assert (native.astar(FBn, *a[1:]) == _astar(*a)).all()


def test_dispatcher_falls_back_to_numba(monkeypatch):
    rng = np.random.default_rng(4)
    FB, U, H, LF, DM, VM, S, T = grid_case(rng)
    a = (FB, U, H, LF, DM, VM, True, 6.0, S, T[:, 0].copy(), T[:, 1].copy(), T[:, 2].copy(), 0.5, 0.35, 1.5, False)
    monkeypatch.setattr(native, '_N', None)
    assert (native.astar(*a) == _astar(*a)).all()
    assert native.reach(FB, U, VM, True, S, *a[9:12], False) == _reach(FB, U, VM, True, S, *a[9:12], False)
    assert native.backend() == 'numba'


def test_native_env_switch(monkeypatch):
    monkeypatch.setenv('PCBROUTE_NATIVE', '0')
    assert native._load() is None


# ---------------------------------------------------------------- coarse via mask
def _model(tmp_path):
    cfg, b = build(tmp_path)
    return Ctx(cfg, planes_stage(), []).m     # the planes context committed plane vias and stubs too


def test_via_free_coarse_matches_via_free(tmp_path):
    m = _model(tmp_path)
    nets = ['GND', '+1V0', 'S0', 'S3', 'brand-new-net']
    for net in nets:
        full = m.via_free(net)
        for j0, nj, i0, ni in [(0, (m.NYF + 1) // 2, 0, (m.NXF + 1) // 2), (0, 10, 4, 30), (37, 50, 61, 80),
                               (m.NYF - 3, 10, m.NXF - 5, 10), (2, 0, 2, 0)]:
            ref = full[j0:j0 + 2 * nj:2, i0:i0 + 2 * ni:2]
            got = via_free_coarse(m, net, j0, nj, i0, ni)
            assert got.shape == ref.shape and (got == ref).all(), (net, j0, nj, i0, ni)
        assert full[::2, ::2].any() and not full[::2, ::2].all()


def test_via_free_coarse_on_a_box_view_and_with_neck_and_ties(tmp_path):
    m = _model(tmp_path)
    # a neck-down region and exact ties: clearance distances set to the threshold at some points
    m.NKH[:, :m.NXF // 3] = np.float32(0.05); m.NKC[:, :m.NXF // 3] = np.float32(0.08)
    D1, N1, D2, N2 = m.F['In2.Cu']
    need = np.float32(m.via_drill / 2 + m.R.hole_clearance + m.M)
    D1[::7, ::5] = need; D2[::11, ::3] = need
    r = Router(m, (0, 0, 14, 10), ['F.Cu', 'In2.Cu', 'B.Cu'])
    for hc in (m.R.hole_clearance, 0.0):        # without the hole clearance the copper clearance decides
      m.R.hole_clearance = hc
      for box in [(10, 60, 20, 90), r.full]:
        j0, j1, i0, i1 = box
        fj0, fi0 = 2 * j0, 2 * i0; fh, fw = 2 * (j1 - j0) + 1, 2 * (i1 - i0) + 1
        mv, oj, oi = r._model_view(fj0, fh, fi0, fw)
        for net in ('GND', 'S1', '+1V0'):
            ref = mv.via_free(net)[oj:oj + 2 * (j1 - j0):2, oi:oi + 2 * (i1 - i0):2]
            got = via_free_coarse(mv, net, oj, j1 - j0, oi, i1 - i0)
            assert (got == ref).all()


def test_via_free_coarse_respects_an_overridden_via_free(tmp_path):
    m = _model(tmp_path)
    m.via_free = lambda net: np.zeros((m.NYF, m.NXF), bool)
    assert not via_free_coarse(m, 'GND', 0, 20, 0, 20).any()
    class Sub(Model):
        def via_free(self, net):
            return np.ones((self.NYF, self.NXF), bool)
    m2 = object.__new__(Sub); m2.__dict__.update({k: v for k, v in m.__dict__.items() if k != 'via_free'})
    assert via_free_coarse(m2, 'GND', 0, 20, 0, 20).all()


@need_native
def test_native_takes_strided_usage_and_history():
    """the router passes boxes of its usage and history arrays as views: same answer as contiguous copies"""
    rng = np.random.default_rng(5)
    for t in range(30):
        FB, U, H, LF, DM, VM, S, T = grid_case(rng, nl=3, ny=40, nx=50, usage=0.3)
        j0, i0 = 3 + t % 5, 2 + t % 7
        Ub = np.zeros((3, 60, 70), np.float32); Hb = np.zeros((3, 60, 70), np.float32)
        Ub[:, j0:j0 + 40, i0:i0 + 50] = U; Hb[:, j0:j0 + 40, i0:i0 + 50] = H
        Uv, Hv = Ub[:, j0:j0 + 40, i0:i0 + 50], Hb[:, j0:j0 + 40, i0:i0 + 50]
        assert not Uv.flags['C_CONTIGUOUS']
        tl, tj, ti = T[:, 0].copy(), T[:, 1].copy(), T[:, 2].copy()
        for hard in (False, True):
            ref = _astar(FB, U, H, LF, DM, VM, True, 6.0, S, tl, tj, ti, 2.0, 0.35, 1.5, hard)
            got = NAT.astar(FB, Uv, Hv, LF, DM, VM, True, 6.0, S, tl, tj, ti, 2.0, 0.35, 1.5, hard)
            assert got.shape == ref.shape and (got == ref).all()
            assert NAT.reach(FB, Uv, VM, True, S, tl, tj, ti, hard) == _reach_fwd(FB, U, VM, True, S, tl, tj, ti, hard)


def test_components_never_hide_a_path():
    """different components -> the A* finds no path (soft searches); and they do say no often enough to matter"""
    from pcbroute.components import labels, connected
    no = 0
    for (FB, U, H, LF, DM, VM, S, T), a in cases(300):
        if a['hard']:
            continue
        nl, ny, nx = U.shape
        lab = labels(FB, VM, a['usevia'], nl, ny, nx)
        p = _astar(FB, U, H, LF, DM, VM, a['usevia'], a['viacost'], S, T[:, 0].copy(), T[:, 1].copy(), T[:, 2].copy(),
                   a['pres'], a['turn'], a['w'], False)
        if not connected(lab, S, T):
            no += 1
            assert len(p) == 0
        assert connected(lab, S, T) or not _reach_fwd(FB, U, VM, a['usevia'], S, T[:, 0].copy(), T[:, 1].copy(), T[:, 2].copy(), False)
    assert no >= 1
    # a target walled in by blocked fine points: a different component; a via spot inside the wall joins it
    nl, ny, nx = 2, 20, 30
    FB = np.ones((nl, 2 * ny + 1, 2 * nx + 1), np.uint8); FB[0, 19:22, 29:32] = 0; FB[0, 20, 30] = 1
    VM = np.zeros((ny, nx), bool)
    S = np.array([[0, 1, 1]], np.int64); T = np.array([[0, 10, 15]], np.int64)
    assert not connected(labels(FB, VM, True, nl, ny, nx), S, T)
    VM[10, 15] = VM[1, 1] = True          # down at the source, up inside the wall
    assert connected(labels(FB, VM, True, nl, ny, nx), S, T) and not connected(labels(FB, VM, False, nl, ny, nx), S, T)


def test_freemask_same_as_model_free(tmp_path):
    """shared class masks with the net's own tiles patched == Model.free, before and after copper is added"""
    from pcbroute.freemask import FreeMasks
    m = _model(tmp_path)
    m.NKH[:, :m.NXF // 4] = np.float32(0.05); m.NKC[:, :m.NXF // 4] = np.float32(0.08)     # a neck region
    fm = FreeMasks(m); fm.min_frac = 0.0
    assert fm.usable()
    boxes = [(0, m.NYF, 0, m.NXF), (10, 60, 20, 90), (m.NYF - 7, 20, m.NXF - 9, 30), (33, 1, 0, m.NXF)]
    for rnd in range(2):
        for L in ['F.Cu', 'In2.Cu', 'B.Cu']:
            for net in ['GND', '+1V0', 'S0', 'S4', 'never-seen']:
                for w in (0.1, 0.15):
                    full = m.free(L, net, w)
                    for fj0, fh, fi0, fw in boxes:
                        got = fm.free(L, net, w, fj0, fh, fi0, fw)
                        ref = full[fj0:fj0 + fh, fi0:fi0 + fw]
                        assert got.shape == ref.shape and (got == ref).all(), (rnd, L, net, w, fj0, fi0)
        # new copper: the shared masks and the tile index follow the model
        m.add_route('S1', [('In2.Cu', (3.0, 3.0), (9.0, 7.0), 0.1)], [(9.0, 7.0)])
    assert fm.stats['shared'] > 6


def test_own_cost_leaves_the_history_alone(tmp_path):
    """Router.own_cost is taken off a copy of the box's costs (the native path gets views): Hc is unchanged"""
    m = _model(tmp_path)
    r = Router(m, (0, 0, 14, 10), ['F.Cu', 'In2.Cu', 'B.Cu'])
    r.set_net('S0', 0.1, None, True)
    r.Hc = r.Hc + np.float32(1.0)
    cells = np.array([[0, j, i] for j in range(5, 40) for i in range(5, 60)], np.int64)
    r.own_cost['S0'] = (cells, np.full(len(cells), 0.5, np.float32))
    before = r.Hc.copy()
    S = np.array([[0, 10, 10]], np.int64); T = np.array([[0, 30, 50]], np.int64)
    for box in [(0, 60, 0, 80), r.full]:
        r._search('S0', S, T, 0.5, box)
        assert (r.Hc == before).all()


@need_native
def test_transition_cost_parity():
    rng = np.random.default_rng(271)
    for nl in (2, 3, 5):
        FB, U, H, LF, DM, VM, S, T = grid_case(rng, nl=nl, block=0, usage=0)
        mask = rng.random((nl * (nl - 1) // 2, 32, 44)) < 0.7
        args = (FB, U, H, LF, DM, VM, True, 6., S, *T.T.copy(), 0., 0.35, 1., False, mask[:, 1:31, 2:42], 18.)
        assert np.array_equal(NAT.astar(*args), _astar(*args))


def test_no_intermediate_hop_on_one_barrel():
    FB, U, H, LF, DM, VM, _, _ = grid_case(np.random.default_rng(5), nl=3, ny=1, nx=1, flat=True, block=0, usage=0)
    VM[:] = True
    mask = np.array([False, True, False]).reshape(3, 1, 1)
    args = (FB, U, H, LF, DM, VM, True, 6., np.array([[0, 0, 0]]), np.array([2]),
            np.array([0]), np.array([0]), 0., 0., 1., False, mask, 24.)
    for search in (_astar, native.astar):
        assert search(*args).tolist() == [[0, 0, 0], [2, 0, 0]]

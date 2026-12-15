# native.py : the search kernels the router calls, native when the optional Rust extension is installed
#
# `pcb-router-native` (the crate in native/, module `pcbroute_native`) has ports of astar._astar and
# astar._reach that return the same paths (same costs, same tie-breaking) about twice as fast: one entry
# per open cell in an indexed 4-ary heap, and per-cell buffers reused across calls. Without it, or with
# PCBROUTE_NATIVE=0, the numba versions run. Inputs the extension refuses (an unexpected dtype or a
# non-contiguous array) go to numba too.
import os
from .astar import _astar, _reach

ABI = 2         # the kernel signatures this module calls; pcbroute_native.ABI must match


def _load():
    if os.environ.get('PCBROUTE_NATIVE', '1').strip().lower() in ('0', 'no', 'false', 'off'):
        return None
    try:
        import pcbroute_native as n
    except ImportError:
        return None
    return n if getattr(n, 'ABI', None) == ABI else None


_N = _load()
NATIVE = _N is not None


def backend():
    """'native <version>' or 'numba' (for logs and --version)"""
    return 'native %s' % _N.__version__ if _N is not None else 'numba'


FALLBACKS = {}


def _fallback(name, e):
    """the native kernel refused a call: numba takes it. Counted, and said once per kind, so a run that mixes
    both kernels shows it"""
    import sys
    FALLBACKS[name] = FALLBACKS.get(name, 0) + 1
    if FALLBACKS[name] == 1:
        print('native %s refused a call, numba takes it (%r)' % (name, e), file=sys.stderr)


def astar(FB, U, H, LF, DM, VM, usevia, viacost, src, tgt_l, tgt_j, tgt_i, pres, turn, w=1.0, hard=False, breaks=None, penalty=0.0):
    """astar._astar: the cheapest path (weighted by w) from any source cell to any target, (n, 3) int64"""
    if _N is not None:
        try:
            return _N.astar(FB, U, H, LF, DM, VM, usevia, viacost, src, tgt_l, tgt_j, tgt_i, pres, turn, w, hard, breaks, penalty)
        except (TypeError, ValueError) as e:
            _fallback('astar', e)
    return _astar(FB, U, H, LF, DM, VM, usevia, viacost, src, tgt_l, tgt_j, tgt_i, pres, turn, w, hard, breaks, penalty)


def reach(FB, U, VM, usevia, src, tgt_l, tgt_j, tgt_i, hard=False):
    """astar._reach: is any target reachable at all"""
    if _N is not None:
        try:
            return _N.reach(FB, U, VM, usevia, src, tgt_l, tgt_j, tgt_i, hard)
        except (TypeError, ValueError) as e:
            _fallback('reach', e)
    return _reach(FB, U, VM, usevia, src, tgt_l, tgt_j, tgt_i, hard)

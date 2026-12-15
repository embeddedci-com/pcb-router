//! Native kernels for pcb-router: the grid A* and the reachability flood fill of `pcbroute/astar.py`.
//!
//! Both are ports of the numba functions `_astar` and `_reach`: the same moves, the same costs in the
//! same floating-point order (f64, no fused multiply-add) and the same pop order of the open list (a
//! min-heap on (f, g, cell), the order Python's heapq gives the tuples), so they return the same paths.
//! The open list is an indexed 4-ary heap with one entry per cell (see `Open`).
//! What differs is the bookkeeping: the per-cell arrays (g, came-from, direction, closed, target) live in
//! a per-thread scratch that is reused across calls and invalidated with a generation stamp, so a search
//! costs the cells it touches, not the size of the grid.
use numpy::ndarray::ArrayView3;
use numpy::{PyArray1, PyArray2, PyArrayMethods, PyReadonlyArray1, PyReadonlyArray2, PyReadonlyArray3, PyUntypedArrayMethods};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use std::cell::RefCell;

const DJ: [i64; 8] = [-1, -1, 0, 1, 1, 1, 0, -1];
const DI: [i64; 8] = [0, 1, 1, 1, 0, -1, -1, -1];

/// per-cell state of one search (g, came-from, direction), valid when `stamp` equals the generation
#[derive(Clone, Copy)]
struct Node {
    g: f64,
    came: u32,
    stamp: u32,
    pos: u32, // index in the open list, NONE when not in it
    dir: i8,
}

const NONE: u32 = u32::MAX;

/// reusable per-thread buffers: the node array (stamped, so a search costs the cells it touches) and
/// two bitsets (closed / seen, targets) cleared per call (one bit per cell: 350 kB for 2.8 M cells)
struct Scratch {
    gen: u32,
    nodes: Vec<Node>,
    closed: Vec<u64>,
    tgt: Vec<u64>,
}

impl Scratch {
    fn new() -> Self {
        Scratch { gen: 0, nodes: vec![], closed: vec![], tgt: vec![] }
    }

    /// a new generation for n cells (stamps are cleared when they wrap around)
    fn begin(&mut self, n: usize, with_nodes: bool) {
        if with_nodes && self.nodes.len() < n {
            self.nodes.resize(n, Node { g: 0.0, came: NONE, stamp: 0, pos: NONE, dir: -1 });
        }
        if self.gen == u32::MAX {
            self.nodes.iter_mut().for_each(|x| x.stamp = 0);
            self.gen = 0;
        }
        self.gen += 1;
        let w = n.div_ceil(64);
        self.closed.clear();
        self.closed.resize(w, 0);
        self.tgt.clear();
        self.tgt.resize(w, 0);
    }

    /// buffers larger than `keep` cells are given back (a whole-board search shouldn't pin its memory)
    fn shrink(&mut self, keep: usize) {
        if self.nodes.len() > keep || self.closed.len() * 64 > keep {
            *self = Scratch::new();
        }
    }

    #[inline(always)]
    fn node(&self, s: usize) -> Node {
        let n = self.nodes[s];
        if n.stamp == self.gen { n } else { Node { g: 1e18, came: NONE, stamp: 0, pos: NONE, dir: -1 } }
    }
    #[inline(always)]
    fn g(&self, s: usize) -> f64 {
        let n = &self.nodes[s];
        if n.stamp == self.gen { n.g } else { 1e18 }
    }
    #[inline(always)]
    fn pos(&self, s: usize) -> u32 {
        let n = &self.nodes[s];
        if n.stamp == self.gen { n.pos } else { NONE }
    }
    #[inline(always)]
    fn set(&mut self, s: usize, g: f64, came: u32, dir: i8) {
        let pos = self.pos(s);
        self.nodes[s] = Node { g, came, stamp: self.gen, pos, dir };
    }
}

#[inline(always)]
fn bit(b: &[u64], s: usize) -> bool {
    (b[s >> 6] >> (s & 63)) & 1 != 0
}
#[inline(always)]
fn setbit(b: &mut [u64], s: usize) {
    b[s >> 6] |= 1 << (s & 63);
}

thread_local! {
    static SCRATCH: RefCell<Scratch> = RefCell::new(Scratch::new());
}

/// open-list entry, ordered by (f, g, cell) like the tuples on the numba version's heapq
#[derive(Clone, Copy)]
struct Entry {
    f: f64,
    g: f64,
    s: u32,
}
impl Entry {
    #[inline(always)]
    fn lt(&self, o: &Entry) -> bool {
        self.f < o.f || (self.f == o.f && (self.g < o.g || (self.g == o.g && self.s < o.s)))
    }
}

/// a 4-ary min-heap holding one entry per open cell, with decrease-key (positions kept in the nodes).
/// It pops in the same order as a heap with stale duplicates (the numba version), which skips an entry
/// that isn't the cell's latest: a cell's g only ever drops, by more than the skip tolerance.
struct Open {
    h: Vec<Entry>,
}
impl Open {
    #[inline(always)]
    fn place(&mut self, k: usize, e: Entry, nodes: &mut [Node]) {
        self.h[k] = e;
        nodes[e.s as usize].pos = k as u32;
    }
    fn up(&mut self, mut k: usize, e: Entry, nodes: &mut [Node]) {
        while k > 0 {
            let p = (k - 1) / 4;
            if !e.lt(&self.h[p]) {
                break;
            }
            let pe = self.h[p];
            self.place(k, pe, nodes);
            k = p;
        }
        self.place(k, e, nodes);
    }
    fn down(&mut self, mut k: usize, e: Entry, nodes: &mut [Node]) {
        let n = self.h.len();
        loop {
            let c0 = 4 * k + 1;
            if c0 >= n {
                break;
            }
            let mut m = c0;
            for c in c0 + 1..(c0 + 4).min(n) {
                if self.h[c].lt(&self.h[m]) {
                    m = c;
                }
            }
            if !self.h[m].lt(&e) {
                break;
            }
            let me = self.h[m];
            self.place(k, me, nodes);
            k = m;
        }
        self.place(k, e, nodes);
    }
    /// insert, or lower the key of a cell already in the list
    fn push(&mut self, e: Entry, nodes: &mut [Node]) {
        let p = nodes[e.s as usize].pos;
        if p != NONE {
            self.up(p as usize, e, nodes);
        } else {
            self.h.push(e);
            let k = self.h.len() - 1;
            self.up(k, e, nodes);
        }
    }
    fn pop(&mut self, nodes: &mut [Node]) -> Option<Entry> {
        let top = *self.h.first()?;
        nodes[top.s as usize].pos = NONE;
        let last = self.h.pop().unwrap();
        if !self.h.is_empty() {
            self.down(0, last, nodes);
        }
        Some(top)
    }
}

/// octile distance from every cell to the nearest target (two-pass chamfer): `astar._tfield`
fn tfield(ny: usize, nx: usize, tj: &[i64], ti: &[i64]) -> Vec<f64> {
    let mut d = vec![1e18f64; ny * nx];
    for t in 0..tj.len() {
        d[tj[t] as usize * nx + ti[t] as usize] = 0.0;
    }
    for j in 0..ny {
        for i in 0..nx {
            let mut v = d[j * nx + i];
            if i > 0 && d[j * nx + i - 1] + 1.0 < v {
                v = d[j * nx + i - 1] + 1.0;
            }
            if j > 0 {
                if d[(j - 1) * nx + i] + 1.0 < v {
                    v = d[(j - 1) * nx + i] + 1.0;
                }
                if i > 0 && d[(j - 1) * nx + i - 1] + 1.414 < v {
                    v = d[(j - 1) * nx + i - 1] + 1.414;
                }
                if i + 1 < nx && d[(j - 1) * nx + i + 1] + 1.414 < v {
                    v = d[(j - 1) * nx + i + 1] + 1.414;
                }
            }
            d[j * nx + i] = v;
        }
    }
    for j in (0..ny).rev() {
        for i in (0..nx).rev() {
            let mut v = d[j * nx + i];
            if i + 1 < nx && d[j * nx + i + 1] + 1.0 < v {
                v = d[j * nx + i + 1] + 1.0;
            }
            if j + 1 < ny {
                if d[(j + 1) * nx + i] + 1.0 < v {
                    v = d[(j + 1) * nx + i] + 1.0;
                }
                if i + 1 < nx && d[(j + 1) * nx + i + 1] + 1.414 < v {
                    v = d[(j + 1) * nx + i + 1] + 1.414;
                }
                if i > 0 && d[(j + 1) * nx + i - 1] + 1.414 < v {
                    v = d[(j + 1) * nx + i - 1] + 1.414;
                }
            }
            d[j * nx + i] = v;
        }
    }
    d
}

/// the A* heuristic: `astar._h` (a loop over a few targets, the chamfer field for many)
struct Heur<'a> {
    tj: &'a [i64],
    ti: &'a [i64],
    tf: Vec<f64>,
    nx: usize,
}
impl Heur<'_> {
    #[inline(always)]
    fn h(&self, j: i64, i: i64) -> f64 {
        if self.tj.len() <= 16 {
            let mut hb = 1e18f64;
            for t in 0..self.tj.len() {
                let dj = (self.tj[t] - j).abs();
                let di = (self.ti[t] - i).abs();
                let v = dj.max(di) as f64 + 0.414 * (dj.min(di) as f64);
                if v < hb {
                    hb = v;
                }
            }
            hb
        } else {
            self.tf[j as usize * self.nx + i as usize]
        }
    }
}

/// the grid and the inputs both searches share
struct Grid<'a> {
    fb: &'a [u8],
    u: ArrayView3<'a, f32>, // any strides: the router passes a box of its usage array without a copy
    vm: &'a [u8],
    vm_nx: usize,
    nl: usize,
    ny: usize,
    nx: usize,
    usevia: bool,
    hard: bool,
}

impl Grid<'_> {
    /// a planar step of direction k from (l, j, i) is allowed: inside the grid, free at the cell and at the
    /// fine point between the two cells, and not on another net's cell when `hard`. -> the next cell
    #[inline(always)]
    fn step(&self, l: usize, j: i64, i: i64, k: usize) -> Option<usize> {
        let (ny, nx) = (self.ny as i64, self.nx as i64);
        let jj = j + DJ[k];
        let ii = i + DI[k];
        if jj < 0 || jj >= ny || ii < 0 || ii >= nx {
            return None;
        }
        let fw = 2 * self.nx + 1;
        let fbl = l * (2 * self.ny + 1) * fw;
        let c2 = (l * self.ny + jj as usize) * self.nx + ii as usize;
        // SAFETY: `grid` checked that fb holds nl layers of (2 ny + 1, 2 nx + 1) points and u (nl, ny, nx) cells;
        // l < nl and (jj, ii) is inside the grid, so the cell, its fine point and the one between are inside
        unsafe {
            if *self.fb.get_unchecked(fbl + (2 * jj) as usize * fw + (2 * ii) as usize) == 0
                || *self.fb.get_unchecked(fbl + (2 * j + DJ[k]) as usize * fw + (2 * i + DI[k]) as usize) == 0
            {
                return None;
            }
            if self.hard && *self.u.uget((l, jj as usize, ii as usize)) > 0.0 {
                return None;
            }
        }
        Some(c2)
    }

    /// the use of cell (j, i) summed over the layers, in layer order (as the numba version adds it up)
    #[inline(always)]
    fn column(&self, j: usize, i: usize) -> f64 {
        let mut uv = 0.0f64;
        for l in 0..self.nl {
            uv += self.u[(l, j, i)] as f64;
        }
        uv
    }

    #[inline(always)]
    fn via_here(&self, j: i64, i: i64) -> bool {
        self.usevia && self.vm[j as usize * self.vm_nx + i as usize] != 0
    }
}

const KEEP_CELLS: usize = 1 << 24; // scratch kept between calls: 16M cells (~400 MB at most)

#[allow(clippy::too_many_arguments)]
fn astar_core(
    gr: &Grid, h: &ArrayView3<f32>, lf: &[f64], dm: &[f64], viacost: f64, src: &[i64], tl: &[i64], tj: &[i64], ti: &[i64],
    pres: f64, turn: f64, w: f64, breaks: Option<ArrayView3<bool>>, penalty: f64,
) -> Vec<i64> {
    let (nl, ny, nx) = (gr.nl, gr.ny, gr.nx);
    let plane = ny * nx;
    let heur = Heur { tj, ti, tf: if tj.len() > 16 { tfield(ny, nx, tj, ti) } else { vec![] }, nx };
    SCRATCH.with(|sc| {
        let mut sc = sc.borrow_mut();
        let sc = &mut *sc;
        sc.begin(nl * plane, true);
        for k in 0..tl.len() {
            setbit(&mut sc.tgt, (tl[k] as usize * ny + tj[k] as usize) * nx + ti[k] as usize);
        }
        let mut heap = Open { h: Vec::new() };
        for k in 0..src.len() / 3 {
            let (j, i) = (src[3 * k + 1], src[3 * k + 2]);
            let s = (src[3 * k] as usize * ny + j as usize) * nx + i as usize;
            if sc.g(s) > 0.0 {
                sc.set(s, 0.0, NONE, -1);
                heap.push(Entry { f: w * heur.h(j, i), g: 0.0, s: s as u32 }, &mut sc.nodes);
            }
        }
        let mut out = Vec::new();
        while let Some(Entry { g: gs, s, .. }) = heap.pop(&mut sc.nodes) {
            let su = s as usize;
            let nd = sc.node(su);
            if gs > nd.g + 1e-9 || bit(&sc.closed, su) {
                continue;
            }
            setbit(&mut sc.closed, su); // never reopened: with w > 1 reopening re-expands the same cells over and over
            if bit(&sc.tgt, su) {
                let mut c = s;
                while c != NONE {
                    let cu = c as usize;
                    let r = cu % plane;
                    out.extend_from_slice(&[(cu / plane) as i64, (r / nx) as i64, (r % nx) as i64]);
                    c = sc.node(cu).came;
                }
                break;
            }
            let l = su / plane;
            let r = su % plane;
            let j = (r / nx) as i64;
            let i = (r % nx) as i64;
            let d0 = nd.dir as i64;
            let lfl = lf[l];
            for k in 0..8usize {
                let Some(c2) = gr.step(l, j, i, k) else { continue };
                let step = if DJ[k] != 0 && DI[k] != 0 { 1.414 } else { 1.0 };
                let (jj, ii) = ((j + DJ[k]) as usize, (i + DI[k]) as usize);
                // SAFETY: step() returned the cell, so (l, jj, ii) is inside u, and h has u's shape
                let (hv, uv) = unsafe { (*h.uget((l, jj, ii)) as f64, *gr.u.uget((l, jj, ii)) as f64) };
                let mut c = step * lfl * dm[l * 8 + k] * (1.0 + hv) * (1.0 + pres * uv);
                if d0 >= 0 && k as i64 != d0 {
                    let a = (k as i64 - d0).rem_euclid(8);
                    let b = (d0 - k as i64).rem_euclid(8);
                    let dd = if a < b { a } else { b };
                    c += turn * (if dd == 1 { 1.0 } else if dd == 2 { 3.0 } else { 8.0 });
                }
                let ng = gs + c;
                if !bit(&sc.closed, c2) && ng < sc.g(c2) - 1e-9 {
                    sc.set(c2, ng, s, k as i8);
                    heap.push(Entry { f: ng + w * heur.h(j + DJ[k], i + DI[k]), g: ng, s: c2 as u32 }, &mut sc.nodes);
                }
            }
            // No second transition on the same barrel to bypass the return penalty.
            if gr.via_here(j, i) && (breaks.is_none() || d0 >= 0 || nd.came == NONE) {
                // a through via occupies its cell on every layer: it pays for (and in hard mode is stopped by)
                // the use of that cell on all of them
                let (ju, iu) = (j as usize, i as usize);
                let uv = gr.column(ju, iu);
                for l2 in 0..nl {
                    if l2 == l || (gr.hard && uv > 0.0) {
                        continue;
                    }
                    let c2 = (l2 * ny + ju) * nx + iu;
                    let mut ng = gs + viacost * (1.0 + h[(l2, ju, iu)] as f64) * (1.0 + pres * uv);
                    if let Some(ref mask) = breaks {
                        let hi = l.max(l2);
                        if mask[(hi * (hi - 1) / 2 + l.min(l2), ju, iu)] {
                            ng += penalty;
                        }
                    }
                    if !bit(&sc.closed, c2) && ng < sc.g(c2) - 1e-9 {
                        sc.set(c2, ng, s, -1);
                        heap.push(Entry { f: ng + w * heur.h(j, i), g: ng, s: c2 as u32 }, &mut sc.nodes);
                    }
                }
            }
        }
        sc.shrink(KEEP_CELLS);
        // the path was collected target first
        let n = out.len() / 3;
        for k in 0..n / 2 {
            for c in 0..3 {
                out.swap(3 * k + c, 3 * (n - 1 - k) + c);
            }
        }
        out
    })
}

/// `astar._reach`: two flood fills, from the sources and backwards from the targets, a cell each in turn;
/// no as soon as either side runs out, yes when they meet (see the numba version for why it is exact)
fn reach_core(gr: &Grid, src: &[i64], tl: &[i64], tj: &[i64], ti: &[i64]) -> bool {
    let (nl, ny, nx) = (gr.nl, gr.ny, gr.nx);
    let plane = ny * nx;
    let fw = 2 * nx + 1;
    SCRATCH.with(|sc| {
        let mut sc = sc.borrow_mut();
        let sc = &mut *sc;
        sc.begin(nl * plane, false);
        let (fwd, bwd) = (&mut sc.closed, &mut sc.tgt);
        // the stacks hold the coordinates too: no divisions per cell
        let mut sf: Vec<(u32, u16, u16, u16)> = Vec::new();
        let mut sb: Vec<(u32, u16, u16, u16)> = Vec::new();
        for k in 0..src.len() / 3 {
            let (l, j, i) = (src[3 * k] as usize, src[3 * k + 1] as usize, src[3 * k + 2] as usize);
            let s = (l * ny + j) * nx + i;
            if !bit(fwd, s) {
                setbit(fwd, s);
                sf.push((s as u32, l as u16, j as u16, i as u16));
            }
        }
        for k in 0..tl.len() {
            let (l, j, i) = (tl[k] as usize, tj[k] as usize, ti[k] as usize);
            let s = (l * ny + j) * nx + i;
            if bit(fwd, s) {
                return true;
            }
            if !bit(bwd, s) {
                setbit(bwd, s);
                sb.push((s as u32, l as u16, j as u16, i as u16));
            }
        }
        let found = loop {
            let (Some(&(_, l, j, i)), true) = (sf.last(), !sb.is_empty()) else { break false };
            sf.pop();
            // forward: one cell from the sources' side
            let (l, j, i) = (l as usize, j as i64, i as i64);
            let mut met = false;
            for k in 0..8usize {
                if let Some(c2) = gr.step(l, j, i, k) {
                    if !bit(fwd, c2) {
                        if bit(bwd, c2) {
                            met = true;
                            break;
                        }
                        setbit(fwd, c2);
                        sf.push((c2 as u32, l as u16, (j + DJ[k]) as u16, (i + DI[k]) as u16));
                    }
                }
            }
            if !met && gr.via_here(j, i) && !(gr.hard && gr.column(j as usize, i as usize) > 0.0) {
                for l2 in 0..nl {
                    let c2 = (l2 * ny + j as usize) * nx + i as usize;
                    if l2 == l || bit(fwd, c2) {
                        continue;
                    }
                    if bit(bwd, c2) {
                        met = true;
                        break;
                    }
                    setbit(fwd, c2);
                    sf.push((c2 as u32, l2 as u16, j as u16, i as u16));
                }
            }
            if met {
                break true;
            }
            // backward: one cell from the targets' side; every move into it needs the cell itself enterable
            let (_, l, j, i) = sb.pop().unwrap();
            let (l, j, i) = (l as usize, j as i64, i as i64);
            if gr.hard && gr.u[(l, j as usize, i as usize)] > 0.0 {
                continue;
            }
            let fbl = &gr.fb[l * (2 * ny + 1) * fw..(l + 1) * (2 * ny + 1) * fw];
            if fbl[(2 * j) as usize * fw + (2 * i) as usize] != 0 {
                for k in 0..8usize {
                    let jj = j - DJ[k];
                    let ii = i - DI[k]; // where a move of direction k into this cell starts
                    if jj < 0 || jj >= ny as i64 || ii < 0 || ii >= nx as i64 {
                        continue;
                    }
                    if fbl[(2 * jj + DJ[k]) as usize * fw + (2 * ii + DI[k]) as usize] == 0 {
                        continue;
                    }
                    let c2 = (l * ny + jj as usize) * nx + ii as usize;
                    if !bit(bwd, c2) {
                        if bit(fwd, c2) {
                            met = true;
                            break;
                        }
                        setbit(bwd, c2);
                        sb.push((c2 as u32, l as u16, jj as u16, ii as u16));
                    }
                }
            }
            if !met && gr.via_here(j, i) && !(gr.hard && gr.column(j as usize, i as usize) > 0.0) {
                for l2 in 0..nl {
                    let c2 = (l2 * ny + j as usize) * nx + i as usize;
                    if l2 == l || bit(bwd, c2) {
                        continue;
                    }
                    if bit(fwd, c2) {
                        met = true;
                        break;
                    }
                    setbit(bwd, c2);
                    sb.push((c2 as u32, l2 as u16, j as u16, i as u16));
                }
            }
            if met {
                break true;
            }
        };
        sc.shrink(KEEP_CELLS);
        found
    })
}

fn slice<'a, T>(a: Result<&'a [T], numpy::NotContiguousError>, name: &str) -> PyResult<&'a [T]> {
    a.map_err(|_| PyValueError::new_err(format!("{name} must be C-contiguous")))
}

fn check_cell(l: i64, j: i64, i: i64, nl: usize, ny: usize, nx: usize) -> PyResult<()> {
    if l < 0 || l >= nl as i64 || j < 0 || j >= ny as i64 || i < 0 || i >= nx as i64 {
        return Err(PyValueError::new_err("a source or target cell is outside the grid"));
    }
    Ok(())
}

/// validates the shared inputs; -> (grid, src, tgt_l, tgt_j, tgt_i)
#[allow(clippy::too_many_arguments, clippy::type_complexity)]
fn grid<'a>(
    fb: &'a PyReadonlyArray3<u8>, u: &'a PyReadonlyArray3<f32>, vm: &'a PyReadonlyArray2<bool>, usevia: bool,
    src: &'a PyReadonlyArray2<i64>, tgt_l: &PyReadonlyArray1<i64>, tgt_j: &PyReadonlyArray1<i64>,
    tgt_i: &PyReadonlyArray1<i64>, hard: bool,
) -> PyResult<(Grid<'a>, &'a [i64], Vec<i64>, Vec<i64>, Vec<i64>)> {
    let us = u.shape();
    let (nl, ny, nx) = (us[0], us[1], us[2]);
    let fs = fb.shape();
    if fs[0] < nl || fs[1] != 2 * ny + 1 || fs[2] != 2 * nx + 1 {
        return Err(PyValueError::new_err("fb must be (layers, 2 ny + 1, 2 nx + 1) for u of (layers, ny, nx)"));
    }
    let vs = vm.shape();
    if usevia && (vs[0] < ny || vs[1] < nx) {
        return Err(PyValueError::new_err("the via mask is smaller than the grid"));
    }
    if nl * ny * nx >= NONE as usize || nl > 65535 || ny > 65535 || nx > 65535 {
        return Err(PyValueError::new_err("grid too large (2^32 cells or 65535 a side)"));
    }
    let ss = src.shape();
    if ss[1] != 3 {
        return Err(PyValueError::new_err("src must be (n, 3)"));
    }
    let src = slice(src.as_slice(), "src")?;
    let (tl, tj, ti) = (tgt_l.as_array().to_vec(), tgt_j.as_array().to_vec(), tgt_i.as_array().to_vec());
    if tj.len() != tl.len() || ti.len() != tl.len() {
        return Err(PyValueError::new_err("tgt_l, tgt_j and tgt_i must have the same length"));
    }
    for k in 0..src.len() / 3 {
        check_cell(src[3 * k], src[3 * k + 1], src[3 * k + 2], nl, ny, nx)?;
    }
    for k in 0..tl.len() {
        check_cell(tl[k], tj[k], ti[k], nl, ny, nx)?;
    }
    let vmb = slice(vm.as_slice(), "vm")?;
    // numpy bools are one byte, 0 or 1
    let vmb: &[u8] = unsafe { std::slice::from_raw_parts(vmb.as_ptr() as *const u8, vmb.len()) };
    let gr = Grid {
        fb: slice(fb.as_slice(), "fb")?,
        u: u.as_array(),
        vm: vmb,
        vm_nx: vs[1],
        nl,
        ny,
        nx,
        usevia,
        hard,
    };
    Ok((gr, src, tl, tj, ti))
}

/// `astar._astar` with the same arguments and result: the path as an (n, 3) int64 array of (layer, j, i)
/// cells from a source to a target, (0, 3) when no target is reachable
#[pyfunction]
#[pyo3(signature = (fb, u, h, lf, dm, vm, usevia, viacost, src, tgt_l, tgt_j, tgt_i, pres, turn, w=1.0, hard=false, breaks=None, penalty=0.0))]
#[allow(clippy::too_many_arguments)]
fn astar<'py>(
    py: Python<'py>, fb: PyReadonlyArray3<'py, u8>, u: PyReadonlyArray3<'py, f32>, h: PyReadonlyArray3<'py, f32>,
    lf: PyReadonlyArray1<'py, f64>, dm: PyReadonlyArray2<'py, f64>, vm: PyReadonlyArray2<'py, bool>, usevia: bool,
    viacost: f64, src: PyReadonlyArray2<'py, i64>, tgt_l: PyReadonlyArray1<'py, i64>, tgt_j: PyReadonlyArray1<'py, i64>,
    tgt_i: PyReadonlyArray1<'py, i64>, pres: f64, turn: f64, w: f64, hard: bool,
    breaks: Option<PyReadonlyArray3<'py, bool>>, penalty: f64,
) -> PyResult<Bound<'py, PyArray2<i64>>> {
    let (gr, src, tl, tj, ti) = grid(&fb, &u, &vm, usevia, &src, &tgt_l, &tgt_j, &tgt_i, hard)?;
    if h.shape() != u.shape() || lf.len() < gr.nl || dm.shape()[0] < gr.nl || dm.shape()[1] != 8 {
        return Err(PyValueError::new_err("h must be shaped as u, lf (layers,), dm (layers, 8)"));
    }
    let (h, lf, dm) = (h.as_array(), slice(lf.as_slice(), "lf")?, slice(dm.as_slice(), "dm")?);
    let mask = breaks.as_ref().map(|b| b.as_array());
    if let Some(ref b) = mask {
        if b.dim() != (gr.nl * gr.nl.saturating_sub(1) / 2, gr.ny, gr.nx) {
            return Err(PyValueError::new_err("expected a return mask per unordered layer pair"));
        }
    }
    let p = py.allow_threads(|| astar_core(&gr, &h, lf, dm, viacost, src, &tl, &tj, &ti, pres, turn, w, mask, penalty));
    let n = p.len() / 3;
    PyArray1::from_vec(py, p).reshape([n, 3])
}

/// `astar._reach`: is any target reachable from the sources at all (the same moves and walls as astar)
#[pyfunction]
#[pyo3(signature = (fb, u, vm, usevia, src, tgt_l, tgt_j, tgt_i, hard=false))]
#[allow(clippy::too_many_arguments)]
fn reach<'py>(
    py: Python<'py>, fb: PyReadonlyArray3<'py, u8>, u: PyReadonlyArray3<'py, f32>, vm: PyReadonlyArray2<'py, bool>,
    usevia: bool, src: PyReadonlyArray2<'py, i64>, tgt_l: PyReadonlyArray1<'py, i64>, tgt_j: PyReadonlyArray1<'py, i64>,
    tgt_i: PyReadonlyArray1<'py, i64>, hard: bool,
) -> PyResult<bool> {
    let (gr, src, tl, tj, ti) = grid(&fb, &u, &vm, usevia, &src, &tgt_l, &tgt_j, &tgt_i, hard)?;
    Ok(py.allow_threads(|| reach_core(&gr, src, &tl, &tj, &ti)))
}

#[pymodule]
fn pcbroute_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(astar, m)?)?;
    m.add_function(wrap_pyfunction!(reach, m)?)?;
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    m.add("ABI", 2)?; // pcbroute/native.py checks it: bump when a signature changes
    Ok(())
}

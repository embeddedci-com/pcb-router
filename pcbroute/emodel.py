# emodel.py : fast closed-form electrical models of PCB tracks, for use inside the routing loop.
#
# Nothing here solves a field: every number is a formula of the stack-up and the geometry, cheap enough to
# evaluate per routing step. em2d.py has a 2D field solver to check these against (tests/test_emodel.py).
#
#   stack-up       read from the .kicad_pcb (KiCad's board setup), else a plain FR-4 default
#   impedance      microstrip: Hammerstad-Jensen (1980) with the thickness correction; stripline: Wheeler's
#                  thick-strip formula, the asymmetric (offset) case as two half striplines in parallel
#   coupling       mutual inductance from the Green's function of a line current over one plane (microstrip)
#                  or between two (stripline); mutual capacitance from it (equal in a homogeneous stripline,
#                  scaled for the microstrip's air above)
#   crosstalk      near end Kb = (Lm/L + Cm/C) / 4, saturating at the length v tr / 2; far end
#                  Kf = len / (v tr) (Cm/C - Lm/L) / 2 (zero in a homogeneous stripline)
#   resistance     DC, copper at 20 C (IPC resistivity), with a temperature coefficient
#   current        IPC-2152 cross-section from a curve fit to its baseline chart (same for inner and outer layers)
#
# Units: mm, ohm, seconds, A, C unless a name says otherwise.
import math
from dataclasses import dataclass

C0 = 299792458.0                    # m/s
MU0 = 4e-7 * math.pi
ETA0 = 376.730313668
RHO_CU = 1.724e-8                   # ohm m at 20 C (IPC-2221 / annealed copper, as the IPC charts use)
ALPHA_CU = 0.00393                  # 1/C


# ---- stack-up -----------------------------------------------------------------------------------------------
@dataclass
class Stackup:
    """layers top to bottom: dicts {name, kind 'copper' | 'dielectric', t (mm), er}. mask: (t, er) or None"""
    layers: list
    mask: tuple = None
    source: str = 'default'

    @property
    def copper(self):
        return [x['name'] for x in self.layers if x['kind'] == 'copper']

    def _i(self, name):
        for k, x in enumerate(self.layers):
            if x['name'] == name:
                return k
        raise KeyError(name)

    def t(self, name):
        """copper thickness of a layer"""
        return self.layers[self._i(name)]['t']

    def z(self, name):
        """depth of the top of a copper layer below the board's top surface"""
        return sum(x['t'] for x in self.layers[:self._i(name)])

    def between(self, a, b):
        """[(t, er)] of the dielectrics between copper a and b (and the thickness of copper between them,
        counted as dielectric with the next dielectric's er: a plane layer in between is not expected)"""
        i, j = sorted((self._i(a), self._i(b)))
        out = []
        for x in self.layers[i + 1:j]:
            if x['kind'] == 'dielectric':
                out.append((x['t'], x['er']))
        return out

    def gap(self, a, b):
        """dielectric thickness between copper a and b (h of a line on a over a plane on b)"""
        return sum(t for t, _ in self.between(a, b))

    def er_between(self, a, b):
        d = self.between(a, b)
        h = sum(t for t, _ in d)
        return sum(t * e for t, e in d) / h if h > 0 else 4.3

    @property
    def thickness(self):
        return sum(x['t'] for x in self.layers)


def default_stackup(copper, thickness=1.6, er=4.3, t_out=0.035, t_in=0.0175):
    """evenly spread dielectrics of one er: what KiCad assumes without a stack-up"""
    n = len(copper)
    tc = 2 * t_out + max(0, n - 2) * t_in
    h = (thickness - tc) / max(1, n - 1)
    L = []
    for k, c in enumerate(copper):
        L.append({'name': c, 'kind': 'copper', 't': t_out if k in (0, n - 1) else t_in})
        if k < n - 1:
            L.append({'name': 'dielectric %d' % (k + 1), 'kind': 'dielectric', 't': h, 'er': er})
    return Stackup(L, (0.01, 3.5), 'default')


def read_stackup(path_or_text, copper=None):
    """the board's stack-up from a .kicad_pcb (path or text): KiCad's (setup (stackup ...)). Falls back to
    default_stackup over its copper layers when the board has none."""
    from . import sexpr
    text = path_or_text
    if '\n' not in text and not text.lstrip().startswith('('):
        text = open(path_or_text, encoding='utf-8').read()
    root = sexpr.parse(text)
    st = None
    for n in root.walk('stackup'):
        st = n; break
    if st is None:
        cu = copper or [sexpr.unquote(x[1]) if x[1].startswith('"') else x[1]
                        for x in (root.one('layers') or []) if isinstance(x, list) and len(x) > 2 and x[2] in ('signal', 'power', 'mixed', 'jumper')]
        th = None
        g = root.one('general')
        if g is not None and g.one('thickness') is not None:
            th = float(g.one('thickness')[1])
        return default_stackup(cu or ['F.Cu', 'B.Cu'], th or 1.6)
    L = []; mask = None
    for x in st.find('layer'):
        name = sexpr.unquote(x[1]) if x[1].startswith('"') else x[1]
        typ = x.one('type'); typ = sexpr.unquote(typ[1]) if typ is not None else ''
        # a dielectric with sublayers (addsublayer) lists thickness / epsilon_r more than once: add them up
        ts = [float(t[1]) for t in x.find('thickness')]
        es = [float(e[1]) for e in x.find('epsilon_r')]
        t = sum(ts) if ts else 0.0
        er = (sum(a * b for a, b in zip(ts, es)) / t) if es and t > 0 else (es[0] if es else 4.3)
        if name.endswith('.Cu'):
            L.append({'name': name, 'kind': 'copper', 't': t or 0.035})
        elif typ in ('core', 'prepreg') or name.startswith('dielectric'):
            L.append({'name': name, 'kind': 'dielectric', 't': t, 'er': er})
        elif name == 'F.Mask' and t > 0:
            mask = (t, es[0] if es else 3.5)
    return Stackup(L, mask, 'board')


# ---- impedance ----------------------------------------------------------------------------------------------
def _ms_z01(u):
    f = 6 + (2 * math.pi - 6) * math.exp(-(30.666 / u) ** 0.7528)
    return ETA0 / (2 * math.pi) * math.log(f / u + math.sqrt(1 + 4 / u ** 2))


def _ms_ee(u, er):
    a = 1 + math.log((u ** 4 + (u / 52) ** 2) / (u ** 4 + 0.432)) / 49 + math.log(1 + (u / 18.1) ** 3) / 18.7
    b = 0.564 * ((er - 0.9) / (er + 3)) ** 0.053
    return (er + 1) / 2 + (er - 1) / 2 * (1 + 10 / u) ** (-a * b)


def microstrip(w, h, er, t=0.035, mask=None):
    """(Z0, er_eff) of a microstrip: Hammerstad-Jensen with thickness. mask (t, er): solder mask over it,
    as a cover layer that raises er_eff (an empirical correction, checked against em2d)"""
    u = w / h
    if t > 0:
        tn = t / h
        du1 = tn / math.pi * math.log(1 + 4 * math.e / (tn / math.tanh(math.sqrt(6.517 * u)) ** 2))
        dur = (1 + 1 / math.cosh(math.sqrt(max(er - 1, 0)))) * du1 / 2
    else:
        du1 = dur = 0.0
    u1, ur = u + du1, u + dur
    ee = _ms_ee(ur, er)
    z0 = _ms_z01(ur) / math.sqrt(ee)
    eeff = ee * (_ms_z01(u1) / _ms_z01(ur)) ** 2
    if mask:
        # a solder mask cover moves part of the air field into the mask: er_eff rises by a share of (er_mask - 1)
        # that grows with the mask's thickness over h and saturates (a fit to em2d over w/h 1-2, tm/h 0.1-0.26)
        tm, em = mask
        ee2 = eeff + MASK_A * (em - 1) * (1 - math.exp(-MASK_K * tm / h))
        z0 *= math.sqrt(eeff / ee2); eeff = ee2
    return z0, eeff


MASK_A, MASK_K = 0.17, 6.0       # fitted to em2d (tests/test_emodel.py)


def stripline_sym(w, b, er, t=0.0152):
    """Z0 of a centred stripline, ground spacing b: Wheeler (1978), thick strip"""
    if t > 0:
        x = t / b
        m = 2 / (1 + 2 / 3 * x / (1 - x))
        dw = x / (math.pi * (1 - x)) * (1 - 0.5 * math.log((x / (2 - x)) ** 2 + (0.0796 * x / (w / b + 1.1 * x)) ** m))
    else:
        dw = 0.0
    W = w / (b - t) + dw
    q = 8 / math.pi / W
    return 30 / math.sqrt(er) * math.log(1 + 4 / math.pi / W * (q + math.sqrt(q * q + 6.27)))


def stripline(w, h1, h2, er1, er2=None, t=0.0152):
    """(Z0, er_eff) of an offset stripline: h1, h2 dielectric to the plane below and above, er1, er2 their er.
    Each side is half of a centred stripline of spacing 2 h + t; the capacitances add"""
    er2 = er1 if er2 is None else er2
    ca1 = 1 / (2 * stripline_sym(w, 2 * h1 + t, 1.0, t))         # x c: capacitance per length of each half in air
    ca2 = 1 / (2 * stripline_sym(w, 2 * h2 + t, 1.0, t))
    ca = ca1 + ca2; cd = er1 * ca1 + er2 * ca2
    return 1 / math.sqrt(ca * cd), cd / ca


def solve_width(zfun, z0, lo=0.03, hi=3.0):
    """the width at which zfun(w) == z0 (zfun falls with w), bisection on log w"""
    a, b = math.log(lo), math.log(hi)
    if zfun(hi) > z0:
        return hi
    if zfun(lo) < z0:
        return lo
    for _ in range(60):
        m = (a + b) / 2
        if zfun(math.exp(m)) > z0:
            a = m
        else:
            b = m
    return math.exp((a + b) / 2)


# ---- line geometry on a board -------------------------------------------------------------------------------
@dataclass
class Line:
    """a track on `layer` with its reference planes: below / above (copper layer names or None). Outer layers
    have one plane (microstrip); inner layers two (stripline) or one (an embedded microstrip, treated as one)"""
    layer: str
    below: str = None
    above: str = None
    h1: float = 0.0       # to `below` (or the only plane)
    h2: float = 0.0       # to `above`
    er1: float = 4.3
    er2: float = 4.3
    t: float = 0.035
    mask: tuple = None

    @property
    def kind(self):
        if self.below and self.above:
            return 'stripline'
        return 'microstrip' if (self.below or self.above) else 'none'

    @property
    def h(self):
        """height over the nearest reference plane"""
        if self.below and self.above:
            return min(self.h1, self.h2)
        return self.h1 if (self.below or self.above) else float('inf')

    def z0(self, w):
        if self.kind == 'stripline':
            return stripline(w, self.h1, self.h2, self.er1, self.er2, self.t)
        if self.kind == 'microstrip':
            return microstrip(w, self.h1, self.er1, self.t, self.mask)
        return float('nan'), 1.0

    def width_for(self, z0):
        return solve_width(lambda w: self.z0(w)[0], z0)

    def v(self, w):
        """propagation speed, mm/s"""
        return C0 * 1e3 / math.sqrt(self.z0(w)[1])

    def l_per_mm(self, w):
        """self inductance, H/mm"""
        z, ee = self.z0(w)
        return z * math.sqrt(ee) / (C0 * 1e3)

    def _g(self, x):
        """Green's function of a line current (H/mm per unit current) at horizontal distance x, same height"""
        if self.kind == 'microstrip':
            he = self.h1 + self.t / 4       # the current crowds onto the track's underside, facing the plane
            return MU0 / (4 * math.pi) * math.log(1 + (2 * he / x) ** 2) * 1e-3
        b = self.h1 + self.h2 + self.t; y0 = self.h1 + self.t / 2
        u = math.pi * x / b
        if u > 40:
            return 0.0
        ch = math.cosh(u)
        return MU0 / (4 * math.pi) * math.log((ch - math.cos(2 * math.pi * y0 / b)) / (ch - 1)) * 1e-3

    def lm_per_mm(self, d, w=0.0):
        """mutual inductance (H/mm) to a parallel track of width w, centre distance d: the line-current Green's
        function (one plane, or two planes b apart) averaged over both tracks' widths with the edge-heavy
        current of a strip (1 / sqrt(1 - (2x/w)^2): Gauss-Chebyshev points, equal weights)"""
        if self.kind == 'none' or d <= 0:
            return 0.0
        if w <= 0 or d > 6 * w:
            return self._g(d)
        n = LM_POINTS
        xs = [w / 2 * math.cos((2 * k - 1) * math.pi / (2 * n)) for k in range(1, n + 1)]
        return sum(self._g(max(1e-6, d + b - a)) for a in xs for b in xs) / (n * n)

    def coupling(self, w, d):
        """(Lm/L, Cm/C) to a parallel track of the same width, centre distance d"""
        L = self.l_per_mm(w)
        kl = min(0.95, self.lm_per_mm(d, w) / L) if L > 0 else 0.0
        if self.kind == 'stripline':
            kc = kl                     # homogeneous (or nearly): TEM, the two ratios are equal
        else:
            # microstrip: the field between the two tracks runs partly through air (and mask), so the mutual
            # capacitance is a smaller share of C than Lm is of L, and more so the wider the gap. The share is a
            # fit to em2d over gap / h 0.9-10.5, er 3.9-4.2, with and without a 20 um mask (within 6 / 10 %)
            q = MS_KC_MASK if self.mask else MS_KC
            g = max(d - w, 1e-6) / self.h1
            kc = kl * (q[0] + q[1] / (1 + (g / q[2]) ** q[3]))
        return kl, kc


LM_POINTS = 6
# Cm/C over Lm/L of a microstrip: r_inf + A / (1 + (gap / (c h))^p), fitted to em2d (tests/test_emodel.py)
MS_KC = (0.2072, 0.3559, 1.7275, 2.2511)
MS_KC_MASK = (0.2431, 0.5241, 2.147, 2.5493)


def next_sat(kl, kc):
    """saturated near-end crosstalk coefficient"""
    return (kl + kc) / 4


def crosstalk(line, w, d, length, tr):
    """(NEXT, FEXT) as fractions of the aggressor's swing, a parallel run of `length` mm at centre distance d,
    rise time tr (s, 10-90). FEXT is negative on a microstrip (inductive), reported as is"""
    kl, kc = line.coupling(w, d)
    v = line.v(w)
    lsat = v * tr / 2
    nx = next_sat(kl, kc) * min(1.0, length / lsat) if lsat > 0 else 0.0
    fx = length / (v * tr) * (kc - kl) / 2 if tr > 0 else 0.0
    return nx, fx


def xt_per_mm(line, w, d, tr):
    """crosstalk per mm of parallel run (the routing cost's unit): NEXT before it saturates and |FEXT|,
    whichever is larger"""
    kl, kc = line.coupling(w, d)
    v = line.v(w)
    return max(next_sat(kl, kc) / (v * tr / 2), abs(kc - kl) / 2 / (v * tr))


# ---- resistance and current ---------------------------------------------------------------------------------
def r_dc(length, w, t, temp=20.0):
    """ohm of a track"""
    return RHO_CU * (1 + ALPHA_CU * (temp - 20)) * (length * 1e-3) / (w * 1e-3 * t * 1e-3)


def r_via(length, drill, plating=0.025, temp=20.0):
    """ohm of a plated via barrel of this length (mm)"""
    a = math.pi * ((drill / 2 + plating) ** 2 - (drill / 2) ** 2)
    return RHO_CU * (1 + ALPHA_CU * (temp - 20)) * (length * 1e-3) / (a * 1e-6)


def ipc2152_area_mil2(current, dt=10.0):
    """cross-section (square mil) for `current` A rms at a rise of dt C: the curve fit to IPC-2152's baseline
    chart (A = (117.555 dT^-0.913 + 1.15) I^(0.84 dT^-0.108 + 1.159), within ~3 % of the chart; no plane,
    no board-thickness modifiers: conservative, and the same for inner and outer layers as IPC-2152 says)"""
    if current <= 0:
        return 0.0
    return (117.555 * dt ** -0.913 + 1.15) * current ** (0.84 * dt ** -0.108 + 1.159)


def ipc2152_width(current, t, dt=10.0):
    """track width (mm) for `current` A in copper t mm thick"""
    return ipc2152_area_mil2(current, dt) / (t / 0.0254) * 0.0254


def ipc2152_current(w, t, dt=10.0):
    """the current (A) a width carries at that rise (inverse of ipc2152_width, by bisection)"""
    lo, hi = 0.0, 1000.0
    a = (w / 0.0254) * (t / 0.0254)
    for _ in range(80):
        m = (lo + hi) / 2
        if ipc2152_area_mil2(m, dt) < a:
            lo = m
        else:
            hi = m
    return lo

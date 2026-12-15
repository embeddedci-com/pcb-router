# The closed-form electrical models (pcbroute/emodel.py) against the 2D field solver (pcbroute/em2d.py) and
# against published values. The full validation table is scripts/em_validate.py (docs/electrical.md).
import math

import pytest

from pcbroute import em2d, emodel as E

MASK = (0.02, 3.8)
BOX = dict(dx=0.0051, side=3.0, air=2.5)        # a box this large: the grounded walls barely pull the far coupling


def rel(a, b):
    return abs(a - b) / abs(b)


# ---- impedance ----------------------------------------------------------------------------------------------
@pytest.mark.parametrize('w, h, er, mask', [(0.13, 0.0764, 3.91, None), (0.2, 0.1164, 4.16, MASK), (0.3, 0.2, 4.4, None)])
def test_microstrip_z0_vs_solver(w, h, er, mask):
    z, ee = E.microstrip(w, h, er, 0.035, mask)
    zs, ees, _, _ = em2d.microstrip(w, h, er, 0.035, mask=mask, dx=0.0025)
    assert rel(z, zs) < 0.03 and rel(ee, ees) < 0.04


@pytest.mark.parametrize('w, h1, h2, er1, er2', [(0.1, 0.075, 0.1088, 3.99, 4.16), (0.15, 0.2, 0.3, 4.3, 4.3)])
def test_stripline_z0_vs_solver(w, h1, h2, er1, er2):
    z, _ = E.stripline(w, h1, h2, er1, er2)
    zs = em2d.stripline(w, h1, h2, er1, er2, dx=0.0025)[0]
    assert rel(z, zs) < 0.02


def test_published_values():
    # Cohn's exact zero-thickness stripline: Z0 = 30 pi K(k) / (K(k') sqrt(er)), k = sech(pi w / 2b)
    from scipy.special import ellipk
    for wb in (0.2, 0.5, 1.0, 2.0):
        k = 1 / math.cosh(math.pi * wb / 2)
        exact = 30 * math.pi * ellipk(k * k) / ellipk(1 - k * k)
        assert rel(E.stripline_sym(wb, 1.0, 1.0, 0.0), exact) < 0.01
    # Hammerstad-Jensen microstrip, w = h, t = 0, er 1: 126.5 ohm
    assert abs(E.microstrip(1.0, 1.0, 1.0, 0.0)[0] - 126.5) < 1.0
    # an offset stripline with equal sides is the centred one
    assert abs(E.stripline(0.2, 0.3, 0.3, 4.3, t=0.0152)[0] - E.stripline_sym(0.2, 0.6152, 4.3, 0.0152)) < 1e-9


def test_width_for_impedance():
    ln = E.Line('F.Cu', 'In1.Cu', None, 0.1164, 0, 4.16, 4.16, 0.035)
    w = ln.width_for(50.0)
    assert abs(ln.z0(w)[0] - 50.0) < 0.05 and 0.15 < w < 0.3
    st = E.Line('In2.Cu', 'In1.Cu', 'In3.Cu', 0.075, 0.1088, 3.99, 4.16, 0.0152)
    assert st.width_for(50.0) < w          # a stripline between two near planes: narrower for the same Z0


# ---- coupling -----------------------------------------------------------------------------------------------
def _cf(kind, w, h, er, gap, mask=None, h2=None):
    if kind == 'MS':
        ln = E.Line('F.Cu', 'In1.Cu', None, h, 0, er, er, 0.035, mask)
    else:
        ln = E.Line('In2.Cu', 'In1.Cu', 'In3.Cu', h, h2, er, er, 0.0152)
    return ln.coupling(w, w + gap)


@pytest.mark.parametrize('w, h, er, gap, mask', [
    (0.13, 0.0764, 3.91, 0.2, None),
    (0.2, 0.1164, 4.16, 0.1, MASK),
    (0.15, 0.2, 4.4, 0.3, MASK),         # held out: not in the data the Cm/C fit was made on
])
def test_microstrip_coupling_vs_solver(w, h, er, gap, mask):
    kl, kc = _cf('MS', w, h, er, gap, mask)
    _, _, skl, skc = em2d.microstrip(w, h, er, 0.035, mask=mask, gap=gap, **BOX)
    assert rel(kl, skl) < 0.12
    assert rel((kl + kc) / 4, (skl + skc) / 4) < 0.15            # NEXT
    assert rel(kc - kl, skc - skl) < 0.20                         # FEXT


@pytest.mark.parametrize('w, h1, h2, er, gap', [(0.1, 0.075, 0.1088, 4.0, 0.1), (0.15, 0.2, 0.3, 4.3, 0.2)])
def test_stripline_coupling_vs_solver(w, h1, h2, er, gap):
    kl, kc = _cf('SL', w, h1, er, gap, h2=h2)
    _, _, skl, skc = em2d.stripline(w, h1, h2, er, er, gap=gap, dx=0.0025, side=1.5)
    assert rel(kl, skl) < 0.06 and kc == kl and rel(skc, skl) < 0.01


def test_crosstalk_shape():
    ln = E.Line('F.Cu', 'In1.Cu', None, 0.1, 0, 4.2, 4.2, 0.035)
    w = 0.15; tr = 1e-9
    n1, f1 = E.crosstalk(ln, w, w + 0.15, 10.0, tr)
    n2, f2 = E.crosstalk(ln, w, w + 0.15, 20.0, tr)
    lsat = ln.v(w) * tr / 2                    # ~85 mm at 1 ns: NEXT still growing
    assert lsat > 20 and abs(n2 / n1 - 2) < 1e-6 and abs(f2 / f1 - 2) < 1e-6 and f1 < 0     # microstrip FEXT is negative
    n3, _ = E.crosstalk(ln, w, w + 0.15, 500.0, tr)
    assert abs(n3 - E.next_sat(*ln.coupling(w, w + 0.15))) < 1e-12          # saturated
    nf, _ = E.crosstalk(ln, w, w + 0.6, 10.0, tr)
    assert nf < n1 / 4                          # falls fast with the gap
    st = E.Line('In2.Cu', 'In1.Cu', 'In3.Cu', 0.1, 0.1, 4.2, 4.2, 0.0152)
    assert E.crosstalk(st, 0.1, 0.25, 10.0, tr)[1] == 0.0           # homogeneous stripline: no FEXT


# ---- resistance and current ---------------------------------------------------------------------------------
def test_resistance():
    # 100 mm of 0.254 mm (10 mil) 1 oz (0.035 mm): about 0.194 ohm at 20 C
    assert abs(E.r_dc(100, 0.254, 0.035) - 0.194) < 0.002
    assert E.r_dc(100, 0.254, 0.035, temp=45) > 1.09 * E.r_dc(100, 0.254, 0.035)


def test_ipc2152():
    # the fit's own published check: 10 A at 20 C rise -> about 513 square mil (IPC-2152 chart: 500)
    assert abs(E.ipc2152_area_mil2(10, 20) - 513) < 2
    w = E.ipc2152_width(1.0, 0.035, 10)
    assert 0.2 < w < 0.4
    assert abs(E.ipc2152_current(w, 0.035, 10) - 1.0) < 1e-3


# ---- stack-up -----------------------------------------------------------------------------------------------
BOARD = '''(kicad_pcb (version 20240108)
  (setup (stackup
    (layer "F.Mask" (type "Top Solder Mask") (thickness 0.01) (epsilon_r 3.3))
    (layer "F.Cu" (type "copper") (thickness 0.035))
    (layer "dielectric 1" (type "prepreg") (thickness 0.1) (material "FR4") (epsilon_r 4.1))
    (layer "In1.Cu" (type "copper") (thickness 0.0152))
    (layer "dielectric 2" (type "core") (thickness 1.2) (material "FR4") (epsilon_r 4.5))
    (layer "In2.Cu" (type "copper") (thickness 0.0152))
    (layer "dielectric 3" (type "prepreg") (thickness 0.1) (material "FR4") (epsilon_r 4.1))
    (layer "B.Cu" (type "copper") (thickness 0.035))))
)'''


def test_read_stackup():
    s = E.read_stackup(BOARD)
    assert s.copper == ['F.Cu', 'In1.Cu', 'In2.Cu', 'B.Cu'] and s.source == 'board'
    assert s.gap('F.Cu', 'In1.Cu') == pytest.approx(0.1) and s.er_between('In1.Cu', 'In2.Cu') == pytest.approx(4.5)
    assert s.mask == (0.01, 3.3) and s.t('In1.Cu') == pytest.approx(0.0152)
    d = E.default_stackup(['F.Cu', 'B.Cu'])
    assert d.thickness == pytest.approx(1.6) and d.gap('F.Cu', 'B.Cu') == pytest.approx(1.53)


def test_fallback_stackup_keeps_reference_layers():
    s = E.read_stackup('''(kicad_pcb (layers (0 "F.Cu" signal) (2 "In1.Cu" power)
                       (4 "In2.Cu" mixed) (31 "B.Cu" signal) (35 "F.Paste" user)))''')
    assert s.copper == ['F.Cu', 'In1.Cu', 'In2.Cu', 'B.Cu']

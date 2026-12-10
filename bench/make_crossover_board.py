# make_crossover_board.py : a small 4-layer board whose differential pairs swap P and N between their ends
# (issue #3), to test `pair_crossover` end to end in minutes.
#   - U1: a hub-like part on top with four USB pairs on its right edge (P above N);
#   - J2, J3: parts on top whose pads are in the mirrored order (N above P): USB1 and USB4 swap sides with
#     both ends on F.Cu (no layer change: the crossover has to dive);
#   - U3: a part on the bottom, USB2 swaps sides between F.Cu and B.Cu (the crossover at the layer change);
#   - USB3 goes to J3 in the same order (no swap): the control pair;
#   - In1.Cu GND, In2.Cu +3V3 planes.
#
#   python bench/make_crossover_board.py out_dir        (writes board.kicad_pcb, board.kicad_pro, route.json)
import json, os, subprocess, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from make_board import KICAD_PYTHON

W, H = 40.0, 26.0
PITCH = 0.5            # pad pitch of a pair
PAD = (0.8, 0.25)      # pad w x h (long side along x)


def part(ref, x, y, pads, side='F', crt=None):
    """pads: [(number, dx, dy, net)] relative to (x, y)"""
    back = side == 'B'
    xs = [dx for _, dx, _, _ in pads]; ys = [dy for _, _, dy, _ in pads]
    crt = crt or [min(xs) - 0.8, min(ys) - 0.6, max(xs) + 0.8, max(ys) + 0.6]
    return {'ref': ref, 'x': x, 'y': y, 'side': side, 'fixed': True, 'crtyd': crt,
            'custom': [{'n': n, 'x': dx, 'y': dy, 'w': PAD[0], 'h': PAD[1], 'back': back} for n, dx, dy, _ in pads],
            'pads': {n: {'net': net} for n, _, _, net in pads if net}}


def make(out):
    os.makedirs(out, exist_ok=True)
    # U1 at the left: pairs on its right edge, P above N, 2 mm between pairs; GND and +3V3 pads on its left edge
    u1 = []
    for k, name in enumerate(['USB1', 'USB2', 'USB3', 'USB4']):
        y0 = -4.5 + 3.0 * k
        u1 += [(str(2 * k + 1), 2.0, y0, name + '_DP'), (str(2 * k + 2), 2.0, y0 + PITCH, name + '_DM')]
    u1 += [('9', -2.0, -1.0, 'GND'), ('10', -2.0, 0.0, '+3V3'), ('11', -2.0, 1.0, 'GND')]
    fps = [part('U1', 8.0, 13.0, u1, crt=[-3.0, -5.5, 3.0, 6.5])]
    # J2 (top, right): USB1 mirrored (N above P)
    fps.append(part('J2', 32.0, 8.5, [('1', -1.0, 0.0, 'USB1_DM'), ('2', -1.0, PITCH, 'USB1_DP'), ('3', 1.0, 0.25, 'GND')]))
    # U3 (bottom, right): USB2 mirrored as seen from the top
    fps.append(part('U3', 30.0, 13.0, [('1', -1.0, -1.5, 'USB2_DM'), ('2', -1.0, -1.5 + PITCH, 'USB2_DP'), ('3', 1.0, -1.25, 'GND')], side='B'))
    # J3 (top, right): USB3 in the same order (control), USB4 mirrored
    fps.append(part('J3', 33.0, 17.5, [('1', -1.0, -1.0, 'USB3_DP'), ('2', -1.0, -1.0 + PITCH, 'USB3_DM'),
                                       ('3', -1.0, 2.0, 'USB4_DM'), ('4', -1.0, 2.0 + PITCH, 'USB4_DP'), ('5', 1.0, 0.5, 'GND')]))
    full = [[0.5, 0.5], [W - 0.5, 0.5], [W - 0.5, H - 0.5], [0.5, H - 0.5]]
    spec = {'layers': 4, 'outline': [[0, 0], [W, 0], [W, H], [0, H]], 'edge': [0, 0, W, H], 'footprints': fps,
            'zones': [{'layer': 'In1.Cu', 'net': 'GND', 'name': 'GND', 'pts': full},
                      {'layer': 'In2.Cu', 'net': '+3V3', 'name': '+3V3', 'pts': full}],
            'rules': {'clearance': 0.15, 'min_track': 0.1}}
    json.dump(spec, open(os.path.join(out, 'build.json'), 'w'), indent=1)
    here = os.path.dirname(os.path.abspath(__file__))
    r = subprocess.run([KICAD_PYTHON, os.path.join(here, 'kicad_build.py'), os.path.join(out, 'build.json'), os.path.join(out, 'board.kicad_pcb')],
                       capture_output=True, text=True)
    print(r.stdout.strip(), r.stderr.strip()[-2000:])
    if r.returncode:
        raise SystemExit(r.returncode)
    os.remove(os.path.join(out, 'build.json'))
    bj = os.path.join(out, 'board.build.json')
    if os.path.exists(bj):
        os.remove(bj)

    def cls(name, clr, w, dw, dg, prio):
        return {'name': name, 'clearance': clr, 'track_width': w, 'via_diameter': 0.4, 'via_drill': 0.2, 'microvia_diameter': 0.3,
                'microvia_drill': 0.1, 'diff_pair_width': dw, 'diff_pair_gap': dg, 'diff_pair_via_gap': 0.25,
                'wire_width': 6, 'bus_width': 12, 'line_style': 0, 'schematic_color': 'rgba(0, 0, 0, 0.000)',
                'pcb_color': 'rgba(0, 0, 0, 0.000)', 'priority': prio}
    pro = {'board': {'design_settings': {'rules': {'min_clearance': 0.15, 'min_hole_clearance': 0.2, 'min_hole_to_hole': 0.25,
                                                   'min_copper_edge_clearance': 0.5, 'min_track_width': 0.1, 'min_via_diameter': 0.3,
                                                   'min_through_hole_diameter': 0.2, 'min_via_annular_width': 0.05}}},
           'net_settings': {'classes': [cls('Default', 0.15, 0.15, 0.15, 0.15, 2147483647), cls('USB', 0.15, 0.2, 0.2, 0.15, 1),
                                        cls('PWR', 0.15, 0.3, 0.3, 0.2, 2)],
                            'netclass_patterns': [{'netclass': 'USB', 'pattern': 'USB*'}, {'netclass': 'PWR', 'pattern': '+*'}],
                            'meta': {'version': 4}},
           'meta': {'filename': 'board.kicad_pro', 'version': 3}}
    json.dump(pro, open(os.path.join(out, 'board.kicad_pro'), 'w'), indent=2)
    cfg = {'comment': 'Four USB pairs from U1: USB1, USB2 and USB4 swap P and N between their ends (USB2 ends on the bottom side), USB3 does not.',
           'board': 'board.kicad_pcb', 'project': 'board.kicad_pro', 'out': 'route-out',
           'layers': {'signal': ['F.Cu', 'B.Cu']},
           'pair_suffixes': [['_DP', '_DM']],
           'pair_crossover': True,
           'finish': {'rounds': 2, 'pairs': 'auto'}}
    json.dump(cfg, open(os.path.join(out, 'route.json'), 'w'), indent=2)


if __name__ == '__main__':
    make(sys.argv[1])

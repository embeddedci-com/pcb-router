# Supplies routed as tracks give way to the signals (pcbroute/nets.py is_track_rail, Router.run yield_nets,
# unblock): routed last, only through free room, and nothing is ripped for them
import collections
import numpy as np
from pcbroute import nets
from pcbroute.router import Router


class Stub(Router):
    """two nets that both want cell 0, or a detour (cell 1) the signal can't take"""
    def __init__(self, alt=()):
        self.paths = {}; self.em = None; self.block = None; self.hard_at = 1e3; self._grow = {}
        self.H = np.zeros(4); self.B = np.zeros(4); self.stats = collections.Counter(); self.alt = set(alt)

    def rip(self, net):
        self.paths.pop(net, None)

    def add_usage(self, net, cells, sgn):
        pass

    def route_net(self, net, terms, pres):
        used = {c for n, p in self.paths.items() if n != net for c in p}
        if pres < self.hard_at or 0 not in used:
            return [0]
        return [1] if net in self.alt and 1 not in used else None

    def _conf(self):
        owners = collections.defaultdict(set)
        for n, p in self.paths.items():
            for c in p:
                owners[c].add(n)
        return {n: np.array([c for c in p if len(owners[c]) > 1], dtype=np.int64) for n, p in self.paths.items()
                if any(len(owners[c]) > 1 for c in p)}

    def pairs(self, conf=None):
        conf = self._conf() if conf is None else conf
        both = {c for a in conf.values() for c in a.tolist()}
        return (collections.Counter({('+1V2', 'A'): len(both)}) if both else collections.Counter()), len(both)

    def total_len(self):
        return sum(len(p) for p in self.paths.values())


def test_the_rail_gives_way_to_the_signal():
    r = Stub()
    best = r.run(['+1V2', 'A'], lambda n: [], iters=5, yield_nets=['+1V2'])
    assert best['failed'] == ['+1V2'] and 'A' in best['paths'] and best['cells'] == 0


def test_the_rail_takes_free_room():
    r = Stub(alt=['+1V2'])
    best = r.run(['+1V2', 'A'], lambda n: [], iters=5, yield_nets=['+1V2'])
    assert best['failed'] == [] and best['paths']['+1V2'] == [1] and best['paths']['A'] == [0]


def test_without_yield_nets_both_fight_for_the_cell():
    r = Stub()
    best = r.run(['+1V2', 'A'], lambda n: [], iters=3)
    assert best['failed'] == [] and best['cells'] == 1


def pad(ref, n, net, x):
    return {'ref': ref, 'n': n, 'net': net, 'x': x, 'y': 0, 'side': 'F', 'th': False, 'layers': ['F.Cu'], 'fn': ''}


BOARD = {'layers': ['F.Cu', 'B.Cu'], 'pads': [pad('U1', '1', '+1V2', 0), pad('C1', '1', '+1V2', 2),
                                               pad('U1', '2', 'GND', 1), pad('U1', '3', 'A', 4)],
         'zones': [{'net': 'GND', 'layers': ['B.Cu'], 'pts': [[[0, 0], [10, 0], [10, 5]]]}]}


def test_is_track_rail():
    try:
        nets.configure(None, BOARD, [])
        assert nets.is_track_rail('+1V2')
        assert not nets.is_track_rail('GND') and not nets.is_track_rail('A')
        nets.configure(None, BOARD, [r'^\+1V2$'])       # named in signal_nets: a signal, it does not give way
        assert not nets.is_track_rail('+1V2')
    finally:
        nets.configure(signal=[]); nets.learn({'pads': [], 'zones': []})


def test_finish_rounds_let_rails_yield():
    from pcbroute.__main__ import finish_stage
    st = finish_stage({'layers': ['F.Cu', 'B.Cu']})
    assert st['rails_yield'] is True and st['rails_out'] is True

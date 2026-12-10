# nets.py : one answer everywhere to "is this a power / ground net" (it goes to a plane, it is not routed
# as a signal, it gets plane vias).
#
# A net is power when it has no name (no-connect), matches one of the config's `power_nets`, has a plane zone on
# an inner layer of the board, sits on a pin the pin-name library (pcbroute/library/) calls power or ground and
# has a zone to land on, or matches one of the built-in power patterns (GND, AGND, +rails, VCC*/VDD*/VSS*) and
# has a zone on some layer of the board. A net that matches only by its name and has no zone anywhere, on a
# board that has zones (a local rail such as +1V2 from an LDO to its decaps), has nothing to land a via on: it is
# routed as a track, like a signal, in the stages (with its net class width), not left to the last plain pass.
# is_supply() still calls it a supply (part and bus detection count it out). The config's `signal_nets` makes any
# net a track net, whatever its name, zones or pins.
import re

POWER = ['^GND$', r'^(/.*/)?[AD]?GND(_.*)?$', r'^\+', r'^(/.*/)?V(CC|DD|SS)']
_extra = []
_planes = set()
_tracks = set()         # nets of the learned board that match a power pattern but have no zone: routed as tracks
_signal = []            # the config's `signal_nets`: never power, whatever their name, zones or pins


def configure(patterns=None, board=None, signal=None):
    """patterns: extra regexes from the config (`power_nets`); board: learn the nets with inner plane zones;
    signal: the config's `signal_nets`, regexes of nets routed as tracks whatever they match"""
    global _extra, _signal
    if patterns:
        _extra = [p for p in patterns if p not in POWER]
    if signal is not None:
        _signal = list(signal)
    if board is not None:
        learn(board)


def learn(board):
    """nets with a plane zone on an inner layer, and nets on the power and ground pins of FPGAs (and other parts
    of a family in the pin-name library)"""
    layers = board.get('layers') or []
    outer = {layers[0], layers[-1]} if layers else set()
    for z in board.get('zones', []):
        if z.get('net') and any(L not in outer for L in z.get('layers', [])):
            _planes.add(z['net'])
    # a net on an FPGA power pin is power only where it has copper to land on (a zone on any layer): a local
    # supply with no zone (a filtered VCCADC through a ferrite and a decap) has to be routed as a track, with
    # its netclass, or nothing connects it (on a test board it was never routed)
    global _tracks
    zoned = {z.get('net') for z in board.get('zones', []) if z.get('net')}
    # a board with no zones at all is not planned yet: the patterns alone, as before
    _tracks = {p['net'] for p in board.get('pads', []) if p.get('net') and p['net'] not in zoned
               and any(re.search(x, p['net']) for x in POWER)} if zoned else set()
    from . import library
    _planes.update(n for n in library.power_pin_nets(board) if n in zoned)


def patterns():
    return POWER + _extra


def is_supply(n):
    """a power or ground net by its name or zones, routed as a track or not: for part and bus detection"""
    return is_power(n) or any(re.search(p, n) for p in POWER)


def is_track_rail(n):
    """a supply routed as a track only because it has no zone (not one the config names in `signal_nets`): it gives
    way to the signals. Unblock and the hotspot rounds never rip a signal for it, and in the finish rounds it is
    routed after the signals, only through free room"""
    return n in _tracks and not any(re.search(p, n) for p in _signal) and not is_power(n)


def is_power(n):
    if not n or n.startswith('unconnected') or n.startswith('__'):
        return True
    if any(re.search(p, n) for p in _signal):
        return False
    if n in _planes:
        return True
    if any(re.search(p, n) for p in _extra):
        return True
    return n not in _tracks and any(re.search(p, n) for p in POWER)

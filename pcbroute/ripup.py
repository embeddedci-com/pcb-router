# ripup.py : may the router rip up copper it reads from the board (route.json "rip_existing")
#
# By default the tracks already on the board are fixed: only the copper a run routes itself can be ripped up
# and routed again (a via goes with its net's rip rule). "rip_existing" lets a stage's rip rules (rip_stage_nets,
# rip, auto_rip) take the board's own tracks too, for
#   - every net ("rip_existing": true, or {"all": true}),
#   - the nets matching "nets" (regexes) or in the net classes "classes",
#   - the nets the checks flag ("flagged": ["em", "layout", "drc"], or true for all three): em-check (a crosstalk
#     victim over its budget), layout-check (a net in a keep-out region, off its reference plane, without its
#     fence) and KiCad's DRC (a track or via in a clearance, short or crossing violation). The checks run once,
#     on the board as it is, before the first stage; "flagged_nets" lists more nets by name (from a check run
#     elsewhere). A stage routes them with the net selector {"flagged": true}.
# Locked copper stays: KiCad's own locked flag on a track or via (unless "honor_locked": false), and every track
# and via of the nets matching "locked" (regexes) or the config's "protect", and of the "protect_classes" (RF by
# default) unless "classes" names them. A stage may set its own "rip_existing" (false turns it off).
import re

SOURCES = ('em', 'layout', 'drc')
# KiCad DRC violations that rerouting the copper involved can fix
DRC_TYPES = ('clearance', 'shorting_items', 'tracks_crossing', 'hole_clearance', 'copper_edge_clearance',
             'track_width', 'diff_pair_gap_out_of_range', 'length_out_of_range', 'skew_out_of_range')


def _list(v):
    return [v] if isinstance(v, str) else list(v or [])


def settings(cfg, stage=None):
    """the normalized rip_existing of a stage (its own, else the config's): None when off. Keys: all, nets,
    classes, flagged (sources), flagged_nets, locked, honor_locked"""
    v = (stage or {}).get('rip_existing', (cfg or {}).get('rip_existing'))
    if v is None or v is False:
        return None
    if v is True:
        v = {'all': True}
    if not isinstance(v, dict):
        raise ValueError('rip_existing: true, false or an object, not %r' % (v,))
    if v.get('enabled') is False:
        return None
    fl = v.get('flagged', False)
    fl = list(SOURCES) if fl is True else [] if fl is False else _list(fl)
    bad = [x for x in fl if x not in SOURCES]
    if bad:
        raise ValueError('rip_existing.flagged: unknown check %s (one of %s)' % (', '.join(bad), ', '.join(SOURCES)))
    # a stage's own rip_existing inherits the flagged nets the config's run found
    top = (cfg or {}).get('rip_existing') if isinstance((cfg or {}).get('rip_existing'), dict) else {}
    classes = _list(v.get('classes'))
    # the config's protect / protect_classes (copper never ripped) hold here too; a class named in classes is
    # ripped all the same
    return {'all': bool(v.get('all')), 'nets': _list(v.get('nets')), 'classes': classes,
            'flagged': fl, 'flagged_nets': list(v.get('flagged_nets') or top.get('flagged_nets') or []),
            'locked': _list(v.get('locked')) + _list((cfg or {}).get('protect')),
            'locked_classes': [c for c in _list((cfg or {}).get('protect_classes', ['RF'])) if c not in classes],
            'honor_locked': v.get('honor_locked', True)}


class Policy:
    """which board copper a rip rule may take: net_ok(net) and ok(shape)"""

    def __init__(self, S, netclass=None):
        self.S = S
        self.netclass = netclass or (lambda n: 'Default')
        self.nets = [re.compile(x) for x in S['nets']]
        self.locked_rx = [re.compile(x) for x in S['locked']]
        self.flagged = set(S['flagged_nets'])
        self._c = {}

    def net_ok(self, n):
        if n not in self._c:
            S = self.S
            ok = bool(n) and not self.locked_net(n) and bool(
                S['all'] or n in self.flagged or any(r.search(n) for r in self.nets)
                or (S['classes'] and self.netclass(n) in S['classes']))
            self._c[n] = ok
        return self._c[n]

    def locked_net(self, n):
        """a net whose board copper stays: rip_existing.locked, protect, protect_classes"""
        return any(r.search(n) for r in self.locked_rx) or (bool(self.S['locked_classes']) and self.netclass(n) in self.S['locked_classes'])

    def locked(self, s):
        """a board track or via that stays whatever the rip rules say: KiCad's locked flag, or a locked net"""
        return bool(self.S['honor_locked'] and s.get('locked')) or self.locked_net(s.get('net', ''))

    def ok(self, s):
        """a board track (extract.py shape) that may be ripped. Vias have always been ripped with their net;
        the policy only adds the locked exception for them"""
        if self.locked(s):
            return False
        return s.get('ref') != 'trk' or self.net_ok(s.get('net', ''))

    def nets_of(self, board):
        """the nets with board tracks this policy lets go"""
        return sorted({s['net'] for L, shp in board['shapes'].items() for s in shp
                       if s['k'] == 'seg' and s.get('ref') == 'trk' and s.get('id') and self.ok(s)})


def policy(cfg, stage=None, netclass=None):
    S = settings(cfg, stage)
    return None if S is None else Policy(S, netclass)


def apply_spec(cfg, board, netclass):
    """what the apply step (apply_kicad.py) needs to rip only what the stages' models ripped: None when no stage
    has rip_existing, else {'nets': [nets whose board tracks may go], 'locked_nets': [...], 'honor_locked': bool}"""
    pols = [p for p in (policy(cfg, st, netclass) for st in cfg.get('stages', [])) if p is not None]
    if not pols:
        return None
    names = {s['net'] for L, shp in board['shapes'].items() for s in shp if s['k'] != 'poly' and s.get('net')}
    # a net locked in one stage but let go in another was ripped and routed again there: its board copper must go,
    # so only a net every stage locks stays whole
    return {'nets': sorted({n for p in pols for n in names if p.net_ok(n)}),
            'locked_nets': sorted({n for n in names if all(p.locked_net(n) for p in pols)}),
            'honor_locked': all(p.S['honor_locked'] for p in pols)}


def board_copper(s):
    """a shape the board itself has (a track with its uuid, a via), not copper of this run, not a pad or its hole"""
    if s['k'] == 'poly':
        return False
    if s.get('ref') == 'trk':
        return bool(s.get('id'))
    return s.get('ref') in ('via', 'hole') and not s.get('id')     # a pad's hole carries the pad id


# ---------------------------------------------------------------------------- flagged nets
def flagged_em(report):
    """{net: why} of an em-check report (emaware.check_board): victims over their crosstalk budget"""
    out = {}
    for n, v in (report or {}).get('nets', {}).items():
        if v.get('xtalk_over'):
            out[n] = 'em: crosstalk over budget (from %s)' % v.get('aggressor', '?')
    return out


# layout rules a new route can't fix: the fence wants ground vias beside the track (pcb-router fence adds them),
# not another route
LAYOUT_NOT_ROUTING = ('fence',)


def flagged_layout(report):
    """{net: why} of a layout-check report (layoutrules.check): error flags that name a net, but for the rules a
    new route can't fix (LAYOUT_NOT_ROUTING)"""
    out = {}
    for f in (report or {}).get('flags', []):
        if f.get('net') and f.get('severity') == 'error' and f.get('rule') not in LAYOUT_NOT_ROUTING:
            out.setdefault(f['net'], 'layout: %s' % f.get('rule', ''))
    return out


def flagged_drc(items, types=DRC_TYPES):
    """{net: why} of KiCad DRC violations (drc.drc()['items'], or a kicad-cli report's 'violations'): the nets of
    the tracks and vias in violations of these types"""
    from .drc import item
    out = {}
    for v in items or []:
        if v.get('type') not in types:
            continue
        for it in v.get('items', []):
            d = item(it) if 'pos' in it else {'k': 'other', 'net': ''}
            if d['k'] in ('track', 'via') and d['net']:
                out.setdefault(d['net'], 'drc: %s' % v['type'])
    return out


def run_checks(cfg, board_json, sources, log=print):
    """run the checks of sources on the board as it is -> {net: why}. A check that cannot run (no KiCad, no
    electrical classes) is skipped with a note."""
    import json, os
    out = {}
    board = cfg.get('board')
    if 'em' in sources:
        from . import emaware, emodel
        s = emaware.settings(cfg)
        if s is None:
            log('rip_existing: no "electrical" classes, em-check skipped')
        else:
            from .rules import Rules
            from .nets import configure
            b = json.load(open(board_json))
            configure(cfg.get('power_nets'), b, cfg.get('signal_nets') or [])
            try:
                stack = emodel.read_stackup(board)
            except (OSError, TypeError):
                stack = emodel.default_stackup(b['layers'])
            via = cfg.get('via') or [0.35, 0.2]
            rules = Rules(cfg['project'], cfg.get('rules')) if cfg.get('project') else None
            out.update({k: v for k, v in flagged_em(emaware.check_board(b, stack, s, rules, via_drill=via[1])).items()
                        if k not in out})
    if 'layout' in sources:
        if not cfg.get('layout_rules'):
            log('rip_existing: no "layout_rules", layout-check skipped')
        else:
            from . import boardedit
            try:
                rep = boardedit.layout_check(board, cfg)
            except Exception as e:          # no KiCad python here
                log('rip_existing: layout-check skipped (%s)' % e)
            else:
                out.update({k: v for k, v in flagged_layout(rep).items() if k not in out})
    if 'drc' in sources:
        from . import drc
        r = drc.drc(board, cfg.get('project')) if board and os.path.exists(board) else None
        if r is None:
            log('rip_existing: KiCad DRC skipped (%s)' % (drc.LAST_ERROR or 'no board') )
        else:
            out.update({k: v for k, v in flagged_drc(r['items']).items() if k not in out})
    return out


def resolve(cfg, board_json, log=print):
    """run the checks the config's rip_existing asks for, once, and store their nets in
    cfg['rip_existing']['flagged_nets'] (stages, workers and the apply step read them from there)"""
    S = settings(cfg)
    srcs = set(S['flagged']) if S else set()
    for st in cfg.get('stages', []):
        try:
            s2 = settings(cfg, st)
        except ValueError:
            continue
        srcs |= set(s2['flagged']) if s2 else set()
    if not srcs:
        return {}
    found = run_checks(cfg, board_json, [x for x in SOURCES if x in srcs], log)
    kept = locked_flagged(cfg, board_json, found)
    found = {n: v for n, v in found.items() if n not in kept}
    top = cfg.get('rip_existing')
    # off at the top (only stages ask): keep it off there, the stages inherit the nets
    rx = {'all': True} if top is True else dict(top) if isinstance(top, dict) else {'enabled': False}
    have = list(rx.get('flagged_nets') or [])
    rx['flagged_nets'] = have + sorted(n for n in found if n not in have)
    cfg['rip_existing'] = rx
    log('rip_existing: %d nets flagged by %s%s' % (len(found), ', '.join(sorted(srcs)),
                                                    (': ' + ', '.join(sorted(found)[:12]) + (' ...' if len(found) > 12 else '')) if found else ''))
    for n, why in sorted(found.items())[:40]:
        log('  %s: %s' % (n, why))
    if kept:
        log('rip_existing: %d flagged nets kept as they are (their copper may not be ripped, so routing them again '
            'would only add copper): %s' % (len(kept), ', '.join(sorted(kept)[:12]) + (' ...' if len(kept) > 12 else '')))
        for n, why in sorted(kept.items())[:40]:
            log('  %s: %s' % (n, why))
    return found


def locked_flagged(cfg, board_json, found):
    """{net: why} of the flagged nets whose board copper stays (protect, protect_classes, rip_existing.locked, or
    every board track of the net locked in KiCad): a stage that routed them again would add a second route next to
    the old one"""
    import json, os
    if not found:
        return {}
    S = settings(cfg)
    if S is None:
        for st in cfg.get('stages', []):
            try:
                S = settings(cfg, st)
            except ValueError:
                continue
            if S is not None:
                break
    if S is None:
        return {}
    netclass = None
    if cfg.get('project'):
        try:
            from .rules import Rules
            netclass = Rules(cfg['project'], cfg.get('rules')).netclass
        except Exception:
            netclass = None
    pol = Policy(S, netclass)
    trk = {}
    if S['honor_locked'] and board_json and os.path.exists(board_json):
        b = json.load(open(board_json))
        for L, shp in b['shapes'].items():
            for s in shp:
                if s['k'] == 'seg' and s.get('ref') == 'trk' and s.get('id') and s.get('net') in found:
                    trk.setdefault(s['net'], []).append(bool(s.get('locked')))
    out = {}
    for n, why in found.items():
        if pol.locked_net(n):
            out[n] = '%s; protected or locked net' % why
        elif trk.get(n) and all(trk[n]):
            out[n] = '%s; every track locked in KiCad' % why
    return out

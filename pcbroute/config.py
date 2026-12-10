# config.py : the intent config (parts, flexible pins, buses, fan-out, finish) and how it compiles into
# routing stages. The intent config is the file you keep with the board: it says what the board needs,
# not how the router gets there. A config with "stages" is used as it is (advanced).
import math, re, copy
from . import detect

from .nets import POWER, configure as _power_cfg     # nets that go to planes
STAGE_KEYS = {'anneal_until', 'feasibility', 'feasibility_max', 'unlock', 'unlock_max', 'unlock_buses', 'layer_cost', 'net_layers', 'width', 'vias', 'viacost', 'repair_vias', 'repair_tries', 'check_connect', 'max_stalls', 'stall_freeze', 'named_blocker', 'blocker_near', 'blocker_tries', 'blocker_trials', 'exit_lane', 'no_escape',
              'cost_regions', 'novia', 'window', 'init', 'seeds', 'iters', 'swap_p', 'reloc_p', 'turn', 'pmax', 'pmul',
              'unblock', 'lock', 'rip', 'escapes', 'reserve', 'fanout', 'nets', 'escalate', 'stall', 'hotspot_retries', 'hotspots', 'fill_seeds', 'impedance', 'electrical', 'rip_existing', 'layer_dirs', 'layer_dir_cost', 'hotspot_renegotiate', 'hotspot_renegotiate_max', 'hotspot_margin', 'hotspot_cut_margin', 'escape_match', 'half_routed', 'hotspot_escape_parts', 'hotspot_rounds', 'hotspot_moves', 'hotspot_move_max', 'via_keepout', 'astar_weight', 'keep_way', 'keep_way_cost', 'keep_way_auto', 'via_spot_cost', 'piece_terms',
              'pairs', 'pair_gap', 'pair_width', 'pair_breakout', 'pair_crossover', 'solved_grace', 'solved_stop', 'drc_terms', 'hotspot_power', 'hotspot_power_pads', 'repair', 'rip_stage_nets', 'scenarios', 'shuffle_order', 'hotspot_own_parts', 'hotspot_move_tries'}


def _re_list(v):
    return [v] if isinstance(v, str) else list(v or [])


def signal_layers(cfg, board):
    ly = cfg.get('layers')
    if isinstance(ly, dict):
        return list(ly['signal'])
    if ly:
        return list(ly)
    return [board['layers'][0], board['layers'][-1]]


def bus_layers(cfg, bus, board):
    ly = bus.get('layers') or (cfg.get('layers', {}).get('bus') if isinstance(cfg.get('layers'), dict) else None)
    sig = signal_layers(cfg, board)
    return list(ly) if ly else sig[1:-1] or sig


def resolve_nets(spec, cfg, board, buses):
    """net regexes from a 'nets' spec: list of regexes, or 'bus:<name>' entries (the nets of that bus)"""
    out = []
    for s in _re_list(spec):
        if s.startswith('bus:'):
            b = buses.get(s[4:])
            if b is None:
                raise ValueError('unknown bus %r' % s)
            out += ['^' + re.escape(n) + '$' for n in b['_nets']]
        else:
            out.append(s)
    return out


def bus_net_list(bus, board, series=None):
    if bus.get('nets'):
        rx = [re.compile(x) for x in _re_list(bus['nets'])]
        nets = sorted({p['net'] for p in board['pads'] if any(r.search(p['net']) for r in rx)})
    else:
        a, b = bus['between']
        nets = detect.bus_nets(board, a, b, bus.get('series_refs', series or detect.SERIES))
    ex = [re.compile(x) for x in _re_list(bus.get('exclude'))]
    return [n for n in nets if not any(r.search(n) for r in ex)]


def corridor(board, a, b, margin=2.0):
    """polygon around both parts (convex hull of their pads + margin): bus routes stay inside"""
    import numpy as np
    from scipy.spatial import ConvexHull
    pts = [(p['x'], p['y']) for p in board['pads'] if p['ref'] in (a, b)]
    P = []
    for x, y in pts:
        for dx, dy in ((-margin, -margin), (margin, -margin), (margin, margin), (-margin, margin)):
            P.append((x + dx, y + dy))
    P = np.array(P); h = ConvexHull(P)
    return [list(map(float, P[k])) for k in h.vertices]


def _plane_nets(board):
    L = board.get('layers') or []
    outer = {L[0], L[-1]} if L else set()
    return {'^' + re.escape(z['net']) + '$' for z in board.get('zones', []) if z.get('net') and any(x not in outer for x in z['layers'])}


FAB_DEFAULT_VIA = [0.35, 0.2]


def _project_via(cfg):
    """the via of the project's Default netclass, or None"""
    try:
        import json
        pro = json.load(open(cfg['project']))
        for c in pro['net_settings']['classes']:
            if c.get('name') == 'Default' and c.get('via_diameter') and c.get('via_drill'):
                return [float(c['via_diameter']), float(c['via_drill'])]
    except Exception:
        pass
    return None


def apply_fab(cfg):
    """the fab section: what the board house builds (some of it at extra cost), resolved into the keys the
    stages read. `via` (the via every stage places) comes from fab.via, else the top-level via, else the
    project's Default netclass via, else 0.35 / 0.2. fab.via_in_pad gates every via in a pad:
      false / "none": no via in any pad (area arrays escape with dogbones only, passives radially)
      "bga" (default): area arrays per their escape rule (via in pad at 0.65 mm pitch and below), not passives
      true / "all": also the power and ground pads of passives (same as passive_via_in_pad)
    """
    fab = cfg.get('fab') or {}
    if 'via' in fab:
        if 'via' in cfg and [float(v) for v in cfg['via']] != [float(v) for v in fab['via']]:
            raise ValueError('via %s and fab.via %s differ: give one' % (cfg['via'], fab['via']))
        cfg['via'] = list(fab['via'])
    elif 'via' not in cfg:
        cfg['via'] = _project_via(cfg) or list(FAB_DEFAULT_VIA)
    vip = fab.get('via_in_pad', 'bga')
    if vip in (False, 'none'):
        if cfg.get('passive_via_in_pad'):
            raise ValueError('passive_via_in_pad is set but fab.via_in_pad is %r' % vip)
        cfg['passive_via_in_pad'] = False
        cfg['via_in_pad_ok'] = False
    else:
        cfg['via_in_pad_ok'] = True
        if vip in (True, 'all'):
            cfg.setdefault('passive_via_in_pad', True)
    return cfg


def load_edit_config(path):
    """route.json for the board queries and edits (viaspot, add-via, ...): paths relative to the config file and
    the fab section resolved as a run does it, so `via` is the via the stages place (fab.via first). ValueError
    when fab and the top level disagree"""
    import json, os
    with open(path) as f:
        cfg = json.load(f)
    base = os.path.dirname(os.path.abspath(path))
    for k in ('board', 'project'):
        if isinstance(cfg.get(k), str) and not os.path.isabs(cfg[k]):
            cfg[k] = os.path.normpath(os.path.join(base, cfg[k]))
    if 'project' not in cfg and isinstance(cfg.get('board'), str):
        cfg['project'] = os.path.splitext(cfg['board'])[0] + '.kicad_pro'
    return apply_fab(cfg)


def pin_power_nets(cfg, board):
    """nets on the power and ground pins of FPGAs (pin-name library + the config's "pins")"""
    from . import library
    return library.power_pin_nets(board, cfg)


LOCAL_SPAN = 8.0        # the local stage's default span, mm


def implicit_local(cfg):
    """a note when compile_config adds the local stage without the config asking for it ("local" not set, no
    explicit "stages"), else None"""
    if cfg.get('stages') or 'local' in cfg:
        return None
    return ('a "local" stage is added before the buses and fan-outs: nets whose pads all lie within %g mm of each '
            'other, none on an area-array part, routed first. Set "local": false to turn it off, or '
            '"local": {"span": mm, ...stage keys} to change it' % LOCAL_SPAN)


def compile_config(cfg, board):
    """intent config -> cfg with 'groups' and 'stages' (a config that already has stages is returned as is)"""
    from .neck import compile_regions
    if cfg.get('stages'):
        apply_fab(cfg)
        if cfg.get('neckdown') and 'neck_regions' not in cfg:
            cfg['neck_regions'] = compile_regions(cfg, board)
        return cfg
    cfg = copy.deepcopy(cfg)
    apply_fab(cfg)
    cfg['neck_regions'] = compile_regions(cfg, board)
    # nets on power and ground pins (pin-name library + the config's "pins") are power everywhere, in the
    # worker processes too: they go into power_nets by name
    pp = pin_power_nets(cfg, board)
    if pp:
        cfg['power_nets'] = list(cfg.get('power_nets', [])) + ['^%s$' % re.escape(n) for n in sorted(pp)]
    _power_cfg(cfg.get('power_nets'), board, cfg.get('signal_nets') or [])
    sig = signal_layers(cfg, board)
    cfg['layers'] = sig
    if cfg.get('window') in (None, 'board'):
        x0, y0, x1, y1 = board['edge']; cfg['window'] = [x0, y0, x1, y1]
    parts = cfg.get('parts', {})
    bg = {b['ref']: b for b in detect.bgas(board, cfg=cfg)}
    if bg and cfg.get('align_grid', True):
        # the routing grid on the densest BGA's balls: its escapes and the paths between balls fall on cells
        # instead of half a cell off (the window grows by less than a cell toward the lower left)
        G = cfg.get('grid', 0.05)
        ref = min(bg, key=lambda r: (bg[r].get('pitch', 1.0), -len([p for p in board['pads'] if p['ref'] == r])))
        ps = [p for p in board['pads'] if p['ref'] == ref]
        px = sorted(p['x'] for p in ps)[len(ps) // 2]; py = sorted(p['y'] for p in ps)[len(ps) // 2]
        x0, y0, x1, y1 = cfg['window']
        cfg['window'] = [round(px - math.ceil((px - x0) / G - 1e-6) * G, 6), round(py - math.ceil((py - y0) / G - 1e-6) * G, 6), x1, y1]
    buses = {}
    for k, bus in enumerate(cfg.get('buses', [])):
        bus = dict(bus); bus.setdefault('name', 'bus%d' % k)
        bus['_nets'] = bus_net_list(bus, board, cfg.get('series_refs'))
        buses[bus['name']] = bus
    # flexible pins -> swap groups
    groups = []; group_bus = {}
    for ref, pc in parts.items():
        esc = dict({'via_in_pad': bg[ref]['escape']['via_in_pad'] if ref in bg else False, 'dogbone': 'diag', 'min_ring': 1},
                   **pc.get('escape', {}))
        for k, fl in enumerate(pc.get('flexible', [])):
            g = {'name': fl.get('name', '%s_flex%d' % (ref, k)), 'ref': ref, 'pins': fl['pins'],
                 'nets': resolve_nets(fl.get('nets', []), cfg, board, buses), 'fixed': list(fl.get('fixed', [])),
                 'allow': dict(fl.get('allow', {})), 'spares': fl.get('spares', True),
                 'escape': dict(esc, **fl.get('escape', {}))}
            groups.append(g)
            for s in _re_list(fl.get('nets', [])):
                if s.startswith('bus:'):
                    group_bus[g['name']] = s[4:]
    cfg['groups'] = groups
    used = set()
    stages = []
    # vias from the BGA power balls to their planes come first, before signals take the room between the balls
    pl = cfg.get('planes', 'auto')
    if pl:
        pl = {} if pl in ('auto', True) else dict(pl)
        refs = pl.get('refs') or sorted(bg)
        outer = {board['layers'][0], board['layers'][-1]}
        has_plane = any(L not in outer and z['net'] for z in board.get('zones', []) for L in z['layers'])
        if refs and has_plane:
            stages.append({'name': 'planes', 'nets': {'match': []}, 'rip_stage_nets': False, 'groups': [], 'layers': sig,
                           'layer_cost': {L: (1.0 if L in (sig[0], sig[-1]) else 1.3) for L in sig},
                           'vias': 'all', 'viacost': 4.0, 'reserve': [], 'init': ['keep'], 'seeds': [1], 'iters': 100,
                           'fanout': {'nets': pl.get('nets', POWER + list(cfg.get('power_nets', [])) + sorted(_plane_nets(board))), 'refs': '^(%s)$' % '|'.join(re.escape(r) for r in refs),
                                      **{k: v for k, v in pl.items() if k not in ('refs', 'nets')}}})
    # short local nets (an LED and its resistor and transistor, a pull-up next to its part) before the buses and
    # fan-outs wrap their pads: routed late, they found every way out taken. Not locked: a later stage may rip
    # them (and routes them again) when it must.
    lc_ = cfg.get('local', 'auto')
    if lc_:
        lc_ = {} if lc_ in ('auto', True) else dict(lc_)
        stages.append({'name': 'local', 'nets': {'local': lc_.get('span', LOCAL_SPAN), 'local_exclude_refs': sorted(bg),
                                                 'unrouted_only': True},
                       'groups': [], 'layers': sig, 'layer_cost': {L: (1.0 if L in (sig[0], sig[-1]) else 1.2) for L in sig},
                       'vias': 'all', 'viacost': 6.0, 'reserve': [], 'escapes': [], 'init': ['keep'], 'seeds': [1, 2],
                       'iters': 100, 'lock': False,
                       **({'pairs': cfg['finish']['pairs']} if (cfg.get('finish') or {}).get('pairs') else {}),
                       **{k: v for k, v in lc_.items() if k in STAGE_KEYS}})
    # one stage per bus
    for name, bus in buses.items():
        bl = bus_layers(cfg, bus, board)
        lay = bl + [L for L in sig[1:-1] if L not in bl] + [L for L in (sig[-1], sig[0]) if L not in bl]
        lc = {L: (1.0 if L in bl else (1.2 if L in sig[1:-1] else 1.5)) for L in sig}
        lc.update(bus.get('layer_cost', {}))
        gs = [g['name'] for g in groups if group_bus.get(g['name']) == name] + list(bus.get('flexible', []))
        used |= set(gs)
        st = {'name': name, 'nets': {'match': ['^' + re.escape(n) + '$' for n in bus['_nets']]}, 'groups': gs,
              'layers': lay, 'layer_cost': lc, 'vias': bus.get('vias', 'none'), 'repair_vias': bus.get('repair_vias', 'all'),
              'reserve': [{'refs': 'auto'}], 'escapes': [], 'init': ['keep', 'lsa', 'lsa2'], 'seeds': [1, 2], 'iters': 300}
        if bus.get('width'):
            st['width'] = bus['width']
        st['escalate'] = {'vias': st['vias'] != 'none', 'layers': True}
        flexref = {g['ref'] for g in groups if g['name'] in gs}
        for ref in bus.get('between', []):
            if ref in flexref:
                continue
            pc = parts.get(ref, {}); e = pc.get('escape', {})
            st['escapes'].append({'refs': '^%s$' % re.escape(ref), 'via_in_pad': e.get('via_in_pad', bg[ref]['escape']['via_in_pad'] if ref in bg else False),
                                  'dogbone': e.get('dogbone', 'diag'), **({'sides': e['sides']} if 'sides' in e else {})})
        if bus.get('passives_escape', True):
            st['escapes'].append({'refs': r'^(R|C|FB|L)\d', 'via_in_pad': False, 'dogbone': 'radial',
                                  'sides': bus.get('passives_sides', [sig[0][0]])})
        if bus.get('corridor', 'auto') == 'auto' and len(bus.get('between', [])) == 2:
            poly = corridor(board, *bus['between'], margin=bus.get('corridor_margin', 2.0))
            st['outside_cost'] = {'poly': poly, 'cost': bus.get('corridor_cost', 4.0)}
        for k in STAGE_KEYS:
            if k in bus and k not in ('nets',):
                st[k] = bus[k]
        stages.append(st)
    # fan-out of every BGA (or the parts listed), with the flexible groups no bus used
    fo = cfg.get('fanout', 'auto')
    fan_parts = [b for b in bg if bg[b]['needs_escape']] if fo == 'auto' else [f['part'] for f in fo]
    fcfg = {} if fo == 'auto' else {f['part']: f for f in fo}
    for ref in fan_parts:
        f = fcfg.get(ref, {})
        gs = [g['name'] for g in groups if g['ref'] == ref and g['name'] not in used]
        used |= set(gs)
        st = {'name': 'fanout_%s' % ref, 'nets': {'touching': ref, 'follow_series': True, 'unrouted_only': True,
                                                    'series_refs': cfg.get('series_refs', detect.SERIES)},
              'groups': gs, 'layers': sig, 'layer_cost': {L: (1.0 if L in sig[1:-1] else 1.15) for L in sig},
              'vias': 'all', 'viacost': 8.0, 'reserve': [{'refs': 'auto'}], 'init': ['keep', 'lsa'] if gs else ['keep'],
              'seeds': [1, 2, 3], 'iters': 150}
        for k in STAGE_KEYS:
            if k in f:
                st[k] = f[k]
        stages.append(st)
    cfg['stages'] = stages
    cfg['bus_nets'] = sorted({n for b in buses.values() for n in b['_nets']})     # unlock leaves these alone
    fin = dict(cfg.get('finish', {}))
    cfg['finish'] = fin
    return cfg


CONFIG_VERSION = 1      # the route.json format (the top-level "version" key)


def config_version_problem(cfg):
    """what is wrong with the config's format version, or None"""
    ver = cfg.get('version', CONFIG_VERSION)
    if isinstance(ver, int) and not isinstance(ver, bool) and ver > CONFIG_VERSION:
        return ('route.json is format version %d; this pcb-router reads version %d and older: upgrade pcb-router'
                % (ver, CONFIG_VERSION))
    return None


def check_config(cfg, board):
    """problems in an intent config, as (level, message); level is 'error' or 'warn'"""
    out = []
    if config_version_problem(cfg):
        out.append(('error', config_version_problem(cfg)))
    try:
        import jsonschema, json, os
        sch = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'schema', 'route.schema.json')
        if os.path.exists(sch):
            v = jsonschema.Draft202012Validator(json.load(open(sch)))
            src = {k: x for k, x in cfg.items() if k not in ('board_json', 'input_board')}
            for e in sorted(v.iter_errors(src), key=lambda e: list(e.path)):
                out.append(('error', 'schema: %s at %s' % (e.message[:160], '/'.join(map(str, e.path)) or '(top)')))
        else:
            out.append(('warn', 'schema file missing (%s): the config is not checked against the schema' % sch))
    except ImportError:
        out.append(('warn', 'jsonschema is not installed: the config is not checked against the schema'))
    from . import library, zones
    out += zones.problems(cfg, board)
    for msg in library.get(cfg)['problems']:
        out.append(('warn', 'pin-name library: ' + msg))
    for where, pr in [('pins', cfg.get('pins'))] + [('parts.%s.pins' % r, (pc or {}).get('pins')) for r, pc in cfg.get('parts', {}).items()]:
        if not pr:
            continue
        if pr.get('family') and pr['family'] not in library.get(cfg)['families']:
            out.append(('error', '%s.family %r is not in the pin-name library (%s)' % (where, pr['family'], ', '.join(sorted(library.get(cfg)['families'])))))
        for k in ('bank', 'clock'):
            if isinstance(pr.get(k), str):
                try:
                    if re.compile(pr[k]).groups < 1 and k == 'bank':
                        out.append(('error', '%s.bank needs a group for the bank, e.g. "^IO_.*_(\\d+)$"' % where))
                except re.error as e:
                    out.append(('error', '%s.%s: bad regex: %s' % (where, k, e)))
    refs = {p['ref'] for p in board['pads']}
    cu = set(board['layers'])
    try:
        c = compile_config(cfg, board)
    except Exception as e:
        return [('error', 'does not compile: %s' % e)]
    for L in c['layers']:
        if L not in cu:
            out.append(('error', 'layer %s is not on the board (%s)' % (L, ', '.join(board['layers']))))
    planes = set(detect.plane_layers(board))
    for L in c['layers']:
        if L in planes:
            out.append(('warn', 'layer %s carries a plane (zones cover much of the board): routing on it cuts the plane. '
                                'Leave it out of layers.signal unless you mean it' % L))
    from .neck import sealed_advice
    out += sealed_advice(c, board)
    for ref, pc in cfg.get('parts', {}).items():
        if ref not in refs:
            out.append(('error', 'part %s is not on the board' % ref))
    pads = {}
    for p in board['pads']:
        pads.setdefault(p['ref'], {})[p['n']] = p
    for g in c.get('groups', []):
        ps = pads.get(g['ref'], {})
        slots = [n for n, p in ps.items() if re.search(g['pins'], p.get('fn') or '')]
        if not slots:
            out.append(('error', 'group %s: no pin of %s has a pin function matching %r' % (g['name'], g['ref'], g['pins'])))
            continue
        rx = [re.compile(x) for x in g['nets']]
        nets = {p['net'] for n, p in ps.items() if n in slots and any(r.search(p['net']) for r in rx)}
        if not nets:
            out.append(('error', 'group %s: none of its nets sits on its pins (nets %s)' % (g['name'], g['nets'][:3])))
        outside = sorted({p['net'] for n, p in ps.items() if n not in slots and any(r.search(p['net']) for r in rx)})
        if outside:
            out.append(('warn', 'group %s: %d of its nets sit on pins outside the group and will not move: %s'
                        % (g['name'], len(outside), [o.split('/')[-1] for o in outside[:6]])))
        for f in g['fixed']:
            if f not in ps:
                out.append(('error', 'group %s: fixed pin %s does not exist on %s' % (g['name'], f, g['ref'])))
            elif f not in slots:
                out.append(('warn', 'group %s: fixed pin %s is not one of the group pins' % (g['name'], f)))
        free = [n for n in slots if n not in g['fixed'] and (not ps[n]['net'] or ps[n]['net'].startswith('unconnected')
                                                             or any(r.search(ps[n]['net']) for r in rx))]
        movable = [n for n in nets]
        if len(free) < len(movable) - len(g['fixed']):
            out.append(('error', 'group %s: %d nets but only %d free pins' % (g['name'], len(movable), len(free))))
        for pat, fn in g['allow'].items():
            hit = [n for n in nets if re.search(pat, n)]
            ok = [s for s in free if re.search(fn, ps[s].get('fn') or '')]
            if hit and len(ok) < len(hit):
                out.append(('error', 'group %s: %d nets match %r but only %d pins match %r' % (g['name'], len(hit), pat, len(ok), fn)))
    for st in c['stages']:
        if 'match' in st['nets'] and not st['nets']['match'] and not st.get('fanout'):
            out.append(('error', 'stage %s selects no nets' % st['name']))
    out += _fab_checks(cfg, c)
    out += _area_array_checks(cfg, board, refs)
    for k, b in enumerate(cfg.get('buses', [])):
        for r in b.get('between', []):
            if r not in refs:
                out.append(('error', 'bus %s: part %s is not on the board' % (b.get('name', 'bus%d' % k), r)))
    return out


def _area_array_checks(cfg, board, refs):
    """escape rules that no area-array part takes: an aQFN or a sparse array that detect does not see as one
    (parts.<ref>.area_array makes it one), or a regex that misses"""
    out = []
    bg = {b['ref'] for b in detect.bgas(board, cfg=cfg)}
    parts = cfg.get('parts') or {}
    bus_ends = {r for b in cfg.get('buses', []) for r in b.get('between', [])}
    hint = 'set parts.%s.area_array: true if it is one'
    for ref, pc in parts.items():
        pc = pc or {}
        if ref not in refs:
            continue
        if pc.get('area_array') is True and ref not in bg:
            out.append(('warn', 'part %s: area_array is true but it has fewer than 2 SMD pads' % ref))
        elif pc.get('escape') and ref not in bg and ref not in bus_ends and not pc.get('flexible'):
            out.append(('warn', ('part %s: not detected as an area array and in no bus, so its escape is not used '
                                 '(no fan-out stage, no reserved escapes): ' + hint) % (ref, ref)))
    for st in cfg.get('stages') or []:
        for e in st.get('escapes') or []:
            rx = e.get('refs')
            if not isinstance(rx, str) or e.get('dogbone') == 'radial':
                continue        # radial escapes are for passives and connectors
            try:
                hit = sorted(r for r in refs if re.search(rx, r))
            except re.error:
                continue
            if not hit:
                out.append(('warn', 'stage %s: escapes entry %r matches no part' % (st.get('name'), rx)))
            elif not set(hit) & bg:
                out.append(('warn', ('stage %s: escapes entry %r matches %s, none of them detected as an area array: '
                                     'reserved escapes, the local stage and the fan-out skip them; ' + hint)
                            % (st.get('name'), rx, ', '.join(hit[:6]), hit[0])))
    return out


def _fab_checks(cfg, c):
    """config values below what the fab section says the board house builds"""
    fab = cfg.get('fab') or {}
    out = []
    dia, drill = c['via']
    if fab.get('min_drill') and drill < fab['min_drill'] - 1e-9:
        out.append(('error', 'via drill %.3g is below fab.min_drill %.3g' % (drill, fab['min_drill'])))
    if fab.get('min_via') and dia < fab['min_via'] - 1e-9:
        out.append(('error', 'via diameter %.3g is below fab.min_via %.3g' % (dia, fab['min_via'])))
    if fab.get('min_annular') and (dia - drill) / 2 < fab['min_annular'] - 1e-9:
        out.append(('error', 'via annular ring %.3g is below fab.min_annular %.3g' % ((dia - drill) / 2, fab['min_annular'])))
    mt, mc = fab.get('min_track'), fab.get('min_clearance')
    widths = [('neckdown %s' % r['refs'], r.get('width', 0.1), r.get('clearance', 0.1)) for r in cfg.get('neckdown') or []]
    widths += [('bus %s' % b.get('name'), b['width'], None) for b in cfg.get('buses', []) if b.get('width')]
    for what, w, cl in widths:
        if mt and w < mt - 1e-9:
            out.append(('error', '%s: width %.3g is below fab.min_track %.3g' % (what, w, mt)))
        if mc and cl is not None and cl < mc - 1e-9:
            out.append(('error', '%s: clearance %.3g is below fab.min_clearance %.3g' % (what, cl, mc)))
    out += _project_checks(cfg, c)
    if not c.get('via_in_pad_ok', True):
        for ref, pc in cfg.get('parts', {}).items():
            if (pc.get('escape') or {}).get('via_in_pad') not in (None, False):
                out.append(('warn', 'part %s asks for via in pad but fab.via_in_pad is off: it escapes with dogbones only' % ref))
    return out


def _project_checks(cfg, c):
    """the config's via against the KiCad project's own board rules: KiCad's DRC flags every via below them
    (drill_out_of_range), so the finish keeps none of the trials that add one"""
    import json, os
    pro = cfg.get('project')
    if not pro or not os.path.exists(pro):
        return []
    try:
        r = json.load(open(pro)).get('board', {}).get('design_settings', {}).get('rules', {})
    except Exception:
        return []
    dia, drill = c['via']; out = []
    rules = [('drill', drill, 'min_through_hole_diameter'), ('diameter', dia, 'min_via_diameter'),
             ('annular ring', (dia - drill) / 2, 'min_via_annular_width')]
    for what, v, k in rules:
        if r.get(k) is not None and v < r[k] - 1e-9:
            out.append(('error', 'via %s %.3g is below the project rule %s %.3g (%s): KiCad flags every via the router '
                                 'adds. Lower the rule in Board Setup or use a larger via' % (what, v, k, r[k], os.path.basename(pro))))
    return out


def explain(cfg, board):
    c = compile_config(cfg, board)
    L = ['layers: %s' % ', '.join(c['layers'])]
    for g in c.get('groups', []):
        L.append('flexible pins %s on %s: pins %s, %d net patterns, fixed %s, allow %s' % (
            g['name'], g['ref'], g['pins'], len(g['nets']), g['fixed'] or '-', g['allow'] or '-'))
    for st in c['stages']:
        n = st['nets']
        what = ('%d nets' % len(n['match'])) if 'match' in n else ', '.join('%s=%s' % kv for kv in n.items())
        L.append('stage %s: %s on %s, swap %s, vias %s, %d scenarios x %d passes' % (
            st['name'], what, '/'.join(st['layers']), st.get('groups') or '-', st.get('vias'),
            len(st.get('init', ['keep'])) * len(st.get('seeds', [1])), st.get('iters', 200)))
    L.append('finish: %d rounds of "route what KiCad still reports unconnected, vias to the planes"' % c['finish'].get('rounds', 3))
    for r in c.get('neck_regions', []):
        L.append('neck-down on %s: tracks at most %.3g mm, clearance at most %.3g mm' % (r['ref'], r['w'], r['c']))
    from .neck import sealed_advice
    L += ['note: ' + m for lvl, m in sealed_advice(c, board)]
    if implicit_local(cfg):
        L.append('note: ' + implicit_local(cfg))
    return '\n'.join(L)

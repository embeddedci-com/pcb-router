# stage.py : one routing stage = net selection + escapes + pin-swap PathFinder over scenarios + repair
import json, math, re, os, copy, random, time, itertools
import numpy as np
from .rules import Rules
from .model import Model
from .router import Router
from .pins import Component, Escapes, SwapGroup, SlotBlocks, power_net, pad_cap


def log(*a):
    print(*a, flush=True)


# ---------------------------------------------------------------------------- board state
def apply_assign(board, assigns):
    """rename U pins per swap results: assigns {ref: {net: pin}}"""
    for ref, amap in assigns.items():
        pin2net = {p: n for n, p in amap.items()}
        moved = set(amap.values())
        for p in board['pads']:
            if p['ref'] == ref and (p['n'] in moved or p['net'] in amap):
                p['net'] = pin2net.get(p['n'], 'unconnected-(%s-Pad%s)' % (ref, p['n']))
        for L, shp in board['shapes'].items():
            for s in shp:
                r = s.get('ref', '') if s['k'] == 'poly' else s.get('id', '')
                if r.startswith(ref + '.'):
                    n = r[len(ref) + 1:]
                    if n in moved or s['net'] in amap:
                        s['net'] = pin2net.get(n, 'unconnected-(%s-Pad%s)' % (ref, n))


def move_part(board, ref, dx, dy, rot=0):
    """shift a footprint's pads (and pad holes) in the board dict; rot (degrees, a multiple of 90) turns it
    about its origin first, the way KiCad does (counter-clockwise as seen from the top, y pointing down)"""
    f0 = next((f for f in board['footprints'] if f['ref'] == ref), None)
    rot = int(round(rot or 0)) % 360
    if rot and f0 is not None:
        cx, cy = f0['x'], f0['y']
        c, s_ = {90: (0, 1), 180: (-1, 0), 270: (0, -1)}[rot]

        def T(x, y):
            u, v = x - cx, y - cy
            return cx + c * u + s_ * v, cy - s_ * u + c * v
    else:
        def T(x, y):
            return x, y
    for p in board['pads']:
        if p['ref'] == ref:
            x, y = T(p['x'], p['y']); p['x'] = x + dx; p['y'] = y + dy
    for L, shp in board['shapes'].items():
        for s in shp:
            r = s.get('ref', '') if s['k'] == 'poly' else s.get('id', '')
            if r.startswith(ref + '.'):
                if s['k'] == 'poly':
                    s['pts'] = [[a + dx, b + dy] for a, b in (T(x, y) for x, y in s['pts'])]
                else:
                    x, y = T(s['x'], s['y']); s['x'] = x + dx; s['y'] = y + dy
    for f in board['footprints']:
        if f['ref'] == ref:
            if f.get('crtyd'):
                c0 = f['crtyd']; q = [T(c0[0], c0[1]), T(c0[2], c0[3])]
                f['crtyd'] = [min(q[0][0], q[1][0]) + dx, min(q[0][1], q[1][1]) + dy, max(q[0][0], q[1][0]) + dx, max(q[0][1], q[1][1]) + dy]
            f['x'] += dx; f['y'] += dy
            if rot:
                f['rot'] = (f.get('rot', 0) + rot) % 360


def item_of(s, L):
    """rip item for a board copper shape (track segment or via)"""
    if s['k'] == 'seg':
        return {'k': 'seg', 'layer': L, 'a': list(s['a']), 'b': list(s['b']), 'net': s['net']}
    return {'k': 'via', 'x': s['x'], 'y': s['y'], 'net': s['net']}


def rip_fn(rules_list, existing=None):
    """skip(shape, layer) for ripped copper. rules: {'nets': [regex], 'region': [x0,y0,x1,y1]} or
    {'items': [{'k': 'seg', 'layer', 'a', 'b'} | {'k': 'via', 'x', 'y'}]} (exact copper items).
    The board's own tracks (they carry a uuid) are never ripped, unless `existing` (ripup.Policy, route.json
    rip_existing) lets them go; with it, its locked copper (KiCad's flag, its locked nets) stays too."""
    from .ripup import board_copper
    comp = [([re.compile(x) for x in r['nets']], r.get('region')) for r in rules_list if 'nets' in r]
    segs = set(); vias = set()
    q = lambda v: round(v * 1000)
    for r in rules_list:
        for it in r.get('items', []):
            if it['k'] == 'seg':
                a, b = (q(it['a'][0]), q(it['a'][1])), (q(it['b'][0]), q(it['b'][1]))
                segs.add((it['layer'],) + tuple(sorted((a, b))))
            else:
                vias.add((q(it['x']), q(it['y'])))

    def inreg(s, reg):
        if reg is None:
            return True
        pts = [s['a'], s['b']] if s['k'] == 'seg' else [(s['x'], s['y'])]
        return any(reg[0] <= x <= reg[2] and reg[1] <= y <= reg[3] for x, y in pts)

    def skip(s, L):
        if s['k'] == 'poly' or s.get('ref') not in ('trk', 'via', 'hole', 'new'):
            return False
        if s.get('id') and (existing is None or s.get('ref') != 'trk'):
            return False
        if existing is not None and board_copper(s) and not existing.ok(s):
            return False
        if s['k'] == 'seg' and segs:
            a, b = (q(s['a'][0]), q(s['a'][1])), (q(s['b'][0]), q(s['b'][1]))
            if (L,) + tuple(sorted((a, b))) in segs:
                return True
        if s['k'] == 'circ' and vias and (q(s['x']), q(s['y'])) in vias:
            return True
        for res, reg in comp:
            if any(r.search(s['net']) for r in res) and inreg(s, reg):
                return True
        return False
    return skip


def movable(cfg, ref, npads):
    """may the unblock step move this part: small parts by default, plus the refs listed in `movable`
    (exact refs or regexes, any pad count)"""
    if any(ref == x or re.fullmatch(x, ref) for x in cfg.get('movable', [])):
        return True
    return npads <= cfg.get('move_max_pads', 3) and bool(re.match(cfg.get('movable_refs', r'^(R|C|L|FB|D|LED)\d'), ref))


def attached(board, ref):
    """loose tracks and vias that end on a pad of ref: [(layer, shape)]"""
    from .pins import polydist
    polys = [(L, s['pts'], s['net']) for L, shp in board['shapes'].items() for s in shp
             if s['k'] == 'poly' and s.get('ref', '').startswith(ref + '.')]
    out = []
    for L, shp in board['shapes'].items():
        for s in shp:
            if s['k'] == 'seg' and s.get('ref') == 'trk':
                for PL, pts, net in polys:
                    if PL == L and net == s['net'] and (polydist(*s['a'], pts) == 0 or polydist(*s['b'], pts) == 0):
                        out.append((L, s)); break
            elif s['k'] == 'circ' and s.get('ref') in ('via', 'hole') and not s.get('id'):
                for PL, pts, net in polys:
                    if net == s['net'] and polydist(s['x'], s['y'], pts) == 0:
                        out.append((L, s)); break
    return out


def stage_policy(cfg, name, netclass=None):
    """the rip_existing policy (ripup.Policy) of the stage called name, None when it has none (a result without a
    stage of the config, such as a plain route, gets the config's own)"""
    from .ripup import policy
    st = next((s for s in cfg.get('stages', []) if s.get('name') == name), None)
    return policy(cfg, st, netclass)


def any_skip(skips):
    """skip(shape, layer) that is true when one of skips is"""
    return lambda s, L: any(f(s, L) for f in skips)


def results_skips(results, cfg, netclass=None):
    """one rip filter per result for the copper it ripped, each under the rip_existing of the stage that ripped it:
    a later stage with another rip_existing (or none) must not bring back board tracks an earlier one ripped"""
    out = []
    for r in results:
        rr = stage_rips(r)
        if rr:
            out.append(rip_fn(rr, stage_policy(cfg, r.get('stage'), netclass)))
    return out


def stage_rips(r):
    """rip rules a stage result carries for later stages and the apply step"""
    keep = set(r.get('rejoined', []))       # nets pulled in: only their listed items are ripped (auto_rip)
    ns = [n for n in r.get('nets', []) if n not in keep]
    out = [{'nets': ['^' + re.escape(n) + '$' for n in ns]}] if ns and r.get('rip_stage_nets', True) else []
    return out + list(r.get('auto_rip', []))


def impedance(cfg, st, net):
    """({layer: width}, {layer: gap}) of the first `impedance` rule (stage, else top level) whose `nets`
    regex matches net: controlled-impedance nets need another width on outer (microstrip) and inner
    (stripline) layers. ({}, {}) when none matches."""
    for r in st.get('impedance', cfg.get('impedance', [])):
        if re.search(r['nets'], net):
            return dict(r.get('widths', {})), dict(r.get('gaps', {}))
    return {}, {}


from .neck import width as neck_width, split as neck_split


_STACKS = {}


def electrical(cfg, stage, rules, router, board, nets):
    """the electrical loop of a stage (emaware.Loop: costs, widths, rip-up over budget), None when the config
    has no `electrical` or the stage sets `"electrical": false`"""
    from . import emaware, emodel
    s = emaware.settings(cfg)
    if s is None or stage.get('electrical', True) is False:
        return None
    b = cfg.get('board')
    if b not in _STACKS:
        try:
            _STACKS[b] = emodel.read_stackup(b)
        except (OSError, TypeError):
            _STACKS[b] = emodel.default_stackup(board['layers'])
    # the copper that stays in this stage (board tracks not ripped, earlier stages): it couples with the nets routed
    loop = emaware.Loop(router, board, _STACKS[b], s, emaware.Classes(s, rules), power_net, nets, fixed={'shapes': router.m.shapes})
    router.net_cost = loop.cost; router.em = loop
    return loop


def seg_w(res, n, L):
    """width of a stage result's track of net n on layer L"""
    return res.get('wl', {}).get(n, {}).get(L) or res['w'].get(n, 0.1)


def commit(m, res):
    """add a stage result's copper to a model"""
    for n, segs in res['segs'].items():
        nk = getattr(getattr(m, 'R', None), 'neck', None) or []
        m.add_route(n, [(L, a, b, neck_width(nk, a, b, seg_w(res, n, L))) for L, a, b in segs], [])
    for n, vs in res['vias'].items():
        m.add_route(n, [], [tuple(v) for v in vs])
    for s in res['stubs']:
        m.add_route(s['net'], [(s['layer'], s['a'], s['b'], s['w'])], [])


def _edge(x, y, pts):
    """distance from (x, y) to the outline pts (at most 9), plain floats"""
    d2 = 81.0; n = len(pts)
    for k in range(n):
        ax, ay = pts[k]; bx, by = pts[(k + 1) % n]
        dx = bx - ax; dy = by - ay; L2 = dx * dx + dy * dy
        t = 0.0 if L2 < 1e-18 else min(1.0, max(0.0, ((x - ax) * dx + (y - ay) * dy) / L2))
        ex = x - ax - t * dx; ey = y - ay - t * dy
        d2 = min(d2, ex * ex + ey * ey)
    return math.sqrt(d2)


# ---------------------------------------------------------------------------- context
class Ctx:
    """everything a stage needs; rebuilt in every worker process"""

    def __init__(self, cfg, stage, prev, relax=None):
        """relax: None | 'copper' (loose tracks and vias of other nets are left out, to find what blocks a net)
        | 'locked' (as copper, and the locked copper of earlier stages too)
        | 'parts' (also the pads of small 2-pin parts) | ('part', ref) (one part and its copper left out)"""
        self.cfg = cfg; self.st = stage; self.relax = relax
        self.R = Rules(cfg['project'], cfg.get('rules'))
        self.R.neck = cfg.get('neck_regions', [])
        board = json.load(open(cfg['board_json']))
        from .nets import configure
        configure(cfg.get('power_nets'), board, cfg.get('signal_nets') or [])         # nets with inner plane zones are power everywhere
        self.moves = list(cfg.get('moves', []))
        for r in prev:
            self.moves += r.get('moves', [])
        self.moves += stage.get('auto_moves', [])
        for mv in self.moves:
            move_part(board, mv['ref'], mv['dx'], mv['dy'], mv.get('rot', 0))
        assigns = {}
        for r in prev:
            for g, a in r.get('assign', {}).items():
                assigns.setdefault(a['ref'], {}).update(a['map'])
        apply_assign(board, assigns)
        self.board = board
        self.prev = prev
        self.groups_cfg = {g['name']: g for g in cfg.get('groups', [])}
        act = [self.groups_cfg[g] for g in stage.get('groups', [])]
        self.comps = {}
        for g in act:
            self.comps.setdefault(g['ref'], Component(board, g['ref']))
        self.groups = [SwapGroup(g, board, self.comps[g['ref']], self.R) for g in act]
        slotpads = {g.ref + '.' + s for g in self.groups for s in g.slots}
        # nets of this stage
        self.nets = self.select_nets()
        own = list(cfg.get('rip', [])) + list(stage.get('rip', [])) + list(stage.get('auto_rip', []))
        if stage.get('rip_stage_nets', True):
            own.append({'nets': ['^' + re.escape(n) + '$' for n in self.nets if n not in self.pulled]})
        rips = own + [x for r in prev for x in stage_rips(r)]
        from .ripup import policy
        self.existing = policy(cfg, stage, self.R.netclass)       # route.json rip_existing (None: board copper fixed)
        # original copper of nets routed by earlier stages stays ripped, as each of those stages' rip_existing let
        # it go (this stage's own may be off)
        base_skip = any_skip([rip_fn(own, self.existing)] + results_skips(prev, cfg, self.R.netclass))
        # nets that lose copper here (named items, or a net pattern): their terminals come from what is left
        # in the model (build_terms); every other net goes by KiCad's list of this very board
        pats = [re.compile(x) for r in rips for x in r.get('nets', [])]
        self.ripped = {it.get('net') for r in rips for it in r.get('items', []) if it.get('net')} \
            | {n for n in self.nets if any(pt.search(n) for pt in pats)}
        stage_nets = set(self.nets)
        protect = [re.compile(x) for x in cfg.get('protect', [])]
        rfw = cfg.get('protect_width', 0.2)       # tracks this wide or wider (power feeds, RF) stay
        small = set()
        if relax in ('parts', 'all', 'any'):
            byref = {}
            for p in board['pads']:
                byref.setdefault(p['ref'], []).append(p)
            locked = {f['ref'] for f in board['footprints'] if f.get('locked')}
            # 'any': every part that isn't locked (diagnosis only: which big part is in the way)
            small = {r for r, ps in byref.items() if r not in locked and (relax == 'any' or movable(cfg, r, len(ps)))
                     and not any(p['net'] in stage_nets for p in ps)}
        self.relaxed = []           # (layer, shape) left out by relax
        # copper with a board id counts as the board's own and stays; except, when the caller names the ids of the
        # input board (diagnose on a routed board), the copper this run added, which has ids of its own by now
        inp = cfg.get('input_copper_ids')
        inp = None if inp is None else set(inp)
        own = (lambda s: False) if inp is None else (lambda s: bool(s.get('id')) and s['id'] not in inp)
        att = {id(sh) for L, sh in attached(board, relax[1])} if isinstance(relax, tuple) else set()

        def skip(s, L):
            if s['k'] == 'poly' and s.get('ref') in slotpads:
                return True
            if base_skip(s, L):
                return True
            if relax and s['net'] not in stage_nets:
                pid = s.get('ref', '') if s['k'] == 'poly' else s.get('id', '')
                if isinstance(relax, tuple):
                    return pid.startswith(relax[1] + '.') or id(s) in att
                # copper the run added is loose whatever its width (a board whose signal class is 0.25 mm wide
                # has only "wide" tracks); the board's own copper only when thin and not a power feed
                loose = s['k'] != 'poly' and s.get('ref') in ('trk', 'via', 'hole') and (relax in ('locked', 'all', 'any') or not s.get('locked')) \
                    and not any(r.search(s['net']) for r in protect) \
                    and self.R.netclass(s['net']) not in cfg.get('protect_classes', ['RF']) \
                    and (own(s) or not s.get('id')
                         and not (s['k'] == 'seg' and 2 * s['r'] >= rfw - 1e-6
                                  and not (power_net(s['net']) and math.dist(s['a'], s['b']) <= cfg.get('power_stub_max', 3.0)))
                         and not (s['k'] == 'seg' and power_net(s['net']) and math.dist(s['a'], s['b']) > cfg.get('power_stub_max', 3.0)))
                part = relax in ('parts', 'all', 'any') and pid.split('.')[0] in small
                if loose or part:
                    if s.get('ref') != 'hole':
                        self.relaxed.append((L, s))
                    return True
            return False
        self.layers = self.stage_layers()
        win = stage.get('window', cfg['window'])
        self.m = Model(board, self.R, cfg['layers'], cfg['window'], cfg.get('grid', 0.05), tuple(cfg.get('via', (0.35, 0.2))),
                       cfg.get('zone_obstacles', []), cfg.get('margin', 0.01), skip)
        self.m.via_in_pad_ok = cfg.get('via_in_pad_ok', True)
        self.forbid_pad_vias()
        for r in prev:
            commit(self.m, r)
        lc = stage.get('layer_cost')
        if lc is None and stage.get('layers') == 'inner_first':
            outer = (cfg['layers'][0], cfg['layers'][-1])
            lc = {L: (1.4 if L in outer else 1.0) for L in cfg['layers']}
        self.r = Router(self.m, win, cfg['layers'], lc, stage.get('turn', 0.35))
        ld = stage.get('layer_dirs', cfg.get('layer_dirs'))
        if ld:
            self.r.set_layer_dirs(ld, stage.get('layer_dir_cost', cfg.get('layer_dir_cost', 0.5)))
        if cfg.get('cache', True) and cfg.get('out'):
            self.r.load_cache(os.path.join(cfg['out'], 'cache'))     # routes that failed in earlier runs (exact keys)
        self.em = electrical(cfg, stage, self.R, self.r, board, self.nets)       # None without `electrical`
        vre = stage.get('vias', 'none')
        for n in self.nets:
            allowv = vre == 'all' or (isinstance(vre, list) and any(re.search(x, n) for x in vre))
            lay = self.allowed_layers(n)
            wl = impedance(cfg, stage, n)[0]
            if not wl and self.em is not None:
                from .emaware import layer_widths
                wl = layer_widths(self.em.s, self.em.cl, self.em.planes, n, lay)
            self.r.set_net(n, stage.get('width') or self.R.width(n), lay, allowv, wl)
        self.r.viacost = stage.get('viacost', 6.0)
        self.r.astar_w = stage.get('astar_weight', cfg.get('astar_weight', 1.5))
        for poly in stage.get('novia', []):
            self.r.novia |= self.r.poly_mask(poly)
        oc = stage.get('outside_cost')
        if oc:
            self.r.add_cost(~self.r.poly_mask(oc['poly']), oc['cost'], oc.get('layers'))
        for cr in stage.get('cost_regions', []):
            mk = self.r.poly_mask(cr['poly'])
            for ex in cr.get('except', []):
                mk &= ~self.r.poly_mask(ex)
            self.r.add_cost(mk, cr['cost'], cr.get('layers'))
        self.out_stubs = []; self.out_vias = {}; self.esc_commits = []
        self.via_keepout(stage.get('via_keepout', []))
        self.plan_escapes()
        self.plan_fanout()
        self.pair_terms = {}; self.pairs_done = []; self.pairs_failed = []; self.pairs_crossover = []
        if stage.get('pairs'):
            from .pairs import plan_pairs
            plan_pairs(self, log)
        # the slot keep-outs must hold for the widest track of the stage
        w = stage.get('width') or max([self.R.width(n) for n in self.nets] + [0.1])
        if self.groups:
            c = max(self.R.clearance(n) for n in self.nets)
            # a group on a part with a neck-down region: tracks between its balls are at most the region's
            # width and keep the region's clearance, so the slot keep-outs need no more than that
            nk = [r for r in (getattr(self.R, 'neck', None) or []) if r['ref'] in {g.ref for g in self.groups}]
            if nk and {g.ref for g in self.groups} <= {r['ref'] for r in nk}:
                w = min(w, max(r['w'] for r in nk)); c = min(c, max(r['c'] for r in nk))
            self.blocks = SlotBlocks(self.r, self.groups, w, c)
            self.r.block = self.blocks
        else:
            self.blocks = None
        self.build_terms()
        self.keep_way(stage.get('keep_way', []), stage.get('keep_way_cost', 30.0))
        self.keep_via_spots(stage.get('via_spot_cost', cfg.get('via_spot_cost', 30.0)))
        self.layout_rules()

    def layout_rules(self):
        """route.json layout_rules (layoutrules.py): keep-out regions per net class, the reference-plane area of
        single-ended fast nets, room for the RF via fences"""
        if not self.cfg.get('layout_rules'):
            return
        from .layoutrules import router_rules
        rr = router_rules(self.cfg, self.board, self.R.netclass, list(self.nets), list(self.r.layers),
                          width=lambda n: self.r.netw.get(n) or self.R.width(n))
        if rr:
            self.r.set_net_rules(rr)
            log('  layout rules: %d nets kept out of %d areas' % (len(rr), len({id(g) for v in rr.values() for _, g, _ in v})))

    def keep_way(self, nets, cost=30.0, r=2):
        """nets of later stages this stage walled in before (its feasibility check said so): route each alone
        now, against this stage's obstacles, and make that path (and r cells around it) expensive for this
        stage's nets, so they leave the way open"""
        if not nets:
            return []
        vias = {}
        for sh in self.m.shapes[self.layers[0]]:
            if sh['k'] == 'circ' and sh.get('ref') == 'via':
                vias.setdefault(sh['net'], []).append((sh['x'], sh['y']))
        R = self.r; kept = []
        for n in nets:
            if n in self.nets:
                continue
            T = [t for t in (self.pad_term(n, p, vias) for p in self.pads.get(n, [])) if t]
            if len(T) < 2:
                continue
            R.set_net(n, self.R.width(n), self.cfg['layers'], True)
            p = R.route_net(n, T, 0.0)
            if p is None:
                log('  keep way: %s has no way even alone' % n.split('/')[-1]); continue
            for L, j, i in p:
                R.B[L, max(0, j - r):j + r + 1, max(0, i - r):i + r + 1] += cost
            kept.append(n.split('/')[-1])
        R.Hc = R.H + R.B
        if kept:
            log('  keep way open for %s' % ', '.join(kept))
        return kept

    def pending_nets(self):
        """signal nets this stage doesn't route and no earlier stage finished: a later stage or the finish
        rounds still have to connect them"""
        done = set()
        for r in self.prev:
            fl = set(r.get('failed', []))
            done |= {n for n in r.get('segs', {}) if n not in fl}
        out = []
        for n, ps in self.pads.items():
            if n and n not in self.nets and n not in done and len(ps) >= 2 and not power_net(n) \
                    and not n.startswith('unconnected-'):
                out.append(n)
        return sorted(out)

    def keep_via_spots(self, cost=30.0, reach=1.5):
        """every SMD pad (any part type) of a net still to route gets one via spot: the free spot closest to
        the pad, and the stub to it. Both cost extra for the nets of this stage, so they route around it as
        around a reserved escape, and the net can still leave its pad.
          - nets a later stage or the finish rounds route: the spot costs every net of this stage;
          - nets of this stage: the spot costs the other nets of the stage, not the pad's own net
            (Router.own_cost).
        Pads of area arrays are left out (they have their escape plan).
        Pads with a via of their net close by are skipped. Stage/global key via_spot_cost (0: off)."""
        self.via_spots = []
        if not cost:
            return []
        from .detect import bgas
        m = self.m; R = self.r; G = m.G
        vias = {}
        for sh in m.shapes[self.layers[0]]:
            if sh['k'] == 'circ' and sh.get('ref') == 'via':
                vias.setdefault(sh['net'], []).append((sh['x'], sh['y']))
        ext = {}
        for L in self.layers:
            for sh in m.shapes.get(L, []):
                if sh['k'] == 'poly' and sh.get('ref') and '.' in sh['ref']:
                    ext.setdefault(sh['ref'], []).extend(sh['pts'])
        arrays_all = {b['ref'] for b in bgas(self.board, cfg=self.cfg)} | {g.ref for g in self.groups}
        arrays_planned = self.escape_planned(arrays_all) | {g.ref for g in self.groups}
        x0, y0, x1, y1 = self.st.get("window", self.cfg["window"])
        kept = []; own = {}; taken = []
        # exit lanes (stage/global key exit_lane, mm beyond the pad; 0: off): parts with 4 or more pads, the
        # strip outward from the part's centre in front of each open pad (on a test board a SPI net ran 4 mm along a
        # module's pad row and fenced in the pad next to it)
        lane_len = self.st.get('exit_lane', self.cfg.get('exit_lane', 1.0))
        byref = {}
        for q in self.board['pads']:
            byref.setdefault(q['ref'], []).append((q['x'], q['y']))
        byref = {r: [(sum(x for x, y in v) / len(v), sum(y for x, y in v) / len(v))] * len(v) for r, v in byref.items()}

        def sep(a, b):          # two planned vias: copper to copper (other nets), hole to hole always
            hh = m.via_drill + m.R.hole_to_hole
            return hh if a == b else max(hh, m.via_dia + max(m.R.clearance(a), m.R.clearance(b)))
        todo = [(n, False) for n in self.pending_nets()] + \
               [(n, True) for n in self.nets if not power_net(n) and len(self.pads.get(n, [])) >= 2]
        if self.st.get('rails_yield'):
            # a supply routed as a track keeps no via spots in the finish rounds: they sit next to the pins of the
            # part it feeds and wall in its signals (on a test board a 6-pad +1V2 around a QFN, which never
            # routed, cost 5 of the QFN's signals)
            from .nets import is_track_rail
            todo = [(n, mine) for n, mine in todo if not is_track_rail(n)]
        for n, mine in todo:
            for p in self.pads.get(n, []):
                # area-array balls the stage has an escape plan for (escapes / reserve / swap groups): spots next
                # to them would only crowd the channels between the balls (on a test board the bus stage between two BGAs
                # lost a net). Without a plan (the finish rounds) an open ball keeps its spot like any pad (on a test board:
                # a finish round took the dog-bone spot two open power balls shared). Later nets' balls: never
                # (their own stage plans their escapes)
                arrays = arrays_planned if mine else arrays_all
                if p['th'] or not (x0 <= p['x'] <= x1 and y0 <= p['y'] <= y1) or p['ref'] in arrays:
                    continue
                if any(math.hypot(v[0] - p['x'], v[1] - p['y']) < 1.1 for v in vias.get(n, [])):
                    continue
                pts = ext.get('%s.%s' % (p['ref'], p['n']), [])
                e = max((math.hypot(a - p['x'], b - p['y']) for a, b in pts), default=0.3)
                r0 = e + m.via_dia / 2 + 0.05
                best = None
                r = r0
                while r <= r0 + reach and best is None:
                    for k in range(16):
                        a = k * math.pi / 8
                        x = round((p['x'] + r * math.cos(a)) / G) * G; y = round((p['y'] + r * math.sin(a)) / G) * G
                        if all(math.hypot(x - a, y - b) >= sep(n, nn) for a, b, nn in taken) and m.via_ok(x, y, n):
                            best = (x, y); break
                    r += 0.1
                if best is None:
                    continue
                taken.append((best[0], best[1], n))
                lane = None
                if lane_len and len(byref.get(p['ref'], [])) >= 4:
                    cx, cy = byref[p['ref']][0]
                    dx, dy = p['x'] - cx, p['y'] - cy; d = math.hypot(dx, dy)
                    if d > 1e-6:
                        lane = (dx / d, dy / d, e + lane_len)
                C, V = self._spot_cost(n, p, best, cost, lane)
                if mine:
                    own.setdefault(n, []).append((C, V))
                kept.append((n, p['ref'] + '.' + p['n'], best))
        for n, lst in own.items():
            R.own_cost[n] = (np.concatenate([c for c, v in lst]), np.concatenate([v for c, v in lst]))
        R.Hc = R.H + R.B
        if kept:
            log('  via spots kept for %d pads of %d nets' % (len(kept), len({k[0] for k in kept})))
        self.via_spots = kept
        return kept

    def escape_planned(self, refs):
        """the parts of refs this stage plans escapes for: its escapes, its reserve rules, its swap groups"""
        out = set()
        rules = list(self.st.get('escapes', [])) + self.expand_reserve(self.st.get('reserve', []))
        for ref in refs:
            for rs in rules:
                if rs.get('ref') == ref or ('refs' in rs and isinstance(rs['refs'], str) and re.search(rs['refs'], ref)):
                    out.add(ref); break
        return out

    def _spot_cost(self, n, p, v, cost, lane=None):
        """add the cost of a via spot v (all layers) and its stub from pad p (the pad's layers) to B; returns
        the cells and costs added. lane: (dx, dy, length): the pad's exit lane (outward from its part), on its
        layers, at a third of the cost"""
        R = self.r; G = self.m.G
        cells = {}
        if lane is not None:
            ux, uy, ln = lane
            sj, si = R._disc_arr(R._stamp_r(n))
            for L in p['layers']:
                if L not in R.li:
                    continue
                for t in range(1, max(2, int(ln / G)) + 1):
                    j, i = self.m.cij(p['x'] + ux * t * G, p['y'] + uy * t * G); j -= R.cj0; i -= R.ci0
                    for a, b in zip((j + sj).tolist(), (i + si).tolist()):
                        cells[(R.li[L], a, b)] = cost / 3
        dj, di = R._disc_arr(R._vstamp_r(n))
        j, i = self.m.cij(*v); j -= R.cj0; i -= R.ci0
        for li in range(len(R.layers)):
            for a, b in zip((j + dj).tolist(), (i + di).tolist()):
                cells[(li, a, b)] = cost
        sj, si = R._disc_arr(R._stamp_r(n))
        steps = max(1, int(math.hypot(v[0] - p['x'], v[1] - p['y']) / G))
        for L in p['layers']:
            if L not in R.li:
                continue
            for t in range(steps + 1):
                x = p['x'] + (v[0] - p['x']) * t / steps; y = p['y'] + (v[1] - p['y']) * t / steps
                j, i = self.m.cij(x, y); j -= R.cj0; i -= R.ci0
                for a, b in zip((j + sj).tolist(), (i + si).tolist()):
                    cells.setdefault((R.li[L], a, b), cost / 2)
        C = np.array([k for k in cells if 0 <= k[1] < R.NY and 0 <= k[2] < R.NX], np.int64).reshape(-1, 3)
        V = np.array([cells[tuple(k)] for k in C.tolist()], np.float32)
        np.add.at(R.B, (C[:, 0], C[:, 1], C[:, 2]), V)
        return C, V

    def via_keepout(self, kos):
        """corridors kept free of new vias of other nets (the hotspot phase keeps a failing net's way through
        a field of plane vias open): [{'pts': [[x, y], ...], 'r': mm, 'nets': [nets allowed inside]}]"""
        if not kos:
            return
        K = []
        for k in kos:
            P = np.array(k['pts'], dtype=float).reshape(-1, 2)
            if len(P):
                K.append((P, k.get('r', 0.35), set(k.get('nets', []))))
        orig = self.m.via_ok

        def via_ok(x, y, net, *a, **kw):
            for P, r, own in K:
                if net not in own and (np.hypot(P[:, 0] - x, P[:, 1] - y) < r).any():
                    return False
            return orig(x, y, net, *a, **kw)
        self.m.via_ok = via_ok

    def allowed_layers(self, net):
        """Apply all layer limits to both normal routing and fanout retries."""
        layers = self.layers
        for rules in (self.cfg, self.st):
            for rx, allowed in rules.get('net_layers', {}).items():
                if re.search(rx, net):
                    layers = [layer for layer in layers if layer in allowed]
        if not layers:
            raise ValueError('stage %s: net_layers leaves no allowed layers for %s' % (self.st['name'], net))
        return layers

    def stage_layers(self):
        ly = self.st.get('layers', self.cfg['layers'])
        if ly == 'inner_first':
            L = self.cfg['layers']
            return L[1:-1] + [L[-1], L[0]]
        return ly

    # -- net selection ---------------------------------------------------------
    def select_nets(self):
        sel = self.st['nets']; b = self.board
        pads = {}
        for p in b['pads']:
            pads.setdefault(p['net'], []).append(p)
        self.pads = pads
        prev_nets = {n for r in self.prev for n in r['segs']}
        out = set()
        for rx in sel.get('match', []):
            out |= {n for n in pads if re.search(rx, n)}
        if 'touching' in sel:
            refs = sel['touching'] if isinstance(sel['touching'], list) else [sel['touching']]
            t = {p['net'] for p in b['pads'] if p['ref'] in refs and not power_net(p['net'])}
            if sel.get('follow_series', True):
                byref = {}
                for p in b['pads']:
                    byref.setdefault(p['ref'], []).append(p)
                for ref, ps in byref.items():
                    if re.match(sel.get('series_refs', r'^(R|FB|L)\d'), ref) and len(ps) == 2 and \
                            any(q['net'] in t for q in ps) and not any(power_net(q['net']) for q in ps):
                        t |= {q['net'] for q in ps}
            out |= t
        if 'between' in sel:
            from .detect import bus_nets
            out |= set(bus_nets(b, sel['between'][0], sel['between'][1], sel.get('series_refs', r'^(R|FB|L)\d')))
        if sel.get('flagged'):
            # the nets the checks of rip_existing flagged on the board as it is (ripup.resolve)
            from .ripup import settings as rx_settings
            S = rx_settings(self.cfg, self.st)
            out |= set(S['flagged_nets'] if S else []) & set(pads)
        if sel.get('unconnected'):
            out |= {u['net'] for u in b.get('unconnected', []) if u['net'] and not all(i['k'] == 'zone' for i in u['items'])}
        if sel.get('local'):
            # nets whose pads all lie within `local` mm of each other, none on an area-array part (those have
            # their escape plan in their own stage)
            ex = set(sel.get('local_exclude_refs', []))
            for n, ps in pads.items():
                if len(ps) < 2 or any(p['ref'] in ex for p in ps):
                    continue
                xs = [p['x'] for p in ps]; ys = [p['y'] for p in ps]
                if math.hypot(max(xs) - min(xs), max(ys) - min(ys)) <= sel['local']:
                    out.add(n)
        for rx in sel.get('exclude', []):
            out = {n for n in out if not re.search(rx, n)}
        if 'only' in sel:
            out &= set(sel['only'])
        out = {n for n in out if len(pads.get(n, [])) > 1 and not power_net(n) and n not in prev_nets}
        if self.st.get('rails_out'):
            # the finish rounds leave supplies routed as tracks to the plain pass after them: as one of the round's
            # nets (even one that gives way) a 6-pad +1V2 around a QFN, which never routed, cost 4 of the QFN's
            # signals on a test board
            from .nets import is_track_rail
            out = {n for n in out if not is_track_rail(n)}
        if sel.get('unrouted_only'):
            def routed(n):
                return any(s['k'] == 'seg' and s['net'] == n and math.dist(s['a'], s['b']) > 0.7
                           for L in b['layers'] for s in b['shapes'][L])
            # a net with copper that KiCad still reports unconnected (a half-routed net) stays in: else it waits
            # for the finish rounds, after this stage took the room around its part
            uc = {u['net'] for u in b.get('unconnected', []) if u['net'] and not all(i['k'] == 'zone' for i in u['items'])} \
                if self.st.get('half_routed', True) else set()
            out = {n for n in out if not routed(n) or n in uc}
        # nets whose copper unblock or a hotspot round ripped for this stage (unblock.rejoin, hotspot.plan): routed
        # here whatever the filters say. Those the stage would not route anyway are `pulled`: only their ripped
        # items go, the rest of their copper stays and is joined (build_terms)
        rj = {n for n in sel.get('rejoin', []) if len(pads.get(n, [])) > 1}
        self.pulled = rj - out
        out |= rj
        return sorted(out)

    # -- escapes -----------------------------------------------------------------
    def esc_rule(self, ref):
        for e in self.st.get('escapes', []):
            if re.search(e.get('refs', '^$'), ref):
                return e
        return None

    def plan_escapes(self):
        m = self.m; ESC = {}
        # 1. swap-group slots (neutral net: the occupant is not known yet)
        for g in self.groups:
            e = ESC.setdefault(g.ref, Escapes(m, g.c, self.groups_cfg[g.name].get('escape', {})))
            for s in sorted(g.slots, key=lambda s: -g.c.ring(s)):
                if g.c.ring(s) < g.min_ring or (s not in g.pool and s not in g.assign.values()):
                    g.esc[s] = None; continue
                g.esc[s] = e.plan(s, '__slot__')
                if g.esc[s] is None:
                    log('  no escape for slot', g.ref, s)
        # 2. other pads of the stage nets on parts with an escape rule
        slots = {(g.ref, s) for g in self.groups for s in g.slots}
        todo = {}
        for net in self.nets:
            for p in self.pads[net]:
                if (p['ref'], p['n']) in slots or p['th'] or self.has_via(net, p, 0.05):
                    continue
                rule = self.esc_rule(p['ref'])
                if not rule or (rule.get('sides') and p['side'] not in rule['sides']):
                    continue
                if any(re.search(x, net) for x in self.st.get('no_escape', [])):
                    continue
                comp = self.comps.setdefault(p['ref'], Component(self.board, p['ref']))
                ESC.setdefault(p['ref'], Escapes(m, comp, rule))
                todo.setdefault(p['ref'], []).append((p, net))
        for ref, items in todo.items():
            e = ESC[ref]
            if self.st.get('escape_match', True) and len(items) > 1:
                got = e.plan_match([(p['n'], net) for p, net in items])      # jointly: no pin starves
            else:
                got = {}
                for p, net in items:
                    v = e.plan(p['n'], net)
                    if v is not None:
                        got[p['n']] = v
            for p, net in items:
                v = got.get(p['n'])
                if v is None:
                    log('  no escape for', ref, p['n'], net.split('/')[-1]); continue
                self.commit_escape(net, p, v)
        # 3. reserved escapes for other signal pins of parts (so later stages still find a way out)
        busy = {(g.ref, s) for g in self.groups for s in set(g.pool) | set(g.assign.values())}
        refs_all = sorted({p['ref'] for p in self.board['pads']})
        for rs in self.expand_reserve(self.st.get('reserve', [])):
            refs = [rs['ref']] if 'ref' in rs else [r for r in refs_all if re.search(rs['refs'], r)]
            for ref in refs:
                self.reserve_part(ref, rs, ESC, busy)

    def later_groups(self):
        names = [st['name'] for st in self.cfg['stages']]
        k = names.index(self.st['name']) if self.st['name'] in names else len(names)
        return sorted({g for st in self.cfg['stages'][k + 1:] for g in st.get('groups', [])})

    def expand_reserve(self, rules):
        """'refs': 'auto' -> every area-array part (escape per its pitch) and every connector / test point"""
        out = []
        for rs in rules:
            if rs.get('refs') != 'auto':
                out.append(rs); continue
            from .detect import bgas, CONNECTOR
            for b in bgas(self.board, cfg=self.cfg):
                if b['needs_escape']:
                    out.append(dict({'ref': b['ref'], 'min_ring': 2, 'via_in_pad': b['escape']['via_in_pad'], 'dogbone': 'diag',
                                     'keepout_groups': [g for g in self.later_groups() if self.groups_cfg[g]['ref'] == b['ref']]}, **{k: v for k, v in rs.items() if k != 'refs'}))
            out.append(dict({'refs': self.cfg.get('connector_refs', CONNECTOR), 'via_in_pad': False, 'dogbone': 'radial', 'radii_from_pad': True},
                            **{k: v for k, v in rs.items() if k not in ('refs',)}))
        return out

    def reserve_part(self, ref, rs, ESC, busy):
        m = self.m
        comp = self.comps.setdefault(ref, Component(self.board, ref))
        e = ESC.setdefault(ref, Escapes(m, comp, rs))
        ko = set()          # pins a later stage may still swap: keep-out only, no copper
        for gname in rs.get('keepout_groups', []):
            gg = SwapGroup(self.groups_cfg[gname], self.board, comp, self.R)
            ko |= set(gg.pool) | set(gg.assign.values())
        for n, p in sorted(comp.pads.items(), key=lambda kv: -comp.ring(kv[0])):
            if (ref, n) in busy or p['net'] in self.nets or p['th'] or comp.ring(n) < rs.get('min_ring', 1):
                continue
            if 'refs' in rs:            # multi-part rules: only pads inside the stage window
                w = self.st.get('window', self.cfg['window'])
                if not (w[0] <= p['x'] <= w[2] and w[1] <= p['y'] <= w[3]):
                    continue
            if rs.get('nets') and not any(re.search(x, p['net']) for x in rs['nets']):
                continue
            if n in ko:
                v = e.plan(n, '__resv__')
                if v is not None:
                    m.add_route('__resv__%s.%s' % (ref, n), [], [v])
                continue
            if power_net(p['net']) or len(self.pads.get(p['net'], [])) < 2 or self.has_via(p['net'], p, comp.pitch * 0.75):
                continue
            if any(s['k'] == 'seg' and s['net'] == p['net'] and math.dist(s['a'], s['b']) > 0.7 for s in self.m.shapes[p['layers'][0]]):
                continue        # already routed
            v = e.plan(n, p['net'])
            if v is None:
                log('  no reserve escape for', ref, n, p['net'].split('/')[-1]); continue
            self.commit_escape(p['net'], p, v)

    def plan_fanout(self):
        """vias to the plane for pads the KiCad DRC found unconnected (power / ground nets).
        fanout: {nets: [regex], stub_width, radii_extra, inset}; the via has to land inside a zone of
        the pad's net on an inner layer."""
        fo = self.st.get('fanout')
        if not fo:
            return
        planes = self.plane_zones()
        inset = fo.get('inset', 0.3)

        def inside(net):
            return self.in_plane(net, inset)
        padby = {(p['ref'], p['n']): p for p in self.board['pads']}
        todo = []
        for u in self.board.get('unconnected', []):
            for it in u['items']:
                if it['k'] == 'pad' and (any(re.search(x, it['net']) for x in fo['nets']) or it['net'] in planes) and (it['ref'], it['n']) in padby \
                        and re.search(fo.get('refs', ''), it['ref']):
                    k = (it['ref'], it['n'])
                    if k not in todo:
                        todo.append(k)
        if fo.get('only_extra'):            # a local reroute: the other pads keep the vias the result gave them
            todo = []
        for ref, n in fo.get('extra_pads', []):      # pads whose via the hotspot phase ripped
            if (ref, n) in padby and (ref, n) not in todo:
                todo.append((ref, n))
        ESC = {}; n_ok = 0; fail = {}; batch = {}; single = []
        for ref, n in todo:
            p = padby[(ref, n)]; net = p['net']
            if p['th'] or net not in planes:
                if net not in planes:
                    log('  fanout: no plane for', net, ref, n)
                continue
            comp = self.comps.setdefault(ref, Component(self.board, ref))
            if ref not in ESC:
                # BGA balls escape the way the part's escape rule says (via in pad / diagonal dogbone), other pads radially
                pe = self.cfg.get('parts', {}).get(ref, {}).get('escape')
                if pe is None and comp.pitch and len(comp.pads) >= 16 and comp.pitch <= 1.27:
                    pe = {'via_in_pad': comp.pitch <= 0.65, 'dogbone': 'diag'}
                # other parts: radial spots around the pad; with `passive_via_in_pad` (filled vias in the fab
                # spec) the pad itself first
                opts = dict({'via_in_pad': bool(self.cfg.get('passive_via_in_pad', False)), 'dogbone': 'radial', 'radii_from_pad': True}, **fo)
                if pe is not None:
                    opts = dict(fo, via_in_pad=pe.get('via_in_pad', False), dogbone=pe.get('dogbone', 'diag'))
                ESC[ref] = Escapes(self.m, comp, opts)
                if pe is not None and fo.get('via_plan', True):
                    # via spots off the signals' way out (see escape_demand)
                    from .pins import escape_demand
                    ESC[ref].score = escape_demand(self.board, comp, comp.pitch / 2 + self.m.via_dia / 2)
            e = ESC[ref]
            w = fo.get('stub_width', max(0.15, self.R.width(net)))
            if getattr(e, 'score', None) is not None:
                # BGA: planned together below
                batch.setdefault(ref, []).append((n, net)); e.wof = getattr(e, 'wof', {}); e.wof[n] = w
                if fo.get('decap_share', True) and pad_cap(fo, net) is None:
                    # a pad of the same net on the other side right under the ball (a decap): a via in that
                    # pad serves both, instead of the two competing for spots
                    side = set(p['layers'])
                    e.extra = getattr(e, 'extra', {})
                    e.extra[n] = [(q['x'], q['y']) for q in self.board['pads'] if q['net'] == net and q['ref'] != ref
                                  and not q['th'] and not (set(q['layers']) & side)
                                  and math.hypot(q['x'] - p['x'], q['y'] - p['y']) < comp.pitch * 1.1]
                continue
            single.append((ref, n, p, net, w))
        # via placement phase per BGA: all its plane vias at once, off the signals' way out, lined up
        for ref, items in batch.items():
            e = ESC[ref]
            nres = self.reserve_signal_escapes(ref, e, {n for n, _ in items}, fo)
            got = e.plan_all(items, accept=inside)
            rs = set(getattr(self, '_resv', []))
            e.placed = [q for q in e.placed if q not in rs]       # the reservations were only for the plan
            if fo.get('reserve_keepout', True):
                # and a keep-out for the rest of this stage: the pads planned one by one (decaps), new plane
                # vias and the stubs of the plane routes must not take the spots either
                for x, y, net in rs:
                    self.reserve_spot(ref, net, x, y)
            if nres:
                log('  fanout: %s: kept an escape spot free for %d signal balls' % (ref, nres))
            for n, net in items:
                p = padby[(ref, n)]
                if n in got:
                    self.commit_escape(net, p, got[n], e.wof[n], keep=True); n_ok += 1
                else:
                    fail.setdefault(net, []).append(p)
        if fo.get('reserve_keepout', True) and fo.get('reserve_signal', True) and single:
            # BGAs with no plane via planned here (a local reroute of a few decap pads): their signal balls
            # still need their way out, against the copper as it is now
            from .detect import bgas
            for bg in bgas(self.board, cfg=self.cfg):
                ref = bg['ref']
                if ref in batch or not re.search(fo.get('refs', ''), ref):
                    continue
                comp = self.comps.setdefault(ref, Component(self.board, ref))
                pe = self.cfg.get('parts', {}).get(ref, {}).get('escape') or bg.get('escape') or {}
                e = Escapes(self.m, comp, dict(fo, via_in_pad=pe.get('via_in_pad', False), dogbone=pe.get('dogbone', 'diag')))
                if self.reserve_signal_escapes(ref, e, set(), fo):
                    for x, y, net in self._resv:
                        self.reserve_spot(ref, net, x, y)
                    log('  fanout: %s: kept an escape spot free for %d signal balls (no plane via of its own here)' % (ref, len(self._resv)))
        # other pads (decaps, passives) one by one; a pad a BGA via already landed in is done
        for ref, n, p, net, w in single:
            if self.has_via_in_pad(net, p):
                n_ok += 1; continue
            e = ESC[ref]; e.stub_w = w
            v = e.plan(n, net, accept=inside(net))
            if v is None:
                fail.setdefault(net, []).append(p); continue
            self.commit_escape(net, p, v, w, keep=True); n_ok += 1
        log('  fanout: %d of %d pads' % (n_ok, len(todo)))
        todo_set = set(todo); ok_set = {k for k in todo if not any((q['ref'], q['n']) == k for ps in fail.values() for q in ps)}
        # no room for a via next to the pad: route the pad to an existing via of its net that reaches the plane
        reach = fo.get('reach', 5.0)
        self.fan_terms = {}
        for net, ps in fail.items():
            acc = inside(net)
            vias = [(sh['x'], sh['y']) for sh in self.m.shapes[self.layers[0]] if sh['k'] == 'circ' and sh.get('ref') == 'via'
                    and sh['net'] == net and any(math.hypot(sh['x'] - p['x'], sh['y'] - p['y']) < reach for p in ps) and acc(sh['x'], sh['y'])]
            vias += [tuple(v) for v in self.out_vias.get(net, []) if any(math.hypot(v[0] - p['x'], v[1] - p['y']) < reach for p in ps)]
            # pads of the net KiCad doesn't report unconnected are on the plane already (or got a via in this
            # stage): a short track to one of them (a neighbouring ball, a connector finger, a decap pad) does
            # as well as a via of its own. {(x, y): layers}
            bad_keys = {(q['ref'], q['n']) for q in ps}
            anchors = {}
            if fo.get('join_pads', True):
                for q in self.pads.get(net, []):
                    k = (q['ref'], q['n'])
                    if k in bad_keys or (k in todo_set and k not in ok_set):
                        continue
                    if any(math.hypot(q['x'] - p['x'], q['y'] - p['y']) < reach for p in ps):
                        anchors[(q['x'], q['y'])] = [L for L in q['layers'] if L in self.layers]
            rw = fo.get('route_width', min(0.25, max(0.15, self.R.width(net))))
            self.r.set_net(net, rw, self.allowed_layers(net), fo.get('route_vias', True))
            cap = pad_cap(fo, net)
            if cap is not None:
                # A single negotiated tree may attach every failed pad to one
                # via even when the targets have enough capacity in total.
                self.capped_fanout(net, ps, acc, fo, cap, rw)
                continue
            maxlen = fo.get('max_fan_len', 1.5 * reach)
            G = self.m.G
            used = set(); usedp = set()

            def reach_via(p, vs, rr=reach):
                """route the pad alone to one of the vias (or plane-connected pads of the net) near it (within
                rr), no longer than max_fan_len"""
                t = [(L, p['x'], p['y']) for L in p['layers'] if L in self.layers]
                near = [v for v in vs if math.hypot(v[0] - p['x'], v[1] - p['y']) < rr]
                nearp = [a for a in anchors if math.hypot(a[0] - p['x'], a[1] - p['y']) < rr and a != (p['x'], p['y'])]
                if not t or not (near or nearp):
                    return None
                tgt = [(L, x, y) for (x, y) in near for L in self.layers] + [(L, x, y) for (x, y) in nearp for L in anchors[(x, y)]]
                c = self.r.route_net(net, [tgt, t], 0.0)
                if c is None or len(c) * G > max(maxlen, 1.5 * rr):
                    return None
                used.update(near); usedp.update(nearp)
                return t
            T = []; bad = []
            for p in ps:            # keep the pads that can reach a via near them alone
                t = reach_via(p, vias)
                if t:
                    T.append(t)
                else:
                    bad.append(p)
            if bad:
                # the plane isn't next to these pads (another rail's island is there, or the room is taken):
                # new vias where the plane is, each routed to
                vias += self.new_plane_vias(net, bad, acc, fo)
                still = []; left = []
                for p in bad:
                    t = reach_via(p, vias, max(reach, fo.get('new_via_reach', 8.0)))
                    if t:
                        T.append(t)
                    else:
                        left.append(p)
                # the last try: the narrowest width the rules allow (a short join squeezes where the class width
                # doesn't: on a test board a decap pad reached GND at 0.15 mm, not at 0.25). The net keeps that width in this stage
                nw = fo.get('narrow_width', max(0.15, self.cfg.get('fab', {}).get('min_track', 0.1)))
                if left and nw < rw - 1e-6:
                    self.r.set_net(net, nw, self.allowed_layers(net), fo.get('route_vias', True))
                    got = 0
                    for p in left:
                        t = reach_via(p, vias, max(reach, fo.get('new_via_reach', 8.0)))
                        if t:
                            T.append(t); got += 1
                        else:
                            still.append('%s.%s' % (p['ref'], p['n']))
                    if got:
                        log('  fanout: %s: %d pads join at %.2f mm (no way at %.2f)' % (net, got, nw, rw))
                    else:
                        self.r.set_net(net, rw, self.allowed_layers(net), fo.get('route_vias', True))
                else:
                    still = ['%s.%s' % (p['ref'], p['n']) for p in left]
                if still:
                    log('  fanout: no via for %s at %s (no room for one, no route to a via of its plane within %.1f mm)'
                        % (net, ', '.join(still), fo.get('new_via_reach', 8.0)))
            if not T:
                continue
            vias = [v for v in vias if v in used]
            self.fan_terms[net] = [[(L, x, y) for (x, y) in vias for L in self.layers]
                                   + [(L, x, y) for (x, y) in usedp for L in anchors[(x, y)]]] + T
            if net not in self.nets:
                self.nets.append(net)
            log('  fanout: %s: %d pads go to one of %d vias / %d pads of the net' % (net, len(T), len(vias), len(usedp)))

    def forbid_pad_vias(self):
        """no via in (or touching) an SMD pad the fab rules don't allow one in: the router's vias go anywhere a
        net's own copper is, its own pads included, so this is where fab.via_in_pad holds for them.
          area-array parts: per the part's escape rule (via_in_pad true, "power": power balls only), and only
            when fab.via_in_pad allows any;
          other parts: passive_via_in_pad true -> power and ground pads, "all" -> every pad, false -> none"""
        from .detect import bgas
        from .model import _polydist_grid
        m = self.m; cfg = self.cfg
        mode = cfg.get('passive_via_in_pad', False)
        bg = {}
        for b in bgas(self.board, cfg=cfg):
            e = (cfg.get('parts', {}).get(b['ref'], {}).get('escape') or {}).get('via_in_pad', b['escape'].get('via_in_pad'))
            bg[b['ref']] = e if m.via_in_pad_ok else False
        padby = {'%s.%s' % (p['ref'], p['n']): p for p in self.board['pads']}
        r = m.via_dia / 2 - 1e-3
        outer = [self.board['layers'][0], self.board['layers'][-1]]
        n = 0
        for L in outer:
            for sh in self.board['shapes'].get(L, []):
                p = padby.get(sh.get('ref') or '')
                if sh['k'] != 'poly' or p is None or p['th']:
                    continue
                pw = power_net(p['net'])
                if p['ref'] in bg:
                    ok = bg[p['ref']] is True or (bg[p['ref']] == 'power' and pw) or bg[p['ref']] == 'inner_rings'
                else:
                    ok = m.via_in_pad_ok and (mode == 'all' or (bool(mode) and pw))
                if ok:
                    continue
                P = np.asarray(sh['pts'], np.float64).reshape(-1, 2)
                jj = np.nonzero((m.ys >= P[:, 1].min() - r) & (m.ys <= P[:, 1].max() + r))[0]
                ii = np.nonzero((m.xs >= P[:, 0].min() - r) & (m.xs <= P[:, 0].max() + r))[0]
                if not len(jj) or not len(ii):
                    continue
                d = _polydist_grid(np.ascontiguousarray(m.xs[ii]), np.ascontiguousarray(m.ys[jj]), P)
                m.novia[jj[0]:jj[-1] + 1, ii[0]:ii[-1] + 1] |= d < r
                n += 1
        return n

    def reserve_spot(self, ref, net, x, y):
        """keep a via spot free for net (a ball's escape): copper of the net as far as clearances go (Model.id),
        with no drill, so the net itself may put its via right there; the circle is big enough that another
        net's via keeps hole-to-hole from a via there"""
        m = self.m
        r = max(m.via_dia / 2, m.via_drill + m.R.hole_to_hole - m.via_dia / 2 - m.R.min_clearance)
        for L in self.board['layers']:
            m.add_shape(L, {'k': 'circ', 'x': x, 'y': y, 'r': r, 'net': '__resv__%s|%s' % (ref, net), 'ref': 'resv'})

    def reserve_signal_escapes(self, ref, e, powered, fo):
        """before the plane vias of a BGA are planned: one escape spot for every inner signal ball (ring >=
        `reserve_ring`, default 2) that has no via yet, so the power vias can't take the only ways out. The
        spots are reservations in the plan only; the stages that route the signals plan their own escapes."""
        if not fo.get('reserve_signal', True):
            return 0
        comp = self.comps[ref]; k = 0
        self._resv = []
        s0 = getattr(e, 'score', None); e.score = None
        try:
            for n, p in sorted(comp.pads.items(), key=lambda kv: -comp.ring(kv[0])):
                net = p.get('net')
                if not net or n in powered or power_net(net) or p['th'] or comp.ring(n) < fo.get('reserve_ring', 2):
                    continue
                if len(self.pads.get(net, [])) < 2 or self.has_via(net, p, comp.pitch * 0.75):
                    continue
                v = e.plan(n, net)          # checked as the ball's own net (its pad is not an obstacle)
                if v is not None:
                    self._resv.append((v[0], v[1], net)); k += 1
        finally:
            e.score = s0
        return k

    def capped_fanout(self, net, pads, acc, fo, cap, width):
        """Assign each remaining pad to a new plane via with spare capacity.
        Commit its individual path so a later tree search can't change that assignment."""
        r = self.r
        count = {}
        cap = min(cap, fo.get('max_pads_per_new_via', cap))
        reach = fo.get('new_via_reach', 8.0)
        for p in pads:
            terms = [(L, p['x'], p['y']) for L in p['layers'] if L in r.netlay[net]]
            if not terms:
                continue
            r.clear_cache()
            available = [v for v, used in count.items() if used < cap and
                         math.hypot(v[0] - p['x'], v[1] - p['y']) <= reach]
            targets = [(L, x, y) for x, y in available for L in self.layers]
            path = r.route_net(net, [targets, terms], 0.0) if targets else None
            if not path:
                # Search all legal new sites once, keeping the actual chosen
                # path along with its via instead of guessing by proximity.
                via, path = self.plane_site(net, p, terms, acc, reach, capped=True)
                if via is None:
                    log('  fanout: no spare plane via for %s.%s' % (p['ref'], p['n']))
                    continue
                self.m.add_route(net, [], [via])
                self.out_vias.setdefault(net, []).append(list(via))
            else:
                x, y = self.m.cxy(path[0][1] + r.cj0, path[0][2] + r.ci0)
                via = min(available, key=lambda v: math.hypot(x - v[0], y - v[1]))
            count[via] = count.get(via, 0) + 1
            segs = [(L, a, b, width) for L, a, b in r.path_segments(path)]
            extra = [self.m.cxy(j + r.cj0, i + r.ci0) for j, i in r.via_cells(path)]
            self.m.add_route(net, segs, extra)
            self.out_vias.setdefault(net, []).extend(map(list, extra))
            self.out_stubs.extend(dict(net=net, layer=L, a=b, b=a, w=w) for L, a, b, w in segs)
        r.clear_cache()

    def plane_site(self, net, p, t, acc, R, capped=False):
        G = self.m.G
        # every legal spot within R (cheap checks), then one search from all of them to the pad: the
        # first spot the search connects is the cheapest one the pad can reach
        spots = []; r = 0.8; seen = set()
        if capped:
            # A small power island can fit several vias between balls but no
            # point on the usual 0.8 mm search ring. Try the local grid first.
            j, i = self.m.cij(p['x'], p['y'])
            radius = int(min(R, r) / G)
            for dj in range(-radius, radius + 1):
                for di in range(-radius, radius + 1):
                    x, y = self.m.cxy(j + dj, i + di)
                    if 0.4 <= math.hypot(x - p['x'], y - p['y']) <= min(R, r) and acc(x, y) and self.m.via_ok(x, y, net):
                        spots.append((x, y))
        while r <= R:
            n = max(8, int(2 * math.pi * r / 0.4))
            for k in range(n):
                a = 2 * math.pi * k / n
                x = round((p['x'] + r * math.cos(a)) / G) * G; y = round((p['y'] + r * math.sin(a)) / G) * G
                if (round(x / G), round(y / G)) in seen:
                    continue
                seen.add((round(x / G), round(y / G)))
                if acc(x, y) and self.m.via_ok(x, y, net):
                    spots.append((x, y))
            r += 0.6
        found = c = None
        if spots:
            c = self.r.route_net(net, [[(L, x, y) for (x, y) in spots for L in self.layers], t], 0.0)
            if c is not None:
                x0, y0 = self.m.cxy(c[0][1] + self.r.cj0, c[0][2] + self.r.ci0)
                found = min(spots, key=lambda v: math.hypot(v[0] - x0, v[1] - y0))
        return found, c

    def new_plane_vias(self, net, ps, acc, fo):
        """new vias inside the net's plane for pads that cannot reach one: for each pad, the nearest free spot
        (rings of growing radius) the pad can route to alone. A via made for one pad serves the pads near it."""
        R = fo.get('new_via_reach', 8.0)
        made = []; use = {}
        cl = fo.get('cluster', 1.5)
        cap = fo.get('max_pads_per_new_via', 4 if re.search('GND|VSS', net) else 3)
        for p in ps:
            t = [(L, p['x'], p['y']) for L in p['layers'] if L in self.layers]
            if not t:
                continue
            # a via made for a pad close by (one via per cluster of pads, with a cap on pads per via)
            near = [v for v in made if math.hypot(v[0] - p['x'], v[1] - p['y']) < cl + 2 * self.m.via_dia and use[v] < cap]
            if near and self.r.route_net(net, [[(L, x, y) for (x, y) in near for L in self.layers], t], 0.0) is not None:
                v = min(near, key=lambda v: math.hypot(v[0] - p['x'], v[1] - p['y'])); use[v] += 1
                continue
            found, _ = self.plane_site(net, p, t, acc, R)
            if found:
                use[found] = 1
                self.m.add_route(net, [], [found])
                self.out_vias.setdefault(net, []).append(list(found))
                self.esc_commits.append((net, found, set(), None))     # dropped if the net's route doesn't reach it
                made.append(found)
        if made:
            log('  fanout: %s: %d new vias in its plane' % (net, len(made)))
        return made

    def plane_zones(self):
        """{net: [(layer, priority, pts)]} of the zones on inner layers (the planes)"""
        if getattr(self, '_planes', None) is None:
            outer = {self.board['layers'][0], self.board['layers'][-1]}
            self._planes = {}; self._zl = []
            for z in self.board['zones']:
                for L in z['layers']:
                    if L not in outer and z['net']:
                        for pts in z['pts']:
                            self._zl.append((L, z['net'], z.get('priority', 0), pts))
                            self._planes.setdefault(z['net'], []).append((L, z.get('priority', 0), pts))
        return self._planes

    def in_plane(self, net, inset=0.3):
        """f(x, y): a via there lands inside a plane zone of the net, at least inset from its edge, where no
        zone of another net with a higher priority takes the spot"""
        from .pins import polydist
        planes = self.plane_zones(); zl = self._zl

        def f(x, y):
            for L, pr, pts in planes.get(net, []):
                if polydist(x, y, pts) == 0.0 and _edge(x, y, pts) >= inset:
                    if any(L2 == L and n2 != net and pr2 > pr and polydist(x, y, p2) < inset for L2, n2, pr2, p2 in zl):
                        continue
                    return True
            return False
        return f

    def has_via_in_pad(self, net, p):
        from .pins import polydist
        for L in p['layers']:
            for v in self.out_vias.get(net, []):
                if math.hypot(v[0] - p['x'], v[1] - p['y']) < 2.0:
                    for s in self.m.shapes.get(L, []):
                        if s['k'] == 'poly' and s.get('ref') == '%s.%s' % (p['ref'], p['n']) and polydist(v[0], v[1], s['pts']) == 0.0:
                            return True
        return False

    def has_via(self, net, p, r):
        return any(s['k'] == 'circ' and s.get('ref') == 'via' and s['net'] == net and math.hypot(s['x'] - p['x'], s['y'] - p['y']) < r
                   for s in self.m.shapes[self.layers[0]])

    def commit_escape(self, net, p, v, w=0.12, keep=False):
        """keep: the via is needed whatever the route does (a power via to its plane). Else it is dropped from
        the result when the net's route doesn't use it."""
        segs = []; stub = None
        if (v[0], v[1]) != (p['x'], p['y']):
            L = p['layers'][0]
            segs = [(L, (p['x'], p['y']), v, w)]
            stub = {'net': net, 'layer': L, 'a': [p['x'], p['y']], 'b': list(v), 'w': w}
            self.out_stubs.append(stub)
        if not keep:
            self.esc_commits.append((net, tuple(v), set(p['layers']), stub))
        have = any(abs(q[0] - v[0]) < 1e-6 and abs(q[1] - v[1]) < 1e-6 for q in self.out_vias.get(net, []))
        self.m.add_route(net, segs, [] if have else [v])         # a shared via goes in once
        if not have:
            self.out_vias.setdefault(net, []).append(list(v))

    # -- terminals -----------------------------------------------------------------
    def build_terms(self):
        slots = {(g.ref, s) for g in self.groups for s in g.slots}
        vias = {}
        for s in self.m.shapes[self.layers[0]]:
            if s['k'] == 'circ' and s.get('ref') == 'via':
                vias.setdefault(s['net'], []).append((s['x'], s['y']))
        self.fixed_terms = {}
        drc = {}
        if (self.st['nets'].get('unconnected') or self.st['nets'].get('unrouted_only')) and self.st.get('drc_terms', True):
            for u in self.board.get('unconnected', []):
                drc.setdefault(u['net'], []).extend(u['items'])
        padby = {(p['ref'], p['n']): p for p in self.board['pads']}
        rejoin = getattr(self, 'pulled', set()) | (set(self.st['nets'].get('rejoin', [])) if not self.st.get('rip_stage_nets', True) else set())
        for net in self.nets:
            if net in getattr(self, 'fan_terms', {}):
                self.fixed_terms[net] = self.fan_terms[net]
                continue
            if net in self.pair_terms:
                self.fixed_terms[net] = self.pair_terms[net]
                continue
            if net in rejoin and (net in getattr(self, 'ripped', {net}) or net not in drc) \
                    and self.st.get('piece_terms', True) and not any(net in g.assign for g in self.groups):
                # copper of this net was ripped for this stage: the DRC list is the board's before the rip, so
                # the terminals come from what is left in the model (one per piece that holds a pad)
                T = self.model_terms(net, padby, vias)
                if T is not None:
                    self.fixed_terms[net] = T
                    continue
            T = []
            if net in drc:
                seen = set(); got = {}; mainT = None
                # zone fill points (islands_kicad): 'p' is a cut-off fill region itself (a terminal of its own),
                # 'm' the fill of the net's main body near it, joined to the main item's terminal
                fills = {'p': [], 'm': []}
                for it in drc[net]:
                    if it['k'] == 'fill' and it.get('layer') in self.layers:
                        fills[it.get('grp', 'm')].append((it['layer'], it['x'], it['y']))
                # a swap-group net: its slot (wherever the group puts it) is added by terms(); its original
                # ball, and copper on it, are not a terminal (once the net moves, that ball is another net's)
                grp = any(net in g.assign for g in self.groups)
                for it in drc[net]:
                    k = (it['k'], round(it['x'], 3), round(it['y'], 3))
                    if k in seen or it['k'] in ('zone', 'other', 'fill'):
                        continue
                    seen.add(k)
                    if grp and it['k'] == 'pad' and (it.get('ref'), it.get('n')) in slots:
                        continue
                    if grp and self.on_slot(net, it, slots):
                        continue
                    # a piece of copper already on the board: any point of it may be joined, not just the one
                    # point KiCad reports (that point is often the one place that can't be reached)
                    pc = self.piece_of(net, it) if self.st.get('piece_terms', True) else None
                    if pc is not None:
                        if pc not in got:
                            got[pc] = len(T)
                            T.append(self.piece_points(net, pc))
                        if it.get('main'):
                            mainT = got[pc]
                        continue
                    if it['k'] == 'pad' and (it['ref'], it['n']) in padby:
                        T.append(self.pad_term(net, padby[(it['ref'], it['n'])], vias))
                    elif it['k'] == 'via':
                        T.append([(L, it['x'], it['y']) for L in self.layers])
                    elif it['k'] == 'track' and it['layer'] in self.layers:
                        T.append([(it['layer'], it['x'], it['y'])])
                    else:
                        continue
                    if it.get('main'):
                        mainT = len(T) - 1
                if fills['p']:
                    T.append(list(dict.fromkeys(fills['p'])))
                if fills['m']:
                    if mainT is not None:
                        T[mainT] = list(dict.fromkeys(list(T[mainT]) + fills['m']))
                    else:
                        T.append(list(dict.fromkeys(fills['m'])))
                if len([t for t in T if t]) >= 2:
                    self.fixed_terms[net] = [t for t in T if t]
                    continue
                T = []
            for p in self.pads[net]:
                if (p['ref'], p['n']) in slots:
                    continue
                vv = [v for v in vias.get(net, []) if math.hypot(v[0] - p['x'], v[1] - p['y']) < 1.1 and self._pad_joins(net, p, v)]
                if p['th']:
                    T.append([(L, p['x'], p['y']) for L in self.layers])
                elif vv:
                    v = min(vv, key=lambda v: math.hypot(v[0] - p['x'], v[1] - p['y']))
                    T.append([(L, v[0], v[1]) for L in self.layers] + [(L, p['x'], p['y']) for L in p['layers'] if L in self.layers])
                else:
                    T.append([(L, p['x'], p['y']) for L in p['layers'] if L in self.layers])
            self.fixed_terms[net] = [t for t in T if t]

    def model_terms(self, net, padby, vias):
        """terminals of a net from its copper in the model: a piece with tracks or vias and a pad gives its
        piece_points, a lone pad its pad terminal. Pieces without a pad are left out (dangling copper the
        cleanup removes). None when the model holds none of the net's pads (nothing to go by)."""
        pieces, _ = self._pieces(net)
        # a pad on several layers (through hole) is one poly per layer: pieces that share a pad are one
        par = list(range(len(pieces)))

        def f(i):
            while par[i] != i:
                par[i] = par[par[i]]; i = par[i]
            return i
        first = {}
        for k, g in enumerate(pieces):
            for L, sh in g:
                if sh['k'] == 'poly':
                    j = first.setdefault(sh['ref'], k)
                    par[f(k)] = f(j)
        merged = {}
        for k in range(len(pieces)):
            merged.setdefault(f(k), []).append(k)
        T = []
        for ks in merged.values():
            g = [x for k in ks for x in pieces[k]]
            pads = sorted({sh['ref'] for L, sh in g if sh['k'] == 'poly'})
            if not pads:
                continue
            if any(sh['k'] in ('seg', 'circ') for L, sh in g):
                T.append(list(dict.fromkeys(q for k in ks for q in self.piece_points(net, k))))
            else:
                p = padby.get(tuple(pads[0].split('.', 1))) if '.' in pads[0] else None
                if p is not None:
                    T.append(self.pad_term(net, p, vias))
        T = [t for t in T if t]
        return T or None

    def _pieces(self, net):
        """the net's copper in the model (tracks, vias, pads) grouped into connected pieces:
        (pieces: list of [shapes], index: id(shape) -> piece number)"""
        cache = self.__dict__.setdefault('_pc', {})
        if net in cache:
            return cache[net]
        from .pins import polydist
        segs = []; vias = []; pads = []; seenv = set()
        for L in self.m.shapes:
            for sh in self.m.shapes[L]:
                if sh.get('net') != net:
                    continue
                if sh['k'] == 'seg':
                    segs.append((L, sh))
                elif sh['k'] == 'circ' and sh.get('ref') in ('via', 'hole'):
                    k = (round(sh['x'], 4), round(sh['y'], 4))
                    if k not in seenv:
                        seenv.add(k); vias.append((L, sh))
                elif sh['k'] == 'poly' and sh.get('ref'):
                    pads.append((L, sh))
        items = segs + vias + pads
        par = list(range(len(items)))

        def f(i):
            while par[i] != i:
                par[i] = par[par[i]]; i = par[i]
            return i

        def u(a, b):
            par[f(a)] = f(b)
        ns = len(segs); nv = len(vias)
        ends = [(k, L, e) for k, (L, sh) in enumerate(segs) for e in (sh['a'], sh['b'])]
        for a in range(len(ends)):
            ka, La, ea = ends[a]
            for b in range(a + 1, len(ends)):
                kb, Lb, eb = ends[b]
                if ka != kb and La == Lb and abs(ea[0] - eb[0]) < 1e-3 and abs(ea[1] - eb[1]) < 1e-3:
                    u(ka, kb)
        for v, (Lv, sh) in enumerate(vias):
            for k, L, e in ends:
                if math.hypot(e[0] - sh['x'], e[1] - sh['y']) <= sh['r'] + 1e-3:
                    u(ns + v, k)
        for q, (Lp, sh) in enumerate(pads):
            pts = sh['pts']; xs = [p[0] for p in pts]; ys = [p[1] for p in pts]
            # copper that overlaps the pad joins it (KiCad's rule), not only copper whose centre line is on it:
            # a via at a pad's edge, a track ending at its rim
            bb = (min(xs) - 0.3, min(ys) - 0.3, max(xs) + 0.3, max(ys) + 0.3)
            for k, L, e in ends:
                if L == Lp and bb[0] <= e[0] <= bb[2] and bb[1] <= e[1] <= bb[3] \
                        and polydist(e[0], e[1], pts) < max(segs[k][1].get('r', 0.0), 1e-3):
                    u(ns + nv + q, k)
            for v, (Lv, vs) in enumerate(vias):
                if bb[0] <= vs['x'] <= bb[2] and bb[1] <= vs['y'] <= bb[3] and polydist(vs['x'], vs['y'], pts) < max(vs.get('r', 0.0), 1e-3):
                    u(ns + nv + q, ns + v)
        groups = {}
        for i in range(len(items)):
            groups.setdefault(f(i), []).append(items[i])
        pieces = list(groups.values())
        index = {id(sh): k for k, g in enumerate(pieces) for L, sh in g}
        cache[net] = (pieces, index)
        return cache[net]

    def on_slot(self, net, it, slots):
        """the KiCad item is copper joined to one of the net's swap-group slot pads (slot pads are not in the
        model, so: a track end or via of the piece on the pad)"""
        if not self.st.get('piece_terms', True):
            return False
        pc = self.piece_of(net, it)
        if pc is None:
            return False
        sp = [(p['x'], p['y'], p) for p in self.board['pads'] if (p['ref'], p['n']) in slots]
        if not sp:
            return False
        from .pins import polydist
        pieces, _ = self._pieces(net)
        for L, sh in pieces[pc]:
            pts = [sh['a'], sh['b']] if sh['k'] == 'seg' else [(sh['x'], sh['y'])] if sh['k'] == 'circ' else []
            for x, y in pts:
                for px, py, p in sp:
                    if abs(px - x) < 1.0 and abs(py - y) < 1.0 and math.hypot(px - x, py - y) <= p.get('r', 0.25) + 0.02:
                        return True
        return False

    def piece_of(self, net, it):
        """the piece a KiCad unconnected item belongs to (None: a lone pad, or not found)"""
        pieces, index = self._pieces(net)
        x, y = it['x'], it['y']; best = None
        # the layers the item is on: a track's own layer, a pad's copper layers (a track of another layer that
        # crosses the pad is not on it), a via all of them
        if it['k'] == 'pad':
            pl = next((p['layers'] for p in (getattr(self, 'board', None) or {}).get('pads', []) if (p['ref'], p['n']) == (it.get('ref'), it.get('n'))), None)
            on = set(pl) if pl else ({it['layer']} if it.get('layer') else None)
        elif it['k'] == 'track':
            on = {it.get('layer')}
        else:
            on = None
        for k, g in enumerate(pieces):
            if not any(sh['k'] in ('seg', 'circ') for L, sh in g):
                continue            # a pad on its own: the usual pad terminal
            for L, sh in g:
                if sh['k'] == 'seg' and (on is None or L in on):
                    from .model import segdist
                    d = float(segdist(np.array(x), np.array(y), sh['a'][0], sh['a'][1], sh['b'][0], sh['b'][1]))
                elif sh['k'] == 'circ':
                    d = math.hypot(sh['x'] - x, sh['y'] - y)
                elif sh['k'] == 'poly' and it['k'] == 'pad' and sh.get('ref') == '%s.%s' % (it.get('ref'), it.get('n')):
                    d = 0.0
                else:
                    continue
                if d < 0.05 and (best is None or d < best[0]):
                    best = (d, k)
        return None if best is None else best[1]

    def piece_points(self, net, k, step=0.3, cap=240):
        """entry points of a piece: along its tracks (every `step` mm, on their layer), its vias on every layer,
        its pads' centres on their layers"""
        pieces, index = self._pieces(net)
        out = []
        for L, sh in pieces[k]:
            if sh['k'] == 'seg':
                if L not in self.layers:
                    continue
                n = max(1, int(math.dist(sh['a'], sh['b']) / step))
                out += [(L, sh['a'][0] + (sh['b'][0] - sh['a'][0]) * t / n, sh['a'][1] + (sh['b'][1] - sh['a'][1]) * t / n) for t in range(n + 1)]
            elif sh['k'] == 'circ':
                out += [(LL, sh['x'], sh['y']) for LL in self.layers]
            elif sh['k'] == 'poly':
                xs = [p[0] for p in sh['pts']]; ys = [p[1] for p in sh['pts']]
                if L in self.layers:
                    out.append((L, (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2))
        out = list(dict.fromkeys((L, round(x, 4), round(y, 4)) for L, x, y in out))
        if len(out) > cap:
            out = out[::int(math.ceil(len(out) / cap))]
        return out

    def _pad_joins(self, net, p, v):
        """the via v and the pad p are in one piece of the net's copper in the model (a via of the net close to a
        pad is not its escape via when nothing joins them: KiCad reports them apart, and a terminal holding both
        would 'join' the two pieces with a route of one cell)"""
        try:
            pieces, _ = self._pieces(net)
        except Exception:
            return True
        ref = '%s.%s' % (p['ref'], p['n'])
        for g in pieces:
            if any(sh['k'] == 'poly' and sh.get('ref') == ref for L, sh in g):
                return any(sh['k'] == 'circ' and abs(sh['x'] - v[0]) < 1e-4 and abs(sh['y'] - v[1]) < 1e-4 for L, sh in g)
        return True                 # the pad is not in the model (a slot, a filtered layer): as before

    def pad_term(self, net, p, vias):
        vv = [v for v in vias.get(net, []) if math.hypot(v[0] - p['x'], v[1] - p['y']) < 1.1 and self._pad_joins(net, p, v)]
        if p['th']:
            return [(L, p['x'], p['y']) for L in self.layers]
        if vv:
            v = min(vv, key=lambda v: math.hypot(v[0] - p['x'], v[1] - p['y']))
            return [(L, v[0], v[1]) for L in self.layers] + [(L, p['x'], p['y']) for L in p['layers'] if L in self.layers]
        return [(L, p['x'], p['y']) for L in p['layers'] if L in self.layers]

    def slot_term(self, g, s):
        e = g.esc.get(s); p = g.c.pads[s]
        if e:
            return [(L, e[0], e[1]) for L in self.layers]
        return [(L, p['x'], p['y']) for L in p['layers'] if L in self.layers]

    def terms(self, net):
        T = list(self.fixed_terms[net])
        for g in self.groups:
            if net in g.assign:
                T = [self.slot_term(g, g.assign[net])] + T
        return T

    def targets(self):
        out = {}
        for net in self.nets:
            pts = [(x, y) for t in self.fixed_terms[net] for (L, x, y) in t[:1]]
            out[net] = (sum(a for a, b in pts) / len(pts), sum(b for a, b in pts) / len(pts)) if pts else (0, 0)
        return out


# ---------------------------------------------------------------------------- scenario run
def run_scenario(cfg, stage, prev, init, seed, logp=None):
    t0 = time.time()
    ctx = Ctx(cfg, stage, prev)
    rnd = random.Random(seed)
    tg = ctx.targets()
    for g in ctx.groups:
        g.init(init, tg, rnd)
    if ctx.blocks:
        ctx.blocks.sync()
    tag = '%s/%s/%d' % (stage['name'], init, seed)
    out = open(logp, 'w') if logp else None

    def lg(s):
        if out:
            out.write(s + '\n'); out.flush()
    lg('%s: %d nets, setup %.0fs' % (tag, len(ctx.nets), time.time() - t0))
    sp = stage.get('swap_p', 0.5); rp = stage.get('reloc_p', 0.25)

    def on_iter(r, pairs, failed, it):
        if not ctx.groups:
            return
        done = set()
        gof = {n: g for g in ctx.groups for n in g.movable}
        for (a, b), k in sorted(pairs.items(), key=lambda x: (-x[1], x[0])):
            if a in done or b in done or a not in gof or gof.get(b) is not gof[a]:
                continue
            g = gof[a]
            if g.can_swap(a, b) and rnd.random() < sp * r.anneal_factor(it):
                g.assign[a], g.assign[b] = g.assign[b], g.assign[a]; done |= {a, b}
                r.rip(a); r.rip(b)
        heat = {}
        for (a, b), k in pairs.items():
            heat[a] = heat.get(a, 0) + k; heat[b] = heat.get(b, 0) + k
        hot = failed + sorted(heat, key=lambda x: (-heat[x], x))[:6]
        for n in hot:
            if n in done or n not in gof:
                continue
            g = gof[n]; fs = g.free_slots(n)
            if fs and rnd.random() < rp * r.anneal_factor(it):
                tx, ty = tg[n]
                fs.sort(key=lambda s: math.hypot(*np.subtract(g.esc.get(s) or (g.c.pads[s]['x'], g.c.pads[s]['y']), (tx, ty))))
                g.assign[n] = rnd.choice(fs[:4]); done.add(n); r.rip(n)
        if ctx.blocks:
            ctx.blocks.sync()           # the router's mask caches are bounded by memory and keyed per search box

    def state():
        return {g.name: dict(g.assign) for g in ctx.groups}

    esc = stage.get('escalate', {})
    all_layers = list(cfg['layers'])

    def on_stall(r, pairs, failed):
        """nets still fighting get more room: vias (unless the stage forbids escalating them) and every signal layer"""
        involved = set(failed)
        for (a, b), k in sorted(pairs.items(), key=lambda x: (-x[1], x[0]))[:12]:
            involved |= {a, b}
        changed = False
        for n in involved:
            if esc.get('vias', True) and not r.netvia.get(n) and not any(re.search(x, n) for x in esc.get('keep_novia', [])):
                r.netvia[n] = True; changed = True
            if esc.get('layers', True) and r.netlay.get(n) != set(all_layers) and not any(
                    re.search(x, n) for x in list(stage.get('net_layers', {})) + list(cfg.get('net_layers', {}))):
                r.netlay[n] = set(all_layers); changed = True
        if changed:
            r.clear_cache()
            lg('  widened %d nets: %s' % (len(involved), sorted(x.split('/')[-1] for x in involved)[:12]))

    # solved_stop: once another scenario has solved the stage, this one gets `solved_grace` more passes. Off by
    # default: which pass that is depends on how fast each process runs, so the winner would depend on the machine
    solved = os.path.join(os.path.dirname(logp), stage['name'] + '.solved') if logp and stage.get('solved_stop', False) else None
    seen = []

    def stop():
        if solved is None or not os.path.exists(solved):
            return False
        seen.append(1)
        return len(seen) > stage.get('solved_grace', 15)

    hist = os.path.join(cfg['out'], 'cache', 'hist_%s.npz' % tag.replace('/', '_')) if cfg.get('cache', True) and cfg.get('out') else None
    # warm start from the last run's congestion history: off by default (it made a test stage 2.5x slower)
    if hist and cfg.get('warm_history', False) and os.path.exists(hist) and ctx.r.load_history(hist):
        lg('%s: congestion history of an earlier run loaded (warm start)' % tag)
    # seeds beyond the first also start from another net order: without swap groups (the finish rounds) the
    # seed changes nothing else, and every scenario would route the same thing
    from .nets import is_track_rail
    order = list(ctx.nets)
    if seed != 1 and stage.get('shuffle_order', True):
        rnd.shuffle(order)
    best = ctx.r.run(order, ctx.terms, stage.get('iters', 200), on_iter, state, lg, pmax=stage.get('pmax', 200.0), pmul=stage.get('pmul', 1.3),
                     stall=stage.get('stall', 20), anneal_until=stage.get('anneal_until', 0.6), on_stall=on_stall if esc is not False else None, stop=stop,
                     max_stalls=stage.get('max_stalls', 0), stall_freeze=stage.get('stall_freeze', False),
                     yield_nets=[n for n in order if is_track_rail(n)] if stage.get('rails_yield') else ())
    if best['score'] == 0 and solved:
        open(solved, 'w').write(tag)
    if hist:
        ctx.r.save_history(hist); ctx.r.save_cache(tag.replace('/', '_'))
    # restore the best pass
    for g in ctx.groups:
        g.assign = dict(best['state'][g.name])
    if ctx.blocks:
        ctx.blocks.sync()
    ctx.r.clear_cache(); ctx.r.restore(best['paths'])
    ctx.hot = hot_spots(ctx.r)
    if best['score'] > 0 and stage.get('repair', True):
        repair(ctx, stage, lg)
    res = result(ctx, init, seed, lg)
    if ctx.em is not None:
        _, res['electrical_score'] = ctx.em.after_pass(ctx.r, best['it'], rank_only=True)
    if stage.get('feasibility', True):
        res['later_fail'] = later_feasibility(ctx, cfg, stage, res, lg)
    lg('%s: done score %s failed %d conflicts %d len %.0f vias %d %.0fs' % (tag, best['score'], len(res['failed']), res['conflicts'],
                                                                            res['length'], res['nvias'], time.time() - t0)
       + (' later nets walled in %d' % len(res['later_fail']) if res.get('later_fail') else ''))
    return res


def later_feasibility(ctx, cfg, stage, res, lg, pres=1000.0):
    """route each net of the later stages alone against this result (its copper as obstacles): the nets that
    can't get through any more. A scenario that walls them in scores worse than one that doesn't."""
    import types
    names = [s['name'] for s in cfg.get('stages', [])]
    if stage['name'] not in names:
        return []
    later = cfg['stages'][names.index(stage['name']) + 1:]
    if not later:
        return []
    vias = {}
    for sh in ctx.m.shapes[ctx.layers[0]]:
        if sh['k'] == 'circ' and sh.get('ref') == 'via':
            vias.setdefault(sh['net'], []).append((sh['x'], sh['y']))
    mine = set(ctx.nets)
    nets = []
    for st in later:
        ns = types.SimpleNamespace(st=st, board=ctx.board, prev=list(ctx.prev) + [res])
        try:
            for n in Ctx.select_nets(ns):
                if n not in mine and n not in nets:
                    nets.append(n)
        except Exception:
            continue
    nets = nets[:stage.get('feasibility_max', 80)]
    bad = []
    r = ctx.r
    for n in nets:
        pads = ctx.pads.get(n, [])
        T = [t for t in (ctx.pad_term(n, p, vias) for p in pads) if t]
        if len(T) < 2:
            continue
        r.set_net(n, ctx.R.width(n), ctx.layers, True)
        try:
            p = r.route_net(n, T, pres)
        except Exception:
            continue
        if p is not None and not any(r.U[c] > 0 for c in p):
            continue
        # walled in by this result's routes, or by copper no scenario of this stage changes? Only the first
        # counts (on a test board the same 12 nets failed in every scenario, so the check could not tell them apart)
        try:
            if r.route_net(n, T, 0.0) is None:
                continue
        except Exception:
            continue
        bad.append(n)
    lg('  later stages: %d of %d nets cannot get through this result%s' % (len(bad), len(nets), (': ' + ', '.join(x.split('/')[-1] for x in bad[:12])) if bad else ''))
    return bad


def hot_spots(r, cell=0.5):
    """positions where routes still share cells, merged on a coarse grid: [(layer, x, y, nets)]"""
    owner = {}
    for n, st in r.stamps.items():
        for c in st:
            owner.setdefault(c, set()).add(n)
    out = {}
    for n, p in r.paths.items():
        for c in p:
            o = owner.get(c, set()) - {n}
            if o:
                x, y = r.m.cxy(c[1] + r.cj0, c[2] + r.ci0)
                k = (r.layers[c[0]], round(x / cell), round(y / cell))
                out.setdefault(k, set()).update(o | {n})
    return [(k[0], k[1] * cell, k[2] * cell, sorted(v)) for k, v in out.items()]


def repair(ctx, stage, lg):
    """rip the conflicting nets and route them one by one against everything else (hard), several orders"""
    r = ctx.r
    bad = [n for n in ctx.nets if n not in r.paths or r.conflicts(n)]
    rv = stage.get('repair_vias', 'all')
    for n in bad:
        if rv == 'all' or (isinstance(rv, list) and any(re.search(x, n) for x in rv)):
            r.netvia[n] = True
    saved = {n: r.paths[n] for n in r.paths}

    def state_key():
        miss = [n for n in ctx.nets if n not in r.paths]
        return (sum(r.conflicts(n) for n in r.paths), len(miss), r.total_len())
    def total():
        return sum(r.conflicts(x) for x in r.paths)

    def place(n):
        """route n hard against everything placed; keep it only when no net overlaps, in either direction
        (n's path may stay clear of the others while their paths run through n's wider copper or vias)"""
        p = r.route_net(n, ctx.terms(n), 1e5)
        if p is None:
            return False
        before = total()
        r.paths[n] = p; r.add_usage(n, p, +1)
        if r.conflicts(n) or total() > before:
            r.rip(n); return False
        return True
    best = (state_key(), {n: list(p) for n, p in saved.items()})      # never worse than before the repair
    seen = set()
    for t in range(stage.get('repair_tries', 20)):
        order = list(bad)
        random.Random(t).shuffle(order)
        if tuple(order) in seen:
            continue
        seen.add(tuple(order))
        # Fixed routes and their usage stamps are identical in every trial.
        for n in bad:
            r.rip(n)
        fail = []
        for n in order:
            if not place(n):
                fail.append(n)
        k = state_key()
        if k < best[0]:
            best = (k, {n: list(p) for n, p in r.paths.items()})
        lg('  repair try %d failed %s' % (t, [f.split('/')[-1] for f in fail]))
        # If nothing fit on the unchanged base, no other ordering can place a first net.
        if not fail or len(fail) == len(order):
            break
    r.restore(best[1])
    # overlapping copper must not reach the board: rip the worst offenders until nothing overlaps
    # (the finish rounds route them again)
    while True:
        c = {n: r.conflicts(n) for n in r.paths}
        c = {n: k for n, k in c.items() if k}
        if not c:
            break
        n = max(c, key=lambda x: (c[x], x))
        r.rip(n)
        if place(n):                 # once more, alone and hard, against what is left
            lg('  rerouted %s alone (it overlapped %d cells)' % (n.split('/')[-1], c[n]))
            continue
        lg('  dropping %s (%d overlapping cells left)' % (n.split('/')[-1], c[n]))


def net_gap(terms, segs, vias, stubs, tol):
    """whether a net's new copper joins all its terminals. terms: the router's terminals (each a list of
    (L, x, y) entry points, any one of which is enough); segs: [(L, a, b)]; vias: [(x, y, ...)] (all layers);
    stubs: [{'layer', 'a', 'b'}]. Items join when they come within tol on a shared layer (a via: any layer).
    None when connected, else (gap in mm, a point of the first terminal's cluster, the nearest point outside)"""
    T = [t for t in terms if t]
    if len(T) < 2:
        return None
    items = [('s', L, tuple(a[:2]), tuple(b[:2])) for L, a, b in segs]
    items += [('s', st['layer'], tuple(st['a'][:2]), tuple(st['b'][:2])) for st in stubs]
    items += [('v', None, (v[0], v[1]), (v[0], v[1])) for v in vias]
    nt = len(T); par = list(range(nt + len(items)))

    def f(i):
        while par[i] != i:
            par[i] = par[par[i]]; i = par[i]
        return i

    def u(a, b):
        par[f(a)] = f(b)

    def pd(p, a, b):
        dx, dy = b[0] - a[0], b[1] - a[1]; L2 = dx * dx + dy * dy
        t = 0.0 if L2 < 1e-18 else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / L2))
        return math.hypot(p[0] - a[0] - t * dx, p[1] - a[1] - t * dy)

    def touch(A, B):
        if A[0] == 's' and B[0] == 's' and A[1] != B[1]:
            return False
        if A[0] == 'v' and B[0] == 'v':
            return math.dist(A[2], B[2]) <= tol
        return min(pd(A[2], *B[2:]), pd(A[3], *B[2:]), pd(B[2], *A[2:]), pd(B[3], *A[2:])) <= tol

    def bb(A):
        return (min(A[2][0], A[3][0]) - tol, min(A[2][1], A[3][1]) - tol, max(A[2][0], A[3][0]) + tol, max(A[2][1], A[3][1]) + tol)
    boxes = [bb(A) for A in items]
    for a in range(len(items)):
        ba = boxes[a]
        for b in range(a + 1, len(items)):
            bx = boxes[b]
            if bx[0] > ba[2] or bx[2] < ba[0] or bx[1] > ba[3] or bx[3] < ba[1]:
                continue
            if touch(items[a], items[b]):
                u(nt + a, nt + b)
    for k, t in enumerate(T):
        for q in t:
            for a, A in enumerate(items):
                if (A[0] == 'v' or A[1] == q[0]) and pd((q[1], q[2]), A[2], A[3]) <= tol:
                    u(k, nt + a)
        for k2 in range(k):          # terminals that share a point (already joined on the board)
            if any(q[0] == r[0] and math.hypot(q[1] - r[1], q[2] - r[2]) <= tol for q in t for r in T[k2]):
                u(k, k2)
    root = f(0)
    if all(f(k) == root for k in range(nt)):
        return None
    pts = lambda i: [(q[1], q[2]) for q in T[i]] if i < nt else [items[i - nt][2], items[i - nt][3]]
    inside = [p for i in range(len(par)) if f(i) == root for p in pts(i)]
    outside = [p for i in range(len(par)) if f(i) != root for p in pts(i)]
    d, a, b = min((math.dist(a, b), a, b) for a in inside for b in outside)
    return (d, a, b)


def result(ctx, init, seed, lg=None):
    r = ctx.r
    segs = {n: neck_split(getattr(ctx.R, 'neck', []), r.segments(n)) for n in r.paths}
    vias = {n: [list(v) for v in r.vias(n)] for n in r.paths}
    for n, vs in ctx.out_vias.items():
        vias.setdefault(n, []).extend(vs)
    stubs = list(ctx.out_stubs)
    # escape vias the route doesn't use (it reached the pad on the pad's own layer, or the net failed). The
    # stub goes too only when the route doesn't need it: the net failed, or its path reaches the pad itself.
    # A route that ends at the via spot on the pad's layer needs the stub to reach the pad (on a test board two bus
    # nets ended at the dog-bone spot with no stub, and the dangling cleanup took both routes)
    for net, v, pl, stub in getattr(ctx, 'esc_commits', []):
        used = False; at_pad = False
        if net in r.paths:
            j0, i0 = ctx.m.cij(*v); j0 -= r.cj0; i0 -= r.ci0
            used = any(r.layers[L] not in pl and abs(j - j0) <= 1 and abs(i - i0) <= 1 for L, j, i in r.paths[net])
            if stub is not None:
                jp, ip = ctx.m.cij(*stub['a']); jp -= r.cj0; ip -= r.ci0
                at_pad = any(r.layers[L] in pl and abs(j - jp) <= 1 and abs(i - ip) <= 1 for L, j, i in r.paths[net])
        if not used:
            vl = vias.get(net, [])
            for k, x in enumerate(vl):
                if abs(x[0] - v[0]) < 1e-6 and abs(x[1] - v[1]) < 1e-6:
                    vl.pop(k); break
            if stub is not None and (net not in r.paths or at_pad):
                stubs = [s for s in stubs if s is not stub]
    assign = {}
    for g in ctx.groups:
        assign[g.name] = {'ref': g.ref, 'map': dict(g.assign)}
        for net, s in g.assign.items():
            e = g.esc.get(s); p = g.c.pads[s]
            if e and net in r.paths:
                vias.setdefault(net, []).append(list(e))
                if (e[0], e[1]) != (p['x'], p['y']):
                    stubs.append({'net': net, 'layer': p['layers'][0], 'a': [p['x'], p['y']], 'b': list(e), 'w': 0.12})
    for n, vl in vias.items():          # the same via from the plan and the route: once
        seen = set(); out = []
        for v in vl:
            k = (round(v[0], 4), round(v[1], 4))
            if k not in seen:
                seen.add(k); out.append(v)
        vias[n] = out
    failed = [n for n in ctx.nets if n not in r.paths]
    # every routed net must join all its terminals with the copper written here (pieces of a path that
    # don't meet, a stub dropped, a via missing): else it is failed, and its copper is not written. A
    # dangling half route on the board costs later stages room and is removed when the board is applied
    if ctx.st.get('check_connect', True):
        tol = 1.5 * ctx.m.G
        for n in [n for n in ctx.nets if n in r.paths]:
            g = net_gap(ctx.terms(n), segs.get(n, []), vias.get(n, []), [s for s in stubs if s['net'] == n], tol)
            if g is None:
                continue
            (lg or log)('  %s not connected: gap of %.2f mm between (%.2f, %.2f) and (%.2f, %.2f)'
                        % (n.split('/')[-1], g[0], g[1][0], g[1][1], g[2][0], g[2][1]))
            failed.append(n)
            segs.pop(n, None); vias.pop(n, None)
            stubs = [s for s in stubs if s['net'] != n]
    routed = [n for n in r.paths if n not in failed]
    conf = sum(r.conflicts(n) for n in routed)
    return {'stage': ctx.st['name'], 'init': init, 'seed': seed, 'segs': segs, 'vias': vias, 'stubs': stubs,
            'w': {n: r.netw[n] for n in routed}, 'wl': {n: r.netwl[n] for n in routed if r.netwl.get(n)}, 'assign': assign, 'failed': failed, 'conflicts': conf,
            'length': sum(r.length(n) for n in routed), 'lengths': {n: r.length(n) for n in routed},
            'nvias': sum(len(v) for v in vias.values()), 'nets': ctx.nets, 'rejoined': sorted(getattr(ctx, 'pulled', ())),
            'rip_stage_nets': ctx.st.get('rip_stage_nets', True), 'auto_rip': ctx.st.get('auto_rip', []),
            'moves': ctx.st.get('auto_moves', []), 'lock': ctx.st.get('lock', True),
            'hot': getattr(ctx, 'hot', []), 'escalations': getattr(r, 'escalations', 0),
            'pairs': ctx.pairs_done, 'pairs_failed': ctx.pairs_failed, 'pairs_crossover': ctx.pairs_crossover}


def score(res):
    # failed nets, then the later stages' nets this result walls in, then overlaps, electrical score, vias, length
    # (power_left: power pads still off their plane, counted by the hotspot phase; 0 when not counted)
    return (len(res['failed']) + res.get('power_left', 0), len(res.get('later_fail', [])), res['conflicts'],
            res.get('electrical_score', 0), round(res['nvias'] / 4), res['length'])

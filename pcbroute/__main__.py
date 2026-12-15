# pcb-router : BGA escapes, buses and pin swaps for KiCad boards, end to end.
#
#   pcb-router detect board.kicad_pcb [--json f]      BGAs, buses, banks (--json: the facts to write a config from)
#   pcb-router plan board.kicad_pcb -o route.json     a starter intent config
#   pcb-router check route.json                       is the config consistent with the board
#   pcb-router explain route.json                     what the config turns into (stages)
#   pcb-router run route.json [--stages a,b] [--redo] [--resume] [--jobs N] [--no-finish] [--no-tidy]
#   pcb-router apply route.json out.kicad_pcb         stages only, no finish rounds
#   pcb-router zones route.json                       the working copy alone (zones, cleanup): DRC, PNG
import tempfile
from contextlib import nullcontext
from contextvars import ContextVar
import argparse, hashlib, json, math, os, re, shutil, subprocess, sys, time, copy
from concurrent.futures import ProcessPoolExecutor
import multiprocessing as mp

from .stage import run_scenario, score, rip_fn, apply_assign, move_part, stage_rips, log
from .rules import Rules

from . import kicad
from .drc import STRICT as STRICT_NAMES
HERE = os.path.dirname(os.path.abspath(__file__))
from .config import POWER


def load_cfg(path):
    cfg = json.load(open(path)); base = os.path.dirname(os.path.abspath(path))
    for k in ('board', 'project', 'out'):
        if k in cfg and not os.path.isabs(cfg[k]):
            cfg[k] = os.path.normpath(os.path.join(base, cfg[k]))
    if 'board' not in cfg or not os.path.exists(cfg['board']):
        sys.exit('board not found: %s (paths in route.json are relative to the config file)' % cfg.get('board', '(no "board" key)'))
    cfg.setdefault('project', os.path.splitext(cfg['board'])[0] + '.kicad_pro')
    cfg.setdefault('out', os.path.join(base, 'route-out'))
    os.makedirs(cfg['out'], exist_ok=True)
    cfg['board_json'] = os.path.join(cfg['out'], 'board.json')
    return cfg


_KICAD = {}


def kpy(cfg):
    """KiCad's python (checked once: it must import pcbnew)"""
    k = ('py', cfg.get('kicad_python'))
    if k not in _KICAD:
        _KICAD[k] = kicad.require_python(cfg)
    return _KICAD[k]


def kcli(cfg):
    k = ('cli', cfg.get('kicad_cli'))
    if k not in _KICAD:
        _KICAD[k] = kicad.require_cli(cfg)
    return _KICAD[k]


def extract(cfg, board=None, bj=None, drc_known=None):
    """board -> board json (KiCad python), with KiCad's unconnected items. drc_known: the DRC of this very board
    from drc_summary (it keeps the raw items), so the zones aren't refilled and checked a second time"""
    board = board or cfg['board']; bj = bj or cfg['board_json']
    if not os.path.exists(board):
        sys.exit('board not found: %s (paths in route.json are relative to the config file)' % board)
    fresh = os.path.exists(bj) and os.path.getmtime(bj) > os.path.getmtime(board)
    if fresh:
        try:
            old = json.load(open(bj))
            # version 8: through-via flag for return paths; a json of an older extract is read again
            fresh = old.get('version', 1) >= 8 and old.get('source', board) == board
        except Exception:
            fresh = False
    if not fresh:
        log('extracting', board)
        # Only publish a fresh, complete extraction. A previous board may occupy bj.
        with tempfile.TemporaryDirectory(dir=os.path.dirname(os.path.abspath(bj))) as td:
            tmp = os.path.join(td, 'board.json')
            r = subprocess.run([kpy(cfg), os.path.join(HERE, 'extract.py'), board, tmp], capture_output=True, text=True)
            if r.returncode or not os.path.isfile(tmp):
                sys.exit('extract failed (exit %d): %s' % (r.returncode, (r.stderr or r.stdout or 'no board JSON')[-2000:]))
            try:
                with open(tmp) as f:
                    b = json.load(f)
                if not (isinstance(b, dict) and b.get('version') == 8 and isinstance(b.get('layers'), list)
                        and b['layers'] and isinstance(b.get('pads'), list) and isinstance(b.get('shapes'), dict)
                        and all(isinstance(b['shapes'].get(layer), list) for layer in b['layers'])):
                    raise ValueError('incomplete board data')
            except (ValueError, TypeError, OSError) as e:
                sys.exit('extract failed: %s' % e)
            b['source'] = board
            with open(tmp, 'w') as f:
                json.dump(b, f)
            os.replace(tmp, bj)
    else:
        b = old
    if cfg.get('drc', True) and drc_known and drc_known.get('raw_unconnected') is not None:
        # what the caller says is open wins over a list kept in the json: a trial names its own pair, and the
        # json of an earlier run or trial on the same board may hold another
        from .drc import canonical
        u = canonical(b, drc_known['raw_unconnected'])
        if b.get('unconnected') != u or b.get('drc') != drc_known['violations']:
            b['unconnected'] = u; b['drc'] = drc_known['violations']
            json.dump(b, open(bj, 'w'))
            log('  %d unconnected items (DRC of the round before)' % len(b['unconnected']))
    if cfg.get('drc', True) and 'unconnected' not in b:
        from .drc import drc
        log('KiCad DRC (zones refilled) for unconnected items')
        d = drc(board, cfg.get('project'), kcli(cfg))
        if d is None:
            from . import drc as _drc
            sys.exit('KiCad DRC failed on %s: kicad-cli wrote no report, so the unconnected items (what to route, which '
                     'pads need plane vias) are unknown.\nkicad-cli said: %s\nTry: %s pcb drc %s'
                     % (board, _drc.LAST_ERROR or '(nothing)', kcli(cfg), board))
        from .drc import canonical
        b['unconnected'] = canonical(b, d['unconnected']); b['drc'] = d['violations']
        from .courtyard import pairs
        b['courtyard_pairs'] = pairs(d['items'])
        json.dump(b, open(bj, 'w'))
        log('  %d unconnected items (digest %s)' % (len(b['unconnected']), hashlib.sha1(
            json.dumps(b['unconnected'], sort_keys=True).encode()).hexdigest()[:10]))
    return b


PREP = {}      # the working copy's report (zones added, vias dropped) for report.md


def prepare_board(cfg, force=False):
    """the working copy (<out>/work.kicad_pcb): the config's zones and the input cleanup; it becomes cfg['board']
    when it differs from the input board"""
    from . import zones
    bj = os.path.join(cfg['out'], 'board-input.json')
    r = zones.prepare(cfg, lambda p: extract(dict(cfg, drc=False), board=p, bj=bj), kpy(cfg), log, force)
    PREP.clear(); PREP.update(r or {})
    return r


def zones_cmd(cfg):
    """pcb-router zones: the working copy (zones, cleanup), KiCad's DRC on it (isolated copper, hole-to-hole,
    clearance), a PNG"""
    from . import zones
    rep = dict(PREP)
    if not rep:
        sys.exit('nothing to do: no "zones" and "cleanup" is off')
    if not rep.get('changed'):
        print('no zones and nothing to clean up: the run works on the input board itself')
        return
    b = extract(cfg)
    png = zones.render(b, rep, os.path.join(cfg['out'], 'zones.png'))
    probs = zones.problems(cfg, b)
    for lvl, msg in probs:
        print('%-5s %s' % (lvl, msg))
    from .drc import drc
    d = drc(cfg['board'], cfg['project'], kcli(cfg))
    if d is None:
        print('KiCad DRC failed on the working copy: %s' % kcli(cfg))
    else:
        names = [z['name'] for z in rep['zones']]
        def mine(v):        # a DRC item about one of the new zones
            return any("'%s'" % n in i.get('description', '') for i in v.get('items', []) for n in names)
        keys = ('isolated_copper', 'hole_to_hole', 'clearance', 'copper_edge_clearance', 'shorting_items')
        new = {k: sum(1 for v in d['items'] if v['type'] == k and mine(v)) for k in keys}
        print('KiCad DRC, items on the new zones: %s; hole_to_hole on the whole board: %d' % (
            ', '.join('%s %d' % kv for kv in new.items()), d['violations'].get('hole_to_hole', 0)))
        for v in d['items']:
            if v['type'] in keys and mine(v):
                print('  %s: %s' % (v['type'], '; '.join(i.get('description', '') for i in v.get('items', []))))
        if new['isolated_copper']:
            print('  (on a board before routing, a zone with no via or pad of its net yet is isolated; the planes stage '
                  'adds the vias. On a routed board it is a real island.)')
    if rep['dropped_vias']:
        print('dropped %d vias closer than hole-to-hole to another of their net' % len(rep['dropped_vias']))
    print('working copy: %s%s' % (cfg['board'], '\npreview: %s' % png if png else ''))
    sys.exit(1 if rep['errors'] or any(l == 'error' for l, m in probs) else 0)


def all_rips(cfg, results):
    rips = list(cfg.get('rip', []))
    for st in cfg['stages']:
        rips += st.get('rip', [])
    for r in results:
        rips += stage_rips(r)
    return rips


def unripped(results):
    """the results without the copper a later result ripped (a net or items a later stage routed again: its model
    had that copper ripped, so writing it too would leave both)"""
    from .stage import rip_fn
    out = []
    for i, r in enumerate(results):
        later = [x for q in results[i + 1:] for x in stage_rips(q)]
        if not later:
            out.append(r); continue
        skip = rip_fn(later)
        r = dict(r)
        r['segs'] = {n: [s for s in ss if not skip({'k': 'seg', 'a': s[1], 'b': s[2], 'net': n, 'ref': 'new'}, s[0])]
                     for n, ss in r.get('segs', {}).items()}
        r['vias'] = {n: [v for v in vs if not skip({'k': 'circ', 'x': v[0], 'y': v[1], 'net': n, 'ref': 'via'}, None)]
                     for n, vs in r.get('vias', {}).items()}
        r['stubs'] = [s for s in r.get('stubs', []) if not skip({'k': 'seg', 'a': s['a'], 'b': s['b'], 'net': s['net'], 'ref': 'new'}, s['layer'])]
        out.append(r)
    return out


def all_moves(cfg, results):
    return list(cfg.get('moves', [])) + [mv for r in results for mv in r.get('moves', [])]


def assigns_of(results):
    out = {}
    for r in results:
        for g, a in r.get('assign', {}).items():
            out.setdefault(a['ref'], {}).update(a['map'])
    return out


def context(cfg, results):
    """the board as the results see it (parts moved, pins swapped), the rip filter and the rules"""
    R = Rules(cfg['project'], cfg.get('rules'))
    R.neck = cfg.get('neck_regions', [])
    board = json.load(open(cfg['board_json']))
    for mv in all_moves(cfg, results):
        move_part(board, mv['ref'], mv['dx'], mv['dy'], mv.get('rot', 0))
    apply_assign(board, assigns_of(results))
    # the results' rips under their stages' rip_existing: board tracks a stage ripped are gone here too
    from .stage import any_skip, results_skips
    fixed = list(cfg.get('rip', [])) + [x for st in cfg['stages'] for x in st.get('rip', [])]
    return board, any_skip([rip_fn(fixed)] + results_skips(results, cfg, R.netclass)), R


def legalize_results(cfg, results, idxs, tag):
    """make results[i] (i in idxs) pass the exact check: violating vias move by a fine cell, else the copper
    goes (the net is then failed, for the finish rounds). Returns the number of results changed."""
    from .check import Checker, legalize
    board, skip, R = context(cfg, results)
    C = Checker(board, R, skip, cfg['window'])
    via = tuple(cfg.get('via', (0.35, 0.2))); step = cfg.get('grid', 0.05) / 2
    changed = 0
    # copper a later result ripped is not on the board: it is not checked and is no obstacle
    results[:] = unripped(results)
    for ri in idxs:
        rep = legalize(C, results, ri, via, step, log)
        n = len(rep['dropped']) + len(rep['nudged']) + rep['dups']
        if n:
            changed += 1
            log('%s: legalized %s: dropped %d, moved %d vias, %d duplicate vias, failed now %s' % (
                tag, results[ri]['stage'], len(rep['dropped']), len(rep['nudged']), rep['dups'],
                [x.split('/')[-1] for x in results[ri]['failed']]))
        if rep['left']:
            log('%s: %s still has %d exact-check violations after legalize' % (tag, results[ri]['stage'], len(rep['left'])))
    return changed


def copy_project(cfg, board_path):
    """the project next to a written board, with its design rules: the project's own .kicad_dru plus the
    neck-down rules (KiCad reads <name>.kicad_dru next to <name>.kicad_pro)"""
    base = os.path.splitext(board_path)[0]
    shutil.copy(cfg['project'], base + '.kicad_pro')
    own = os.path.splitext(cfg['project'])[0] + '.kicad_dru'
    regions = cfg.get('neck_regions', [])
    if regions:
        from .neck import dru, min_track
        open(base + '.kicad_dru', 'w').write(dru(regions, open(own).read() if os.path.exists(own) else '', min_track(cfg)))
    elif os.path.exists(own):
        from .neck import not_zones
        open(base + '.kicad_dru', 'w').write(not_zones(open(own).read()))


def check_render(cfg, results, tag):
    """exact check + render of all results so far"""
    from .check import check
    from .render import render
    board, skip, R = context(cfg, results)
    results = unripped(results)
    errs = check(board, R, results, skip, tuple(cfg.get('via', (0.35, 0.2))), cfg['window'])
    log('%s: exact check %d violations' % (tag, len(errs)))
    for e in errs[:25]:
        log('   ', e)
    render(board, results, cfg['layers'], cfg['window'], os.path.join(cfg['out'], tag + '.png'), skip, tag)
    return errs


def run_stage(cfg, st, results, jobs):
    from .unblock import unblock
    from .hotspot import hotspot_round, save_map
    t0 = time.time()
    if st.get('unblock', True):
        st, still = unblock(cfg, st, results)
        if still:
            log('  still blocked after unblock:', [n.split('/')[-1] for n in still])
    scen = fill_seeds([(i, s) for i in st.get('init', ['keep']) for s in st.get('seeds', [1])],
                      st.get('scenarios', 10) if st.get('fill_seeds', True) else 0)
    best = run_scenarios(cfg, st, results, jobs, scen)
    if best.get('later_fail') and st.get('keep_way_auto', True):
        # every scenario walls in nets of later stages: keep their way open and run once more
        from .stage import Ctx
        log('  %d nets of later stages walled in: %s' % (
            len(best['later_fail']), ', '.join(n.split('/')[-1] for n in best['later_fail'][:10])))
        # only those with a way at all (alone, before this stage) can be helped
        way = Ctx(cfg, dict(st, fanout=None, keep_way=[]), results).keep_way(best['later_fail'])
        if way:
            full = [n for n in best['later_fail'] if n.split('/')[-1] in way]
            st2 = dict(st, keep_way=sorted(set(st.get('keep_way', [])) | set(full)))
            log('  routing again with their way kept open')
            b2 = run_scenarios(cfg, st2, results, jobs, scen)
            if score(b2) < score(best):
                best, st = b2, st2
            else:
                log('  no better with the way kept open (%s vs %s)' % (score(b2)[:3], score(best)[:3]))
        else:
            log('  none of them has a way even before this stage: an earlier stage (or the board) walls them in')
    # hot spots: where do the failed nets fail, what is in the way there; act on it and route the nets involved again
    maps = []; fixed = []
    for k in range(st.get('hotspot_rounds', 2) if st.get('hotspots', True) else 0):
        if not [n for n in best['failed'] if n not in {f['net'] for f in fixed}] and not best['conflicts'] and \
                not (st.get('fanout') and st.get('hotspot_power', True) and power_left(cfg, st, results, best, fixed)):
            break
        try:
            b2, st2, mp = hotspot_round(cfg, st, results, best, jobs, run_scenarios, k)
        except Exception as e:          # the hotspot phase must never cost the stage result
            import traceback
            log('  hotspot round failed: %r' % e); log(traceback.format_exc()[-1500:])
            break
        maps.append(mp)
        fixed = b2['fixed'] if b2 is not None else [{'net': r['net'], 'kind': r['kind'], 'detail': r['detail'], 'pad': r.get('pad')}
                                                     for r in mp['nets'] if r['kind'] in ('fixed', 'design')]
        if b2 is None:
            break
        if score(b2) < score(best):
            best, st = b2, st2
        else:
            log('  hotspot round %d: no better (%s vs %s), keeping the result before it' % (k + 1, score(b2)[:3], score(best)[:3]))
            break
    best['fixed'] = fixed
    best['hotspots'] = [h for mp in maps[-1:] for h in mp['hotspots']]
    if maps:
        save_map(cfg, st['name'], maps)
    log('stage %s: best %s/%s failed %s conflicts %d (%.0fs)' % (st['name'], best['init'], best['seed'],
                                                                 [n.split('/')[-1] for n in best['failed']], best['conflicts'], time.time() - t0))
    return best


def fill_seeds(scen, n):
    """more seeds (per init, in turn) until there are `n` scenarios (a fixed count, not the core count: the
    best of another set of scenarios is another result)"""
    scen = list(scen)
    if not scen:
        return scen
    inits = list(dict.fromkeys(i for i, _ in scen)); nxt = max(s for _, s in scen) + 1; k = 0
    while len(scen) < n:
        scen.append((inits[k % len(inits)], nxt)); k += 1
        if k % len(inits) == 0:
            nxt += 1
    return scen


def power_left(cfg, st, results, res, fixed):
    """power pads still off their plane after res, less those a hotspot map found walled in"""
    from .hotspot import power_pads_left
    walled = {f.get('pad') for f in fixed}
    return [p for ps in power_pads_left(cfg, st, results, res).values() for p in ps if '%s.%s' % (p['ref'], p['n']) not in walled]


# Keep imports, Numba specializations and native scratch warm across stages of one run.
_WORKERS = ContextVar('routing_workers', default=None)
_SCEN = {}      # scenario results of this run: (inputs key, init, seed) -> result


def scen_key(cfg, st, results):
    """everything a scenario's routing depends on besides (init, seed): the stage dict, the earlier results,
    the board json and the config. Scenarios are deterministic, so equal keys give equal results"""
    h = hashlib.sha1()
    bj = cfg.get('board_json')
    if bj and os.path.exists(bj):
        sb = os.stat(bj); h.update(('%s %d %d' % (bj, sb.st_size, sb.st_mtime_ns)).encode())
    h.update(json.dumps({k: v for k, v in cfg.items() if k != 'stages'}, sort_keys=True, default=str).encode())
    h.update(json.dumps(st, sort_keys=True, default=str).encode())
    h.update(json.dumps(results, sort_keys=True, default=str).encode())
    return h.hexdigest()


def run_scenarios(cfg, st, results, jobs, scen):
    key = scen_key(cfg, st, results) if cfg.get('reuse_scenarios', True) else None
    known = [(i, s) for i, s in scen if key and (key, i, s) in _SCEN]
    if known:
        log('stage %s: %d of %d scenarios ran already with the same inputs, reused' % (st['name'], len(known), len(scen)))
    outs = [copy.deepcopy(_SCEN[(key, i, s)]) for i, s in known]
    scen = [x for x in scen if x not in known]
    if not scen:
        return min(outs, key=score)
    log('stage %s: %d scenarios on %d workers' % (st['name'], len(scen), jobs))
    logd = os.path.join(cfg['out'], 'logs'); os.makedirs(logd, exist_ok=True)
    sv = os.path.join(logd, st['name'] + '.solved')
    if os.path.exists(sv):
        os.remove(sv)
    crashed = []
    pool = _WORKERS.get()
    with (nullcontext(pool) if pool is not None else
          ProcessPoolExecutor(max_workers=max(1, min(jobs, len(scen))), mp_context=mp.get_context('spawn'))) as ex:
        futs = {ex.submit(run_scenario, cfg, st, results, i, s, os.path.join(logd, '%s_%s_%d.log' % (st['name'], i, s))): (i, s)
                for i, s in scen}
        for f in futs:
            try:
                r = f.result(); outs.append(r)
                if key:
                    _SCEN[(key, r['init'], r['seed'])] = copy.deepcopy(r)
                log('  %s/%s: failed %d conflicts %d vias %d len %.0f' % (r['init'], r['seed'], len(r['failed']), r['conflicts'], r['nvias'], r['length']))
            except Exception as e:
                crashed.append(futs[f])
                log('  scenario', futs[f], 'crashed:', repr(e))
                tb = getattr(e, '__cause__', None)        # the worker's traceback (concurrent.futures keeps it here)
                if tb is not None:
                    log('   ' + str(tb).strip().replace('\n', '\n   ')[-3000:])
    if not outs:
        sys.exit('stage %s: every scenario crashed' % st['name'])
    best = min(outs, key=score)
    if crashed:
        # the stage picked from fewer scenarios than asked: on another machine it may pick another one
        log('WARNING stage %s: %d of %d scenarios crashed, the result is the best of the rest' % (st['name'], len(crashed), len(scen)))
        best = dict(best, crashed=len(crashed))
    return best


def apply(cfg, results, src, dst, ours=None):
    """write results into src -> dst (KiCad). Returns {'added': [item + stage], 'dangling': [items dropped after
    the refill, with the pads they reached]}"""
    rp = os.path.splitext(dst)[0] + '.added.json'
    if os.path.exists(rp):
        os.remove(rp)
    from .ripup import apply_spec
    ex = apply_spec(cfg, json.load(open(cfg['board_json'])), Rules(cfg['project'], cfg.get('rules')).netclass) \
        if cfg.get('board_json') and os.path.exists(cfg['board_json']) else None
    aj = {'assign': assigns_of(results), 'rip': all_rips(cfg, results), 'moves': all_moves(cfg, results), 'existing': ex,
          'results': unripped(results), 'neck': cfg.get('neck_regions', []), 'via': cfg.get('via', [0.35, 0.2]), 'dangling': cfg.get('drop_dangling', True), 'report': rp,
          'ours': [{k: r[k] for k in ('k', 'net', 'layer', 'a', 'b', 'x', 'y') if k in r} for r in (ours or [])]}
    p = os.path.join(cfg['out'], 'apply.json'); json.dump(aj, open(p, 'w'))
    if os.path.exists(dst):
        os.remove(dst)
    r = subprocess.run([kpy(cfg), os.path.join(HERE, 'apply_kicad.py'), src, dst, p], capture_output=True, text=True)
    out = [l for l in r.stdout.splitlines() if not re.search('assert|Debug|leak', l)]
    log('apply -> %s: %s' % (dst, '; '.join(out)))
    if not os.path.exists(dst):
        sys.exit('apply failed: ' + r.stderr[-2000:])
    a = json.load(open(rp)) if os.path.exists(rp) else {'added': [], 'dangling': []}
    for x in a['dangling']:
        log('  dangling after refill, removed: %s %s of %s (%s)%s' % (
            x['k'], 'at %.3f, %.3f' % (x['x'], x['y']) if x['k'] == 'via' else '%s %s-%s' % (x['layer'], x['a'], x['b']),
            x['net'], x['stage'], ' pads ' + ', '.join(x['pads']) if x.get('pads') else ''))
    return a


def finish_nets(cfg):
    """the finish stage's net selection: what KiCad still reports unconnected, with finish.nets merged in (its
    `exclude` leaves nets out that the user routes by hand; `"unconnected": false` turns the default off)"""
    return dict({'unconnected': True}, **((cfg.get('finish') or {}).get('nets') or {}))


def finish_excluded(cfg, nets):
    """the nets of `nets` that finish.nets.exclude leaves out, in their order: no finish round, plain pass or
    island trial routes them (a trial's rejoin would route a net whatever the exclude says)"""
    ex = finish_nets(cfg).get('exclude', [])
    return [n for n in nets if any(re.search(x, n) for x in ex)]


def finish_stage(cfg):
    f = dict(cfg.get('finish', {}))
    st = {'name': 'finish', 'nets': finish_nets(cfg), 'rip_stage_nets': False, 'layers': cfg['layers'],
          'vias': 'all', 'viacost': 6.0, 'fanout': {'nets': f.get('power_nets', POWER)}, 'init': ['keep'], 'seeds': [1, 2, 3, 4],
          'iters': 150, 'lock': False, 'reserve': [],
          # a finish round's hotspot rounds re-route every involved net and never paid off: off unless asked for
          'hotspots': False,
          # the bus pin swaps are fixed by now: a hotspot round may rip bus tracks that wall a net in
          'unlock_buses': True,
          # supplies routed as tracks (no zone to land on) give way to the signals: routed last, through free room
          'rails_yield': True,
          # and they are not one of the finish rounds' nets at all: the plain pass after each round routes them
          'rails_out': True}
    for k, v in f.items():
        if k not in ('rounds', 'power_nets', 'plain_pass', 'plain_pairs', 'plain_rips', 'plain_islands', 'cleanup', 'nets'):
            st[k] = v
    planes = cfg.get('planes')
    if isinstance(planes, dict) and st.get('fanout'):
        caps = {k: v for k, v in planes.items() if k in ('max_pads_per_via', 'max_pads_per_via_gnd', 'max_pads_per_new_via')}
        st['fanout'] = {**caps, **st['fanout']}
    return st


def order_first(nets, first):
    """nets in the order of the first regex each matches (finish.first), the rest after them as they were"""
    pri = lambda n: next((i for i, f in enumerate(first) if re.search(f, n)), len(first))
    return sorted(nets, key=pri)


def plain_pass(cfg, a, cur, d, added, report, tag=''):
    """the plain pass: every net KiCad still reports, routed alone on the board with the plain rules (no hotspot
    map, no unblock, no via spots kept for other nets), the other open nets left out. A power net gets its own
    fan-out first; then each unconnected pair KiCad reports for it (two pieces of copper, neither a zone) is
    routed on its own, end to end, as a signal would be. A trial's copper is kept only when it helps
    (plain_better). Returns (board, drc)"""
    nets = order_first(list(d['unconnected_nets']) if d else [], cfg.get('finish', {}).get('first', []))
    ex = finish_excluded(cfg, nets)
    if ex:
        log('plain pass: leaving out %s (finish.nets.exclude)' % ', '.join(n.split('/')[-1] or n for n in ex))
        nets = [n for n in nets if n not in ex]
    power = lambda n: not any(re.search(s, n) for s in cfg.get('signal_nets') or []) and \
        any(re.search(p, n) for p in cfg.get('finish', {}).get('power_nets', POWER))
    tried = set()
    for k, net in enumerate(nets):
        if d is None or routable(d) == 0:
            break
        if net not in d['unconnected_nets']:
            continue                    # joined by an earlier net's copper
        cur, d = plain_trial(cfg, a, cur, d, added, report, net, '%s%d' % (tag, k), fan=power(net))
        # what is still open of the net, pair by pair, end to end: a power net's pieces off their plane and joined
        # by nothing, and a signal net's legs (tried whole, one impossible leg loses the possible ones)
        for j in range(cfg.get('finish', {}).get('plain_pairs', 12)):
            pairs = [u for u in (d or {}).get('raw_unconnected', []) if u['net'] == net and pair_key(u) not in tried
                     and len([i for i in u['items'] if i['k'] not in ('zone', 'other')]) >= 2]
            if not pairs or routable(d) == 0:
                break
            tried.add(pair_key(pairs[0]))
            cur, d = plain_trial(cfg, a, cur, d, added, report, net, '%s%d_%d' % (tag, k, j), fan=False, pair=pairs[0],
                                 power=power(net))
    if d is not None and d.get('unconnected') and cfg.get('finish', {}).get('plain_islands', True):
        cur, d = island_pass(cfg, a, cur, d, added, report, tag, tried)
    return cur, d


def islands(cfg, board, nets=(), first=()):
    """the cut-off pieces of zone nets (islands_kicad.py): [{'net', 'items': [piece item, main body item], 'dist',
    'pads', 'vias'}], those of the nets in first (pours KiCad reports zone to zone) first, then nearest first"""
    out = os.path.splitext(board)[0] + '.islands.json'
    if os.path.exists(out):
        os.remove(out)
    via = cfg.get('via', [0.35, 0.2])
    subprocess.run([kpy(cfg), os.path.join(HERE, 'islands_kicad.py'), board, out, '--via=%g,%g' % tuple(via[:2])] + list(nets),
                   capture_output=True, text=True)
    if not os.path.exists(out):
        return []
    return sorted(json.load(open(out)), key=lambda p: (p['net'] not in first, p['dist'], p['net']))


def pour_via_trial(cfg, a, cur, d, added, report, p, name):
    """a cut-off piece whose pour overlaps the main body's pour on another layer (islands_kicad 'vias'): one
    through via there joins them. Each spot is one trial (KiCad's DRC judges it, plain_better keeps it).
    Returns (board, drc) as plain_trial does"""
    net = p['net']
    for k, v in enumerate(p.get('vias', [])[:cfg.get('finish', {}).get('pour_via_spots', 3)]):
        res = {'stage': 'plain_%s_%d' % (name, k), 'nets': [net], 'rip_stage_nets': False, 'failed': [], 'conflicts': 0,
               'nvias': 1, 'length': 0.0, 'segs': {}, 'stubs': [], 'w': {}, 'vias': {net: [[v['x'], v['y']]]}}
        c2 = dict(cfg, board=cur, board_json='', stages=[], rip=[], moves=[], groups=[])
        nxt = os.path.join(cfg['out'], 'routed_plain_%s_%d.kicad_pcb' % (name, k))
        try:
            ap = apply(c2, [res], cur, nxt, added)
        except SystemExit as e:         # the plain pass must never cost the result
            log('plain pass %s via %.2f, %.2f failed: %s' % (net, v['x'], v['y'], e)); continue
        copy_project(cfg, nxt)
        d2 = drc_summary(cfg, nxt, added + ap['added'])
        ok = bool(ap['added']) and plain_better(d, d2)
        log('plain pass %s pours on %s joined by a via at %.2f, %.2f: %s%s' % (
            net.split('/')[-1], ' and '.join(v['layers']), v['x'], v['y'], short(d2), '' if ok else ' (not kept)'))
        if ok:
            added += ap['added']
            report['stages'].append(summary(res)); report['rounds'].append({'board': nxt, 'drc': d2, 'dangling': ap['dangling']})
            return nxt, d2
    return cur, d


def island_pass(cfg, a, cur, d, added, report, tag, tried):
    """pieces of a zone net cut off from the rest (a pad whose bit of pour reaches nothing else, an island that
    KiCad reports zone to zone with no useful position, a second pour of the net that nothing joins): a piece
    whose pour overlaps the main body's on another layer gets a via there first; else (or when no via spot
    passes the DRC) it is routed end to end to the nearest copper of the net's main body, as a power pair.
    The pieces of nets KiCad reports zone to zone go first"""
    from .drc import zone_only
    nets = sorted({u['net'] for u in d.get('raw_unconnected', []) if u['net']})
    nets = [n for n in nets if n not in finish_excluded(cfg, nets)]
    if not nets:
        return cur, d
    from .config import signal_layers
    sig = set(signal_layers(cfg, {'layers': ['F.Cu', 'B.Cu']}))

    def usable(p):      # a bare fill region joins only on a layer the router routes on
        side = [i for i in p['items'] if not i.get('main') and i.get('grp') != 'm']
        return any(i['k'] != 'fill' or i.get('layer') in sig for i in side)
    for j in range(cfg.get('finish', {}).get('plain_pairs', 12)):
        first = {u['net'] for u in d.get('raw_unconnected', []) if u['net'] and zone_only(u)}
        ps = [p for p in islands(cfg, cur, nets, first) if pair_key(p) not in tried and (usable(p) or p.get('vias'))]
        if not ps or not d.get('unconnected'):
            break
        p = ps[0]; tried.add(pair_key(p))
        log('plain pass: %s piece with %s cut off, %.1f mm from the rest%s' % (
            p['net'].split('/')[-1], ', '.join(p['pads']) or 'no pads', p['dist'],
            '; %d via spots where its pour overlaps the rest' % len(p['vias']) if p.get('vias') else ''))
        if p.get('vias'):
            d0 = d
            cur, d = pour_via_trial(cfg, a, cur, d, added, report, p, '%si%dp' % (tag, j))
            if d is not d0 or not usable(p):
                continue
        power = not any(re.search(s, p['net']) for s in cfg.get('signal_nets') or []) and \
            any(re.search(x, p['net']) for x in cfg.get('finish', {}).get('power_nets', POWER))
        if p['pads'] and power and finish_stage(cfg).get('fanout') is not None and cfg.get('finish', {}).get('island_vias', True):
            # a via to the plane next to the piece's pads joins it the shortest way, where one fits
            d0 = d
            cur, d = plain_trial(cfg, a, cur, d, added, report, p['net'], '%si%dv' % (tag, j), fan=True, pair=p, power=True,
                                 fan_pads=[q.split('.', 1) for q in p['pads']])
            if d is not d0:
                continue
        cur, d = plain_trial(cfg, a, cur, d, added, report, p['net'], '%si%d' % (tag, j), fan=False, pair=p, power=True)
    return cur, d


def narrow_width(cfg):
    """the width of the last try for a power link: the finish fan-out's narrow_width, as the fan-out uses it"""
    return (finish_stage(cfg).get('fanout') or {}).get('narrow_width', max(0.15, (cfg.get('fab') or {}).get('min_track', 0.1)))


def pair_key(u):
    """what a pair is, for 'tried already': its items, less the main body's fill points (they shift with every
    board the pass writes, and the same pair would be tried again on each)"""
    return (u['net'],) + tuple(sorted((i['k'], round(i['x'], 2), round(i['y'], 2)) for i in u['items']
                                      if i['k'] != 'fill' or i.get('grp') == 'p'))


def trial_setup(cfg, cur, d, net, name, fan=False, pair=None, width=None, rip=False, fan_pads=None):
    """the board json and the stage of one plain-pass trial (plain_trial runs it): (cfg, stage, label)"""
    label = net.split('/')[-1] + (' pair %s' % ' - '.join('%s %.2f,%.2f' % (i['k'], i['x'], i['y']) for i in pair['items']
                                                          if i['k'] != 'fill' or i.get('grp') == 'p')
                                  if pair else '')
    if pair and len(label) > 160:
        label = label[:157] + '...'
    # Trials are serial. Until one wins they share the same board geometry.
    # Replace the open pairs from this trial's DRC even when the geometry is cached.
    known = dict(d, raw_unconnected=[pair]) if pair else d
    snapshot = 'board_plain_current.json' if known.get('raw_unconnected') is not None else 'board_plain_%s.json' % name
    c2 = dict(cfg, board=cur, board_json=os.path.join(cfg['out'], snapshot), stages=[finish_stage(cfg)],
              rip=[], moves=[], groups=[])
    extract(c2, drc_known=known)
    st = dict(c2['stages'][0], name='plain_%s' % name, seeds=[1], init=['keep'], fill_seeds=False, hotspots=False,
              unblock=False, via_spot_cost=0, feasibility=False, keep_way_auto=False, iters=40, escapes=[], reserve=[],
              rails_out=False)
    sel = dict(st['nets'])
    sel['exclude'] = list(sel.get('exclude', [])) + ['^' + re.escape(n) + '$' for n in d['unconnected_nets'] if n != net]
    sel['rejoin'] = [net]               # select_nets drops nets it takes for power (a filtered FPGA supply too) unless named here
    st['nets'] = sel
    # only this net's power pads are fanned out (the round's fan-out would add the same power copper to every trial)
    if fan_pads:
        # only vias to the plane for these pads (a cut-off piece of the net): no routing
        st['fanout'] = dict(st.get('fanout') or {}, nets=['^' + re.escape(net) + '$'], extra_pads=[list(p) for p in fan_pads],
                            only_extra=True)
        sel['match'] = ['^$']; sel['rejoin'] = []; sel['exclude'] = list(sel.get('exclude', [])) + ['^' + re.escape(net) + '$']
        label += ' via to its plane'
    elif fan and st.get('fanout'):
        st['fanout'] = dict(st['fanout'], nets=['^' + re.escape(net) + '$'])
    elif rip and st.get('fanout'):
        # no fan-out of its own, but a power pad the rips cut off its plane (unblock.rejoin adds it to extra_pads)
        # gets its via back in the same trial; without one the trial trades that pad for this net
        st['fanout'] = dict(st['fanout'], nets=['^$'], extra_pads=[], only_extra=True)
    else:
        st.pop('fanout', None)
    if width:
        st['width'] = width; label += ' at %.2f mm' % width
    if rip:                             # the finish rounds' unblock: rip the copper that walls the net in, and
        st['unblock'] = True; label += ' with rips'     # route the ripped nets again in the same trial
        st['rip_wire'] = True           # a ripped net's whole wire, not only the bits in the way (unblock.wire_of)
    c2['stages'] = [st]
    return c2, st, label


def plain_trial(cfg, a, cur, d, added, report, net, name, fan, pair=None, width=None, rip=False, power=True, fan_pads=None):
    """one plain-pass trial for net (with pair: only that KiCad unconnected pair, no fan-out). Returns the board
    and its DRC: the new ones when kept, else the old"""
    c2, st, label = trial_setup(cfg, cur, d, net, name, fan, pair, width, rip, fan_pads)
    try:
        best = run_stage(c2, st, [], a.jobs)
    except Exception as e:              # the plain pass must never cost the result
        log('plain pass %s failed: %r' % (label, e)); return cur, d
    if not best.get('segs', {}).get(net) and not best.get('vias', {}).get(net):
        log('plain pass %s: no route' % label)
        if fan_pads:
            return cur, d
        nw = narrow_width(cfg)
        if pair and power and not width and not rip and nw:   # no room at its class width: once more, narrow
            return plain_trial(cfg, a, cur, d, added, report, net, name + 'n', fan, pair, nw, power=power)
        if pair and not rip and cfg.get('finish', {}).get('plain_rips', True):
            # walled in: once more with the blocker rips (kept only if the board gets better as a whole)
            return plain_trial(cfg, a, cur, d, added, report, net, name + 'u', fan, pair, None, True, power=power)
        return cur, d
    legalize_results(c2, [best], [0], st['name'])
    nxt = os.path.join(cfg['out'], 'routed_plain_%s.kicad_pcb' % name)
    ap = apply(c2, [best], cur, nxt, added)
    copy_project(cfg, nxt)              # the design rules (neck-down) next to the board, or DRC checks without them
    d2 = drc_summary(cfg, nxt, added + ap['added'])
    ok = plain_better(d, d2, strict=rip)
    log('plain pass %s: %s%s' % (label, short(d2), '' if ok else ' (not kept)'))
    if not ok and tidy_may_help(d, d2):
        # the trial closed a net but left more dangling ends: often the stubs of copper its rips cut, which the
        # net no longer needs. Tidy them as the last cleanup does (kept only if nothing gets less connected)
        # and judge again
        tidy = {'rounds': []}
        nxt2, d3 = cleanup(cfg, nxt, d2, added + ap['added'], tidy, tries=3, prefix='routed_plain_%s_tidy' % name)
        if nxt2 != nxt:
            ok = plain_better(d, d3, strict=rip)
            log('plain pass %s after tidying its dangling ends: %s%s' % (label, short(d3), '' if ok else ' (not kept)'))
            if ok:
                nxt, d2 = nxt2, d3
                for r in tidy['rounds']:
                    ap['dangling'] = list(ap['dangling']) + list(r.get('dangling', []))
    if not ok:
        return cur, d
    json.dump(best, open(os.path.join(cfg['out'], st['name'] + '.json'), 'w'))
    added += ap['added']
    report['stages'].append(summary(best)); report['rounds'].append({'board': nxt, 'drc': d2, 'dangling': ap['dangling']})
    return nxt, d2


DANGLING = ('track_dangling', 'via_dangling')


def compare_returns(cfg, cur, d, nxt, d2):
    """Break DRC ties using refilled boards. Avoid an extra KiCad run for every
    rejected plain-pass attempt. Cache a score only on its own DRC summary."""
    if not cfg.get('electrical') or not d or not d2:
        return 0
    from .boardedit import em_check
    try:
        for path, summary in ((cur, d), (nxt, d2)):
            if 'return_score' not in summary:
                summary['return_score'] = em_check(path, cfg)['return_score']
    except Exception as exc:
        log('return-path comparison unavailable, keeping the previous board: %s' % exc)
        return 1
    return d2['return_score'] - d['return_score']


def round_better(d2, d, cfg=None, cur=None, nxt=None):
    """a finish round (with its plain pass) is kept when it leaves fewer real unconnected items (zone-to-zone ones
    count: drc.counts), or as many and fewer unconnected items in all or, those equal too, fewer violations"""
    if d2 is None:
        return False
    if d is None:
        return True
    k = lambda v: (v['unconnected_real'], v.get('unconnected', v['unconnected_real']), sum(v['violations'].values()))
    if k(d2) != k(d):
        return k(d2) < k(d)
    return compare_returns(cfg or {}, cur, d, nxt, d2) < 0


def dangling_ids(r):
    """the tracks and vias a DRC (drc()) calls dangling, except those of a net still unconnected: the end of a
    partial route dangles too, and peeling it off pass after pass only widens the gap the next pass must route"""
    from .drc import item, zone_only
    open_nets = {u['net'] for u in r.get('unconnected', []) if u.get('net') and not zone_only(u)}
    return [it['uuid'] for v in r['items'] if v['type'] in DANGLING for it in v.get('items', [])
            if it.get('uuid') and item(it)['net'] not in open_nets]


def ours(added):
    """a function of a track: True for copper the router added in this run (its own locked bus tracks too)"""
    def seg(net, layer, a, b):
        a, b = tuple(round(v, 4) for v in a), tuple(round(v, 4) for v in b)
        return (net, layer, min(a, b), max(a, b))
    mine = {seg(r['net'], r['layer'], r['a'], r['b']) for r in added if r.get('k') != 'via' and r.get('a') is not None}
    return lambda s: seg(s['net'], s['layer'], s['a'], s['b']) in mine


def tidy_stubs(cfg, cur, d, added, report):
    """track hygiene (stubs.py) on the routed board, kept only when KiCad's DRC is no worse: tracks that end in a
    pour or nowhere, ends beside a pad, short leftovers, collinear runs. Returns (board, drc summary)"""
    from .boardedit import stubs, EditError
    nxt = os.path.join(cfg['out'], 'routed_tidy.kicad_pcb')
    for x in (nxt, os.path.splitext(nxt)[0] + '.kicad_pro'):
        if os.path.exists(x):
            os.remove(x)
    try:
        r = stubs(cur, nxt, cfg, locked=ours(added))
    except EditError as e:
        log('stubs: %s' % e); return cur, d
    n = {k: len(r[k]) for k in ('stubs', 'short', 'snapped', 'merged', 'kept')}
    if r.get('refused'):
        log('stubs: not kept, the DRC got worse (%s)' % ', '.join(r['refused']))
        return cur, d
    if not r.get('out'):
        return cur, d
    copy_project(cfg, nxt)
    d2 = drc_summary(cfg, nxt, added)
    if d2 is None or compare_returns(cfg, cur, d, nxt, d2) > 0:
        log('stubs: keeping the previous board after DRC and return-path checks')
        return cur, d
    log('stubs: %d removed (%d into a pour), %d ends to a pad centre, %d short pieces, %d joints merged; %d kept: %s' % (
        n['stubs'], sum(1 for x in r['stubs'] if x['why'] == 'pour'), n['snapped'], n['short'], n['merged'], n['kept'], short(d2)))
    for x in r['kept']:
        log('  stubs kept %s %s %s-%s: %s' % (x['net'], x['layer'], x['a'], x['b'], x['why']))
    report['stubs'] = dict(n, kept_list=r['kept'])
    report['rounds'].append({'board': nxt, 'drc': d2, 'dangling': [], 'cleanup': True})
    return nxt, d2


def cleanup(cfg, cur, d, added, report, tries=5, prefix='routed_clean'):
    """the last tidy-up: duplicate tracks, then every track and via KiCad calls dangling, until none is left (a
    removed via can leave its stub dangling). Kept only when no net gets less connected and no other violation
    rises. Returns (board, drc summary)"""
    from .drc import drc
    removed, dups, best, bd = [], 0, cur, d
    for i in range(tries):
        r = drc(best, cfg.get('project'), kcli(cfg))
        if r is None:
            break
        ids = dangling_ids(r)
        if not ids and i:
            break
        nxt = os.path.join(cfg['out'], '%s_%d.kicad_pcb' % (prefix, i))
        rp = os.path.splitext(nxt)[0] + '.json'
        p = os.path.join(cfg['out'], 'cleanup.json')
        json.dump({'remove': ids, 'dedupe': i == 0, 'report': rp}, open(p, 'w'))
        if os.path.exists(nxt):
            os.remove(nxt)
        subprocess.run([kpy(cfg), os.path.join(HERE, 'cleanup_kicad.py'), best, nxt, p], capture_output=True, text=True)
        if not os.path.exists(nxt):
            log('cleanup: KiCad wrote no board'); break
        copy_project(cfg, nxt)
        d2 = drc_summary(cfg, nxt, added)
        hard = lambda v: sum(n for k, n in v.items() if k not in DANGLING)
        if d2 is None or d2['unconnected_real'] > bd['unconnected_real'] or d2['unconnected'] > bd['unconnected'] or \
                hard(d2['violations']) > hard(bd['violations']) or compare_returns(cfg, best, bd, nxt, d2) > 0:
            log('cleanup: round %d made the board worse (%s), keeping %s' % (i, short(d2) if d2 else 'DRC failed', os.path.basename(best)))
            break
        a = json.load(open(rp)); removed += a['removed']; dups += a['duplicates']
        best, bd = nxt, d2
        if not ids and not a['duplicates']:
            break
    for x in removed:
        log('  cleanup removed: %s %s of %s' % (x['k'], 'at %.3f, %.3f' % (x['x'], x['y']) if x['k'] == 'via' else
                                               '%s %s-%s' % (x['layer'], x['a'], x['b']), x['net']))
    if removed or dups:
        log('after cleanup (%d duplicates, %d dangling removed): %s' % (dups, len(removed), short(bd)))
        report['rounds'].append({'board': best, 'drc': bd, 'dangling': removed, 'cleanup': True})
    return best, bd


def tidy_stats(cfg, board):
    """segments, length, 90 degree corners of a board (straighten.stats), None when it can't be read"""
    from . import boardedit as E
    from .straighten import stats
    try:
        return stats(E._extract(board, cfg))
    except Exception as e:          # the numbers are for the report: never a reason to stop the run
        log('tidy: could not count the tracks of %s: %s' % (os.path.basename(board), e))
        return None


def tidy_report(cfg, cur, report):
    """report['tidy']: before and after the whole tidy-up (cleanup, stubs, straighten), logged in one line"""
    t = report['tidy']
    t['after'] = tidy_stats(cfg, cur)
    t['stubs_removed'] = (report.get('stubs') or {}).get('stubs', 0)
    t['chamfered'] = (report.get('straighten') or {}).get('chamfered', 0)
    b, f = t['before'], t['after']
    if b and f:
        log('tidy: segments %d -> %d, length %.1f -> %.1f mm, 90 degree corners %d -> %d, %d stubs removed, %d corners chamfered' % (
            b['segments'], f['segments'], b['length_mm'], f['length_mm'], b['corners_90'], f['corners_90'],
            t['stubs_removed'], t['chamfered']))


def islands_worse(d, d2):
    """straighten's gate: a net with more unconnected items than before, or a net with a real gap (not zone to zone)
    that had none. Not the count of real gaps: straighter tracks change the zone refill, and KiCad then names a gap
    by other items (pad to pad instead of zone to zone) with the same islands"""
    import collections
    per = lambda x: collections.Counter(u['net'] for u in x.get('raw_unconnected') or [])
    p, p2 = per(d), per(d2)
    return d2['unconnected'] > d['unconnected'] or any(n > p.get(k, 0) for k, n in p2.items()) or \
        bool(set(d2['unconnected_nets']) - set(d['unconnected_nets']))


def trim_pours(cfg, cur, d, added, report):
    """Remove redundant router tracks only if the refilled zone still provides
    their full copper and KiCad reports no regression on any net."""
    from . import boardedit as E
    from .drc import drc, STRICT
    from .stubs import covered_tracks
    nxt = os.path.join(cfg['out'], 'routed_pours.kicad_pcb')
    try:
        # Straightening may rewrite pre-existing unlocked tracks. Never trim
        # a net that arrived with its own routing.
        with open(cfg['board_json']) as f:
            src = json.load(f)
        eligible = {z['net'] for z in src.get('zones', []) if z.get('net')}
        eligible.difference_update(t['net'] for layer in src['shapes'].values() for t in layer if t.get('k') == 'seg')
        if not eligible:
            return cur, d
        facts = E.layout_facts(cur, cfg)
        mine = ours(added)
        eligible.difference_update(E._length_nets(cur, cfg, facts))
        tracks = covered_tracks(facts, (t for t in facts['tracks'] if t['net'] in eligible and mine(t)))
        if not tracks:
            return cur, d
        E.check_paths(cur, nxt)
        copy_project(cfg, nxt)
        E._run('straighten_apply', {'board': cur, 'out': nxt, 'remove': [t['id'] for t in tracks], 'add': []}, cfg)
        if len(covered_tracks(E.layout_facts(nxt, cfg), tracks)) != len(tracks):
            log('keeping tracks whose pour changed during refill')
            return cur, d
        before, after = (drc(path, cfg['project'], kcli(cfg), force=STRICT) for path in (cur, nxt))
        if before is None or after is None:
            log('keeping tracks because strict DRC was unavailable')
            return cur, d
        u0, v0, _, _ = E._drc_counts(before)
        u1, v1, _, _ = E._drc_counts(after)
        if u1 - u0 or v1 - v0:
            log('keeping tracks because DRC got worse after refill')
            return cur, d
        d2 = drc_summary(cfg, nxt, added)
        if d2 is None or islands_worse(d, d2) or compare_returns(cfg, cur, d, nxt, d2) > 0:
            return cur, d
    except (E.EditError, OSError, subprocess.SubprocessError) as exc:
        log('keeping tracks because pour verification failed: %s' % exc)
        return cur, d
    length = sum(math.dist(t['a'], t['b']) for t in tracks)
    report['rounds'].append({'board': nxt, 'drc': d2, 'dangling': [], 'cleanup': True})
    report.setdefault('tidy', {})['covered_mm'] = round(length, 2)
    log('removed %d tracks (%.1f mm) fully covered by their refilled pours' % (len(tracks), length))
    return nxt, d2


def straighten_step(cfg, cur, d, added, report):
    """finish.straighten: fewer, straighter tracks on the cleaned-up board (straighten.py). The router's own locked
    copper (bus stages) is straightened too, the user's locked tracks are not; KiCad's DRC puts back every net that
    got worse. Returns (board, drc summary)"""
    from . import boardedit as E
    from .straighten import options
    nxt = os.path.join(cfg['out'], 'routed_straight.kicad_pcb')
    try:
        r = E.straighten(cur, nxt, cfg=cfg, locked=ours(added), log=log, passes=int(options(cfg).get('passes', 4)))
    except E.EditError as e:
        log('straighten failed, keeping %s: %s' % (os.path.basename(cur), e))
        return cur, d
    if not r['nets_changed']:
        log('straighten: nothing to straighten')
        return cur, d
    copy_project(cfg, nxt)
    d2 = drc_summary(cfg, nxt, added + r['added'])
    if d2 is None or islands_worse(d, d2) or compare_returns(cfg, cur, d, nxt, d2) > 0:
        log('straighten: the board got worse (%s), keeping %s' % (short(d2) if d2 else 'DRC failed', os.path.basename(cur)))
        return cur, d
    added += r['added']
    b, f = r['before'], r['after']
    log('after straighten: %d nets, segments %d -> %d, length %.0f -> %.0f mm, %d corners chamfered (%d nets put back by DRC): %s' % (
        r['nets_changed'], b['segments'], f['segments'], b['length_mm'], f['length_mm'], r['chamfered'], len(r['kept_back']), short(d2)))
    report['straighten'] = {k: r[k] for k in ('before', 'after', 'nets_changed', 'kept_back', 'chamfered')}
    report['rounds'].append({'board': nxt, 'drc': d2, 'dangling': [], 'straighten': True})
    return nxt, d2


# the violations new copper can cause (a refill that leaves a sliver elsewhere, silk or library warnings are no
# reason to throw away a trial that closed a net)
COPPER = ('clearance', 'shorting_items', 'hole_clearance', 'hole_to_hole', 'copper_edge_clearance', 'tracks_crossing',
          'via_diameter', 'drill_out_of_range', 'track_width', 'annular_width')


def tidy_may_help(d, d2):
    """a trial that leaves fewer real unconnected items (or as many and fewer in all: a zone piece joined) and no
    new copper violation, held back only by the dangling ends it added"""
    if d2 is None:
        return False
    hard = lambda v: sum(n for k, n in v.items() if k in COPPER)
    dang = lambda v: sum(n for k, n in v.items() if k.endswith('_dangling'))
    tot = lambda v: v.get('unconnected', v['unconnected_real'])
    closed = d2['unconnected_real'] < d['unconnected_real'] or \
        (d2['unconnected_real'] == d['unconnected_real'] and tot(d2) < tot(d))
    return closed and hard(d2['violations']) <= hard(d['violations']) and dang(d2['violations']) > dang(d['violations'])


def plain_better(d, d2, strict=False):
    """a plain pass is kept when the unconnected count drops by more than the dangling ends it adds, and no other
    violation (clearance, short, ...) rises. Real items count first; a zone piece joined to its net (all
    unconnected items) counts when the real ones stay as they were. strict (a trial with rips): the real count
    must drop, or stay with a zone piece joined and no more dangling ends. A rip that closes one net and opens
    another is a trade, and fewer dangling ends (the rip takes them along) would keep it. The real count holds the
    zone-to-zone items too (drc.counts), so a trial that closes a pad but splits a pour is a trade as well"""
    if d2 is None:
        return False
    hard = lambda v: sum(n for k, n in v.items() if k in COPPER)
    dang = lambda v: sum(n for k, n in v.items() if k.endswith('_dangling'))
    tot = lambda v: v.get('unconnected', v['unconnected_real'])
    if strict and d2['unconnected_real'] >= d['unconnected_real']:
        # no net closed: kept only for a zone piece joined with nothing else worse (no trade: the real
        # count, the dangling ends and the copper violations stay as they were)
        return d2['unconnected_real'] == d['unconnected_real'] and tot(d2) < tot(d) and \
            dang(d2['violations']) <= dang(d['violations']) and hard(d2['violations']) <= hard(d['violations'])
    if hard(d2['violations']) > hard(d['violations']) or d2['unconnected_real'] > d['unconnected_real']:
        return False
    if d2['unconnected_real'] < d['unconnected_real']:
        return d2['unconnected_real'] + dang(d2['violations']) < d['unconnected_real'] + dang(d['violations'])
    return tot(d2) + dang(d2['violations']) < tot(d) + dang(d['violations'])


def drc_summary(cfg, board, added=None):
    """KiCad DRC of board; with added (the items we wrote, from apply) the violations are split into ours
    (by stage) and pre-existing"""
    from .drc import drc, attribute, counts
    d = drc(board, cfg.get('project'), kcli(cfg))
    if d is None:
        return None
    out = dict(counts(d), violations=d['violations'], raw_unconnected=d['unconnected'])
    if added is not None:
        out.update(attribute(d['items'], added, set(out['unconnected_nets'])))
    return out


def routable(d):
    """the unconnected items the finish rounds and the plain pass route pair by pair (a pad, track or via end);
    the zone-to-zone ones (pours of one net nothing joins) are left to the island pass"""
    return d['unconnected_real'] - d.get('unconnected_zone', 0)


def fingerprint(cfg):
    """first key of the stage chain: everything a stage result depends on besides the stage dicts themselves:
    the board, the project file (netclasses, rules), the compiled config less the stages, and the code"""
    h = hashlib.sha1(open(cfg['board'], 'rb').read())
    if cfg.get('project') and os.path.exists(cfg['project']):
        h.update(open(cfg['project'], 'rb').read())
    glob = {k: v for k, v in cfg.items() if k not in ('stages', 'board_json', 'out', 'board', 'project')}
    h.update(json.dumps(glob, sort_keys=True, default=str).encode())
    h.update(code_hash().encode())
    return h.hexdigest()


def code_hash():
    h = hashlib.sha1()
    for f in sorted(os.listdir(HERE)):
        if f.endswith('.py'):
            h.update(f.encode()); h.update(open(os.path.join(HERE, f), 'rb').read())
    return h.hexdigest()


def fix_courtyards(cfg, base):
    """moves that pull apart the parts whose courtyards overlap on the input board (see courtyard.py); they join
    cfg['moves']"""
    if not cfg.get('fix_courtyards', True) or not (base.get('drc') or {}).get('courtyards_overlap'):
        return []
    from . import courtyard
    prs = base.get('courtyard_pairs')
    if prs is None:
        from .drc import drc
        d = drc(cfg['board'], cfg.get('project'), kcli(cfg))
        prs = courtyard.pairs(d['items']) if d else []
    taken = {m['ref'] for m in cfg.get('moves', [])}
    prs = [p for p in prs if not set(p) & taken]
    from .rules import Rules
    R = Rules(cfg['project'])
    from .layoutrules import settings
    S = settings(cfg) or {}
    gap = (S.get('courtyard') or {}).get('min_gap') or 0.0
    mv = courtyard.moves(copy.deepcopy(base), prs, clearance=R.min_clearance, max_move=2.0, clear=R.clearance, gap=gap)
    for m in mv:
        log('courtyards: %s moved by (%.2f, %.2f)%s, clear of %s' % (
            m['ref'], m['dx'], m['dy'], ', turned %d deg' % m['rot'] if m['rot'] else '',
            ', '.join(r for p in prs if m['ref'] in p for r in p if r != m['ref'])))
    left = [p for p in prs if not any(m['ref'] in p for m in mv)]
    for p in left:
        log('courtyards: %s and %s overlap and neither can move clear (locked, already routed, or no room)' % tuple(p[:2]))
    cfg['moves'] = list(cfg.get('moves', [])) + mv
    return mv


def run(cfg, a):
    # Spawn starts workers on demand. Shutdown also runs for early returns and SystemExit.
    limit = min(a.jobs, 61) if os.name == 'nt' else a.jobs
    with ProcessPoolExecutor(max_workers=max(1, limit), mp_context=mp.get_context('spawn')) as pool:
        token = _WORKERS.set(pool)
        _SCEN.clear()
        try:
            return _run(cfg, a)
        finally:
            _WORKERS.reset(token)
            _SCEN.clear()


def _run(cfg, a):
    from .config import compile_config, check_config, implicit_local
    from .native import backend
    log('search kernels: %s' % backend())
    if implicit_local(cfg):
        log('note: ' + implicit_local(cfg))
    base = extract(cfg)
    probs = check_config(cfg, base)
    for lvl, msg in probs:
        log('config %s: %s' % (lvl, msg))
    if any(l == 'error' for l, m in probs):
        sys.exit('fix the config first (pcb-router check)')
    cfg = dict(compile_config(cfg, base), board_json=cfg['board_json'])
    cy_moves = fix_courtyards(cfg, base)
    from .ripup import resolve
    resolve(cfg, cfg['board_json'], log)        # rip_existing.flagged: the checks run once, on the board as it is
    json.dump({k: v for k, v in cfg.items() if k != 'board_json'}, open(os.path.join(cfg['out'], 'compiled.json'), 'w'), indent=1)
    want = a.stages.split(',') if a.stages else None
    results = []
    # a stage result is reused only for the same board, the same stage config and the same earlier stages
    key = fingerprint(cfg)
    reused = []; stale = False
    for st in cfg['stages']:
        key = hashlib.sha1((key + json.dumps(st, sort_keys=True, default=str)).encode()).hexdigest()
        p = os.path.join(cfg['out'], st['name'] + '.json')
        if os.path.exists(p) and not a.redo and (want is None or st['name'] not in want):
            old = json.load(open(p))
            if old.get('key') == key or getattr(a, 'reuse_stages', False) or getattr(a, 'resume', False):
                # after one stage was kept over a change, the chain carries its old key: the later ones match it
                # but were made before the change too
                stale = stale or old.get('key') != key
                log('stage %s: loaded (%s)' % (st['name'], 'same board, project, config and code' if not stale
                                                 else '--reuse-stages/--resume: the code or config changed since'))
                key = old.get('key', key)
                results.append(old); reused.append(st['name']); continue
            log('stage %s: the board, project, config or code changed since %s, routing it again' % (st['name'], p))
        if want is not None and st['name'] not in want:
            break
        best = run_stage(cfg, st, results, a.jobs)
        best['key'] = key
        results.append(best)
        legalize_results(cfg, results, [len(results) - 1], st['name'])
        json.dump(best, open(p, 'w'))
        check_render(cfg, results, st['name'])
    # the gate: nothing that fails the exact check is written (results loaded from disk, parts moved by later stages)
    if legalize_results(cfg, results, range(len(results)), 'stages'):
        for r in results:
            json.dump(r, open(os.path.join(cfg['out'], r['stage'] + '.json'), 'w'))
    errs = check_render(cfg, results, 'stages')
    json.dump(assigns_of(results), open(os.path.join(cfg['out'], 'assign.json'), 'w'), indent=1)
    # the finish phase keeps a checkpoint after each step (finish_state.json). It is picked up again when the
    # stages and the code are the same (a crash, a stop), or with --resume whatever changed (a fix in the finish code)
    ck = os.path.join(cfg['out'], 'finish_state.json')
    fkey = hashlib.sha1((key + json.dumps(cfg.get('finish', {}), sort_keys=True, default=str)).encode()).hexdigest()
    state = None
    if os.path.exists(ck) and not a.redo and not a.no_finish:
        state = json.load(open(ck))
        if state.get('stage_keys') != [r.get('key') for r in results]:
            log('finish: checkpoint %s is from other stage results, starting the finish over' % ck)
            state = None
        elif state.get('key') != fkey and not getattr(a, 'resume', False):
            log('finish: checkpoint %s is from another config or code, starting the finish over (--resume continues it)' % ck)
            state = None
        elif not os.path.exists(state['cur']):
            log('finish: the checkpoint board %s is gone, starting the finish over' % state['cur'])
            state = None
    stage_keys = [r.get('key') for r in results]
    step, k0 = 'start', 1

    def checkpoint(step, k):
        tmp = ck + '.tmp'
        json.dump({'key': fkey, 'stage_keys': stage_keys, 'step': step, 'k': k, 'cur': cur, 'd': d, 'added': added,
                   'fixed': fixed, 'report': report, 'plained': plained}, open(tmp, 'w'))
        os.replace(tmp, ck)
    if state:
        cur, d, added, fixed, report, plained = (state[x] for x in ('cur', 'd', 'added', 'fixed', 'report', 'plained'))
        step, k0 = state['step'], state['k'] + 1
        log('finish: resuming after %s (%s) from %s: %s' % (
            step, 'round %d' % state['k'] if step == 'round' else 'rounds done', os.path.basename(cur), short(d) if d else 'no DRC'))
    if not state:
        cur = os.path.join(cfg['out'], 'routed_0.kicad_pcb')
        ap = apply(cfg, results, cfg['board'], cur)
        added = list(ap['added'])
        copy_project(cfg, cur)
        report = {'board': cfg['board'], 'drc_before': base.get('drc'), 'unconnected_before': len(base.get('unconnected', [])),
                  'stages': [summary(r) for r in results], 'rounds': [], 'reused': reused, 'exact_written': len(errs),
                  'courtyard_moves': cy_moves,
                  'input_board': cfg.get('input_board', cfg['board']),
                  'working_copy': {k: PREP.get(k, []) for k in ('zones', 'dropped_vias', 'close_vias_kept', 'errors')} if PREP else None}
        for z in (report['working_copy'] or {}).get('zones', []):
            z.pop('filled', None)
        d = drc_summary(cfg, cur, added); report['rounds'].append({'board': cur, 'drc': d, 'dangling': ap['dangling']})
        log('after stages: %s' % short(d))
        # nets a finish round's hotspot map found walled in for good: not tried again. (A stage's verdict doesn't
        # count: the finish rounds may use more layers and vias, and may rip the stages' locked copper.)
        fixed = {}
        plained = None
    rounds = cfg.get('finish', {}).get('rounds', 3) if not a.no_finish else 0
    plain = cfg.get('finish', {}).get('plain_pass', True)
    for k in range(k0, rounds + 1):
        if step != 'start' and step != 'round':
            break
        if d is None or routable(d) == 0:
            break               # zone-to-zone items only: the plain pass after the rounds (its island pass) has them
        excl = set(finish_excluded(cfg, d['unconnected_nets']))
        if not set(d['unconnected_nets']) - set(fixed) - excl:
            log('finish: only nets left that are walled in for good or left out by finish.nets.exclude: %s' % ', '.join(
                n.split('/')[-1] for n in sorted(set(fixed) | excl)))
            break
        c2 = dict(cfg, board=cur, board_json=os.path.join(cfg['out'], 'board_%d.json' % k), stages=[finish_stage(cfg)],
                  rip=[], moves=[], groups=[])
        extract(c2, drc_known=d)
        st = dict(c2['stages'][0], name='finish_%d' % k)
        if fixed:
            sel = dict(st['nets']); sel['exclude'] = list(sel.get('exclude', [])) + ['^' + re.escape(n) + '$' for n in fixed]
            st['nets'] = sel
        c2['stages'] = [st]
        best = run_stage(c2, st, [], a.jobs)
        legalize_results(c2, [best], [0], st['name'])
        json.dump(best, open(os.path.join(cfg['out'], st['name'] + '.json'), 'w'))
        report['exact_written'] += len(check_render(c2, [best], st['name']))
        nxt = os.path.join(cfg['out'], 'routed_%d.kicad_pcb' % k)
        added0 = list(added)            # restored when the round is discarded
        plained0 = plained
        ap = apply(c2, [best], cur, nxt, added)
        added += ap['added']
        copy_project(cfg, nxt)
        d2 = drc_summary(cfg, nxt, added)
        report['stages'].append(summary(best)); report['rounds'].append({'board': nxt, 'drc': d2, 'dangling': ap['dangling']})
        log('after %s: %s' % (st['name'], short(d2)))
        for f in best.get('fixed', []):
            if not f.get('pad'):        # a whole signal net; a walled-in power pad doesn't stop its net
                fixed[f['net']] = f
        nround = len(report['rounds'])
        if plain and d2 is not None and d2['unconnected']:
            # nets that route alone now are routed now, not left to lose the next round's negotiation again.
            # The round and its plain pass are one unit: the board before the round had its plain pass too.
            nxt, d2 = plain_pass(cfg, a, nxt, d2, added, report, tag='%d_' % k); plained = nxt
        if not round_better(d2, d, cfg, cur, nxt):
            # never worse: the board before this round stays the result
            log('no progress in %s (with its plain pass: %s), keeping %s and stopping the finish rounds' % (
                st['name'], short(d2) if d2 else 'DRC failed', os.path.basename(cur)))
            for r in report['rounds'][nround - 1:]:
                r['discarded'] = True
            added[:] = added0           # the copper of the discarded boards is not on the kept one
            plained = plained0          # the kept board had its plain pass with its own round (routed_0 had none)
            break
        cur, d = nxt, d2
        if rounds:
            checkpoint('round', k)
    report['fixed'] = list(fixed.values())
    if step in ('start', 'round') and rounds:
        checkpoint('rounds', rounds)
    if step in ('start', 'round', 'rounds'):
        if rounds and d is not None and d['unconnected'] and plain and plained != cur:
            cur, d = plain_pass(cfg, a, cur, d, added, report)
        if rounds:
            checkpoint('plain', rounds)
    # the tidy-up (finish.tidy, default on; --no-tidy): stubs, then straighter tracks with 45 degree corners
    tidy = cfg.get('finish', {}).get('tidy', True) is not False
    if tidy and step not in ('cleanup', 'straighten') and d is not None:
        report['tidy'] = {'before': tidy_stats(cfg, cur)}
    if step not in ('cleanup', 'straighten') and d is not None and cfg.get('finish', {}).get('cleanup', True):
        cur, d = cleanup(cfg, cur, d, added, report)
        if tidy and cfg.get('finish', {}).get('stubs', True) is not False:
            cur, d = tidy_stubs(cfg, cur, d, added, report)
        if rounds:
            checkpoint('cleanup', rounds)
    if tidy and step != 'straighten' and d is not None and cfg.get('finish', {}).get('straighten', True) is not False:
        cur, d = straighten_step(cfg, cur, d, added, report)
        stubs = cfg.get('finish', {}).get('stubs', True)
        if stubs is not False and (not isinstance(stubs, dict) or stubs.get('pour', True)):
            cur, d = trim_pours(cfg, cur, d, added, report)
        if rounds:
            checkpoint('straighten', rounds)
    if report.get('tidy', {}).get('before'):
        tidy_report(cfg, cur, report)
    final = os.path.join(cfg['out'], 'routed.kicad_pcb')
    shutil.copy(cur, final); copy_project(cfg, final)
    try:        # saved with its zones filled: fabrication plots the stored fill, not KiCad's refill
        from .boardedit import fill_zones
        fill_zones(final, cfg=cfg)
    except Exception as e:
        log('warning: could not refill the zones of %s (%s): refill them in KiCad (B) before plotting' % (final, e))
    report['final'] = final
    from .quality import gate
    from .drc import STRICT, drc as kdrc, ignored
    gcfg = cfg.get('drc_gate', {})
    strict = None
    if gcfg is not False and (gcfg or {}).get('strict', True) and d is not None:
        strict = kdrc(final, cfg.get('project'), kcli(cfg), force=STRICT)      # the checks the project ignores, on
    from .drc import LAST_ERROR
    report['gate'] = gate(d, cfg, strict, ignored(cfg.get('project') or ''), strict_error=LAST_ERROR)
    if report['gate']:
        g = report['gate']
        log('DRC gate %s%s%s' % ('passed' if g['passed'] else 'FAILED: ' + '; '.join(g['failures']),
                                 '; open: ' + '; '.join(g['open']) if g['open'] and g['passed'] else '',
                                 '' if g['passed'] else ' (exit code %d; drc_gate in route.json)' % g['exit_code']))
    report['diagnosis'] = []
    if d is not None and d['unconnected_nets'] and cfg.get('diagnose', True):
        log('diagnosing %d unconnected nets' % len(d['unconnected_nets']))
        from .diagnose import diagnose
        c2 = dict(cfg, board=cur, board_json=os.path.join(cfg['out'], 'board_final.json'), stages=[finish_stage(cfg)],
                  rip=[], moves=[], groups=[])
        try:
            extract(c2)
            report['diagnosis'] = diagnose(c2, dict(c2['stages'][0], name='diagnose'), d['unconnected_nets'],
                                           os.path.join(cfg['out'], 'diagnosis'), input_board_json=cfg['board_json'])
        except Exception as e:          # the diagnosis must never cost the result
            log('diagnosis failed: %r' % e)
    for r in report['rounds']:
        if r.get('drc'):
            r['drc'] = {k: v for k, v in r['drc'].items() if k != 'raw_unconnected'}
    json.dump(report, open(os.path.join(cfg['out'], 'report.json'), 'w'), indent=1)
    open(os.path.join(cfg['out'], 'report.md'), 'w').write(report_md(report))
    log('done: %s  (%s)' % (final, short(d)))
    from .summary import finish_summary     # pin swaps, part moves, ours vs pre-existing: last, and atop report.md
    finish_summary(cfg, report, log)
    if report['gate'] and not report['gate']['passed'] and report['gate']['exit_code']:
        sys.exit(report['gate']['exit_code'])


def diagnose_cmd(cfg, a):
    from .config import compile_config
    from .diagnose import diagnose
    cfg = dict(compile_config(cfg, extract(cfg)), board_json=cfg['board_json'])
    board = os.path.abspath(a.board)
    d = drc_summary(cfg, board)
    if d is None or not d['unconnected_nets']:
        print('nothing unconnected' if d else 'DRC failed'); return
    c2 = dict(cfg, board=board, board_json=os.path.join(cfg['out'], 'board_diag.json'), stages=[finish_stage(cfg)], rip=[], moves=[], groups=[])
    extract(c2)
    res = diagnose(c2, dict(c2['stages'][0], name='diagnose'), d['unconnected_nets'], os.path.join(cfg['out'], 'diagnosis'),
                   input_board_json=cfg['board_json'])
    json.dump(res, open(os.path.join(cfg['out'], 'diagnosis.json'), 'w'), indent=1)
    for x in res:
        print('%-24s %-10s %s' % (x['net'].split('/')[-1], x['reason'], x['detail']))


def summary(r):
    swaps = sum(len(a['map']) for a in r.get('assign', {}).values())
    return {'stage': r['stage'], 'nets': len(r['nets']), 'failed': r['failed'], 'conflicts': r['conflicts'], 'vias': r['nvias'],
            'length_mm': round(r['length'], 1), 'swap_nets': swaps, 'moves': r.get('moves', []),
            'ripped_items': sum(len(x.get('items', [])) for x in r.get('auto_rip', [])),
            'ripped_for': sorted({w for x in r.get('auto_rip', []) for w in x.get('why', [])}),
            'legalized': r.get('legalized', {}), 'hotspots': r.get('hotspots', []), 'fixed': r.get('fixed', []),
            'pairs_failed': r.get('pairs_failed', []), 'pairs_crossover': r.get('pairs_crossover', [])}


def short(d):
    if d is None:
        return 'DRC failed'
    v = d['violations']
    keep = {k: n for k, n in v.items() if not k.startswith(('silk', 'lib_', 'text_'))}
    return 'unconnected %d (%d zone-to-zone), violations %s' % (d['unconnected'], d.get('unconnected_zone', 0), keep)


def working_copy_md(rep):
    w = rep.get('working_copy') or {}
    if not (w.get('zones') or w.get('dropped_vias') or w.get('close_vias_kept') or w.get('errors')):
        return []
    L = ['## Working copy of the input board', '', 'Input: `%s`' % rep.get('input_board', ''), '']
    for z in w.get('zones', []):
        L.append('- zone %s on %s, priority %d: %.1f mm2 filled in %d piece%s' % (
            z['net'], z['layer'], z['priority'], z['filled_mm2'], z['islands'], '' if z['islands'] == 1 else 's'))
    for v in w.get('dropped_vias', []):
        L.append('- dropped a %s via at %.3f, %.3f: closer than hole-to-hole to another of its net%s' % (
            v['net'], v['x'], v['y'], '' if v.get('zone') is None else ', inside new zone %d' % v['zone']))
    for v in w.get('close_vias_kept', []):
        L.append('- kept two %s vias at %.3f, %.3f and %.3f, %.3f closer than hole-to-hole (both have tracks)' % (
            v['net'], v['a'][0], v['a'][1], v['b'][0], v['b'][1]))
    for e in w.get('errors', []):
        L.append('- not built: ' + e)
    return L + ['']


def pairs_md(rep):
    """the pairs a stage could not route together (each routed as two single nets): the last reason per pair;
    and the pairs routed with a via crossover (pair_crossover)"""
    why = {}; cross = {}
    for s in rep.get('stages', []):
        for f in s.get('pairs_failed', []):
            why[tuple(f['pair'])] = (s['stage'], f['why'])
        for p in s.get('pairs_crossover', []):
            cross[tuple(p)] = s['stage']
            why.pop(tuple(p), None)
    L = []
    if cross:
        L += ['', '## Differential pairs with a via crossover', '',
              'P and N swap sides between the ends of these pairs, so they cross over at a layer change (`pair_crossover`): '
              'each net takes a via there, with a short stretch that is not side by side. Check it against the link\'s skew budget.', '']
        for (P, N), stg in sorted(cross.items()):
            L.append('- %s / %s (%s)' % (P.split('/')[-1], N.split('/')[-1], stg))
    if not why:
        return L
    L += ['', '## Differential pairs routed as two nets', '',
          'Warning: these pairs were not routed side by side, so their tracks are uncoupled and their lengths may differ '
          '(the skew per pair is in "Layout rules", Diff pairs). Route them by hand if the interface needs a coupled pair.', '']
    for (P, N), (stg, w) in sorted(why.items()):
        L.append('- %s / %s: %s (%s)' % (P.split('/')[-1], N.split('/')[-1], w, stg) +
                 ('. Swap P and N at one end, set `pair_crossover: true` for a via crossover, or route one by hand'
                  if w == 'P and N swap sides between the ends' else ''))
    return L


def report_md(rep):
    L = ['# pcb-router report', '', 'Board: `%s`' % rep['board'], 'Result: `%s`' % rep['final'], '',
         'Unconnected before: %d' % rep['unconnected_before'], ''] + working_copy_md(rep) + ['## Stages', '',
         '| stage | nets | failed | overlaps | vias | length mm | swapped nets | moved parts | ripped items |', '|---|---|---|---|---|---|---|---|---|']
    for s in rep['stages']:
        L.append('| %s | %d | %s | %d | %d | %.0f | %d | %s | %d |' % (
            s['stage'], s['nets'], ', '.join(n.split('/')[-1] for n in s['failed']) or '0', s['conflicts'], s['vias'], s['length_mm'],
            s['swap_nets'], ', '.join('%s (%.2f, %.2f%s)' % (m['ref'], m['dx'], m['dy'], ', %d deg' % m['rot'] if m.get('rot') else '') for m in s['moves']) or '-', s['ripped_items']))
    if rep.get('reused'):
        L += ['', 'Reused from an earlier run (same board, project, config and code): ' + ', '.join(rep['reused'])]
    lg = [(s['stage'], s['legalized']) for s in rep['stages'] if s.get('legalized', {}).get('dropped') or s.get('legalized', {}).get('nudged')]
    if lg:
        L += ['', '## Legalized (exact check before writing)', '']
        for name, x in lg:
            L.append('- %s: moved %d vias; dropped %s' % (name, len(x.get('nudged', [])), ', '.join(
                '%s (%s)' % (d['net'].split('/')[-1], d['rule']) for d in x.get('dropped', [])) or 'nothing'))
    L += ['', 'Exact-check violations written: %d' % rep.get('exact_written', 0)]
    L += pairs_md(rep)
    t = rep.get('tidy')
    if t and t.get('before') and t.get('after'):
        b, f = t['before'], t['after']
        L += ['', '## Tidy-up', '', '| | before | after |', '|---|---|---|',
              '| segments | %d | %d |' % (b['segments'], f['segments']),
              '| track length (mm) | %.1f | %.1f |' % (b['length_mm'], f['length_mm']),
              '| 90 degree corners | %d | %d |' % (b['corners_90'], f['corners_90']),
              '| shorter than 0.1 mm | %d | %d |' % (b['shorter_than_0.1mm'], f['shorter_than_0.1mm']),
              '', '%d stubs removed, %d corners chamfered.' % (t.get('stubs_removed', 0), t.get('chamfered', 0))]
    st = rep.get('straighten')
    if st:
        b, f = st['before'], st['after']
        L += ['', '## Straightened', '',
              '%d nets: segments %d -> %d, shorter than 0.1 mm %d -> %d, length %.0f -> %.0f mm, vias %d -> %d%s' % (
                  st['nets_changed'], b['segments'], f['segments'], b['shorter_than_0.1mm'], f['shorter_than_0.1mm'],
                  b['length_mm'], f['length_mm'], b['vias'], f['vias'],
                  '; put back by DRC: ' + ', '.join(sorted(n.split('/')[-1] for n in st['kept_back'])) if st['kept_back'] else '')]
    st = rep.get('stubs')
    if st:
        L += ['', '## Track stubs', '', '%d stubs removed (tracks that ended in a pour or nowhere), %d ends extended to a pad '
              'centre, %d short pieces removed, %d joints merged.' % (st['stubs'], st['snapped'], st['short'], st['merged'])]
        L += ['- kept %s %s %s-%s: %s' % (x['net'], x['layer'], x['a'], x['b'], x['why']) for x in st['kept_list']]
    g = rep.get('gate')
    if g:
        L += ['', '## DRC gate', '', 'Passed.' if g['passed'] else 'FAILED (exit code %d):' % g['exit_code']]
        L += ['- ' + x for x in g['failures']]
        if g['open'] and g['passed']:
            L.append('Left open (fails the gate with drc_gate.unconnected): ' + '; '.join(g['open']))
        if g.get('ignored') and 'strict' in g:
            L.append('The project turns these KiCad checks off: %s. The gate ran them anyway (strict profile): %s.' % (
                ', '.join(g['ignored']), ', '.join('%s %d' % (k, g.get('strict', {}).get(k, 0)) for k in g['ignored']
                                                   if k in STRICT_NAMES) or 'none of them in the strict profile'))
    L += ['', '## KiCad DRC per round', '']
    for r in rep['rounds']:
        L.append('- `%s`: %s%s' % (os.path.basename(r['board']), short(r['drc']), ' (worse, discarded)' if r.get('discarded') else ''))
        if r['drc'] and 'ours' in r['drc']:
            L.append('  - ours: %s; pre-existing: %s%s' % (
                ', '.join('%s %d' % kv for kv in sorted(r['drc']['ours'].items())) or '0',
                ', '.join('%s %d' % kv for kv in sorted(r['drc']['pre'].items())) or '0',
                '; open ends of nets still unconnected (kept for the next pass): %d' % r['drc']['open_ends']
                if r['drc'].get('open_ends') else ''))
            for stg, c in sorted(r['drc'].get('ours_by_stage', {}).items()):
                L.append('    - %s: %s' % (stg, ', '.join('%s %d' % kv for kv in sorted(c.items()))))
        if r.get('dangling'):
            L.append('  - dangling after the refill, removed: %d (pads back to the finish list: %s)' % (
                len(r['dangling']), ', '.join(sorted({p for x in r['dangling'] for p in x.get('pads', [])})[:30]) or '-'))
        if r['drc'] and r['drc']['unconnected_nets']:
            L.append('  - still unconnected: ' + ', '.join(n.split('/')[-1] for n in r['drc']['unconnected_nets'][:40]))
        if r['drc'] and r['drc'].get('zone_open_nets'):
            L.append('  - pours not joined (zone to zone): ' + ', '.join(n.split('/')[-1] for n in r['drc']['zone_open_nets']))
    hs = [(s['stage'], h) for s in rep['stages'] for h in s.get('hotspots', [])]
    if hs:
        L += ['', '## Hot spots', '', 'Where failed nets failed and what was in the way (last hotspot map of each stage):', '',
              '| stage | at (mm) | size (mm) | vias | nets | in the way | cut: must cross / room |', '|---|---|---|---|---|---|---|']
        for name, h in hs:
            c = h.get('cut')
            L.append('| %s | %.1f, %.1f | %.1f x %.1f | %d | %s | %s | %s |' % (
                name, h['center'][0], h['center'][1], h['size'][0], h['size'][1], h['vias'], ', '.join(n.split('/')[-1] for n in h['nets']),
                ', '.join('%d %s' % (v, k) for k, v in sorted(h['blockers'].items())) + (' (%s)' % ', '.join(h['parts']) if h['parts'] else ''),
                ('%d / %d%s' % (c['demand'], c['room'], ' **over**' if c['demand'] > c['room'] else '')) if c else '-'))
    if rep.get('fixed'):
        L += ['', '## Walled in (not tried again)', '']
        for f in rep['fixed']:
            L.append('- %s (%s): %s' % (f['net'].split('/')[-1], f['kind'], f['detail']))
    from .summary import kept_round
    zo = (kept_round(rep) or {}).get('zone_opens') or []
    if rep.get('diagnosis') or zo:
        L += ['', '## Not finished', '']
    if zo:
        L += ['Pours of one net that nothing joins: KiCad still reports them zone to zone after the refill. The finish '
              'tried a via where they overlap on different layers and a track between them. Join them in KiCad: a via '
              'or a track from one pour to the other, or one zone over both areas.', '']
        L += ['- %s: %s' % (u['net'].split('/')[-1] or u['net'], ' - '.join(u['zones'])) for u in zo] + ['']
    if rep.get('diagnosis'):
        L += ['Each net was tried again on the final board: alone, then without loose copper of other nets, '
              'then without small parts. The first step that gets it through names the reason.', '']
        for x in rep['diagnosis']:
            L += ['### %s: %s' % (x['net'].split('/')[-1] or x['net'], x['reason']), '', x['detail'], '']
            if x.get('image'):
                L += ['![%s](%s)' % (x['reason'], os.path.relpath(x['image'], os.path.dirname(rep['final']))), '']
    return '\n'.join(L) + '\n'


def detect_cmd(a):
    from . import detect
    cfg = {'board': os.path.abspath(a.board), 'out': a.out or os.path.join(os.path.dirname(os.path.abspath(a.board)), 'route-out')}
    if getattr(a, 'kicad_python', None):
        cfg['kicad_python'] = a.kicad_python
    cfg.setdefault('project', os.path.splitext(cfg['board'])[0] + '.kicad_pro')
    os.makedirs(cfg['out'], exist_ok=True); cfg['board_json'] = os.path.join(cfg['out'], 'board.json'); cfg['drc'] = False
    b = extract(cfg)
    if a.cmd == 'detect':
        if a.json:
            json.dump(detect.facts(b), open(a.json, 'w'), indent=1); print('wrote', a.json); return
        for x in detect.bgas(b):
            print('BGA %-6s pitch %.2f  %dx%d  %s signal pins per ring %s  -> %s' % (
                x['ref'], x['pitch'], x['cols'], x['rows'], ('family %s ' % x['family']) if x.get('family') else '',
                x['signal_pins_per_ring'],
                'needs escape (via in pad)' if x['needs_escape'] and x['escape']['via_in_pad'] else
                'needs escape (dogbone)' if x['needs_escape'] else 'outer ring only'))
        for x in detect.buses(b):
            print('bus %s <-> %s: %d nets' % (x['a'], x['b'], len(x['nets'])))
        for x in detect.bgas(b):
            bk = detect.banks(b, x['ref'])
            if bk:
                print('banks %s: %s' % (x['ref'], {k: len(v) for k, v in bk.items()}))
        return
    p = detect.plan(b, a.inner.split(',') if a.inner else None)
    p = dict({'board': os.path.relpath(cfg['board'], os.path.dirname(os.path.abspath(a.o))),
              'project': os.path.relpath(cfg['project'], os.path.dirname(os.path.abspath(a.o))), 'out': 'route-out'}, **p)
    json.dump(p, open(a.o, 'w'), indent=2)
    print('wrote', a.o, '- check the flexible pins (fixed pins, allow rules) and the layers, then: pcb-router check', a.o)
    nflex = sum(len(v.get('flexible', [])) for v in p.get('parts', {}).values())
    if nflex:
        print('note: %d pin group%s marked flexible: the router may swap those FPGA pins, and the new pin map '
              '(route-out/assign.json) must then go into your constraints and schematic. Remove "flexible" to keep '
              'every pin where it is.' % (nflex, ' is' if nflex == 1 else 's are'))
    from .config import implicit_local
    if implicit_local(p):
        print('note: ' + implicit_local(p))


def reproducible():
    """a run gives the same result on every machine and every time: Python salts string hashes per process, so
    the order of a set of net or pad names (and every tie broken by it) changed from run to run and from worker
    to worker. The run restarts itself once with a fixed salt; the workers it spawns inherit it."""
    if os.environ.get('PYTHONHASHSEED') == '0' or os.environ.get('PCB_ROUTER_NO_REEXEC'):
        return
    os.environ['PYTHONHASHSEED'] = '0'
    sys.stdout.flush(); sys.stderr.flush()
    try:
        os.execv(sys.executable, [sys.executable, '-m', 'pcbroute'] + sys.argv[1:])
    except OSError as e:            # no exec here (an embedded interpreter): run on, unpinned
        log('could not restart with a fixed hash seed (%s): results may vary from run to run' % e)


def main():
    argv = sys.argv[1:]
    if argv and argv[0].endswith('.json'):
        argv = ['run'] + argv
    if argv[:1] == ['run']:
        reproducible()
    ap = argparse.ArgumentParser(prog='pcb-router')
    try:
        from importlib.metadata import version
        ver = version('pcb-router')
    except Exception:
        ver = 'unknown (not installed)'
    import importlib.util
    nat = 'native' if importlib.util.find_spec('pcbroute_native') else 'numba'
    ap.add_argument('--version', action='version', version='pcb-router %s (search kernels: %s)' % (ver, nat))
    sub = ap.add_subparsers(dest='cmd', required=True)
    from . import cli_extra                 # docs, mcp: not routing commands
    cli_extra.add_parsers(sub)
    for c in ('detect', 'plan'):
        s = sub.add_parser(c); s.add_argument('board'); s.add_argument('--out')
        if c == 'plan':
            s.add_argument('-o', default='route.json'); s.add_argument('--inner', help='inner signal layers, e.g. In2.Cu,In5.Cu')
        else:
            s.add_argument('--json', help='write the board facts (BGAs, banks with pins and nets, buses) as JSON')
    for c in ('check', 'explain'):
        s = sub.add_parser(c); s.add_argument('config')
    s = sub.add_parser('zones', help="the working copy alone (the config's zones, the input cleanup): DRC, PNG")
    s.add_argument('config')
    s = sub.add_parser('diagnose', help='why are nets still unconnected on a routed board')
    s.add_argument('config'); s.add_argument('board')
    for c in ('run', 'apply'):
        s = sub.add_parser(c); s.add_argument('config')
        s.add_argument('--stages'); s.add_argument('--redo', action='store_true'); s.add_argument('--no-finish', action='store_true')
        s.add_argument('--no-tidy', action='store_true',
                       help='skip the tidy-up at the end (stubs, straighter tracks, 45 degree corners): finish.tidy false')
        s.add_argument('--resume', action='store_true',
                       help='continue the finish phase from its last checkpoint (finish_state.json) and keep the stage '
                            'results, even when the code or config changed since: to try a fix in the finish code')
        s.add_argument('--reuse-stages', action='store_true',
                       help='use the stage results in <out> even when the code or config changed since (for trying a change of the finish rounds quickly)')
        s.add_argument('--jobs', type=int, default=max(1, (os.cpu_count() or 4) - 2))
        if c == 'apply':
            s.add_argument('dst')
    a = ap.parse_args(argv)
    if cli_extra.dispatch(a):
        return
    if a.cmd in ('detect', 'plan'):
        return detect_cmd(a)
    cfg = load_cfg(a.config)
    if getattr(a, 'no_tidy', False):
        cfg.setdefault('finish', {})['tidy'] = False
    prepare_board(cfg, force=a.cmd == 'zones')
    if a.cmd == 'zones':
        return zones_cmd(cfg)
    if a.cmd in ('check', 'explain'):
        from .config import check_config, explain
        b = extract(cfg)
        if a.cmd == 'explain':
            print(explain(cfg, b)); return
        probs = check_config(cfg, b)
        for lvl, msg in probs:
            print('%-5s %s' % (lvl, msg))
        print('ok' if not probs else '%d problems' % len(probs))
        sys.exit(1 if any(l == 'error' for l, m in probs) else 0)
    if a.cmd == 'diagnose':
        return diagnose_cmd(cfg, a)
    if a.cmd == 'apply':
        from .config import compile_config
        cfg = dict(compile_config(cfg, extract(cfg)), board_json=cfg['board_json'])
        results = [json.load(open(os.path.join(cfg['out'], st['name'] + '.json'))) for st in cfg['stages']]
        legalize_results(cfg, results, range(len(results)), 'apply')
        apply(cfg, results, cfg['board'], a.dst)
        return
    run(cfg, a)


if __name__ == '__main__':
    main()

# Troubleshooting a run

What to read after a run, and which config key to change when something is left. Written for people and for
agents that drive pcb-router (`pcb-router docs troubleshooting`; MCP resource `pcb-router://docs/troubleshooting`).
Every key named here is described in full in the config reference (`pcb-router docs config`).

## 1. Read the result

`report.md` in the output folder (MCP: `get_report`) starts with **Changes to your design**:

- **PIN SWAPS**: nets the router moved to other pins of a flexible group. They change the FPGA pinout:
  `assign.json` (MCP: `pin_map`) must go into the FPGA constraints and the schematic before the board is
  ordered. No swaps happen without a `flexible` group.
- **PART MOVES**: parts nudged (and turned, only with `rotate`) to free a net. Each move is at most `move_max`.
- **KiCad DRC of the result**: KiCad's own count of unconnected items (zones refilled first), and how many of
  them are zone to zone, and the violations split in two: **from the router's copper** (should be 0) and **already on the board** (were there
  before the run; not the router's to fix).
- **Differential pairs routed as two nets** (in `report.md`): a pair a stage could not route side by side,
  with the reason (no room, or P and N swap sides between the ends). Its tracks are uncoupled; the skew per pair
  is in "Layout rules". Route it by hand if the interface needs a coupled pair.
- **Not finished**: one line per net still unconnected, with a reason (below) and a picture in `diagnosis/`
  (MCP: `explain_net`, which returns the picture). Zone-to-zone items are listed there too, with the two zones
  named: two pours of one net (or two pieces of one pour) that nothing joins. The DRC refilled the zones, so a
  refill won't close them. The finish tries a via where the pours overlap on different layers, then a track
  between them; what is left needs a via, a track or one zone over both areas in KiCad (MCP `get_report`: its
  pours_not_joined list).

The rounds table lists KiCad's counts after every finish round. A round that made things worse is
**discarded**; the result is the last round that was kept.

Violations from the router's copper are a bug in the router, not something to tune: report them with the
stage name from the report.

## 2. Reason → first fix

Change one thing at a time and run again (section 3). The picture shows the net's pieces, the path the
relaxed search found, and what is in the way (red circles).

| reason | means | try, in this order |
|---|---|---|
| `congestion` | the net routes alone on the final board; it lost to the other nets | another finish round (`finish.rounds`); more `iters` or `seeds` for its stage; a stage of its own; more layers for it (`net_layers`) |
| `copper` | copper of other nets is in the way (named in the detail): copper this run added, or loose copper of the board | another finish round (`finish.rounds`); a larger `blocker_trials` (default 16) so the named-blocker step tries more ways; `rip` those nets in that region; if the copper is protected on purpose, leave it and hand route |
| `parts` | parts that could not move are in the way (named) | add them to `movable`; raise `move_max`; allow turns with `rotate`; or move them in KiCad and run again |
| `pair crossover` | the net is one of a differential pair (named) whose P and N swap sides between the ends: routed as two nets they must cross, so one boxes the other in | swap P and N at one end in the schematic (a link with lane polarity inversion, such as PCIe, USB 3 or SATA, allows it at the AC caps or the connector), or set `pair_crossover: true` so the router routes the pair together with a via crossover, or route it by hand. Another finish round or `rip` does not help |
| `sealed pad` | a pad of the net (named) has no room to let a track of the net's width and clearance out: the pads around it are too close (a fine-pitch part) | a `neckdown` rule for the part (a narrower track and clearance inside its courtyard; `pcb-router check` gives the width); or a narrower net class for those nets |
| `enclosed` | no path even without loose copper and small parts: protected or locked copper, large parts, zone keep-outs, or the net's own limits | allow more layers (`net_layers`, `layers`) or vias (`vias` of its bus); loosen `protect` / `protect_classes`; drop a zone from `zone_obstacles`; otherwise the placement must change |
| `no pieces` | fewer than two pieces of the net inside the routing area | widen `window`; add the layer its pads are on to `layers` |
| `plane: no plane` | a power or ground pad whose net has no zone on an inner layer (a supply with no zone on any layer is routed as a track instead) | add the plane in KiCad, or a zone with `zones` |
| `plane: plane too far` | no spot inside the net's plane within reach of the pad | raise `fanout.new_via_reach`; extend the plane (`zones`) |
| `plane: blocked` | spots in the plane exist near the pad but are taken (named) | give the pad room (`movable`, `move_max`); `fanout.join_pads` joins it to a pad of its net that is on the plane |
| `plane: no route` | legal spots exist but the pad can't reach one alone | `fanout.narrow_width` (a thinner track out of the pad); at a fine-pitch BGA, `via_in_pad` (needs filled and capped vias at fab) |

Other keys that often help:

- **BGA escapes that don't fit** (fine pitch, wide netclass): `escape.via_in_pad` per part (needs filled, capped
  vias at fab), or `neckdown` to narrow wide tracks inside the part's courtyard.
- **Nets of a fine-pitch QFN or QFP never leave their pads** (a 0.4 mm pitch part with a 0.2 mm track and
  clearance): a track on the pad's axis is exactly the clearance away from the next pads, which the grid can't
  use. `pcb-router check` names the part and the `neckdown` width that frees it (tracks narrower inside its
  courtyard, the clearance unchanged); check that your fab allows that width.
- **A bus that doesn't close**: more `seeds` and `iters` for the bus stage, its `layers`, or a `flexible` group
  on the FPGA side so nets can trade pins (confirm with the user: it changes the pinout).
- **A clock or sensitive net routed where it shouldn't be**: `net_layers`, `no_escape`, `cost_regions`.

What a dense board (BGAs on 6 or more layers, RF next to digital) usually needs in its config from the start:

- `buses` between the FPGA and its partner, with a `flexible` group for the FPGA bank (pin swaps, confirmed by
  the user), and `fanout` per BGA with `novia` areas where no via may go (under an RF part, a connector);
- `protect` / `protect_classes` for RF and other nets whose copper must never be ripped, and `zone_obstacles` for
  zones that routes must keep out of;
- `net_layers` for nets that must stay on (or off) certain layers;
- `neckdown` for the fine-pitch BGAs (`width` and `clearance` 0.1, a `margin` when escapes are boxed in right at
  the courtyard edge), and `passive_via_in_pad` if the board house fills and caps vias;
- `movable`, `move_max` and `placement` (`slack`, and `near` rules that keep a part within a distance of another),
  so the router may nudge small parts; `fix_courtyards` (on by default) pulls apart parts whose courtyards overlap
  on the input board before routing;
- a power netclass with its own clearance where the design allows it: netclasses and their clearances come from
  the KiCad project (`.kicad_pro`), so set them in KiCad, not in `route.json`.

## 3. Iterate

- Change the config (MCP: `write_config`, which checks it) and run again (`run`). A stage is **reused** when the
  board, the project, its own config, every earlier stage and the code are the same; it is routed again as soon as
  one of those changed. So a change to `finish` reruns only the finish rounds, a change to the bus reruns the bus
  and every stage after it.
- `--stages a,b` (MCP: `stages`) routes only those stages and reuses the earlier ones; `--redo` routes again even
  when nothing changed. Runs are reproducible: the same config gives the same result, so for a different one change
  `seeds` or `iters`.
- `--reuse-stages` (MCP: `reuse_stages`) keeps the stage results on disk even after a config or code change: a quick
  way to try finish-round changes on a dense board. The stages themselves then don't see the change.
- The finish phase keeps a checkpoint in the output folder (`finish_state.json`) after each finish round, after its
  plain pass and after the cleanup. A run that was stopped or crashed continues from it when started again with
  the same board, config and code. `--resume` (MCP: `resume`) continues from it even after a code or config change,
  and keeps the stage results as `--reuse-stages` does: to try a fix in the finish phase without routing its
  finished rounds again. `--redo` starts over.
- **Long runs** (an hour or more on a dense board):
  - **Stop** a run with `cancel_run` (MCP), or Ctrl-C in the terminal: both stop the run and its worker
    processes, and the output folder keeps what finished. A run killed some other way can leave workers behind:
    stop its whole process group (`kill -TERM -- -<pgid>`, the group from `ps -o pgid= -p <pid>`) and check that
    no `pcbroute` process is left (`pgrep -fl pcbroute`) before starting another run on the same output folder.
  - **On another computer**: copy the board, its `.kicad_pro`, `route.json` and (to reuse stages or resume) the
    output folder, and install the same pcb-router version with KiCad 10. Stages are reused only with the same
    code, so a different version routes them again. There is no container image yet.
- **The log** (`run.log` under the MCP server, the terminal otherwise) has one line per step:
  - `stage <name>: N scenarios`, then per stage what it routed and how many nets failed;
  - `after <round>: unconnected N (M zone-to-zone)`: KiCad's counts after each finish round;
  - `plain pass <net>[ pair <items>][ via to its plane][ at 0.15 mm][ with rips]: <counts>[ (not kept)]`: one trial
    of the plain pass. `pair` routes only the two pieces KiCad names; `at 0.15 mm` is a retry with a narrower
    track; `with rips` may rip other nets' copper and route them again. A trial is kept only when it helps, and
    a trial with rips only when KiCad's count of unconnected items drops; "(not kept)"
    means the board went back to how it was before the trial.
  - `plain pass <net> pours on <layer> and <layer> joined by a via at x, y: <counts>`: a cut-off piece of a zone net
    whose pour overlaps the rest of the net's pour on another layer, joined by one via there.
- `--no-finish` stops after the stages: quick to see whether a bus closes before spending time on finish rounds.
- `--no-tidy` skips the tidy-up at the end (stubs, straighter tracks, 45 degree corners): to compare the raw routes.
- After hand edits in KiCad, `pcb-router diagnose route.json board.kicad_pcb` (MCP: `diagnose`) explains what is
  left on that board without routing it again.

## 4. Change the board

On a dense board a few nets are often left that no setting closes: a pad walled in by other parts, a ball with
no free via spot, two nets fighting over one corridor. The way to finish them is to change the board between
runs: move a part, seed a via, rip what is in the way. This is a normal step of the loop, not a last resort.
These changes are specific to the board, so they belong in this loop (and in the change list it keeps), not in
the router.

The loop, per round:

1. **Read what is left**: KiCad's unconnected items and the report's "Not finished" list (section 1).
2. **Find what blocks each net**: `diagnose` (MCP: `diagnose`, then `explain_net`) routes it again with loose
   copper, then small parts, relaxed and names what is in the way. A pad in the way needs a part move; loose
   tracks need a rip and a reroute; a net that reaches its pad area but has nowhere to change layer needs a via
   spot.
3. **Look for via spots** near the stuck pad with `pcb-router viaspot <board> <net> x0 y0 x1 y1` (MCP:
   `viaspot`): every point of the box on a 0.05 mm grid, best first, with its margin to the nearest copper on any
   layer beyond the clearance both nets' classes ask for (inside the courtyard of a `neckdown` part, its clearance;
   `--config route.json` takes the config's rules and the via its stages place, `fab.via` first; `--via` overrides it), the board edge and rule areas that forbid vias.
   `--pads-only` counts the pads alone: a spot that is free of pads but not of tracks becomes usable once those
   tracks are ripped.
   Before using a spot, or moving a part there, look at what is there with `pcb-router near <board> x0 y0 x1 y1`
   (MCP: `near`): tracks and vias with their uuid, pads with their pin function, parts and their side, zones, and
   rule areas with what they forbid (a card edge, a connector's keep-out, a no-via area), so the vias of a power
   entry into its planes or a part on the other side don't come as a surprise.
4. **Make the changes on a copy of the board**, never on the board the user has open in KiCad. What the config
   can express, put in the config: it is applied to the router's working copy, written down in `route.json`, and
   repeated on every run:
   - a part moved or turned: `moves` (`{"ref", "dx", "dy", "rot"}`), or `movable` and `move_max` to let the
     router choose. A nudge of a few hundredths of a mm is enough to clear a courtyard overlap;
   - copper ripped in a region: `rip`;
   - a plane brought under a pad (a zone finger): `zones`;
   - tracks narrowed inside a part's courtyard, e.g. to 0.1 mm: `neckdown`.

   The rest are commands (and MCP tools of the same name) that read a board and write a **new** file: they refuse
   to write over their input or a board KiCad has open (its `~<name>.lck` lock file), and each appends a line to
   `board-changes.jsonl` next to the file it writes, the start of the change list:
   - `add-via <board> <out> <net> x,y [--layer L --to x,y] [--rip]`: an escape via at a spot `viaspot` found, with
     a short stub to the pad (copper that overlaps a pad counts as that pad's terminal). A pad of another net in the
     way refuses it; other nets' tracks and vias in the way refuse it unless `--rip`;
   - `add-track <board> <out> <net> <layer> x,y x,y ...`: a hand-placed track, e.g. a short path on an inner layer
     between two pieces. Start it on copper or a pad of its own net: KiCad gives copper that touches another net and
     no pad of its own that other net when it saves (both `add-via` and `add-track` read the file back and warn);
   - `rip-drc <board> <out> [--ref R] [--type T] [--uuid U]`: removes the tracks and vias KiCad's DRC names in
     clearance, short, hole and mask violations (only those touching a pad of `--ref` if given), or exactly the
     items given by uuid (`near` lists them): the one-track wall between two stuck nets, so both route together
     in the next pass;
   - `move-part <board> <out> <ref> [--at x,y | --by dx,dy] [--rot deg] [--side F|B]`: a part moved, turned or put
     on the other side (`moves` can't flip a part), e.g. a status LED and its resistor to a free pocket when
     nothing nearby is free. The copper on its pads is ripped, and what DRC then finds clashing with it;
   - `swap-footprint`: see "Smaller packages" below;
   - `straighten <board> <out> [--nets REGEX] [--locked]`: once the board is at 0, fewer and straighter tracks. Per
     net and layer, a run between pads, vias and branches becomes the fewest 0/45/90 degree pieces that keep the
     clearances and are no longer; pads and vias stay. KiCad's DRC puts back every net that gets less connected or
     gains a violation. `--locked` includes locked tracks (the router locks its bus stages' tracks); differential
     pairs, `impedance` nets and RF net classes always stay as routed; 90 degree corners get a 45 degree chamfer
     where the clearances allow. A run does it by default after the cleanup (`finish.tidy`, `--no-tidy` to skip);
   - `swap-pin <board> <out> <ref> <net> <pin> [--exchange]`: a net moved to an unused pin of the same FPGA bank
     (or two pads' nets exchanged), the copper on both ripped. It prints both pins' functions and warns when they
     look like different banks. **Tell the user**: the schematic, the pin constraints and the gateware must follow
     it, as for the router's own swaps.
5. **Check every change with KiCad's DRC**, zones refilled: keep a change only when it adds no new violation
   (compare with the DRC before it, in the "from the router's copper / already on the board" split). The router
   runs the same check as

   ```
   kicad-cli pcb drc --refill-zones --severity-all --format json -o drc.json board.kicad_pcb
   ```

   Silkscreen and library items (violation types starting `silk_` and `lib_footprint_`) don't affect routing.
   Every unconnected item counts, zone-to-zone ones too (both ends are zones): the DRC refilled the zones, so
   it is two pours of one net, or a plane split in two, that a via, a track or one zone over both has to join.

   **After any placement change** (`move-part`, `swap-footprint`, `moves` in the config, the courtyard fixer), also
   run `pcb-router decap-check <board>` (MCP `decap_check`): it is read-only and lists caps up to 1 µF more than
   3 mm from the power pin they serve, bulk caps past 8 mm, power pins with no cap nearby, and input and output caps
   of a regulator that traded places. A cap carried away from its pin routes fine and passes DRC, so nothing else
   catches it. Every run's `report.md` has the same list under "Decoupling" (the `decap` key sets the limits).
6. **Route again on the changed board.** For config changes, `run` as usual. For a scripted copy, a second
   config next to it with the copy as `board`, no `buses`, `"fanout": []` and `"planes": false` runs only the
   finish phase (its rounds and plain pass) on it. When two nets fight over one corridor, `net_layers` keeps one of
   them on the inner layers so the other keeps the outer one. The plain pass takes the open nets in KiCad's order;
   there is no key yet to put the nets a change was made for first.
7. **Repeat until nothing is left**, and keep a change list: a markdown file next to the board with every change
   (what, where, why, the DRC before and after). Keep each run's `report.md` and log too, with a table of runs
   (date, version, config change, unconnected / of them zone-to-zone, violations from the router, time), so a change
   that made things worse is easy to find.
8. **Check the result independently** before calling it done: KiCad's DRC is the reference, and a second look
   at the pictures of the last open nets (by the user, or a second agent that did not make the changes) catches a
   wrong conclusion about what blocks them.
9. **Carry it over to the real project** once the copy is at 0: section 7.

### Smaller packages free room

When the open nets cluster in one area (the same channel between two parts, the same side of a BGA), the room
is often taken by a part that a smaller package of the same function would free. List the parts in that area and
look for that:

- a memory or configuration flash in a smaller package or density (a 3x4 mm USON instead of a 6x5 mm WSON);
- 0402 passives instead of 0603, 0402 LEDs;
- SOT-523 or SOT-723 transistors instead of SOT-23;
- a 2016 oscillator or crystal instead of a 2520.

Check that the smaller part is in stock and still meets the design: capacity, voltage, current and thermal
limits, and the assembly class the board house supports. The schematic, the BOM and any firmware or FPGA
constraints must follow. Then place it where it frees the congested area (a free spot next to the BGA, say),
and run again.

Switching the footprint on a copy of the board:

1. Get the new footprint: from the user's library, KiCad's own (`Capacitor_SMD:C_0402_1005Metric`), the
   manufacturer, or a converter such as easyeda2kicad. Check its courtyard: converted footprints often have a
   courtyard around the body only, smaller than the pads; redraw it around the pads plus the usual margin, or the
   router and DRC miss clashes.
2. `pcb-router swap-footprint <board> <out> <ref> <Library:Name | lib.pretty:Name | file.kicad_mod>
   [--value PART] [--net PAD=NET] [--at x,y --rot deg --side F|B]` (MCP: `swap_footprint`): each pad keeps the net
   of the old pad with its number (`--net` for pads the old one didn't have, an exposed pad to GND say). The copper
   on the old pads is ripped up to a branch or another part's pad, then the tracks and vias DRC finds clashing with
   the new pads. It warns when the courtyard is missing or smaller than the pads.
3. Route again (section 4, step 6).

For capacitors in a smaller case, check the capacitance left at the working voltage (DC bias): an 0402 X5R loses
far more than an 0805 at the same voltage, and its voltage rating may be lower.

This is a placement and BOM decision for the user: propose it with the part numbers and what it frees; the router
never changes a footprint.

## 5. Rules

- The input board is never written. The result is `routed.kicad_pcb` in the output folder, and a run
  **overwrites** it: close it in KiCad before running again, and copy it elsewhere before editing it by hand.
- Never change a board while KiCad has it open: work on copies, and tell the user which copy is the result.
- The result is a draft: the user reviews the copper and runs their own DRC in KiCad before ordering.
- Plane layers stay out of `layers`: the router puts through vias into planes (their own net connects, others
  get KiCad's clearance), it never routes tracks on them. A net that needs a plane split is a design change for
  the user, not a config key.
- Pin swaps only on pins the user confirmed: clocks on clock-capable pins (`allow`), configuration and fixed pins
  in `fixed`. A swap made by hand or by script is reported like the router's.
- Every board change is checked with KiCad's DRC and written in the change list. Don't promise a finished
  board.

## 6. When to stop

The settings are exhausted when two runs in a row leave the same nets for the same reason: go on with board
changes (section 4). Stop when a round of board changes closes nothing, or when what is left needs a change only
the user can make (a different placement of a large part, a plane split, a pin the gateware fixes). Report what
is left as hand routes: per net its reason, the detail (what is in the way), the picture, and the changes tried.

## 7. From the routed copy into the real project

A copy at 0 unconnected and 0 violations is not yet the user's project: the schematic, the libraries, the project
file and the pin constraints must follow it, and the project is checked again as a whole. `pcb-router sync` (MCP:
`sync`) does the steps below in one go; it changes the user's project, so ask first:

```
pcb-router sync out/board.kicad_pcb ~/kicad/myboard --xdc ~/fpga/pins.xdc --dry-run   # the report only
pcb-router sync out/board.kicad_pcb ~/kicad/myboard --xdc ~/fpga/pins.xdc
```

It refuses while KiCad has the project open (its `.lck` files), backs up every file it changes into
`sync-backup-<time>/` next to the routed board, and writes `sync-report.md` (and `sync.json`) there: what changed,
the pin-swap table, the net class conflicts, the checks before and after, and the user's to-do. It exits 1 when a
check got worse or a pin could not be carried. What it does, and what to do by hand where it stops:

1. **Pin swaps into the schematic.** Every pin whose net on the board differs from the schematic's netlist (the
   swaps in `assign.json`, those made with `swap-pin` or by script) moves its net's label to the new pin:
   - per moved pin, its connection point: the symbol instance's position and rotation applied to the pin's
     position in the library symbol of the right unit (the y axis of a library symbol points up, the sheet's down);
   - the wire stub at that point and the label at its other end (local, global or hierarchical), or a no-connect
     flag on the pin;
   - each net's label and stub move to its new pin (a hierarchical label's own fields move with it, its uuid is
     new), and every pin that becomes free gets a no-connect flag.

   Within each sheet the nets on the moved pins must be a permutation of those before (every hierarchical label
   still used exactly once); sync lists the pins it could not carry (a net that goes on along a wire instead of a
   stub, a sheet used more than once, a spot already taken) for you to move by hand. With `--xdc`, the
   `PACKAGE_PIN`s of the moved nets follow (the part with the most moved pins, or `--xdc-ref`). The gateware must
   follow too: tell the user.
2. **Part changes into the schematic.** For every `swap-footprint` (or part changed by hand) sync sets the
   symbol's Footprint, Value and the order fields (LCSC, MPN, Datasheet, ...), so the next "update PCB from
   schematic" doesn't undo it. Footprints from a library the project doesn't know (a generator such as
   easyeda2kicad, a download) go into the project's footprint library (`<project>.pretty`, or `--lib`, added to
   its `fp-lib-table`), with the board's footprints pointing at it by library nickname and their 3D models copied
   to `<lib>.3dshapes` as `${KIPRJMOD}/...`. A footprint whose exposed pad is drawn as two pads with two numbers
   gets one number for both, or the parity check reports the extra pad: that one is by hand.
3. **The routing project's files go with the board.** The router's `.kicad_dru` holds the neck-down rules: without
   it KiCad's DRC reports hundreds of clearance errors on copper that is fine. sync puts its `pcbroute ...` rules
   into the project's `.kicad_dru` and keeps the user's own rules. The routing project's net classes (in its
   `.kicad_pro`) belong to the stackup that was routed; the user's project may still have the widths of an older
   stackup, or a different net class assignment. sync lists the differences (values per class, and every net that
   sits in another class) and keeps the user's values (classes only the routing project has are added);
   `--netclasses routed` takes the routing project's. Let the user decide. A board saved with KiCad's python
   (`pcbnew.SaveBoard`) also rewrites the `.kicad_pro` next to it: sync keeps the project's own.
4. **Net names of unused pins.** A routed copy keeps the `unconnected-(...)` names of pins that are no longer
   unused (or the other way round). sync renames them to the schematic's names from the netlist; KiCad's netlist
   writes `/` where the board's names escape it as `{slash}`.
5. **Zones filled in the saved board.** Every board the router writes (the run's final board, the edit commands,
   sync) is saved with its zones filled: KiCad shows and plots the fills stored in the file, and a board saved
   without them looks unrouted on the planes and fails a DRC that does not refill. When you save a board with your
   own script, fill first (`ZONE_FILLER(board).Fill(board.Zones())`), or use `pcb-router`'s output as it is.
6. **Check the real project, not the copy**: `kicad-cli pcb drc --refill-zones --schematic-parity`, the same DRC
   without `--refill-zones` (the fills as stored; both must be clean), and `kicad-cli sch erc`, compared with the
   same checks on the project before the change (the baseline), so issues that were there before aren't blamed on
   the routing. sync runs all of them before and after. Run the FPGA vendor tool's pin check on the new
   constraints: pins exist and are user IO, one IO standard and voltage per bank, clocks on clock-capable pins.
7. **Hand fixes when the plain pass gives up.** KiCad reports a split plane only as two zones of one net at an
   arbitrary position. To find the cut-off piece, collect the net's copper (zone fills per layer, tracks, vias over
   their real layer span, pads), join what touches, layer by layer and through vias and pads, and list every group
   apart from the largest with its box and what it holds. KiCad's python numbers layers F.Cu = 0, B.Cu = 2,
   In1.Cu = 4, ...: order them by the stackup, not by number, or a through via misses the inner planes. A ground
   via at the cut-off pad, or a short track (`add-via`, `add-track`), usually joins it. Keep each fix in the change
   list and check it with DRC like any other change.
8. **After any placement change** in these steps: `pcb-router decap-check` again.

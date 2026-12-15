# Changelog

pcb-router follows [semantic versioning](https://semver.org) from 1.0. Until then,
`route.json` keys and defaults may change between releases; `pcb-router check` names keys it no longer
knows, and a config written for a newer format (`"version"`) is refused with a message.

## 0.1.3

- Tidy-up removes router-added tracks that are entirely covered by a same-net pour.
  It checks coverage again after refill and keeps the previous board if connectivity or strict DRC worsens.
- Clearance masks now account for stricter net classes even behind two nearer obstacles. This
  applies to tracks, vias, narrow regions and cached search windows.
- Plane fanout keeps the configured pad limit when it moves shared vias and routes fallback
  connections. Ground inherits an explicit limit unless `max_pads_per_via_gnd` overrides it.
- With electrical classes enabled, the router retries return-path breaks and includes them in
  pass and scenario selection. Finish rounds use KiCad's refilled copper to break DRC ties.
  Cleanup and straightening check the return path before accepting changes.
- A requested strict DRC now fails when KiCad returns no usable report. Project sync stops before
  edits if baseline ERC fails and reports a failed final ERC.
- Board-wide and stage layer limits now intersect. Board extraction checks fresh output before
  replacing the cache. Net classification resets between boards.
- Board edits reject links to the input file. MCP cancellation checks run ownership and waits for exit.
- Routing reuses workers between stages and geometry between retries on an unchanged board.
  Repair skips duplicate orders and keeps the usage of fixed routes in place.
- With `electrical` classes, A* now penalizes layer changes without a shared reference plane or a
  compatible stitching via. `transition_cost` defaults to 12 before edge and class weighting.
  `em-check` also checks the reference net and plane coverage, so an unrelated nearby power via
  no longer clears a break. Rebuild the optional native extension for ABI 2. Older builds fall
  back to Numba.

## 0.1.2

- Fixed: with `rip_existing` over several stages, a net that one stage locked but another ripped and routed again
  kept its old board track beside the new route. Only a net that every stage locks keeps its track now.
- Fixed: a stage without `rip_existing` brought back the board tracks an earlier `rip_existing` stage had ripped
  (in its model and in the final check). Each stage's rips now hold under that stage's own `rip_existing`.

## 0.1.1

- `pair_crossover`: when no crossover fits, the reason names each form that was tried (`at a layer change: ...;
  N dive: ...`). Only the last attempt's reason was given, which hid why the layer change did not work.
- Fixed: `viaspot`, `add_via`, the RF fence planner and the island stitching vias checked only the via's centre
  against rule areas that allow no vias, so a via just outside the area with its copper over the edge passed and
  KiCad's DRC reported `items_not_allowed`. They now keep the whole via out, as the router's own via mask does
  since 0.1.0. `add_via` refuses a spot in such an area, and the island vias also see rule areas drawn inside
  footprints.

## 0.1.0

The first release that is not an alpha. Breaking `route.json` changes before 1.0 are still possible; `pcb-router check` names them.

- Differential pairs: new key `pair_crossover` (default `false`; top level or per stage), issue #3. When P and N
  swap sides between the ends, the pair is routed together with a via crossover instead of falling back to two
  single nets: at the first layer change of the pair's route, N takes its via a little before it and P a little
  after, so each net crosses the other's line on the other layer; a route with no layer change gets one N dive
  instead (N under P on another layer, two N vias, P crosses over on its own layer, inside N's via pair).
  `report.md` lists the pairs routed with a crossover. `examples/pair-crossover` (made by
  `bench/make_crossover_board.py`) is a small USB board with three crossing pairs and one straight one; it routes
  in under a minute and runs end to end in `tests/test_example.py`.
- Fixed: a pair whose route changed layer right at an end point (a via there and no track after it), or stepped
  down to another layer and straight back up next to a pad, was given up as `unexpected path shape` and routed
  as two single nets. The step down and back is dropped, and a via at an end point moves back along the pair, so
  the pair ends on its pad's layer.
- Pairs arrive at their pads in line with them: the pair's route ends with a short straight lead out of each
  breakout point. A pair that came in at an angle ended with P and N staggered next to the pads, and one net's
  fan-in had to pass the other's track end, too close by a few hundredths of a millimetre; the pair was then
  routed as two single nets.
- Pair fan-ins: each pad is joined to its own track end with a straight stub where that fits (checked exactly),
  before the router is asked. With pads at a wider pitch than the pair (USB pads at 0.5 mm, a pair at 0.35 mm),
  two fan-ins routed on the grid did not fit side by side with the grid's margin and each dived through two vias.
- Fixed: rule areas drawn inside a footprint (the no-via area of a Tag-Connect or a connector's keep-out) were not
  read, only those drawn on the board, so the stages placed vias in them and KiCad's DRC reported
  `items_not_allowed`. The board reader now takes footprint rule areas too, and so do `viaspot`, `near` and
  the layout facts (layout rules). Footprint copper zones are still left out, as before.
- Fixed: a via could touch a no-via rule area as long as its centre stayed out: the router's no-via mask was
  the area itself, while KiCad's DRC reports any via that overlaps it. The mask now grows by a via radius, so a
  via on a pad at the area's edge (a Tag-Connect footprint's area runs through its pad centres) is refused.

## 0.1.0a2

- Supplies routed as tracks (a power net by name with no zone anywhere, such as a `+1V2` from an LDO to its
  decaps) give way to the signals. The finish rounds leave them out (the plain pass after each round routes
  them with their net class width, as before the rule that routes them as tracks), unblock and the hotspot rounds no longer rip
  or move anything for them, and a stage that still has one among its nets routes it after the signals, only
  through room no other net uses, and keeps no via spots for it in the finish. On a test board a 6-pad `+1V2`
  around a QFN, which never connected, cost 4 of the QFN's signals as one of the finish rounds' nets. The compiled
  stages (local, buses, fan-outs) still route these rails as before. A net named in `signal_nets` is a full
  signal and does not give way.
- `finish.nets.exclude` keeps nets out of the whole finish (issue #7). The plain pass and the island pass gave
  every net still unconnected a trial of its own, and a trial routes its net whatever the exclude says, so a
  net left to be routed by hand (a USB pair, an RF net) was routed anyway. Both passes now leave those nets out
  and the log names them. `finish.nets` is also merged into the finish rounds' selection instead of replacing
  it: a `nets` with only an `exclude` made the rounds route nothing. The diagnosis lists an excluded net as
  `excluded` instead of trying it, and the finish rounds stop when only excluded or walled-in nets are left.
- Fixed: the `.kicad_dru` rule written for each `neckdown` region asked for tracks of at least `width`, so
  KiCad's DRC flagged the narrower tracks inside the courtyard (legal ones, at the board's own width). The floor
  is now the board's minimum when that is lower than `width`: `fab.min_track`, else the project's minimum track
  width, else its narrowest netclass track. The rule sets no upper limit: the router narrows only the tracks
  between the pads, and a wider power or ground track that enters the courtyard is legal. Rules already in a
  project's `.kicad_dru` (taken back by `pcb-router sync`) that cap the width are made a floor again, and a
  region's old rule is replaced, not repeated. Routing is the same.
- Fixed: `viaspot` (and the other board queries and edits, CLI and MCP) read `route.json` as raw JSON, so a
  config that gives the via only as `fab.via` (the documented way) got the board's own via instead of the one the
  stages place. They now read the config the way a run does: paths relative to the config file and the `fab`
  section resolved, so the via is `fab.via`, else the top-level `via`, else the project's Default netclass via.
  An explicit `--via` (MCP: `via`) still wins. Routing is the same.
- The `local` stage is documented (config.md, top level): what it routes (signal nets whose pads all lie within
  `span` mm, 8 by default, none on an area-array part), where it runs (after the plane vias, before the buses and
  fan-outs), its settings, and `"local": false` to turn it off. It is on by default in configs that compile their
  stages from `buses` / `fanout`, which surprised users who never asked for it, so `explain`, `plan` and the run
  log now say when it was added without the config setting `local`, and how to turn it off. Which stages run is
  unchanged (a config with its own `stages` never got the local stage), so routing is the same.
- Staggered and sparse ball fields are area arrays (#8). `detect` took a part as one only when its pads filled
  0.45 of their pitch grid, so the nRF52840 aQFN-73 (a staggered outer and inner row around an exposed pad, a
  fill of 0.38) was not one: its `escape` did nothing, and the fan-out, reserved escapes and local stage skipped
  it. A part with a second row of pads one pitch in from its outline on at least 3 sides now counts too (also a
  BGA with only its outer rows), and a checkerboard counts its rings at its row spacing. QFN, QFP, modules,
  connectors and headers still don't. New per-part key `parts.<ref>.area_array` (`true` / `false`) overrides
  the detection, and `check` warns about a part's `escape`, or a stage's `escapes` entry, that no area-array
  part takes.
- Fixed: a pad's own clearance (set on the pad, or on its footprint, in KiCad) was ignored; the router kept only
  the netclass clearances, so it put a via 0.59 mm from a fiducial whose pad asks for 0.6 mm and KiCad's DRC
  reported it. The board read now records the pad's own clearance, and routing, via placement and the fan-out
  keep the larger of it and the netclass clearances from that pad, as does the exact clearance check after each
  stage. A neck-down region does not lower it (KiCad's DRC puts a pad's own clearance before custom rules).
  Boards without such pads route as before. The board json format is now version 7, so a json written by an
  older version is extracted again on the next run.
- A zone-to-zone unconnected item is an open like any other (#9). KiCad's DRC refills the zones first, so
  two pours of one net that it still reports zone to zone are not joined, and no refill will join them. The
  run used to count them apart as "not real" and never tried them; two `+3V3` pours with no pad in common stayed
  open. Now they count with the other unconnected items (a trial that closes a pad but splits a pour is no
  longer kept as progress), the island pass takes their pieces first and tries a via where the pours overlap on
  different layers before a track between them, and report.md lists them under "Not finished" with the two zones
  named. A zone without a name was not recognized at all (KiCad 10 writes no quotes for it): its items had no
  net, so the plain pass and the diagnosis tried a net called "". The log and report say `unconnected N
  (M zone-to-zone)`; MCP `get_report` adds `zone_to_zone_after` and `pours_not_joined`
  (`not_zone_to_zone_after` stays). When the first finish round is discarded, the plain pass now runs on the board
  before it (it had none).
- A net named like a supply (`+1V2`, `VCC`, `+5V`) with no zone on any layer of a board that has zones is routed
  as a track in the stages, with its net class width, like a signal. Before, every such net was a power net: the
  stages left it out, the fan-out found no plane for it, and only the last plain pass tried it, one pad pair at a
  time with everything else already routed. Nets listed in `power_nets` stay power nets; a board with no zones at
  all keeps the old rule. New key `signal_nets`: regexes of nets routed as tracks whatever their name, zones or
  pins (a rail that only has a small pour, for example), when the rule above doesn't catch them.
- Fixed: a net whose name KiCad escapes in the board file (a label `JTAG/TDI` is saved as `/JTAG{slash}TDI`)
  was never routed by the finish rounds. KiCad's DRC report shows the name unescaped, so the net had no pads
  under that name; the diagnosis then called it a power net with no plane. DRC net names now take the board's
  spelling.
- Differential pairs: `_P_C` / `_N_C` (a lane after its AC coupling caps) are pair endings by default, so
  `pairs: "auto"` routes such a lane together. The example board's `PCIE_PER0_P_C` / `PCIE_PER0_N_C` were routed
  as two single nets.
- New diagnosis reason `pair crossover`: a net of a pair whose P and N swap sides between the ends. Routed as two
  nets they must cross, so one boxes the other in, and the report used to blame that copper ("walled in by copper
  ... another finish round frees it"), which no round does. The detail says to swap P and N at one end, which a
  link with lane polarity inversion (PCIe, USB 3, SATA) allows at the AC caps. Reported by fcarraustewart in #3.
- `report.md` warns about each differential pair a stage routed as two single nets ("Differential pairs routed as
  two nets"), with the reason; the skew per pair is in "Layout rules". Before, only the run log said so.
- `pcb-router check` and `explain` name the parts whose pads a track of the net class can't leave on the
  router's grid, and the `neckdown` that frees them. On a 0.4 mm pitch QFN with 0.2 mm pads, a 0.2 mm track and
  0.2 mm clearance, a track on a pad's axis is exactly the clearance away from the next pads: KiCad accepts it,
  but the grid needs a small margin and its points are not on the pad's axis, so those nets never left their
  pads (on a regression board, 38 of 52 nets). The check gives the widest track that fits with the clearance
  kept (0.155 mm there), and says when that is below the board's minimum track width.
- The diagnosis tells the run's own copper from a real wall. After the result is written, every track the run
  added has a board id, so the "without loose copper" step kept it and most nets came out `enclosed`. It now
  leaves out the copper the run added (whatever its width), so the verdict is `copper` with the nets in the way.
- New diagnosis reason `sealed pad`: a pad of the net that a track of the net's width and clearance can't leave,
  because the pads around it are too close (a fine-pitch part). The detail names the pads and the part to give a
  `neckdown` rule.

- Runs are repeatable: the board is now read with its tracks and vias in a fixed order. KiCad saves new tracks in
  the order of their random UUIDs, and the router breaks ties by input order, so the same board, code and seeds
  could route differently from one run to the next (a regression board left 3 or 7 nets unconnected).
- The tidy-up keeps what the layout rules ask for. `straighten` turns down a straighter path that runs further
  off its reference plane (the plane fill next to the layer, as `layout-check` measures it), into a keep-out
  region or into an RF fence strip than the track did, and its 45 degree pieces stay out of those areas.
  `stubs` leaves nets routed to a length (differential pairs, `impedance` nets, RF net classes) at their length:
  their dead stubs still go, but their ends are not moved to a pad centre, short pieces stay and runs are not
  merged. On a dense 8-layer board this kept the RF pair skews and the reference-plane findings where they were.
- Fixed: `pcb-router fence` wrote its board without the `.kicad_dru` next to it, so KiCad's DRC of the result
  missed the neck-down rules and reported false clearance errors (`silk` after it too).
- `rip_existing.flagged` with `layout` no longer flags RF nets for a missing ground via fence: a new route can't
  fix that (`pcb-router fence` adds the vias), and routing a matched RF pair again can leave it worse.
- Fixed: with `rip_existing.flagged`, a flagged net whose copper may not be ripped (`protect`,
  `protect_classes`, `rip_existing.locked`, or every track locked in KiCad) was routed again by a stage that
  selects the flagged nets, so the board got a second route next to the old one. Such nets now leave the flagged
  set, and the log lists them with the reason.
- More 45 degree corners from the tidy-up: a 90 degree corner whose first or last piece (the one at the pad or
  via) is too short for a cut of half its length now gets a cut that takes that piece whole, so a short jog out
  of a pad becomes one 45 degree piece. The 90 degree corner count (log, `report.md`, `pcb-router straighten`)
  now counts only corners that show: not the ones on a via or inside a pad of the net. On a dense 8-layer board
  the visible 90 degree corners went from 46 to 25; what is left are differential pairs and RF nets (kept as
  routed) and corners where no 45 degree piece clears.
- Fixed: `pcb-router check` crashed on a config with its own `stages` and no flexible groups; a run crashed
  logging a courtyard pair that could not be moved clear.
- A tidy-up at the end of every run, on by default (`finish.tidy`; `pcb-router run --no-tidy` and MCP
  `run(no_tidy=true)` skip it), so the tracks look hand-routed: after the dangling cleanup, `stubs` removes
  track ends that stop in a pour or nowhere, then `straighten` (now on by default) pulls each run taut into the
  fewest 0/45/90 degree pieces, pass after pass until nothing changes, and cuts the 90 degree corners left with a
  45 degree piece where the clearances allow (`finish.straighten.chamfer`, `chamfer_max`). Differential pairs,
  `impedance` nets and RF net classes stay as routed; the user's locked tracks are never touched, by `stubs`
  either (`pcb-router stubs` now leaves locked tracks too). KiCad's DRC still puts back any net that gets worse.
  The log, `report.json` and `report.md` give segments, track length and 90 degree corners before and after,
  with the stubs removed and corners chamfered.
- `layout_rules` in `route.json`: rules for RF and mixed-signal boards, per net class and region, from
  an outside review of an 8-layer SDR card that the router routed. The router follows them, and
  `pcb-router layout-check` (MCP `layout_check`, report.md "Layout rules") checks any board against them:
  - keep-out `regions` that only some netclasses (and named supplies) may enter, from a polygon or a
    KiCad rule area;
  - `reference`: single-ended fast nets stay over plane fill on an adjacent layer (`require` / `prefer`);
    the check lists every stretch with no reference and every plane edge crossed, with a stitching cap
    to suggest;
  - `fence`: RF track with no ground via close by. The router keeps room along RF copper, and
    `pcb-router fence` adds the vias to a copy of the board;
  - `groups`: part groups (TX / RX) closer than `min_gap` with nothing between them;
  - `pads`: RF parts' ground pads connect solid. The working copy sets them solid.
  - `silk`: silkscreen text off the board edge, over mask openings or too small, and user-facing parts
    (connectors, LEDs, buttons, test points) with no label;
  - `courtyard`: overlapping courtyards (an error unless the pair is in `allow`), copper pads of two parts
    closer than `pad_gap` (0.20 mm; different nets an error, the same net a warning, the nets named), and
    a `min_gap` that the courtyard fixer keeps when it has room;
  - `mating`: parts taller than 1.5 mm next to a U.FL / MHF connector, with heights from a Height field or
    the 3D model, and a longer keep-out on the cable side (`exit`, `exit_angle`);
  - `widths`: one track width per net (its class's), neck-downs at pads aside;
  - `diff_pairs`: length match, coupled length at the class gap, pair width.

  - `slivers`: pours broken into pieces under 1 mm² or 0.3 mm wide, and pieces held by a single via;
  - `via_in_pad`: vias in pads only on BGA balls, exposed pads and RF ground pads (a dog-bone elsewhere), and a
    warning when the fab order does not fill and cap them (`fab.house`, `fab.filled_vias`; JLC does from 6 layers);
  - `via_pad`: vias closer than a preferred 0.15 mm to a pad of another net;
  - `geometry`: T-junctions, odd angles, arcs, acid traps and collinear segments, counted;
  - `assembly`: fiducials, and one paste opening over a large exposed pad;
  - `diff_pairs` also checks PCIe care: the same vias and length per layer on P and N, a ground return via by
    every signal via, a symmetric fan-out that keeps the gap;
  - `reference`: `prefer_ground` (a power plane is a weaker reference) and `avoid_split` (a class stays off layers
    next to a split plane; the router keeps it off them).

  Findings are grouped by impact: blocks manufacture, assembly risk, cosmetic or review. `pcb-router dfm` lists what
  an assembler would flag, ranked the same way.
- `pcb-router silk`: a copy of the board with reference texts moved, shrunk or hidden so none sits over
  pads, other silkscreen or the board edge, labels shown on connectors, LEDs and test points, and silkscreen
  lines cut back from pads. The silk check now also reports silkscreen over silkscreen.
- Track stubs (`finish.stubs`, on by default, and `pcb-router stubs`): after routing, tracks that end only
  in a copper pour or nowhere are removed, ends beside a pad are extended to its centre, short pieces on a
  pad or via are removed and collinear runs merged; kept only when KiCad's DRC is no worse.
- `drc_gate`: KiCad's DRC on the routed board fails the run (exit code 3) on shorts, crossings, dangling
  copper and clearance errors of ours; unconnected items too with `"unconnected": true`. A strict run forces
  the checks a project may turn off back on and lists the ones it ignores. `pcb-router drc-gate` runs it on
  any board.
- `decap`: `limits` per supply and value, and a cap at a choke or ferrite that is far from its IC pin is now
  a warning (`at_choke: "note"` for the old behaviour).
- `zones[].pad_connection`.
- FPGA pins from the constraints file: `pcb-router fpga-groups` reads the FPGA vendor's package pinout file
  (AMD/Xilinx `<device><package>pkg.txt`, 7-series and UltraScale), the XDC and the board, and writes the
  route.json pin-swap groups (`parts.<ref>.flexible`): one group per I/O bank and I/O standard, with clock
  inputs on clock-capable pins, transceiver and reference-clock pins, the configuration pins of the
  XDC's `CONFIG_MODE`, VREF pins a bank needs, differential pairs and `--critical` nets fixed, and the
  reason for every port (`--report`). `--write` merges them into route.json. `fpga-pins` shows what was
  read from a package file. Intel and Lattice package files are planned.
- `pcb-router fpga-check`: pin constraints against the package file before Vivado (every port on a real
  ball, one VCCO per bank, HR/HP standards, VREF, clocks on clock-capable pins, pairs intact,
  configuration pins untouched; with `--before`, every move within its bank).
- `sync --pinout`: the updated XDC is checked against the package file, and nothing is written when the
  check fails.
- MCP tools `fpga_pinout`, `fpga_swap_groups`, `fpga_pin_check`; `sync` takes `pinout`.
- `electrical` (route.json): net classes with a target impedance, rise time, crosstalk budget, current
  and return-path weight. The width per layer comes from the stack-up; crosstalk, plane gaps and loop
  area are routing costs, and nets over their crosstalk budget are routed again. report.md gets an
  "Electrical" section (`electrical.json`), and `pcb-router em-check` reports any board. Closed-form
  models, checked against a 2D field solver (`pcb-router docs electrical`).
- `rip_existing` (route.json, also per stage): the router may rip up and route again the tracks a board
  already has, for every net, for nets or net classes, or for the nets the checks flag (`em-check`,
  `layout-check`, KiCad DRC; a stage routes them with `nets: {"flagged": true}`). The default is unchanged:
  board copper is fixed. KiCad's locked flag, `locked` nets and `protect` / `protect_classes` keep their
  copper, and the apply step only removes what the stages ripped. With `electrical`, the copper that stays
  counts as aggressor and victim of the nets being routed.

## 0.1.0a1

First public alpha.

- Routes a KiCad 10 board from a JSON intent config (`route.json`): BGA escapes, buses between two
  BGAs on the inner layers with FPGA pin swaps, BGA power balls to their planes, then finish rounds
  checked by KiCad's own DRC, a diagnosis of what is left, and a report. The input board is never
  written.
- `detect`, `plan`, `check`, `explain`, `run`, `diagnose`, `zones`, `docs` subcommands.
- `pcb-router mcp` (or `pcb-router-mcp`): an MCP server for AI agents, with background runs,
  the diagnosis pictures, and the config reference and a troubleshooting playbook (which key to
  change for each reason a net is left) as resources.
- A Claude Code plugin in this repository (`/plugin marketplace add embeddedci-com/pcb-router`): the
  MCP server and a `route-board` skill.
- The end of a run, and the top of `report.md`, say what changed in the design (pin swaps, part
  moves) and KiCad's counts (the router's own violations against pre-existing ones).
- Needs KiCad 10 (checked at start). Tested on macOS and Linux; Windows is untested.
- Optional native search kernels: `pip install "pcb-router[native]"`.
- Pin-name library: AMD Xilinx, Lattice iCE40 and ECP5, Intel MAX 10, Efinix Trion, Cologne Chip GateMate.
- Board-change helpers, as commands and MCP tools: `viaspot` (free spots for a via of a net in a box, with netclass,
  neck-down, edge and rule-area clearances; `--pads-only`), `near` (what is in a box on every layer), and edits that
  write a new board file and log to `board-changes.jsonl`: `rip-drc`, `move-part` (also flips), `swap-footprint`
  (keeps pad nets, rips the old and clashing copper, warns on a courtyard smaller than the pads), `swap-pin`,
  `add-via`, `add-track`. They refuse to write over their input or a board KiCad has open, and warn when KiCad
  saves new copper onto another net.
- `straighten` (MCP: `straighten`, and `finish.straighten` after the cleanup of a run): per net and layer, a run
  of track between pads, vias and branches becomes the fewest 0/45/90 degree pieces that pass the exact clearance
  check (net classes, holes, board edge, rule areas; inside a neck-down region only within it) and are no longer.
  KiCad's DRC with zones refilled puts back every net that gets less connected or gains a violation. Differential
  pairs, `impedance` nets and `finish.straighten.exclude` stay as routed; locked tracks only with `--locked` (in a
  run: the router's own). On a dense 8-layer board: 7064 segments to 3865, 91 mm shorter, DRC unchanged.
- `sync` (MCP: `sync`): carries a routed copy into the KiCad project. It refuses while KiCad has the project open,
  backs up every file it changes, checks the project first (DRC with zones refilled and as stored, schematic
  parity, ERC), copies the board in with the router's `.kicad_dru` rules, carries the pin swaps into the schematic
  (labels and stubs moved, local, global and hierarchical; freed pins get a no-connect flag; a permutation per
  sheet) and into an XDC's `PACKAGE_PIN`s, the part changes into the symbol fields (Footprint, Value, LCSC, MPN,
  ...; footprints from unknown libraries into the project library, 3D models at `${KIPRJMOD}`), renames stale
  `unconnected-(...)` nets, and checks again: only new problems fail. Net classes: the user's are kept by default,
  the differences and conflicting nets are listed. Report in `sync-report.md` with the user's to-do (FPGA pin
  check, gateware, BOM).
- `decap-check` (MCP: `decap_check`, and a "Decoupling" section in `report.md` after each run): for every cap
  between a supply and ground, the nearest power pin of that supply (same schematic sheet first), the distance, the
  copper path and its vias; for every power pin of a part that is not an area array, the nearest cap. Flags caps up
  to 1 µF more than 3 mm from their pin, bulk caps past 8 mm (a warning), bare pins, and a regulator's input and
  output caps that traded places; caps at a choke or ferrite are noted, not flagged. Limits: the `decap` config key.
- README and package, MCP Registry and plugin descriptions: pcb-router as an agent-driven layout loop for KiCad
  (the router plus the loop that reads, changes the board and reruns), with a step for board changes in the loop.
- `run --resume` (MCP: `resume`): the finish phase keeps a checkpoint after each step and continues from it after
  a stop, a crash, or a change in the code.
- Troubleshooting doc: changing the board between runs (part moves, seeded vias, rips, zone fingers,
  neck-downs, pin swaps) as a step of the agent loop, with a DRC check and a change list per board.

For anyone who ran a git install of `main` before this release:

- Fix: the neck-down rules in the `.kicad_dru` pcb-router writes also matched copper pours (a pour over the part
  intersects its courtyard), so KiCad filled every pour at the neck-down clearance across the whole board and DRC
  could not see the real pour clearance. A zone's own outline no longer counts as inside the region
  (`(A.Type != 'Zone' && A.intersectsCourtyard('U1')) || (B.Type != 'Zone' && ...)`): a track or pad inside keeps
  the neck-down clearance, also to the pour; outside, the pour keeps its own. Rules files from older runs are fixed when pcb-router copies them (DRC, board edits, `sync`). Check a project
  that already took such a file: its `.kicad_dru` needs the same change.
- Every board the router writes (the final board of a run, the board-change commands, `sync`) is saved with its
  zones filled, and keeps the `.kicad_pro` next to it as it was (KiCad's python rewrites it on save).
- Board json version 6: tracks carry their uuid (and arcs are marked).
- Finish: a piece of a power net cut off from its plane first gets a via to the plane next to its pads; the
  island search takes the net's largest pour as its main body (not the group with the most pads); a plain-pass
  trial routes the pair it names, never a list kept from an earlier trial; a rip in the plain pass takes the
  ripped net's whole wire, so it can go another way.
- Tests on a real KiCad board (`tests/realboard.py`) for the finish phase.
- Plain pass: a trial with rips is kept only when KiCad's real unconnected count drops.
- Copper that overlaps a pad joins it, so a via seeded at a pad's edge counts as part of that pad's terminal.
- Apply keeps the removed items referenced, which fixes a crash in KiCad's python bindings.

Known limits: on dense boards a run ends with unconnected items to finish by hand (the example board:
1 to 3 of 158; a dense 8-layer board with two BGAs: about 13 to 24). See the README's Status section.

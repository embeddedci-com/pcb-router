# The route config

Everything starts from one JSON file, kept next to the board. It says **what** the board needs:

- which parts are BGAs and how they escape;
- which of their pins are flexible (may trade nets) and under which rules;
- which buses connect which parts, and on which layers.

It does not say how the router gets there. `pcb-router explain route.json` shows what the file
turns into; `pcb-router check route.json` tests it against the board.

`pcb-router plan board.kicad_pcb` writes a first version. You, or an LLM working from
`pcb-router detect --json` (see [writing-a-config-with-an-llm.md](writing-a-config-with-an-llm.md)),
then fill in what only the designer knows: pins that must stay put, which nets need clock-capable
pins, and which layers the bus may use.

## Example

```json
{
  "board": "../board.kicad_pcb",
  "project": "../board.kicad_pro",
  "out": "route-out",
  "layers": {"signal": ["F.Cu", "In2.Cu", "In5.Cu", "B.Cu"], "bus": ["In2.Cu", "In5.Cu"]},
  "via": [0.35, 0.2],
  "parts": {
    "U1": {
      "escape": {"via_in_pad": true, "dogbone": "diag"},
      "flexible": [
        {"name": "bank34", "pins": "^IO_.*_34$", "nets": ["bus:adc"],
         "fixed": ["P4", "R2"], "allow": {"CLK": "MRCC|SRCC"}}
      ]
    },
    "U2": {"escape": {"via_in_pad": false, "dogbone": "diag", "sides": ["F"]}}
  },
  "buses": [
    {"name": "adc", "between": ["U1", "U2"], "width": 0.1}
  ],
  "fanout": "auto",
  "finish": {"rounds": 3}
}
```

## Top level

| key | default | meaning |
|---|---|---|
| `version` | 1 | the route.json format the file is written for; `plan` writes it. A pcb-router that doesn't know the version refuses the file instead of misreading it. Releases before 1.0 may still change keys: `check` names unknown ones |
| `board`, `project`, `out` | project next to the board, `route-out` | input board (never written), its `.kicad_pro` (design rules), output folder; relative to the config |
| `layers` | outer layers | `{"signal": [...], "bus": [...]}`: the layers anything may be routed on, top to bottom, and the ones buses prefer. Plane layers are left out |
| `via` | `[0.35, 0.2]` | via diameter and drill, mm |
| `window` | `"board"` | `[x0, y0, x1, y1]` mm, the area the router models |
| `grid` | 0.05 | routing grid, mm |
| `zone_obstacles` | none | zones (by name, or `layer:<name>`) whose outlines routes must keep out of. Other zones refill around the new copper |
| `protect` | none | net regexes whose existing copper is never ripped |
| `protect_classes` | `["RF"]` | netclasses whose copper is never ripped |
| `movable_refs` | `^(R\|C\|L\|FB\|D\|LED)\d` | parts the unblock step may nudge, if they have at most `move_max_pads` (3) pads |
| `movable` | none | refs (or regexes) that may move whatever their pad count, e.g. a fan connector or a regulator's PWM parts |
| `impedance` | none | controlled impedance: `[{"nets": regex, "widths": {"F.Cu": 0.14, "In2.Cu": 0.10}, "gaps": {"F.Cu": 0.26, "In2.Cu": 0.24}}]`. The first rule that matches a net sets its track width per layer (microstrip outside, stripline inside), and a pair's gap per layer; layers not listed keep the netclass values. The router keeps the widest width's clearance around the track. Also a stage key |
| `align_grid` | true | the window's lower-left corner moves out by less than a cell so the densest BGA's balls sit on routing cells (not half a cell off) |
| `move_max` | 1.5 | largest move, mm |
| `rotate`, `rotate_max_pads` | false, 4 | moves may also turn parts with at most this many pads by 90 / 180 / 270 degrees (in place or with an offset); apply turns the footprint about its origin |
| `placement` | slack 1.5, decap_slack 0.5 | where a moved part may go: each of its pads may end up at most `slack` mm further from the nearest other pad of its net than before (`decap_slack` for a capacitor on a power net, so a decap stays at its pin; ground pads don't count). `near: [{refs, to, max}]` keeps parts within `max` mm of another part, e.g. `{"refs": "^U3$", "to": "U1", "max": 12}` for a flash near its FPGA. The trade-off: looser limits find room more often, at the cost of longer traces and weaker decoupling |
| `diagnose` | true | try each net still unconnected once more and say why it fails (report and PNGs) |
| `decap` | true | after a run, check that every decoupling cap is still at the power pin it serves (report.md "Decoupling", `decap.json`; also `pcb-router decap-check`): `{"max_mm": 3, "bulk_mm": 8, "small_uf": 1}` and the regexes `cap_refs`, `ic_refs`, `choke_refs`, `ground`; `limits`: `[{"mm": 2, "nets": "1V3", "max_uf": 0.1}]`, a limit per supply, value (`max_uf`, `min_uf`) or ref, first match wins; `at_choke`: `"warn"` (a cap whose nearest supply pad is a choke or ferrite, past its limit from the IC pin, is a warning) or `"note"`; `false` turns it off |
| `layout_rules` | none | rules for mixed-signal and RF boards per net class and region: keep-out regions, reference planes for single-ended fast nets, RF via fences, spacing between part groups, solid RF ground pads, silkscreen, courtyards, U.FL mating clearance, track widths, diff pairs; see [Layout rules](#layout-rules) |
| `drc_gate` | on | KiCad DRC after routing as a gate: our shorts, crossings, dangling copper and clearance errors fail the run (exit code 3); see [Layout rules](#layout-rules) |
| `electrical` | none | electrical awareness per net class: a target impedance (`z0`, the width per layer from the stack-up), a rise time, a crosstalk budget, a current (IPC-2152 width) and return-path costs for plane gaps, loop area and layer changes without a shared plane or nearby compatible stitch (`transition_cost`, `stitch_mm`). Routing costs, rip-up of nets over budget, and report.md "Electrical" (`electrical.json`; also `pcb-router em-check`). See [electrical.md](electrical.md) (`pcb-router docs electrical`) |
| `rip_existing` | off | may the router rip up the tracks already on the board (default: they are fixed, only what a run routes itself is ripped up): `true` for every net, or `{"nets": [regex], "classes": [netclass], "flagged": ["em", "layout", "drc"]}`; KiCad's locked flag and `locked` nets stay. Also a stage key. See [Ripping up existing copper](#ripping-up-existing-copper) |
| `rip`, `moves` | none | manual changes to the input: `{"nets": [regex], "region": [x0, y0, x1, y1]}`, `{"ref": "C5", "dx": 0.5, "dy": 0, "rot": 90}` (`rot` optional, degrees, turned about the footprint origin before the shift) |
| `parts` | | see below |
| `buses` | | see below |
| `fanout` | `"auto"` | `"auto"`: a fan-out stage per BGA that needs escapes. Or a list `[{"part": "U1", ...stage keys}]` |
| `planes` | `"auto"` | A first stage that puts vias from the BGA power and ground balls to their planes before any signal is routed, so the signals leave room for them. `false` leaves the plane vias to the finish rounds. Or `{"refs": ["U1"], "max_pads_per_via": 2}`. This limit applies to pad assignments during fanout, including GND and VSS. `max_pads_per_via_gnd` overrides it for ground and `max_pads_per_new_via` can tighten the limit for fallback vias. Finish stages inherit these options. Without a limit, the direct escape defaults are four pads for ground and two for other rails. The limit does not constrain current sharing through existing copper. |
| `local` | `"auto"` | A stage right after the plane vias, before the buses and fan-outs: the signal nets whose pads all lie within `span` mm of each other (8.0, the diagonal of the box around the net's pads), with no pad on an area-array part (those escape in their own stage), and not yet routed: an LED and its resistor, a pull-up next to its part. Routed late, such nets found every way out taken. The stage uses all signal layers, vias anywhere (`viacost` 6), seeds 1 and 2, 100 passes, and does not lock its nets: a later stage may rip them and route them again. `"auto"` or `true`: on. `false`: no local stage. `{"span": 5.0, ...stage keys}` changes the span and any [stage key](#stage-keys-advanced) (`net_layers`, `cost_regions`, `vias`, `iters`, ...). Added only to configs that compile their stages from `buses` / `fanout` (not to a config with its own `stages`); `explain`, `plan` and the run log say when it was added without the config asking for it |
| `power_nets` | `[]` | Extra regexes of power / ground nets, on top of GND, AGND/DGND, `+` rails and VCC\*/VDD\*/VSS\*. A net with a zone on an inner layer is power too. Power nets are never routed as signals: they get plane vias. A net that matches the built-in patterns but has no zone on any layer (a local rail such as `+1V2` from a regulator to its decaps), on a board that has zones, has no plane to reach: it is routed as a track in the stages with its net class width. Such a rail gives way to the signals: nothing is ripped or moved for it, and the finish rounds leave it to the plain pass after them (it keeps no via spots there). List it here to keep it a power net, or in `signal_nets` to route it as a full signal |
| `signal_nets` | `[]` | Regexes of nets routed as tracks in the stages, with their net class width, whatever their name, zones or pins: a rail that only has a small pour on an outer layer, or none (`"signal_nets": ["^VDD_NRF$", "^\\+5V$"]`). Wins over `power_nets` and the built-in patterns |
| `cache` | true | What earlier runs learned, kept in `<out>/cache`: routes that cannot exist (keyed by a hash of the net's obstacles, terminals, width and layers over the whole window, so a changed board never reuses a stale answer) and each scenario's congestion history. `false`: every run starts cold and the same seeds give the same result |
| `warm_history` | false | Start each scenario from the last run's congestion history (at half weight). Off by default: on a test board it made a stage 2.5× slower with the same result |
| `pins` | from the library | Pin-name rules for every part, over the [pin-name library](#pin-names-and-footprints): `family` (a library entry, e.g. `xilinx`), `bank` (regex on pin functions, group 1 is the bank), `clock` (clock-capable pins), `power` (regexes of power / ground pin names). For quick use without a library file |
| `library` | none | Extra pin-name library folder(s), relative to this file. A file there replaces the library entry with the same `name` |
| `series_refs` | `^(R\|FB\|L)\d` | 2-pin series parts a bus may pass through (both nets count as the bus) |
| `connector_refs` | `^(J\|P\|CN\|TP\|X)\d` | connectors and test points: their pins get reserved escapes |
| `passive_refs` | `^(R\|C\|L\|FB\|D\|LED\|TP)\d` | parts that are never the end of a bus (`detect`, `plan`) |
| `pair_crossover` | `false` | `true`: a differential pair whose P and N swap sides between the ends is routed together with a via crossover (at a layer change of the pair: one via per net; without one, N dives under P with two vias), instead of as two single nets. `report.md` lists these pairs. Also a stage key |
| `pair_suffixes` | `[["_P", "_N"], ["+", "-"], ["_P_C", "_N_C"]]` | name endings of differential pairs for `pairs: "auto"` (`_P_C`/`_N_C`: a lane after its AC coupling caps) |
| `cleanup` | `{"duplicate_vias": true}` | fixes to the working copy of the input board before routing: `duplicate_vias` drops a via closer than the board's hole-to-hole minimum to another via of its net (left by an earlier tool), keeping the one with tracks, else the first; two that both have tracks stay and are reported. What it dropped is in `report.md`. The input board is never written; when nothing is dropped the run works on the input board itself |
| `zones` | none | copper zones added to a working copy of the board before routing (power islands, plane extensions); see [Zones](#zones) |
| `kicad_python`, `kicad_cli` | found | KiCad's python (with `pcbnew`) and `kicad-cli`, when they are not where KiCad installs them (or set `KICAD_PYTHON` / `KICAD_CLI`) |
| `finish` | `{"rounds": 3}` | rounds of "route what KiCad still reports unconnected, add vias to the planes"; `power_nets` (regexes) and any stage key, e.g. `"net_layers": {"RF": ["F.Cu"]}` or `"pairs": "auto"`. The finish rounds set `unlock_buses` (the bus pin swaps are fixed by then, so a hotspot round may rip bus tracks that wall a net in and route both again); `"unlock_buses": false` keeps the bus routes. Finish rounds run without hotspot rounds unless `"hotspots": true`. `nets` is merged into the finish rounds' selection (what KiCad still reports unconnected): `"nets": {"exclude": [regex, ...]}` leaves nets you route by hand (USB pairs, RF) out of the finish rounds, the plain pass and the island pass; the diagnosis lists them as `excluded`. To also keep their copper from being ripped, put them in `protect`. `plain_pass` (default true): after every finish round, every net still unconnected is routed alone with the plain rules (no hotspot map, no unblock, no via spots kept for others). A power net gets its own fan-out, then each unconnected pair KiCad reports for it is routed end to end (`plain_pairs`, default 12 per net). A trial's copper stays only when KiCad's real unconnected count drops by more than the dangling ends it adds and no other violation rises. `tidy` (default true): the tidy-up at the end of a run, `stubs` then `straighten` below, so the tracks look hand-routed; `false` (or `pcb-router run --no-tidy`, MCP `run(no_tidy=true)`) skips both. The log, `report.json` (`tidy`) and `report.md` ("Tidy-up") give segments, track length and 90 degree corners before and after, the stubs removed and the corners chamfered. `straighten` (default on): after the stubs, fewer and straighter tracks, as `pcb-router straighten` does (the router's own locked tracks too, the user's not), in up to `passes` (4) passes until nothing changes; then each 90 degree corner left is cut with a 45 degree piece (at most `chamfer_max`, 1 mm, and half of each piece) where the clearances allow (`"chamfer": false` keeps them). Differential pairs, `impedance` nets and RF net classes (`layout_rules.rf_classes`; `"rf": true` includes them) stay as routed; `{"exclude": [regex, ...]}` leaves more nets alone (controlled impedance, length-matched groups). `false` turns it off. `stubs` (default on): after the cleanup, the track ends are tidied, as `pcb-router stubs` does: a track whose end connects only to a copper pour (or to nothing) is removed, unless it is the only way its pad reaches the net (then the report says to give the pad a via); an end beside a small pad (within `snap_max`, 1 mm) is extended to the pad centre; pieces shorter than `short_factor` (2) widths lying on one pad or via are removed; collinear runs merged. Locked tracks stay, except the router's own. Kept only when KiCad's DRC is no worse. `{"merge": false, "snap": false, "short": false, "pour": false}` turn the steps off one by one. After straightening, a router-added segment inside a same-net pour can be removed when a fresh fill still covers its full width and strict DRC and connectivity checks pass. Nets with pre-existing tracks and length-controlled nets are excluded. Disabling `pour` also disables the covered-track check. |

## Zones

`zones` adds copper zones to a copy of the board before anything else runs, so the planes stage and the
routing see them: a power island under a BGA, a plane extended to reach a cluster of balls. The input
board is never written; the copy is `<out>/work.kicad_pcb`, rebuilt only when the board, the zones or
`cleanup` change.

```json
"zones": [
  {"net": "+1V8", "layer": "In4.Cu", "poly": [[3.6, 63.0], [7.2, 63.0], [7.2, 64.8], [3.6, 64.8]]},
  {"net": "+1V1_D", "layer": "In4.Cu", "poly": [[8, 20], [14, 20], [14, 24], [8, 24]], "priority": 3, "template": "none", "clearance": 0.25}
]
```

| key | default | |
|---|---|---|
| `net`, `layer`, `poly` | required | the net, a copper layer, and the outline: `[x, y]` points in mm, board coordinates (as KiCad shows them) |
| `priority` | one above the other nets' zones it overlaps on that layer | KiCad's zone priority: the higher one fills where two overlap |
| `template` | `existing` | `existing`: copy the net's largest zone on that layer (clearance, thermal relief, minimum width, island removal); `none`: a new zone with KiCad's defaults |
| `clearance`, `min_width` | the template's | mm |
| `name` | `pcb-router zone <k> <net>` | the zone's name in KiCad |
| `pad_connection` | the template's | `solid`, `thermal` or `none`: how pads of the net connect to the zone |
| `drop_close_vias` | `true` | same-net vias inside the zone that are closer than the board's hole-to-hole minimum to another and have no track are removed (the zone made them redundant) |

Then every zone is refilled. The `cleanup` of the input runs in the same step. `pcb-router zones
route.json` does only this and shows the result: the
filled area per zone, KiCad's DRC items on the new zones (isolated copper, clearance, hole-to-hole) and
`<out>/zones.png`. Before routing, a new island with no via of its net yet shows as isolated copper; the
planes stage adds the vias. `check` gives an error for an unknown net or layer, an outline with no area,
or `template: "existing"` with no zone to copy, and a warning when a zone holds no pad of its net (on
any layer: the planes stage gives a pad on an outer layer a via down to the zone) and touches no via or
zone of it on that layer (it would stay isolated; the warning names the nearest zone of the net and how far it is) or overlaps another net's zone at the same priority.

## Layout rules

`layout_rules` holds rules for mixed-signal and RF boards. Each rule is written per net class
(the KiCad project's netclasses; a regex that must match the whole class name, or a KiCad wildcard such
as `RF_*`) and per region. The router follows them while it routes. `pcb-router layout-check` checks
any board against them: a board routed by hand, a run's result, the input. The MCP tool
`layout_check` does the same. `report.md` of a run gets a "Layout rules" section, and `layout.json`
holds the details.

```json
"layout_rules": {
  "regions": [{"name": "RF end", "box": [138.9, 53.9, 161.1, 74.3], "allow_nets": ["^GND$", "^\\+1V3_B$"]}],
  "reference": [{"classes": ["AD_DATA"], "skip_parts": ["U1", "U2"], "mode": "require"}],
  "fence": {"pitch": 1.0, "reach": 1.0},
  "groups": {"sets": {"TX": {"refs": ["T3", "T4", "J9", "J10"]}, "RX": {"refs": ["T1", "T2", "J7", "J8"]}}, "min_gap": 5.0},
  "pads": {"want": "solid"},
  "courtyard": {"min_gap": 0.2},
  "mating": {"keepout": 2.0, "max_height": 1.0},
  "diff_pairs": {"per_class": {"PCIE_85": {"length_tol": 0.1}}}
}
```

| key | default | |
|---|---|---|
| `rf_classes` | `(.*_)?RF(_.*)?` | the RF netclasses: RF, RF_50, RF_DIFF, LORA_RF ... The default for `fence`, `pads` and a region's `allow_classes` |
| `ground` | GND, AGND, ... | regex of the ground nets |
| `regions[]` | none | keep-out regions. Give the shape as `poly` (`[[x, y], ...]` mm), `box` (`[x0, y0, x1, y1]`) or `rule_area` (the name of a KiCad rule area on the board, so the region lives in the board). Only nets of `allow_classes` (default: the RF classes) and `allow_nets` (regexes, default: ground) may enter. List the supplies that feed the RF parts there. `layers`: the layers it holds on (default all). `mode`: `keepout` (the router keeps the other nets out), `cost` (they pay `cost` per cell) or `check` (only the check). A net with one of its own pads inside has to enter: it pays `cost` (20) per cell there instead, so it takes the shortest way in. The check names that part as a warning: move it out, or allow its nets |
| `reference[]` | none | single-ended fast nets (`classes`, `nets`) and their reference plane (`plane_nets`, default ground). The router keeps these nets on each layer's area that has plane fill on an adjacent layer (`mode` `require`; `prefer`: `cost` per cell outside it; `check`: no routing rule). `need`: `either` adjacent layer (default) or `both`, for a stripline between a split power plane and ground. `skip_parts` (regexes, with `skip_margin` mm) exempts BGA fields; the net's own pads and vias are exempt within `own_margin` (0.6 mm, the antipads). The check reports every stretch longer than `min_run` (0.5 mm) with no plane next to it, with the net that is there instead and a stitching cap to suggest. It also reports every place a track crosses the edge of a fill on an adjacent layer (a split, the edge of a pour): an error when the other adjacent layer has no ground there, else listed only. Per layer it gives the share of track with no reference, and the signal layers that have a solid ground plane next to them. `prefer_ground` (with power nets in `plane_nets`): track referenced only to a power plane is a warning naming the layers with ground next to them, and the router makes it dearer (`cost`). `avoid_split`: the class stays off every layer next to a split plane (two or more nets each pouring at least `split_share`, 5 %, of the board): the check reports each net on such a layer (an error with `require`), and the router keeps the nets off those layers but for their own pads (hard with `require`, `cost` with `prefer`) |
| `fence` | on | a ground via fence along RF tracks (`classes`, `nets`; default the RF classes). Check: track length with no ground via within `reach` (1 mm) of its edge, outside the RF parts' outlines; flagged past `min_len` (1 mm). Routing (`reserve`, default true): other nets keep out of a strip along the RF copper already on the board, on every layer, so the fence has room. `pcb-router fence board.kicad_pcb out.kicad_pcb` writes a copy with the fence: a via of `net` (GND) every `pitch` mm on both sides, `gap` mm (at least the netclass clearance) from the track's edge, only where it keeps every clearance, lies in a ground fill, and has no ground via close by already. `via`: `[d, drill]`, default the board's. `false` turns it off |
| `groups` | none | `sets`: named groups of parts (`refs`) and nets (`nets`, `classes`) that must stay apart, e.g. TX and RX. Copper of two sets closer than `min_gap` (5 mm) is an error with nothing between them and a warning with ground vias between |
| `pads` | `{"want": "solid"}` | the ground pads of RF parts (a part with a pad on an RF net) connect solid to the zone that holds them (the highest priority there), not through thermal reliefs. The check flags the others. `fix` (default true): the router's working copy sets them solid where the pad and its footprint inherit the zone's setting. A setting made on purpose in the footprint is kept and still flagged. `false` turns it off |
| `silk` | on | silkscreen text (references, values and board texts, visible ones): off the board or cut by its edge (error), over a solder mask opening (`mask`; the fab clips it), lower than `min_height` (0.8 mm) or thinner than `min_stroke` (0.15 mm). User-facing parts need a label: their reference on the silkscreen, or a board text within `label_reach` (3 mm). Which parts: references matching `label_refs` (J, P, CN, USB, SW, BTN, TP, LED, BT, K) and footprints matching `label_footprints` (LED, TestPoint, Button, Switch); `skip_refs` leaves some out. `false` turns it off. Silkscreen text over other silkscreen (other texts, lines, the part's own outline: KiCad's `silk_overlap`) is a warning. `pcb-router silk board.kicad_pcb --config route.json` writes a copy with the reference texts fixed: moved to a free spot around the part (`step`, 0.25 mm; `edge_gap`, `gap`, `mask_gap` the clearances), shrunk to `min_height` if that is what fits, hidden when nothing fits (`hide`, default true); references of user-facing parts shown (`show_labels`), within `reach`; silkscreen lines cut back from pads and from larger parts' silkscreen (`clip`). Its own footprint graphics (pin-1 marks, outlines drawn in the library) it leaves alone |
| `courtyard` | on | courtyards of parts on the same side that overlap: an error, unless the pair is allowed (`allow`: `[["J1", "C1.*"], ...]`, regexes on the references, either order) or a part is (`allow_refs`). `min_gap` (mm, default 0): closer than this is a warning, and the courtyard fixer (`fix_courtyards`) moves a part this far clear when it has the room, else only clear. Copper pads of two parts closer than `pad_gap` (0.20 mm, pad outlines, paste-only pads and fiducials skipped): different nets an error (assembly risk: solder bridges), the same net closer than `same_net_gap` a warning; the message names both pads and their nets. `missing`: a part without a courtyard is a warning |
| `mating` | on | U.FL / MHF / I-PEX style connectors (`parts`, matched on value and footprint) need room for the plug and its extraction tool: a part on the same side within `keepout` (2 mm) of the connector's courtyard and taller than `max_height` (1.5 mm) is an error (baluns, passives and other low parts are fine). On the cable side the zone reaches further: `exit_keepout` (5 mm) from the courtyard, `exit_width` wide (default the courtyard plus 2 `keepout`). The cable side is `exit: {"J5": 90}` per connector or `exit_angle` for all, degrees in the footprint's own frame (0 = its +X, 90 = its -Y), turned with the part; without it the zone is round. The height comes from the part's `Height` field (also `Component Height`, `Max Height`; set one to override a wrong model), else its 3D model (STEP or VRML bounding box, found through `${KIPRJMOD}`, the environment, the KiCad install or `model_dirs`; the model's scale, rotation and offset applied), else an `H<mm>` in the model's or footprint's name. A part of unknown height that close is a warning (`unknown: "ignore"` drops it); `skip` (fiducials, mounting holes, test points) is never flagged |
| `widths` | on | one track width per net: the width of its netclass (the class's diff-pair width for a pair net). Short segments (up to `neck_len`, 1 mm) that end at a pad of the net (within `neck_reach`, 0.5 mm) and are narrower are neck-downs and don't count. More than `max_changes` + 1 widths (default: one) is a warning, and so is one width that is not the class's. `skip_nets`, `skip_classes` leave nets out |
| `diff_pairs` | on | pairs found by name (`pairs: "auto"`, endings `_P`/`_N` and `+`/`-`, or `suffixes`) or listed (`pairs: [["TXP", "TXN"], ...]`, names or regexes). Per pair: P and N lengths that differ by more than `length_tol` (0.5 mm) are an error; more than `max_uncoupled` (3 mm) of track that is not side by side at the class's diff-pair gap (within `gap_tol`, 0.03 mm) is a warning, with the gap the pair keeps instead; tracks away from the pads not at the class's pair width (`width_tol`) are a warning. `per_class` overrides any of these per netclass (`{"PCIE_85": {"length_tol": 0.1}}`); `gap`, `width` override the class's. PCIe care, per pair: `symmetric` (default on) wants the same number of vias on P and N and the same length per layer (within `length_tol`); `return_via` (1.0 mm, `false` off) wants a ground via that close to every signal via; at each fan-out (the pads of the pair in clusters: the AC caps side by side, a connector's pins, the balls) each line may leave the pair gap for at most `fanout_max` (1.5 mm) within `fanout_reach` (1 mm) of the pads, and both lines by the same amount within `fanout_skew` (0.5 mm). A reference plane with no breaks under the pair: a `reference[]` rule for its class |
| `slivers` | on | pours that break into small pieces after the fill: a piece smaller than `min_area` (1 mm²) or nowhere wider than `min_width` (0.3 mm) is a warning (remove it with a keep-out or a larger minimum width on the zone, or join it); a piece held by fewer than `min_vias` (2) vias and no pad or track is a warning (stitch it, or don't pour there). `nets`, `layers` (regexes) limit it; `max_list` (20) flags, the rest counted. The summary gives pieces per net and layer |
| `via_in_pad` | on | a via in a copper pad (at least `overlap`, 25 %, of the via on the pad) is fine on BGA balls (an area-array part at `bga_pitch`, 1 mm, or less), exposed or thermal pads (the large pad of a part, at least `exposed_area` mm² and `exposed_ratio` times its median pad) and ground pads of RF parts (`rf_ground`); anywhere else it is a warning: use a short dog-bone (`allow_refs` exempts parts). Every via in a pad needs filled and capped vias: no warning with `fab.filled_vias: true` or `fab.house: "jlc"` on 6 or more layers (JLC does it by default there); a warning on fewer layers at JLC (blocks manufacture: a paid option to order) and with no fab profile |
| `via_pad` | on | vias closer than `gap` (0.15 mm) to a copper pad of another net: listed closest first (the DRC minimum passes; this is the margin the board house and the assembler like). Below `risk` (0.12 mm) an assembly risk, else for review |
| `geometry` | on | per net and layer, counted: `t_junctions` (a track end in the middle of another segment, not at a pad or via: branch there instead), `angles` (segments not at a multiple of 45°, `angle_tol` 1°), `arcs`, `acute` (two segments meeting at less than 90°: acid traps), `collinear` (two segments in line that could be one; `pcb-router stubs` merges them) |
| `assembly` | on | `fiducials` (2): fewer on a side with SMD parts is a warning; an exposed pad over `paste_area` (4 mm²) with a single paste opening over more than `paste_max` (80 %) of it is a warning (split it into windowpanes). `pcb-router dfm board.kicad_pcb --config route.json` lists what an assembler would flag (pad gaps, vias near and in pads, tall parts at connectors, missing courtyards, fiducials, paste), ranked blocks manufacture / assembly risk / cosmetic |


`drc_gate` (top level) is KiCad's DRC on the routed board as a gate. The run fails (exit code 3,
`exit_code`) when our copper caused a violation in `fail_on` (shorts, crossing tracks, dangling tracks
and vias, clearances; the types are KiCad's), and on any `fail_any` violation wherever it comes from
(shorts, crossings, `track_dangling`, `via_dangling`). With `strict` (default true) the gate runs KiCad's DRC
a second time with the checks a project may have turned off forced back on (`silk_edge_clearance`,
`missing_courtyard`, `courtyards_overlap`, the dangling checks and others), and report.md lists the checks the
project ignores and what the strict run finds. What is left open (every unconnected item, zone-to-zone ones
too, and the dangling ends of partial routes kept on purpose) is listed in report.md "DRC gate"
and fails the run too with `"unconnected": true`. `"drc_gate": false` turns it off.
`pcb-router drc-gate board.kicad_pcb` runs the gate on any board (read-only, exit 3 when it fails).

Findings of `layout-check` are grouped by impact in the report: **blocks manufacture** (DRC-class
errors: shorts, clearances, silk off the board), **assembly risk** (pad gaps between nets, tall parts at a
U.FL) and **cosmetic or review** (warnings, unknown heights, same-net pad gaps).

Where the decoupling distance lives: `decap` above (`pcb-router decap-check`) checks placement, by
value and supply with `decap.limits`. Run it after every placement change, the router's own moves
included. A board's own placement scripts can call `pcb-router decap-check board.kicad_pcb --config
route.json --json` and stop on an error.


## Ripping up existing copper

The tracks a board already has (from KiCad, or from an earlier run) are fixed by default: a stage's rip rules
(`rip_stage_nets`, `rip`) only take the copper the run routes itself (and vias). To improve a routed or partly
routed board, let them take the board's own tracks too:

```json
"rip_existing": {"classes": ["AD_DATA"], "flagged": ["em", "layout"], "locked": ["^/RF"]}
```

| key | default | meaning |
|---|---|---|
| `all` | false | every net (`"rip_existing": true` is short for this) |
| `nets`, `classes` | none | the nets matching these regexes, the nets of these netclasses |
| `flagged` | none | the nets the checks flag on the board as it is, before the first stage: `em` (`pcb-router em-check`: a victim over its crosstalk budget; needs `electrical`), `layout` (`layout-check`: an error that names a net, such as a track in a keep-out region or off its reference plane; needs `layout_rules`. A missing via fence is not flagged: `pcb-router fence` adds the vias, a new route would not), `drc` (KiCad DRC: a track or via in a clearance, short, crossing, hole or edge clearance violation). `true`: all three. The log lists each net and why |
| `flagged_nets` | none | more nets by name, e.g. from a check run elsewhere (the run adds the ones it finds here) |
| `locked` | none | net regexes whose board copper stays. `protect` and `protect_classes` (RF by default, unless `classes` names the class) count as locked too. A flagged net whose copper stays (one of these, or every track of it locked in KiCad) leaves the flagged set, and the log says so: routing it again would only add a second route next to the old one |
| `honor_locked` | true | a track or via locked in KiCad stays |
| `enabled` | true | false turns it off and keeps the rest |

The selected nets' tracks go when a rip rule of the stage matches them: the stage's own nets
(`rip_stage_nets`, on by default) or `rip`. The apply step removes the same tracks from the output board and
keeps the locked ones. The unblock step and the hotspot phase still leave board tracks alone. A stage routes the flagged nets with
the net selector `{"flagged": true}` (next to `match`, `touching`, ...), e.g. a stage that only re-routes them:

```json
"rip_existing": {"flagged": ["em"]},
"stages": [{"name": "fix", "nets": {"flagged": true}, "layers": ["F.Cu", "B.Cu"], "vias": "all", "iters": 120}]
```

A stage may set its own `rip_existing` (`false` keeps the board copper fixed in that stage). With
`electrical`, the copper that stays (the board's other tracks, earlier stages) counts as aggressor and victim
for the nets being routed, so a victim is moved away from a fixed aggressor.

## parts

Keyed by reference. Every BGA that `detect` finds is handled even if it isn't listed; list a part
to change its escape or to give it flexible pins.

`detect` takes a part as an area array when its SMD pads (16 or more, at a pitch of 0.3 to 1.3 mm) fill at
least 0.45 of their pitch grid (a BGA; a checkerboard counts at its diagonal pitch), or when a second row of
pads runs about one pitch in from the outline on at least 3 sides, with at least half as many pads as the outer
row (a staggered dual-row part like the nRF52840 aQFN-73, a BGA with an empty center). A QFN or QFP, with one
row per side and its exposed pad deeper in, is not one. `area_array` overrides this per part, and `check`
warns about an `escape` (or a stage's `escapes` entry) that no area-array part takes.

| key | meaning |
|---|---|
| `area_array` | `true`: handle the part as an area array (escape plan, fan-out, reserved escapes, kept out of the local stage) even when `detect` does not find one, e.g. a sparse or staggered ball field. `false`: never, even when `detect` does |
| `escape.via_in_pad` | via in the ball pad (needs filled and capped vias at fab). Default true at 0.65 mm pitch and below. `"power"`: only the power and ground balls; `"inner_rings"`: only balls of ring `vip_ring` (3) and deeper, where dogbones have no room |
| `escape.dogbone` | `diag`: a via on the diagonal between four balls. `radial`: around the pad (passives) |
| `escape.sides` | `["F"]` / `["B"]`: only escape pads on that side |
| `escape.min_ring` | escape only pins at this ring or deeper (1 = outer row). Outer-row pins can leave on the surface |
| `flexible[]` | pin groups that may trade nets |
| `pins` | pin-name rules for this part only (same keys as the top-level `pins`) |
| `footprint` | escape defaults from a library footprint (its `match` string) or given here: `{"pitch": 0.8, "escape": {"via_in_pad": false}}` |

### Pin names and footprints

What a pin function means comes from the **pin-name library**, one JSON file per vendor or family in
[`pcbroute/library/`](../library/): how to recognise the family from its pin names
(`detect`), the I/O bank in a pin name (`bank`, group 1), clock-capable pins (`clock`), power and
ground pins (`power`), and escape defaults for known BGA footprints. It ships with AMD Xilinx
(7-series, Spartan-6, UltraScale clock pins), Lattice iCE40 and ECP5, Intel MAX 10, Efinix Trion and
Cologne Chip GateMate, as KiCad's own symbols name their pins. Where the name has no bank (ECP5,
MAX 10, Trion), give it with `pins.bank` or a flexible group's `pins` regex.

`plan` uses it to make one flexible group per bank a bus uses, with clock nets only on clock-capable
pins; `detect` prints each BGA's family. The nets on an FPGA's power and ground pins are power nets
(plane vias, never routed as signals), whatever they are called.

Later wins, by entry `name`: the files that ship, then `$PCB_ROUTER_LIBRARY` (else
`~/.config/pcb-router/library`), then `library` in the config, then `pins` / `parts.<ref>.pins` inline.
A missing family is a pull request away: see [CONTRIBUTING.md](../../CONTRIBUTING.md).

### flexible pins

A flexible group is a set of pins that are electrically equivalent for the nets on them: typically
one FPGA I/O bank. The router may put any net of the group on any pin of the group that is
free or holds another group net. The result is in `route-out/assign.json`; your schematic and your
FPGA constraints have to follow it.

| key | meaning |
|---|---|
| `name` | group name (shows up in reports and `assign.json`) |
| `pins` | regex on the **pin function** (KiCad symbol pin name, e.g. `IO_L13P_T2_MRCC_34`) selecting the pins of the group |
| `nets` | regexes of the nets that may move, or `"bus:<name>"` for every net of a bus |
| `fixed` | pin numbers whose net stays where it is (clock inputs, configuration pins, anything the gateware or the board depends on) |
| `allow` | `{net regex: pin-function regex}`: those nets only on pins whose function matches. For example `{"CLK": "MRCC\|SRCC"}` puts clocks on clock-capable pins |
| `spares` | default true: nets may also move to unused pins of the group |
| `escape` | overrides of the part's escape for these pins |

What the router doesn't know, and you do:

- **I/O standards and VCCO.** A whole bank shares one VCCO. Keep nets with another I/O
  standard in another group.
- **Differential pairs.** A pair must stay on a P/N pin pair. Either mark both pins `fixed`, or
  `allow` the `_P`/`_N` nets only on `_P`/`_N` pins and check the result.
- **Clocks.** Use `fixed` or `allow`.
- **Pins the configuration or other boards depend on.** Mark them `fixed`.

### flexible pins from the XDC and the package file

`pcb-router fpga-groups` writes these groups for you from the FPGA vendor's package pinout file, your
constraints file and the board (MCP: `fpga_swap_groups`):

```
pcb-router fpga-groups --pinout xc7a35tcsg325pkg.txt --xdc pins.xdc --board board.kicad_pcb \
    [--critical 'ADC_FRAME|DDR_'] [--report groups.md] [--write route.json]
```

- **Package file:** AMD/Xilinx `<device><package>pkg.txt` (7-series and UltraScale, from AMD's package
  files page). `pcb-router fpga-pins <file>` shows what it read: per ball the bank, I/O type (HR/HP),
  differential pair, clock-capable class (MRCC/SRCC), VREF, DQS and configuration roles. Intel pin-out
  and Lattice pinout files are not read yet; write those groups as above.
- **XDC:** `PACKAGE_PIN` (or `LOC`), `IOSTANDARD`, `-dict {...}`, `get_ports` with bus indexes, braces and
  wildcards, `create_clock`, `CONFIG_MODE` and the other `[current_design]` properties, `INTERNAL_VREF`
  per bank. DRIVE, SLEW and the like are kept as information. Tcl variables, loops and procs are not
  evaluated (listed as lines not evaluated).
- **Board:** optional but recommended (no KiCad needed): the groups then name the board's nets, see which
  pins are free, and a pin with a net the XDC doesn't name keeps it. Without it the nets are `(^|/)PORT$`.

What it decides, per port, with the reason in the output (`--report` writes them as a table):

| | |
|---|---|
| one group per bank and I/O standard | named `bank34`; when a bank holds two standards, `bank34_SSTL15` and `bank34_LVCMOS15` with `spares: false` (each only swaps among its own pins). Standards of different VCCO in one bank, or a standard the bank type can't do (LVCMOS33 on HP, LVDS on HR), are errors |
| clock inputs | `create_clock` ports, and ports named like a clock (`CLK`, `CLOCK` ...) on a clock-capable pin, are `fixed`; `--clocks allow` lets them move to another clock-capable pin of the same class (`allow`). A port named like a clock on a plain pin is taken as data, with a note |
| transceivers | GT lane and reference-clock pins: fixed, never in a group |
| configuration | the dual-purpose pins of the XDC's `CONFIG_MODE` (SPI x4: D00-D03, FCS_B; BPI: address and data; SelectMAP ...), EMCCLK when `EXTMASTERCCLK_EN` is set, and PUDC_B: fixed when a port is on them, kept free (`fixed`, no net) when not. Without `CONFIG_MODE` the SPI x4 pins are kept as a precaution |
| VREF | a bank with an SSTL/HSTL/HSUL standard and no `INTERNAL_VREF` keeps its VREF pins free; a port on one is an error |
| differential pairs | `_P`/`_N` ports, or a differential standard: both pins fixed (the router swaps single pins). `--pairs move` instead allows P nets only on P pins and N on N; check the result with `fpga-check` |
| `--critical REGEX` | ports or nets that must stay (timing-critical, a fixed placement elsewhere) |

`--write route.json` merges the groups into `parts.<ref>.flexible`: a group of the same name keeps its
`escape` settings, its `bus:<name>` entries and its `fixed` pins (a pin you fixed for a routing reason, say a
net that must leave the BGA on one side, stays fixed; `--replace-fixed` drops those), groups it doesn't make
stay as they are, and every change is printed. Nothing is written when there are errors.

After the run, `pcb-router sync ... --xdc pins.xdc --pinout pkg.txt` moves the PACKAGE_PINs and checks the
new constraints against the package before it writes anything; `pcb-router fpga-check --pinout pkg.txt
--xdc new.xdc --before old.xdc [--config route.json]` does the check alone: every port on a real ball and
no two on one, one VCCO per bank, VREF pins free where needed, clocks on clock-capable pins (single-ended on
the P side), pairs on one P/N pair, configuration pins untouched, every move within its bank, fixed pins
unmoved. It is a fast check, not Vivado's: run the vendor's pin check on the result.

## buses

| key | default | meaning |
|---|---|---|
| `name` | `bus<k>` | name; `"bus:<name>"` in a flexible group refers to its nets |
| `between` | | two parts. Its nets are every net joining them directly or through a 2-pin series part (R, FB, L), plus the net on the far side of that part |
| `nets` | | instead of, or on top of, `between`: net regexes |
| `exclude` | | net regexes to leave out |
| `layers` | `layers.bus` | preferred layers. The other signal layers stay allowed at a higher cost |
| `width` | netclass | track width |
| `vias` | `"none"` | `none` / `all` / [net regexes]: vias in the bus. Escape vias at the BGAs don't count |
| `repair_vias` | `"all"` | nets that may use vias in the last repair pass |
| `repair_tries` | `20` | orders tried by the repair pass. A net is kept only when no net overlaps, in either direction; a net that still overlaps is routed once more alone before it is dropped |
| `max_stalls` | `0` | a scenario stops after that many escalations (`stall` passes each) without a better pass; 0: run all `iters` (on a test board the best fan-out scenario improved only after 17 escalations) |
| `stall_freeze` | `false` | on a stall, freeze the nets that overlap nothing for `stall` passes and keep the present cost, instead of relaxing every net (a net failing twice in a row ends the freeze) |
| `exit_lane` | `1.0` | with the via spots: on parts with 4 or more pads, the strip in front of each open pad (outward from the part's centre, this many mm beyond the pad) costs a third of `via_spot_cost` for other nets, so tracks don't run along a pad row and fence its pads in; 0: off |
| `named_blocker` | `true` | unblock: for a net that still does not route alone, rip the copper of one other net near its ends (nearest first: within 2 mm of the ends, then the whole net) when that lets it route alone; that net is routed again in the stage. Earlier-stage copper only with `unlock`, within `unlock_max` |
| `check_connect` | `true` | a routed net whose new copper (tracks, vias, stubs) does not join all its terminals counts as failed, and its copper is not written (log: "not connected: gap of ...") |
| `corridor` | `"auto"` | `auto`: routing outside the hull of both parts (+ `corridor_margin`, 2 mm) costs `corridor_cost` (4). `off` turns it off |
| `flexible` | | names of flexible groups to swap in this bus, besides the ones referring to it with `bus:` |
| any stage key | | `layer_cost`, `net_layers`, `cost_regions`, `novia`, `window`, `init`, `seeds`, `iters`, ... (see below) |

## Stage keys (advanced)

Buses, fan-out entries and `finish` accept these. Their defaults are usually right.

| key | meaning |
|---|---|
| `layer_cost` | `{layer: factor}` on the cost of every step |
| `net_layers` | `{net regex: [layers]}`. The router intersects the stage layers with every matching board and stage rule, including hotspot retries. An empty intersection is an error. |
| `no_escape` | net regexes that get no escape via (e.g. a clock kept on the top layer) |
| `cost_regions` | `[{"poly": [[x, y], ...], "cost": 6, "except": [poly], "layers": [...]}]` |
| `novia` | `[poly]` where no via may go |
| `window` | routing area for this stage |
| `init` | start assignments of the flexible pins to try: `keep`, `lsa` (shortest, crossing-free), `lsa2`, `random` |
| `seeds`, `iters` | scenarios per init and negotiation passes. Scenarios run in parallel (`--jobs`) |
| `hotspot_renegotiate`, `hotspot_renegotiate_max`, `hotspot_margin` | true, 40, 0.5: the hotspot phase also routes again every signal net of the stage whose copper runs through a hotspot window (its box + margin), together with the failed nets there (protected, power and swap-group nets stay) |
| `escape_match` | true: the escapes of a part's stage pins are planned together, as a maximum matching of pins to spots (each pin's spots in its own order, the pins with fewest spots first). One by one, an early pin can take the only spot its neighbour has; four BGA balls share each dogbone spot |
| `hotspot_escape_parts` | true: a failed net's ball on an area-array part with no free escape spot (via in pad or dogbone, per the part's rule): the map names the movable parts whose pads cover its spots (e.g. a pull-up on the other side, under the ball field), and the hotspot phase moves each (out of the ball field first) until the ball has a spot again. The net may still route alone between the balls, so the ordinary blockers never name these parts. Trial offsets that leave every spot covered are skipped before a trial context is built |
| `neckdown` (top level) | []: `[{refs, width: 0.1, clearance: 0.1}]`. Inside the courtyard of each matching part, tracks of a wider netclass (clocks, power) are at most `width` and keep `clearance` to other copper, so they pass between 0.8 mm balls (a 0.18 mm track with 0.15 mm clearance needs 0.48 mm; two balls leave 0.40). Tracks are split where they cross the courtyard edge, so only the piece inside is narrow. The routed boards get a `.kicad_dru` with the same rule (tracks inside may go down to `width`, or to `fab.min_track`, else the project's minimum track width, when that is lower; no upper limit, since a wider track entering the courtyard is legal; `intersectsCourtyard`, a copper pour's own outline does not count as inside, so pours keep their clearance outside the region), on top of the project's own rules. `pcb-router check` (and `explain`) names the parts whose pads the netclass track can't leave on the router's grid (a 0.4 mm pitch QFN with 0.2 mm tracks and clearance) and the `width` that frees them |
| `passive_via_in_pad` (top level) | false: no via in or touching a pad of a part that is not an area array (the router keeps its vias off them too). true: power / ground pads get their plane via in the pad itself first, then the radial spots around it. "all": every pad, signal pads too (a via straight down from a resistor under a BGA ball). Needs filled, capped vias in the fab spec. Area-array balls follow the part's escape rule |
| `fab` (top level) | {}: what the board house builds, some of it at extra cost. `via`: the via every stage places, `[diameter, drill]` (default: top-level `via`, else the project's Default netclass via, else `[0.35, 0.2]`). `via_in_pad`: `false`/`"none"` never (area arrays escape with dogbones, passives radially), `"bga"` (default) area arrays per their escape rule, `true`/`"all"` also passives' power and ground pads. `house` (`"jlc"`, ...) and `filled_vias` (true when the order has filled and capped vias): `layout_rules.via_in_pad` warns about vias in pads the order does not fill (JLC fills them by default from 6 layers). `min_drill`, `min_via`, `min_annular`, `min_track`, `min_clearance`: `check` reports an error for a via, bus width or neck-down below them. Typical extra-cost options: via in pad (filled and capped), drills below 0.3 mm, tracks or clearances below 0.1 mm, more than 6 layers. One via size per board for now |
| `half_routed` | true: with `nets.unrouted_only` (the fan-out stages), a net that already has copper but that KiCad reports unconnected stays in the stage and is joined piece to piece. Before, such nets (a few stubs from the schematic or placement) waited for the finish rounds, after the stage had taken the room around the part |
| `pmul` | 1.3: growth of the congestion pressure per pass. A dense fan-out that ends a stage with nets still overlapping converges better with a slower ramp (1.1-1.15) and more `iters` |
| `hotspot_cut_margin` | 2: capacity per hotspot. Cuts across the hotspot's long side (a quarter, half, three quarters), this many mm longer than its box on both ends; per stage layer the free stretches of the cut (against copper the stage doesn't own) hold floor(length / pitch) + 1 tracks. The log and the report's hot spot table give the tightest cut: tracks that must cross (the stage's crossings plus the failed nets' paths) against that room. Over capacity means routing the same nets again won't fit: parts, layers or the pin plan have to change. A heuristic: tracks can pass beyond the cut's ends |
| `layer_dirs`, `layer_dir_cost` | none, 0.5: preferred direction per layer (`{"In2.Cu": "h", "In5.Cu": "v"}`); a step across it costs 1 + cost (diagonal 1 + cost / 2). Also a top-level key for all stages |
| `fill_seeds` | true: add seeds (per init, in turn) until every worker has a scenario |
| `swap_p`, `reloc_p` | how eagerly crossing nets swap pins and failing nets move to spare pins |
| `viacost`, `turn`, `pmax` | search costs |
| `unblock` | default true: rip or move what walls in a net before routing |
| `rip_existing` | the board tracks this stage's rip rules may take, as the top-level key (which applies when the stage has none); `false`: fixed in this stage |
| `nets.flagged` | true: the stage also routes the nets `rip_existing.flagged` found |
| `lock` | default true: the stage's copper is locked in the output, so later rounds leave it alone |
| `pairs` | `"auto"` (nets `X_P`/`X_N` or `X+`/`X-`) or `[[P, N], ...]`: route each pair together, at the netclass `diff_pair_width` / `diff_pair_gap`, with via pairs. Needs two pads per net; anything else is routed as two nets |
| `pair_width`, `pair_gap` | override the netclass pair width and gap |
| `pair_breakout` | 3.0: how far from the pads (mm) the pair may start |
| `pair_crossover` | the top-level key for this stage: a pair whose P and N swap sides gets a via crossover |
| `stall` | 20: passes without a better result before the stage escalates |
| `escalate` | `{"vias": true, "layers": true, "keep_novia": [regex]}`: on a stall, nets still fighting may use vias / every signal layer. `false` turns escalation off |
| `solved_grace` | 15: once one scenario solves the stage, the others get this many more passes, then stop |
| `hotspot_retries` | 1: the old blind retry (rip loose copper at the overlaps, run the whole stage again); ignored while `hotspots` is on |
| `shuffle_order` | true: scenarios with a seed other than 1 start from a shuffled net order. Without swap groups (the finish rounds) the seed changes nothing else, so every worker would route the same thing |
| `hotspot_own_parts`, `hotspot_move_tries` | 3, 6: the hotspot phase also tries turning (180, 90, 270 degrees in place, right after the first move) or nudging up to 3 of a blocked net's own small movable parts (a pull-up, a series resistor), and tries 6 positions per part |
| `fanout.narrow_width` | 0.15 (at least `fab.min_track`): a power pad that reaches no via and no plane-connected pad of its net at the fan-out width gets one more try at this width; the net keeps it in that stage |
| `fanout.join_pads` | true: a power pad with no room for a via and no plane via in reach is routed to a pad of its net that is on the plane already (KiCad doesn't report it unconnected: a neighbouring ball, a connector finger, a decap pad), as it is to a via |
| `via_spot_cost` | 30: in every stage, each SMD pad (any part type) of a net that a later stage or the finish rounds still have to route gets one planned via spot (the free spot closest to the pad) and its stub; this stage's nets pay this cost there, so they leave the pad a way out. Pads of this stage's own nets (not on an area array, which has its escape plan) get a spot too, which the other nets pay for and the pad's own net doesn't. Spots keep via spacing between them. 0 turns it off. Stage or top level |
| `hotspots` | true: after the stage, the hotspot phase maps where the failed nets fail and what is in the way there (power vias, signal vias, tracks, bus copper, parts, or the stage's own competing routes), acts on each kind (rip copper and route its nets again; rip power vias, give their pads a new plane via and keep new vias out of the failed net's corridor; move parts away from the corridor; keep a net whose pads are all on one outer layer on that layer when that crosses less), then routes only the nets involved again against the rest of the result. Kept only if it scores better. Nets with no way even then are reported as walled in (`fixed`) or blocked only by parts that may not move (`design`), and the finish rounds don't try them again. The map is written to `<out>/hotspots_<stage>.json` and the report |
| `hotspot_rounds` | 2: hotspot rounds per stage; a round that doesn't score better ends them |
| `hotspot_moves` | 4: parts a hotspot round may try to move |
| `hotspot_move_max` | 1.7 × `move_max`: how far, mm |
| `via_keepout` | corridors kept free of new vias of other nets, `[{pts, r, nets}]` (set by the hotspot phase) |
| `anneal_until` | 0.6: pin swaps and relocations fade out over the passes and stop here (a fraction of `iters`, or a pass number), so the last passes converge as plain PathFinder |
| `feasibility` | true: each scenario is also scored by how many nets of the later stages can no longer get through its copper (routed alone, this stage's copper as obstacles), right after its failed nets. `feasibility_max` (80) caps how many are checked |
| `unlock` | true: the last resort of the unblock step. When neither loose copper nor small parts explain why a net can't route even alone, the locked copper of earlier stages in its way is ripped and those nets are routed again in the same stage (at most `unlock_max`, 3). Bus nets are never unlocked unless `unlock_buses` is true; put other nets that must keep their earlier route in `protect` |
| `fanout` | `{"nets": [regex], "refs": regex, "stub_width", "inset", "reach": 5.0, "new_via_reach": 8.0, "route_width", "route_vias": true, "via_plan": true}`: vias to the planes for power pads; a pad with no room for a via goes to an existing via of its net within `reach`, else to a new via placed where its plane is, within `new_via_reach` (those routes may use vias unless `route_vias` is false). For BGAs the via spot is the one that blocks the fewest signal escape lines and lines up with the vias already placed (`via_plan`). All plane vias of a BGA are planned together: the most constrained balls first, then passes that move each via to its best spot given the others; balls of the same rail may share a via (`share`, default true). Before that, every inner signal ball (ring >= `reserve_ring`, default 2) gets one escape spot reserved (`reserve_signal`, default true), so the power vias can't take the only way out; the spots stay keep-outs for the rest of the stage (decap vias, new plane vias, stubs; `reserve_keepout`, default true) |

## When something is left

`report.md` ends with "Not finished": per net the reason and a picture. [troubleshooting.md](troubleshooting.md)
has the longer playbook: how to read a run, the power-pad reasons, and how reruns reuse stages.

| reason | what to do |
|---|---|
| `congestion` | it routes alone: more `iters` or `seeds`, or a bus/fan-out stage of its own |
| `copper` | copper of other nets is in the way (the nets are named): copper this run added, or loose copper of the board. Another finish round (`rounds`), or `rip` it in the config |
| `pair crossover` | the net's pair (named) has P and N on opposite sides at its two ends, so the two tracks must cross: swap P and N at one end in the schematic (lane polarity inversion allows it on PCIe, USB 3, SATA), or route the pair by hand |
| `sealed pad` | a track of the net's width and clearance can't leave a pad (named): the pads around it are too close. Add a `neckdown` rule for the part |
| `parts` | the parts named are in the way: add them to `movable`, raise `move_max`, or move them in KiCad |
| `plane` | power or ground pads that never reach their plane: no room for a via, no via of the net within `fanout.reach` and no free spot in its plane within `fanout.new_via_reach`. Give the parts room, raise `reach`, or add a plane area for the net |
| `excluded` | not tried: `finish.nets.exclude` leaves the net to you. Route it in KiCad |
| `enclosed` | nothing loose is in the way: protected or locked copper, large parts or zone keep-outs. Loosen `protect`, allow more layers or vias for the net (`net_layers`, `vias`), or change the placement |

`pcb-router explain` prints the compiled stages, and `route-out/compiled.json` holds them in full. A
config with a `stages` list instead of `buses` / `fanout` is used as it is.

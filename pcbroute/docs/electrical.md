# Electrical awareness

With an `electrical` key in route.json the router treats tracks as transmission lines, not just copper that
must not touch. Everything is a closed-form model of the stack-up and the geometry, fast enough to evaluate
per routing step. No field solver runs during routing; `pcbroute/em2d.py` (a 2D field solver) is only used
to check the formulas (see [Accuracy](#accuracy)).

```json
"electrical": {
  "classes": [
    {"name": "fast bus", "nets": "^/DATA\\d+$", "z0": 50, "rise_ns": 0.7, "xtalk": 0.05},
    {"name": "clocks", "netclass": "CLK", "z0": 50, "rise_ns": 0.4, "xtalk": 0.02, "return": 2},
    {"name": "5V feed", "nets": "^\\+5V_LOAD$", "current_a": 2.0, "dt_c": 10}
  ],
  "transition_cost": 12,
  "stitch_mm": 1.0,
  "default_rise_ns": 1.0
}
```

## What it does

| | |
|---|---|
| width per layer | `z0`: the width that gives that impedance over each layer's reference planes (microstrip on the outer layers, solder mask included; offset stripline inside). `current_a`: at least the IPC-2152 width for that current at `dt_c` rise. An `impedance` rule with explicit widths still wins |
| crosstalk cost | a net pays per cell for the crosstalk it would pick up (as a victim of every routed net, at their rise time, against its own `xtalk` budget) and cause (as an aggressor of every net with a budget, at its own rise time). A victim's whole budget is worth `detour_mm` (10 mm) of detour |
| fixed copper | the copper that stays in the stage (the board's own tracks, earlier stages) counts too: a routed net pays for running next to a fixed aggressor or victim, and a victim over budget next to fixed copper is routed again. To move existing tracks, see `rip_existing` in config.md |
| rip-up | After each pass, nets with return-path breaks, victims over budget and their worst aggressors are routed again with increased weights (`escalate`). The router ranks passes by legality first, then by electrical score. The stage stops once it is legal and the electrical score has not improved for `patience` passes |
| return path | a cell over a gap or split in the reference plane costs `gap_cost`, and every cell costs `loop_weight` per mm of height over its plane (loop area, a stand-in for radiation). Both scale with the net's edge rate (1 at 1 ns) and its class's `return` weight |
| layer changes | A* adds `transition_cost` (default 12) times the same edge and class weight when a signal via has no modeled return path. Set it to 0 to disable only this cost. |
| report | report.md "Electrical" and `electrical.json`: per net its impedance per layer, worst crosstalk and the aggressor, DC resistance, return-path breaks, loop area and the current check |

`pcb-router em-check <board> --config route.json [--nets REGEX]` gives the same report for any board, routed by
hand or not.

## Layer changes

At each candidate via, the search compares the nominal reference layers on the two sides.
A shared physical plane with copper at that location provides a return path, even when it is
above one trace and below the other. For two separate planes, the search looks for the same
reference net on both at the signal via and at a fixed through via within `stitch_mm` (1 mm
by default, measured on the grid). A GND via can connect two GND planes. It cannot bridge
GND and +3V3. The model gives no credit for capacitors or blind and buried stitches.

The cost is a preference. The router can still take a penalized transition. It places no
additional stitches for this cost. The search uses zone outlines and fixed copper at the
stage, including earlier routes. It skips this cost when it detects no planes. Differential
pairs use the higher return weight after edge scaling at the centre line. Check the final
geometry of each member separately in `electrical.json`. Each via break includes the
reference nets and distance to a compatible stitch, or `null` if none was found.
The router compares passes and stage scenarios using fixed weights, even as retry costs
increase. Each via break adds `transition_cost` and each millimetre of unsupported track
adds `gap_cost`, both scaled by the class and edge rate. These penalties add to the
crosstalk score. A zero weight still allows a warning in the report.

When two finish rounds tie on connectivity and DRC, the lower return score wins.
Cleanup, stub removal and straightening also reject a worse return score. These checks
and `em-check` use KiCad's refilled zones. The JSON report records `reference_source`
and `return_score`. A stitching via must reach the same local copper island on each
reference layer as the signal via. To distinguish a normal clearance hole from a slot,
the check samples a ring around the signal via at its radius plus `track_clearance`
and one to two grid cells. It ignores the hole only when a single connected pour
covers the ring. Different clearance rules can leave warnings worth inspecting.

## Classes

| key | | |
|---|---|---|
| `nets` or `netclass` | | a regex of net names, or a KiCad net class name. A net takes the first class that matches |
| `z0` | none | target single-ended impedance, ohm |
| `rise_ns` | `default_rise_ns` (1) | 10-90 % rise time as an aggressor |
| `xtalk` | none | crosstalk budget as a victim: the largest near- or far-end crosstalk, as a fraction of the aggressor's swing. No budget: the net is never a victim |
| `current_a`, `dt_c` | none, 10 | current (A rms) and the allowed temperature rise |
| `return` | 1 | weight of the return-path costs; 0 turns them off |

Nets without a class are aggressors at `default_rise_ns` and pay nothing for return paths. Power and ground nets
are neither.

## Models

| | formula |
|---|---|
| stack-up | KiCad's board setup (thickness and er per dielectric, copper thickness, solder mask); without one, 1.6 mm FR-4 |
| reference planes | the outlines of power and ground zones per layer, less the other nets' tracks on those layers plus `track_clearance`. A layer is a plane layer when planes cover more than 5 % of it. A track's planes are the nearest plane layers above and below |
| microstrip | Hammerstad-Jensen with the thickness correction; solder mask raises er_eff by 0.17 (er_mask - 1)(1 - exp(-6 t_mask / h)), fitted to the solver |
| stripline | Wheeler's thick-strip formula; an offset stripline is two half striplines (spacing 2h + t) whose capacitances add, each with its own er |
| mutual inductance | the Green's function of a line current over one plane (microstrip) or between two (stripline), averaged over both tracks' widths with a strip's edge-heavy current |
| mutual capacitance | stripline: Cm/C = Lm/L (homogeneous). Microstrip: Cm/C = Lm/L (r_inf + A / (1 + (gap / (c h))^p)), fitted to the solver with and without mask |
| crosstalk | NEXT = (Lm/L + Cm/C) / 4, growing with the coupled length up to v tr / 2; FEXT = len / (v tr) (Cm/C - Lm/L) / 2 (negative on a microstrip, zero in a stripline). Same-layer neighbors only, up to `cut_mm` |
| resistance | copper at 20 C, 1.724e-8 ohm m; vias as a 25 um plated barrel through the board |
| current | IPC-2152 curve fit, A (sq mil) = (117.555 dT^-0.913 + 1.15) I^(0.84 dT^-0.108 + 1.159), the same for inner and outer layers, no plane credit (conservative) |
| loop area | length x height over the plane, plus (gap run)^2 / 2 per gap crossing, plus (distance to the nearest compatible stitch, or a 10 mm estimate when none is known) x depth at a via between different planes with none within `stitch_mm` |

## Accuracy

Closed form against the 2D solver (`python scripts/em_validate.py` prints these tables; the solver at 2.5 um
cells for impedance, 5 um cells in a 3 mm box for coupling; it agrees with a published microstrip within 3 %).

Impedance (ohm):

| line | w | h (mm) | er | mask | closed form | solver | error |
|---|---|---|---|---|---|---|---|
| microstrip | 0.13 | 0.0764 | 3.91 | - | 51.1 | 51.1 | -0.2 % |
| microstrip | 0.20 | 0.1164 | 4.16 | - | 50.7 | 50.4 | +0.7 % |
| microstrip | 0.30 | 0.2000 | 4.40 | - | 54.5 | 53.1 | +2.6 % |
| microstrip | 0.15 | 0.1000 | 4.30 | - | 53.2 | 52.7 | +1.0 % |
| microstrip | 0.13 | 0.0764 | 3.91 | 20 um | 47.9 | 47.9 | -0.0 % |
| microstrip | 0.20 | 0.1164 | 4.16 | 20 um | 48.3 | 48.0 | +0.6 % |
| microstrip | 0.30 | 0.2000 | 4.40 | 20 um | 52.8 | 51.3 | +2.8 % |
| microstrip | 0.15 | 0.1000 | 4.30 | 20 um | 50.5 | 49.8 | +1.3 % |
| stripline | 0.10 | 0.0750 / 0.1088 | 3.99 / 4.16 | - | 41.8 | 42.1 | -0.6 % |
| stripline | 0.10 | 0.1000 / 0.1000 | 4.30 / 4.30 | - | 43.6 | 44.0 | -1.1 % |
| stripline | 0.15 | 0.2000 / 0.3000 | 4.30 / 4.30 | - | 57.1 | 57.2 | -0.1 % |

Coupling of two equal tracks, edge-to-edge gap: NEXT and the FEXT factor (Cm/C - Lm/L) / 2. The last microstrip
block (h 0.2) was not in the data the Cm/C fit was made on.

| line | w | h | gap (mm) | mask | NEXT cf | NEXT solver | error | FEXT cf | FEXT solver | error |
|---|---|---|---|---|---|---|---|---|---|---|
| microstrip | 0.13 | 0.0764 | 0.1 | - | 0.0651 | 0.0663 | -1.8 % | -0.0508 | -0.0519 | -2.1 % |
| microstrip | 0.13 | 0.0764 | 0.2 | - | 0.0299 | 0.0308 | -2.8 % | -0.0317 | -0.0314 | +0.8 % |
| microstrip | 0.13 | 0.0764 | 0.4 | - | 0.0111 | 0.0111 | +0.5 % | -0.0138 | -0.0136 | +1.8 % |
| microstrip | 0.13 | 0.0764 | 0.8 | - | 0.0035 | 0.0033 | +5.8 % | -0.0046 | -0.0042 | +7.7 % |
| microstrip | 0.13 | 0.0764 | 0.1 | 20 um | 0.0747 | 0.0782 | -4.5 % | -0.0315 | -0.0280 | +12.6 % |
| microstrip | 0.13 | 0.0764 | 0.2 | 20 um | 0.0329 | 0.0347 | -4.9 % | -0.0256 | -0.0237 | +8.2 % |
| microstrip | 0.13 | 0.0764 | 0.4 | 20 um | 0.0117 | 0.0118 | -1.0 % | -0.0128 | -0.0122 | +4.8 % |
| microstrip | 0.13 | 0.0764 | 0.8 | 20 um | 0.0036 | 0.0035 | +5.5 % | -0.0043 | -0.0040 | +8.3 % |
| microstrip | 0.20 | 0.1164 | 0.1 | 20 um | 0.0959 | 0.0989 | -3.1 % | -0.0311 | -0.0328 | -5.1 % |
| microstrip | 0.20 | 0.1164 | 0.2 | 20 um | 0.0514 | 0.0498 | +3.1 % | -0.0275 | -0.0306 | -10.2 % |
| microstrip | 0.20 | 0.1164 | 0.4 | 20 um | 0.0202 | 0.0194 | +4.0 % | -0.0188 | -0.0190 | -1.0 % |
| microstrip | 0.20 | 0.1164 | 0.8 | 20 um | 0.0068 | 0.0061 | +12.3 % | -0.0078 | -0.0073 | +7.1 % |
| microstrip | 0.15 | 0.2000 | 0.1 | 20 um | 0.1488 | 0.1619 | -8.1 % | -0.0416 | -0.0280 | +48.8 % |
| microstrip | 0.15 | 0.2000 | 0.2 | 20 um | 0.0936 | 0.0939 | -0.3 % | -0.0328 | -0.0340 | -3.4 % |
| microstrip | 0.15 | 0.2000 | 0.4 | 20 um | 0.0423 | 0.0405 | +4.4 % | -0.0261 | -0.0280 | -7.0 % |
| microstrip | 0.15 | 0.2000 | 0.8 | 20 um | 0.0138 | 0.0125 | +10.3 % | -0.0138 | -0.0139 | -0.4 % |
| stripline | 0.10 | 0.0750 / 0.1088 | 0.1 | - | 0.03857 | 0.03836 | +0.5 % | 0 | 0.00000 | - |
| stripline | 0.10 | 0.0750 / 0.1088 | 0.2 | - | 0.00785 | 0.00768 | +2.3 % | 0 | -0.00000 | - |
| stripline | 0.10 | 0.0750 / 0.1088 | 0.4 | - | 0.00033 | 0.00032 | +4.8 % | 0 | 0.00000 | - |
| stripline | 0.15 | 0.2000 / 0.3000 | 0.1 | - | 0.11971 | 0.12358 | -3.1 % | 0 | -0.00000 | - |
| stripline | 0.15 | 0.2000 / 0.3000 | 0.2 | - | 0.06247 | 0.06318 | -1.1 % | 0 | -0.00000 | - |
| stripline | 0.15 | 0.2000 / 0.3000 | 0.4 | - | 0.01800 | 0.01808 | -0.5 % | 0 | -0.00000 | - |

In short: impedance within 3 %, NEXT within 12 %, FEXT within 13 % for gaps of about h and more. Closer than
that on a microstrip (gap / h below 0.9, outside the fit) FEXT, a small difference of two ratios, can be off
by half. The grid evaluation of a routed board adds up to 10 % on top (tests/test_emaware.py).

## Limits

- Same-layer coupling only: a broadside neighbor on the next layer with no plane between them is not counted.
- Search estimates coverage from zone outlines and fixed tracks. The post-route check samples refilled
  copper on a 0.05 mm grid. Gaps and connections narrower than a grid cell may be missed.
  It checks local continuity only and does not simulate return current or capacitor-assisted transfers.
- Single-ended lines. Differential pairs keep their `impedance` rule widths and gaps.
- Quasi-static TEM: no dispersion, losses or skin effect; FEXT and NEXT as for a matched line.
- Width per layer from the nominal planes: over a gap the impedance differs and the report says so.

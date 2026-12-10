# Example: differential pairs that cross over

A small generated 4-layer board for `pair_crossover` (issue #3): a hub-like part (U1) with four USB pairs on
its right edge, D+ above D-, going to three parts on the right. The nets are synthetic (made by
`bench/make_crossover_board.py`); nothing is routed yet.

| pair | from | to | P and N |
|---|---|---|---|
| USB1 | U1 (top) | J2 (top) | swap sides: both ends on F.Cu, so N dives under P (two vias on N) |
| USB2 | U1 (top) | U3 (bottom) | swap sides: they cross at the layer change (one via each) |
| USB3 | U1 (top) | J3 (top) | same order: routed side by side, no vias |
| USB4 | U1 (top) | J3 (top) | swap sides: both ends on F.Cu, N dives under P |

```
cd examples/pair-crossover
pcb-router run route.json         # under a minute; writes route-out/
```

What to expect: all four pairs routed together, three of them with a via crossover (`report.md`, "Differential
pairs with a via crossover"), 0 unconnected and no KiCad violation from the router's copper. With
`"pair_crossover": false` in `route.json`, USB1, USB2 and USB4 fall back to two single nets each.

`tests/test_example.py` runs this end to end when `PCB_ROUTER_E2E=1` is set and KiCad is found.

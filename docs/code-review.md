# PCB router review

The seven findings from revision `ef3db3f` have fixes and regression coverage in this checkout. The review focused on whether a failed check, stale board data or a routing override could lead to an incorrect result.

## High priority

| Finding | Fix | Regression coverage |
|---|---|---|
| Strict DRC could pass without a report | [The gate](../pcbroute/quality.py#L694) fails when a requested strict check is unavailable. Both the routing command and standalone gate include KiCad's diagnostic. The report only credits completed checks. | Missing, malformed and incomplete reports, nonzero exit, deliberately disabled strict checks and Markdown output |
| A stage could override board-wide layer rules | [Stage setup](../pcbroute/stage.py#L612) intersects all matching rules with the stage layers. An empty result names the affected net and stops routing it. | Valid subsets, an empty list, a conflicting hotspot retry, power fanout and pairs with disjoint rules |
| Failed extraction could reuse a previous board | [Extraction](../pcbroute/__main__.py#L58) writes into a temporary directory on the same filesystem and checks the exit status and JSON structure before atomically replacing the cache. | Old cache with failed, missing, malformed, incomplete and successful fresh extracts |
| Copy-only edits accepted aliases of the input | [Board edits](../pcbroute/boardedit.py#L37) and project sync compare file identities. | Symlinks, hard links, an existing copy and a new path |

## Medium priority

| Finding | Fix | Regression coverage |
|---|---|---|
| Power-net classification leaked between boards | [Net configuration](../pcbroute/nets.py#L21) resets patterns and rebuilds the learned planes per board. | Alternating boards with omitted and empty patterns and signal overrides |
| Project sync could report success without ERC | [Sync](../pcbroute/sync.py#L127) stops before edits when baseline ERC is unavailable. A missing final ERC fails validation and preserves the diagnostic in the report. | Missing baseline and final checks, including a KiCad project sync |
| Cancellation could stop a run owned by another config | [MCP cancellation](../pcbroute/mcp_server.py#L390) checks the config and PID, waits for exit and checks the run record again before recording cancellation. | Shared output directory, signal failure, timeout and successful exit |

The automated cases are in [review regressions](../tests/test_review.py), [MCP tests](../tests/test_mcp.py), [quality checks](../tests/test_quality.py) and [sync tests](../tests/test_sync.py).

## Routing performance

Workers stay alive for one routing command. Plain-pass trials reuse geometry while the source board remains unchanged and refresh the open pairs for each trial. A two-terminal route skips the distance sort and the final tree expansion. Repair keeps fixed copper in place, skips repeated orders and stops if no candidate can be the first net placed. The router still tries other orders when any candidate fits.

### Measured on the build server

The quick regression used `dual-analog-in`, KiCad 10.0.8, Python 3.13.5, native search and eight jobs. The control was the working tree with the return-path changes and before the review fixes. Each version ran once with the same cached input and routing cache disabled. The timing includes final measurements. The subsequent layer-rule tests for fanout and differential pairs cover paths this board does not use.

| Metric | Before | After |
|---|---:|---:|
| Wall time | 351.3 s | 313.5 s |
| KiCad geometry extractions | 39 | 17 |
| Unconnected items | 4 | 4 |
| DRC errors | 91 | 91 |
| DRC warnings | 11 | 11 |
| Vias | 72 | 72 |
| Track length | 734.2 mm | 734.2 mm |

This run took 37.8 seconds less (10.8%). All 704 segment, arc and via records matched after removing UUIDs and sorting. The repository's stored baseline still flags track length in both runs (677.3 mm baseline). Neither the baseline nor its tolerances changed.

## Return-path verification

The new A* cost applies to matched electrical classes. It checks local coverage on a common physical plane or a nearby through via on a net shared by both planes. A nearby GND via cannot clear a GND-to-power change. A four-layer routing test exercises a detour toward a compatible stitch. Other tests cover missing copper at the stitch, a shared plane, the distance boundary, disabled costs, pair matching, consecutive layer changes on one barrel and native/Numba parity.

The search uses zone outlines and fixed copper on a grid. It cannot model transfer through capacitors. Pair offsets, subsequent legalization and cleanup can change the final geometry. Inspect `electrical.json` and run layout reference checks against refilled copper before accepting a route. The follow-up now retries broken return paths alongside crosstalk violations. The final checks use refilled copper to compare tied finish rounds and protect the result during cleanup. See [electrical checks](../pcbroute/docs/electrical.md#layer-changes).

## Review scope

Repository-wide static checks covered tracked Python sources, with focused inspection of search and routing stages, Rust parity, geometry, KiCad extraction and edits, layout and DRC checks, net classification, pin handling, project sync, MCP job control and release packaging. Verification included the repository tests, the release consistency script and extraction of a generated four-layer KiCad board. This was a risk-based review. The timing covers the quick tier only. The new penalty has no hardware or field-solver validation.

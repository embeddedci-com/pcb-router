# Regression suite: real boards

`bench/` measures the router on generated boards; this folder checks it on **real** ones. Each case is an
open-source KiCad board fetched at a pinned commit, with its routing stripped (tracks, vias, zone fills; the
placement, zones, net classes and rules stay). pcb-router routes it with a fixed config, and the result is compared
with a stored baseline, so a change that makes routing worse shows up before it lands.

It runs by hand on a Mac with KiCad 10. A manual GitHub workflow runs the small `quick` tier.

```
make regress                     # every case but the large ones (one to two hours), compared with baseline.json
make regress-quick               # the quick tier only (about ten minutes)
make regress ONLY=rp2040-min     # one case (comma-separated for more)
make regress TIER=large          # the large boards too (an hour or more)
make regress-update              # route and accept the result as the new baseline
```

or directly: `python regress/regress.py run [--only a,b] [--tier quick|full|large] [--jobs 8] [--update-baseline]`.
`python regress/regress.py list` shows the cases with their source and licence. Exit code 1 means a case got
worse than its baseline.

## What it measures

For our routed board, and the same way for the stripped input and the **original human routing** (a reference
column, measured once per board file and KiCad version):

| metric | from | regression when |
|---|---|---|
| `unconnected` | KiCad DRC (zones refilled) | any more |
| `drc_errors`, by type | KiCad DRC, severity error | any more, or an error type the baseline did not have |
| `drc_warnings`, by type | KiCad DRC, severity warning | more than 2 and 10 % |
| `vias` | the board file | more than 2 and 10 % |
| `length_mm` (and per layer) | the board file: segments and arcs | more than 5 mm and 5 % |
| `runtime_s` | wall clock of `pcb-router run` | more than 30 s and 50 % |
| `layout_errors` | `pcb-router layout-check --json`, flags at level error | any more |
| `dfm_blocking`, `dfm_risk` | `pcb-router dfm --json`, flags by impact | any more blocking; risk more than 2 and 10 % |

`lib_footprint_issues` / `lib_footprint_mismatch` are left out of the DRC counts: they depend on which footprint
libraries the machine has, not on the board. The layout-check and DFM columns are `-` when the router has no such
command (they come with the layout-rules work); the run's first line says which checks it found.

A change counts only when it is larger than **both** the absolute and the relative tolerance. A case may set its
own under `"tolerances": {"vias": [5, 0.2]}`. Improvements beyond the tolerance are listed as `better`: accept
them with `make regress-update` so the next run holds the line there.

Output: `regress/work/results.md` (the table), `results.json` (everything), and per case
`regress/work/<case>/`: the stripped `board.kicad_pcb`, `route.json`, `run.log`, `route-out/` (the routed board,
report.md), and `original/` (the human routing's metrics).

## Determinism

Every case runs with `"cache": false` (no learned results between runs), the router's fixed hash seed
(`PYTHONHASHSEED=0`, which `pcb-router run` sets itself) and its fixed seed lists, and the same `--jobs` (8 by
default: the scenario count does not depend on it, but keep it the same anyway). The run records pcb-router's
version and git commit, KiCad's version, the platform and the CPU count with the baseline. Run time depends on the
machine: compare baselines made on the same one.

## Cases

`regress/cases/*.json`, one per board. Boards are never committed here: each is downloaded from GitHub at its
pinned commit into `~/.cache/pcb-router-regress/` (`PCB_ROUTER_REGRESS_CACHE` moves it) and checked against its
sha256. That keeps the repository small and leaves every board under its own licence; the licence is recorded in
the case.

```json
{
  "about": "what the board is and why it is here",
  "tier": "quick",
  "source": {
    "git": "https://github.com/OWNER/REPO",
    "commit": "<full 40-character sha>",
    "path": "hardware/board.kicad_pcb",
    "sha256": "<of the .kicad_pcb>",
    "license": "CC-BY-SA-4.0",
    "license_url": "https://github.com/OWNER/REPO/blob/<sha>/LICENSE"
  },
  "strip": {"zones": "fills"},
  "route": {"layers": {"signal": ["F.Cu", "B.Cu"]}, "finish": {"rounds": 3}},
  "tolerances": {"length_mm": [10, 0.08]}
}
```

- `source`: the `.kicad_pro` and `.kicad_dru` next to the board are fetched too when they exist (net classes and
  custom rules). `extra`: more files beside the board. `route_json`: the board's own route config in the same repo
  (its `board` / `project` / `out` are replaced).
- `strip.zones`: `fills` (default: the zone outlines stay, DRC refills them), `all` (every copper zone goes; rule
  areas stay), `none`. Teardrop zones always go.
- `route`: the route.json keys on top of `{"board", "project", "out", "cache": false}`. Keep it close to what a
  user would write; a case that needs heavy tuning tells us something.
- `tier`: `quick` (about ten minutes; the GitHub workflow runs these), `full` (the default run; up to about 45
  minutes a board on a 14-core Mac), `large` (hours; only with `--tier large` or `--only`).
- `reference: false` skips the original-routing column; `timeout_s` (default 7200).
- `flaky`: known other outcomes of a nondeterministic case, `{"unconnected": [7], "why": "..."}`. A run that lands on
  one is reported as `flaky`, not as a regression, and is never written as the baseline; any other value is
  compared as usual. Remove it once the cause is fixed.

KiCad 4/5 boards (format version below 6) load as they are: the runner quotes net names that are plain numbers
(KiCad 10 refuses them) and, when the repo has no `.kicad_pro`, writes one from the board's own net classes. It
works on a copy in `work/<case>/legacy/`, so a populated download cache can be mounted read-only.

### Adding a board

1. Pick a board with a licence that allows use (record it; we only fetch, never redistribute). Pin the commit:
   `gh api repos/OWNER/REPO/commits/BRANCH --jq .sha`.
2. Write `regress/cases/<name>.json` without `sha256`, run `python regress/regress.py fetch --only <name>`, then
   add `"sha256"` (`shasum -a 256 <the path it printed>`).
3. `python regress/regress.py run --only <name>`: look at `regress/work/<name>/route-out/report.md` and the
   routed board in KiCad. Adjust `route` until it is what a user would reasonably write.
4. `python regress/regress.py run --only <name> --update-baseline`, and commit the case with `regress/cases/baseline.json`.

[CANDIDATES.md](CANDIDATES.md) lists more boards to add.

### Private boards

Boards that must not be published live in a case folder that is **not committed here**: `regress/local/`
(git-ignored, picked up automatically), or any folder outside the repository given with `--cases DIR` /
`PCB_ROUTER_REGRESS_CASES` (several separated by `:`). Each such folder keeps its own `baseline.json`.

```
make regress CASES=/path/to/private/cases
export PCB_ROUTER_REGRESS_CASES=/path/to/private/cases      # or always
```

A private case points at a local git checkout and a commit instead of GitHub (`repo` is relative to the case
file's folder, or absolute), so it is pinned the same way while the working copy of the board keeps changing:

```json
{"tier": "large", "source": {"repo": "../..", "commit": "<sha>", "path": "pcb/board/board.kicad_pcb",
 "route_json": "pcb/board/route/route.json", "license": "private"}}
```

Their results go to `regress/work/` like the rest (git-ignored). Do not paste them into public issues or PRs.

## Updating the baseline on purpose

A change that is meant to alter routing (a new rule, a cost change) will move the numbers. Then:

1. `make regress` and read the `## Changes against the baseline` section of `regress/work/results.md`. Look at the
   cases that changed in KiCad (`regress/work/<case>/route-out/routed.kicad_pcb`), not only at the numbers.
2. If the new result is what you want: `make regress-update` (with `CASES=` for the private ones, whose baseline is
   in their own folder).
3. Commit `regress/cases/baseline.json` in the same PR as the change, and say in the PR what moved and why.

Only update the baseline from a clean checkout of the branch (the baseline records the git commit, `dirty` when
it is not) and on the machine the baseline came from (see the versions in `baseline.json`).

## Testing a branch

`--src DIR` routes with another checkout or worktree while the cases and baseline come from this one:

```
python regress/regress.py run --src ../pcb-router-layout-rules        # that worktree's pcbroute
```

## The GitHub workflow

`.github/workflows/regress.yml`, **manual only** (`workflow_dispatch`: the Actions tab, or
`gh workflow run regress.yml [-f only=a,b] [-f update_baseline=true]`). It routes the quick tier in the KiCad 10
container and compares with `regress/cases/baseline-ci.json` (a Linux runner's numbers differ from the Mac's), without
run time. The results table is in the job summary and the artifact. To (re)make the CI baseline: run it with
`update_baseline`, download the artifact's `baseline-ci.json` and commit it.

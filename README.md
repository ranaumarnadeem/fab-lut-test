# fab-lut-test (fabtest)

This work is carried out under the mentorship of and in collaboration with Prof. Dirk Koch,
Novel Computing Technologies group, Institute of Computer Engineering (ZITI), Heidelberg University.

Configuration-based manufacturing test for [FABulous](https://github.com/FPGA-Research/FABulous)
eFPGA fabrics, without scan chains and without changing FABulous. From a FABulous project
with its generated RTL, fabtest builds test configurations (bitstreams), input vectors
and the expected outputs for a tester, and measures their stuck-at fault coverage on a
gate-level netlist of the whole fabric.

```bash
scripts/fabtest run /path/to/fabulous_project      # init, synth, route, faultsim, report, export
```

Each config routes signals from the input pads through the switch matrices, LUTs and BELs
to the output pads (observation chains of XOR LUTs, RegFile and BlockRAM pinned to defined
values); the tester loads it through the configuration port, applies its vectors and
compares the outputs. The export holds one bitstream and one vector file per config, a
manifest, a test plan and an Icarus testbench that replays everything on the RTL.

Fault model: single stuck-at faults on every net of the synthesized netlist. A fault
counts as detected only on a definite 0 / 1 difference at an observed output; every
storage element starts unknown (X), and faults left X-only can be decided by enumerating
the power-up values of the elements they leave unwritten (`fabtest powerup`). On hardened
tiles a fault also counts when it is detected from each of 8 random power-up states (below).

Demo fabric (16 x 10 tiles, 1,169,398 stem faults), 96 configs with 64 vectors each, graded
on a fresh 10k-fault sample (seed 5; 95% interval about +- 0.3 points). The configs were not
built on it, and the options were tuned on another sample (seed 2):

| | without memories | all faults |
|---|---|---|
| defaults (`route --mem-init`, no options) | 92.48% | 92.28% |
| recommended options (below) | **98.66%** | 98.35% |
| plus X-only faults detected for every power-up state (`fabtest powerup`, estimated) | | 98.45% |
| over testable faults only (`fabtest untestable`) | | 98.39% |

| other parts | coverage |
|---|---|
| configuration logic (`fabtest cfgtest`: FSM, frame registers, UART, bitbang) | 78.8% of 9,758 faults (68.6% without the power-up check); 89.8% with `--led` |
| clock network (`fabtest clockcheck`) | 278 of 278 faults |

The configuration-logic figure counts every config bit as observed after each load (the LOAD
and PORT columns of `cfgtest/matrix.csv`); on a tester a wrong bit shows only through the
fabric test. Besides correct loads the test sends inputs with one wrong bit (sync words,
bitbang control words, UART headers) that every port must refuse, and on each port a frame
interrupted by a reset, whose rest must be ignored. The logic that loads the
fabric reaches 93.9%; most of the rest is the UART's checksum and LED logic (26.2% of 1,562
faults) and its hex mode (none of 438, see the findings). `cfgtest --led` adds a session for
the checksum and the status LED: a UART load whose bytes add up to the checksum, a load
without data, then the wait for the blink counter's top bit. It finds 95.1% of those faults
and brings the configuration logic to 89.8%, for about 4.2 million more clocks (84 ms at
50 MHz); it is off by default. `cfgtest --untestable` proves with SAT, every flip-flop free,
which missed faults no input can show: 81 on the demo, so the run with `--led` finds 90.6% of
the faults not proven untestable (95.6% with the UART hex fix). `export --port-test --led`
writes the LED session as `ports/led.vec`, which
passes the replay on the complete fabric RTL like the port test (`R n` lines in the port
vectors: the line above holds for n more clocks).

Per tile type (recommended / defaults): LUT4AB 99.1% / 95.0%, RegFile 97.7% / 81.5%,
top-level wiring 97.0% / 89.5%, RAM_IO 95.0% / 85.5%, DSP 98.2% / 95.7%, W_IO 100% / 92.2%.
The mean X share at the pads is 11.0% (defaults: 43.6%). On the sample the options were tuned on, the recipe gives 98.55% (98.88%
without memories) and the defaults 92.66% (92.86%). Every config passes a fault-free check
against the gates, replays in Icarus on FABulous's RTL and is byte-equal to FABulous
`bit_gen` (96 of 96 each).
Validated on four more fabrics built with FABulous (F1 to F4: other layouts, generic
multiplexers, an unknown BEL, an uneven RegFile / DSP / BlockRAM mix); F1 reaches 97.86%
without memories with the recommended recipe (exact, on all 61,428 faults outside the tail's
10,000-fault sample; 66 configs, where the router runs out of items).

"Without memories" leaves the BlockRAM macros (`fabtest memtest`, below) and the RegFile
storage to memory BIST; their port logic, switch matrices and pass-throughs stay in
(`[report] exclude` in `fabtest.toml`, below).

## Recommended options

`fabtest route`, `pack` and `tail` take options (`--opt KEY=VAL`, repeatable). Every
option is off by default except two that are on when the route has an SR pulse
(`--sr-pulse` or `--mem-init`): `srfix` (the reset tree reaches every tile) and `loopedges`
(the loop check also follows the combinational BEL paths of the other tile types).
`--opt srfix=0` or `--opt loopedges=0` turns them off.

| options | what they add |
|---|---|
| `--mem-init` | the SR pulse from a pad; BlockRAM words written in the first vectors |
| `chainvar=31 jitter=5` | observation chains that change shape per config |
| `novel=40 novelf=1` | route costs that prefer mux codes earlier configs have not shown |
| `meminit=3 rffix=1 rfinit=2` | no X after the pulse: RegFile pins and memory init |
| `en=4 enoff=2 enfix=1` | every 4th config an EN tree: the LUT flops hold in some vectors |
| `carry=4 carrylate=2 carrytop=1` | every 4th config on the carry graph, including the top carry rows |
| `fgrade=1` | the router's grade reads RegFile / BlockRAM data from earlier writes |
| `rfproto=1 brproto=1` | ordered address protocols for the RegFile and BlockRAM ports (address stuck-at faults) |
| `m8=4 m8off=1` | MUX8LUT wide modes in every 4th config |
| `passreg=4 passoff=2 passkind=3` | RAM_IO input and output pass registers in every 4th config |
| `dspmode=4 dspoff=3 dspbits=63` | DSP MULADD modes (registers, accumulator, sign extension) in every 4th config |
| `xpulse=1` | a second SR pulse where it leaves the fewest X outputs (includes `dspxfix`) |
| `en=1 enoff=0 enpads=8 enrot=1` (last 8 configs) | an EN tree in every config, its pads tried as sources, entering each tile through a J_EN_BEG0 leg that turns per config and tile |
| `wioreg=1` (last 8 configs) | the W_IO registered pad inputs (A_Q / B_Q) |

The recipe: 24 router configs, a pack tail to 48, the router extension to 88, then 8 more
with the EN and W_IO options of the last two rows. In one
command: `fabtest run <project> --suite recommended` (see Running). Step by step:

```bash
W=build/fabtest/<fabric>
S="--sr-pulse --mem-init --opt chainvar=31 --opt jitter=5 --opt novel=40 --opt novelf=1 --opt meminit=3"
S="$S --opt rffix=1 --opt rfinit=2 --opt en=4 --opt enoff=2 --opt carry=4 --opt enfix=1"
S="$S --opt carrylate=2 --opt fgrade=1 --opt rfproto=1 --opt brproto=1 --opt m8=4 --opt m8off=1"
S="$S --opt passreg=4 --opt passoff=2 --opt passkind=3 --opt dspmode=4 --opt dspoff=3 --opt dspbits=63"
S="$S --opt carrytop=1 --opt xpulse=1"
scripts/fabtest route $W --run s --configs 24 $S
scripts/fabtest faultsim $W --run s --drop --sample 10000
scripts/fabtest tail $W --run s --to 48 --mode pack --round 8 --kinds mux,carry --solver greedy --name h
scripts/fabtest route $W --run h --extend --configs 40 $S     # 40 more: 88 configs
scripts/fabtest route $W --run h --extend --configs 8 $S --opt en=1 --opt enoff=0 \
    --opt enpads=8 --opt enrot=1 --opt wioreg=1                # 8 more: 96 configs
scripts/fabtest faultsim $W --run h --drop --sample 10000     # only the new configs are simulated
```

On the demo the commands take about half an hour; `fabtest run` about an hour, half of it
the report's fault simulation. `fabtest run` and `faultsim --drop` simulate the configs in order,
each on the faults no earlier config detects, and write the coverage after every config to
`faultsim/curve.json`. `fabtest run --full-sim` simulates every fault under every config: the same
coverage, needed for `compact` by faults and for the best config order in the export's plan. 96 configs and 64 vectors are the recommended budget: 256 configs add
about 0.3 points for 2.7 times the tester time, 256 vectors 0.06 points for 6% more tester
time and 5 times the fault-simulation time.

The suite builds the tail on its own fault sample (seed 3), so the report's sample stays
unseen; with the tail on the commands' sample (seed 1) it builds the same 96 configs.
Without an SR pulse `loopedges` stays off: no flop is reset, and its longer loop-free paths
carry the X of the flops to the pads.

**Parallel routing** (`--opt batch=4`, off by default): four configs are routed at the same time,
each on its own share of the uncovered targets. Routing 24 configs on the demo takes 100 s instead
of 244 s. The 96 configs cover the same within the sampling error (paired z +1.34 and -1.00 on two
samples of 10,000 faults, -1.00 on 10,000 more in RAM_IO, the tile type that varied most), but they are
other configs than the sequential router's: the result depends on `batch`, not on timing.

Experimental, off by default (no gain that can be told from noise): the route options
`comb`, `combcfg`, `srmix`, `bidirfix`, `cutfix`, `dspclr`, `dsppass=2`, `dspxdrop=1` and the
pack kind `ensr`. `wioreg=1` in every config loses coverage elsewhere (most in the LUT4AB
switch matrices), so the recipe uses it only in its last 8 configs. With `dsppass=2` most
configs fail the Icarus replay with X outputs (no wrong value): it routes MULADD outputs back
to MULADD inputs, and the RTL's `+` and `*` turn the whole word X on one X bit. The gates
resolve it.

**Scope: the fabric without memories.** With

```toml
[report]
exclude = ["BlockRAM_1KB", "RegFile_32x4"]
```

in `fabtest.toml`, `fabtest report` adds a "fabric w/o memories" line.

## Memory test

`fabtest memtest` tests the BlockRAM storage, which the logic configs leave out, and the logic
around each SRAM macro, which they test only in part. It is a separate run with its own
bitstreams, vectors and report, and never part of the coverage above.

```bash
export OSS_CAD_SUITE=/path/to/oss-cad-suite             # nextpnr-generic and yosys
scripts/fabtest memtest build/fabtest/<fabric>          # -> results/<fabric>/memtest/
scripts/fabtest memtest build/fabtest/<fabric> --inject 300   # + random storage faults per type
scripts/fabtest memtest build/fabtest/<fabric> --ports        # + every port logic fault (2 minutes)
results/<fabric>/memtest/export/tb/run_icarus.sh        # replay on the fabric RTL (demo: about 2 hours)
```

**Storage (config MT0).** It configures a memory BIST into the LUTs: the march-1r1w controller of
[autoMBIST](https://github.com/ranaumarnadeem/openMBIST) tests all BlockRAMs at once, side by
side as one 512 x 16N memory. Pads: `rst_n`, `start` in; `done`, `fail` and one flag per
BlockRAM out. The march runs once for each of five data patterns (0000, 5555, 3333, 0F0F,
00FF): solid words give every bit of a word the same value, so they cannot show a short
between two of them, and every pair of bits differs in at least one of the other four.

| demo, 7 BlockRAMs (57,344 bits) | configs | LUTs (of 672) | clocks | load and test |
|---|---|---|---|---|
| all five patterns in one config | 1 | 340 | 30,777 | 1.90 ms |
| `--split`, one config per pattern | 5 | 161 to 163 | 5 x 6,161 | 1.98 ms |
| port logic, always added | 1 | 183 | 267 | 0.09 ms |

Times: the load at 50 MHz, the test at nextpnr's clock estimate (16.9 MHz for the one config).
The exported bitstreams of the one config and of the port logic pass all their vectors on the
complete fabric RTL in Icarus.

`--inject` simulates one storage fault at a time on the fabric's BlockRAM RTL. On the demo,
300 faults of each of nine types at random places (stuck-at, transition, address, coupling,
shorts inside a word, and the two ports disturbing each other): 2,700 of 2,700 found, each with
the flag of its own BlockRAM and no other. The fault types are this model's, not a defect
statistic of the macro.

**Port logic (config MP0).** Between the fabric and each SRAM macro are the gates for the port
widths, byte writes, always-write and the output register. MT0 sets the ports up in one way and
finds 48.8% of their stuck-at faults. The set-up pins come from the fabric, so one more
bitstream can step through four of them: 16 bit, 8 bit, 32 bit and the unused width code, with
and without the output register. `--ports` grades all faults of that logic on gates, one at a
time, from two random power-up states:

| demo, 7 BlockRAMs | faults | found by MP0 |
|---|---|---|
| all | 13,048 | 12,936 (99.14%) |
| the 209 in the samples of the logic configs | 209 | 208 (the logic configs: 166) |

The other 112 are the same 16 in every BlockRAM: gates with a constant input, and redundant
decoding. A SAT check of the port logic proves that no input shows them. `--ports` simulates
the test engine and the BlockRAMs without the routing between them; the exported bitstream on
the gates of the complete fabric finds the same faults.

Limits: only `BlockRAM_1KB` with its 32 x 256 SRAM macro; the RegFile storage is not in this
test. The controller needs about 100 LUTs plus 9 per BlockRAM with `--split`, so fabrics as
small as F1 (48 LUTs) and F4 (120 LUTs, 3 BlockRAMs) have no room for it; the command says so.

## Hardened tiles

`fabtest synth --netlist DIR --cells LIB` takes the tiles from a hardened FABulous project
(`Tile/<T>/macro/final_views/nl/<T>.nl.v`) and their cells from the PDK's liberty file, so the
faults are those of the placed and routed gates, with buffers and clock trees. The top level
that joins the tiles is still the generated RTL. Every other command works as before.

F1 (4 x 5 tiles) hardened with sky130, 70 configs of the recommended recipe routed on the
RTL, 64 vectors each, 10,000 sampled faults (seed 5). Both columns count a fault that is
detected by three-valued simulation or from each of 8 random power-up states:

| F1 | hardened tiles | RTL synthesis |
|---|---|---|
| fault list | 28,470 | 71,428 |
| all faults | 92.12% | 98.73% |
| faults with a path to an output pad | **97.45%** | **98.87%** |
| of these: LUT4AB | 99.37% | 99.61% |
| RAM_IO | 97.05% | 97.18% |
| W_IO | 99.26% | 99.77% |
| BlockRAM | 83.08% | 83.20% |
| top-level wiring | 71.72% | 82.35% |

- **Wires that end nowhere:** a hardened tile keeps every wire of its layout, and some of
  those at the fabric's border drive nothing. No test can detect the 1,592 faults on them (120 on
  the RTL). `scripts/open_ends.py WORK RUN_DIR` prints the coverage without them.
- **Power-up states:** the hardened logic contains loops that are closed only as a structure.
  In three-valued simulation they start X and stay X, although on a chip they settle. Each
  config is therefore also run from random power-up states, and the fault-free run must match
  the model in every one (70 of 70 configs). Detection from 8 states is strong evidence, not a
  proof for every state. `faultsim --states N` sets the number (default 0 on RTL synthesis,
  where three-valued simulation alone gives F1 97.51%).

## How it was measured

Coverage is strict (except where the table for hardened tiles says otherwise): a fault counts
only with a definite 0 / 1 difference at a pad. Each
option was kept only if it gained on a fault sample that played no part in building the
configs (seed 2 minus the seed-1 sample), with a paired comparison of gained and lost faults
(z >= 2) and no tile type falling outside its interval. Choosing many options on one sample
favours that sample, so the published coverage is from a later one (seed 5), where the recipe
is 0.2 points lower and the defaults 0.4. `fabtest untestable` proves faults
untestable with a SAT check per tile window; the proofs are reported separately and never
counted as detections. The detailed history of the experiments is in the git log.

## Findings about FABulous

- config_UART's hex mode never delivers a word: in GET_DATA the nibble state goes back to
  HIGH_NIBBLE on every clock without a stop-bit tick, so the low nibble is never seen
  (demo and current template, Verilog and VHDL; Icarus on the RTL: binary 1 word, hex 0).
  Binary mode works. Reported as
  [FABulous issue 1298](https://github.com/FPGA-Research/FABulous/issues/1298), fixed in
  [FABulous PR 1301](https://github.com/FPGA-Research/FABulous/pull/1301). With that fix,
  `fabtest cfgtest` on a copy of the demo finds 84.0% of the configuration logic (9,770
  faults) and 442 of the 450 hex-mode faults (94.8% with `--led`); the 8 left sit in
  redundant logic or are masked by the command byte. The figures above stay with the demo's current UART.

- After configuration FrameData keeps the last word written (`Frame_Data_Reg` is never
  cleared), and ConfigFSM addresses every frame explicitly, so the frame write order is
  a free test parameter. Choosing which frame each config writes last exposes stuck-at-1
  FrameStrobe faults that the default order hides.
- 2:1 mux AND-term faults need configs where the unselected input is the opposite of
  the selected one (BC1, D0C).
- The LUT4AB switch matrix: 194 muxes plus 81 wires, 462 config bits, every bit a mux
  select, binary encoding, no padded codes; the model matches the generated RTL on all
  1248 mux codes.
- Writing frames one at a time between two loop-free configs passes through
  combinational loops; the frame order can be chosen to avoid them.

## Setup

Tested on Ubuntu 24.04 (Linux or WSL).

- FABulous, with the fabric generated (`FABulous -p <project> run "load_fabric; run_fab"`):
  fabtest reads the project and its generated RTL, it does not run FABulous (2.2 and 2.3 are
  supported)
- Yosys (`pip install yowasp-yosys`; above about 200 tiles also a native `yosys` on the PATH, which
  fabtest then uses to flatten the netlist: YoWASP is limited to 4 GB), Icarus Verilog 12, Python 3.11+ with numpy and
  pybind11, a C / C++ compiler (the fault simulation kernel and the native router are
  built on first use)
- for `fabtest untestable`: python-sat (`pip install python-sat`, or `pip install .[sat]`)
- for `fabtest memtest`: the OSS CAD Suite (nextpnr-generic with the `fabulous` uarch, yosys;
  tested with 2026-06-29) in `OSS_CAD_SUITE` or on `PATH`, and autoMBIST with `reset: sync`,
  `fail_ports` and `data_backgrounds` (its `dev` branch, December 2026; `AUTOMBIST` sets the
  command)
- for `fabtest pack`: OR-Tools (`pip install ortools`, or `pip install .[pack]`); without
  it pack falls back to greedy first fit and says so

`scripts/env.sh` sets the tool paths (default: a FABulous venv in `../ext`) and puts `src/`
on `PYTHONPATH`; `scripts/fabtest` runs the command line from the checkout. Packaging (Nix
is the likely route) will live in `package/`.

```bash
. scripts/env.sh
scripts/fabtest doctor        # which tools are there, and which steps a missing one stops
```

## Running

One command, from a FABulous project with the generated fabric RTL to the test program:

```bash
scripts/fabtest run /path/to/fabulous_project --suite recommended   # -> results/<fabric>/recommended/
```

It does init, synth, route (the suite's passes), faultsim, report and export (and with
`--cfgtest` the configuration-logic test), each step
skipped when its inputs did not change: a second run, or one after a crash, only does what
is left (faultsim resumes per chunk, routing from its last checkpoint, a tail step by its
rounds). `--configs N` cuts the suite to N configs, `--sample N` sets the sampled faults
(0: every fault), `--run NAME` the run directory.

Nothing a step made is deleted on its own:

- A fault simulation whose inputs changed (netlist, configs, kernel, `[vectors]`) is moved
  to `faultsim/stale/<time>/`.
- A run that holds another fault sample (another `--sample` or seed) is refused: use
  another `--run`, or `--force` to move the old sample aside.
- `fabtest run` on a run whose configs it did not route (`fabtest route`, `--configs-from`,
  `compact`) is refused; `--force` keeps them as `configs.<time>.json`. The same for the
  stages of another suite in `<run>/suite/` (kept as `suite.<time>/`).
- `compact --to` never replaces another run.

`fabtest stil` writes the export as one STIL file (`export/stil/fabtest.stil`) for a
production tester: per config a pattern with the reset, the bitstream load as vectors and the
fabric vectors, then the port test and the LED session when the export has them; repeat lines
become Loops. It reads the file back and checks it cycle by cycle against the export;
`--replay` applies chosen patterns to the fabric RTL in Icarus, one simulation per pattern as
the export's testbench (demo, recommended configs FF00, FF01, FF95: pass). The STIL subset
written has not been checked with a tester's own STIL reader.

Every step writes its files atomically, so an interrupted step is redone, never trusted.
The work dir argument of the steps can also be the FABulous project itself.
Suites (`src/fabtest/suites/`): `default` (24 configs) and `demo` (96 configs), both
without route options, and `recommended` (the recommended recipe, 96 configs). A suite file
lists routing passes, each on top of the passes before it, with the route options of all
of them; `[pass.opts]` adds or overrides options for one pass (integers only). A pass with `tail` is a tail step (`fabtest tail`) on a drop-mode fault simulation
of its own sample; `fabtest run` refuses a report sample of the same seed, or every fault,
since the configs were chosen for those faults. A suite with a tail step is built in
stages in `<run>/suite/`, as the commands one by one.

```toml
name = "mine"
mem_init = true            # route --mem-init (sr_pulse = true: --sr-pulse)
[opts]                     # route --opt KEY=VAL
jitter = 5
[[pass]]
configs = 24
chains = 2
[[pass]]
configs = 24
tail = "pack"              # router, pack or auto
round = 8
kinds = ["mux", "carry"]
solver = "greedy"
sample = 10000
seed = 3
[[pass]]
configs = 8
[pass.opts]                # route options of this pass only, over [opts]
en = 1
```

An optional `fabtest.toml` in the FABulous project sets the fabric's knobs (unknown keys
are refused; every key optional):

```toml
[route]
max_pop = 3000          # Dijkstra exploration per route (default: demo value, scaled by tile count)
max_reach = 10000       # incremental loop check
loop_max_moves = 20000  # mux moves to break the loops of a config
bram_max_pop = 60000    # routes from the pads to a BlockRAM column
const_radius = 2        # a pinned pin takes an existing constant this many tiles away
[faultsim]
sample = 2000
seed = 1
chunk = 2000
jobs = 8                # threads / worker processes (default: 8, the CPU count if lower)
[bels]
opaque = []             # BEL or macro modules modelled as X sources (not tested)
[vectors]
random = 54             # random vectors per config (cheap: ~1 clock each)
```

The steps one by one:

```bash
scripts/fabtest init /path/to/fabulous_project          # copy + parse -> build/fabtest/<fabric>
scripts/fabtest status build/fabtest/<fabric>           # what is built, the latest results of each run
scripts/fabtest info build/fabtest/<fabric> --bels      # tiles, BELs and the plugin of each
scripts/fabtest synth build/fabtest/<fabric>            # gate-level netlist and fault list
scripts/fabtest synth build/fabtest/<fabric> --netlist HARDENED_PROJECT --cells PDK.lib   # or: hardened tiles
scripts/fabtest route build/fabtest/<fabric> --run r1 --configs 24
scripts/fabtest faultsim build/fabtest/<fabric> --run r1 --sample 2000
scripts/fabtest powerup build/fabtest/<fabric> --run r1 --sample 400
scripts/fabtest untestable build/fabtest/<fabric> --run r1   # SAT: undetected faults no test detects
scripts/fabtest compact build/fabtest/<fabric> --run r1 --target 99 --by items   # fewest configs
scripts/fabtest pack build/fabtest/<fabric> --run r1 --configs 8   # configs for the undetected faults
scripts/fabtest pack build/fabtest/<fabric> --run r1 --configs 8 --kinds mux,carry,ensr   # also LUT carry, EN / SR
scripts/fabtest clockcheck build/fabtest/<fabric> --run r1   # clock network, random power-up states (--from N: configs from N)
scripts/fabtest export build/fabtest/<fabric> --run r1  # bitstreams, vectors, testbench, plan
results/<fabric>/r1/export/tb/run_icarus.sh             # replay on the generated RTL
scripts/fabtest cfgtest build/fabtest/<fabric> --run r1 # configuration logic, every fault (--led, --untestable)
scripts/fabtest export build/fabtest/<fabric> --run r1 --port-test   # + the config-port test (--led: + LED)
scripts/fabtest stil build/fabtest/<fabric> --run r1 --replay FF00,FF01   # the export as STIL (IEEE 1450)
scripts/fabtest bitgen-check build/fabtest/<fabric> --run r1 --only 0,1,2,3
scripts/fabtest memtest build/fabtest/<fabric>          # BlockRAM storage and port logic (see Memory test)
```

`scripts/run_demo.sh` does init, synth, faultsim, export and the Icarus replay on the demo
fabric with a stored config set. Every run writes its own directory `results/<fabric>/<run>/`
(`configs.json`, `faultsim/`, `report.txt`, `export/`, and `run.json`: every command run on it,
with its start, duration, result and versions); `faultsim` and `export` take
`--configs-from JSON` to start a run from a stored config set. `results/` is local.

Tests (the demo fabric; R1 compares the fault statuses of 10k sampled faults on the demo's
netlist with `tests/golden/demo_r1.json` and reports SKIP before `fabtest synth`):

```bash
python3 tests/run_all.py --jobs 4    # quick, four tests at a time (default: one)
python3 tests/run_all.py --full      # also R1, R2, all 96 configs, Icarus replay, F1 to F4, fabtest run,
                                     # the configuration-logic test on every fault: about 70 min
```

Switches that change how a step runs, not its result: `FABTEST_NATIVE=0` (the Python
router), `FABTEST_SEQ_GEN=0` / `full` / `check` (the model's sequential evaluation
interpreted / with every wire copy / compared step by step), `FABTEST_LOOP_CHECK=1` (each
loop-repair move checked against the same choice made in Python), `FABTEST_PRUNE=0` (drop mode
also simulates the fault pairs that cannot reach a sampled output; by default they are skipped
and `FABTEST_PRUNE_CANARY=N` per mille of them, 10 by default, simulated and compared), `FABTEST_GRADE_CACHE=0` / `check` and `FABTEST_GRADE_CONE=0` / `check`
(the router's grade cache and cone). A fault simulation records `FABTEST_PRUNE` and
`FABTEST_SEQ_GEN` in `faultsim/sample.json` when they are set.

## Layout

| path | contents |
|---|---|
| `src/fabtest/` | the tool: `cli.py`, `project.py` (work dir), `spec.py` + `fabulous_loader.py` (the FABulous project), `config.py` (`fabtest.toml`, suites), `suites/`, `bels/` (BEL plugins), `pipeline.py` (run, route, faultsim, report, untestable, compact, pack, clockcheck), `cfgtest/` (configuration-logic test) |
| `src/fabtest/model/` | fabric models: `generic.py` (GenericFabric), `fullfabric.py`, `fabric.py`, tile models (`sm_model.py`, `wio_model.py`, `tile_model.py`, `tile_parse.py`), LUT bits (`configs.py`, `sm_configs.py`) |
| `src/fabtest/patterns/` | `config/`: test config router (`fab_router.py`), fault-targeted packing (`pack.py`); `faults/`: fault list generator |
| `src/fabtest/sim/` | fault simulator: `fastsim/` (C kernel and driver, power-up check), `stimuli.py`, `conesplit.py`, `graph.py`; `untestable.py` (SAT proof per fault) |
| `src/fabtest/synth/` | netlist flow (yosys templates, techmaps; `clkbuf_keep.v`: the tiles' clock buffers as cells); `hardened.py`: tiles from a hardened project |
| `src/fabtest/export/` | test program: `.bin` / `.hex` / `.vec`, plan, manifest, Icarus testbench |
| `src/fabtest/memtest/` | the memory test: fabric top and pin cells around autoMBIST's controller, storage fault model, simulation bench; the port logic test and its grading |
| `src/fabtest/native/` | C++ (pybind11) router search and loop check, built on first use into `build/native` (`FABTEST_NATIVE=0`: the Python path, same results) |
| `rtl/` | input RTL: LUT4AB, W_IO and term tile copies, the demo fabric copy, `bram/sram_model.v` |
| `tb/` | testbench templates (`fabtest_tb.v.in`, `fabtest_ports_tb.v.in`, `sram_sim.v`) |
| `tests/` | `run_all.py`; `model/`, `patterns/` (R0 / R1 / R2), `export/`, `cli/` (commands, `fabtest run`), `cfgtest/`, `sat/` (the untestable check), `memtest/`, `fabrics/` (F1 to F4: `make.py` builds them with FABulous), `rtl/` (Icarus replay), `golden/` (reference hashes and the four config sets) |
| `scripts/` | `env.sh`, `fabtest`, `run_demo.sh`; measurement tools: `identity.py` (default output unchanged), `trackcmp.py` (paired comparison of two runs), `belmark.py` / `belroute.py` / `belsim.py` / `stimproof.py` (BEL-mode overlays and their re-simulation), `smcensus.py` (why switch-matrix faults are missed), `vecmark.py` |
| `package/` | packaging (placeholder) |

## Not covered yet

the RegFile storage on its own (the BlockRAM storage has `fabtest memtest`), most faults
that only reach a pad as X (power-up values, words not yet written: `fabtest powerup`
decides the few it can prove for every power-up state), fanout-branch faults (only stem
faults are counted), several clock domains, the configuration logic together with the fabric
in one simulation (it is tested against a model of the config memory), bridging faults and
timing.

## License

See `LICENSE`.

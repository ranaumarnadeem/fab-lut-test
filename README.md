# fab-lut-test (fabtest)

This work is carried out under the mentorship of and in collaboration with Prof. Dirk Koch,
Novel Computing Technologies group, Institute of Computer Engineering (ZITI), Heidelberg University.

Configuration-based manufacturing test for [FABulous](https://github.com/FPGA-Research/FABulous)
eFPGA fabrics, without scan chains and without changing FABulous. From a FABulous project
with its generated RTL, fabtest builds test configurations (bitstreams), input vectors
and the expected outputs for a tester, and measures how many stuck-at and transition
(at-speed) faults they find on a gate-level netlist of the whole fabric.

```bash
cd /path/to/fabulous_project
fabtest run      # init, synth, route, sim, report, export
```

Each config routes signals from the input pads through the switch matrices, LUTs and BELs
to the output pads (observation chains of XOR LUTs, RegFile and BlockRAM pinned to defined
values); the tester loads it through the configuration port, applies its vectors and
compares the outputs. The export holds one bitstream and one vector file per config, a
manifest, a test plan and an Icarus testbench that replays everything on the RTL.

## What it does

| it tests | command | result (demo fabric, unless noted) |
|---|---|---|
| stuck-at faults of the fabric | `fabtest run` | 98.38%; 97.69% through the chip's pins alone |
| transition faults, with bursts of 2 or 3 fast clocks | `fabtest sim --model transition` | 97.62%; 97.63% through the pins alone |
| clock network, stuck clocks | `fabtest check clock --only 88-95` | 278 of 278 faults |
| clock network, slow buffers | `fabtest check clock --late` | hardened F1: setup 80 of 80 buffers, hold 69 (80 through the pins alone) |
| configuration logic: UART, bitbang, FSM, frame registers | `fabtest cfgtest` | 78.8%; 89.8% with `--led` |
| BlockRAM storage and port logic | `fabtest memtest` | 2,700 of 2,700 injected storage faults, 99.14% of the port logic |

- **Hardened tiles:** the same flow on the placed and routed gates of a hardened project (sky130).
- **Chips from a tile library:** `scripts/tile_library.py` makes a project of them; used on the fabric of
  wafer.space run 1 (GF180, 480 LUTs): 96.89% stuck-at, 94.66% transition (see "A manufactured chip").
- **Two ways in:** pad inputs and outputs driven apart, as an SoC can, or the chip's pins alone.
- **Clock period:** `fabtest timing` calculates the shortest one for each config with OpenSTA (optional).
- **Export:** bitstreams, vectors, a test plan, an Icarus testbench, and STIL for a production tester.
- **Missed faults:** prove which ones no test can find (`prove`), see why the others are missed (`gaps`), add
  configs for them (`pack`, `tail`) or keep fewer configs (`compact`).
- **Use:** one command or step by step, a Tcl shell, JSON output; a run that stopped goes on where it was.

All results are from simulation; no chip has been tested yet.

## Results

Fault model: single stuck-at faults on every net of the synthesized netlist, and transition faults. A fault
counts as detected only on a definite 0 / 1 difference at an observed output; every
storage element starts unknown (X), and faults left X-only can be decided by enumerating
the power-up values of the elements they leave unwritten (`fabtest check power`). On hardened
tiles a fault also counts when it is detected from each of 8 random power-up states (below).

Demo fabric (16 x 10 tiles, 1,169,398 stem faults), 96 configs with 64 vectors each, graded
on a fresh 10k-fault sample (seed 5; 95% interval about +- 0.3 points). The configs were not
built on it, and the options were tuned on other samples:

| | without memories | all faults |
|---|---|---|
| defaults (`route --mem-init`, no options) | 92.47% | 92.27% |
| recommended options (below) | **98.54%** | 98.38% |
| plus X-only faults detected for every power-up state (`fabtest check power`, estimated) | | 98.48% |
| over testable faults only (`fabtest prove`) | | 98.42% |

Transition faults (a net that rises or falls one clock late, `fabtest sim --model transition`), same
96 configs and vectors, graded on two samples of 10,000 faults:

| clocking | what the pads must do | coverage |
|---|---|---|
| `burst` (default): 2 or 3 clocks at speed per vector, inputs held, outputs read after them | nothing at speed | 97.80%, 97.62% |
| `free`: the clock at speed all the time | change and be read at every clock | 98.69% (second sample) |

In a burst only a flop starts a transition, so the recipe starts its routes and the memory pins at
flops. Part of what is missing needs the pads at speed, mostly the logic of the pad tiles (W_IO 72.0%, and
100% with `--clocking free`). F1 reaches 96.96% in bursts and 98.81% with `free`.

All figures above drive the pad inputs and read the pad outputs separately, output enables and pad config
bits included, as a register block next to the fabric in an SoC can. Through the chip's pins alone, one
wire per pad, the configs of `route --opt pindir=1` reach (96 configs, 10,000 faults, the same for both columns):

| fabric | pads | faults | every output read | shared pins only |
|---|---|---|---|---|
| demo | 28 | stuck-at | 98.38% | 97.69% |
| demo | 28 | transition, `burst` | 97.62% | 97.63% |
| F1 | 4 | stuck-at | 98.20% | 96.77% |
| F1 | 4 | transition, `burst` | 96.96% | 96.13% |

The tester needs no speed at the pins here either: the inputs are held
during a burst and the driving pads are read after it. Inside a burst only a driving pad's own output, which
comes back into the fabric through the pin, can matter: no config of the demo or of F1 depends on it.

| other parts | coverage |
|---|---|
| configuration logic (`fabtest cfgtest`: FSM, frame registers, UART, bitbang) | 78.8% of 9,758 faults (68.6% without the power-up check); 89.8% with `--led` |
| clock network (`fabtest check clock --only 88-95`, the last 8 configs) | 278 of 278 faults |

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

Per tile type (recommended / defaults): LUT4AB 98.8% / 95.0%, RegFile 97.5% / 81.5%,
DSP 98.0% / 91.5%, RAM_IO 96.2% / 85.5%, W_IO 100% / 92.2%, BlockRAM ports 98.1% / 83.0%.
The mean X share at the pads is 6.7% (defaults: 43.6%). Another sample (seed 31) gives 98.50%
for the recipe. Every config passes a fault-free check
against the gates, replays in Icarus on FABulous's RTL and is byte-equal to FABulous
`bit_gen` (96 of 96 each).
Validated on four more fabrics built with FABulous (F1 to F4: other layouts, generic
multiplexers, an unknown BEL, an uneven RegFile / DSP / BlockRAM mix); F1 reaches 98.19%
without memories with the recommended recipe (exact, on all 59,806 faults outside the tail's
10,000-fault sample).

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
| `en=4 enoff=2 enfix=1` | every 4th config an EN tree: the LUT flops hold in some vectors (on the demo the search finds no LUT to drive it in the first 88 configs and in some of the last 8) |
| `carry=4 carrylate=2 carrytop=1` | every 4th config on the carry graph, including the top carry rows |
| `fgrade=1` | the router's grade reads RegFile / BlockRAM data from earlier writes |
| `rfproto=1 brproto=1` | ordered address protocols for the RegFile and BlockRAM ports (address stuck-at faults) |
| `m8=4 m8off=1` | MUX8LUT wide modes in every 4th config |
| `passreg=4 passoff=2 passkind=3` | RAM_IO input and output pass registers in every 4th config |
| `dspmode=4 dspoff=3 dspbits=63` | DSP MULADD modes (registers, accumulator, sign extension) in every 4th config |
| `wioreg=3 launch=1 memq=1` | routes for the bursts: they and the memory pins start at the W_IO input flops (A_Q / B_Q), and an item counts as shown only when a flop drives it |
| `brtog=2 brsel=1` | BlockRAM: in every 2nd config a write address bit that toggles every clock; byte and half-word writes take their data and their select bits from different pads |
| `brroll=1 brtogp=1 brc=2` | BlockRAM: the address bits trade places from config to config, the toggling bit is there in the `passreg` configs too, and in every 2nd config one mode pin per BlockRAM comes from a LUT flop instead of a constant |
| `xpulse=1` | a second SR pulse where it leaves the fewest X outputs (includes `dspxfix`) |
| `en=1 enoff=0 enpads=8 enrot=1` (last 8 configs) | an EN tree in every config, its pads tried as sources, entering each tile through a J_EN_BEG0 leg that turns per config and tile |
| `keep=1` (last 8 configs) | configs that show no new item are kept: on a small fabric the EN configs would be dropped |

The recipe: 24 router configs, a pack tail to 48, the router extension to 88,
then 8 more with the options of the last two rows. In one
command: `fabtest run --suite recommended` (see Running). Step by step, in the FABulous
project (the suite file holds the options of the table above the last two rows, so no command
repeats them):

```bash
fabtest route -r s --suite recommended                # 24 configs
fabtest sim -r s --drop --sample 10000
fabtest tail -r s --total 48 --mode pack --kinds mux,carry --as h
fabtest use h                                         # h is the run of the commands below
fabtest route --extend --configs 40 --suite recommended    # 40 more: 88 configs
fabtest route --extend --configs 8 --suite recommended --opt en=1,enoff=0,enpads=8,enrot=1,keep=1   # 8 more: 96 configs
fabtest sim --drop --sample 10000                     # only the new configs are simulated
```

On the demo the commands take about half an hour; `fabtest run` about an hour, half of it
the report's fault simulation. `fabtest run` and `sim --drop` simulate the configs in order,
each on the faults no earlier config detects, and write the coverage after every config to
`faultsim/curve.json`. `fabtest run --full-sim` simulates every fault under every config: the same
coverage, needed for `compact` by faults and for the best config order in the export's plan. 96 configs and 64 vectors are the recommended budget: 256 configs add
about 0.3 points for 2.7 times the tester time, 256 vectors 0.06 points for 6% more tester
time and 5 times the fault-simulation time.

The suite builds the tail on its own fault sample (seed 3), so the report's sample stays
unseen; the commands above build it on theirs (seed 1).
Without an SR pulse `loopedges` stays off: no flop is reset, and its longer loop-free paths
carry the X of the flops to the pads.

**Parallel routing** (`--opt batch=4`, off by default): four configs are routed at the same time,
each on its own share of the uncovered targets. Routing 24 configs on the demo takes 100 s instead
of 244 s. The 96 configs cover the same within the sampling error (paired z +1.34 and -1.00 on two
samples of 10,000 faults, -1.00 on 10,000 more in RAM_IO, the tile type that varied most), but they are
other configs than the sequential router's: the result depends on `batch`, not on timing.

**Shared pins** (`--opt pindir=1`, off by default): the recipe for a tester that has only the chip's pins.
Every pad is an input up to the reset pulse, so the memories get their start values; then half of
the pads drive and only those pins are compared. The reset pad switches the directions, and the driving half
changes with the config. The option goes on each `route` command above (`--opt pindir=1`, `--opt
en=1,..,pindir=1`); `tail` takes it over from the configs. The fault simulation then puts the pads
into the netlist (`sim/pins.py`). While the reset pad is high the tester drives the driving pads itself, so
nothing is compared then; once it has let them go it never drives them again in that config.

`export` writes these configs with one column per chip pad, `PAD[k]` for `O_top[k]`, `I_top[k]` and
`T_top[k]` of `eFPGA_top`:

| code | the tester |
|---|---|
| `0` `1` | drives the pad |
| `L` `H` | has let go of the pad and compares |
| `Z` | has let go of the pad |

What it needs from the tester: drive through a resistor (a faulty pad may drive against it), pull a pad
that nobody drives low, and drive no pad during a load. The first line sets only the reset pad, which
turns every pad into an input before the others are driven. `export stil` writes the pads as `InOut`
signals with a pull-down. The exported files replay on the RTL with a model of the pads, and the replay
fails when tester and chip drive a pad at the same time: all 96 configs pass on the demo and on F1. One
F1 config is also loaded through the bitbang port, so with `CLK`, `resetn`, `s_clk`, `s_data` and the pads
only (`tests/rtl/test_pins_icarus.py`).

**Bursts for a tester** (`fabtest export --model transition`): the same bitstreams with the burst program, in
`export-burst-2-3/` next to `export/`, with or without shared pins. A `V` line of a `.vec` is one clock, as
before; a `B n` line is a burst:

1. `CLK` stopped low: set the inputs or pads and let them settle;
2. n `CLK` pulses, T apart;
3. `CLK` stopped low again: compare once the outputs have settled.

Only the pulses are fast; the load, the `V` lines and the reads use a slow clock. The clock source has to
give exactly n pulses at a distance of T and nothing before or after them: a tester, a board with a clock
gate, or an SoC's PLL behind a clock switch. T is the clock period the test is for and has no value in the
export (`program` in `manifest.json`). It must not be shorter than the slowest path of a config, or good chips
fail: see `fabtest timing` below.

`export stil --model transition --period 50` writes the bursts with timing tables of their own (`launch`,
`fast`, `capture`) and T, here 50 ns, as a variable of the STIL `Spec` block; without `--period` it is 100 ns, a
placeholder. The command reads the file back and checks that the pulses of every burst are T apart.

Replayed on the RTL from these files, all 96 F1 and all 96 demo configs pass with shared pins. A net made 1.5 T
late fails the replay exactly when the fault simulator says the fault is found (229 routing nets in two F1
configs). The bursts find stuck-at faults as well: 97.25% on F1 through shared pins, against 96.77% with the
slow vectors.

**How short T may be** (`fabtest timing`, hardened tiles only): OpenSTA times every config on the post-layout
netlists with the wire delays of the layout (SPEF), with the config's bits as constants, so only the routes and
LUTs it uses count. The result goes to `<run>/timing/` and, per config and with a margin (`--margin`, 10%), as
`T_min_ns` into the manifest of the next burst export; `export stil` warns when `--period` is below it. F1 in
sky130, ns, no margin:

| corner | separate pins: median | slowest | shared pins: median | slowest |
|---|---|---|---|---|
| cells `ss_100C_1v60`, wires max | 52.7 | 92.9 | 56.8 | 98.2 |
| cells `tt_025C_1v80`, wires nom | 24.4 | 43.1 | 26.8 | 45.4 |
| cells `ff_n40C_1v95`, wires min | 14.3 | 24.9 | 15.7 | 26.6 |

At the typical corner all 96 configs of both sets pass a gate-level replay with the delays of the layout, with
every flop starting at 0 and at 1. It uses pulses of 2 ns and the times that go with them (slowest 33.7 and
42.5 ns, see pulse width). The other two corners are not replayed.

- **One T per config:** a single T for all of them would be almost twice what most need, and would miss
  the smaller delays there.
- **Margin:** for many configs the limit found by simulation is within 1% of these times, so keep a margin.
- **Pulse width:** the SRAM macro puts its read data out at the falling clock edge, and the exported pulses are
  T / 2 long. That sets T in 27 of the 96 configs. With short pulses the data has more time: pulses of 2 ns
  bring the slowest config at the typical corner from 43.1 to 33.7 ns.
- **BlockRAM clock:** it has to arrive after the fabric's clock, by 1.01 to 1.34 ns at the typical corner (1.72 to
  2.48 at `ss`, 0.70 to 0.89 at `ff`); the report gives the window. Outside it data is lost at any T.
- **Constant LUTs** put out their flop, not their table: a table glitches when its inputs change, and in some
  configs the glitches would run around a loop for ever. That is why a config needs 4 slow clocks between
  the load and its first vector (`clocks_after_load` in the manifest). The price is about two stuck-at faults per
  LUT, on the bit that selects the table's output instead of the flop, which only a few configs still use.
- **Smaller delays:** a burst at T finds a slow net when the path it uses has less time to spare than the delay.
  On the gates (typical corner, separate pins, 300 random transition faults in the tiles, each in up to 3
  configs at their own T, no margin) half of them are found from a delay of 4.4 ns and 90% from 11.5 ns. The
  bursts do use the long paths: 82 of the 96 configs fail once T is cut by up to 10%.
- **Loops:** a config leaves no loop in its logic. The 56 that remain on F1 are long wires that run back into
  themselves at the fabric's edge, rings of buffers that nothing drives; any other loop stops the command.
- **Not covered:** the wiring and clock tree of the BlockRAM (it has no layout here), the delay of the chip's pad
  cells and variation across the chip. Fabrics with supertiles (DSP) are refused.
- **Without a layout**, T has to be found on a chip known to be good: shorten it until the chip fails, then add
  a margin.

Experimental, off by default (no gain that can be told from noise): the route options
`comb`, `combcfg`, `srmix`, `bidirfix`, `cutfix`, `dspclr`, `dsppass=2`, `dspxdrop=1` and the
pack kind `ensr`. With `dsppass=2` most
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
fabtest memtest                # -> results/<fabric>/memtest/
fabtest memtest --inject 300   # + random storage faults per type
fabtest memtest --ports        # + every port logic fault (2 minutes)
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

F1 (4 x 5 tiles) hardened with sky130, 96 configs of the recommended recipe routed on the
RTL, 64 vectors each, 10,000 sampled faults (seed 5). Both columns count a fault that is
detected by three-valued simulation or from each of 8 random power-up states:

| F1 | hardened tiles | RTL synthesis |
|---|---|---|
| fault list | 28,470 | 71,428 |
| all faults | 93.37% | 99.27% |
| faults with a path to an output pad | **98.77%** | **99.41%** |
| of these: LUT4AB | 99.32% | 99.46% |
| RAM_IO | 99.31% | 99.57% |
| W_IO | 99.26% | 100% |
| BlockRAM | 99.09% | 98.36% |
| top-level wiring | 71.72% | 82.35% |

- **Transition faults** (`burst`, same configs, 10,000 faults): 98.05% on the hardened tiles.
- **Wires that end nowhere:** a hardened tile keeps every wire of its layout, and some of
  those at the fabric's border drive nothing. No test can detect the 1,592 faults on them (120 on
  the RTL). `scripts/open_ends.py WORK RUN_DIR` prints the coverage without them.
- **Power-up states:** the hardened logic contains loops that are closed only as a structure.
  In three-valued simulation they start X and stay X, although on a chip they settle. Each
  config is therefore also run from random power-up states, and the fault-free run must match
  the model in every one (96 of 96 configs). Detection from 8 states is strong evidence, not a
  proof for every state. `sim --states N` sets the number (default 0 on RTL synthesis,
  where three-valued simulation alone gives F1 98.17%).

**Slow clock buffers** (`fabtest check clock --late`): the transition figures leave the clock network out,
because a late clock edge is not a late value. This check makes one clock buffer slow at a time, so that
every flop behind it gets its clock late. Hardened F1, its 80 clock buffers, the same 96 configs in bursts:

| effect of the slow buffer | separate pins | shared pins |
|---|---|---|
| setup: what its flops put out misses the next clock of a burst | 80 | 80 |
| hold: its flops store the new value of a flop on time, at any clock speed | 69 | 80 |
| both | 80 | 80 |
| no-rise: the pulses of a burst are lost | 80 | 80 |
| no-fall: a burst counts as one clock | 69 | 80 |

- The 11 buffers missed with separate pins are those of the W_IO tiles: their flops store only the pads,
  which are held during a burst.
- Where the flops may keep an unknown power-up value (most of `no-rise`), a buffer counts when each of 4 random
  power-up states finds it: an estimate.
- An effect is applied to every path between late flops and flops on time; a real delay reaches only the paths
  that are short or long enough. On the gates with layout delays (typical corner, 27 pairs of a buffer and a
  config, each at the config's shortest T) the 3 pairs that this check calls not found pass, and 23 of the
  other 24 fail; the last one, a W_IO buffer, still passes at 11 ns, the longest delay tried. One config finds
  a LUT tile's buffer from a delay of 2 to 6 ns, a RAM_IO tile's from 1 to 6 ns and a whole RAM_IO column
  from 0.5 ns.

## A manufactured chip

[wafer.space run 1](https://github.com/mole99/wsrun1-fabulous-fpga) is a GF180 chip with a FABulous fabric:
14 x 9 tiles, 480 LUTs, 48 pads, RegFile, DSP and SRAM. Its repository has the tiles and their hardened netlists;
`scripts/tile_library.py` makes the project ("A fabric from a tile library" below). 96 configs of the
recommended recipe, 64 vectors each, pad inputs and outputs separate, seed 5:

| gates | faults | sample | all faults | without the part named |
|---|---|---|---|---|
| RTL synthesis | stuck-at | 10,000 of 868,036 | 96.89% +- 0.36 | 98.05% without the SRAM tiles |
| RTL synthesis | transition, `burst` | 10,000 of 676,324 | 94.66% +- 0.46 | 95.93% without the SRAM tiles |
| the chip's own tile netlists | stuck-at | 1,000 of 397,506 | 92.6% +- 1.6 | 94.8% without wires that lead to no output pad |

Stuck-at per tile type, RTL synthesis / the chip's netlists (1,000 faults only): LUT4AB 98.5% / 97.6%,
RegFile 98.1% / 86.3%, DSP 95.8% / 87.5%, W_IO4 100% / 100%. On the chip's netlists a fault counts as in the table
for hardened tiles (three-valued simulation or each of 8 random power-up states), and the figures per tile type
leave out the wires that lead to no output pad.

- **Checks:** 96 of 96 configs match the model on both sets of gates, replay in Icarus on the project's RTL and
  are byte-equal to `bit_gen`. Every config bit sits where the chip's own bitstream specification has it.
- **Not modelled:** the six 512 x 8 SRAMs and the warm-boot block. Their outputs count as unknown, so the SRAM
  tiles reach only 72% of their stuck-at faults (RTL synthesis).
- **Before a trial on this chip:** the fabric can start a warm boot itself, which would load another
  configuration during a test, and nothing in fabtest prevents that yet. The chip's own loader (SPI) is not simulated.

## How it was measured

Coverage is strict (except where the table for hardened tiles says otherwise): a fault counts
only with a definite 0 / 1 difference at a pad. Each
option was kept only if it gained on a fault sample that played no part in building the
configs (seed 2 minus the seed-1 sample), with a paired comparison of gained and lost faults
(z >= 2) and no tile type falling outside its interval. Choosing many options on one sample
favours that sample, so the published coverage is from a later one (seed 5). `fabtest prove` proves faults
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
- for `fabtest prove`: python-sat (`pip install python-sat`, or `pip install .[sat]`)
- for `fabtest memtest`: the OSS CAD Suite (nextpnr-generic with the `fabulous` uarch, yosys;
  tested with 2026-06-29) in `OSS_CAD_SUITE` or on `PATH`, and autoMBIST with `reset: sync`,
  `fail_ports` and `data_backgrounds` (its `dev` branch, December 2026; `AUTOMBIST` sets the
  command)
- for `fabtest timing`: OpenSTA (`sta` on the `PATH`, or `FABTEST_STA`), for hardened tiles only. Tested with
  2.7.0 and 3.2.0; the Nix environment of FABulous has one (2.7.0 with FABulous 2.2, 3.1.0 with 2.3)
- for `fabtest pack`: OR-Tools (`pip install ortools`, or `pip install .[pack]`); without
  it pack falls back to greedy first fit and says so

`scripts/env.sh` sets the tool paths (default: a FABulous venv in `../ext`) and puts `src/`
on `PYTHONPATH`; `scripts/fabtest` runs the command line from the checkout (`pip install -e .`
gives a plain `fabtest`, as the examples below write it). Packaging (Nix is the likely route)
will live in `package/`.

```bash
. scripts/env.sh
fabtest doctor        # which tools are there, and which steps a missing one stops
```

## Running

One command, in a FABulous project with the generated fabric RTL, to the test program:

```bash
cd /path/to/fabulous_project
fabtest run --suite recommended   # -> results/<fabric>/recommended/
```

It does init, synth, route (the suite's passes), faultsim, report and export (and with
`--cfgtest` the configuration-logic test), each step
skipped when its inputs did not change: a second run, or one after a crash, only does what
is left (faultsim resumes per chunk, routing from its last checkpoint, a tail step by its
rounds). `--total N` cuts the suite to N configs, `--sample N` sets the sampled faults
(0: every fault), `-r NAME` the run directory.

Nothing a step made is deleted on its own:

- A fault simulation whose inputs changed (netlist, configs, kernel, `[vectors]`) is moved
  to `faultsim/stale/<time>/`.
- A run that holds another fault sample (another `--sample` or seed) is refused: use
  another `--run`, or `--force` to move the old sample aside.
- `fabtest run` on a run whose configs it did not route (`fabtest route`, `--from`,
  `compact`) is refused; `--force` keeps them as `configs.<time>.json`. The same for the
  stages of another suite in `<run>/suite/` (kept as `suite.<time>/`).
- `fabtest route` on a run that holds configs is refused: `--extend` adds to them, `--force`
  keeps them as `configs.<time>.json`.
- `compact --as` never replaces another run. Each config keeps its number in the configuration
  data, so the results carried over are those of the new run.

One `fabtest sim` at a time works on a run; a second one is refused. The report says INCOMPLETE
when faults of the sample are missing and OUTDATED when the configs, netlist or code changed since.

`fabtest export stil` writes the export as one STIL file (`export/stil/fabtest.stil`) for a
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

The steps one by one, in the FABulous project (any directory below it, its work dir or a run
directory works too; from elsewhere `-C DIR`):

```bash
fabtest init                   # copy + parse -> build/fabtest/<fabric>
fabtest status                 # what is built, the latest results of each run, the current run
fabtest info --bels            # tiles, BELs and the plugin of each
fabtest synth                  # gate-level netlist and fault list
fabtest synth --netlist HARDENED_PROJECT --cells PDK.lib   # or: hardened tiles
fabtest route -r r1            # 24 configs into the new run r1 (--configs N)
fabtest use r1                 # r1 is the run of the commands below (or -r r1 on each)
fabtest sim --sample 2000      # fault simulation (also: fabtest faultsim)
fabtest report                 # the coverage again; report x: X per pad output and vector
fabtest check power            # power-up check of the X-only faults
fabtest prove                  # SAT: undetected faults no test detects
fabtest compact --target 99 --by items   # fewest configs (--keep N: the N best; --as NAME: the new run)
fabtest gaps                   # why the undetected faults are missed
fabtest pack                   # 8 configs for the undetected faults (--configs N)
fabtest pack --kinds mux,carry,ensr      # also LUT carry, EN / SR
fabtest check clock            # clock network, random power-up states (first 8 configs; --only 88-95: those)
fabtest check clock --late     # slow clock buffers, one at a time, every config
fabtest export                 # bitstreams, vectors, testbench, plan
results/<fabric>/r1/export/tb/run_icarus.sh   # replay on the generated RTL
fabtest cfgtest                # configuration logic, every fault (--led, --untestable)
fabtest export --port-test     # + the config-port test (--led: + LED)
fabtest export stil --replay FF00,FF01   # the export as STIL (IEEE 1450)
fabtest timing --layout HARDENED_PROJECT --corner tt=nom:CELLS.lib,SRAM.lib   # shortest T of the bursts (OpenSTA)
fabtest export --model transition        # the bursts -> export-burst-2-3/ (also: export stil)
fabtest check bitgen --only 0-3
fabtest memtest                # BlockRAM storage and port logic (see Memory test)
```

**A fabric from a tile library** (the FABulous chips built with LibreLane: one `fabric.csv`, the tiles in
`<library>/tiles/`, their BELs in `<library>/primitives/`, no `eFPGA_top.v`) first becomes a project:

```bash
python3 scripts/tile_library.py path/to/fabric.csv myproject   # copies the tiles, runs FABulous
cd myproject && fabtest init
```

The place of every config bit stays the library's, so the bitstreams fit the original chip. An I/O tile may have
any number of pads, each with its `Config_access`; I/O tiles have to be in the first column. Config bits in the
first or last row (e.g. a warm-boot tile) are loaded too: the script gives `eFPGA_top.v` a frame register for every
row, and a frame of the bitstream then holds all rows, as `bit_gen` writes it for such a fabric.

`scripts/run_demo.sh` does init, synth, sim, export and the Icarus replay on the demo
fabric with a stored config set. Every run writes its own directory `results/<fabric>/<run>/`
(`configs.json`, `faultsim/`, `transition/`, `timing/`, `report.txt`, `export/`,
`export-burst-2-3/`, and `run.json`: every command run on it, with its start, duration, result
and versions); `sim` and `export` take `--from JSON` to start a run from a stored config set.
`results/` is local.

Every command takes `-C DIR`, `-r NAME` (the run), `-j N` (jobs), `-q` (no progress) and
`--json`, before or after the command word. The result (a report, a status) goes to stdout,
progress to stderr; `--json` prints the result as JSON (`fabtest report --json`: the coverage
per part). Exit status: 0, 1 a failed step, 2 usage, 3 a precondition (no project here, no
such run), 4 a missing tool.

### Set once

`fabtest config` prints every setting in effect and where it comes from. Highest first: a
flag, a `FABTEST_*` environment variable, the project's `fabtest.toml`, the user file
`~/.config/fabtest/config.toml`, the default.

```toml
# ~/.config/fabtest/config.toml
[paths]
root = "~/runs/myfabric"     # work dirs in <root>/build/fabtest, runs in <root>/results
                             # (default: the checkout; also $FABTEST_ROOT)
[defaults]
suite = "recommended"        # fabtest run and fabtest route without --suite (also $FABTEST_SUITE)
[tools]
fabulous_python = ""         # a Python with FABulous; also bit_gen, autombist, yosys
```

The user file also takes the sections of `fabtest.toml` (`[faultsim]`, `[vectors]`, ...), and a
project's `fabtest.toml` takes `[paths]` and `[defaults]`. The integer and string keys have an
environment form `FABTEST_<SECTION>_<KEY>` (`FABTEST_FAULTSIM_SAMPLE=10000`).

The run of a command, first match: `-r NAME`, `$FABTEST_RUN`, the run directory the command is
started in, the fabric's current run (`fabtest use NAME`; `fabtest use --clear`), the fabric's
only run, the run whose configs changed last. Every command prints the run it took and why; one
that writes into a run says so when it had to take the last one. `route` without `--extend`
always makes a new run (named by `-r`, else by the time). A run made by `route --suite` keeps
its suite: `route --extend --opt KEY=VAL` on it means the suite's options with that change.

### Session shell

`fabtest shell` is a Tcl prompt and `fabtest -f flow.tcl` runs a script (Tcl is the one Python
ships; Debian / Ubuntu: `apt install python3-tk`). Every command is a Tcl command with the
arguments of the command line; `set_db` holds the settings for the session only; a command
returns its `--json` result as a dict. A script stops at the first failing command, names the
file and line, and exits with that command's status. Tcl's own `info` keeps its name: fabtest
info is `fabric`.

```tcl
set_db root    ~/runs/myfabric
set_db project /path/to/fabulous_project
set_db suite   recommended
set_db run     r1
synth
route --configs 24
set r [sim --sample 2000 --drop]
puts "coverage [dict get $r coverage] with [dict get $r configs] configs"
if {[dict get $r coverage] < 95} { pack; sim --drop }
export
```

### Names of fabtest 0.1

They still work and say on stderr what replaces them; they go with fabtest 0.3.

| fabtest 0.1 | now |
|---|---|
| `fabtest CMD <work dir> ...` | `cd` into the project (or `-C DIR`), no directory argument |
| `faultsim` | `sim` (`faultsim` stays) |
| `untestable` | `prove` |
| `powerup`, `clockcheck`, `bitgen-check` | `check power`, `check clock`, `check bitgen` |
| `xreport --json FILE` | `report x -o FILE` |
| `stil` | `export stil` |
| `--configs-from JSON` | `--from JSON` |
| `run --configs N`, `tail --to N` | `--total N` |
| `compact --configs N` | `--keep N` |
| `compact / pack --to NAME`, `tail --name NAME` | `--as NAME` |
| `clockcheck --from I --configs N` | `check clock --only I-J` |
| `memtest --seed N` | `--pnr-seed N` |
| `--opt a=1 --opt b=2` | also `--opt a=1,b=2` |
| `FABTEST_RESULTS` | `FABTEST_ROOT` (results and work dirs); the old one still sets the results alone |
| `FABLUT_VENV`, `FABLUT_EXT`, `FASTSIM_OSC`, `FASTSIM_NETLIST_CACHE` | `FABTEST_VENV`, `FABTEST_EXT`, `FABTEST_FASTSIM_OSC`, `FABTEST_FASTSIM_NETLIST_CACHE` |
| progress on stdout | on stderr (`2>&1` to keep one log) |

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
| `src/fabtest/` | the tool: `cli.py`, `project.py` (work dir), `spec.py` + `fabulous_loader.py` (the FABulous project), `config.py` (`fabtest.toml`, suites), `suites/`, `bels/` (BEL plugins), `pipeline.py` (run, route, faultsim, report, untestable, compact, pack, clockcheck), `timing.py` (OpenSTA on the hardened tiles), `settings.py` (where each setting comes from), `status.py`, `doctor.py`, `shell.py` (the commands of the same names), `cfgtest/` (configuration-logic test) |
| `src/fabtest/model/` | fabric models: `generic.py` (GenericFabric), `fullfabric.py`, `fabric.py`, tile models (`sm_model.py`, `wio_model.py`, `tile_model.py`, `tile_parse.py`), LUT bits (`configs.py`, `sm_configs.py`) |
| `src/fabtest/patterns/` | `config/`: test config router (`fab_router.py`), fault-targeted packing (`pack.py`); `faults/`: fault list generator |
| `src/fabtest/sim/` | fault simulator: `fastsim/` (C kernel and driver, power-up check), `stimuli.py`, `lateclock.py` (slow clock buffers), `pins.py` (pads as shared pins), `fsim2/` (fault pairs that need no simulation), `conesplit.py`, `graph.py`; `untestable.py` (SAT proof per fault), `gaps.py` (why faults are missed), `xdiag.py` (where the X come from) |
| `src/fabtest/synth/` | netlist flow (yosys templates, techmaps; `clkbuf_keep.v`: the tiles' clock buffers as cells); `hardened.py`: tiles from a hardened project |
| `src/fabtest/export/` | test program: `.bin` / `.hex` / `.vec`, plan, manifest, Icarus testbench; `stil.py` (STIL) |
| `src/fabtest/memtest/` | the memory test: fabric top and pin cells around autoMBIST's controller, storage fault model, simulation bench; the port logic test and its grading |
| `src/fabtest/native/` | C++ (pybind11) router search and loop check, built on first use into `build/native` (`FABTEST_NATIVE=0`: the Python path, same results) |
| `rtl/` | input RTL: LUT4AB, W_IO and term tile copies, the demo fabric copy, `bram/sram_model.v` |
| `tb/` | testbench templates (`fabtest_tb.v.in`, `fabtest_ports_tb.v.in`, `sram_sim.v`) |
| `tests/` | `run_all.py`; `model/`, `patterns/` (R0 / R1 / R2), `export/`, `cli/` (commands, `fabtest run`), `cfgtest/`, `sat/` (the untestable check), `memtest/`, `fabrics/` (F1 to F4: `make.py` builds them with FABulous), `rtl/` (Icarus replay), `golden/` (reference hashes and the four config sets) |
| `scripts/` | `env.sh`, `fabtest`, `run_demo.sh`, `tile_library.py` (a project from a fabric with a tile library); measurement tools: `identity.py` (default output unchanged), `trackcmp.py` (paired comparison of two runs), `belmark.py` / `belroute.py` / `belsim.py` / `stimproof.py` (BEL-mode overlays and their re-simulation), `smcensus.py` (why switch-matrix faults are missed), `vecmark.py` |
| `package/` | packaging (placeholder) |

## Not covered yet

- the RegFile storage on its own (the BlockRAM storage has `fabtest memtest`)
- most faults that only reach a pad as X (power-up values, words not yet written): `fabtest check power`
  decides the few it can prove for every power-up state
- fanout-branch faults (only stem faults are counted) and bridging faults
- small delays: no command measures them (see "How short T may be" for F1)
- several clock domains
- `fabtest timing` on fabrics with supertiles (DSP)
- memories other than `BlockRAM_1KB`, and warm-boot blocks: their outputs count as unknown
- the configuration logic together with the fabric in one simulation (it is tested against a model of the
  config memory)
- a trial on a chip or an FPGA board, and the STIL file in a tester's own software

## License

See `LICENSE`.

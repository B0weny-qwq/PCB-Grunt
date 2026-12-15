# PCB Grunt

[简体中文](README.md) · **English** · [Process editor](#process-editor) · [Quick start](#quick-start) · [Gallery](#gallery) · [Agent Skill](SKILL.md)

**Sketch the first few millimeters of a dense BGA breakout.**

Both Ethernet PHYs sit north of the SoC. Which mux group gives them a clean way out? If the DDR devices sit to the west, which signals need a layer change? Describe the interfaces and placement to an agent. It drafts a pin assignment, then local Python scripts check the pin table, flag conflicts and sketch the escape routes for you to review.

<p align="center">
  <img src="docs/assets/pcb-grunt.gif" width="800" alt="RK3576 six-layer stack, four-way breakout and close-ups of LPDDR4X, dual MAC, CSI, UFS, USB 3.0 and HDMI">
</p>

PCB Grunt pairs an [Agent Skill](SKILL.md) with a [local CLI](scripts/pcb_workflow.py). The scripts also work on their own, without an MCP server. **Spend less time cross-checking tables and redrawing breakouts. Keep control of placement, routing and sign-off.**

## Gallery

| Pin planning · Locked V2 | Short escapes · CleanBGA |
| :---: | :---: |
| [![Top view of the RK3576 ball map, grouped by interface](docs/assets/rk3576-locked-v2.png)](docs/assets/rk3576-locked-v2.png) | [![KiCad top and bottom copper overlaid and colored by net](docs/assets/rk3576-cleanbga.png)](docs/assets/rk3576-cleanbga.png) |
| 568 of 698 balls assigned, grouped by destination | 575 balls assigned after adding USB3 OTG1 |

These are two revisions of the same study. The right image overlays KiCad copper plots, with nets highlighted by function and GND in gray. Select either image for the full resolution.

| LPDDR4X · DQ and ground | Dual MAC · ETH0 / ETH1 | MIPI CSI3 · CLK / D3 |
| :---: | :---: | :---: |
| ![DDR single-ended signals and ground](docs/assets/preview-ddr.png) | ![Two RGMII groups](docs/assets/preview-mac.png) | ![CSI3 differential exits](docs/assets/preview-csi3.png) |
| **UFS · TX** | **USB 3.0 · OTG1** | **Power · Local vias by quadrant** |
| ![UFS transmit pairs](docs/assets/preview-ufs.png) | ![SuperSpeed receive and transmit pairs](docs/assets/preview-usb.png) | ![Short power connections colored by rail](docs/assets/preview-power.png) |

**Why stop at the edge of the package?** The layer and order in which traces leave the ball field can force detours later. Review exit order, polarity and via placement first. Route to the actual endpoints and tune lengths once the layout is known.

## Quick start

Use **Python 3.11 or newer**. This example runs on the included [RK3576 V1.5 pin table](presets/chips/rk3576/pinout_v1.5.json) and [ETH0 assignment](examples/rk3576-eth0.csv). No KiCad or JLCEDA installation is needed.

```sh
git clone https://github.com/B0weny-qwq/PCB-Grunt.git
cd PCB-Grunt
python -m venv .venv
```

From the repository root, run `.\.venv\Scripts\python.exe -m pip install -e ".[dev]"` on Windows or `.venv/bin/python -m pip install -e ".[dev]"` on macOS / Linux. The launcher picks up `.venv` automatically.

### Process editor

On Windows, double-click [PCB-Grunt.cmd](PCB-Grunt.cmd). Alternatively, run:

```sh
python scripts/pcb_workflow.py cli fab ui
```

![Process editor with a live via preview](docs/assets/fab-ui.png)

Choose the layer count, board thickness, copper weight and stackup. These are **project presets**, not price tiers. For six layers with 1 oz outer copper, Default uses 4/4 mil tracks and clearance, with a 12/18 mil drill/pad. Tight keeps a 0.30 mm drill with a 0.40 mm pad. Small uses 0.20/0.35 mm. Both use 0.09 mm width and clearance. Custom also accepts JLCEDA Pro outer-layer rules exported in mil, taking the largest applicable clearance. Via-in-pad requires separate permission.

**试算** runs the built-in ETH0 example or a local `balls.json` against the draft. **另存方案** saves a copy. **应用到求解器** sets the profile for `cli bga solve` and `cli fab emit-rules` in the same working directory. Explicit `--stackup` wins. Profiles live in `output/fab-profiles/`. No source PCB or fixed CleanBGA study is changed.

Sources checked 2026-12-15: [JLC fabrication capabilities](https://www.jlc.com/portal/vtechnology.html) and [JLCPCB stackups](https://jlcpcb.com/impedance). Seven 1.6 mm four- and six-layer stacks are included. Other combinations are custom. No legacy impedance or delay profile is assumed. JLC script arguments record geometry, not native DRC changes. Verify the [actual quote](https://pcb.jlc.com/newOrder/).

### 1. Pick a mux group

```sh
python scripts/pcb_workflow.py cli pinmux query ETH0 --edge NORTH --mux M0
```

The query finds 18 functions. The example uses the 12 RGMII signals plus MDC and MDIO. It leaves MCLK and three PTP functions out. The first few rows look like this:

```csv
ball,net,function,tier,group
1A7,ETH0_MDC,ETH0_MDC_M0,LS,ETH0_MGMT
A9,ETH0_MDIO,ETH0_MDIO_M0,LS,ETH0_MGMT
B11,ETH0_TXCLK,ETH0_TXCLK_M0,HS_SE,ETH0_TX
```

The three required fields are `ball` (package ball ID), `net` (schematic net name) and `function` (SoC mux function). The `edge` field in the results identifies the ball's location on the package, not the location of the PHY.

### 2. Validate and export

```sh
python scripts/pcb_workflow.py pins --assignment examples/rk3576-eth0.csv --out output/eth0
```

| File | What to look for |
| --- | --- |
| `pinmux.json` | Duplicate balls, unsupported functions, conflicting mux groups and voltage conflicts where data is available |
| `pinmap.csv` | 14 assignments with edges and coordinates for schematic review, not a complete netlist |
| `balls.json` | All 698 ball positions, including unassigned ones, with coordinates and diameters in mm |

`pins` requires a new output directory. On a validation conflict it writes the report but no CSV. **All 14 example signals lack voltage-domain metadata** and appear in `missing_power_domain`. The separate `unspecified_voltage` field lists balls with a known domain but no requested voltage. Check both against the schematic.

### 3. Sketch the breakout

```sh
python scripts/pcb_workflow.py cli bga solve --spec output/eth0/balls.json --out-dir output/sketch
```

Open `output/sketch/l1_fanout.png` for the top-layer sketch and `fanout_result.json` for the segments and via positions. Applying Small with via-in-pad enabled produced **3 direct escapes, 6 ordinary vias and 5 vias in pads**. Without permission, B9 through B13 have no candidate site. Only `OPTIMAL` and `FEASIBLE` in `metrics.solver_status` indicate a solution. Infeasible runs retain diagnostics and exit nonzero.

The generic solver uses OR-Tools CP-SAT to select via sites and share vias between nearby power or ground balls on the same net. Without an active profile the CLI uses the legacy `jlc_6l_3313a` preset. `pofv_free` never grants permission. Explicit overrides: `--allow-via-in-pad` or `--no-via-in-pad`.

## Use as a Skill

```sh
python scripts/package_skill.py --install
```

This binds the current checkout to `$CODEX_HOME/skills/pcb-grunt`, defaulting to `~/.codex/skills/pcb-grunt`. It will not overwrite an existing installation. Try this prompt in your next turn:

> $pcb-grunt Find the north-side RK3576 ETH0 M0 pins. Keep MDC and MDIO, group TX and RX separately, and export a CSV and conflict report. List the balls missing voltage data. Leave the board untouched.

To move the Skill to another machine, run `python scripts/package_skill.py --archive output/pcb-grunt-skill.zip`. Extract it and install the dependencies in `requirements.txt` from the `pcb-grunt` directory. The ZIP includes the scripts, source and presets, but no private boards.

## Reading the results

These numbers come from reading back the **CleanBGA study** shown above. They are not the output of the 14-signal ETH0 example.

| Check | Result | Interpretation |
| --- | ---: | --- |
| Local signal exits | 148 / 217 | 103 direct on L1, 45 on L6. An exit is not an end-to-end connection. |
| GND balls reaching a via | 265 / 268 | 61 ground vias, counted using actual copper connectivity |
| Power balls reaching a via | 89 / 90 | Local connections only, not a complete power network |
| Exit-order inversions | 0 pairs | Limited to the 71 nets comparable with the PCB5 reference |
| Projected crossings | 22 pairs | Traces on different layers overlap in plan view. These are not same-layer shorts. |

Traces can cross in projection and still leave the package in the correct order. Check the signal type, too: RGMII and DDR DQ are single-ended; DDR CLK and DQS are differential. Do not swap P/N, lanes, DQ or CA just to remove crossings.

<details>
<summary>Study prerequisites, reproducibility and open issues</summary>

`review` reads the fixed design without modifying it. With `--reference`, it also compares exit order against PCB5. Without a reference, `inversions: null` means unmeasured. `rebuild` retains the Direct R3 signal copper, solves power and ground again and writes a separate JLCEDA project. Add `--kicad` to export a six-layer review page.

The original boards, locked assignment, rules and local EDA packaging environment are not distributed. **The public example cannot regenerate the demonstration board.** See [SKILL.md](SKILL.md) and the [readback script](scripts/rk3576_workflow.py) for the input contract.

The study still has 27 differential-width warnings, 7 pairs with more than 10 mil of local length mismatch, and 7 ball assignments that differ from the reference. Verify the package and pin table, confirm via-in-pad and annular-ring limits, refill zones, run native DRC and check impedance, return paths and end-to-end timing before fabrication.

</details>

## Development

```sh
python scripts/pcb_workflow.py --help
python scripts/pcb_workflow.py cli --help
```

Run `python -m pytest -q` with `.venv` activated. Tests requiring local board fixtures skip when those files are absent.

[Pin validation](src/pcb_grunt/stage1_pinmux.py) · [Stackups](presets/stackups) · [Generic solver](src/pcb_grunt/stage3_bga_ddr.py) · [Exit order and crossings](src/pcb_grunt/escape_order.py) · [Connectivity](src/pcb_grunt/escape_audit.py) · [Timing](src/pcb_grunt/stage4_timing.py)

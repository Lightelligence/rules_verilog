# Verilog rules for Bazel

This repository pins Bazel 7.7.1 in `.bazelversion`. The final supported host is
Red Hat Linux with Python 3.12; macOS checks are useful for rule generation but
do not replace licensed VCS/Xcelium runs on Red Hat.

## Setup
                                                                                                  
Add the following to your `WORKSPACE` file:

```skylark
load("@bazel_tools//tools/build_defs/repo:http.bzl", "http_archive")

RULES_VERILOG_COMMIT = "<40-character commit SHA>"

http_archive(
    name = "rules_verilog",
    urls = ["https://github.com/Lightelligence/rules_verilog/archive/{}.tar.gz".format(RULES_VERILOG_COMMIT)],
    sha256 = "<sha256 of the archive>",
    strip_prefix = "rules_verilog-{}".format(RULES_VERILOG_COMMIT),
)

load("@rules_verilog//:deps.bzl", "verilog_dependencies")
verilog_dependencies()

load("@rules_python//python:repositories.bzl", "py_repositories")
py_repositories()
```
The second load/call initializes the pinned rules_python 0.40 repositories after
`verilog_dependencies` declares `@rules_python`. Pin a reviewed commit and its
archive SHA rather than tracking `main` directly.

The rules use the workstation Python 3.12 environment so simulator-side Python
packages remain available. Ensure `python3.12` is on `PATH`, then add:

```bazelrc
build --incompatible_use_python_toolchains=false
build --python_path=python3.12
build --action_env=PATH
```


Cadence Xcelium test actions need both `HOME` and `LM_LICENSE_FILE`; pass them via `test --test_env` in your `.bazelrc` file (keeping them off `build --action_env` so shared build and digest caches are not invalidated across users or license changes):

```
test --test_env=HOME
test --test_env=LM_LICENSE_FILE
```

VCS is the default simulator for `simmer`, DV testbenches, and one-step unit
tests and RTL lint. Explicit rule values and `--simulator` still take
precedence; `SIM_PLATFORM` overrides the `simmer` fallback. To select XRUN for
one-step rules that omit `simulator`, set
`--@rules_verilog//:verilog_unit_test_simulator=XRUN`.

Load the simulator modules selected by your project before invoking Bazel or
`simmer`. Module selection belongs to the project/job entry point; generated
commands invoke `vcs`, `xrun`, `simv` and the associated viewers and coverage
tools directly from `PATH`. Keep each tool flow in its own job environment.

For DPI header repositories, export `VCS_HOME` or `XCELIUMHOME` before Bazel
starts. Missing installation roots or headers fail during repository setup.
Pass the selected environment through Bazel's action/test settings, including
`PATH`, the required installation roots, license variables and
`LD_LIBRARY_PATH`. The repository `.bazelrc` shows these settings; consumers
must configure their own `.bazelrc`.

A named config can select VCS without replacing tool commands:

```bazelrc
build:vcs --@rules_verilog//:verilog_unit_test_simulator=VCS
```

Then run the test suite with VCS selected for one-step unit tests and RTL lint
tests that do not set `simulator` explicitly:

```bash
bsub -I -q syn bazel test --config=vcs //... --test_tag_filters=-no_ci_gate \
  --cache_test_results=no --jobs 8 --test_output=all 2>&1
```

An explicit `simulator = "XRUN"` or `simulator = "VCS"` on a target takes
precedence over the config default. VCS one-step unit tests compile with `vcs`
and then execute the generated `simv` directly by default,
so the compile and runtime processes share the same tool environment. VCS
one-step FSDB dumping is currently disabled; the wave commands remain in the
Synopsys templates as comments.

The bundled SVUnit template follows the configured simulator. Under VCS it
uses `runSVUnit -s vcs` through `verilog_rtl_svunit_test_command_vcs`; explicit
`simulator = "XRUN"` still takes precedence.

For RTL unit tests, put compile/elaboration controls in `pre_flist_args` or
`post_flist_args` and runtime plusargs in `run_args`. The VCS compatibility
path also moves legacy non-compiler plusargs from the flist argument attributes
to the generated `simv` invocation.

For RTL lint, legacy `rulefile` values remain associated with Cadence/HAL when
VCS is selected by `--config=vcs`; rules_verilog uses its built-in VCS policy
instead. Set `rulefile_vcs` when a target needs project-specific VCS lint
options. Targets that explicitly set `simulator = "VCS"` may continue using
`rulefile` for backward compatibility.

For `simmer` VCS runs, no simulator flag is needed unless overriding `SIM_PLATFORM`. VCS, `simv`, URG and Verdi run directly in the selected environment.

```bash
simmer -t //hw/dv/project_benches/sys/tb:some_vcs_test --simulator VCS
```

Override the launcher with `RV_VCS_RUNNER` or `--vcs-runner` only when a project needs an explicit command prefix, such as an LSF scheduler.

### Interrupting a regression

During an interactive run, `Ctrl-C` opens a terminal menu. Choose `stop` for bounded SIGTERM/SIGKILL cleanup and
interrupted-history persistence, `pause` to stop active process groups and prevent new jobs from launching, `continue`
to keep running, or `status/logs` to print active job directories and log paths. A paused regression can then be resumed
or stopped. Non-interactive runs stop immediately so batch jobs and CI never wait for input.

Sending `SIGTERM` to simmer (for example, `kill -TERM <simmer-pid>`) also performs bounded cleanup, without
opening the menu. After cleanup, both Ctrl-C `stop` and SIGTERM print a final snapshot to the terminal and
`simmer.log`: passed/failed/interrupted/not-run counts, interrupted or failed cases with seeds and elapsed
times, and available compile/simulation logs and wave-viewer paths. This also works without wave capture;
unknown simulation time is shown as `-`. The snapshot is printed even if saving history fails.
Repeated SIGINT/SIGTERM signals are ignored during cleanup. Ctrl-C exits with status 130; SIGTERM exits
with status 143. `kill -9`, a subsequent forced kill by the scheduler, or host loss cannot guarantee this output.
This does not change how an EDA process terminated independently of simmer is classified.

### Inspecting active runs

Use `simmer --status` or its short alias `simmer --st` to print every active simmer run for the current project. The
query exits before discovery and shows the reconstructed `bsub` command, LSF job/queue/host metadata, compile log, and
the single-test result log or multi-test regression log. Multi-test runs show aggregate finished/active/queued counts
without expanding individual cases. Active records are isolated under `.simmer/runs/` and removed when their owning
process exits.

Large VCS regressions continue to use the reusable two-step
`verilog_dv_tb` + `simmer` flow. Bazel one-step DV and RTL unit tests support
both Xcelium and VCS.

### VCS FSDB wave dumping

VCS wave capture uses FSDB. These commands cover the generated simmer flow:

```bash
# Default hdl_top scope, all hierarchy, full simulation.
simmer -t 'sys_tb:smoke_test@1' --simulator VCS --waves

# Selected RTL and SystemVerilog interface scopes at UCLI depth 8.
simmer -t 'sys_tb:smoke_test@1' --simulator VCS \
  --waves hdl_top.dut hdl_top.spi_apb_if hdl_top.mcp_axi_if --wave-depth 8

# Capture only the 1000 ns through 50000 ns interval.
simmer -t 'sys_tb:smoke_test@1' --simulator VCS \
  --waves hdl_top.dut --wave-start 1000 --wave-end 50000

# Use a project-owned UCLI file for per-scope depth and advanced FSDB controls.
simmer -t 'sys_tb:smoke_test@1' --simulator VCS --waves \
  --wave-tcl ./debug/vcs_fsdb_dump.tcl
```

The generated FSDB controls are:

All standard VCS compile paths use `-debug_access+r+w+f` by default, providing
signal read/write/force access required by UVM HDL deposit/force calls and DUT
memory backdoor loads without requiring waves. Benches that need none of that
can lower the level with `--vcs-debug-access {r,none}` or
`verilog_dv_tb(vcs_debug_access = ...)` to cut compile and simulation cost. Wave builds additionally enable KDB and
FSDB capture; they do not enable VPI or UVM transaction recording.

| simmer argument | Effect |
|-----------------|--------|
| `--waves [scope ...]` | Enables FSDB and force/release/deposit metadata; no scope defaults to `hdl_top`. |
| `--wave-depth N` | Applies depth `N` to every selected scope. The default is 10; use 999 for all hierarchy. |
| `--wave-start NS` | Starts dumping at an absolute, non-negative simulation time in ns. |
| `--wave-end NS` | Stops dumping at an absolute time in ns; it must be greater than `--wave-start`. |
| `--wave-tcl FILE` | Uses a VCS UCLI file instead of generated scope, depth, and time commands. |

Copy the [VCS FSDB Tcl example](docs/examples/vcs_fsdb_dump.tcl) when different
scopes need different depths or when `dump -add` needs advanced UCLI options.
The generated flow keeps `-aggregates` and
`-fsdb_opt +packedmda+struct+parameter`; `-fsdb_opt` is still needed to select
those object types and is independent of glitch and force capture. Other useful
revisions include `-ports`/`-in`/`-out`/`-inout` and `-fsdb_opt` values such as
`+mda`, `+sva`, `+strength`, `+Reg_Only`, `+IO_Only`, or `+by_file=<file>`.
UCLI also supports `dump -suppress_file`, `dump -suppress_instance`, and
`dump -deltaCycle`; follow the installed VCS guide because ordering and setup
requirements vary by option.

For FSDB wave runs, simmer passes `+fsdb+force` to record force, release, and
deposit information for Verdi. Glitch capture is not enabled by default. UCLI
`dump -forceEvent` is VPD-only and must not be used for FSDB.

With `--wave-tcl`, the Tcl file owns scopes, depths, and dump timing. Simmer
still passes `+fsdb+force`. Keep the output at `$::env(SIMRESULTS)/waves.fsdb`,
the path opened by `run_waves.sh`. For both VCS and Xcelium, `--waves` generates this viewer
script before simulation starts and retains it after interruption. It attempts
to open whatever data is available, without guaranteeing an intact or complete
database; if the wave artifact does not exist yet, it reports its path.
Open Verdi locally or through the site LSF queue:

```bash
./run_waves.sh
SIMMER_WAVE_LAUNCHER="bsub -I -q syn" ./run_waves.sh
```

### Bazel unit tests

One-step unit-test targets can select a simulator explicitly:

```starlark
verilog_rtl_unit_test(
    name = "counter_test_xrun",
    deps = [":counter_test_top"],
    simulator = "XRUN",
)

```

Load the Xcelium environment and select XRUN independently from the VCS flow:

```bazelrc
build:xrun --@rules_verilog//:verilog_unit_test_simulator=XRUN
```

Run the Xcelium unit test on the Red Hat workstation:

```bash
bazel test --config=xrun //path/to:counter_test_xrun
```

To let `--config=vcs` select VCS for RTL/DV unit tests and RTL lint tests,
omit the target-level `simulator` attribute and use the VCS build settings shown
above.
The bundled SVUnit template supports Xcelium and VCS. A project-specific custom
template remains simulator-specific unless it implements both backends.

Module loading is completed before launching a flow. Generated commands inherit
that environment and do not select or load site modules.

### VCS Partition Compile

VCS enables automatic compile fingerprint reuse and Partition Compile by
default. An unchanged fingerprint bypasses VCS; a changed build uses the
allocation-aware partition flow (automatic single-worker allocations use
regular `-Mupdate` as a crash safeguard; explicit partition options opt in).
The writable partition database is
`<tb>__VCS_VCOMP/partitionlib`; `--waves` and `--gui` compile into the sibling
`<tb>__VCS_VCOMP_WAVES` and `<tb>__VCS_VCOMP_GUI` directories, so a debug rerun
keeps the batch `simv`, fingerprint, and partition database instead of
rebuilding them. Stable third-party IP/VIP
partitions are reused while changed project RTL and testbench partitions are
rebuilt. Tune parallel compilation after measuring the workstation:

```bash
simmer -t 'sys_tb:smoke_test@1' --simulator VCS \
  --vcs-partcomp-jobs 16 --vcs-profile
```

Use `--no-vcs-partcomp` for an unsupported VCS release or a regular `-Mupdate`
comparison. Use `--no-vcs-auto-compile-cache` to invoke VCS even when the
fingerprint matches. Shared partition databases and the full compatibility
guidance are documented in [VCS and Xcelium
workflow](docs/simmer_vcs_xcelium.md#vcs-partition-compile).

When a real project source edit still makes the VCS two-step frontend parse
large frozen VIP filelists, opt the testbench into
`verilog_dv_tb(vcs_three_step = True, ...)`. The three-step flow runs one
`vlogan -incr_vlogan` command for the dependencies selected by
`vcs_vlogan_precompile_deps` and another for the remaining project filelists.
The frozen group can skip analysis after a project edit while preserving
cross-file macro state inside each group. Before the project group, the flow
replays top-level `.vh` and `.svh` entries from frozen filelists so generated
RTL wrapper macros remain available without editing RTL sources. Other macro
state does not cross the group boundary, so downstream sources must import
compiled packages rather than depend on nested include-guard side effects from
the frozen group. Analysis and elaboration arguments must be split between
`vcs_vlogan_args` and `vcs_elab_args`; see the
[three-step incremental analysis
workflow](docs/simmer_vcs_xcelium.md#vcs-three-step-incremental-analysis).

### VCS runtime profiling and FGP

Measure runtime bottlenecks before tuning with `--vcs-simprofile time` or
`--vcs-simprofile mem` (run time and memory profiling separately so results do
not skew each other; both modes share the same `-simprofile` compiled `simv`
through the compile cache and automatically run `profrpt` into
`<job_dir>/profrpt_<mode>`):

```bash
# 1) Runtime hotspot profiling (writes <job_dir>/profrpt_time)
simmer -t 'sys_tb:smoke_test@1' --simulator VCS --vcs-simprofile time

# 2) Memory profiling (reuses the -simprofile build; writes <job_dir>/profrpt_mem)
simmer -t 'sys_tb:smoke_test@1' --simulator VCS --vcs-simprofile mem
```

When profiling shows CPU-bound simulation that benefits from multi-threading,
enable VCS Fine-Grained Parallelism (`--fgp N`). With `--waves`, simmer
automatically passes `num_fsdb_threads:N` (override with
`--fgp-fsdb-threads M`) and accounts for both simulation and FSDB threads in
its job scheduler:

```bash
# Auto-size FGP from LSF/Slurm CPU allocation and test count (capped at 8 cores
# per test so bsub -n 16 compiles at 16 cores while 1 test caps at 8 cores:
# 1 test -> num_threads:7,allow_less_cores; 1 test + --waves -> 5 + 2 FSDB;
# 8+ tests on -n 8 -> disables FGP to keep full single-core parallel throughput)
bsub -Is -n 8 -R "span[hosts=1]" -q syn \
  simmer -t 'sys_tb:long_test@1' --simulator VCS --fgp auto

# Explicit batch multi-threaded simulation (-fgp=num_threads:4)
simmer -t 'sys_tb:long_test@1' --simulator VCS --fgp 4

# Explicit FGP with FSDB waves (automatically passes -fgp=num_threads:4,num_fsdb_threads:4)
simmer -t 'sys_tb:long_test@1' --simulator VCS --fgp 4 --waves hdl_top.dut

# Tune FSDB dump threads, heavy PLI/DPI scheduling, and shared-host fallback
simmer -t 'sys_tb:long_test@1' --simulator VCS --fgp 4 --waves hdl_top.dut \
  --fgp-fsdb-threads 2 --fgp-schedpli --fgp-allow-less-cores
```

`--fgp` cannot be combined with `--gui` because `--gui` enables
`-debug_access+all+reverse`.

### VCS force event report

A design that is forced during simulation can be audited from a time-ordered
report instead of attached debug sessions. `--force-list` writes
`<job_dir>/force_list.log`; `all` (the default) compiles with `-force_list` and
also runs `simv -force_list <file>`, so language `force`/`release`/`$deposit`
events and external UCLI/PLI/VHPI forces are both reported. `external` passes
the runtime option only and therefore reports external forces without language
events:

```bash
# Language + external force/release/$deposit events, ordered by simulation time
simmer -t 'sys_tb:smoke_test@1' --simulator VCS --force-list

# External forces only (no compile-time -force_list, so a cached simv is reused)
simmer -t 'sys_tb:smoke_test@1' --simulator VCS --force-list external

# Limit the report to selected hierarchies and compress it (<job_dir>/force_list.log.gz)
simmer -t 'sys_tb:smoke_test@1' --simulator VCS --force-list \
  --force-list-hier force_hier.cfg --force-list-compress
```

The `--force-list-hier` file uses one `+/-<instance> <depth>` statement per
line: `+` includes an instance tree, `-` filters it out, depth `1` covers only
the named instance, and depth `0` covers all sub-instances. VCS needs
`-debug_access` for this reporting, so `--vcs-debug-access none` is rejected.
A report file is written per simulation run and is never shared between
parallel tests.

### VCS ICO and VSO.ai

ICO, VSO.ai CSO and VSO.ai Coverage Directed Solver are separate opt-in flows:

```bash
simmer -t 'sys_tb:*@20' --simulator VCS --ico \
  --ico-shared-record /nfs/project/ico/shared_record

simmer -t 'sys_tb:*@100' --simulator VCS --vso --vso-cbv --vcs-cm line \
  --vso-dbdir /nfs/project/vso/model --vso-phase stress:3

# CCEX is automatic with --vcs-cm (opt out with --no-vso-ccex).
simmer -t 'sys_tb:*@20' --simulator VCS --vcs-cm line \
  --vso-ccex-auto-merge-dir /nfs/project/ccex/shared
```

ICO uses the runtime-only shared-CDB model from the Y-2026.03 ICO Guide. VSO.ai
CSO uses the documented simplified init/ask-all/execute/finalize+merge model;
CCEX adds `-vso ccex` at compile and runtime and is selected automatically with
`--vcs-cm` unless CSO, ICO, `--gui`, `--dtl`, or `--no-run` is used. The three
flows cannot be combined in one invocation and still require licensed Red Hat
validation.

### Xcelium MSIE gatesim

For heavy gate-level simulation, keep the stable gate netlist in
`msie_primary_deps` and the changing testbench/tests in
`msie_incremental_deps`. Simmer generates both Xcelium filelists through Bazel;
do not maintain source-tree `msie/*_prim.f` or `*_incr.f` files.

Run the same test target with the same `SIMRESULTS` and `--dir-suffix` through
the three multi-step stages. The suffix accepts portable letters, digits,
periods, underscores and hyphens; simmer normalizes any leading underscores to
one separator and rejects path separators or traversal.

```bash
MSIE_KEY='XCELIUM-25.03:netlist-r42:sdf_wc'
simmer -t 'gate_tb:smoke_test@1' --simulator XRUN \
  --msie-href dut --dir-suffix _sdf_wc
simmer -t 'gate_tb:smoke_test@1' --simulator XRUN \
  --msie-prim dut --msie-primary-name dut_sdf_wc \
  --msie-primary-key "$MSIE_KEY" --dir-suffix _sdf_wc
simmer -t 'gate_tb:smoke_test@1' --simulator XRUN \
  --msie-incr dut_sdf_wc --msie-primary-key "$MSIE_KEY" \
  --dir-suffix _sdf_wc
```

The incremental stage validates the primary top/name, corner key, generated
filelist, primary inputs, href/externs, coverage/debug configuration and
Xcelium environment before XRUN starts. Full BUILD configuration, coverage
rules and rebuild instructions are in the
[Xcelium MSIE gatesim workflow](docs/simmer_vcs_xcelium.md#xcelium-msie-gatesim).

### Regression dashboard

The retained static HTML dashboard is generated by default when a `simmer`
regression plans more than one simulation. A single test/iteration does not
generate a report unless `--report` is explicit; `--no-report` disables reports
for a regression. Always quote test globs so the shell does not expand them.
Override the report root for a VCS or Xcelium regression with:

```bash
simmer -t 'sys_tb:*@2' --simulator VCS \
  --report-dir "$PWD/report-output"

simmer -t 'sys_tb:*@2' --simulator XRUN \
  --report-dir "$PWD/report-output"
```

Add simulator-specific coverage when coverage results should appear in the
dashboard:

```bash
simmer -t 'sys_tb:*@10' --simulator VCS --vcs-cm A \
  --report-dir "$PWD/report-output"

simmer -t 'sys_tb:*@10' --simulator XRUN --coverage A \
  --report-dir "$PWD/report-output"
```

For VCS, `--vcs-cm-cond obs+event`, `--vcs-cm-tgl portsonly`,
`--vcs-urg-parallel`, `--vcs-urg-show-tests`, and `--no-vcs-urg-grade` expose the documented coverage
collection and merge controls without leaking them into XRUN.

Configure coverage files on the matching testbench target: use `vcs_cm_hier`
for VCS or `xcelium_covfile` for Xcelium, plus `dut_top`/`dut_instance` when the
defaults do not match the design hierarchy. Failed tests and stale databases
are excluded from the current-run coverage merge; unavailable metrics display
as `N/A` rather than a false zero.

Coverage totals follow the two-level average used by OpenTitan's pinned DVSim
1.34.1. Code Coverage is the arithmetic mean of the available Line/Statement,
Branch, Condition/Expression, Toggle and FSM metrics; Block is shown when
reported but is not part of that average. Total Coverage is the arithmetic mean
of the available Code Coverage, Assertion Coverage and Functional CoverGroup
Coverage values. Missing values are omitted from each denominator. A simulator
`SCORE`/`Overall` value is retained as `cov_vendor_score` in `regressions.json`
for reference, but is not used as Code Coverage or Total Coverage.

The dashboard entry point and drill-down pages are written under:

```text
<report-dir>/regression_report/index.html
<report-dir>/regression_report/<project>/index.html
<report-dir>/regression_report/<project>/<bench>/index.html
<report-dir>/regression_report/<project>/<bench>/<timestamp>.html
<report-dir>/regression_report/open_<timestamp>.sh
```

At completion, `simmer` prints the executable launcher for that exact run. Open
the report on a Red Hat workstation with the printed command, for example:

```bash
/path/to/regression_report/open_20260716_140000_000001.sh
```

For a remote workstation, serve the static files on its loopback interface:

```bash
python3.12 -m http.server 8000 \
  --bind 127.0.0.1 \
  --directory "$PWD/report-output/regression_report"
```

Forward that port from the local machine, then open `http://localhost:8000/`:

```bash
ssh -N -L 8000:127.0.0.1:8000 user@redhat-host
```

The default report root is `<regression-dir>/regression_results`, derived from
the current user's simulation result directory and checkout. It is not a fixed
user or project path. Override the report per command with `--report-dir`, or
configure shared result and report locations and a public URL:

```bash
export SIMRESULTS=/nfs/regression
export SIMMER_REPORT_DIR="$SIMRESULTS/webroot"
export SIMMER_REPORT_URL=https://regression.example.com/regression_report
simmer -t 'sys_tb:*' --simulator VCS
```

`SIMMER_REPORT_URL` only changes the report link printed by `simmer`; a web
server must expose `<SIMMER_REPORT_DIR>/regression_report` at that URL. Run
`simmer --help` for the complete CLI. From this repository, the same help is
available without installing a wrapper:

```bash
bazel run //bin:simmer -- --help
```

Reports distinguish compile failures from simulation failures. An explicit
`--no-run --report` run shows `Compile only` after successful compilation, or
`Failed` after a compile failure; zero executed tests are never labeled `Passed`.
Report paths are checked before writing or pruning. Malformed history entries
are excluded from the index without deleting paths named by those entries.

The [simmer command cookbook](docs/simmer_vcs_xcelium.md#command-cookbook)
collects ready-to-adapt commands for normal runs, reuse, waves, coverage,
reporting, MSIE, Palladium, ICO, VSO.ai and CCEX.

`--no-compile` reuse is rejected when source/runfile content, an external
compile configuration, or the selected simulator tool environment changes.
Standard VCS batch and waveform `--no-compile` invocations share matching
compiled results concurrently. Recompilation waits for existing simulations,
then holds an exclusive build lease until the new artifacts are validated.
Completed and interrupted simulations remain visible through `simmer --history`;
failures that prevent every test from starting are not recorded. Local history
is stored in `.simmer/results.json`; older project-root `.simmer_results.json`
files migrate automatically.

### Python Dependencies
rules_verilog uses the Python libraries listed in `requirements.txt`, but it
does not create a pip repository or install them. The top-level project owns
Python dependency installation so that every external rules repository shares
the same environment. Install the requirements into the Python 3.12 environment
used by Bazel before running `simmer`:

```bash
python3.12 -m pip install -r path/to/rules_verilog/requirements.txt
```

rules_verilog BUILD packages intentionally avoid workspace-owned Python
requirement labels so `@rules_verilog//bin:simmer` can be loaded from an
external repository.

### Red Hat validation

The workstation must expose Python 3.12 as `python3.12` and Bazel 7.7.1 as
`bazel`. Run the no-license portability checks before licensed VCS/Xcelium
tests:

```bash
./tests/redhat_smoke.sh
```

The script prints the failing line and command before it exits. Licensed unit
tests still need to be run separately with both `--config=xrun` and
`--config=vcs` on the configured Red Hat EDA host.

## Rules

### RTL
Load rules into your `BUILD` files from [@rules_verilog//verilog:defs.bzl](verilog/defs.bzl)

- [verilog_rtl_library](docs/defs.md#verilog_rtl_library)
- [verilog_rtl_pkg](docs/defs.md#verilog_rtl_pkg)
- [verilog_rtl_shell](docs/defs.md#verilog_rtl_shell)
- [verilog_rtl_unit_test](docs/defs.md#verilog_rtl_unit_test)
- [verilog_rtl_lint_test](docs/defs.md#verilog_rtl_lint_test)
- [verilog_rtl_cdc_test](docs/defs.md#verilog_rtl_cdc_test)


### DV
Load rules into your `BUILD` files from [@rules_verilog//verilog:defs.bzl](verilog/defs.bzl)

- [verilog_dv_library](docs/defs.md#verilog_dv_library)
- [verilog_dv_unit_test](docs/defs.md#verilog_dv_unit_test)
- [verilog_dv_tb](docs/defs.md#verilog_dv_tb)
- [verilog_dv_test_cfg](docs/defs.md#verilog_dv_test_cfg)


### Generic Verilog
Load rules into your `BUILD` files from [@rules_verilog//verilog:defs.bzl](verilog/defs.bzl)


### Migration Notes
- [Simulator migration checklist](docs/simulator_migration_checklist.md)
- [Simmer VCS and Xcelium flow](docs/simmer_vcs_xcelium.md)
- [EDA workflow review and low-use features](docs/eda_workflow_review.md)

## Caveats
- The SVUnit package always adds svunit_pkg.sv to the compiler command line after the user flists.  Without compiler library discovery, user flists cannot include/import anything that depends on svunit_pkg.
    - To work around this ordering dependency, the project Bazel rules must create the verilog_rtl_lib using the module files as headers, and use a dummy .sv file as the top module.
    - By declaring the module files as headers, they will not get put on the compiler command line via flists - rather their parents directory appears as an incdir.
    - This allows SVUnit's generated flist to appear last on the compiler command line, without violating any compiler ordering dependencies.

### Vendor Support
These rules were written with the Cadence and Synopsys tools as the underlying compiler and simulator. Abstraction leaks are prevalent throughout the rules.

### UVM Testbenches
Use one-step `verilog_dv_unit_test`/`verilog_rtl_unit_test` for small Xcelium
or VCS tests. Large VCS simulations should use
[verilog_dv_tb](docs/defs.md#verilog_dv_tb),
[verilog_dv_test_cfg](docs/defs.md#verilog_dv_test_cfg), and `simmer` so the
compiled `simv` can be reused across tests.

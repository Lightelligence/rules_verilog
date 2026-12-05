# Simmer VCS and Xcelium Flow

This repo supports one simulator per `simmer` invocation. Pick the backend with
`--simulator`; do not mix XRUN and VCS tests in the same run.

## Normal commands

VCS is the default when neither test-config metadata nor `SIM_PLATFORM`
selects a backend. An explicit `--simulator` takes precedence and must match
the selected test configurations:

```bash
simmer -t <bench>:<test>
simmer -t <bench>:<test> --simulator VCS
```

Select Xcelium explicitly, or use test configurations that resolve to XRUN:

```bash
simmer -t <bench>:<test> --simulator XRUN
```

Normal Xcelium compilation is fingerprinted and protected by a compile-directory
lock. Matching elaboration databases are reused, and regressions sharing a
VCOMP database or Bazel runfiles tree hold a runtime lock through simulation
and cleanup. Standard XRUN tests (including coverage) run concurrently against
the shared elaboration database by default; pass `--no-xrun-parallel` to
serialize tests per database. MCE, MSIE, emulator, and GUI modes remain
automatically serial. Known top-level scratch created by the current compilation
is removed before releasing the lock; pre-existing files and symlinks are
preserved. Coverage retains its shared coverage-directory lock. These locks
coordinate `simmer` only; do not modify active databases with external commands.

VCS uses the two-step compile/sim flow:

```bash
simmer -t <bench>:<test> --simulator VCS
```

Standard VCS batch and `--waves` runs can reuse a matching compiled build across
independent simmer invocations. `--no-compile` holds a shared read lease from
artifact/fingerprint validation until every simulation consumer has exited.
Each test keeps its own run directory, log and waveform. Reuse does not rewrite
the shared build's scripts, environment records, logs or fingerprint.

Normal compilation and `--recompile` take an exclusive write lease before
refreshing the TB's Bazel outputs or changing VCOMP. They wait for existing
simulations to finish; a waiting writer prevents new readers from continually
delaying it. After a successful compile or automatic cache hit, the write lease
becomes a read lease before simulations start. Waiting writers recheck the
current build after admission. Locks live beside the canonical VCOMP directory
and survive `--recompile`; existing runtime lock files also guard compatibility
with older simmer processes. Do not remove lock files to bypass a live owner.

GUI, coverage, DTL, ICO, VSO and custom shared partition-directory flows retain
exclusive ownership for the regression. XRUN's existing locking is unchanged.
These locks coordinate simmer; directly deleting or editing active build
artifacts with other commands is outside this protection.

Load the project-selected modules before starting `simmer`, and keep each
simulator flow in its own job environment. VCS, `vlogan`, `simv`, URG and
Verdi run directly from the inherited `PATH` by default. Xcelium compile,
simulation, Verisium and IMC follow the same environment contract.

Export installation roots and the required license/library variables from the
selected module environment. Bazel consumers must pass the needed values through
action/test settings; DPI repository setup reads `VCS_HOME` and
`XCELIUMHOME` directly and validates the required headers.

The optional `RV_VCS_RUNNER` or `--vcs-runner` prefix remains available for
an explicit scheduler integration. `--vcs-runner none` selects direct execution
even when `RV_VCS_RUNNER` is set. Changing a launcher or tool environment can
invalidate a compile fingerprint; preserve the normal compatibility checks.

Socket helper startup waits for a registered process identity and an
acknowledgement before waiting for the endpoint. Both startup stages have bounded
active polling, so a helper that remains alive without registering or starting
fails the test instead of blocking indefinitely. Pausing a test does not consume
this polling budget. Cleanup checks the process birth time, session, and process
group before signalling a helper or its live descendants; stale registrations
and processes from other sessions are skipped. These checks also apply when a
simulation fails before its normal cleanup.

## Command cookbook

Quote test selectors so the shell does not expand `*`. Start with discovery when
checking a new target or checkout:

```bash
simmer -t 'sys_tb:smoke_test@1' --simulator VCS --discovery-only
simmer -t 'sys_tb:smoke_test@1' --simulator XRUN --discovery-only
simmer -t 'sys_tb:*@10' --tag nightly --ntag broken --jobs 8
```

Normal runs and deterministic reruns:

```bash
simmer -t 'sys_tb:smoke_test@1' --simulator VCS
simmer -t 'sys_tb:smoke_test@1' --simulator XRUN
simmer -t 'sys_tb:smoke_test@1' --simulator VCS --seed 12345
simmer -t 'sys_tb:*@10' --simulator VCS --python-seed 12345
```

Compile reuse and profiling:

```bash
simmer -t 'sys_tb:smoke_test@1' --simulator VCS --no-compile
simmer -t 'sys_tb:smoke_test@1' --simulator VCS --no-compile --no-bazel
simmer -t 'sys_tb:smoke_test@1' --simulator VCS --recompile
simmer -t 'sys_tb:*@10' --simulator VCS --simmer-profile --vcs-profile
# Runtime time/memory profiling (run separately; writes profrpt_time / profrpt_mem)
simmer -t 'sys_tb:smoke_test@1' --simulator VCS --vcs-simprofile time
simmer -t 'sys_tb:smoke_test@1' --simulator VCS --vcs-simprofile mem
# Time-ordered force/release/$deposit report (writes <job_dir>/force_list.log)
simmer -t 'sys_tb:smoke_test@1' --simulator VCS --force-list
simmer -t 'sys_tb:smoke_test@1' --simulator VCS --force-list external
```

VCS Fine-Grained Parallelism (FGP):

```bash
# Auto-size FGP from LSF/Slurm allocation and test count (safe for both 1 test and sys_tb:*)
bsub -Is -n 8 -R "span[hosts=1]" -q syn \
  simmer -t 'sys_tb:long_test@1' --simulator VCS --fgp auto
# Batch FGP (-fgp=num_threads:4)
simmer -t 'sys_tb:long_test@1' --simulator VCS --fgp 4
# FGP + FSDB waves (defaults num_fsdb_threads to N: -fgp=num_threads:4,num_fsdb_threads:4)
simmer -t 'sys_tb:long_test@1' --simulator VCS --fgp 4 --waves hdl_top.dut
# Override FSDB threads and enable PLI scheduling / shared-host fallback
simmer -t 'sys_tb:long_test@1' --simulator VCS --fgp 4 --waves hdl_top.dut \
  --fgp-fsdb-threads 2 --fgp-schedpli --fgp-allow-less-cores
```

Wave and debug runs:

```bash
simmer -t 'sys_tb:smoke_test@1' --simulator VCS --waves hdl_top.dut --wave-depth 8
simmer -t 'sys_tb:smoke_test@1' --simulator VCS --wave-tcl ./debug/waves.tcl --waves
simmer -t 'sys_tb:smoke_test@1' --simulator VCS --gui
simmer -t 'sys_tb:smoke_test@1' --simulator XRUN --waves hdl_top.dut --wave-type vwdb
```

Coverage and reports:

```bash
simmer -t 'sys_tb:*@10' --simulator VCS --vcs-cm line+cond+fsm \
  --vcs-cm-cond obs+event --vcs-urg-parallel --report
simmer -t 'sys_tb:*@10' --simulator VCS --vcs-cm tgl \
  --vcs-cm-tgl portsonly --vcs-urg-show-tests --report
simmer -t 'sys_tb:*@10' --simulator XRUN --coverage A --report
```

VCS optimization flows are separate and cannot be combined:

```bash
# ICO shared CDB; no VCS compile-time ICO option is added.
simmer -t 'sys_tb:*@20' --simulator VCS --ico \
  --ico-shared-record /nfs/project/ico/shared_record

# VSO.ai simplified CSO init/ask-all/execute/finalize+merge flow.
simmer -t 'sys_tb:*@100' --simulator VCS --vso --vcs-cm A \
  --vso-dbdir /nfs/project/vso/model

# Add Change-Based Verification tagging for a stress-focused run.
simmer -t 'sys_tb:*@100' --simulator VCS --vso --vso-cbv --vcs-cm line \
  --vso-dbdir /nfs/project/vso/model --vso-phase stress:3

# VSO.ai LCA Coverage Directed Solver, independent of CSO and ICO. It is on by
# default whenever --vcs-cm is used; pass --vso-ccex to force it without coverage.
simmer -t 'sys_tb:*@20' --simulator VCS --vcs-cm line
simmer -t 'sys_tb:*@20' --simulator VCS --vso-ccex \
  --vso-ccex-auto-merge-dir /nfs/project/ccex/shared --vso-ccex-rca
```

Xcelium scale, MSIE and project-provided Palladium flows:

```bash
simmer -t 'sys_tb:*@20' --simulator XRUN --mce --mce-sim-count 4
simmer -t 'gate_tb:smoke_test@1' --simulator XRUN --msie-href dut
simmer -t 'gate_tb:smoke_test@1' --simulator XRUN --msie-prim dut \
  --msie-primary-name dut_wc --msie-primary-key XCELIUM-25.03:netlist-r42:sdf_wc
simmer -t 'gate_tb:smoke_test@1' --simulator XRUN --msie-incr dut_wc \
  --msie-primary-key XCELIUM-25.03:netlist-r42:sdf_wc
simmer -t 'emu_tb:smoke_test@1' --simulator XRUN --emulator pldm_sa
simmer -t 'emu_tb:smoke_test@1' --simulator XRUN --emulator pldm_sim
```

Result inspection and retention:

```bash
simmer --history
simmer --history 20
simmer -t 'sys_tb:*@10' --simulator VCS --report-dir "$PWD/report-output"
simmer -t 'sys_tb:*@10' --simulator VCS --nt
```

Run `simmer -h` for all options. MSIE stages must use the same target,
`SIMRESULTS`, suffix and primary key. Palladium modes require the project-owned
`EMU_JINJA2_PATH` template and site runtime libraries.

When `--jobs` is omitted, simmer uses the current execution host's logical CPU
count as the invocation-wide concurrency budget instead of the LSF/Slurm slot
count. A `bsub` invocation dispatched to one host stays on that host: simmer
does not aggregate slots from, or launch tests on, other hosts. It divides the
single-host budget by the configured VCS FGP or Xcelium MCE threads per test,
then caps the result at the number of selected tests. Use `--jobs N` to set an
explicit lower or higher concurrency limit.

## VCS compile reuse

The default VCS flow automatically reuses unchanged builds:

1. First run builds `<tb>__VCS_VCOMP/simv`.
2. Later runs compare source content, runfiles, compile arguments, the resolved
   VCS/VSO tool identity and locations, and required artifacts against the saved
   fingerprint. Interactive shell `PATH`, `LOADEDMODULES` and `MODULEPATH` noise
   does not invalidate VCS reuse.
3. A match bypasses VCS. A miss compiles with Partition Compile by default.

`--waves` and `--gui` compile into the sibling `<tb>__VCS_VCOMP_WAVES` and
`<tb>__VCS_VCOMP_GUI` directories. Each mode owns its `simv`, `csrc`,
fingerprint, and log, so a debug rerun neither rebuilds the batch build nor is
reused in place of it. The first run of a mode after a batch build compiles once
in its own directory, and later batch runs still hit the batch cache.
`--no-compile --waves` therefore requires a previous `--waves` compile. Each
mode you use costs one extra compile directory per testbench.

The normal command performs this automatic hit-or-compile decision:

```bash
simmer -t <bench>:<test> --simulator VCS
```

Use `--no-vcs-auto-compile-cache` to always invoke VCS and let Partition Compile
or `-Mupdate` decide what to rebuild. Use `--no-compile` only when an invalid
reuse must fail instead of compiling automatically:

```bash
simmer -t <bench>:<test> --simulator VCS --no-vcs-auto-compile-cache
simmer -t <bench>:<test> --simulator VCS --no-compile
simmer -t <bench>:<test> --simulator VCS --no-compile --no-bazel
```

`--no-compile` validates the current content of the compile-input runfiles,
the rendered compile script, compile arguments, external
compile configuration files and the resolved VCS/VSO tool identity and
locations. It fails before simulation when the existing compile output does not
match the current inputs.

`--no-compile` reuses the matching bench-scoped discovery cache without Bazel
by default. If that cache is missing or stale, simmer refreshes discovery once
before validating the existing compile output. Add explicit `--no-bazel` when
the invocation must not run Bazel at all; a missing or stale scoped cache is
then an error.

With VCS, selected test-config outputs may be materialized during discovery,
but the TB itself is built only after its write lease is held. Skipping
compilation does not skip fingerprint or artifact checks. `--no-compile` and
`--recompile` cannot be combined. An older simmer process holding the original
exclusive runtime lock must finish before new shared readers can enter.

Discovery freshness and simulator compile reuse are separate decisions. When
dynamic repository or `glob` inputs cannot be safely tracked, simmer reports
`Test discovery cache disabled` at INFO level and performs fresh Bazel discovery
on normal runs. This notice does not fail an otherwise successful simulation or
mark its history as failed. Explicit `--no-bazel` still rejects an unusable cache.

Discovery reads each configured test's resolved `DVTestInfo` provider, so
inherited and overridden testbench assignments are respected before building
the selected cfg outputs. Query output supplies testbench, tags and simulator
metadata even when a no-op build does not repeat aspect diagnostic messages.
It does not use `allpaths` reverse-dependency traversal,
which can crash Bazel 7.7.1 after test membership changes. Query or build failures
still stop discovery; they never authorize stale-cache reuse.

Fresh discovery does not itself force recompilation. With automatic compile
reuse enabled, unchanged compile inputs, options, tool identity and valid build
artifacts reuse the existing build, including after a timestamp-only touch.
Changed compile-input content or membership invalidates the dependent testbench
fingerprint; unrelated logs and runtime-only inputs do not. Bazel refreshes the
generated metadata first, and the simulator's existing incremental compilation
flow handles changed compilation units. `--no-compile` remains strict: it rejects
a changed build rather than silently compiling or running stale artifacts.

When Bazel is skipped, simmer hashes the current compile-input runfiles instead
of trusting a previously generated digest. This does not regenerate Bazel
outputs: rebuild those outputs first if their generator inputs have changed.

VCS compile logs can contain a GNU make future-mtime warning when an NFS
timestamp is less than 100 ms ahead of the execution host. Simmer treats that
specific small skew and its paired clock-skew summary as benign, including when
GNU make wraps `in the future` across a backslash-continued line. A larger skew
or a clock-skew summary without a complete small future-mtime detail still
fails the compile and prevents fingerprint reuse.

Use `--recompile` to force a clean VCS compile. It takes precedence over the
default automatic cache for that invocation.

### Changes that require a VCS build update

Analysis (`vlogan`) parses HDL and included headers; elaboration (`vcs`) binds
hierarchy, resolves parameters, generates native code and links `simv`.
A changed build fingerprint invokes these stages with their existing incremental
state. It does not mean a clean rebuild; `--recompile` explicitly requests that.

| Change | Required action |
| --- | --- |
| RTL, interface, package, UVM class/sequence/test source, or included header | Reanalyze affected sources and update elaboration/native code |
| Compile defines, source membership/order, include/library search paths, language mode | Reanalyze affected sources and update elaboration |
| Elaboration top/configuration, parameter overrides, linked static DPI/PLI objects | Update elaboration/linking; unchanged analysis may be reused |
| Compile-time coverage/debug/XPROP/partition settings or their config files, tool version | Update the affected build stages |
| Seed, selection of an already compiled UVM test, runtime plusargs, timeout, stimulus files read during simulation | Reuse `simv` when compile inputs and instrumentation remain unchanged |
| Wave Tcl/scope/depth changes with existing debug support | Reuse `simv`; enabling new compile-time debug support requires a build update |
| Runtime-loaded DPI shared-library implementation with unchanged SV declarations/ABI | Reload at runtime; no SV recompilation required |
| Timestamp-only source touch, unrelated logs/reports | Reuse the content-identical build |

Changing a constraint or test body in SV is a source change even if it only
changes stimulus. Creating a new test class also changes the build in the normal
flow; selecting an existing compiled test does not. Dynamic Test Loading is a
separate explicitly enabled flow.

Declare all sources and headers through Bazel inputs. `in_flist`-only sources
are tracked alongside `srcs`. For custom `--file` lists, simmer also follows
nested filelists, literal HDL/local C header includes, attached XPROP/parameter/
coverage/library-map config paths, and `+optconfigfile+` inputs. Include/library
directories remain conservatively inventoried: unrelated data inside those
directories can cause a cache miss, while VCS may still reuse its incremental
objects. Keep runtime-only data in `extra_runtime_runfiles` and outside compile
search directories. Macro-generated include names require declared inputs or
explicit include-directory inventories; this scanner is not an SV preprocessor.

### `makelib` and VCS reuse

`verilog_rtl_library.makelib` and `verilog_dv_library.makelib` create a named
Xcelium library with `-makelib`/`-endlib`. VCS must not receive those Xcelium
tokens. It receives a companion filelist with the same ordered sources, and
each Bazel library remains a separate `-file` input rather than being flattened
into the testbench filelist.

VCS recompilation isolation comes from `-Mupdate` and Partition Compile, not
from the Xcelium library name. Keep stable RTL/IP in separate Bazel libraries
so their filelist boundaries remain visible to the VCS compile. When automatic
partitioning does not isolate a component well enough, declare its actual cells
or packages in a VCS optconfig file as described below. A `makelib` string is
not sufficient to generate that config because one library may contain several
cells and packages.

### Two-step cache preparation and input processing

The normal VCS flow continues to use one `vcs` build command with `-Mupdate`
and the selected Partition Compile settings. These optimizations do not enable
three-step analysis or split legacy macro compilation units.

- VCS cache preparation uses a single background control slot while simulations
  or another build are running. A cache hit bypasses the compiler without
  waiting for the simulation CPU allocation; a miss still waits for exclusive
  compile admission. Input fingerprints are refreshed after an admission wait.
  Compile-directory locks remain held through validation and execution, and
  cancellation releases prepared resources.
- Repeated custom-filelist include/library directories are listed once within
  one discovery call. Directory contents remain conservatively tracked; no
  extension filter or persistent timestamp-only shortcut is used.
- Shared VCS content indices reuse child hashes along `deps`/`shells`, including
  diamond dependency graphs. Source edits still invalidate the relevant Bazel
  actions; parent inventories remain complete and canonical.
- External compile-input hashes use bounded chunked reads. The fingerprint
  format and content identities remain unchanged.
- Discovery retains complete metadata for the requested bench scope, but builds
  only the test configs and testbenches selected by test globs and tags. Cached
  discovery also refreshes those selected outputs unless `--no-bazel` applies.

Two-step source analysis remains a single compiler invocation. Fine-grained
analysis groups and independent frozen analysis options require a different
staging model and are not provided by these optimizations. Use stable
`--dir-suffix` values when preserving separate coverage/debug build profiles.

### VCS three-step incremental analysis

Partition Compile reuses elaborated partitions, but the default VCS two-step
flow still sends the complete source filelist through one compiler frontend
when any real compile input changes. For a testbench dominated by frozen
third-party VIP, enable the three-step flow on its `verilog_dv_tb` target:

```python
verilog_dv_tb(
    name = "sys_tb",
    simulator = "VCS",
    deps = top_deps,
    vcs_three_step = True,
    vcs_vlogan_args = [
        "+define+SVT_PCIE_ENABLE_GEN5",
        "+define+SVT_ETHERNET",
    ],
    vcs_vlogan_precompile_deps = [
        "@vip_vcs_svt_pkg//:pkg",
    ],
    vcs_elab_args = [
        "-top",
        "hdl_top",
        "-top",
        "hvl_top",
        "+optconfigfile+$(location :vcs_partitions)",
    ],
    extra_runfiles = [":vcs_partitions"],
)
```

This mode preserves every required VIP. It changes the compile staging:

1. The transitive filelists selected by `vcs_vlogan_precompile_deps` are
   analyzed together by one `vlogan -incr_vlogan` command.
2. All remaining filelists are analyzed together by a second command. Keeping
   each group intact preserves legacy preprocessor macros shared across
   consecutive filelists. Top-level `.vh` and `.svh` entries from frozen
   filelists are replayed immediately before this project group so generated
   RTL wrapper macros remain available without modifying RTL sources.
3. After a project-only source edit, the unchanged frozen group exits without
   parsing its sources while the project group is reanalyzed.
4. `vcs` elaborates the analyzed design using the existing Partition Compile
   configuration and generates `simv`.

Select only dependencies that are already reachable through the testbench
`deps` or `shells`. Prefer a frozen vendor package target rather than a broad
environment target that also owns frequently edited project sources.
Other preprocessor macro state does not cross the two `vlogan` commands. The
selected boundary must therefore be self-contained: downstream sources should
`import` compiled packages and must not rely on nested include guards or other
macros defined as side effects of compiling a frozen `.v` or `.sv` source. If
the existing filelists depend on such global macro state, refactor that
boundary before enabling this mode; grouping those filelists changes compile
semantics.

The persistent analysis library is `<tb>__VCS_VCOMP/vlogan_work`.
GUI-specific UVM recorder defines use the sibling `vlogan_work_gui` so switching
GUI mode does not invalidate the batch analysis database. `--waves` and `--gui`
already compile under their own `<tb>__VCS_VCOMP_WAVES` and `<tb>__VCS_VCOMP_GUI`
directories, so this split only matters when a GUI run is pointed back at the
batch directory with a custom `--vcs-partcomp-dir`. Simmer ignores only
volatile LSF host/job variables during VCS incremental-environment checks;
tool, source, define and stable environment changes remain compile inputs.
`--recompile` removes the analysis library along with the rest of the VCOMP
directory.

Analysis and elaboration options must be unambiguous in this flow:

- put `+define`, `+incdir`, source-language and warning options in
  `vcs_vlogan_args`, using one command-line argument per list item;
- put `-top`, `+optconfigfile`, partition-related design selection and other
  elaboration options in `vcs_elab_args`;
- keep runtime plusargs in `extra_runtime_args`.

`extra_compile_args`, simmer `--file`, and `verilog_config` are intentionally
rejected for a three-step target until their mixed analysis/elaboration meaning
is split explicitly. The default two-step flow remains unchanged for all
existing targets.

An exact automatic fingerprint hit still bypasses VCS entirely. The
three-step benefit appears after a real project source change: simmer invokes
the compile flow, unchanged VIP analysis commands exit quickly, and only the
changed project libraries and dependent libraries are parsed before incremental
elaboration.

### VCS Partition Compile

VCS X-2025.06-SP2-4 uses Partition Compile by default. Simmer applies standard
autopartitioning, allocation-aware compile parallelism and redundant-partition
cleanup, passing the detected job allocation as `N`:

```text
-partcomp
-partcomp_dir=<tb>__VCS_VCOMP/partitionlib
-partcomp=incr_clean
-fastpartcomp=jN
```

`N` comes from the CPUs assigned to the running job, not from an idle-host or
cluster-wide CPU scan. Simmer checks the current host allocation in
`LSB_MCPU_HOSTS`/`LSB_HOSTS`, then Slurm per-task allocation and process CPU
affinity. A multi-host LSF total without per-host evidence falls back to one
worker. Affinity-only and host-count fallbacks are capped at the conservative
default of eight. `--vcs-partcomp-jobs N` always overrides automatic detection.

An automatically selected single worker disables Partition Compile and uses
regular `-Mupdate`, protecting the default single-slot flow from the observed
Y-2026.03-1 frontend crash. Explicit `--vcs-partcomp` or `--vcs-partcomp-*`
options opt back in, including `j1`; DTL retains its required partition flow.
This is a conservative allocation guard, not a claim that other releases fail.

A disabled Partition Compile build still parallelizes its generated C compile
and link. `--vcs-make-jobs N` passes `-jN` for that phase, and `auto` (the
default) sizes it from the same allocation detection used for
`-fastpartcomp=jN`:

```text
-jN
```

With an enabled Partition Compile flow, `-fastpartcomp=jN` already parallelizes
the partition build, so `-jN` is omitted and combining the two explicit requests
is rejected. `auto` likewise passes nothing when only one CPU is allocated, so
the default single-slot job stays serial. Use `--no-vcs-make-jobs` to force the
serial csrc compile and link, for example to reproduce a link failure or to
bound memory when the allocated host is shared.

For an LSF wrapper such as `bs='bsub -I -q syn'`, omitting `-n` normally means
the queue's default allocation, often one slot. Request parallel capacity from
LSF when it is needed:

```bash
bs simmer -t 'sys_tb:smoke_test@1' --simulator VCS
bs -n 8 simmer -t 'sys_tb:smoke_test@1' --simulator VCS
```

The second command selects at most `j8` after LSF grants those slots. It does
not infer permission from the host's current idle CPU count. A diagnostic `j1`
run can set the worker count explicitly:

```bash
bs simmer -t 'sys_tb:smoke_test@1' --simulator VCS \
  --vcs-partcomp-mode auto --vcs-partcomp-jobs 1
```

The partition database belongs to one VCOMP directory rather than the shared
Bazel runfiles tree. A normal internal RTL or testbench edit therefore rebuilds
only affected partitions while unchanged third-party PCIe, UCIe, Ethernet,
RISC-V and NoC IP/VIP partitions remain reusable.

The default non-debug database remains `partitionlib`. `--waves` and `--gui`
use sibling `partitionlib_waves` and `partitionlib_gui` databases because their
KDB/debug-access options are not compatible with a non-debug partition build.
Explicit `--vcs-partcomp-dir` and `--vcs-partcomp-sharedlib` paths are used
exactly as supplied, so custom databases must be versioned separately for each
debug, coverage, define and compile-argument configuration.

Use the default local database for one workspace. Profile and tune parallelism
with:

```bash
simmer -t 'sys_tb:smoke_test@1' --simulator VCS \
  --vcs-partcomp-jobs 16 --vcs-profile
```

Automatic fingerprint reuse is enabled by default. To measure VCS incremental
behavior even when the fingerprint matches, disable the bypass explicitly:

```bash
simmer -t 'sys_tb:smoke_test@1' --simulator VCS --no-vcs-auto-compile-cache
```

A matching fingerprint and existing `simv` bypass VCS compilation. A miss
compiles normally, unlike strict `--no-compile`.

Available modes are `auto`, `adaptive`, `low`, `high` and `relax`. Keep `auto`
until profiling shows a reason to tune the partition thresholds or adaptive
scheduler. Use `--no-vcs-partcomp` for the regular `-Mupdate` flow. This opt-out
is also available for the known Y-2026.03 partition frontend regression when
explicit tuning or a multi-worker allocation enables partitions:

```bash
simmer -t 'sys_tb:smoke_test@1' --simulator VCS --no-vcs-partcomp --vcs-profile
```

To create a versioned baseline database for multiple workspaces, use a path
owned by that exact VCS release, Red Hat platform and compile configuration:

```bash
simmer -t 'sys_tb:smoke_test@1' --simulator VCS \
  --vcs-partcomp \
  --vcs-partcomp-dir "$PWD/.vcs-partitions/X-2025.06-SP2-4/sys_tb-default"
```

Other workspaces can consume it while writing changed partitions to their local
VCOMP database:

```bash
simmer -t 'sys_tb:smoke_test@1' --simulator VCS \
  --vcs-partcomp \
  --vcs-partcomp-sharedlib /shared/vcs-partitions/X-2025.06-SP2-4/sys_tb-default
```

The writable `--vcs-partcomp-dir` and read-only
`--vcs-partcomp-sharedlib` must differ. Do not reuse a baseline across VCS
versions, source inventories, defines, coverage/debug modes or compile arguments.
Explicit baseline builds and shared-library consumers write
`.rules_verilog_partcomp.json` into the writable partition directory. A shared
library with that manifest is rejected before VCS starts when its tool
platform, source inventory or compile configuration is incompatible.
Source-content edits with the same inventory remain valid inputs and VCS
recompiles the affected partitions. Existing databases without a manifest
remain usable with a warning so they can be republished incrementally.

For automatic compile reuse or shared baselines, simmer resolves the actual
VCS build with `vcs -full64 -ID`. Sites may set `RV_VCS_TOOL_ID` to a stable
release ID to avoid that probe while retaining version-safe reuse.
Simmer intentionally does not use `-simcopy_opts=mv`, which would make the
source shared database unusable. `--recompile` removes the default local
database because it is under VCOMP, but it does not delete a custom external
directory.

For effective partitioning, keep third-party components in separate Bazel
libraries, wrap testbench code in SystemVerilog packages, avoid `$unit` code and
minimize cross-partition XMRs. Inspect `cmp.log` for `PC_SHARED`, `PC_RECOMPILE`
and the `-pcmakeprof` timing table. Coverage and Verdi require the referenced
partition database to remain available. With `--vcs-profile`, simmer also
stores marker counts, selected partition mode/jobs, csrc `-j` count, compile wall
time and cache reuse state in the compile entry of `.simmer/results.json`.

Start with automatic partitioning. If profiling shows that stable third-party
code shares a partition with frequently changing project code, add a VCS
optconfig file such as:

```text
partition cell PCIE_CONTROLLER;
partition cell UCIE_CONTROLLER;
partition package PCIE_VIP.pcie_vip_pkg;
partition package ETHERNET_VIP.ethernet_vip_pkg;
```

Use the existing testbench compile-argument interface to keep this VCS-specific
configuration with the VCS testbench definition:

```python
filegroup(
    name = "vcs_partitions",
    srcs = ["vcs_partitions.cfg"],
)

verilog_dv_tb(
    name = "sys_tb",
    simulator = "VCS",
    deps = top_deps,
    extra_compile_args = [
        "+optconfigfile+$(location :vcs_partitions)",
    ],
    extra_runfiles = [":vcs_partitions"],
)
```

Manual partitions are a tuning step, not a default requirement. Keep each large
third-party component separate rather than combining all vendor IP/VIP into one
partition, so one vendor update does not rebuild the rest.

## `verilog_dv_tb` attributes

Each `verilog_dv_tb` target should support exactly one simulator. Use
`simulator` to select the backend, and keep the public attribute names unified:

```python
verilog_dv_tb(
    name = "sys_tb",
    simulator = "VCS",
    deps = top_deps,
    defines = tb_defines,
    extra_compile_args = tb_compile_args,
    extra_runtime_args = tb_runtime_args,
    extra_runfiles = tb_runfiles,
)
```

When a file is referenced only by `extra_runtime_args`, list it in
`extra_runtime_runfiles` instead of `extra_runfiles`. It stays in the test
runfiles while remaining outside the compile-input fingerprint, so changing a
memory image or runtime configuration does not force VCS to recompile.

For an Xcelium version of the same TB, create a separate target:

```python
verilog_dv_tb(
    name = "sys_tb_xrun",
    simulator = "XRUN",
    deps = top_deps,
    extra_compile_args = xrun_compile_args,
    extra_runtime_args = xrun_runtime_args,
)
```

## Argument ownership

Simulator arguments are defined and validated in their own modules:

- `bin/args_parse/vcs.py`: VCS coverage, FGP, DTL, ICO, VSO.ai, CCEX, Verdi GUI, SmartLog.
- `bin/args_parse/xcelium.py`: Xcelium coverage, MCE, MSIE, EMU and Xcelium-only probe controls.
- `bin/args_parse/common.py`: simmer scheduling, test selection, shared UVM, shared wave scope/time and result behavior.

Passing a vendor-specific option to the other backend fails after test-config
discovery resolves the backend and before simulator compile/run starts.
Use `extra_compile_args` only for compile/elaboration flags and
`extra_runtime_args` only for runtime flags. CLI `--sim-opts` overrides matching
test-config simulation options.

## Compatibility removals

The following unused or ambiguous interfaces were removed before this workflow
was merged:

- `extra_compile_args_vcs`; use `extra_compile_args` on a VCS testbench.
- `extra_runtime_args_vcs`; use `extra_runtime_args` on a VCS testbench.
- the unused CDC `run_template`; use `bash_template`.

Gate-simulation modes now default to the list owned by rules_verilog. Projects
that need different corners pass `gatesim_modes` explicitly to
`verilog_dv_test_cfg`; they no longer provide `@//deps:gatesim_modes_list.bzl`.

## VCS defaults

VCS compile filelists use `-file`. Runtime `simv` invocations use `-f`.

Batch VCS defaults keep waveform and transaction-debug features off while
retaining the access needed by every testbench:

- default `-debug_access+r+w+f` (`--vcs-debug-access full`) for UVM HDL deposit/force and DUT memory backdoor access
- no default `+vpi`
- no default xprop
- no default smartlog
- allocation-aware `-fastpartcomp=jN` (the detected LSF/Slurm or affinity allocation)
- allocation-aware `-jN` for the csrc compile and link, passed only when Partition Compile is disabled

Enable debug features explicitly:

```bash
simmer -t <bench>:<test> --simulator VCS --waves
simmer -t <bench>:<test> --simulator VCS --gui
simmer -t <bench>:<test> --simulator VCS --smartlog
simmer -t <bench>:<test> --simulator VCS --vcs-xprop F
```

Standard VCS compile modes use `-debug_access+r+w+f` by default, which gives RTL and selected
SystemVerilog interface signals the read/write/force access required for UVM HDL
deposit/force operations and DUT memory backdoor loads. VCS `--waves` is the
lightweight signal-dump mode and additionally compiles with `-kdb`; it does not
enable VPI, SmartLog, or UVM transaction-recording defines. VCS cannot combine SmartLog's `-sml` with
`-fastpartcomp=jN`; use `--smartlog --no-vcs-partcomp` when Verdi log/source
correlation is needed. `--gui` remains the full interactive-debug mode: it
enables full reverse-debug access and explicitly adds
`UVM_VERDI_COMPWAVE` and `UVM_VCS_RECORD`, but does not implicitly enable
SmartLog.

The signal-only mode avoids the callback, driver, class, and VPI capabilities
used for transaction-aware debug. GUI mode keeps VPI and UVM recording. Add
interface instances such as `hdl_top.spi_apb_if` and `hdl_top.mcp_axi_if` to
`--waves` when they are outside a narrower RTL probe scope.

### Compile debug access level

`--vcs-debug-access {full,r,none}` selects the compile-time `-debug_access`
flag for batch and `--waves` builds:

| Level | Compile flag | Use when |
|-------|--------------|----------|
| `full` (default) | `-debug_access+r+w+f` | UVM HDL deposit/force or DUT memory backdoor access is used. |
| `r` | `-debug_access+r` | Signals are read (for example by waves) but never written or forced. |
| `none` | no `-debug_access` | The bench needs no HDL access at all; lowest compile, elaboration, and simulation cost. |

A testbench can set its own level with `verilog_dv_tb(vcs_debug_access = ...)`;
the CLI switch overrides that attribute, and an empty attribute keeps `full`.
`none` cannot be combined with `--waves` or `--gui`, and `--gui` always uses its
own `-debug_access+all+reverse`. The level is part of the compile identity, so
changing it forces a recompile and never reuses a cached `simv` built at another
level. The switch is VCS-only; XRUN rejects it, and `verilog_dv_tb` rejects the
attribute for Xcelium testbenches. Switching a bench to `r` or `none` can break
tests that deposit or force HDL paths, so validate on a licensed host first.

`--xprop` remains a compatibility spelling for VCS. Use `--vcs-xprop` in new
VCS commands so simulator-specific controls stay grouped in `simmer -h`.

VCS wave dumping supports FSDB only.

### FSDB probe and viewer flow

The default FSDB command probes `hdl_top` to depth 10. The wave build adds
`-kdb`; the global VCS `-debug_access+r+w+f` setting supplies source-code
visibility and DUT read/write/force access to RTL and SystemVerilog interface
signals, while FSDB contains signals rather than the UVM VIP class hierarchy.
Limit scope and time further when possible:

```bash
simmer -t <bench>:<test> --simulator VCS \
  --waves hdl_top.dut hdl_top.spi_apb_if hdl_top.mcp_axi_if \
  --wave-depth 8 --wave-start 1000 --wave-end 50000
```

With `--waves`, simmer creates an executable `run_waves.sh` in each test's run
directory before starting simulation, for both VCS and Xcelium. The script is
retained if simulation is interrupted; Ctrl-C history also records its path.
Run it to open whatever wave data has been written; it does not require successful completion
or guarantee that an interrupted database is readable or complete. If dumping
has not created the wave artifact yet, it reports the missing path.

For VCS it launches Verdi with `verdi -apex -ssf`; it does not add `-lca`.
When `--smartlog` is enabled, `stdout.log` is attached only if it exists when
the viewer script is executed. Sites using LSF can provide a launcher without
editing the generated script:

```bash
SIMMER_WAVE_LAUNCHER="bsub -I -q syn" ./run_waves.sh
```

The generated UCLI script uses the file ID returned by `dump -file`, so it does
not assume `FSDB0` when another dump file is already open. The default
`--wave-depth` is 10. An explicit `--wave-depth 999` maps to UCLI `-depth 0`,
which is the documented unlimited hierarchy depth; other explicit depths are
preserved.

VCS FSDB waves retain force/release/deposit information through the
`+fsdb+force` option passed to `simv` when waves are enabled. Glitch capture
is not enabled by default. The generated `dump -add` keeps
`-fsdb_opt +packedmda+struct+parameter` because those object-selection options
are separate from glitch and force capture. Do not add `dump -forceEvent`: it
is a VPD command, while FSDB force/release/deposit data comes from
`+fsdb+force`.

VCS wall-clock timeout first publishes a timeout request and sends SIGINT,
allowing the UCLI driver to flush and close the wave database before exiting.
This driver also wraps custom wave Tcl without modifying the source file.
It disables UCLI command/result echo (`config cmdecho off`) so unexecuted Tcl
source is not mistaken for a log diagnostic; simulator and `puts` output remain
visible to the log checker.
The test remains failed on timeout even when VCS exits cleanly. Simmer keeps
process ownership and runtime locks during a 60-second save grace period;
an unresponsive process is then killed. Forced termination, simulator crashes,
or filesystem errors cannot guarantee a complete wave file; retain the timeout
log and check for `SIMMER_VCS_TIMEOUT_WAVE_CLOSE_COMPLETE` before trusting it.

Use `--wave-tcl <file>` for project-specific FSDB dump/probe commands. The
[editable VCS FSDB example](examples/vcs_fsdb_dump.tcl) shows per-scope depth,
timed enable/disable, flush and close ordering. A custom Tcl file owns scopes,
depths, and timing; keep its output at
`$::env(SIMRESULTS)/waves.fsdb`, the path opened by the generated `run_waves.sh`.

### VCS force/release event report

`--force-list` records every force, release and `$deposit` of a simulation in
`<job_dir>/force_list.log`, ordered by simulation time. The report starts with a
header section (ID, target, module, file, line) followed by an event list keyed
by simulation time.

- `all` (default when the mode is omitted) compiles with `-force_list` and also
  passes `-force_list <file>` to `simv`. VCS then reports language-level
  `force`/`release`/`$deposit` events and external UCLI/PLI/VHPI forces.
- `external` passes the runtime option only, so only external forces are
  recorded and no language force appears. A cached `simv` built without
  `-force_list` is reused.

VCS reports forces only for a design compiled with `-debug_access`, so
`--force-list` is rejected with `--vcs-debug-access none`. The report is
written per simulation run; parallel tests never share one file.

`--force-list-hier <file>` limits the report to selected hierarchies through
runtime `-force_list_hier`. Each file line is `+/-<instance> <depth>`: `+`
includes the instance tree, `-` filters it out, depth `1` covers only the named
instance, and depth `0` covers all sub-instances. The path is resolved from the
invocation directory and must exist. The hierarchy file is a runtime input, so
changing it does not invalidate a compiled `simv`.

`--force-list-compress` passes `-force_list_compress`, which gzips the
report in place; the artifact becomes `<job_dir>/force_list.log.gz`.

```bash
# Language + external events
simmer -t 'sys_tb:smoke_test@1' --simulator VCS --force-list

# Two selected hierarchies only, compressed report
simmer -t 'sys_tb:smoke_test@1' --simulator VCS --force-list \
  --force-list-hier force_hier.cfg --force-list-compress
```

```text
# force_hier.cfg
+tb.dut.u_pcie 1
-tb.dut.u_pcie.u_dbg 0
```

## Xcelium defaults

Xcelium batch defaults are:

- select XRUN through test-config metadata, `SIM_PLATFORM`, or `--simulator XRUN`
- batch mode only
- waves default to VWDB when `--waves` is used without `--wave-type`
- FOX configuration is selected by default. `--xprop F` uses a bench
  `fox_xprop.txt`, and `--xprop C` uses `cat_xprop.txt`. If the selected file is
  absent, simmer warns and emits no XPROP option. Use `--xprop D` to disable it.

### Xcelium MSIE gatesim

Use multi-step MSIE when a stable gate netlist dominates elaboration time and
the testbench/tests change frequently. The complete model remains in `deps` for
the href stage; the two partitions are declared independently:

```python
verilog_dv_tb(
    name = "gate_tb_sdf_wc",
    simulator = "XRUN",
    deps = gate_netlist_deps + testbench_deps,
    dut_top = "dut",
    msie_primary_deps = gate_netlist_deps,
    msie_incremental_deps = testbench_deps,
    msie_primary_extra_compile_args = [
        "-sdf_cmd_file $(location :sdf_wc_cmd)",
    ],
    msie_primary_extra_runfiles = [":sdf_wc_cmd"],
)
```

Keep SDF/corner arguments in the partition where annotation occurs. Put only
truly common Xcelium compile arguments in `extra_compile_args`; use
`msie_primary_extra_compile_args` and `msie_incremental_extra_compile_args` for
partition-specific flags. The matching `*_extra_runfiles` attributes make
`$(location ...)` inputs available without coupling the two partitions.

Use one immutable key per Xcelium release, netlist release and gatesim corner.
All three commands must select the same Bazel target, `SIMRESULTS` root and
`--dir-suffix`. The suffix accepts portable letters, digits, periods,
underscores and hyphens, starts with a letter or digit after optional leading
underscores, and cannot contain path separators or traversal:

```bash
export SIMRESULTS=/nfs/regression
MSIE_KEY='XCELIUM-25.03:netlist-r42:sdf_wc'
COMMON="-t gate_tb_sdf_wc:smoke_test@1 --simulator XRUN --dir-suffix _sdf_wc"

simmer $COMMON --msie-href dut
simmer $COMMON --msie-prim dut \
  --msie-primary-name dut_sdf_wc --msie-primary-key "$MSIE_KEY"
simmer $COMMON --msie-incr dut_sdf_wc --msie-primary-key "$MSIE_KEY"
```

`--msie-href` uses the complete Bazel filelist and writes generated artifacts
outside the source tree. `--msie-prim` uses only `msie_primary_deps` and stops
after creating the primary snapshot. `--msie-incr` uses only
`msie_incremental_deps`, validates the primary manifest, elaborates the final
snapshot and runs the selected tests.

The directories are intentionally isolated:

```text
<tb>__XRUN_VCOMP_HREF/       href analysis library
<tb>__XRUN_VCOMP_MSIE/       href.txt and generated *_externs.v
<tb>__XRUN_VCOMP_PRIM/       primary snapshot and compatibility manifest
<tb>__XRUN_VCOMP/            incremental/final snapshot
```

The manifest covers the Bazel target, primary top/name, explicit key, generated
primary filelist, primary source inventory, href/externs, coverage/covfile,
CLI defines, debug mode and Xcelium environment. A mismatch stops before XRUN
and names the changed fields. For netlists outside the checkout, encode their
immutable release in `--msie-primary-key`.

Coverage and compile-time debug settings must match on the primary and
incremental commands. In particular, functional coverage cannot be added only
at the incremental stage. If the netlist, SDF, href permissions, coverage or
tool release changes, rerun href and rebuild the primary; add `--recompile` to
the primary command when a clean library is required.

For single-step automatic partitioning, configure the complete model in `deps`
and run `simmer ... --simulator XRUN --msie dut`. Single-step mode does not use
the multi-step deps or a hardcoded `incr_pkg` top.

## Performance profiling

Use `--simmer-profile` to print phase and job timings after the summary:

```bash
simmer -t <bench>:<test> --simulator VCS --simmer-profile
```

After Ctrl+C stop or SIGTERM, requested profiles are printed after job shutdown
and the interrupted-run summary. `--simmer-profile` includes recorded phase
timings, completed/skipped jobs, and partial elapsed times for interrupted jobs.
Phase rows are marked `RECORDED` because an interrupted phase may be incomplete.
`--vcs-profile` also reports available compile metrics and `cmp.log` paths,
including completed compilation before an interrupted simulation. VCS timing
tables remain in `cmp.log`; missing final tool statistics are not invented.
If shutdown is incomplete, no new compile-log scan is attempted. Profiling
errors do not replace the interrupt exit code. A profile already printed is
not printed a second time during later interrupted finalization.

The profile includes discovery, each Bazel command, Bazel build-phase markers,
Bazel external-repository events, TB setup, VCS compile, test config builds,
simulation jobs, job directories, and commands. The scheduled testbench build
also leaves `bazel_tb_profile.json` in its VCOMP directory for deeper analysis.
Repository rows are shown as `external_repo: NAME` at the finest granularity
Bazel records. Overlapping events for one repository are merged so these rows
approximate wall-clock time instead of double-counting nested work. A cached
repository has no fetch or repository-rule event, so it does not appear in that
invocation.

Generated unit-test scripts print the failed command, line and exit code before
they close. For a script launched in a temporary terminal, keep the window open
after failure with:

```bash
SIMMER_KEEP_TERMINAL=1 ./rtl_unit_test
```

For quiet normal runs, avoid `--tool-debug`; it prints scheduler polling noise.

### Large IP/VIP builds

- Keep the VCS VCOMP directory between runs; Partition Compile and `-Mupdate`
  reuse unchanged third-party partitions and incremental compile outputs.
- Use explicit `--no-compile --no-bazel` only when both the scoped discovery
  cache and existing `simv` have already been validated.
- Keep stable third-party IP/VIP in separate Bazel libraries/filelists so a TB
  edit does not rewrite their generated inputs.
- Put files referenced only by `extra_runtime_args` in
  `extra_runtime_runfiles`; they remain in the test runfiles but do not enter
  the compile-input fingerprint, so changing a runtime-only asset does not
  trigger VCS recompilation. Keep compile-referenced files in `extra_runfiles`.
- Profile simulation runtime before tuning with `--vcs-simprofile time` or
  `--vcs-simprofile mem` (run separately so timing and memory measurements do
  not skew each other). Simmer compiles with `-simprofile`, passes
  `-simprofile time|mem` to `simv`, and automatically runs
  `profrpt -view time_all|mem_all simprofile_dir -output <job_dir>/profrpt_<mode>`
  after simulation.
- Use `--fgp N` (or `--fgp auto`) for runtime threading only after profiling;
  simmer reduces the number of concurrent tests to account for those threads.
  `--fgp auto` inspects the LSF/Slurm/affinity CPU allocation and selected test
  count: when fewer tests than allocated CPUs are run, it caps each test to at
  most 8 cores (so `bsub -n 16` still compiles across 16 cores while a single
  test caps at 8 cores and 2 tests run at 8 cores each; use explicit `--fgp N`
  to override), reserves 1 core for the FGP master, sizes simulation (and
  `--waves` FSDB) threads to fit the per-test core budget, and enables
  `allow_less_cores`; when total tests >= allocated CPUs (e.g., `sys_tb:*` on
  `bsub -n 8`), it disables FGP so all slots run single-core tests in parallel.
  `--fgp` cannot be
  combined with `--gui` (`-debug_access+reverse`). When combined with `--waves`,
  simmer passes `num_fsdb_threads:N` by default (override with
  `--fgp-fsdb-threads M`) and includes FSDB threads in the per-test thread
  budget. Use `--fgp-schedpli` for PLI/DPI-heavy workloads and
  `--fgp-allow-less-cores` on shared hosts where `N + 1` free cores may not
  always be available.
- Avoid waves, VPI and SmartLog in throughput regressions. The baseline
  `-debug_access+r+w+f` remains enabled because it is required by UVM HDL and
  DUT memory backdoor behavior; measure its cost on representative workloads
  before considering a split mode.

DTL (`--dtl`) and VCS ICO (`--ico`) are opt-in advanced flows. DTL requires the
default Partition Compile flow. ICO does not change VCS compilation. Simmer
initializes a shared CDB with `crg -dir <shared_record> -shared init` and passes the recommended
`+ntb_solver_bias_mode_auto_config=2`, shared-record, work-directory, UVM test-type
and test-name options to each `simv`. Existing initialized CDBs are reused.

VSO.ai CSO (`--vso`) is separate from ICO. Simmer implements the documented
simplified three-step flow: VCS compiles with `-vso cso` and unique build names,
the driver runs init plus ask-all, selected `simv` runs receive `workdir` and
`run_id`, and finalize/merge receives the bulk status CSV. `--vso-phase` exposes
the documented stress, acceleration and exploration selection. `--vso-cbv`
adds the compile-time workdir tag required by Change-Based Verification and
requires line or port-only toggle learning in the Day0 model.

VSO.ai LCA Coverage Directed Solver (CCEX) is a third independent flow. It adds
`-vso ccex` at compile and runtime to bias constraint solving toward uncovered
functional bins.

CCEX is selected automatically for VCS when `--vcs-cm` is present, unless
`--vso`, `--ico`, `--gui`, `--dtl`, or `--no-run` is selected, in which case that
flow keeps its existing commands. Runs without `--vcs-cm` are unchanged. Pass
`--no-vso-ccex` to opt out, or `--vso-ccex` to force it. CCEX does not support
VHDL mixed-language (MX) designs; use `--no-vso-ccex` for those.

While CCEX is enabled, simmer also passes `-ccex_opts rca` (disable with
`--no-vso-ccex-rca`) and `-ccex_opts auto_merge_dir=<dir>` for inter-simulation
learning. The directory defaults to `<regression>/ccex_artifacts/merge`;
`--vso-ccex-auto-merge-dir` selects shared storage that every `simv` job can
reach and that differs from the coverage directory. Because learning depends on
the merged state of earlier jobs, replay a run with the documented
`-ccex_opts replay` options. RCA is best-effort and requires the connection
between random variables and covergroups to be established.

Inspect results with `urg -ccex -dir <simv.vdb>` or
`verdi -cov -ccex -covdir <simv.vdb>` (Verdi Apex license); plain
`verdi -cov -covdir` omits the CCEX columns, RCA and Rand Hit data. The merge
script prints the `-ccex` command for the unmerged VDB. Advanced `-ccex_opts`
can be supplied through `--sim-opts-file` only for runtime, or through `--file`
for compile/elaboration, after checking the installed release documentation.

CSO and ICO are not enabled by default because they require feature-specific
licenses, setup and real workload validation.

## Coverage generation and merge

Explicit CLI `--vcs-cm-hier` and `--covfile` paths are relative to the directory
where simmer is invoked. They are resolved before compilation and fingerprinting;
rule-provided coverage paths remain relative to the Bazel runfiles directory.

`--vcs-cm-hier` also accepts several files joined with `+` (`a.cfg+b.cfg`), which VCS
passes to a single `-cm_hier`. Each part is validated and made absolute separately. The
`verilog_dv_tb` `vcs_cm_hier` attribute is a single label and is unchanged.

VCS `--vcs-cm` writes one `.vdb` per vcomp and generates
`<vcomp>_vcs_cov_merge.sh`. The same configured VCS runner is used for `urg`
and Verdi. Individual simulation datasets have unique `-cm_name` directories
under the shared VDB's `testdata`; they reuse the static design model instead
of copying it for every case.

The default `--vcs-urg-format summary` uses one URG invocation with `-dbname`,
`-format text` and `-show summary 1`. It writes the final
`<vcomp>__MERGED_COV.vdb` and small text summaries, without generating URG HTML
object pages. Simmer then writes one self-contained `dashboard.html` and
`summary.json` in `<vcomp>__vcs_cov_report`. The JSON records the coverage
scores, original input-test identities/count and database paths. Existing
regression reports consume the same text dashboard. After successful validation,
unused URG summary tables are removed; only `dashboard.txt`, `dashboard.html`
and `summary.json` remain. URG can still write sizable temporary text summaries
during the command; its complete diagnostics are preserved outside that report
directory in `<vcomp>_vcs_cov_merge.log`. The hierarchy depth limits
displayed detail, not coverage calculations or instrumentation.

Use `--vcs-urg-format none` for merge-only (`-noreport`) when only the final
VDB is needed. No report is generated and simmer displays coverage as N/A.
Detailed analysis uses the merged VDB directly:

```bash
verdi -cov -covdir '<vcomp>__MERGED_COV.vdb'
```

After the merge and output validation succeed, simmer also creates an executable
`<vcomp>__run_coverage.sh` beside the merged VDB. Run it from an ETX/Linux desktop
terminal to open Verdi Coverage and automatically load that database:

```bash
./<vcomp>__run_coverage.sh
./<vcomp>__run_coverage.sh --report  # Open the existing HTML, or print its text summary.
```

The script uses the configured VCS tool runner, locates the VDB/report relative
to its own location and accepts extra Verdi arguments after `--verdi`. It works
with merge-only output too; `--report` explains when no report was generated.
For sites that launch GUI tools through LSF, configure a quoted launcher just
as for `run_waves.sh`:

```bash
SIMMER_COVERAGE_LAUNCHER="bsub -I -q syn" ./<vcomp>__run_coverage.sh
```

The calling desktop session must provide a working display and tool licenses.
To select a coverage reader separately from VCS compilation, set
`RV_VCS_COVERAGE_VIEWER` before generating the coverage output. Its quoted
command is captured in the script and report instructions; it does not change
the compiler, simulation, URG command or compile cache. The command replaces
the VCS runner for viewing, allowing it to load its own module. Use the tool
versions selected by the project's `env/stools.yaml` when present. For example,
for an ETX project using `verdi/X-2025.06-SP2-4S`:

```bash
export RV_VCS_COVERAGE_VIEWER="bash -lc 'module unload vcs verdi && module load verdi/X-2025.06-SP2-4S && exec verdi \"\$@\"' simmer-coverage"
```

The default is `verdi` from the configured VCS runner. Reader compatibility
and GUI startup depend on the installed release, database and desktop
environment. Confirm module selection separately from opening a completed
VDB; a successful module lookup alone does not validate the GUI. Selecting a
different reader does not recollect coverage or change the compiler version.

Background regressions only generate the script; they never start a GUI or
regenerate reports when it is opened. A failed new merge removes the previous
viewer script, preventing a stale shortcut from representing the latest run.

#### Incremental coverage updates

When adding cases or seeds to an existing regression, use the same project,
`SIMRESULTS` location and bench with `--vcs-coverage-incremental`:

```bash
simmer -t 'sys_tb:new_case@1' --simulator VCS --vcs-cm A \
  --vcs-coverage-incremental
```

The first invocation establishes a baseline. Later invocations merge the
previous `<vcomp>__MERGED_COV.vdb` with only newly collected passing datasets.
They do not reopen the historical case VDBs. URG still reads and writes the
aggregate database and recomputes the coverage scores; this is an incremental
input merge, not an in-place patch to the database or HTML. The default still
retains one HTML dashboard, a text summary and JSON provenance. The viewer
script continues to load the updated VDB from the same final path.

A small `<vcomp>__MERGED_COV.vdb.simmer.json` sidecar records model identity,
contributing dataset hashes and generation lineage. Identical replayed data is
skipped; partially repeated batches filter out already merged datasets before
URG runs. Changed data under an existing dataset identity cannot replace its
old counters incrementally. Static design/shape changes or different coverage
instrumentation require a new full baseline, because coverage denominators
and bin identities may have changed. New test code that changes the coverage
model is subject to this same check.

Incremental updates run under a per-bench lock. They generate and validate
outputs in a staging directory before replacing the final VDB, report, viewer
and lineage sidecar. A failed update preserves the previous generation; the
next update recovers an interrupted publication from its journal. This
preservation behavior is specific to incremental mode. Without the option,
the normal merge represents only the current regression's data.

Earlier compact reports with `summary.json` test provenance can establish the
lineage without remerging their original case databases, provided their static
models match. Their old dataset hashes are unknown, so reusing those old
identities is rejected; newly tracked identities support exact replay skipping.
The sidecar is also written by new full merges, including merge-only output.

Full URG reports require an explicit request: `--vcs-urg-format text` generates
full text reports and `--vcs-urg-format both` generates full text and HTML
reports, which can contain many interlinked files. `--vcs-urg-summary-depth N`
limits these reports to summary files. Summary output defaults to depth 1;
merge-only output rejects this option. All these choices affect postprocessing
only, so they do not require recompiling or rerunning completed simulations.

URG stdout and stderr are streamed to `<vcomp>_vcs_cov_merge.log`, including output
before cancellation or timeout. Failures print at most the final 64 KiB and link
the complete log; phase profiling labels merge and report output in that log.
This report-only choice does not change compilation or simulation coverage.
Xcelium `--coverage`
keeps IMC generation and merge in the Xcelium adapter. When `--report` is
enabled, `merge_exec.tcl` generates the dashboard summary text files in the same
IMC session as the merge so `simmer` does not launch a second `imc` process.
Full IMC HTML/grading reports (`report -html -grading both`) are opt-in via
`--xrun-imc-html`. Coverage switches from
one backend are rejected by the other.
The historical VCS spelling `--cm` remains a compatibility alias.

Coverage compilation preserves the static VDB model and partition links so
incremental VCS compilation can reuse them. Previous per-test data is removed
before a new run; a missing static model rejects executable reuse.

VCS coverage tuning follows the Y-2026.03 Command Reference and Coverage Guide.
Use `--vcs-cm-cond obs+event` for observability-based condition coverage plus
sensitivity-list events. Use `--vcs-cm-tgl portsonly` to reduce toggle cost, or
another documented mode when full signal coverage is required. Repeat
`--vcs-cm-report` for `svpackages` and `noinitial`. URG merge can opt into
`--vcs-urg-parallel` and `--vcs-urg-show-tests`; the latter retains test
correlation but increases VDB size. With `--vcs-cm`, simmer also runs
`urg -grade testfile` on the original test VDBs after the merge and writes
`gradedtests.txt` and `uniquetests.txt` to `<report>_grade` (best-first list of
tests that reach the same coverage; not a guaranteed global minimum, so keep
required directed tests outside the pruning). Grading failures only warn; use
`--no-vcs-urg-grade` to skip it, which also avoids the larger `-show tests`
VDB. It is not available with `--vcs-coverage-incremental`. Parallel merge remains disabled by default:
measure each bench's merge elapsed time and input VDB size before enabling it,
since parallel startup and coordination can outweigh the benefit for small
databases. Simmer always logs wall times for old-output cleanup, combined URG,
static-model validation, dashboard parsing and the total coverage operation.
These timings include failures; phases that were not reached have no timing.
Cleanup here means the old merged VDB/report, not per-test failure cleanup.

With `--vcs-cm` enabled, `--vcs-coverage-profile phases` runs URG merge-only
(`-noreport`, writing the merged VDB) and report-only (without `-dbname`)
as separate processes and records each wall time. Full text/both reporting
reads the original VDB to preserve the original test identities. Lightweight
summary reporting instead reads the final merged VDB. URG normally coalesces
these datasets into one merged test; `summary.json` and the HTML dashboard keep
the original contributing-test count separately. That count records input
datasets, not regression pass status. Report time includes loading and rendering;
full reports also repeat in-memory aggregation. Both times include tool/runner
startup. Diagnostic phase times cannot be added or subtracted to derive internal
phases of the normal combined run. Compare normal end-to-end runs when assessing
speedup. Merge-only output executes and times only the merge phase.

Profiling also inventories input and merged VDB logical bytes, following
partition VDB links and counting each distinct regular file once. These are
reachable file sizes, not allocated disk space. Each scan's time is recorded
separately; unreadable or broken links make the inventory unavailable without
failing coverage collection. Scans are opt-in because they can be expensive on
shared filesystems. For example:

```bash
simmer -t 'sys_tb:*@10' --simulator VCS --vcs-cm line+cond+tgl \
  --vcs-coverage-profile phases --report
```

The existing `--vcs-coverage-profile` spelling (or explicit `bytes`) only adds
byte inventories and keeps the normal single URG invocation.

The generated script accepts `merge` or `report` to rerun an individual phase;
without an argument it performs the selected merge/report output. Run it only
on a completed database using the same licensed compute environment.

For a performance comparison, snapshot the same completed VDB and use fresh
output directories for serial/parallel crossed with text/both. Keep the host,
CPU/memory allocation and tool version fixed, and compare repeated runs with
rotated ordering. Check identical dashboard metrics and test counts before
claiming an improvement. Separate profiling runs identify costly phases but
cannot be directly compared with normal combined URG timings.

Coverage-enabled compile reuse requires both `simv` and the static coverage
model in the bench VDB (`snps/coverage/db/design` with at least one nonempty
regular file). If that model is missing, automatic cache reuse
recompiles the bench; `--no-compile` fails the reuse check. Preserve the static
model alongside `simv` when moving or archiving a reusable compilation.

Run report generation only when the regression database is complete. Keep raw
per-test coverage until the merge succeeds; merged databases and HTML reports
can then be archived while per-test databases are removed according to project
retention policy.

Per-test coverage names bind the full test identity, seed and iteration to the
claimed simulation-directory identity (and VSO run ID when present). Tests with
the same short name in different packages, or simultaneous runs assigned
different simulation directories, therefore have distinct data directories.
Each run clears its test coverage before execution. Failed-test databases,
including failures while collecting post-run results, are removed before merge.
A failed deletion blocks merging that bench rather than including failed or
stale test data. Cleanup removes only the owning test's data and preserves the
static compile model.

Before merging, simmer removes earlier merged outputs and reports. A zero URG
exit status alone does not establish success: this merge must create a merged
VDB with the static model above and a dashboard with a parsable coverage table.
A table whose metrics are all `N/A` is valid. Missing or invalid
outputs mark the merge failed and keep that bench's dashboard metrics at `N/A`.
Dashboard lookup uses the compile job's report identity, including bench names
with path components, so coverage is attached to the corresponding report row.
The text parser reads incrementally and stops at table boundaries; a truncated
coverage table cannot consume unrelated numeric rows later in the report.
Unavailable individual metrics are reported as `N/A`.

Dashboard aggregation matches OpenTitan's DVSim 1.34.1 rule. Code Coverage is
the mean of available Line/Statement, Branch, Condition/Expression, Toggle and
FSM values; Block is excluded. Total Coverage is then the mean of available
Code Coverage, Assertion Coverage and Functional CoverGroup Coverage values.
Missing components do not contribute to the denominator. Simulator-provided
`SCORE`/`Overall` remains available as the raw `cov_vendor_score` history field
and does not replace either calculated average.

## Filelist paths

Generated filelists use Bazel runfiles-root-relative paths. Main-workspace files
look like `hw/...`; external repositories look like `external/<repo>/...`.
`../` upward traversal is rejected by tests.

Do not replace generated paths with environment variables. Runfiles-relative
paths are hermetic, visible to Bazel and stable under the per-test
`bazel_runfiles_main` symlink. Environment-variable expansion differs across
EDA tools and nested filelist readers. Environment variables remain appropriate
for site launchers and installed tool roots, not source paths owned by Bazel.

## Rerun scripts

Each test generates an executable `rerun.sh` with the full Bazel test target,
seed and original simulator options. Run it directly from any directory. Set
`SIMMER_BIN=/path/to/simmer` only when `simmer` is not on `PATH`.

## Saving disk space

- Discovery metadata is cached as one JSON file per normalized bench query
  under `.simmer/cache/discovery/` and can be deleted at any time. Running one
  TB does not replace another TB's discovery data. Each cache file tracks
  BUILD-prefixed files, `.bzl`, MODULE/WORKSPACE and Bazel configuration files
  (including `.bazelignore`) inside the main workspace. Direct literal native
  `local_repository` declarations also track external
  BUILD and `.bzl` metadata, including additions and deletions, without hashing
  RTL contents. Old manifest generations are invalidated automatically.
  Unresolved external labels, repository macros/rules, nonliteral paths,
  injected `new_local_repository` BUILD inputs, repository overrides,
  module repositories, globs, unreadable metadata,
  directory symlinks or bounded-scan limits disable discovery reuse with a
  one-time INFO notice; normal invocations rediscover through Bazel. This conservative
  fallback may increase discovery time for complex workspaces. Explicit
  `--no-bazel` rejects an unprovable cache instead of silently using it.
  Main-workspace directory links are checked using Git's indexed modes and
  worktree changes, plus bounded inspection of untracked and ignored
  directories. Ordinary tracked RTL directories are not recursively scanned
  by this link check. Bazel output links and simmer's `.last_sim`/`.last_fail`
  navigation links are excluded.
- Normal runs issue an incremental `bazel build` for each selected testbench
  **and its selected test-config targets**, even if their output files exist.
  This refreshes runfiles and compile-input digests after Verilog source
  changes while letting Bazel reuse unchanged outputs. Targets built during
  the current discovery pass are not built twice. The `--no-compile` /
  `--no-bazel` reuse controls described above remain in force. `bazel clean`
  removes Bazel outputs, not `.simmer/cache/discovery/`; deleting the latter
  forces discovery but is not required after tracked external metadata edits.
- Passing tests are removed by default. `--nt` intentionally retains them.
- Do not enable waves, coverage, SmartLog, ICO artifacts or `--nt` in routine
  throughput regressions.
- Reuse the VCS VCOMP directory instead of creating a new `--dir-suffix` for
  every run.
- Keep `.simmer/results.json` and compact regression logs; archive only failed
  logs and selected FSDB/coverage artifacts.
- Use `bazel clean` for stale Bazel outputs. Reserve `bazel clean --expunge` for
  deliberate cache removal because the next build will be fully cold.

## Active run status

Query every active simmer run for the current project without running discovery or Bazel:

```bash
simmer --status
simmer --st
```

The query prints oldest first so the newest run is closest to the prompt. Each entry includes a reproducible `bsub`
command, LSF job ID/queue/execution host/submission host, the matching `bkill` command, and available log paths. A
single test shows its `stdout.log`; a multi-test run shows only aggregate progress and its regression log, not every
case. Normal simulation commands do not print or query other active runs.

Shell aliases are expanded before simmer starts, so their original text is not available to Python. Simmer reconstructs
an equivalent `bsub -I -q <queue> ...` command from LSF state and its own argument vector. A site wrapper that needs to
preserve additional submission flags exactly can export the complete command through `SIMMER_SUBMIT_CMD`; the same
value is retained by `--his`.

```text
[2] 2026-08-07 09:18:24  RUNNING  7/20 finished, 4 active, 9 queued | elapsed 01:24:17
cmd:        bsub -I -q syn simmer.py -t 'usb_tb:*@20' --jobs 4
lsf:        job 851247 | queue syn | host sh-cloud17 | submit login02 | bkill 851247
compile:    /sim/usb_tb/cmp.log
regression: /sim/regression_results/usb_tb_regression_20260807_091824.log

----------------------------------------------------------------

[1] 2026-08-07 10:42:11  RUNNING  1 active | elapsed 00:03:26
cmd:        bsub -I -q syn simmer.py -t sys_tb:sys_spi_apb_test --waves
lsf:        job 852106 | queue syn | host sh-cloud21 | submit login02 | bkill 852106
compile:    /sim/sys_tb/cmp.log
result:     /sim/sys_tb/sys_spi_apb_test/stdout.log
```

The implementation stores one small atomic JSON file per invocation under `.simmer/runs/`. It writes only when the
aggregate scheduler state changes and removes the file at exit. `--status` verifies remote records against LSF and
removes records for jobs that have completed. No additional Python package is required.

## Simulation history

Normal simulation invocations are recorded in `.simmer/results.json` after at
least one simulation starts. Compile or launch failures that prevent every test
from starting are not recorded. The file is local run state and is intended for
quick lookup of recent outputs. Existing project-root `.simmer_results.json`
files are merged and migrated automatically on the first history query or save.

Newly finalized runs record `finalization.coverage_merge_failed` and
`finalization.other_failed` separately. The latter covers workflow
finalization and errors outside the coverage step. Compile and test outcomes
remain in their respective records, and the run status and CLI exit status
still reflect the overall result. Older records may lack `finalization`.

Print the most recent 10 runs:

```bash
simmer --history
simmer --his
```

Print a custom number of runs:

```bash
simmer --history 20
simmer --his 20
```

Filter by exact bench name or failure status. A filter used without
`--history`/`--his` automatically queries the most recent 10 matching records:

```bash
simmer --history-bench sys_tb
simmer --his-bench sys_tb
simmer --history-fail
simmer --his-fail
```

Combine filters with a custom count:

```bash
simmer --his 20 --his-bench sys_tb --his-fail
```

Filters are applied before the count, so this example returns the most recent
20 failed `sys_tb` records. Bench and failure filters use AND semantics. History
query options cannot be combined with `-t`/`--tests`; a query with no matches
prints `No matching simmer history found.`.

The selected records are printed from oldest to newest so the latest result is
closest to the terminal prompt. Recency numbers count down toward `[1]`, which
always identifies the latest matching record. A horizontal line separates
adjacent records; a single-record result has no separator.

Each new LSF-backed entry includes a reproducible `bsub` plus `simmer` command,
LSF location metadata, compile log, result log, and compile/simulation elapsed
time on the first line. Parallel jobs are measured as
the union of their active intervals rather than by summing every case. Compile
reuse is shown as `compile reused`. For a single test with wave dumping enabled,
the history also shows the generated `run_waves.sh` path. For multi-test
regressions, the result path is the regression log rather than every individual
case log.

Example:

```text
[2] 2026-07-08 11:42:17  PASSED  [compile 00:02:48 | simulate 00:04:06]
cmd:     bsub -I -q syn simmer -t sys_tb:sys_iod_sanity_test
lsf:     job 851247 | queue syn | host sh-cloud17 | submit login02
compile: /sim/sys_tb/cmp.log
result:  /sim/sys_tb/sys_iod_sanity_test/stdout.log

----------------------------------------------------------------

[1] 2026-07-09 15:03:04  FAILED  [tests: 87 passed | 13 failed]  [compile 00:03:12 | simulate 00:38:41]
cmd:     bsub -I -q syn simmer -t 'sys_tb:*@10'
lsf:     job 852106 | queue syn | host sh-cloud21 | submit login02
compile: /sim/sys_tb/cmp.log
result:  /sim/regression.log
```

Single-test entries omit the redundant pass/fail count and show only the final
run status. Multi-test regressions use the explicit `[tests: ...]` summary so
case results are not confused with compile and simulation phases.

Status words and pass/fail labels are colorized when output goes to a terminal.
Use `--use-color` to force color output:

```bash
simmer --use-color --history
```

Discovery-only and explicit compile-only invocations are not recorded. For a
started test, `duration_s` is the main simulator command time and
`wall_duration_s` is the complete test job time; a failure before the simulator
starts leaves `duration_s` unset. Run-level `timing.compile_elapsed_s` and
`timing.simulate_elapsed_s` retain millisecond precision in the JSON file while
the history display uses `HH:MM:SS`. Older records without run-level timing
remain readable and display `-` for the missing values.

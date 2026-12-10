import argparse

from lib import parser_actions

from .common import add_child_argument


def _job_count(value):
    if str(value).lower() == 'auto':
        return 'auto'
    try:
        jobs = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected 'auto' or a positive integer") from exc
    return jobs


def add_vcs_arguments(parser):
    gvcs = parser.add_argument_group(
        "VCS arguments",
        "VCS-only controls. Source the VCS/Verdi environment first. Option semantics follow the installed VCS release; "
        "licensed execution still requires Red Hat site validation. Explicit VCS options are rejected for XRUN.")
    gvcs.add_argument(
        '--gui',
        default=False,
        action='store_true',
        help=('Compile one selected test with full Verdi debug access and UVM transaction recording, '
              'then launch simv in the Verdi GUI.\n'
              'Preparation: select exactly one VCS test and ensure a Verdi license/display is available.'))
    gvcs.add_argument('--vcs-cm',
                      dest='cm',
                      action=parser_actions.CMAction,
                      help=(f'Enable VCS compile/runtime coverage and generate the URG/Verdi merge flow.\n'
                            f'Use A for all supported metrics or join individual metrics with +.\n'
                            f'{parser_actions.CMAction.format_options(indent=0)}'))
    add_child_argument(gvcs,
                       '--vcs-cm-line',
                       parent='--vcs-cm',
                       type=str,
                       default=None,
                       choices=['contassign', 'svtb', 'svtb+svtb_include_lib'],
                       help=('Pass -cm_line MODE to VCS. Requires --vcs-cm line or --vcs-cm A; use svtb modes only '
                             'when testbench line coverage is intentionally included.'))
    add_child_argument(gvcs,
                       '--vcs-cm-report',
                       parent='--vcs-cm',
                       action='append',
                       default=None,
                       choices=['svpackages', 'noinitial'],
                       help=('Pass one -cm_report mode to VCS; repeat for both. svpackages includes SystemVerilog '
                             'packages and requires line coverage. noinitial excludes initial blocks from line, '
                             'condition, and branch coverage.'))
    add_child_argument(gvcs,
                       '--vcs-cm-cond',
                       parent='--vcs-cm',
                       type=str,
                       default=None,
                       help=('Pass a plus-separated -cm_cond mode list, for example obs+event as recommended for '
                             'observable conditions and sensitivity lists. Requires --vcs-cm cond or --vcs-cm A.'))
    add_child_argument(gvcs,
                       '--vcs-cm-tgl',
                       parent='--vcs-cm',
                       type=str,
                       default=None,
                       help=('Pass a plus-separated -cm_tgl mode list, for example portsonly or mda. Requires '
                             '--vcs-cm tgl or --vcs-cm A; portsonly reduces toggle coverage cost to design ports.'))
    add_child_argument(gvcs,
                       '--vcs-cm-hier',
                       parent='--vcs-cm',
                       type=str,
                       default=None,
                       help=('Pass an existing -cm_hier configuration file to VCS, or several joined with \'+\' '
                             '(a.cfg+b.cfg). Requires --vcs-cm; every path is validated before Bazel starts '
                             'and overrides the testbench vcs_cm_hier setting.'))
    add_child_argument(gvcs,
                       '--vcs-coverage-incremental',
                       parent='--vcs-cm',
                       default=False,
                       action='store_true',
                       help=('Update this bench\'s previous merged VDB with new passing test datasets only. '
                             'Requires compatible static coverage models; repeated identical datasets are skipped. '
                             'Publishes the updated VDB/report after validation and preserves the previous result '
                             'on failure. The first invocation establishes a baseline. Requires --vcs-cm.'))
    add_child_argument(gvcs,
                       '--vcs-coverage-profile',
                       parent='--vcs-cm',
                       default=False,
                       nargs='?',
                       const='bytes',
                       choices=['bytes', 'phases'],
                       help=('Inventory input/merged VDB bytes and scan time (default: bytes). Select phases '
                             'to also time merge-only/report-only URG invocations. Report timing includes '
                             'loading and aggregation. Routine runs use one URG invocation; phases adds '
                             'startup and database loading overhead. Requires --vcs-cm.'))
    add_child_argument(gvcs,
                       '--vcs-urg-format',
                       parent='--vcs-cm',
                       choices=['summary', 'none', 'text', 'both'],
                       default=None,
                       help=('Coverage output: summary (default) writes the merged VDB and a small text summary '
                             'in one URG call, then writes one HTML dashboard; none only writes the merged VDB. '
                             'Explicit text/both request full URG text/text+HTML reports. Requires --vcs-cm; '
                             'does not change compile or simulation coverage.'))
    add_child_argument(gvcs,
                       '--vcs-urg-summary-depth',
                       parent='--vcs-cm',
                       type=int,
                       default=None,
                       help=('Generate summary reports to this positive hierarchy depth with -show summary N. '
                             'Defaults to 1 for summary output. For explicit text/both, omitting this option '
                             'generates full reports. Requires --vcs-cm; incompatible with format none.'))
    add_child_argument(gvcs,
                       '--vcs-urg-parallel',
                       parent='--vcs-cm',
                       default=False,
                       action='store_true',
                       help=('Add -parallel to the generated URG coverage merge. Enable only after measuring local '
                             'CPU and memory use or configuring the site grid options outside simmer.'))
    add_child_argument(gvcs,
                       '--vcs-urg-show-tests',
                       parent='--vcs-cm',
                       default=False,
                       action='store_true',
                       help=('Add -show tests to the generated URG merge so the merged VDB retains test-to-cover '
                             'correlation for grading and debug. This increases merged database size.'))
    urg_grade_control = gvcs.add_mutually_exclusive_group()
    urg_grade_control.add_argument(
        '--vcs-urg-grade',
        dest='vcs_urg_grade',
        default=None,
        action='store_true',
        help=('Grade the original test VDBs with urg -grade testfile after the coverage merge '
              'and write gradedtests.txt and uniquetests.txt to <report>_grade. Enabled '
              'automatically by --vcs-cm; grading failure only warns. Not supported with '
              '--vcs-coverage-incremental.'))
    urg_grade_control.add_argument('--no-vcs-urg-grade',
                                   dest='vcs_urg_grade',
                                   action='store_false',
                                   help='Skip the automatic URG test grading selected by --vcs-cm.')
    add_child_argument(gvcs,
                       '--cm',
                       parent='--vcs-cm',
                       dest='cm',
                       default=argparse.SUPPRESS,
                       action=parser_actions.CMAction,
                       help='Compatibility alias for --vcs-cm.')
    gvcs.add_argument('--vcs-profile',
                      default=False,
                      action='store_true',
                      help=('Add -pcmakeprof -reportstats and write phase/partition timing statistics to cmp.log. '
                            'Use this when comparing scratch, incremental, or Partition Compile performance.'))
    gvcs.add_argument('--vcs-simprofile',
                      choices=['time', 'mem'],
                      default=None,
                      metavar='MODE',
                      help=('Enable VCS runtime simulation profiling (time or mem, mutually exclusive). '
                            'Compiles with -simprofile, runs simv with -simprofile MODE, and runs '
                            'profrpt -view time_all|mem_all into <job_dir>/profrpt_MODE after simulation. '
                            'Run time and memory profiling separately so results stay accurate.'))
    gvcs.add_argument(
        '--vcs-gls',
        default=False,
        action='store_true',
        help=('One-switch performance set for VCS gate-level simulation, for both functional and SDF timing runs: '
              'compiles with -hsopt=gates -hsopt=elabpart -hsopt=hsimsdfic -Xkeyopt=mvu -fullopt, and keeps VCS '
              'optimized mode by using '
              'vcs_debug_access none when --vcs-debug-access is not given. It does not add +nospecify or '
              '+notimingcheck, so SDF path delays and timing checks keep their accuracy when SDF is annotated. '
              'It cannot be combined with --waves, --gui, or an explicit --vcs-debug-access r/full because debug '
              'access disables the optimizations. The -hsopt=gates limitation is that line debug on combinational '
              'gates is not supported.'))
    gvcs.add_argument(
        '--force-list',
        dest='force_list',
        nargs='?',
        const='all',
        choices=['all', 'external'],
        default=None,
        metavar='MODE',
        help=('Record every force, release, and $deposit of a simulation in <job_dir>/force_list.log, ordered by '
              'simulation time. all (default when MODE is omitted) compiles with -force_list and also passes '
              '-force_list <file> to simv, so language-level forces and external UCLI/PLI/VHPI forces are reported. '
              'external passes the runtime option only, which reports external forces but no language forces. '
              'Reporting needs VCS debug access, so it cannot be combined with --vcs-debug-access none.'))
    add_child_argument(gvcs,
                       '--force-list-hier',
                       parent='--force-list',
                       type=str,
                       default=None,
                       metavar='FILE',
                       help=('Limit the report to selected hierarchies with runtime -force_list_hier FILE. Each line '
                             'is "+/-<instance> <depth>": +<instance> includes that instance tree, -<instance> '
                             'filters it out, depth 1 covers only the named instance, and depth 0 covers all '
                             'sub-instances. Requires --force-list all because VCS records language forces only '
                             'for a compile-time -force_list. The path is resolved here and must exist before '
                             'Bazel starts.'))
    add_child_argument(gvcs,
                       '--force-list-compress',
                       parent='--force-list',
                       default=False,
                       action='store_true',
                       help=('Compress the report with runtime -force_list_compress. The artifact keeps its name '
                             'and gains a .gz suffix (<job_dir>/force_list.log.gz). Requires --force-list.'))
    partcomp_control = gvcs.add_mutually_exclusive_group()
    partcomp_control.add_argument(
        '--vcs-partcomp',
        dest='vcs_partcomp',
        action='store_true',
        help=('Explicitly enable VCS Partition Compile, including single-slot jobs. Defaults enable it only with '
              'multiple workers; the --vcs-partcomp-* options also opt in and tune the flow. '
              'use --no-vcs-partcomp for unsupported VCS releases or diagnostics.'))
    partcomp_control.add_argument('--no-vcs-partcomp',
                                  dest='vcs_partcomp',
                                  action='store_false',
                                  help=('Disable VCS Partition Compile and use regular -Mupdate only. Use this for '
                                        'unsupported VCS releases or direct incremental-compile comparisons.'))
    gvcs.set_defaults(vcs_partcomp=True)
    add_child_argument(gvcs,
                       '--vcs-partcomp-mode',
                       parent='--vcs-partcomp',
                       default='auto',
                       choices=['adaptive', 'auto', 'low', 'high', 'relax'],
                       help=('Select VCS Partition Compile behavior while it is enabled (default: auto).\n'
                             'adaptive: schedule partitions using current load; auto: standard autopartitioning;\n'
                             'low: more/smaller partitions; high: fewer/larger partitions;\n'
                             'relax: relax a poorly balanced high-threshold result.'))
    add_child_argument(gvcs,
                       '--vcs-partcomp-jobs',
                       parent='--vcs-partcomp',
                       default='auto',
                       type=_job_count,
                       help=('Maximum parallel partition compile processes passed as -fastpartcomp=jN (default: auto). '
                             'auto uses CPUs allocated to this job by LSF/Slurm or process affinity; it never scans '
                             'cluster idle CPUs. Cannot be combined with --no-vcs-partcomp.'))
    add_child_argument(gvcs,
                       '--vcs-partcomp-dir',
                       parent='--vcs-partcomp',
                       default=None,
                       help=('Override the writable -partcomp_dir. The default is '
                             '<regression>/<tb>__VCS_VCOMP/partitionlib and is removed by --recompile. '
                             'The default already resolves under the selected --waves/--gui directory. '
                             'Use a versioned external path only when intentionally publishing a baseline. '
                             'Cannot be combined with --no-vcs-partcomp.'))
    add_child_argument(gvcs,
                       '--vcs-partcomp-sharedlib',
                       parent='--vcs-partcomp',
                       default=None,
                       help=('Reuse an existing partition database through -partcomp_sharedlib. The directory must '
                             'already exist, must differ from --vcs-partcomp-dir, and must match the VCS version, '
                             'Red Hat platform, source inventory, defines, coverage/debug mode, and compile arguments. '
                             'Cannot be combined with --no-vcs-partcomp.'))
    make_control = gvcs.add_mutually_exclusive_group()
    make_control.add_argument(
        '--vcs-make-jobs',
        dest='vcs_make_jobs',
        type=_job_count,
        default='auto',
        metavar='N',
        help=('Parallel C compile and link jobs for the VCS csrc phase, passed as -jN. Applies only when Partition '
              'Compile is disabled: -fastpartcomp=jN already parallelizes an enabled partition build. auto (default) '
              'uses the CPUs allocated to this job and passes nothing when only one is available. Accepted with '
              '--no-vcs-partcomp, and with the default settings where a single allocated slot also disables '
              'Partition Compile.'))
    make_control.add_argument(
        '--no-vcs-make-jobs',
        dest='vcs_make_jobs',
        action='store_const',
        const=None,
        help=('Do not pass -jN, keeping the VCS csrc compile and link single-process. Use this to reproduce a serial '
              'link or to bound memory when the allocated host is shared.'))
    gvcs.set_defaults(vcs_make_jobs='auto')
    compile_cache_control = gvcs.add_mutually_exclusive_group()
    compile_cache_control.add_argument(
        '--vcs-auto-compile-cache',
        dest='vcs_auto_compile_cache',
        action='store_true',
        help=('Keep automatic VCS compile reuse enabled (default). A matching fingerprint and simv bypass VCS; a '
              'miss compiles normally. --recompile and --no-compile take precedence for their invocation.'))
    compile_cache_control.add_argument(
        '--no-vcs-auto-compile-cache',
        dest='vcs_auto_compile_cache',
        action='store_false',
        help=('Disable automatic compile bypass and always invoke VCS, allowing -Mupdate or Partition Compile to '
              'decide what to rebuild. Use this for incremental compiler diagnostics.'))
    gvcs.set_defaults(vcs_auto_compile_cache=True)
    gvcs.add_argument('--smartlog',
                      dest='smartlog',
                      default=False,
                      action='store_true',
                      help=('Enable VCS SmartLog (-sml) for compile and simulation. Use for Verdi log correlation; '
                            'wave capture and GUI mode do not enable it automatically. VCS cannot combine -sml with '
                            '-fastpartcomp=jN, so pass --no-vcs-partcomp when enabling SmartLog.'))
    gvcs.add_argument('--vcs-runner',
                      type=str,
                      default=None,
                      help=('Override the command prefix used for VCS, simv, URG, and Verdi. Resolution order is '
                            'this option, RV_VCS_RUNNER, then direct tool execution. The value is shell-tokenized.'))
    gvcs.add_argument('--dtl',
                      default=False,
                      action='store_true',
                      help=('Enable the batch-only VCS Dynamic Test Loading static/base compile flow. It uses the '
                            'default Partition Compile flow, owns <VCOMP>/dtl_static, and cannot be combined with '
                            '--no-vcs-partcomp, --gui, or custom Partition Compile mode/directories.'))
    gvcs.add_argument('--vcs-debug-access',
                      dest='vcs_debug_access',
                      choices=['full', 'r', 'none'],
                      default=None,
                      help=('Select the compile-time VCS debug access level. full (default) passes '
                            '-debug_access+r+w+f, which UVM HDL deposit/force and DUT memory backdoor access need. '
                            'r passes -debug_access+r (read-only) and none passes no -debug_access, both of which '
                            'reduce compile, elaboration, and simulation cost for benches that do not need write '
                            'access. none cannot be combined with --waves or --gui. Overrides the testbench '
                            'vcs_debug_access setting; --gui always uses its own full debug flags.'))
    gvcs.add_argument('--fgp',
                      type=_job_count,
                      default=None,
                      metavar='N|auto',
                      help=('Enable VCS Fine-Grained Parallelism at compile time and pass -fgp=num_threads:N '
                            'at runtime. Accepts a positive integer N or auto. auto inspects the LSF/Slurm/affinity '
                            'CPU allocation and selected test count: it sizes threads to fit within the per-test '
                            'core budget (capped at 8 cores per test, reserving 1 core for the FGP master, splitting '
                            'FSDB threads under --waves, and adding allow_less_cores) and automatically disables FGP '
                            'when total tests >= allocated CPUs so batch regressions keep full single-core throughput. '
                            'Pass an explicit integer N to exceed the 8-core auto cap. Incompatible with --gui '
                            '(-debug_access+reverse). With an explicit N and --waves, num_fsdb_threads defaults to N '
                            'unless --fgp-fsdb-threads is specified.'))
    add_child_argument(gvcs,
                       '--fgp-fsdb-threads',
                       parent='--fgp',
                       type=int,
                       default=None,
                       metavar='M',
                       help=('Override the dedicated FSDB dump thread count passed as num_fsdb_threads:M to -fgp= '
                             '(default: N from --fgp N). Requires --fgp and --waves; simmer adds M to the per-test '
                             'thread budget.'))
    add_child_argument(gvcs,
                       '--fgp-schedpli',
                       parent='--fgp',
                       default=False,
                       action='store_true',
                       help=('Append schedpli to -fgp= for workloads with heavy PLI/DPI callbacks. Requires --fgp.'))
    add_child_argument(gvcs,
                       '--fgp-allow-less-cores',
                       parent='--fgp',
                       default=False,
                       action='store_true',
                       help=('Append allow_less_cores to -fgp= so VCS degrades gracefully instead of aborting '
                             'when fewer than N+1 free cores are available on a shared host. Requires --fgp.'))
    gvcs.add_argument('--vcs-xprop',
                      dest='xprop',
                      default=argparse.SUPPRESS,
                      action=parser_actions.XpropAction,
                      help=('Enable VCS X-propagation. F uses xmerge and C uses tmerge when no bench config exists; '
                            'D disables it. The shared --xprop spelling remains available for compatibility.'))
    add_child_argument(gvcs,
                       '--vcs-xprop-flowctrl',
                       parent='--vcs-xprop',
                       default=False,
                       action='store_true',
                       help=('Add VCS -xprop=flowctrl. Requires --vcs-xprop F or --vcs-xprop C; use only after '
                             'xprop profiling.'))
    add_child_argument(gvcs,
                       '--vcs-xprop-mmsopt',
                       parent='--vcs-xprop',
                       default=False,
                       action='store_true',
                       help=('Add VCS -xprop=mmsopt. Requires --vcs-xprop F or --vcs-xprop C; use only after '
                             'xprop profiling.'))
    add_child_argument(gvcs,
                       '--vcs-xprop-banner',
                       parent='--vcs-xprop',
                       default=False,
                       action='store_true',
                       help='Add runtime -xprop=banner. Requires --vcs-xprop F or --vcs-xprop C.')
    add_child_argument(gvcs,
                       '--vcs-xprop-report',
                       parent='--vcs-xprop',
                       default=False,
                       action='store_true',
                       help='Add runtime -report=xprop. Requires --vcs-xprop F or --vcs-xprop C.')
    gvcs.add_argument('--ico',
                      default=False,
                      action='store_true',
                      help=('Enable VCS ICO shared-regression mode: initialize a shared CDB with crg and pass the '
                            'recommended ICO auto-configuration runtime options to each simv.'))
    add_child_argument(gvcs,
                       '--ico-workdir',
                       parent='--ico',
                       type=str,
                       default=None,
                       help=('Override the VCS ICO local work directory. Requires --ico; default is '
                             '<regression>/ico_artifacts/workdir.'))
    add_child_argument(gvcs,
                       '--ico-shared-record',
                       parent='--ico',
                       type=str,
                       default=None,
                       help=('Override the VCS ICO shared CDB directory. Requires --ico; default is '
                             '<regression>/ico_artifacts/shared_record. An initialized CDB is reused.'))
    gvcs.add_argument('--vso',
                      default=False,
                      action='store_true',
                      help=('Enable the VSO.ai CSO three-step flow: compile each build with -vso cso, run driver '
                            'init/ask-all, execute selected tests with run IDs, then finalize/merge with bulk status.'))
    add_child_argument(gvcs,
                       '--vso-workdir',
                       parent='--vso',
                       type=str,
                       default=None,
                       help=('Override the VSO.ai per-regression workdir. Requires --vso; default is '
                             '<regression>/vso_artifacts/workdir. All VSO steps and simv jobs must access it.'))
    add_child_argument(gvcs,
                       '--vso-dbdir',
                       parent='--vso',
                       type=str,
                       default=None,
                       help=('Select the persistent VSO.ai learning dbdir. Requires --vso; default is an empty '
                             '<regression>/vso_artifacts/dbdir suitable for a Day0 run.'))
    add_child_argument(gvcs,
                       '--vso-buildname',
                       parent='--vso',
                       type=str,
                       default=None,
                       help=('Override the VSO.ai build name for a single selected VCS build. Requires --vso; '
                             'otherwise each VCOMP job name is used as its unique build name.'))
    add_child_argument(gvcs,
                       '--vso-target-metric',
                       parent='--vso',
                       type=str,
                       default=None,
                       help=('Set the comma-separated VSO.ai target metrics: all, assert, cond, fsm, group, line, '
                             'or tgl. Requires --vso; otherwise metrics are derived from --vcs-cm.'))
    add_child_argument(gvcs,
                       '--vso-phase',
                       parent='--vso',
                       action='append',
                       default=None,
                       help=('Pass one VSO.ai init phase selection, such as stress, stress:3, acceleration, or '
                             'exploration. Repeat the option for multiple phases. Requires --vso.'))
    add_child_argument(gvcs,
                       '--vso-cbv',
                       parent='--vso',
                       default=False,
                       action='store_true',
                       help=('Enable VSO.ai Change-Based Verification compile tagging by passing the CSO workdir '
                             'to VCS. Requires --vso and Day0 line coverage or port-only toggle coverage.'))
    ccex_control = gvcs.add_mutually_exclusive_group()
    ccex_control.add_argument('--vso-ccex',
                              dest='vso_ccex',
                              default=None,
                              action='store_true',
                              help=('Force the VSO.ai LCA Coverage Directed Solver by passing -vso ccex at VCS compile '
                                    'and simv runtime. It is enabled automatically for VCS with --vcs-cm unless '
                                    '--vso, --ico, --gui, --dtl, or --no-run is selected. Put extra compile options '
                                    'in --file and runtime -ccex_opts values in --sim-opts-file.'))
    ccex_control.add_argument('--no-vso-ccex',
                              dest='vso_ccex',
                              action='store_false',
                              help='Disable the automatic Coverage Directed Solver selected by --vcs-cm.')
    add_child_argument(gvcs,
                       '--vso-ccex-rca',
                       parent='--vso-ccex',
                       dest='vso_ccex_rca',
                       default=None,
                       action='store_true',
                       help=('Enable Coverage Directed Solver static root-cause analysis with -ccex_opts rca (default '
                             'whenever CCEX is enabled); inspect results with an URG or Verdi CCEX report.'))
    add_child_argument(gvcs,
                       '--no-vso-ccex-rca',
                       parent='--vso-ccex',
                       dest='vso_ccex_rca',
                       action='store_false',
                       help='Do not pass -ccex_opts rca when Coverage Directed Solver is enabled.')
    add_child_argument(
        gvcs,
        '--vso-ccex-auto-merge-dir',
        parent='--vso-ccex',
        type=str,
        default=None,
        help=(
            'Enable inter-simulation Coverage Directed Solver learning through the given shared '
            'directory. Default with CCEX: <regression>/ccex_artifacts/merge. Storage must be visible to every simv job '
            'and differ from the coverage directory.'))

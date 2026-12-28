import argparse
import datetime
import math
import textwrap

from .common import (
    PROJ_DIR,
    SIM_PLATFORM,
    add_basic_arguments,
    add_debug_arguments,
    add_flow_control_arguments,
    add_regression_arguments,
    add_test_configuration_arguments,
    argument_explicitly_requested,
    simulator_explicitly_requested,
)
from .vcs import add_vcs_arguments
from .xcelium import (
    add_xcelium_arguments, )

_RERUN_OMITTED_OPTIONS = {
    '-t',
    '--tests',
    '--tag',
    '--ntag',
    '--seed',
    '--global-tag',
    '--global-ntag',
}

_HELP_WIDTH = 150


class SimmerHelpFormatter(argparse.HelpFormatter):

    def __init__(self, prog):
        super().__init__(prog, width=_HELP_WIDTH)

    @staticmethod
    def _wrap_line(line, width):
        if not line.strip():
            return ['']
        leading_space = line[:len(line) - len(line.lstrip())]
        wrapped = textwrap.wrap(
            line.strip(),
            width=max(1, width - len(leading_space)),
            break_long_words=False,
            break_on_hyphens=False,
        )
        return [leading_space + part for part in wrapped]

    def _split_lines(self, text, width):
        return [line for source_line in text.splitlines() for line in self._wrap_line(source_line, width)]

    def _fill_text(self, text, width, indent):
        return '\n'.join(indent + line for source_line in text.splitlines()
                         for line in self._wrap_line(source_line, width))

    def _format_action(self, action):
        if not getattr(action, 'simmer_parent', None):
            return super()._format_action(action)
        self._current_indent += 2
        try:
            return super()._format_action(action)
        finally:
            self._current_indent -= 2


def reproduction_args(argv):
    """Keep original options except selectors replaced by rerun.sh."""
    result = []
    index = 0
    while index < len(argv):
        argument = argv[index]
        option_name = argument.split('=', 1)[0]
        if option_name in _RERUN_OMITTED_OPTIONS:
            index += 1 if '=' in argument else 2
            continue
        if argument.startswith('-t') and not argument.startswith('--'):
            index += 1
            continue
        result.append(argument)
        index += 1
    return result


def create_parser():
    parser = argparse.ArgumentParser(
        prog="simmer",
        description=(
            "Discover, compile, run, retain, and report Verilog/SystemVerilog regressions with VCS or XRUN.\n"
            "Preparation: run from a configured project checkout with Bazel 7.7.1, Python 3.12, and the selected "
            "EDA environment sourced. Quote all test globs."),
        epilog=
        ("Start safely with: simmer -t 'bench:test@1' --simulator VCS --discovery-only\n"
         "Then run without --discovery-only. Use --simmer-profile and the per-job logs to diagnose performance.\n"
         "XRUN gatesim MSIE, after configuring verilog_dv_tb MSIE deps, uses the same target/SIMRESULTS/suffix:\n"
         "  simmer -t 'gate_tb:test@1' --simulator XRUN --msie-href dut\n"
         "  simmer -t 'gate_tb:test@1' --simulator XRUN --msie-prim dut --msie-primary-name dut_wc --msie-primary-key KEY\n"
         "  simmer -t 'gate_tb:test@1' --simulator XRUN --msie-incr dut_wc --msie-primary-key KEY"),
        formatter_class=SimmerHelpFormatter,
        allow_abbrev=False,
    )

    add_debug_arguments(parser)
    add_test_configuration_arguments(parser)
    add_xcelium_arguments(parser)
    add_vcs_arguments(parser)
    add_regression_arguments(parser)
    add_flow_control_arguments(parser)
    add_basic_arguments(parser)
    ck = parser.add_argument_group("VCS checkpoint (one test, shared filesystem)")
    ck.add_argument("--checkpoint", metavar="NAME", help="Reserve a new checkpoint under the regression root")
    ck.add_argument("--save-at", metavar="TIME", help="Save at e.g. 30us and stop by default")
    ck.add_argument("--save-and-continue",
                    action="store_true",
                    help="Keep running after save; with --waves start FSDB only after save")
    ck.add_argument("--checkpoint-interval",
                    metavar="TIME",
                    help="Continue and save every TIME after the optional pinned --save-at")
    ck.add_argument("--checkpoint-keep",
                    type=int,
                    metavar="N",
                    help="Keep N rolling images (default 2); never evict the pinned image")
    ck.add_argument("--checkpoint-sdf",
                    action="append",
                    default=[],
                    metavar="FILE",
                    help="Override sys TB SDF discovery; specify every annotated file (repeatable)")
    ck.add_argument("--restore", metavar="NAME[@fixed|@N]", help="Restore latest or chosen snapshot")
    ck.add_argument("--restore-tcl", metavar="FILE", help="Source trusted Tcl after restore, before run")
    ck.add_argument("--list-checkpoints", action="store_true", help="List saved checkpoints (standalone command)")
    ck.add_argument("--delete-checkpoint", metavar="NAME", help="Retire a checkpoint into project trash")
    return parser


def parse_args(argv):
    """Parse and validate simmer command-line options."""
    parser = create_parser()

    options = parser.parse_args(argv)
    if options.restore is not None or options.list_checkpoints or options.delete_checkpoint is not None:
        parser.error("Checkpoint management must be a standalone command")
    if options.restore_tcl is not None:
        parser.error("--restore-tcl requires --restore")
    if (options.checkpoint is not None or options.save_at is not None or options.save_and_continue
            or options.checkpoint_interval is not None or options.checkpoint_keep is not None
            or options.checkpoint_sdf):
        if not options.checkpoint or not (options.save_at or options.checkpoint_interval):
            parser.error("Use --checkpoint NAME with --save-at TIME and/or --checkpoint-interval TIME")
        if options.checkpoint_keep is not None and (not options.checkpoint_interval or options.checkpoint_keep < 1):
            parser.error("--checkpoint-keep requires a positive count and --checkpoint-interval")
        if options.checkpoint_interval:
            options.save_and_continue = True
        if options.status or options.history is not None or options.discovery_only or options.no_run:
            parser.error("Checkpoint creation requires a simulation")
    options.no_bazel_was_explicit = argument_explicitly_requested(argv, '--no-bazel')
    if options.no_compile and options.recompile:
        parser.error("--no-compile cannot be combined with --recompile.")
    if options.no_compile:
        options.no_bazel = True
    if options.jobs is not None and options.jobs < 1:
        parser.error("--jobs must be a positive integer.")
    if options.quit_count < 1:
        parser.error("--quit-count must be a positive integer.")
    if options.uvm_max_quit_count < 0:
        parser.error("--uvm-max-quit-count must be non-negative (0 disables the limit).")
    if options.idle_print_seconds < 1:
        parser.error("--idle-print-seconds must be a positive integer.")
    if options.history_bench is not None:
        options.history_bench = options.history_bench.strip()
        if not options.history_bench:
            parser.error("--history-bench requires a non-empty bench name.")
    if options.history_bench is not None or options.history_fail:
        if options.history is None:
            options.history = 10
    if options.history is not None and options.history < 1:
        parser.error("--history must be a positive integer.")
    if options.history is not None and options.tests:
        parser.error("History query options cannot be combined with -t/--tests.")
    if options.status and options.history is not None:
        parser.error("--status/--st cannot be combined with history query options.")
    if options.status and options.tests:
        parser.error("--status/--st cannot be combined with -t/--tests.")
    if not math.isfinite(options.timeout) or options.timeout < 0:
        parser.error("--timeout must be finite and non-negative (0 disables the timeout).")
    try:
        datetime.timedelta(hours=options.timeout)
    except OverflowError:
        parser.error("--timeout is too large to represent as a duration in hours.")
    options.simulator_was_explicit = simulator_explicitly_requested(argv)
    options.xprop_was_explicit = any(
        argument_explicitly_requested(argv, argument) for argument in ('--xprop', '--vcs-xprop'))
    options.timeout_was_explicit = argument_explicitly_requested(argv, '--timeout')
    options.wave_end_was_explicit = argument_explicitly_requested(argv, '--wave-end')
    options.covfile_was_explicit = argument_explicitly_requested(argv, '--covfile')
    options.mce_detail_was_explicit = any(
        argument_explicitly_requested(argv, argument) for argument in [
            '--mce-build-count',
            '--mce-build-cfg',
            '--mce-sim-count',
            '--mce-sim-cfg',
            '--mce-split-max-size',
        ])
    options.xcelium_explicit_switches = [
        argument for argument in [
            '--xrun-parallel',
            '--no-xrun-parallel',
            '--wave-delta',
            '--wave-msv-debug-tcl-call',
            '--ams-runfiles-link',
            '--probe-packed',
            '--probe-unpacked',
            '--profile',
            '--mce',
            '--mce-build-count',
            '--mce-build-cfg',
            '--mce-sim-count',
            '--mce-sim-cfg',
            '--mce-split-max-size',
            '--coverage',
            '--covfile',
            '--xrun-imc-html',
            '--msie',
            '--msie-href',
            '--msie-prim',
            '--msie-incr',
            '--msie-primary-name',
            '--msie-primary-top',
            '--msie-primary-key',
            '--emulator',
        ] if argument_explicitly_requested(argv, argument)
    ]
    options.vcs_explicit_switches = [
        argument for argument in [
            '--vcs-cm',
            '--cm',
            '--gui',
            '--vcs-cm-line',
            '--vcs-cm-report',
            '--vcs-cm-cond',
            '--vcs-cm-tgl',
            '--vcs-cm-hier',
            '--vcs-coverage-profile',
            '--vcs-coverage-incremental',
            '--vcs-profile',
            '--vcs-simprofile',
            '--vcs-gls',
            '--force-list',
            '--force-list-hier',
            '--force-list-compress',
            '--vcs-urg-parallel',
            '--vcs-urg-format',
            '--vcs-urg-summary-depth',
            '--vcs-urg-show-tests',
            '--vcs-urg-grade',
            '--no-vcs-urg-grade',
            '--vcs-partcomp',
            '--no-vcs-partcomp',
            '--vcs-partcomp-mode',
            '--vcs-partcomp-jobs',
            '--vcs-partcomp-dir',
            '--vcs-partcomp-sharedlib',
            '--vcs-make-jobs',
            '--no-vcs-make-jobs',
            '--vcs-auto-compile-cache',
            '--no-vcs-auto-compile-cache',
            '--smartlog',
            '--vcs-runner',
            '--vcs-debug-access',
            '--dtl',
            '--fgp',
            '--fgp-fsdb-threads',
            '--fgp-schedpli',
            '--fgp-allow-less-cores',
            '--vcs-xprop',
            '--vcs-xprop-flowctrl',
            '--vcs-xprop-mmsopt',
            '--vcs-xprop-banner',
            '--vcs-xprop-report',
            '--ico',
            '--ico-workdir',
            '--ico-shared-record',
            '--vso',
            '--vso-workdir',
            '--vso-dbdir',
            '--vso-buildname',
            '--vso-target-metric',
            '--vso-phase',
            '--vso-cbv',
            '--vso-ccex',
            '--no-vso-ccex',
            '--vso-ccex-rca',
            '--no-vso-ccex-rca',
            '--vso-ccex-auto-merge-dir',
        ] if argument_explicitly_requested(argv, argument)
    ]

    options.reproduce_args = reproduction_args(argv)

    options.simulator = (options.simulator if options.simulator_was_explicit else SIM_PLATFORM).upper()
    if options.simulator not in ('VCS', 'XRUN'):
        parser.error("Unsupported simulator '{}'; expected VCS or XRUN.".format(options.simulator))
    wave_detail_switches = [
        '--wave-type',
        '--wave-tcl',
        '--wave-top',
        '--wave-msv-debug-tcl-call',
        '--wave-start',
        '--wave-end',
        '--wave-depth',
    ]
    requested_wave_details = [
        argument for argument in wave_detail_switches if argument_explicitly_requested(argv, argument)
    ]
    if options.waves is None and requested_wave_details:
        parser.error("{} require --waves.".format(", ".join(requested_wave_details)))
    if options.wave_start < 0:
        parser.error("--wave-start must be non-negative.")
    if options.wave_end_was_explicit and options.wave_end <= options.wave_start:
        parser.error("--wave-end must be greater than --wave-start.")
    if options.wave_depth <= 0:
        parser.error("--wave-depth must be positive.")
    options.proj_dir = PROJ_DIR
    return options

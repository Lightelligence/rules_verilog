import os


def resolve_ccex_defaults(options, parser):
    """Resolve the tri-state Coverage Directed Solver switches to booleans.

    CCEX follows --vcs-cm automatically, but only for plain batch simulation: an explicit --vso/--ico flow,
    --gui, --dtl, and --no-run keep their existing commands.
    """
    explicit = options.vso_ccex
    detail_requested = bool(options.vso_ccex_rca) or options.vso_ccex_auto_merge_dir is not None
    if explicit is False and detail_requested:
        parser.error("VSO.ai CCEX detail switches conflict with '--no-vso-ccex'. Stopping before Bazel starts.")
    if explicit is None:
        explicit = True if detail_requested else None
    if explicit is None:
        explicit = bool(options.cm) and not any([options.vso, options.ico, options.gui, options.dtl, options.no_run])
    options.vso_ccex = bool(explicit)
    if options.vso_ccex_rca is None:
        options.vso_ccex_rca = options.vso_ccex


def resolve_urg_grade_default(options, parser):
    if options.vcs_urg_grade and not options.cm:
        parser.error("--vcs-urg-grade requires '--vcs-cm'. Stopping before Bazel starts.")
    if options.vcs_urg_grade and getattr(options, "vcs_coverage_incremental", False):
        parser.error("--vcs-urg-grade is not supported with --vcs-coverage-incremental. "
                     "Stopping before Bazel starts.")
    if options.vcs_urg_grade is None:
        options.vcs_urg_grade = bool(options.cm) and not getattr(options, "vcs_coverage_incremental", False)


def validate_vcs_runtime_options(options, parser):
    resolve_ccex_defaults(options, parser)
    resolve_urg_grade_default(options, parser)
    if any([
            options.vcs_cm_line is not None,
            options.vcs_cm_report is not None,
            options.vcs_cm_cond is not None,
            options.vcs_cm_tgl is not None,
            options.vcs_cm_hier is not None,
            options.vcs_urg_parallel,
            options.vcs_urg_show_tests,
            getattr(options, "vcs_urg_format", None) is not None,
            getattr(options, "vcs_urg_summary_depth", None) is not None,
            getattr(options, "vcs_coverage_profile", False),
            getattr(options, "vcs_coverage_incremental", False),
    ]) and not options.cm:
        parser.error("VCS coverage detail switches require '--vcs-cm'. "
                     "Stopping before Bazel starts.")
    summary_depth = getattr(options, "vcs_urg_summary_depth", None)
    if summary_depth is not None and summary_depth < 1:
        parser.error("--vcs-urg-summary-depth must be a positive integer. Stopping before Bazel starts.")
    if summary_depth is not None and getattr(options, "vcs_urg_format", None) == "none":
        parser.error("--vcs-urg-summary-depth requires a report; --vcs-urg-format none only merges the VDB.")
    if options.vcs_cm_line is not None and 'line' not in options.cm and 'A' not in options.cm:
        parser.error("--vcs-cm-line requires line coverage in '--vcs-cm' "
                     "(for example '--vcs-cm line' or '--vcs-cm A'). "
                     "Stopping before Bazel starts.")
    if options.vcs_cm_report is not None:
        if 'svpackages' in options.vcs_cm_report and 'line' not in options.cm and 'A' not in options.cm:
            parser.error("--vcs-cm-report=svpackages requires line coverage. Stopping before Bazel starts.")
        if ('noinitial' in options.vcs_cm_report and 'A' not in options.cm
                and not any(metric in options.cm for metric in ('line', 'cond', 'branch'))):
            parser.error("--vcs-cm-report=noinitial requires line, cond, or branch coverage. "
                         "Stopping before Bazel starts.")
    if options.vcs_cm_cond is not None:
        supported = {'basic', 'std', 'full', 'allops', 'event', 'for', 'tf', 'obs'}
        modes = set(options.vcs_cm_cond.split('+'))
        if not modes or not modes.issubset(supported):
            parser.error("--vcs-cm-cond contains an unsupported mode. Stopping before Bazel starts.")
        if 'cond' not in options.cm and 'A' not in options.cm:
            parser.error("--vcs-cm-cond requires condition coverage. Stopping before Bazel starts.")
    if options.vcs_cm_tgl is not None:
        supported = {'fullintf', 'mda', 'modportarr', 'signalsort', 'portsonly', 'unencrypted_signals'}
        modes = set(options.vcs_cm_tgl.split('+'))
        if not modes or not modes.issubset(supported):
            parser.error("--vcs-cm-tgl contains an unsupported mode. Stopping before Bazel starts.")
        if 'modportarr' in modes and 'fullintf' not in modes:
            parser.error("--vcs-cm-tgl modportarr must be combined with fullintf. Stopping before Bazel starts.")
        if 'tgl' not in options.cm and 'A' not in options.cm:
            parser.error("--vcs-cm-tgl requires toggle coverage. Stopping before Bazel starts.")
    if options.vcs_cm_hier is not None:
        # CLI paths belong to the invocation directory, unlike Bazel metadata.
        # VCS accepts several files in one -cm_hier joined with '+'.
        hier_files = [os.path.abspath(part) for part in options.vcs_cm_hier.split('+') if part]
        if not hier_files:
            parser.error("--vcs-cm-hier needs at least one file. Stopping before Bazel starts.")
        for hier_file in hier_files:
            if not os.path.isfile(hier_file):
                parser.error("The specified VCS coverage hierarchy file does not exist: {}. "
                             "Stopping before Bazel starts.".format(hier_file))
        options.vcs_cm_hier = '+'.join(hier_files)
    if getattr(options, 'vcs_gls', False):
        if options.gui or options.waves is not None:
            parser.error("--vcs-gls cannot be combined with --waves or --gui because waveform capture and the "
                         "GUI need debug access, which disables the VCS optimizations this switch enables. "
                         "Stopping before Bazel starts.")
        if options.vcs_debug_access not in (None, 'none'):
            parser.error("--vcs-gls requires VCS optimized mode; do not combine it with "
                         "--vcs-debug-access {}. Use the default or 'none' for the SDF gate-level regression. "
                         "Stopping before Bazel starts.".format(options.vcs_debug_access))
    force_list_mode = getattr(options, 'force_list', None)
    force_list_hier = getattr(options, 'force_list_hier', None)
    force_list_compress = getattr(options, 'force_list_compress', False)
    if any([force_list_hier is not None, force_list_compress]) and force_list_mode is None:
        parser.error("VCS force list detail switches require '--force-list'. "
                     "Stopping before Bazel starts.")
    if force_list_mode and options.vcs_debug_access == 'none':
        parser.error("--force-list requires VCS debug access because VCS reports forces only for a design "
                     "compiled with -debug_access; --vcs-debug-access none compiles without it. Use r or full. "
                     "Stopping before Bazel starts.")
    if force_list_hier is not None:
        if force_list_mode != 'all':
            parser.error("--force-list-hier requires '--force-list all' because VCS records language "
                         "forces only when the design is compiled with -force_list. Stopping before Bazel starts.")
        # CLI paths belong to the invocation directory, unlike Bazel metadata.
        options.force_list_hier = os.path.abspath(force_list_hier)
        if not os.path.isfile(options.force_list_hier):
            parser.error("The specified VCS force list hierarchy file does not exist: {}. "
                         "Stopping before Bazel starts.".format(options.force_list_hier))
    if not options.xprop and any([
            options.vcs_xprop_flowctrl,
            options.vcs_xprop_mmsopt,
            options.vcs_xprop_banner,
            options.vcs_xprop_report,
    ]):
        parser.error("VCS xprop helper switches require '--vcs-xprop F' or '--vcs-xprop C'. "
                     "Do not combine them with '--vcs-xprop D'. Stopping before Bazel starts.")
    if options.fgp not in (None, 'auto') and options.fgp < 1:
        parser.error("--fgp must be 'auto' or a positive integer thread count. Stopping before Bazel starts.")
    fgp_fsdb_threads = getattr(options, 'fgp_fsdb_threads', None)
    fgp_schedpli = getattr(options, 'fgp_schedpli', False)
    fgp_allow_less_cores = getattr(options, 'fgp_allow_less_cores', False)
    if any([fgp_fsdb_threads is not None, fgp_schedpli, fgp_allow_less_cores]) and options.fgp is None:
        parser.error("VCS FGP detail switches require '--fgp'. Stopping before Bazel starts.")
    if fgp_fsdb_threads is not None and fgp_fsdb_threads < 1:
        parser.error("--fgp-fsdb-threads must be a positive integer thread count. Stopping before Bazel starts.")
    if fgp_fsdb_threads is not None and options.waves is None:
        parser.error("--fgp-fsdb-threads requires '--waves'. Stopping before Bazel starts.")
    if options.fgp is not None and options.gui:
        parser.error("--fgp cannot be combined with --gui because --gui enables -debug_access+reverse, "
                     "which is incompatible with VCS FGP. Stopping before Bazel starts.")
    if options.vcs_runner is not None and not options.vcs_runner.strip():
        parser.error("--vcs-runner must not be empty. Stopping before Bazel starts.")
    if options.vcs_debug_access == 'none' and (options.gui or options.waves is not None):
        parser.error("--vcs-debug-access none cannot be combined with --waves or --gui because wave dumping and "
                     "the GUI need debug access. Use r or full. Stopping before Bazel starts.")
    if options.vcs_partcomp_jobs != 'auto' and options.vcs_partcomp_jobs < 1:
        parser.error("--vcs-partcomp-jobs must be a positive integer. Stopping before Bazel starts.")
    if options.vcs_make_jobs not in (None, 'auto') and options.vcs_make_jobs < 1:
        parser.error("--vcs-make-jobs must be a positive integer. Stopping before Bazel starts.")
    make_jobs_requested = bool({'--vcs-make-jobs', '--no-vcs-make-jobs'}.intersection(options.vcs_explicit_switches))
    if make_jobs_requested and options.vcs_partcomp and any(
            switch == '--vcs-partcomp' or switch.startswith('--vcs-partcomp-')
            for switch in options.vcs_explicit_switches):
        parser.error("--vcs-make-jobs controls the csrc build that runs only when Partition Compile is disabled. "
                     "Do not combine it with an explicit --vcs-partcomp/--vcs-partcomp-* request; "
                     "--fastpartcomp=jN already parallelizes that build. Stopping before Bazel starts.")
    if options.vcs_partcomp_dir is not None and not options.vcs_partcomp_dir.strip():
        parser.error("--vcs-partcomp-dir must not be empty. Stopping before Bazel starts.")
    if options.vcs_partcomp_sharedlib is not None and not options.vcs_partcomp_sharedlib.strip():
        parser.error("--vcs-partcomp-sharedlib must not be empty. Stopping before Bazel starts.")
    partcomp_detail_switches = {
        '--vcs-partcomp-mode',
        '--vcs-partcomp-jobs',
        '--vcs-partcomp-dir',
        '--vcs-partcomp-sharedlib',
    }.intersection(options.vcs_explicit_switches)
    if not options.vcs_partcomp and partcomp_detail_switches:
        parser.error("VCS Partition Compile details cannot be combined with '--no-vcs-partcomp'. "
                     "Stopping before Bazel starts.")
    if options.smartlog and options.vcs_partcomp:
        parser.error("VCS SmartLog '-sml' is incompatible with Partition Compile '-fastpartcomp=jN'. "
                     "Use '--smartlog --no-vcs-partcomp' so VCS does not silently ignore SmartLog. "
                     "Stopping before Bazel starts.")
    if options.vcs_partcomp_sharedlib is not None:
        sharedlib = os.path.abspath(options.vcs_partcomp_sharedlib)
        if not os.path.isdir(sharedlib):
            parser.error("The VCS Partition Compile shared library does not exist: {}. "
                         "Stopping before Bazel starts.".format(sharedlib))
        if options.vcs_partcomp_dir is not None and sharedlib == os.path.abspath(options.vcs_partcomp_dir):
            parser.error("--vcs-partcomp-dir and --vcs-partcomp-sharedlib must use different directories. "
                         "Stopping before Bazel starts.")
    if options.dtl and not options.vcs_partcomp:
        parser.error("--dtl cannot be combined with '--no-vcs-partcomp'. Stopping before Bazel starts.")
    if options.dtl and any([
            options.vcs_partcomp_mode != 'auto',
            options.vcs_partcomp_dir is not None,
            options.vcs_partcomp_sharedlib is not None,
    ]):
        parser.error("--dtl owns its partition flow; do not combine it with custom VCS Partition Compile settings. "
                     "Stopping before Bazel starts.")
    if any([
            options.ico_workdir is not None,
            options.ico_shared_record is not None,
    ]) and not options.ico:
        parser.error("VCS ICO detail switches require '--ico'. "
                     "Stopping before Bazel starts.")
    if options.ico_workdir is not None and not options.ico_workdir.strip():
        parser.error("--ico-workdir must not be empty. Stopping before Bazel starts.")
    if options.ico_shared_record is not None and not options.ico_shared_record.strip():
        parser.error("--ico-shared-record must not be empty. Stopping before Bazel starts.")
    if sum(bool(value) for value in (options.ico, options.vso, options.vso_ccex)) > 1:
        parser.error("--ico, --vso, and --vso-ccex are separate flows and cannot be combined. "
                     "Stopping before Bazel starts.")
    if any([
            options.vso_workdir is not None,
            options.vso_dbdir is not None,
            options.vso_buildname is not None,
            options.vso_target_metric is not None,
            options.vso_phase is not None,
            options.vso_cbv,
    ]) and not options.vso:
        parser.error("VSO.ai CSO detail switches require '--vso'. Stopping before Bazel starts.")
    for name, value in (
        ("--vso-workdir", options.vso_workdir),
        ("--vso-dbdir", options.vso_dbdir),
        ("--vso-buildname", options.vso_buildname),
        ("--vso-target-metric", options.vso_target_metric),
    ):
        if value is not None and not value.strip():
            parser.error("{} must not be empty. Stopping before Bazel starts.".format(name))
    if options.vso_phase is not None and any(not phase.strip() for phase in options.vso_phase):
        parser.error("--vso-phase must not be empty. Stopping before Bazel starts.")
    if options.vso_target_metric is not None:
        metrics = set(options.vso_target_metric.split(','))
        supported = {'all', 'assert', 'cond', 'fsm', 'group', 'line', 'tgl'}
        if not metrics or not metrics.issubset(supported):
            parser.error("--vso-target-metric accepts comma-separated all, assert, cond, fsm, group, line, or tgl. "
                         "Stopping before Bazel starts.")
    if options.vso and options.vso_target_metric is None and not options.cm:
        parser.error("VSO.ai init requires --vcs-cm or --vso-target-metric. Stopping before Bazel starts.")
    if options.vso and options.vso_target_metric is None and options.cm == 'branch':
        parser.error("VSO.ai cannot derive a supported target metric from --vcs-cm branch; pass --vso-target-metric. "
                     "Stopping before Bazel starts.")
    if options.vso_cbv:
        line_enabled = options.cm and ('line' in options.cm or 'A' in options.cm)
        port_toggle_enabled = (options.cm and ('tgl' in options.cm or 'A' in options.cm)
                               and options.vcs_cm_tgl == 'portsonly')
        if not line_enabled and not port_toggle_enabled:
            parser.error("--vso-cbv requires --vcs-cm line or --vcs-cm tgl --vcs-cm-tgl portsonly for the Day0 model. "
                         "Stopping before Bazel starts.")
    if any([options.vso_ccex_rca, options.vso_ccex_auto_merge_dir is not None]) and not options.vso_ccex:
        parser.error("VSO.ai CCEX detail switches require '--vso-ccex'. Stopping before Bazel starts.")
    if options.vso_ccex_auto_merge_dir is not None and not options.vso_ccex_auto_merge_dir.strip():
        parser.error("--vso-ccex-auto-merge-dir must not be empty. Stopping before Bazel starts.")
    if options.dtl and options.gui:
        parser.error("--dtl currently supports batch/UCLI flow only; --gui is not yet supported. "
                     "Stopping before Bazel starts.")
    if options.waves is not None:
        if options.wave_type is None:
            options.wave_type = 'fsdb'
        else:
            options.wave_type = options.wave_type.lower()
        if options.wave_type != 'fsdb':
            parser.error("VCS supports only --wave-type fsdb. Stopping before Bazel starts.")

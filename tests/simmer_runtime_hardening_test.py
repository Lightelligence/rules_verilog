import contextlib
import datetime
import os
import multiprocessing
import signal
import shlex
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
BIN_DIR = REPO_ROOT / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from args_parser import parse_args
import simmer
from lib import compile_cache
from lib.cmn_logging import CmnLogger
from lib.job_lib import JobCancelledError, JobStatus
from lib.regression import RegressionConfig
from lib.runtime_options import normalize_test_runtime_options
from verilog.private import compile_input_digest


def _replace_symlink_in_process(link_path, target_path, start, result_queue):
    start.wait(5.0)
    try:
        simmer.replace_symlink(link_path, target_path)
    except Exception as exc:
        result_queue.put(repr(exc))
    else:
        result_queue.put(None)


class _FatalLog:

    def critical(self, message, *args):
        if args:
            message = message % args
        raise SystemExit(message)


class SimmerRuntimeHardeningTest(unittest.TestCase):

    def test_finalized_interrupt_prints_requested_profiles_after_summary(self):
        output = []
        logger = mock.Mock()
        logger.info.side_effect = logger.summary.side_effect = lambda fmt, *args: output.append(fmt % args)
        rcfg = SimpleNamespace(options=SimpleNamespace(simmer_profile=True, vcs_profile=True),
                               log=logger,
                               profile_events=[(0.25, 'discovery', 'bazel query')],
                               simmer_results_run=None)
        compile_job = SimpleNamespace(name='bench', log_path='/compile/cmp.log', compile_metrics={})
        backend = mock.Mock()
        backend.cleanup_shared_runtime_artifacts.side_effect = lambda _: output.append('cleanup')
        simmer.finalize_interrupted_run(rcfg, backend, {'bench': compile_job})
        text = '\n'.join(output)
        self.assertIn('Simmer Profile', text)
        self.assertIn('VCS Profile', text)
        self.assertIn('/compile/cmp.log', text)
        self.assertLess(text.index('cleanup'), text.index('Interrupted run summary'))
        self.assertLess(text.index('Interrupted run summary'), text.index('Simmer Profile'))

    def test_interrupted_profiles_honor_flags_and_include_running_jobs_once(self):
        for simmer_profile, vcs_profile in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(simmer_profile=simmer_profile, vcs_profile=vcs_profile):
                output = []
                logger = mock.Mock()
                logger.summary.side_effect = lambda fmt, *args: output.append(fmt % args)
                rcfg = SimpleNamespace(options=SimpleNamespace(simmer_profile=simmer_profile,
                                                               vcs_profile=vcs_profile,
                                                               timeout=1),
                                       profile_events=[(0.25, 'discovery', 'bazel query')],
                                       log=logger)
                job = simmer.job_lib.Job(rcfg, 'active_simulation')
                job.job_start_time = datetime.datetime.now() - datetime.timedelta(seconds=3)
                job.job_stop_time = None
                job.job_dir = '/sim'
                job.main_cmdline = 'simv'
                manager = SimpleNamespace(_done=[], _skipped=[], interrupted_jobs=(job, job))
                compile_job = SimpleNamespace(name='bench',
                                              log_path='/compile/cmp.log',
                                              compile_metrics={'profile_marker_lines': {
                                                  'PC_SHARED': 2
                                              }})
                for _ in range(2):
                    simmer.rv_utils.print_interrupted_profiles(rcfg, manager, {'bench': compile_job})
                text = '\n'.join(output)
                self.assertEqual(int(simmer_profile), text.count('Simmer Profile'))
                self.assertEqual(int(vcs_profile), text.count('VCS Profile'))
                if simmer_profile:
                    self.assertEqual(1, text.count('active_simulation'))
                    self.assertIn('INTERRUPTED', text)
                    self.assertIn('discovery', text)
                    phase = next(line for line in text.splitlines() if 'PHASE' in line)
                    self.assertIn('RECORDED', phase)
                    row = next(line for line in text.splitlines() if 'INTERRUPTED' in line)
                    self.assertGreaterEqual(float(row.split()[0]), 3)
                if vcs_profile:
                    self.assertIn('/compile/cmp.log', text)
                    self.assertIn('PC_SHARED', text)

    def test_interrupted_profile_errors_do_not_replace_exit_or_other_profiles(self):
        logger = mock.Mock()
        rcfg = SimpleNamespace(options=SimpleNamespace(simmer_profile=True, vcs_profile=True), log=logger)
        bad = SimpleNamespace(name='bench', log_path='cmp.log', compile_metrics={'bad': object()})
        with mock.patch('simmer.rv_utils.print_simmer_profile', side_effect=OSError('profile unavailable')):
            simmer.rv_utils.print_interrupted_profiles(rcfg, None, {'bench': bad})
        self.assertEqual(2, logger.warning.call_count)

    def test_interrupted_profile_keeps_partial_jobs_with_unavailable_display_names(self):

        class PartialJob(SimpleNamespace):

            def __str__(self):
                raise AttributeError('job name formatter not ready')

        output = []
        logger = mock.Mock()
        logger.summary.side_effect = lambda fmt, *args: output.append(fmt % args)
        rcfg = SimpleNamespace(options=SimpleNamespace(simmer_profile=True), profile_events=[], log=logger)
        job = PartialJob(name='partial_job', job_start_time=datetime.datetime.now(), job_stop_time=None)
        manager = SimpleNamespace(_done=[], _skipped=[], interrupted_jobs=(job, ))
        simmer.rv_utils.print_simmer_profile(rcfg, manager, interrupted=True)
        self.assertIn('partial_job', '\n'.join(output))
        self.assertIn('INTERRUPTED', '\n'.join(output))

    def test_interrupted_compile_profile_collects_only_after_complete_shutdown(self):
        for stopped in (False, True):
            with self.subTest(stopped=stopped):
                run = {'planned_tests': 0, 'tests': [], 'compile': [], 'launch_failures': []}
                rcfg = SimpleNamespace(options=SimpleNamespace(vcs_profile=True),
                                       log=mock.Mock(),
                                       simmer_results_run=run,
                                       proj_dir='/repo')
                compile_job = simmer.VCompJob.__new__(simmer.VCompJob)
                compile_job.name = 'bench'
                compile_job.bazel_vcomp_target = '//tb:tb'
                compile_job.job_dir = '/compile'
                compile_job.log_path = '/compile/cmp.log'
                compile_job.job_start_time = datetime.datetime.now() - datetime.timedelta(seconds=1)
                compile_job.job_stop_time = None
                compile_job._jobstatus = JobStatus.NOT_STARTED
                manager = SimpleNamespace(interrupted_jobs=(compile_job, ))
                backend = mock.Mock()
                backend.collect_compile_metrics.return_value = {'profile_marker_lines': {'PC_SHARED': 1}}
                simmer.finalize_interrupted_run(rcfg,
                                                backend, {'bench': compile_job},
                                                jm=manager,
                                                cleanup_shared_runtime=stopped)
                self.assertEqual(int(stopped), backend.collect_compile_metrics.call_count)
                if stopped:
                    self.assertEqual({'PC_SHARED': 1}, run['compile'][0]['metrics']['profile_marker_lines'])
                else:
                    self.assertEqual({}, run['compile'][0]['metrics'])

    def test_no_compile_reuse_is_read_only_for_batch_and_waves(self):
        for waves in (False, True):
            with self.subTest(waves=waves), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                bench = root / "runfiles" / "bench"
                bench.mkdir(parents=True)
                (bench / "tb_compile_args.f").write_text("bench/top.sv\n", encoding="utf-8")
                argv = ["--simulator", "VCS", "--no-vcs-partcomp"] + (["--waves"] if waves else [])
                options = parse_args(argv)
                rcfg = SimpleNamespace(options=options,
                                       proj_dir=str(root),
                                       regression_dir=str(root),
                                       log=CmnLogger("read-only-reuse"))
                simulator = simmer.VcsSimulator(options, rcfg, simmer.jinja2_env)
                simulator._vcs_tool_identity = "test compiler"
                with mock.patch.dict(simmer.VCompJob.all_names, clear=True), mock.patch("simmer.log", rcfg.log):
                    job = simmer.VCompJob(rcfg, "//bench:tb", simulator)
                    job.bazel_runfiles_main = str(bench.parent)
                    with mock.patch.object(job, "_acquire_compile_lock"), mock.patch("simmer.subprocess.run"):
                        job.pre_run()
                    executable = Path(job.job_dir, "simv")
                    executable.write_text("compiled fixture", encoding="ascii")
                    executable.chmod(0o755)
                    compile_cache.write_compile_fingerprint(job.job_dir, job.compile_fingerprint)
                    before = {
                        path.name: (path.read_bytes(), path.stat().st_mtime_ns)
                        for path in Path(job.job_dir).iterdir() if path.is_file()
                    }
                    options = parse_args(argv + ["--no-compile"])
                    rcfg.options = simulator.options = options
                    with mock.patch.object(job,
                                           "_acquire_compile_lock"), mock.patch("simmer.subprocess.run") as command:
                        job.pre_run()
                    command.assert_not_called()
                    self.assertIn("Bypassing", job.main_cmdline)
                    after = {
                        path.name: (path.read_bytes(), path.stat().st_mtime_ns)
                        for path in Path(job.job_dir).iterdir() if path.is_file()
                    }
                    self.assertEqual(before, after)

    def test_compile_success_downgrades_but_does_not_release_build_lease(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            bench = root / "runfiles" / "bench"
            bench.mkdir(parents=True)
            (bench / "tb_compile_args.f").write_text("bench/top.sv\n", encoding="utf-8")
            options = parse_args(["--simulator", "VCS", "--no-vcs-partcomp"])
            rcfg = SimpleNamespace(options=options,
                                   proj_dir=str(root),
                                   regression_dir=str(root),
                                   log=CmnLogger("compile-downgrade"))
            simulator = simmer.VcsSimulator(options, rcfg, simmer.jinja2_env)
            simulator._vcs_tool_identity = "test compiler"
            with mock.patch.dict(simmer.VCompJob.all_names, clear=True), mock.patch("simmer.log", rcfg.log):
                job = simmer.VCompJob(rcfg, "//bench:tb", simulator)
                job.bazel_runfiles_main = str(bench.parent)
                with mock.patch.object(job, "_acquire_compile_lock"), mock.patch("simmer.subprocess.run"):
                    job.pre_run()
                executable = Path(job.job_dir, "simv")
                executable.write_text("compiled fixture", encoding="ascii")
                executable.chmod(0o755)
                lease = mock.Mock(shared=False)
                lease.downgrade.side_effect = lambda: compile_cache.validate_compile_fingerprint(
                    job.job_dir, job.compile_fingerprint)
                job._build_lease = lease
                job.job_lib = SimpleNamespace(returncode=0)
                job.post_run()
                lease.downgrade.assert_called_once_with()
                lease.release.assert_not_called()
                job.release_shared_runtime_locks()
                lease.release.assert_called_once_with()

    def test_vcs_scheduler_prepares_once_and_retains_exclusive_build_admission(self):
        for cache_hit in (False, True):
            with self.subTest(cache_hit=cache_hit), tempfile.TemporaryDirectory() as root:
                options = parse_args(["--simulator", "VCS", "--no-vcs-partcomp"])
                rcfg = SimpleNamespace(options=options,
                                       proj_dir=root,
                                       regression_dir=root,
                                       log=CmnLogger("prepared-compile-test"))
                simulator = simmer.VcsSimulator(options, rcfg, simmer.jinja2_env)
                with mock.patch.dict(simmer.VCompJob.all_names, clear=True), mock.patch("simmer.log", rcfg.log):
                    job = simmer.VCompJob(rcfg, "//bench:tb", simulator)

                    def prepare():
                        job.compile_cache_hit = cache_hit
                        os.makedirs(job.job_dir)

                    self.assertEqual("preparation", job.execution_mode)
                    original_pre_run = job.pre_run
                    with mock.patch.object(job, "pre_run", side_effect=prepare) as input_scan:
                        job.prepare_for_launch()
                        job.prepare_for_launch()
                        input_scan.assert_called_once()
                    self.assertEqual("preparation" if cache_hit else "exclusive", job.execution_mode)
                    with mock.patch.object(job, "_acquire_compile_lock") as acquire:
                        original_pre_run()
                        acquire.assert_not_called()
                    with mock.patch.object(job, "_release_compile_lock") as release:
                        job.discard_preparation()
                        release.assert_called_once()

    def test_compile_reuse_tracks_content_with_and_without_bazel(self):
        for shared in (False, True):
            with self.subTest(shared=shared):
                self._check_compile_reuse(shared)

    def _check_compile_reuse(self, shared):
        for mode in ("normal", "no_bazel", "strict"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as temporary_dir:
                root = Path(temporary_dir)
                runfiles = root / "runfiles"
                bench = runfiles / "bench"
                bench.mkdir(parents=True)
                source = bench / "top.sv"
                source.write_text("module top; endmodule\n", encoding="utf-8")
                inventory = bench / "inputs.txt"
                compile_args = bench / "tb_compile_args.f"
                compile_args.write_text("bench/top.sv\n", encoding="utf-8")
                digest = bench / "inputs.sha256"
                manifest = root / "manifest.txt"
                manifest.write_text("source\tbench/top.sv\t{}\n".format(source), encoding="utf-8")

                def refresh_digest():
                    if shared:
                        index = root / "index.json"
                        indices = root / "indices.txt"
                        compile_input_digest.generate_index(manifest, index)
                        indices.write_text(str(index) + "\n", encoding="utf-8")
                        compile_input_digest.merge_digest(manifest, digest, inventory, indices)
                    else:
                        compile_input_digest.generate_digest(manifest, digest, inventory)

                refresh_digest()
                (bench / "tb_tb_options.py").write_text(
                    repr({
                        "compile_inputs": "bench/inputs.txt",
                        "compile_inputs_digest": "bench/inputs.sha256"
                    }),
                    encoding="utf-8",
                )
                common_args = ["--simulator", "VCS", "--no-vcs-partcomp"]
                options = parse_args(common_args)
                rcfg = SimpleNamespace(options=options,
                                       proj_dir=str(root),
                                       regression_dir=str(root),
                                       log=CmnLogger("compile-reuse-test"))
                simulator = simmer.VcsSimulator(options, rcfg, simmer.jinja2_env)
                simulator._vcs_tool_identity = "test compiler"
                with mock.patch.dict(simmer.VCompJob.all_names, clear=True), mock.patch("simmer.log", rcfg.log):
                    job = simmer.VCompJob(rcfg, "//bench:tb", simulator)
                    job.bazel_runfiles_main = str(runfiles)
                    with mock.patch.object(job, "_acquire_compile_lock"), \
                         mock.patch("simmer.subprocess.run") as host_probe:
                        job.pre_run()
                        executable = Path(job.job_dir) / "simv"
                        executable.write_text("fixture executable", encoding="utf-8")
                        executable.chmod(0o755)
                        compile_cache.write_compile_fingerprint(job.job_dir, job.compile_fingerprint)
                        extra_args = {"normal": [], "no_bazel": ["--no-bazel"], "strict": ["--no-compile"]}[mode]
                        options = parse_args(common_args + extra_args)
                        rcfg.options = options
                        simulator.options = options
                        job.pre_run()
                        self.assertIn("Bypassing", job.main_cmdline)
                        # A discovery notice, mtime-only touch and unrelated
                        # runtime output must not force simulator compilation.
                        RegressionConfig._report_discovery_cache_disabled(rcfg, {
                            "cacheable": False,
                            "uncacheable_reason": {
                                "detail": "dynamic glob",
                                "path": "BUILD"
                            }
                        })
                        before_touch = source.stat()
                        os.utime(source, ns=(before_touch.st_atime_ns, before_touch.st_mtime_ns + 1000000000))
                        (root / "unrelated.log").write_text("simulation output", encoding="utf-8")
                        if mode == "normal":
                            refresh_digest()
                        job.pre_run()
                        self.assertIn("Bypassing", job.main_cmdline)
                        rcfg.log.exit_if_warnings_or_errors("Previous errors")
                        before_change = source.stat()
                        source.write_text("module top; logic changed; endmodule\n", encoding="utf-8")
                        os.utime(source, ns=(before_change.st_atime_ns, before_change.st_mtime_ns))
                        if mode == "normal":
                            refresh_digest()
                        if mode == "strict":
                            with self.assertRaisesRegex(RuntimeError, "compile_inputs_sha256"):
                                job.pre_run()
                        else:
                            job.pre_run()
                            self.assertFalse(job.compile_cache_hit)
                            self.assertTrue(job.main_cmdline.startswith("bash "))
                            # Once a successful compile records the new inputs,
                            # the next identical run can reuse it again.
                            compile_cache.write_compile_fingerprint(job.job_dir, job.compile_fingerprint)
                            job.pre_run()
                            self.assertTrue(job.compile_cache_hit)
                            self.assertIn("Bypassing", job.main_cmdline)
                            # A prepared cache decision must be refreshed after
                            # an admission wait, including same-size/mtime edits.
                            options.no_bazel = True
                            job.prepare_for_launch()
                            self.assertTrue(job.compile_cache_hit)
                            prepared_stat = source.stat()
                            source.write_text(source.read_text(encoding="utf-8").replace("changed", "updated"),
                                              encoding="utf-8")
                            os.utime(source, ns=(prepared_stat.st_atime_ns, prepared_stat.st_mtime_ns))
                            job.defer_prepared_launch()
                            job.prepare_for_launch()
                            self.assertFalse(job.compile_cache_hit)
                            self.assertEqual("exclusive", job.execution_mode)
                            # A forced rebuild must bypass a matching warm
                            # cache, but not remove artifacts during preparation.
                            compile_cache.write_compile_fingerprint(job.job_dir, job.compile_fingerprint)
                            options.recompile = True
                            job.defer_prepared_launch()
                            job.prepare_for_launch()
                            self.assertFalse(job.compile_cache_hit)
                            self.assertTrue(executable.is_file())
                            self.assertTrue(job.main_cmdline.startswith("bash "))
                            job.pre_run()
                            self.assertFalse(executable.exists())
                            self.assertTrue((Path(job.job_dir) / "vcomp.sh").is_file())
                            self.assertTrue(job.main_cmdline.startswith("bash "))
                        self.assertTrue(all(call.args[0] == ["hostname"] for call in host_probe.call_args_list))

    def _check_relative_coverage_config(self, backend):
        with tempfile.TemporaryDirectory() as temporary_dir, contextlib.chdir(temporary_dir):
            root = Path(temporary_dir)
            runfiles = root / "runfiles"
            runfiles.mkdir()
            config = root / "coverage config.txt"
            config.write_text("caller configuration", encoding="utf-8")
            (runfiles / config.name).write_text("different runfiles configuration", encoding="utf-8")
            args = (["--simulator", "VCS", "--no-vcs-partcomp", "--cm", "line", "--vcs-cm-hier", config.name]
                    if backend == "VCS" else ["--simulator", "XRUN", "--coverage", "A", "--covfile", config.name])
            options = parse_args(args)
            rcfg = SimpleNamespace(proj_dir=str(root), regression_dir=str(root), deferred_messages=[])
            simulator_type = simmer.VcsSimulator if backend == "VCS" else simmer.XceliumSimulator
            simulator = simulator_type(options, rcfg, simmer.jinja2_env)
            simulator._vcs_tool_identity = simulator._xcelium_tool_identity = "test compiler"
            simulator.validate_resolved_options()
            job = SimpleNamespace(name="tb",
                                  job_dir=str(root / "vcomp"),
                                  bench_dir=str(root),
                                  tb_options={},
                                  bazel_runfiles_main=str(runfiles),
                                  acquire_shared_runtime_lock=mock.Mock())
            # Rendering and fingerprinting must still use the validated caller
            # file after the compile working directory changes.
            with contextlib.chdir(runfiles):
                argv = shlex.split(simulator.generate_compile_options(job)["cov_opts"])
                flag = "-cm_hier" if backend == "VCS" else "-covfile"
                emitted_path = Path(argv[argv.index(flag) + 1])
                self.assertEqual(config, emitted_path)
                self.assertEqual("caller configuration", emitted_path.read_text(encoding="utf-8"))
                self.assertIn(str(config), simulator.get_compile_fingerprint_inputs(job)["extra_input_paths"])

    def test_vcs_relative_coverage_config_uses_invocation_directory(self):
        self._check_relative_coverage_config("VCS")

    def test_vcs_cm_hier_accepts_plus_joined_files(self):
        with tempfile.TemporaryDirectory() as temporary_dir, contextlib.chdir(temporary_dir):
            root = Path(temporary_dir)
            first, second = root / "a.cfg", root / "b.cfg"
            first.write_text("+tree a\n", encoding="utf-8")
            second.write_text("+tree b\n", encoding="utf-8")
            options = parse_args(
                ["--simulator", "VCS", "--no-vcs-partcomp", "--cm", "line", "--vcs-cm-hier", "a.cfg+b.cfg"])
            rcfg = SimpleNamespace(proj_dir=str(root), regression_dir=str(root), deferred_messages=[])
            simulator = simmer.VcsSimulator(options, rcfg, simmer.jinja2_env)
            simulator._vcs_tool_identity = "test compiler"
            simulator.validate_resolved_options()
            job = SimpleNamespace(name="tb",
                                  job_dir=str(root / "vcomp"),
                                  bench_dir=str(root),
                                  tb_options={},
                                  bazel_runfiles_main=str(root),
                                  acquire_shared_runtime_lock=mock.Mock())
            argv = shlex.split(simulator.generate_compile_options(job)["cov_opts"])
            self.assertEqual("{}+{}".format(first, second), argv[argv.index("-cm_hier") + 1])
            fingerprint_paths = simulator.get_compile_fingerprint_inputs(job)["extra_input_paths"]
            self.assertIn(str(first), fingerprint_paths)
            self.assertIn(str(second), fingerprint_paths)

    def test_vcs_cm_hier_rejects_missing_plus_part(self):
        with tempfile.TemporaryDirectory() as temporary_dir, contextlib.chdir(temporary_dir):
            (Path(temporary_dir) / "a.cfg").write_text("+tree a\n", encoding="utf-8")
            options = parse_args(
                ["--simulator", "VCS", "--no-vcs-partcomp", "--cm", "line", "--vcs-cm-hier", "a.cfg+missing.cfg"])
            rcfg = SimpleNamespace(proj_dir=temporary_dir, regression_dir=temporary_dir, deferred_messages=[])
            simulator = simmer.VcsSimulator(options, rcfg, simmer.jinja2_env)
            simulator._vcs_tool_identity = "test compiler"
            with self.assertRaisesRegex(ValueError, "missing.cfg"):
                simulator.validate_resolved_options()

    def test_xcelium_relative_coverage_config_uses_invocation_directory(self):
        self._check_relative_coverage_config("XRUN")

    def test_xcelium_implicit_configs_invalidate_compile_fingerprint(self):
        for selector in ("F", "C"):
            with self.subTest(selector=selector), tempfile.TemporaryDirectory() as temporary_dir:
                root = Path(temporary_dir)
                runfiles = root / "runfiles"
                runfiles.mkdir()
                coverage_config = root / "coverage.ccf"
                coverage_config.write_text("first coverage configuration", encoding="utf-8")
                xprop_config = root / ("fox_xprop.txt" if selector == "F" else "cat_xprop.txt")
                xprop_config.write_text("first xprop configuration", encoding="utf-8")
                options = parse_args(["--simulator", "XRUN", "--coverage", "A", "--xprop", selector])
                options.covfile = str(coverage_config)
                rcfg = SimpleNamespace(proj_dir=str(root), regression_dir=str(root), deferred_messages=[])
                simulator = simmer.XceliumSimulator(options, rcfg, simmer.jinja2_env)
                simulator._xcelium_tool_identity = "test compiler"
                job = SimpleNamespace(name="tb",
                                      job_dir=str(root / "vcomp"),
                                      bench_dir=str(root),
                                      tb_options={},
                                      bazel_runfiles_main=str(runfiles),
                                      acquire_shared_runtime_lock=mock.Mock())
                # Configuration resolution must not depend on the caller's
                # current directory, which differs from the compile cwd.
                generated = simulator.generate_compile_options(job)
                cov_argv = shlex.split(generated["cov_opts"])
                self.assertEqual(str(coverage_config), cov_argv[cov_argv.index("-covfile") + 1])

                def fingerprint():
                    return compile_cache.compile_fingerprint(str(root), "compile fixture", str(root / "compile.f"),
                                                             **simulator.get_compile_fingerprint_inputs(job))

                baseline = fingerprint()
                for config in (coverage_config, xprop_config):
                    original = config.read_text(encoding="utf-8")
                    config.write_text("changed configuration", encoding="utf-8")
                    self.assertNotEqual(baseline, fingerprint())
                    config.write_text(original, encoding="utf-8")
                self.assertEqual(baseline, fingerprint())

    def test_vcs_failed_coverage_merge_does_not_reuse_prior_dashboard(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            report = root / "report"
            merged = root / "merged.vdb"
            report.mkdir()
            merged.mkdir()
            (report / "dashboard.txt").write_text("SCORE LINE COND\n99.00 99.00 99.00\n", encoding="utf-8")
            options = parse_args(["--simulator", "VCS", "--cm", "line"])
            simulator = simmer.VcsSimulator(options, SimpleNamespace(regression_dir=str(root)), simmer.jinja2_env)
            job = SimpleNamespace(name="tb",
                                  coverage_merge_script=str(root / "merge.sh"),
                                  coverage_report_dir=str(report),
                                  merged_coverage_dir=str(merged))
            completed = SimpleNamespace(returncode=1, stdout="", stderr="merge failed")
            with mock.patch("lib.simulators.vcs.run_bounded_process", return_value=completed):
                self.assertTrue(simulator.run_report_coverage_merge({"//bench:tb": job}))
            self.assertFalse(report.exists())
            self.assertFalse(merged.exists())
            # Even a partial report from the failed invocation is unavailable.
            report.mkdir()
            (report / "dashboard.txt").write_text("SCORE LINE COND\n99.00 99.00 99.00\n", encoding="utf-8")
            coverage = simulator.collect_coverage_data({"//bench:tb": job})
            self.assertIsNone(coverage["tb"]["total"])

    def test_vcs_compile_directory_remains_owned_until_regression_cleanup(self):
        for extra_args, shared in (([], False), (["--no-compile"], True), (["--no-compile",
                                                                            "--waves"], True), (["--recompile"], False),
                                   (["--no-compile",
                                     "--gui"], False), (["--no-compile",
                                                         "--dtl"], False), (["--no-compile", "--cm", "line"], False)):
            with self.subTest(extra_args=extra_args), tempfile.TemporaryDirectory() as root:
                args = ["--simulator", "VCS"] + extra_args
                options = parse_args(args)
                simulator = simmer.VcsSimulator(options, SimpleNamespace(regression_dir=root), simmer.jinja2_env)
                job = SimpleNamespace(name="tb",
                                      job_dir=os.path.join(root, "compile"),
                                      acquire_build_lease=mock.Mock(),
                                      acquire_shared_runtime_lock=mock.Mock(),
                                      release_shared_runtime_locks=mock.Mock())
                simulator.prepare_regression_runtime({"//bench:tb": job})
                job.acquire_build_lease.assert_called_once_with(shared=shared)
                paths = [call.args[0] for call in job.acquire_shared_runtime_lock.call_args_list]
                self.assertEqual(1 if options.cm else 0, len(paths))
                job.release_shared_runtime_locks.assert_not_called()
                simulator.cleanup_shared_runtime_artifacts({"//bench:tb": job})
                job.release_shared_runtime_locks.assert_called_once_with()

    def test_simulation_directory_name_bounds_overlong_utf8_component(self):
        suffix = "_report_rerun_20260808_120000_0123456789abcdef"
        test_name = "long_" + ("测" * 100)

        directory_name = simmer._format_simulation_directory_name("unit_tb", "VCS", test_name, 42, 1, suffix)
        other_name = simmer._format_simulation_directory_name("unit_tb", "VCS", test_name + "x", 42, 1, suffix)

        self.assertLessEqual(len(directory_name.encode("utf-8")), 255)
        self.assertTrue(directory_name.endswith(suffix))
        self.assertNotEqual(directory_name, other_name)
        self.assertEqual(
            directory_name,
            simmer._format_simulation_directory_name("unit_tb", "VCS", test_name, 42, 1, suffix),
        )

    def test_directory_suffix_is_normalized_and_rejects_traversal(self):
        self.assertEqual("_sdf_wc", parse_args(["--dir-suffix", "sdf_wc"]).dir_suffix)
        self.assertEqual("_sdf_wc", parse_args(["--dir-suffix", "_sdf_wc"]).dir_suffix)
        for unsafe_suffix in ("/../../../escape", r"..\..\escape", "../escape", "bad suffix", ".hidden"):
            with self.subTest(unsafe_suffix=unsafe_suffix), self.assertRaises(SystemExit):
                parse_args(["--dir-suffix", unsafe_suffix])

    def test_regression_child_path_rejects_traversal(self):
        with tempfile.TemporaryDirectory() as regression_dir:
            expected = os.path.realpath(os.path.join(regression_dir, "safe_run"))
            self.assertEqual(expected, simmer._contained_child_path(regression_dir, "safe_run"))
            for component in ("../escape", r"..\escape", ".", ".."):
                with self.subTest(component=component), self.assertRaises(ValueError):
                    simmer._contained_child_path(regression_dir, component)

    def test_bounded_component_retains_collision_suffix(self):
        component = simmer._bounded_filesystem_component("测" * 100, "__run_p1234_2")

        self.assertLessEqual(len(component.encode("utf-8")), 255)
        self.assertTrue(component.endswith("__run_p1234_2"))

    def test_simulator_statistics_are_parsed_independently(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            log_path = Path(temporary_dir) / "stdout.log"
            log_path.write_text(
                "Test Duration: 01:02:03\n"
                "unrelated output\n"
                "Average cycles/sec: 1.25e+06\n",
                encoding="utf-8",
            )
            test_job = simmer.TestJob.__new__(simmer.TestJob)
            test_job._log_path = str(log_path)

            self.assertEqual(("01:02:03", "1.25e+06"), test_job._get_stats_from_log_file())
            self.assertEqual(3723, test_job.net_time)

            log_path.write_text("Average cycles/sec: 1,250\n", encoding="utf-8")
            self.assertEqual((None, "1,250"), test_job._get_stats_from_log_file())

    def test_simulation_statistics_read_all_markers_once(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            log_path = Path(temporary_dir) / "stdout.log"
            log_path.write_bytes(b"ordinary output\xff\r\n"
                                 b"Test Duration: 00:00:01\r\nAverage cycles/sec: 1,234\r\n"
                                 b"%I:sim: Simulation duration: 2 seconds\r\n"
                                 b"prefix Test Duration: 01:02:03 Average cycles/sec: 2.5E+3\r\n"
                                 b"  %I:sim: Simulation duration: 24 seconds  \r\n"
                                 b"Test Duration: invalid\r\nAverage cycles/sec: invalid\r\n"
                                 b"%I:sim: Simulation duration: -1 seconds\r\n")
            test_job = simmer.TestJob.__new__(simmer.TestJob)
            test_job._log_path = str(log_path)

            with mock.patch("builtins.open", wraps=open) as read_log:
                self.assertEqual(("01:02:03", "2.5E+3", 24), test_job._read_simulation_statistics())
            read_log.assert_called_once()
            self.assertEqual(3723, test_job.net_time)

    def test_simulation_statistics_missing_markers_or_log(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            log_path = Path(temporary_dir) / "stdout.log"
            test_job = simmer.TestJob.__new__(simmer.TestJob)
            test_job._log_path = str(log_path)
            self.assertEqual((None, None, None), test_job._read_simulation_statistics())
            for content, expected in (
                ("ordinary output\n", (None, None, None)),
                ("%I:sim: Simulation duration: 0 seconds\n", (None, None, 0)),
                ("Average cycles/sec: 1,250\n", (None, "1,250", None)),
            ):
                with self.subTest(content=content):
                    log_path.write_text(content, encoding="utf-8")
                    self.assertEqual(expected, test_job._read_simulation_statistics())

    def test_missing_simulator_statistics_are_omitted(self):
        self.assertEqual(
            "(00:00:31 sim_time / 00:00:30 total_time)",
            simmer._format_time_stats(None, None, "00:00:31", "00:00:30"),
        )

    def test_active_run_snapshot_aggregates_multi_test_state(self):
        finished = mock.Mock(jobstatus=JobStatus.PASSED, job_start_time=datetime.datetime.now())
        active = mock.Mock(jobstatus=JobStatus.NOT_STARTED, job_start_time=datetime.datetime.now())
        queued = mock.Mock(jobstatus=JobStatus.NOT_STARTED, job_start_time=None)
        rcfg = SimpleNamespace(
            all_vcomp={"//tb:tb": ([SimpleNamespace(jobs=[finished, active, queued])], [])},
            options=SimpleNamespace(no_run=False),
        )
        manager = mock.Mock()
        manager.status_snapshot.return_value = {
            "paused": False,
            "queued": (queued, ),
            "launching": (),
            "active": (active, ),
            "finalizing": (),
            "done": (finished, ),
            "skipped": (),
        }
        vcomp = mock.Mock(log_path="/sim/tb/cmp.log")

        state = simmer._active_run_snapshot(rcfg, {"//tb:tb": vcomp}, manager, 3, "/sim/regression.log")

        self.assertEqual("RUNNING", state["status"])
        self.assertEqual(1, state["finished_tests"])
        self.assertEqual(1, state["active_tests"])
        self.assertEqual(1, state["queued_tests"])
        self.assertEqual("/sim/regression.log", state["regression_log"])
        self.assertIsNone(state["result_log"])

    def test_compile_reuse_miss_messages_name_the_selected_simulator(self):
        self.assertEqual(
            "Compile inputs changed (compile_inputs_sha256, compile_script_sha256)",
            simmer.describe_compile_reuse_miss(
                "Compile build fingerprint mismatch in /tmp/vcomp "
                "(changed: compile_inputs_sha256, compile_script_sha256). Recompile this testbench.",
                "XRUN",
            ),
        )
        self.assertEqual(
            "No reusable XRUN compile fingerprint exists",
            simmer.describe_compile_reuse_miss(
                "--no-compile requires /tmp/vcomp/.compile_fingerprint.json. Recompile this testbench first.",
                "XRUN",
            ),
        )
        self.assertEqual(
            "Reusable VCS compile artifacts are missing or incomplete",
            simmer.describe_compile_reuse_miss(
                "VCS --no-compile requires an existing elaborated executable at '/tmp/vcomp/simv'",
                "VCS",
            ),
        )

    def test_get_bazel_bin_fallback_runs_from_project_directory(self):
        completed = SimpleNamespace(returncode=0, stdout="/output/bazel-bin\n", stderr="")
        with mock.patch("simmer.os.path.isdir", return_value=False), \
             mock.patch("simmer.subprocess.run", return_value=completed) as run:
            self.assertEqual("/output/bazel-bin", simmer.get_bazel_bin("/repo"))

        run.assert_called_once_with(
            ["bazel", "info", "bazel-bin"],
            cwd="/repo",
            capture_output=True,
            text=True,
        )

    def test_scheduler_numeric_options_reject_invalid_values(self):
        for arguments in (
            ["--jobs", "0"],
            ["--quit-count", "0"],
            ["--idle-print-seconds", "-1"],
            ["--timeout", "-0.5"],
            ["--history", "0"],
        ):
            with self.subTest(arguments=arguments), self.assertRaises(SystemExit):
                parse_args(arguments)

        self.assertEqual(0, parse_args(["--timeout", "0"]).timeout)

    def test_default_scheduler_limit_uses_host_capacity_not_batch_allocation(self):
        options = SimpleNamespace(gui=False, jobs=None)
        rcfg = SimpleNamespace(
            all_vcomp={"//tb:tb": ([SimpleNamespace(target=100)], [])},
            log=mock.Mock(),
        )
        simulator = SimpleNamespace(get_scheduler_threads_per_test=lambda: 2)

        with mock.patch("simmer.os.cpu_count", return_value=16), \
             mock.patch("simmer.job_lib.detect_allocated_cpus") as detect_allocated_cpus:
            self.assertEqual(8, simmer.get_active_job_limit(options, rcfg, simulator))

        detect_allocated_cpus.assert_not_called()
        rcfg.log.info.assert_called_once_with(
            "Scheduler host CPU capacity: %d; threads per test: %d; parallel job limit: %d",
            16,
            2,
            8,
        )

    def test_history_persistence_failure_is_fatal(self):
        rcfg = SimpleNamespace(
            proj_dir="/repo",
            simmer_results_run={
                "run_id": "test",
                "tests": [{
                    "status": "PASSED"
                }]
            },
            log=_FatalLog(),
        )
        with mock.patch("simmer.simmer_results.save_run", side_effect=OSError("disk full")), \
             self.assertRaisesRegex(SystemExit, "Failed to write simmer results"):
            simmer.persist_simmer_results(rcfg)

    def test_interrupted_run_without_started_test_does_not_persist_history(self):
        with tempfile.TemporaryDirectory() as project_dir:
            run = {
                "planned_tests": 1,
                "tests": [],
                "compile": [],
                "launch_failures": [],
            }
            rcfg = SimpleNamespace(
                proj_dir=project_dir,
                simmer_results_run=run,
                log=mock.Mock(),
            )
            simulator = mock.Mock()

            with mock.patch("simmer.simmer_results.save_run") as save_run:
                simmer.finalize_interrupted_run(rcfg, simulator, {"//tb:tb": object()})

            simulator.cleanup_shared_runtime_artifacts.assert_called_once()
            self.assertEqual("FAILED", run["status"])
            self.assertIsNotNone(run["finished_at"])
            save_run.assert_not_called()

    def test_interrupted_history_persistence_failure_is_nonfatal(self):
        run = {
            "planned_tests": 1,
            "tests": [{
                "status": "INTERRUPTED"
            }],
            "compile": [],
            "launch_failures": [],
        }
        rcfg = SimpleNamespace(
            proj_dir="/repo",
            simmer_results_run=run,
            log=mock.Mock(),
        )

        with mock.patch("simmer.simmer_results.save_run", side_effect=ValueError("invalid history")):
            simmer.finalize_interrupted_run(rcfg, mock.Mock(), {})

        self.assertEqual("FAILED", run["status"])
        rcfg.log.error.assert_called_once_with("Failed to write interrupted simmer results: %s", mock.ANY)
        messages = "\n".join(str(call) for call in rcfg.log.info.call_args_list)
        self.assertIn("Interrupted run summary", messages)
        self.assertIn("SIGINT", messages)

    def test_interrupted_run_skips_cleanup_until_every_job_stops(self):
        rcfg = SimpleNamespace(simmer_results_run=None, log=mock.Mock())
        simulator = mock.Mock()

        simmer.finalize_interrupted_run(rcfg, simulator, {}, cleanup_shared_runtime=False)

        simulator.cleanup_shared_runtime_artifacts.assert_not_called()
        rcfg.log.warning.assert_called_once()

    def test_interrupted_active_test_is_not_reported_as_skipped(self):
        run = {
            "planned_tests": 2,
            "tests": [],
            "compile": [],
            "launch_failures": [],
        }
        rcfg = SimpleNamespace(
            proj_dir="/repo",
            simmer_results_run=run,
            options=SimpleNamespace(waves=None),
            log=mock.Mock(),
        )
        vcomper = SimpleNamespace(
            name="tb",
            bazel_vcomp_target="//tb:tb",
            job_dir="/compile",
            log_path="/compile/cmp.log",
        )
        test_job = simmer.TestJob.__new__(simmer.TestJob)
        test_job.rcfg = rcfg
        test_job.vcomper = vcomper
        test_job.name = "test"
        test_job.target = "//tb:test"
        test_job.iteration = 1
        test_job.seed = 7
        test_job.job_dir = "/sim"
        test_job._log_path = "/sim/stdout.log"
        test_job.job_start_time = datetime.datetime.now() - datetime.timedelta(seconds=2)
        test_job.job_stop_time = datetime.datetime.now()
        test_job.error_message = None
        test_job._jobstatus = simmer.JobStatus.NOT_STARTED
        manager = SimpleNamespace(interrupted_jobs=(test_job, ))

        with mock.patch("simmer.simmer_results.save_run"):
            simmer.finalize_interrupted_run(rcfg, mock.Mock(), {}, jm=manager)

        self.assertEqual("INTERRUPTED", run["tests"][0]["status"])
        self.assertEqual(1, run["summary"]["interrupted"])
        self.assertEqual(1, run["summary"]["skipped"])

    def test_interrupted_compile_without_started_test_is_not_persisted(self):
        run = {
            "planned_tests": 1,
            "tests": [],
            "compile": [],
            "launch_failures": [],
        }
        rcfg = SimpleNamespace(
            proj_dir="/repo",
            simmer_results_run=run,
            log=mock.Mock(),
        )
        vcomp = simmer.VCompJob.__new__(simmer.VCompJob)
        vcomp.name = "tb"
        vcomp.bazel_vcomp_target = "//tb:tb"
        vcomp.job_dir = "/compile"
        vcomp.log_path = "/compile/cmp.log"
        vcomp.job_start_time = None
        vcomp.job_stop_time = None
        vcomp._jobstatus = simmer.JobStatus.NOT_STARTED
        manager = SimpleNamespace(interrupted_jobs=(vcomp, ))

        with mock.patch("simmer.simmer_results.save_run") as save_run:
            simmer.finalize_interrupted_run(rcfg, mock.Mock(), {"//tb:tb": vcomp}, jm=manager)

        self.assertEqual("INTERRUPTED", run["compile"][0]["status"])
        save_run.assert_not_called()
        messages = "\n".join(str(call) for call in rcfg.log.info.call_args_list)
        self.assertIn("compile details", messages)
        self.assertIn("/compile/cmp.log", messages)

        rcfg.simmer_results_run = None
        with mock.patch("simmer.simmer_results.save_run") as save_run:
            simmer.finalize_interrupted_run(rcfg, mock.Mock(), {"//tb:tb": vcomp}, jm=manager, reason="SIGTERM")
        save_run.assert_not_called()
        self.assertIsNone(rcfg.simmer_results_run)
        messages = "\n".join(str(call) for call in rcfg.log.info.call_args_list)
        self.assertIn("SIGTERM", messages)

    def test_interrupt_cleanup_temporarily_ignores_sigint_and_sigterm(self):
        previous_sigint = object()
        previous_sigterm = object()
        with mock.patch("simmer.signal.signal", side_effect=[previous_sigint, previous_sigterm, None,
                                                             None]) as set_handler:
            with simmer._IgnoreAdditionalInterrupts():
                pass

        self.assertEqual(
            [
                mock.call(simmer.signal.SIGINT, simmer.signal.SIG_IGN),
                mock.call(simmer.signal.SIGTERM, simmer.signal.SIG_IGN),
                mock.call(simmer.signal.SIGINT, previous_sigint),
                mock.call(simmer.signal.SIGTERM, previous_sigterm),
            ],
            set_handler.call_args_list,
        )

    def test_post_processing_interrupt_cleans_once_and_persists_failed_history(self):
        phases = ("waiting", "backend", "coverage", "report", "cleanup", "history")
        for interrupted_phase, signum in ((phase, sig) for phase in phases for sig in (signal.SIGINT, signal.SIGTERM)):
            with self.subTest(interrupted_phase=interrupted_phase,
                              signum=signum), tempfile.TemporaryDirectory() as project_dir:
                interruption = KeyboardInterrupt() if signum == signal.SIGINT else simmer._TerminationRequested(signum)
                run = {
                    "planned_tests": 1,
                    "tests": [{
                        "status": "PASSED"
                    }],
                    "compile": [],
                    "launch_failures": [],
                }
                options = SimpleNamespace(
                    category_cfg=None,
                    gui=False,
                    idle_print_seconds=60,
                    no_bazel=False,
                    no_compile=False,
                    no_run=False,
                    python_seed=None,
                    quit_count=1,
                    report=interrupted_phase in ("coverage", "report"),
                    report_dir=None,
                    seed=None,
                    simmer_argv=["simmer"],
                )
                rcfg = SimpleNamespace(
                    all_vcomp={},
                    deferred_messages=[],
                    log=mock.Mock(warn_count=0, error_count=0, handlers=[]),
                    proj_dir=project_dir,
                    regression_dir=project_dir,
                )
                rcfg._profile_step = mock.Mock(return_value=False)
                simulator = mock.Mock()
                simulator.get_name.return_value = "VCS"
                simulator.uses_dynamic_test_plan.return_value = False
                simulator.create_regression_jobs.return_value = []
                simulator.finalize_regression_workflow.return_value = False
                simulator.coverage_enabled.return_value = interrupted_phase == "coverage"
                manager = mock.Mock(shutdown_incomplete=False, interrupted_jobs=())
                report = mock.Mock()
                lifecycle_events = []
                manager.flush_output_streams.side_effect = lambda: lifecycle_events.append("flush")

                def cleanup_shared_runtime(_vcomp_jobs):
                    lifecycle_events.append("cleanup")
                    if interrupted_phase == "cleanup":
                        raise interruption

                simulator.cleanup_shared_runtime_artifacts.side_effect = cleanup_shared_runtime

                if interrupted_phase == "waiting":
                    manager.wait.side_effect = interruption
                elif interrupted_phase == "backend":
                    simulator.finalize_regression_workflow.side_effect = interruption
                elif interrupted_phase == "coverage":
                    rcfg._profile_step.side_effect = interruption
                elif interrupted_phase == "report":
                    report.prepare.side_effect = interruption

                with mock.patch("simmer.os.uname", return_value=("", "test-host"), create=True), \
                     mock.patch("simmer.log", rcfg.log), \
                     mock.patch("simmer.resolve_run_simulator"), \
                     mock.patch("simmer.get_simulator", return_value=simulator), \
                     mock.patch("simmer.get_active_job_limit", return_value=1), \
                     mock.patch("simmer.job_lib.JobManager", return_value=manager), \
                     mock.patch("simmer.rv_utils.print_summary", return_value="/tmp/regression.log"), \
                     mock.patch("simmer.rv_utils.get_report_header", return_value={"project_name": "unit"}), \
                     mock.patch("simmer.rv_utils.print_simmer_profile"), \
                     mock.patch("simmer.regression_report.RegressionReport", return_value=report), \
                     mock.patch("simmer.simmer_results.create_run", return_value=run), \
                     mock.patch("simmer.simmer_results.save_run") as save_run, \
                     mock.patch("simmer._prompt_interrupt_action", return_value="stop") as prompt, \
                     mock.patch("simmer._IgnoreAdditionalInterrupts", return_value=mock.MagicMock()), \
                     self.assertRaises(SystemExit) as raised:
                    save_calls = []

                    def save_results(*_args):
                        save_calls.append(True)
                        if interrupted_phase == "history" and len(save_calls) == 1:
                            raise interruption
                        lifecycle_events.append("save")

                    save_run.side_effect = save_results
                    simmer.main(rcfg, options)

                self.assertEqual(128 + signum, raised.exception.code)
                simulator.cleanup_shared_runtime_artifacts.assert_called_once_with({})
                if interrupted_phase == "waiting":
                    manager.kill.assert_called_once_with()
                else:
                    manager.kill.assert_not_called()
                    self.assertLess(lifecycle_events.index("flush"), lifecycle_events.index("save"))
                manager.flush_output_streams.assert_called_once_with()
                if interrupted_phase not in ("cleanup", "waiting", "history"):
                    self.assertLess(lifecycle_events.index("flush"), lifecycle_events.index("cleanup"))
                if signum == signal.SIGTERM:
                    prompt.assert_not_called()
                messages = "\n".join(str(call) for call in rcfg.log.info.call_args_list)
                self.assertIn(signal.Signals(signum).name, messages)
                self.assertEqual("FAILED", run["status"])
                self.assertEqual(2 if interrupted_phase == "history" else 1, save_run.call_count)
                save_run.assert_called_with(project_dir, run)

    def test_sigterm_handler_raises_distinct_stop_request_and_restores_handler(self):
        previous = signal.getsignal(signal.SIGTERM)
        with self.assertRaises(simmer._TerminationRequested) as raised:
            with simmer._HandleTermination():
                handler = signal.getsignal(signal.SIGTERM)
                handler(signal.SIGTERM, None)
        self.assertEqual(signal.SIGTERM, raised.exception.signum)
        self.assertIs(previous, signal.getsignal(signal.SIGTERM))

    def test_startup_interrupt_reports_snapshot_and_closes_active_state(self):
        for signum in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signum=signum):
                interruption = KeyboardInterrupt() if signum == signal.SIGINT else simmer._TerminationRequested(signum)
                options = SimpleNamespace(discovery_only=False, proj_dir="/repo", simmer_argv=["simmer"])
                logger = mock.Mock()
                active = mock.Mock()
                with mock.patch("simmer.regression.RegressionConfig", side_effect=interruption), \
                     mock.patch("simmer.simmer_state.ActiveRun", return_value=active), \
                     self.assertRaises(SystemExit) as raised:
                    simmer._run_regression_cli(options, logger)
                self.assertEqual(128 + signum, raised.exception.code)
                active.close.assert_called_once_with()
                messages = "\n".join(str(call) for call in logger.info.call_args_list)
                self.assertIn(signal.Signals(signum).name, messages)
                self.assertIn("discovery/startup", messages)

    @unittest.skipUnless(os.name == "posix", "POSIX subprocess signal delivery")
    def test_real_cli_signals_print_after_cleanup_and_preserve_wave_paths(self):
        cases = [(sig, flags) for sig in (signal.SIGINT, signal.SIGTERM)
                 for flags in ((), ('--simmer-profile', ), ('--vcs-profile', ), ('--simmer-profile', '--vcs-profile'))]
        for signum, flags in cases:
            with self.subTest(signum=signum, flags=flags), tempfile.TemporaryDirectory() as project_dir:
                project = Path(project_dir)
                environment = os.environ.copy()
                environment["PYTHONPATH"] = os.pathsep.join(sys.path)
                process = subprocess.Popen(
                    [sys.executable,
                     str(REPO_ROOT / "tests" / "simmer_interrupt_probe.py"),
                     str(project), *flags],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    start_new_session=True,
                    env=environment,
                )
                try:
                    deadline = time.monotonic() + 10
                    while not (project / "ready").exists() and process.poll() is None and time.monotonic() < deadline:
                        time.sleep(0.02)
                    if not (project / "ready").exists():
                        if process.poll() is None:
                            process.kill()
                        output, _ = process.communicate(timeout=5)
                        self.fail("probe did not reach scheduler wait:\n" + output)
                    process.send_signal(signum)
                    output, _ = process.communicate(timeout=10)
                    self.assertEqual(128 + signum, process.returncode, output)
                    self.assertIn("KILL_JOBS", output)
                    self.assertIn("CLEANUP_DONE", output)
                    self.assertIn("ACTIVE_STATE_CLOSED", output)
                    self.assertIn(signal.Signals(signum).name, output)
                    self.assertIn(str(project / "stdout.log"), output)
                    self.assertIn(str(project / "run_waves.sh"), output)
                    self.assertLess(output.index("CLEANUP_DONE"), output.index(str(project / "run_waves.sh")))
                    self.assertEqual("partial wave data", (project / "waves.fsdb").read_text(encoding="utf-8"))
                    self.assertNotIn("Select [s]", output)
                    self.assertNotIn("Traceback", output)
                    self.assertEqual(int('--simmer-profile' in flags), output.count('Simmer Profile'), output)
                    self.assertEqual(int('--vcs-profile' in flags), output.count('VCS Profile'), output)
                    if '--simmer-profile' in flags:
                        self.assertIn('partial elapsed times', output)
                        self.assertIn('discovery', output)
                        self.assertIn('INTERRUPTED', output)
                    if '--vcs-profile' in flags:
                        self.assertIn(str(project / 'cmp.log'), output)
                        self.assertIn('PC_SHARED', output)
                    history = simmer.simmer_results.load_store(project_dir)["last_run"]
                    self.assertEqual(1, history["summary"]["interrupted"])
                    self.assertEqual(1, history["summary"]["passed"])
                    self.assertEqual(1, history["summary"]["failed"])
                    self.assertEqual(1, history["summary"]["skipped"])
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.communicate(timeout=5)

    def test_noninteractive_interrupt_stops_without_prompting(self):
        rcfg = SimpleNamespace(log=mock.Mock(handlers=[]))
        manager = mock.Mock()

        action = simmer._prompt_interrupt_action(
            rcfg,
            manager,
            input_fn=mock.Mock(side_effect=AssertionError("prompted")),
            interactive=False,
        )

        self.assertEqual("stop", action)
        manager.flush_output_streams.assert_called_once_with()

    def test_interrupt_menu_can_show_status_and_continue(self):
        rcfg = SimpleNamespace(log=mock.Mock(handlers=[]))
        manager = mock.Mock()
        manager.status_snapshot.return_value = {
            "paused": False,
            "queued": (),
            "launching": (),
            "active": (),
            "finalizing": (),
            "done": (),
            "skipped": (),
        }
        choices = iter(["status", "continue"])

        action = simmer._prompt_interrupt_action(rcfg, manager, input_fn=lambda _: next(choices), interactive=True)

        self.assertEqual("continue", action)
        manager.status_snapshot.assert_called_once_with()
        manager.pause.assert_not_called()

    def test_interrupt_menu_pauses_and_resumes_jobs(self):
        rcfg = SimpleNamespace(log=mock.Mock(handlers=[]))
        manager = mock.Mock()
        manager.pause.return_value = 2
        manager.resume.return_value = 2
        manager.status_snapshot.return_value = {
            "paused": True,
            "queued": (object(), ),
            "launching": (),
            "active": (),
            "finalizing": (),
            "done": (),
            "skipped": (),
        }
        choices = iter(["pause", "resume"])

        action = simmer._prompt_interrupt_action(rcfg, manager, input_fn=lambda _: next(choices), interactive=True)

        self.assertEqual("continue", action)
        manager.pause.assert_called_once_with()
        manager.resume.assert_called_once_with()

    def test_wait_for_jobs_retries_after_continue(self):
        rcfg = SimpleNamespace(log=mock.Mock(handlers=[]))
        manager = mock.Mock()
        manager.wait.side_effect = [KeyboardInterrupt, None]

        with mock.patch("simmer._prompt_interrupt_action", return_value="continue") as prompt:
            simmer._wait_for_jobs(manager, rcfg)

        self.assertEqual(2, manager.wait.call_count)
        prompt.assert_called_once_with(rcfg, manager)

    def test_wait_for_jobs_reraises_after_stop(self):
        rcfg = SimpleNamespace(log=mock.Mock(handlers=[]))
        manager = mock.Mock()
        manager.wait.side_effect = KeyboardInterrupt

        with mock.patch("simmer._prompt_interrupt_action", return_value="stop"), self.assertRaises(KeyboardInterrupt):
            simmer._wait_for_jobs(manager, rcfg)

    def test_launching_test_without_log_path_is_persisted_as_interrupted(self):
        run = {
            "planned_tests": 1,
            "tests": [],
            "compile": [],
            "launch_failures": [],
        }
        rcfg = SimpleNamespace(
            proj_dir="/repo",
            simmer_results_run=run,
            options=SimpleNamespace(waves=None),
            log=mock.Mock(),
        )
        vcomper = SimpleNamespace(
            name="tb",
            bazel_vcomp_target="//tb:tb",
            job_dir="/compile",
            log_path="/compile/cmp.log",
        )
        test_job = simmer.TestJob.__new__(simmer.TestJob)
        test_job.rcfg = rcfg
        test_job.vcomper = vcomper
        test_job.name = "test"
        test_job.target = "//tb:test"
        test_job.iteration = 1
        test_job.job_dir = None
        test_job._log_path = None
        test_job.job_start_time = datetime.datetime.now() - datetime.timedelta(seconds=2)
        test_job.job_stop_time = datetime.datetime.now()
        test_job.error_message = None
        test_job._jobstatus = simmer.JobStatus.NOT_STARTED
        manager = SimpleNamespace(interrupted_jobs=(test_job, ))

        with mock.patch("simmer.simmer_results.save_run"):
            simmer.finalize_interrupted_run(rcfg, mock.Mock(), {}, jm=manager)

        self.assertEqual("INTERRUPTED", run["tests"][0]["status"])
        self.assertIsNone(run["tests"][0]["stdout_log"])

    def test_rerun_removes_stale_wave_artifact_and_viewer_script(self):
        with tempfile.TemporaryDirectory() as job_dir:
            wave_path = Path(job_dir) / "waves.fsdb"
            wave_path.write_text("stale", encoding="utf-8")
            viewer = Path(job_dir) / "run_waves.sh"
            viewer.write_text("stale", encoding="utf-8")
            test_job = simmer.TestJob.__new__(simmer.TestJob)
            test_job.job_dir = job_dir
            test_job.simulator = SimpleNamespace(get_wave_artifact_path=lambda *_args: str(wave_path))

            test_job._remove_stale_wave_artifacts("fsdb")

            self.assertFalse(wave_path.exists())
            self.assertFalse(viewer.exists())

    def test_wave_viewer_exists_before_simulation_and_survives_interrupt(self):
        formats = (("VCS", "fsdb"), ("XRUN", "vwdb"), ("XRUN", "shm"), ("XRUN", "vcd"), ("VCS", None), ("XRUN", None))
        for backend, wave_type, partial in ((b, w, p) for b, w in formats for p in (False, True)):
            with self.subTest(backend=backend, wave_type=wave_type,
                              partial=partial), tempfile.TemporaryDirectory() as root:
                args = ["--simulator", backend]
                if wave_type:
                    args.extend(["--waves", "--wave-type", wave_type])
                options = parse_args(args)
                run = {"planned_tests": 1, "tests": [], "compile": [], "launch_failures": []}
                rcfg = SimpleNamespace(options=options,
                                       proj_dir=root,
                                       regression_dir=root,
                                       simmer_results_run=run,
                                       log=mock.Mock(),
                                       tidy=False)
                vcomp = simmer.job_lib.Job(rcfg, "tb")
                vcomp.bazel_vcomp_target = "//tb:tb"
                vcomp.job_dir = root
                vcomp.log_path = str(Path(root) / "cmp.log")
                vcomp.bazel_runfiles_main = str(Path(root) / "runfiles")
                Path(vcomp.bazel_runfiles_main).mkdir()
                vcomp.bazel_runtime_args = str(Path(vcomp.bazel_runfiles_main) / "runtime_args.f")
                Path(vcomp.bazel_runtime_args).touch()
                runtime = normalize_test_runtime_options({"simulator": backend, "uvm_testname": "test"})
                simulator_type = simmer.VcsSimulator if backend == "VCS" else simmer.XceliumSimulator
                simulator = simulator_type(options, rcfg, simmer.jinja2_env)
                job = simmer.TestJob(rcfg,
                                     "//tb:test",
                                     vcomp,
                                     SimpleNamespace(jobs=[]),
                                     SimpleNamespace(dynamic_args=lambda _: runtime),
                                     simulator,
                                     iteration=1,
                                     planned_seed=7)
                job_dir = str(Path(root) / "test dir")
                # Match a real invocation from its project directory, including
                # Windows CI where the checkout and temp directory use different drives.
                with contextlib.chdir(root), \
                     mock.patch.object(job, "_claim_run_directory", return_value=("test", job_dir)), \
                     mock.patch("simmer.replace_symlink"), mock.patch("simmer.log", rcfg.log), \
                     mock.patch("subprocess.Popen") as launch:
                    job.pre_run()
                launch.assert_not_called()
                viewer = Path(job_dir) / "run_waves.sh"
                if wave_type is None:
                    self.assertFalse(viewer.exists())
                    self.assertIsNone(job.run_wave_script_path)
                    self.assertIsNone(job.wave_artifact_path)
                    continue
                self.assertTrue(viewer.is_file(), "viewer must exist before the simulator starts")
                if os.name == "posix":
                    self.assertTrue(viewer.stat().st_mode & 0o111)
                original_script = viewer.read_text(encoding="utf-8")
                artifact = Path(simulator.get_wave_artifact_path(job_dir, wave_type))
                self.assertFalse(artifact.exists())
                if partial:
                    if wave_type == "shm":
                        artifact.mkdir()
                    else:
                        artifact.write_text("partial waveform", encoding="utf-8")
                job.cancel()
                with mock.patch("simmer.simmer_results.save_run"):
                    simmer.finalize_interrupted_run(rcfg, simulator, {}, jm=SimpleNamespace(interrupted_jobs=(job, )))
                self.assertEqual(original_script, viewer.read_text(encoding="utf-8"))
                record = run["tests"][0]
                self.assertEqual("INTERRUPTED", record["status"])
                self.assertEqual(str(viewer), record["waves"]["run_script"])
                self.assertEqual(str(artifact), record["waves"]["path"])
                self.assertEqual(partial, record["waves"]["exists"])

    def test_missing_requested_wave_artifact_fails_test_and_preserves_prepared_viewer(self):
        with tempfile.TemporaryDirectory() as job_dir:
            log_path = Path(job_dir) / "stdout.log"
            log_path.write_text("simulation completed\n", encoding="utf-8")
            missing_wave = Path(job_dir) / "waves.fsdb"
            viewer = Path(job_dir) / "run_waves.sh"
            viewer.write_text("prepared viewer\n", encoding="utf-8")
            options = SimpleNamespace(waves=[], wave_type="fsdb")
            rcfg = SimpleNamespace(
                log=mock.Mock(),
                options=options,
                simmer_results_run={},
                table_format=lambda *_args, **_kwargs: "result",
                tidy=False,
            )
            simulator = mock.Mock()
            simulator.get_wave_artifact_path.return_value = str(missing_wave)
            simulator.should_spawn_test_job.return_value = False
            test_job = simmer.TestJob.__new__(simmer.TestJob)
            test_job._jobstatus = simmer.JobStatus.NOT_STARTED
            test_job._log_path = str(log_path)
            test_job.error_message = None
            test_job.iteration = 1
            test_job.job_dir = job_dir
            test_job.run_wave_script_path = str(viewer)
            test_job.wave_artifact_path = str(missing_wave)
            test_job.job_lib = SimpleNamespace(returncode=0, manager=mock.Mock())
            test_job.job_start_time = datetime.datetime.now()
            test_job.job_stop_time = None
            test_job.log = rcfg.log
            test_job.name = "test"
            test_job.rcfg = rcfg
            test_job.simulator = simulator
            test_job.vcomper = SimpleNamespace(name="tb")

            with mock.patch("simmer.log", rcfg.log), \
                 mock.patch("simmer.simmer_results.record_test_job") as record_job, \
                 mock.patch.object(test_job, "_read_simulation_statistics", wraps=test_job._read_simulation_statistics) as statistics, \
                 mock.patch("simmer.sim_artifacts.write_executable_script") as write_viewer:
                test_job.post_run()

            statistics.assert_called_once_with()
            self.assertEqual(simmer.JobStatus.FAILED, test_job.jobstatus)
            self.assertIn(str(missing_wave), test_job.error_message)
            simulator.cleanup_test_coverage.assert_called_once_with(test_job)
            simulator.get_wave_view_command.assert_not_called()
            write_viewer.assert_not_called()
            self.assertEqual("prepared viewer\n", viewer.read_text(encoding="utf-8"))
            self.assertEqual(str(viewer), record_job.call_args.kwargs["waves_script"])

    def test_shared_runtime_lock_reuses_canonical_path(self):
        job = simmer.VCompJob.__new__(simmer.VCompJob)
        job._shared_runtime_locks = {}
        job._cancel_event = threading.Event()
        with tempfile.TemporaryDirectory() as root, \
             mock.patch("simmer.compile_cache.CompileDirectoryLock") as lock, mock.patch("simmer.log", mock.Mock()):
            job.rcfg = SimpleNamespace(proj_dir=root)
            path = os.path.join(root, "coverage")
            job.acquire_shared_runtime_lock(path)
            job.acquire_shared_runtime_lock(os.path.normcase(os.path.realpath(path)))
            self.assertEqual(1, lock.call_count)
            job.release_shared_runtime_locks()
            lock.return_value.release.assert_called_once_with()

    @unittest.skipUnless(os.name == "posix", "POSIX advisory-lock behavior")
    def test_shared_runtime_lock_serializes_identical_regressions(self):
        first = simmer.VCompJob.__new__(simmer.VCompJob)
        first._shared_runtime_locks = {}
        first._cancel_event = threading.Event()
        second = simmer.VCompJob.__new__(simmer.VCompJob)
        second._shared_runtime_locks = {}
        second._cancel_event = threading.Event()
        acquired = threading.Event()
        errors = []

        with tempfile.TemporaryDirectory() as root_dir, mock.patch("simmer.log", mock.Mock()):
            first.rcfg = SimpleNamespace(proj_dir=root_dir)
            second.rcfg = SimpleNamespace(proj_dir=root_dir)
            coverage_dir = os.path.join(root_dir, "tb__COV_WORK")
            first.acquire_shared_runtime_lock(coverage_dir)

            def acquire_second():
                try:
                    second.acquire_shared_runtime_lock(coverage_dir)
                    acquired.set()
                except Exception as exc:
                    errors.append(exc)

            waiter = threading.Thread(target=acquire_second)
            waiter.start()
            self.assertFalse(acquired.wait(0.1))
            first.release_shared_runtime_locks()
            self.assertTrue(acquired.wait(1.0))
            waiter.join(1.0)
            second.release_shared_runtime_locks()

        self.assertFalse(errors)

    @unittest.skipUnless(os.name == "posix", "POSIX advisory-lock behavior")
    def test_vcs_recompile_waits_after_first_compile_lock_is_released(self):
        with tempfile.TemporaryDirectory() as root, mock.patch("simmer.log", mock.Mock()):
            options = parse_args(["--simulator", "VCS"])
            rcfg = SimpleNamespace(proj_dir=root, regression_dir=root, options=options)
            simulator = simmer.VcsSimulator(options, rcfg, simmer.jinja2_env)
            jobs = []
            for _ in range(2):
                job = simmer.VCompJob.__new__(simmer.VCompJob)
                job.name = "tb"
                job.job_dir = os.path.join(root, "compile")
                job.rcfg = rcfg
                job._compile_lock = None
                job._shared_runtime_locks = {}
                job._cancel_event = threading.Event()
                jobs.append(job)
            first, second = jobs
            simulator.prepare_regression_runtime({"//bench:tb": first})
            first._acquire_compile_lock()
            os.makedirs(first.job_dir)
            executable = Path(first.job_dir) / "simv"
            executable.write_text("first compilation", encoding="utf-8")
            first._release_compile_lock()
            rebuilt = threading.Event()
            errors = []

            def recompile():
                try:
                    simulator.prepare_regression_runtime({"//bench:tb": second})
                    second._acquire_compile_lock()
                    executable.write_text("second compilation", encoding="utf-8")
                    rebuilt.set()
                except Exception as exc:
                    errors.append(exc)
                finally:
                    second._release_compile_lock()
                    second.release_shared_runtime_locks()

            waiter = threading.Thread(target=recompile)
            waiter.start()
            try:
                self.assertFalse(rebuilt.wait(0.15))
                self.assertEqual("first compilation", executable.read_text(encoding="utf-8"))
            finally:
                simulator.cleanup_shared_runtime_artifacts({"//bench:tb": first})
            self.assertTrue(rebuilt.wait(2.0))
            waiter.join(2.0)
            self.assertFalse(waiter.is_alive())
            self.assertFalse(errors)
            self.assertEqual("second compilation", executable.read_text(encoding="utf-8"))

    @unittest.skipUnless(os.name == "posix", "POSIX advisory-lock behavior")
    def test_symlink_lock_wait_stops_after_cancellation(self):
        with tempfile.TemporaryDirectory() as result_dir:
            link_path = os.path.join(result_dir, ".last_sim")
            cancel_path = os.path.join(result_dir, "cancel")
            waiting_path = os.path.join(result_dir, "waiting")
            holder = compile_cache.CompileDirectoryLock(simmer._symlink_lock_path(link_path))
            self.assertTrue(holder.acquire(blocking=False))
            probe = ("import os, sys\n"
                     "from simmer import replace_symlink\n"
                     "from lib.job_lib import JobCancelledError\n"
                     "def cancel_check():\n"
                     "    open(sys.argv[3], 'a').close()\n"
                     "    if os.path.exists(sys.argv[2]):\n"
                     "        raise JobCancelledError('cancelled')\n"
                     "try:\n"
                     "    replace_symlink(sys.argv[1], 'target', cancel_check=cancel_check)\n"
                     "except JobCancelledError:\n"
                     "    sys.exit(3)\n")
            environment = os.environ.copy()
            environment["PYTHONPATH"] = os.pathsep.join(
                [str(BIN_DIR), str(REPO_ROOT), environment.get("PYTHONPATH", "")])
            try:
                waiter = subprocess.Popen(
                    [sys.executable, "-c", probe, link_path, cancel_path, waiting_path],
                    env=environment,
                )
                deadline = time.monotonic() + 5.0
                while not os.path.exists(waiting_path) and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(os.path.exists(waiting_path), "subprocess did not start waiting for the lock")
                self.assertIsNone(waiter.poll())
                Path(cancel_path).touch()
                self.assertEqual(3, waiter.wait(timeout=2.0))
            finally:
                holder.release()

            self.assertFalse(os.path.lexists(link_path))

    @unittest.skipUnless(os.name == "posix", "POSIX advisory-lock behavior")
    def test_live_run_directory_collision_gets_suffix_and_releases(self):
        with tempfile.TemporaryDirectory() as result_dir:
            rcfg = SimpleNamespace(regression_dir=result_dir)
            first = simmer.TestJob.__new__(simmer.TestJob)
            first.rcfg = rcfg
            first.log = mock.Mock()
            first._run_directory_lock = None
            second = simmer.TestJob.__new__(simmer.TestJob)
            second.rcfg = rcfg
            second.log = mock.Mock()
            second._run_directory_lock = None
            third = simmer.TestJob.__new__(simmer.TestJob)
            third.rcfg = rcfg
            third.log = mock.Mock()
            third._run_directory_lock = None

            first_name, _ = first._claim_run_directory("tb__VCS__test__7")
            second_name, _ = second._claim_run_directory("tb__VCS__test__7")
            self.assertEqual("tb__VCS__test__7", first_name)
            self.assertRegex(second_name, r"^tb__VCS__test__7__run_p\d+$")

            first._release_run_directory_lock()
            third_name, _ = third._claim_run_directory("tb__VCS__test__7")
            self.assertEqual("tb__VCS__test__7", third_name)

            second._release_run_directory_lock()
            third._release_run_directory_lock()

    @unittest.skipUnless(os.name == "posix", "POSIX advisory-lock behavior")
    def test_compile_lock_wait_stops_after_cancellation(self):
        with tempfile.TemporaryDirectory() as result_dir:
            job_dir = os.path.join(result_dir, "tb__VCS_VCOMP")
            holder = compile_cache.CompileDirectoryLock(job_dir + ".compile.lock")
            self.assertTrue(holder.acquire(blocking=False))
            job = simmer.VCompJob.__new__(simmer.VCompJob)
            job.job_dir = job_dir
            job._compile_lock = None
            job._cancel_event = threading.Event()
            job.bazel_vcomp_target = "//tb:tb"
            job.name = "tb"
            job.simulator = SimpleNamespace(get_name=lambda: "vcs")
            errors = []
            previous_log = simmer.log
            simmer.log = mock.Mock()

            def acquire():
                try:
                    job._acquire_compile_lock()
                except Exception as exc:
                    errors.append(exc)

            waiter = threading.Thread(target=acquire)
            try:
                waiter.start()
                while job._compile_lock is None:
                    waiter.join(0.01)
                job.request_cancel()
                waiter.join(1.0)
            finally:
                holder.release()
                job._release_compile_lock()
                simmer.log = previous_log

            self.assertFalse(waiter.is_alive())
            self.assertEqual(1, len(errors))
            self.assertIsInstance(errors[0], JobCancelledError)

    @unittest.skipUnless(os.name == "posix", "POSIX atomic-symlink behavior")
    def test_shared_symlink_updates_are_atomic_and_cleanup_is_target_aware(self):
        with tempfile.TemporaryDirectory() as result_dir:
            link_path = os.path.join(result_dir, ".last_sim")
            context = multiprocessing.get_context("fork")
            start = context.Event()
            result_queue = context.Queue()
            processes = [
                context.Process(
                    target=_replace_symlink_in_process,
                    args=(link_path, target, start, result_queue),
                ) for target in ("first", "second")
            ]
            for process in processes:
                process.start()
            start.set()
            for process in processes:
                process.join(5.0)

            self.assertEqual([0, 0], [process.exitcode for process in processes])
            self.assertEqual([None, None], sorted([result_queue.get(timeout=1.0) for _ in processes], key=str))
            final_target = os.readlink(link_path)
            self.assertIn(final_target, ("first", "second"))
            self.assertFalse(os.path.exists(link_path + ".lock"))
            self.assertTrue(os.path.isfile(simmer._symlink_lock_path(link_path)))
            other_target = "second" if final_target == "first" else "first"
            self.assertFalse(simmer.remove_symlink_if_target(link_path, other_target))
            self.assertTrue(os.path.lexists(link_path))
            self.assertTrue(simmer.remove_symlink_if_target(link_path, final_target))
            self.assertFalse(os.path.lexists(link_path))

            job_link_path = os.path.join(result_dir, "job", ".vcomp")
            os.makedirs(os.path.dirname(job_link_path))
            simmer.replace_symlink(job_link_path, "../compile")
            self.assertFalse(os.path.exists(job_link_path + ".lock"))
            self.assertTrue(os.path.isfile(simmer._symlink_lock_path(job_link_path)))


class VcsSimprofileAndFgpTest(unittest.TestCase):

    def _validated(self, argv):
        from bin.args_parser import parse_args
        from lib.simulators.vcs_options import validate_vcs_runtime_options

        options = parse_args(argv)
        parser = SimpleNamespace(error=mock.Mock(side_effect=ValueError))
        validate_vcs_runtime_options(options, parser)
        return options

    def _simulator(self, argv, root):
        import jinja2
        from lib.simulators.vcs import VcsSimulator

        options = self._validated(argv)
        rcfg = SimpleNamespace(
            proj_dir=str(root),
            regression_dir=str(root),
            deferred_messages=[],
            options=options,
        )
        env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(REPO_ROOT / "bin" / "templates")))
        env.filters["shell_quote"] = shlex.quote
        return VcsSimulator(options, rcfg, env)

    def test_fgp_validation_rejects_gui_and_orphan_detail_flags(self):
        with self.assertRaises(ValueError):
            self._validated(["--simulator", "VCS", "--fgp", "4", "--gui"])
        with self.assertRaises(ValueError):
            self._validated(["--simulator", "VCS", "--fgp-fsdb-threads", "2", "--waves"])
        with self.assertRaises(ValueError):
            self._validated(["--simulator", "VCS", "--fgp", "4", "--fgp-fsdb-threads", "2"])
        with self.assertRaises(ValueError):
            self._validated(["--simulator", "VCS", "--fgp", "4", "--waves", "--fgp-fsdb-threads", "0"])
        with self.assertRaises(ValueError):
            self._validated(["--simulator", "VCS", "--fgp-schedpli"])
        with self.assertRaises(ValueError):
            self._validated(["--simulator", "VCS", "--fgp-allow-less-cores"])

    def test_fgp_runtime_options_and_thread_budget_cover_fsdb_schedpli_and_allow_less_cores(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            test_job = SimpleNamespace(name="smoke", target="//tb:smoke", iteration=1, job_dir=str(root / "run"))

            plain = self._simulator(["--simulator", "VCS", "--fgp", "4"], root)
            self.assertEqual(4, plain.get_scheduler_threads_per_test())
            self.assertIn("-fgp=num_threads:4", shlex.split(plain.generate_sim_options(test_job, 7)))

            with_waves = self._simulator(["--simulator", "VCS", "--fgp", "4", "--waves"], root)
            self.assertEqual(8, with_waves.get_scheduler_threads_per_test())
            self.assertIn("-fgp=num_threads:4,num_fsdb_threads:4",
                          shlex.split(with_waves.generate_sim_options(test_job, 7)))

            tuned = self._simulator([
                "--simulator",
                "VCS",
                "--fgp",
                "4",
                "--waves",
                "--fgp-fsdb-threads",
                "3",
                "--fgp-schedpli",
                "--fgp-allow-less-cores",
            ], root)
            self.assertEqual(7, tuned.get_scheduler_threads_per_test())
            self.assertIn("-fgp=num_threads:4,num_fsdb_threads:3,schedpli,allow_less_cores",
                          shlex.split(tuned.generate_sim_options(test_job, 7)))

    def test_fgp_auto_sizes_from_lsf_allocation_and_disables_for_wide_regressions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            test_job = SimpleNamespace(name="smoke", target="//tb:smoke", iteration=1, job_dir=str(root / "run"))

            def make_auto(argv, slots, total_tests):
                sim = self._simulator(argv, root)
                sim.rcfg.all_vcomp = {"//tb:tb": {"//tb:t": total_tests}}
                sim._allocation_and_source = (slots, "LSB_MCPU_HOSTS")
                return sim

            # bsub -n 8 with 1 test -> 7 worker threads + 1 master = 8 cores.
            single = make_auto(["--simulator", "VCS", "--fgp", "auto"], slots=8, total_tests=1)
            self.assertTrue(single.is_fgp_enabled())
            self.assertEqual(8, single.get_scheduler_threads_per_test())
            self.assertIn("-fgp=num_threads:7,allow_less_cores", shlex.split(single.generate_sim_options(test_job, 7)))

            # bsub -n 8 with 1 test + --waves -> 5 sim + 2 FSDB + 1 master = 8 cores.
            single_waves = make_auto(["--simulator", "VCS", "--fgp", "auto", "--waves"], slots=8, total_tests=1)
            self.assertTrue(single_waves.is_fgp_enabled())
            self.assertEqual(8, single_waves.get_scheduler_threads_per_test())
            self.assertIn("-fgp=num_threads:5,num_fsdb_threads:2,allow_less_cores",
                          shlex.split(single_waves.generate_sim_options(test_job, 7)))

            # bsub -n 8 with 2 tests -> 4-core budget per test: 3 worker + 1 master.
            pair = make_auto(["--simulator", "VCS", "--fgp", "auto"], slots=8, total_tests=2)
            self.assertTrue(pair.is_fgp_enabled())
            self.assertEqual(4, pair.get_scheduler_threads_per_test())
            self.assertIn("-fgp=num_threads:3,allow_less_cores", shlex.split(pair.generate_sim_options(test_job, 7)))

            # bsub -n 16 with 1 test -> capped at 8 cores per test (7 worker + 1 master).
            large_single = make_auto(["--simulator", "VCS", "--fgp", "auto"], slots=16, total_tests=1)
            self.assertTrue(large_single.is_fgp_enabled())
            self.assertEqual(8, large_single.get_scheduler_threads_per_test())
            self.assertIn("-fgp=num_threads:7,allow_less_cores",
                          shlex.split(large_single.generate_sim_options(test_job, 7)))

            # bsub -n 16 with 1 test + --waves -> capped at 8 cores (5 sim + 2 FSDB + 1 master).
            large_single_waves = make_auto(["--simulator", "VCS", "--fgp", "auto", "--waves"], slots=16, total_tests=1)
            self.assertTrue(large_single_waves.is_fgp_enabled())
            self.assertEqual(8, large_single_waves.get_scheduler_threads_per_test())
            self.assertIn("-fgp=num_threads:5,num_fsdb_threads:2,allow_less_cores",
                          shlex.split(large_single_waves.generate_sim_options(test_job, 7)))

            # bsub -n 16 with 2 tests -> 8-core budget per test (2 x 8 = 16 cores).
            large_pair = make_auto(["--simulator", "VCS", "--fgp", "auto"], slots=16, total_tests=2)
            self.assertTrue(large_pair.is_fgp_enabled())
            self.assertEqual(8, large_pair.get_scheduler_threads_per_test())
            self.assertIn("-fgp=num_threads:7,allow_less_cores",
                          shlex.split(large_pair.generate_sim_options(test_job, 7)))

            # bsub -n 8 with 8+ tests (sys_tb:*) -> FGP disabled so 8 single-core tests run in parallel.
            wide = make_auto(["--simulator", "VCS", "--fgp", "auto"], slots=8, total_tests=8)
            self.assertFalse(wide.is_fgp_enabled())
            self.assertEqual(1, wide.get_scheduler_threads_per_test())
            self.assertFalse(
                any(token.startswith("-fgp=") for token in shlex.split(wide.generate_sim_options(test_job, 7))))
            vcomp_job = SimpleNamespace(name="tb", job_dir=str(root / "vcomp"), tb_options={}, compile_fingerprint={})
            rendered = wide.env.get_template("vcs_compile_template.sh.j2").render(
                VCOMP_DIR=str(root / "vcomp"),
                bazel_runfiles_main=str(root),
                bazel_compile_args=str(root / "compile.f"),
                options=wide.options,
                partcomp_opts="",
                make_jobs_opts="",
                additional_defines=[],
                debug_mode="default",
                xprop_cmd="",
                cov_opts="",
                **wide.get_compile_template_context(vcomp_job),
            )
            self.assertNotIn("-fgp", rendered)

    def test_vcs_simprofile_compile_runtime_post_sim_and_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for mode, expected_view in (("time", "time_all"), ("mem", "mem_all")):
                with self.subTest(mode=mode):
                    sim = self._simulator(["--simulator", "VCS", "--vcs-simprofile", mode], root)
                    vcomp_job = SimpleNamespace(
                        name="tb",
                        job_dir=str(root / "vcomp"),
                        tb_options={},
                        compile_fingerprint={},
                    )
                    test_job = SimpleNamespace(name="smoke",
                                               target="//tb:smoke",
                                               iteration=1,
                                               job_dir=str(root / "run"))

                    sim_tokens = shlex.split(sim.generate_sim_options(test_job, 11))
                    self.assertIn("-simprofile", sim_tokens)
                    self.assertEqual(mode, sim_tokens[sim_tokens.index("-simprofile") + 1])

                    post_cmds = sim.get_post_sim_commands(test_job)
                    self.assertEqual(1, len(post_cmds))
                    self.assertIn("if [ -d simprofile_dir ]; then", post_cmds[0])
                    self.assertIn("profrpt", post_cmds[0])
                    self.assertIn("-view {}".format(expected_view), post_cmds[0])
                    self.assertIn("simprofile_dir -output", post_cmds[0])
                    self.assertIn("profrpt_{}".format(mode), post_cmds[0])

                    context = {
                        "VCOMP_DIR": str(root / "vcomp"),
                        "bazel_runfiles_main": str(root),
                        "bazel_compile_args": str(root / "compile.f"),
                        "options": sim.options,
                        "partcomp_opts": "",
                        "make_jobs_opts": "",
                        "additional_defines": [],
                        "debug_mode": "default",
                        "xprop_cmd": "",
                        "cov_opts": "",
                    }
                    context.update(sim.get_compile_template_context(vcomp_job))
                    rendered = sim.env.get_template("vcs_compile_template.sh.j2").render(**context)
                    self.assertIn("-simprofile", rendered)

                    with mock.patch.object(sim, "get_tool_identity", return_value="vcs-test-id"):
                        manifest = sim._partcomp_manifest_identity(vcomp_job)
                    self.assertTrue(manifest["configuration"]["simprofile"])

    def test_force_list_compile_runtime_manifest_and_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            hier_file = root / "force_hier.cfg"
            hier_file.write_text("+tb.dut.u_pcie 1\n-tb.dut.u_pcie.u_dbg 0\n", encoding="utf-8")
            test_job = SimpleNamespace(name="smoke", target="//tb:smoke", iteration=1, job_dir=str(root / "run"))
            for mode in ("all", "external"):
                with self.subTest(mode=mode):
                    sim = self._simulator(["--simulator", "VCS", "--force-list", mode], root)
                    vcomp_job = SimpleNamespace(
                        name="tb",
                        job_dir=str(root / "vcomp"),
                        tb_options={},
                        compile_fingerprint={},
                    )
                    sim_tokens = shlex.split(sim.generate_sim_options(test_job, 11))
                    self.assertIn("-force_list", sim_tokens)
                    self.assertEqual(str(root / "run" / "force_list.log"),
                                     sim_tokens[sim_tokens.index("-force_list") + 1])
                    self.assertNotIn("-force_list_hier", sim_tokens)
                    self.assertNotIn("-force_list_compress", sim_tokens)
                    context = {
                        "VCOMP_DIR": str(root / "vcomp"),
                        "bazel_runfiles_main": str(root),
                        "bazel_compile_args": str(root / "compile.f"),
                        "options": sim.options,
                        "partcomp_opts": "",
                        "make_jobs_opts": "",
                        "additional_defines": [],
                        "debug_mode": "default",
                        "xprop_cmd": "",
                        "cov_opts": "",
                    }
                    context.update(sim.get_compile_template_context(vcomp_job))
                    rendered = sim.env.get_template("vcs_compile_template.sh.j2").render(**context)
                    self.assertEqual(mode == "all", "-force_list" in rendered)
                    with mock.patch.object(sim, "get_tool_identity", return_value="vcs-test-id"):
                        manifest = sim._partcomp_manifest_identity(vcomp_job)
                    self.assertEqual(mode == "all", manifest["configuration"]["force_list"])

            detail_sim = self._simulator([
                "--simulator",
                "VCS",
                "--force-list",
                "all",
                "--force-list-hier",
                str(hier_file),
                "--force-list-compress",
            ], root)
            detail_tokens = shlex.split(detail_sim.generate_sim_options(test_job, 11))
            self.assertEqual(str(root / "run" / "force_list.log.gz"),
                             detail_tokens[detail_tokens.index("-force_list") + 1])
            self.assertEqual(str(hier_file), detail_tokens[detail_tokens.index("-force_list_hier") + 1])
            self.assertIn("-force_list_compress", detail_tokens)

    def test_force_list_rejects_orphan_details_missing_debug_access_and_bad_hierarchy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            hier_file = root / "force_hier.cfg"
            hier_file.write_text("+tb.dut 1\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                self._validated(["--simulator", "VCS", "--force-list-hier", str(hier_file)])
            with self.assertRaises(ValueError):
                self._validated(["--simulator", "VCS", "--force-list-compress"])
            with self.assertRaises(ValueError):
                self._validated(["--simulator", "VCS", "--force-list", "--vcs-debug-access", "none"])
            with self.assertRaises(ValueError):
                self._validated(["--simulator", "VCS", "--force-list", "external", "--force-list-hier", str(hier_file)])
            with self.assertRaises(ValueError):
                self._validated(
                    ["--simulator", "VCS", "--force-list", "all", "--force-list-hier",
                     str(root / "missing.cfg")])

    def test_vcs_gls_compile_flags_optimized_mode_and_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            vcomp_job = SimpleNamespace(
                name="tb",
                job_dir=str(root / "vcomp"),
                tb_options={"vcs_debug_access": "full"},
                compile_fingerprint={},
            )
            for enabled in (True, False):
                with self.subTest(enabled=enabled):
                    argv = ["--simulator", "VCS"] + (["--vcs-gls"] if enabled else [])
                    sim = self._simulator(argv, root)
                    self.assertEqual("none" if enabled else "full", sim.get_debug_access(vcomp_job))
                    context = {
                        "VCOMP_DIR": str(root / "vcomp"),
                        "bazel_runfiles_main": str(root),
                        "bazel_compile_args": str(root / "compile.f"),
                        "options": sim.options,
                        "partcomp_opts": "",
                        "make_jobs_opts": "",
                        "additional_defines": [],
                        "debug_mode": "default",
                        "xprop_cmd": "",
                        "cov_opts": "",
                    }
                    context.update(sim.get_compile_template_context(vcomp_job))
                    rendered = sim.env.get_template("vcs_compile_template.sh.j2").render(**context)
                    self.assertEqual(enabled, "-hsopt=gates" in rendered)
                    self.assertEqual(enabled, "-hsopt=elabpart" in rendered)
                    self.assertEqual(enabled, "-hsopt=hsimsdfic" in rendered)
                    self.assertEqual(enabled, "-Xkeyopt=mvu" in rendered)
                    self.assertEqual(enabled, "-fullopt" in rendered)
                    # -fullopt already applies the runtime optimizations that
                    # -Xkeyopt=rtopt names, so passing it only earns a
                    # RTOPT_IGNORE warning. -partcomp/-fastpartcomp=jN/-jN come
                    # from partcomp_opts and make_jobs_opts, which follow the
                    # allocation; keep them out of the fixed GLS set.
                    self.assertNotIn("-Xkeyopt=rtopt", rendered)
                    self.assertNotIn("-partcomp", rendered)
                    self.assertNotIn("-fastpartcomp", rendered)
                    self.assertNotIn("+nospecify", rendered)
                    self.assertNotIn("+notimingcheck", rendered)
                    self.assertEqual(enabled, "-debug_access" not in rendered)
                    with mock.patch.object(sim, "get_tool_identity", return_value="vcs-test-id"):
                        manifest = sim._partcomp_manifest_identity(vcomp_job)
                    self.assertEqual("set2" if enabled else False, manifest["configuration"]["gls"])

            for argv in (
                ["--simulator", "VCS", "--vcs-gls", "--waves"],
                ["--simulator", "VCS", "--vcs-gls", "--gui"],
                ["--simulator", "VCS", "--vcs-gls", "--vcs-debug-access", "r"],
                ["--simulator", "VCS", "--vcs-gls", "--vcs-debug-access", "full"],
            ):
                with self.subTest(argv=argv):
                    with self.assertRaises(ValueError):
                        self._validated(argv)
            self.assertTrue(self._validated(["--simulator", "VCS", "--vcs-gls"]).vcs_gls)


if __name__ == "__main__":
    unittest.main()

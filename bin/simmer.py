#!/usr/bin/env python

################################################################################
# standard lib imports
from copy import deepcopy
import ast
import json
import hashlib
import datetime
from hashlib import sha1
import mmap
import os
import sys
import random
import re
import signal
import shlex
import shutil
import subprocess
import time
import uuid

################################################################################
# Bigger libraries (better to place these later for dependency ordering
import jinja2

# Determine the absolute path to the directory containing this script
dir_path = os.path.dirname(os.path.realpath(__file__))

################################################################################
# rules_verilog lib imports
from args_parser import parse_args
import check_test
from lib.job_lib import Job, JobStatus
from lib import cmn_logging
from lib import compile_cache
from lib import job_lib
from lib import regression
from lib import rv_utils
from lib import seed_plan
from lib import sim_artifacts
from lib import simmer_results
from lib import simmer_state
from lib.runtime_options import (
    append_uvm_control_options,
    format_log_check_args,
    format_sim_opts_dict,
    merge_test_runtime_sim_opts,
    resolve_test_timeout_hours,
)
from lib.simulators.base import SimulatorInterface
from lib.simulators.xcelium import XceliumSimulator
from lib.simulators.vcs import VcsSimulator
from lib import regression_report

log = None

ENV_CAPTURE_KEYS = (
    "HOME",
    "HOSTNAME",
    "LM_LICENSE_FILE",
    "LOADEDMODULES",
    "MODULEPATH",
    "PATH",
    "PROJ_DIR",
    "SIMRESULTS",
    "SIM_PLATFORM",
    "VCS_HOME",
    "VSO_HOME",
    "XCELIUMHOME",
)

# Use the absolute path to locate the 'templates' directory
file_loader = jinja2.FileSystemLoader(searchpath=os.path.join(dir_path, 'templates'))
jinja2_env = jinja2.Environment(loader=file_loader)
jinja2_env.filters['shell_quote'] = shlex.quote
report_jinja2_env = regression_report.create_template_environment(os.path.join(dir_path, 'templates'))

#XRUN_COMPILE_TEMPLATE = jinja2_env.get_template('xrun_compile_template.sh.j2')
#VCS_COMPILE_TEMPLATE = jinja2_env.get_template('vcs_compile_template.sh.j2')
#SIM_TEMPLATE = jinja2_env.get_template('sim_template.sh.j2')
RERUN_TEMPLATE = jinja2_env.get_template('rerun_template.sh.j2')
RUN_WAVE_TEMPLATE = jinja2_env.get_template('run_waves_template.sh.j2')
_FILESYSTEM_COMPONENT_MAX_BYTES = 255
# Longest VCOMP directory suffix any backend appends to the shared compile
# directory name: XRUN _HREF/_PRIM and VCS _WAVES/_GUI. The base name is
# shortened by this budget so every backend keeps its full suffix.
_VCOMP_BACKEND_SUFFIX_MAX_BYTES = len("_WAVES".encode("utf-8"))


def _utf8_prefix(value, byte_limit):
    """Return the longest UTF-8-safe prefix within byte_limit bytes."""
    return value.encode("utf-8")[:byte_limit].decode("utf-8", errors="ignore")


def _directory_suffix_component(directory_suffix):
    normalized_suffix = (directory_suffix or "").lstrip('_')
    return "_{}".format(normalized_suffix) if normalized_suffix else ""


def _bounded_filesystem_component(base_name, suffix="", byte_limit=_FILESYSTEM_COMPONENT_MAX_BYTES):
    """Build one filesystem component while retaining a stable digest and suffix."""
    component_name = base_name + suffix
    encoded_name = component_name.encode("utf-8")
    if len(encoded_name) <= byte_limit:
        return component_name
    digest_component = "__{}".format(sha1(encoded_name).hexdigest()[:16])
    suffix_budget = byte_limit - len(digest_component.encode("utf-8"))
    retained_suffix = _utf8_prefix(suffix, suffix_budget)
    prefix_budget = suffix_budget - len(retained_suffix.encode("utf-8"))
    return _utf8_prefix(base_name, prefix_budget) + digest_component + retained_suffix


def _contained_child_path(root, component):
    """Resolve a direct child and reject traversal or symlink escapes."""
    if (not component or component in (".", "..") or "/" in component or "\\" in component
            or os.path.basename(component) != component):
        raise ValueError("unsafe regression directory component: {!r}".format(component))
    resolved_root = os.path.realpath(root)
    resolved_child = os.path.realpath(os.path.join(resolved_root, component))
    try:
        contained = os.path.commonpath((resolved_root, resolved_child)) == resolved_root
    except ValueError:
        contained = False
    if not contained:
        raise ValueError("regression directory escapes its root: {!r}".format(component))
    return resolved_child


def _format_simulation_directory_name(vcomp_name, simulator_name, test_name, seed, iteration, directory_suffix):
    suffix_component = _directory_suffix_component(directory_suffix)
    result_name = "%s__%s__%s__%d" % (vcomp_name, simulator_name, test_name, seed)
    if iteration > 1:
        result_name += "__i%d" % iteration
    return _bounded_filesystem_component(result_name, suffix_component)


def _format_time_stats(cps, net_time, sim_time, total_time):
    stats = []
    if cps is not None:
        stats.append("{} cps".format(cps))
    if net_time is not None:
        stats.append("{} net_time".format(net_time))
    stats.extend(("{} sim_time".format(sim_time), "{} total_time".format(total_time)))
    return "({})".format(" / ".join(stats))


def get_bazel_bin(project_dir=None):
    if project_dir:
        project_bazel_bin = os.path.join(project_dir, "bazel-bin")
        if os.path.isdir(project_bazel_bin):
            return os.path.realpath(project_bazel_bin)

    result = subprocess.run(["bazel", "info", "bazel-bin"], cwd=project_dir, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError("bazel info bazel-bin failed:\n{}\n{}".format(result.stdout, result.stderr))
    return result.stdout.strip()


def load_warning_waivers(path):
    with open(path, 'r') as filep:
        content = filep.read()

    try:
        waiver_patterns = ast.literal_eval(content)
    except (SyntaxError, ValueError):
        tree = ast.parse(content, mode='eval')
        if not isinstance(tree.body, ast.List):
            raise TypeError("Waiver file content must be a list.")
        waiver_patterns = []
        for item in tree.body.elts:
            if isinstance(item, ast.Call) and isinstance(item.func, ast.Attribute):
                is_re_compile = (isinstance(item.func.value, ast.Name) and item.func.value.id == 're'
                                 and item.func.attr == 'compile')
                has_string_arg = item.args and isinstance(item.args[0], ast.Constant) and isinstance(
                    item.args[0].value, str)
                if is_re_compile and has_string_arg:
                    waiver_patterns.append(item.args[0].value)
                    continue
            if isinstance(item, ast.Constant) and isinstance(item.value, str):
                waiver_patterns.append(item.value)
                continue
            raise TypeError("Unsupported waiver entry: {}".format(ast.dump(item)))

    if not isinstance(waiver_patterns, list):
        raise TypeError("Waiver file content must be a list.")
    return [p if isinstance(p, re.Pattern) else re.compile(p) for p in waiver_patterns]


def _symlink_lock_path(link_path):
    """Return a hidden, stable lock path for a user-visible symlink."""
    absolute_link_path = os.path.abspath(link_path)
    identity = os.path.normcase(absolute_link_path).encode("utf-8")
    digest = sha1(identity).hexdigest()[:16]
    basename = os.path.basename(absolute_link_path).lstrip(".") or "link"
    return os.path.join(os.path.dirname(absolute_link_path), ".simmer", "locks", "{}-{}.lock".format(basename, digest))


def replace_symlink(link_path, target_path, cancel_check=None, use_lock=True):
    """Atomically replace a convenience symlink shared by simmer processes."""
    absolute_link_path = os.path.abspath(link_path)
    directory = os.path.dirname(absolute_link_path)
    temporary_path = os.path.join(
        directory,
        ".{}.{}.{}.tmp".format(os.path.basename(link_path), os.getpid(),
                               uuid.uuid4().hex),
    )
    link_lock = compile_cache.CompileDirectoryLock(_symlink_lock_path(absolute_link_path)) if use_lock else None
    if link_lock is not None:
        if cancel_check is None:
            link_lock.acquire()
        else:
            while not link_lock.acquire(blocking=False):
                cancel_check()
                time.sleep(0.05)
    try:
        if cancel_check is not None:
            cancel_check()
        os.symlink(target_path, temporary_path)
        os.replace(temporary_path, absolute_link_path)
    finally:
        if os.path.lexists(temporary_path):
            os.remove(temporary_path)
        if link_lock is not None:
            link_lock.release()


def remove_symlink_if_target(link_path, target_path):
    """Remove a shared convenience symlink only when this run still owns it."""
    absolute_link_path = os.path.abspath(link_path)
    try:
        if os.readlink(absolute_link_path) != target_path:
            return False
    except (FileNotFoundError, OSError):
        return False
    link_lock = compile_cache.CompileDirectoryLock(_symlink_lock_path(absolute_link_path))
    link_lock.acquire()
    try:
        try:
            current_target = os.readlink(absolute_link_path)
        except (FileNotFoundError, OSError):
            return False
        if current_target != target_path:
            return False
        os.remove(absolute_link_path)
        return True
    finally:
        link_lock.release()


SIMULATOR_CLASSES = {
    "vcs": VcsSimulator,
    "xrun": XceliumSimulator,
}


def get_simulator(options, rcfg, jinja_env) -> SimulatorInterface:
    """Instantiates and returns the correct simulator object."""
    simulator_class = SIMULATOR_CLASSES.get(options.simulator.lower())
    if simulator_class is None:
        raise ValueError(f"Unsupported simulator specified: {options.simulator}")
    return simulator_class(options, rcfg, jinja_env)


def resolve_run_simulator(rcfg, options):
    selected_simulators = {}
    for _, test_list in rcfg.all_vcomp.items():
        for test_target in test_list.keys():
            simulator = rcfg.tests_to_simulator.get(test_target, "XRUN").upper()
            selected_simulators.setdefault(simulator, []).append(test_target)

    if not selected_simulators:
        rcfg.simulator = options.simulator
        return options.simulator

    if len(selected_simulators) > 1:
        details = []
        for simulator, tests in sorted(selected_simulators.items()):
            preview = ", ".join(tests[:3])
            if len(tests) > 3:
                preview += ", ..."
            details.append("{}: {}".format(simulator, preview))
        rcfg.log.critical(
            "Selected tests resolve to multiple simulators (%s). Mixed XRUN/VCS runs are not supported. "
            "Please run each simulator group separately.",
            "; ".join(details),
        )
        sys.exit(1)

    resolved_simulator = next(iter(selected_simulators))
    if getattr(options, "simulator_was_explicit", False) and options.simulator != resolved_simulator:
        rcfg.log.critical(
            "--simulator %s conflicts with the selected test cfg simulator %s. "
            "Please remove the override or run matching tests only.",
            options.simulator,
            resolved_simulator,
        )
        sys.exit(1)

    options.simulator = resolved_simulator
    rcfg.simulator = resolved_simulator

    return resolved_simulator


def get_active_job_limit(options, rcfg, simulator):
    total_tests = sum(icfg.target for _, (icfgs, _) in rcfg.all_vcomp.items() for icfg in icfgs)
    if total_tests <= 1:
        return 1

    if options.gui:
        return 1

    if options.jobs is not None:
        requested_jobs = options.jobs
    else:
        # JobManager launches only on this process's execution host.  Size the
        # local queue from that host, never from aggregate multi-host LSF slots.
        host_cpu_count = max(1, os.cpu_count() or 1)
        threads_per_test = max(1, simulator.get_scheduler_threads_per_test())
        requested_jobs = max(1, host_cpu_count // threads_per_test)
        active_job_limit = max(1, min(total_tests, requested_jobs))
        rcfg.log.info(
            "Scheduler host CPU capacity: %d; threads per test: %d; parallel job limit: %d",
            host_cpu_count,
            threads_per_test,
            active_job_limit,
        )
        return active_job_limit
    return max(1, min(total_tests, requested_jobs))


def describe_compile_reuse_miss(miss_reason, simulator_name):
    """Return a user-facing explanation for a non-reusable simulator build.

    A fingerprint mismatch is the normal, safe response to changed compile
    inputs.  It should not be described as a failed cache or a scratch build:
    the simulator still receives the existing VCOMP directory and can reuse its
    incremental artifacts.  Missing metadata or artifacts need a distinct
    message because no prior output is available to reuse.
    """
    simulator_name = simulator_name.upper()
    reason = miss_reason or ""
    prefix = "Compile build fingerprint mismatch"
    if reason.startswith(prefix):
        changed = re.search(r"\(changed: ([^)]+)\)", reason)
        if changed is not None:
            return "Compile inputs changed ({})".format(changed.group(1))
        return "Compile inputs changed"
    if "requires an existing elaborated executable" in reason or "requires an existing elaboration database" in reason:
        return "Reusable {} compile artifacts are missing or incomplete".format(simulator_name)
    if reason.startswith("--no-compile requires "):
        return "No reusable {} compile fingerprint exists".format(simulator_name)
    return "Reusable {} compile state is unavailable".format(simulator_name)


# The jobs of the verification compilation and elaboration stages
def _analog_profile(config, execution_root):
    """Resolve Bazel execution paths and hash all declared analog inputs."""
    if not config.get("entry"):
        return None
    if config.get("schema_version") != 1:
        raise ValueError("Unsupported analog_file metadata schema")
    paths = sorted(set(config["inputs"] + [config["entry"]]))
    digest = hashlib.sha256()
    resolved = {}
    for path in paths:
        if os.path.isabs(path) or ".." in path.replace("\\", "/").split("/"):
            raise ValueError("analog_file inputs must be Bazel execution-root-relative paths: " + path)
        absolute = os.path.join(execution_root, path)
        with open(absolute, "rb") as stream:
            content_digest = hashlib.file_digest(stream, "sha256").hexdigest()
        digest.update((path + "\0" + content_digest + "\0").encode("utf-8"))
        resolved[path] = absolute
    digest.update(config["entry"].encode("utf-8"))
    return {
        "key": digest.hexdigest(),
        "entry": resolved[config["entry"]],
        "inputs": list(resolved.values()),
        "config": config,
        "execution_root": execution_root
    }


def _load_analog_profiles(rcfg, options):
    """Materialize test metadata before constructing the compile dependency graph."""
    targets = sorted({test for tests in rcfg.all_vcomp.values() for test in tests})
    if not targets:
        return {}
    prebuilt = set(getattr(rcfg, "discovery_prebuilt_targets", ()))
    missing = [target for target in targets if target not in prebuilt]
    if missing and not (options.no_bazel or options.no_compile):
        # Chunk the target list so a large regression cannot exceed the OS argument limit.
        # Build output streams to the terminal, so a failure needs only a clear summary.
        chunk_size = 200
        for start in range(0, len(missing), chunk_size):
            chunk = missing[start:start + chunk_size]
            build = subprocess.run(["bazel", "build"] + chunk, cwd=rcfg.proj_dir)
            if build.returncode != 0:
                raise RuntimeError("bazel build of analog test metadata failed with exit code {} "
                                   "(targets: {}{})".format(build.returncode, ", ".join(chunk[:3]),
                                                            ", ..." if len(chunk) > 3 else ""))
    bazel_bin = get_bazel_bin(rcfg.proj_dir)
    profiles = {}
    execution_root = None
    for target in targets:
        package, name = target.split(":", 1)
        path = os.path.join(bazel_bin, package[2:], name + "_analog_config.json")
        # Compatibility with configurations built using older rules.
        if not os.path.isfile(path):
            continue
        with open(path, encoding="utf-8") as stream:
            config = json.load(stream)
        if not config.get("entry"):
            continue
        if options.simulator != "XRUN" or options.emulator or any(
                getattr(options, name, False) for name in ("msie_prim", "msie_incr", "msie_href")):
            raise ValueError("analog_file currently requires standard XRUN simulation (no MSIE/emulator)")
        if execution_root is None:
            result = subprocess.run(["bazel", "info", "execution_root"],
                                    cwd=rcfg.proj_dir,
                                    capture_output=True,
                                    text=True)
            if result.returncode != 0:
                raise RuntimeError("bazel info execution_root failed:\n{}\n{}".format(result.stdout, result.stderr))
            execution_root = result.stdout.strip()
        profiles[target] = _analog_profile(config, execution_root)
    return profiles


def _group_analog_tests(test_list, profiles):
    groups = {}
    for test, iterations in test_list.items():
        profile = profiles.get(test)
        key = profile["key"] if profile else ""
        if key not in groups:
            groups[key] = (profile, {})
        groups[key][1][test] = iterations
    return list(groups.values())


class VCompJob(Job):
    # All found vcomp names to prevent collisions
    all_names = {}

    def __init__(self, rcfg, bazel_vcomp_target, simulator: SimulatorInterface, analog_profile=None):
        self.bazel_vcomp_target = bazel_vcomp_target
        self.analog_profile = analog_profile
        name = os.path.basename(self.bazel_vcomp_target.split(":")[1])
        if analog_profile:
            name += "__analog_" + analog_profile["key"][:20]
        if name in self.__class__.all_names:
            log.critical("Found duplicate dv_tb name in %s and %s", self.bazel_vcomp_target,
                         self.__class__.all_names[name].bazel_vcomp_target)
        else:
            self.__class__.all_names[name] = self

        super(VCompJob, self).__init__(rcfg, name)
        self.simulator = simulator
        self.rcfg = rcfg

        self.bench_dir = os.path.join(self.rcfg.proj_dir, self.bazel_vcomp_target.split(':')[0][2:])

        job_dir = _bounded_filesystem_component(
            "{}__{}_VCOMP".format(self.name,
                                  self.simulator.get_name().upper()),
            _directory_suffix_component(self.rcfg.options.dir_suffix),
            _FILESYSTEM_COMPONENT_MAX_BYTES - _VCOMP_BACKEND_SUFFIX_MAX_BYTES,
        )

        self.base_job_dir = _contained_child_path(self.rcfg.regression_dir, job_dir)
        self.job_dir = self.simulator.get_vcomp_job_dir(self.base_job_dir)
        self.log_path = os.path.join(self.job_dir, "cmp.log")

        self.main_cmdline = None
        self.cov_work_dir = None
        self.compile_cache_hit = False
        self._compile_lock = None
        self._build_lease = None
        self._shared_runtime_locks = {}
        if self.simulator.get_name().upper() == "VCS":
            if not getattr(rcfg, "control_run_id", None):
                rcfg.control_run_id = uuid.uuid4().hex
            self.output_dir = os.path.join(rcfg.proj_dir, ".simmer", "runs", rcfg.control_run_id,
                                           os.path.basename(self.job_dir))
        self._scheduler_prepared = False
        self._prepared_launch_pending = False
        self._preparation_needs_refresh = False
        self._in_compile_preparation = False
        self._prepared_analog_files = {}

    @property
    def execution_mode(self):
        # Cache verification is control work; a miss still reserves the full
        # compile allocation. Other backends retain their existing scheduling.
        if self.simulator.get_name().upper() == "VCS":
            if (not self._scheduler_prepared or self.compile_cache_hit or self.rcfg.options.no_compile):
                return "preparation"
        return "exclusive"

    def prepare_for_launch(self):
        if self.simulator.get_name().upper() == "VCS" and (not self._scheduler_prepared
                                                           or self._preparation_needs_refresh):
            self._prepared_launch_pending = False
            self._in_compile_preparation = True
            try:
                self.pre_run()
            finally:
                self._in_compile_preparation = False
            self._scheduler_prepared = True
            self._prepared_launch_pending = True
            self._preparation_needs_refresh = False

    @property
    def prepare_in_background(self):
        return self.simulator.get_name().upper() == "VCS" and (not self._scheduler_prepared
                                                               or self._preparation_needs_refresh)

    def defer_prepared_launch(self):
        if self._scheduler_prepared:
            # Check current bytes again after waiting: --no-bazel inputs and
            # external config files can change while simulations are active.
            self._preparation_needs_refresh = True

    def discard_preparation(self):
        if self._scheduler_prepared:
            self.cancel()

    def _acquire_compile_lock(self):
        if getattr(self, "_build_lease", None) is not None:
            self.raise_if_cancelled()
            return
        if self._compile_lock is not None:
            self.raise_if_cancelled()
            return
        # Keep the lock outside the mutable compile directory so recompile cleanup cannot replace it.
        lock_path = self.job_dir + ".compile.lock"
        self._compile_lock = compile_cache.CompileDirectoryLock(lock_path)
        if not self._compile_lock.acquire(blocking=False):
            log.info("Waiting for compile directory lock %s", lock_path)
            while not self._compile_lock.acquire(blocking=False):
                self.raise_if_cancelled()
                self.wait_for_cancel(0.1)
        self.raise_if_cancelled()
        log.debug("Acquired compile directory lock %s", lock_path)

    def _release_compile_lock(self):
        compile_lock = getattr(self, "_compile_lock", None)
        if compile_lock is None:
            return
        lock_path = compile_lock.path
        compile_lock.release()
        self._compile_lock = None
        log.debug("Released compile directory lock %s", lock_path)

    def _runtime_lock_path(self, runtime_path):
        runtime_path = os.path.normcase(os.path.realpath(runtime_path))
        runtime_identity = runtime_path.encode("utf-8")
        runtime_digest = sha1(runtime_identity).hexdigest()[:20]
        return os.path.join(self.rcfg.proj_dir, ".simmer", "locks", "runtime-{}.lock".format(runtime_digest))

    def acquire_build_lease(self, shared=False):
        if getattr(self, "_build_lease", None) is not None:
            return
        lease = compile_cache.CompileBuildLease(self.job_dir,
                                                shared=shared,
                                                legacy_lock_path=self._runtime_lock_path(self.job_dir))
        self._build_lease = lease
        try:
            if not lease.acquire():
                log.info("Waiting for %s access to compiled build %s", "read" if shared else "write", self.job_dir)
                while not lease.acquire():
                    self.raise_if_cancelled()
                    self.wait_for_cancel(0.1)
            self.raise_if_cancelled()
            if self.rcfg.options.no_compile and not os.path.isdir(self.job_dir):
                raise RuntimeError("--no-compile requires an existing compile directory: {}".format(self.job_dir))
        except BaseException:
            lease.release()
            self._build_lease = None
            raise

    def acquire_shared_runtime_lock(self, runtime_path):
        """Hold exclusive ownership of a shared writable backend directory."""
        runtime_path = os.path.normcase(os.path.realpath(runtime_path))
        if runtime_path in self._shared_runtime_locks:
            return
        lock_path = self._runtime_lock_path(runtime_path)
        runtime_lock = compile_cache.CompileDirectoryLock(lock_path)
        if not runtime_lock.acquire(blocking=False):
            log.info("Waiting for shared runtime directory lock %s", lock_path)
            while not runtime_lock.acquire(blocking=False):
                self.raise_if_cancelled()
                self.wait_for_cancel(0.1)
        self._shared_runtime_locks[runtime_path] = runtime_lock
        self.raise_if_cancelled()
        log.debug("Acquired shared runtime directory lock %s", lock_path)

    def release_shared_runtime_locks(self):
        for runtime_path, runtime_lock in list(self._shared_runtime_locks.items()):
            runtime_lock.release()
            log.debug("Released shared runtime directory lock %s", runtime_lock.path)
            del self._shared_runtime_locks[runtime_path]
        lease = getattr(self, "_build_lease", None)
        if lease is not None:
            lease.release()
            self._build_lease = None

    def resolve_bazel_runfiles_main(self):
        """Return the stable Bazel runfiles root without requiring it to exist yet."""
        existing = getattr(self, "bazel_runfiles_main", None)
        if existing:
            return existing
        relpath, bazel_target = self.bazel_vcomp_target.split(':')
        relpath = relpath[2:]
        bazel_bin = get_bazel_bin(self.rcfg.proj_dir)
        self.bazel_runfiles_main = os.path.join(bazel_bin, relpath, "{}.runfiles".format(bazel_target), "__main__")
        return self.bazel_runfiles_main

    def _write_prepared_analog_files(self):
        """Write analog wrapper files generated during preparation into job_dir."""
        for path, text in getattr(self, "_prepared_analog_files", {}).items():
            with open(path, "w", encoding="utf-8") as stream:
                stream.write(text)

    def pre_run(self):
        options = self.rcfg.options
        read_only_reuse = options.no_compile and self.simulator.get_name().upper() == "VCS"
        if read_only_reuse and not os.path.isdir(self.job_dir):
            raise RuntimeError("--no-compile requires an existing compile directory: {}".format(self.job_dir))
        if self._prepared_launch_pending:
            self._prepared_launch_pending = False
            self.raise_if_cancelled()
            super(VCompJob, self).pre_run()
            if self.rcfg.options.recompile:
                shutil.rmtree(self.job_dir, ignore_errors=True)
                os.makedirs(self.job_dir, exist_ok=True)
                self._write_prepared_analog_files()
                sim_artifacts.write_executable_script(os.path.join(self.job_dir, "vcomp.sh"),
                                                      self._prepared_compile_script)
            if not self.rcfg.options.no_compile and not self.compile_cache_hit:
                compile_cache.invalidate_compile_fingerprint(self.job_dir)
            self.simulator.prepare_compile_execution(self,
                                                     reusing_compile=self.rcfg.options.no_compile
                                                     or self.compile_cache_hit)
            return
        self._acquire_compile_lock()
        super(VCompJob, self).pre_run()
        self.compile_cache_hit = False

        if options.compile_args_file and not os.path.isabs(options.compile_args_file):
            compile_args_file = os.path.abspath(os.path.join(self.rcfg.proj_dir, options.compile_args_file))
        else:
            compile_args_file = options.compile_args_file
        self.compile_args_file = compile_args_file
        relpath, bazel_target = self.bazel_vcomp_target.split(':')
        relpath = relpath[2:] # Remove leading //
        self.resolve_bazel_runfiles_main()
        self.bazel_compile_args = self.simulator.get_bazel_compile_args_file(self.bazel_runfiles_main, relpath,
                                                                             bazel_target)
        self.bazel_runtime_args = self.simulator.get_bazel_runtime_args_file(self.bazel_runfiles_main, relpath,
                                                                             bazel_target)
        self.compile_warning_waivers_path = os.path.join(self.bazel_runfiles_main, relpath,
                                                         "{}_compile_warning_waivers".format(bazel_target))
        tb_options_path = os.path.join(self.bazel_runfiles_main, relpath, "{}_tb_options.py".format(bazel_target))
        self.tb_options = {
            "dut_instance": "hdl_top.dut",
            "dut_top": "dut",
            "compile_inputs": "",
            "compile_inputs_digest": "",
        }
        if os.path.isfile(tb_options_path):
            with open(tb_options_path, "r", encoding="utf-8") as filep:
                self.tb_options.update(ast.literal_eval(filep.read()))
        self.simulator.prepare_compile_job(self)
        debug_mode = "default"
        if options.waves is not None:
            debug_mode = "waves"
        if options.gui:
            debug_mode = "gui"

        compile_gen_opts = self.simulator.generate_compile_options(self)
        cov_opts = compile_gen_opts['cov_opts']
        partcomp_opts = compile_gen_opts.get('partcomp_opts', '')
        make_jobs_opts = compile_gen_opts.get('make_jobs_opts', '')
        xprop_cmd = compile_gen_opts['xprop_cmd']
        additional_defines = compile_gen_opts['additional_defines']

        log.debug("workdir = %s", self.job_dir)

        if not read_only_reuse:
            with open(os.path.join(self.job_dir, 'env.out'), 'w') as env_out:
                for key in ENV_CAPTURE_KEYS:
                    if key in os.environ:
                        env_out.write("{}={}\n".format(key, os.environ[key]))
            with open(os.path.join(self.job_dir, 'hostname.out'), 'w') as hostname_out:
                subprocess.run(["hostname"], stdout=hostname_out, stderr=subprocess.STDOUT, check=False)

        if options.compile_args_file and not os.path.exists(options.compile_args_file):
            self.rcfg.log.critical(f"The specified compile arguments file does not exist: {options.compile_args_file}")
            sys.exit(1)

        if options.recompile and not self._in_compile_preparation:
            log.info("Removing vcomp library %s due to --recompile flag", self.job_dir)
            shutil.rmtree(self.job_dir, ignore_errors=True)
            os.makedirs(self.job_dir, exist_ok=True)

        if self.analog_profile:
            profile = self.analog_profile
            current = _analog_profile(profile["config"], profile["execution_root"])
            if current["key"] != profile["key"]:
                raise RuntimeError("analog_file inputs changed during build; restart the regression")
            wrapper = os.path.join(self.job_dir, "analog_compile_args.f")
            # Preserve the common filelist and append exactly one selected SCS.
            # JSON quoting supplies double-quoted paths without shell evaluation.
            wrapper_text = ("-f " + json.dumps(self.bazel_compile_args, ensure_ascii=False) + "\n" +
                            json.dumps(profile["entry"], ensure_ascii=False) + "\n")
            config_text = json.dumps(profile, indent=2, sort_keys=True)
            # Remember the generated files: the --recompile launch step wipes job_dir
            # and must restore them because vcomp.sh references the wrapper.
            self._prepared_analog_files = {
                wrapper: wrapper_text,
                os.path.join(self.job_dir, "analog_config.json"): config_text,
            }
            self._write_prepared_analog_files()
            self.bazel_compile_args = wrapper
            log.info("%s selects analog_file %s", self.name, profile["entry"])

        # --- Template Rendering ---
        vcomp_sh_path = os.path.join(self.job_dir, "vcomp.sh")
        compile_template = self.simulator.get_compile_template(self)

        tb_name = bazel_target

        template_context = {
            'VCOMP_DIR': self.job_dir,
            'cov_opts': cov_opts,
            'partcomp_opts': partcomp_opts,
            'make_jobs_opts': make_jobs_opts,
            'bazel_runfiles_main': self.bazel_runfiles_main,
            'bazel_compile_args': self.bazel_compile_args,
            'debug_mode': debug_mode,
            'xprop_cmd': xprop_cmd,
            'relpath': relpath,
            'tb_name': tb_name, # Pass derived tb_name
            'additional_defines': additional_defines,
            'options': options, # Pass full options object
            # Add simulator name if needed in template
            'simulator_name': self.simulator.get_name(),
            'msie_href_file': getattr(self, 'msie_href_file', None),
            'msie_primary_dir': getattr(self, 'msie_primary_dir', None),
            'msie_primary_name': getattr(self, 'msie_primary_name', None),
            'msie_primary_top': getattr(self, 'msie_primary_top', None),
            'msie_extern_files': getattr(self, 'msie_extern_files', []),
        }
        template_context.update(self.simulator.get_compile_template_context(self))

        compile_script = compile_template.render(**template_context)
        self._prepared_compile_script = compile_script
        if not read_only_reuse:
            sim_artifacts.write_executable_script(vcomp_sh_path, compile_script)
        fingerprint_inputs = self.simulator.get_compile_fingerprint_inputs(self)
        fingerprint_script = compile_cache.normalize_compile_script_paths(
            self.simulator.compile_script_for_fingerprint(compile_script),
            {"BAZEL_RUNFILES_MAIN": self.bazel_runfiles_main},
        )
        # A skipped Bazel build cannot refresh its source digest. In particular,
        # --no-compile must validate current runfile bytes, not the previous build.
        compile_inputs_digest = self.tb_options["compile_inputs_digest"]
        self.compile_fingerprint = compile_cache.compile_fingerprint(
            self.rcfg.proj_dir,
            fingerprint_script,
            self.bazel_compile_args,
            os.path.join(self.bazel_runfiles_main, self.tb_options["compile_inputs"])
            if self.tb_options["compile_inputs"] else None,
            self.bazel_runfiles_main,
            compile_inputs_digest_path=os.path.join(
                self.bazel_runfiles_main,
                compile_inputs_digest,
            ) if compile_inputs_digest else None,
            verify_compile_inputs_digest=options.no_bazel,
            **fingerprint_inputs,
        )
        self.simulator.validate_compile_cache_context(self)

        log.debug("bazel_runfiles_main: %s", self.bazel_runfiles_main)

        if self.rcfg.options.no_compile:
            self.simulator.validate_reusable_compile_artifacts(self)
            compile_cache.validate_compile_fingerprint(self.job_dir, self.compile_fingerprint)
            self.main_cmdline = shlex.join(["echo", "Bypassing {} due to --no-compile".format(self)])
        elif self.simulator.should_auto_reuse_compile() and not options.recompile:
            self.compile_cache_hit, miss_reason = compile_cache.can_reuse_compile(
                self.job_dir,
                self.compile_fingerprint,
                lambda: self.simulator.validate_reusable_compile_artifacts(self),
            )
            if not self.compile_cache_hit:
                log.info(
                    "%s; invoking %s compile for %s",
                    describe_compile_reuse_miss(miss_reason, self.simulator.get_name()),
                    self.simulator.get_name().upper(),
                    self,
                )
                log.debug("%s compile reuse unavailable for %s: %s",
                          self.simulator.get_name().upper(), self, miss_reason)
                self.main_cmdline = shlex.join(["bash", vcomp_sh_path])
            else:
                self.main_cmdline = shlex.join(["echo", "Bypassing {} due to compile cache hit".format(self)])
        else:
            self.main_cmdline = shlex.join(["bash", vcomp_sh_path])

        if not self._in_compile_preparation and not self.rcfg.options.no_compile and not self.compile_cache_hit:
            compile_cache.invalidate_compile_fingerprint(self.job_dir)

        if not self._in_compile_preparation:
            self.simulator.prepare_compile_execution(
                self,
                reusing_compile=self.rcfg.options.no_compile or self.compile_cache_hit,
            )

        log.debug(" > %s", self.main_cmdline)

    def post_run(self):
        # --- Determine initial status based on return code ---
        if self.job_lib.returncode == 0:
            log_level = log.info
            self.jobstatus = JobStatus.PASSED # Start assuming PASSED if return code is 0
        else:
            log_level = log.error
            self.jobstatus = JobStatus.FAILED # Assume FAILED initially if non-zero exit

        # --- Warning Waiver Processing ---
        # Get simulator-specific parsing info (warning regex)
        parse_info = self.simulator.get_log_parsing_info()
        # Use a reasonable default if the simulator doesn't provide one
        base_warning_pattern = parse_info.get('warning_regex', r"^\s*\*W.*")
        log.debug(f"Using base warning pattern: '{base_warning_pattern}'")

        warning_waivers = [] # Initialize waiver list

        # Check if waivers file exists
        if not os.path.exists(self.compile_warning_waivers_path):
            log.debug(
                f"Compile warning waivers file not found: {self.compile_warning_waivers_path}. Skipping warning check.")
        # Check if compile log exists
        elif not os.path.exists(self.log_path):
            log.warning(f"Compile log file not found: {self.log_path}. Cannot check for warnings.")
            # Consider if missing log should be a failure
            # if self.jobstatus == JobStatus.PASSED: self.jobstatus = JobStatus.FAILED
        else:
            # Proceed only if waiver and log files exist
            try:
                warning_waivers = load_warning_waivers(self.compile_warning_waivers_path)
                log.debug(f"Loaded {len(warning_waivers)} waiver patterns from file.")

            except FileNotFoundError:
                # This case is handled by the os.path.exists check above, but included for robustness
                log.error(f"Waiver file disappeared unexpectedly: {self.compile_warning_waivers_path}")
                if self.jobstatus == JobStatus.PASSED: self.jobstatus = JobStatus.FAILED
            except SyntaxError as parse_err:
                log.error(f"Syntax error parsing waiver file '{self.compile_warning_waivers_path}': {parse_err}")
                if self.jobstatus == JobStatus.PASSED: self.jobstatus = JobStatus.FAILED
            except Exception as e:
                # Catch other potential errors during file reading/parsing/compilation
                log.error(f"Unexpected error processing waiver file '{self.compile_warning_waivers_path}': {e}")
                # Fail the job if waivers couldn't be processed correctly
                if self.jobstatus == JobStatus.PASSED: self.jobstatus = JobStatus.FAILED

            # --- Promote unwaived warnings to errors ---
            # Only proceed if waivers were loaded/compiled without critical errors above
            if self.jobstatus == JobStatus.PASSED:
                try:
                    log.debug(f"Scanning compile log '{self.log_path}' for warnings...")
                    unwaived_count = 0
                    first_unwaived_warning = None
                    warnings_found = 0
                    warning_regex = re.compile(base_warning_pattern)
                    ignored_warning_lines = self.simulator.get_ignored_compile_warning_line_numbers(self.log_path)

                    with open(self.log_path, 'r', encoding='utf-8', errors='ignore') as logp:
                        for line_number, warning_line in enumerate(logp, start=1):
                            if not warning_regex.search(warning_line):
                                continue
                            warnings_found += 1
                            if line_number in ignored_warning_lines:
                                log.debug("Ignoring benign compile warning at line %d: %s", line_number,
                                          warning_line.strip())
                                continue
                            warning_line_stripped = warning_line.strip()
                            if warning_line_stripped and not any(
                                    waiver.search(warning_line_stripped) for waiver in warning_waivers):
                                unwaived_count += 1
                                log.warning("%s had unwaived warning: %s", self, warning_line_stripped)
                                if first_unwaived_warning is None:
                                    first_unwaived_warning = warning_line_stripped
                                if self.jobstatus == JobStatus.PASSED:
                                    self.jobstatus = JobStatus.FAILED
                                    log_level = log.error
                                    log.error("%s failed due to first unwaived warning: %s", self,
                                              first_unwaived_warning)

                    log.debug(
                        "Finished scanning log. Found %d warning lines, %d unwaived.",
                        warnings_found,
                        unwaived_count,
                    )

                except FileNotFoundError:
                    log.error(f"Compile log file disappeared unexpectedly: {self.log_path}")
                    if self.jobstatus == JobStatus.PASSED: self.jobstatus = JobStatus.FAILED
                except Exception as e:
                    log.error(f"Unexpected error reading or parsing compile log '{self.log_path}' for warnings: {e}")
                    # Decide if failure to parse log should fail the job
                    if self.jobstatus == JobStatus.PASSED: self.jobstatus = JobStatus.FAILED

        # --- Call superclass post_run ---
        # Call *after* determining final status based on return code and warnings
        # Do NOT pass 'completed=False' as the base class method doesn't expect it.
        try:
            super(VCompJob, self).post_run()
        except TypeError as te:
            # Catch the specific error if the base class signature changes unexpectedly
            log.error(f"Error calling super().post_run() for {self}: {te}. Base class signature might have changed.")
            # Ensure status reflects potential prior failure
            if self.jobstatus == JobStatus.PASSED: self.jobstatus = JobStatus.FAILED
        except Exception as e:
            log.error(f"Unexpected error during super().post_run() for {self}: {e}")
            if self.jobstatus == JobStatus.PASSED: self.jobstatus = JobStatus.FAILED

        # --- Final Logging ---
        if (self.jobstatus == JobStatus.PASSED and not self.rcfg.options.no_compile and not self.compile_cache_hit):
            try:
                self.simulator.record_compile_artifacts(self)
            except (OSError, RuntimeError) as exc:
                self.jobstatus = JobStatus.FAILED
                log_level = log.error
                log.error("%s produced incomplete compile artifacts: %s", self, exc)
            if self.jobstatus == JobStatus.PASSED:
                try:
                    compile_cache.write_compile_fingerprint(self.job_dir, self.compile_fingerprint)
                except OSError as exc:
                    log.warning("Could not write compile fingerprint for %s: %s", self, exc)

        self.compile_metrics = self.simulator.collect_compile_metrics(self)

        lease = getattr(self, "_build_lease", None)
        if (lease is not None and not lease.shared and self.jobstatus.successful
                and self.simulator.supports_shared_compile_reuse()):
            lease.downgrade()
            self.simulator.validate_reusable_compile_artifacts(self)
            compile_cache.validate_compile_fingerprint(self.job_dir, self.compile_fingerprint)

        # log_level is determined by initial return code and potential warning failures
        log_level("%s vcomp %s in %s", self.name, self.jobstatus, self.job_dir)
        simmer_results.record_compile_job(getattr(self.rcfg, "simmer_results_run", None), self)
        self._release_compile_lock()

        # Base class post_run might handle completion, but setting explicitly ensures it
        # Note: '_completed' isn't standard, jobstatus.completed is the way to check
        # self._completed = True # This line might be unnecessary if super() handles it

    def launch_failed(self, exc):
        try:
            super().launch_failed(exc)
            self.error_message = str(exc)
            simmer_results.record_compile_job(getattr(self.rcfg, "simmer_results_run", None), self)
        finally:
            self._release_compile_lock()

    def post_run_failed(self, exc):
        try:
            super().post_run_failed(exc)
            simmer_results.record_compile_job(getattr(self.rcfg, "simmer_results_run", None), self)
        finally:
            self._release_compile_lock()

    def incomplete_shutdown(self, message):
        super().incomplete_shutdown(message)
        simmer_results.record_compile_job(getattr(self.rcfg, "simmer_results_run", None), self)

    def cancel(self):
        self._release_compile_lock()

    @property
    def inherited_lock_fds(self):
        lease = getattr(self, "_build_lease", None)
        return lease.file_descriptors if lease is not None else ()

    def __repr__(self):
        sim_name = self.simulator.get_name() if hasattr(self, 'simulator') else '???'
        return 'Vcomp("{}@{}" -> {})'.format(self.bazel_vcomp_target, sim_name, self.name) # Add simulator info


class TestJob(Job):

    LOG_NAME = 'stdout.log'

    @property
    def inherited_lock_fds(self):
        return getattr(self.vcomper, "inherited_lock_fds", ())

    @property
    def execution_mode(self):
        return "parallel"

    @property
    def exclusive_resource(self):
        return self.simulator.get_test_exclusive_resource(self)

    def __init__(self,
                 rcfg,
                 target,
                 vcomper: VCompJob,
                 icfg,
                 btcj,
                 simulator: SimulatorInterface,
                 iteration=None,
                 planned_seed=None): # Add simulator
        self.target = target
        name = target.split(":")[1]

        self.icfg = icfg
        self.iteration = iteration if iteration is not None else icfg.spawn_count
        if iteration is None:
            self.icfg.inc(self)
        else:
            self.icfg.jobs.append(self)
        self.btcj = btcj
        self.job_time = 0
        self.planned_seed = planned_seed

        super(TestJob, self).__init__(rcfg, name)
        self.rcfg = rcfg
        self.vcomper = vcomper
        self.simulator = simulator # Store simulator
        self.sim_opts = None
        if vcomper:
            self.add_dependency(vcomper)
        # Else expected to be added later when vcomper is set
        self._log_path = None
        self.test_name_seed = None # Initialize attribute used by VCS sim script
        self._run_directory_lock = None
        self.run_wave_script_path = None
        self.wave_artifact_path = None

    def clone(self):
        # --- Ensure simulator is passed to cloned job ---
        c = TestJob(self.rcfg, self.target, self.vcomper, self.icfg, self.btcj, self.simulator)
        c.sim_opts = deepcopy(self.sim_opts)
        c.suppress_output = self.suppress_output
        return c

    def __repr__(self):
        try:
            # Add simulator name to representation
            return self.rcfg.format_test_name(self.vcomper.name,
                                              self.name,
                                              self.iteration,
                                              sim=self.simulator.get_name())
        except AttributeError:
            return self.rcfg.format_test_name("<???>", self.name, self.iteration, sim='???')

    def _claim_run_directory(self, base_directory_name):
        collision_index = 0
        while True:
            if collision_index == 0:
                collision_suffix = ""
            else:
                collision_suffix = "__run_p{}".format(os.getpid())
                if collision_index > 1:
                    collision_suffix += "_{}".format(collision_index)

            directory_name = _bounded_filesystem_component(base_directory_name, collision_suffix)
            directory_path = _contained_child_path(self.rcfg.regression_dir, directory_name)
            directory_lock = compile_cache.CompileDirectoryLock(directory_path + ".run.lock")
            if directory_lock.acquire(blocking=False):
                self._run_directory_lock = directory_lock
                if collision_index:
                    self.log.info("Run directory %s is in use; using %s", base_directory_name, directory_name)
                return directory_name, directory_path
            collision_index += 1

    def _remove_stale_wave_artifacts(self, wave_type):
        stale_wave_path = self.simulator.get_wave_artifact_path(self.job_dir, wave_type)
        if os.path.isdir(stale_wave_path) and not os.path.islink(stale_wave_path):
            shutil.rmtree(stale_wave_path)
        else:
            try:
                os.remove(stale_wave_path)
            except FileNotFoundError:
                pass
        try:
            os.remove(os.path.join(self.job_dir, "run_waves.sh"))
        except FileNotFoundError:
            pass

    def _release_run_directory_lock(self):
        directory_lock = getattr(self, "_run_directory_lock", None)
        if directory_lock is None:
            return
        directory_lock.release()
        self._run_directory_lock = None

    def _prepare_wave_viewer(self):
        wave_path = os.path.abspath(self.simulator.get_wave_artifact_path(self.job_dir, self.rcfg.options.wave_type))
        script_path = os.path.join(self.job_dir, "run_waves.sh")
        context = self.simulator.get_wave_view_script_options(wave_path, self.job_dir)
        context.update({
            "job_dir": self.job_dir,
            "wave_file_path": wave_path,
            "bazel_runfiles_dir": os.path.join(self.job_dir, "bazel_runfiles_main"),
        })
        context["wave_view_command"] = shlex.quote(context["wave_view_command"])
        sim_artifacts.write_executable_script(script_path, RUN_WAVE_TEMPLATE.render(context))
        self.wave_artifact_path = wave_path
        self.run_wave_script_path = script_path
        log.info("Run wave (available after dumping starts): %s", script_path)

    def pre_run(self):
        log.debug("Preparing test: %s:%s (Simulator: %s)", self.vcomper.name, self.name, self.simulator.get_name())

        profile = getattr(self.vcomper, "analog_profile", None)
        if profile and _analog_profile(profile["config"], profile["execution_root"])["key"] != profile["key"]:
            raise RuntimeError("analog_file inputs changed after scheduling; restart the regression")

        options = self.rcfg.options

        backend_seed = self.simulator.prepare_test_job(self)
        seed = options.seed
        if backend_seed is not None:
            seed = backend_seed
        elif self.planned_seed is not None:
            seed = self.planned_seed
        elif seed is None:
            seed = random.randint(0, (1 << 31) - 1) # xrun treats the seed as a signed integer
        self.seed = seed

        # The first iteration uses the base name; later test@N iterations remain distinct.
        # An optional --dir-suffix is the final component for named reruns and MSIE stages.
        simulation_directory_name = _format_simulation_directory_name(
            self.vcomper.name,
            self.simulator.get_name(),
            self.name,
            seed,
            self.iteration,
            self.rcfg.options.dir_suffix,
        )
        self.simname, self.job_dir = self._claim_run_directory(simulation_directory_name)
        self._log_path = os.path.join(self.job_dir, self.LOG_NAME)
        self.timeout_start_path = self._log_path

        # --- Create job directory immediately --- Required before simulator methods use it
        # Note: super().pre_run() might also try to create it, but -p makes it safe.
        # Ensure the PARENT regression directory exists first
        os.makedirs(self.rcfg.regression_dir, exist_ok=True)
        # Now create the specific job directory
        os.makedirs(self.job_dir, exist_ok=True)
        try:
            os.remove(self._log_path)
        except FileNotFoundError:
            pass
        if options.waves is not None:
            self._remove_stale_wave_artifacts(options.wave_type)

        # --- Super pre_run and Socket Logic ---
        super(TestJob, self).pre_run()
        self.simulator.prepare_test_directory(self)

        sim_opts = self.simulator.generate_sim_options(self, seed)

        socket_sidecars = []
        self.sidecar_process_groups_path = None
        runtime_options = self.btcj.dynamic_args(self.target)
        configured_simulator = runtime_options['simulator']
        if configured_simulator != self.simulator.get_name().upper():
            raise ValueError("Test cfg {} resolved simulator {} but simmer is running with {}.".format(
                self.target,
                configured_simulator,
                self.simulator.get_name().upper(),
            ))
        self.timeout = resolve_test_timeout_hours(
            runtime_options,
            options.timeout,
            getattr(options, "timeout_was_explicit", False),
        )
        log.debug("Resolved timeout for %s: %s hours", self.name, self.timeout)
        for socket_name, sidecar_command_template in runtime_options['sockets'].items():
            # AF_UNIX endpoint path limits are restrictive on supported workstation
            # OSes. Hash the stable job identity into /tmp so deep result paths work.
            socket_identity = os.path.join(self.job_dir, "{}.socket".format(socket_name))
            socket_endpoint_path = os.path.join("/tmp", sha1(socket_identity.encode('utf-8')).hexdigest())
            sim_opts += " " + shlex.join(["+SOCKET__{}={}".format(socket_name, socket_endpoint_path)])
            sidecar_command = sidecar_command_template.replace("{socket_file}", socket_endpoint_path)
            socket_sidecars.append((socket_name, sidecar_command, socket_endpoint_path))
        if socket_sidecars:
            self.sidecar_process_groups_path = os.path.join(self.job_dir, ".socket_sidecar_pgids")
            try:
                os.remove(self.sidecar_process_groups_path)
            except FileNotFoundError:
                pass

        # --- Add Test Name and Merge CLI/Bazel Options (Common Logic) ---
        sim_opts += " " + shlex.join(["+UVM_TESTNAME={}".format(runtime_options['uvm_testname'])])
        combined_sim_args = merge_test_runtime_sim_opts(runtime_options, options.sim_opts)
        sim_opts += ' ' + format_sim_opts_dict(combined_sim_args)
        log_check_args = format_log_check_args(runtime_options)

        pre_run_cmd = shlex.quote(runtime_options['pre_run']) if runtime_options['pre_run'] else ""

        default_capture_scope = getattr(options, 'wave_top', 'hdl_top')
        wave_database_path = self.job_dir

        wave_cmd_template = self.simulator.get_wave_cmd_template()
        wave_tcl_path = os.path.join(self.job_dir, "waves.tcl")

        if options.waves is not None and not getattr(options, "checkpoint", None):
            wave_capture_settings = self.simulator.get_wave_capture_options(self, wave_tcl_path)
            sim_opts += wave_capture_settings['sim_opts']
            wave_tcl_path = wave_capture_settings['wave_tcl_path']
            wave_database_path = wave_capture_settings['waves_db']
            default_capture_scope = wave_capture_settings['default_capture']

            probes = options.waves if options.waves != [] else [default_capture_scope]
            wave_delta_option = " -event" if options.wave_delta else ""

            # Simulator adapters own the template and artifact format; simmer
            # supplies only backend-neutral capture scopes and timing controls.
            wave_tcl_context = {
                'options': options,
                'job': self,
                'waves_db': wave_database_path,
                'probes': probes,
                'delta': wave_delta_option,
                'simulator_name': self.simulator.get_name(),
            }

            if wave_capture_settings.get('render_template', True):
                with open(wave_tcl_path, 'w') as filep:
                    filep.write(wave_cmd_template.render(**wave_tcl_context))

            if wave_capture_settings.get('driver_tcl_path'):
                driver_template = self.simulator.env.get_template(wave_capture_settings['driver_template'])
                with open(wave_capture_settings['driver_tcl_path'], 'w') as filep:
                    filep.write(
                        driver_template.render(wave_tcl_path=wave_tcl_path,
                                               timeout_request_path=self.timeout_request_path))

            self._prepare_wave_viewer()

        else:
            # GUI backends can still require a run Tcl even without wave capture.
            no_waves_tcl_path = os.path.join(self.job_dir, "nwaves.tcl")
            no_wave_capture_settings = self.simulator.get_no_wave_capture_options(self, no_waves_tcl_path)
            sim_opts += no_wave_capture_settings['sim_opts']
            tcl_commands = no_wave_capture_settings['tcl_commands']
            if tcl_commands:
                with open(no_waves_tcl_path, 'w') as filep:
                    filep.write("\n".join(tcl_commands))

        sim_opts = append_uvm_control_options(sim_opts, options)
        if options.gui:
            sim_opts += self.simulator.get_gui_command_options()

        # --- Runtime Args File (Delegate path) ---
        bazel_runtime_args_file = self.vcomper.bazel_runtime_args
        if os.path.exists(bazel_runtime_args_file):
            sim_opts += " " + shlex.join([
                "-f",
                sim_artifacts.runfiles_path(bazel_runtime_args_file, self.vcomper.bazel_runfiles_main),
            ])
        else:
            log.warning(f"Runtime args file not found: {bazel_runtime_args_file}")

        self.sim_opts = sim_opts.strip()
        log.debug("Final calculated sim opts: %s", self.sim_opts)

        # Keep command construction in the adapter so VCS and XRUN arguments do
        # not leak into this shared job orchestration path.
        simulation_command = self.simulator.get_sim_command(
            test_job=self,
            sim_opts=self.sim_opts,
            vcomp_job_dir=self.vcomper.job_dir,
            log_path=self._log_path,
        )
        log.debug("Full simulation command from simulator object: %s", simulation_command)

        options = self.rcfg.options
        sim_opts = self.sim_opts

        if not os.path.exists(self.job_dir):
            os.mkdir(self.job_dir)

        sim_template = self.simulator.get_sim_template()
        rerun_template = RERUN_TEMPLATE

        testscript_path = os.path.join(self.job_dir, "sim.sh")
        rerun_script_path = os.path.join(self.job_dir, "rerun.sh")
        check_test_path = sim_artifacts.materialize_python_script(check_test.__file__,
                                                                  os.path.join(self.job_dir, "check_test.py"))

        sim_working_dir = self.simulator.get_sim_working_dir(self)
        if getattr(options, "checkpoint", None):
            import vcs_checkpoint
            self.save_only = not options.save_and_continue
            if options.checkpoint_probes:
                self._prepare_wave_viewer()
            if socket_sidecars:
                raise ValueError("Checkpoint does not support socket sidecars")
            simulation_command = vcs_checkpoint.prepare(self, simulation_command, log_check_args, check_test_path)
        pre_sim_commands = self.simulator.get_pre_sim_commands(self)
        post_sim_commands = self.simulator.get_post_sim_commands(self)

        # This context remains backend-neutral. Simulator adapters provide the
        # command, working directory, and optional lifecycle hooks.
        script_context = {
            'job': self,
            'options': options,
            'vcomp_dir': self.vcomper.job_dir,
            'sim_opts': self.sim_opts,
            'seed': seed,
            'sockets': socket_sidecars,
            'pre_run_cmd': pre_run_cmd,
            'simulator_name': self.simulator.get_name(),
            'sim_working_dir': sim_working_dir,
            'simulation_command': simulation_command,
            'pre_sim_commands': pre_sim_commands,
            'post_sim_commands': post_sim_commands,
            'test_name_seed': getattr(self, 'test_name_seed', None),
            'check_test_path': check_test_path,
            'check_test_python': sys.executable,
            'log_check_args': log_check_args,
        }

        # Render sim.sh
        sim_artifacts.write_executable_script(testscript_path, sim_template.render(**script_context))
        log.debug('Created %s', testscript_path)

        # Render rerun.sh
        sim_artifacts.write_executable_script(
            rerun_script_path,
            rerun_template.render(
                project_dir=shlex.quote(self.rcfg.proj_dir),
                rerun_target=shlex.quote(self.target),
                seed=seed,
                reproduce_args=shlex.join(options.reproduce_args),
            ))
        log.debug('Created %s', rerun_script_path)

        # Create a symlink back the vcomp directory for easy reference
        replace_symlink(
            os.path.join(self.job_dir, '.vcomp'),
            self.vcomper.job_dir,
            cancel_check=self.raise_if_cancelled,
            use_lock=False,
        )

        if not self.rcfg.tidy:
            # Use relative path for symlink for portability
            last_sim_link_target = os.path.relpath(self.job_dir, start=os.getcwd())
            replace_symlink(".last_sim", last_sim_link_target, cancel_check=self.raise_if_cancelled)
            log.debug("Created link to sim dir as '.last_sim'")

        self.main_cmdline = shlex.join(['/usr/bin/env', 'bash', testscript_path])

    def post_run(self):
        options = self.rcfg.options
        run_wave_script_path = getattr(self, "run_wave_script_path", None)
        abs_wave_path = None
        super(TestJob, self).post_run()

        # Parse simulator statistics and simmer's duration marker from stdout.log.
        net_time_str, cps_str, self.simulation_duration_s = self._read_simulation_statistics()
        self.job_time = self.simulation_duration_s or 0
        sim_time_str = self._format_duration(self.job_time)
        total_time_str = self._get_total_time_str()
        time_stats_str = _format_time_stats(cps_str, net_time_str, sim_time_str, total_time_str)

        if self.job_lib.returncode != 0:
            # Use relative path for symlink for portability
            last_fail_link_target = os.path.relpath(self.job_dir, start=os.getcwd())
            replace_symlink(".last_fail", last_fail_link_target)

            log.debug("Created link to sim dir as '.last_fail'")
            log.error(
                "%s %s",
                self.rcfg.table_format(self.vcomper.name,
                                       self.name + ' ' + str(self.iteration),
                                       "FAILED {}".format(time_stats_str),
                                       indent=''), self._log_path)
            self.jobstatus = JobStatus.FAILED

            # Error message reading remains the same
            err_file_path = os.path.join(self.job_dir, "{}.err".format(self.LOG_NAME))
            if os.path.exists(err_file_path):
                with open(err_file_path) as errors:
                    self.error_message = errors.read()
            else:
                self.error_message = f"Sim failed (return code {self.job_lib.returncode}), no {self.LOG_NAME}.err found."

            # When output was suppressed the wrapper's own diagnostics went to
            # stderr.log instead of stdout, so point the user at it if it has
            # content. Nothing else surfaces this file for test jobs.
            self._report_wrapper_stderr()
        elif getattr(self, "save_only", False):
            log.info("CHECKPOINT_SAVED %s (test not completed)", options.checkpoint)
            self.jobstatus = JobStatus.PASSED # scheduler operation only
            self.error_message = None
        else: # PASSED
            if self.rcfg.tidy:
                log_path = ""
            else:
                log_path = self._log_path
            log.info(
                "%s %s",
                self.rcfg.table_format(self.vcomper.name,
                                       self.name + ' ' + str(self.iteration),
                                       "PASSED {} {}".format(time_stats_str,
                                                             datetime.datetime.now().strftime("%H:%M:%S")),
                                       indent=''), log_path)
            self.jobstatus = JobStatus.PASSED
            self.error_message = None
            if not os.path.exists(self._log_path):
                self.log.error("%s completed without simulation log %s", self, self._log_path)
                self.jobstatus = JobStatus.FAILED
                self.error_message = "Simulation completed without producing {}.".format(self._log_path)

        # Wave path logging (adjust based on actual file names if they differ)
        if options.waves is not None and (not getattr(options, "checkpoint", None)
                                          or getattr(options, "checkpoint_probes", None)):
            wave_path = self.job_dir
            abs_wave_path = self.simulator.get_wave_artifact_path(wave_path, options.wave_type)

            if os.path.exists(abs_wave_path):
                try:
                    os.chmod(abs_wave_path, 0o755)
                except OSError as exc:
                    log.debug("Could not chmod wave artifact %s: %s", abs_wave_path, exc)
                if run_wave_script_path:
                    log.info("Run wave: %s", run_wave_script_path)
            else:
                self.log.error("%s completed without expected wave artifact %s", self, abs_wave_path)
                if self.jobstatus != JobStatus.FAILED:
                    self.jobstatus = JobStatus.FAILED
                    self.error_message = "Wave capture completed without producing {}.".format(abs_wave_path)

        if self.jobstatus == JobStatus.FAILED:
            self.simulator.cleanup_test_coverage(self)

        sys.stdout.flush()
        simmer_results.record_test_job(
            getattr(self.rcfg, "simmer_results_run", None),
            self,
            waves_script=run_wave_script_path,
            waves_path=abs_wave_path,
        )

        if self.rcfg.tidy and self.jobstatus.successful:
            log.debug("tidy=%s removing %s", self.rcfg.tidy, self.job_dir)
            shutil.rmtree(self.job_dir, ignore_errors=True)
            last_sim_link_target = os.path.relpath(self.job_dir, start=os.getcwd())
            remove_symlink_if_target(".last_sim", last_sim_link_target)

        if self.simulator.should_spawn_test_job(self):
            self.job_lib.manager.add_job(self.clone())
        self._release_run_directory_lock()

    def launch_failed(self, exc):
        try:
            super().launch_failed(exc)
            self.error_message = str(exc)
            self.simulation_duration_s = None
            self.simulator.cleanup_test_coverage(self)
        finally:
            try:
                simmer_results.record_test_job(getattr(self.rcfg, "simmer_results_run", None), self)
            finally:
                self._release_run_directory_lock()

    def post_run_failed(self, exc):
        try:
            super().post_run_failed(exc)
            self.simulation_duration_s = None
            self.simulator.cleanup_test_coverage(self)
        finally:
            try:
                simmer_results.record_test_job(getattr(self.rcfg, "simmer_results_run", None), self)
            finally:
                self._release_run_directory_lock()

    def incomplete_shutdown(self, message):
        super().incomplete_shutdown(message)
        self.simulation_duration_s = None
        simmer_results.record_test_job(getattr(self.rcfg, "simmer_results_run", None), self)

    def cancel(self):
        self._release_run_directory_lock()

    @staticmethod
    def _format_duration(duration_s):
        hours = int(duration_s // 3600)
        minutes = int((duration_s % 3600) // 60)
        seconds = int(duration_s % 60)
        return "{:0d}:{:02d}:{:02d}".format(hours, minutes, seconds)

    def _get_total_time_str(self):
        return self._format_duration(self.duration_s)

    def _get_job_time_str(self):
        return self._format_duration(self.job_time)

    def _report_wrapper_stderr(self):
        """Surface the job wrapper's captured stderr after a test failure.

        When output is suppressed (`--no-stdout` or a multi-test run) the wrapper
        writes its own diagnostics to stderr, which the runner captures in
        `stderr.log`. Report that path when the file exists so the failure has a
        pointer to the wrapper's side of the story alongside the simulator log.
        """
        stderr_log_path = os.path.join(self.job_dir, "stderr.log")
        if not os.path.exists(stderr_log_path):
            return
        try:
            if os.path.getsize(stderr_log_path) == 0:
                return
        except OSError:
            return
        log.error("%s wrapper stderr in %s", self, stderr_log_path)

    def _read_simulation_duration(self):
        return self._read_simulation_statistics()[2]

    def _get_stats_from_log_file(self):
        return self._read_simulation_statistics()[:2]

    _TEST_DURATION_RE = re.compile(r'Test Duration:\s*(?P<duration>[0-9]+:[0-9]{2}:[0-9]{2})')
    _AVERAGE_CPS_RE = re.compile(r'Average cycles/sec:\s*(?P<cps>[0-9][0-9,]*(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)')
    _SIM_DURATION_RE = re.compile(r'^%I:sim: Simulation duration: (?P<duration>[0-9]+) seconds$')

    @staticmethod
    def _find_last_stat_match(data, marker, pattern, group_name, full_line=False):
        search_end = len(data)
        while search_end > 0:
            pos = data.rfind(marker, 0, search_end)
            if pos == -1:
                return None
            line_start = data.rfind(b'\n', 0, pos) + 1
            line_end = data.find(b'\n', pos)
            if line_end == -1:
                line_end = len(data)
            raw_line = data[line_start:line_end].decode('utf8', errors='ignore')
            for subline in reversed(raw_line.splitlines()):
                match = pattern.match(subline.strip()) if full_line else pattern.search(subline)
                if match:
                    return match.group(group_name)
            search_end = line_start
        return None

    def _read_simulation_statistics(self):
        """Collect all timing markers from EOF backward using mmap.rfind."""
        duration = None
        cps = None
        simulation_duration = None
        try:
            with open(self._log_path, 'rb') as log_file:
                if os.fstat(log_file.fileno()).st_size == 0:
                    return None, None, None
                with mmap.mmap(log_file.fileno(), 0, access=mmap.ACCESS_READ) as data:
                    duration = self._find_last_stat_match(data, b'Test Duration:', self._TEST_DURATION_RE, 'duration')
                    cps = self._find_last_stat_match(data, b'Average cycles/sec:', self._AVERAGE_CPS_RE, 'cps')
                    sim_duration_str = self._find_last_stat_match(data,
                                                                  b'%I:sim: Simulation duration:',
                                                                  self._SIM_DURATION_RE,
                                                                  'duration',
                                                                  full_line=True)
                    if sim_duration_str is not None:
                        simulation_duration = int(sim_duration_str)
        except OSError:
            return None, None, None
        if duration is not None:
            hours, minutes, seconds = map(int, duration.split(':'))
            self.net_time = 3600 * hours + 60 * minutes + seconds
        return duration, cps, simulation_duration

    @property
    def log_path(self):
        if self.jobstatus.completed:
            return self._log_path
        else:
            return "<incomplete>"


def resolve_report_root(rcfg, options):
    configured_root = options.report_dir
    if configured_root:
        return os.path.abspath(os.path.expanduser(configured_root))
    return os.path.join(rcfg.regression_dir, "regression_results")


class _TerminationRequested(BaseException):
    """Unwind to the normal shutdown path without treating SIGTERM as Ctrl-C."""

    def __init__(self, signum):
        self.signum = signum
        super().__init__(signal.Signals(signum).name)


class _HandleTermination:
    """Install the CLI's SIGTERM handler, restoring an embedding caller's handler."""

    @staticmethod
    def _handle(signum, _frame):
        # No logging or cleanup in the handler: those may hold interrupted locks.
        raise _TerminationRequested(signum)

    def __enter__(self):
        self._previous_handler = signal.signal(signal.SIGTERM, self._handle)
        return self

    def __exit__(self, _exc_type, _exc_value, _traceback):
        signal.signal(signal.SIGTERM, self._previous_handler)


def _interrupt_reason(interrupt):
    signum = getattr(interrupt, "signum", signal.SIGINT)
    return signal.Signals(signum).name, 128 + signum


class _IgnoreAdditionalInterrupts:
    """Ignore repeated Ctrl-C/SIGTERM during bounded shutdown and final output."""

    def __enter__(self):
        self._previous_handlers = {}
        for signum in (signal.SIGINT, signal.SIGTERM):
            self._previous_handlers[signum] = signal.signal(signum, signal.SIG_IGN)
        return self

    def __exit__(self, _exc_type, _exc_value, _traceback):
        for signum, previous_handler in self._previous_handlers.items():
            signal.signal(signum, previous_handler)


class _SharedRuntimeCleanup:
    """Run backend shared-runtime cleanup at most once for this invocation."""

    def __init__(self, simulator, vcomp_jobs):
        self._simulator = simulator
        self._vcomp_jobs = vcomp_jobs
        self.attempted = False

    def cleanup(self):
        if self.attempted:
            return False
        self.attempted = True
        self._simulator.cleanup_shared_runtime_artifacts(self._vcomp_jobs)
        return True


def _flush_interrupt_logs(rcfg, jm):
    """Flush Python-owned logs before prompting or changing process state."""
    if jm is not None:
        jm.flush_output_streams()
    for handler in getattr(rcfg.log, "handlers", ()):
        try:
            handler.flush()
        except Exception as exc:
            rcfg.log.warning("Could not flush a simmer log handler: %s", exc)
    sys.stdout.flush()
    sys.stderr.flush()


def _log_interrupt_status(rcfg, jm):
    snapshot = jm.status_snapshot()
    rcfg.log.info(
        "Scheduler status: %s; %d queued, %d launching, %d active, %d finalizing, %d done, %d skipped",
        "paused" if snapshot["paused"] else "running",
        len(snapshot["queued"]),
        len(snapshot["launching"]),
        len(snapshot["active"]),
        len(snapshot["finalizing"]),
        len(snapshot["done"]),
        len(snapshot["skipped"]),
    )
    for state in ("launching", "active", "finalizing"):
        for job in snapshot[state]:
            log_path = getattr(job, "_log_path", None) or vars(job).get("log_path")
            if log_path:
                rcfg.log.info("  %-10s %s; log: %s", state, job, log_path)
            else:
                rcfg.log.info("  %-10s %s; directory: %s", state, job, getattr(job, "job_dir", "-"))


def _prompt_interrupt_action(rcfg, jm, input_fn=None, interactive=None):
    """Return ``stop`` or ``continue`` after handling an interactive Ctrl-C."""
    _flush_interrupt_logs(rcfg, jm)
    if interactive is None:
        interactive = sys.stdin.isatty()
    if not interactive:
        rcfg.log.info("Keyboard interrupt on non-interactive input; stopping jobs.")
        return "stop"
    if input_fn is None:
        input_fn = input

    while True:
        try:
            choice = input_fn("\nInterrupt: [s] stop  [p] pause  [c] continue  [i] status/logs\n"
                              "Select [s]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return "stop"
        if choice in ("", "s", "stop", "q", "quit"):
            return "stop"
        if choice in ("c", "continue"):
            rcfg.log.info("Continuing regression.")
            return "continue"
        if choice in ("i", "info", "status", "l", "logs"):
            _log_interrupt_status(rcfg, jm)
            continue
        if choice not in ("p", "pause"):
            print("Unknown selection. Choose stop, pause, continue, or status/logs.")
            continue

        paused_count = jm.pause()
        _flush_interrupt_logs(rcfg, jm)
        rcfg.log.info("Regression paused; %d active process group(s) stopped. Job artifacts are preserved.",
                      paused_count)
        _log_interrupt_status(rcfg, jm)
        while True:
            try:
                paused_choice = input_fn("\nPaused: [r] resume  [s] stop  [i] status/logs\n"
                                         "Select [r]: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                print()
                return "stop"
            if paused_choice in ("", "r", "resume", "c", "continue"):
                resumed_count = jm.resume()
                rcfg.log.info("Regression resumed; %d active process group(s) continued.", resumed_count)
                return "continue"
            if paused_choice in ("s", "stop", "q", "quit"):
                return "stop"
            if paused_choice in ("i", "info", "status", "l", "logs"):
                _log_interrupt_status(rcfg, jm)
                continue
            print("Unknown selection. Choose resume, stop, or status/logs.")


def _wait_for_jobs(jm, rcfg):
    while True:
        try:
            jm.wait()
            return
        except KeyboardInterrupt:
            if _prompt_interrupt_action(rcfg, jm) == "stop":
                raise


def _active_run_snapshot(rcfg, vcomp_jobs, jm, total_tests, regression_log_path):
    """Build a compact run-level snapshot without exposing multi-test details."""
    scheduler = jm.status_snapshot()
    active_jobs = set(scheduler["launching"] + scheduler["active"] + scheduler["finalizing"])
    test_jobs = [job for icfgs, _ in rcfg.all_vcomp.values() for icfg in icfgs for job in icfg.jobs]
    finished_tests = sum(1 for job in test_jobs if job.jobstatus.completed)
    active_tests = sum(1 for job in test_jobs if job in active_jobs)
    queued_tests = max(0, total_tests - finished_tests - active_tests)
    simulation_started = bool(active_tests or finished_tests
                              or any(getattr(job, "job_start_time", None) is not None for job in test_jobs))
    if scheduler["paused"]:
        status = "PAUSED"
    elif simulation_started and not rcfg.options.no_run:
        status = "RUNNING"
    else:
        status = "COMPILING"
    result_log = None
    if total_tests == 1:
        result_log = next((getattr(job, "_log_path", None) for job in test_jobs if getattr(job, "_log_path", None)),
                          None)
    return {
        "status": status,
        "finished_tests": finished_tests,
        "active_tests": active_tests,
        "queued_tests": queued_tests,
        "compile_logs": [job.log_path for job in vcomp_jobs.values()],
        "result_log": result_log,
        "regression_log": regression_log_path,
    }


def main(rcfg, options, active_run=None):
    """
    Parameters
    ----------
    rcfg : RegressionConfig
         The main configuration knob for the regression
    options: argparse.Namespace
         Parsed command-line options
    """
    uname = os.uname()
    rcfg.log.info("Running on %s", uname[1])
    compile_args_file = getattr(options, "compile_args_file", None)
    if compile_args_file and not os.path.isabs(compile_args_file):
        options.compile_args_file = os.path.abspath(os.path.join(rcfg.proj_dir, compile_args_file))
    resolve_run_simulator(rcfg, options)
    save_only = False
    if getattr(options, "checkpoint", None):
        import vcs_checkpoint
        try:
            vcs_checkpoint.reserve(rcfg, options)
        except (OSError, ValueError) as exc:
            sys.exit("Checkpoint: " + str(exc))
        save_only = not options.save_and_continue

    # --- Instantiate the selected simulator ---
    jm = None
    try:
        # Pass the global Jinja environment.
        simulator = get_simulator(options, rcfg, jinja2_env)
        simulator.validate_resolved_options()
        simulator.validate_run_options(len(rcfg.all_vcomp))
        rcfg.log.info("Using Simulator: %s", simulator.get_name().upper())
    except ValueError as e:
        rcfg.log.critical(str(e))
        sys.exit(1)
    # ---

    vcomp_jobs = {}
    shared_runtime_cleanup = _SharedRuntimeCleanup(simulator, vcomp_jobs)
    btcj_jobs = []
    btbj_jobs = []
    trd = []
    webroot_path = resolve_report_root(rcfg, options)
    dynamic_test_plan = simulator.uses_dynamic_test_plan()
    workflow_finalize_failed = False
    coverage_merge_failed = False
    coverage_log_errors = 0

    rcfg.all_vcomp = seed_plan.ordered_regression_tests(rcfg.all_vcomp)
    planned_seeds = {}
    if not dynamic_test_plan and options.seed is None:
        planned_seeds = seed_plan.plan_test_seeds(rcfg.all_vcomp, options.python_seed)
    if options.python_seed is not None:
        log.info("Set python random seed to %s", options.python_seed)

    analog_profiles = _load_analog_profiles(rcfg, options)
    runtime_vcomp = {}
    for vcomp, test_list in rcfg.all_vcomp.items():
        btbj = None
        for profile, group_tests in _group_analog_tests(test_list, analog_profiles):
            tests = []
            icfgs = []
            vcomper = VCompJob(rcfg, vcomp, simulator, analog_profile=profile)
            variant_key = vcomp + ("__analog_" + profile["key"][:20] if profile else "")
            vcomp_jobs[variant_key] = vcomper

            if btbj is None:
                btbj = job_lib.BazelTBJob(
                    rcfg,
                    vcomp,
                    vcomper,
                    additional_targets=test_list.keys(),
                    prebuilt_targets=getattr(rcfg, "discovery_prebuilt_targets", ()),
                )
                btbj_jobs.append(btbj)
            else:
                vcomper.add_dependency(btbj)

            btcj = job_lib.BazelTestCfgJob(rcfg, group_tests.keys(), vcomper, prebuilt=True)
            btcj_jobs.append(btcj)
            for test, iterations in group_tests.items():
                icfg = rv_utils.IterationCfg(iterations)
                icfgs.append(icfg)

                planned_iterations = [None] if dynamic_test_plan else range(1, iterations + 1)
                for iteration in planned_iterations:
                    planned_seed = None
                    if not dynamic_test_plan and options.seed is None:
                        planned_seed = planned_seeds[(vcomp, test, iteration)]
                    t = TestJob(rcfg,
                                test,
                                vcomper=vcomper,
                                icfg=icfg,
                                btcj=btcj,
                                simulator=simulator,
                                iteration=iteration,
                                planned_seed=planned_seed)
                    tests.append(t)
                    t.add_dependency(btcj)

            runtime_vcomp[variant_key] = (icfgs, tests)

    # Downstream summary/report/coverage consumers index vcomp_jobs using these
    # keys. Keep one result group per actual compile job, including failed jobs.
    # Discovery labels, Bazel targets and planned seed keys above remain public.
    rcfg.all_vcomp = runtime_vcomp

    workflow_jobs = simulator.create_regression_jobs(vcomp_jobs)

    suppress_via_vcomp_jobs = False
    if len(vcomp_jobs) > 1:
        [setattr(vj, 'suppress_output', True) for vj in vcomp_jobs.values()]
        suppress_via_vcomp_jobs = True
        log.info("Suppressing output due to multiple vcomp begin run")

    total_tests = sum([icfg.target for _, (icfgs, _) in rcfg.all_vcomp.items() for icfg in icfgs])
    if total_tests > 1:
        if options.gui:
            rcfg.log.critical("--gui can only be used on one test at a time")
            sys.exit(1)
        if options.seed is not None:
            rcfg.log.critical("--seed can only be used if a single test is run")
            sys.exit(1)
    regression_log_path = None
    if total_tests > 1 and not options.no_run:
        regression_log_path = rv_utils.prepare_regression_log(rcfg)
    if active_run is not None:
        active_run.update(
            regression_dir=rcfg.regression_dir,
            status="COMPILING",
            planned_tests=total_tests,
            finished_tests=0,
            active_tests=0,
            queued_tests=total_tests,
            compile_logs=[job.log_path for job in vcomp_jobs.values()],
            regression_log=regression_log_path,
        )

    rcfg.simmer_results_run = None
    if not options.no_run and not save_only:
        rcfg.simmer_results_run = simmer_results.create_run(
            getattr(options, "simmer_argv", sys.argv),
            rcfg,
            total_tests,
            run_context=active_run.history_context() if active_run is not None else None,
        )

    try:
        jm_opts = {
            'idle_print_seconds': options.idle_print_seconds,
            'quit_count': options.quit_count,
            'active_job_limit': get_active_job_limit(options, rcfg, simulator),
        }
        jm = job_lib.JobManager(jm_opts, log)
        simulator.prepare_regression_runtime(vcomp_jobs)

        for job in btbj_jobs:
            if options.no_compile or options.no_bazel:
                job.jobstatus = JobStatus.TO_BE_BYPASSED
            jm.add_job(job)

        for vcomp, vcomper in vcomp_jobs.items():
            if options.no_compile:
                vcomper.jobstatus = JobStatus.TO_BE_BYPASSED
            jm.add_job(vcomper)

        for workflow_job in workflow_jobs:
            jm.add_job(workflow_job)

        for btcj in btcj_jobs:
            if options.no_run:
                btcj.jobstatus = JobStatus.TO_BE_BYPASSED
            elif options.no_bazel:
                btcj.jobstatus = JobStatus.TO_BE_BYPASSED
                jm.add_job(btcj)
            else:
                jm.add_job(btcj)

        for vcomp, (icfgs, test_list) in rcfg.all_vcomp.items():
            tests = test_list
            suppress_via_tests = False
            if len(tests) > 1:
                if options.gui:
                    rcfg.log.critical("--gui can only be used on one bench/test at a time")
                if options.seed:
                    rcfg.log.critical("--seed can only be used on one bench/test at a time")
                    sys.exit(1)
                log.info("Suppressing output due to multiple tests begin run")
                suppress_via_tests = True

            [setattr(t, 'suppress_output', suppress_via_tests or suppress_via_vcomp_jobs) for t in tests]

            tests_to_queue = []
            for test in tests:
                if options.no_run:
                    test.jobstatus = JobStatus.TO_BE_BYPASSED
                elif not dynamic_test_plan:
                    tests_to_queue.append(test)
            if tests_to_queue:
                jm.add_jobs(tests_to_queue)

        if active_run is not None:
            active_run.start_watching(
                lambda: _active_run_snapshot(rcfg, vcomp_jobs, jm, total_tests, regression_log_path))
        _wait_for_jobs(jm, rcfg)
        if active_run is not None:
            active_run.stop_watching()
            final_state = _active_run_snapshot(rcfg, vcomp_jobs, jm, total_tests, regression_log_path)
            final_state["status"] = "FINALIZING"
            active_run.update(**final_state)
        jm.stop()
        if options.no_run:
            rcfg.log.info("run_test:main(): --no_run option selected, exiting")

    except (KeyboardInterrupt, _TerminationRequested) as interrupt:
        with _IgnoreAdditionalInterrupts():
            reason, exit_code = _interrupt_reason(interrupt)
            log.info("Received %s, attempting to shutdown jobs.", reason)
            if active_run is not None:
                active_run.stop_watching()
                active_run.update(status="STOPPING")
            shutdown_complete = True
            if jm is not None:
                try:
                    shutdown_complete = jm.kill()
                except Exception as exc:
                    shutdown_complete = False
                    log.error("Job shutdown reported an error: %s", exc)
            finalize_interrupted_run(
                rcfg,
                simulator,
                vcomp_jobs,
                jm=jm,
                cleanup_shared_runtime=shutdown_complete,
                shared_runtime_cleanup=shared_runtime_cleanup,
                reason=reason,
            )
            _flush_interrupt_logs(rcfg, jm)
            log.error("Exiting due to %s (status %s)", reason, exit_code)
            raise SystemExit(exit_code)

    workflow_finalize_failed = False
    regression_log_path = getattr(rcfg, "regression_log_path", regression_log_path)
    post_processing_complete = False
    post_processing_interrupted = False
    total_failures = 0
    unsafe_runtime = True
    try:
        unsafe_runtime = jm.shutdown_incomplete
        if unsafe_runtime:
            workflow_finalize_failed = True
            log.error("Skipping backend finalization because a process group could not be reaped")
        else:
            workflow_finalize_failed = simulator.finalize_regression_workflow()
        if not save_only:
            regression_log_path = rv_utils.print_summary(rcfg, vcomp_jobs, jm, trd)

        category_stats = None
        if options.category_cfg is not None:
            category_stats = rv_utils.calc_category_stats(rcfg)
            rv_utils.print_category_summary(category_stats, rcfg.log, rv_utils.LOGGER_INDENT)

        report_header = {}
        if options.report and not unsafe_runtime:
            if simulator.coverage_enabled():
                errors_before_coverage = rcfg.log.error_count
                coverage_merge_failed = rcfg._profile_step(
                    "coverage_merge",
                    "merge simulator coverage databases",
                    lambda: simulator.run_report_coverage_merge(vcomp_jobs),
                )
                coverage_log_errors = rcfg.log.error_count - errors_before_coverage

            report_header = rv_utils.get_report_header(rcfg)
            rrt = regression_report.RegressionReport(rcfg, report_jinja2_env, webroot_path)
            report_root = os.path.join(webroot_path, "regression_report")
            project_lock_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", report_header['project_name'])
            project_lock_path = os.path.join(report_root, ".{}.lock".format(project_lock_name))
            index_lock_path = os.path.join(report_root, ".index.lock")
            os.makedirs(report_root, exist_ok=True)
            rrt.prepare(report_header, trd, simulator.collect_coverage_data(vcomp_jobs), category_stats)
            with open(project_lock_path, "w") as report_lock:
                import fcntl
                fcntl.flock(report_lock, fcntl.LOCK_EX)
                rrt.render_regression_page()
            with open(index_lock_path, "w") as report_lock:
                fcntl.flock(report_lock, fcntl.LOCK_EX)
                rrt._refresh_project_info()
                dashboard = rrt.dashboard_data()
                rrt.render_bench_page(dashboard=dashboard, refresh=False)
                rrt.render_home_page(dashboard=dashboard, refresh=False)
                rrt.write_run_launcher(os.environ.get("SIMMER_REPORT_URL"))

        rv_utils.print_simmer_profile(rcfg, jm)

        failures = {}
        for bench, (icfgs, test_list) in rcfg.all_vcomp.items():
            failures[bench] = sum([j.jobstatus == JobStatus.FAILED for icfg in icfgs for j in icfg.jobs])
            if options.report and not unsafe_runtime:
                report_path = os.path.join(report_root, report_header['project_name'],
                                           bench.split(":")[1], "index.html")
                report_url = os.environ.get("SIMMER_REPORT_URL")
                if report_url:
                    log.info("Report at: %s/%s/%s", report_url.rstrip("/"), report_header['project_name'],
                             bench.split(":")[1])
                else:
                    log.info("Report at: %s", report_path)

        for message in getattr(rcfg, "deferred_messages", []):
            log.info(message)

        if unsafe_runtime:
            log.error("Skipping shared runtime cleanup because a process group could not be reaped")
        else:
            shared_runtime_cleanup.cleanup()
        total_failures = sum(failures.values())
        post_processing_complete = True
    except (KeyboardInterrupt, _TerminationRequested) as interrupt:
        post_processing_interrupted = True
        with _IgnoreAdditionalInterrupts():
            reason, exit_code = _interrupt_reason(interrupt)
            _flush_interrupt_logs(rcfg, jm)
            finalize_interrupted_run(
                rcfg,
                simulator,
                vcomp_jobs,
                jm=jm,
                cleanup_shared_runtime=not unsafe_runtime,
                shared_runtime_cleanup=shared_runtime_cleanup,
                reason=reason,
            )
            log.error("Exiting due to %s during regression finalization (status %s)", reason, exit_code)
            raise SystemExit(exit_code)
    finally:
        if not post_processing_interrupted and getattr(rcfg, "simmer_results_run", None) is not None:
            try:
                simmer_results.finalize_run(
                    rcfg.simmer_results_run,
                    regression_log_path=regression_log_path,
                    backend_finalize_failed=(workflow_finalize_failed or not post_processing_complete
                                             or rcfg.log.error_count > coverage_log_errors),
                    coverage_merge_failed=(coverage_merge_failed or coverage_log_errors > 0),
                )
                persist_simmer_results(rcfg)
            except (KeyboardInterrupt, _TerminationRequested) as interrupt:
                with _IgnoreAdditionalInterrupts():
                    reason, exit_code = _interrupt_reason(interrupt)
                    _flush_interrupt_logs(rcfg, jm)
                    finalize_interrupted_run(
                        rcfg,
                        simulator,
                        vcomp_jobs,
                        jm=jm,
                        cleanup_shared_runtime=not unsafe_runtime,
                        shared_runtime_cleanup=shared_runtime_cleanup,
                        reason=reason,
                    )
                    log.error("Exiting due to %s during history persistence (status %s)", reason, exit_code)
                    raise SystemExit(exit_code)

    if workflow_finalize_failed or coverage_merge_failed:
        log.info("Exiting with status 1 due to backend finalization or coverage merge failure.")
        sys.exit(1)
    if total_failures > 0:
        log.info(f"Exiting with status 1 due to {total_failures} test failure(s).")
        sys.exit(1)
    if rcfg.log.error_count > 0:
        log.info(f"Exiting with status 1 due to {rcfg.log.error_count} error(s).")
        sys.exit(1)
    else:
        if save_only:
            if not os.path.isfile(os.path.join(rcfg.regression_dir, "manifest.json")):
                sys.exit("Save did not produce a ready checkpoint")
            log.info("Checkpoint saved; restore with simmer --restore %s", options.checkpoint)
        else:
            log.info("All tests passed.")
        sys.exit(0)


def persist_simmer_results(rcfg, fatal=True):
    """Persist local history; inability to do so is a command failure."""
    if not simmer_results.should_save_run(rcfg.simmer_results_run):
        return True
    try:
        simmer_results.save_run(rcfg.proj_dir, rcfg.simmer_results_run)
    except Exception as exc:
        if fatal:
            rcfg.log.critical("Failed to write simmer results: %s", exc)
        else:
            rcfg.log.error("Failed to write interrupted simmer results: %s", exc)
        return False
    return True


def finalize_interrupted_run(rcfg,
                             simulator,
                             vcomp_jobs,
                             jm=None,
                             cleanup_shared_runtime=True,
                             shared_runtime_cleanup=None,
                             reason="SIGINT"):
    """Clean, record, and print a final snapshot after Ctrl-C stop or SIGTERM."""
    if cleanup_shared_runtime:
        try:
            if shared_runtime_cleanup is None:
                simulator.cleanup_shared_runtime_artifacts(vcomp_jobs)
            else:
                shared_runtime_cleanup.cleanup()
        except Exception as exc:
            rcfg.log.error("Failed to clean shared runtime artifacts after interrupt: %s", exc)
    else:
        rcfg.log.warning("Skipping shared runtime cleanup because some jobs have not stopped")

    run = getattr(rcfg, "simmer_results_run", None)
    # --no-run has no persisted test history, but still needs a compile snapshot.
    persist_run = run is not None
    if run is None:
        run = {"planned_tests": 0, "tests": [], "compile": [], "launch_failures": []}
    if jm is not None:
        for job in jm.interrupted_jobs:
            if isinstance(job, TestJob) and job.job_start_time is not None:
                simmer_results.record_test_job(run, job, status="INTERRUPTED", simulation_started=True)
            elif isinstance(job, VCompJob):
                if (cleanup_shared_runtime and getattr(getattr(rcfg, "options", None), "vcs_profile", False)
                        and job.job_start_time is not None):
                    try:
                        job.compile_metrics = simulator.collect_compile_metrics(job)
                    except Exception as exc:
                        rcfg.log.warning("Unable to collect interrupted compile metrics for %s: %s", job, exc)
                simmer_results.record_compile_job(run, job, status="INTERRUPTED")
    simmer_results.finalize_run(
        run,
        regression_log_path=getattr(rcfg, "regression_log_path", None),
        backend_finalize_failed=True,
    )
    try:
        if persist_run:
            persist_simmer_results(rcfg, fatal=False)
    finally:
        # Use this invocation's full in-memory snapshot, not condensed history.
        for line in simmer_results.format_interrupted_summary(run,
                                                              reason=reason,
                                                              shutdown_complete=cleanup_shared_runtime).splitlines():
            rcfg.log.info("%s", line)
        rv_utils.print_interrupted_profiles(rcfg, jm, vcomp_jobs, shutdown_complete=cleanup_shared_runtime)


def _run_regression_cli(options, logger):
    """Cover discovery/startup as well as the scheduler with SIGTERM handling."""
    with _HandleTermination():
        active_run = None
        rcfg = None
        try:
            if not options.discovery_only:
                active_run = simmer_state.ActiveRun(options.proj_dir, options.simmer_argv, logger=logger)
            rcfg = regression.RegressionConfig(options, logger)
            main(rcfg, options, active_run=active_run)
        except (KeyboardInterrupt, _TerminationRequested) as interrupt:
            # The scheduler/finalizer handles its own interruptions. This covers
            # discovery and setup before a managed job graph exists.
            with _IgnoreAdditionalInterrupts():
                reason, exit_code = _interrupt_reason(interrupt)
                run = getattr(rcfg, "simmer_results_run", None)
                for line in simmer_results.format_interrupted_summary(run, reason=reason).splitlines():
                    logger.info("%s", line)
                if run is None:
                    logger.info("Interrupted during discovery/startup; scheduled simulation results are not available.")
                logger.error("Exiting due to %s (status %s)", reason, exit_code)
                sys.stdout.flush()
                sys.stderr.flush()
                raise SystemExit(exit_code)
        finally:
            if active_run is not None:
                with _IgnoreAdditionalInterrupts():
                    active_run.close()


if __name__ == '__main__':
    if any(a.split("=")[0] in ("--restore", "--list-checkpoints", "--delete-checkpoint") for a in sys.argv[1:]):
        import vcs_checkpoint
        project = os.environ.get("PROJ_DIR", os.getcwd())
        sys.exit(vcs_checkpoint.manage(sys.argv[1:], rv_utils.calc_simresults_location(project), project))
    options = parse_args(sys.argv[1:])
    if options.status:
        simmer_state.print_status(options.proj_dir)
        sys.exit(0)
    if options.history is not None:
        history_use_color = True if options.use_color else None
        simmer_results.print_history(
            options.proj_dir,
            options.history,
            use_color=history_use_color,
            bench=options.history_bench,
            failed_only=options.history_fail,
        )
        sys.exit(0)
    options.simmer_argv = sys.argv[:]
    verbosity = cmn_logging.DEBUG if options.tool_debug else cmn_logging.INFO
    log = cmn_logging.build_logger("sim", level=verbosity, use_color=options.use_color, filehandler="simmer.log")
    _run_regression_cli(options, log)

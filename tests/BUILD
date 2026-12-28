# vim: set ft=bzl :
load("@buildifier_prebuilt//:rules.bzl", "buildifier")
load("@rules_python//python:defs.bzl", "py_test")
load(":vcs_unit_args_test.bzl", "vcs_unit_args_test_suite")

vcs_unit_args_test_suite(name = "vcs_unit_args_test")

buildifier(
    name = "buildifier_format_diff",
    diff_command = "diff",
    mode = "diff",
)

buildifier(
    name = "buildifier_lint",
    lint_mode = "warn",
    lint_warnings = [
        "-function-docstring-args",
        "-function-docstring",
    ],
    mode = "fix",
)

py_test(
    name = "analog_file_test",
    timeout = "short",
    srcs = ["analog_file_test.py"],
    data = [
        "//bin:simmer.py",
        "//verilog/private:dv.bzl",
    ],
)

py_test(
    name = "args_parser_validation_test",
    timeout = "short",
    srcs = ["args_parser_validation_test.py"],
    deps = ["//bin:args_parser_lib"],
)

py_test(
    name = "bazel_profile_test",
    timeout = "short",
    srcs = ["bazel_profile_test.py"],
    deps = ["//lib:bazel_profile"],
)

py_test(
    name = "check_test_test",
    timeout = "short",
    srcs = ["check_test_test.py"],
    deps = ["//bin:check_test_lib"],
)

py_test(
    name = "cmn_logging_test",
    timeout = "short",
    srcs = ["cmn_logging_test.py"],
    deps = ["//lib:cmn_logging"],
)

py_test(
    name = "compile_cache_test",
    timeout = "short",
    srcs = ["compile_cache_test.py"],
    deps = ["//lib:compile_cache"],
)

py_test(
    name = "compile_build_lease_test",
    timeout = "short",
    srcs = ["compile_build_lease_test.py"],
    deps = ["//lib:compile_cache"],
)

py_test(
    name = "compile_input_digest_test",
    timeout = "short",
    srcs = ["compile_input_digest_test.py"],
    deps = [
        "//lib:compile_cache",
        "//verilog/private:compile_input_digest_lib",
    ],
)

py_test(
    name = "coverage_data_test",
    timeout = "short",
    srcs = ["coverage_data_test.py"],
    deps = ["//lib:coverage_data"],
)

py_test(
    name = "vcs_checkpoint_test",
    timeout = "short",
    srcs = ["vcs_checkpoint_test.py"],
    data = ["//bin:vcs_checkpoint.py"],
)

py_test(
    name = "vcs_coverage_test",
    timeout = "short",
    srcs = ["vcs_coverage_test.py"],
    data = [
        "//bin:simmer.py",
        "//bin:templates/run_coverage_template.sh.j2",
        "//bin:templates/vcs_cov_merge_template.sh.j2",
    ],
    deps = [
        "//bin:args_parser_lib",
        "//bin:check_test_lib",
        "//lib:cmn_logging",
        "//lib:compile_cache",
        "//lib:job_lib",
        "//lib:regression",
        "//lib:regression_report",
        "//lib:runtime_options",
        "//lib:rv_utils",
        "//lib:seed_plan",
        "//lib:sim_artifacts",
        "//lib:simmer_results",
        "//lib:simmer_state",
        "//lib/simulators",
    ],
)

py_test(
    name = "vcs_coverage_incremental_test",
    timeout = "short",
    srcs = ["vcs_coverage_incremental_test.py"],
    data = [
        "//bin:templates/run_coverage_template.sh.j2",
        "//bin:templates/vcs_cov_merge_template.sh.j2",
    ],
    deps = [
        "//bin:args_parser_lib",
        "//lib:job_lib",
        "//lib:vcs_coverage",
        "//lib/simulators",
    ],
)

py_test(
    name = "vcs_home_resolution_test",
    timeout = "short",
    srcs = ["vcs_home_resolution_test.py"],
    deps = [
        "//bin:args_parser_lib",
        "//lib/simulators",
    ],
)

py_test(
    name = "docs_test",
    timeout = "short",
    srcs = ["docs_test.py"],
    data = [
        "//:README.md",
        "//docs:analog_file.md",
        "//docs:defs.md",
        "//docs:eda_workflow_review.md",
        "//docs:examples/vcs_fsdb_dump.tcl",
        "//docs:simmer_vcs_xcelium.md",
        "//docs:simulator_migration_checklist.md",
        "//docs:xrun_parallel.md",
        "//verilog:defs.bzl",
        "//verilog/private:dv.bzl",
    ],
)

py_test(
    name = "external_python_deps_test",
    timeout = "short",
    srcs = ["external_python_deps_test.py"],
    data = [
        "//:WORKSPACE",
        "//bin:BUILD",
        "//lib:BUILD",
        "//lib/simulators:BUILD",
    ],
)

py_test(
    name = "job_manager_launch_test",
    timeout = "short",
    srcs = ["job_manager_launch_test.py"],
    deps = [
        "//lib:job_lib",
        "//lib:rv_utils",
    ],
)

py_test(
    name = "lint_parser_test",
    timeout = "short",
    srcs = ["lint_parser_test.py"],
    deps = [
        "//bin:lint_parser_ascent",
        "//bin:lint_parser_hal",
    ],
)

py_test(
    name = "normalize_runfiles_flist_test",
    timeout = "short",
    srcs = ["normalize_runfiles_flist_test.py"],
    deps = ["//bin:normalize_runfiles_flist_lib"],
)

py_test(
    name = "regression_discovery_test",
    timeout = "short",
    srcs = ["regression_discovery_test.py"],
    deps = [
        "//lib:cmn_logging",
        "//lib:discovery_inputs",
        "//lib:regression",
        "//lib:simmer_results",
    ],
)

py_test(
    name = "regression_report_test",
    timeout = "short",
    srcs = ["regression_report_test.py"],
    data = ["//bin:regression_report_templates"],
    deps = ["//lib:regression_report"],
)

py_test(
    name = "runtime_options_test",
    timeout = "short",
    srcs = ["runtime_options_test.py"],
    deps = ["//lib:runtime_options"],
)

py_test(
    name = "seed_plan_test",
    timeout = "short",
    srcs = ["seed_plan_test.py"],
    deps = ["//lib:seed_plan"],
)

py_test(
    name = "sim_artifacts_test",
    timeout = "short",
    srcs = ["sim_artifacts_test.py"],
    deps = ["//lib:sim_artifacts"],
)

py_test(
    name = "simmer_results_test",
    timeout = "short",
    srcs = ["simmer_results_test.py"],
    deps = ["//lib:simmer_results"],
)

py_test(
    name = "simmer_state_test",
    timeout = "short",
    srcs = ["simmer_state_test.py"],
    deps = ["//lib:simmer_state"],
)

py_test(
    name = "simmer_runtime_hardening_test",
    timeout = "short",
    srcs = ["simmer_runtime_hardening_test.py"],
    data = [
        "simmer_interrupt_probe.py",
        "//bin:simmer.py",
        "//bin:templates/rerun_template.sh.j2",
        "//bin:templates/run_coverage_template.sh.j2",
        "//bin:templates/run_waves_template.sh.j2",
        "//bin:templates/sim_template.sh.j2",
        "//bin:templates/vcs_compile_template.sh.j2",
        "//bin:templates/vcs_cov_merge_template.sh.j2",
        "//bin:templates/vcs_wave_cmd_template.tcl.j2",
        "//bin:templates/xrun_wave_cmd_template.tcl.j2",
    ],
    deps = [
        "//bin:args_parser_lib",
        "//bin:check_test_lib",
        "//lib:cmn_logging",
        "//lib:compile_cache",
        "//lib:job_lib",
        "//lib:parser_actions",
        "//lib:regression",
        "//lib:regression_report",
        "//lib:runtime_options",
        "//lib:rv_utils",
        "//lib:seed_plan",
        "//lib:sim_artifacts",
        "//lib:simmer_results",
        "//lib:simmer_state",
        "//lib/simulators",
        "//verilog/private:compile_input_digest_lib",
    ],
)

py_test(
    name = "simmer_entrypoint_test",
    timeout = "short",
    srcs = ["simmer_entrypoint_test.py"],
    args = ["$(location //bin:simmer)"],
    data = ["//bin:simmer"],
)

py_test(
    name = "xrun_parallel_test",
    timeout = "short",
    srcs = ["xrun_parallel_test.py"],
    data = [
        "//bin:args_parser_lib",
        "//lib/simulators:xcelium",
        "//lib/simulators:xcelium_options",
    ],
)

buildifier(
    name = "buildifier_fix",
    lint_mode = "fix",
    mode = "fix",
)

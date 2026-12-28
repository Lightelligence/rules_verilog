"""Single-test VCS snapshots. Also copied into the job for compute-host saves."""
import argparse
import ast
import hashlib
import json
import os
import platform
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import uuid


def require(ok, message):
    if not ok:
        raise ValueError(message)


def directory(root, name):
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", name), "Invalid checkpoint name")
    parent = Path(root).resolve() / "checkpoints"
    require(not parent.is_symlink(), "Unsafe checkpoint root")
    return parent / name


def femtoseconds(value):
    match = re.fullmatch(r"([1-9][0-9]*)(fs|ps|ns|us|ms|s)", value or "")
    require(match, "Use a positive time such as 30us")
    return int(match[1]) * 1000**("fs", "ps", "ns", "us", "ms", "s").index(match[2])


def when(data, number):
    fs = femtoseconds(data["fixed"]) if data["fixed"] else 0
    if number:
        fs += number * femtoseconds(data["interval"])
    for unit in ("s", "ms", "us", "ns", "ps", "fs"):
        scale = femtoseconds("1" + unit)
        if not fs % scale:
            return str(fs // scale) + unit


def sys_sdf(project, bench, corner):
    """Read literal annotations from the sys TB; never execute project code."""

    def calls(path, name):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        return [{
            kw.arg: kw.value
            for kw in node.keywords
        } for node in ast.walk(tree)
                if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", None)) == name]

    tb = Path(project) / bench
    macro, = calls(tb / "BUILD", "gatesim_sys_tb_macro")
    entries = ast.literal_eval(macro["sdf_labels"])[corner]
    require(entries and corner in ast.literal_eval(macro["sdf_runtime_annotate"]),
            "Expected both runtime and compile SDF")
    repos = calls(Path(project) / "hw/vendor/dv/gatesim_defs.bzl", "new_local_repository")
    paths = []
    for _, label in entries:
        match = re.fullmatch(r"@([\w.-]+)//:([\w.-]+\.sdf(?:_c|\.gz)?)", label)
        require(match, "Unsupported SDF label " + label)
        root, = [ast.literal_eval(r["path"]) for r in repos if getattr(r.get("name"), "value", None) == match[1]]
        paths.append(Path(root) / match[2])

    source = (tb / "testbench/hdl_top.sv").read_text(encoding="utf-8")
    source = re.sub(r"//[^\n]*|/\*.*?\*/", "", source, flags=re.S)
    guard = {"ss_worst": "SDF_WC", "ff_best": "SDF_LT"}[corner]
    blocks = re.findall(r"`ifdef\s+" + guard + r"\b(.*?)`endif", source, re.S)
    matched = [b for b in blocks if "$sdf_annotate" in b]
    require(len(matched) == 1, "Expected exactly one $sdf_annotate block under `ifdef " + guard)
    block = matched[0]
    require(not re.search(r"`(?:if|else)", block), "Conditional SDF expression")
    for call in block.split("$sdf_annotate")[1:]:
        arg = re.match(r'\s*\(\s*(\{[^}]+\}|"[^"]+")\s*,', call)
        require(arg, "Unsupported runtime SDF path")
        pieces = arg[1].strip("{}").split(",")
        require(all(re.fullmatch(r'\s*"[^"\\]+"\s*', p) for p in pieces), "Dynamic SDF path")
        paths.append(Path("".join(p.strip()[1:-1] for p in pieces)))
    for path in paths:
        require(path.is_absolute() and not path.name.startswith("TODO") and path.is_file(),
                "Missing or unresolved SDF: " + str(path))
    return list(dict.fromkeys(map(str, paths)))


def reserve(rcfg, options):
    count = sum(sum(tests.values()) for tests in rcfg.all_vcomp.values())
    require(options.simulator.upper() == "VCS" and count == 1, "Select exactly one VCS test")
    interval = getattr(options, "checkpoint_interval", None)
    if interval is not None:
        femtoseconds(interval)
        options.save_and_continue = True
    if options.save_at is not None or not interval:
        femtoseconds(options.save_at)
    keep = getattr(options, "checkpoint_keep", None)
    require(keep is None or (interval and keep > 0), "Invalid rolling retention")
    # Re-open the annotated path on restore, including any retargeted symlink.
    options.checkpoint_sdf = [str(Path(f).absolute()) for f in getattr(options, "checkpoint_sdf", [])]
    require(all(Path(f).is_file() for f in options.checkpoint_sdf), "Invalid SDF input")
    targets = " ".join(map(str, rcfg.all_vcomp))
    auto = re.fullmatch(r"//([\w./-]+):gatesim_sys_tb_(ss_worst|ff_best)", targets)
    if auto and not options.checkpoint_sdf:
        try:
            options.checkpoint_sdf = sys_sdf(rcfg.proj_dir, auto[1], auto[2])
        except (OSError, KeyError, ValueError, TypeError, SyntaxError) as exc:
            raise ValueError("Cannot identify SDF for {}: {}. Specify every file with "
                             "--checkpoint-sdf".format(targets, exc)) from exc
        for path in options.checkpoint_sdf:
            print("CHECKPOINT_SDF_AUTO", auto[2], path, flush=True)
    sdf_mode = re.search(r"_(ss_worst|ff_best|sdf_wc|sdf_bc)(?:$|\s)", targets)
    require(not sdf_mode or options.checkpoint_sdf, "Specify each annotated file with --checkpoint-sdf")
    require(not (targets.endswith("_nl") and options.checkpoint_sdf), "NL cannot bind SDF")
    for flag in ("gui", "no_compile", "no_bazel", "cm", "report", "vso", "ico", "smartlog", "skip_parse_sim_log",
                 "vso_ccex", "wave_tcl", "vcs_gls"):
        require(not getattr(options, flag, False), "Unsupported checkpoint option: " + flag)
    options.checkpoint_probes = []
    if options.waves is not None:
        require(options.save_and_continue, "--waves on save requires --save-and-continue")
        require(not options.wave_start and not options.wave_end_was_explicit,
                "Checkpoint waves start immediately after save; omit --wave-start/--wave-end")
        options.checkpoint_probes = options.waves or [options.wave_top]
        wave_setup(options.checkpoint_probes, options.wave_depth) # validate before reserving
    dest = directory(rcfg.regression_dir, options.checkpoint)
    dest.parent.mkdir(mode=0o700, exist_ok=True)
    dest.mkdir(mode=0o700) # exclusive; never reuse even a failed run
    rcfg.checkpoint_lock = lock(dest) # held through scheduler shutdown
    (dest / ".simmer-vcs").write_text("1\n")
    rcfg.regression_dir = str(dest)
    rcfg.tidy = False
    options.waves = options.checkpoint_probes # Always compile with KDB; defer recording.


def clean(tokens):
    result = []
    args = iter(tokens)
    for arg in args:
        if arg in ("-no_save", "-ucli") or arg.startswith("+fsdb+"):
            continue
        if arg == "-do":
            driver = next(args, "")
            require(
                Path(driver).name in ("gatesim_fsdb_wave.tcl", "vcs_waves_driver.tcl"),
                "Cannot replace user UCLI script: " + driver)
            continue
        require(arg not in ("-f", "-F", "-file", "-restore", "-save"),
                "Nested or conflicting simulation argument: " + arg)
        result.append(arg)
    return result


def prepare(job, command, checker_args, checker):
    opts = job.rcfg.options
    work = Path(job.job_dir).resolve()
    root = Path(job.rcfg.regression_dir)
    simv = Path(job.vcomper.job_dir) / "simv"
    argv = shlex.split(command)
    require(argv[-2] == "-f" and str(simv) in argv, "Expected VCS runtime file and simv")
    runtime = Path(job.vcomper.bazel_runtime_args)
    # Keep unrelated lines, quotes, and comments intact.
    lines = runtime.read_text().splitlines()
    filtered = []
    skip_driver = False
    for line in lines:
        words = shlex.split(line, comments=True)
        if not words or words[0].startswith("//"):
            filtered.append(line)
            continue
        if skip_driver:
            clean(["-do"] + words)
            require(len(words) == 1, "Ambiguous -do script")
            skip_driver = False
        elif words == ["-do"]:
            skip_driver = True
        elif clean(words) == words:
            filtered.append(line)
        else:
            require(not clean(words), "Mixed VCS runtime options: " + line)
    require(not skip_driver, "Missing -do script")
    (work / "checkpoint.f").write_text("\n".join(filtered) + "\n")
    argv = clean(argv[:-2]) + ["-f", "checkpoint.f"]
    log_index = argv.index("-l", argv.index(str(simv))) + 1
    require(opts.checkpoint_sdf or not any("+sdf_nocheck_celltype" in line for line in filtered + argv),
            "SDF annotation detected: specify --checkpoint-sdf for every annotated file")
    data = dict(schema=2,
                checkpoint_type="single_test",
                bringup_profile=None,
                fixed=opts.save_at,
                interval=getattr(opts, "checkpoint_interval", None),
                keep=getattr(opts, "checkpoint_keep", None) or 2,
                sdf=opts.checkpoint_sdf,
                name=opts.checkpoint,
                project=str(Path(job.rcfg.proj_dir).resolve()),
                test=job.target,
                seed=job.seed,
                time=opts.save_at,
                work=str(work),
                simv=str(simv),
                argv=argv,
                log_index=log_index,
                checker=str(checker),
                checks=shlex.split(checker_args),
                keep_running=opts.save_and_continue,
                runtime=str(runtime.absolute()),
                probes=opts.checkpoint_probes,
                depth=getattr(opts, "wave_depth", 10))
    (root / "plan.json").write_text(json.dumps(data, indent=2))
    worker = root / "save_worker.py"
    worker.write_bytes(Path(__file__).read_bytes())
    return shlex.join([sys.executable, str(worker)])


def digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def identities(data):
    work = Path(data["work"])
    simv = Path(data["simv"])
    files = [simv, work / "checkpoint.f", Path(data["checker"]), Path(data["runtime"])]
    for name in ("vcomp.sh", "compile_fingerprint.json"):
        if (simv.parent / name).is_file():
            files.append(simv.parent / name)
    files.extend(Path(path) for path in data.get("sdf", []))
    return {str(path): digest(path) for path in files}


def artifacts(work, image="simmer_image"):
    items = {}
    require(re.fullmatch(r"simmer_image(?:_[0-9]{12})?", image), "Invalid image name")
    for item in work.glob(image + "*"):
        require(not item.is_symlink(), "Unexpected image symlink")
        for f in ([item] if item.is_file() else item.rglob("*")):
            require(not f.is_symlink(), "Unexpected image symlink")
            if f.is_file():
                stat = f.stat()
                items[str(f.relative_to(work))] = [stat.st_size, stat.st_mtime_ns]
    require(any(size for size, _ in items.values()), "No VCS image found")
    return items


def discard(work, point):
    number = point["number"]
    require(0 < number < 10**12, "Cannot retire pinned image")
    image = "simmer_image_%012d" % number
    require(point["image"] == image and artifacts(work, image) == point["artifacts"],
            "Refusing to remove changed image")
    # Only unlink files we recorded, never a recursive deletion of the job directory.
    dirs = set()
    for name in point["artifacts"]:
        path = work / name
        require(path.resolve().is_relative_to(work.resolve()), "Image outside run directory")
        path.unlink()
        while path.parent != work:
            path = path.parent
            dirs.add(path)
    for folder in sorted(dirs, key=lambda p: len(p.parts), reverse=True):
        if not any(folder.iterdir()):
            folder.rmdir()


def publish(data, number):
    work = Path(data["work"])
    root = work.parent
    previous = data.get("points", [])
    expected = previous[-1]["number"] + 1 if previous else (0 if data["fixed"] else 1)
    require(number == expected and number < 10**12, "Unexpected checkpoint sequence")
    image = "simmer_image_%012d" % number
    point = dict(number=number, image=image, time=when(data, number), artifacts=artifacts(work, image))
    points = previous + [point]
    expired = [p for p in points if p["number"] > 0][:-data["keep"]]
    kept = [p for p in points if p not in expired]
    updated = dict(data, points=kept, status="READY", time=point["time"])
    pending = root / "manifest.tmp"
    with pending.open("w") as handle:
        json.dump(updated, handle, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    pending.replace(root / "manifest.json")
    data.update(updated)
    print("CHECKPOINT_SAVED",
          data["name"] + "@" + (str(number) if number else "fixed"),
          point["time"],
          root,
          flush=True)
    for old in expired:
        discard(work, old)
    size = sum(v[0] for v in point["artifacts"].values())
    if data["interval"] and shutil.disk_usage(work).free < size:
        print("WARNING: less free space than last image; check filesystem quota", file=sys.stderr)


def console_lines(proc, reader):
    # VIP helpers can outlive simv with stdout/stderr still open. Follow a
    # regular file until the direct child exits, then drain a finite snapshot.
    pending = bytearray()
    while True:
        done = proc.poll() is not None
        available = os.fstat(reader.fileno()).st_size - reader.tell()
        while available > 0:
            chunk = reader.read(min(65536, available))
            if not chunk:
                break
            available -= len(chunk)
            parts = chunk.split(b"\n")
            for part in parts[:-1]:
                pending.extend(part)
                yield bytes(pending) + b"\n"
                pending.clear()
            pending.extend(parts[-1])
        if done:
            if pending:
                yield bytes(pending)
            return
        try:
            proc.wait(timeout=0.2)
        except subprocess.TimeoutExpired:
            pass


def run_vcs(data, out, script, marker, on_saved=None):
    script_path = out / "checkpoint.tcl"
    script_path.write_text(script)
    args = list(data["argv"])
    log = Path(args[data["log_index"]])
    env = os.environ.copy()
    env.update(PROJ_DIR=data["project"],
               TEST_LOG_PATH=str(log),
               SIMRESULTS=data["work"],
               SIM_WORK_DIR=data["work"],
               VIP_LOG_DIR=str(out),
               SVT_LOG_DIR=str(out))
    found = False
    console = out / "checkpoint.console"
    with console.open("wb") as stream, subprocess.Popen(args + ["-ucli", "-do", str(script_path)],
                                                        cwd=data["work"],
                                                        env=env,
                                                        stdout=stream,
                                                        stderr=subprocess.STDOUT,
                                                        stdin=subprocess.DEVNULL) as proc:
        with console.open("rb") as reader:
            for line in console_lines(proc, reader):
                sys.stdout.buffer.write(line)
                sys.stdout.buffer.flush()
                if on_saved and line.startswith(b"SIMMER_SAVE_OK "):
                    try:
                        on_saved(data, int(line.split()[1]))
                    except Exception:
                        if proc.poll() is None:
                            proc.terminate()
                        raise
                    found = True
                elif line.strip() == b"SIMMER_SAVE_FAILED":
                    if proc.poll() is None:
                        proc.terminate()
                    raise RuntimeError("VCS save failed; previous READY points retained")
                elif not on_saved and line.strip() == marker.encode():
                    found = True
    require(found, "Missing UCLI completion marker: " + marker)
    return proc.returncode


def tcl_path(path):
    # restore may reinstate the save-time env, including VIP_LOG_DIR.
    value = path.absolute().as_posix()
    require(not any(c in value for c in "{}\\\r\n"), "Unsupported Tcl path: " + value)
    return "{" + value + "}"


def wave_setup(probes, depth, out=None):
    require(depth >= 0 and probes, "Bad FSDB scope/depth")
    commands = [
        "onbreak {catch {dump -flush}; catch {dump -close}; quit}",
        "set fid [dump -file " + tcl_path((out or Path.cwd()) / "waves.fsdb") + " -type FSDB]",
    ]
    for scope in probes:
        require(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", scope), "Bad FSDB scope: " + scope)
        commands.append("dump -add " + scope + " -fid $fid -depth " + str(0 if depth == 999 else depth) +
                        " -aggregates -fsdb_opt +packedmda+struct+parameter")
    commands.extend(["dump -enable -fid $fid", "puts SIMMER_FSDB_ENABLED"])
    return "\n".join(commands) + "\n"


def resume_script(probes, depth, out=None, before_run=""):
    if not probes:
        return before_run + "run\n"
    return (wave_setup(probes, depth, out) + before_run + "run\n"
            "catch {dump -flush $fid}\ncatch {dump -close}\n")


def check_wave(out):
    wave = out / "waves.fsdb"
    require(wave.is_file() and wave.stat().st_size, "Missing or empty FSDB: " + str(wave))
    print("FSDB=" + str(wave), flush=True)


def save_script(data):
    save_one = ("set sim_image [format {simmer_image_%012d} $sim_number]\n"
                "if {[catch {save $sim_image} err]} {puts stderr $err; puts SIMMER_SAVE_FAILED; quit}\n"
                "puts \"SIMMER_SAVE_OK $sim_number\"\nflush stdout\n")
    script = "set sim_number %d\n" % (0 if data["fixed"] else 1)
    script += "run " + (data["fixed"] or data["interval"]) + "\n" + save_one
    if data["interval"]:
        if data["probes"]:
            script += wave_setup(data["probes"], data["depth"])
        script += ("while {1} {\nrun " + data["interval"] + "\nincr sim_number\n" + save_one + "}\n")
    elif data["keep_running"]:
        script += resume_script(data["probes"], data["depth"])
    return script + "quit\n"


def save(root):
    data = json.loads((root / "plan.json").read_text())
    work = Path(data["work"])
    require(work == Path.cwd() and not list(work.glob("simmer_image*")), "Not a fresh save")
    data.update(host=socket.gethostname(),
                machine=platform.machine(),
                system=platform.system(),
                vcs_home=os.getenv("VCS_HOME"),
                hashes=identities(data))
    runfiles = work / "bazel_runfiles_main"
    data["runfiles"] = str(runfiles.resolve()) if runfiles.exists() else None
    rc = run_vcs(data, work, save_script(data), "SIMMER_SAVE_OK", publish)
    if rc == 0 and data["probes"]:
        check_wave(work)
    return rc


def select_point(data, work, selector):
    if data["schema"] == 1:
        require(selector in (None, "fixed"), "Legacy checkpoint has no rolling points")
        require(data["artifacts"] == artifacts(work), "Checkpoint image changed")
        return "simmer_image"
    for point in reversed(data["points"]):
        key = str(point["number"]) if point["number"] else "fixed"
        if selector is not None and key != selector:
            continue
        try:
            require(point["artifacts"] == artifacts(work, point["image"]), "Checkpoint image changed")
        except (OSError, ValueError):
            if selector is not None:
                raise
            print("WARNING: skipping invalid checkpoint @" + key, file=sys.stderr)
            continue
        print("RESTORE_POINT", data["name"] + "@" + key, point["time"], flush=True)
        return point["image"]
    raise ValueError("No matching retained checkpoint; use --list-checkpoints")


def restore(data, root, waves, top, depth, selector=None, hook=None):
    work = Path(data["work"])
    require(data["status"] == "READY" and data["schema"] in (1, 2) and work.resolve().parent == root,
            "Incompatible checkpoint")
    host = socket.gethostname()
    if data["host"] != host:
        print("WARNING: cross-host VCS restore: {} -> {}".format(data["host"], host), file=sys.stderr, flush=True)
    for key, current in (("system", platform.system()), ("machine", platform.machine())):
        if key in data:
            require(data[key] == current, "Incompatible {}: {} -> {}".format(key, data[key], current))
    require(data["vcs_home"] == os.getenv("VCS_HOME"), "VCS_HOME changed")
    if data.get("runfiles"):
        require(str((work / "bazel_runfiles_main").resolve(strict=True)) == data["runfiles"], "Bazel runfiles changed")
    require(data["hashes"] == identities(data), "simv, runtime, SDF or checker changed")
    image = select_point(data, work, selector)
    out = Path(tempfile.mkdtemp(prefix="restore_", dir=root))
    print("RESTORE_DIR=" + str(out), flush=True)
    log = out / "stdout.log"
    run_data = dict(data, argv=list(data["argv"]))
    run_data["argv"][run_data["log_index"]] = str(log)
    script = "if {[catch {restore " + image + "} err]} {puts stderr $err; quit}\n"
    # The hook may advance time, so enable recording before sourcing it.
    before_run = ""
    if hook:
        saved_hook = out / "restore_hook.tcl"
        saved_hook.write_bytes(Path(hook).read_bytes())
        print("DEBUG_RESTORE_TCL", saved_hook, digest(saved_hook), flush=True)
        before_run = ("if {[catch {source " + tcl_path(saved_hook) + "} err]} "
                      "{puts stderr $err; quit}\n")
    before_run += "puts SIMMER_RESTORE_OK\n"
    script += resume_script([top] if waves else [], depth, out, before_run)
    rc = run_vcs(run_data, out, script + "quit\n", "SIMMER_RESTORE_OK")
    if rc == 0 and waves:
        check_wave(out)
    check = subprocess.run([sys.executable, data["checker"], str(log)] + data["checks"], cwd=out)
    result = rc or check.returncode
    print("RESTORE_FAILED" if result else "RESTORE_PASSED", log)
    return result


def lock(root):
    import fcntl
    handle = (root / ".lock").open("a")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise
    return handle


def validate_root(root):
    require(
        not root.is_symlink() and root.is_dir() and root.stat().st_uid == os.getuid()
        and not (root.stat().st_mode & 0o077) and (root / ".simmer-vcs").read_text() == "1\n",
        "Not a private Simmer checkpoint: " + str(root))


def manage(argv, regression, project):
    parser = argparse.ArgumentParser(prog="simmer", allow_abbrev=False)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--list-checkpoints", action="store_true")
    group.add_argument("--restore")
    parser.add_argument("--restore-tcl", type=Path, help="Trusted debug Tcl, sourced after restore before run")
    group.add_argument("--delete-checkpoint")
    parser.add_argument("--waves", action="store_true")
    parser.add_argument("--wave-top", default="hdl_top")
    parser.add_argument("--wave-depth", type=int, default=10)
    args = parser.parse_args(argv)
    if args.restore is None and (args.waves or args.restore_tcl):
        parser.error("--waves and --restore-tcl require --restore")
    try:
        if args.list_checkpoints:
            for folder in sorted(directory(regression, "dummy").parent.glob("[!.]*")):
                if not folder.is_dir() or folder.is_symlink() or not (folder / ".simmer-vcs").exists():
                    continue
                try:
                    validate_root(folder)
                except (ValueError, OSError) as exc:
                    print("WARNING: skipping invalid checkpoint:", folder.name, exc, file=sys.stderr)
                    continue
                file = folder / "manifest.json"
                if not file.exists():
                    print(folder.name, "INCOMPLETE")
                    continue
                d = json.loads(file.read_text())
                for point in d.get("points", [{"number": 0, "time": d["time"]}]):
                    key = str(point["number"]) if point["number"] else "fixed"
                    print(folder.name + "@" + key, d["status"], d["host"], d["test"], point["time"])
            return 0
        name, sep, key = args.restore.partition("@") if args.restore is not None else (args.delete_checkpoint, "", "")
        root = directory(regression, name)
        validate_root(root)
        with lock(root):
            if args.delete_checkpoint is not None:
                target = root.with_name(".retired-" + root.name + "-" + uuid.uuid4().hex)
                root.rename(target)
                print("Retired (space not reclaimed):", target)
                return 0
            data = json.loads((root / "manifest.json").read_text())
            require(data["project"] == str(Path(project).resolve()), "Wrong project")
            return restore(data, root, args.waves, args.wave_top, args.wave_depth, key if sep else None,
                           args.restore_tcl)
    except (KeyError, ValueError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    sys.exit(save(Path(__file__).resolve().parent))

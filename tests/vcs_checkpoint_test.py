"""Run with python3 tests/vcs_checkpoint_test.py (no simulator needed)."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from contextlib import nullcontext

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import vcs_checkpoint as ck

FAKE = """
import os, sys
from pathlib import Path
script = Path(sys.argv[-1]).read_text()
assert '-no_save' not in Path('checkpoint.f').read_text()
assert sys.argv.count('-do') == 1
assert '+ntb_random_seed=0' in sys.argv
log = Path(sys.argv[sys.argv.index('-l')+1])
if 'save $sim_image' in script:
    import time
    import json
    plan = json.loads(Path('../plan.json').read_text())
    start = 0 if plan['fixed'] else 1
    for i in range(start, 5 if plan['interval'] else start+1):
        Path('simmer_image_%012d.dat' % i).write_text('snapshot')
        print('SIMMER_SAVE_OK', i, flush=True)
        for _ in range(500):
            file = Path('../manifest.json')
            if file.exists() and json.loads(file.read_text())['points'][-1]['number'] == i:
                break
            time.sleep(.01)
        else:
            raise RuntimeError('not READY while running')
        if os.getenv('FAKE_INTERRUPT') == str(i):
            sys.exit(23)
    if 'dump -enable' in script:
        assert script.index('run 30us') < script.index('save $sim_image') < script.index('dump -file')
        assert script.index('dump -enable') < script.index('\\nrun\\n') < script.index('dump -flush $fid')
        Path(os.environ['VIP_LOG_DIR'], 'waves.fsdb').write_text('wave')
    log.write_text('DONE' if '\\nrun\\n' in script else 'STOP')
else:
    assert 'restore simmer_image' in script
    os.environ['VIP_LOG_DIR'] = str(Path.cwd())
    if 'dump -enable' in script:
        assert script.index('restore') < script.index('dump -enable')
        wave = log.parent / 'waves.fsdb'
        assert 'dump -file {' + wave.as_posix() + '} -type FSDB' in script
        wave.write_text('wave')
    log.write_text('DONE')
    print('SIMMER_RESTORE_OK')
"""


class Checkpoint(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "checkpoints" / "demo"
        self.work = self.root / "test"
        self.opts = SimpleNamespace(simulator="VCS",
                                    checkpoint="demo",
                                    save_at="30us",
                                    save_and_continue=False,
                                    waves=None)
        self.cfg = SimpleNamespace(options=self.opts,
                                   regression_dir=str(self.base),
                                   proj_dir=str(self.base),
                                   all_vcomp={"tb": {
                                       "test": 1
                                   }})
        if os.name != "posix":
            mock = patch.object(ck, "lock", return_value=nullcontext())
            mock.start()
            self.addCleanup(mock.stop)

    def build(self):
        ck.reserve(self.cfg, self.opts)
        if os.name == "posix":
            self.addCleanup(self.cfg.checkpoint_lock.close)
        self.work.mkdir()
        simv = self.root / "simv"
        simv.write_text(FAKE)
        checker = self.work / "checker.py"
        checker.write_text("import sys,pathlib\nassert pathlib.Path(sys.argv[1]).read_text()=='DONE'\n")
        runtime = self.root / "args.f"
        runtime.write_text("-no_save\n-ucli\n-do\nx/gatesim_fsdb_wave.tcl\n+SKIP_DPLL_LOCK\n")
        job = SimpleNamespace(rcfg=self.cfg,
                              seed=0,
                              target="test",
                              job_dir=self.work,
                              vcomper=SimpleNamespace(job_dir=self.root, bazel_runtime_args=runtime))
        cmd = shlex.join([
            sys.executable,
            str(simv), "-l",
            str(self.work / "stdout.log"), "+ntb_random_seed=0", "+fsdb+force", "-f",
            str(runtime)
        ])
        worker = ck.prepare(job, cmd, "", checker)
        subprocess.run(shlex.split(worker), cwd=self.work, check=True)
        self.assertIn("-no_save", runtime.read_text())
        self.assertEqual((self.work / "checkpoint.f").read_text(), "+SKIP_DPLL_LOCK\n")
        return json.loads((self.root / "manifest.json").read_text())

    def test_inherited_stdout(self):
        # A live helper retains the output handle past the simulator's exit.
        console = self.base / "console"
        with console.open("wb") as stream:
            helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                                      stdout=stream,
                                      stderr=subprocess.STDOUT)
            try:
                with subprocess.Popen(
                    [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'last\\nmarker'); sys.exit(7)"],
                        stdout=stream) as sim, console.open("rb") as reader:
                    self.assertEqual(list(ck.console_lines(sim, reader)), [b"last\n", b"marker"])
                    self.assertEqual(sim.returncode, 7)
                    self.assertIsNone(helper.poll())
            finally:
                helper.terminate()
                helper.wait()

    def test_restore(self):
        data = self.build()
        self.assertEqual((self.work / "stdout.log").read_text(), "STOP")
        for waves in (False, True):
            self.assertEqual(0, ck.restore(data, self.root, waves, "hdl_top", 10))
        self.assertEqual(len(list(self.root.glob("restore_*"))), 2)
        self.assertFalse((self.work / "waves.fsdb").exists())
        (self.root / "simv").write_text("changed")
        with self.assertRaises(ValueError):
            ck.restore(data, self.root, False, "hdl_top", 10)

    def test_continue(self):
        self.opts.save_and_continue = True
        self.build()
        self.assertEqual((self.work / "stdout.log").read_text(), "DONE")
        self.assertNotIn("dump", (self.work / "checkpoint.tcl").read_text())

    def test_continue_waves(self):
        self.opts.waves = []
        self.opts.wave_top = "hdl_top"
        self.opts.wave_depth = 10
        self.opts.wave_start = 0
        self.opts.wave_end_was_explicit = False
        with self.assertRaisesRegex(ValueError, "requires --save-and-continue"):
            ck.reserve(self.cfg, self.opts)
        self.opts.save_and_continue = True
        data = self.build()
        script = (self.work / "checkpoint.tcl").read_text()
        self.assertIn("dump -add hdl_top -fid $fid -depth 10 ", script)
        self.assertEqual((self.work / "stdout.log").read_text(), "DONE")
        self.assertTrue((self.work / "waves.fsdb").stat().st_size)
        self.assertEqual(0, ck.restore(data, self.root, False, "hdl_top", 10))
        self.assertFalse(list(self.root.glob("restore_*/waves.fsdb")))

    def test_cross_host(self):
        data = self.build()
        data["host"] = "another-compute-node"
        self.assertEqual(0, ck.restore(data, self.root, True, "hdl_top", 10))
        data["machine"] = "incompatible"
        with self.assertRaisesRegex(ValueError, "Incompatible machine"):
            ck.restore(data, self.root, False, "hdl_top", 10)
        del data["machine"]
        del data["system"]
        self.assertEqual(0, ck.restore(data, self.root, False, "hdl_top", 10))

    def test_guards(self):
        for name in ("..", "/tmp", "../other", ""):
            with self.assertRaises(ValueError):
                ck.directory(self.base, name)
        with self.assertRaises(ValueError):
            ck.clean(["-do", "custom.tcl"])
        self.cfg.all_vcomp["tb"]["test"] = 2
        with self.assertRaises(ValueError):
            ck.reserve(self.cfg, self.opts)

    def test_roll(self):
        self.opts.checkpoint_interval = "10us"
        self.opts.checkpoint_keep = 2
        data = self.build()
        self.assertEqual([p["time"] for p in data["points"]], ["30us", "60us", "70us"])
        self.assertEqual(len(list(self.work.glob("simmer_image*"))), 3)
        self.assertTrue(ck.select_point(data, self.work, "fixed").endswith("0"))
        with self.assertRaises(ValueError):
            ck.select_point(data, self.work, "1")
        (self.work / "simmer_image_000000000004.dat").unlink()
        self.assertTrue(ck.select_point(data, self.work, None).endswith("3"))
        with self.assertRaises(ValueError):
            ck.select_point(data, self.work, "4")
        with self.assertRaises(ValueError):
            ck.publish(data, 5)
        self.assertEqual(data, json.loads((self.root / "manifest.json").read_text()))

    def test_interrupt(self):
        self.opts.save_at = None
        self.opts.checkpoint_interval = "5us"
        with patch.dict(os.environ, FAKE_INTERRUPT="2"):
            with self.assertRaises(subprocess.CalledProcessError) as ctx:
                self.build()
        self.assertEqual(ctx.exception.returncode, 23)
        data = json.loads((self.root / "manifest.json").read_text())
        self.assertEqual(data["time"], "10us")
        self.assertEqual(ck.restore(data, self.root, False, "hdl_top", 10), 0)

    def test_wave_before_timed_hook(self):
        data = self.build()
        hook = self.base / "timed.tcl"
        hook.write_text("run 1us\n")
        self.assertEqual(ck.restore(data, self.root, True, "hdl_top", 10, "fixed", hook), 0)
        script = next(self.root.glob("restore_*/checkpoint.tcl")).read_text()
        order = [
            "restore simmer_image", "dump -enable", "source ", "puts SIMMER_RESTORE_OK", "\nrun\n", "dump -flush $fid"
        ]
        positions = [script.index(token) for token in order]
        self.assertEqual(positions, sorted(positions))

    def test_auto_sdf(self):
        tb = self.base / "hw/sys"
        (tb / "testbench").mkdir(parents=True)
        defs = self.base / "hw/vendor/dv/gatesim_defs.bzl"
        defs.parent.mkdir(parents=True)
        defs.write_text('native.new_local_repository(name="ser", path="' + self.base.as_posix() + '")')
        (tb / "BUILD").write_text('gatesim_sys_tb_macro(sdf_runtime_annotate=["ss_worst"],'
                                  'sdf_labels={"ss_worst":[("a","@ser//:x.sdf_c"),'
                                  '("b","@ser//:x.sdf_c"),("c","@ser//:pll.sdf_c")]})')
        (tb / "testbench/hdl_top.sv").write_text('\x60ifdef SDF_LT\n$sdf_annotate("other", dut);\n\x60endif\n'
                                                 '\x60ifdef SDF_WC\n// $sdf_annotate("wrong",dut);\n$sdf_annotate({"' +
                                                 self.base.as_posix() + '/","top.sdf_c"}, dut);\n\x60endif')
        self.cfg.all_vcomp = {"//hw/sys:gatesim_sys_tb_ss_worst": {"test": 1}}
        files = [self.base / x for x in ("x.sdf_c", "pll.sdf_c", "top.sdf_c")]
        with self.assertRaisesRegex(ValueError, "--checkpoint-sdf"):
            ck.reserve(self.cfg, self.opts)
        for f in files:
            f.write_bytes(b"data")
        data = self.build()
        self.assertEqual(data["sdf"], list(map(str, files)))
        files[1].write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "SDF"):
            ck.restore(data, self.root, False, "hdl_top", 10)

    def test_sdf_hook(self):
        sdf = self.base / "example.sdf_c"
        sdf.write_bytes(b"one")
        self.opts.checkpoint_sdf = [str(sdf)]
        data = self.build()
        hook = self.base / "sample.tcl"
        hook.write_text("puts hook")
        self.assertEqual(ck.restore(data, self.root, False, "hdl_top", 10, "fixed", hook), 0)
        script = next(self.root.glob("restore_*/checkpoint.tcl")).read_text()
        self.assertIn("source " + ck.tcl_path(next(self.root.glob("restore_*/restore_hook.tcl"))), script)
        self.assertLess(script.index("restore simmer_image"), script.index("source "))
        self.assertLess(script.index("source "), script.index("\nrun\n"))
        sdf.write_bytes(b"two")
        with self.assertRaisesRegex(ValueError, "SDF"):
            ck.restore(data, self.root, False, "hdl_top", 10)

    def test_tcl_loop(self):
        try:
            import tkinter
        except ImportError:
            self.skipTest("No Tcl interpreter")
        t = tkinter.Tcl()
        t.eval("""
            set images {}
            set now 0
            proc run {step} {
                global now
                incr now [string trimright $step us]
                if {$now > 69} {error FINISHED}
            }
            proc save {image} {global images now; lappend images $image $now}
        """)
        script = ck.save_script(dict(fixed="30us", interval="10us", probes=[]))
        with self.assertRaisesRegex(tkinter.TclError, "FINISHED"):
            t.eval(script)
        self.assertEqual(t.eval("set images").split()[1::2], ["30", "40", "50", "60"])

    @unittest.skipUnless(os.name == "posix", "NFS advisory lock")
    def test_management(self):
        self.build()
        with self.assertRaises(OSError):
            ck.lock(self.root)
        self.cfg.checkpoint_lock.close()
        for argv in (["--list-checkpoints"], ["--restore", "demo"], ["--delete-checkpoint", "demo"]):
            self.assertEqual(ck.manage(argv, self.base, self.base), 0)
        self.assertFalse(self.root.exists())

    def test_save_failed_terminates_live_process(self):
        simv = self.base / "hang_on_fail.py"
        simv.write_text("import time; print('SIMMER_SAVE_FAILED', flush=True); time.sleep(30)\n")
        work = self.base / "work"
        work.mkdir()
        data = dict(
            project=str(self.base),
            work=str(work),
            argv=[sys.executable, str(simv), "-l", str(work / "stdout.log")],
            log_index=3,
        )
        with self.assertRaisesRegex(RuntimeError, "VCS save failed"):
            ck.run_vcs(data, work, "quit\n", "SIMMER_SAVE_OK", lambda *_: None)

    @unittest.skipUnless(os.name == "posix", "POSIX permissions")
    def test_list_checkpoints_skips_invalid_folder(self):
        self.build()
        self.cfg.checkpoint_lock.close()
        bad = self.root.parent / "bad_perms"
        bad.mkdir(mode=0o755)
        os.chmod(bad, 0o755)
        (bad / ".simmer-vcs").write_text("1\n")
        self.assertEqual(ck.manage(["--list-checkpoints"], self.base, self.base), 0)

    def test_restore_does_not_mutate_data_argv(self):
        data = self.build()
        original_argv = list(data["argv"])
        self.assertEqual(0, ck.restore(data, self.root, False, "hdl_top", 10))
        self.assertEqual(data["argv"], original_argv)


if __name__ == "__main__":
    unittest.main()

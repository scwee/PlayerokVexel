import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


@unittest.skipIf(os.name == "nt", "Bash installer")
class Vps(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        self.bot = self.root / "bot"
        self.bot.mkdir()
        self.unit = self.home / ".config/systemd/user/vexel.service"
        self.runtime = self.bot / ".runtime"
        self.runtime.mkdir()
        self.bridge = self.runtime / "vexel-bridge"
        self.state = self.bot / "state"
        self.state.mkdir()
        (self.state / "config.json").write_text("private-fixture")
        (self.state / "session.cookies").write_text("cookie-fixture")
        self.log = self.root / "calls"
        self.log.touch()
        shutil.copy(ROOT / "install.sh", self.root / "install.sh")
        shutil.copy(ROOT / "bot/service.sh", self.bot / "service.sh")
        (self.bot / "bootstrap.py").write_text("""import os,sys
from pathlib import Path
with open(os.environ["CALLS"],"a") as out:
    print("build",file=out)
if os.getenv("FAIL")=="build":
    sys.exit(1)
target=Path(sys.argv[sys.argv.index("--stage")+1]) if "--stage" in sys.argv else Path("bot/.runtime")
(target/"vexel-bridge").write_text("new-bridge")
""")
        (self.root / "start.sh").write_text("""echo "$1" >>"$CALLS"
[[ "$1" == check && "${FAIL:-}" != "check" ]]
""")
        self.tool("uname", "echo Linux")
        # Simulate the version probe and use only this test process's interpreter.
        self.tool(
            "python3.13",
            """case "$1" in
    -B) exit 0 ;;
    --version) echo 'Python 3.13' ;;
    *) exec "$PY_TEST" "$@" ;;
esac""",
        )
        for program in ("curl", "apt-get", "sudo", "cc"):
            self.tool(program, "exit 97")
        self.tool(
            "id",
            'if [[ "$1" == "-u" ]]; then echo "${USER_ID:-1000}"; else echo seller; fi',
        )
        self.tool("loginctl", "echo no")
        self.tool("flock", '[[ "${FAIL:-}" != lock ]]')
        self.tool("rustc", "echo rustc 1.94.0")
        self.tool("cargo", "echo cargo 1.94.0")
        self.tool(
            "systemctl",
            """[[ "$1" == --user ]] || exit 98
shift
echo "$1" >>"$CALLS"
case "$1" in
  show-environment) echo private-environment; [[ "${FAIL:-}" != bus ]] ;;
  show) if [[ -f "$UNIT" ]]; then echo "$UNIT"; fi ;;
  is-active) [[ -f "$HOME/active" ]] ;;
  is-enabled) [[ -f "$HOME/enabled" ]] ;;
  start) if [[ "${FAIL:-}" == start && ! -f "$HOME/tried" ]]; then touch "$HOME/tried"; exit 1; fi; touch "$HOME/active" ;;
  stop) unlink "$HOME/active" 2>/dev/null || true ;;
  enable) touch "$HOME/enabled" ;;
  disable) unlink "$HOME/enabled" 2>/dev/null || true ;;
  daemon-reload|reset-failed) true ;;
  *) exit 99 ;;
esac
""",
        )
        self.env = {
            "HOME": str(self.home),
            "PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
            "CALLS": str(self.log),
            "UNIT": str(self.unit),
            "LC_ALL": "C",
            "PY_TEST": sys.executable,
            "PYTHONUTF8": "1",
        }

    def tool(self, name, body):
        path = self.bin / name
        path.write_text("#!/usr/bin/env bash\n" + body + "\n")
        path.chmod(0o700)

    def invoke(self, flag="--service", **env):
        result = subprocess.run(
            ["bash", "install.sh", flag],
            cwd=self.root,
            env={**self.env, **env},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=45,
        )
        output = result.stdout + result.stderr
        self.assertNotIn("private-fixture", output)
        self.assertNotIn("cookie-fixture", output)
        self.assertNotIn("private-environment", output)
        return result.returncode, output

    def test_doctor_read_only(self):
        status, output = self.invoke("--doctor")
        self.assertEqual(status, 0, output)
        self.assertIn("Rust", output)
        self.assertIn("Python", output)
        self.assertIn("linger", output)
        self.assertFalse(self.unit.exists())
        self.assertNotIn("build", self.log.read_text())

    def test_preflight_happens_before_build(self):
        for env in [
            {"USER_ID": "0"},
            {"FAIL": "bus"},
            {"FAIL": "lock"},
            {"VEXEL_HOME": "relative"},
        ]:
            with self.subTest(env=env):
                code, out = self.invoke(**env)
                self.assertNotEqual(code, 0, out)
                self.assertNotIn("build", self.log.read_text())
                self.assertFalse(self.unit.exists())
        (self.state / "config.json").unlink()
        status, output = self.invoke()
        self.assertNotEqual(status, 0)
        self.assertIn("setup", output)
        self.assertNotIn("build", self.log.read_text())

    def test_new_and_repeat_service_preserve_data(self):
        status, output = self.invoke()
        self.assertEqual(status, 0, output)
        unit = self.unit.read_text()
        self.assertIn("UMask=0077", unit)
        self.assertIn("RestartPreventExitStatus=78", unit)
        self.assertIn("linger", output)
        self.assertTrue((self.home / "active").exists())
        self.assertEqual(self.bridge.read_text(), "new-bridge")
        self.log.write_text("")
        status, output = self.invoke()
        self.assertEqual(status, 0, output)
        calls = self.log.read_text().splitlines()
        self.assertLess(calls.index("build"), calls.index("stop"))
        self.assertLess(calls.index("stop"), calls.index("check"))
        self.assertLess(calls.index("check"), calls.index("start"))
        self.assertEqual(self.unit.read_text(), unit)
        self.assertEqual((self.state / "config.json").read_text(), "private-fixture")
        self.assertEqual((self.state / "session.cookies").read_text(), "cookie-fixture")

    def test_restore_active_on_failed_update(self):
        status, output = self.invoke()
        self.assertEqual(status, 0, output)
        self.bridge.write_text("working")
        old = self.unit.read_text()
        for stage in ["build", "check", "start"]:
            with self.subTest(stage=stage):
                self.log.write_text("")
                status, output = self.invoke(FAIL=stage)
                self.assertNotEqual(status, 0, output)
                if stage == "build":
                    self.assertNotIn("stop", self.log.read_text())
                self.assertTrue((self.home / "active").is_file())
                self.assertEqual(old, self.unit.read_text())
                self.assertEqual("working", self.bridge.read_text())

    def test_custom_home_and_foreign_units(self):
        data = self.root / "custom"
        self.state.rename(data)
        status, output = self.invoke(VEXEL_HOME=str(data))
        self.assertEqual(status, 0, output)
        self.assertIn("VEXEL_HOME=" + str(data), self.unit.read_text())
        self.unit.write_text("other app")
        self.log.write_text("")
        status, output = self.invoke(VEXEL_HOME=str(data))
        self.assertNotEqual(status, 0, output)
        self.assertNotIn("stop", self.log.read_text())
        self.assertEqual("other app", self.unit.read_text())

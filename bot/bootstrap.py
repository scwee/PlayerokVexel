"""Install the local Python frontend and its private Rust worker."""

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

from vexel.banner import display
from vexel.build_cache import building

BOT = Path(__file__).resolve().parent
ROOT = BOT.parent


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--build-only", action="store_true")
    parser.add_argument("--stage", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.stage and not args.build_only:
        parser.error("--stage requires --build-only")
    if not (3, 10) <= sys.version_info[:2] <= (3, 13):
        sys.exit("Use Python 3.10–3.13")
    os.umask(0o077)
    env = BOT / ".venv"
    python = env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    binary = "vexel-bridge.exe" if os.name == "nt" else "vexel-bridge"
    with display() as (draw, active):

        def step(n, title, cmd, cwd=ROOT):
            status = f"[{n}/5] {title}"
            draw(status)
            if not active:
                subprocess.run(cmd, cwd=cwd, check=True)
                return
            with tempfile.TemporaryFile() as output:
                with subprocess.Popen(
                    cmd, cwd=cwd, stdout=output, stderr=subprocess.STDOUT
                ) as proc:
                    start = time.monotonic()
                    try:
                        while proc.poll() is None:
                            elapsed = time.monotonic() - start
                            spinner = "|/-\\"[int(elapsed * 8) % 4]
                            draw(f"{spinner}  {status}   {int(elapsed)}s")
                            time.sleep(0.1)
                    except BaseException:
                        proc.terminate()
                        raise
                    if proc.returncode:
                        output.seek(max(0, output.tell() - 4096))
                        print(output.read().decode(errors="replace"), flush=True)
                        sys.exit(f"Ошибка установки · {status}")

        step(1, "Проверка Rust", ["cargo", "--version"])
        if python.is_file():
            # Do not replace an interpreter in use by the active systemd service.
            step(
                2,
                "Проверка окружения Python",
                [
                    python,
                    "-B",
                    "-c",
                    "import sys, pip; sys.exit(not (3,10) <= sys.version_info[:2] <= (3,13))",
                ],
            )
        else:
            step(2, "Окружение Python", [sys.executable, "-m", "venv", "--copies", env])
        step(
            3,
            "aiogram + Rich + psutil",
            [
                python,
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "--no-cache-dir",
                "--quiet",
                "-r",
                BOT / "requirements.txt",
            ],
        )
        with building() as output:
            step(
                4,
                "Сборка Rust SDK",
                [
                    "cargo",
                    "build",
                    "--release",
                    "--locked",
                    "--manifest-path",
                    BOT / "bridge/Cargo.toml",
                    "--target-dir",
                    output,
                ],
            )
            step(
                5,
                "Проверка загрузки бота",
                [python, "-B", "-c", "import vexel.__main__, vexel.panel"],
                BOT,
            )
            runtime = args.stage or BOT / ".runtime"
            runtime.mkdir(exist_ok=True)
            fd, name = tempfile.mkstemp(dir=runtime)
            os.close(fd)
            temp = Path(name)
            try:
                shutil.copy2(output / "release" / binary, temp)
                temp.replace(runtime / binary)
            finally:
                temp.unlink(missing_ok=True)
        draw("Playerok Vexel  /  Готово", final=True)
    if not args.build_only:
        os.environ["VEXEL_BANNER_SHOWN"] = "1"
        os.chdir(BOT)
        os.execv(str(python), [str(python), "-m", "vexel", "run"])


if __name__ == "__main__":
    try:
        main()
    except (OSError, subprocess.CalledProcessError) as exc:
        sys.exit(
            f"Ошибка установки ({type(exc).__name__}). Проверьте зависимости и свободное место через bash install.sh --doctor."
            if os.name != "nt"
            else "Ошибка установки. Проверьте зависимости и повторите Setup.bat."
        )

"""Install and supervise a bot release from the configured Git checkout."""
import fcntl
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parent
STATE = Path(os.environ.get("IG_STATE", ROOT / ".runtime")).resolve()
ACTIVE = STATE / "active"
READY = STATE / "ready"
OFFSET = STATE / "telegram-offset"
UPDATE_EXIT = 75


def git(*args):
    return subprocess.check_output(["git", "-C", str(ROOT), *args], text=True, timeout=90).strip()


def save_active(sha):
    temporary = ACTIVE.with_suffix(".tmp")
    temporary.write_text(sha, encoding="ascii")
    temporary.replace(ACTIVE)


def prepare(sha):
    if not re.fullmatch(r"[a-f0-9]{40,64}", sha):
        raise ValueError("Invalid Git revision")
    releases = STATE / "releases"
    releases.mkdir(exist_ok=True)
    release = releases / sha
    installed = release / '.installed'
    if installed.is_file():
        return release
    if release.exists():
        shutil.rmtree(release)
    staging = Path(tempfile.mkdtemp(dir=releases))
    try:
        archive = staging / "source.tar"
        git("archive", "--format=tar", f"--output={archive}", sha)
        with tarfile.open(archive) as source:
            source.extractall(staging, filter="data")
        archive.unlink()
        # Create venv at its final path. Installed scripts embed its absolute path.
        subprocess.run([sys.executable, "-m", "py_compile", str(staging / "bot.py")],
                       check=True, timeout=30)
        staging.rename(release)
        try:
            subprocess.run([sys.executable, "-m", "venv", str(release / "venv")],
                           check=True, timeout=120)
            subprocess.run([str(release / "venv/bin/python"), "-m", "pip", "install",
                            "-r", str(release / "requirements.txt")],
                           check=True, cwd=release, timeout=300)
            subprocess.run([str(release / "venv/bin/python"), "-c", "import bot"],
                           check=True, cwd=release, timeout=30)
            installed.touch()
        except BaseException:
            shutil.rmtree(release)
            raise
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    return release


def command(release, *args):
    return [str(release / "venv/bin/python"), str(release / "bot.py"), *args]


def notice(release, message):
    try:
        subprocess.run(command(release, "notice", message), cwd=release, timeout=45, check=True)
    except (subprocess.SubprocessError, OSError):
        print("Could not send update status to Telegram.", file=sys.stderr)


def start(release):
    READY.unlink(missing_ok=True)
    return subprocess.Popen(command(release), cwd=release)


def stop(process):
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def shutdown(_signum, _frame):
    raise SystemExit(0)


def upgrade(sha):
    branch = os.environ.get("IG_UPDATE_BRANCH", "main")
    git("check-ref-format", f"refs/heads/{branch}")
    git("fetch", "--no-tags", "origin", f"refs/heads/{branch}")
    new_sha = git("rev-parse", "FETCH_HEAD^{commit}")
    git("merge-base", "--is-ancestor", sha, new_sha)
    return new_sha


def supervise(sha, release):
    process = start(release)
    try:
        while process.wait() == UPDATE_EXIT:
            trial = None
            try:
                new_sha = upgrade(sha)
                if new_sha == sha:
                    notice(release, "نسخهٔ فعلی به‌روزه.")
                else:
                    new_release = prepare(new_sha)
                    trial = start(new_release)
                    deadline = time.monotonic() + 90
                    while trial.poll() is None and not READY.exists() and time.monotonic() < deadline:
                        time.sleep(0.5)
                    if trial.poll() is not None or not READY.exists():
                        raise RuntimeError("New release did not start polling")
                    save_active(new_sha)
                    process, trial = trial, None
                    sha, release = new_sha, new_release
                    notice(release, f"به‌روزرسانی انجام شد. نسخهٔ {sha[:12]}")
                    continue
            except Exception as error:
                print(f"Update failed ({type(error).__name__})", file=sys.stderr)
                if trial is not None:
                    stop(trial)
                    trial = None
                notice(release, "به‌روزرسانی ناموفق بود. نسخهٔ قبلی دوباره اجرا می‌شه.")
            finally:
                if trial is not None:
                    stop(trial)
            process = start(release)
        return process.returncode
    finally:
        stop(process)


def main():
    if sys.version_info < (3, 12):
        version = ".".join(map(str, sys.version_info[:3]))
        raise SystemExit(
            f"Python {version} is running. Use Python 3.12 or newer "
            "(for example: python3.12 launch.py login)."
        )
    os.umask(0o077)
    STATE.mkdir(parents=True, exist_ok=True)
    os.environ.update(IG_STATE=str(STATE), IG_READY=str(READY), IG_OFFSET=str(OFFSET), TZ="UTC")
    signal.signal(signal.SIGTERM, shutdown)
    with (STATE / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("Stop the running service before starting a second instance or re-logging in.")
        head = git("rev-parse", "HEAD")
        active = ACTIVE.read_text(encoding="ascii").strip() if ACTIVE.exists() else None
        sha = active or head
        if active and active != head and not (STATE / "instagram.json").is_file():
            try:
                git("merge-base", "--is-ancestor", active, head)
            except subprocess.CalledProcessError:
                pass
            else:
                sha = head
        release = prepare(sha)
        if sha != active:
            save_active(sha)
        if sys.argv[1:2] == ["login"]:
            return subprocess.call(command(release, *sys.argv[1:]), cwd=release)
        if not os.environ.get("TELEGRAM_BOT_TOKEN") or not os.environ.get("TELEGRAM_OWNER_ID", "").isdigit():
            raise SystemExit("Set TELEGRAM_BOT_TOKEN and the numeric TELEGRAM_OWNER_ID.")
        return supervise(sha, release)


if __name__ == "__main__":
    sys.exit(main())

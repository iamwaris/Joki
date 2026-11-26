"""Run `harvey run` with no console window (started with pythonw.exe by the
"Harvey Run" scheduled task). Output goes to harvey-run.log. Exits at once if
Harvey is already running, so it never starts twice."""
import os
import subprocess
import sys
from pathlib import Path

HARVEY = Path(os.environ.get("HARVEY_HOME") or Path(__file__).resolve().parents[1])
LOG = Path(__file__).with_name("harvey-run.log")


def already_running() -> bool:
    out = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "Get-CimInstance Win32_Process | Where-Object { $_.Name -in 'harvey.exe','python.exe','pythonw.exe' -and $_.CommandLine -match "
         "'harvey(\\.exe)?\"?\\s+run\\b|harvey_hidden' } | Select-Object -Expand ProcessId"],
        capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW).stdout.split()
    # the venv's python/pythonw is a small launcher that starts the real
    # interpreter with the same command line, so skip ourselves and our parent
    me = {os.getpid(), os.getppid()}
    return any(int(p) not in me for p in out if p.isdigit())


if __name__ == "__main__":
    if already_running():
        sys.exit(0)
    if LOG.exists() and LOG.stat().st_size > 20 * 1024 * 1024:
        LOG.replace(LOG.with_suffix(".log.old"))
    os.chdir(HARVEY)
    sys.path.insert(0, str(HARVEY))
    log = open(LOG, "a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stderr = log
    os.environ["PYTHONIOENCODING"] = "utf-8"
    sys.argv = ["harvey", "run"]
    from harvey.cli import main
    main()

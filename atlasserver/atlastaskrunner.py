#!/usr/bin/env python3
"""Command line tool to start/stop/restart the task runner in a tmux session."""

import subprocess
import sys
from pathlib import Path

import psutil

from atlasserver.taskrunner.status import LOG_DIR

ATLASSERVERPATH = Path(__file__).resolve().parent.parent


def run_command(commands: list[str], print_output: bool = True) -> int:
    """Run a command and print the output as it runs."""
    proc = subprocess.Popen(
        commands,
        shell=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,  # merged, so a full stderr pipe can't deadlock the stdout read
        encoding="utf-8",
        bufsize=1,
        universal_newlines=True,
    )

    exit_now = False
    if print_output:
        try:
            if proc.stdout is not None:
                for line in iter(proc.stdout.readline, ""):
                    print(line, end="")
        except KeyboardInterrupt:
            exit_now = True

    stdout, _stderr = proc.communicate()
    if print_output and stdout:
        print(stdout, end="")

    if exit_now:
        sys.exit(130)
    assert proc.returncode is not None
    return proc.returncode


def print_tips() -> None:
    """Print tips for using the task runner."""
    print()
    print("to attach to the session (be careful not to stop the task runner!):")
    print("  tmux attach -t atlastaskrunner")
    print("check the log with:")
    print("  atlastaskrunner log [tail command-line arguments]")


def taskrunner_session_exists() -> bool:
    """Check if the tmux session exists."""
    returncode = run_command(["tmux", "has", "-t", "atlastaskrunner"], print_output=False)

    return returncode == 0


TASKRUNNER_PIDFILE = Path("/tmp/atlasforced/taskrunner.pid")

# The script that writes TASKRUNNER_PIDFILE. The pid in the file is the pid of the bash process
# that runs this script, and the path of the script is in the command line of that process.
SUPERVISOR_SCRIPT = "supervise_atlastaskrunner.sh"


def is_supervisor_process(pid: int) -> bool:
    """Return True if the process with this pid runs SUPERVISOR_SCRIPT.

    A pid file outlives an unclean exit, and a different process can have the pid later. A process
    that does not exist, or whose command line this user cannot read, is not the supervisor: the
    supervisor runs as this user.
    """
    try:
        cmdline = psutil.Process(pid).cmdline()
    except psutil.Error:
        return False
    return any(Path(arg).name == SUPERVISOR_SCRIPT for arg in cmdline)


def read_pidfile(pidfile: Path) -> int | None:
    """Return the pid the file holds, or None for a file that does not hold one.

    A file truncated by an unclean exit says nothing about what is running, and an exception here
    made `start` and `restart` fail until the file was removed by hand.
    """
    try:
        return int(pidfile.read_text(encoding="utf-8").strip())
    except ValueError:
        print(f"Ignoring unreadable pid file {pidfile}")
        return None


def start() -> None:
    """Start the task runner in a tmux session."""
    if taskrunner_session_exists():
        print("atlastaskrunner tmux session already exists")
    else:
        print("Starting atlastaskrunner tmux session")
        if TASKRUNNER_PIDFILE.is_file():
            pid = read_pidfile(TASKRUNNER_PIDFILE)
            if pid is None or not is_supervisor_process(pid):
                # the supervisor ended, or the file is not a pid: either way it must not stop a start
                TASKRUNNER_PIDFILE.unlink(missing_ok=True)

        supervisorpath = ATLASSERVERPATH / "atlasserver" / "taskrunner" / SUPERVISOR_SCRIPT
        run_command(
            [
                "tmux",
                "new-session",
                "-d",
                "-s",
                "atlastaskrunner",
                f"'{supervisorpath}'",
            ]
        )

    print_tips()


def stop() -> None:
    """Stop the task runner."""
    if taskrunner_session_exists():
        print("Stopping atlastaskrunner tmux session")
        run_command(["tmux", "send-keys", "-t", "atlastaskrunner", "C-C"])
        run_command(["tmux", "kill-session", "-t", "atlastaskrunner"])
    else:
        print("task runner tmux session does not exist")

    TASKRUNNER_PIDFILE.unlink(missing_ok=True)


def main() -> None:
    """Handle commands for starting/stopping the task runner or viewing the log."""
    if len(sys.argv) == 2 and sys.argv[1] == "start":
        start()

    elif len(sys.argv) == 2 and sys.argv[1] == "restart":
        stop()
        start()

    elif len(sys.argv) == 2 and sys.argv[1] == "stop":
        stop()

    elif len(sys.argv) >= 2 and sys.argv[1] == "log":
        run_command(
            [
                "tail",
                "-f",
                "-n30",
                *sys.argv[2:],  # pass any additional arguments to tail
                # the directory the runner writes to, from the module both processes read it from
                str(LOG_DIR / "fprunnerlog_latest.txt"),
            ]
        )

    else:
        print("Usage: atlastaskrunner [start|restart|stop|log] [-f]")
        print_tips()
        sys.exit(3)


if __name__ == "__main__":
    main()

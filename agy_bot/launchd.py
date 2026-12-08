"""macOS launchd LaunchAgent manager for Antigravity Bot (T21, ADR-008)."""

from __future__ import annotations

import os
import plistlib
import re
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agy_bot.memory import atomic_write_text

SERVICE_LABEL = "com.antigravity.bot"
DEFAULT_LAUNCH_AGENTS_DIR = Path.home() / "Library" / "LaunchAgents"


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


CommandRunner = Callable[[list[str]], CommandResult]


def _default_runner(cmd: list[str]) -> CommandResult:
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return CommandResult(returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)


def resolve_program_arguments(
    base_dir: Path,
    *,
    python_executable: Path | None = None,
) -> list[str]:
    """Resolve the `agy-bot` entrypoint inside the active virtualenv (or `python -m agy_bot`)."""
    # Use abspath (NOT Path.resolve()) so `.venv/bin/python` symlinks stay inside the venv!
    py = Path(os.path.abspath(str(python_executable or Path(sys.executable))))
    candidate = py.parent / "agy-bot"
    root = str(base_dir.resolve())
    if candidate.exists() and os.access(candidate, os.X_OK):
        return [str(candidate), "--dir", root, "run"]
    return [str(py), "-m", "agy_bot", "--dir", root, "run"]


def build_launchd_plist(
    *,
    base_dir: Path,
    logs_dir: Path,
    home_dir: Path | None = None,
    python_executable: Path | None = None,
    label: str = SERVICE_LABEL,
) -> dict[str, Any]:
    """Build the LaunchAgent plist dictionary (zero secrets; secrets stay in macOS Keychain)."""
    root = base_dir.resolve()
    logs = logs_dir.resolve()
    home = (home_dir or Path.home()).resolve()

    env_path = f"{home / '.local' / 'bin'}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"

    return {
        "Label": label,
        "ProgramArguments": resolve_program_arguments(root, python_executable=python_executable),
        "WorkingDirectory": str(root),
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        "EnvironmentVariables": {
            "PATH": env_path,
            "LANG": "en_US.UTF-8",
            "PYTHONUNBUFFERED": "1",
        },
        "StandardOutPath": str(logs / "launchd.stdout.log"),
        "StandardErrorPath": str(logs / "launchd.stderr.log"),
    }


def render_launchd_plist_xml(plist_data: dict[str, Any]) -> str:
    """Serialize plist dict to valid Apple XML plist format."""
    return plistlib.dumps(plist_data, fmt=plistlib.FMT_XML, sort_keys=True).decode("utf-8")


@dataclass(frozen=True)
class ServiceStatus:
    installed: bool
    loaded: bool
    pid: int | None
    state: str
    plist_path: Path
    logs_dir: Path


_PID_RE = re.compile(r"\bpid\s*=\s*(\d+)")
_STATE_RE = re.compile(r"\bstate\s*=\s*([a-zA-Z0-9_-]+)")


class LaunchdManager:
    """Idempotent install/uninstall/status/logs manager for the macOS user LaunchAgent."""

    def __init__(
        self,
        *,
        base_dir: Path,
        logs_dir: Path,
        launch_agents_dir: Path = DEFAULT_LAUNCH_AGENTS_DIR,
        label: str = SERVICE_LABEL,
        uid: int | None = None,
        runner: CommandRunner = _default_runner,
        python_executable: Path | None = None,
    ) -> None:
        self.base_dir = base_dir.resolve()
        self.logs_dir = logs_dir.resolve()
        self.launch_agents_dir = launch_agents_dir
        self.label = label
        self.uid = os.getuid() if uid is None else uid
        self._runner = runner
        self._python_executable = python_executable

    @property
    def domain(self) -> str:
        return f"gui/{self.uid}"

    @property
    def service_target(self) -> str:
        return f"{self.domain}/{self.label}"

    @property
    def plist_path(self) -> Path:
        return self.launch_agents_dir / f"{self.label}.plist"

    def install(self) -> tuple[bool, str]:
        """Write plist atomically and bootstrap into the current macOS user GUI domain."""
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.launch_agents_dir.mkdir(parents=True, exist_ok=True)

        plist_data = build_launchd_plist(
            base_dir=self.base_dir,
            logs_dir=self.logs_dir,
            python_executable=self._python_executable,
            label=self.label,
        )
        xml = render_launchd_plist_xml(plist_data)
        atomic_write_text(self.plist_path, xml)

        # Boot out any existing instance first so reinstall is cleanly idempotent.
        self._runner(["launchctl", "bootout", self.domain, str(self.plist_path)])
        res = self._runner(["launchctl", "bootstrap", self.domain, str(self.plist_path)])
        if res.returncode != 0:
            err = (res.stderr or res.stdout).strip() or f"exit code {res.returncode}"
            return (
                False,
                f"Wrote {self.plist_path}, but `launchctl bootstrap` failed: {err}",
            )

        notes = [
            f"Installed and started LaunchAgent `{self.label}` ({self.plist_path}).",
            f"Logs: {self.logs_dir / 'bot.log'} (and launchd stdout/stderr in {self.logs_dir}).",
            "macOS first-run notes:",
            "- If prompted by macOS Keychain, click 'Always Allow' so the background daemon "
            "can read its Slack and Gmail tokens.",
        ]
        docs_dir = (Path.home() / "Documents").resolve()
        if self.base_dir == docs_dir or docs_dir in self.base_dir.parents:
            notes.append(
                "- Because this repo is under ~/Documents, grant Documents folder access if "
                "macOS TCC prompts (or relocate outside ~/Documents if launchd reports EPERM)."
            )
        return True, "\n".join(notes)

    def uninstall(self) -> tuple[bool, str]:
        """Boot out the LaunchAgent (if loaded) and remove the plist file idempotently."""
        existed = self.plist_path.exists()
        self._runner(["launchctl", "bootout", self.domain, str(self.plist_path)])
        if existed:
            self.plist_path.unlink(missing_ok=True)
            return True, f"Uninstalled LaunchAgent `{self.label}` and removed {self.plist_path}."
        return True, f"LaunchAgent `{self.label}` was not installed ({self.plist_path})."

    def status(self) -> ServiceStatus:
        """Inspect plist presence and `launchctl print` state."""
        installed = self.plist_path.exists()
        res = self._runner(["launchctl", "print", self.service_target])
        if res.returncode != 0:
            return ServiceStatus(
                installed=installed,
                loaded=False,
                pid=None,
                state="stopped" if installed else "not installed",
                plist_path=self.plist_path,
                logs_dir=self.logs_dir,
            )
        pid_m = _PID_RE.search(res.stdout)
        state_m = _STATE_RE.search(res.stdout)
        return ServiceStatus(
            installed=installed,
            loaded=True,
            pid=int(pid_m.group(1)) if pid_m else None,
            state=state_m.group(1) if state_m else "loaded",
            plist_path=self.plist_path,
            logs_dir=self.logs_dir,
        )

    def read_logs(self, *, lines: int = 50, stderr: bool = False) -> str:
        """Read the trailing `lines` of bot.log (or launchd.stderr.log)."""
        target = self.logs_dir / ("launchd.stderr.log" if stderr else "bot.log")
        if not target.exists():
            return f"No log file yet at {target}."
        content = target.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(content[-max(1, lines) :])

    def follow_logs(
        self,
        *,
        lines: int = 50,
        stderr: bool = False,
        out: Callable[[str], None] = print,
        poll_sec: float = 0.5,
    ) -> None:
        """Print trailing lines and stream appended lines until KeyboardInterrupt."""
        target = self.logs_dir / ("launchd.stderr.log" if stderr else "bot.log")
        initial = self.read_logs(lines=lines, stderr=stderr)
        if initial:
            out(initial)
        pos = target.stat().st_size if target.exists() else 0
        try:
            while True:
                time.sleep(poll_sec)
                if not target.exists():
                    continue
                size = target.stat().st_size
                if size < pos:
                    pos = 0
                if size > pos:
                    with target.open("r", encoding="utf-8", errors="replace") as fh:
                        fh.seek(pos)
                        chunk = fh.read()
                        pos = fh.tell()
                    for line in chunk.splitlines():
                        out(line)
        except KeyboardInterrupt:
            return

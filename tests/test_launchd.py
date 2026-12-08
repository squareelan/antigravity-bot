"""Unit tests for T21: macOS launchd LaunchAgent plist generation & lifecycle CLI."""

from __future__ import annotations

import plistlib
from pathlib import Path

from agy_bot.cli import build_parser, handle_service_command
from agy_bot.launchd import (
    SERVICE_LABEL,
    CommandResult,
    LaunchdManager,
    build_launchd_plist,
    render_launchd_plist_xml,
)


def test_build_and_parse_launchd_plist_xml(tmp_path: Path) -> None:
    logs_dir = tmp_path / "data" / "logs"
    fake_venv_bin = tmp_path / ".venv" / "bin"
    fake_venv_bin.mkdir(parents=True)
    fake_py = fake_venv_bin / "python3"
    fake_py.write_text("", encoding="utf-8")
    fake_cli = fake_venv_bin / "agy-bot"
    fake_cli.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_cli.chmod(0o755)

    plist_dict = build_launchd_plist(
        base_dir=tmp_path,
        logs_dir=logs_dir,
        home_dir=Path("/Users/tester"),
        python_executable=fake_py,
    )
    xml = render_launchd_plist_xml(plist_dict)
    parsed = plistlib.loads(xml.encode("utf-8"))

    assert parsed["Label"] == SERVICE_LABEL
    assert parsed["ProgramArguments"] == [
        str(fake_cli.resolve()),
        "--dir",
        str(tmp_path.resolve()),
        "run",
    ]
    assert parsed["WorkingDirectory"] == str(tmp_path.resolve())
    assert parsed["RunAtLoad"] is True
    assert parsed["KeepAlive"] is True
    assert parsed["ThrottleInterval"] == 10
    assert parsed["StandardOutPath"] == str((logs_dir / "launchd.stdout.log").resolve())
    assert parsed["StandardErrorPath"] == str((logs_dir / "launchd.stderr.log").resolve())

    env = parsed["EnvironmentVariables"]
    assert "/Users/tester/.local/bin" in env["PATH"]
    assert "/opt/homebrew/bin" in env["PATH"]
    assert env["LANG"] == "en_US.UTF-8"
    # Zero secret tokens in plist environment!
    assert not any("TOKEN" in k or "PASSWORD" in k or "SECRET" in k for k in env)

    # Symlinked `.venv/bin/python` pointing to an external Homebrew Python must stay inside venv!
    sys_py = tmp_path / "external_python3"
    sys_py.write_text("", encoding="utf-8")
    venv_py_link = fake_venv_bin / "python"
    venv_py_link.symlink_to(sys_py)
    plist_symlink = build_launchd_plist(
        base_dir=tmp_path,
        logs_dir=logs_dir,
        home_dir=Path("/Users/tester"),
        python_executable=venv_py_link,
    )
    assert plist_symlink["ProgramArguments"][0] == str(fake_cli)


def test_launchd_manager_install_status_uninstall_idempotent(tmp_path: Path) -> None:
    calls: list[list[str]] = []
    is_loaded = [False]

    def fake_runner(cmd: list[str]) -> CommandResult:
        calls.append(cmd)
        if cmd[:2] == ["launchctl", "bootout"]:
            was_loaded = is_loaded[0]
            is_loaded[0] = False
            return CommandResult(returncode=0 if was_loaded else 3, stdout="", stderr="")
        if cmd[:2] == ["launchctl", "bootstrap"]:
            is_loaded[0] = True
            return CommandResult(returncode=0, stdout="", stderr="")
        if cmd[:2] == ["launchctl", "print"]:
            if is_loaded[0]:
                return CommandResult(
                    returncode=0,
                    stdout="gui/501/com.antigravity.bot = {\n\tstate = running\n\tpid = 43210\n}",
                    stderr="",
                )
            return CommandResult(returncode=113, stdout="", stderr="Could not find service")
        return CommandResult(returncode=1, stdout="", stderr="unknown")

    agents_dir = tmp_path / "LaunchAgents"
    logs_dir = tmp_path / "data" / "logs"
    mgr = LaunchdManager(
        base_dir=tmp_path,
        logs_dir=logs_dir,
        launch_agents_dir=agents_dir,
        uid=501,
        runner=fake_runner,
    )

    # Not installed initially
    st0 = mgr.status()
    assert st0.installed is False
    assert st0.loaded is False
    assert st0.state == "not installed"

    # Install writes valid plist and runs bootout + bootstrap
    ok, msg = mgr.install()
    assert ok is True
    assert mgr.plist_path.exists()
    assert "Always Allow" in msg
    assert ["launchctl", "bootstrap", "gui/501", str(mgr.plist_path)] in calls

    # Re-install is cleanly idempotent
    ok2, _ = mgr.install()
    assert ok2 is True

    # Status reports running pid
    st1 = mgr.status()
    assert st1.installed is True
    assert st1.loaded is True
    assert st1.pid == 43210
    assert st1.state == "running"

    # Uninstall removes plist and second uninstall succeeds gracefully
    ok_un1, msg_un1 = mgr.uninstall()
    assert ok_un1 is True
    assert not mgr.plist_path.exists()
    assert "Uninstalled" in msg_un1

    ok_un2, msg_un2 = mgr.uninstall()
    assert ok_un2 is True
    assert "was not installed" in msg_un2


def test_cli_service_subcommands_and_logs(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text("slack:\n  enabled: false\n", encoding="utf-8")
    logs_dir = tmp_path / "data" / "logs"
    logs_dir.mkdir(parents=True)
    (logs_dir / "bot.log").write_text("line1\nline2\nline3\n", encoding="utf-8")

    def fake_runner(cmd: list[str]) -> CommandResult:
        return CommandResult(returncode=0, stdout="state = running\npid = 999\n", stderr="")

    mgr = LaunchdManager(
        base_dir=tmp_path,
        logs_dir=logs_dir,
        launch_agents_dir=tmp_path / "LaunchAgents",
        uid=501,
        runner=fake_runner,
    )
    parser = build_parser()

    out_status: list[str] = []
    args = parser.parse_args(["--dir", str(tmp_path), "service", "status"])
    assert handle_service_command(args, base_dir=tmp_path, manager=mgr, out=out_status.append) == 0
    assert any("pid=999" in line for line in out_status)

    out_logs: list[str] = []
    args = parser.parse_args(["--dir", str(tmp_path), "service", "logs", "-n", "2"])
    assert handle_service_command(args, base_dir=tmp_path, manager=mgr, out=out_logs.append) == 0
    assert out_logs == ["line2\nline3"]

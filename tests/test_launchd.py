from __future__ import annotations

import os
import plistlib
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from upload_service import __version__
from upload_service.macos_runtime import (
    check_storage,
    mount_matches,
    render_launch_agent,
)


PROJECT_ROOT = Path(__file__).resolve().parent.parent
LABEL = "me.gorani.image-upload"


class LaunchAgentAssetTests(unittest.TestCase):
    def test_launch_agent_template_has_expected_runtime_contract(self) -> None:
        template_path = PROJECT_ROOT / "launchd" / f"{LABEL}.plist.template"
        with tempfile.TemporaryDirectory() as temp_dir:
            output_path = Path(temp_dir) / "agent.plist"
            with patch("upload_service.macos_runtime.os.fsync") as fsync:
                render_launch_agent(
                    template_path,
                    output_path,
                    {
                        "app_executable": "/tmp/home/Applications/A&B.app/Contents/MacOS/App",
                        "supervisor_script": "/tmp/image|gorani/scripts/supervise.sh",
                        "project_root": "/tmp/image<gorani>",
                        "runtime_path": "/opt/homebrew/bin:/usr/bin:/bin",
                        "smb_url": "smb://ksj@DESKTOP-0217PLD/gorani&images",
                        "mount_point": "/Volumes/gorani<images>",
                        "storage_root": "/Volumes/gorani<images>/image-store",
                        "upload_host": "127.0.0.1",
                        "upload_port": "8090",
                        "stdout_path": "/tmp/logs/service&out.log",
                        "stderr_path": "/tmp/logs/service<error>.log",
                    },
                )
                fsync.assert_called_once()
            config = plistlib.loads(output_path.read_bytes())

        self.assertEqual(config["Label"], LABEL)
        self.assertEqual(
            config["ProgramArguments"],
            [
                "/tmp/home/Applications/A&B.app/Contents/MacOS/App",
                "/tmp/image|gorani/scripts/supervise.sh",
            ],
        )
        self.assertTrue(config["RunAtLoad"])
        self.assertTrue(config["KeepAlive"])
        self.assertEqual(
            config["EnvironmentVariables"]["IMAGE_STORAGE_ROOT"],
            "/Volumes/gorani<images>/image-store",
        )
        self.assertIn(
            "/opt/homebrew/bin",
            config["EnvironmentVariables"]["PATH"],
        )
        self.assertEqual(config["EnvironmentVariables"]["IMAGE_UPLOAD_PORT"], "8090")
        self.assertEqual(
            config["EnvironmentVariables"]["GORANI_SMB_HOST"],
            "desktop-0217pld",
        )

    def test_launch_agent_assets_do_not_contain_a_password(self) -> None:
        managed_paths = [
            PROJECT_ROOT / "launchd" / f"{LABEL}.plist.template",
            PROJECT_ROOT / "scripts" / "install-launch-agent.sh",
            PROJECT_ROOT / "scripts" / "supervise-service.sh",
            PROJECT_ROOT / "launchd" / "GoraniImageUploadLauncher.swift",
        ]

        for path in managed_paths:
            contents = path.read_text(encoding="utf-8").lower()
            self.assertNotIn("smb_password", contents, path.name)
            self.assertNotIn("ksj:", contents, path.name)

    def test_installer_uses_service_storage_with_an_explicit_override(self) -> None:
        installer = (PROJECT_ROOT / "scripts" / "install-launch-agent.sh").read_text(
            encoding="utf-8"
        )

        self.assertIn("print(settings.storage_root)", installer)
        self.assertIn(
            'storage_root="${GORANI_LAUNCHD_STORAGE_ROOT:-${settings_lines[3]}}"',
            installer,
        )

    @unittest.skipUnless(sys.platform == "darwin", "LaunchAgent is macOS-only")
    def test_supervisor_requests_one_mount_per_disconnect(self) -> None:
        supervisor = (PROJECT_ROOT / "scripts" / "supervise-service.sh").read_text()
        wait_function = supervisor.split("wait_for_storage() {", 1)[1].split("\n}", 1)[0]
        script = "wait_for_storage() {" + wait_function + "\n}"
        script = script.replace("/usr/bin/open", "request_mount").replace("/bin/sleep", ":")
        result = subprocess.run(
            ["zsh", "-c", script + """
retry_seconds=1
smb_url=test
log() { :; }
is_storage_ready() { (( ++checks >= 5 )); }
is_smb_host_ready() { return 0; }
request_mount() { (( ++requests )); }
requests=0
for outage in 1 2; do
  checks=0
  wait_for_storage
done
print "$requests"
"""], capture_output=True, text=True, check=True, timeout=5,
        )
        self.assertEqual(result.stdout.strip(), "2")

    @unittest.skipUnless(sys.platform == "darwin", "LaunchAgent is macOS-only")
    def test_installer_waits_for_the_old_service_to_stop(self) -> None:
        installer = (PROJECT_ROOT / "scripts" / "install-launch-agent.sh").read_text(
            encoding="utf-8"
        )
        start = installer.index('/bin/launchctl bootout "${domain}/${label}"')
        end = installer.index('/bin/launchctl enable "${domain}/${label}"')
        script = installer[start:end].replace("/bin/launchctl", "launchctl")
        script = script.replace("/bin/sleep", "pause")
        # launchd 대역: bootout은 바로 돌아오고, 서비스가 끝날 때까지 bootstrap을 거부한다.
        doubles = """
set -euo pipefail
domain=gui/0 label=test plist_path=test.plist
typeset -F now=0 stopped_at=0
pause() { now=$((now + $1)); }
launchctl() {
  case "$1" in
    bootout) stopped_at=$((now + stop_seconds)) ;;
    print) ((now < stopped_at)) ;;
    bootstrap) ((now >= stopped_at)) ;;
  esac
}
"""
        for stop_seconds, returncode in ((0, 0), (20, 0), (600, 1)):
            with self.subTest(stop_seconds=stop_seconds):
                result = subprocess.run(
                    ["zsh", "-c", f"stop_seconds={stop_seconds}\n{doubles}{script}"],
                    capture_output=True, text=True, timeout=5,
                )
                self.assertEqual(result.returncode, returncode, result.stderr)
                self.assertEqual(result.stdout.count("기다립니다"), int(stop_seconds > 0))

    def test_app_declares_network_volume_usage(self) -> None:
        info_path = PROJECT_ROOT / "launchd" / "GoraniImageUpload-Info.plist"
        info = plistlib.loads(info_path.read_bytes())

        self.assertEqual(info["CFBundleIdentifier"], LABEL)
        self.assertEqual(info["CFBundleShortVersionString"], __version__)
        self.assertEqual(
            (PROJECT_ROOT / "VERSION.txt").read_text(encoding="utf-8").strip(),
            __version__,
        )
        self.assertTrue(info["LSUIElement"])
        self.assertIn("NSNetworkVolumesUsageDescription", info)
        self.assertIn("NSLocalNetworkUsageDescription", info)

    def test_mount_identity_requires_expected_server_and_share(self) -> None:
        mount_output = (
            "//ksj@DESKTOP-0217PLD/gorani-images on /Volumes/gorani-images "
            "(smbfs, nodev, nosuid)\n"
        )
        self.assertTrue(
            mount_matches(
                mount_output,
                "/Volumes/gorani-images",
                "smb://ksj@desktop-0217pld/gorani-images",
            )
        )
        self.assertFalse(
            mount_matches(
                mount_output,
                "/Volumes/gorani-images",
                "smb://ksj@desktop-0217pld/other-share",
            )
        )
        self.assertFalse(
            mount_matches(
                mount_output,
                "/Volumes/gorani-images",
                "smb://ksj@other-server/gorani-images",
            )
        )

    def test_storage_check_rejects_an_unreachable_smb_server(self) -> None:
        mount_output = (
            "//ksj@DESKTOP-0217PLD/gorani-images on /Volumes/gorani-images "
            "(smbfs, nodev, nosuid)\n"
        )
        mount_result = subprocess.CompletedProcess(
            args=["/sbin/mount"],
            returncode=0,
            stdout=mount_output,
            stderr="",
        )

        with patch(
            "upload_service.macos_runtime.subprocess.run",
            return_value=mount_result,
        ), patch(
            "upload_service.macos_runtime.socket.create_connection",
            side_effect=OSError("SMB server is unreachable"),
        ), patch(
            "upload_service.macos_runtime._bounded_storage_paths"
        ) as bounded_paths:
            ready, message = check_storage(
                "smb://ksj@DESKTOP-0217PLD/gorani-images",
                Path("/Volumes/gorani-images"),
                Path("/Volumes/gorani-images/image-store"),
                2,
            )

        self.assertFalse(ready)
        self.assertIn("unreachable", message)
        bounded_paths.assert_not_called()

    def test_storage_check_rejects_a_root_on_another_volume(self) -> None:
        mount_output = (
            "//ksj@DESKTOP-0217PLD/gorani-images on /Volumes/gorani-images "
            "(smbfs, nodev, nosuid)\n"
        )
        mount_result = subprocess.CompletedProcess(
            args=["/sbin/mount"],
            returncode=0,
            stdout=mount_output,
            stderr="",
        )

        with patch(
            "upload_service.macos_runtime.subprocess.run",
            return_value=mount_result,
        ), patch(
            "upload_service.macos_runtime.socket.create_connection"
        ), patch(
            "upload_service.macos_runtime._bounded_storage_paths",
            return_value=(
                Path("/Volumes/gorani-images"),
                Path("/Volumes/other/image-store"),
            ),
        ):
            ready, message = check_storage(
                "smb://ksj@DESKTOP-0217PLD/gorani-images",
                Path("/Volumes/gorani-images"),
                Path("/Volumes/gorani-images/image-store"),
                2,
            )

        self.assertFalse(ready)
        self.assertIn("resolves outside", message)

    def test_plist_renderer_rejects_an_smb_password(self) -> None:
        template_path = PROJECT_ROOT / "launchd" / f"{LABEL}.plist.template"
        with tempfile.TemporaryDirectory() as temp_dir:
            output_path = Path(temp_dir) / "agent.plist"
            values = {
                "app_executable": "/tmp/GoraniImageUpload",
                "supervisor_script": "/tmp/supervise-service.sh",
                "project_root": str(PROJECT_ROOT),
                "runtime_path": "/usr/bin:/bin:/usr/sbin:/sbin",
                "smb_url": "smb://user:secret@DESKTOP-0217PLD/gorani-images",
                "mount_point": "/Volumes/gorani-images",
                "storage_root": "/Volumes/gorani-images/image-store",
                "upload_host": "127.0.0.1",
                "upload_port": "8080",
                "stdout_path": "/tmp/service.log",
                "stderr_path": "/tmp/service-error.log",
            }

            with self.assertRaisesRegex(ValueError, "must not include a password"):
                render_launch_agent(template_path, output_path, values)

            self.assertFalse(output_path.exists())

    def test_plist_renderer_rejects_storage_outside_the_mount(self) -> None:
        template_path = PROJECT_ROOT / "launchd" / f"{LABEL}.plist.template"
        with tempfile.TemporaryDirectory() as temp_dir:
            output_path = Path(temp_dir) / "agent.plist"
            values = {
                "app_executable": "/tmp/GoraniImageUpload",
                "supervisor_script": "/tmp/supervise-service.sh",
                "project_root": str(PROJECT_ROOT),
                "runtime_path": "/usr/bin:/bin:/usr/sbin:/sbin",
                "smb_url": "smb://user@DESKTOP-0217PLD/gorani-images",
                "mount_point": "/Volumes/gorani-images",
                "storage_root": "/Volumes/other/image-store",
                "upload_host": "127.0.0.1",
                "upload_port": "8080",
                "stdout_path": "/tmp/service.log",
                "stderr_path": "/tmp/service-error.log",
            }

            with self.assertRaisesRegex(ValueError, "inside the SMB mount point"):
                render_launch_agent(template_path, output_path, values)

            self.assertFalse(output_path.exists())

    @unittest.skipUnless(sys.platform == "darwin", "LaunchAgent is macOS-only")
    def test_status_uses_installed_port_and_fails_on_component_errors(self) -> None:
        template_path = PROJECT_ROOT / "launchd" / f"{LABEL}.plist.template"
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_home = Path(temp_dir)
            plist_path = temp_home / "Library" / "LaunchAgents" / f"{LABEL}.plist"
            render_launch_agent(
                template_path,
                plist_path,
                {
                    "app_executable": "/tmp/GoraniImageUpload",
                    "supervisor_script": "/tmp/supervise-service.sh",
                    "project_root": str(PROJECT_ROOT),
                    "runtime_path": "/usr/bin:/bin:/usr/sbin:/sbin",
                    "smb_url": "smb://user@unreachable.invalid/images",
                    "mount_point": "/Volumes/not-mounted",
                    "storage_root": "/Volumes/not-mounted/image-store",
                    "upload_host": "0.0.0.0",
                    "upload_port": "8090",
                    "stdout_path": "/tmp/service.log",
                    "stderr_path": "/tmp/service-error.log",
                },
            )
            environment = {**os.environ, "HOME": str(temp_home)}
            # 상태 스크립트는 자기 프로젝트의 .venv를 쓰는데 저장소에는 .venv가 없다. 임시 프로젝트에 시험을 돌리는
            # Python을 연결하고 검사 출력을 남겨, 검사를 실행하지 못한 경우를 연결 끊김으로 오인하지 않게 한다.
            project = temp_home / "project"
            status_script = project / "scripts" / "service-status.sh"
            python_bin = project / ".venv" / "bin" / "python"
            check_output = temp_home / "check-output"
            for path in (status_script, python_bin):
                path.parent.mkdir(parents=True)
            shutil.copy(PROJECT_ROOT / "scripts" / "service-status.sh", status_script)
            python_bin.write_text(
                f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@" >>{shlex.quote(str(check_output))} 2>&1\n',
                encoding="utf-8",
            )
            python_bin.chmod(0o755)

            url_result = subprocess.run(
                [status_script, "--health-url"],
                check=True,
                capture_output=True,
                text=True,
                env=environment,
            )
            status_result = subprocess.run(
                [status_script],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
                cwd=PROJECT_ROOT,
            )
            self.assertEqual(
                check_output.read_text(encoding="utf-8"), "expected SMB share is not mounted\n"
            )

        self.assertEqual(
            url_result.stdout.strip(),
            "http://127.0.0.1:8090/healthz",
        )
        self.assertEqual(status_result.returncode, 1)
        self.assertIn("SMB: disconnected", status_result.stdout)
        self.assertIn("HTTP: unavailable (http://127.0.0.1:8090/healthz)", status_result.stdout)


if __name__ == "__main__":
    unittest.main()

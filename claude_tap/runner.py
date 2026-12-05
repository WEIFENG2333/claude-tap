"""Spawn the target CLI (one of :mod:`claude_tap.clients`) under the running proxy."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from claude_tap.clients import LAUNCH_CLEANUP_PATH_ENV, Client

log = logging.getLogger("claude_tap")

_PROXY_ENV_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)

_CODEX_APP_BUNDLE_ID = "com.openai.codex"
_CODEX_APP_QUIT_TIMEOUT_SECONDS = 10.0
_CODEX_APP_EXECUTABLE_CANDIDATES = (
    Path("/Applications/ChatGPT.app/Contents/MacOS/ChatGPT"),
    Path("/Applications/Codex.app/Contents/MacOS/Codex"),
)


def _install_forward_proxy_env(env: dict[str, str], proxy_url: str, ca_cert_path: Path | None) -> None:
    """Inject ``HTTPS_PROXY`` (all standard variants) and CA-trust env vars.

    The CA env covers the three runtimes our supported clients use:
      - ``NODE_EXTRA_CA_CERTS`` — Node.js (Claude Code, Cursor, opencode, Pi, iFlow)
      - ``SSL_CERT_FILE`` — Python ``ssl`` (Kimi, Hermes)
      - ``REQUESTS_CA_BUNDLE`` — Python ``requests`` library
    """

    for k in _PROXY_ENV_VARS:
        env[k] = proxy_url
    # Node's built-in fetch only reads the proxy environment when this opt-in
    # is set. Unsupported Node releases ignore the variable.
    env["NODE_USE_ENV_PROXY"] = "1"
    env["NO_PROXY"] = "127.0.0.1,localhost"
    if ca_cert_path:
        ca = str(ca_cert_path)
        env["NODE_EXTRA_CA_CERTS"] = ca
        env["SSL_CERT_FILE"] = ca
        env["CODEX_CA_CERTIFICATE"] = ca
        env["REQUESTS_CA_BUNDLE"] = ca


def _claude_settings_arg(proxy_url: str, ca_cert_path: Path | None) -> list[str]:
    payload: dict[str, dict[str, str]] = {
        "env": {
            "HTTP_PROXY": proxy_url,
            "HTTPS_PROXY": proxy_url,
            "ALL_PROXY": proxy_url,
            "http_proxy": proxy_url,
            "https_proxy": proxy_url,
            "all_proxy": proxy_url,
        }
    }
    if ca_cert_path:
        payload["env"]["NODE_EXTRA_CA_CERTS"] = str(ca_cert_path)
    return ["--settings", json.dumps(payload, separators=(",", ":"))]


def _strip_proxy_env_for_reverse(env: dict[str, str]) -> None:
    """Avoid sending localhost reverse-proxy traffic through an outer proxy.

    In reverse mode the child client should connect directly to claude-tap's
    local base URL. Some runtimes do not honor NO_PROXY reliably for localhost
    once HTTP_PROXY/ALL_PROXY are present, so remove inherited proxy variables
    from the child process. The claude-tap parent still keeps its own proxy env
    and can use it for outbound upstream traffic.
    """

    for key in _PROXY_ENV_VARS:
        env.pop(key, None)
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["no_proxy"] = "127.0.0.1,localhost"


def _find_processes_by_command(command_path: str) -> list[int]:
    if sys.platform != "darwin":
        return []
    try:
        proc = subprocess.run(
            ["pgrep", "-f", re.escape(command_path)],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
    except OSError:
        return []

    pids: list[int] = []
    current_pid = os.getpid()
    for line in proc.stdout.splitlines():
        try:
            pid = int(line.strip())
        except ValueError:
            continue
        if pid != current_pid:
            pids.append(pid)
    return pids


def _macos_bundle_identifier(executable: Path) -> str | None:
    info_plist = executable.parent.parent / "Info.plist"
    try:
        with info_plist.open("rb") as handle:
            payload = plistlib.load(handle)
    except (OSError, plistlib.InvalidFileException, ValueError):
        return None
    bundle_id = payload.get("CFBundleIdentifier") if isinstance(payload, dict) else None
    return bundle_id if isinstance(bundle_id, str) else None


def _resolve_client_command(client: Client) -> str | None:
    if client.name != "codexapp":
        return client.cmd if shutil.which(client.cmd) is not None else None

    candidates: list[Path] = []
    for executable in _CODEX_APP_EXECUTABLE_CANDIDATES:
        candidates.append(executable)
        candidates.append(Path.home() / executable.relative_to("/"))

    for executable in candidates:
        if not executable.is_file():
            continue
        if "ChatGPT.app/" in executable.as_posix():
            if _macos_bundle_identifier(executable) != _CODEX_APP_BUNDLE_ID:
                continue
        return str(executable)
    return None


def _quit_codex_app() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        proc = subprocess.run(
            ["osascript", "-e", f'tell application id "{_CODEX_APP_BUNDLE_ID}" to quit'],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return False
    return proc.returncode == 0


def _wait_for_processes_to_exit(command_path: str, timeout_seconds: float = _CODEX_APP_QUIT_TIMEOUT_SECONDS) -> bool:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if not _find_processes_by_command(command_path):
            return True
        time.sleep(0.2)
    return not _find_processes_by_command(command_path)


def _confirm_quit_existing_codex_app(pids: list[int]) -> bool:
    pid_list = ", ".join(str(pid) for pid in pids)
    try:
        answer = input(
            f"[claude-tap] Codex App is already running (pid {pid_list}). "
            "Quit it so claude-tap can relaunch it with proxy capture? [Y/n] "
        )
    except EOFError:
        return False
    return answer.strip().lower() in {"", "y", "yes"}


def _prepare_codex_app_launch(command_path: str) -> bool:
    existing_pids = _find_processes_by_command(command_path)
    if not existing_pids:
        return True

    if not sys.stdin.isatty():
        sys.stderr.write(
            "[claude-tap] Codex App is already running. Quit it before running "
            "`claude-tap run codexapp` so the app-server inherits proxy settings.\n"
        )
        return False

    if not _confirm_quit_existing_codex_app(existing_pids):
        sys.stderr.write("[claude-tap] Aborted; existing Codex App was left running.\n")
        return False

    sys.stdout.write("[claude-tap] Quitting existing Codex App...\n")
    sys.stdout.flush()
    if not _quit_codex_app():
        sys.stderr.write("[claude-tap] Failed to ask Codex App to quit. Quit it manually and retry.\n")
        return False
    if not _wait_for_processes_to_exit(command_path):
        sys.stderr.write("[claude-tap] Timed out waiting for Codex App to quit. Quit it manually and retry.\n")
        return False
    return True


async def run_client(
    *,
    client: Client,
    proxy_port: int,
    proxy_host: str,
    forward_args: list[str],
    proxy_mode: str = "reverse",
    ca_cert_path: Path | None = None,
    yolo: bool = True,
) -> int:
    """Spawn ``client.cmd`` pointed at the local proxy and wait for it.

    Hands the foreground process group to the child so its TUI gets full
    terminal control (Cmd+Delete, Ctrl+U etc.). Translates Ctrl+C / Ctrl+Z
    to a clean child shutdown without suspending the proxy.
    """

    resolved_cmd = _resolve_client_command(client)
    if resolved_cmd is None:
        if client.name == "codexapp":
            install_hint = (
                "Install the ChatGPT desktop app in /Applications "
                "(bundle id com.openai.codex), or install the legacy Codex.app."
            )
        else:
            install_hint = f"Install {client.label} first: {client.install_url}"
        sys.stderr.write(f"\nError: '{client.cmd}' not found in PATH.\n{install_hint}\n")
        return 1

    if client.name == "codexapp" and not _prepare_codex_app_launch(resolved_cmd):
        return 1

    env = os.environ.copy()
    cmd_args = list(forward_args)
    proxy_url = f"http://{proxy_host}:{proxy_port}"

    redirect_env: dict[str, str] = {}
    redirect_args: list[str] = []
    cleanup_path: str | None = None
    if proxy_mode == "forward":
        _install_forward_proxy_env(env, proxy_url, ca_cert_path)
        # Claude Code reads proxy settings from its --settings JSON, not just
        # process env. Inject equivalent settings unless the user already
        # supplied --settings.
        if client.name == "claude":
            has_settings = any(a == "--settings" or a.startswith("--settings=") for a in cmd_args)
            if not has_settings:
                cmd_args = _claude_settings_arg(proxy_url, ca_cert_path) + cmd_args
    else:
        _strip_proxy_env_for_reverse(env)
        redirect_env = client.env_overrides(proxy_url)
        cleanup_path = redirect_env.pop(LAUNCH_CLEANUP_PATH_ENV, None)
        env.update(redirect_env)
        # Some clients (codex) ignore env-based base-URL overrides and need
        # CLI-level redirect (e.g. ``-c openai_base_url=…``).
        redirect_args = client.cli_args_overrides(proxy_url, os.environ)
        if client.name == "claude" and not any(a == "--settings" or a.startswith("--settings=") for a in cmd_args):
            redirect_args = ["--settings", json.dumps({"env": redirect_env})]
        cmd_args = redirect_args + cmd_args

    for key in client.pre_launch_env_purge:
        env.pop(key, None)

    yolo_args: list[str] = []
    if yolo:
        if client.yolo_args:
            yolo_args = list(client.yolo_args)
            if client.yolo_args_position == "after-first-arg" and cmd_args:
                # Some CLIs put global options after their subcommand.
                cmd_args = [cmd_args[0], *yolo_args, *cmd_args[1:]]
            else:
                # Default to leading flags so user-supplied args can override
                # later when the child CLI resolves conflicts by last value.
                cmd_args = yolo_args + cmd_args
        elif client.warn_on_missing_yolo:
            sys.stdout.write(
                f"[claude-tap] note: {client.label} has no single-flag yolo mode; "
                f"approve actions in-session or pass --no-yolo to silence this.\n"
            )

    cmd = [resolved_cmd] + cmd_args
    sys.stdout.write(f"\n[claude-tap] launching {client.label}: {' '.join(cmd)}\n")
    if proxy_mode == "forward":
        sys.stdout.write(f"[claude-tap] HTTPS_PROXY={proxy_url}\n")
        if ca_cert_path:
            sys.stdout.write(f"[claude-tap] NODE_EXTRA_CA_CERTS={ca_cert_path}\n")
            if client.name == "codexapp":
                sys.stdout.write(f"[claude-tap] CODEX_CA_CERTIFICATE={ca_cert_path}\n")
    else:
        for key, value in redirect_env.items():
            sys.stdout.write(f"[claude-tap] {key}={value}\n")
        if redirect_args:
            sys.stdout.write(f"[claude-tap] cli args: {' '.join(redirect_args)}\n")
    if yolo_args:
        sys.stdout.write(f"[claude-tap] yolo: {' '.join(yolo_args)}  (default; use --no-yolo to disable)\n")
    if client.suppress_child_output:
        sys.stdout.write(
            f"[claude-tap] {client.label} stdout/stderr suppressed; proxy trace still records API traffic\n"
        )
    sys.stdout.flush()

    use_fg = hasattr(os, "tcsetpgrp") and sys.stdin.isatty() and not client.suppress_child_output
    child_output = subprocess.DEVNULL if client.suppress_child_output else None
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        env=env,
        stdin=None,
        stdout=child_output,
        stderr=child_output,
        **({"process_group": 0} if use_fg else {}),
    )
    if use_fg:
        try:
            os.tcsetpgrp(sys.stdin.fileno(), proc.pid)
        except OSError:
            pass

    loop = asyncio.get_running_loop()
    old_sigtstp = signal.signal(signal.SIGTSTP, signal.SIG_IGN) if hasattr(signal, "SIGTSTP") else None
    sigint_count = 0

    def _on_sigint() -> None:
        nonlocal sigint_count
        sigint_count += 1
        if proc.returncode is not None:
            return
        if sigint_count == 1:
            proc.terminate()
            sys.stdout.write(f"\n[claude-tap] shutting down {client.label}... (Ctrl+C again to force)\n")
            sys.stdout.flush()
        else:
            proc.kill()

    def _on_sigtstp() -> None:
        if proc.returncode is None:
            proc.terminate()

    try:
        loop.add_signal_handler(signal.SIGINT, _on_sigint)
        if hasattr(signal, "SIGTSTP"):
            loop.add_signal_handler(signal.SIGTSTP, _on_sigtstp)
    except (NotImplementedError, OSError):
        pass

    code = await proc.wait()
    if cleanup_path:
        try:
            Path(cleanup_path).unlink(missing_ok=True)
        except OSError:
            pass

    if use_fg:
        old_ttou = signal.signal(signal.SIGTTOU, signal.SIG_IGN)
        try:
            os.tcsetpgrp(sys.stdin.fileno(), os.getpgrp())
        except OSError:
            pass
        signal.signal(signal.SIGTTOU, old_ttou)

    if old_sigtstp is not None and hasattr(signal, "SIGTSTP"):
        signal.signal(signal.SIGTSTP, old_sigtstp)
    for sig in (signal.SIGINT, getattr(signal, "SIGTSTP", None)):
        if sig is None:
            continue
        try:
            loop.remove_signal_handler(sig)
        except (NotImplementedError, OSError):
            pass

    interrupted_codes = {-signal.SIGINT, -signal.SIGTERM}
    if sigint_count and code in interrupted_codes:
        sys.stdout.write(f"\n[claude-tap] {client.label} stopped\n")
        sys.stdout.flush()
        return 0

    sys.stdout.write(f"\n[claude-tap] {client.label} exited with code {code}\n")
    sys.stdout.flush()
    return code

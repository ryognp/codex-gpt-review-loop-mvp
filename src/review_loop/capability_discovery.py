"""Read-only local model CLI discovery using only version/help probes."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from review_loop.project_config import build_clean_environment
from review_loop.run_store import redact_text


DISCOVERY_SCHEMA_VERSION = 1
DISCOVERY_TIMEOUT_SECONDS = 10.0
SMOKE_CAPABILITIES = ("local_process", "external_model", "network")
_SAFE_PROBE_ENVIRONMENT = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR")
_OPTION_BOUNDARY = r"(?:(?<=\s)|^){}(?=[\s,=<\[]|$)"


@dataclass(frozen=True)
class ProbeCapture:
    command: Tuple[str, ...]
    exit_code: int
    timed_out: bool
    stdout: str
    stderr: str


def _option_present(text: str, option: str) -> bool:
    return re.search(_OPTION_BOUNDARY.format(re.escape(option)), text) is not None


def _allowed_probe(command: Sequence[str]) -> bool:
    if len(command) == 2 and command[1] in ("--version", "--help"):
        return True
    return len(command) == 3 and command[1] == "exec" and command[2] == "--help"


def run_read_only_probe(
    command: Sequence[str], timeout_seconds: float = DISCOVERY_TIMEOUT_SECONDS
) -> ProbeCapture:
    """Run one explicitly allowlisted, non-model discovery command."""

    argv = tuple(str(item) for item in command)
    if not _allowed_probe(argv):
        raise ValueError("discovery command is not an allowed version/help probe")
    if not Path(argv[0]).is_absolute():
        raise ValueError("discovery executable must be absolute")
    timed_out = False
    stdout = b""
    stderr = b""
    try:
        process = subprocess.Popen(
            list(argv),
            cwd=str(Path(argv[0]).parent),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=build_clean_environment(_SAFE_PROBE_ENVIRONMENT),
            shell=False,
        )
        try:
            stdout, stderr = process.communicate(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
            process.kill()
            stdout, stderr = process.communicate()
        exit_code = int(process.returncode)
    except OSError as error:
        exit_code = 127
        stderr = str(error).encode("utf-8", errors="replace")
    return ProbeCapture(
        command=argv,
        exit_code=exit_code,
        timed_out=timed_out,
        stdout=redact_text(stdout.decode("utf-8", errors="replace")),
        stderr=redact_text(stderr.decode("utf-8", errors="replace")),
    )


def _summary_line(text: str, limit: int = 300) -> str:
    lines = [line.strip() for line in redact_text(text).splitlines() if line.strip()]
    return (lines[0] if lines else "")[:limit]


def _help_excerpt(text: str, *, cli_name: str) -> List[str]:
    if cli_name == "claude":
        needles = (
            "usage:",
            "--print",
            "--output-format",
            "--json-schema",
            "--tools",
            "--no-session-persistence",
            "--permission-prompts",
            "--restricted",
            "--safe-mode",
            "--disable-slash-commands",
            "--strict-mcp-config",
        )
    else:
        needles = (
            "usage:",
            "--sandbox",
            "--output-last-message",
            "--skip-git-repo-check",
            "--ephemeral",
        )
    raw_lines = redact_text(text).splitlines()
    result: List[str] = []
    for needle in needles:
        for index, raw_line in enumerate(raw_lines):
            line = " ".join(raw_line.strip().split())
            lowered = line.lower()
            if needle == "usage:":
                matches = lowered.startswith("usage:")
            else:
                matches = (
                    raw_line.lstrip().startswith("-")
                    and re.search(
                        r"(?:^|,\s*){}(?=\s|,|=|$)".format(re.escape(needle)),
                        lowered,
                    )
                    is not None
                )
            if not matches:
                continue
            block = [line]
            for following in raw_lines[index + 1 : index + 4]:
                stripped = " ".join(following.strip().split())
                if not stripped or following.lstrip().startswith("-"):
                    break
                block.append(stripped)
            result.append(" ".join(block)[:500])
            break
    return result


def _login_required(text: str) -> bool:
    lowered = text.lower()
    return any(
        marker in lowered
        for marker in (
            "not logged in",
            "please log in",
            "please login",
            "login required",
            "authentication required",
        )
    )


def _profile_for_claude(executable: str, help_text: str) -> Tuple[Optional[Dict[str, Any]], str]:
    required = ("--print", "--output-format", "--json-schema", "--tools")
    missing = [option for option in required if not _option_present(help_text, option)]
    usage_has_prompt = "prompt" in help_text.lower()
    json_is_documented = re.search(
        r"--output-format[\s\S]{0,300}(?:\"json\"|\bjson\b)", help_text
    ) is not None
    empty_tools_is_documented = re.search(
        r"--tools[\s\S]{0,500}(?:use|specify)\s+\"\"\s+to\s+disable\s+all",
        help_text,
        re.IGNORECASE,
    ) is not None
    if missing or not usage_has_prompt or not json_is_documented or not empty_tools_is_documented:
        parts = []
        if missing:
            parts.append("missing documented option(s): " + ", ".join(missing))
        if not usage_has_prompt:
            parts.append("positional prompt input is not documented")
        if not json_is_documented:
            parts.append("json output value is not documented")
        if not empty_tools_is_documented:
            parts.append("empty tool set is not documented")
        return None, "; ".join(parts)
    template = [
        executable,
        "--print",
        "--output-format",
        "json",
        "--json-schema",
        "{review_schema}",
        "--tools",
        "",
    ]
    if _option_present(help_text, "--no-session-persistence"):
        template.append("--no-session-persistence")
    if _option_present(help_text, "--permission-prompts") and re.search(
        r"--permission-prompts[\s\S]{0,300}\"none\"", help_text
    ):
        template.extend(["--permission-prompts", "none"])
    for safe_flag in (
        "--restricted",
        "--safe-mode",
        "--disable-slash-commands",
        "--strict-mcp-config",
    ):
        if _option_present(help_text, safe_flag):
            template.append(safe_flag)
    template.append("{prompt}")
    return (
        {
            "profile_schema_version": 1,
            "cli_name": "claude",
            "executable_path": executable,
            "command_template": template,
            "response_mode": "claude_stdout_json",
            "supported_non_interactive_mode": "--print",
            "request_input_method": "documented positional synthetic prompt",
            "response_output_method": "--output-format json with --json-schema",
            "cwd_behavior": "inherits the exact run-owned synthetic cwd",
            "capabilities": list(SMOKE_CAPABILITIES),
            "timeout_seconds": 120.0,
            "nested_codex_child": False,
        },
        "supported by observed Claude help options",
    )


def _profile_for_codex(
    executable: str, root_help: str, exec_help: str
) -> Tuple[Optional[Dict[str, Any]], str]:
    if not re.search(r"(?m)^\s*exec\b", root_help):
        return None, "root help does not document the exec subcommand"
    required = ("--sandbox", "--output-last-message", "--skip-git-repo-check")
    missing = [option for option in required if not _option_present(exec_help, option)]
    if missing or "read-only" not in exec_help.lower() or "prompt" not in exec_help.lower():
        parts = []
        if missing:
            parts.append("missing documented option(s): " + ", ".join(missing))
        if "read-only" not in exec_help.lower():
            parts.append("read-only sandbox value is not documented")
        if "prompt" not in exec_help.lower():
            parts.append("prompt input is not documented")
        return None, "; ".join(parts)
    template = [executable, "exec"]
    if _option_present(exec_help, "--ephemeral"):
        template.append("--ephemeral")
    template.extend(
        [
            "--sandbox",
            "read-only",
            "--skip-git-repo-check",
            "--output-last-message",
            "{response_path}",
            "{prompt}",
        ]
    )
    return (
        {
            "profile_schema_version": 1,
            "cli_name": "codex",
            "executable_path": executable,
            "command_template": template,
            "response_mode": "direct_json_file",
            "supported_non_interactive_mode": "exec",
            "request_input_method": "documented positional synthetic prompt",
            "response_output_method": "--output-last-message file",
            "cwd_behavior": "inherits the exact run-owned synthetic cwd",
            "capabilities": list(SMOKE_CAPABILITIES),
            "timeout_seconds": 120.0,
            "nested_codex_child": True,
        },
        "supported by observed Codex exec help options",
    )


def _missing_candidate(name: str) -> Dict[str, Any]:
    return {
        "cli_name": name,
        "executable_path": None,
        "version_summary": "",
        "help_digest": None,
        "help_excerpt": [],
        "supported": False,
        "support_reason": "command not found",
        "supported_non_interactive_mode": None,
        "request_input_method": None,
        "response_output_method": None,
        "cwd_behavior": None,
        "observed_login_requirement": False,
        "probe_commands": [],
        "model_execution_count": 0,
    }


def discover_local_model_clis(
    *,
    locator: Optional[Callable[[str], Optional[str]]] = None,
    probe: Optional[Callable[[Sequence[str], float], ProbeCapture]] = None,
) -> Dict[str, Any]:
    """Discover Claude/Codex without sending a model request or asking for login."""

    find = locator or shutil.which
    run_probe = probe or run_read_only_probe
    candidates: List[Dict[str, Any]] = []
    profiles: Dict[str, Dict[str, Any]] = {}
    for name in ("claude", "codex"):
        located = find(name)
        if not located:
            candidates.append(_missing_candidate(name))
            continue
        try:
            executable = str(Path(located).resolve(strict=True))
        except OSError:
            candidate = _missing_candidate(name)
            candidate["support_reason"] = "located executable is inaccessible"
            candidates.append(candidate)
            continue
        if not Path(executable).is_file() or not os.access(executable, os.X_OK):
            candidate = _missing_candidate(name)
            candidate["executable_path"] = executable
            candidate["support_reason"] = "located path is not an executable file"
            candidates.append(candidate)
            continue

        captures = [
            run_probe((executable, "--version"), DISCOVERY_TIMEOUT_SECONDS),
            run_probe((executable, "--help"), DISCOVERY_TIMEOUT_SECONDS),
        ]
        root_help = captures[1].stdout + "\n" + captures[1].stderr
        exec_help = ""
        if name == "codex" and re.search(r"(?m)^\s*exec\b", root_help):
            captures.append(
                run_probe((executable, "exec", "--help"), DISCOVERY_TIMEOUT_SECONDS)
            )
            exec_help = captures[-1].stdout + "\n" + captures[-1].stderr
        combined_help = root_help + ("\n" + exec_help if exec_help else "")
        probe_failed = any(item.exit_code != 0 or item.timed_out for item in captures)
        observed_login = _login_required(
            "\n".join(item.stdout + "\n" + item.stderr for item in captures)
        )
        profile: Optional[Dict[str, Any]] = None
        if probe_failed:
            reason = "one or more allowed version/help probes failed"
        elif observed_login:
            reason = "an allowed discovery probe reported a login requirement"
        elif name == "claude":
            profile, reason = _profile_for_claude(executable, root_help)
        else:
            profile, reason = _profile_for_codex(executable, root_help, exec_help)
        if profile is not None:
            profiles[name] = profile
        version_text = captures[0].stdout + "\n" + captures[0].stderr
        candidate = {
            "cli_name": name,
            "executable_path": executable,
            "version_summary": _summary_line(version_text),
            "help_digest": hashlib.sha256(combined_help.encode("utf-8")).hexdigest(),
            "help_excerpt": _help_excerpt(combined_help, cli_name=name),
            "supported": profile is not None,
            "support_reason": reason,
            "supported_non_interactive_mode": (
                profile["supported_non_interactive_mode"] if profile else None
            ),
            "request_input_method": profile["request_input_method"] if profile else None,
            "response_output_method": profile["response_output_method"] if profile else None,
            "cwd_behavior": profile["cwd_behavior"] if profile else None,
            "observed_login_requirement": observed_login,
            "probe_commands": [list(item.command) for item in captures],
            "model_execution_count": 0,
        }
        candidates.append(candidate)

    selected_name = "claude" if "claude" in profiles else (
        "codex" if "codex" in profiles else None
    )
    selected_profile = profiles.get(selected_name) if selected_name else None
    return {
        "schema_version": DISCOVERY_SCHEMA_VERSION,
        "lookup": "command-v-compatible executable lookup",
        "allowed_probe_scope": ["command -v", "--version", "--help", "subcommand --help"],
        "candidates": candidates,
        "selected_cli": selected_name,
        "selected_profile": selected_profile,
        "selection_priority": ["claude", "codex", "manual_handoff"],
        "manual_handoff_fallback": selected_profile is None,
        "model_execution_count": 0,
        "login_command_count": 0,
        "sensitive_input_count": 0,
    }


def candidate_by_name(discovery: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    for item in discovery.get("candidates", []):
        if isinstance(item, Mapping) and item.get("cli_name") == name:
            return item
    raise KeyError(name)

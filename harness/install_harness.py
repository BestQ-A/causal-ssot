"""One-click idempotent installer / uninstaller for Antigravity (AGY) and Codex harnesses."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import sys
from typing import Any

try:
    import tomllib  # Python 3.11+
except ImportError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]

REPO_ROOT = Path(__file__).resolve().parent.parent
HARNESS_DIR = Path(__file__).resolve().parent
AGY_PLUGIN_FILES = ("plugin.json", "mcp_config.json", "hooks.json")
AGY_PLUGIN_DIRS = ("assets", "scripts", "skills")
CODEX_SKILL_SRC = HARNESS_DIR / "codex" / "skills" / "causal-ssot" / "SKILL.md"
CODEX_HOOK_SCRIPT_SRC = HARNESS_DIR / "codex" / "codex-session-start.ps1"

TOML_BEGIN = "# BEGIN causal-ssot-mcp"
TOML_END = "# END causal-ssot-mcp"
HOOK_SCRIPT_NAME = "causal-ssot-session-start.ps1"
HOOK_REPO_HINT_NAME = "causal-ssot-repo-path.txt"


def _ensure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _toml_literal_string(value: str) -> str:
    """Format a TOML literal string safely (falling back to double-quoted escape if single quote present)."""
    if "'" not in value and "\n" not in value and "\r" not in value:
        return f"'{value}'"
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _build_codex_mcp_block(repo_root: Path, python_exe: str | None = None) -> str:
    py_cmd = python_exe or sys.executable or "python"
    lines = [
        TOML_BEGIN,
        "[mcp_servers.causal-ssot-mcp]",
        f"command = {_toml_literal_string(py_cmd)}",
        'args = ["-m", "causal_ssot.mcp_server"]',
        "",
        "[mcp_servers.causal-ssot-mcp.env]",
        f"PYTHONPATH = {_toml_literal_string(str(repo_root))}",
        'PYTHONIOENCODING = "utf-8"',
        'PYTHONUTF8 = "1"',
        TOML_END,
    ]
    return "\n".join(lines) + "\n"


def _detect_pwsh_executable() -> str:
    for cand in (
        Path(r"C:\Program Files\PowerShell\7\pwsh.exe"),
        Path(r"C:\Program Files\PowerShell\7-preview\pwsh.exe"),
    ):
        if cand.is_file():
            return str(cand)
    found = shutil.which("pwsh") or shutil.which("powershell")
    if found:
        return str(Path(found).resolve())
    return r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"


def _build_codex_hook_command(hook_script_path: Path) -> str:
    if os.name == "nt":
        pwsh = _detect_pwsh_executable()
        pwsh_esc = pwsh.replace("'", "''")
        script_esc = str(hook_script_path).replace("'", "''")
        return f"& '{pwsh_esc}' -NoProfile -ExecutionPolicy Bypass -File '{script_esc}'"
    repo_esc = str(REPO_ROOT).replace("'", "'\\''")
    return f"PYTHONPATH='{repo_esc}' python3 -m causal_ssot.hook_runner --harness codex"


def _is_causal_hook_entry(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    hooks = entry.get("hooks")
    if isinstance(hooks, list):
        return any(_is_causal_hook_leaf(h) for h in hooks)
    return _is_causal_hook_leaf(entry)


def _is_causal_hook_leaf(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    cmd = str(item.get("command") or "")
    return HOOK_SCRIPT_NAME in cmd or "causal_ssot.hook_runner" in cmd


def _ensure_backup(path: Path, *, dry_run: bool) -> Path | None:
    if not path.is_file():
        return None
    backup = path.with_name(f"{path.name}.bak.causal-ssot")
    if backup.is_file():
        return backup
    if not dry_run:
        shutil.copy2(path, backup)
    return backup


def _upsert_toml_block(text: str, block: str) -> str:
    pattern = re.compile(
        rf"(?ms)^[ \t]*{re.escape(TOML_BEGIN)}[ \t]*\r?\n.*?^[ \t]*{re.escape(TOML_END)}[ \t]*(?:\r?\n)?"
    )
    newline = "\r\n" if "\r\n" in text else "\n"
    normalized_block = block.replace("\r\n", "\n").replace("\n", newline)

    if pattern.search(text):
        return pattern.sub(lambda _m: normalized_block, text, count=1)

    if not text:
        return normalized_block
    sep = "" if text.endswith(newline * 2) else (newline if text.endswith(newline) else newline * 2)
    return text + sep + normalized_block


def _remove_toml_block(text: str) -> tuple[str, bool]:
    pattern = re.compile(
        rf"(?ms)(?:\r?\n)?^[ \t]*{re.escape(TOML_BEGIN)}[ \t]*\r?\n.*?^[ \t]*{re.escape(TOML_END)}[ \t]*(?:\r?\n)?"
    )
    if not pattern.search(text):
        return text, False
    updated = pattern.sub("", text)
    if updated and not updated.endswith("\n"):
        updated += "\n"
    return updated, True


def _validate_toml_if_possible(original: str, updated: str, path: Path) -> None:
    if tomllib is None:
        return
    if original.strip():
        try:
            tomllib.loads(original)
        except Exception:
            # Original TOML already has syntax quirks; do not block updates unnecessarily.
            return
    try:
        tomllib.loads(updated)
    except Exception as exc:
        raise ValueError(f"Generated TOML for {path} failed syntax check: {exc}") from exc


def _copy_directory_clean(src: Path, dst: Path, *, dry_run: bool) -> list[str]:
    copied: list[str] = []
    if not dry_run:
        dst.mkdir(parents=True, exist_ok=True)
    for item in sorted(src.rglob("*")):
        rel = item.relative_to(src)
        target = dst / rel
        if item.is_dir():
            if not dry_run:
                target.mkdir(parents=True, exist_ok=True)
        else:
            copied.append(str(target))
            if not dry_run:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item, target)
    return copied


def install_harness(
    *,
    agy_dir: Path,
    codex_skill_dir: Path,
    codex_config: Path,
    codex_hooks: Path,
    skip_codex_config: bool = False,
    dry_run: bool = False,
    repo_root: Path = REPO_ROOT,
) -> dict[str, Any]:
    actions: list[str] = []
    hook_script_dir = codex_hooks.parent / "hooks"
    hook_script_dst = hook_script_dir / HOOK_SCRIPT_NAME
    hook_repo_hint_dst = hook_script_dir / HOOK_REPO_HINT_NAME

    # 1. Antigravity plugin bundle (copied cleanly from repo root) + repo_path.txt
    if not dry_run:
        if agy_dir.exists():
            shutil.rmtree(agy_dir)
        agy_dir.mkdir(parents=True, exist_ok=True)
        for fname in AGY_PLUGIN_FILES:
            src_f = REPO_ROOT / fname
            if src_f.is_file():
                shutil.copy2(src_f, agy_dir / fname)
        for dname in AGY_PLUGIN_DIRS:
            src_d = REPO_ROOT / dname
            if src_d.is_dir():
                shutil.copytree(src_d, agy_dir / dname)
        (agy_dir / "repo_path.txt").write_text(f"{repo_root}\n", encoding="utf-8")
    actions.append(f"Installed AGY plugin -> {agy_dir} (repo_path.txt -> {repo_root})")

    # 2. Codex skill SKILL.md
    skill_dst = codex_skill_dir / "SKILL.md"
    if not dry_run:
        codex_skill_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(CODEX_SKILL_SRC, skill_dst)
    actions.append(f"Installed Codex skill -> {skill_dst}")

    # 3. Codex SessionStart wrapper script + repo hint
    if not dry_run:
        hook_script_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(CODEX_HOOK_SCRIPT_SRC, hook_script_dst)
        hook_repo_hint_dst.write_text(f"{repo_root}\n", encoding="utf-8")
    actions.append(f"Installed Codex SessionStart wrapper -> {hook_script_dst}")

    # 4. Codex config.toml MCP block
    if skip_codex_config:
        actions.append(f"Skipped Codex config.toml (--skip-codex-config): {codex_config}")
    else:
        orig_toml = codex_config.read_text(encoding="utf-8") if codex_config.is_file() else ""
        block = _build_codex_mcp_block(repo_root)
        new_toml = _upsert_toml_block(orig_toml, block)
        _validate_toml_if_possible(orig_toml, new_toml, codex_config)
        backup = _ensure_backup(codex_config, dry_run=dry_run)
        if not dry_run:
            codex_config.parent.mkdir(parents=True, exist_ok=True)
            codex_config.write_text(new_toml, encoding="utf-8")
        bak_msg = f" (backup: {backup.name})" if backup else ""
        actions.append(f"Updated Codex MCP config -> {codex_config}{bak_msg}")

    # 5. Codex hooks.json SessionStart entry
    if codex_hooks.is_file():
        hooks_data = json.loads(codex_hooks.read_text(encoding="utf-8"))
        if not isinstance(hooks_data, dict):
            raise ValueError(f"Expected top-level JSON object in {codex_hooks}")
    else:
        hooks_data = {}

    hooks_root = hooks_data.setdefault("hooks", {})
    if not isinstance(hooks_root, dict):
        raise ValueError(f"Expected 'hooks' JSON object in {codex_hooks}")
    session_start_list = hooks_root.setdefault("SessionStart", [])
    if not isinstance(session_start_list, list):
        raise ValueError(f"Expected 'hooks.SessionStart' JSON array in {codex_hooks}")

    new_entry = {
        "matcher": "startup|resume|clear",
        "hooks": [
            {
                "type": "command",
                "command": _build_codex_hook_command(hook_script_dst),
                "timeout": 5,
            }
        ],
    }

    replaced = False
    for idx, entry in enumerate(session_start_list):
        if _is_causal_hook_entry(entry):
            session_start_list[idx] = new_entry
            replaced = True
            break
    if not replaced:
        session_start_list.append(new_entry)

    hooks_backup = _ensure_backup(codex_hooks, dry_run=dry_run)
    if not dry_run:
        codex_hooks.parent.mkdir(parents=True, exist_ok=True)
        codex_hooks.write_text(
            json.dumps(hooks_data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    hbak_msg = f" (backup: {hooks_backup.name})" if hooks_backup else ""
    actions.append(f"Updated Codex hooks.json -> {codex_hooks}{hbak_msg}")

    return {"ok": True, "action": "install", "dryRun": dry_run, "actions": actions}


def uninstall_harness(
    *,
    agy_dir: Path,
    codex_skill_dir: Path,
    codex_config: Path,
    codex_hooks: Path,
    skip_codex_config: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    actions: list[str] = []
    hook_script_dir = codex_hooks.parent / "hooks"
    hook_script_dst = hook_script_dir / HOOK_SCRIPT_NAME
    hook_repo_hint_dst = hook_script_dir / HOOK_REPO_HINT_NAME

    # 1. Remove AGY plugin directory
    if agy_dir.exists():
        if not dry_run:
            shutil.rmtree(agy_dir)
        actions.append(f"Removed AGY plugin dir: {agy_dir}")
    else:
        actions.append(f"AGY plugin dir already absent: {agy_dir}")

    # 2. Remove Codex skill directory
    if codex_skill_dir.exists():
        if not dry_run:
            shutil.rmtree(codex_skill_dir)
        actions.append(f"Removed Codex skill dir: {codex_skill_dir}")
    else:
        actions.append(f"Codex skill dir already absent: {codex_skill_dir}")

    # 3. Remove Codex hook script & repo hint
    for p in (hook_script_dst, hook_repo_hint_dst):
        if p.exists():
            if not dry_run:
                p.unlink()
            actions.append(f"Removed Codex hook file: {p}")

    # 4. Remove MCP block from Codex config.toml
    if skip_codex_config:
        actions.append(f"Skipped Codex config.toml (--skip-codex-config): {codex_config}")
    elif codex_config.is_file():
        orig_toml = codex_config.read_text(encoding="utf-8")
        new_toml, removed = _remove_toml_block(orig_toml)
        if removed:
            _validate_toml_if_possible(orig_toml, new_toml, codex_config)
            if not dry_run:
                codex_config.write_text(new_toml, encoding="utf-8")
            actions.append(f"Removed causal-ssot-mcp block from: {codex_config}")
        else:
            actions.append(f"No causal-ssot-mcp block found in: {codex_config}")

    # 5. Remove SessionStart entry from Codex hooks.json
    if codex_hooks.is_file():
        hooks_data = json.loads(codex_hooks.read_text(encoding="utf-8"))
        hooks_root = hooks_data.get("hooks") if isinstance(hooks_data, dict) else None
        ss_list = hooks_root.get("SessionStart") if isinstance(hooks_root, dict) else None
        if isinstance(ss_list, list):
            kept = [entry for entry in ss_list if not _is_causal_hook_entry(entry)]
            removed_count = len(ss_list) - len(kept)
            if removed_count > 0:
                hooks_root["SessionStart"] = kept
                if not dry_run:
                    codex_hooks.write_text(
                        json.dumps(hooks_data, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8",
                    )
                actions.append(f"Removed {removed_count} SessionStart entry from: {codex_hooks}")
            else:
                actions.append(f"No causal-ssot SessionStart entry found in: {codex_hooks}")

    return {"ok": True, "action": "uninstall", "dryRun": dry_run, "actions": actions}


def check_status(
    *,
    agy_dir: Path,
    codex_skill_dir: Path,
    codex_config: Path,
    codex_hooks: Path,
) -> dict[str, Any]:
    hook_script_dst = codex_hooks.parent / "hooks" / HOOK_SCRIPT_NAME

    agy_plugin_installed = (agy_dir / "plugin.json").is_file()
    agy_repo_path = (
        (agy_dir / "repo_path.txt").read_text(encoding="utf-8").strip()
        if (agy_dir / "repo_path.txt").is_file()
        else None
    )
    codex_skill_installed = (codex_skill_dir / "SKILL.md").is_file()
    codex_hook_script_installed = hook_script_dst.is_file()

    codex_mcp_configured = False
    if codex_config.is_file():
        txt = codex_config.read_text(encoding="utf-8")
        codex_mcp_configured = TOML_BEGIN in txt and TOML_END in txt

    codex_hook_registered = False
    if codex_hooks.is_file():
        try:
            data = json.loads(codex_hooks.read_text(encoding="utf-8"))
            ss = (data.get("hooks") or {}).get("SessionStart") or []
            codex_hook_registered = any(_is_causal_hook_entry(e) for e in ss)
        except Exception:
            codex_hook_registered = False

    return {
        "ok": True,
        "action": "status",
        "repoRoot": str(REPO_ROOT),
        "components": {
            "agyPlugin": {
                "installed": agy_plugin_installed,
                "path": str(agy_dir),
                "repoPath": agy_repo_path,
            },
            "codexSkill": {
                "installed": codex_skill_installed,
                "path": str(codex_skill_dir / "SKILL.md"),
            },
            "codexHookScript": {
                "installed": codex_hook_script_installed,
                "path": str(hook_script_dst),
            },
            "codexMcpConfig": {
                "installed": codex_mcp_configured,
                "path": str(codex_config),
            },
            "codexHooksJson": {
                "installed": codex_hook_registered,
                "path": str(codex_hooks),
            },
        },
    }


def build_parser() -> argparse.ArgumentParser:
    home = Path.home()
    parser = argparse.ArgumentParser(
        prog="install_harness.py",
        description="Install, inspect, or uninstall Causal SSOT harnesses for Antigravity (AGY) and Codex CLI.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--install", action="store_true", help="Install AGY plugin, Codex skill, MCP config, and SessionStart hook")
    mode.add_argument("--uninstall", action="store_true", help="Cleanly remove installed AGY & Codex harness artifacts")
    mode.add_argument("--status", action="store_true", help="Inspect installation status (default if no action flag given)")

    parser.add_argument("--dry-run", action="store_true", help="Preview actions without modifying disk")
    parser.add_argument("--json", action="store_true", help="Output result as JSON")
    parser.add_argument(
        "--agy-dir",
        type=Path,
        default=home / ".gemini" / "config" / "plugins" / "causal-ssot",
        help="Target Antigravity plugin directory",
    )
    parser.add_argument(
        "--codex-skill-dir",
        type=Path,
        default=home / ".agents" / "skills" / "causal-ssot",
        help="Target Codex skill directory",
    )
    parser.add_argument(
        "--codex-config",
        type=Path,
        default=home / ".codex" / "config.toml",
        help="Target Codex config.toml path",
    )
    parser.add_argument(
        "--codex-hooks",
        type=Path,
        default=home / ".codex" / "hooks.json",
        help="Target Codex hooks.json path",
    )
    parser.add_argument(
        "--skip-codex-config",
        action="store_true",
        help="Do not modify Codex config.toml",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)

    agy_dir = args.agy_dir.expanduser().resolve()
    codex_skill_dir = args.codex_skill_dir.expanduser().resolve()
    codex_config = args.codex_config.expanduser().resolve()
    codex_hooks = args.codex_hooks.expanduser().resolve()

    if args.install:
        res = install_harness(
            agy_dir=agy_dir,
            codex_skill_dir=codex_skill_dir,
            codex_config=codex_config,
            codex_hooks=codex_hooks,
            skip_codex_config=args.skip_codex_config,
            dry_run=args.dry_run,
        )
    elif args.uninstall:
        res = uninstall_harness(
            agy_dir=agy_dir,
            codex_skill_dir=codex_skill_dir,
            codex_config=codex_config,
            codex_hooks=codex_hooks,
            skip_codex_config=args.skip_codex_config,
            dry_run=args.dry_run,
        )
    else:
        res = check_status(
            agy_dir=agy_dir,
            codex_skill_dir=codex_skill_dir,
            codex_config=codex_config,
            codex_hooks=codex_hooks,
        )

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if res["action"] == "status":
        print(f"=== Causal SSOT Harness Status (repo: {res['repoRoot']}) ===")
        for name, info in res["components"].items():
            mark = "INSTALLED" if info["installed"] else "MISSING"
            extra = f" (repo={info['repoPath']})" if info.get("repoPath") else ""
            print(f"  [{mark:9s}] {name:16s} -> {info['path']}{extra}")
    else:
        prefix = "[DRY-RUN] " if res["dryRun"] else ""
        print(f"=== {prefix}Causal SSOT Harness {res['action'].upper()} ===")
        for line in res["actions"]:
            print(f"  - {line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

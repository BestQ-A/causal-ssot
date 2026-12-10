"""Build Manifest hash lock: topological rebuild + sub-second drift detection.

`.causal-ssot.json` example::

    "build": {
      "upstream_files": ["causal_model.json", "data/bom.json", "glossary.json"],
      "downstream_outputs": [".causal_ssot/*.json", ".causal_ssot/workbench.html", "docs/*.html"],
      "steps": [
        {"name": "bom", "command": "{python} scripts/build_bom.py"},
        {"builtin": "export_snapshots", "after": ["bom"]},
        {"builtin": "compile_embeds"},
        {"builtin": "sync_html_bars"},
        {"builtin": "build_html"}
      ],
      "manifest_path": ".causal_ssot/build_manifest.json"
    }

`causal-ssot build` runs steps in dependency order (declaration order, honoring `after`), then writes
`build_manifest.json` = upstream file SHA-256s + canonical facts-row SHA-256 + downstream SHA-256s.
`causal-ssot check` re-hashes everything (no model load) and classifies any drift as either
"upstream changed but not rebuilt" or "downstream edited by hand / overwritten".
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any, Mapping, Sequence
from urllib.parse import quote

from causal_ssot.store import canonical_facts_sha256, validate_sql_identifier

MANIFEST_SCHEMA_VERSION = "causal-ssot-build-manifest.v1"
BUILTIN_STEPS = ("export_snapshots", "compile_embeds", "sync_html_bars", "build_html")
BUILD_INFO_FILENAME = "build_info.js"
BUILD_INFO_GLOBAL = "__CAUSAL_SSOT_BUILD_INFO__"
_GLOB_CHARS = set("*?[")


@dataclass(frozen=True)
class BuildStep:
    name: str
    command: str | tuple[str, ...] | None = None
    builtin: str | None = None
    after: tuple[str, ...] = ()
    timeout_sec: int = 600


@dataclass(frozen=True)
class BuildConfig:
    upstream_files: tuple[str, ...]
    downstream_outputs: tuple[str, ...]
    steps: tuple[BuildStep, ...]
    manifest_path: Path
    facts_db: Path
    facts_table: str = "facts"
    extra_excludes: tuple[str, ...] = field(default_factory=tuple)

    @property
    def build_info_path(self) -> Path:
        return self.manifest_path.with_name(BUILD_INFO_FILENAME)


def parse_build_config(
    raw: Mapping[str, Any] | None,
    *,
    root: Path,
    default_db: Path,
    default_manifest_dir: Path,
    read_only: bool,
) -> BuildConfig | None:
    if not raw:
        return None
    if not isinstance(raw, Mapping):
        raise ValueError("'build' in .causal-ssot.json must be an object")

    def _resolve(p: str) -> Path:
        q = Path(p)
        return q.resolve() if q.is_absolute() else (root / q).resolve()

    raw_steps = raw.get("steps")
    if raw_steps is None:
        raw_steps = [{"builtin": "build_html"}] if read_only else [{"builtin": b} for b in BUILTIN_STEPS]
    steps: list[BuildStep] = []
    names: set[str] = set()
    for i, st in enumerate(raw_steps):
        if not isinstance(st, Mapping):
            raise ValueError(f"build.steps[{i}] must be an object")
        builtin = st.get("builtin")
        command = st.get("command")
        if bool(builtin) == bool(command):
            raise ValueError(f"build.steps[{i}] must define exactly one of 'builtin' or 'command'")
        if builtin and builtin not in BUILTIN_STEPS:
            raise ValueError(f"build.steps[{i}] unknown builtin {builtin!r}; expected one of {BUILTIN_STEPS}")
        name = str(st.get("name") or builtin or f"step{i + 1}")
        if name in names:
            raise ValueError(f"Duplicate build step name {name!r}")
        names.add(name)
        parsed_cmd: str | tuple[str, ...] | None = None
        if command is not None:
            if isinstance(command, list):
                if not command or not all(isinstance(t, str) and t for t in command):
                    raise ValueError(f"build.steps[{i}].command list must be non-empty strings")
                parsed_cmd = tuple(command)
            elif isinstance(command, str) and command.strip():
                parsed_cmd = command
            else:
                raise ValueError(f"build.steps[{i}].command must be a non-empty string or argv list")
        steps.append(
            BuildStep(
                name=name,
                command=parsed_cmd,
                builtin=str(builtin) if builtin else None,
                after=tuple(str(a) for a in (st.get("after") or ())),
                timeout_sec=int(st.get("timeout_sec", 600)),
            )
        )
    order_steps(steps)  # validates dependencies & acyclicity eagerly

    manifest_path = _resolve(str(raw["manifest_path"])) if raw.get("manifest_path") else default_manifest_dir / "build_manifest.json"
    facts_db = _resolve(str(raw["facts_db"])) if raw.get("facts_db") else default_db
    facts_table = validate_sql_identifier(str(raw.get("facts_table") or "facts"))
    extra_excludes = tuple(str(x) for x in (raw.get("extra_excludes") or ()))
    return BuildConfig(
        upstream_files=tuple(str(x) for x in (raw.get("upstream_files") or ())),
        downstream_outputs=tuple(str(x) for x in (raw.get("downstream_outputs") or ())),
        steps=tuple(steps),
        manifest_path=manifest_path,
        facts_db=facts_db,
        facts_table=facts_table,
        extra_excludes=extra_excludes,
    )


def order_steps(steps: Sequence[BuildStep]) -> list[BuildStep]:
    """Topological order (Kahn) that keeps declaration order among independent steps."""
    by_name = {s.name: s for s in steps}
    for s in steps:
        for dep in s.after:
            if dep not in by_name:
                raise ValueError(f"Build step {s.name!r} depends on unknown step {dep!r}")
    remaining = list(steps)
    done: set[str] = set()
    ordered: list[BuildStep] = []
    while remaining:
        ready = next((s for s in remaining if set(s.after) <= done), None)
        if ready is None:
            raise ValueError(f"Build steps contain a dependency cycle among: {[s.name for s in remaining]}")
        ordered.append(ready)
        done.add(ready.name)
        remaining.remove(ready)
    return ordered


# --------------------------------------------------------------------------- hashing


def _sha256_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _sha256_canonical(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _expand(root: Path, patterns: Sequence[str], excludes: set[Path]) -> list[str]:
    root_res = root.resolve()
    rels: set[str] = set()
    for pat in patterns:
        if _GLOB_CHARS & set(pat):
            for p in root_res.glob(pat):
                rp = p.resolve()
                if not rp.is_file() or rp in excludes:
                    continue
                try:
                    rels.add(rp.relative_to(root_res).as_posix())
                except ValueError as exc:
                    raise ValueError(f"Build glob {pat!r} resolved outside project root: {rp}") from exc
        else:
            rp = (root_res / pat).resolve()
            if rp in excludes:
                continue
            try:
                rels.add(rp.relative_to(root_res).as_posix())
            except ValueError as exc:
                raise ValueError(f"Build path {pat!r} resolves outside project root {root_res}") from exc
    return sorted(rels)


def _excludes(bc: BuildConfig, root: Path) -> set[Path]:
    root_res = root.resolve()
    out = {bc.manifest_path.resolve(), bc.build_info_path.resolve()}
    for pat in bc.extra_excludes:
        if _GLOB_CHARS & set(pat):
            for p in root_res.glob(pat):
                out.add(p.resolve())
        else:
            out.add((root_res / pat).resolve())
    return out


def read_facts_state(bc: BuildConfig) -> dict[str, Any]:
    db = bc.facts_db
    if not db.is_file():
        return {"factsRev": None, "factsCanonicalSha256": None, "factsCount": 0, "factsDbError": f"facts DB not found: {db}"}
    try:
        uri = f"file:{quote(db.resolve().as_posix(), safe='/:')}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
            conn.execute("PRAGMA query_only = ON")
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            rev = None
            if "meta" in tables:
                meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
                if "current_rev" in meta:
                    rev = int(meta["current_rev"])
            sha, count = canonical_facts_sha256(conn, bc.facts_table)
        return {"factsRev": rev, "factsCanonicalSha256": sha, "factsCount": count, "factsDbError": None}
    except (sqlite3.Error, ValueError) as exc:
        return {"factsRev": None, "factsCanonicalSha256": None, "factsCount": 0, "factsDbError": f"failed reading facts DB: {exc}"}


def compute_upstream_state(bc: BuildConfig, root: Path) -> dict[str, Any]:
    root = root.resolve()
    files = {rel: _sha256_file(root / rel) for rel in _expand(root, bc.upstream_files, _excludes(bc, root))}
    facts = read_facts_state(bc)
    combined = _sha256_canonical({"upstreamFiles": files, "factsCanonicalSha256": facts["factsCanonicalSha256"]})
    return {"upstreamFiles": files, **facts, "upstreamSha256": combined}


def compute_downstream_state(bc: BuildConfig, root: Path) -> dict[str, Any]:
    root = root.resolve()
    files = {rel: _sha256_file(root / rel) for rel in _expand(root, bc.downstream_outputs, _excludes(bc, root))}
    return {"downstreamOutputs": files, "downstreamSha256": _sha256_canonical(files)}


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            fh.write(text)
            fh.flush()
            tmp_path = Path(fh.name)
        os.replace(str(tmp_path), str(path))
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    _atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def write_build_info(prop: Any, *, facts_rev: int | None = None, upstream: Mapping[str, Any] | None = None) -> Path | None:
    """Write `build_info.js` (loadable from file:// pages) so static snapshots can detect they are stale."""
    bc: BuildConfig | None = getattr(prop, "build_config", None)
    if bc is None:
        return None
    up = upstream or compute_upstream_state(bc, prop.root)
    info = {
        "factsRev": facts_rev if facts_rev is not None else up.get("factsRev"),
        "factsCanonicalSha256": up.get("factsCanonicalSha256"),
        "upstreamSha256": up.get("upstreamSha256"),
        "updatedAt": _now_iso(),
    }
    path = bc.build_info_path
    _atomic_write_text(path, f"window.{BUILD_INFO_GLOBAL} = {json.dumps(info, ensure_ascii=False)};\n")
    return path


def current_build_info(prop: Any, facts_rev: int) -> dict[str, Any]:
    bc: BuildConfig | None = getattr(prop, "build_config", None)
    if bc is None:
        return {"factsRev": facts_rev, "upstreamSha256": "", "enabled": False}
    up = compute_upstream_state(bc, prop.root)
    return {"factsRev": facts_rev, "upstreamSha256": up["upstreamSha256"], "enabled": True}


# --------------------------------------------------------------------------- build


def _run_builtin(name: str, prop: Any, html_output: Path) -> None:
    if prop.read_only and name != "build_html":
        raise PermissionError(f"只读项目只允许内置步骤 build_html，不能执行 {name}")
    if name == "export_snapshots":
        state = prop.read_state()
        prop._export_snapshots(state)
    elif name == "compile_embeds":
        prop.compile_markdown_embeds()
    elif name == "sync_html_bars":
        prop.sync_downstream_html_bars()
    elif name == "build_html":
        from causal_ssot.html_renderer import build_workbench_html  # noqa: PLC0415

        build_workbench_html(prop, html_output)


def _resolve_command_argv(command: str | tuple[str, ...], root: Path) -> list[str]:
    """Build argv without shell=True; split template BEFORE substituting paths so Windows backslashes stay intact."""
    tokens = list(command) if isinstance(command, (list, tuple)) else shlex.split(command, posix=True)
    if not tokens:
        raise ValueError("Build command resolved to empty argv")
    py = sys.executable
    root_str = str(root)
    return [tok.replace("{python}", py).replace("{root}", root_str) for tok in tokens]


def _run_command(step: BuildStep, root: Path) -> dict[str, Any]:
    assert step.command is not None
    argv = _resolve_command_argv(step.command, root)
    t0 = time.monotonic()
    proc = subprocess.run(
        argv,
        shell=False,
        cwd=str(root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=step.timeout_sec,
    )
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "durationSec": round(time.monotonic() - t0, 3),
        "stdoutTail": (proc.stdout or "")[-800:],
        "stderrTail": (proc.stderr or "")[-800:],
    }


def _lexicon_scan(bc: BuildConfig, root: Path, glossary_path: Path | None, files: Sequence[str]) -> dict[str, Any]:
    from causal_ssot.lexicon import load_lexicon  # noqa: PLC0415

    lex = load_lexicon(glossary_path)
    targets = [root / rel for rel in files if rel.lower().endswith((".html", ".htm", ".md"))]
    violations = lex.scan_files(targets, root=root)
    return {"glossary": str(lex.source), "bannedTermCount": len(lex.entries), "violations": violations, "ok": not violations}


def run_build(prop: Any, *, html_output: Path, glossary_path: Path | None = None) -> dict[str, Any]:
    bc: BuildConfig | None = getattr(prop, "build_config", None)
    if bc is None:
        raise ValueError("No 'build' section in .causal-ssot.json; declare upstream_files / downstream_outputs / steps first")
    root = prop.root
    ordered = order_steps(bc.steps)

    # Preflight read_only permissions BEFORE writing anything or running any step
    if prop.read_only:
        for step in ordered:
            if step.command is not None or step.builtin != "build_html":
                kind = "builtin" if step.builtin else "command"
                err = f"PermissionError: 只读项目禁止执行步骤 {step.name!r}（只允许内置步骤 build_html）"
                return {
                    "ok": False,
                    "mode": "build",
                    "failedStep": step.name,
                    "steps": [{"name": step.name, "kind": kind, "durationSec": 0.0, "ok": False, "returncode": None, "error": err}],
                    "manifestWritten": False,
                    "errors": [err],
                }

    steps_report: list[dict[str, Any]] = []
    t_all = time.monotonic()
    if not prop.read_only:
        write_build_info(prop)  # pre-step: lets build_html reference build_info.js cleanly
    for step in ordered:
        t0 = time.monotonic()
        if step.builtin:
            try:
                _run_builtin(step.builtin, prop, html_output)
                res = {"ok": True, "returncode": 0}
            except Exception as exc:  # noqa: BLE001 - surface any builtin failure as a failed step
                res = {"ok": False, "returncode": None, "error": f"{type(exc).__name__}: {exc}"}
        else:
            try:
                res = _run_command(step, root)
            except subprocess.TimeoutExpired:
                res = {"ok": False, "returncode": None, "error": f"timeout after {step.timeout_sec}s"}
            except OSError as exc:
                res = {"ok": False, "returncode": None, "error": f"{type(exc).__name__}: {exc}"}
        entry = {"name": step.name, "kind": "builtin" if step.builtin else "command", "durationSec": round(time.monotonic() - t0, 3), **res}
        steps_report.append(entry)
        if not res["ok"]:
            return {"ok": False, "mode": "build", "failedStep": step.name, "steps": steps_report, "manifestWritten": False}

    upstream = compute_upstream_state(bc, root)
    downstream = compute_downstream_state(bc, root)
    lex = _lexicon_scan(bc, root, glossary_path, list(downstream["downstreamOutputs"]))
    errors: list[str] = []
    if upstream["factsDbError"]:
        errors.append(str(upstream["factsDbError"]))
    missing_up = [k for k, v in upstream["upstreamFiles"].items() if v is None]
    missing_down = [k for k, v in downstream["downstreamOutputs"].items() if v is None]
    if missing_up:
        errors.append(f"缺少上游文件：{missing_up}")
    if missing_down:
        errors.append(f"构建后仍缺少下游产物：{missing_down}")
    for v in lex["violations"]:
        errors.append(f"禁用词「{v['term']}」出现在 {v['file']} 第 {v['line']} 行（请改用：{v['canonical']}）")

    # Never stamp build_manifest.json or update build_info.js if build validation failed
    if errors:
        return {
            "ok": False,
            "mode": "build",
            "manifestPath": str(bc.manifest_path),
            "manifestWritten": False,
            "upstreamSha256": upstream["upstreamSha256"],
            "downstreamSha256": downstream["downstreamSha256"],
            "factsRev": upstream["factsRev"],
            "steps": steps_report,
            "lexicon": lex,
            "errors": errors,
            "durationSec": round(time.monotonic() - t_all, 3),
        }

    manifest = {
        "schemaVersion": MANIFEST_SCHEMA_VERSION,
        "builtAt": _now_iso(),
        "modelId": prop.spec.model_id,
        "pipelineOrder": [s.name for s in ordered],
        "stepTimingsSec": {s["name"]: s["durationSec"] for s in steps_report},
        **{k: upstream[k] for k in ("upstreamFiles", "upstreamSha256", "factsRev", "factsCanonicalSha256", "factsCount")},
        **downstream,
    }
    _write_json_atomic(bc.manifest_path, manifest)
    write_build_info(prop, upstream=upstream)
    return {
        "ok": True,
        "mode": "build",
        "manifestPath": str(bc.manifest_path),
        "manifestWritten": True,
        "upstreamSha256": upstream["upstreamSha256"],
        "downstreamSha256": downstream["downstreamSha256"],
        "factsRev": upstream["factsRev"],
        "steps": steps_report,
        "lexicon": lex,
        "errors": [],
        "durationSec": round(time.monotonic() - t_all, 3),
    }


# --------------------------------------------------------------------------- check


def check_build(bc: BuildConfig, root: Path, *, glossary_path: Path | None = None) -> dict[str, Any]:
    """Read-only drift check against build_manifest.json (no model load; designed to finish < 1 s)."""
    t0 = time.monotonic()
    root = root.resolve()
    upstream = compute_upstream_state(bc, root)
    downstream = compute_downstream_state(bc, root)
    manifest: dict[str, Any] | None = None
    manifest_corrupt = False
    errors: list[str] = []
    if not bc.manifest_path.is_file():
        errors.append(f"没有构建清单 {bc.manifest_path.name}：请先运行 causal-ssot build")
    else:
        try:
            manifest = json.loads(bc.manifest_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            manifest_corrupt = True
            errors.append(f"构建清单已损坏：{exc}")

    changed_up: list[str] = []
    drifted_down: list[str] = []
    missing_up = sorted(k for k, v in upstream["upstreamFiles"].items() if v is None)
    missing_down = sorted(k for k, v in downstream["downstreamOutputs"].items() if v is None)
    facts_changed = False
    if manifest is not None:
        m_up = manifest.get("upstreamFiles") or {}
        changed_up = sorted(k for k in set(m_up) | set(upstream["upstreamFiles"]) if m_up.get(k) != upstream["upstreamFiles"].get(k))
        facts_changed = (
            manifest.get("factsCanonicalSha256") != upstream["factsCanonicalSha256"]
            or manifest.get("factsRev") != upstream["factsRev"]
        )
        m_down = manifest.get("downstreamOutputs") or {}
        drifted_down = sorted(
            k for k in set(m_down) | set(downstream["downstreamOutputs"]) if m_down.get(k) != downstream["downstreamOutputs"].get(k)
        )

    upstream_dirty = bool(changed_up or facts_changed)
    diagnosis: list[str] = []
    if changed_up:
        diagnosis.append(f"上游文件改了但还没重新构建（{len(changed_up)} 个）：{'、'.join(changed_up)}")
    if facts_changed:
        diagnosis.append(
            f"事实库在上次构建后又被修改（修订号 {manifest.get('factsRev') if manifest else '?'} → {upstream['factsRev']}），下游产物可能已过时"
        )
    if drifted_down:
        if upstream_dirty:
            diagnosis.append(f"以下下游产物与清单不一致，可能因上游变更而过时：{'、'.join(drifted_down)}")
        else:
            diagnosis.append(f"上游没变，但这些下游产物被手动修改或被外部覆盖：{'、'.join(drifted_down)}")
    if missing_up:
        diagnosis.append(f"缺少声明的上游文件（{len(missing_up)} 个）：{'、'.join(missing_up)}")
    if missing_down:
        diagnosis.append(f"缺少声明的下游产物（{len(missing_down)} 个）：{'、'.join(missing_down)}")
    if upstream_dirty or drifted_down or missing_down:
        diagnosis.append("处理办法：运行 causal-ssot build 重新生成（不要手改生成物）")
    errors.extend(diagnosis)
    if upstream["factsDbError"]:
        errors.append(str(upstream["factsDbError"]))

    lex = _lexicon_scan(bc, root, glossary_path, list(downstream["downstreamOutputs"]))
    for v in lex["violations"]:
        errors.append(f"禁用词「{v['term']}」出现在 {v['file']} 第 {v['line']} 行（请改用：{v['canonical']}）")

    if manifest_corrupt:
        classification = "manifest_corrupt"
    elif manifest is None:
        classification = "manifest_missing"
    elif upstream["factsDbError"]:
        classification = "facts_db_error"
    elif upstream_dirty:
        classification = "upstream_changed_not_rebuilt"
    elif drifted_down:
        classification = "downstream_hand_edited"
    elif missing_up or missing_down:
        classification = "missing_files"
    elif not lex["ok"]:
        classification = "lexicon_violation"
    else:
        classification = "clean"

    return {
        "ok": not errors,
        "mode": "build-check",
        "manifestExists": manifest is not None,
        "manifestPath": str(bc.manifest_path),
        "changedUpstreamFiles": changed_up,
        "factsChanged": facts_changed,
        "driftedDownstreamFiles": drifted_down,
        "missingUpstreamFiles": missing_up,
        "missingDownstreamFiles": missing_down,
        "classification": classification,
        "diagnosis": diagnosis,
        "lexicon": {"ok": lex["ok"], "violations": lex["violations"], "glossary": lex["glossary"]},
        "errors": errors,
        "upstreamSha256": upstream["upstreamSha256"],
        "factsRev": upstream["factsRev"],
        "durationSec": round(time.monotonic() - t0, 3),
    }


def shell_join(parts: Sequence[str]) -> str:  # small helper for docs/tests composing commands portably
    return " ".join(shlex.quote(p) for p in parts) if os.name != "nt" else subprocess.list2cmdline(list(parts))

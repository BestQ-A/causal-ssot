"""Pure-stdlib JSON-RPC 2.0 stdio MCP server for causal-ssot (7 lean tools)."""

from __future__ import annotations

import json
import sys
from typing import Any, Callable

from causal_ssot import __version__
from causal_ssot.loader import load_propagator


def _compact_issue(iss: dict[str, Any]) -> dict[str, Any]:
    """Return a concise, high-signal issue representation to keep MCP context lean."""
    fixes = []
    for fx in (iss.get("counterfactual_fixes") or [])[:3]:
        entry: dict[str, Any] = {
            "label": fx.get("label", ""),
            "patch": fx.get("patch") or {},
        }
        if fx.get("rationale"):
            entry["rationale"] = fx["rationale"]
        if "after_all_gates_passed" in fx:
            entry["after_all_gates_passed"] = fx["after_all_gates_passed"]
        for key in ("all_gates_passed", "remaining_failed_gates"):
            if key in fx:
                entry[key] = fx[key]
        if "after_value" in fx:
            entry["after_value"] = fx["after_value"]
        fixes.append(entry)
    return {
        "issue_id": iss.get("issue_id", ""),
        "issue_type": iss.get("issue_type", ""),
        "severity": iss.get("severity", ""),
        "status": iss.get("status", ""),
        "title": iss.get("title", ""),
        "domain_title": iss.get("domain_title", ""),
        "causal_chain": iss.get("causal_chain", ""),
        "margin_desc": iss.get("margin_desc", ""),
        "threshold_desc": iss.get("threshold_desc", ""),
        "counterfactual_fixes": fixes,
        "impacted_docs": iss.get("impacted_docs") or [],
    }


def _compact_gate(gate: dict[str, Any]) -> dict[str, Any]:
    st = gate.get("status_text") or {}
    out: dict[str, Any] = {
        "gate_name": gate.get("gate_name", ""),
        "domain_title": gate.get("domain_title", ""),
        "value": gate.get("value"),
        "unit": gate.get("unit", ""),
        "comparator": gate.get("comparator", ""),
        "limit": gate.get("limit"),
        "passed": bool(gate.get("passed")),
        "margin": gate.get("margin"),
        "tier_status": gate.get("tier_status", "target_met" if gate.get("passed") else "nogo"),
        "badge": st.get("badge", ""),
        "source_kind": gate.get("source_kind", ""),
        "needs_confirmation": bool(gate.get("needs_confirmation")),
    }
    if gate.get("floor_limit") is not None:
        out["floor_limit"] = gate["floor_limit"]
        out["floor_passed"] = bool(gate.get("floor_passed"))
    if gate.get("challenge_only"):
        out["challenge_only"] = True
    if out["needs_confirmation"]:
        out["confirmation_label"] = gate.get("confirmation_label") or "待确认"
    return out


def tool_causal_status(
    *,
    project_dir: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    _, prop = load_propagator(project_dir, model_override=model)
    state = prop.read_state(auto_init=False)
    pending_gates = [
        {
            "gate_id": gid,
            "gate_name": g.get("gate_name", gid),
            "source_ref": g.get("source_ref", ""),
            "confirmation_label": g.get("confirmation_label") or "待确认",
        }
        for gid, g in state["gates"].items()
        if g.get("needs_confirmation")
    ]
    pending_facts = [
        {
            "fact_id": fid,
            "label": f.get("label", fid),
            "source_ref": f.get("source_ref", ""),
            "confirmation_label": "待确认",
        }
        for fid, f in (state.get("facts") or {}).items()
        if f.get("needs_confirmation")
    ]
    return {
        "modelId": state["modelId"],
        "modelTitle": state["modelTitle"],
        "rev": state["rev"],
        "asOfDate": state["asOfDate"],
        "readOnly": prop.read_only,
        **({"readOnlyNote": prop.read_only_note} if prop.read_only and prop.read_only_note else {}),
        "summary": state["summary"],
        "bindingWarnings": prop.binding_warnings(state["facts"]),
        "pendingConfirmation": {
            "gates": pending_gates,
            "facts": pending_facts,
        },
        "gates": {gid: _compact_gate(g) for gid, g in state["gates"].items()},
        "verdicts": [
            {
                "verdict_id": v["verdict_id"],
                "title": v["title"],
                "status": v["status"],
                "status_label": v["status_label"],
                "summary": v["summary"],
            }
            for v in state["verdicts"]
        ],
        "topActiveIssues": [_compact_issue(i) for i in state["activeIssues"][:8]],
        "staleDocSlots": [
            {
                "slot_id": s["slot_id"],
                "doc_path": s["doc_path"],
                "title": s["title"],
                "stale_reason": s["stale_reason"],
            }
            for s in state["documentSlots"]
            if s.get("stale_flag")
        ],
    }


def tool_causal_simulate(
    *,
    patch: dict[str, Any],
    project_dir: str | None = None,
    model: str | None = None,
    reason: str = "",
    as_of_date: str | None = None,
) -> dict[str, Any]:
    if not isinstance(patch, dict):
        raise ValueError("'patch' must be a JSON object mapping fact_id -> value")
    cfg, prop = load_propagator(project_dir, model_override=model, as_of_override=as_of_date)
    res = prop.simulate(patch, reason=reason, as_of_date=cfg.as_of_date)
    return {
        "mode": "simulate",
        "changedFacts": res["changedFacts"],
        "bindingWarnings": res["bindingWarnings"],
        "impactedNodeCount": len(res["impactedNodes"]),
        "impactedNodes": res["impactedNodes"][:20],
        "collateralViolations": res["collateralViolations"],
        "newlyClosedGates": res["newlyClosedGates"],
        "newlyOpenedIssues": [_compact_issue(i) for i in res["newlyOpenedIssues"]],
        "newlyResolvedIssues": [
            {
                "issue_id": i["issue_id"],
                "issue_type": i["issue_type"],
                "severity": i["severity"],
                "title": i["title"],
            }
            for i in res["newlyResolvedIssues"]
        ],
        "staleDocSlots": res["staleDocSlots"],
        "verdictsDiff": res["verdictsDiff"],
        "allGatesPassed": res["allGatesPassed"],
    }


def tool_causal_commit(
    *,
    patch: dict[str, Any],
    reason: str,
    project_dir: str | None = None,
    model: str | None = None,
    actor: str = "agent",
    source_ref: str | None = None,
    as_of_date: str | None = None,
    compile_embeds: bool = True,
) -> dict[str, Any]:
    if not isinstance(patch, dict):
        raise ValueError("'patch' must be a JSON object mapping fact_id -> value")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("'reason' must be a non-empty string")
    cfg, prop = load_propagator(project_dir, model_override=model, as_of_override=as_of_date)
    res = prop.commit(
        patch,
        actor=actor or "agent",
        reason=reason.strip(),
        source_ref=source_ref,
        as_of_date=cfg.as_of_date,
        compile_embeds=bool(compile_embeds),
        sync_html_bars=bool(compile_embeds),
    )
    return {
        "rev": res["rev"],
        "summary": res["summary"],
        "bindingWarnings": res["bindingWarnings"],
        "collateralViolations": res["collateralViolations"],
        "newlyOpenedIssues": [_compact_issue(i) for i in res["newlyOpenedIssues"]],
        "newlyResolvedIssues": [
            {
                "issue_id": i["issue_id"],
                "issue_type": i["issue_type"],
                "severity": i["severity"],
                "title": i["title"],
            }
            for i in res["newlyResolvedIssues"]
        ],
        "staleDocSlots": res["staleDocSlots"],
        "compiledEmbedFiles": res["compiledEmbedFiles"],
        "syncedHtmlFiles": res["syncedHtmlFiles"],
    }


def tool_causal_issues(
    *,
    project_dir: str | None = None,
    model: str | None = None,
    severity: str | None = None,
    issue_type: str | None = None,
    status: str = "active",
) -> dict[str, Any]:
    _, prop = load_propagator(project_dir, model_override=model)
    state = prop.read_state(auto_init=False)
    status_norm = (status or "active").strip().lower()
    matched: list[dict[str, Any]] = []
    for iss in state["allIssues"]:
        st = iss.get("status", "")
        if status_norm == "active":
            if st not in ("open", "acknowledged"):
                continue
        elif status_norm != "all":
            if st != status_norm:
                continue
        if severity and iss.get("severity") != severity:
            continue
        if issue_type and iss.get("issue_type") != issue_type:
            continue
        entry = _compact_issue(iss)
        entry["before_value"] = iss.get("before_value", "")
        entry["after_value"] = iss.get("after_value", "")
        if iss.get("ack_note"):
            entry["ack_note"] = iss["ack_note"]
        matched.append(entry)
    return {
        "modelId": state["modelId"],
        "rev": state["rev"],
        "count": len(matched),
        "issues": matched,
    }


def tool_causal_ack(
    *,
    issue_id: str,
    note: str,
    project_dir: str | None = None,
    model: str | None = None,
    actor: str = "agent",
) -> dict[str, Any]:
    if not isinstance(issue_id, str) or not issue_id.strip():
        raise ValueError("'issue_id' must be a non-empty string")
    _, prop = load_propagator(project_dir, model_override=model)
    res = prop.ack(issue_id.strip(), str(note or "").strip(), actor=actor or "agent")
    cleared_slot = (
        issue_id.split("::", 1)[1] if issue_id.startswith("stale_conclusion::") else None
    )
    return {
        "ok": True,
        "issue_id": res["issue_id"],
        "clearedStaleSlot": cleared_slot,
        "summary": res["summary"],
    }


def tool_causal_explain(
    *,
    query: str,
    project_dir: str | None = None,
    model: str | None = None,
    factors: list[str] | None = None,
    max_levers: int = 8,
) -> dict[str, Any]:
    from causal_ssot.query import explain

    if not isinstance(query, str) or not query.strip():
        raise ValueError("'query' must be a non-empty string")
    _, prop = load_propagator(project_dir, model_override=model)
    return explain(prop, query.strip(), factors=[str(f) for f in (factors or [])], max_levers=int(max_levers))


def tool_causal_sweep(
    *,
    lever: str,
    project_dir: str | None = None,
    model: str | None = None,
    target: str | None = None,
    values: list[Any] | None = None,
    points: int = 17,
) -> dict[str, Any]:
    from causal_ssot.query import sweep

    if not isinstance(lever, str) or not lever.strip():
        raise ValueError("'lever' must be a non-empty string")
    _, prop = load_propagator(project_dir, model_override=model)
    res = sweep(prop, lever.strip(), target=target, values=list(values or []), points=int(points))
    res["rows"] = res["rows"][:15]
    return res


def tool_causal_feasibility(
    *,
    project_dir: str | None = None,
    model: str | None = None,
    fixed: dict[str, Any] | None = None,
    integers: dict[str, Any] | None = None,
    max_evals: int = 2000,
) -> dict[str, Any]:
    from causal_ssot.feasibility import feasibility

    domain = None
    if integers is not None:
        if not isinstance(integers, dict) or set(integers) != {"lever", "lower", "upper"}:
            raise ValueError("integers requires lever, lower, upper")
        domain = (integers["lever"], integers["lower"], integers["upper"])
    if fixed is not None and not isinstance(fixed, dict):
        raise ValueError("fixed must be a fact patch object")
    _, prop = load_propagator(project_dir, model_override=model)
    return feasibility(prop, fixed=fixed, integers=domain, max_evals=max_evals)


TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "causal_status",
        "description": "Read compact Causal SSOT state: revision, gate pass/fail margins, compiled verdicts, top active issues, and stale human-guarded doc slots.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_dir": {"type": "string", "description": "Workspace directory or .causal-ssot.json path (optional; defaults to cwd)."},
                "model": {"type": "string", "description": "Optional explicit model ref (path.py[:factory] or causal_model.json)."},
            },
            "required": [],
        },
    },
    {
        "name": "causal_simulate",
        "description": "Strict zero-disk-write dry-run of a fact patch. Always call BEFORE causal_commit to detect collateral gate violations, counterfactual fixes, and stale human-guarded doc slots.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "patch": {"type": "object", "additionalProperties": True, "description": "Mapping of fact_id -> new value."},
                "project_dir": {"type": "string"},
                "model": {"type": "string"},
                "reason": {"type": "string"},
                "as_of_date": {"type": "string", "description": "Optional YYYY-MM-DD evaluation date."},
            },
            "required": ["patch"],
        },
    },
    {
        "name": "causal_commit",
        "description": "Atomically persist a fact patch into SQLite, recompute causal DAG & issues, export JSON snapshots, and refresh @embed causal Markdown / HTML bars.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "patch": {"type": "object", "additionalProperties": True, "description": "Mapping of fact_id -> new value."},
                "reason": {"type": "string", "description": "Clear audit reason for this fact update."},
                "project_dir": {"type": "string"},
                "model": {"type": "string"},
                "actor": {"type": "string", "default": "agent"},
                "source_ref": {"type": "string"},
                "as_of_date": {"type": "string"},
                "compile_embeds": {"type": "boolean", "default": True},
            },
            "required": ["patch", "reason"],
        },
    },
    {
        "name": "causal_issues",
        "description": "List causal issues filtered by severity, issue_type, or status, including causal chains, margins, counterfactual fixes, and impacted docs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_dir": {"type": "string"},
                "model": {"type": "string"},
                "severity": {"type": "string", "enum": ["critical", "high", "medium", "low"]},
                "issue_type": {
                    "type": "string",
                    "enum": [
                        "gate_violation",
                        "margin_warning",
                        "fact_contradiction",
                        "evidence_expiry",
                        "stale_conclusion",
                    ],
                },
                "status": {
                    "type": "string",
                    "enum": ["open", "acknowledged", "resolved", "active", "all"],
                    "default": "active",
                },
            },
            "required": [],
        },
    },
    {
        "name": "causal_ack",
        "description": "Acknowledge an active causal issue with an audit note; automatically clears stale_flag when acknowledging a stale_conclusion::* slot.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "issue_id": {"type": "string"},
                "note": {"type": "string"},
                "project_dir": {"type": "string"},
                "model": {"type": "string"},
                "actor": {"type": "string", "default": "agent"},
            },
            "required": ["issue_id", "note"],
        },
    },
    {
        "name": "causal_explain",
        "description": "Question-driven causal dossier for one node/fact/rule (id or Chinese keyword): definition, current value & gate margin, direct inputs, upstream levers ranked by local sensitivity, downstream gates, related rules/issues/doc slots, equation source file:line, and a modeling-gap check for user-mentioned factors. Call this INSTEAD of reading model source code.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Node id, keyword (e.g. '圆度'), gate name, or fact label."},
                "factors": {"type": "array", "items": {"type": "string"}, "description": "Factors the user believes matter (e.g. ['ADC位深']); reports whether each is upstream, rule-only, or unmodeled."},
                "project_dir": {"type": "string"},
                "model": {"type": "string"},
                "max_levers": {"type": "integer", "default": 8},
            },
            "required": ["query"],
        },
    },
    {
        "name": "causal_sweep",
        "description": "Tolerance boundary scan of one input lever: at which value each gate flips, the safe interval around the current value, and compensating patches for probe values (e.g. a supplier's tolerance). Answers 'will value V still pass / how far can we relax X'.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "lever": {"type": "string", "description": "Exogenous lever id or keyword."},
                "values": {"type": "array", "items": {}, "description": "Probe values to check, e.g. [500]."},
                "target": {"type": "string", "description": "Optional node to track along the scan."},
                "points": {"type": "integer", "default": 17},
                "project_dir": {"type": "string"},
                "model": {"type": "string"},
            },
            "required": ["lever"],
        },
    },
    {
        "name": "causal_feasibility",
        "description": "Read-only finite gate search. Report feasible, unknown on budget exhaustion, or infeasible_in_domain with an irreducible gate conflict. Never extrapolate outside the returned domain.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_dir": {"type": "string"},
                "model": {"type": "string"},
                "fixed": {"type": "object", "description": "Temporary fact ID overrides held fixed for the search."},
                "integers": {
                    "type": "object",
                    "description": "Replace repair_space with one inclusive integer range.",
                    "properties": {
                        "lever": {"type": "string"}, "lower": {"type": "integer"}, "upper": {"type": "integer"}
                    },
                    "required": ["lever", "lower", "upper"],
                    "additionalProperties": False,
                },
                "max_evals": {"type": "integer", "minimum": 1, "default": 2000},
            },
        },
    },
]

_TOOL_DISPATCH: dict[str, Callable[..., dict[str, Any]]] = {
    "causal_status": tool_causal_status,
    "causal_simulate": tool_causal_simulate,
    "causal_commit": tool_causal_commit,
    "causal_issues": tool_causal_issues,
    "causal_ack": tool_causal_ack,
    "causal_explain": tool_causal_explain,
    "causal_sweep": tool_causal_sweep,
    "causal_feasibility": tool_causal_feasibility,
}


def handle_jsonrpc_request(req: dict[str, Any]) -> dict[str, Any] | None:
    """Handle a single JSON-RPC 2.0 MCP request; return None for notifications."""
    req_id = req.get("id")
    method = req.get("method", "")
    params = req.get("params") if req.get("params") is not None else {}

    if not isinstance(method, str) or not method:
        if "id" not in req:
            return None
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32600, "message": "Invalid Request"},
        }

    if method.startswith("notifications/") or "id" not in req:
        return None

    if not isinstance(params, dict):
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32602, "message": "Invalid params"},
        }

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": params.get("protocolVersion") or "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "causal-ssot-mcp", "version": __version__},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOL_SPECS}}

    if method == "tools/call":
        tool_name = params.get("name")
        arguments = params.get("arguments") or {}
        fn = _TOOL_DISPATCH.get(tool_name) if isinstance(tool_name, str) else None
        if fn is None:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Unknown tool: {tool_name}"},
            }
        try:
            if not isinstance(arguments, dict):
                raise TypeError("Tool arguments must be a JSON object")
            out = fn(**arguments)
            text = json.dumps(out, ensure_ascii=False, separators=(",", ":"))
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"Error: {exc}"}],
                    "isError": True,
                },
            }
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [{"type": "text", "text": text}],
                "isError": False,
            },
        }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def _read_exact(stream: Any, n: int) -> bytes:
    chunks: list[bytes] = []
    remaining = n
    while remaining > 0:
        part = stream.read(remaining)
        if not part:
            break
        chunks.append(part)
        remaining -= len(part)
    return b"".join(chunks)


def _read_message(stream: Any) -> tuple[bytes | None, bool | None]:
    """Read one JSON-RPC message; auto-detects Content-Length vs newline-delimited framing.

    Returns `(raw_json_bytes, used_content_length)`. Returns `(None, None)` on EOF.
    """
    while True:
        first_line = stream.readline()
        if not first_line:
            return None, None
        stripped = first_line.strip()
        if not stripped:
            continue

        lower = stripped.lower()
        if lower.startswith(b"content-length:") or lower.startswith(b"content-type:"):
            content_length: int | None = None
            line = stripped
            while True:
                if line.lower().startswith(b"content-length:"):
                    val_str = line.split(b":", 1)[1].strip().decode("ascii", errors="replace")
                    content_length = int(val_str)
                next_line = stream.readline()
                if not next_line or next_line in (b"\r\n", b"\n"):
                    break
                line = next_line.strip()
                if not line:
                    break
            if content_length is None or content_length < 0:
                return b"", True
            body = _read_exact(stream, content_length)
            return body, True

        return stripped, False


def _write_message(stream: Any, resp: dict[str, Any], *, use_content_length: bool) -> None:
    body = json.dumps(resp, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if use_content_length:
        header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        stream.write(header)
        stream.write(body)
    else:
        stream.write(body + b"\n")
    stream.flush()


def run_stdio_server(in_stream: Any = None, out_stream: Any = None) -> None:
    """Run the pure-stdlib JSON-RPC 2.0 MCP server over binary UTF-8 stdio."""
    reader = in_stream if in_stream is not None else sys.stdin.buffer
    writer = out_stream if out_stream is not None else sys.stdout.buffer
    framing_content_length: bool | None = None

    while True:
        raw_body, detected_cl = _read_message(reader)
        if raw_body is None:
            break
        if framing_content_length is None and detected_cl is not None:
            framing_content_length = detected_cl
        use_cl = bool(detected_cl if detected_cl is not None else framing_content_length)

        try:
            req = json.loads(raw_body.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            resp: dict[str, Any] | None = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
        else:
            if not isinstance(req, dict):
                resp = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "Invalid Request"},
                }
            else:
                resp = handle_jsonrpc_request(req)

        if resp is not None:
            _write_message(writer, resp, use_content_length=use_cl)


def main() -> None:
    run_stdio_server()


if __name__ == "__main__":
    main()

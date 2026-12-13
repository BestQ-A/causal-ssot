"""Self-contained integration tests for CLI, HTTP API, MCP stdio, Hooks, and Harness Installer."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from causal_ssot.html_renderer import _safe_json_for_script
from causal_ssot.loader import load_propagator
from causal_ssot.server import create_server

REPO_ROOT = Path(__file__).resolve().parents[1]


def _http_req(
    url: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, str, dict[str, str]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_headers = {"Content-Type": "application/json"} if payload is not None else {}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read().decode("utf-8"), dict(resp.headers)
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode("utf-8"), dict(err.headers)


def _create_starter_project(target_dir: Path) -> None:
    """Scaffold a self-contained project via `causal-ssot init --starter` + sample MD/HTML docs."""
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT), "PYTHONUTF8": "1"}
    proc = subprocess.run(
        [sys.executable, "-m", "causal_ssot.cli", "init", "--starter", "--project", str(target_dir), "--json"],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Starter scaffold failed: {proc.stderr or proc.stdout}")

    docs = target_dir / "docs"
    docs.mkdir(parents=True, exist_ok=True)
    (docs / "architecture.md").write_text(
        "# Architecture Notes\n\n"
        "Human-guarded judgment paragraph (never overwritten automatically).\n\n"
        "<!-- @embed causal:verdict.overall -->\nplaceholder\n<!-- @endembed -->\n\n"
        "<!-- @embed causal:issues.active -->\nplaceholder\n<!-- @endembed -->\n",
        encoding="utf-8",
    )
    (docs / "dashboard.html").write_text(
        "<!doctype html><html><body><h1>Service Status</h1>"
        "<!-- @sync causal-bar --><div>old</div><!-- @endsync -->"
        "</body></html>",
        encoding="utf-8",
    )


class TestCliHttpMcpHookAndInstaller(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.proj = self.root / "demo_proj"
        self.proj.mkdir()
        _create_starter_project(self.proj)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cli_full_command_suite_including_migrate_and_verify_ui(self) -> None:
        env = {**os.environ, "PYTHONPATH": str(REPO_ROOT), "PYTHONUTF8": "1"}

        def _run(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, "-m", "causal_ssot.cli", *args],
                cwd=str(self.proj),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )

        p_status = _run("status", "--json")
        self.assertEqual(p_status.returncode, 0, p_status.stderr)
        self.assertEqual(json.loads(p_status.stdout)["rev"], 1)

        # Pushing batch_size=32 breaks p95_latency_ms via collateral violation!
        p_sim = _run("simulate", "--set", "batch_size=32", "--json")
        self.assertEqual(p_sim.returncode, 0, p_sim.stderr)
        sim_data = json.loads(p_sim.stdout)
        self.assertIn("p95_latency_ms", sim_data["collateralViolations"])

        # Commit batch_size=32 -> rev 2, triggers critical gate_violation & stale human-guarded slot
        p_commit = _run("commit", "--set", "batch_size=32", "--reason", "Trigger collateral test", "--json")
        self.assertEqual(p_commit.returncode, 0, p_commit.stderr)
        commit_data = json.loads(p_commit.stdout)
        self.assertEqual(commit_data["rev"], 2)
        self.assertIn("docs/architecture.md", commit_data["compiledEmbedFiles"])
        self.assertIn("docs/dashboard.html", commit_data["syncedHtmlFiles"])

        # CI gates fail with exit code 2 on open critical issue
        self.assertEqual(_run("issues", "--fail-on-critical", "--json").returncode, 2)
        self.assertEqual(_run("check", "--strict", "--json").returncode, 2)

        # Acknowledge stale_conclusion clears stale slot
        p_ack = _run("ack", "stale_conclusion::slot.arch_decision", "--note", "Reviewed ADR", "--json")
        self.assertEqual(p_ack.returncode, 0, p_ack.stderr)

        # Build interactive HTML workbench
        html_out = self.proj / ".causal_ssot" / "out.html"
        p_html = _run("build-html", "--output", str(html_out), "--json")
        self.assertEqual(p_html.returncode, 0, p_html.stderr)
        self.assertTrue(html_out.is_file())

        # Lossless migrate dry-run & live via CLI
        p_mig_dry = _run("migrate", "--dry-run", "--json")
        self.assertEqual(p_mig_dry.returncode, 0, p_mig_dry.stderr)
        self.assertEqual(json.loads(p_mig_dry.stdout)["action"], "would_migrate")

        p_mig = _run("migrate", "--json")
        self.assertEqual(p_mig.returncode, 0, p_mig.stderr)
        self.assertEqual(json.loads(p_mig.stdout)["action"], "migrated")

        # Built-in Playwright dual-viewport verifier CLI
        try:
            import playwright  # noqa: F401, PLC0415
        except ImportError:
            return
        p_vui = _run("verify-ui", "--target", str(html_out), "--json")
        self.assertEqual(p_vui.returncode, 0, p_vui.stderr)
        vui_rep = json.loads(p_vui.stdout)
        self.assertTrue(vui_rep["ok"])
        self.assertEqual(len(vui_rep["viewports"]), 2)

    def test_http_api_endpoints_and_csrf_guards(self) -> None:
        _cfg, prop = load_propagator(self.proj)
        server = create_server(prop, host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"
            code, html_body, hdrs = _http_req(f"{base}/")
            self.assertEqual(code, 200)
            self.assertIn("causal-ssot-bundle", html_body)
            self.assertEqual(hdrs.get("X-Content-Type-Options"), "nosniff")

            code, body, _ = _http_req(f"{base}/state")
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body)["rev"], 1)

            code, body, _ = _http_req(
                f"{base}/api/causal/simulate", method="POST", payload={"patch": {"batch_size": 32}}
            )
            self.assertEqual(code, 200)
            self.assertIn("p95_latency_ms", json.loads(body)["collateralViolations"])

            # Empty patch -> 400
            code, _, _ = _http_req(f"{base}/commit", method="POST", payload={"patch": {}})
            self.assertEqual(code, 400)

            code, body, _ = _http_req(
                f"{base}/api/causal/commit",
                method="POST",
                payload={"patch": {"batch_size": 20, "replicas": 5}, "reason": "API balanced commit"},
            )
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body)["summary"]["gatesPassed"], 3)

            code, _, _ = _http_req(
                f"{base}/api/causal/issues/ack",
                method="POST",
                payload={"issueId": "stale_conclusion::slot.arch_decision", "note": "API reviewed"},
            )
            self.assertEqual(code, 200)

            # Unknown issue -> 404
            code, _, _ = _http_req(
                f"{base}/issues/ack", method="POST", payload={"issueId": "unknown::id", "note": "x"}
            )
            self.assertEqual(code, 404)

            # Non-loopback & malformed IPv6 Host -> 403
            code, _, _ = _http_req(f"{base}/state", headers={"Host": "evil.example:80"})
            self.assertEqual(code, 403)
            code, _, _ = _http_req(f"{base}/state", headers={"Host": "[::1]evil"})
            self.assertEqual(code, 403)

            # Cross-origin & cross-site CSRF guards -> 403
            code, _, _ = _http_req(
                f"{base}/api/causal/commit",
                method="POST",
                payload={"patch": {"batch_size": 16}},
                headers={"Origin": "https://evil.example"},
            )
            self.assertEqual(code, 403)
            code, _, _ = _http_req(
                f"{base}/api/causal/commit",
                method="POST",
                payload={"patch": {"batch_size": 16}},
                headers={"Sec-Fetch-Site": "cross-site"},
            )
            self.assertEqual(code, 403)

            # Non-JSON Content-Type on POST -> 415
            code, _, _ = _http_req(
                f"{base}/api/causal/commit",
                method="POST",
                payload={"patch": {"batch_size": 16}},
                headers={"Content-Type": "text/plain"},
            )
            self.assertEqual(code, 415)

            # RFC 8259 safe script JSON escaping for `<!--` and `</script>`
            escaped = _safe_json_for_script({"note": "See <!-- @embed causal:verdict.overall --> and </script>"})
            self.assertNotIn("<!--", escaped)
            self.assertNotIn("</script>", escaped)
            self.assertEqual(
                json.loads(escaped)["note"],
                "See <!-- @embed causal:verdict.overall --> and </script>",
            )
        finally:
            server.shutdown()
            server.server_close()

    def test_mcp_stdio_subprocess_all_five_tools(self) -> None:
        env = {**os.environ, "PYTHONPATH": str(REPO_ROOT), "PYTHONUTF8": "1"}
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "causal_status", "arguments": {"project_dir": str(self.proj)}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "causal_simulate", "arguments": {"project_dir": str(self.proj), "patch": {"batch_size": 32}}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "causal_commit", "arguments": {"project_dir": str(self.proj), "patch": {"batch_size": 20, "replicas": 5}, "reason": "MCP balanced update"}}},
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "causal_issues", "arguments": {"project_dir": str(self.proj)}}},
            {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "causal_ack", "arguments": {"project_dir": str(self.proj), "issue_id": "stale_conclusion::slot.arch_decision", "note": "MCP reviewed"}}},
        ]
        stdin_blob = "\n".join(json.dumps(r, ensure_ascii=False) for r in requests) + "\n"
        proc = subprocess.run(
            [sys.executable, "-m", "causal_ssot.mcp_server"],
            input=stdin_blob,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        responses = {r["id"]: r for r in (json.loads(line) for line in proc.stdout.strip().splitlines())}
        self.assertEqual(set(responses.keys()), {1, 2, 3, 4, 5, 6, 7})

        tool_names = [t["name"] for t in responses[2]["result"]["tools"]]
        self.assertEqual(
            tool_names,
            ["causal_status", "causal_simulate", "causal_commit", "causal_issues", "causal_ack", "causal_explain", "causal_sweep", "causal_feasibility"],
        )

        sim_payload = json.loads(responses[4]["result"]["content"][0]["text"])
        self.assertIn("p95_latency_ms", sim_payload["collateralViolations"])

        commit_payload = json.loads(responses[5]["result"]["content"][0]["text"])
        self.assertEqual(commit_payload["summary"]["gatesPassed"], 3)

        ack_payload = json.loads(responses[7]["result"]["content"][0]["text"])
        self.assertTrue(ack_payload["ok"])

    def test_session_start_hook_and_installer_idempotency(self) -> None:
        env = {**os.environ, "PYTHONPATH": str(REPO_ROOT), "PYTHONUTF8": "1"}
        # Unrelated directory -> silent {}
        unrelated = self.root / "empty_proj"
        unrelated.mkdir()
        p_empty = subprocess.run(
            [sys.executable, "-m", "causal_ssot.hook_runner", "--harness", "agy"],
            input=json.dumps({"cwd": str(unrelated)}),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(p_empty.returncode, 0)
        self.assertEqual(json.loads(p_empty.stdout), {})

        # Trigger a critical issue in self.proj so SessionStart emits alerts for both AGY & Codex
        _cfg, prop = load_propagator(self.proj)
        prop.commit({"batch_size": 32}, actor="qa", reason="trigger critical for hook", compile_embeds=False)

        for harness_name, expected_key in (("agy", "injectSteps"), ("codex", "hookSpecificOutput")):
            p_hit = subprocess.run(
                [sys.executable, "-m", "causal_ssot.hook_runner", "--harness", harness_name],
                input=json.dumps({"cwd": str(self.proj)}),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(p_hit.returncode, 0, p_hit.stderr)
            out = json.loads(p_hit.stdout)
            self.assertIn(expected_key, out)

        # Installer idempotency test in isolated fake home directory
        fake_home = self.root / "fake_home"
        agy_dir = fake_home / ".gemini" / "config" / "plugins" / "causal-ssot"
        codex_skill_dir = fake_home / ".agents" / "skills" / "causal-ssot"
        codex_cfg = fake_home / ".codex" / "config.toml"
        codex_hooks = fake_home / ".codex" / "hooks.json"
        codex_cfg.parent.mkdir(parents=True, exist_ok=True)
        codex_cfg.write_text('[mcp_servers.existing]\ncommand = "echo"\n', encoding="utf-8")
        codex_hooks.write_text(
            '{"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "echo keep"}]}]}}',
            encoding="utf-8",
        )

        base_args = [
            sys.executable,
            str(REPO_ROOT / "harness" / "install_harness.py"),
            "--agy-dir", str(agy_dir),
            "--codex-skill-dir", str(codex_skill_dir),
            "--codex-config", str(codex_cfg),
            "--codex-hooks", str(codex_hooks),
            "--json",
        ]
        for _ in range(2):
            p = subprocess.run([*base_args, "--install"], capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue((agy_dir / "plugin.json").is_file())
        self.assertTrue((agy_dir / "scripts" / "run_py.mjs").is_file())
        self.assertTrue((codex_skill_dir / "SKILL.md").is_file())
        self.assertIn("causal-ssot-mcp", codex_cfg.read_text(encoding="utf-8"))
        self.assertIn("existing", codex_cfg.read_text(encoding="utf-8"))
        self.assertEqual(len(json.loads(codex_hooks.read_text(encoding="utf-8"))["hooks"]["SessionStart"]), 2)

        p_un = subprocess.run([*base_args, "--uninstall"], capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(p_un.returncode, 0, p_un.stderr)
        self.assertFalse(agy_dir.exists())
        self.assertFalse(codex_skill_dir.exists())
        self.assertNotIn("causal-ssot-mcp", codex_cfg.read_text(encoding="utf-8"))
        self.assertIn("existing", codex_cfg.read_text(encoding="utf-8"))
        self.assertEqual(len(json.loads(codex_hooks.read_text(encoding="utf-8"))["hooks"]["SessionStart"]), 1)


if __name__ == "__main__":
    unittest.main()

"""Built-in headless Playwright dual-viewport verifier for Causal SSOT HTML workbenches and synced pages.

Replaces repetitive 50-80 line inline Playwright heredoc scripts with one deterministic,
reusable command (`causal-ssot verify-ui`) featuring `--no-proxy-server`, desktop + mobile
overflow checks, zero console/pageerror checks, plain-language hygiene checks, and
interactive counterfactual/DAG smoke verification.
"""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Sequence

DEFAULT_VIEWPORTS: tuple[tuple[int, int], ...] = ((1440, 900), (390, 844))
_EXTERNAL_CDN_RE = re.compile(
    r"""<(?:script|link)\b[^>]+(?:src|href)\s*=\s*["']https?://""",
    flags=re.IGNORECASE,
)


def parse_viewport_spec(raw: str) -> tuple[int, int]:
    """Parse `WIDTHxHEIGHT` (e.g. `1440x900`) into `(width, height)`."""
    text = raw.strip().lower().replace("×", "x")
    if "x" not in text:
        raise ValueError(f"Invalid viewport {raw!r}; expected WIDTHxHEIGHT (e.g. 1440x900)")
    w_s, h_s = text.split("x", 1)
    w, h = int(w_s), int(h_s)
    if w < 200 or h < 200:
        raise ValueError(f"Viewport dimensions too small: {w}x{h}")
    return w, h


def _resolve_target(target: str | Path) -> tuple[str, Path | None]:
    raw = str(target).strip()
    if raw.startswith(("http://", "https://", "file://")):
        return raw, None
    path = Path(raw).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Target HTML file not found: {path}")
    return path.as_uri(), path


def verify_workbench_ui(
    target: str | Path,
    *,
    viewports: Sequence[tuple[int, int]] = DEFAULT_VIEWPORTS,
    no_proxy: bool = True,
    check_interactions: bool = True,
    check_no_cdn: bool = True,
    check_plain_language: bool = True,
    glossary_path: Path | str | None = None,
    expect_text: Sequence[str] = (),
    expect_gate_fail: Sequence[str] = (),
    expect_gate_pass: Sequence[str] = (),
    timeout_ms: int = 15000,
) -> dict[str, Any]:
    """Verify an HTML workbench or downstream dashboard across desktop & mobile viewports."""
    url, local_file = _resolve_target(target)
    failures: list[str] = []
    from causal_ssot.lexicon import load_lexicon  # noqa: PLC0415 - single glossary source of truth

    lexicon = load_lexicon(glossary_path) if check_plain_language else None

    if check_no_cdn and local_file is not None:
        raw_html = local_file.read_text(encoding="utf-8", errors="replace")
        if _EXTERNAL_CDN_RE.search(raw_html):
            failures.append(f"External CDN <script>/<link> detected in {local_file.name}")

    try:
        from playwright.sync_api import sync_playwright  # noqa: PLC0415
    except ImportError as exc:
        raise RuntimeError(
            "Playwright is not installed in the active Python environment. "
            "Install it with `pip install playwright && playwright install chromium`."
        ) from exc

    viewport_reports: list[dict[str, Any]] = []
    launch_args = ["--no-proxy-server"] if no_proxy else []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, args=launch_args)
        try:
            for width, height in viewports:
                vp_label = f"{width}x{height}"
                context = browser.new_context(viewport={"width": width, "height": height})
                page = context.new_page()
                console_errors: list[str] = []
                page_errors: list[str] = []

                page.on(
                    "console",
                    lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
                )
                page.on("pageerror", lambda err: page_errors.append(str(err)))

                vp_failures: list[str] = []
                interactions_run: list[str] = []
                overflow_before = 0
                overflow_after = 0

                try:
                    wait_mode = "load" if url.startswith(("http://", "https://")) else "networkidle"
                    page.goto(url, wait_until=wait_mode, timeout=timeout_ms)
                    page.wait_for_timeout(300)

                    metrics = page.evaluate(
                        "() => ({ scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth })"
                    )
                    overflow_before = max(0, int(metrics["scrollWidth"]) - int(metrics["innerWidth"]))
                    if overflow_before > 0:
                        vp_failures.append(
                            f"Initial horizontal overflow {overflow_before}px (scrollWidth={metrics['scrollWidth']}, innerWidth={metrics['innerWidth']})"
                        )

                    visible_text = page.locator("body").inner_text()
                    if lexicon is not None:
                        for hit in lexicon.find_banned(visible_text):
                            vp_failures.append(
                                f"Banned cryptic token {hit['term']!r} visible in UI (use {hit['canonical']!r}; glossary {lexicon.source.name})"
                            )

                    for needle in expect_text:
                        if needle not in visible_text:
                            vp_failures.append(f"Expected text not found: {needle!r}")

                    for gid in expect_gate_fail:
                        ok_state = page.evaluate(
                            """(gid) => {
                                const el = document.querySelector(`[data-gate-id="${gid}"], [data-node-id="${gid}"]`);
                                if (!el) return null;
                                const cls = el.className && typeof el.className === 'string' ? el.className : (el.getAttribute('class') || '');
                                return cls.includes('fail') || cls.includes('bad') || el.getAttribute('data-passed') === 'false';
                            }""",
                            gid,
                        )
                        if ok_state is not True:
                            vp_failures.append(f"Expected gate {gid!r} to show FAIL state (got {ok_state!r})")

                    for gid in expect_gate_pass:
                        ok_state = page.evaluate(
                            """(gid) => {
                                const el = document.querySelector(`[data-gate-id="${gid}"], [data-node-id="${gid}"]`);
                                if (!el) return null;
                                const cls = el.className && typeof el.className === 'string' ? el.className : (el.getAttribute('class') || '');
                                return cls.includes('pass') || cls.includes('ok') || el.getAttribute('data-passed') === 'true';
                            }""",
                            gid,
                        )
                        if ok_state is not True:
                            vp_failures.append(f"Expected gate {gid!r} to show PASS state (got {ok_state!r})")

                    if check_interactions and page.locator("#causal-issues-section").count() > 0:
                        sev_btns = page.locator("#causal-issues-section button[data-sev]")
                        if sev_btns.count() > 1:
                            sev_btns.nth(1).click()
                            page.locator("#causal-issues-section button[data-sev='all']").click()
                            interactions_run.append("severity_filter")

                        dom_btns = page.locator("#dag-domain-filter button")
                        if dom_btns.count() > 1:
                            dom_btns.nth(1).click()
                            dom_btns.first.click()
                            interactions_run.append("domain_filter")

                        fix_btn = page.locator(".btn-apply-fix").first
                        if fix_btn.count() > 0:
                            fix_btn.click()
                            page.wait_for_timeout(120)
                            interactions_run.append("apply_counterfactual_fix")

                        svg_node = page.locator("#causal-dag-section svg g[data-node-id]").first
                        if svg_node.count() > 0:
                            svg_node.click(force=True)
                            page.wait_for_timeout(100)
                            interactions_run.append("inspect_svg_node")

                        sim_btn = page.locator("#btn-run-simulate")
                        if sim_btn.count() > 0:
                            sim_btn.click()
                            page.wait_for_timeout(120)
                            interactions_run.append("run_simulate")

                        reset_btn = page.locator("#btn-reset-view")
                        if reset_btn.count() > 0:
                            reset_btn.click()
                            page.wait_for_timeout(100)
                            interactions_run.append("reset_view")

                    metrics_after = page.evaluate(
                        "() => ({ scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth })"
                    )
                    overflow_after = max(0, int(metrics_after["scrollWidth"]) - int(metrics_after["innerWidth"]))
                    if overflow_after > 0:
                        vp_failures.append(f"Post-interaction horizontal overflow {overflow_after}px")

                    if console_errors:
                        vp_failures.append(f"Console errors ({len(console_errors)}): {console_errors[:3]}")
                    if page_errors:
                        vp_failures.append(f"Page errors ({len(page_errors)}): {page_errors[:3]}")
                except Exception as exc:
                    vp_failures.append(f"Navigation/interaction error: {exc}")
                finally:
                    context.close()

                for f in vp_failures:
                    failures.append(f"[{vp_label}] {f}")

                viewport_reports.append(
                    {
                        "viewport": vp_label,
                        "ok": len(vp_failures) == 0,
                        "overflowBeforePx": overflow_before,
                        "overflowAfterPx": overflow_after,
                        "consoleErrorCount": len(console_errors),
                        "pageErrorCount": len(page_errors),
                        "interactions": interactions_run,
                        "failures": vp_failures,
                    }
                )
        finally:
            browser.close()

    return {
        "ok": len(failures) == 0,
        "target": str(target),
        "url": url,
        "noProxy": no_proxy,
        "viewports": viewport_reports,
        "failures": failures,
    }

"""Offline test suite for the BLOODMES plugin (SDK declarations + real blood CLI).

Run with the Python that ships Hermes Agent, or add the Hermes checkout to PYTHONPATH:

    python tests/test_blood.py

Needs `hermes_sdk` (bundled with Hermes Agent >= 1.1.0). Tests that need a real `blood`
executable skip cleanly when none is found.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

_PKG_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_PKG_DIR.parent))


def _ensure_sdk() -> None:
    """Make `hermes_sdk` importable when Hermes Agent lives next to this Python."""
    try:
        import hermes_sdk  # noqa: F401

        return
    except ImportError:
        pass
    candidates: list[Path] = []
    env_home = os.environ.get("HERMES_HOME")
    if env_home:
        candidates.append(Path(env_home) / "hermes-agent")
    candidates.append(Path(sys.executable).resolve().parents[2])
    candidates.append(Path.home() / ".hermes" / "hermes-agent")
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(Path(local) / "hermes" / "hermes-agent")
    for cand in candidates:
        try:
            if (cand / "hermes_sdk" / "__init__.py").is_file():
                sys.path.insert(0, str(cand))
                return
        except OSError:
            continue


_ensure_sdk()

try:
    from hermes_sdk import Plugin
    from hermes_sdk.testing import FakeServices, TestHost
except ImportError:  # pragma: no cover - environment without Hermes Agent
    print("SKIP: hermes_sdk is not importable. Run this with Hermes Agent's Python or set PYTHONPATH to the Hermes checkout.")
    raise SystemExit(0)

_spec = importlib.util.spec_from_file_location(
    "bloodmes",
    _PKG_DIR / "__init__.py",
    submodule_search_locations=[str(_PKG_DIR)],
)
blood = importlib.util.module_from_spec(_spec)
sys.modules["bloodmes"] = blood
_spec.loader.exec_module(blood)


# ------------------------------------------------------------------ helpers


def _manifest_tools() -> list[str]:
    text = (_PKG_DIR / "plugin.yaml").read_text(encoding="utf-8")
    out: list[str] = []
    grab = False
    for line in text.splitlines():
        if line.startswith("provides_tools:"):
            grab = True
            continue
        if grab:
            if line.strip().startswith("- "):
                out.append(line.strip()[2:].strip())
            else:
                break
    return out


def _host(settings: dict | None = None) -> TestHost:
    return TestHost(blood.plugin, services=FakeServices(settings=settings or {}))


def _call(host: TestHost, name: str, args: dict | None = None) -> dict:
    result = host.call_tool(name, args or {})
    assert isinstance(result, dict), f"{name} returned {type(result).__name__}, expected dict"
    return result


def _pkg_dir(prefix: str = "blood_plugin_retry_") -> Path:
    base = Path(tempfile.mkdtemp(prefix=prefix)) / "proj"
    base.mkdir(parents=True, exist_ok=True)
    (base / "package.blood").write_text('Package {\n    name: "probe"\n}\n', encoding="utf-8")
    return base


def _fake_test_pass() -> dict:
    return {
        "ok": True, "exit_code": 0, "timeout": False, "stderr": "",
        "stdout": ("query-v2 test scope=local\nhello.greets (depth 0, Direct) native\n  pass cases=1\n"
                   "listed=0 picked=1 executed=1 passed=1 failed=0 skipped=0 refused=0\n"),
    }


def _fake_test_fail(name: str = "hello.flaky") -> dict:
    return {
        "ok": True, "exit_code": 1, "timeout": False, "stderr": "",
        "stdout": (f"query-v2 test scope=local\n{name} (depth 0, Direct) native\n"
                   f"  fail cases=1: blood failure: assert failed in {name} (probe.blood:3)\n1 != 2\n\n"
                   f"  rerun: blood test '{name}' --engine native\n"
                   "listed=0 picked=1 executed=1 passed=0 failed=1 skipped=0 refused=0\n"),
    }


# ------------------------------------------------------------------ tests


def test_manifest_matches_declarations():
    names = [tool.name for tool in blood.plugin.tools]
    declared = _manifest_tools()
    assert set(names) == set(declared), f"manifest {declared} vs plugin {names}"
    assert len(names) == len(declared) == 15
    for tool in blood.plugin.tools:
        assert tool.toolset == "blood", f"{tool.name} has toolset {tool.toolset!r}"
        assert tool.emoji == "🩸"
    skills = [ext for ext in blood.plugin.extensions if type(ext).__name__ == "Skill"]
    assert len(skills) == 1 and skills[0].name == "blood", f"skills: {skills}"
    assert (_PKG_DIR / skills[0].path).is_file()
    commands = [ext for ext in blood.plugin.extensions if type(ext).__name__ == "SlashCommand"]
    assert len(commands) == 1 and commands[0].name == "blood", f"commands: {commands}"
    assert commands[0].argument_mode == "text"


def test_manifest_version_and_floor():
    text = (_PKG_DIR / "plugin.yaml").read_text(encoding="utf-8")
    assert "version: 0.8.0" in text
    assert 'requires_hermes: ">=1.1.0"' in text
    assert "name: bloodmes" in text


def test_schema_shapes():
    for tool in blood.plugin.tools:
        schema = tool.schema
        params = schema["parameters"]
        assert params["type"] == "object", f"{tool.name}: parameters not an object"
        assert isinstance(params.get("properties"), dict)
        assert isinstance(params.get("required"), list)
        for req in params["required"]:
            assert req in params["properties"], f"{tool.name}: required {req} missing from properties"
        assert tool.description.strip(), f"{tool.name} has no description"


def test_parse_test_summary():
    line = "ok listed=0 picked=2 executed=2 passed=1 failed=1 skipped=0 refused=0"
    s = blood.parse_test_summary("noise\n" + line + "\n", "")
    assert s["status"] == "ok" and s["passed"] == 1 and s["failed"] == 1
    s2 = blood.parse_test_summary("", "ok listed=1 picked=1 executed=1 passed=1 failed=0 skipped=0 refused=0 cached=1")
    assert s2["cached"] == 1
    assert blood.parse_test_summary("nothing here", "") is None


def test_find_blood_and_missing_setting():
    found = blood.find_blood()
    if found is None:
        print("  (skip) no local blood install")
        return
    assert Path(found).is_file()
    assert blood.find_blood(found) == found
    assert blood.find_blood("C:/does/not/exist/blood.exe") == found


def test_status_reports_version():
    with _host() as host:
        r = _call(host, "blood_status")
    if r.get("error") == "blood_not_found":
        print("  (skip) no local blood install")
        return
    assert r["ok"] is True
    assert "blood" in r["version"].lower()
    if os.name == "nt" and Path("C:/Program Files/LLVM/bin/clang.exe").is_file():
        assert r["clang"] and r["lld_link"], r
    assert "windows_sdk" in r and "msvc_crt" in r, r
    if os.name == "nt":
        assert r["windows_sdk"] is None or str(r["windows_sdk"]).split(".")[0].isdigit(), r


def test_parse_update_check():
    cur = blood.parse_update_check(0, "blood 0.0.25 is up to date\n")
    assert cur["state"] == "current" and cur["ok"] is True and cur["version"] == "0.0.25"
    assert cur["update_available"] is False
    new = blood.parse_update_check(1, "blood 0.0.26 is available (you have 0.0.25)\n")
    assert new["state"] == "update_available" and new["ok"] is True and new["update_available"] is True
    err = blood.parse_update_check(2, "", "blood: cannot check for updates while offline")
    assert err["state"] == "error" and err["ok"] is False and err["update_available"] is False


def test_error_paths():
    with _host() as host:
        r = _call(host, "blood_test", {"project": "C:/definitely/not/here"})
        assert r["ok"] is False and r["error"] == "project_not_found"
        r = _call(host, "blood_check", {"project": str(_PKG_DIR)})  # no package.blood here
        if r.get("error") != "blood_not_found":
            assert r["ok"] is False and r["error"] == "no_manifest"
        r = _call(host, "blood_pkg", {"action": "why"})
        if r.get("error") != "blood_not_found":
            assert r["ok"] is False and r["error"] == "missing_argument", r
        r = _call(host, "blood_toolchain", {"action": "install"})
        if r.get("error") != "blood_not_found":
            assert r["ok"] is False and r["error"] == "missing_argument", r
        # Invalid model arguments are refused before the tool runs.
        raised = False
        try:
            host.call_tool("blood_new", {})
        except Exception as exc:  # ArgumentError
            raised = "invalid arguments" in str(exc).lower() or "blood_new" in str(exc)
        assert raised, "blood_new with no path should be refused"


def test_integration_project():
    """Create a throwaway project with the real blood CLI and exercise every tool on it."""
    if blood.find_blood() is None:
        print("  (skip) no local blood install")
        return
    base = Path(tempfile.mkdtemp(prefix="blood_plugin_"))
    proj = base / "hello"
    try:
        with _host() as host:
            r = _call(host, "blood_new", {"path": str(proj)})
            assert r["ok"] is True, r
            assert (proj / "package.blood").is_file()
            assert "main.blood" in r["files"]

            r = _call(host, "blood_bench", {"project": str(proj)})
            assert r["ok"] is False and "hint" in r, r  # a fresh project has no bench_* functions

            r = _call(host, "blood_test", {"project": str(proj)})
            assert r["ok"] is True, r
            assert r["summary"] and r["summary"]["failed"] == 0 and r["summary"]["passed"] >= 1

            r = _call(host, "blood_test", {"project": str(proj), "list_only": True})
            assert r["ok"] is True, r
            assert "greets" in r["stdout"] and r["summary"]["listed"] >= 1

            r = _call(host, "blood_check", {"project": str(proj), "mode": "check"})
            assert r["ok"] is True, r
            r = _call(host, "blood_check", {"project": str(proj), "mode": "lint"})
            assert r["ok"] is True, r

            r = _call(host, "blood_inspect", {"action": "guide", "topic": "std"})
            assert r["ok"] is True and "std" in r["stdout"].lower()

            r = _call(host, "blood_run", {"project": str(proj)})
            assert r["ok"] is True, r
            assert r["stdout"].strip(), "blood run produced no stdout"

            r = _call(host, "blood_build", {"project": str(proj), "out": "hello.exe", "release": True})
            assert r["ok"] is True, r
            if os.name == "nt":
                assert r["artifact_exists"] is True

            # A failing test must surface as ok=False with failed=1.
            (proj / "probe_tests.blood").write_text(
                'test "always fails" {\n    let n: u64 = 1\n    assert n == 2\n}\n', encoding="utf-8"
            )
            r = _call(host, "blood_test", {"project": str(proj), "targets": ["probe_tests.blood"]})
            assert r["ok"] is False and r["summary"]["failed"] == 1, r
            assert r["attempts"] == 1 and r["failing_test"].endswith("always fails"), r
            assert "1 != 2" in r["last_error"] or "assert failed" in r["last_error"], r
            r = _call(host, "blood_test", {"project": str(proj), "targets": ["probe_tests.blood"], "max_attempts": 2})
            assert r["attempts"] == 2 and r.get("stop") is True and r["error"] == "retry_limit_reached", r
            # Fix the test: the blocked call below must NOT run it (it still reports the old failure).
            (proj / "probe_tests.blood").write_text(
                'test "always fails" {\n    let n: u64 = 1\n    assert n == 1\n}\n', encoding="utf-8"
            )
            r = _call(host, "blood_test", {"project": str(proj), "targets": ["probe_tests.blood"], "max_attempts": 2})
            assert r["ok"] is False and r.get("blocked") is True and r["attempts"] == 2, r
            r = _call(host, "blood_test", {"project": str(proj), "targets": ["probe_tests.blood"], "max_attempts": 2, "reset_attempts": True})
            assert r["ok"] is True and r["attempts"] == 0, r
            (proj / "probe_tests.blood").unlink()

            # Dependencies: a dry-run add resolves offline and edits nothing; why on a dep that is
            # not in package.lock reports ok=False with blood's own message.
            # A clean machine has never fetched Blood's package mirror, so the offline probe fails
            # with "Git mirror unavailable offline" until one online run populates it: retry the
            # dry-run without offline, and skip the probe when even that cannot reach the network.
            before = (proj / "package.blood").read_text(encoding="utf-8")
            r = _call(host, "blood_pkg", {"project": str(proj), "action": "add", "name": "csv",
                                          "dry_run": True, "offline": True})
            if not r["ok"] and "mirror unavailable offline" in (r["stdout"] + r["stderr"]).lower():
                print("  (note) package mirror not cached; retrying the dry-run without offline")
                r = _call(host, "blood_pkg", {"project": str(proj), "action": "add", "name": "csv",
                                              "dry_run": True})
                if not r["ok"]:
                    print("  (skip) pkg dry-run needs the network on a fresh machine: "
                          + (r["stdout"] + r["stderr"]).strip()[:120])
                    r = None
            if r is not None:
                assert r["ok"] is True and "csv" in r["stdout"], r
                assert (proj / "package.blood").read_text(encoding="utf-8") == before
            r = _call(host, "blood_pkg", {"project": str(proj), "action": "why", "name": "csv"})
            assert r["ok"] is False and "csv" in (r["stdout"] + r["stderr"]), r

            r = _call(host, "blood_toolchain", {"action": "list"})
            assert r["ok"] is True, r

            # Benchmarks: add a bench_* function and run it through the tool.
            (proj / "bench.blood").write_text(
                'namespace hello\n\n'
                'pub fn bench_inc(mut b: std.perf.Bencher) -> u64 {\n'
                '    let acc: u64 = 0\n'
                '    while b.step() {\n'
                '        acc = acc.wrapping_add(1)\n'
                '    }\n'
                '    acc\n'
                '}\n',
                encoding="utf-8",
            )
            r = _call(host, "blood_bench", {"project": str(proj), "filter": "inc",
                                            "samples": 2, "min_ms": 10})
            assert r["ok"] is True and "bench_inc" in r["stdout"], r
            r = _call(host, "blood_bench", {"project": str(proj), "filter": "inc",
                                            "samples": 2, "min_ms": 5, "json": True})
            assert r["ok"] is True, r
            rep = r.get("report") or {}
            assert rep.get("benchmarks") and rep["benchmarks"][0]["name"].endswith("bench_inc"), rep
            assert rep["benchmarks"][0]["median_ns_per_iter"] is not None, rep

            # Structured --json output for test / lint / profile.
            r = _call(host, "blood_test", {"project": str(proj), "json": True})
            assert r["ok"] is True and r["summary"]["passed"] >= 1, r
            rep = r["report"]
            assert rep["counts"]["passed"] >= 1, rep
            assert any("greets" in (t["name"] or "") for t in rep["tests"]), rep
            r = _call(host, "blood_check", {"project": str(proj), "mode": "lint", "json": True})
            assert r["ok"] is True and isinstance(r.get("report", {}).get("findings"), list), r
            r = _call(host, "blood_profile", {"project": str(proj), "entry": "hello.main", "json": True, "runs": 1})
            assert r["ok"] is True, r
            assert r["report"]["runs"] == 1, r["report"]

            # Fuzzing a property test: the tool switches to the VM engine on its own.
            (proj / "prop.blood").write_text(
                'namespace hello\n\ntest "prop even split" (seed: u64, mut random: std.Tape) {\n'
                '    let n = random.pick(100)\n    assert (n / 2) * 2 <= n\n}\n', encoding="utf-8")
            r = _call(host, "blood_test", {"project": str(proj), "targets": ["prop.blood"], "fuzz": "50"})
            assert r["ok"] is True and r["summary"]["passed"] >= 1, r
            (proj / "prop.blood").unlink()

            # Structured inspect output, cache prune, rewrite list, lint --dead, run --dev.
            r = _call(host, "blood_inspect", {"project": str(proj), "action": "map", "query": "main.blood", "json": True})
            assert r["ok"] is True and r["report"]["total"] >= 1, r
            names = [row["name"] for row in r["report"]["items"]]
            assert any(n.endswith("greet") for n in names), names
            r = _call(host, "blood_inspect", {"project": str(proj), "action": "show", "query": "hello.greet", "json": True})
            assert r["ok"] is True and r["report"]["name"].endswith("greet"), r
            assert "pub fn greet" in r["report"]["text"], r["report"]
            r = _call(host, "blood_inspect", {"action": "guide", "topic": "overview", "json": True})
            assert r["ok"] is True and r["report"]["text"].strip(), r

            r = _call(host, "blood_cache", {"action": "prune", "dry_run": True, "json": True})
            assert r["ok"] is True, r
            assert "entries" in r["report"] and "remaining_bytes" in r["report"], r["report"]

            r = _call(host, "blood_rewrite", {"action": "list"})
            assert r["ok"] is True and "namespace-semicolon" in r["passes"], r
            r = _call(host, "blood_rewrite", {"project": str(proj), "action": "preview", "pass_name": "namespace-semicolon"})
            if os.name == "nt":
                assert r["ok"] is False and "linux or macos" in (r["stdout"] + r["stderr"]).lower(), r
            else:
                assert r["ok"] is True and r["applied"] is False, r
            r = _call(host, "blood_rewrite", {"project": str(proj)})  # no selector
            assert r["ok"] is False and r["error"] == "missing_argument", r

            r = _call(host, "blood_check", {"project": str(proj), "mode": "lint", "dead": True})
            assert r["exit_code"] in (0, 1), r  # --dead is accepted; clean projects exit 0
            r = _call(host, "blood_run", {"project": str(proj), "dev": True})
            assert r["ok"] is True and r["stdout"].strip(), r
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_argv_shapes():
    """New tools build the exact argv a typed call should produce (no real blood run)."""
    if blood.find_blood() is None:
        print("  (skip) no local blood install")
        return
    base = Path(tempfile.mkdtemp(prefix="blood_plugin_argv_"))
    try:
        (base / "package.blood").write_text('Package {\n    name: "probe"\n}\n', encoding="utf-8")
        real = blood.run_blood
        calls: list[list[str]] = []

        def fake(binary, args, cwd, timeout):
            calls.append(list(args))
            return {"ok": True, "exit_code": 0, "stdout": "", "stderr": "", "timeout": False}

        blood.run_blood = fake
        try:
            with _host() as host:
                _call(host, "blood_pkg", {
                    "project": str(base), "action": "add", "name": "github:owner/repo",
                    "tag": "v1.0.0", "test": True, "caps": ["Fs", "Net"], "allow_ffi": True,
                    "allow_callbacks": ["cb"], "dep_name": "x", "dry_run": True, "offline": True,
                })
                _call(host, "blood_pkg", {"project": str(base), "action": "lock"})
                _call(host, "blood_toolchain", {"action": "list"})
                _call(host, "blood_toolchain", {"action": "use", "version": "0.0.25", "project": str(base)})
                _call(host, "blood_bench", {"project": str(base), "filter": "inc", "samples": 4,
                                            "warmup_ms": 5, "min_ms": 10, "hw": True,
                                            "compare": "base", "save": "run2"})
                upd = _call(host, "blood_update_check")
        finally:
            blood.run_blood = real

        add = calls[0]
        assert add[:3] == ["pkg", "add", "github:owner/repo"], add
        assert "--test" in add and "--name" in add and "x" in add
        assert "--tag" in add and "v1.0.0" in add
        assert add.count("--caps") == 2 and "Fs" in add and "Net" in add
        assert "--allow-ffi" in add and "--allow-callback" in add and "cb" in add
        assert "--dry-run" in add and "--offline" in add
        assert calls[1] == ["pkg", "lock"]
        assert calls[2] == ["toolchain", "list"]
        assert calls[3] == ["toolchain", "use", "0.0.25"]
        bench = calls[4]
        assert bench[0] == "bench" and bench[bench.index("-k") + 1] == "inc"
        for flag in ("--samples", "--warmup-ms", "--min-ms", "--hw", "--compare", "--save"):
            assert flag in bench, (flag, bench)
        assert calls[5] == ["update", "--check"]
        assert upd["state"] == "current" and upd["ok"] is True
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_pkg_mirror_offline_hint():
    """The Git-mirror-offline message gets a hint telling the agent to retry without offline."""
    if blood.find_blood() is None:
        print("  (skip) no local blood install")
        return
    base = Path(tempfile.mkdtemp(prefix="blood_plugin_mirror_"))
    try:
        (base / "package.blood").write_text('Package {\n    name: "probe"\n}\n', encoding="utf-8")
        real = blood.run_blood
        blood.run_blood = lambda binary, args, cwd, timeout: {
            "ok": True,
            "exit_code": 1,
            "stdout": "",
            "stderr": "pkg: Git mirror unavailable offline for https://github.com/anomalyco/blood.git\n",
            "timeout": False,
        }
        try:
            with _host() as host:
                r = _call(host, "blood_pkg", {"project": str(base), "action": "add", "name": "csv",
                                              "dry_run": True, "offline": True})
        finally:
            blood.run_blood = real
        assert r["ok"] is False and r["exit_code"] == 1, r
        assert "hint" in r and "offline=false" in r["hint"], r
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_update_check_states():
    if blood.find_blood() is None:
        print("  (skip) no local blood install")
        return
    real = blood.run_blood
    replies = [
        {"ok": True, "exit_code": 1, "stdout": "blood 0.0.26 is available\n", "stderr": "", "timeout": False},
        {"ok": True, "exit_code": 2, "stdout": "", "stderr": "offline", "timeout": False},
    ]
    try:
        for reply, state, ok in zip(replies, ("update_available", "error"), (True, False)):
            blood.run_blood = lambda binary, args, cwd, timeout, r=reply: dict(r)
            with _host() as host:
                r = _call(host, "blood_update_check")
            assert r["state"] == state and r["ok"] is ok, r
    finally:
        blood.run_blood = real


def test_parse_json_reports():
    sample_test = {
        "ok": True, "listed": 0, "picked": 2, "executed": 2, "passed": 1, "failed": 1,
        "skipped": 0, "refused": 0, "cached": 0, "exit_code": 0,
        "choices": [
            {"name": "a", "engine": "vm", "cases": 50, "cached": False, "tier": "RunDependent",
             "refusal": "", "observation": {"stop": "Complete"}},
            {"name": "b", "engine": "native", "cases": 1, "cached": True, "tier": "Direct",
             "refusal": "host", "observation": {}},
        ],
        "refusals": [{"name": "b", "reason": "host"}],
    }
    parsed = blood._parse_json_text("noise line\n" + json.dumps(sample_test) + "\n")
    assert parsed and parsed["picked"] == 2
    rep = blood.parse_test_report(parsed)
    assert rep["counts"]["passed"] == 1 and rep["tests_total"] == 2
    assert rep["tests"][0]["name"] == "a" and rep["tests"][0]["stop"] == "Complete"
    assert rep["tests"][1]["refusal"] == "host" and rep["tests"][1]["cached"] is True
    assert rep["refusals"] == [{"name": "b", "reason": "host"}]
    lint = {"schema_version": 1, "count": 1, "errors": 0, "warnings": 1, "advice": 0, "findings": [
        {"rule": "silent_catch", "severity": "warning", "tier": "correctness", "def_name": "f",
         "span": {"file": "a.blood", "line": 10}, "message": "m", "fixable": False}]}
    lr = blood.parse_lint_report(lint)
    assert lr["count"] == 1 and lr["findings"][0]["rule"] == "silent_catch" and lr["findings"][0]["line"] == 10
    bench = {"ok": True, "benchmarks": [{
        "name": "b.bench_inc", "stats": {"median_ns_per_iter": 0.5, "p95_ns_per_iter": 0.6, "allocs_per_iter": 0.0},
        "peak_rss_bytes": 1024, "checksum": 7}]}
    br = blood.parse_bench_report(bench)
    assert br["benchmarks"][0]["median_ns_per_iter"] == 0.5 and br["benchmarks"][0]["checksum"] == 7
    prof = {"ok": True, "schema": "blood.profile.v1", "exit_code": 0, "failure": None, "note": None,
            "summary": {"runs": 6}, "findings": [{"kind": "LoopTrap"}], "hot": []}
    pr = blood.parse_profile_report(prof)
    assert pr["runs"] == 6 and pr["findings_total"] == 1 and pr["ok"] is True
    assert blood._parse_json_text("no json here") is None
    cp = blood.parse_cache_prune("ok: cache prune (dry-run): would remove 3 entries, freeing 1.5 GiB (4.9 GiB remaining; 32 B unmanaged)\n")
    assert cp["entries"] == 3 and cp["freed"] == "1.5 GiB" and cp["remaining"] == "4.9 GiB", cp
    assert blood.parse_cache_prune("nothing") == {}
    assert blood._parse_json_value('[{"name": "a"}, {"name": "b"}]') == [{"name": "a"}, {"name": "b"}]


def test_extended_argv_shapes():
    """blood_test / blood_build / blood_check / blood_bench / blood_profile build the exact argv."""
    if blood.find_blood() is None:
        print("  (skip) no local blood install")
        return
    base = Path(tempfile.mkdtemp(prefix="blood_plugin_argv2_"))
    try:
        (base / "package.blood").write_text('Package {\n    name: "probe"\n}\n', encoding="utf-8")
        real = blood.run_blood
        calls: list[list[str]] = []

        def fake(binary, args, cwd, timeout):
            calls.append(list(args))
            return {"ok": True, "exit_code": 0, "stdout": "", "stderr": "", "timeout": False}

        blood.run_blood = fake
        try:
            with _host() as host:
                _call(host, "blood_test", {
                    "project": str(base), "targets": ["t.blood"], "fuzz": "2s", "fail_fast": True,
                    "show_output": True, "slowest": 3, "exact": True, "json": True,
                })
                r = _call(host, "blood_test", {"project": str(base), "fuzz": "2s", "engine": "native"})
                _call(host, "blood_test", {"project": str(base), "replay": "bt1_x", "trace": True})
                _call(host, "blood_check", {"project": str(base), "mode": "lint", "json": True})
                _call(host, "blood_build", {
                    "project": str(base), "entry": "p.main", "opt": "3", "lto": "thin",
                    "sanitizer": "asan", "symbols": True, "emit_header": "p.h",
                    "emit": "cdylib", "out": "p.dll",
                })
                _call(host, "blood_bench", {"project": str(base), "json": True, "filter": "inc"})
                _call(host, "blood_profile", {
                    "project": str(base), "entry": "p.main", "release": True, "limit": 4,
                    "runs": 2, "warmup": 1, "json": True, "alloc": True, "callers": "src",
                    "save": "before", "compare": "before", "against": "python3 base.py", "fn": "parse",
                    "threads": "1,2", "prove": True, "heap_live": True, "no_checksum": True,
                    "allow_exit": "0,3", "bytes": 1024, "target": "x86_64-linux-gnu", "args": ["--n", "7"],
                })
                _call(host, "blood_test", {
                    "project": str(base), "tag": ["fast", "net"], "skip_tag": ["slow"], "trials": 50,
                    "timeout": "30", "update": True, "last": True, "failed": True, "guard": "underflow",
                    "sanitizer": "ubsan", "dev": True,
                })
                _call(host, "blood_check", {"project": str(base), "mode": "lint", "dead": True, "entry": ["p.main"]})
                _call(host, "blood_build", {"project": str(base), "entry": "p.main", "pgo": "generate=prof", "rt_prefix": "p"})
                _call(host, "blood_run", {"project": str(base), "dev": True})
                _call(host, "blood_inspect", {"project": str(base), "action": "map", "query": "main.blood", "json": True})
                _call(host, "blood_inspect", {"project": str(base), "action": "show", "query": "p.main", "json": True})
                _call(host, "blood_inspect", {"action": "guide", "topic": "std", "json": True})
                _call(host, "blood_rewrite", {"project": str(base), "action": "preview", "to_version": "0.0.25",
                                              "from_version": "0.0.24", "allow_dirty": True, "dirs": ["src"]})
                _call(host, "blood_rewrite", {"project": str(base), "action": "apply", "rules": "rules.blood"})
                _call(host, "blood_cache", {"action": "prune", "max_gb": 2, "dry_run": True, "json": True})
        finally:
            blood.run_blood = real

        assert r["ok"] is False and r["error"] == "bad_argument", r
        fuzz_argv = calls[0]
        assert fuzz_argv[:2] == ["test", "t.blood"], fuzz_argv
        assert fuzz_argv[fuzz_argv.index("--engine") + 1] == "vm", fuzz_argv
        for flag in ("--fuzz", "-x", "--show-output", "--slowest", "--exact", "--json"):
            assert flag in fuzz_argv, (flag, fuzz_argv)
        assert fuzz_argv[fuzz_argv.index("--fuzz") + 1] == "2s"
        assert fuzz_argv[fuzz_argv.index("--slowest") + 1] == "3"
        replay_argv = calls[1]
        assert "--trace" in replay_argv and "--replay" in replay_argv and "bt1_x" in replay_argv, replay_argv
        assert replay_argv[replay_argv.index("--engine") + 1] == "vm", replay_argv
        assert calls[2][0] == "lint" and "--json" in calls[2], calls[2]
        build_argv = calls[3]
        for flag in ("--opt", "--lto", "--asan", "--symbols", "--emit-header", "--emit", "-o"):
            assert flag in build_argv, (flag, build_argv)
        assert build_argv[build_argv.index("--opt") + 1] == "3"
        assert build_argv[build_argv.index("--emit-header") + 1] == "p.h"
        assert calls[4][0] == "bench" and "--json" in calls[4] and "inc" in calls[4], calls[4]
        prof_argv = calls[5]
        assert prof_argv[:2] == ["profile", "p.main"], prof_argv
        for flag in ("--release", "--limit", "--runs", "--warmup", "--json", "--alloc", "--callers",
                     "--save", "--compare", "--against", "--fn", "--threads", "--prove", "--heap-live",
                     "--no-checksum", "--allow-exit", "--bytes", "--target"):
            assert flag in prof_argv, (flag, prof_argv)
        assert prof_argv[prof_argv.index("--bytes") + 1] == "1024", prof_argv
        assert prof_argv[prof_argv.index("--") + 1:] == ["--n", "7"], prof_argv
        assert prof_argv.index("--json") < prof_argv.index("--"), prof_argv
        extra_test = calls[6]
        assert extra_test[:1] == ["test"], extra_test
        for flag in ("--tag", "--skip-tag", "--trials", "--timeout", "--update", "--last", "--failed",
                     "--guard=underflow", "--ubsan", "--dev"):
            assert flag in extra_test, (flag, extra_test)
        assert extra_test.count("--tag") == 2 and "fast" in extra_test and "net" in extra_test
        dead_argv = calls[7]
        assert "--dead" in dead_argv and "--entry" in dead_argv and "p.main" in dead_argv, dead_argv
        pgo_argv = calls[8]
        assert "--pgo" in pgo_argv and "generate=prof" in pgo_argv and "--rt-prefix" in pgo_argv and "p" in pgo_argv
        assert calls[9] == ["run", "--dev"], calls[9]
        assert "--json" in calls[10] and calls[10][0] == "map", calls[10]
        assert "--json" in calls[11] and calls[11][0] == "show", calls[11]
        assert calls[12] == ["guide", "std", "--json"], calls[12]
        rw = calls[13]
        assert rw[0] == "rewrite" and "--to" in rw and "0.0.25" in rw and "--from" in rw and "--allow-dirty" in rw, rw
        assert "--apply" not in rw and "--in" in rw and "src" in rw, rw
        rw_apply = calls[14]
        assert "--apply" in rw_apply and "rules.blood" in rw_apply, rw_apply
        cache_argv = calls[15]
        assert cache_argv == ["cache", "prune", "--max-gb", "2", "--dry-run", "--json"], cache_argv
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_slash_command():
    """`/blood` works through the SDK's run_command: help, status, test, new, passthrough."""
    if blood.find_blood() is None:
        print("  (skip) no local blood install")
        return
    base = Path(tempfile.mkdtemp(prefix="blood_plugin_slash_"))
    proj = base / "hello"
    prev = os.getcwd()
    try:
        with _host() as host:
            help_text = host.run_command("blood", "")
            assert isinstance(help_text, str) and help_text.startswith("BLOODMES"), help_text[:80]
            for needle in ("/blood test", "/blood check", "/blood build", "/blood help"):
                assert needle in help_text, needle
            assert host.run_command("blood", "help") == help_text
            st = host.run_command("blood", "status")
            installed = blood.run_blood(blood.find_blood(), ["--version"], None, 60)
            assert "version:" in st and installed["stdout"].strip() in st, st
            assert "clang:" in st and "windows_sdk:" in st, st

            assert host.call_tool("blood_new", {"path": str(proj)})["ok"] is True
            os.chdir(proj)
            out = host.run_command("blood", "test")
            assert out.startswith("blood test ok:"), out[:200]
            assert "passed=" in out and "failed=0" in out, out[:200]
            out = host.run_command("blood", "test -k greets")
            assert "blood test ok:" in out and "picked=1" in out, out[:200]
            out = host.run_command("blood", "check")
            assert "exit 0" in out, out[:200]
            out = host.run_command("blood", "guide overview")
            assert "exit 0" in out and "blood" in out.lower(), out[:200]
            out = host.run_command("blood", "nonsense-verb")
            assert "-> exit" in out and "exit 0" not in out, out[:200]

            other = base / "second"
            out = host.run_command("blood", f'new "{other}"')
            assert (other / "package.blood").is_file(), out[:200]
    finally:
        os.chdir(prev)
        shutil.rmtree(base, ignore_errors=True)


def test_slash_timeout_uses_the_tools_rule():
    """`/blood <verb>` honours timeout_seconds and the 1800 s clamp, like the blood_* tools."""
    if blood.find_blood() is None:
        print("  (skip) no local blood install")
        return
    real = blood.run_blood
    seen: list[int] = []

    def fake(binary, args, cwd, timeout):
        seen.append(timeout)
        return {"ok": True, "exit_code": 0, "stdout": "", "stderr": "", "timeout": False}

    blood.run_blood = fake
    try:
        with _host({"timeout_seconds": 1200}) as host:
            host.run_command("blood", "check")
        with _host({"timeout_seconds": 99999}) as host:
            host.run_command("blood", "check")
        with _host() as host:
            host.run_command("blood", "check")
    finally:
        blood.run_blood = real
    assert seen == [1200, 1800, 300], f"got {seen}, expected [1200, 1800, 300]"


def test_retry_limit_reached():
    """Three consecutive failures block further runs; the message names the test, error and count."""
    if blood.find_blood() is None:
        print("  (skip) no local blood install")
        return
    proj = _pkg_dir()
    calls: list[list[str]] = []
    real = blood.run_blood
    fake = _fake_test_fail()
    blood.run_blood = lambda b, a, c, t: (calls.append(list(a)), dict(fake))[1]
    try:
        with _host() as host:
            r1 = _call(host, "blood_test", {"project": str(proj)})
            assert r1["ok"] is False and r1["attempts"] == 1 and r1["attempts_left"] == 2, r1
            assert r1.get("stop") is None and "stop" not in r1, r1
            assert r1["failing_test"] == "hello.flaky" and "assert failed" in r1["last_error"], r1
            r2 = _call(host, "blood_test", {"project": str(proj)})
            assert r2["attempts"] == 2 and r2.get("stop") is None, r2
            r3 = _call(host, "blood_test", {"project": str(proj)})
            assert r3["ok"] is False and r3["attempts"] == 3 and r3["attempts_left"] == 0, r3
            assert r3.get("stop") is True and r3["error"] == "retry_limit_reached", r3
            assert "STOP" in r3["message"] and "hello.flaky" in r3["message"] and "1 != 2" in r3["message"], r3
            runs_before = len(calls)
            r4 = _call(host, "blood_test", {"project": str(proj)})
            assert r4["ok"] is False and r4.get("blocked") is True, r4
            assert r4["error"] == "retry_limit_reached", r4
            assert len(calls) == runs_before, "blood test must not run again once the limit is reached"
            for key in ("message", "failing_test", "last_error", "attempts", "max_attempts"):
                assert r4.get(key) not in (None, ""), (key, r4)
            assert r4["attempts"] == 3 and r4["max_attempts"] == 3, r4
            assert "hello.flaky" in r4["message"] and "1 != 2" in r4["message"] and "3/3" in r4["message"], r4["message"]
            assert "reset_attempts" in r4["message"] and "stop" in r4["message"].lower(), r4["message"]

            # A different selection keeps its own counter.
            r_other = _call(host, "blood_test", {"project": str(proj), "filter": "other"})
            assert r_other["attempts"] == 1 and r_other.get("blocked") is None, r_other

            # max_attempts is honoured when passed (1 stops on the first failure).
            r_one = _call(host, "blood_test", {"project": str(proj), "targets": ["probe.blood"], "max_attempts": 1})
            assert r_one["attempts"] == 1 and r_one.get("stop") is True and r_one["max_attempts"] == 1, r_one
            r_block = _call(host, "blood_test", {"project": str(proj), "targets": ["probe.blood"], "max_attempts": 1})
            assert r_block.get("blocked") is True, r_block
    finally:
        blood.run_blood = real
        shutil.rmtree(proj.parent, ignore_errors=True)


def test_retry_resets_after_pass():
    """A passing run clears the consecutive-failure count for that selection."""
    if blood.find_blood() is None:
        print("  (skip) no local blood install")
        return
    proj = _pkg_dir()
    real = blood.run_blood
    state = {"pass": False}
    blood.run_blood = lambda b, a, c, t: _fake_test_pass() if state["pass"] else _fake_test_fail()
    try:
        with _host() as host:
            assert _call(host, "blood_test", {"project": str(proj)})["attempts"] == 1
            assert _call(host, "blood_test", {"project": str(proj)})["attempts"] == 2
            state["pass"] = True
            r = _call(host, "blood_test", {"project": str(proj)})
            assert r["ok"] is True and r["attempts"] == 0, r
            state["pass"] = False
            r = _call(host, "blood_test", {"project": str(proj)})
            assert r["ok"] is False and r["attempts"] == 1 and r.get("stop") is None, r
            assert r["attempts_left"] == 2, r
    finally:
        blood.run_blood = real
        shutil.rmtree(proj.parent, ignore_errors=True)


def test_retry_manual_reset():
    """reset_attempts=true and /blood reset both clear the counter and allow another run."""
    if blood.find_blood() is None:
        print("  (skip) no local blood install")
        return
    proj = _pkg_dir()
    calls: list[list[str]] = []
    real = blood.run_blood
    fake = _fake_test_fail()
    blood.run_blood = lambda b, a, c, t: (calls.append(list(a)), dict(fake))[1]
    prev = os.getcwd()
    try:
        with _host() as host:
            for _ in range(3):
                _call(host, "blood_test", {"project": str(proj)})
            assert _call(host, "blood_test", {"project": str(proj)}).get("blocked") is True

            # 1) tool parameter
            runs_before = len(calls)
            r = _call(host, "blood_test", {"project": str(proj), "reset_attempts": True})
            assert len(calls) == runs_before + 1, "reset_attempts should allow the run again"
            assert r["ok"] is False and r["attempts"] == 1 and r.get("blocked") is None, r

            # reach the limit again, then 2) slash command reset
            for _ in range(2):
                _call(host, "blood_test", {"project": str(proj)})
            assert _call(host, "blood_test", {"project": str(proj)}).get("blocked") is True
            os.chdir(proj)
            reply = host.run_command("blood", "reset")
            assert isinstance(reply, str) and "cleared 1 retry counter" in reply, reply
            r = _call(host, "blood_test", {"project": str(proj)})
            assert r["ok"] is False and r["attempts"] == 1 and r.get("blocked") is None, r

            # /blood reset all clears everything
            reply = host.run_command("blood", "reset all")
            assert "cleared 1 retry counter(s) for all projects" in reply, reply
            # the counter is gone: a failing run starts again at attempt 1
            r = _call(host, "blood_test", {"project": str(proj)})
            assert r["attempts"] == 1 and r.get("blocked") is None, r
    finally:
        os.chdir(prev)
        blood.run_blood = real
        shutil.rmtree(proj.parent, ignore_errors=True)


def test_retry_setup_errors_not_counted():
    """Timeouts, missing compiler/offline-mirror errors and a missing blood binary never count."""
    if blood.find_blood() is None:
        print("  (skip) no local blood install")
        return
    proj = _pkg_dir()
    real_run = blood.run_blood
    real_find = blood.find_blood
    scripted: list[str] = []

    def runner(binary, args, cwd, timeout):
        mode = scripted.pop(0) if scripted else "fail"
        if mode == "notok":
            return {"ok": False, "error": "timeout", "message": "blood test did not finish within 1s",
                    "exit_code": None, "stdout": "", "stderr": "", "timeout": True}
        if mode == "nosummary":
            return {"ok": True, "exit_code": 1, "timeout": False, "stdout": "",
                    "stderr": "could not start clang.exe: clang missing\nGit mirror unavailable offline\n"}
        return dict(_fake_test_fail())

    blood.run_blood = runner
    try:
        with _host() as host:
            scripted[:] = ["notok"] * 4
            for _ in range(4):
                r = _call(host, "blood_test", {"project": str(proj)})
                assert r["ok"] is False and r["error"] == "timeout" and "attempts" not in r, r

            scripted[:] = ["nosummary"] * 4
            for _ in range(4):
                r = _call(host, "blood_test", {"project": str(proj)})
                assert r["ok"] is False and "attempts" not in r and r.get("blocked") is None, r

            blood.find_blood = lambda configured="": None
            for _ in range(4):
                r = _call(host, "blood_test", {"project": str(proj)})
                assert r["ok"] is False and r["error"] == "blood_not_found" and "attempts" not in r, r
            blood.find_blood = real_find

            # None of the setup errors above counted: the first real failure is attempt 1.
            scripted[:] = ["fail"]
            r = _call(host, "blood_test", {"project": str(proj)})
            assert r["ok"] is False and r["attempts"] == 1 and r["attempts_left"] == 2, r
    finally:
        blood.find_blood = real_find
        blood.run_blood = real_run
        shutil.rmtree(proj.parent, ignore_errors=True)


def test_pkg_search_and_load_argv():
    """`blood pkg search` needs no project and splits the query into words; `blood load` gets `.`."""
    if blood.find_blood() is None:
        print("  (skip) no local blood install")
        return
    base = _pkg_dir("blood_plugin_load_")
    real = blood.run_blood
    calls: list[list[str]] = []

    def fake(binary, args, cwd, timeout):
        calls.append(list(args))
        return {"ok": True, "exit_code": 0, "stdout": "", "stderr": "", "timeout": False}

    blood.run_blood = fake
    try:
        with _host() as host:
            _call(host, "blood_pkg", {"action": "search", "name": "csv yaml"})
            _call(host, "blood_pkg", {"action": "search"})
            _call(host, "blood_load", {"project": str(base)})
            _call(host, "blood_load", {"project": str(base), "stage_only": True})
    finally:
        blood.run_blood = real
        shutil.rmtree(base.parent, ignore_errors=True)
    assert calls[0] == ["pkg", "search", "csv", "yaml"], calls[0]
    assert calls[1] == ["pkg", "search"], calls[1]
    assert calls[2] == ["load", "."], calls[2]
    assert calls[3] == ["load", "--stage-only", "."], calls[3]


def test_prune_attempts_drops_only_dead_and_old_counters():
    """A counter for a deleted project goes once it is old; a fresh one and live paths stay."""
    gone = str(Path(tempfile.mkdtemp(prefix="blood_plugin_gone_")) / "deleted")
    alive = tempfile.mkdtemp(prefix="blood_plugin_alive_")
    old = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - 90 * 86400))
    fresh = time.strftime("%Y-%m-%dT%H:%M:%S")
    data = {
        "dead-old": {"project": gone, "updated": old, "attempts": 3},
        "dead-fresh": {"project": gone, "updated": fresh, "attempts": 2},
        "alive-old": {"project": alive, "updated": old, "attempts": 1},
    }
    try:
        kept = blood._prune_attempts(data)
    finally:
        shutil.rmtree(alive, ignore_errors=True)
    assert set(kept) == {"dead-fresh", "alive-old"}, kept


def test_status_honours_blood_cc():
    """blood_status reports the Clang BLOOD_CC points at, not only whatever PATH holds."""
    if blood.find_blood() is None:
        print("  (skip) no local blood install")
        return
    prev = os.environ.get("BLOOD_CC")
    os.environ["BLOOD_CC"] = blood.find_blood()  # any existing file stands in for a compiler
    try:
        with _host() as host:
            r = _call(host, "blood_status", {})
    finally:
        if prev is None:
            os.environ.pop("BLOOD_CC", None)
        else:
            os.environ["BLOOD_CC"] = prev
    assert r["clang"] == blood.find_blood(), r


def _main() -> int:
    funcs = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failures = 0
    for fn in funcs:
        try:
            fn()
            print(f"ok   {fn.__name__}")
        except AssertionError as exc:
            failures += 1
            print(f"FAIL {fn.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"FAIL {fn.__name__}: {type(exc).__name__}: {exc}")
    print(f"{len(funcs) - failures}/{len(funcs)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(_main())

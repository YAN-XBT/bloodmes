"""BLOODMES — drive the Blood language toolchain (blood-lang.org) from Hermes Agent.

Fourteen tools over the local `blood` executable, declared with the Hermes Python SDK:

  blood_status        where blood is, its version, Clang / lld-link, Windows SDK and MSVC CRT
  blood_new           create a new Blood project (`blood new`, --lib, --workspace)
  blood_test          run `blood test`; parsed counts, fuzz/seeds/replay/trace, JSON report
  blood_check         `blood check` or `blood lint` (--fix, --dry-run, --dead, JSON report)
  blood_build         `blood build` an entry (emit kinds, opt/lto/sanitizer/pgo, headers)
  blood_run           `blood run` an entry with arguments
  blood_inspect       `blood show`, `blood map` and `blood guide` (text or JSON report)
  blood_load          `blood load [--stage-only]` — bind a checkout to the compiler store
  blood_pkg           `blood pkg add|remove|update|lock|fetch|why|info|search` (dependencies)
  blood_bench         `blood bench` — run the project's `bench_*` functions (table or JSON)
  blood_profile       `blood profile` — runtime/compiler diagnosis of an entry (runs, findings)
  blood_rewrite       `blood rewrite` — list passes, preview or apply version-upgrade rewrites
  blood_cache         `blood cache prune` — report or delete compiler cache entries
  blood_update_check  `blood update --check` — is a newer compiler out?
  blood_toolchain     `blood toolchain list|use|install|default` — list or pin compiler versions

`blood_test` counts consecutive failed runs per project and test selection: after `max_attempts`
(default 3) it stops running the tests and returns `error: "retry_limit_reached"` with the failing
test, its last error and the attempt count — reset with `reset_attempts: true` or `/blood reset`.

Every command runs as an argv list (no shell) in the resolved project directory, with the blood
binary's own directory prepended to PATH so a freshly installed compiler works even when the host
process inherited an older PATH. The plugin's own code makes no network calls; `blood_update_check`,
`blood_pkg` (add / update / lock / fetch) and `blood_toolchain install|default` ask the blood binary
to reach the network, which is what those tools exist for. Pass offline=true to forbid it.

Ships the official Blood skill (skills/blood/SKILL.md + references) as `bloodmes:blood`, and a
`/blood` slash command so the compiler also works when tools are hidden:
`/blood` (status), `/blood test -k x`, `/blood check`, `/blood build ...`, `/blood <any blood args>`.

"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Literal, Optional

from pydantic import Field

from hermes_sdk import CommandContext, Plugin, ToolCall, ToolParams

PLUGIN_NAME = "bloodmes"
TOOLSET = "blood"

plugin = Plugin()
plugin.skill("blood", "skills/blood/SKILL.md", "Write, test and ship Blood code, or work on the Blood compiler.")

MAX_TIMEOUT = 1800
DEFAULT_TIMEOUT = 300
OUTPUT_LIMIT = 12000


# ---------------------------------------------------------------- helpers


def _setting(ctx: ToolCall, key: str, default: Any = None) -> Any:
    """One key of plugins.entries.bloodmes.settings (never the whole dict)."""
    try:
        value = ctx.services.settings.get(key, default)
    except Exception:
        return default
    return default if value is None else value


def _clip(text: str, limit: int = OUTPUT_LIMIT) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    head = limit // 3
    tail = limit - head
    return text[:head] + "\n... [truncated] ...\n" + text[-tail:], True


def _candidate_paths() -> list[Path]:
    """Standard install locations for the blood executable."""
    out: list[Path] = []
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        profile = os.environ.get("USERPROFILE")
        if local:
            out.append(Path(local) / "Programs" / "Blood" / "bin" / "blood.exe")
        if profile:
            out.append(Path(profile) / ".blood" / "bin" / "blood.exe")
            out.append(Path(profile) / ".local" / "blood" / "blood.exe")
        # The user PATH in the registry knows where a fresh installer put it, even when this
        # process' own PATH predates the install.
        try:
            import winreg  # type: ignore

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
                raw, _ = winreg.QueryValueEx(key, "Path")
            for part in str(raw).split(";"):
                part = os.path.expandvars(part.strip().strip('"'))
                if part:
                    out.append(Path(part) / "blood.exe")
        except Exception:
            pass
    else:
        out.append(Path.home() / ".blood" / "bin" / "blood")
        out.append(Path.home() / ".local" / "blood" / "blood")
    return out


def _clang_path() -> str | None:
    """Clang the way Blood finds it: `BLOOD_CC` first, then PATH and the usual install dirs."""
    override = (os.environ.get("BLOOD_CC") or "").strip()
    if override and (Path(override).is_file() or shutil.which(override)):
        return override
    return _which_tool("clang")


def _which_tool(name: str) -> str | None:
    """shutil.which, then LLVM's and the Blood install's own bin dirs (a process PATH may predate them)."""
    found = shutil.which(name) or shutil.which(name + ".exe")
    if found:
        return found
    dirs: list[Path] = []
    if sys.platform == "win32":
        for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
            if base:
                dirs.append(Path(base) / "LLVM" / "bin")
    dirs += [p.parent for p in _candidate_paths()]
    for d in dirs:
        try:
            cand = d / name
            if cand.is_file():
                return str(cand)
            if sys.platform == "win32" and (d / (name + ".exe")).is_file():
                return str(d / (name + ".exe"))
        except OSError:
            continue
    return None


def find_blood(configured: str = "") -> str | None:
    """Resolve the blood executable: explicit setting, PATH, then standard install dirs."""
    configured = (configured or "").strip().strip('"')
    if configured:
        p = Path(os.path.expandvars(os.path.expanduser(configured)))
        if p.is_file():
            return str(p)
    found = shutil.which("blood")
    if found:
        return found
    for cand in _candidate_paths():
        try:
            if cand.is_file():
                return str(cand)
        except OSError:
            continue
    return None


def _env_with(path: str) -> dict[str, str]:
    env = dict(os.environ)
    bin_dir = str(Path(path).parent)
    current = env.get("PATH") or env.get("Path") or ""
    env["PATH"] = bin_dir + os.pathsep + current
    if sys.platform == "win32":
        env["Path"] = env["PATH"]
    return env


def _to_text(data: Any) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return str(data)


def run_blood(
    blood: str,
    args: list[str],
    cwd: Path | None,
    timeout: int,
) -> dict[str, Any]:
    """Run `blood <args>` and return the raw result; never raises."""
    argv = [blood, *args]
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd) if cwd else None,
            env=_env_with(blood),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return {
            "ok": True,
            "exit_code": proc.returncode,
            "stdout": proc.stdout or "",
            "stderr": proc.stderr or "",
            "timeout": False,
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "ok": False,
            "error": "timeout",
            "exit_code": None,
            "stdout": _to_text(exc.stdout),
            "stderr": _to_text(exc.stderr),
            "timeout": True,
            "message": f"blood {' '.join(args[:2])} did not finish within {timeout}s",
        }
    except FileNotFoundError:
        return {
            "ok": False,
            "error": "blood_not_found",
            "exit_code": None,
            "stdout": "",
            "stderr": "",
            "timeout": False,
            "message": f"cannot execute {blood}",
        }
    except OSError as exc:
        return {
            "ok": False,
            "error": "os_error",
            "exit_code": None,
            "stdout": "",
            "stderr": "",
            "timeout": False,
            "message": str(exc),
        }


def _project_from(start: str | Path | None) -> Path | None:
    """Nearest directory at or above `start` holding a package.blood (or workspace.blood)."""
    if not start:
        return None
    p = Path(os.path.expandvars(os.path.expanduser(str(start))))
    try:
        p = p.resolve()
    except OSError:
        pass
    if p.is_file():
        p = p.parent
    for _ in range(0, 8):
        if (p / "package.blood").is_file() or (p / "workspace.blood").is_file():
            return p
        if p.parent == p:
            break
        p = p.parent
    return None


def _err(error: str, message: str, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"ok": False, "error": error, "message": message}
    payload.update(extra)
    return payload


def _resolve_cwd(args: dict[str, Any], require_project: bool = True) -> tuple[Path | None, dict[str, Any] | None]:
    """Return (cwd, error_payload). Explicit `project` wins; otherwise walk up from the host cwd."""
    explicit = args.get("project")
    if explicit:
        p = Path(os.path.expandvars(os.path.expanduser(str(explicit))))
        if not p.exists():
            return None, _err("project_not_found", f"no such path: {p}")
        if p.is_file():
            p = p.parent
        proj = _project_from(p)
        if proj is None:
            if require_project:
                return None, _err("no_manifest", f"{p} has no package.blood or workspace.blood")
            return p.resolve(), None
        return proj, None
    proj = _project_from(os.getcwd())
    if proj is None:
        if require_project:
            return None, _err(
                "no_project",
                "no Blood project here. Pass `project` (a directory containing package.blood) "
                "or create one with blood_new.",
            )
        return Path.cwd(), None
    return proj, None


def _timeout(args: dict[str, Any], ctx: ToolCall, default: int | None = None) -> int:
    raw = args.get("timeout_seconds")
    fallback = DEFAULT_TIMEOUT if default is None else default
    if raw is None:
        raw = _setting(ctx, "timeout_seconds", fallback)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = fallback
    return max(1, min(value, MAX_TIMEOUT))


def _failure(raw: dict[str, Any]) -> dict[str, Any]:
    """Turn a failed run_blood() dict into the tool's error payload."""
    out, _ = _clip(raw.get("stdout", ""))
    err, _ = _clip(raw.get("stderr", ""))
    return _err(raw.get("error") or "failed", raw.get("message", ""), stdout=out, stderr=err)


_VERSION_RE = re.compile(r"\bv?(\d+\.\d+\.\d+)\b")


def parse_update_check(exit_code: int | None, stdout: str, stderr: str = "") -> dict[str, Any]:
    """Interpret `blood update --check`: exit 0 = current, 1 = update available, anything else = error."""
    text = (stdout or "") + ("\n" + stderr if stderr else "")
    found = _VERSION_RE.search(text)
    version = found.group(1) if found else ""
    if exit_code == 0:
        state = "current"
    elif exit_code == 1:
        state = "update_available"
    else:
        state = "error"
    return {
        "state": state,
        "ok": state in ("current", "update_available"),
        "update_available": state == "update_available",
        "version": version,
        "exit_code": exit_code,
    }


_TEST_LINE = re.compile(
    r"(?:^|\b)listed=(\d+)\s+picked=(\d+)\s+executed=(\d+)\s+passed=(\d+)\s+failed=(\d+)\s+skipped=(\d+)\s+refused=(\d+)(.*)$"
)


def parse_test_summary(stdout: str, stderr: str) -> dict[str, Any] | None:
    """Parse the runner's trailing `ok listed=.. picked=.. ...` line, if present."""
    lines = [line.strip() for line in (stdout + "\n" + stderr).splitlines() if line.strip()]
    for line in reversed(lines):
        m = _TEST_LINE.search(line)
        if m:
            summary: dict[str, Any] = {
                "status": "ok" if line.startswith("ok") else "fail",
                "listed": int(m.group(1)),
                "picked": int(m.group(2)),
                "executed": int(m.group(3)),
                "passed": int(m.group(4)),
                "failed": int(m.group(5)),
                "skipped": int(m.group(6)),
                "refused": int(m.group(7)),
            }
            for key in ("cached", "replayed"):
                km = re.search(rf"\b{key}=(\d+)", m.group(8) or "")
                if km:
                    summary[key] = int(km.group(1))
            return summary
    return None


def _blood_for(ctx: ToolCall) -> tuple[str | None, dict[str, Any] | None]:
    blood = find_blood(str(_setting(ctx, "blood_path", "") or ""))
    if not blood:
        return None, _err(
            "blood_not_found",
            "blood executable not found. Install it (Windows: tools/install/install.ps1; macOS/Linux: "
            "install.sh) or set plugins.entries.bloodmes.settings.blood_path. "
            f"Searched: {', '.join(str(p) for p in _candidate_paths())}",
        )
    return blood, None


def _parse_json_text(text: str) -> dict[str, Any] | None:
    """Parse a blood --json body: whole text, the last JSON line, or the first {...} object."""
    t = (text or "").strip()
    if not t:
        return None
    try:
        value = json.loads(t)
        if isinstance(value, dict):
            return value
    except Exception:
        pass
    for line in reversed(t.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                value = json.loads(line)
                if isinstance(value, dict):
                    return value
            except Exception:
                continue
    start, end = t.find("{"), t.rfind("}")
    if start != -1 and end > start:
        try:
            value = json.loads(t[start:end + 1])
            if isinstance(value, dict):
                return value
        except Exception:
            pass
    return None


def _parse_json_value(text: str) -> Any:
    """Parse a JSON body that may be an object or an array (whole text or its last line)."""
    t = (text or "").strip()
    if not t:
        return None
    try:
        return json.loads(t)
    except Exception:
        pass
    for line in reversed(t.splitlines()):
        line = line.strip()
        if line[:1] in ("{", "[") and line[-1:] in ("}", "]"):
            try:
                return json.loads(line)
            except Exception:
                continue
    return None


_CACHE_RE = re.compile(r"(?:would remove|removed) (\d+) entries?, freeing ([\d.]+\s*[A-Za-z]*)", re.I)


def parse_cache_prune(stdout: str, stderr: str = "") -> dict[str, Any]:
    """Pick counts out of `blood cache prune` (dry-run or not): entries, freed, remaining."""
    text = (stdout or "") + "\n" + (stderr or "")
    m = _CACHE_RE.search(text)
    if not m:
        return {}
    result: dict[str, Any] = {"entries": int(m.group(1)), "freed": m.group(2).strip()}
    rm = re.search(r"([\d.]+\s*[KMGTP]?i?B) remaining", text)
    if rm:
        result["remaining"] = rm.group(1)
    return result


_FAIL_HEAD_RE = re.compile(r"^(?P<name>\S.*?) \(depth \d+, [^)]*\) \S+$")
_FAIL_LINE_RE = re.compile(r"^\s+fail\b[^:]*:\s?(?P<detail>.*)$")
_STOP_LINE_RE = re.compile(r"^\s*(rerun:|listed=\d+)")


def extract_failures(stdout: str, stderr: str, report: dict[str, Any] | None = None) -> list[dict[str, str]]:
    """Failing tests with their last error text, from the text output or a trimmed --json report."""
    found: list[dict[str, str]] = []
    seen: set[str] = set()
    if report:
        for row in report.get("tests") or []:
            if str(row.get("stop") or "").lower() == "failed":
                name = str(row.get("name") or "").strip()
                if name and name not in seen:
                    seen.add(name)
                    found.append({"test": name, "error": str(row.get("detail") or "").strip()[:1200]})
    lines = ((stdout or "") + "\n" + (stderr or "")).splitlines()
    current: str | None = None
    i = 0
    while i < len(lines):
        line = lines[i]
        head = _FAIL_HEAD_RE.match(line.strip())
        if head:
            current = head.group("name").strip()
            i += 1
            continue
        m = _FAIL_LINE_RE.match(line)
        if m and current and current not in seen:
            parts = [m.group("detail").strip()]
            j = i + 1
            while j < len(lines):
                nxt = lines[j]
                if (not nxt.strip() or _FAIL_LINE_RE.match(nxt) or _FAIL_HEAD_RE.match(nxt.strip())
                        or _STOP_LINE_RE.match(nxt)):
                    break
                parts.append(nxt.rstrip())
                j += 1
            seen.add(current)
            found.append({"test": current, "error": "\n".join(x for x in parts if x).strip()[:1200]})
            i = j
            continue
        if _STOP_LINE_RE.match(line):
            current = None
        i += 1
    return found


ATTEMPTS_FILE = "test_attempts.json"
DEFAULT_MAX_ATTEMPTS = 3


def _attempts_path(ctx: Any) -> Path | None:
    try:
        base = Path(ctx.services.data_dir)
    except Exception:
        return None
    return base / ATTEMPTS_FILE


def load_attempts(ctx: Any) -> dict[str, Any]:
    """Consecutive-failure counters kept in the plugin data dir (empty when missing or unreadable)."""
    path = _attempts_path(ctx)
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


STALE_ATTEMPT_DAYS = 30


def _prune_attempts(data: dict[str, Any]) -> dict[str, Any]:
    """Drop counters whose project directory is gone and whose last failure is old.

    A dead project path can never match a selection key again, so this is hygiene rather than
    correctness; the age guard keeps a temporarily unmounted drive from silently resetting a
    refusal counter.
    """
    cutoff = time.time() - STALE_ATTEMPT_DAYS * 86400
    kept: dict[str, Any] = {}
    for key, record in data.items():
        if not isinstance(record, dict):
            continue
        project = str(record.get("project") or "")
        updated = str(record.get("updated") or "")
        if project and updated and not Path(project).is_dir():
            try:
                stamp = time.mktime(time.strptime(updated, "%Y-%m-%dT%H:%M:%S"))
            except ValueError:
                stamp = 0.0
            if stamp and stamp < cutoff:
                continue
        kept[key] = record
    return kept


def save_attempts(ctx: Any, data: dict[str, Any]) -> None:
    path = _attempts_path(ctx)
    if path is None:
        return
    data = _prune_attempts(data)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass
    # ponytail: the read-modify-write around this call is unlocked, so two concurrent blood_test
    # calls for the same selection can lose one increment. Add an O_EXCL lock file if that ever
    # shows up — the counter is a refusal rail, not state anything else reads.


def _test_selection(cwd: Path, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Stable key for one project + one test selection (targets, filter, exact, tags)."""
    selection = {
        "targets": [str(t) for t in (args.get("targets") or []) if str(t).strip()],
        "filter": str(args.get("filter") or ""),
        "exact": bool(args.get("exact")),
        "tag": [str(t) for t in (args.get("tag") or []) if str(t).strip()],
        "skip_tag": [str(t) for t in (args.get("skip_tag") or []) if str(t).strip()],
    }
    blob = json.dumps({"project": str(cwd), **selection}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16], selection


def _selection_label(selection: dict[str, Any]) -> str:
    bits: list[str] = []
    if selection.get("targets"):
        bits.append("targets=" + ", ".join(selection["targets"]))
    if selection.get("filter"):
        bits.append(f"filter={selection['filter']!r}")
    if selection.get("tag"):
        bits.append("tag=" + ",".join(selection["tag"]))
    if selection.get("skip_tag"):
        bits.append("skip=" + ",".join(selection["skip_tag"]))
    return "; ".join(bits) or "project tests"


def _retry_limit_message(attempts: int, max_attempts: int, failing_test: str,
                         last_error: str, selection: dict[str, Any]) -> str:
    return (
        f"STOP retrying: `blood test` ({_selection_label(selection)}) has failed {attempts} "
        f"consecutive time(s) (limit {max_attempts}). Do not call blood_test for this selection "
        f"again and do not guess at fixes. Tell the user: failing test `{failing_test or 'unknown'}`, "
        f"last error: {(last_error or 'unknown error')[:600]}, attempts: {attempts}/{max_attempts}. "
        "To continue, the user must say so; then call blood_test with reset_attempts=true "
        "(or the user can run /blood reset)."
    )


def parse_test_report(parsed: dict[str, Any]) -> dict[str, Any]:
    """Trim `blood test --json` to counts, per-test rows and refusals."""
    choices = parsed.get("choices") or []
    tests: list[dict[str, Any]] = []
    for c in choices[:200]:
        if not isinstance(c, dict):
            continue
        obs = c.get("observation") if isinstance(c.get("observation"), dict) else {}
        tests.append({
            "name": c.get("name"),
            "engine": c.get("engine"),
            "cases": c.get("cases"),
            "cached": bool(c.get("cached")),
            "tier": c.get("tier"),
            "refusal": c.get("refusal") or "",
            "stop": obs.get("stop") or "",
            "detail": str(obs.get("detail") or "")[:800],
        })
    counts = {k: parsed.get(k) for k in (
        "ok", "listed", "picked", "executed", "passed", "failed", "skipped", "refused",
        "cached", "exit_code", "requested_engine", "release",
    ) if k in parsed}
    refusals = parsed.get("refusals") or []
    return {
        "counts": counts,
        "tests": tests,
        "tests_total": len(choices),
        "refusals": refusals[:50] if isinstance(refusals, list) else [],
    }


def parse_lint_report(parsed: dict[str, Any]) -> dict[str, Any]:
    """Trim `blood lint --json` to its counts and the first findings."""
    findings = parsed.get("findings") or []
    rows = []
    for f in findings[:50]:
        if not isinstance(f, dict):
            continue
        span = f.get("span") if isinstance(f.get("span"), dict) else {}
        rows.append({
            "rule": f.get("rule"), "severity": f.get("severity"), "tier": f.get("tier"),
            "def_name": f.get("def_name"), "file": span.get("file"), "line": span.get("line"),
            "message": f.get("message"), "fixable": bool(f.get("fixable")),
        })
    return {
        "count": parsed.get("count"), "errors": parsed.get("errors"),
        "warnings": parsed.get("warnings"), "advice": parsed.get("advice"),
        "findings": rows, "findings_total": len(findings),
    }


def parse_bench_report(parsed: dict[str, Any]) -> dict[str, Any]:
    """Trim `blood bench --json` to one row per benchmark."""
    rows = []
    for b in (parsed.get("benchmarks") or [])[:100]:
        if not isinstance(b, dict):
            continue
        stats = b.get("stats") if isinstance(b.get("stats"), dict) else {}
        rows.append({
            "name": b.get("name"),
            "median_ns_per_iter": stats.get("median_ns_per_iter"),
            "p95_ns_per_iter": stats.get("p95_ns_per_iter"),
            "allocs_per_iter": stats.get("allocs_per_iter"),
            "peak_rss_bytes": b.get("peak_rss_bytes"),
            "checksum": b.get("checksum"),
        })
    return {"ok": bool(parsed.get("ok")), "benchmarks": rows,
            "error": parsed.get("error"), "message": parsed.get("message")}


def parse_profile_report(parsed: dict[str, Any]) -> dict[str, Any]:
    """Trim `blood profile --json` to the verdict, run count and first findings."""
    findings = parsed.get("findings") or []
    hot = parsed.get("hot") or []
    summary = parsed.get("summary") if isinstance(parsed.get("summary"), dict) else {}
    return {
        "ok": bool(parsed.get("ok")),
        "schema": parsed.get("schema"),
        "exit_code": parsed.get("exit_code"),
        "failure": parsed.get("failure"),
        "note": parsed.get("note"),
        "runs": summary.get("runs"),
        "findings": findings[:20] if isinstance(findings, list) else [],
        "findings_total": len(findings) if isinstance(findings, list) else 0,
        "hot": hot[:20] if isinstance(hot, list) else [],
    }


def _windows_sdk_version() -> str | None:
    """Newest installed Windows SDK version whose ucrt x64 libs exist, or None."""
    if sys.platform != "win32":
        return None
    roots = [
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Windows Kits" / "10" / "Lib",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Windows Kits" / "10" / "Lib",
    ]
    for root in roots:
        try:
            if not root.is_dir():
                continue
            versions = sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True)
        except OSError:
            continue
        for v in versions:
            if (v / "ucrt" / "x64" / "ucrt.lib").is_file():
                return v.name
    return None


def _msvc_crt_lib() -> str | None:
    """vcruntime.lib path from the newest Visual Studio / Build Tools MSVC toolset, or None."""
    if sys.platform != "win32":
        return None
    roots = [
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft Visual Studio",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Microsoft Visual Studio",
    ]
    best: tuple[str, str] | None = None
    for root in roots:
        try:
            if not root.is_dir():
                continue
            candidates = list(root.glob("*/*/VC/Tools/MSVC/*"))
        except OSError:
            continue
        for vc in candidates:
            lib = vc / "lib" / "x64" / "vcruntime.lib"
            try:
                if lib.is_file() and (best is None or vc.name > best[0]):
                    best = (vc.name, str(lib))
            except OSError:
                continue
    return best[1] if best else None


# ---------------------------------------------------------------- inputs


class BloodNewInputs(ToolParams):
    path: str = Field(description="Directory to create, e.g. hello or C:/work/hello.")
    name: str = Field(default="", description="Optional package name (--name).")
    lib: bool = Field(default=False, description="Create a library package (--lib).")
    workspace: bool = Field(default=False, description="Create a workspace (--workspace).")
    timeout_seconds: Optional[int] = Field(default=None, description="Override the plugin timeout (seconds).")


class BloodTestInputs(ToolParams):
    project: Optional[str] = Field(
        default=None,
        description="Directory holding package.blood (or workspace.blood). Defaults to the nearest project at/above the working directory.",
    )
    targets: list[str] = Field(
        default_factory=list,
        description='Test names, files or paths to run, e.g. ["hello.greets"] or ["main.blood"]. Empty runs the project\'s selected tests.',
    )
    filter: str = Field(default="", description="Substring filter on test names (-k).")
    engine: Optional[Literal["native", "vm"]] = Field(
        default=None,
        description="native compiles and runs real code; vm needs no Clang (property/Tape and Deterministic task tests need vm).",
    )
    seed: Optional[int] = Field(default=None, description="Seed for property-based tests (--seed).")
    release: bool = Field(default=False, description="Optimized build (--release).")
    list_only: bool = Field(default=False, description="List matching tests without running them (--list).")
    all_reaching: bool = Field(default=False, description="Allow wide selections over 500 tests (--all-reaching).")
    fuzz: str = Field(default="", description='Fuzz property tests for N cases or a duration, e.g. "50" or "2s" (--fuzz).')
    seeds: str = Field(default="", description='Seeded-test runs: N or START:COUNT, e.g. "3" or "0:8" (--seeds).')
    replay: str = Field(default="", description="Replay one printed bt1_ token strictly (--replay).")
    trace: bool = Field(default=False, description="Trace one VM run (--trace); pass exactly one target or use replay.")
    fail_fast: bool = Field(default=False, description="Stop after the first failing test (-x).")
    show_output: bool = Field(default=False, description="Include test stdout/stderr in the report (--show-output).")
    slowest: Optional[int] = Field(default=None, description="Also list the N slowest tests (--slowest N).")
    exact: bool = Field(default=False, description="Match -k filters exactly instead of by substring (--exact).")
    as_json: bool = Field(default=False, alias="json", description="Ask blood for --json and return a trimmed structured `report` (counts, per-test rows, refusals).")
    tag: list[str] = Field(default_factory=list, description="Run only tests tagged TAG (--tag TAG; repeatable).")
    skip_tag: list[str] = Field(default_factory=list, description="Skip tests tagged TAG (--skip-tag TAG; repeatable).")
    trials: Optional[int] = Field(default=None, description="Property-test trials per seed (--trials N).")
    timeout: str = Field(default="", description='Per-test timeout, "SEC" or "TEST=SEC" (--timeout).')
    update: bool = Field(default=False, description="Accept new snapshot results (--update).")
    last: bool = Field(default=False, description="Run the tests selected last time (--last).")
    failed: bool = Field(default=False, description="Run only the tests that failed last time (--failed).")
    guard: Optional[Literal["on", "underflow"]] = Field(default=None, description="Enable the runtime guard, optionally for underflow only (--guard / --guard=underflow).")
    sanitizer: Optional[Literal["asan", "tsan", "ubsan"]] = Field(default=None, description="Build test binaries with a sanitizer (--asan / --tsan / --ubsan).")
    dev: bool = Field(default=False, description="Unoptimized test build (--dev; the default).")
    max_attempts: int = Field(
        default=3, ge=1, le=100,
        description="Stop retrying after this many consecutive failed runs for the same project and test selection (default 3). Only runs where blood test executed and tests failed count; setup errors (Blood missing, no compiler, offline mirror, timeout) do not.",
    )
    reset_attempts: bool = Field(
        default=False,
        description="Clear the consecutive-failure count for this project and test selection before running (call after the user says to continue / resets).",
    )
    timeout_seconds: Optional[int] = Field(default=None, description="Override the plugin timeout (seconds).")


class BloodCheckInputs(ToolParams):
    project: Optional[str] = Field(default=None, description="Directory holding package.blood. Defaults to the nearest project at/above the working directory.")
    mode: Literal["check", "lint"] = Field(default="check", description="check: type/ownership/service checks; lint: style and correctness findings.")
    targets: list[str] = Field(default_factory=list, description="Optional paths or symbols to check.")
    fix: bool = Field(default=False, description="lint only: apply fixes (--fix).")
    dry_run: bool = Field(default=False, description="lint --fix only: show what would change (--dry-run).")
    as_json: bool = Field(default=False, alias="json", description="Ask blood for --json and return a trimmed structured `report` (lint: counts + findings; check: verdict + packages).")
    dead: bool = Field(default=False, description="lint only: also report public definitions no production code reaches (--dead).")
    entry: list[str] = Field(default_factory=list, description="lint --dead only: entry symbols to reach from instead of the defaults (--entry NAME; repeatable).")
    timeout_seconds: Optional[int] = Field(default=None, description="Override the plugin timeout (seconds).")


class BloodBuildInputs(ToolParams):
    project: Optional[str] = Field(default=None, description="Directory holding package.blood. Defaults to the nearest project at/above the working directory.")
    entry: str = Field(default="", description="Entry symbol such as hello.main. Defaults to the manifest's entry.")
    out: str = Field(default="", description="Output path (-o), relative to the project.")
    emit: Optional[Literal["exe", "dylib", "cdylib", "staticlib", "ir"]] = Field(default=None, description="What to emit (--emit).")
    target: str = Field(default="", description="Target triple, e.g. wasm32-wasip1 or x86_64-pc-windows-msvc.")
    dev: bool = Field(default=False, description="Unoptimized build (--dev).")
    release: bool = Field(default=False, description="Optimized release build (--release).")
    opt: Optional[Literal["0", "1", "2", "3", "s", "z"]] = Field(default=None, description="Optimization level: 0-3, s (size) or z (smaller) (--opt).")
    lto: Optional[Literal["off", "thin", "full"]] = Field(default=None, description="Link-time optimization (--lto).")
    sanitizer: Optional[Literal["asan", "tsan", "ubsan"]] = Field(default=None, description="Build with a sanitizer (--asan / --tsan / --ubsan).")
    symbols: bool = Field(default=False, description="Keep symbols in the build (--symbols).")
    emit_header: str = Field(default="", description="Also write a C header for @export functions (--emit-header PATH), with --emit cdylib/staticlib.")
    pgo: str = Field(default="", description='Profile-guided optimization: "off", "generate" / "generate=DIR", or "use=PATH" (--pgo).')
    rt_prefix: str = Field(default="", description="Prefix for the embedded runtime symbols (--rt-prefix NAME), for a dylib host that ships its own Blood runtime.")
    timeout_seconds: Optional[int] = Field(default=None, description="Override the plugin timeout (seconds).")


class BloodRunInputs(ToolParams):
    project: Optional[str] = Field(default=None, description="Directory holding package.blood. Defaults to the nearest project at/above the working directory.")
    entry: str = Field(default="", description="Entry symbol such as hello.main. Defaults to the manifest's entry.")
    args: list[str] = Field(default_factory=list, description="Arguments passed to the program after --.")
    release: bool = Field(default=False, description="Optimized build (--release).")
    symbols: bool = Field(default=False, description="Include symbols (--symbols).")
    dev: bool = Field(default=False, description="Unoptimized build (--dev).")
    target: str = Field(default="", description="Target triple (--target).")
    timeout_seconds: Optional[int] = Field(default=None, description="Override the plugin timeout (seconds).")


class BloodInspectInputs(ToolParams):
    action: Literal["show", "map", "guide"] = Field(
        default="guide",
        description="show: one definition; map: signatures and structure of paths/globs; guide: offline topic guide.",
    )
    topic: str = Field(default="list", description="guide: topic name or 'list' (overview, std, language, ownership, effects, bytes, packages, concurrency, testing, ui, perf, ffi, style, naming, traps, upgrading).")
    query: str = Field(default="", description="show: symbol(s); map: path or glob (e.g. std.text or csv.*).")
    docs: bool = Field(default=False, description="Include docs.")
    sig: bool = Field(default=False, description="Signatures only.")
    callers: bool = Field(default=False, description="show: find callers.")
    expanded: bool = Field(default=False, description="show: expand definitions.")
    outline: bool = Field(default=False, description="map: outline view.")
    all: bool = Field(default=False, description="map: include private items.")
    deps: bool = Field(default=False, description="map: include dependencies.")
    kind: str = Field(default="", description="map: restrict to fn, type, trait, impl or test.")
    project: Optional[str] = Field(default=None, description="Directory holding package.blood (show/map). Defaults to the nearest project at/above the working directory.")
    as_json: bool = Field(default=False, alias="json", description="Ask blood for --json and return a trimmed structured `report` (show: name/hash/text; map: rows; guide: topic/text).")
    timeout_seconds: Optional[int] = Field(default=None, description="Override the plugin timeout (seconds).")


class BloodPkgInputs(ToolParams):
    project: Optional[str] = Field(default=None, description="Directory holding package.blood (or workspace.blood). Defaults to the nearest project at/above the working directory.")
    action: Literal["add", "remove", "update", "lock", "fetch", "why", "info", "search"] = Field(
        description="add: add a dependency; remove: drop one; update: re-resolve (optional NAME); lock: write package.lock; fetch: download without editing; why: show why it is there; info: show what the lock says; search: search the built-in catalog offline (name holds the query words; omit them to list all)."
    )
    name: str = Field(
        default="",
        description="Package argument. add: a source (csv, github:owner/repo@v1.0.0, ../local-lib); remove/why/info: the dependency NAME; update: optional NAME. Required for add/remove/why/info.",
    )
    test: bool = Field(default=False, description="add/remove: act on test_deps instead of deps (--test).")
    dep_name: str = Field(default="", description="add: override the dependency name (--name).")
    path: str = Field(default="", description="add: subfolder inside a Git repository (--path).")
    tag: str = Field(default="", description="add: Git tag of a github: source (--tag).")
    branch: str = Field(default="", description="add: Git branch of a github: source (--branch).")
    rev: str = Field(default="", description="add: Git commit (40-hex) of a github: source (--rev).")
    caps: list[str] = Field(default_factory=list, description="add: capabilities the dep may use, e.g. [\"Fs\", \"Net\"] (--caps).")
    allow_ffi: bool = Field(default=False, description="add: allow the dependency to declare FFI (--allow-ffi).")
    allow_callbacks: list[str] = Field(default_factory=list, description="add: identifiers allowed as C callbacks (--allow-callback).")
    dry_run: bool = Field(default=False, description="Print what would change without editing the manifest or fetching (--dry-run).")
    offline: bool = Field(default=False, description="Refuse network access; only already-cached packages resolve (--offline).")
    timeout_seconds: Optional[int] = Field(default=None, description="Override the plugin timeout (seconds).")


class BloodBenchInputs(ToolParams):
    project: Optional[str] = Field(default=None, description="Directory holding package.blood (or workspace.blood). Defaults to the nearest project at/above the working directory.")
    targets: list[str] = Field(default_factory=list, description="Files, directories or benchmark names to run. Empty runs every `bench_*` function in the project.")
    filter: str = Field(default="", description="Substring filter on benchmark names (-k).")
    samples: Optional[int] = Field(default=None, description="Samples per benchmark (--samples).")
    warmup_ms: Optional[int] = Field(default=None, description="Warm-up time in milliseconds (--warmup-ms).")
    min_ms: Optional[int] = Field(default=None, description="Minimum measurement time in milliseconds (--min-ms).")
    hw: bool = Field(default=False, description="Also print machine details (--hw).")
    compare: str = Field(default="", description="Compare against an earlier --save tag or path (--compare); exits 2 when it regresses.")
    save: str = Field(default="", description="Save this run under a tag or path for a later --compare (--save).")
    as_json: bool = Field(default=False, alias="json", description="Ask blood for --json and return a trimmed structured `report` (name, median/p95 ns, allocs per iter).")
    timeout_seconds: Optional[int] = Field(default=None, description="Override the plugin timeout (seconds).")


class BloodProfileInputs(ToolParams):
    project: Optional[str] = Field(default=None, description="Directory holding package.blood. Defaults to the nearest project at/above the working directory.")
    entry: str = Field(default="", description="Entry symbol such as hello.main (the program to profile).")
    targets: list[str] = Field(default_factory=list, description="Extra targets or test names to profile.")
    release: bool = Field(default=False, description="Profile an optimized build (--release).")
    sample: bool = Field(default=False, description="Take a CPU sample (--sample).")
    lines: bool = Field(default=False, description="Line-level attribution (--lines).")
    callers: str = Field(default="", description="Only report callers matching this substring (--callers SUBSTR).")
    alloc: bool = Field(default=False, description="Include allocation accounting (--alloc).")
    limit: Optional[int] = Field(default=None, description="Show at most N findings (--limit N).")
    runs: Optional[int] = Field(default=None, description="Run the program N times (--runs N).")
    warmup: Optional[int] = Field(default=None, description="Warm-up runs before measuring (--warmup N).")
    save: str = Field(default="", description="Save this run's numbers under a tag or path (--save TAG|PATH).")
    compare: str = Field(default="", description="Compare against a saved run and report the deltas (--compare TAG|PATH).")
    against: str = Field(default="", description="Run a baseline command with identical arguments and compare (--against CMD).")
    fn: str = Field(default="", description="Restrict findings to functions whose name contains this substring (--fn SUBSTR).")
    threads: str = Field(default="", description='Thread list to test, e.g. "1,2,4" (--threads LIST).')
    prove: bool = Field(default=False, description="Try to prove bounds checks away instead of timing them (--prove).")
    heap_live: bool = Field(default=False, description="Report peak live heap bytes (--heap-live).")
    no_checksum: bool = Field(default=False, description="Skip the run checksum (--no-checksum).")
    allow_exit: str = Field(default="", description="Comma-separated exit codes the program may return (--allow-exit CODES).")
    bytes_count: Optional[int] = Field(default=None, alias="bytes", description="Input size in bytes passed to the program (--bytes N).")
    target: str = Field(default="", description="Target triple to profile (--target TRIPLE).")
    args: list[str] = Field(default_factory=list, description="Arguments passed to the program after --.")
    as_json: bool = Field(default=False, alias="json", description="Ask blood for --json and return a trimmed structured `report` (verdict, runs, findings).")
    timeout_seconds: Optional[int] = Field(default=None, description="Override the plugin timeout (seconds).")


class BloodRewriteInputs(ToolParams):
    project: Optional[str] = Field(default=None, description="Directory holding package.blood / workspace.blood. Defaults to the nearest project at/above the working directory.")
    action: Literal["list", "preview", "apply"] = Field(
        default="preview",
        description="list: built-in passes; preview: show the diff without editing (the default); apply: write the changes (--apply).",
    )
    to_version: str = Field(default="", description="Target version to rewrite to (--to X.Y.Z), e.g. 0.0.25.")
    from_version: str = Field(default="", description="Version the code is written in (--from X.Y.Z); default: the compiler's own.")
    pass_name: str = Field(default="", description='Run one built-in pass by name (--pass NAME); see action="list".')
    rules: str = Field(default="", description="Path to a RULES.blood rewrite script (used instead of to_version / pass_name).")
    allow_dirty: bool = Field(default=False, description="Rewrite even when the git worktree has uncommitted changes (--allow-dirty).")
    dirs: list[str] = Field(default_factory=list, description="Directories to rewrite (--in DIR); empty means the project.")
    timeout_seconds: Optional[int] = Field(default=None, description="Override the plugin timeout (seconds).")


class BloodCacheInputs(ToolParams):
    action: Literal["prune"] = Field(default="prune", description="prune: delete compiler cache entries; use dry_run=true to only report the size.")
    max_gb: Optional[int] = Field(default=None, description="Keep the cache at or under this many gigabytes (--max-gb N).")
    dry_run: bool = Field(default=False, description="Report what would be removed without deleting anything (--dry-run).")
    as_json: bool = Field(default=False, alias="json", description="Ask blood for --json and return a structured `report` (entries removed, freed / remaining bytes, cap).")
    timeout_seconds: Optional[int] = Field(default=None, description="Override the plugin timeout (seconds).")


class BloodUpdateCheckInputs(ToolParams):
    timeout_seconds: Optional[int] = Field(default=None, description="Override the plugin timeout (seconds).")


class BloodLoadInputs(ToolParams):
    project: Optional[str] = Field(default=None, description="Package or workspace root holding package.blood / workspace.blood. Defaults to the nearest project at/above the working directory.")
    stage_only: bool = Field(default=False, description="Only stage the checkout without running the checks (--stage-only).")
    timeout_seconds: Optional[int] = Field(default=None, description="Override the plugin timeout (seconds).")


class BloodToolchainInputs(ToolParams):
    project: Optional[str] = Field(default=None, description="use: directory holding package.blood / workspace.blood whose `toolchain:` pin is written. Defaults to the nearest project at/above the working directory.")
    action: Literal["list", "use", "install", "default"] = Field(
        default="list",
        description="list: installed compilers; use: write the `toolchain:` pin into this project; install: download a version; default: point ~/.blood/bin/blood at one (not on Windows yet).",
    )
    version: str = Field(default="", description="Compiler version like 0.0.25 (no leading v). Required for use/install/default.")
    timeout_seconds: Optional[int] = Field(default=None, description="Override the plugin timeout (seconds).")


# ---------------------------------------------------------------- tools


@plugin.tool(toolset=TOOLSET, emoji="🩸", summary="Check the Blood toolchain")
def blood_status(ctx: ToolCall) -> dict[str, Any]:
    """Check the Blood toolchain: where the blood executable is, its version, whether clang and
    lld-link are reachable, and (on Windows) which Windows SDK and MSVC CRT libraries linking will
    use. Run this first when a Blood command fails to start or a native link fails."""
    blood, error = _blood_for(ctx)
    if error:
        return error
    raw = run_blood(blood, ["--version"], None, 60)
    return {
        "ok": raw.get("ok", False),
        "blood": blood,
        "version": (raw.get("stdout") or raw.get("stderr") or "").strip(),
        "clang": _clang_path(),
        "lld_link": _which_tool("lld-link"),
        "windows_sdk": _windows_sdk_version(),
        "msvc_crt": _msvc_crt_lib(),
        "platform": sys.platform,
    }


@plugin.tool(toolset=TOOLSET, emoji="🩸", summary="Create a Blood project")
def blood_new(ctx: ToolCall, inputs: BloodNewInputs) -> dict[str, Any]:
    """Create a new Blood project with `blood new <path>` (package.blood, main.blood, AGENTS.md)."""
    blood, error = _blood_for(ctx)
    if error:
        return error
    args = inputs.model_dump()
    path = args["path"].strip()
    argv = ["new", path]
    if args["name"].strip():
        if args["lib"]:
            argv.append("--lib")
        if args["workspace"]:
            argv.append("--workspace")
        argv += ["--name", args["name"].strip()]
    raw = run_blood(blood, argv, Path.cwd(), _timeout(args, ctx))
    if not raw.get("ok", False):
        return _failure(raw)
    target = Path(os.path.expandvars(os.path.expanduser(path)))
    files = sorted(p.name for p in target.iterdir()) if target.is_dir() else []
    out, _ = _clip(raw.get("stdout", ""))
    return {
        "ok": raw["exit_code"] == 0,
        "exit_code": raw["exit_code"],
        "path": str(target),
        "files": files,
        "stdout": out,
    }


@plugin.tool(toolset=TOOLSET, emoji="🩸", summary="Load a Blood checkout into the store")
def blood_load(ctx: ToolCall, inputs: BloodLoadInputs) -> dict[str, Any]:
    """Run `blood load [--stage-only] .` in a package or workspace root: bind the checkout to the
    compiler store so `blood check`/`test` work on it. Use the workspace root, not a member
    directory. `stage_only` skips the checks and only stages the checkout."""
    blood, error = _blood_for(ctx)
    if error:
        return error
    args = inputs.model_dump()
    cwd, error = _resolve_cwd(args)
    if error:
        return error
    argv = ["load"]
    if args.get("stage_only"):
        argv.append("--stage-only")
    argv.append(".")
    raw = run_blood(blood, argv, cwd, _timeout(args, ctx))
    if not raw.get("ok", False):
        return _failure(raw)
    out, out_clipped = _clip(raw.get("stdout", ""))
    err, err_clipped = _clip(raw.get("stderr", ""))
    payload: dict[str, Any] = {
        "ok": raw["exit_code"] == 0,
        "exit_code": raw["exit_code"],
        "project": str(cwd),
        "stdout": out,
        "stderr": err,
    }
    if out_clipped or err_clipped:
        payload["truncated"] = True
    return payload


@plugin.tool(toolset=TOOLSET, emoji="🩸", summary="Run blood test")
def blood_test(ctx: ToolCall, inputs: BloodTestInputs) -> dict[str, Any]:
    """Run `blood test` in a Blood project. Returns the parsed summary counts (picked, executed,
    passed, failed, skipped, refused) plus output. A run where some tests are refused by the engine
    still reports ok when nothing failed, with a hint naming the engine to use.

    Consecutive failed runs are counted per project and test selection (targets, filter, exact,
    tags). After `max_attempts` (default 3) failures the tool refuses to run the tests again and
    returns `error: "retry_limit_reached"` (and `stop: true` on the run that hit the limit) with
    `failing_test`, `last_error`, `attempts`, `max_attempts` and a message telling you to stop and
    report to the user. A passing run resets the count; so does `reset_attempts: true` (after the
    user asks to continue) or `/blood reset`. Setup errors — Blood missing, no compiler, offline
    mirror, timeout, no tests matched — never count as attempts."""
    blood, error = _blood_for(ctx)
    if error:
        return error
    args = inputs.model_dump()
    cwd, error = _resolve_cwd(args)
    if error:
        return error
    argv = ["test"]
    for t in args["targets"]:
        if str(t).strip():
            argv.append(str(t))
    if args["filter"]:
        argv += ["-k", str(args["filter"])]
    explicit_engine = args.get("engine")
    needs_vm = bool(str(args.get("fuzz") or "").strip()) or bool(args.get("trace"))
    engine = explicit_engine or _setting(ctx, "default_engine", "native") or "native"
    if needs_vm:
        if explicit_engine == "native":
            return _err(
                "bad_argument",
                "--fuzz / --trace require the VM engine: drop `engine` or pass engine=\"vm\".",
            )
        engine = "vm"
    if args.get("list_only"):
        # `--engine` cannot be combined with `--list`.
        argv.append("--list")
    else:
        argv += ["--engine", str(engine)]
    if args.get("seed") is not None:
        argv += ["--seed", str(int(args["seed"]))]
    if args.get("release"):
        argv.append("--release")
    if args.get("all_reaching"):
        argv.append("--all-reaching")
    if str(args.get("fuzz") or "").strip():
        argv += ["--fuzz", str(args["fuzz"]).strip()]
    if str(args.get("seeds") or "").strip():
        argv += ["--seeds", str(args["seeds"]).strip()]
    if str(args.get("replay") or "").strip():
        argv += ["--replay", str(args["replay"]).strip()]
    if args.get("trace"):
        argv.append("--trace")
    if args.get("fail_fast"):
        argv.append("-x")
    if args.get("show_output"):
        argv.append("--show-output")
    if args.get("slowest") is not None:
        argv += ["--slowest", str(int(args["slowest"]))]
    if args.get("exact"):
        argv.append("--exact")
    for tag in args.get("tag") or []:
        if str(tag).strip():
            argv += ["--tag", str(tag).strip()]
    for tag in args.get("skip_tag") or []:
        if str(tag).strip():
            argv += ["--skip-tag", str(tag).strip()]
    if args.get("trials") is not None:
        argv += ["--trials", str(int(args["trials"]))]
    if str(args.get("timeout") or "").strip():
        argv += ["--timeout", str(args["timeout"]).strip()]
    if args.get("update"):
        argv.append("--update")
    if args.get("last"):
        argv.append("--last")
    if args.get("failed"):
        argv.append("--failed")
    if args.get("guard"):
        argv.append("--guard" if args["guard"] == "on" else "--guard=underflow")
    if args.get("sanitizer"):
        argv.append("--" + str(args["sanitizer"]))
    if args.get("dev"):
        argv.append("--dev")
    if args.get("as_json"):
        argv.append("--json")
    counts_enabled = not args.get("list_only")
    max_attempts = int(args.get("max_attempts") or DEFAULT_MAX_ATTEMPTS)
    selection_key, selection = _test_selection(cwd, args)
    attempts_store = load_attempts(ctx)
    record = attempts_store.get(selection_key)
    if not isinstance(record, dict):
        record = None
    if counts_enabled:
        if args.get("reset_attempts"):
            if selection_key in attempts_store:
                attempts_store.pop(selection_key, None)
                save_attempts(ctx, attempts_store)
            record = None
        elif record is not None and int(record.get("attempts") or 0) >= max_attempts:
            attempts_had = int(record.get("attempts") or 0)
            failing_test_saved = str(record.get("failing_test") or "")
            last_error_saved = str(record.get("last_error") or "")
            return {
                "ok": False,
                "blocked": True,
                "error": "retry_limit_reached",
                "project": str(cwd),
                "selection": selection,
                "attempts": attempts_had,
                "max_attempts": max_attempts,
                "failing_test": failing_test_saved,
                "last_error": last_error_saved,
                "message": _retry_limit_message(attempts_had, max_attempts, failing_test_saved,
                                                last_error_saved, selection),
                "hint": "Ask the user whether to continue; then call blood_test with reset_attempts=true. /blood reset also clears the counter.",
            }
    raw = run_blood(blood, argv, cwd, _timeout(args, ctx))
    if not raw.get("ok", False):
        return _failure(raw)
    out, out_clipped = _clip(raw.get("stdout", ""))
    err, err_clipped = _clip(raw.get("stderr", ""))
    report = None
    if args.get("as_json"):
        parsed = _parse_json_text(raw.get("stdout", ""))
        if parsed is not None:
            report = parse_test_report(parsed)
    summary = parse_test_summary(raw.get("stdout", ""), raw.get("stderr", ""))
    if summary is None and report is not None and "picked" in report["counts"]:
        counts = report["counts"]
        summary = {
            "status": "ok" if counts.get("ok") else "fail",
            "listed": int(counts.get("listed") or 0),
            "picked": int(counts.get("picked") or 0),
            "executed": int(counts.get("executed") or 0),
            "passed": int(counts.get("passed") or 0),
            "failed": int(counts.get("failed") or 0),
            "skipped": int(counts.get("skipped") or 0),
            "refused": int(counts.get("refused") or 0),
        }
        if counts.get("cached") is not None:
            summary["cached"] = int(counts.get("cached") or 0)
    if summary is not None:
        passed = summary["failed"] == 0 and summary["picked"] > 0 and summary["refused"] < summary["picked"]
    else:
        passed = raw["exit_code"] == 0
    payload: dict[str, Any] = {
        "ok": passed,
        "exit_code": raw["exit_code"],
        "project": str(cwd),
        "summary": summary,
        "stdout": out,
        "stderr": err,
    }
    if report is not None:
        payload["report"] = report
    if summary is not None and summary["refused"] > 0:
        payload["hint"] = (
            f"{summary['refused']} test(s) refused by this engine: property tests (seed/Tape) and "
            "Deterministic task tests need engine=vm; host-effect tests (dbg, Fs/MemFs, Stdio) need engine=native."
        )
    if raw["exit_code"] == 2 and summary is not None and summary["picked"] == 0:
        payload["hint"] = "exit 2: blood test matched no tests (check the target names or -k filter)."
    if counts_enabled and summary is not None:
        if passed:
            if selection_key in attempts_store:
                attempts_store.pop(selection_key, None)
                save_attempts(ctx, attempts_store)
            payload["attempts"] = 0
        elif summary["failed"] > 0:
            failures = extract_failures(raw.get("stdout", ""), raw.get("stderr", ""), report)
            failing_test = failures[0]["test"] if failures else str((record or {}).get("failing_test") or "")
            last_error = failures[0]["error"] if failures else str((record or {}).get("last_error") or "")
            n = int((record or {}).get("attempts") or 0) + 1
            attempts_store[selection_key] = {
                "project": str(cwd),
                "selection": selection,
                "attempts": n,
                "failing_test": failing_test,
                "last_error": last_error,
                "updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }
            save_attempts(ctx, attempts_store)
            payload["attempts"] = n
            payload["max_attempts"] = max_attempts
            payload["attempts_left"] = max(0, max_attempts - n)
            payload["failing_test"] = failing_test
            payload["last_error"] = last_error
            if n >= max_attempts:
                payload["stop"] = True
                payload["error"] = "retry_limit_reached"
                payload["message"] = _retry_limit_message(n, max_attempts, failing_test, last_error, selection)
    if out_clipped or err_clipped:
        payload["truncated"] = True
    return payload


@plugin.tool(toolset=TOOLSET, emoji="🩸", summary="Run blood check or blood lint")
def blood_check(ctx: ToolCall, inputs: BloodCheckInputs) -> dict[str, Any]:
    """Run `blood check` (type/ownership/service checks) or `blood lint` (with optional --fix) in a Blood project."""
    blood, error = _blood_for(ctx)
    if error:
        return error
    args = inputs.model_dump()
    cwd, error = _resolve_cwd(args)
    if error:
        return error
    mode = args["mode"]
    argv = [mode]
    for t in args["targets"]:
        if str(t).strip():
            argv.append(str(t))
    if mode == "lint" and args.get("fix"):
        argv.append("--fix")
        if args.get("dry_run"):
            argv.append("--dry-run")
    if mode == "lint" and args.get("dead"):
        argv.append("--dead")
        for entry in args.get("entry") or []:
            if str(entry).strip():
                argv += ["--entry", str(entry).strip()]
    if args.get("as_json"):
        argv.append("--json")
    raw = run_blood(blood, argv, cwd, _timeout(args, ctx))
    if not raw.get("ok", False):
        return _failure(raw)
    out, out_clipped = _clip(raw.get("stdout", ""))
    err, err_clipped = _clip(raw.get("stderr", ""))
    payload: dict[str, Any] = {
        "ok": raw["exit_code"] == 0,
        "exit_code": raw["exit_code"],
        "mode": mode,
        "project": str(cwd),
        "stdout": out,
        "stderr": err,
    }
    if args.get("as_json"):
        parsed = _parse_json_text(raw.get("stdout", ""))
        if parsed is not None:
            if mode == "lint":
                payload["report"] = parse_lint_report(parsed)
            else:
                payload["report"] = {
                    "ok": parsed.get("ok"),
                    "stage": parsed.get("stage"),
                    "packages": parsed.get("packages"),
                    "cold": parsed.get("cold"),
                }
    if out_clipped or err_clipped:
        payload["truncated"] = True
    return payload


@plugin.tool(toolset=TOOLSET, emoji="🩸", summary="Build a Blood program")
def blood_build(ctx: ToolCall, inputs: BloodBuildInputs) -> dict[str, Any]:
    """Build a Blood program with `blood build [ENTRY] [-o OUT] [--emit KIND] [--target TRIPLE]`."""
    blood, error = _blood_for(ctx)
    if error:
        return error
    args = inputs.model_dump()
    cwd, error = _resolve_cwd(args)
    if error:
        return error
    argv = ["build"]
    if args.get("entry"):
        argv.append(str(args["entry"]))
    if args.get("out"):
        argv += ["-o", str(args["out"])]
    if args.get("emit"):
        argv += ["--emit", str(args["emit"])]
    if args.get("target"):
        argv += ["--target", str(args["target"])]
    if args.get("dev"):
        argv.append("--dev")
    if args.get("release"):
        argv.append("--release")
    if args.get("opt") is not None:
        argv += ["--opt", str(args["opt"])]
    if args.get("lto") is not None:
        argv += ["--lto", str(args["lto"])]
    if args.get("sanitizer"):
        argv.append("--" + str(args["sanitizer"]))
    if args.get("symbols"):
        argv.append("--symbols")
    if str(args.get("emit_header") or "").strip():
        argv += ["--emit-header", str(args["emit_header"]).strip()]
    if str(args.get("pgo") or "").strip():
        argv += ["--pgo", str(args["pgo"]).strip()]
    if str(args.get("rt_prefix") or "").strip():
        argv += ["--rt-prefix", str(args["rt_prefix"]).strip()]
    raw = run_blood(blood, argv, cwd, _timeout(args, ctx))
    if not raw.get("ok", False):
        return _failure(raw)
    out, out_clipped = _clip(raw.get("stdout", ""))
    err, err_clipped = _clip(raw.get("stderr", ""))
    payload: dict[str, Any] = {
        "ok": raw["exit_code"] == 0,
        "exit_code": raw["exit_code"],
        "project": str(cwd),
        "stdout": out,
        "stderr": err,
    }
    if args.get("out"):
        candidate = Path(os.path.expandvars(os.path.expanduser(str(args["out"]))))
        if not candidate.is_absolute():
            candidate = cwd / candidate
        payload["artifact"] = str(candidate)
        payload["artifact_exists"] = candidate.is_file()
    if out_clipped or err_clipped:
        payload["truncated"] = True
    return payload


@plugin.tool(toolset=TOOLSET, emoji="🩸", summary="Run a Blood program")
def blood_run(ctx: ToolCall, inputs: BloodRunInputs) -> dict[str, Any]:
    """Run a Blood program with `blood run [ENTRY] [-- ARGS...]` and return its stdout/stderr and exit code."""
    blood, error = _blood_for(ctx)
    if error:
        return error
    args = inputs.model_dump()
    cwd, error = _resolve_cwd(args)
    if error:
        return error
    argv = ["run"]
    if args.get("entry"):
        argv.append(str(args["entry"]))
    if args.get("release"):
        argv.append("--release")
    if args.get("dev"):
        argv.append("--dev")
    if args.get("symbols"):
        argv.append("--symbols")
    if args.get("target"):
        argv += ["--target", str(args["target"])]
    run_args = [str(a) for a in args.get("args") or []]
    if run_args:
        argv.append("--")
        argv += run_args
    raw = run_blood(blood, argv, cwd, _timeout(args, ctx))
    if not raw.get("ok", False):
        return _failure(raw)
    out, out_clipped = _clip(raw.get("stdout", ""))
    err, err_clipped = _clip(raw.get("stderr", ""))
    payload: dict[str, Any] = {
        "ok": raw["exit_code"] == 0,
        "exit_code": raw["exit_code"],
        "project": str(cwd),
        "stdout": out,
        "stderr": err,
    }
    if out_clipped or err_clipped:
        payload["truncated"] = True
    return payload


@plugin.tool(toolset=TOOLSET, emoji="🩸", summary="Read Blood docs and code maps")
def blood_inspect(ctx: ToolCall, inputs: BloodInspectInputs) -> dict[str, Any]:
    """Read Blood's own documentation and code map: action=show (one definition, with --docs),
    action=map (signatures and structure of paths/globs), action=guide (offline topic guide)."""
    blood, error = _blood_for(ctx)
    if error:
        return error
    args = inputs.model_dump()
    action = args["action"]
    if action == "guide":
        topic = str(args.get("topic") or "list")
        argv = ["guide", topic] + (["--json"] if args.get("as_json") else [])
        raw = run_blood(blood, argv, Path.cwd(), _timeout(args, ctx))
        if not raw.get("ok", False):
            return _failure(raw)
        out, out_clipped = _clip(raw.get("stdout", ""), 16000)
        payload: dict[str, Any] = {
            "ok": raw["exit_code"] == 0,
            "exit_code": raw["exit_code"],
            "topic": topic,
            "stdout": out,
            "truncated": out_clipped,
        }
        if args.get("as_json"):
            parsed = _parse_json_text(raw.get("stdout", ""))
            if parsed is not None:
                text, _ = _clip(str(parsed.get("text") or ""), 12000)
                payload["report"] = {"topic": parsed.get("topic") or topic, "text": text}
        return payload
    cwd, error = _resolve_cwd(args)
    if error:
        return error
    argv = [action]
    query = str(args.get("query") or "").strip()
    if query:
        argv.append(query)
    if action == "show":
        for flag in ("docs", "sig", "callers", "expanded"):
            if args.get(flag):
                argv.append("--" + flag)
    else:  # map
        for flag in ("sig", "docs", "all", "deps", "outline"):
            if args.get(flag):
                argv.append("--" + flag)
        if args.get("kind"):
            argv += ["--kind", str(args["kind"])]
    if args.get("as_json"):
        argv.append("--json")
    raw = run_blood(blood, argv, cwd, _timeout(args, ctx))
    if not raw.get("ok", False):
        return _failure(raw)
    out, out_clipped = _clip(raw.get("stdout", ""), 16000)
    err, err_clipped = _clip(raw.get("stderr", ""))
    payload: dict[str, Any] = {
        "ok": raw["exit_code"] == 0,
        "exit_code": raw["exit_code"],
        "action": action,
        "stdout": out,
        "stderr": err,
    }
    if args.get("as_json"):
        parsed = _parse_json_value(raw.get("stdout", ""))
        if isinstance(parsed, list) and action == "map":
            rows = []
            for item in parsed[:300]:
                if isinstance(item, dict):
                    rows.append({
                        "name": item.get("name"), "kind": item.get("kind"),
                        "file": item.get("file"), "sig": item.get("sig"),
                    })
            payload["report"] = {"items": rows, "total": len(parsed)}
        elif isinstance(parsed, dict) and action == "show":
            text, _ = _clip(str(parsed.get("text") or ""), 12000)
            payload["report"] = {
                "ok": parsed.get("ok"), "name": parsed.get("name"),
                "hash": parsed.get("hash"), "text": text,
            }
    if out_clipped or err_clipped:
        payload["truncated"] = True
    return payload


@plugin.tool(toolset=TOOLSET, emoji="🩸", summary="Manage Blood package dependencies")
def blood_pkg(ctx: ToolCall, inputs: BloodPkgInputs) -> dict[str, Any]:
    """Run `blood pkg add|remove|update|lock|fetch|why|info` in a Blood project. `add` takes a
    source (a Blood package name such as csv, github:owner/repo@v1.0.0, or a local ../lib path);
    remove, why and info take the dependency NAME; update takes an optional NAME; lock and fetch
    take none. After `add`, run `lock` to write package.lock. add / update / lock / fetch may ask
    the blood binary to download packages — pass offline=true (or dry_run=true) to forbid that."""
    blood, error = _blood_for(ctx)
    if error:
        return error
    args = inputs.model_dump()
    action = args["action"]
    name = str(args.get("name") or "").strip()
    if action in ("add", "remove", "why", "info") and not name:
        return _err("missing_argument", f"blood pkg {action} needs a package name in `name`")
    # `blood pkg search [QUERY...]` reads the built-in catalog: no workspace needed, and each
    # query word is its own argument (`blood pkg search csv yaml`).
    cwd, error = _resolve_cwd(args, require_project=action != "search")
    if error:
        return error
    if action == "search":
        argv = ["pkg", "search", *name.split()]
    else:
        argv = ["pkg", action]
        if name:
            argv.append(name)
    if args.get("test"):
        argv.append("--test")
    if str(args.get("dep_name") or "").strip():
        argv += ["--name", str(args["dep_name"]).strip()]
    if str(args.get("path") or "").strip():
        argv += ["--path", str(args["path"]).strip()]
    for flag in ("tag", "branch", "rev"):
        value = str(args.get(flag) or "").strip()
        if value:
            argv += ["--" + flag, value]
    for cap in args.get("caps") or []:
        cap_text = str(cap).strip()
        if cap_text:
            argv += ["--caps", cap_text]
    if args.get("allow_ffi"):
        argv.append("--allow-ffi")
    for callback in args.get("allow_callbacks") or []:
        cb_text = str(callback).strip()
        if cb_text:
            argv += ["--allow-callback", cb_text]
    if args.get("dry_run"):
        argv.append("--dry-run")
    if args.get("offline"):
        argv.append("--offline")
    raw = run_blood(blood, argv, cwd, _timeout(args, ctx))
    if not raw.get("ok", False):
        return _failure(raw)
    out, out_clipped = _clip(raw.get("stdout", ""))
    err, err_clipped = _clip(raw.get("stderr", ""))
    payload: dict[str, Any] = {
        "ok": raw["exit_code"] == 0,
        "exit_code": raw["exit_code"],
        "action": action,
        "project": str(cwd),
        "stdout": out,
        "stderr": err,
    }
    if "mirror unavailable offline" in (out + err).lower():
        payload["hint"] = (
            "Blood has not fetched its package mirror yet (a fresh machine or cache): call "
            "blood_pkg again with the same arguments and offline=false — dry_run=true is enough — "
            "to populate it; offline works after that one online run."
        )
    if out_clipped or err_clipped:
        payload["truncated"] = True
    return payload


@plugin.tool(toolset=TOOLSET, emoji="🩸", summary="Benchmark Blood functions")
def blood_bench(ctx: ToolCall, inputs: BloodBenchInputs) -> dict[str, Any]:
    """Run `blood bench`: benchmarks every public `bench_*` function (`fn bench_x(mut b:
    std.perf.Bencher) -> u64`) in the project, or only the targets given, and returns the table
    (median / p95 ns per iteration, peak RSS). `save` a tag, then `compare` against it to see
    whether a change regressed (exit code 2 when instructions, allocations or copies rise)."""
    blood, error = _blood_for(ctx)
    if error:
        return error
    args = inputs.model_dump()
    cwd, error = _resolve_cwd(args)
    if error:
        return error
    argv = ["bench"]
    for target in args.get("targets") or []:
        if str(target).strip():
            argv.append(str(target).strip())
    if str(args.get("filter") or "").strip():
        argv += ["-k", str(args["filter"]).strip()]
    for key, flag in (("samples", "--samples"), ("warmup_ms", "--warmup-ms"), ("min_ms", "--min-ms")):
        value = args.get(key)
        if value is not None:
            argv += [flag, str(int(value))]
    if args.get("hw"):
        argv.append("--hw")
    if str(args.get("compare") or "").strip():
        argv += ["--compare", str(args["compare"]).strip()]
    if str(args.get("save") or "").strip():
        argv += ["--save", str(args["save"]).strip()]
    if args.get("as_json"):
        argv.append("--json")
    raw = run_blood(blood, argv, cwd, _timeout(args, ctx))
    if not raw.get("ok", False):
        return _failure(raw)
    out, out_clipped = _clip(raw.get("stdout", ""))
    err, err_clipped = _clip(raw.get("stderr", ""))
    payload: dict[str, Any] = {
        "ok": raw["exit_code"] == 0,
        "exit_code": raw["exit_code"],
        "project": str(cwd),
        "stdout": out,
        "stderr": err,
    }
    report = None
    if args.get("as_json"):
        parsed = _parse_json_text(raw.get("stdout", ""))
        if parsed is not None:
            report = parse_bench_report(parsed)
            payload["report"] = report
    no_bench = "no benchmark functions found" in (out + err) or (
        report is not None and report.get("error") == "no_benchmarks"
    )
    if no_bench:
        payload["hint"] = (
            "no `bench_*` functions in this project: add one as "
            "`pub fn bench_<name>(mut b: std.perf.Bencher) -> u64 { ... while b.step() { ... } }`"
        )
    if out_clipped or err_clipped:
        payload["truncated"] = True
    return payload


@plugin.tool(toolset=TOOLSET, emoji="🩸", summary="Profile a Blood program")
def blood_profile(ctx: ToolCall, inputs: BloodProfileInputs) -> dict[str, Any]:
    """Run `blood profile [ENTRY] [TARGET...]`: compile, run and diagnose a program (run
    checksums, findings such as surviving trap/bounds calls, hot functions). With json=true the
    result carries a trimmed structured `report` (verdict, runs, findings)."""
    blood, error = _blood_for(ctx)
    if error:
        return error
    args = inputs.model_dump()
    cwd, error = _resolve_cwd(args)
    if error:
        return error
    argv = ["profile"]
    entry = str(args.get("entry") or "").strip()
    if entry:
        argv.append(entry)
    for target in args.get("targets") or []:
        if str(target).strip():
            argv.append(str(target).strip())
    if args.get("release"):
        argv.append("--release")
    if args.get("sample"):
        argv.append("--sample")
    if args.get("lines"):
        argv.append("--lines")
    if str(args.get("callers") or "").strip():
        argv += ["--callers", str(args["callers"]).strip()]
    if args.get("alloc"):
        argv.append("--alloc")
    for key, flag in (("limit", "--limit"), ("runs", "--runs"), ("warmup", "--warmup"), ("bytes_count", "--bytes")):
        value = args.get(key)
        if value is not None:
            argv += [flag, str(int(value))]
    for key, flag in (("save", "--save"), ("compare", "--compare"), ("against", "--against"),
                      ("fn", "--fn"), ("threads", "--threads"), ("allow_exit", "--allow-exit"),
                      ("target", "--target")):
        value = str(args.get(key) or "").strip()
        if value:
            argv += [flag, value]
    if args.get("prove"):
        argv.append("--prove")
    if args.get("heap_live"):
        argv.append("--heap-live")
    if args.get("no_checksum"):
        argv.append("--no-checksum")
    if args.get("as_json"):
        argv.append("--json")
    run_args = [str(a) for a in args.get("args") or []]
    if run_args:
        argv.append("--")
        argv += run_args
    raw = run_blood(blood, argv, cwd, _timeout(args, ctx))
    if not raw.get("ok", False):
        return _failure(raw)
    out, out_clipped = _clip(raw.get("stdout", ""))
    err, err_clipped = _clip(raw.get("stderr", ""))
    payload: dict[str, Any] = {
        "ok": raw["exit_code"] == 0,
        "exit_code": raw["exit_code"],
        "project": str(cwd),
        "stdout": out,
        "stderr": err,
    }
    if args.get("as_json"):
        parsed = _parse_json_text(raw.get("stdout", ""))
        if parsed is not None:
            report = parse_profile_report(parsed)
            payload["report"] = report
            if report.get("failure"):
                payload["ok"] = False
    if out_clipped or err_clipped:
        payload["truncated"] = True
    return payload


@plugin.tool(toolset=TOOLSET, emoji="🩸", summary="Rewrite Blood code for an upgrade")
def blood_rewrite(ctx: ToolCall, inputs: BloodRewriteInputs) -> dict[str, Any]:
    """Run `blood rewrite`: list the built-in passes (action=list), preview the diff of a compiler
    version upgrade (`to_version`, optional `from_version`), one pass (`pass_name`) or a RULES.blood
    script (`rules`), and write it only with `action="apply"` (`--apply`). Preview is the default
    and edits no files; `allow_dirty` permits a dirty git worktree."""
    blood, error = _blood_for(ctx)
    if error:
        return error
    args = inputs.model_dump()
    action = args["action"]
    argv = ["rewrite"]
    if action == "list":
        argv.append("--list")
        cwd = Path.cwd()
    else:
        cwd, error = _resolve_cwd(args)
        if error:
            return error
        to_version = str(args.get("to_version") or "").strip()
        from_version = str(args.get("from_version") or "").strip()
        pass_name = str(args.get("pass_name") or "").strip()
        rules = str(args.get("rules") or "").strip()
        if not (to_version or pass_name or rules):
            return _err("missing_argument", 'blood rewrite needs `to_version`, `pass_name` or `rules` (or action="list")')
        if to_version:
            argv += ["--to", to_version]
        if pass_name:
            argv += ["--pass", pass_name]
        if rules:
            argv.append(rules)
        if from_version:
            argv += ["--from", from_version]
        if action == "apply":
            argv.append("--apply")
        if args.get("allow_dirty"):
            argv.append("--allow-dirty")
        for d in args.get("dirs") or []:
            if str(d).strip():
                argv += ["--in", str(d).strip()]
    raw = run_blood(blood, argv, cwd, _timeout(args, ctx))
    if not raw.get("ok", False):
        return _failure(raw)
    out, out_clipped = _clip(raw.get("stdout", ""), 16000)
    err, err_clipped = _clip(raw.get("stderr", ""))
    payload: dict[str, Any] = {
        "ok": raw["exit_code"] == 0,
        "exit_code": raw["exit_code"],
        "action": action,
        "project": str(cwd),
        "stdout": out,
        "stderr": err,
    }
    if action == "list":
        payload["passes"] = [line.strip() for line in raw.get("stdout", "").splitlines() if line.strip()]
        payload["applied"] = False
    else:
        payload["applied"] = action == "apply" and raw["exit_code"] == 0
    if out_clipped or err_clipped:
        payload["truncated"] = True
    return payload


@plugin.tool(toolset=TOOLSET, emoji="🩸", summary="Prune the Blood compiler cache")
def blood_cache(ctx: ToolCall, inputs: BloodCacheInputs) -> dict[str, Any]:
    """Run `blood cache prune [--max-gb N] [--dry-run]` to report or delete compiler cache
    entries (in ~/.cache/blood or %LOCALAPPDATA%\\blood\\cache). `dry_run=true` only reports the
    size; `report` carries entries, freed and remaining when blood prints them."""
    blood, error = _blood_for(ctx)
    if error:
        return error
    args = inputs.model_dump()
    argv = ["cache", "prune"]
    if args.get("max_gb") is not None:
        argv += ["--max-gb", str(int(args["max_gb"]))]
    if args.get("dry_run"):
        argv.append("--dry-run")
    if args.get("as_json"):
        argv.append("--json")
    raw = run_blood(blood, argv, Path.cwd(), _timeout(args, ctx))
    if not raw.get("ok", False):
        return _failure(raw)
    out, out_clipped = _clip(raw.get("stdout", ""))
    err, err_clipped = _clip(raw.get("stderr", ""))
    payload: dict[str, Any] = {
        "ok": raw["exit_code"] == 0,
        "exit_code": raw["exit_code"],
        "action": args["action"],
        "dry_run": bool(args.get("dry_run")),
        "stdout": out,
        "stderr": err,
    }
    report: dict[str, Any] = {}
    if args.get("as_json"):
        parsed = _parse_json_text(raw.get("stdout", ""))
        if parsed is not None:
            report = {
                "entries": parsed.get("removed_entries"),
                "freed_bytes": parsed.get("freed_bytes"),
                "remaining_bytes": parsed.get("remaining_bytes"),
                "unmanaged_bytes": parsed.get("unmanaged_bytes"),
                "total_before": parsed.get("total_before"),
                "cap_bytes": parsed.get("cap_bytes"),
                "scanned_entries": parsed.get("scanned_entries"),
                "dry_run": parsed.get("dry_run"),
                "disabled": parsed.get("disabled"),
            }
    if not report:
        report = parse_cache_prune(raw.get("stdout", ""), raw.get("stderr", ""))
    if report:
        payload["report"] = report
    if out_clipped or err_clipped:
        payload["truncated"] = True
    return payload


@plugin.tool(toolset=TOOLSET, emoji="🩸", summary="Check for a newer Blood compiler")
def blood_update_check(ctx: ToolCall, inputs: BloodUpdateCheckInputs) -> dict[str, Any]:
    """Run `blood update --check`: ask the release endpoint whether a newer compiler exists and
    report state current | update_available | error (exit 0, 1, 2). It downloads nothing. This is
    the one tool whose whole job is a network request by the blood binary (User-Agent +
    If-None-Match); set BLOOD_OFFLINE=1 in the environment to forbid it, which turns the answer
    into state=error. Never installs an update."""
    blood, error = _blood_for(ctx)
    if error:
        return error
    raw = run_blood(blood, ["update", "--check"], None, _timeout(inputs.model_dump(), ctx, default=60))
    if not raw.get("ok", False):
        return _failure(raw)
    out, out_clipped = _clip(raw.get("stdout", ""))
    err, err_clipped = _clip(raw.get("stderr", ""))
    payload: dict[str, Any] = parse_update_check(raw.get("exit_code"), out, err)
    payload["stdout"] = out
    payload["stderr"] = err
    if out_clipped or err_clipped:
        payload["truncated"] = True
    return payload


@plugin.tool(toolset=TOOLSET, emoji="🩸", summary="List or pin Blood compiler versions")
def blood_toolchain(ctx: ToolCall, inputs: BloodToolchainInputs) -> dict[str, Any]:
    """Run `blood toolchain`: list installed compilers (local), or `use X.Y.Z` to write the
    `toolchain:` pin into this project's workspace.blood / package.blood, `install X.Y.Z` to
    download a version, `default X.Y.Z` to point ~/.blood/bin/blood at it. `install` and `default`
    download compilers and are not supported on Windows yet; `use` refuses to download without a
    terminal, so under this plugin it only pins a version that is already installed."""
    blood, error = _blood_for(ctx)
    if error:
        return error
    args = inputs.model_dump()
    action = args["action"]
    version = str(args.get("version") or "").strip()
    if action != "list" and not version:
        return _err("missing_argument", f"blood toolchain {action} needs `version`, e.g. 0.0.25")
    if action == "use":
        cwd, error = _resolve_cwd(args)
        if error:
            return error
    else:
        cwd = None
    argv = ["toolchain", action]
    if version:
        argv.append(version)
    raw = run_blood(blood, argv, cwd, _timeout(args, ctx))
    if not raw.get("ok", False):
        return _failure(raw)
    out, out_clipped = _clip(raw.get("stdout", ""))
    err, err_clipped = _clip(raw.get("stderr", ""))
    payload: dict[str, Any] = {
        "ok": raw["exit_code"] == 0,
        "exit_code": raw["exit_code"],
        "action": action,
        "version": version,
        "stdout": out,
        "stderr": err,
    }
    if action == "use":
        payload["project"] = str(cwd)
    if out_clipped or err_clipped:
        payload["truncated"] = True
    return payload


def _status_text(blood: str) -> str:
    """One-screen toolchain report shared by /blood (no args) and the blood_status tool."""
    raw = run_blood(blood, ["--version"], None, 60)
    version = (raw.get("stdout") or raw.get("stderr") or "").strip() or "unknown"
    return "\n".join([
        f"blood: {blood}",
        f"version: {version}",
        f"clang: {_clang_path() or 'not found'}",
        f"lld-link: {_which_tool('lld-link') or 'not found'}",
        f"windows_sdk: {_windows_sdk_version() or 'not found'}",
        f"msvc_crt: {_msvc_crt_lib() or 'not found'}",
    ])


_SLASH_HELP = """BLOODMES — Blood compiler slash command

  /blood                      toolchain status (version, clang, lld-link, SDK, MSVC CRT)
  /blood help                 this list
  /blood status               same as no arguments
  /blood test [args]          blood test, with a parsed summary line on top
  /blood check | lint [args]  blood check / blood lint
  /blood build [args]         blood build
  /blood run [args]           blood run
  /blood bench [args]         blood bench
  /blood profile [args]       blood profile
  /blood show | map | guide   blood show / map / guide
  /blood pkg <args>           blood pkg add|remove|update|lock|fetch|why|info
  /blood new <path>           blood new
  /blood rewrite [args]       blood rewrite (list / preview / apply)
  /blood cache [args]         blood cache prune
  /blood toolchain [args]     blood toolchain list|use|install|default
  /blood update-check         blood update --check
  /blood reset [all]          clear the consecutive-failure counters (current project, or all)

Everything after the verb is passed to `blood` verbatim (quote paths with spaces).
Runs in the nearest package.blood/workspace.blood project at or above the working directory,
or the working directory itself when there is none; timeout is the plugin's timeout_seconds,
clamped to 1800 s like the tools. The same work is available to the model through the blood_* tools."""


@plugin.command("blood", "Drive the Blood compiler: /blood status | test | check | build | run | ...",
                args_hint="<verb> [args]", argument_mode="text")
def blood_slash(ctx: CommandContext, raw_args: str) -> str:
    """Run a blood command from chat without the model: `/blood status` (default), `/blood help`,
    or any blood verb with its arguments passed through verbatim (`/blood test -k division`,
    `/blood build hello.main -o hello.exe`)."""
    raw = (raw_args or "").strip()
    blood, error = _blood_for(ctx)
    if error:
        return f"{error.get('error')}: {error.get('message')}"
    if not raw or raw.lower() in ("help", "-h", "--help", "?"):
        return _SLASH_HELP
    try:
        argv = shlex.split(raw, posix=True)
    except ValueError as exc:
        return f"could not parse arguments: {exc}"
    if not argv:
        return _SLASH_HELP
    verb, rest = argv[0].lower(), argv[1:]
    if verb == "status":
        return _status_text(blood)
    if verb == "reset":
        scope_all = any(w.lower() == "all" for w in rest)
        cwd_now, _ = _resolve_cwd({}, require_project=False)
        store = load_attempts(ctx)
        if scope_all:
            cleared = len(store)
            store = {}
        else:
            keys = [k for k, v in store.items() if isinstance(v, dict) and v.get("project") == str(cwd_now)]
            cleared = len(keys)
            for k in keys:
                store.pop(k, None)
        save_attempts(ctx, store)
        where = "all projects" if scope_all else str(cwd_now)
        return f"cleared {cleared} retry counter(s) for {where}; run /blood test to try again."
    if verb in ("update-check", "update_check"):
        verb, rest = "update", ["--check"] + rest
    cwd, _ = _resolve_cwd({}, require_project=False)
    # Same timeout rule as the tools: timeout_seconds, clamped to MAX_TIMEOUT. A hard 300 s cap
    # here killed `/blood build --release` and `/blood bench` on real projects while the setting
    # allowed 1800 s.
    timeout = _timeout({}, ctx)
    rawrun = run_blood(blood, [verb] + rest, cwd, timeout)
    if not rawrun.get("ok", False):
        return f"{rawrun.get('error')}: {rawrun.get('message')}"
    stdout = rawrun.get("stdout") or ""
    stderr = rawrun.get("stderr") or ""
    lines: list[str] = []
    if verb == "test":
        summary = parse_test_summary(stdout, stderr)
        if summary is not None:
            verdict = "ok" if summary["failed"] == 0 and summary["picked"] > 0 and summary["refused"] < summary["picked"] else "fail"
            lines.append(
                f"blood test {verdict}: listed={summary['listed']} picked={summary['picked']} "
                f"executed={summary['executed']} passed={summary['passed']} failed={summary['failed']} "
                f"skipped={summary['skipped']} refused={summary['refused']}"
            )
    if not lines:
        lines.append(f"blood {' '.join(argv)} -> exit {rawrun['exit_code']}")
    body, clipped = _clip((stdout + stderr).strip(), 3500)
    if body:
        lines.append(body)
    if clipped:
        lines.append("[output truncated]")
    return "\n".join(lines)


__all__ = ["plugin", "blood_slash", "PLUGIN_NAME", "TOOLSET"]

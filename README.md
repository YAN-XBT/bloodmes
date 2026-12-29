![BLOODMES — Blood plugin for Hermes Agent](docs/banner.jpg)

# BLOODMES

A [Hermes Agent](https://github.com/NousResearch/hermes-agent) plugin that drives the
[Blood](https://github.com/anomalyco/blood) language compiler (`blood-lang.org`) from chat —
fifteen typed tools declared with the Hermes Python SDK (`hermes_sdk`), a `/blood` slash
command, argv-only execution, no network calls of the plugin's own.

```bash
hermes plugins install YAN-XBT/bloodmes
hermes plugins enable bloodmes
```

## Tools

| Tool | What it does |
|---|---|
| `blood_status` | Finds the `blood` executable, reports its version, whether `clang` / `lld-link` are reachable, and (Windows) the Windows SDK version + MSVC `vcruntime.lib` |
| `blood_new` | `blood new <path>` — creates a project (`--name`, `--lib`, `--workspace`) |
| `blood_test` | `blood test` with parsed `picked / executed / passed / failed / skipped / refused` counts. Flags: `fuzz`, `seeds`, `replay`, `trace`, `fail_fast` (`-x`), `show_output`, `slowest`, `exact`, `tag`, `skip_tag`, `trials`, `timeout`, `update`, `last`, `failed`, `guard`, `sanitizer` (`--asan/--tsan/--ubsan`), `dev`, `json`; retry limit `max_attempts` (default 3) / `reset_attempts` (see below). `fuzz`/`trace` switch to `engine: "vm"` automatically |
| `blood_check` | `blood check` or `blood lint` (`--fix`, `--dry-run`, `--dead`, `--entry`, `json`) |
| `blood_build` | `blood build [ENTRY] [-o OUT] [--emit exe\|dylib\|cdylib\|staticlib\|ir] [--dev\|--release] [--opt 0-3\|s\|z] [--lto off\|thin\|full] [--asan/--tsan/--ubsan] [--symbols] [--emit-header PATH] [--pgo off\|generate[=DIR]\|use=PATH] [--rt-prefix NAME] [--target …]` |
| `blood_run` | `blood run [ENTRY] [--dev\|--release] [--symbols] [--target …] [-- ARGS…]` |
| `blood_inspect` | `blood show`, `blood map`, `blood guide` — signatures, docs, code maps, offline guides; `json` returns a trimmed `report` (map rows / show text / guide text) |
| `blood_load` | `blood load [--stage-only]` — bind the package or workspace checkout to the compiler store |
| `blood_profile` | `blood profile` — runtime/compiler diagnosis of an entry: `release`, `sample`, `lines`, `callers`, `alloc`, `limit`, `runs`, `warmup`, `save`, `compare`, `against`, `fn`, `threads`, `prove`, `heap_live`, `no_checksum`, `allow_exit`, `bytes`, `target`, `args`, `json` |
| `blood_pkg` | `blood pkg add\|remove\|update\|lock\|fetch\|why\|info\|search` — dependencies (`--test`, `--caps`, `--allow-ffi`, `--dry-run`, `--offline`, Git `--tag/--branch/--rev`); `search` reads the built-in catalog offline and needs no project |
| `blood_bench` | `blood bench` — run the project's `bench_*` functions (`-k`, `--samples`, `--min-ms`, `--save`, `--compare`, `json`) |
| `blood_rewrite` | `blood rewrite` — `action: list` shows built-in passes, `preview` (default) shows the diff of a version upgrade (`to_version`, `from_version`), one pass (`pass_name`) or a `rules` script, and `apply` writes it (`--apply`, `--allow-dirty`, `--in DIR`). Preview edits nothing. Linux/macOS only (blood refuses it on Windows) |
| `blood_cache` | `blood cache prune` — report or delete compiler cache entries (`dry_run`, `max_gb`, `json` → entries, freed / remaining bytes, cap) |
| `blood_update_check` | `blood update --check` — is a newer compiler out? (`state`: `current` \| `update_available` \| `error`; downloads nothing) |
| `blood_toolchain` | `blood toolchain list\|use\|install\|default` — list compilers or write the `toolchain:` pin into the project |

It also ships Blood's official agent skill (registered as `bloodmes:blood`).

## Slash command `/blood`

Works without the model (even when tools are hidden):

```
/blood                       toolchain status (version, clang, lld-link, SDK, MSVC CRT)
/blood help                  list the verbs
/blood test [-k name]        blood test + a parsed summary line on top
/blood check | lint          blood check / blood lint
/blood build hello.main -o hello.exe
/blood run hello.main -- a b
/blood bench | profile | guide std | show ... | map ...
/blood pkg why | add ...     blood pkg ...
/blood new "C:/work/hello"   blood new
/blood rewrite ... | cache prune | toolchain ... | update-check
/blood reset [all]           clear the blood_test consecutive-failure counters
```

Everything after the verb goes to `blood` verbatim (quote paths with spaces). It runs in the
nearest `package.blood`/`workspace.blood` project at or above the working directory, otherwise the
working directory; timeout is `timeout_seconds`, clamped to 1800 s like the tools.

## Retry limit on `blood_test`

`blood_test` counts **consecutive failed runs** for each project + test selection (targets, `-k`
filter, `exact`, tags) in the plugin data directory (`test_attempts.json`):

- A run counts only when `blood test` actually ran and tests failed (`failed > 0`). It stores the
  failing test and its last error.
- A passing run resets the count to zero (and removes the record).
- When the count reaches `max_attempts` (default **3**; pass `max_attempts` per call, 1–100): the
  run that hit the limit returns `stop: true`, `error: "retry_limit_reached"`, `failing_test`,
  `last_error`, `attempts`, `attempts_left`, and a `message` telling Hermes to stop and report to
  the user. The **next** call for that selection does not run `blood test` at all: it returns
  `blocked: true`, `error: "retry_limit_reached"` with the same failing test / last error / attempt
  count and the reset instructions.
- `list_only: true` (just listing tests) is never blocked and never changes the count.
- **Setup errors never count**: Blood missing (`blood_not_found`), timeout / OS errors, a compiler
  error or missing Clang (`could not start clang`), an offline mirror, no tests matched (exit 2) —
  none of them are recorded as attempts.
- **Reset and continue**: after the user says to go on, call `blood_test` with
  `reset_attempts: true` (the count is cleared and the run counts as attempt 1 if it fails again),
  or the user can run `/blood reset` (current project) / `/blood reset all`.

## Why a plugin instead of just a skill

- **One round trip, typed arguments** — no shell quoting, no `export PATH=…` per call.
- **Finds the compiler** even when the host process PATH predates the install: PATH, then the
  standard install dirs, then (Windows) the user PATH from the registry.
- **Parsed results** — `blood_test` returns structured counts, plus a hint when a test is refused
  because of the engine (`seed`/`Tape` property tests and `Deterministic` task tests need
  `engine: "vm"`; host-effect tests such as `dbg`, `MemFs`, `Stdio` need `engine: "native"`).
  `json: true` on `blood_test`, `blood_check`, `blood_bench`, `blood_profile`, `blood_inspect`
  and `blood_cache` returns a trimmed `report` (counts, tests, findings, rows) instead of text.
- **Safe execution** — argv lists only (`shell=False`), per-call timeout, output clipping, runs in
  the resolved project directory (nearest `package.blood`/`workspace.blood`).
- **Network is opt-in by design** — the plugin's own code never opens a socket. `blood_pkg`
  (add / update / lock / fetch), `blood_update_check` and `blood_toolchain` (install / default)
  ask the `blood` binary to reach the network because that is what those tools exist for;
  `blood_pkg` takes `offline: true` / `dry_run: true` to forbid it, and every other tool is local.

## Settings (`plugins.entries.bloodmes.settings`)

| Key | Default | Meaning |
|---|---|---|
| `blood_path` | `""` | Explicit path to `blood` / `blood.exe`; empty = PATH, then standard install dirs |
| `default_engine` | `native` | `native` or `vm` |
| `timeout_seconds` | `300` | Per-command timeout (capped at 1800) |

```bash
hermes config set plugins.entries.bloodmes.settings.blood_path "C:/Users/me/AppData/Local/Programs/Blood/bin/blood.exe"
```

## Requirements

- Hermes Agent `>= 1.1.0` (the release that ships `hermes_sdk`).
- A local Blood installation (release `0.0.25` or newer):
  Windows → `tools/install/install.ps1`; macOS/Linux → `install.sh`.
- Native builds: Clang 16+ and (Windows) MSVC Build Tools + Windows SDK. `engine: "vm"` tests and
  `blood guide`/`blood show` work without a linker.

## Troubleshooting

- **`blood_not_found`** — install Blood (or `brew`/`install.sh`/`install.ps1`), then set
  `blood_path` if it lives somewhere unusual. On Windows the plugin also reads the user PATH from
  `HKCU\Environment` and `%LOCALAPPDATA%\Programs\Blood\bin`.
- **`blood test` says Clang is missing** (`could not start clang.exe`) — install LLVM/Clang 16+
  and `lld-link` (Windows: `winget install LLVM.LLVM`), or pass `engine: "vm"` for tests that do
  not need a browser-native build.
- **Property tests or `Tape`/`Deterministic` tasks are refused** — they need `engine: "vm"`.
  `fuzz` and `trace` set it automatically; asking for `fuzz` with `engine: "native"` returns
  `bad_argument`.
- **`--fuzz`/`--trace` with `-k`** — `--trace` wants exactly one test target (positional) or
  `replay`, so pass `targets: ["file.blood"]` instead of a `-k` filter.
- **`blood rewrite` fails on Windows** — Blood refuses rewrite there: `blood rewrite requires
  Linux or macOS on a live filesystem`. `action: "list"` still works everywhere; preview/apply
  need Linux, macOS or WSL.
- **A link fails on Windows** — call `blood_status` first: it reports `windows_sdk` and
  `msvc_crt`. Missing values mean the Windows SDK or MSVC Build Tools C++ workload is not
  installed (needed by `lld-link`).
- **Cache growing** — `blood_cache` with `action: "prune"`, `dry_run: true`, `json: true` reports
  entries and bytes; drop `dry_run` to delete (cache lives in `~/.cache/blood`,
  `%LOCALAPPDATA%\blood\cache` on Windows).
- **Output is long** — responses are clipped at ~12k characters (`truncated: true`); use `-k`,
  `targets`, or `json: true` to narrow.

## Verified

Tested on Windows 11 x86-64 with Blood `0.0.25` and Hermes `v1.1.2`, and on Linux x86-64
(Ubuntu 24.04, clang 18.1.3) with Blood `0.0.26` and Hermes `v1.1.2`:

- `python tests/test_blood.py` (with Hermes Agent's Python, or `PYTHONPATH` pointing at the
  Hermes checkout) — **23/23**. Uses
  the SDK's `TestHost` + `FakeServices` and the real `blood`
  CLI against a throwaway project: `new`, `test`, `test --list`, `test --json`, `check`, `lint`,
  `lint --json`, `lint --dead`, `run`, `run --dev`, `build`, a failing test reported as `failed=1`,
  `pkg add --dry-run --offline`, `pkg why`, `toolchain list`, `bench` (empty project and a real
  `bench_*` function, table and `--json`), `profile --json`, `fuzz` on a property test, `inspect`
  (`map`/`show`/`guide` with `--json`), `cache prune --dry-run --json`, `rewrite --list`, the `/blood`
  slash command (`help`, `status`, `test`, `test -k greets`, `check`, `guide`, `new`, bad verb), and
  the retry limit (limit reached / blocked without running, reset after a pass, manual reset via
  `reset_attempts` and `/blood reset`, setup errors not counted, per-selection counters); plus unit
  tests for every argv shape (all new flags, `pkg search`, `load`), the `update --check`
  exit-code states, the mirror-offline hint, the JSON report parsers (`test`, `lint`, `bench`,
  `profile`, `cache`), the `/blood` timeout rule (1200 / 1800 clamp / 300), `BLOOD_CC` in
  `blood_status` and the stale retry-counter prune.
- CI: `.github/workflows/tests.yml` runs the suite on every push to `main` and every pull request
  (clang+lld, Blood from install.sh, `pydantic`, a shallow `hermes-agent` checkout for
  `hermes_sdk`; a step asserts the SDK imports so a silent SKIP cannot pass as green).
- `hermes plugins doctor <dir> --ci` — `registrations: 15 tool(s), 0 hook(s)`; the `/blood` slash
  command is declared on the same `Plugin` object (`SlashCommand` extension, asserted by the tests).
- `hermes plugins validate <dir> --require-sdk` — passed (SDK declarations match, security scan
  safe, declared tools match, no core overrides).
- Every tool exercised from a live session via `hermes chat -q`.

The suite also passes on Linux x86-64 once Blood's package mirror has been cached — the first
`blood pkg add` without `--offline` fetches it. On a clean machine the offline probe fails with
`Git mirror unavailable offline`; the test then retries the dry-run without `offline`, and skips
the probe if even that cannot reach the network. `blood_rewrite` preview/apply are tested live
only on Linux/macOS (on Windows the test asserts blood's refusal message).

Resolution on Linux/macOS follows Blood's standard install locations (`~/.blood/bin/blood`,
`~/.local/blood/blood`, PATH). The suite has not been run on macOS yet.

## Tests

```bash
python tests/test_blood.py
```

Loads the package by path, imports `hermes_sdk` (from Hermes Agent's Python or the checkout next to
it), checks that `plugin.yaml` lists exactly the declarations the SDK `Plugin` exports, then drives
`plugin.tools` through `TestHost`/`FakeServices`. Tests that need the real compiler skip cleanly
when no `blood` is found; without `hermes_sdk` the suite prints SKIP and exits 0.

## What it touches

- Runs the local `blood` binary as a subprocess (argv list, `shell=False`) inside the project dir.
- Reads: the plugin's bundled skill files; on Windows the `HKCU\Environment\Path` value to locate a
  fresh install.
- Writes: nothing of its own beyond the user's own Blood commands (`blood new`, `blood build -o`,
  `blood lint --fix`, `blood rewrite --apply`, `blood pkg add/remove`, `blood toolchain use`,
  `blood cache prune` write where Blood writes).
- Network: none in the plugin's own code. `blood_update_check` runs `blood update --check` (one
  request to the release endpoint, nothing downloaded); `blood_pkg` and `blood_toolchain` pass
  `--offline` / `offline: true` through to blood when you ask for it. No credentials, no telemetry.

## Layout

```
plugin.yaml        manifest (tools, settings)
docs/banner.jpg    1200x600 catalog banner
__init__.py        hermes_sdk.Plugin with fifteen @plugin.tool declarations + plugin.skill("blood", ...)
skills/blood/      bundled official Blood skill (MIT, from anomalyco/blood)
tests/test_blood.py
```

## License

MIT — see [LICENSE](LICENSE). The bundled skill text belongs to the Blood project (MIT).

# CLI installation and project use

Requires Python 3.10+ and a separately installed SEGGER J-Link Software Pack.

## Install once, use across projects

```text
uv tool install --upgrade "openjlink[modbus] @ git+https://github.com/ruiwarn/OpenJlink.git"
openjlink --version
```

If `uv` is missing on Windows where PowerShell blocks `.ps1` scripts, run the official installer via `powershell -NoProfile -ExecutionPolicy Bypass -Command "..."`. Run `uv tool update-shell` if the tool bin directory is not yet on `PATH`.

For local source fallback without global installation, `python scripts/setup_runtime.py` creates `.venv` (automatically falling back to `%LOCALAPPDATA%/openjlink/.venv` or `~/.cache/openjlink/.venv` when the Skill directory is read-only), and `python <Skill-dir>/scripts/run.py ...` runs it.

OpenJlink auto-discovers SEGGER shared libraries (`JLink_x64.dll`, `libjlinkarm.dylib`, `libjlinkarm.so`) and `JLinkDevices.xml` across standard install paths, `PATH`, Windows Registry, and `OPENJLINK_DLL_PATH` / `OPENJLINK_DEVICES_XML`.

## One-shot commands and persistent sessions

```text
openjlink inspect-environment --compact
openjlink inspect-device --device Cortex-M4 --compact
openjlink discover-probes
openjlink queue-status
openjlink program --device <MCU> --paths '["build/boot.hex","build/app.axf"]' --reset-after --confirm --compact
openjlink read-variables --device <MCU> --symbols build/app.axf --names '["g_state","g_count"]' --compact
openjlink write-variable --device <MCU> --symbols build/app.axf --name g_mode --value 1 --confirm --compact
openjlink session --compact
```

- Both hyphens and underscores work across CLI subcommands, `schema`, and `call`. Set `OPENJLINK_COMPACT=1` to enable `--compact` by default.
- `--state-dir` is optional everywhere (including `openjlink session`, which uses an auto-cleaned temporary directory when omitted; pass an explicit `--state-dir` when persisting `symbols_verified` or async `jobs.sqlite3` across separate one-shot invocations).
- Interactive `session` defaults to `--idle-timeout 1800` seconds (auto-releasing an idle probe when no job, RTT stream, or breakpoint is active; pass `--idle-timeout 0` to disable), preventing orphan processes from locking the probe or Windows `openjlink.exe` during upgrades.

## Cross-process FIFO queue and Windows permissions

- Concurrent processes targeting the same J-Link probe queue in crash-safe FIFO order under `OPENJLINK_LOCK_DIR` (default `<tempdir>/openjlink-locks-<user>/`, avoiding cross-account ACL collisions on shared Windows machines). Dead holders and stale unlocked files are reaped automatically.
- **Windows sandboxes (Codex / Claude Code)**: When `%TEMP%` is blocked by a `workspace-write` sandbox, lock and temp state directories automatically fall back to `<cwd>/.openjlink-tmp/` so offline commands work zero-config. Hardware USB probe and `COM` port access blocked by Windows sandboxes (`WinError 5`) must be executed with sandbox escalation.

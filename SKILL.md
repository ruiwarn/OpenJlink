---
name: openjlink
description: Use the OpenJlink CLI for project-independent J-Link embedded development, including connection failures, firmware that does not start, variable and peripheral inspection, RTT logs, unexpected resets, HardFaults, RTOS stalls, and protocol testing. Adapt to the current project's rules without replacing physical acceptance tests.
---

# OpenJlink

Reusable J-Link CLI for embedded targets. Supply chip, RTOS, build/test commands, image layout, ELF/SVD paths, and acceptance criteria from the current project.

## Project use

Prefer global `openjlink` (fallback: Skill `.venv` / `scripts/run.py`; see [setup](references/setup.md)). Read project rules first, establish a baseline before stimuli, and read back modified state to verify writes and cleanup.

Token-efficient usage:
- SEGGER J-Link SDK libraries (`JLink_x64.dll`, `libjlinkarm.dylib`, `libjlinkarm.so`) and `JLinkDevices.xml` are auto-discovered across standard Windows/macOS/Linux installations, `PATH`, and `OPENJLINK_DLL_PATH`; `discover-probes`, `inspect-environment`, `inspect-device`, `queue-status`, and `ping` need no `--state-dir`.
- Before connecting or flashing a target, confirm the exact J-Link `--device` name against the project's flash configuration and run `openjlink inspect-device --device <MCU> --compact` to verify Flash/RAM sizes, `.FLM` sector geometry, and similar family variants. `connect`, `probe-info`, `load-symbols`, and `program` automatically cross-check image/ELF Flash & RAM ranges against the selected device and recommend matching family variants when a wrong sub-variant is passed.
- Concurrent processes targeting the same J-Link probe automatically queue in crash-safe FIFO order (default wait up to `300s`, queue limit `16`; override via `--wait-timeout`, `--queue-limit`, `OPENJLINK_WAIT_TIMEOUT`, or `OPENJLINK_QUEUE_LIMIT`). When only one probe is attached, `serial` may be omitted.
- Use one-shot flags (`--device <MCU> [--serial <S/N>] [--symbols <elf>]`) on direct commands like `probe-info`, `read-memory`, `read-variables`, `program`, or `reset`, or run `type-info --symbols <elf> --name <var_or_typedef>` offline without `--state-dir`.
- For multi-step flows, prefer one `openjlink session --state-dir <dir> --compact --batch <file|-> --stop-on-error` process. Both hyphens and underscores work across CLI subcommands, `schema`, and `call`.
- Use synchronous `program` / `reset` / `erase` (or async `start_job` + `wait_job` for background `capture`). `program` defaults to `reset_before=true` (reset-halt before flashing to stop running watchdogs), makes `allowed_ranges` optional, supports `preserve_ranges` up to 64 regions / 16 MiB total with optional `preserve_backup_dir`, blocks shared-sector overlaps with preserved regions using `.FLM` sector geometry, reports `planned_erase_sectors` and SDK `flash_trace`, and persists verified Flash segments in `state_dir` (re-validated via live anchors on reconnect) so `load_symbols` and one-shot `--symbols` commands unlock `symbols_verified` across separate calls.
- For Flash reads/verification on running targets where live Flash reads stall SWD or reset single-port Flash MCUs, pass `--halt-during-verify` (`verify_image`) or `--atomic-halt` (`dump_memory`, `read_regions`, `read_variables`). Once verified with `halt_during_verify=true` (or if a live Flash read faults), `state_dir` remembers to skip live Flash anchor reads on future running-target reconnects so `connect()` never disturbs the MCU. `verify_image` extracts ELF `SHF_ALLOC` section LMAs directly, detects silent J-Link target-status read faults (`JLINKARM_IsHalted` errors) and transient running-target read glitches separately from confirmed Flash mismatches, and reports the exact first differing byte address.
- Use `read_variables` / `write_variables` for batched symbolic access (`>=12`-char `generation` prefix accepted), `check_heartbeat(name=...)`, `type_info` (supports globals, members, anonymous unions, and `struct`/`typedef` names), and `file.c::symbol` when statics collide across CUs.

## Route from problem

| Problem | Capabilities |
|---|---|
| Connect failure / busy probe / VREF / device DB | inspect_environment, inspect_device, discover_probes, queue_status, connect, probe_info |
| Program / image mismatch / startup | run_build, inspect_image, program, reset, verify_image, check_heartbeat |
| Variables, structs, typedefs, buffers | load_symbols, search_symbols, type_info, read_variables, write_variables |
| Peripheral registers / bit fields | load_peripherals, list_peripherals, read_peripherals |
| Unexpected reset / HardFault | debug_control(halt) -> core_registers, fault_snapshot, symbolize (before reset) |
| Timed traces / before-after diff | start_job(capture), summarize_recording, compare_recordings, render_recording |
| RTT logs / RTOS / Serial / Modbus | rtt_*, gdb_inspect, decode_systemview, analyze_events, serial_exchange, modbus |

Read [scenarios](references/scenarios.md), [debugging](references/debugging.md), [capture](references/capture.md), [rtos](references/rtos.md), [protocol](references/protocol.md), or [coverage](references/coverage.md) as needed.

## Boundaries

- Pass explicit `serial` whenever multiple probes are connected. Disconnect (or let one-shot/batch commands exit) so queued processes or IDE/GDB can acquire the probe; pass `--idle-timeout` on interactive `session` if unattended pipes might linger.
- `confirm=true` (`--confirm`) is required for writes, halts, resets, and programming (only within existing authorization).
- Store `state_dir`, captures, and logs (`<state_dir>/jlink.log`) in task scratch directories, never in the Skill directory.
- `start_job` acceptance is not completion: wait with `wait_job`; never replay an `unknown` job with a new `request_id`. Stop captures before exiting.
- Verify SVD read safety against vendor manuals; addresses are 32-bit and breakpoints are Thumb.

## Reporting

State target/tool versions, artifact hashes, checked scope, raw paths, and time sources. Distinguish builds, completed writes, matching readback, execution, and physical acceptance.

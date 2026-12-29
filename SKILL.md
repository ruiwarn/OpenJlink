---
name: openjlink
description: Use the OpenJlink CLI for project-independent J-Link embedded flashing, symbolic variable and pointer inspection, breakpoint debugging, RTT logs, fault snapshots, RTOS analysis, and serial/Modbus checks.
---

# OpenJlink

Project-independent J-Link CLI (fallback: Skill `scripts/run.py`; see [setup](references/setup.md)). Always pass `--compact` (or set `OPENJLINK_COMPACT=1`).

## Fast Dev Workflows

- **One-pass full flash (`Boot + APP`) & run**: On development/test boards, flash the latest images directly in a single pass and start execution:
  `openjlink program --device <MCU> --paths '["boot.hex","app.axf"]' --reset-after --confirm --compact` (or `--path <image>`).
  When a dev board is corrupted mid-test, re-flash full `Boot + APP` directly to recover. Programming an ELF with DWARF automatically loads and marks its symbols verified inside a `session`.
- **Symbolic variables first (skip raw address tables)**: Use `read-variables` and `write-variable` / `write-variables` (`--generation` is optional and auto-checks 48-byte ELF Flash anchors in `<5ms`). Do not export manual address tables to poke `write-memory`; `write-memory` is strictly for RAM/MMIO and rejects Flash and `NULL`/vector addresses by default.
- **Breakpoints, `wait-halt` & safe pointer dereference**:
  - Pre-arm hardware `breakpoint`s while the target is idle *before* triggering motor, relay, or high-current surges—avoid issuing active SWD `halt` mid-surge.
  - Wait for hits with one `wait-halt` call (returns `registers` plus Cortex-M `arch.icsr`, `in_isr`, and `irqn`—never spin-poll `core_registers` or hardcode `SCB.ICSR` hex addresses).
  - Decode struct pointers at breakpoints via `read-typed` (`address`, `type_name`, `require_ram=true`), which rejects `NULL` and non-RAM pointers automatically. Note: halting `>10ms` lets peripherals/DMA continue running, so the first resumed ISR callback may pass `NULL` / overrun packets.
- **Zero-config sessions & FIFO probe queue**: `openjlink session --compact` needs no `--state-dir` (auto-cleaned temp dir, `1800s` default idle probe release) and queues concurrently across processes in crash-safe FIFO order (`--serial` optional when one probe is attached). On single-port Flash MCUs where live Flash reads stall SWD, pass `--halt-during-verify` / `--atomic-halt`.
- **Windows sandboxes**: On Windows sandboxed agents (Codex/Claude), run hardware USB/COM `openjlink` commands with sandbox escalation (`%TEMP%` locks/state automatically fall back to `.openjlink-tmp/` for offline commands).

## Route from Problem

| Problem | Capabilities |
|---|---|
| Probe / device DB / SDK check | inspect_environment, inspect_device, discover_probes, queue_status, connect, probe_info |
| Flash (single or Boot+APP) / verify / boot | run_build, inspect_image, program (`path` or `paths`), reset, verify_image, check_heartbeat |
| Globals, structs, typedefs, RAM pointers | load_symbols, search_symbols, type_info, read_variables, write_variables, read_typed, write_memory |
| Breakpoints / ISR context / HardFault | breakpoint, wait_halt, debug_control, core_registers (`include_arch`), fault_snapshot, symbolize |
| Peripheral registers (SVD) | load_peripherals, list_peripherals, read_peripherals |
| RTT / timed capture / RTOS / Serial | rtt_*, start_job(capture), summarize_recording, render_recording, gdb_inspect, decode_systemview, analyze_events, serial_exchange, modbus |

Details: [setup](references/setup.md), [debugging](references/debugging.md), [scenarios](references/scenarios.md), [capture](references/capture.md), [rtos](references/rtos.md), [protocol](references/protocol.md).

## Boundaries & Reporting

- Pass `--confirm` (`confirm=true`) for writes, halts, resets, and programming within existing task authorization. Disconnect or close `session` stdin on exit so queued processes acquire the probe immediately.
- Report observed values and pass/fail outcomes concisely; include image paths, addresses, or raw logs only when diagnosing failures.

# Building, programming, and debugging

## Builds and images

`run_build(argv, cwd, artifacts, output_dir, confirm=true)` executes an explicit argument list without a shell and hashes declared output artifacts on exit code `0`.

`inspect_device(device=..., query=...)` queries the SEGGER J-Link device table, `JLinkDevices.xml`, and `.FLM` sector geometry offline. `inspect_image(path, base_address)` previews ELF/AXF/OUT (allocated non-NOBITS section LMAs), Intel HEX, or BIN load ranges offline.

## Fast single- and multi-image programming

`program(path=None, allowed_ranges=None, base_address=None, preserve_ranges=None, preserve_backup_dir=None, reset_before=true, reset_after=false, expected_sha256=None, request_id=None, confirm=true, paths=None)`:

- **Single-pass `Boot + APP` flashing**: Pass `paths=["bootloader.hex", "application.axf"]` (or single `path="merged.hex"` / `"app.axf"`). OpenJlink validates non-overlapping segments, checks device Flash/RAM fit across all inputs, merges segments into one temporary Intel HEX, runs the J-Link Flash loader **once** (`reset_before=true` halts watchdogs/DMA before RAMCode init), verifies all programmed bytes, and optionally starts execution (`reset_after=true`).
- **Auto-loaded symbols**: When `symbols` are not yet loaded and a programmed input is an ELF with DWARF info, `program` automatically loads the application ELF symbols and sets `symbols_verified=true`.
- **Optional preservation**: On shared boards requiring parameter/filesystem retention, pass `preserve_ranges` (`[{"address": int, "size": int}]`) and optional `preserve_backup_dir`; shared-sector overlaps against `.FLM` `planned_erase_sectors` fail pre-flight with `InputError` before touching Flash. On dedicated dev/test boards, flash full `Boot + APP` directly without unnecessary preservation ceremony.

## Symbolic variables, pointers, and memory

- `load_symbols(path, verify=false, halt_during_verify=false)` loads DWARF globals and C types (`file.c::symbol` disambiguates duplicate statics; `type_info` inspects variables or `struct`/`union`/`enum`/`typedef` layouts).
- `read_variables(names, atomic_halt=false)` batches up to 64 symbol reads across merged spans.
- `write_variable(name, value, generation=None, confirm=true, ...)` and `write_variables(writes, generation=None, confirm=true, ...)`: when `generation` is omitted, OpenJlink automatically runs a fast 48-byte ELF Flash anchor check if the session has not yet verified the ELF, avoiding slow full-Flash reads while blocking writes against mismatched firmware.
- `read_typed(address, type_name, count=1, require_ram=true)` safely dereferences a runtime pointer (such as `r0` at a breakpoint) using DWARF layout, rejecting `0x0` (`NULL`), Flash addresses, and out-of-RAM pointers before reading.
- `read_memory` (up to 4 KiB), `read_regions` (up to 64 regions / 64 KiB), and `dump_memory` (up to 16 MiB) read raw addresses (`atomic_halt=true` recommended when reading single-port Flash on running targets).
- `write_memory` and `write_regions` are strictly for RAM and MMIO: they reject target Flash ranges and `NULL`/vector addresses (`0x00..0x3F`) by default (`allow_flash=true` overrides only when intentionally required), preventing accidental J-Link sector erases from null-pointer bugs.

## Breakpoints, `wait_halt`, ISR status, and faults

- `breakpoint` (`list` / `set` / `clear` / `clear_owned`) manages Thumb instruction breakpoints on an explicitly halted core and clears only session-owned handles on `disconnect`.
- **Hardware timing rules**:
  1. Pre-arm hardware breakpoints while the target is idle *before* starting motors, relays, or high-current surges; avoid sending active SWD `halt` commands during power-surge windows.
  2. Halting a core does not freeze external signals or most running DMA/timers—after a halt exceeding a peripheral buffer period (e.g. `>10ms`), expect the first resumed ISR callback to carry an overrun or `NULL` packet.
- `wait_halt(timeout_s=5.0, poll_ms=5.0, include_arch=true)` waits in-process for a breakpoint/halt hit and returns `registers` in one RPC instead of external spin-polling.
- `core_registers(include_arch=false)`: pass `include_arch=true` on Cortex-M targets to include `arch` (`icsr` from `0xE000ED04`, `vectactive`, `in_isr`, and `irqn`).
- `fault_snapshot(architecture, stack_address=None)` captures core registers, M3/M4/M7/M33 fault status registers (`CFSR`/`HFSR`/`MMFAR`/`BFAR`), and symbolized basic exception frames (`symbolize`) before reset.

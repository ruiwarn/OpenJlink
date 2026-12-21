# Building, programming, and debugging

## Builds and images

Use commands allowed by the project. `run_build(argv,cwd,artifacts,output_dir,confirm)` executes the supplied argument list without a shell, artifact guessing, or toolchain installation. On success it records the exit code, log, and SHA-256 of explicit artifacts. On failure it does not collect stale output. It does not establish that firmware was programmed.

An incremental build can legitimately leave artifact bytes unchanged, so modification time alone does not determine freshness. Associate the successful build manifest with subsequent programming input. A build timeout stops the direct child but does not guarantee all descendants exited. Treat that result as failed and do not proceed to programming.

`inspect_device(device=..., query=..., devices_xml_path=...)` queries the SEGGER J-Link SDK device table, `JLinkDevices.xml`, and CMSIS `.FLM` `FlashDevice` descriptors offline without touching hardware. Use it to verify Flash/RAM sizes, `.FLM` erase sector geometry, and similar family variants before flashing.

`inspect_image(path,base_address)` checks ELF/AXF/OUT, Intel HEX, or BIN offline. BIN requires an explicit base address. HEX preserves address holes and checks checksums and EOF. ELF extracts allocated non-NOBITS section LMAs (falling back to `PT_LOAD` when section headers are absent); BSS is not programming data. Determine external-Flash initialization and support for vendor-specific images from the project.

Program synchronously with `program(path,allowed_ranges=None,base_address=...,preserve_ranges=...,preserve_backup_dir=...,reset_before=true,reset_after=false,confirm=true)` (or asynchronously via `start_job(operation="program",...)` + `wait_job`). For ELF/AXF/OUT inputs, OpenJlink exports only the validated allocated non-NOBITS section LMAs to a temporary Intel HEX payload before invoking the SDK loader so GNU ld `PT_LOAD` header padding never overwrites a bootloader below the application start address. `allowed_ranges` is optional; when provided, every range entry in `allowed_ranges` and `preserve_ranges` must be `{"address": int, "size": int}`. Malformed range objects, images/ELF RAM ranges exceeding the selected device's Flash/RAM limits (with matching family variant recommendations), or `preserve_ranges` overlapping either programmed bytes or `.FLM` `planned_erase_sectors` fail pre-flight validation with `InputError` (`state="failed"`) before touching Flash, leaving the session healthy and unquarantined.

`reset_before` defaults to `true`, issuing a reset-halt immediately before invoking the SDK Flash loader so active target watchdogs (IWDG/WWDT), low-power sleep modes, or DMA/IRQ traffic cannot abort RAMCode initialization. When `preserve_ranges` is supplied, OpenJlink halts the core without resetting first so pre-flash preservation reads use the live runtime Flash mapping (avoiding transient BootROM/REMAP aliasing on reset-halt), then performs `reset_before` before calling the Flash loader. Set `reset_before=false` only when target state before programming must not be reset. When an SDK error occurs, recent diagnostic lines from `<state_dir>/jlink.log` (such as `Failed to initialize RAMCode` or `Failed to power up DAP`) are appended directly to the error message.

After invoking the SDK loader (recording `Compare`/`Erase`/`Flash`/`Verify` progress events in `flash_trace`), OpenJlink reads back and verifies each programmed segment and caches those verified segments in the session. `preserve_ranges` checks parameter/filesystem regions before and after programming in 4 KiB chunks, supporting up to 64 regions and 16 MiB total; pass `preserve_backup_dir` to persist pre-flash `.bin` + `.meta.json` (SHA-256) backups on disk. Any preserved-range change reports the exact first differing byte address. Failure during or after `flash_file` means Flash contents may be partial (`state="unknown"`).

`reset_after` defaults to `false`; pass `reset_after=true` or call synchronous `reset(halt=false,confirm=true)` to restart execution. Follow the project's startup procedure and inspect execution using `check_heartbeat(name=...)`, task counters, RTT, or protocol tests. Chip erase is available through synchronous `erase(device,confirm=true)` or `start_job(operation="erase",...)`.

## Symbols, variables, and memory

`load_symbols` loads DWARF variables and type definitions from an explicit ELF/AXF/OUT; `generation` is the file-content SHA-256 (writes accept the full 64-char hash or its `>=12`-char prefix). `verify_image` and `load_symbols` work in either order: if `program` or `verify_image` already verified Flash segments covering all allocated non-NOBITS ELF sections, `load_symbols` immediately reports `firmware_match="verified"` and `symbols_verified=true` without re-reading Flash, and `verify_image` includes `generation` whenever symbols are loaded.

Supported symbol forms are fixed-address globals (optionally file-qualified as `file.c::symbol` when static names collide across translation units), structure and anonymous-union/struct members, one-dimensional array elements, scalar int/enum/float values, pointer values, and structs/unions up to 4096 bytes (decoding up to 64 scalar/pointer fields on read and summarizing large embedded byte arrays with `hex_prefix` and `size`). `type_info` resolves both variable expressions and C type names (`MyConfig_t`, `struct MyConfig`, `union Frame`, `enum State`), deduplicating identical header definitions across translation units.

`read_variables(names, atomic_halt=false)` merges contiguous/overlapping spans for batched symbolic reads, and `write_variables(writes, generation, confirm=true, atomic_halt=false)` performs ordered batch scalar writes within an optional single halt window. `search_symbols` and `list_peripherals` default to `limit=30` and report `total` and `truncated`. Optimized-out variables, ambiguous names without a file qualifier, dynamic locations, multidimensional arrays, bit fields, pointer writes, and aggregate writes are rejected.

Use `--compact` on CLI calls or `session --compact --batch <file|-> --stop-on-error` to reduce wire tokens; J-Link SDK logs are written to `<state_dir>/jlink.log`.

`read_memory` allows up to 4096 bytes. `read_regions` allows up to 64 regions and 64 KiB total, merging adjacent or overlapping ranges with optional `atomic_halt=true`. `dump_memory` saves an explicit range of up to 16 MiB in 4 KiB chunks with a completion manifest and optional `atomic_halt=true` (recommended when dumping Flash on running Cortex-M targets).

`write_memory` and `write_variable` default to mandatory readback (`verify_readback=true`), support `atomic_halt=true`, and can check an expected old value through `expected_hex`. `write_regions` allows up to eight regions and 12 KiB total. If target firmware concurrently overwrites RAM between a complete write and its readback, `readback_mismatch=true` (`ok=false`) is returned without quarantining the session; hardware write errors or short writes still quarantine the SDK session.

## CPU control, breakpoints, and faults

`debug_control` provides halt/resume/step. Halting affects control loops, watchdogs, and communication. Stop RTT before changing CPU execution, and do not claim unchanged real-time behavior. Only breakpoint handles created by this session are cleared.

`fault_snapshot` requires an explicitly halted target and an accurate architecture. M0/M0+/M23 do not read M3/M4-style CFSR/HFSR. M3/M4/M7/M33 read their corresponding fault status. The caller supplies the basic exception-frame address. `symbolize` maps PC/LR through the current ELF to available source lines; capture evidence before a reset destroys fault state.

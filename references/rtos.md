# RTOS and SystemView

## Thread snapshots via GDB Server

- `gdb_server_arguments(serial, device, ..., rtos_plugin=...)` builds official `JLinkGDBServerCL` arguments offline (FreeRTOS/embOS ship official plugins; verify plugin availability for RT-Thread or other kernels).
- Disconnect any active OpenJlink SDK session before launching GDB Server, then call `gdb_inspect(elf, action, host, port, gdb, confirm=true)` (`action` in `threads`, `backtrace`, `registers`).

## SystemView event analysis

- Capture the SystemView RTT channel via `start_job(operation="capture", arguments={"kind": "systemview", ...})`, extract raw bytes with `export_rtt`, and decode with `decode_systemview(path, tick_hz=...)` using the target's actual event clock frequency (`tick_hz`).
- `analyze_events` computes exclusive task and nested-ISR execution time, reporting overflow, open ISR nesting, and `unmatched_isr_exits` separately. Decoder provenance is documented in `../docs/sources.md`.

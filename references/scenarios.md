# Common debugging scenarios

Pick the smallest direct check that answers the question:

| Scenario | Shortest workflow |
|---|---|
| Bring up or update dev board | `run_build` (or project build) -> `program` (`path` or `paths` for `Boot+APP`, `reset_after=true`) -> `check_heartbeat` or RTT/serial check |
| Connection / busy probe | `queue_status` -> `discover_probes` -> `inspect_device` -> `connect` / `probe_info` (check VREF, speed, and sandbox permissions before blaming hardware) |
| Preserve calibration/FS sector | `inspect_device` (`.FLM` sectors) -> `program` with `preserve_ranges` (and optional `preserve_backup_dir`) |
| Inspect/modify state | `load_symbols` -> `read_variables` / `write_variable` (no manual `generation` needed) -> `read_typed` for runtime struct pointers |
| Hit narrow timing window / ISR | Idle `breakpoint(set)` before stimulus -> trigger stimulus -> `wait_halt` (`include_arch=true` checks `in_isr`/`irqn`) -> `read_typed` -> clear breakpoint & `resume` |
| Peripheral register check | `load_peripherals(svd)` -> `list_peripherals` -> `read_peripherals` (declared `readAction`/write-only registers are automatically skipped) |
| Unexpected reset / HardFault | `debug_control(halt)` before reset -> `core_registers(include_arch=true)` & `fault_snapshot` -> `symbolize` PC/LR |
| Intermittent signal transition | `start_job(operation="capture", ...)` -> `wait_job` -> `summarize_recording` / `render_recording` |
| RTOS thread stall or ISR load | `gdb_server_arguments` + `gdb_inspect` (`threads`/`backtrace`) after releasing SDK session, or RTT SystemView capture -> `decode_systemview` -> `analyze_events` |

For data watchpoints, conditional breakpoints, or source-level stepping with locals, disconnect the OpenJlink session first and attach GDB/IDE.

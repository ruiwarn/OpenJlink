# Capture, synchronized data, and offline analysis

## RTT and continuous recording

- `rtt_start(address=None)` attaches to a known RTT control-block address or runs SDK discovery; `rtt_channels` inspects active up/down buffer descriptors.
- `rtt_read(channel=0, maximum=4096)` consumes up to 64 KiB from the target buffer; `rtt_write(data_hex, channel=0, confirm=true)` submits up to 256 bytes without automatic retry.
- `start_job(operation="capture", arguments={kind, duration, path, period, ...}, request_id=..., confirm=true)` records `variables`, `peripherals` (requires loaded SVD), `memory` (`regions`), `rtt`, or `systemview` (`0.01..3600s`, up to `1,000,000` samples) into a new `.jsonl` file plus `.meta.json` manifest. Use `wait_job` to await completion and `cancel_capture` for cooperative early stop.

## Target-framed packets and offline plots

- For high-rate synchronized multi-signal sampling, pack fields with a target sequence counter and target timestamp in firmware, stream over RTT, and decode offline with `decode_packets` (checks sequence gaps, duplicates, resets, and counter wraps).
- `summarize_recording` and `compare_recordings` compute channel min/max/mean and interval stats after verifying `.meta.json`.
- `render_recording` generates a standalone offline HTML viewer (up to `100,000` samples) with zoom, pan, cursor readout, replay, and rising-edge search.
- `export_rtt` extracts raw binary payloads from a capture; `decode_systemview` synchronizes and decodes SystemView event streams.

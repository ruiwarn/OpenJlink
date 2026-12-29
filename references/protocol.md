# Serial, RS485, and Modbus

- `serial_ports` enumerates host serial ports.
- `serial_exchange(port, data_hex="", baudrate=115200, parity="N", databits=8, stopbits=1, timeout=1, maximum=4096, confirm=false)` performs one bounded binary TX/RX exchange (serialized across processes via per-port file lock; `confirm=true` required when `data_hex` is non-empty).
- `modbus(port, function, address, slave=1, count=1, values=None, ...)` runs one zero-retry Modbus RTU exchange (`FC 1/2/3/4/5/6/15/16`) and returns decoded values plus raw `tx`/`rx` frames.
- For project-specific protocols (such as DL/T 645, DL/T 698, or CAN gateways), reuse the project's existing protocol libraries or invoke its test suite via `run_build`.

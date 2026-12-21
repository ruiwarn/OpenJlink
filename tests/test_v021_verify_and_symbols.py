import json
import os
import shutil
import subprocess
import sys
import textwrap
from types import SimpleNamespace
import pytest
from openjlink.common import InputError
from openjlink.session import Workbench
from openjlink.symbols.elf import inspect_image
from tests.test_workbench import Probe


@pytest.mark.parametrize(
    "base_address,size,diff_offset,expected_byte,actual_byte",
    [
        (0x00008000, 4096, 0x36D, 0x20, 0xFC),
        (0x08000000, 8192, 4096 + 17, 0x5A, 0xA5),
        (0x00010000, 9000, 8999, 0x33, 0xCC),
    ],
)
def test_verify_image_reports_exact_first_difference_across_chunks_and_bases(
    tmp_path, monkeypatch, base_address, size, diff_offset, expected_byte, actual_byte
):
    monkeypatch.setenv("OPENJLINK_LOCK_DIR", str(tmp_path / "locks"))
    payload = bytearray((i * 37 + 11) & 0xFF for i in range(size))
    payload[diff_offset] = expected_byte
    image = tmp_path / "firmware.bin"
    image.write_bytes(payload)

    probe = Probe()
    for idx, value in enumerate(payload):
        probe.mem[base_address + idx] = value

    wb = Workbench(tmp_path / "state", factory=lambda dll: probe)
    try:
        wb.connect(200101, "GenericMCU")
        ok = wb.verify_image(str(image), base_address=base_address)
        assert ok["verified"] is True

        probe.mem[base_address + diff_offset] = actual_byte
        if diff_offset + 1 < size:
            probe.mem[base_address + diff_offset + 1] = 0x00
        expected_addr = base_address + diff_offset
        with pytest.raises(
            InputError,
            match=rf"0x{expected_addr:08X}: expected 0x{expected_byte:02X}, read 0x{actual_byte:02X}",
        ):
            wb.verify_image(str(image), base_address=base_address)
    finally:
        wb.close()


def test_silent_jlink_read_fault_and_is_halted_255_are_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJLINK_LOCK_DIR", str(tmp_path / "locks"))
    payload = bytes((i * 19 + 5) & 0xFF for i in range(4096))
    image = tmp_path / "app.bin"
    image.write_bytes(payload)

    class FlakySdkProbe(Probe):
        product_name = "J-Link"
        hardware_version = "V9"
        firmware_version = "FW"
        capabilities = 1

        class hardware_status:
            VTarget = 3300

        def __init__(self):
            super().__init__()
            self.halted_raw = 0
            self._dll = SimpleNamespace(JLINKARM_IsHalted=lambda: self.halted_raw)

        def core_name(self):
            return "Cortex-M0"

        def memory_read8(self, address, size):
            self.reads.append((address, size))
            if size == 4096:
                self.halted_raw = 255
                corrupted = bytearray(payload[:0x36D])
                corrupted.extend(b"\xFC\xFF\xFF")
                corrupted.extend(b"\x00" * (4096 - len(corrupted)))
                return list(corrupted)
            return super().memory_read8(address, size)

    probe = FlakySdkProbe()
    wb = Workbench(tmp_path / "state", factory=lambda dll: probe)
    try:
        wb.connect(200102, "GenericM0")

        with pytest.raises(RuntimeError, match="JLINKARM_IsHalted=255") as exc_info:
            wb.read_memory(0x8000, 4096)
        assert "halted=unknown" in str(exc_info.value)

        with pytest.raises(RuntimeError, match="JLINKARM_IsHalted=255"):
            wb.probe_info()

        probe.halted_raw = 0
        dump_path = tmp_path / "dump.bin"
        with pytest.raises(RuntimeError, match="JLINKARM_IsHalted=255"):
            wb.dump_memory(0x8000, 4096, str(dump_path))
        meta = json.loads((tmp_path / "dump.bin.meta.json").read_text(encoding="utf-8"))
        assert meta["complete"] is False and meta["bytes_read"] == 0

        probe.halted_raw = 0
        with pytest.raises(RuntimeError, match="JLINKARM_IsHalted=255"):
            wb.verify_image(str(image), base_address=0x8000)

        probe.halted_raw = -1
        with pytest.raises(RuntimeError, match="JLINKARM_IsHalted=-1"):
            wb.debug_control("halt", confirm=True)
    finally:
        wb.close()


def test_transient_running_readback_glitch_raises_runtime_error_not_mismatch(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJLINK_LOCK_DIR", str(tmp_path / "locks"))
    payload = bytes((i * 13 + 7) & 0xFF for i in range(4096))
    image = tmp_path / "live.bin"
    image.write_bytes(payload)

    class TransientGlitchProbe(Probe):
        def __init__(self):
            super().__init__()
            self.glitched = False

        def memory_read8(self, address, size):
            self.reads.append((address, size))
            if not self.glitched and address == 0x8000 and size == 4096:
                self.glitched = True
                bad = bytearray(payload)
                bad[0x36D] ^= 0xFF
                return list(bad)
            return [self.mem.get(address + i, 0) for i in range(size)]

    probe = TransientGlitchProbe()
    for idx, value in enumerate(payload):
        probe.mem[0x8000 + idx] = value

    wb = Workbench(tmp_path / "state", factory=lambda dll: probe)
    try:
        wb.connect(200103, "RunningMCU")
        with pytest.raises(RuntimeError, match="Unstable readback at 0x0000836D while target is running"):
            wb.verify_image(str(image), base_address=0x8000, halt_during_verify=False)
    finally:
        wb.close()


def _build_split_elf(tmp_path):
    compiler = shutil.which("arm-none-eabi-gcc")
    objcopy = shutil.which("arm-none-eabi-objcopy")
    if not compiler or not objcopy:
        pytest.skip("Optional Arm GCC fixture required")
    src = tmp_path / "app.c"
    ld = tmp_path / "app.ld"
    elf = tmp_path / "app.axf"
    bin_file = tmp_path / "app.bin"
    src.write_text(
        "volatile unsigned int g_flag = 0x12345678u;\n"
        "volatile unsigned int g_counter = 5u;\n"
        "int main(void) { return (int)(g_flag + g_counter); }\n"
        "void _start(void) { main(); for (;;) {} }\n",
        encoding="utf-8",
    )
    ld.write_text(
        "MEMORY { FLASH (rx) : ORIGIN = 0x8000, LENGTH = 0x20000 RAM (rwx) : ORIGIN = 0x10000000, LENGTH = 0x4000 }\n"
        "SECTIONS {\n"
        "  .text : ALIGN(4) { *(.text .text.* .rodata*) } > FLASH\n"
        "  .data : ALIGN(4) { *(.data .data.*) } > RAM AT > FLASH\n"
        "  .bss : ALIGN(4) { *(.bss .bss.* COMMON) } > RAM\n"
        "}\n",
        encoding="utf-8",
    )
    subprocess.run(
        [compiler, "-g", "-O0", "-nostdlib", "-mcpu=cortex-m0", "-mthumb", "-T", str(ld), str(src), "-o", str(elf)],
        check=True,
        capture_output=True,
    )
    subprocess.run([objcopy, "-O", "binary", str(elf), str(bin_file)], check=True, capture_output=True)
    return elf, bin_file


def test_split_elf_verify_persisted_state_dir_anchors_and_invalidation(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJLINK_LOCK_DIR", str(tmp_path / "locks"))
    elf, bin_file = _build_split_elf(tmp_path)
    raw_bin = bin_file.read_bytes()

    inspected = inspect_image(str(elf))
    assert inspected["ranges"] == [{"address": 0x8000, "size": len(raw_bin)}]

    probe = Probe()
    probe.mem[0] = 0xEE
    state_dir = tmp_path / "shared-state"

    wb1 = Workbench(state_dir, factory=lambda dll: probe)
    try:
        wb1.connect(200104, "SplitMCU")
        prog = wb1.program(
            str(bin_file),
            allowed_ranges=[{"address": 0x8000, "size": 0x20000}],
            base_address=0x8000,
            request_id="prog-split-1",
            confirm=True,
        )
        assert prog["verified"] is True and prog["symbols_verified"] is False
    finally:
        wb1.close()

    wb2 = Workbench(state_dir, factory=lambda dll: probe)
    try:
        offline_load = wb2.load_symbols(str(elf))
        assert offline_load["firmware_match"] == "unverified"
        assert offline_load["verification_reason"] == "not_connected"

        status = wb2.connect(200104, "SplitMCU")
        assert status["symbols_verified"] is True

        reloaded = wb2.load_symbols(str(elf))
        assert reloaded["firmware_match"] == "verified"
        assert reloaded["symbols_verified"] is True
        assert reloaded["verification_source"] == "restored_state_dir"

        gen = reloaded["generation"]
        assert wb2.write_variable("g_counter", 42, gen, confirm=True)["verified"] is True
        assert wb2.read_variable("g_counter")["value"] == 42

        wb2._clear_verification(persist=False)
        reused = wb2.program(
            str(bin_file),
            allowed_ranges=[{"address": 0x8000, "size": 0x20000}],
            base_address=0x8000,
            request_id="prog-split-1",
            confirm=True,
        )
        assert reused["reused"] is True
        assert wb2.load_symbols(str(elf))["symbols_verified"] is True

        direct_elf_verify = wb2.verify_image(str(elf))
        assert direct_elf_verify["verified"] is True and direct_elf_verify["symbols_verified"] is True
    finally:
        wb2.close()

    probe.mem[0x8000] ^= 0xFF
    wb3 = Workbench(state_dir, factory=lambda dll: probe)
    try:
        wb3.connect(200104, "SplitMCU")
        unverified = wb3.load_symbols(str(elf))
        assert unverified["firmware_match"] == "unverified"
        assert unverified["symbols_verified"] is False
        assert unverified["verification_reason"] == "no_verified_image"
        with pytest.raises(InputError, match="Verify the current ELF image"):
            wb3.write_variable("g_counter", 99, unverified["generation"], confirm=True)

        probe.mem[0x8000] ^= 0xFF
        one_step = wb3.load_symbols(str(elf), verify=True, halt_during_verify=True)
        assert one_step["firmware_match"] == "verified"
        assert one_step["symbols_verified"] is True
        assert one_step["verification_source"] == "session"

        probe.erase = lambda: None
        wb3.erase("SplitMCU", confirm=True)
        assert wb3.device_status()["symbols_verified"] is False
    finally:
        wb3.close()

    wb4 = Workbench(state_dir, factory=lambda dll: probe)
    try:
        wb4.connect(200104, "SplitMCU")
        after_erase = wb4.load_symbols(str(elf))
        assert after_erase["symbols_verified"] is False
        assert after_erase["verification_reason"] == "no_verified_image"
    finally:
        wb4.close()


def test_oneshot_cli_connects_before_loading_symbols_and_reuses_state_dir(tmp_path):
    elf, bin_file = _build_split_elf(tmp_path)
    state_dir = tmp_path / "cli-state"
    mem_file = tmp_path / "mem.json"
    env = {**os.environ, "OPENJLINK_LOCK_DIR": str(tmp_path / "cli-locks")}

    driver = textwrap.dedent("""
        import json, sys
        from pathlib import Path
        from unittest.mock import patch
        from openjlink.cli import main
        from tests.test_workbench import Probe

        mem_path = Path(sys.argv.pop(1))

        class PersistentProbe(Probe):
            def open(self, serial_no):
                super().open(serial_no)
                if mem_path.exists():
                    self.mem = {int(k): v for k, v in json.loads(mem_path.read_text(encoding="utf-8")).items()}
            def close(self):
                mem_path.write_text(json.dumps({str(k): v for k, v in self.mem.items()}), encoding="utf-8")
                super().close()

        p = PersistentProbe()
        with patch("openjlink.session.new_probe", lambda dll_path=None, log_path=None: p):
            raise SystemExit(main())
    """)

    def run_cli(*args):
        return subprocess.run(
            [sys.executable, "-c", driver, str(mem_file), *args],
            capture_output=True,
            text=True,
            env=env,
        )

    r_prog = run_cli(
        "--state-dir", str(state_dir),
        "program",
        "--device", "SplitMCU",
        "--serial", "200105",
        "--path", str(bin_file),
        "--base-address", "0x8000",
        "--allowed-ranges", json.dumps([{"address": 0x8000, "size": 0x20000}]),
        "--confirm",
    )
    assert r_prog.returncode == 0, r_prog.stdout + r_prog.stderr
    assert json.loads(r_prog.stdout)["verified"] is True

    r_load = run_cli(
        "--state-dir", str(state_dir),
        "load-symbols",
        "--device", "SplitMCU",
        "--serial", "200105",
        "--path", str(elf),
    )
    assert r_load.returncode == 0, r_load.stdout + r_load.stderr
    loaded = json.loads(r_load.stdout)
    assert loaded["firmware_match"] == "verified" and loaded["symbols_verified"] is True

    r_write = run_cli(
        "--state-dir", str(state_dir),
        "write-variable",
        "--device", "SplitMCU",
        "--serial", "200105",
        "--symbols", str(elf),
        "--name", "g_counter",
        "--value", "77",
        "--generation", loaded["generation"][:12],
        "--confirm",
    )
    assert r_write.returncode == 0, r_write.stdout + r_write.stderr
    assert json.loads(r_write.stdout)["verified"] is True

    r_read = run_cli(
        "--state-dir", str(state_dir),
        "read-variable",
        "--device", "SplitMCU",
        "--serial", "200105",
        "--symbols", str(elf),
        "--name", "g_counter",
    )
    assert r_read.returncode == 0, r_read.stdout + r_read.stderr
    read_out = json.loads(r_read.stdout)
    assert read_out["value"] == 77 and read_out["firmware_verified"] is True

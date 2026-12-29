import json
import os
import shutil
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
import pytest
from openjlink.common import InputError, format_permission_hint
from openjlink.locking import _VERIFIED_LOCK_DIRS, _open_stream, inspect_probe_queues, lock_root
from openjlink.protocol.serial import serial_exchange
from openjlink.session import Workbench
from tests.test_v022_device_geometry_and_preserve import _build_minimal_app_elf, _make_device_env
from tests.test_workbench import Probe


class DeviceAwareProbe(Probe):
    def __init__(self, core="Cortex-M0"):
        super().__init__()
        self._core = core
        self.regs = {"pc": 0x00008100, "r0": 0x10000100}

    def core_name(self):
        return self._core

    def register_list(self):
        return list(range(len(self.regs)))

    def register_name(self, index):
        return list(self.regs.keys())[index]

    def register_read(self, index):
        key = list(self.regs.keys())[index]
        return self.regs[key]

    def flash_file(self, path, address, on_progress=None):
        self.flashes += 1
        p = Path(path)
        if p.suffix.lower() in (".hex", ".ihex"):
            from openjlink.symbols.elf import images
            _, segs = images(p)
            for seg_addr, seg_data in segs:
                for idx, byte_val in enumerate(seg_data):
                    self.mem[seg_addr + idx] = byte_val
        else:
            raw = p.read_bytes()
            for idx, byte_val in enumerate(raw):
                self.mem[address + idx] = byte_val


def _compile_boot_and_app(tmp_path: Path):
    compiler = shutil.which("arm-none-eabi-gcc")
    objcopy = shutil.which("arm-none-eabi-objcopy")
    if not compiler or not objcopy:
        pytest.skip("Optional Arm GCC fixture required")

    boot_bytes = bytes([0x28, 0x22, 0x00, 0x10, 0xAD, 0x00, 0x00, 0x00]) + bytes(range(1, 57))
    boot_bin = tmp_path / "bootloader.bin"
    boot_hex = tmp_path / "bootloader.hex"
    boot_bin.write_bytes(boot_bytes)
    subprocess.run([objcopy, "-I", "binary", "-O", "ihex", "--change-addresses", "0x00000000", str(boot_bin), str(boot_hex)], check=True, capture_output=True)

    app_c = tmp_path / "app.c"
    app_ld = tmp_path / "app.ld"
    app_elf = tmp_path / "application.axf"
    app_c.write_text(
        "typedef struct {\n"
        "    unsigned int p_in;\n"
        "    unsigned int timestamp;\n"
        "    unsigned short wave_len;\n"
        "    unsigned short flags;\n"
        "    unsigned int sequence;\n"
        "} WavePkt_t;\n"
        "const unsigned int g_ro_magic = 0xCAFEBABEu;\n"
        "volatile unsigned int g_counter = 10u;\n"
        "volatile WavePkt_t g_pkt = {0x10000200u, 100u, 80u, 1u, 1u};\n"
        "int main(void) { return (int)(g_ro_magic + g_counter + g_pkt.sequence); }\n"
        "void _start(void) { main(); for (;;) {} }\n",
        encoding="utf-8",
    )
    app_ld.write_text(
        "MEMORY { FLASH (rx) : ORIGIN = 0x00008000, LENGTH = 0x10000 RAM (rwx) : ORIGIN = 0x10000000, LENGTH = 0x4000 }\n"
        "SECTIONS {\n"
        "  .text : ALIGN(4) { *(.text .text.* .rodata*) } > FLASH\n"
        "  .data : ALIGN(4) { *(.data .data.*) } > RAM AT > FLASH\n"
        "  .bss : ALIGN(4) { *(.bss .bss.* COMMON) } > RAM\n"
        "}\n",
        encoding="utf-8",
    )
    subprocess.run(
        [compiler, "-g", "-O0", "-nostdlib", "-mcpu=cortex-m0", "-mthumb", "-T", str(app_ld), str(app_c), "-o", str(app_elf)],
        check=True,
        capture_output=True,
    )
    return boot_hex, boot_bytes, app_elf


def test_windows_lock_fallback_readonly_probe_and_stale_admin_recovery(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("OPENJLINK_LOCK_DIR", raising=False)
    monkeypatch.setenv("USERNAME", "alice dev")
    _VERIFIED_LOCK_DIRS.clear()

    normal_root = lock_root()
    assert normal_root.name == "openjlink-locks-alice_dev"

    blocked_temp = tmp_path / "blocked_temp"
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(blocked_temp))
    _VERIFIED_LOCK_DIRS.clear()

    orig_mkdir = Path.mkdir

    def deny_blocked_temp(self, *args, **kwargs):
        if str(self).startswith(str(blocked_temp)):
            raise PermissionError(13, "Access is denied")
        return orig_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", deny_blocked_temp)
    sb_root = lock_root()
    assert sb_root == (tmp_path / ".openjlink-tmp" / "locks").resolve()

    def deny_tempdir(*args, **kwargs):
        raise PermissionError(13, "Access is denied in %TEMP%")

    monkeypatch.setattr("tempfile.TemporaryDirectory", deny_tempdir)
    wb = Workbench(None, factory=lambda dll: Probe())
    fallback_dir = wb.directory
    assert fallback_dir.is_dir() and ".openjlink-tmp" in str(fallback_dir)
    wb.close()
    assert not fallback_dir.exists()
    monkeypatch.setattr(Path, "mkdir", orig_mkdir)

    shared_locks = tmp_path / "shared-locks"
    probe_dir = shared_locks / "probe-69545320"
    probe_dir.mkdir(parents=True)
    active_lock = probe_dir / "active.lock"
    active_lock.write_bytes(b"\n" + json.dumps({"pid": 99999, "device": "RN7326_SOC_V2"}).encode("utf-8"))

    real_os_open = os.open

    def deny_rdwr_only(path_str, flags, mode=0o777):
        if Path(path_str) == active_lock and (flags & os.O_RDWR):
            raise PermissionError(13, "Access is denied")
        return real_os_open(path_str, flags, mode)

    monkeypatch.setattr(os, "open", deny_rdwr_only)
    ro_stream = _open_stream(active_lock, create=False, shared=True)
    ro_stream.close()
    status = inspect_probe_queues(69545320, root=shared_locks)
    assert status["probes"][0]["busy"] is False

    orig_unlink = Path.unlink

    def deny_unlink(self, *args, **kwargs):
        if self == active_lock:
            raise PermissionError(13, "Owned by Administrator")
        return orig_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", deny_unlink)
    with pytest.raises(PermissionError, match="OPENJLINK_LOCK_DIR"):
        _open_stream(active_lock, create=True, shared=True)

    monkeypatch.setattr(Path, "unlink", orig_unlink)
    calls = {"rdwr_blocked_once": False}

    def deny_first_rdwr_until_unlinked(path_str, flags, mode=0o777):
        if Path(path_str) == active_lock and (flags & os.O_RDWR) and not calls["rdwr_blocked_once"]:
            calls["rdwr_blocked_once"] = True
            raise PermissionError(13, "Stale admin ACL")
        return real_os_open(path_str, flags, mode)

    monkeypatch.setattr(os, "open", deny_first_rdwr_until_unlinked)
    recreated = _open_stream(active_lock, create=True, shared=True)
    recreated.close()
    assert calls["rdwr_blocked_once"] is True and active_lock.is_file()


def test_windows_sandbox_permission_hints_and_fallback_venv(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJLINK_LOCK_DIR", str(tmp_path / "locks"))
    monkeypatch.setattr("openjlink.locking._is_windows", lambda: True)
    monkeypatch.setenv("CODEX_SANDBOX", "workspace-write")

    hint = format_permission_hint(PermissionError(13, "Access is denied"))
    assert "sandbox escalation" in hint
    usb_hint = format_permission_hint(RuntimeError("No connected J-Link USB probe detected"))
    assert "sandbox escalation" in usb_hint

    def deny_serial(*args, **kwargs):
        raise PermissionError(13, "Access is denied: COM5")

    monkeypatch.setattr("serial.serial_for_url", deny_serial)
    with pytest.raises(RuntimeError, match="sandbox escalation"):
        serial_exchange("COM5", "", timeout=0.05)


def test_write_memory_flash_and_null_guard_without_quarantine(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJLINK_LOCK_DIR", str(tmp_path / "locks"))
    xml_path, _, _ = _make_device_env(tmp_path)
    probe = DeviceAwareProbe()

    wb = Workbench(tmp_path / "state", factory=lambda dll: probe)
    try:
        wb.connect(69545320, "RN7326_SOC_V2", devices_xml_path=str(xml_path))
        with pytest.raises(InputError, match="Flash region"):
            wb.write_memory(0x00000000, "11223344", confirm=True)
        with pytest.raises(InputError, match="Flash region"):
            wb.write_memory(0x00008000, "deadbeef", confirm=True)
        assert probe.writes == []
        assert wb.quarantine is False

        with pytest.raises(InputError, match="Flash region"):
            wb.write_regions(
                [{"address": 0x10000100, "data_hex": "aa"}, {"address": 0x00000000, "data_hex": "bb"}],
                confirm=True,
            )
        assert 0x10000100 not in probe.mem
        assert wb.quarantine is False

        ok_ram = wb.write_memory(0x10000100, "aabbccdd", confirm=True)
        assert ok_ram["verified"] is True
        assert bytes(probe.mem[0x10000100 + i] for i in range(4)) == b"\xaa\xbb\xcc\xdd"

        forced = wb.write_memory(0x00000000, "5566", confirm=True, allow_flash=True)
        assert forced["verified"] is True
    finally:
        wb.close()

    generic_probe = DeviceAwareProbe()
    wb_gen = Workbench(tmp_path / "gen-state", factory=lambda dll: generic_probe)
    try:
        wb_gen.connect(69545321, "UnknownCoreOnly")
        with pytest.raises(InputError, match="NULL/vector address"):
            wb_gen.write_memory(0x00000000, "0102", confirm=True)
        with pytest.raises(InputError, match="NULL/vector address"):
            wb_gen.write_memory(0x00000018, "01020304", confirm=True)
        assert wb_gen.quarantine is False
        assert wb_gen.write_memory(100, "abcd", confirm=True)["verified"] is True
    finally:
        wb_gen.close()


def test_multi_image_program_single_pass_overlap_guard_and_auto_symbols(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJLINK_LOCK_DIR", str(tmp_path / "locks"))
    xml_path, _, _ = _make_device_env(tmp_path)

    boot_ihex = tmp_path / "mini_boot.hex"
    boot_ihex.write_text(":040000001122334452\n:00000001FF\n", encoding="ascii")
    app_elf_min = tmp_path / "mini_app.elf"
    _build_minimal_app_elf(app_elf_min, 0x8000, b"\xAA\xBB\xCC\xDD" * 8, 0x10000000, 64)

    probe_min = DeviceAwareProbe()
    wb_min = Workbench(tmp_path / "min-state", factory=lambda dll: probe_min)
    try:
        wb_min.connect(69545320, "RN7326_SOC_V2", devices_xml_path=str(xml_path))
        with pytest.raises(InputError, match="not both"):
            wb_min.program(path=str(boot_ihex), paths=[str(boot_ihex)], confirm=True)

        overlap_hex = tmp_path / "overlap.hex"
        overlap_hex.write_text(":020002009988DB\n:00000001FF\n", encoding="ascii")
        with pytest.raises(InputError, match="Overlapping image segments"):
            wb_min.program(paths=[str(boot_ihex), str(overlap_hex)], confirm=True)
        assert probe_min.flashes == 0

        res_min = wb_min.program(paths=[str(boot_ihex), str(app_elf_min)], reset_after=True, confirm=True)
        assert res_min["verified"] is True
        assert len(res_min["sources"]) == 2
        assert probe_min.flashes == 1
        assert probe_min.running is True
        assert bytes(probe_min.mem[i] for i in range(4)) == b"\x11\x22\x33\x44"
        assert bytes(probe_min.mem[0x8000 + i] for i in range(4)) == b"\xAA\xBB\xCC\xDD"
    finally:
        wb_min.close()

    boot_hex, boot_bytes, app_elf = _compile_boot_and_app(tmp_path)
    probe = DeviceAwareProbe()
    wb = Workbench(tmp_path / "full-state", factory=lambda dll: probe)
    try:
        wb.connect(69545320, "RN7326_SOC_V2", devices_xml_path=str(xml_path))
        prog = wb.program(paths=[str(boot_hex), str(app_elf)], reset_after=True, confirm=True)
        assert prog["verified"] is True
        assert prog["symbols_verified"] is True
        assert Path(prog["auto_loaded_symbols"]).resolve() == app_elf.resolve()
        assert probe.flashes == 1
        assert bytes(probe.mem[i] for i in range(len(boot_bytes))) == boot_bytes

        wr = wb.write_variable("g_counter", 777, confirm=True)
        assert wr["verified"] is True
        assert wb.read_variable("g_counter")["value"] == 777

        with pytest.raises(InputError, match="Flash region"):
            wb.write_variable("g_ro_magic", 1, confirm=True)
    finally:
        wb.close()

    wb_fast = Workbench(tmp_path / "fresh-anchor-state", factory=lambda dll: probe)
    try:
        wb_fast.connect(69545320, "RN7326_SOC_V2", devices_xml_path=str(xml_path))
        loaded = wb_fast.load_symbols(str(app_elf))
        assert loaded["symbols_verified"] is False
        assert wb_fast.write_variable("g_counter", 888, confirm=True)["verified"] is True
        assert wb_fast.read_variable("g_counter")["value"] == 888
    finally:
        wb_fast.close()

    probe.mem[0x8000] ^= 0xFF
    wb_bad = Workbench(tmp_path / "corrupt-anchor-state", factory=lambda dll: probe)
    try:
        wb_bad.connect(69545320, "RN7326_SOC_V2", devices_xml_path=str(xml_path))
        wb_bad.load_symbols(str(app_elf))
        with pytest.raises(InputError, match="Verify the current ELF image"):
            wb_bad.write_variable("g_counter", 999, confirm=True)
        assert wb_bad.read_variable("g_counter")["value"] == 888
    finally:
        wb_bad.close()


def test_wait_halt_arch_icsr_read_typed_and_stateless_session(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJLINK_LOCK_DIR", str(tmp_path / "locks"))
    xml_path, _, _ = _make_device_env(tmp_path)
    _, _, app_elf = _compile_boot_and_app(tmp_path)

    probe = DeviceAwareProbe(core="Cortex-M0")
    for idx, bval in enumerate((20).to_bytes(4, "little")):
        probe.mem[0xE000ED04 + idx] = bval
    pkt_bytes = struct.pack("<IIHHI", 0x10000200, 987654, 80, 3, 42)
    for idx, bval in enumerate(pkt_bytes):
        probe.mem[0x10000100 + idx] = bval

    wb = Workbench(tmp_path / "dbg-state", factory=lambda dll: probe)
    try:
        wb.connect(69545320, "RN7326_SOC_V2", devices_xml_path=str(xml_path))
        wb.load_symbols(str(app_elf))

        probe.running = True
        to_res = wb.wait_halt(timeout_s=0.02, poll_ms=5.0)
        assert to_res["halted"] is False and to_res["timed_out"] is True

        def delayed_halt():
            time.sleep(0.025)
            probe.running = False

        t = threading.Thread(target=delayed_halt, daemon=True)
        t.start()
        hit = wb.wait_halt(timeout_s=1.0, poll_ms=5.0, include_arch=True)
        t.join(timeout=1.0)
        assert hit["halted"] is True and hit["timed_out"] is False
        assert hit["registers"]["r0"] == 0x10000100
        assert hit["registers"]["arch"] == {
            "icsr": 20,
            "vectactive": 20,
            "in_isr": True,
            "irqn": 4,
        }
        assert "arch" not in wb.core_registers(include_arch=False)

        decoded = wb.read_typed(0x10000100, "WavePkt_t")
        fields = decoded["value"]["fields"]
        assert fields["p_in"] == 0x10000200
        assert fields["timestamp"] == 987654
        assert fields["wave_len"] == 80
        assert fields["flags"] == 3
        assert fields["sequence"] == 42

        with pytest.raises(InputError, match="Null pointer"):
            wb.read_typed(0, "WavePkt_t")
        with pytest.raises(InputError, match="Flash"):
            wb.read_typed(0x00008000, "WavePkt_t")
        with pytest.raises(InputError, match="outside target RAM"):
            wb.read_typed(0x20000000, "WavePkt_t")
    finally:
        wb.close()

    env = {**os.environ, "OPENJLINK_COMPACT": "1"}
    proc = subprocess.run(
        [sys.executable, "-m", "openjlink", "session"],
        input='{"id":1,"operation":"ping"}\n',
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    resp = json.loads(proc.stdout.splitlines()[0])
    assert resp["ok"] is True and resp["result"]["operation_count"] == 46

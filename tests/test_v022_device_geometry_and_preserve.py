import hashlib
import json
from pathlib import Path
import struct
from types import SimpleNamespace
import pytest
from openjlink.common import InputError
from openjlink.hardware.device_db import (
    check_device_fit,
    compute_erased_sectors,
    hydrate_device_geometry,
    inspect_device,
    parse_flm_geometry,
    parse_jlink_devices_xml,
)
from openjlink.session import Workbench
from tests.test_workbench import Probe


def _build_minimal_flm(path: Path, name: str, dev_addr: int, dev_size: int, page_size: int, sectors: list[tuple[int, int]]):
    """Build a minimal little-endian ELF32 file containing a CMSIS FlashDevice symbol."""
    name_bytes = name.encode("ascii")[:127].ljust(128, b"\x00")
    payload = bytearray(
        struct.pack(
            "<H128sHIIIIB3xII",
            0x0101,
            name_bytes,
            1,
            dev_addr,
            dev_size,
            page_size,
            0,
            0xFF,
            1000,
            5000,
        )
    )
    for sec_size, sec_off in sectors:
        payload.extend(struct.pack("<II", sec_size, sec_off))
    payload.extend(struct.pack("<II", 0xFFFFFFFF, 0xFFFFFFFF))

    shstrtab = b"\x00.rodata\x00.symtab\x00.strtab\x00.shstrtab\x00"
    strtab = b"\x00FlashDevice\x00"
    symtab = (
        struct.pack("<IIIBBH", 0, 0, 0, 0, 0, 0)
        + struct.pack("<IIIBBH", 1, 0, len(payload), 0x11, 0, 1)
    )

    ehdr_size = 52
    off_rodata = ehdr_size
    off_symtab = off_rodata + len(payload)
    off_strtab = off_symtab + len(symtab)
    off_shstrtab = off_strtab + len(strtab)
    off_shdrs = (off_shstrtab + len(shstrtab) + 3) & ~3
    pad = b"\x00" * (off_shdrs - (off_shstrtab + len(shstrtab)))

    ehdr = struct.pack(
        "<16sHHIIIIIHHHHHH",
        b"\x7fELF\x01\x01\x01" + b"\x00" * 9,
        1,
        40,
        1,
        0,
        0,
        off_shdrs,
        0,
        ehdr_size,
        0,
        0,
        40,
        5,
        4,
    )

    def shdr(name_idx, sh_type, flags, addr, offset, size, link=0, info=0, align=4, entsize=0):
        return struct.pack("<IIIIIIIIII", name_idx, sh_type, flags, addr, offset, size, link, info, align, entsize)

    shdrs = b"".join([
        shdr(0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
        shdr(shstrtab.index(b".rodata"), 1, 2, 0, off_rodata, len(payload), 0, 0, 4, 0),
        shdr(shstrtab.index(b".symtab"), 2, 0, 0, off_symtab, len(symtab), 3, 1, 4, 16),
        shdr(shstrtab.index(b".strtab"), 3, 0, 0, off_strtab, len(strtab), 0, 0, 1, 0),
        shdr(shstrtab.index(b".shstrtab"), 3, 0, 0, off_shstrtab, len(shstrtab), 0, 0, 1, 0),
    ])
    path.write_bytes(ehdr + bytes(payload) + symtab + strtab + shstrtab + pad + shdrs)


def _build_minimal_app_elf(path: Path, flash_addr: int, flash_data: bytes, ram_addr: int, bss_size: int):
    """Build a minimal ELF32 with .text in Flash and .bss in RAM."""
    shstrtab = b"\x00.text\x00.bss\x00.shstrtab\x00"
    ehdr_size = 52
    phdr_size = 32
    off_phdrs = ehdr_size
    off_text = off_phdrs + 2 * phdr_size
    off_shstrtab = off_text + len(flash_data)
    off_shdrs = (off_shstrtab + len(shstrtab) + 3) & ~3
    pad = b"\x00" * (off_shdrs - (off_shstrtab + len(shstrtab)))

    ehdr = struct.pack(
        "<16sHHIIIIIHHHHHH",
        b"\x7fELF\x01\x01\x01" + b"\x00" * 9,
        2,
        40,
        1,
        flash_addr | 1,
        off_phdrs,
        off_shdrs,
        0,
        ehdr_size,
        phdr_size,
        2,
        40,
        4,
        3,
    )
    phdr_text = struct.pack("<IIIIIIII", 1, off_text, flash_addr, flash_addr, len(flash_data), len(flash_data), 5, 4)
    phdr_bss = struct.pack("<IIIIIIII", 1, 0, ram_addr, flash_addr + len(flash_data), 0, bss_size, 6, 4)

    def shdr(name_idx, sh_type, flags, addr, offset, size, align=4):
        return struct.pack("<IIIIIIIIII", name_idx, sh_type, flags, addr, offset, size, 0, 0, align, 0)

    shdrs = b"".join([
        shdr(0, 0, 0, 0, 0, 0, 0),
        shdr(shstrtab.index(b".text"), 1, 6, flash_addr, off_text, len(flash_data)),
        shdr(shstrtab.index(b".bss"), 8, 3, ram_addr, 0, bss_size),
        shdr(shstrtab.index(b".shstrtab"), 3, 0, 0, off_shstrtab, len(shstrtab), 1),
    ])
    path.write_bytes(ehdr + phdr_text + phdr_bss + flash_data + shstrtab + pad + shdrs)


def _make_device_env(tmp_path: Path):
    sdk_root = tmp_path / "SEGGER"
    flm_dir = sdk_root / "Devices" / "Renergy"
    flm_dir.mkdir(parents=True)
    flm_v2 = flm_dir / "RN_CM0_Devices.FLM"
    flm_old = flm_dir / "RN202x_256KB.FLM"
    _build_minimal_flm(flm_v2, "RN CM0 Devices", 0x0, 0x80000, 0x1000, [(0x4000, 0x0)])
    _build_minimal_flm(flm_old, "RN202x 256KB", 0x0, 0x40000, 0x800, [(0x1000, 0x0)])

    xml_path = sdk_root / "JLinkDevices.xml"
    xml_path.write_text(
        """<DataBase>
  <Device>
    <ChipInfo Vendor="Renergy" Name="RN7326" Core="JLINK_CORE_CORTEX_M0" WorkRAMAddr="0x10000000" WorkRAMSize="0x8000"/>
    <FlashBankInfo Name="RN202x_256KB" BaseAddr="0x00000000" MaxSize="0x40000" Loader="Devices/Renergy/RN202x_256KB.FLM" LoaderType="FLASH_ALGO_TYPE_OPEN" AlwaysPresent="1"/>
  </Device>
  <Device>
    <ChipInfo Vendor="Renergy" Name="RN7326_SOC_B" Core="JLINK_CORE_CORTEX_M0" WorkRAMAddr="0x10000000" WorkRAMSize="0xB800"/>
    <FlashBankInfo Name="Code Flash" BaseAddr="0x00000000" MaxSize="0x40000" Loader="Devices/Renergy/RN_CM0_Devices.FLM" LoaderType="FLASH_ALGO_TYPE_OPEN" AlwaysPresent="1"/>
  </Device>
  <Device>
    <ChipInfo Vendor="Renergy" Name="RN7326_SOC_V2" Core="JLINK_CORE_CORTEX_M0" WorkRAMAddr="0x10000000" WorkRAMSize="0x17000"/>
    <FlashBankInfo Name="Code Flash" BaseAddr="0x00000000" MaxSize="0x80000" Loader="Devices/Renergy/RN_CM0_Devices.FLM" LoaderType="FLASH_ALGO_TYPE_OPEN" AlwaysPresent="1"/>
  </Device>
</DataBase>
""",
        encoding="utf-8",
    )
    return xml_path, flm_v2, flm_old


class ProgressProbe(Probe):
    product_name = "J-Link"
    hardware_version = "V9"
    firmware_version = "FW"
    capabilities = 1

    class hardware_status:
        VTarget = 3390

    def __init__(self, devices=None):
        super().__init__()
        self._devices = devices or []
        self.halt_events = []

    def core_name(self):
        return "Cortex-M0"

    def num_supported_devices(self):
        return len(self._devices)

    def supported_device(self, index):
        name, fa, fs, ra, rs = self._devices[index]
        return SimpleNamespace(sName=name.encode("ascii"), FlashAddr=fa, FlashSize=fs, RAMAddr=ra, RAMSize=rs, CoreId=0)

    def halt(self):
        self.halt_events.append("halt")
        super().halt()

    def restart(self):
        self.halt_events.append("resume")
        super().restart()

    def flash_file(self, path, address, on_progress=None):
        if on_progress is not None:
            on_progress(b"Compare", b"Comparing flash", 0)
            on_progress(b"Erase", b"Erasing sectors", 50)
            on_progress(b"Flash", b"Programming flash", 100)
            on_progress(b"Verify", b"Verifying flash", 100)
        super().flash_file(path, address)


def test_flm_parser_and_nonuniform_sector_calculation(tmp_path):
    flm = tmp_path / "mixed.FLM"
    _build_minimal_flm(flm, "Mixed Flash", 0x08000000, 0x40000, 0x400, [(0x4000, 0x0), (0x10000, 0x10000)])
    geo = parse_flm_geometry(flm)
    assert geo["name"] == "Mixed Flash"
    assert geo["page_size"] == 0x400
    assert geo["sectors"] == [{"offset": 0x0, "size": 0x4000}, {"offset": 0x10000, "size": 0x10000}]

    dev = {
        "name": "MixedMCU",
        "flash_banks": [{"name": "Main", "base_address": 0x08000000, "size": 0x40000, "sectors": geo["sectors"]}],
    }
    erased = compute_erased_sectors([(0x0800C100, b"\xAA" * 0x5000)], dev)
    assert erased == [
        {"address": 0x0800C000, "size": 0x4000, "bank": "Main"},
        {"address": 0x08010000, "size": 0x10000, "bank": "Main"},
    ]


def test_inspect_device_xml_and_similar_variants(tmp_path, monkeypatch):
    xml_path, _, _ = _make_device_env(tmp_path)
    monkeypatch.setattr("openjlink.hardware.device_db.discover_device_databases", lambda tools=None: [str(xml_path)])
    monkeypatch.setattr("openjlink.hardware.device_db.new_probe", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("no dll")))

    parsed = parse_jlink_devices_xml([str(xml_path)])
    hydrated = hydrate_device_geometry(parsed["RN7326_SOC_V2"])
    assert hydrated["flash_banks"][0]["sectors"] == [{"offset": 0, "size": 0x4000}]

    info = inspect_device(device="RN7326", devices_xml_path=str(xml_path))
    assert info["found"] is True
    assert info["hardware_accessed"] is False
    assert info["device"]["flash_size"] == 0x40000
    similar_names = [d["name"] for d in info["similar_devices"]]
    assert "RN7326_SOC_V2" in similar_names and "RN7326_SOC_B" in similar_names

    listed = inspect_device(query="RN7326", devices_xml_path=str(xml_path))
    assert listed["total"] == 3


def test_wrong_device_detected_on_load_symbols_and_blocked_before_flash(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJLINK_LOCK_DIR", str(tmp_path / "locks"))
    xml_path, _, _ = _make_device_env(tmp_path)
    monkeypatch.setattr("openjlink.hardware.device_db.discover_device_databases", lambda tools=None: [str(xml_path)])

    elf_path = tmp_path / "application.axf"
    _build_minimal_app_elf(elf_path, flash_addr=0x8000, flash_data=b"\x11\x22\x33\x44" * 64, ram_addr=0x10002000, bss_size=0xE578)

    probe = ProgressProbe([
        ("RN7326", 0x0, 0x40000, 0x10000000, 0x8000),
        ("RN7326_SOC_B", 0x0, 0x40000, 0x10000000, 0xB800),
        ("RN7326_SOC_V2", 0x0, 0x80000, 0x10000000, 0x17000),
    ])
    wb = Workbench(tmp_path / "state", factory=lambda dll: probe)
    try:
        conn = wb.connect(69545320, "RN7326", devices_xml_path=str(xml_path))
        assert conn["device_info"]["flash_size"] == 0x40000
        assert any(d["name"] == "RN7326_SOC_V2" for d in conn["similar_devices"])

        sym = wb.load_symbols(str(elf_path))
        assert "device_mismatch" in sym
        assert sym["device_mismatch"]["ok"] is False
        assert any(d["name"] == "RN7326_SOC_V2" for d in sym["device_mismatch"]["recommended_devices"])

        with pytest.raises(InputError, match="RN7326_SOC_V2"):
            wb.program(path=str(elf_path), confirm=True)
        assert probe.flashes == 0
    finally:
        wb.close()


def test_shared_erase_sector_with_preserved_range_is_blocked_before_flash(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJLINK_LOCK_DIR", str(tmp_path / "locks"))
    xml_path, _, _ = _make_device_env(tmp_path)
    monkeypatch.setattr("openjlink.hardware.device_db.discover_device_databases", lambda tools=None: [str(xml_path)])

    # Boot image ends at 0x6FBC (inside 16 KiB sector 0x4000..0x7FFF), while APP_CONFIG is at 0x7E00..0x8000.
    boot_bin = tmp_path / "boot.bin"
    boot_bin.write_bytes(b"\x5A" * 0x6FBC)

    probe = ProgressProbe([("RN7326_SOC_V2", 0x0, 0x80000, 0x10000000, 0x17000)])
    wb = Workbench(tmp_path / "state", factory=lambda dll: probe)
    try:
        wb.connect(69545320, "RN7326_SOC_V2", devices_xml_path=str(xml_path))
        with pytest.raises(InputError, match=r"0x00004000\.\.0x00008000.*0x00007E00\.\.0x00008000"):
            wb.program(
                path=str(boot_bin),
                base_address=0x0,
                preserve_ranges=[{"address": 0x7E00, "size": 512}],
                confirm=True,
            )
        assert probe.flashes == 0
    finally:
        wb.close()


def test_large_preserve_ranges_38400b_backup_sectors_trace_and_optional_allowed_ranges(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJLINK_LOCK_DIR", str(tmp_path / "locks"))
    xml_path, _, _ = _make_device_env(tmp_path)
    monkeypatch.setattr("openjlink.hardware.device_db.discover_device_databases", lambda tools=None: [str(xml_path)])

    app_bin = tmp_path / "app.bin"
    app_payload = bytes((i * 13 + 7) & 0xFF for i in range(0x10000))
    app_bin.write_bytes(app_payload)

    probe = ProgressProbe([("RN7326_SOC_V2", 0x0, 0x80000, 0x10000000, 0x17000)])
    app_cfg = bytes((i * 3 + 1) & 0xFF for i in range(512))
    lfs_data = bytes((i * 7 + 5) & 0xFF for i in range(37888))
    for i, b in enumerate(app_cfg):
        probe.mem[0x7E00 + i] = b
    for i, b in enumerate(lfs_data):
        probe.mem[0x76C00 + i] = b

    backup_dir = tmp_path / "backups"
    wb = Workbench(tmp_path / "state", factory=lambda dll: probe)
    try:
        wb.connect(69545320, "RN7326_SOC_V2", devices_xml_path=str(xml_path))
        result = wb.program(
            path=str(app_bin),
            base_address=0x8000,
            preserve_ranges=[
                {"address": 0x7E00, "size": 512},
                {"address": 0x76C00, "size": 37888},
            ],
            preserve_backup_dir=str(backup_dir),
            confirm=True,
        )
        assert result["verified"] is True
        assert result["preserved_ranges_verified"] == 2
        assert len(result["planned_erase_sectors"]) == 4
        assert result["planned_erase_sectors"][0]["address"] == 0x8000
        assert result["planned_erase_sectors"][-1]["address"] == 0x14000
        assert [row["action"] for row in result["flash_trace"]] == ["Compare", "Erase", "Flash", "Verify"]

        p0, p1 = result["preserved_ranges"]
        assert p0["sha256"] == hashlib.sha256(app_cfg).hexdigest()
        assert p1["sha256"] == hashlib.sha256(lfs_data).hexdigest()
        assert Path(p0["backup_path"]).read_bytes() == app_cfg
        assert Path(p1["backup_path"]).read_bytes() == lfs_data
        meta1 = json.loads(Path(p1["backup_path"] + ".meta.json").read_text(encoding="utf-8"))
        assert meta1["sha256"] == p1["sha256"] and meta1["size"] == 37888
    finally:
        wb.close()


def test_large_preserve_range_detects_exact_corrupted_byte_address(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJLINK_LOCK_DIR", str(tmp_path / "locks"))

    class CorruptingProbe(ProgressProbe):
        def flash_file(self, path, address, on_progress=None):
            super().flash_file(path, address, on_progress=on_progress)
            self.mem[0x76C00 + 20005] ^= 0xFF

    app_bin = tmp_path / "app.bin"
    app_bin.write_bytes(b"\xAA" * 256)
    probe = CorruptingProbe()
    for i in range(37888):
        probe.mem[0x76C00 + i] = i & 0xFF

    wb = Workbench(tmp_path / "state", factory=lambda dll: probe)
    try:
        wb.connect(69545320, "GenericMCU")
        expected_addr = 0x76C00 + 20005
        with pytest.raises(RuntimeError, match=rf"Preserved range changed at 0x{expected_addr:08X}"):
            wb.program(
                path=str(app_bin),
                base_address=0x8000,
                preserve_ranges=[{"address": 0x76C00, "size": 37888}],
                confirm=True,
            )
    finally:
        wb.close()


def test_dump_memory_and_read_regions_atomic_halt_and_relaxed_limits(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJLINK_LOCK_DIR", str(tmp_path / "locks"))
    probe = ProgressProbe()
    for i in range(12288):
        probe.mem[0x20000000 + i] = (i * 5) & 0xFF

    wb = Workbench(tmp_path / "state", factory=lambda dll: probe)
    try:
        wb.connect(69545320, "GenericMCU")
        dump_out = tmp_path / "dump.bin"
        dumped = wb.dump_memory(0x20000000, 10000, str(dump_out), atomic_halt=True)
        assert dumped["complete"] is True and dumped["atomic"] is True
        assert probe.halt_events == ["halt", "resume"]
        assert probe.running is True

        probe.halt_events.clear()
        regs = wb.read_regions(
            [{"address": 0x20000000, "size": 6000}, {"address": 0x20002000, "size": 2000}],
            atomic_halt=True,
        )
        assert regs["atomic"] is True
        assert len(bytes.fromhex(regs["regions"][0]["hex"])) == 6000
        assert len(bytes.fromhex(regs["regions"][1]["hex"])) == 2000
        assert probe.halt_events == ["halt", "resume"]
    finally:
        wb.close()


def test_check_device_fit_ignores_unrelated_auxiliary_ram_banks():
    dev = {
        "name": "STM32F4",
        "flash_address": 0x08000000,
        "flash_size": 0x80000,
        "ram_address": 0x20000000,
        "ram_size": 0x20000,
        "flash_banks": [{"name": "Flash", "base_address": 0x08000000, "size": 0x80000}],
    }
    # CCM RAM at 0x10000000 is outside the 0x20000000 main SRAM window and should not false-positive.
    fit = check_device_fit(dev, flash_ranges=[(0x08000000, 0x10000)], ram_ranges=[(0x10000000, 0x10000), (0x20000000, 0x10000)])
    assert fit["ok"] is True


def test_program_reads_preserve_ranges_before_reset_before_to_avoid_bootrom_remap(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJLINK_LOCK_DIR", str(tmp_path / "locks"))
    xml_path, _, _ = _make_device_env(tmp_path)
    monkeypatch.setattr("openjlink.hardware.device_db.discover_device_databases", lambda tools=None: [str(xml_path)])

    events = []

    class BootRomRemapProbe(ProgressProbe):
        def __init__(self):
            super().__init__([("RN7326_SOC_V2", 0x0, 0x80000, 0x10000000, 0x17000)])
            self.remap_bootrom = False

        def halt(self):
            events.append("halt")
            super().halt()

        def reset(self, halt=True):
            events.append(("reset", halt))
            self.remap_bootrom = bool(halt)
            super().reset(halt=halt)

        def flash_file(self, path, address, on_progress=None):
            events.append("flash_file")
            # FLM Init() clears SYSCTL->MAP_CTRL back to linear Flash mapping (REMAP=0).
            self.remap_bootrom = False
            super().flash_file(path, address, on_progress=on_progress)

        def memory_read8(self, address, size):
            if self.remap_bootrom and address >= 0x76C00:
                return [0xFF] * size
            return super().memory_read8(address, size)

    app_bin = tmp_path / "app.bin"
    app_bin.write_bytes(b"\x34" * 512)
    probe = BootRomRemapProbe()
    lfs_bytes = bytes([0x75, 0x00, 0x00, 0x00]) + b"littlefs" + bytes(500)
    for i, b in enumerate(lfs_bytes):
        probe.mem[0x76C00 + i] = b

    backup_dir = tmp_path / "backups"
    wb = Workbench(tmp_path / "state", factory=lambda dll: probe)
    try:
        wb.connect(69545320, "RN7326_SOC_V2", devices_xml_path=str(xml_path))
        result = wb.program(
            path=str(app_bin),
            base_address=0x8000,
            preserve_ranges=[{"address": 0x76C00, "size": len(lfs_bytes)}],
            preserve_backup_dir=str(backup_dir),
            reset_before=True,
            confirm=True,
        )
        assert result["verified"] is True
        assert result["preserved_ranges_verified"] == 1
        assert events[:3] == ["halt", ("reset", True), "flash_file"]
        bpath = Path(result["preserved_ranges"][0]["backup_path"])
        assert bpath.read_bytes()[:4] == b"\x75\x00\x00\x00"
    finally:
        wb.close()


def test_program_elf_exports_section_lmas_to_ihex_and_cleans_temp_files(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJLINK_LOCK_DIR", str(tmp_path / "locks"))
    elf_path = tmp_path / "split_app.axf"
    shstrtab = b"\x00.text\x00.shstrtab\x00"
    flash_data = b"\xDE\xAD\xBE\xEF" * 16
    ehdr_size = 52
    phdr_size = 32
    off_phdrs = ehdr_size
    off_text = 0x200
    pad_before_text = b"\x00" * (off_text - (off_phdrs + phdr_size))
    off_shstrtab = off_text + len(flash_data)
    off_shdrs = (off_shstrtab + len(shstrtab) + 3) & ~3
    pad_end = b"\x00" * (off_shdrs - (off_shstrtab + len(shstrtab)))

    ehdr = struct.pack(
        "<16sHHIIIIIHHHHHH",
        b"\x7fELF\x01\x01\x01" + b"\x00" * 9,
        2, 40, 1, 0x8001, off_phdrs, off_shdrs, 0, ehdr_size, phdr_size, 1, 40, 3, 2,
    )
    # PT_LOAD intentionally starts at p_paddr=0x7E00 (covering file offset 0), while .text is at 0x8000.
    phdr = struct.pack("<IIIIIIII", 1, 0, 0x7E00, 0x7E00, off_text + len(flash_data), off_text + len(flash_data), 5, 4)

    def shdr(name_idx, sh_type, flags, addr, offset, size, align=4):
        return struct.pack("<IIIIIIIIII", name_idx, sh_type, flags, addr, offset, size, 0, 0, align, 0)

    shdrs = b"".join([
        shdr(0, 0, 0, 0, 0, 0, 0),
        shdr(shstrtab.index(b".text"), 1, 6, 0x8000, off_text, len(flash_data)),
        shdr(shstrtab.index(b".shstrtab"), 3, 0, 0, off_shstrtab, len(shstrtab), 1),
    ])
    elf_path.write_bytes(ehdr + phdr + pad_before_text + flash_data + shstrtab + pad_end + shdrs)

    seen_flash_suffix = []

    class InspectFlashProbe(ProgressProbe):
        def flash_file(self, path, address, on_progress=None):
            seen_flash_suffix.append((Path(path).suffix.lower(), address))
            super().flash_file(path, address, on_progress=on_progress)

    probe = InspectFlashProbe()
    probe.mem[0x7E00] = 0xAA
    state_dir = tmp_path / "state"
    wb = Workbench(state_dir, factory=lambda dll: probe)
    try:
        wb.connect(69545320, "GenericMCU")
        res = wb.program(
            path=str(elf_path),
            allowed_ranges=[{"address": 0x8000, "size": 0x1000}],
            preserve_ranges=[{"address": 0x7E00, "size": 1}],
            confirm=True,
        )
        assert res["verified"] is True
        assert seen_flash_suffix == [(".hex", 0)]
        assert probe.mem[0x7E00] == 0xAA
        assert not list(state_dir.glob("*.axf"))
        assert not list(state_dir.glob("*.hex"))
    finally:
        wb.close()


def test_preserve_failure_clears_persisted_verification_and_rehalts_after_flash(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJLINK_LOCK_DIR", str(tmp_path / "locks"))

    class RunningAfterFlashProbe(ProgressProbe):
        def __init__(self, corrupt=False):
            super().__init__()
            self.corrupt = corrupt
            self.halts_during_verify = []

        def flash_file(self, path, address, on_progress=None):
            super().flash_file(path, address, on_progress=on_progress)
            self.running = True
            if self.corrupt:
                self.mem[0x76C00] ^= 0xFF

        def memory_read8(self, address, size):
            if address == 0x8000:
                self.halts_during_verify.append(not self.running)
            return super().memory_read8(address, size)

    app_bin = tmp_path / "app.bin"
    app_bin.write_bytes(b"\x55" * 64)

    p_ok = RunningAfterFlashProbe(corrupt=False)
    wb_ok = Workbench(tmp_path / "state_ok", factory=lambda dll: p_ok)
    try:
        wb_ok.connect(69545320, "GenericMCU")
        wb_ok.program(path=str(app_bin), base_address=0x8000, confirm=True)
        assert p_ok.halts_during_verify and all(p_ok.halts_during_verify)
    finally:
        wb_ok.close()

    state_fail = tmp_path / "state_fail"
    p_fail = RunningAfterFlashProbe(corrupt=True)
    p_fail.mem[0x76C00] = 0x75
    wb_fail = Workbench(state_fail, factory=lambda dll: p_fail)
    try:
        wb_fail.connect(69545320, "GenericMCU")
        with pytest.raises(RuntimeError, match="Preserved range changed at 0x00076C00"):
            wb_fail.program(
                path=str(app_bin),
                base_address=0x8000,
                preserve_ranges=[{"address": 0x76C00, "size": 1}],
                confirm=True,
            )
        assert wb_fail._load_persisted_segments(69545320, "GenericMCU")[0] is None
        assert not list(state_fail.glob("*.bin"))
    finally:
        wb_fail.close()


def test_restore_verification_survives_transient_read_error(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJLINK_LOCK_DIR", str(tmp_path / "locks"))
    app_bin = tmp_path / "app.bin"
    payload = b"\xAB\xCD" * 64
    app_bin.write_bytes(payload)
    state_dir = tmp_path / "state"

    probe = ProgressProbe()
    for i, b in enumerate(payload):
        probe.mem[0x8000 + i] = b

    wb1 = Workbench(state_dir, factory=lambda dll: probe)
    try:
        wb1.connect(69545320, "GenericMCU")
        wb1.verify_image(str(app_bin), base_address=0x8000)
    finally:
        wb1.close()

    class GlitchProbe(ProgressProbe):
        def memory_read8(self, address, size):
            raise RuntimeError("transient SWD glitch")

    wb2 = Workbench(state_dir, factory=lambda dll: GlitchProbe())
    try:
        wb2.connect(69545320, "GenericMCU")
        assert wb2._verified_segments is None
        assert wb2._load_persisted_segments(69545320, "GenericMCU")[0] is not None
    finally:
        wb2.close()

    wb3 = Workbench(state_dir, factory=lambda dll: probe)
    try:
        wb3.connect(69545320, "GenericMCU")
        assert wb3._verified_segments is not None
    finally:
        wb3.close()


def test_preserve_backup_dir_requires_ranges_and_never_overwrites(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJLINK_LOCK_DIR", str(tmp_path / "locks"))
    app_bin = tmp_path / "app.bin"
    app_bin.write_bytes(b"\x12" * 32)
    backup_dir = tmp_path / "backups"
    probe = ProgressProbe()
    probe.mem[0x76C00] = 0x75

    wb = Workbench(tmp_path / "state", factory=lambda dll: probe)
    try:
        wb.connect(69545320, "GenericMCU")
        with pytest.raises(InputError, match="preserve_backup_dir requires non-empty preserve_ranges"):
            wb.program(path=str(app_bin), base_address=0x8000, preserve_backup_dir=str(backup_dir), confirm=True)

        r1 = wb.program(
            path=str(app_bin),
            base_address=0x8000,
            preserve_ranges=[{"address": 0x76C00, "size": 1}],
            preserve_backup_dir=str(backup_dir),
            confirm=True,
        )
        probe.mem[0x76C00] = 0x76
        r2 = wb.program(
            path=str(app_bin),
            base_address=0x8000,
            preserve_ranges=[{"address": 0x76C00, "size": 1}],
            preserve_backup_dir=str(backup_dir),
            confirm=True,
        )
        p1 = Path(r1["preserved_ranges"][0]["backup_path"])
        p2 = Path(r2["preserved_ranges"][0]["backup_path"])
        assert p1 != p2
        assert p1.read_bytes() == b"\x75"
        assert p2.read_bytes() == b"\x76"
    finally:
        wb.close()


def test_read_peripherals_detects_silent_fault_and_serial_uses_lock_dir(tmp_path, monkeypatch):
    lock_dir = tmp_path / "custom-locks"
    monkeypatch.setenv("OPENJLINK_LOCK_DIR", str(lock_dir))

    from openjlink.protocol.serial import port_lock
    lock = port_lock("COM11")
    assert lock.path.parent == lock_dir.resolve()

    svd = tmp_path / "dev.svd"
    svd.write_text(
        '<device schemaVersion="1.3"><name>M0</name><version>1</version><description>D</description>'
        '<addressUnitBits>8</addressUnitBits><width>32</width><size>32</size><access>read-write</access>'
        '<peripherals><peripheral><name>SYS</name><description>D</description><baseAddress>0x40000000</baseAddress>'
        '<registers><register><name>STAT</name><addressOffset>0</addressOffset></register></registers>'
        '</peripheral></peripherals></device>',
        encoding="utf-8",
    )

    class FaultyPeriphProbe(ProgressProbe):
        def __init__(self):
            super().__init__()
            self._dll = SimpleNamespace(JLINKARM_IsHalted=lambda: 255)

    wb = Workbench(tmp_path / "state", factory=lambda dll: FaultyPeriphProbe())
    try:
        wb.connect(69545320, "GenericMCU")
        wb.load_peripherals(str(svd), "little")
        with pytest.raises(RuntimeError, match="JLINKARM_IsHalted=255"):
            wb.read_peripherals(["SYS.STAT"])
    finally:
        wb.close()


def test_poisoned_swd_link_recovers_after_live_flash_fault_and_uses_auto_width_read(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJLINK_LOCK_DIR", str(tmp_path / "locks"))
    created = []
    auto_calls = []

    class PoisonableProbe(ProgressProbe):
        def __init__(self):
            super().__init__()
            self.poisoned = False
            self.mem[0x1000E860] = 0x34
            self.mem[0x1000E861] = 0x12
            self.mem[0x1000E862] = 0x00
            self.mem[0x1000E863] = 0x00
            self._dll = SimpleNamespace(JLINKARM_IsHalted=lambda: 255 if self.poisoned else (1 if not self.running else 0))

        def memory_read(self, address, size, nbits=None):
            if self.poisoned:
                raise RuntimeError("poisoned SWD handle")
            auto_calls.append((address, size, nbits))
            if address < 0x10000000 and size >= 256:
                self.poisoned = True
                return [0] * size
            return super().memory_read8(address, size)

    def factory(dll):
        p = PoisonableProbe()
        created.append(p)
        return p

    wb = Workbench(tmp_path / "state", factory=factory)
    try:
        wb.connect(69545320, "RN7326_SOC_V2")
        assert len(created) == 1

        # Trigger live Flash read fault that poisons the first probe handle (IsHalted=255).
        with pytest.raises(RuntimeError, match="JLINKARM_IsHalted=255"):
            wb.read_memory(0x8000, 512)

        # OpenJlink should have automatically reopened a fresh handle without resetting/halting target.
        assert len(created) == 2
        assert created[0].poisoned is True
        assert created[1].poisoned is False

        # Subsequent aligned 4-byte RAM read succeeds on the healed handle using auto-width SDK access.
        tick = wb.read_memory(0x1000E860, 4)
        assert tick["hex"] == "34120000"
        assert (0x1000E860, 4, None) in auto_calls
    finally:
        wb.close()


def test_halt_verified_target_skips_live_flash_anchors_on_reconnect(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJLINK_LOCK_DIR", str(tmp_path / "locks"))
    app_bin = tmp_path / "app.bin"
    payload = bytes((i * 11 + 3) & 0xFF for i in range(256))
    app_bin.write_bytes(payload)
    state_dir = tmp_path / "state"

    live_flash_reads = []

    class SinglePortFlashProbe(ProgressProbe):
        def memory_read8(self, address, size):
            if self.running and address < 0x10000000:
                live_flash_reads.append((address, size))
            return super().memory_read8(address, size)

    probe = SinglePortFlashProbe()
    for i, b in enumerate(payload):
        probe.mem[0x8000 + i] = b

    wb1 = Workbench(state_dir, factory=lambda dll: probe)
    try:
        wb1.connect(69545320, "RN7326_SOC_V2")
        wb1.verify_image(str(app_bin), base_address=0x8000, halt_during_verify=True)
    finally:
        wb1.close()

    live_flash_reads.clear()
    wb2 = Workbench(state_dir, factory=lambda dll: probe)
    try:
        wb2.connect(69545320, "RN7326_SOC_V2")
        assert live_flash_reads == []
        assert wb2._verified_segments is not None
        assert wb2._verification_source == "restored_state_dir_cached"
    finally:
        wb2.close()

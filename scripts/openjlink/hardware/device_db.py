import contextlib
import ctypes
from pathlib import Path
import re
import struct
import xml.etree.ElementTree as ET
from elftools.elf.elffile import ELFFile
from openjlink.common import InputError, integer
from openjlink.hardware.probe import discover_device_databases, discover_host_tools, new_probe

_FLASH_DEVICE_HEADER = "<H128sHIIIIB3xII"
_FLASH_DEVICE_HEADER_SIZE = struct.calcsize(_FLASH_DEVICE_HEADER)


def _format_hex(value):
    return f"0x{int(value):08X}"


def _parse_int(value, default=0):
    if value is None:
        return default
    text = str(value).strip()
    if not text:
        return default
    return int(text, 0)


def _resolve_loader_path(loader, xml_path, sdk_dirs=()):
    if not loader:
        return None
    normalized = loader.replace("\\", "/")
    raw = Path(normalized)
    if raw.is_absolute():
        return str(raw.resolve()) if raw.is_file() else str(raw)
    xml_parent = Path(xml_path).resolve().parent
    candidates = [xml_parent / normalized, xml_parent.parent / normalized]
    for folder in sdk_dirs:
        candidates.append(Path(folder) / normalized)
    for candidate in candidates:
        with contextlib.suppress(OSError):
            if candidate.is_file():
                return str(candidate.resolve())
    return None


def parse_flm_geometry(flm_path):
    path = Path(flm_path)
    if not path.is_file():
        return None
    try:
        with path.open("rb") as stream:
            elf = ELFFile(stream)
            symtab = elf.get_section_by_name(".symtab")
            if symtab is None:
                return None
            symbol = None
            for entry in symtab.iter_symbols():
                if entry.name == "FlashDevice":
                    symbol = entry
                    break
            if symbol is None:
                return None
            shndx = symbol["st_shndx"]
            if not isinstance(shndx, int):
                return None
            section = elf.get_section(shndx)
            offset = int(symbol["st_value"]) - int(section["sh_addr"])
            size = int(symbol["st_size"])
            raw = section.data()[offset:offset + size]
            if len(raw) < _FLASH_DEVICE_HEADER_SIZE:
                return None
            endian = "<" if elf.little_endian else ">"
            header_fmt = endian + _FLASH_DEVICE_HEADER[1:]
            ver, name_raw, dev_type, dev_adr, sz_dev, sz_page, _res, val_empty, _to_prog, _to_erase = struct.unpack_from(
                header_fmt, raw, 0
            )
            name = name_raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
            sectors = []
            pos = _FLASH_DEVICE_HEADER_SIZE
            sector_fmt = endian + "II"
            while pos + 8 <= len(raw):
                sz_sector, adr_sector = struct.unpack_from(sector_fmt, raw, pos)
                pos += 8
                if sz_sector == 0xFFFFFFFF and adr_sector == 0xFFFFFFFF:
                    break
                if sz_sector == 0:
                    continue
                sectors.append({"offset": int(adr_sector), "size": int(sz_sector)})
            sectors.sort(key=lambda item: item["offset"])
            return {
                "path": str(path.resolve()),
                "name": name,
                "version": int(ver),
                "type": int(dev_type),
                "base_address": int(dev_adr),
                "size": int(sz_dev),
                "page_size": int(sz_page),
                "empty_byte": int(val_empty),
                "sectors": sectors,
            }
    except Exception:
        return None


def _ordered_xml_paths(devices_xml_path=None, tools=None):
    discovered = discover_device_databases(tools)

    def priority(path_str):
        p = Path(path_str)
        low = str(p).lower().replace("\\", "/")
        if "/appdata/" in low or "/.config/" in low or "/application support/" in low:
            return (0, low)
        if p.parent.name.lower() == "devices":
            return (1, low)
        return (2, low)

    ordered = sorted(discovered, key=priority)
    if devices_xml_path:
        resolved = str(Path(devices_xml_path).expanduser().resolve())
        ordered = [p for p in ordered if p != resolved] + [resolved]
    return ordered


def parse_jlink_devices_xml(xml_paths):
    entries = {}
    sdk_dirs = [Path(p).resolve().parent for p in xml_paths]
    for xml_file in xml_paths:
        path = Path(xml_file)
        if not path.is_file():
            continue
        try:
            tree = ET.parse(path)
        except Exception:
            continue
        root = tree.getroot()
        for dev in root.findall(".//Device"):
            chip = dev.find("ChipInfo")
            if chip is None:
                continue
            name = (chip.attrib.get("Name") or "").strip()
            if not name:
                continue
            banks = []
            for bank in dev.findall("FlashBankInfo"):
                base_addr = _parse_int(bank.attrib.get("BaseAddr"), 0)
                max_size = _parse_int(bank.attrib.get("MaxSize"), 0)
                loader = (bank.attrib.get("Loader") or "").strip() or None
                banks.append({
                    "name": (bank.attrib.get("Name") or "").strip() or None,
                    "base_address": base_addr,
                    "size": max_size,
                    "loader": loader,
                    "loader_path": None,
                    "_xml_path": str(path.resolve()),
                })
            entries[name] = {
                "name": name,
                "vendor": (chip.attrib.get("Vendor") or "").strip() or None,
                "core": (chip.attrib.get("Core") or "").strip() or None,
                "ram_address": _parse_int(chip.attrib.get("WorkRAMAddr"), 0),
                "ram_size": _parse_int(chip.attrib.get("WorkRAMSize"), 0),
                "flash_address": banks[0]["base_address"] if banks else 0,
                "flash_size": sum(b["size"] for b in banks) if banks else 0,
                "flash_banks": banks,
                "source_xml": str(path.resolve()),
                "_sdk_dirs": [str(d) for d in sdk_dirs],
            }
    return entries


def hydrate_device_geometry(entry):
    if not entry:
        return entry
    sdk_dirs = entry.get("_sdk_dirs") or ()
    banks_out = []
    for bank in entry.get("flash_banks") or []:
        clean = {k: v for k, v in bank.items() if not k.startswith("_")}
        if clean.get("loader") and not clean.get("sectors"):
            xml_path = bank.get("_xml_path") or entry.get("source_xml")
            loader_path = clean.get("loader_path") or (_resolve_loader_path(clean["loader"], xml_path, sdk_dirs) if xml_path else None)
            clean["loader_path"] = loader_path
            flm = parse_flm_geometry(loader_path) if loader_path else None
            if flm is not None:
                clean["page_size"] = flm["page_size"]
                clean["empty_byte"] = flm["empty_byte"]
                clean["sectors"] = flm["sectors"]
        banks_out.append(clean)
    hydrated = {k: v for k, v in entry.items() if not k.startswith("_")}
    hydrated["flash_banks"] = banks_out
    return hydrated


def _read_sdk_devices(probe):
    if not all(callable(getattr(probe, attr, None)) for attr in ("num_supported_devices", "supported_device")):
        return {}
    devices = {}
    try:
        count = int(probe.num_supported_devices())
    except Exception:
        return {}
    for index in range(count):
        try:
            info = probe.supported_device(index)
            raw_name = info.sName
            if isinstance(raw_name, bytes):
                name = raw_name.decode("utf-8", errors="replace")
            elif isinstance(raw_name, str):
                name = raw_name
            else:
                val = ctypes.cast(raw_name, ctypes.c_char_p).value
                name = val.decode("utf-8", errors="replace") if val else ""
            if not name:
                continue
            devices[name] = {
                "name": name,
                "flash_address": int(info.FlashAddr),
                "flash_size": int(info.FlashSize),
                "ram_address": int(info.RAMAddr),
                "ram_size": int(info.RAMSize),
                "core_id": int(info.CoreId),
                "sdk_index": index,
            }
        except Exception:
            continue
    return devices


def load_device_catalog(dll_path=None, devices_xml_path=None, probe=None):
    tools = discover_host_tools()
    xml_paths = _ordered_xml_paths(devices_xml_path=devices_xml_path, tools=tools)
    xml_entries = parse_jlink_devices_xml(xml_paths)

    sdk_entries = {}
    owned_probe = None
    try:
        target_probe = probe
        if target_probe is None:
            with contextlib.suppress(Exception):
                owned_probe = new_probe(dll_path, quiet_log=True)
                target_probe = owned_probe
        if target_probe is not None:
            sdk_entries = _read_sdk_devices(target_probe)
    finally:
        if owned_probe is not None:
            with contextlib.suppress(Exception):
                owned_probe.close()

    catalog = {}
    for name in sorted(set(sdk_entries) | set(xml_entries)):
        sdk = sdk_entries.get(name)
        xml = xml_entries.get(name)
        if sdk and xml:
            merged = {
                **sdk,
                "vendor": xml["vendor"],
                "core": xml["core"],
                "flash_banks": xml["flash_banks"],
                "source_xml": xml["source_xml"],
                "_sdk_dirs": xml.get("_sdk_dirs", []),
            }
            if merged["flash_size"] == 0 and xml["flash_size"] > 0:
                merged["flash_address"] = xml["flash_address"]
                merged["flash_size"] = xml["flash_size"]
            if merged["ram_size"] == 0 and xml["ram_size"] > 0:
                merged["ram_address"] = xml["ram_address"]
                merged["ram_size"] = xml["ram_size"]
            catalog[name] = merged
        elif xml:
            catalog[name] = dict(xml)
        else:
            entry = dict(sdk)
            entry["flash_banks"] = (
                [{"name": "Flash", "base_address": entry["flash_address"], "size": entry["flash_size"], "loader": None, "loader_path": None}]
                if entry["flash_size"] > 0
                else []
            )
            catalog[name] = entry
    return catalog, xml_paths


def _family_stem(device_name):
    cleaned = device_name.strip().lstrip("-_")
    stem = re.split(r"[_-]", cleaned, maxsplit=1)[0]
    return stem.lower()


def _summarize_device(entry):
    summary = {
        "name": entry["name"],
        "flash_address": entry["flash_address"],
        "flash_size": entry["flash_size"],
        "ram_address": entry["ram_address"],
        "ram_size": entry["ram_size"],
    }
    if entry.get("vendor"):
        summary["vendor"] = entry["vendor"]
    if entry.get("core"):
        summary["core"] = entry["core"]
    banks = entry.get("flash_banks") or []
    if banks:
        loaders = [b["loader"] for b in banks if b.get("loader")]
        if loaders:
            summary["loaders"] = loaders
    return summary


def find_similar_devices(device, catalog, limit=8):
    if not device or not catalog:
        return []
    target = device.strip()
    low = target.lower()
    stem = _family_stem(target)
    scored = []
    for name, entry in catalog.items():
        if name == target:
            continue
        name_low = name.lower()
        name_stem = _family_stem(name)
        score = None
        if len(low) >= 3 and len(name_low) >= 3 and (name_low.startswith(low) or low.startswith(name_low)):
            score = (0, abs(len(name) - len(target)), name)
        elif len(stem) >= 4 and len(name_stem) >= 4 and name_stem == stem:
            score = (1, abs(len(name) - len(target)), name)
        elif len(stem) >= 5 and len(name_stem) >= 5 and (stem in name_low or name_stem in low):
            score = (2, abs(len(name) - len(target)), name)
        if score is not None:
            scored.append((score, entry))
    scored.sort(key=lambda item: item[0])
    return [_summarize_device(entry) for _, entry in scored[:limit]]


def _bank_sectors_for_span(bank, seg_start, seg_end):
    sectors = bank.get("sectors") or []
    if not sectors:
        return []
    bank_start = int(bank["base_address"])
    bank_size = int(bank["size"])
    bank_end = bank_start + bank_size
    lo = max(seg_start, bank_start)
    hi = min(seg_end, bank_end)
    if lo >= hi:
        return []
    hit = []
    for idx, spec in enumerate(sectors):
        reg_start = bank_start + int(spec["offset"])
        sec_size = int(spec["size"])
        if sec_size <= 0:
            continue
        reg_end = (
            bank_start + int(sectors[idx + 1]["offset"])
            if idx + 1 < len(sectors)
            else bank_end
        )
        reg_end = min(reg_end, bank_end)
        sub_lo = max(lo, reg_start)
        sub_hi = min(hi, reg_end)
        if sub_lo >= sub_hi:
            continue
        first_idx = (sub_lo - reg_start) // sec_size
        last_idx = (sub_hi - 1 - reg_start) // sec_size
        for s_idx in range(first_idx, last_idx + 1):
            s_addr = reg_start + s_idx * sec_size
            s_end = min(s_addr + sec_size, reg_end)
            hit.append({
                "address": s_addr,
                "size": s_end - s_addr,
                "bank": bank.get("name") or "Flash",
            })
    return hit


def compute_erased_sectors(segments, device_info):
    if not device_info:
        return None
    banks = device_info.get("flash_banks") or []
    banks_with_sectors = [b for b in banks if b.get("sectors")]
    if not banks_with_sectors:
        return None
    seen = {}
    for address, data in segments:
        seg_start = int(address)
        seg_end = seg_start + len(data)
        for bank in banks_with_sectors:
            for sec in _bank_sectors_for_span(bank, seg_start, seg_end):
                seen[(sec["address"], sec["size"])] = sec
    return [seen[key] for key in sorted(seen)]


def flash_spans(device_info):
    if not device_info:
        return []
    banks = [b for b in (device_info.get("flash_banks") or []) if b.get("size", 0) > 0]
    if banks:
        return [(int(b["base_address"]), int(b["base_address"]) + int(b["size"])) for b in banks]
    if device_info.get("flash_size", 0) > 0:
        start = int(device_info["flash_address"])
        return [(start, start + int(device_info["flash_size"]))]
    return []


_flash_spans = flash_spans


def _range_covered_by_spans(start, end, spans):
    return any(span_start <= start and end <= span_end for span_start, span_end in spans)


def _device_accommodates(entry, flash_ranges, ram_ranges):
    f_spans = _flash_spans(entry)
    if flash_ranges and not f_spans:
        return False
    for start, end in flash_ranges:
        if not _range_covered_by_spans(start, end, f_spans):
            return False
    if ram_ranges:
        ram_size = int(entry.get("ram_size", 0))
        ram_start = int(entry.get("ram_address", 0))
        ram_end = ram_start + ram_size
        if ram_size <= 0:
            return False
        for start, end in ram_ranges:
            if start < ram_start or end > ram_end:
                return False
    return True


def check_device_fit(
    device_info,
    *,
    flash_ranges=None,
    ram_ranges=None,
    catalog=None,
):
    if not device_info:
        return {"ok": True, "issues": [], "recommended_devices": []}
    f_ranges = [(int(a), int(a) + int(s)) for a, s in (flash_ranges or []) if s > 0]
    r_ranges = [(int(a), int(a) + int(s)) for a, s in (ram_ranges or []) if s > 0]
    issues = []

    f_spans = _flash_spans(device_info)
    if f_spans:
        for start, end in f_ranges:
            if not _range_covered_by_spans(start, end, f_spans):
                limits = ", ".join(f"{_format_hex(a)}..{_format_hex(b)}" for a, b in f_spans)
                issues.append(
                    f"Flash range {_format_hex(start)}..{_format_hex(end)} exceeds device "
                    f"'{device_info['name']}' Flash ({limits})"
                )

    ram_size = int(device_info.get("ram_size", 0))
    ram_start = int(device_info.get("ram_address", 0))
    ram_end = ram_start + ram_size
    checked_ram = []
    if ram_size > 0:
        window = max(ram_size * 16, 0x01000000)
        for start, end in r_ranges:
            if ram_start <= start < ram_start + window:
                checked_ram.append((start, end))
                if end > ram_end:
                    issues.append(
                        f"RAM range {_format_hex(start)}..{_format_hex(end)} exceeds device "
                        f"'{device_info['name']}' RAM ({_format_hex(ram_start)}..{_format_hex(ram_end)}, "
                        f"{ram_size} B)"
                    )

    if not issues:
        return {"ok": True, "issues": [], "recommended_devices": []}

    recommended = []
    if catalog:
        similar = find_similar_devices(device_info["name"], catalog, limit=32)
        for item in similar:
            full = catalog.get(item["name"])
            if full and _device_accommodates(full, f_ranges, checked_ram):
                recommended.append(item)
    return {
        "ok": False,
        "device": device_info["name"],
        "issues": issues,
        "recommended_devices": recommended[:8],
    }


def inspect_device(
    device: str | None = None,
    query: str | None = None,
    dll_path: str | None = None,
    devices_xml_path: str | None = None,
    limit: int = 30,
):
    integer(limit, 1, 200)
    if device is not None and (not isinstance(device, str) or not device.strip()):
        raise InputError("device must be a non-empty string")
    if query is not None and not isinstance(query, str):
        raise InputError("query must be a string")
    if devices_xml_path is not None:
        if not isinstance(devices_xml_path, str) or not devices_xml_path.strip():
            raise InputError("devices_xml_path must be a non-empty string")
        try:
            devices_xml_path = str(Path(devices_xml_path).expanduser().resolve(strict=True))
        except OSError as exc:
            raise InputError("devices_xml_path does not exist") from exc

    catalog, xml_paths = load_device_catalog(dll_path=dll_path, devices_xml_path=devices_xml_path)
    if device is not None:
        key = device.strip()
        found = catalog.get(key)
        if found is None:
            ci_matches = [v for k, v in catalog.items() if k.lower() == key.lower()]
            found = ci_matches[0] if len(ci_matches) == 1 else None
        if found is not None:
            found = hydrate_device_geometry(found)
        similar = find_similar_devices(key, catalog, limit=min(limit, 16))
        return {
            "found": found is not None,
            "requested": key,
            "device": found,
            "similar_devices": similar,
            "device_databases": xml_paths,
            "hardware_accessed": False,
        }

    needle = (query or "").strip().lower()
    matched = [
        _summarize_device(entry)
        for name, entry in catalog.items()
        if not needle or needle in name.lower() or needle in (entry.get("vendor") or "").lower()
    ]
    return {
        "query": query or "",
        "devices": matched[:limit],
        "total": len(matched),
        "truncated": len(matched) > limit,
        "device_databases": xml_paths,
        "hardware_accessed": False,
    }

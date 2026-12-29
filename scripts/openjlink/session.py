import contextlib
import hashlib
import inspect
import json
import math
import os
import shutil
import sqlite3
import struct
import tempfile
import threading
import time
import uuid
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from openjlink import __version__
from openjlink.common import (
    FileLock,
    InputError,
    ProbeQueueLock,
    active_locked_serials,
    approval,
    file_info,
    format_permission_hint,
    hex_bytes,
    inspect_probe_queues,
    integer,
    memory_range,
    number,
    resolve_queue_limit,
    resolve_wait_timeout,
    timed_read,
    write_json,
)
from openjlink.hardware.device_db import (
    check_device_fit,
    compute_erased_sectors,
    find_similar_devices,
    flash_spans,
    hydrate_device_geometry,
    load_device_catalog,
)
from openjlink.hardware.probe import (
    check_probe_link,
    clear_diagnostics,
    discover_device_databases,
    discover_host_tools,
    enrich_probe_error,
    identity,
    inventory,
    new_probe,
    probe_halted,
    resolve_dll_path,
)
from openjlink.symbols.elf import Symbols, clip_segments, elf_file_ram_ranges, elf_section_segments, images, validate_ranges, write_intel_hex


def inspect_environment_host():
    import importlib.metadata
    names = ("pylink-square", "pyelftools", "pyserial", "cmsis-svd", "pymodbus")
    versions = {}
    for name in names:
        try:
            versions[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            versions[name] = None
    tools = discover_host_tools()
    return {
        "python": os.sys.executable,
        "packages": versions,
        "tools": tools,
        "sdk_library": resolve_dll_path(None, tools),
        "device_databases": discover_device_databases(tools),
        "hardware_accessed": False,
    }


def ping_payload(state_dir=None):
    return {
        "version": __version__,
        "state_dir": str(state_dir) if state_dir is not None else None,
        "operations": sorted(OPERATIONS),
        "limits": {
            "direct_read_bytes": 4096,
            "read_regions_bytes": 65536,
            "preserve_bytes": 16 * 1024 * 1024,
            "regions": 64,
            "rtt_write_bytes": 256,
        },
        "hardware_validation": "not_run",
        "engineering_policy": "explicit inputs; no project configuration discovery",
    }


class Workbench:
    def __init__(self, state_dir=None, factory=None, wait_timeout_s=None, queue_limit=None):
        self._temp_dir = None
        self._fallback_temp_path = None
        if state_dir is None:
            try:
                self._temp_dir = tempfile.TemporaryDirectory(prefix="openjlink-state-")
                self.directory = Path(self._temp_dir.name).resolve()
            except OSError:
                base = (Path.cwd() / ".openjlink-tmp").resolve()
                base.mkdir(parents=True, exist_ok=True)
                fallback = base / f"openjlink-state-{os.getpid()}-{uuid.uuid4().hex[:8]}"
                fallback.mkdir(parents=True, exist_ok=False)
                self._fallback_temp_path = fallback
                self.directory = fallback
        else:
            self.directory = Path(state_dir).expanduser().resolve()
            self.directory.mkdir(parents=True, exist_ok=True)
        try:
            self.wait_timeout_s = resolve_wait_timeout(wait_timeout_s)
            self.queue_limit = resolve_queue_limit(queue_limit)
            self.owner = FileLock(
                self.directory / "owner.lock",
                metadata={"state_dir": str(self.directory)},
            ).acquire(timeout_s=self.wait_timeout_s)
        except BaseException:
            self._cleanup_temp_dir()
            raise
        try:
            self.gate = threading.RLock()
            self.db_lock = threading.Lock()
            self.db = sqlite3.connect(self.directory / "jobs.sqlite3", check_same_thread=False)
            self.db.execute("CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, digest TEXT, state TEXT, result TEXT)")
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS verifications ("
                "serial INTEGER NOT NULL, device TEXT NOT NULL, "
                "segments BLOB NOT NULL, sha256 TEXT NOT NULL, updated_at REAL NOT NULL, "
                "skip_live_anchors INTEGER NOT NULL DEFAULT 0, "
                "PRIMARY KEY (serial, device))"
            )
            cols = {row[1] for row in self.db.execute("PRAGMA table_info(verifications)").fetchall()}
            if "skip_live_anchors" not in cols:
                self.db.execute("ALTER TABLE verifications ADD COLUMN skip_live_anchors INTEGER NOT NULL DEFAULT 0")
            self.db.execute("UPDATE jobs SET state='unknown' WHERE state IN ('accepted','running')")
            self.db.commit()
            self.executor = ThreadPoolExecutor(max_workers=1)
        except BaseException:
            self.owner.close()
            self._cleanup_temp_dir()
            raise
        self.factory = factory if factory is not None else (lambda dll_path=None: new_probe(dll_path, log_path=self.directory / "jlink.log"))
        self.probe = None
        self.selection = None
        self._dll_path = None
        self.device_info = None
        self._device_catalog = None
        self.probe_lock = None
        self.last_wait_ms = 0.0
        self.symbols = None
        self.peripherals = None
        self.verified = None
        self._verified_segments = None
        self._verification_source = None
        self.rtt = False
        self.quarantine = False
        self.breakpoints = set()
        self.job_active = None
        self.unpersisted_job = None
        self.cancel = threading.Event()

    def _cleanup_temp_dir(self):
        if self._temp_dir is not None:
            temp_path = Path(self._temp_dir.name)
            with contextlib.suppress(OSError):
                self._temp_dir.cleanup()
            self._temp_dir = None
            if temp_path.exists():
                shutil.rmtree(temp_path, ignore_errors=True)
        if self._fallback_temp_path is not None:
            shutil.rmtree(self._fallback_temp_path, ignore_errors=True)
            self._fallback_temp_path = None

    def close(self):
        self.executor.shutdown(wait=True)
        try:
            self.disconnect()
        finally:
            try:
                self.db.close()
            finally:
                try:
                    self.owner.close()
                finally:
                    self._cleanup_temp_dir()

    def ping(self):
        return ping_payload(self.directory)

    def inspect_environment(self):
        return inspect_environment_host()

    def discover_probes(self, dll_path: str | None = None):
        return inventory(dll_path)

    def queue_status(self, serial: int | None = None):
        if serial is not None:
            integer(serial, 1)
        return inspect_probe_queues(serial=serial)

    def _resolve_serial(self, serial, dll_path):
        if serial is not None:
            return integer(serial, 1)
        env_serial = os.environ.get("OPENJLINK_SERIAL")
        if env_serial and env_serial.strip():
            try:
                parsed = int(env_serial.strip(), 0)
            except ValueError as exc:
                raise InputError("Invalid OPENJLINK_SERIAL integer") from exc
            return integer(parsed, 1)
        probes = self.discover_probes(dll_path=dll_path)
        if len(probes) == 1:
            return integer(int(probes[0]["serial"]), 1)
        if len(probes) > 1:
            serials = [p["serial"] for p in probes]
            raise InputError(f"Multiple J-Link probes detected ({serials}); specify serial explicitly")
        locked = active_locked_serials()
        if len(locked) == 1:
            return integer(int(locked[0]), 1)
        if len(locked) > 1:
            raise InputError(f"Multiple busy J-Link probes ({locked}); specify serial explicitly")
        err = RuntimeError("No connected J-Link USB probe detected")
        raise RuntimeError(format_permission_hint(err))

    def connect(
        self,
        serial: int | None = None,
        device: str = "",
        interface: str = "SWD",
        speed_khz: int = 1000,
        dll_path: str | None = None,
        devices_xml_path: str | None = None,
        wait_timeout_s: float | None = None,
        queue_limit: int | None = None,
    ):
        if not device:
            device = os.environ.get("OPENJLINK_DEVICE", "")
        integer(speed_khz, 5, 50000)
        if not isinstance(device, str) or not device.strip() or any(c in device for c in "\r\n\0"):
            raise InputError("Explicit target device name required")
        if interface not in ("SWD", "JTAG"):
            raise InputError("interface must be SWD or JTAG")
        if wait_timeout_s is not None:
            number(wait_timeout_s, 0, 86400)
        if queue_limit is not None:
            integer(queue_limit, 0, 4096)
        resolved_xml = None
        xml_input = devices_xml_path if devices_xml_path is not None else (os.environ.get("OPENJLINK_DEVICES_XML") or None)
        if xml_input is not None:
            if not isinstance(xml_input, str) or not xml_input.strip() or any(c in xml_input for c in "\r\n\0"):
                raise InputError("Explicit valid devices_xml_path required")
            try:
                resolved_xml = str(Path(xml_input).expanduser().resolve(strict=True))
            except OSError as exc:
                raise InputError("devices_xml_path does not exist") from exc
        resolved_serial = self._resolve_serial(serial, dll_path)
        requested = {"serial": resolved_serial, "device": device, "interface": interface, "speed_khz": speed_khz}
        if resolved_xml is not None:
            requested["devices_xml_path"] = resolved_xml
        if self.probe:
            if requested != self.selection or self.quarantine:
                raise InputError("Disconnect the current/uncertain session explicitly first")
            status = {**self.device_status(), "waited_ms": 0.0, "queue_position": 0}
            if self.device_info is not None:
                status["device_info"] = self._compact_device_info(self.device_info)
                similar = find_similar_devices(device, self._device_catalog, limit=6)
                if similar:
                    status["similar_devices"] = similar
            return status
        import pylink
        effective_timeout = self.wait_timeout_s if wait_timeout_s is None else float(wait_timeout_s)
        effective_limit = self.queue_limit if queue_limit is None else int(queue_limit)

        def log_wait(position, holder):
            with contextlib.suppress(OSError):
                with (self.directory / "jlink.log").open("a", encoding="utf-8") as stream:
                    stream.write(f"[QUEUE] Waiting for probe {resolved_serial} (position={position}, holder={holder})\n")

        self.probe_lock = ProbeQueueLock(
            resolved_serial,
            metadata={"device": device, "interface": interface, "state_dir": str(self.directory)},
        ).acquire(timeout_s=effective_timeout, queue_limit=effective_limit, on_wait=log_wait)
        probe = None
        try:
            probe = self.factory(dll_path)
            clear_diagnostics(probe)
            probe.open(serial_no=resolved_serial)
            if resolved_xml is not None:
                probe.exec_command(f"JLinkDevicesXMLPath={resolved_xml}")
            probe.set_tif(getattr(pylink.enums.JLinkInterfaces, interface))
            probe.connect(device, speed=speed_khz)
            self.probe = probe
            self.selection = requested
            self._dll_path = dll_path
            self.last_wait_ms = self.probe_lock.waited_ms
            self._load_connected_device_info(probe, device, dll_path, resolved_xml)
            self._clear_verification(persist=False)
            self.quarantine = False
            self._restore_verification()
            status = {
                **self.device_status(),
                "waited_ms": self.probe_lock.waited_ms,
                "queue_position": self.probe_lock.queue_position,
            }
            if self.device_info is not None:
                status["device_info"] = self._compact_device_info(self.device_info)
                similar = find_similar_devices(device, self._device_catalog, limit=6)
                if similar:
                    status["similar_devices"] = similar
            return status
        except BaseException as exc:
            detail = enrich_probe_error(probe, exc) if probe is not None else None
            if probe:
                with contextlib.suppress(Exception):
                    probe.close()
            self.probe = None
            self.probe_lock.close()
            self.probe_lock = None
            if detail and detail != str(exc) and not isinstance(exc, (InputError, TypeError)):
                raise RuntimeError(detail) from exc
            raise

    def _load_connected_device_info(self, probe, device, dll_path=None, devices_xml_path=None):
        self.device_info = None
        self._device_catalog = None
        has_sdk_db = callable(getattr(probe, "num_supported_devices", None)) and callable(getattr(probe, "supported_device", None))
        if not has_sdk_db and devices_xml_path is None:
            return
        with contextlib.suppress(Exception):
            catalog, _ = load_device_catalog(dll_path=dll_path, devices_xml_path=devices_xml_path, probe=probe)
            self._device_catalog = catalog
            found = catalog.get(device)
            if found is None:
                ci = [v for k, v in catalog.items() if k.lower() == device.lower()]
                found = ci[0] if len(ci) == 1 else None
            self.device_info = hydrate_device_geometry(found) if found is not None else None

    @staticmethod
    def _compact_device_info(entry):
        out = {
            "name": entry["name"],
            "flash_address": entry["flash_address"],
            "flash_size": entry["flash_size"],
            "ram_address": entry["ram_address"],
            "ram_size": entry["ram_size"],
        }
        if entry.get("vendor"):
            out["vendor"] = entry["vendor"]
        if entry.get("core"):
            out["core"] = entry["core"]
        banks = []
        for bank in entry.get("flash_banks") or []:
            item = {
                "name": bank.get("name"),
                "base_address": bank["base_address"],
                "size": bank["size"],
            }
            if bank.get("loader"):
                item["loader"] = bank["loader"]
            if bank.get("page_size") is not None:
                item["page_size"] = bank["page_size"]
            if bank.get("sectors"):
                item["sectors"] = bank["sectors"]
            banks.append(item)
        if banks:
            out["flash_banks"] = banks
        return out

    def device_status(self):
        return {
            "connected": self.probe is not None,
            "selection": self.selection,
            "rtt": self.rtt,
            "quarantined": self.quarantine,
            "job": self.job_active,
            "symbols": self.symbols.info if self.symbols else None,
            "symbols_verified": bool(self.symbols and self.verified == self.symbols.info["sha256"]),
        }

    def probe_info(self):
        result = {**self.selection, **identity(self.require_probe())}
        if self.device_info is not None:
            result["device_info"] = self._compact_device_info(self.device_info)
            similar = find_similar_devices(self.selection["device"], self._device_catalog, limit=6)
            if similar:
                result["similar_devices"] = similar
        return result

    def require_probe(self):
        if not self.probe or self.quarantine:
            raise InputError("Connect first, or explicitly disconnect an uncertain session before reconnecting")
        return self.probe

    def disconnect(self):
        try:
            if self.probe:
                if self.rtt:
                    self.probe.rtt_stop()
                for handle in self.breakpoints:
                    self.probe.breakpoint_clear(handle)
        finally:
            try:
                if self.probe:
                    self.probe.close()
            finally:
                self.probe = None
                self.selection = None
                self._dll_path = None
                self.device_info = None
                self._device_catalog = None
                self.rtt = False
                self._clear_verification(persist=False)
                self.breakpoints.clear()
                if self.probe_lock:
                    self.probe_lock.close()
                    self.probe_lock = None
        return {"disconnected": True, "reset_requested": False, "resume_requested": False}

    def _pack_segments(self, segments):
        return b"".join(struct.pack("<II", address, len(data)) + data for address, data in segments)

    def _unpack_segments(self, packed):
        segments = []
        offset = 0
        total = len(packed)
        while offset < total:
            if offset + 8 > total:
                return None
            address, size = struct.unpack_from("<II", packed, offset)
            offset += 8
            if offset + size > total:
                return None
            segments.append((address, packed[offset:offset + size]))
            offset += size
        return segments

    def _clear_verification(self, persist=False):
        self.verified = None
        self._verified_segments = None
        self._verification_source = None
        if persist and self.selection:
            with self.db_lock:
                self.db.execute(
                    "DELETE FROM verifications WHERE serial=? AND device=?",
                    (self.selection["serial"], self.selection["device"]),
                )
                self.db.commit()

    def _save_verified_segments(self, segments, skip_live_anchors=False):
        if not self.selection:
            return
        packed = self._pack_segments(segments)
        digest = hashlib.sha256(packed).hexdigest()
        blob = zlib.compress(packed, 6)
        flag = 1 if skip_live_anchors else 0
        with self.db_lock:
            self.db.execute(
                "INSERT INTO verifications (serial, device, segments, sha256, updated_at, skip_live_anchors) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(serial, device) DO UPDATE SET "
                "segments=excluded.segments, sha256=excluded.sha256, updated_at=excluded.updated_at, "
                "skip_live_anchors=MAX(verifications.skip_live_anchors, excluded.skip_live_anchors)",
                (self.selection["serial"], self.selection["device"], blob, digest, time.time(), flag),
            )
            self.db.commit()

    def _mark_skip_live_anchors(self):
        if not self.selection:
            return
        with self.db_lock:
            self.db.execute(
                "UPDATE verifications SET skip_live_anchors=1 WHERE serial=? AND device=?",
                (self.selection["serial"], self.selection["device"]),
            )
            self.db.commit()

    def _load_persisted_segments(self, serial, device):
        with self.db_lock:
            row = self.db.execute(
                "SELECT segments, sha256, skip_live_anchors FROM verifications WHERE serial=? AND device=?",
                (serial, device),
            ).fetchone()
        if not row:
            return None, False
        try:
            packed = zlib.decompress(row[0])
        except zlib.error:
            return None, False
        if hashlib.sha256(packed).hexdigest() != row[1]:
            return None, False
        return self._unpack_segments(packed), bool(row[2])

    def _anchors_match(self, segments):
        if not segments:
            return False
        for address, data in segments:
            length = len(data)
            if length <= 48:
                slices = [(address, data)]
            else:
                mid = (length // 2) - 8
                slices = [
                    (address, data[:16]),
                    (address + mid, data[mid:mid + 16]),
                    (address + length - 16, data[-16:]),
                ]
            for anchor_address, anchor_data in slices:
                if self.read_memory(anchor_address, len(anchor_data))["hex"] != anchor_data.hex():
                    return False
        return True

    def _reopen_probe(self):
        if not self.probe or not self.selection or self.rtt or self.breakpoints:
            return False
        import pylink
        old = self.probe
        selection = dict(self.selection)
        with contextlib.suppress(Exception):
            old.close()
        fresh = None
        try:
            fresh = self.factory(self._dll_path)
            clear_diagnostics(fresh)
            fresh.open(serial_no=selection["serial"])
            if selection.get("devices_xml_path"):
                fresh.exec_command(f"JLinkDevicesXMLPath={selection['devices_xml_path']}")
            fresh.set_tif(getattr(pylink.enums.JLinkInterfaces, selection["interface"]))
            fresh.connect(selection["device"], speed=selection["speed_khz"])
            check_probe_link(fresh)
            self.probe = fresh
            return True
        except Exception:
            if fresh is not None:
                with contextlib.suppress(Exception):
                    fresh.close()
            self.probe = old
            return False

    def _restore_verification(self):
        if not self.probe or not self.selection or self.quarantine:
            return
        segments, skip_live_anchors = self._load_persisted_segments(self.selection["serial"], self.selection["device"])
        if not segments:
            return
        is_halted = False
        with contextlib.suppress(Exception):
            is_halted = probe_halted(self.probe)
        if skip_live_anchors and not is_halted:
            self._verified_segments = segments
            self._verification_source = "restored_state_dir_cached"
            if self.symbols and self.symbols.matches_verified_segments(segments):
                self.verified = self.symbols.info["sha256"]
            return
        try:
            matched = self._anchors_match(segments)
        except Exception:
            self._mark_skip_live_anchors()
            self._clear_verification(persist=False)
            try:
                check_probe_link(self.probe)
            except Exception:
                self._reopen_probe()
            return
        if not matched:
            self._clear_verification(persist=True)
            return
        self._verified_segments = segments
        self._verification_source = "restored_state_dir"
        if self.symbols and self.symbols.matches_verified_segments(segments):
            self.verified = self.symbols.info["sha256"]

    def load_symbols(self, path: str, verify: bool = False, halt_during_verify: bool = False):
        if type(verify) is not bool or type(halt_during_verify) is not bool:
            raise InputError("verify and halt_during_verify must be boolean")
        self.symbols = Symbols(path)
        if verify:
            self.verify_image(path, halt_during_verify=halt_during_verify)
        if self._verified_segments and self.symbols.matches_verified_segments(self._verified_segments):
            self.verified = self.symbols.info["sha256"]
            match = "verified"
            reason = None
        else:
            self.verified = None
            match = "unverified"
            if self.probe is None:
                reason = "not_connected"
            elif not self._verified_segments:
                reason = "no_verified_image"
            else:
                reason = "segment_mismatch"
        result = {
            "source": self.symbols.info,
            "generation": self.symbols.info["sha256"],
            "variables": len(self.symbols.variables),
            "firmware_match": match,
            "symbols_verified": self.verified is not None,
        }
        if self.verified is not None and self._verification_source:
            result["verification_source"] = self._verification_source
        if reason is not None:
            result["verification_reason"] = reason
        if self.device_info is not None:
            fit = check_device_fit(
                self.device_info,
                flash_ranges=self.symbols.flash_ranges(),
                ram_ranges=self.symbols.ram_ranges(),
                catalog=self._device_catalog,
            )
            if not fit["ok"]:
                result["device_mismatch"] = fit
        return result

    def search_symbols(self, query: str = "", limit: int = 30):
        integer(limit, 1, 1000)
        return self.require_symbols().search(query, limit)

    def require_symbols(self):
        if not self.symbols:
            raise InputError("Load an explicit ELF/AXF/OUT first")
        self.symbols.current()
        return self.symbols

    def _require_verified_generation(self, generation: str):
        symbols = self.require_symbols()
        if (
            not isinstance(generation, str)
            or not 12 <= len(generation) <= 64
            or any(c not in "0123456789abcdef" for c in generation)
            or self.verified != symbols.info["sha256"]
            or not self.verified.startswith(generation)
        ):
            raise InputError("Verify the current ELF image against target Flash before symbolic writes")
        return symbols

    def memory_map(self):
        return self.require_symbols().memory_map()

    def type_info(self, name: str):
        symbols = self.require_symbols()
        address = None
        kind = "variable"
        try:
            address, size, encoding, typ = symbols.resolve(name)
        except InputError as exc:
            msg = str(exc)
            can_try_type = (
                "[" not in name
                and "." not in (name.split("::", 1)[1] if "::" in name else name)
                and msg.startswith(("Variable missing", "Use a global variable", "Use optional file.c::variable"))
            )
            if not can_try_type:
                raise
            try:
                size, encoding, typ = symbols.resolve_type(name)
                kind = "type"
            except InputError as type_exc:
                if str(type_exc).startswith("Ambiguous type"):
                    raise type_exc from exc
                raise exc
        result = {
            "name": name,
            "address": address,
            "size": size,
            "encoding": encoding,
            "tag": typ.tag,
            "generation": symbols.info["sha256"],
        }
        if kind == "type":
            result["kind"] = "type"
        fields, truncated = symbols.struct_fields(typ)
        if fields is not None:
            result["fields"] = fields
            if truncated:
                result["fields_truncated"] = True
        return result

    def symbolize(self, addresses: list[int]):
        if not isinstance(addresses, list) or not 1 <= len(addresses) <= 128:
            raise InputError("Supply 1..128 addresses")
        return [self.require_symbols().location(integer(a) & ~1) for a in addresses]

    @contextlib.contextmanager
    def _with_optional_halt(self, atomic_halt):
        if type(atomic_halt) is not bool:
            raise InputError("atomic_halt must be boolean")
        if not atomic_halt:
            yield
            return
        if self.rtt:
            raise InputError("Stop RTT explicitly before halting CPU")
        probe = self.require_probe()
        was_halted = probe_halted(probe)
        if not was_halted:
            probe.halt()
        try:
            yield
        finally:
            if not was_halted:
                probe.restart()

    def _raise_read_error(self, probe, address, size, exc):
        detail = enrich_probe_error(probe, exc)
        speed = self.selection.get("speed_khz") if self.selection else None
        link_broken = False
        try:
            halted = probe_halted(probe)
        except Exception:
            halted = "unknown"
            link_broken = True
        if link_broken:
            self._mark_skip_live_anchors()
            self._reopen_probe()
        raise RuntimeError(
            f"{detail} reading 0x{address:08X} (+{size} B, speed_khz={speed}, halted={halted}); "
            "live Flash reads can stall SWD or reset single-port Flash MCUs; "
            "retry with halt_during_verify=true / atomic_halt=true or lower speed_khz"
        ) from exc

    def read_memory(self, address: int, size: int):
        memory_range(address, size)
        probe = self.require_probe()
        clear_diagnostics(probe)
        try:
            result = timed_read(probe, address, size)
            check_probe_link(probe)
            return result
        except InputError:
            raise
        except Exception as exc:
            if isinstance(exc, RuntimeError) and str(exc).startswith("Short read:"):
                raise
            self._raise_read_error(probe, address, size, exc)

    def load_peripherals(self, path: str, byte_order: str):
        from openjlink.peripherals.svd import Peripherals
        self.peripherals = Peripherals(path, byte_order)
        return self.peripherals.catalog("", 30)

    def list_peripherals(self, query: str = "", limit: int = 30):
        if self.peripherals is None:
            raise InputError("Load an explicit SVD first")
        return self.peripherals.catalog(query, limit)

    def read_peripherals(self, names: list[str]):
        if self.peripherals is None:
            raise InputError("Load an explicit SVD first")
        registers = self.peripherals.select(names)
        probe = self.require_probe()
        clear_diagnostics(probe)
        try:
            readings = [timed_read(probe, r["address"], r["bits"] // 8, r["bits"], self.peripherals.byte_order) for r in registers]
            check_probe_link(probe)
        except InputError:
            raise
        except Exception as exc:
            detail = enrich_probe_error(probe, exc)
            if detail != str(exc):
                raise RuntimeError(detail) from exc
            raise
        return {
            "source": self.peripherals.source,
            "device": self.peripherals.device,
            "registers": [{**self.peripherals.decode(r, v["hex"]), **v} for r, v in zip(registers, readings)],
            "atomic": False,
            "safety_basis": "SVD declarations only; caller must verify vendor manual and revision",
        }

    def _read_chunked(self, address: int, size: int):
        memory_range(address, size, 16 * 1024 * 1024)
        buf = bytearray()
        start_ns = time.monotonic_ns()
        transactions = 0
        for offset in range(0, size, 4096):
            chunk = self.read_memory(address + offset, min(4096, size - offset))
            buf.extend(bytes.fromhex(chunk["hex"]))
            transactions += 1
        end_ns = time.monotonic_ns()
        return bytes(buf), start_ns, end_ns, transactions

    def read_regions(self, regions: list[dict], atomic_halt: bool = False):
        if type(atomic_halt) is not bool:
            raise InputError("atomic_halt must be boolean")
        if not isinstance(regions, list) or not 1 <= len(regions) <= 64:
            raise InputError("Supply 1..64 regions")
        validate_ranges(regions, 65536, "regions")
        if sum(r["size"] for r in regions) > 65536:
            raise InputError("Snapshot total exceeds 65536 bytes")
        spans = []
        for r in sorted(regions, key=lambda x: x["address"]):
            a, end = r["address"], r["address"] + r["size"]
            if spans and a <= spans[-1][1]:
                spans[-1][1] = max(spans[-1][1], end)
            else:
                spans.append([a, end])
        reads = []
        transactions = 0
        with self._with_optional_halt(atomic_halt):
            for a, b in spans:
                raw, start_ns, end_ns, tx_count = self._read_chunked(a, b - a)
                reads.append({"address": a, "size": b - a, "data": raw, "start_ns": start_ns, "end_ns": end_ns})
                transactions += tx_count
        result = []
        for r in regions:
            read = next(x for x in reads if x["address"] <= r["address"] and r["address"] + r["size"] <= x["address"] + x["size"])
            start = r["address"] - read["address"]
            result.append({
                **r,
                "hex": read["data"][start:start + r["size"]].hex(),
                "start_ns": read["start_ns"],
                "end_ns": read["end_ns"],
            })
        return {"regions": result, "transactions": transactions, "atomic": bool(atomic_halt), "clock": "host_monotonic"}

    def dump_memory(self, address: int, size: int, path: str, atomic_halt: bool = False):
        if type(atomic_halt) is not bool:
            raise InputError("atomic_halt must be boolean")
        memory_range(address, size, 16 * 1024 * 1024)
        p = Path(path).expanduser().resolve()
        if p.exists() or Path(str(p) + ".meta.json").exists() or not p.parent.is_dir():
            raise InputError("Use a new file in an existing output directory")
        result = {
            "address": address,
            "size": size,
            "bytes_read": 0,
            "complete": False,
            "atomic": bool(atomic_halt),
            "clock": "host_monotonic_ns",
            "start_ns": time.monotonic_ns(),
        }
        try:
            with self._with_optional_halt(atomic_halt):
                with p.open("xb") as stream:
                    for offset in range(0, size, 4096):
                        raw = bytes.fromhex(self.read_memory(address + offset, min(4096, size - offset))["hex"])
                        stream.write(raw)
                        result["bytes_read"] += len(raw)
            result["complete"] = True
        finally:
            result.update(end_ns=time.monotonic_ns(), output=file_info(p) if p.is_file() else None)
            write_json(str(p) + ".meta.json", result)
        return result

    def _check_writable_memory_span(self, address: int, size: int, allow_flash: bool = False):
        if allow_flash:
            return
        start = int(address)
        end = start + int(size)
        f_spans = list(flash_spans(self.device_info)) if self.device_info else []
        if self.symbols is not None:
            f_spans.extend((a, a + s) for a, s in self.symbols.readonly_flash_ranges() if s > 0)
        for f_start, f_end in f_spans:
            if f_start < end and start < f_end:
                raise InputError(
                    f"write_memory targets Flash region 0x{start:08X}..0x{end:08X} "
                    f"(Flash 0x{f_start:08X}..0x{f_end:08X}); use program for Flash images or pass allow_flash=true"
                )
        if start < 64:
            raise InputError(
                f"write_memory rejected NULL/vector address 0x{start:08X}; check for NULL pointer or pass allow_flash=true"
            )

    def write_regions(
        self,
        writes: list[dict],
        confirm: bool = False,
        atomic_halt: bool = False,
        verify_readback: bool = True,
        allow_flash: bool = False,
    ):
        approval(confirm)
        if type(atomic_halt) is not bool or type(verify_readback) is not bool or type(allow_flash) is not bool:
            raise InputError("atomic_halt, verify_readback, and allow_flash must be boolean")
        if not isinstance(writes, list) or not 1 <= len(writes) <= 8:
            raise InputError("Supply 1..8 write regions")
        self.require_probe()
        total = 0
        for item in writes:
            if not isinstance(item, dict) or set(item) != {"address", "data_hex"}:
                raise InputError("Write regions require exactly address and data_hex")
            data = hex_bytes(item["data_hex"])
            memory_range(item["address"], len(data))
            self._check_writable_memory_span(item["address"], len(data), allow_flash=allow_flash)
            total += len(data)
        if total > 12 * 1024:
            raise InputError("Total writes exceed 12 KiB")
        with self._with_optional_halt(atomic_halt):
            result = [
                self.write_memory(
                    item["address"], item["data_hex"], True, atomic_halt=False,
                    verify_readback=verify_readback, allow_flash=allow_flash,
                )
                for item in writes
            ]
        return {
            "ok": all(r.get("ok", True) for r in result),
            "results": result,
            "verified": all(r.get("verified") for r in result),
            "atomic": bool(atomic_halt),
        }

    def set_speed(self, speed_khz: int, confirm: bool = False):
        approval(confirm)
        integer(speed_khz, 5, 50000)
        if self.rtt:
            raise InputError("Stop RTT explicitly before changing speed")
        self.require_probe().set_speed(speed_khz)
        self.selection["speed_khz"] = speed_khz
        return {"speed_khz_requested": speed_khz, "target_stability_verified": False}

    def write_memory(
        self,
        address: int,
        data_hex: str,
        confirm: bool = False,
        expected_hex: str | None = None,
        atomic_halt: bool = False,
        verify_readback: bool = True,
        allow_flash: bool = False,
    ):
        approval(confirm)
        if type(atomic_halt) is not bool or type(verify_readback) is not bool or type(allow_flash) is not bool:
            raise InputError("atomic_halt, verify_readback, and allow_flash must be boolean")
        data = hex_bytes(data_hex)
        memory_range(address, len(data))
        probe = self.require_probe()
        self._check_writable_memory_span(address, len(data), allow_flash=allow_flash)
        with self._with_optional_halt(atomic_halt):
            if expected_hex is not None and self.read_memory(address, len(data))["hex"] != hex_bytes(expected_hex).hex():
                raise InputError("Expected old value mismatch; no write performed")
            clear_diagnostics(probe)
            if self._verified_segments and any(
                address < seg_addr + len(seg_data) and seg_addr < address + len(data)
                for seg_addr, seg_data in self._verified_segments
            ):
                self._clear_verification(persist=True)
            try:
                written = probe.memory_write8(address, list(data))
                if written != len(data):
                    raise RuntimeError("Partial memory write")
            except Exception as exc:
                self.quarantine = True
                detail = enrich_probe_error(probe, exc)
                if detail != str(exc):
                    raise RuntimeError(detail) from exc
                raise
            if not verify_readback:
                return {"address": address, "bytes_written": written, "verified": False, "readback_skipped": True}
            try:
                actual = self.read_memory(address, len(data))["hex"]
            except Exception:
                self.quarantine = True
                raise
            if actual != data.hex():
                return {
                    "ok": False,
                    "address": address,
                    "bytes_written": written,
                    "verified": False,
                    "readback_mismatch": True,
                    "expected_hex": data.hex(),
                    "actual_hex": actual,
                }
            return {"address": address, "bytes_written": written, "verified": True}

    def read_variable(self, name: str):
        symbols = self.require_symbols()
        address, size, encoding, typ = symbols.resolve(name)
        result = self.read_memory(address, size)
        value = symbols.decode_type(typ, bytes.fromhex(result["hex"]))
        if isinstance(value, float) and not math.isfinite(value):
            value = str(value)
        return {
            **result,
            "name": name,
            "value": value,
            "generation": symbols.info["sha256"],
            "firmware_verified": self.verified == symbols.info["sha256"],
        }

    def read_variables(self, names: list[str], atomic_halt: bool = False):
        if type(atomic_halt) is not bool:
            raise InputError("atomic_halt must be boolean")
        if not isinstance(names, list) or not 1 <= len(names) <= 64 or len(set(names)) != len(names):
            raise InputError("Supply 1..64 unique symbol names")
        symbols = self.require_symbols()
        resolved = []
        total = 0
        for name in names:
            if not isinstance(name, str):
                raise InputError("Each symbol name must be a string")
            address, size, _, typ = symbols.resolve(name)
            total += size
            resolved.append((name, address, size, typ))
        if total > 16 * 1024:
            raise InputError("Total variable batch size exceeds 16 KiB")
        spans = []
        for _, address, size, _ in sorted(resolved, key=lambda item: item[1]):
            end = address + size
            if spans and address <= spans[-1][1] and max(spans[-1][1], end) - spans[-1][0] <= 4096:
                spans[-1][1] = max(spans[-1][1], end)
            else:
                spans.append([address, end])
        with self._with_optional_halt(atomic_halt):
            reads = [self.read_memory(a, b - a) for a, b in spans]
        values = {}
        for name, address, size, typ in resolved:
            read = next(x for x in reads if x["address"] <= address and address + size <= x["address"] + x["size"])
            offset = address - read["address"]
            raw = bytes.fromhex(read["hex"])[offset:offset + size]
            value = symbols.decode_type(typ, raw)
            if isinstance(value, float) and not math.isfinite(value):
                value = str(value)
            values[name] = value
        return {
            "values": values,
            "transactions": len(reads),
            "atomic": bool(atomic_halt),
            "generation": symbols.info["sha256"],
            "firmware_verified": self.verified == symbols.info["sha256"],
        }

    def _resolve_writable_symbols(self, generation: str | None):
        if generation is not None:
            return self._require_verified_generation(generation)
        symbols = self.require_symbols()
        self.require_probe()
        if self.verified != symbols.info["sha256"]:
            segments = elf_section_segments(symbols.elf, include_ram_vma=False) or elf_section_segments(symbols.elf)
            if not segments:
                raise InputError("Verify the current ELF image against target Flash before symbolic writes")
            try:
                matched = self._anchors_match(segments)
            except Exception:
                with self._with_optional_halt(True):
                    matched = self._anchors_match(segments)
            if not matched:
                raise InputError("Verify the current ELF image against target Flash before symbolic writes")
            self.verified = symbols.info["sha256"]
            self._verification_source = "anchor_fast_check"
        return symbols

    def write_variable(
        self,
        name: str,
        value: int | float,
        generation: str | None = None,
        confirm: bool = False,
        expected_hex: str | None = None,
        atomic_halt: bool = False,
        verify_readback: bool = True,
    ):
        approval(confirm)
        symbols = self._resolve_writable_symbols(generation)
        data = symbols.encode(name, value)
        address, size, encoding, typ = symbols.resolve(name)
        return self.write_memory(
            address,
            data.hex(),
            True,
            expected_hex,
            atomic_halt=atomic_halt,
            verify_readback=verify_readback,
        )

    def write_variables(
        self,
        writes: list[dict],
        generation: str | None = None,
        confirm: bool = False,
        atomic_halt: bool = False,
        verify_readback: bool = True,
    ):
        approval(confirm)
        if type(atomic_halt) is not bool or type(verify_readback) is not bool:
            raise InputError("atomic_halt and verify_readback must be boolean")
        if not isinstance(writes, list) or not 1 <= len(writes) <= 16:
            raise InputError("Supply 1..16 variable writes")
        symbols = self._resolve_writable_symbols(generation)
        encoded = []
        for item in writes:
            if not isinstance(item, dict) or not {"name", "value"} <= set(item) or not set(item) <= {"name", "value", "expected_hex"}:
                raise InputError("Each write requires name, value, and optional expected_hex")
            name = item["name"]
            if not isinstance(name, str):
                raise InputError("Each variable name must be a string")
            data = symbols.encode(name, item["value"])
            address, _, _, _ = symbols.resolve(name)
            self._check_writable_memory_span(address, len(data), allow_flash=False)
            expected_hex = item.get("expected_hex")
            if expected_hex is not None and len(hex_bytes(expected_hex)) != len(data):
                raise InputError("expected_hex length must match variable size")
            encoded.append((name, address, data.hex(), expected_hex))
        with self._with_optional_halt(atomic_halt):
            results = [
                {**self.write_memory(address, data_hex, True, expected_hex, atomic_halt=False, verify_readback=verify_readback), "name": name}
                for name, address, data_hex, expected_hex in encoded
            ]
        return {
            "ok": all(r.get("ok", True) for r in results),
            "results": results,
            "verified": all(r.get("verified") for r in results),
            "atomic": bool(atomic_halt),
        }

    def read_typed(self, address: int, type_name: str, count: int = 1, require_ram: bool = True):
        integer(address)
        integer(count, 1, 256)
        if type(require_ram) is not bool:
            raise InputError("require_ram must be boolean")
        if not isinstance(type_name, str) or not type_name.strip():
            raise InputError("Explicit C type_name required")
        symbols = self.require_symbols()
        elem_size, _, typ = symbols.resolve_type(type_name)
        total_size = elem_size * count
        memory_range(address, total_size, 4096)
        self.require_probe()
        if address == 0:
            raise InputError("Null pointer (0x00000000)")
        if require_ram:
            if address < 64:
                raise InputError(f"Pointer 0x{address:08X} is in NULL/vector range")
            f_spans = list(flash_spans(self.device_info)) if self.device_info else []
            f_spans.extend((a, a + s) for a, s in symbols.readonly_flash_ranges() if s > 0)
            for f_start, f_end in f_spans:
                if f_start < address + total_size and address < f_end:
                    raise InputError(
                        f"Pointer 0x{address:08X} points into Flash (0x{f_start:08X}..0x{f_end:08X}), not RAM; "
                        "pass require_ram=false to decode Flash constants"
                    )
            r_spans = []
            if self.device_info and int(self.device_info.get("ram_size", 0)) > 0:
                ra = int(self.device_info["ram_address"])
                r_spans.append((ra, ra + int(self.device_info["ram_size"])))
            r_spans.extend((a, a + s) for a, s in symbols.ram_ranges() if s > 0)
            if r_spans and not any(rs <= address and address + total_size <= re for rs, re in r_spans):
                raise InputError(
                    f"Pointer 0x{address:08X} (+{total_size} B) is outside target RAM; "
                    "pass require_ram=false for MMIO or unlisted SRAM"
                )
        raw = bytes.fromhex(self.read_memory(address, total_size)["hex"])
        decoded = [symbols.decode_type(typ, raw[i * elem_size:(i + 1) * elem_size]) for i in range(count)]
        return {
            "address": address,
            "type": type_name,
            "element_size": elem_size,
            "count": count,
            "value": decoded[0] if count == 1 else decoded,
            "generation": symbols.info["sha256"],
        }

    def _verify_segments(self, segments, halt_during_verify: bool = False):
        probe = self.require_probe()
        with self._with_optional_halt(halt_during_verify):
            for address, data in segments:
                for offset in range(0, len(data), 4096):
                    expected = data[offset:offset + 4096]
                    actual = self.read_memory(address + offset, len(expected))["hex"]
                    if actual != expected.hex():
                        actual_bytes = bytes.fromhex(actual)
                        difference = next(i for i, value in enumerate(expected) if value != actual_bytes[i])
                        mismatch_address = address + offset + difference
                        if not halt_during_verify and not probe_halted(probe):
                            check_len = min(16, len(expected) - difference)
                            recheck = self.read_memory(mismatch_address, check_len)["hex"]
                            if recheck == expected[difference:difference + check_len].hex():
                                self._clear_verification(persist=False)
                                raise RuntimeError(
                                    f"Unstable readback at 0x{mismatch_address:08X} while target is running "
                                    f"(initial 0x{actual_bytes[difference]:02X}, re-read matched expected 0x{expected[difference]:02X}); "
                                    "retry with halt_during_verify=true or lower speed_khz"
                                )
                        self._clear_verification(persist=True)
                        raise InputError(
                            f"Image verification mismatch at 0x{mismatch_address:08X}: "
                            f"expected 0x{expected[difference]:02X}, read 0x{actual_bytes[difference]:02X}"
                        )
        self._verified_segments = list(segments)
        self._verification_source = "session"
        self._save_verified_segments(segments, skip_live_anchors=halt_during_verify)

    def verify_image(
        self,
        path: str,
        base_address: int | None = None,
        ranges: list[dict] | None = None,
        halt_during_verify: bool = False,
    ):
        if type(halt_during_verify) is not bool:
            raise InputError("halt_during_verify must be boolean")
        info, segments = images(path, base_address)
        if ranges is not None:
            segments = clip_segments(segments, ranges)
        self._verify_segments(segments, halt_during_verify=halt_during_verify)
        if self.symbols and ((ranges is None and info["sha256"] == self.symbols.info["sha256"]) or self.symbols.matches_verified_segments(segments)):
            self.verified = self.symbols.info["sha256"]
        else:
            self.verified = None
        result = {
            "verified": True,
            "source": info,
            "ranges": [{"address": a, "size": len(d)} for a, d in segments],
            "symbols_verified": bool(self.symbols and self.verified == self.symbols.info["sha256"]),
        }
        if self.symbols:
            result["generation"] = self.symbols.info["sha256"]
        return result

    def check_heartbeat(self, address: int | None = None, size: int = 4, interval: float = 0.1, samples: int = 3, name: str | None = None):
        if (address is None) == (name is None):
            raise InputError("Supply either address or name")
        if name is not None:
            address, size, _, _ = self.require_symbols().resolve(name)
        integer(size, 1, 8)
        integer(samples, 2, 32)
        number(interval, 0.01, 10)
        readings = []
        for index in range(samples):
            if index:
                time.sleep(interval)
            readings.append(self.read_memory(address, size))
        return {
            "readings": readings,
            "value_changed": len({r["hex"] for r in readings}) > 1,
            "application_health": "caller must identify a meaningful counter; value changes alone do not prove full health",
        }

    def core_registers(self, include_arch: bool = False):
        if type(include_arch) is not bool:
            raise InputError("include_arch must be boolean")
        probe = self.require_probe()
        if not probe_halted(probe):
            raise InputError("Halt explicitly before a core-register snapshot")
        regs = {probe.register_name(i).lower(): int(probe.register_read(i)) for i in probe.register_list()}
        if include_arch:
            core_str = str((self.device_info or {}).get("core") or "")
            if not core_str:
                with contextlib.suppress(Exception):
                    core_str = str(probe.core_name() or "")
            if "cortex-m" in core_str.lower().replace("_", "-"):
                with contextlib.suppress(Exception):
                    icsr_raw = bytes.fromhex(timed_read(probe, 0xE000ED04, 4)["hex"])
                    icsr = int.from_bytes(icsr_raw, "little")
                    vectactive = icsr & 0x1FF
                    regs["arch"] = {
                        "icsr": icsr,
                        "vectactive": vectactive,
                        "in_isr": vectactive != 0,
                        "irqn": (vectactive - 16) if vectactive >= 16 else None,
                    }
        return regs

    def wait_halt(self, timeout_s: float = 5.0, poll_ms: float = 5.0, include_arch: bool = True):
        number(timeout_s, 0.0, 300.0)
        number(poll_ms, 0.5, 1000.0)
        if type(include_arch) is not bool:
            raise InputError("include_arch must be boolean")
        probe = self.require_probe()
        start = time.monotonic()
        deadline = start + float(timeout_s)
        interval = float(poll_ms) / 1000.0
        while True:
            clear_diagnostics(probe)
            if probe_halted(probe):
                return {
                    "halted": True,
                    "timed_out": False,
                    "waited_ms": round((time.monotonic() - start) * 1000.0, 2),
                    "registers": self.core_registers(include_arch=include_arch),
                }
            now = time.monotonic()
            if now >= deadline:
                return {
                    "halted": False,
                    "timed_out": True,
                    "waited_ms": round((now - start) * 1000.0, 2),
                }
            time.sleep(min(interval, deadline - now))

    def debug_control(self, action: str, confirm: bool = False):
        approval(confirm)
        probe = self.require_probe()
        if self.rtt:
            raise InputError("Stop RTT explicitly before changing CPU execution")
        if action not in ("halt", "resume", "step"):
            raise InputError("Use halt, resume or step")
        if action == "step" and not probe_halted(probe):
            raise InputError("Halt before stepping")
        clear_diagnostics(probe)
        try:
            getattr(probe, {"halt": "halt", "resume": "restart", "step": "step"}[action])()
        except Exception as exc:
            detail = enrich_probe_error(probe, exc)
            if detail != str(exc):
                raise RuntimeError(detail) from exc
            raise
        return {"action": action, "halted": probe_halted(probe)}

    def breakpoint(self, action: str, address: int | None = None, handle: int | None = None, confirm: bool = False):
        if action == "list":
            return {"owned_handles": sorted(self.breakpoints)}
        approval(confirm)
        probe = self.require_probe()
        if not probe_halted(probe):
            raise InputError("Halt explicitly before changing breakpoints")
        if action == "set":
            integer(address)
            if address % 2:
                raise InputError("Use an even instruction address")
            used = int(probe.breakpoint_set(address, thumb=True))
            self.breakpoints.add(used)
            return {"handle": used, "address": address}
        if action not in ("clear", "clear_owned"):
            raise InputError("Use list/set/clear/clear_owned")
        handles = list(self.breakpoints) if action == "clear_owned" else [handle]
        for item in handles:
            if item not in self.breakpoints:
                raise InputError("Only breakpoints created by this session may be cleared")
            probe.breakpoint_clear(item)
            self.breakpoints.remove(item)
        return {"cleared": handles}

    def rtt_start(self, address: int | None = None):
        probe = self.require_probe()
        if address is not None:
            integer(address)
            if address % 4:
                raise InputError("RTT control block must be four-byte aligned")
        if not self.rtt:
            probe.rtt_start(address)
            self.rtt = True
        return {"started": True, "target_drop_count": None, "target_drop_count_known": False}

    def rtt_channels(self):
        probe = self.require_probe()
        if not self.rtt:
            raise InputError("Start RTT first; control-block discovery may still be pending")
        result = {}
        for up, key, count in ((True, "up", probe.rtt_get_num_up_buffers()), (False, "down", probe.rtt_get_num_down_buffers())):
            result[key] = []
            for index in range(count):
                descriptor = probe.rtt_get_buf_descriptor(index, up)
                result[key].append({"index": index, "size": int(descriptor.SizeOfBuffer), "flags": int(descriptor.Flags)})
        return result

    def rtt_read(self, channel: int = 0, maximum: int = 4096):
        integer(channel, 0, 255)
        integer(maximum, 1, 65536)
        if not self.rtt:
            raise InputError("Start RTT first")
        data = bytes(self.require_probe().rtt_read(channel, maximum))
        return {
            "channel": channel,
            "hex": data.hex(),
            "bytes": len(data),
            "host_ns": time.monotonic_ns(),
            "target_loss": "unknown",
            "destructive_read": True,
        }

    def rtt_write(self, data_hex: str, channel: int = 0, confirm: bool = False):
        approval(confirm)
        integer(channel, 0, 255)
        data = hex_bytes(data_hex, 256)
        if not self.rtt:
            raise InputError("Start RTT first")
        try:
            sent = self.require_probe().rtt_write(channel, list(data))
        except Exception:
            self.quarantine = True
            raise
        return {
            "submitted": sent,
            "requested": len(data),
            "complete": sent == len(data),
            "application_acknowledged": False,
            "retry_safe": False,
        }

    def rtt_stop(self):
        if self.rtt:
            self.require_probe().rtt_stop()
            self.rtt = False
        return {"stopped": True}

    def fault_snapshot(self, architecture: str, stack_address: int | None = None):
        if architecture not in ("cortex-m0", "cortex-m0+", "cortex-m3", "cortex-m4", "cortex-m7", "cortex-m23", "cortex-m33"):
            raise InputError("Explicit supported Cortex-M architecture required")
        regs = self.core_registers()
        result = {
            "architecture": architecture,
            "core_registers": regs,
            "halt_requested": False,
            "stack_frame": None,
            "fault_status": {},
            "full_backtrace": "not_inferred",
        }
        if architecture in ("cortex-m3", "cortex-m4", "cortex-m7", "cortex-m33"):
            result["fault_status"] = {
                name: int.from_bytes(bytes.fromhex(self.read_memory(address, 4)["hex"]), "little")
                for name, address in (("cfsr", 0xE000ED28), ("hfsr", 0xE000ED2C), ("mmfar", 0xE000ED34), ("bfar", 0xE000ED38))
            }
        if stack_address is not None:
            memory_range(stack_address, 32)
            if stack_address % 4:
                raise InputError("Stack frame must be aligned")
            frame = struct.unpack("<8I", bytes.fromhex(self.read_memory(stack_address, 32)["hex"]))
            result["stack_frame"] = dict(zip(("r0", "r1", "r2", "r3", "r12", "lr", "pc", "xpsr"), frame))
            result["frame_assumption"] = "caller supplied address of basic exception frame; extended/security frames must be adjusted by caller"
            if self.symbols:
                result["locations"] = self.symbolize([frame[5], frame[6]])
        return result

    def _prepare_job(self, operation: str, arguments: dict, request_id: str, confirm: bool = False):
        approval(confirm)
        if self.unpersisted_job:
            raise InputError("Job persistence failed; inspect the original job and restore storage before restarting; do not replay")
        if operation not in ("program", "erase", "reset", "capture"):
            raise InputError("Job operation must be program/erase/reset/capture")
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 128:
            raise InputError("request_id must contain 1..128 characters")
        if not isinstance(arguments, dict):
            raise InputError("arguments must be an object")
        if not self.selection:
            raise InputError("Connect to an explicit probe and device first")
        arguments = json.loads(json.dumps(arguments, allow_nan=False))
        if operation == "program":
            has_path = arguments.get("path") is not None
            has_paths = arguments.get("paths") is not None
            if has_path and has_paths:
                raise InputError("Supply either path or paths, not both")
            if has_paths:
                plist = arguments["paths"]
                if (
                    not isinstance(plist, list)
                    or not 1 <= len(plist) <= 16
                    or any(not isinstance(p, str) or not p.strip() for p in plist)
                ):
                    raise InputError("paths requires 1..16 explicit image file paths")
                if len(plist) > 1 and (
                    arguments.get("base_address") is not None or arguments.get("expected_sha256") is not None
                ):
                    raise InputError(
                        "base_address and expected_sha256 apply only to a single image; use ELF/HEX files for multi-image program"
                    )
                actuals = [file_info(p)["sha256"] for p in plist]
                if len(plist) == 1 and arguments.get("expected_sha256", actuals[0]) != actuals[0]:
                    raise InputError("Requested image hash does not match the file")
                arguments["expected_sha256s"] = actuals
            else:
                if "path" not in arguments or not isinstance(arguments["path"], str) or not arguments["path"].strip():
                    raise InputError("Program requires an explicit image path")
                actual = file_info(arguments["path"])["sha256"]
                if arguments.get("expected_sha256", actual) != actual:
                    raise InputError("Requested image hash does not match the file")
                arguments["expected_sha256"] = actual
        payload = {"operation": operation, "arguments": arguments, "target": self.selection}
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, allow_nan=False).encode()).hexdigest()
        with self.db_lock:
            existing = self.db.execute("SELECT digest,state,result FROM jobs WHERE id=?", (request_id,)).fetchone()
            if existing:
                if existing[0] != digest:
                    raise InputError("request_id already used for different arguments/target")
                return arguments, existing
            if self.job_active:
                raise InputError("A job is already active")
            self.db.execute("INSERT INTO jobs VALUES (?,?,'accepted',NULL)", (request_id, digest))
            self.db.commit()
            self.job_active = request_id
            self.cancel.clear()
        return arguments, None

    def start_job(self, operation: str, arguments: dict, request_id: str, confirm: bool = False):
        prepared, existing = self._prepare_job(operation, arguments, request_id, confirm)
        if existing:
            return {"job_id": request_id, "state": existing[1], "reused": True}
        self.executor.submit(self._run_job, request_id, operation, prepared)
        return {"job_id": request_id, "state": "accepted", "retry_safe": False}

    def _execute_sync_job(self, operation: str, arguments: dict, request_id: str | None = None, confirm: bool = False):
        job_id = request_id if request_id is not None else f"{operation}-{uuid.uuid4().hex[:12]}"
        prepared, existing = self._prepare_job(operation, arguments, job_id, confirm)
        if not existing:
            self._run_job(job_id, operation, prepared)
        status = self.job_status(job_id)
        state = status["state"]
        payload = status.get("result") if isinstance(status.get("result"), dict) else {}
        if state == "completed":
            if existing and operation == "program" and self._verified_segments is None:
                self._restore_verification()
            out = {**payload, "job_id": job_id}
            if existing:
                out["reused"] = True
            return out
        if state == "failed":
            raise InputError(payload.get("error", f"{operation} failed"))
        raise RuntimeError(payload.get("error", f"{operation} state unknown; inspect target before retrying"))

    def program(
        self,
        path: str | None = None,
        allowed_ranges: list[dict] | None = None,
        base_address: int | None = None,
        preserve_ranges: list[dict] | None = None,
        preserve_backup_dir: str | None = None,
        reset_before: bool = True,
        reset_after: bool = False,
        expected_sha256: str | None = None,
        request_id: str | None = None,
        confirm: bool = False,
        paths: list[str] | None = None,
    ):
        arguments = {
            "base_address": base_address,
            "allowed_ranges": allowed_ranges,
            "preserve_ranges": preserve_ranges,
            "preserve_backup_dir": preserve_backup_dir,
            "reset_before": reset_before,
            "reset_after": reset_after,
        }
        if path is not None:
            arguments["path"] = path
        if paths is not None:
            arguments["paths"] = paths
        if expected_sha256 is not None:
            arguments["expected_sha256"] = expected_sha256
        return self._execute_sync_job("program", arguments, request_id=request_id, confirm=confirm)

    def reset(self, halt: bool = False, request_id: str | None = None, confirm: bool = False):
        return self._execute_sync_job("reset", {"halt": halt}, request_id=request_id, confirm=confirm)

    def erase(self, device: str, request_id: str | None = None, confirm: bool = False):
        return self._execute_sync_job("erase", {"device": device}, request_id=request_id, confirm=confirm)

    def _run_job(self, job_id, operation, arguments):
        with self.gate:
            try:
                self._save_job(job_id, "running", None)
                result = getattr(self, "_" + operation)(**arguments)
                state = "completed"
            except (InputError, TypeError) as exc:
                result, state = {"error": str(exc)}, "failed"
            except Exception as exc:
                self.quarantine = operation != "capture"
                result, state = {"error": str(exc), "retry_safe": False}, "unknown"
            try:
                self._save_job(job_id, state, result)
            except Exception as exc:
                self.quarantine = True
                self.unpersisted_job = {
                    "job_id": job_id,
                    "state": "unknown",
                    "persisted": False,
                    "retry_safe": False,
                    "result": {"operation_result": result, "persistence_error": str(exc), "retry_safe": False},
                }
            finally:
                self.job_active = None

    def _save_job(self, job_id, state, result):
        with self.db_lock:
            self.db.execute("UPDATE jobs SET state=?, result=? WHERE id=?", (state, json.dumps(result, allow_nan=False), job_id))
            self.db.commit()

    def job_status(self, job_id: str):
        if self.unpersisted_job and self.unpersisted_job["job_id"] == job_id:
            return self.unpersisted_job
        with self.db_lock:
            row = self.db.execute("SELECT state,result FROM jobs WHERE id=?", (job_id,)).fetchone()
        return {
            "job_id": job_id,
            "state": row[0] if row else "unknown",
            "result": json.loads(row[1]) if row and row[1] else None,
            "retry_safe": False,
        }

    def wait_job(self, job_id: str, timeout_s: float = 60.0, poll_interval: float = 0.2):
        if not isinstance(job_id, str) or not 1 <= len(job_id) <= 128:
            raise InputError("job_id must contain 1..128 characters")
        number(timeout_s, 0.05, 3600)
        number(poll_interval, 0.01, 5.0)
        deadline = time.monotonic() + timeout_s
        while True:
            status = self.job_status(job_id)
            if status["state"] in ("completed", "failed", "unknown"):
                return {**status, "timed_out": False}
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {**self.job_status(job_id), "timed_out": True}
            time.sleep(min(poll_interval, remaining))

    def cancel_capture(self):
        self.cancel.set()
        return {"stop_requested": True, "hardware_writes_cancelled": False}

    @staticmethod
    def _format_device_mismatch_error(fit):
        details = "; ".join(fit["issues"])
        recs = fit.get("recommended_devices") or []
        if recs:
            hints = ", ".join(
                f"{r['name']} (Flash {r['flash_size'] // 1024} KiB, RAM {r['ram_size'] // 1024} KiB)"
                for r in recs[:5]
            )
            return f"Selected device mismatch: {details}. Matching variants in J-Link DB: {hints}"
        return f"Selected device mismatch: {details}"

    @staticmethod
    def _supports_flash_progress(probe):
        fn = getattr(probe, "flash_file", None)
        if not callable(fn):
            return False
        try:
            sig = inspect.signature(fn)
        except (TypeError, ValueError):
            return False
        return "on_progress" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )

    def _program(
        self,
        path: str | None = None,
        base_address: int | None = None,
        allowed_ranges: list[dict] | None = None,
        reset_after: bool = False,
        expected_sha256: str | None = None,
        preserve_ranges: list[dict] | None = None,
        preserve_backup_dir: str | None = None,
        reset_before: bool = True,
        paths: list[str] | None = None,
        expected_sha256s: list[str] | None = None,
    ):
        probe = self.require_probe()
        if self.rtt:
            raise InputError("Stop RTT explicitly before programming")
        if type(reset_after) is not bool or type(reset_before) is not bool:
            raise InputError("reset_before and reset_after must be boolean")
        if allowed_ranges is not None:
            validate_ranges(allowed_ranges, 64 * 1024 * 1024, "allowed_ranges")
        if preserve_ranges is not None:
            validate_ranges(preserve_ranges, 16 * 1024 * 1024, "preserve_ranges", allow_empty=True)
            if len(preserve_ranges) > 64 or sum(r["size"] for r in preserve_ranges) > 16 * 1024 * 1024:
                raise InputError("preserve_ranges allows up to 64 regions and 16 MiB total")
        backup_root = None
        if preserve_backup_dir is not None:
            if not preserve_ranges:
                raise InputError("preserve_backup_dir requires non-empty preserve_ranges")
            if not isinstance(preserve_backup_dir, str) or not preserve_backup_dir.strip():
                raise InputError("preserve_backup_dir must be a non-empty directory path")
            backup_root = Path(preserve_backup_dir).expanduser().resolve()
            if backup_root.exists() and not backup_root.is_dir():
                raise InputError("preserve_backup_dir exists and is not a directory")
        targets = list(zip(paths, expected_sha256s or [])) if paths is not None else [(path, expected_sha256)]
        snapshots = []
        flash_hex = None
        try:
            orig_infos = []
            raws = []
            per_image_segments = []
            for orig_p, exp_hash in targets:
                raw = Path(orig_p).read_bytes()
                if len(raw) > 64 * 1024 * 1024 or hashlib.sha256(raw).hexdigest() != exp_hash:
                    raise InputError("Image changed since job submission or exceeds size limit")
                snap = self.directory / (uuid.uuid4().hex + Path(orig_p).suffix)
                with snap.open("xb") as stream:
                    stream.write(raw)
                snapshots.append(snap)
                raws.append(raw)
                orig_infos.append(file_info(orig_p))
                _, segs = images(snap, base_address if len(targets) == 1 else None)
                per_image_segments.append(segs)

            all_segments = [seg for segs in per_image_segments for seg in segs]
            all_segments.sort(key=lambda item: item[0])
            if len(targets) > 1:
                prev_end = -1
                for seg_addr, seg_data in all_segments:
                    if seg_addr < prev_end:
                        raise InputError(f"Overlapping image segments at 0x{seg_addr:08X} across programmed files")
                    prev_end = seg_addr + len(seg_data)
            segments = all_segments

            if allowed_ranges is not None:
                for address, data in segments:
                    if not any(r["address"] <= address and address + len(data) <= r["address"] + r["size"] for r in allowed_ranges):
                        raise InputError("Image exceeds authorized ranges")
            if self.device_info is not None:
                flash_check = [(a, len(d)) for a, d in segments]
                if allowed_ranges:
                    flash_check.extend((r["address"], r["size"]) for r in allowed_ranges)
                if preserve_ranges:
                    flash_check.extend((r["address"], r["size"]) for r in preserve_ranges)
                ram_check = []
                for snap in snapshots:
                    ram_check.extend(elf_file_ram_ranges(snap))
                if not ram_check and self.symbols is not None:
                    ram_check = self.symbols.ram_ranges()
                fit = check_device_fit(
                    self.device_info,
                    flash_ranges=flash_check,
                    ram_ranges=ram_check,
                    catalog=self._device_catalog,
                )
                if not fit["ok"]:
                    raise InputError(self._format_device_mismatch_error(fit))
            planned_sectors = compute_erased_sectors(segments, self.device_info)
            if preserve_ranges:
                for region in preserve_ranges:
                    r_start, r_end = region["address"], region["address"] + region["size"]
                    if any(r_start < a + len(d) and a < r_end for a, d in segments):
                        raise InputError("Program bytes overlap a preserved range")
                    if planned_sectors:
                        for sec in planned_sectors:
                            s_start, s_end = sec["address"], sec["address"] + sec["size"]
                            if r_start < s_end and s_start < r_end:
                                raise InputError(
                                    f"Planned Flash erase sector 0x{s_start:08X}..0x{s_end:08X} ({sec['size']} B) "
                                    f"overlaps preserved range 0x{r_start:08X}..0x{r_end:08X}; "
                                    "program an image aligned outside preserved sectors"
                                )
            if len(targets) == 1 and not raws[0].startswith(b"\x7fELF"):
                flash_path = str(snapshots[0].resolve())
                flash_base = base_address or 0
            else:
                flash_hex = self.directory / (uuid.uuid4().hex + ".hex")
                write_intel_hex(flash_hex, segments)
                flash_path = str(flash_hex)
                flash_base = 0
            clear_diagnostics(probe)
            preserved = []
            was_halted_before_preserve = False
            if preserve_ranges:
                was_halted_before_preserve = probe_halted(probe)
                if not was_halted_before_preserve:
                    try:
                        probe.halt()
                    except Exception as exc:
                        raise RuntimeError(
                            f"Pre-program halt before reading preserve_ranges failed: {enrich_probe_error(probe, exc)}"
                        ) from exc
                if backup_root is not None:
                    backup_root.mkdir(parents=True, exist_ok=True)
                for region in preserve_ranges:
                    r_addr, r_size = region["address"], region["size"]
                    before_bytes, start_ns, end_ns, _ = self._read_chunked(r_addr, r_size)
                    digest = hashlib.sha256(before_bytes).hexdigest()
                    entry = {
                        "address": r_addr,
                        "size": r_size,
                        "sha256": digest,
                        "data": before_bytes,
                    }
                    if backup_root is not None:
                        bpath = backup_root / f"preserve_0x{r_addr:08X}_{r_size}.bin"
                        if bpath.exists() or Path(str(bpath) + ".meta.json").exists():
                            bpath = backup_root / f"preserve_0x{r_addr:08X}_{r_size}_{uuid.uuid4().hex[:8]}.bin"
                        with bpath.open("xb") as bstream:
                            bstream.write(before_bytes)
                        write_json(
                            str(bpath) + ".meta.json",
                            {
                                "address": r_addr,
                                "size": r_size,
                                "sha256": digest,
                                "start_ns": start_ns,
                                "end_ns": end_ns,
                                "clock": "host_monotonic_ns",
                                "target": self.selection,
                            },
                        )
                        entry["backup_path"] = str(bpath)
                    preserved.append(entry)
            clear_diagnostics(probe)
            if reset_before:
                try:
                    probe.reset(halt=True)
                except Exception as exc:
                    raise RuntimeError(f"Pre-program reset-halt failed before flashing: {enrich_probe_error(probe, exc)}") from exc
            self._clear_verification(persist=True)
            clear_diagnostics(probe)
            flash_trace = []
            last_action = [None]
            last_pct = [-1]

            def on_progress(action, progress_string, percentage):
                with contextlib.suppress(Exception):
                    act = action.decode("utf-8", errors="replace") if isinstance(action, (bytes, bytearray)) else str(action)
                    msg = progress_string.decode("utf-8", errors="replace") if isinstance(progress_string, (bytes, bytearray)) else str(progress_string or "")
                    pct = int(percentage)
                    if act != last_action[0] or pct in (0, 100) or abs(pct - last_pct[0]) >= 25:
                        flash_trace.append({"action": act, "progress": msg, "percent": pct})
                        last_action[0] = act
                        last_pct[0] = pct

            try:
                if self._supports_flash_progress(probe):
                    probe.flash_file(flash_path, flash_base, on_progress=on_progress)
                else:
                    probe.flash_file(flash_path, flash_base)
                if not probe_halted(probe):
                    probe.halt()
                if len(targets) == 1:
                    result = self.verify_image(str(snapshots[0]), base_address)
                    result["source"] = orig_infos[0]
                else:
                    self._verify_segments(segments, halt_during_verify=False)
                    if self.symbols and self.symbols.matches_verified_segments(segments):
                        self.verified = self.symbols.info["sha256"]
                    else:
                        self.verified = None
                    result = {
                        "verified": True,
                        "source": orig_infos[-1],
                        "sources": orig_infos,
                        "ranges": [{"address": a, "size": len(d)} for a, d in segments],
                        "symbols_verified": bool(self.symbols and self.verified == self.symbols.info["sha256"]),
                    }
                    if self.symbols:
                        result["generation"] = self.symbols.info["sha256"]
                if self.symbols is None:
                    elf_candidates = []
                    for (orig_p, _), raw, segs in zip(targets, raws, per_image_segments):
                        if raw.startswith(b"\x7fELF") and segs:
                            with contextlib.suppress(Exception):
                                sym = Symbols(orig_p)
                                if sym.dwarf is not None and (sym.variables or sym.types):
                                    elf_candidates.append((segs[0][0], sym))
                    if elf_candidates:
                        elf_candidates.sort(key=lambda item: item[0])
                        chosen = elf_candidates[-1][1]
                        self.symbols = chosen
                        self.verified = chosen.info["sha256"]
                        self._verification_source = "session"
                        result["symbols_verified"] = True
                        result["generation"] = self.verified
                        result["auto_loaded_symbols"] = chosen.info["path"]
                for region in preserved:
                    r_addr, r_size, expected_bytes = region["address"], region["size"], region["data"]
                    for offset in range(0, r_size, 4096):
                        expected_chunk = expected_bytes[offset:offset + 4096]
                        actual_hex = self.read_memory(r_addr + offset, len(expected_chunk))["hex"]
                        if actual_hex != expected_chunk.hex():
                            actual_bytes = bytes.fromhex(actual_hex)
                            diff = next(i for i, b in enumerate(expected_chunk) if b != actual_bytes[i])
                            diff_addr = r_addr + offset + diff
                            remap_hint = (
                                " (target was already halted before preserve_ranges read; verify it was not stopped in BootROM/REMAP state)"
                                if was_halted_before_preserve and expected_chunk[diff] == 0xFF
                                else ""
                            )
                            raise RuntimeError(
                                f"Preserved range changed at 0x{diff_addr:08X}: "
                                f"expected 0x{expected_chunk[diff]:02X}, read 0x{actual_bytes[diff]:02X}; "
                                f"inspect the Flash loader/erase geometry{remap_hint}"
                            )
                if reset_after:
                    probe.reset(halt=False)
            except Exception as exc:
                self._clear_verification(persist=True)
                raise RuntimeError(f"Programming effect may be partial: {enrich_probe_error(probe, exc)}") from exc
        finally:
            for snap in snapshots:
                with contextlib.suppress(OSError):
                    snap.unlink(missing_ok=True)
            if flash_hex is not None:
                with contextlib.suppress(OSError):
                    flash_hex.unlink(missing_ok=True)
        response = {
            **result,
            "preserved_ranges_verified": len(preserved),
            "reset_before": bool(reset_before),
            "reset_requested": bool(reset_after),
            "runtime_health": "not_checked",
            "target": self.selection,
        }
        if preserved:
            response["preserved_ranges"] = [
                {k: v for k, v in item.items() if k != "data"} for item in preserved
            ]
        if planned_sectors is not None:
            response["planned_erase_sectors"] = planned_sectors
        if flash_trace:
            response["flash_trace"] = flash_trace
        return response

    def _erase(self, device: str):
        if device != self.selection["device"] or self.rtt:
            raise InputError("Exact connected device required; stop RTT first")
        self._clear_verification(persist=True)
        probe = self.require_probe()
        clear_diagnostics(probe)
        try:
            probe.erase()
        except Exception as exc:
            detail = enrich_probe_error(probe, exc)
            if detail != str(exc):
                raise RuntimeError(detail) from exc
            raise
        return {"erase_command_completed": True, "blank_check": "not_performed", "device": device}

    def _reset(self, halt: bool = True):
        if type(halt) is not bool or self.rtt:
            raise InputError("halt must be boolean; stop RTT first")
        probe = self.require_probe()
        clear_diagnostics(probe)
        try:
            probe.reset(halt=halt)
        except Exception as exc:
            detail = enrich_probe_error(probe, exc)
            if detail != str(exc):
                raise RuntimeError(detail) from exc
            raise
        return {"reset": True, "halted": probe_halted(probe), "runtime_health": "not_checked"}

    def _capture(
        self,
        kind: str,
        duration: float,
        path: str,
        period: float = 0.01,
        names: list[str] | None = None,
        regions: list[dict] | None = None,
        channel: int = 0,
    ):
        from openjlink.capture.recording import capture
        return capture(self, kind, duration, path, period, names, regions, channel)


OPERATIONS = {
    "ping": "Health and available operation names; no target I/O",
    "inspect_environment": "Find host tools, SDK library, and device databases without connecting",
    "discover_probes": "Enumerate USB probes without target connection",
    "queue_status": "Inspect cross-process probe ownership and FIFO wait queue without USB access",
    "connect": "Acquire FIFO probe lock and connect target (auto-selects serial when single probe attached)",
    "device_status": "Cached ownership, job and symbol status",
    "probe_info": "Read connected probe/target identity and VREF",
    "disconnect": "Stop this session RTT, clear only owned breakpoints, close probe and release queue lock",
    "load_symbols": "Load explicit ELF/AXF/OUT; auto-matches previously verified Flash segments",
    "search_symbols": "Find fixed-address globals in DWARF",
    "memory_map": "Allocated ELF sections",
    "type_info": "Resolve a global, member, array element, or struct/union/enum/typedef layout",
    "symbolize": "Resolve instruction addresses to source lines",
    "read_memory": "Read up to 4096 bytes without claiming atomicity",
    "load_peripherals": "Load an explicit SVD and byte order without target I/O",
    "list_peripherals": "List named registers, bit fields and declared read safety",
    "read_peripherals": "Read named SVD registers after rejecting declared side effects; all selections validated before I/O",
    "read_regions": "Read up to 64 regions, 64 KiB total, merging adjacent/overlapping spans with optional atomic_halt",
    "dump_memory": "Save a bounded large RAM/Flash range to a new file with completion manifest and optional atomic_halt",
    "write_regions": "Authorized ordered non-atomic batch writes with mandatory readback",
    "set_speed": "Set an explicit SDK debug clock after stopping RTT; no performance guarantee",
    "write_memory": "Authorized RAM/MMIO write (rejects Flash/NULL by default) with old-value guard and readback",
    "read_variable": "Typed symbol read, reporting image verification status",
    "read_variables": "Batch typed symbol reads sharing merged memory spans",
    "write_variable": "Authorized scalar write (auto-checks ELF Flash anchors when generation is omitted)",
    "write_variables": "Authorized batch scalar writes sharing optional halt window",
    "read_typed": "Safely dereference and decode a runtime RAM pointer using DWARF C struct/typedef layout",
    "verify_image": "Compare programmed ELF/HEX/BIN bytes to target without programming",
    "check_heartbeat": "Compare a caller-identified counter over time without resetting the target",
    "core_registers": "Read registers of explicitly halted core (optional Cortex-M arch ICSR/IRQ status)",
    "wait_halt": "Wait in-process for breakpoint/halt hit and return halted core/arch register snapshot",
    "debug_control": "Authorized halt/resume/step; affects target timing",
    "breakpoint": "List/create/clear only session-owned instruction breakpoints",
    "rtt_start": "Start RTT using explicit CB address or SDK discovery",
    "rtt_channels": "Discover RTT buffer descriptors; may report not-yet-found",
    "rtt_read": "Destructive bounded channel read; target drops unknown",
    "rtt_write": "Authorized bounded binary RTT input; partial writes are not retried",
    "rtt_stop": "Stop this session RTT",
    "fault_snapshot": "Architecture-aware halted Cortex-M snapshot; basic frame address must be supplied",
    "program": "Synchronous single- or multi-image Flash program (e.g. Boot+APP in one pass) with readback and auto-symbols",
    "reset": "Synchronous journaled target reset (halt=false runs target, halt=true stops at reset vector)",
    "erase": "Synchronous journaled chip erase matching explicit device name",
    "start_job": "Journaled asynchronous program/erase/reset/capture; acceptance is not completion",
    "job_status": "Read persisted task result; unknown never permits replay",
    "wait_job": "Wait for a submitted job to reach a terminal state",
    "cancel_capture": "Request cooperative capture stop; does not cancel programming",
}


def dispatch(workbench, operation, arguments=None):
    if operation not in OPERATIONS:
        raise InputError("Unknown operation")
    method = getattr(workbench, operation)
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise InputError("arguments must be an object")
    inspect.signature(method).bind(**arguments)
    if operation in ("job_status", "wait_job", "device_status", "cancel_capture", "ping", "queue_status"):
        return method(**arguments)
    if workbench.job_active and operation != "start_job":
        raise InputError("Hardware job active; query job_status or cancel_capture")
    if not workbench.gate.acquire(blocking=False):
        raise InputError("Another operation is active")
    try:
        return method(**arguments)
    finally:
        workbench.gate.release()

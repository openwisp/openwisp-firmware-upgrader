import bz2
import io
import json
import logging
import lzma
import os
import struct
import tarfile
import zlib
from heapq import merge

import fdt
import lz4.frame as lz4frame
from django.utils.translation import gettext_lazy as _

from .. import settings as app_settings
from .base import BaseMetadataExtractor
from .exceptions import (
    DecompressionLimitExceeded,
    ExtractionError,
    UnsupportedImageError,
)

logger = logging.getLogger(__name__)

_VIRTUAL_DISK_IMAGES = (".vdi", ".vmdk")
DTB_MAGIC = b"\xd0\x0d\xfe\xed"
DTB_MIN_SIZE = 64
DTB_MAX_SIZE = 10 * 1024 * 1024
UIMAGE_MAGIC = b"\x27\x05\x19\x56"
UIMAGE_HEADER_SIZE = 64
_CHUNK_SIZE = 64 * 1024
FWIMAGE_MAGIC = 0x46577830
FWIMAGE_INFO = 1
TRAILER_FORMAT = ">IIB3sI"
TRAILER_SIZE = struct.calcsize(TRAILER_FORMAT)
HEADER_FORMAT = ">II"
HEADER_SIZE = struct.calcsize(HEADER_FORMAT)
MAX_TRAILER_METADATA_BYTES = 64 * 1024


class OpenWrtMetadataExtractor(BaseMetadataExtractor):
    """Extract OpenWrt firmware metadata from the fwtool trailer, falls back to DTB."""

    def __init__(self, image_path):
        super().__init__(image_path)
        # track decompressed bytes across the whole extraction, so
        # nested/repeated decompression attempts share one real ceiling
        self._cumulative_decompressed_bytes = 0
        self._raw_data = None

    def _validate_image_type(self):
        name = os.path.basename(self.image_path).lower()
        ext = os.path.splitext(name)[1]
        if ext in _VIRTUAL_DISK_IMAGES:
            raise UnsupportedImageError(
                _("Virtual disk image type not supported: {ext}").format(ext=ext)
            )
        if "x86" in name or "armsr" in name:
            raise UnsupportedImageError(
                _("Unsupported image type: {name}").format(name=name)
            )

    def _read_raw_data(self):
        # the fwtool trailer scan and the DTB fallback scan both need
        # the full raw file, cache it once so it's not read from disk
        # more than once per extraction
        if self._raw_data is None:
            with open(self.image_path, "rb") as f:
                data = f.read(app_settings.MAX_KERNEL_BYTES + 1)
            if len(data) > app_settings.MAX_KERNEL_BYTES:
                raise DecompressionLimitExceeded(
                    _("Firmware file exceeds limit of {size}.").format(
                        size=self._format_size(app_settings.MAX_KERNEL_BYTES)
                    )
                )
            self._raw_data = data
        return self._raw_data

    def _locate_fwtool_trailer(self, data):
        # scans backward for a genuine, CRC-verified fwtool trailer whose
        # metadata also parses as JSON. Returns (data_start, data_end)
        # marking the appended metadata block, or None if none is found
        file_size = len(data)
        magic_bytes = struct.pack(">I", FWIMAGE_MAGIC)
        view = memoryview(data)
        offset = file_size - TRAILER_SIZE
        probes = 0
        crc_bytes_checked = 0
        while offset >= 0:
            if probes >= app_settings.MAX_TRAILER_PROBES:
                break
            if crc_bytes_checked >= app_settings.MAX_TRAILER_CRC_BYTES:
                break
            probes += 1
            offset = data.rfind(magic_bytes, 0, offset + len(magic_bytes))
            if offset == -1:
                break
            trailer_data = data[offset : offset + TRAILER_SIZE]
            if len(trailer_data) < TRAILER_SIZE:
                offset -= 1
                continue
            _magic, crc32_val, type_val, _pad, size = struct.unpack(
                TRAILER_FORMAT, trailer_data
            )
            data_start = offset - (size - TRAILER_SIZE)
            data_end = offset
            if data_start >= offset:
                offset -= 1
                continue
            if data_start < 0:
                offset -= 1
                continue
            if crc_bytes_checked + data_end > app_settings.MAX_TRAILER_CRC_BYTES:
                break
            crc_bytes_checked += data_end
            if zlib.crc32(view[:data_end]) ^ 0xFFFFFFFF != crc32_val:
                offset = data_start
                continue
            if type_val == FWIMAGE_INFO:
                # CRRC32 only catches accidental corruption, not a self-crafted
                # upload, so cap the claimed metadata size too
                if data_end - data_start - HEADER_SIZE > MAX_TRAILER_METADATA_BYTES:
                    offset = data_start
                    continue
                metadata_bytes = data[data_start + HEADER_SIZE : data_end]
                try:
                    json.loads(metadata_bytes.decode("utf-8"))
                except (json.JSONDecodeError, UnicodeDecodeError):
                    offset = data_start
                    continue
                return data_start, data_end
            offset = data_start
        return None

    def _extract_fwtool_metadata(self):
        # must read the full file, not just the tail, the trailer's CRC
        # covers the entire prefix from byte 0, so a partial read can
        # never match a genuine trailer's checksum
        data = self._read_raw_data()
        boundary = self._locate_fwtool_trailer(data)
        if boundary is None:
            return None
        data_start, data_end = boundary
        metadata_bytes = data[data_start + HEADER_SIZE : data_end]
        return json.loads(metadata_bytes.decode("utf-8"))

    def _parse_supported_devices(self, meta):
        if meta.get("compat_version", "1.0") != "1.0":
            devices = meta.get("new_supported_devices", [])
        else:
            devices = meta.get("supported_devices", [])
        if not isinstance(devices, list):
            return []
        return [d for d in devices if isinstance(d, str)]

    def _validate_str_field(self, value):
        if not isinstance(value, str):
            raise ExtractionError("Malformed fwtool metadata")
        return value

    def _strip_uimage_header(self, data):
        if data[:4] == UIMAGE_MAGIC and len(data) >= UIMAGE_HEADER_SIZE:
            payload_size = struct.unpack_from(">I", data, 12)[0]
            available_payload = len(data) - UIMAGE_HEADER_SIZE
            if payload_size > available_payload:
                return data
            return data[UIMAGE_HEADER_SIZE : UIMAGE_HEADER_SIZE + payload_size]
        return data

    def _format_size(self, size):
        if size < 1024 * 1024:
            return f"{size}B"
        return f"{size // (1024 * 1024)}MB"

    def _check_limits(self, decompressed, compressed):
        if (
            compressed > 0
            and (decompressed / compressed) > app_settings.MAX_DECOMPRESSED_RATIO
        ):
            raise DecompressionLimitExceeded(
                _("Compression ratio exceeds limit of {ratio}:1.").format(
                    ratio=app_settings.MAX_DECOMPRESSED_RATIO
                )
            )

    def _track_cumulative_decompressed_bytes(self, chunk_size):
        self._cumulative_decompressed_bytes += chunk_size
        if self._cumulative_decompressed_bytes > app_settings.MAX_DECOMPRESSED_BYTES:
            raise DecompressionLimitExceeded(
                _("Decompressed size exceeded hard limit of {size}.").format(
                    size=self._format_size(app_settings.MAX_DECOMPRESSED_BYTES)
                )
            )

    def _try_gzip(self, data):
        if data[:2] != b"\x1f\x8b":
            return None
        buf, total = bytearray(), 0
        dec = zlib.decompressobj(wbits=zlib.MAX_WBITS | 16)
        offset = 0
        pending = b""
        try:
            while not dec.eof:
                if not pending:
                    pending = data[offset : offset + _CHUNK_SIZE]
                    offset += len(pending)
                    if not pending:
                        # ran out of input before this member's own
                        # trailer was reached and verified
                        break
                chunk = dec.decompress(pending, _CHUNK_SIZE)
                pending = dec.unconsumed_tail
                if chunk:
                    buf.extend(chunk)
                    total += len(chunk)
                    self._track_cumulative_decompressed_bytes(len(chunk))
                    self._check_limits(total, offset)
        except DecompressionLimitExceeded:
            raise
        except Exception:
            # a genuine failure within this member: corrupt deflate
            # data, or a mismatched trailer CRC/size
            return None
        if not dec.eof:
            return None
        return bytes(buf) or None

    def _try_decompress(self, data, magic, make_decompressor):
        if magic is not None and data[: len(magic)] != magic:
            return None
        if not data:
            return None
        buf, total = bytearray(), 0
        try:
            dec = make_decompressor()
            offset = 0
            chunk_in = b""
            while not dec.eof and (offset < len(data) or not dec.needs_input):
                if dec.needs_input:
                    chunk_in = data[offset : offset + _CHUNK_SIZE]
                    offset += _CHUNK_SIZE
                chunk = dec.decompress(chunk_in, max_length=_CHUNK_SIZE)
                chunk_in = b""
                if chunk:
                    buf.extend(chunk)
                    total += len(chunk)
                    self._track_cumulative_decompressed_bytes(len(chunk))
                    self._check_limits(total, min(offset, len(data)))
                elif dec.needs_input and not chunk_in and offset >= len(data):
                    break
        except DecompressionLimitExceeded:
            raise
        except Exception:
            # Decompressors are used as probes; invalid formats are expected misses.
            return None
        return bytes(buf) or None

    def _decompressors(self):
        memlimit = app_settings.MAX_DECOMPRESSED_BYTES
        return [
            (b"\x1f\x8b", self._try_gzip),
            (
                b"\xfd7zXZ\x00",
                lambda d: self._try_decompress(
                    d,
                    b"\xfd7zXZ\x00",
                    lambda: lzma.LZMADecompressor(
                        format=lzma.FORMAT_XZ, memlimit=memlimit
                    ),
                ),
            ),
            (
                b"BZh",
                lambda d: self._try_decompress(
                    d, b"BZh", lambda: bz2.BZ2Decompressor()
                ),
            ),
            (
                b"\x04\x22\x4d\x18",
                lambda d: self._try_decompress(
                    d, b"\x04\x22\x4d\x18", lambda: lz4frame.LZ4FrameDecompressor()
                ),
            ),
        ]

    def _deep_scan_for_dtb(self, data, budget=None):
        if budget is None:
            budget = [app_settings.MAX_DEEP_SCAN_PROBES]
        if budget[0] <= 0:
            return None
        memlimit = app_settings.MAX_DECOMPRESSED_BYTES
        view = memoryview(data)

        def decompress_lzma(payload):
            return self._try_decompress(
                payload,
                None,
                lambda: lzma.LZMADecompressor(
                    format=lzma.FORMAT_ALONE, memlimit=memlimit
                ),
            )

        def iter_matches(signature, decompress_fn, rewind=0):
            offset = rewind
            while True:
                pos = data.find(signature, offset)
                if pos == -1:
                    return
                yield pos - rewind, decompress_fn
                offset = pos + 1

        matches = [
            iter_matches(magic, decompress_fn)
            for magic, decompress_fn in self._decompressors()
        ]
        # LZMA-alone streams start with a properties byte followed by these
        # dictionary-size values, so rewind one byte from each match.
        matches.extend(
            iter_matches(signature, decompress_lzma, rewind=1)
            for signature in (
                b"\x00\x00\x80\x00",
                b"\x00\x00\x40\x00",
                b"\x00\x00\x00\x01",
            )
        )
        # Probe in file order so a kernel near the front is tried first
        for pos, decompress_fn in merge(*matches, key=lambda match: match[0]):
            budget[0] -= 1
            try:
                decompressed = decompress_fn(view[pos:])
                if decompressed:
                    dtb = self._locate_dtb(decompressed, budget=budget)
                    if dtb is not None:
                        return dtb
            except DecompressionLimitExceeded:
                raise
            except Exception:
                # Deep scan probes arbitrary offsets, so failed candidates are normal
                pass
            if budget[0] <= 0:
                break
        return None

    def _iterate_dtb_candidates(self, data, start=0, budget=None):
        if budget is None:
            budget = [app_settings.MAX_DEEP_SCAN_PROBES]
        offset = start
        while True:
            pos = data.find(DTB_MAGIC, offset)
            if pos == -1 or pos + 8 > len(data) or budget[0] <= 0:
                return
            budget[0] -= 1
            total_size = struct.unpack_from(">I", data, pos + 4)[0]
            end = pos + total_size
            if DTB_MIN_SIZE < total_size < DTB_MAX_SIZE and end <= len(data):
                candidate = data[pos:end]
                try:
                    yield candidate, fdt.parse_dtb(candidate)
                except Exception:
                    # DTB magic may appear in invalid candidate data
                    pass
            offset = pos + 1

    def _dtb_from_fit(self, data, budget=None):
        for candidate, dt in self._iterate_dtb_candidates(data, start=4, budget=budget):
            try:
                root = dt.get_node("/")
                if any(p.name in ("model", "compatible") for p in root.props):
                    return candidate
            except Exception:
                pass
        return None

    def _locate_dtb(self, kernel_data, budget=None):
        if budget is None:
            budget = [app_settings.MAX_DEEP_SCAN_PROBES]
        fit_candidate = None
        for candidate, dt in self._iterate_dtb_candidates(kernel_data, budget=budget):
            try:
                root = dt.get_node("/")
                prop_names = {p.name for p in root.props}
                if "model" in prop_names or "compatible" in prop_names:
                    return candidate
                if fit_candidate is None:
                    try:
                        if dt.get_node("/images") is not None:
                            fit_candidate = candidate
                    except Exception:
                        # Not every valid DTB candidate is a FIT image
                        pass
            except Exception:
                pass
        if fit_candidate is not None:
            return self._dtb_from_fit(fit_candidate, budget=budget)
        return None

    def _prop_str(self, prop):
        if isinstance(prop, fdt.PropStrings):
            return prop.value
        if isinstance(prop, fdt.PropWords):
            data = struct.pack(f">{len(prop.data)}I", *prop.data)
        elif isinstance(prop, fdt.PropBytes):
            data = prop.data
        else:
            return None
        try:
            return data.split(b"\x00", 1)[0].decode("utf-8") or None
        except UnicodeDecodeError as e:
            raise ExtractionError("DTB model is not valid UTF-8") from e

    def _prop_strlist(self, value):
        if value is None:
            return []
        if isinstance(value, str):
            return [s for s in value.split("\x00") if s]
        if isinstance(value, (list, tuple)):
            return [str(s).rstrip("\x00") for s in value if s]
        if isinstance(value, (bytes, bytearray)):
            return [s for s in value.decode("utf-8", "replace").split("\x00") if s]
        return [str(value)]

    def _metadata_from_dtb(self, dtb_bytes):
        try:
            dt = fdt.parse_dtb(dtb_bytes)
        except Exception as e:
            raise ExtractionError(f"Failed to parse DTB: {e}") from e
        root = dt.get_node("/")
        model, compatible = None, []
        # model uses _prop_str(prop) (single string), compatible uses prop.data
        # (full list), don't swap these
        for prop in root.props:
            if prop.name == "model":
                model = self._prop_str(prop)
            elif prop.name == "compatible":
                compatible = self._prop_strlist(prop.data)
        return {
            "model": model,
            "compatible": compatible,
            "target": "",
            "version": "",
            "compat_version": "1.0",
            "source": "dtb",
        }

    def _extract_from_fwtool(self):
        meta = self._extract_fwtool_metadata()
        if meta is None:
            raise ExtractionError("No fwtool metadata found in image")
        if not isinstance(meta, dict):
            raise ExtractionError("Malformed fwtool metadata")
        version = meta.get("version", {})
        if not isinstance(version, dict):
            raise ExtractionError("Malformed fwtool metadata")
        return {
            "model": self._validate_str_field(version.get("board", "")),
            "compatible": self._parse_supported_devices(meta),
            "target": self._validate_str_field(version.get("target", "")),
            "version": self._validate_str_field(version.get("version", "")),
            "compat_version": self._validate_str_field(
                meta.get("compat_version", "1.0")
            ),
            "source": "fwtool",
        }

    def extract_from_image(self):
        self._validate_image_type()
        return self._extract_from_fwtool()

    def _read_kernel_bytes(self):
        return self._read_raw_data()

    def _read_kernel_from_tar(self):
        raw = self._read_kernel_bytes()
        decompressed = None
        for _magic, decompress_fn in self._decompressors():
            decompressed = decompress_fn(raw)
            if decompressed is not None:
                break
        tar_bytes = decompressed if decompressed is not None else raw
        try:
            # Keep decompression within the limits enforced above
            with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as tf:
                for member in tf:
                    name = member.name.lower()
                    if "kernel" in name or name.endswith(".bin"):
                        f = tf.extractfile(member)
                        if f:
                            data = f.read(app_settings.MAX_KERNEL_BYTES + 1)
                            if len(data) > app_settings.MAX_KERNEL_BYTES:
                                raise DecompressionLimitExceeded(
                                    _("Kernel data exceeds limit of {size}.").format(
                                        size=self._format_size(
                                            app_settings.MAX_KERNEL_BYTES
                                        )
                                    )
                                )
                            return data
        except tarfile.TarError:
            pass
        return None

    def _try_extract_dtb_from_kernel(self, kernel_data):
        memlimit = app_settings.MAX_DECOMPRESSED_BYTES
        stripped = self._strip_uimage_header(kernel_data)
        decompressed = None
        for _magic, decompress_fn in self._decompressors():
            decompressed = decompress_fn(stripped)
            if decompressed is not None:
                break
        if decompressed is None:
            decompressed = self._try_decompress(
                stripped,
                None,
                lambda: lzma.LZMADecompressor(
                    format=lzma.FORMAT_ALONE, memlimit=memlimit
                ),
            )
        if decompressed is None:
            decompressed = stripped
        budget = [app_settings.MAX_DEEP_SCAN_PROBES]
        dtb = self._locate_dtb(decompressed, budget=budget)
        if dtb is None:
            dtb = self._deep_scan_for_dtb(decompressed, budget=budget)
        return dtb

    def extract_from_dtb(self):
        kernel_data = None
        try:
            kernel_data = self._read_kernel_bytes()
        except DecompressionLimitExceeded:
            raise
        except OSError:
            pass
        if kernel_data is not None:
            dtb = self._try_extract_dtb_from_kernel(kernel_data)
            if dtb is not None:
                return self._metadata_from_dtb(dtb)
        tar_kernel = self._read_kernel_from_tar()
        if tar_kernel is not None:
            dtb = self._try_extract_dtb_from_kernel(tar_kernel)
            if dtb is not None:
                return self._metadata_from_dtb(dtb)
        raise UnsupportedImageError(_("No DTB found in image"))

    def extract(self):
        try:
            fwtool_result = self.extract_from_image()
        except (UnsupportedImageError, DecompressionLimitExceeded):
            raise
        except ExtractionError:
            return self.extract_from_dtb()
        # DTB overrides fwtool model with human-readable label; compatible is
        # backfilled only if missing
        fwtool_result["model_confirmed"] = False
        # model_confirmed tells the caller whether board is a DTB-verified
        # device-compatible label, or still just the raw fwtool identifier
        # e.g. tplink_archer-c6-v3 instead of "TP-Link Archer C6 v3")
        try:
            dtb_result = self.extract_from_dtb()
            if dtb_result.get("model"):
                fwtool_result["model"] = dtb_result["model"]
                fwtool_result["model_confirmed"] = True
            if not fwtool_result.get("compatible") and dtb_result.get("compatible"):
                fwtool_result["compatible"] = dtb_result["compatible"]
        except DecompressionLimitExceeded as exc:
            logger.warning(
                "Decompression limit exceeded during DTB enrichment for %s: %s. "
                "Keeping the fwtool result without DTB confirmation.",
                self.image_path,
                exc,
            )
        except ExtractionError:
            pass
        return fwtool_result

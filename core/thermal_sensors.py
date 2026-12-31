"""Fuente única de verdad para detección, óptica y decodificación de cámaras térmicas.

Soporta tres backends térmicos en RAPTOR:
  - ``dji_dirp``: R-JPEG propietarios DJI (M3T, M30T, H20T, M2EA, H30T) vía ``dji_irp``.
  - ``flir_rjpeg_native``: R-JPEG radiométricos FLIR APP1 (Zenmuse XT-R/XT2, Vue/Duo Pro R,
    Tau2, Boson) con ``RawThermalImage`` + constantes Planck embebidas.
  - ``radiometric_tiff``: GeoTIFF/TIFF térmicos pre-calibrados (``Float32``/``Float64`` °C
    o ``uint16`` centi-Kelvin / deci-Kelvin, p. ej. Workswell WIRIS, MicaSense Altum,
    Sentera 6X, exportaciones Pix4D/FLIR).

Rollback instantáneo al comportamiento legacy ``*_T.JPG`` mediante
``RAPTOR_THERMAL_NON_DIRP=0``.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from functools import lru_cache
import io
import json
import math
import os
from pathlib import Path
import re
import struct
import subprocess
from typing import Iterable, Optional
import uuid

from core.platform_utils import is_unc_path, resolve_exiftool_bin

THERMAL_SENSORS_VERSION = "1.0.0"

BACKEND_DJI_DIRP = "dji_dirp"
BACKEND_FLIR_RJPEG = "flir_rjpeg_native"
BACKEND_RADIOMETRIC_TIFF = "radiometric_tiff"
VALID_BACKENDS = (
    BACKEND_DJI_DIRP,
    BACKEND_FLIR_RJPEG,
    BACKEND_RADIOMETRIC_TIFF,
)

FLIR_REQUIRED_RADIOMETRIC_TAGS = (
    "RawThermalImageType",
    "PlanckR1",
    "PlanckR2",
    "PlanckB",
    "PlanckF",
    "PlanckO",
    "Emissivity",
    "ObjectDistance",
    "ReflectedApparentTemperature",
    "AtmosphericTemperature",
    "IRWindowTemperature",
    "IRWindowTransmission",
    "RelativeHumidity",
)

_OPTICAL_BAND_NAMES = frozenset(
    {
        "blue",
        "green",
        "red",
        "rededge",
        "red edge",
        "nir",
        "rgb",
        "redgreenblue",
        "panchromatic",
    }
)

_ODM_PROJECTIONS = frozenset(
    {
        "perspective",
        "fisheye",
        "fisheye_opencv",
        "brown",
        "dual",
        "equirectangular",
        "spherical",
    }
)

_NON_THERMAL_FAST_SUFFIXES = (
    "_V.JPG",
    "_V.JPEG",
    "_W.JPG",
    "_W.JPEG",
    "_Z.JPG",
    "_Z.JPEG",
    "_D.JPG",
    "_D.JPEG",
)

_PURE_THERMAL_KEYWORDS = (
    "flir",
    "wiris",
    "workswell",
    "boson",
    "tau",
    "zh20t",
    "h20t",
    "zh30t",
    "h30t",
    "zenmuse xt",
    "xt2",
    "xt-r",
    "thermo",
    "infiray",
)

_OPENSFM_SENSOR_DATA_PATHS = (
    "/code/SuperBuild/install/bin/opensfm/opensfm/data/sensor_data.json",
    "/code/SuperBuild/src/opensfm/opensfm/data/sensor_data.json",
)
_FALLBACK_SENSOR_DATA = {
    "dji zh20t": 7.68,
    "dji xt2": 10.88,
}

# Tipos TIFF: código -> tamaño en bytes por elemento.
_TIFF_TYPE_SIZES = {
    1: 1,  # BYTE
    2: 1,  # ASCII
    3: 2,  # SHORT
    4: 4,  # LONG
    5: 8,  # RATIONAL
    6: 1,  # SBYTE
    7: 1,  # UNDEFINED
    8: 2,  # SSHORT
    9: 4,  # SLONG
    10: 8,  # SRATIONAL
    11: 4,  # FLOAT
    12: 8,  # DOUBLE
    16: 8,  # LONG8 (BigTIFF)
    17: 8,  # SLONG8 (BigTIFF)
    18: 8,  # IFD8 (BigTIFF)
}

_SOF_MARKERS = frozenset(
    {
        0xC0,
        0xC1,
        0xC2,
        0xC3,
        0xC5,
        0xC6,
        0xC7,
        0xC9,
        0xCA,
        0xCB,
        0xCD,
        0xCE,
        0xCF,
    }
)


def non_dirp_enabled() -> bool:
    """True cuando está habilitado el soporte de cámaras térmicas no-DIRP."""
    return os.environ.get("RAPTOR_THERMAL_NON_DIRP", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


@dataclass(frozen=True)
class ThermalSensorProfile:
    """Perfil físico de un sensor térmico conocido."""

    name: str
    make_patterns: tuple[str, ...]
    model_patterns: tuple[str, ...]
    width: int
    height: int
    pixel_pitch_um: float
    default_focal_mm: Optional[float] = None
    backend_hint: Optional[str] = None


THERMAL_SENSOR_PROFILES: tuple[ThermalSensorProfile, ...] = (
    ThermalSensorProfile(
        name="dji_zenmuse_xt_336",
        make_patterns=("dji",),
        model_patterns=("flir", "xt", "xt-r", "xtr", "xt2", "zenmuse xt"),
        width=336,
        height=256,
        pixel_pitch_um=17.0,
        backend_hint=BACKEND_FLIR_RJPEG,
    ),
    ThermalSensorProfile(
        name="dji_zenmuse_xt_640",
        make_patterns=("dji",),
        model_patterns=("flir", "xt", "xt-r", "xtr", "xt2", "zenmuse xt"),
        width=640,
        height=512,
        pixel_pitch_um=17.0,
        backend_hint=BACKEND_FLIR_RJPEG,
    ),
    ThermalSensorProfile(
        name="flir_vue_tau2_336",
        make_patterns=("flir",),
        model_patterns=("vue", "duo", "tau", "flir", "xt"),
        width=336,
        height=256,
        pixel_pitch_um=17.0,
        backend_hint=BACKEND_FLIR_RJPEG,
    ),
    ThermalSensorProfile(
        name="flir_vue_tau2_640",
        make_patterns=("flir",),
        model_patterns=("vue", "duo", "tau", "flir", "xt"),
        width=640,
        height=512,
        pixel_pitch_um=17.0,
        backend_hint=BACKEND_FLIR_RJPEG,
    ),
    ThermalSensorProfile(
        name="flir_boson_320",
        make_patterns=("flir", "teledyne"),
        model_patterns=("boson", "hadron"),
        width=320,
        height=256,
        pixel_pitch_um=12.0,
        backend_hint=BACKEND_FLIR_RJPEG,
    ),
    ThermalSensorProfile(
        name="flir_boson_640",
        make_patterns=("flir", "teledyne"),
        model_patterns=("boson", "hadron"),
        width=640,
        height=512,
        pixel_pitch_um=12.0,
        backend_hint=BACKEND_FLIR_RJPEG,
    ),
    ThermalSensorProfile(
        name="dji_m3t_h20t_640",
        make_patterns=("dji",),
        model_patterns=(
            "m3t",
            "m30t",
            "zh20t",
            "h20t",
            "mavic2-enterprise-advanced",
            "m2ea",
        ),
        width=640,
        height=512,
        pixel_pitch_um=12.0,
        backend_hint=BACKEND_DJI_DIRP,
    ),
    ThermalSensorProfile(
        name="dji_h30t_1280",
        make_patterns=("dji",),
        model_patterns=("h30t", "zh30t"),
        width=1280,
        height=1024,
        pixel_pitch_um=12.0,
        backend_hint=BACKEND_DJI_DIRP,
    ),
    ThermalSensorProfile(
        name="workswell_wiris_640",
        make_patterns=("workswell", "wiris"),
        model_patterns=("wiris", "workswell"),
        width=640,
        height=512,
        pixel_pitch_um=17.0,
        backend_hint=BACKEND_RADIOMETRIC_TIFF,
    ),
    ThermalSensorProfile(
        name="workswell_wiris_336",
        make_patterns=("workswell", "wiris"),
        model_patterns=("wiris", "workswell"),
        width=336,
        height=256,
        pixel_pitch_um=17.0,
        backend_hint=BACKEND_RADIOMETRIC_TIFF,
    ),
    ThermalSensorProfile(
        name="micasense_altum_160",
        make_patterns=("micasense",),
        model_patterns=("altum",),
        width=160,
        height=120,
        pixel_pitch_um=12.0,
        backend_hint=BACKEND_RADIOMETRIC_TIFF,
    ),
    ThermalSensorProfile(
        name="micasense_altum_pt_320",
        make_patterns=("micasense",),
        model_patterns=("altum-pt", "altum pt"),
        width=320,
        height=256,
        pixel_pitch_um=12.0,
        backend_hint=BACKEND_RADIOMETRIC_TIFF,
    ),
    ThermalSensorProfile(
        name="sentera_6x_640",
        make_patterns=("sentera",),
        model_patterns=("6x", "21216"),
        width=640,
        height=512,
        pixel_pitch_um=12.0,
        backend_hint=BACKEND_RADIOMETRIC_TIFF,
    ),
)


def lookup_thermal_sensor_profile(
    make: Optional[str],
    model: Optional[str],
    width: Optional[int],
    height: Optional[int],
) -> Optional[ThermalSensorProfile]:
    """Busca un perfil térmico coincidente por ``(make, model, width, height)``."""
    if not width or not height:
        return None
    try:
        w = int(width)
        h = int(height)
    except (TypeError, ValueError):
        return None
    if w <= 0 or h <= 0:
        return None

    make_l = str(make or "").strip().lower()
    model_l = str(model or "").strip().lower()
    if not make_l or not model_l:
        return None

    for prof in THERMAL_SENSOR_PROFILES:
        if (prof.width, prof.height) != (w, h):
            continue
        if any(mp in make_l for mp in prof.make_patterns) and any(mdp in model_l for mdp in prof.model_patterns):
            return prof
    return None


@dataclass(frozen=True)
class ThermalInspection:
    """Resultado de la inspección binaria ligera de una imagen candidata."""

    is_thermal: bool
    backend_guess: Optional[str] = None
    width: Optional[int] = None
    height: Optional[int] = None
    has_flir_app1: bool = False
    band_name: Optional[str] = None
    make: Optional[str] = None
    model: Optional[str] = None
    bits_per_sample: Optional[int] = None
    sample_format: Optional[int] = None
    samples_per_pixel: Optional[int] = None


_RE_XMP_BAND_SEQ = re.compile(
    r"<(?:[\w-]+:)?BandName>\s*<rdf:(?:Seq|Bag)>\s*<rdf:li>\s*([^<]+?)\s*</rdf:li>",
    re.IGNORECASE | re.DOTALL,
)
_RE_XMP_BAND_ELEM = re.compile(
    r"<(?:[\w-]+:)?BandName>\s*([^<\s][^<]*?)\s*</(?:[\w-]+:)?BandName>",
    re.IGNORECASE,
)
_RE_XMP_BAND_ATTR = re.compile(
    r'(?:^|[\s<])(?:[\w-]+:)?BandName\s*=\s*["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_RE_XMP_IMGSRC_ELEM = re.compile(
    r"<(?:[\w-]+:)?ImageSource>\s*([^<\s][^<]*?)\s*</(?:[\w-]+:)?ImageSource>",
    re.IGNORECASE,
)
_RE_XMP_IMGSRC_ATTR = re.compile(
    r'(?:^|[\s<])(?:[\w-]+:)?ImageSource\s*=\s*["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_RE_XMP_MAKE_ATTR = re.compile(
    r'(?:^|[\s<])tiff:Make\s*=\s*["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_RE_XMP_MODEL_ATTR = re.compile(
    r'(?:^|[\s<])tiff:Model\s*=\s*["\']([^"\']+)["\']',
    re.IGNORECASE,
)
# Exact tags read by ODM photo.py:321 (`Camera:BandName`, `@Camera:BandName`, `FLIR:BandName` elem)
_RE_ODM_LWIR_ELEM = re.compile(
    r"<(?:Camera|FLIR):BandName>\s*(?:<rdf:(?:Seq|Bag)>\s*<rdf:li>\s*)?LWIR\s*(?:</rdf:li>\s*</rdf:(?:Seq|Bag)>\s*)?</(?:Camera|FLIR):BandName>",
    re.IGNORECASE | re.DOTALL,
)
_RE_ODM_LWIR_ATTR = re.compile(
    r'(?:^|[\s<])Camera:BandName\s*=\s*["\']\s*LWIR\s*["\']',
    re.IGNORECASE,
)


def _parse_xmp_bytes(xmp_bytes: bytes) -> dict[str, Optional[str]]:
    """Extrae BandName, ImageSource, Make/Model y compatibilidad LWIR de ODM desde XMP crudo."""
    if not xmp_bytes:
        return {
            "band_name": None,
            "image_source": None,
            "make": None,
            "model": None,
            "odm_lwir": None,
        }
    text = xmp_bytes.decode("utf-8", errors="ignore")
    band_val: Optional[str] = None
    for rx in (_RE_XMP_BAND_SEQ, _RE_XMP_BAND_ELEM, _RE_XMP_BAND_ATTR):
        m = rx.search(text)
        if m:
            band_val = " ".join(m.group(1).strip().lower().split())
            break

    img_src: Optional[str] = None
    for rx in (_RE_XMP_IMGSRC_ELEM, _RE_XMP_IMGSRC_ATTR):
        m = rx.search(text)
        if m:
            img_src = m.group(1).strip().lower()
            break

    m_make = _RE_XMP_MAKE_ATTR.search(text)
    m_model = _RE_XMP_MODEL_ATTR.search(text)
    odm_lwir = "1" if (_RE_ODM_LWIR_ELEM.search(text) or _RE_ODM_LWIR_ATTR.search(text)) else None
    return {
        "band_name": band_val,
        "image_source": img_src,
        "make": m_make.group(1).strip() if m_make else None,
        "model": m_model.group(1).strip() if m_model else None,
        "odm_lwir": odm_lwir,
    }


def _decode_tiff_ints(raw: bytes, endian: str, typ: int, count: int) -> list[int]:
    if count <= 0 or not raw:
        return []
    fmt_char = {1: "B", 3: "H", 4: "I", 6: "b", 8: "h", 9: "i", 16: "Q", 17: "q"}.get(typ)
    if not fmt_char:
        return []
    elem_sz = _TIFF_TYPE_SIZES[typ]
    avail = min(count, len(raw) // elem_sz)
    if avail <= 0:
        return []
    return list(struct.unpack(f"{endian}{avail}{fmt_char}", raw[: avail * elem_sz]))


def _parse_tiff_ifd0_stream(fp) -> Optional[dict]:
    """Lee IFD0 de un stream TIFF clásico (42) o BigTIFF (43) sin dependencias externas."""
    hdr = fp.read(16)
    if len(hdr) < 8:
        return None
    byte_order = hdr[:2]
    if byte_order == b"II":
        endian = "<"
    elif byte_order == b"MM":
        endian = ">"
    else:
        return None

    magic = struct.unpack(endian + "H", hdr[2:4])[0]
    if magic == 42:
        ifd_offset = struct.unpack(endian + "I", hdr[4:8])[0]
        is_big = False
    elif magic == 43:
        if len(hdr) < 16:
            return None
        off_sz, zero = struct.unpack(endian + "HH", hdr[4:8])
        if off_sz != 8 or zero != 0:
            return None
        ifd_offset = struct.unpack(endian + "Q", hdr[8:16])[0]
        is_big = True
    else:
        return None

    fp.seek(ifd_offset, os.SEEK_SET)
    if is_big:
        cnt_buf = fp.read(8)
        if len(cnt_buf) < 8:
            return None
        num_entries = struct.unpack(endian + "Q", cnt_buf)[0]
        entry_size = 20
        inline_max = 8
    else:
        cnt_buf = fp.read(2)
        if len(cnt_buf) < 2:
            return None
        num_entries = struct.unpack(endian + "H", cnt_buf)[0]
        entry_size = 12
        inline_max = 4

    num_entries = min(int(num_entries), 4096)
    table = fp.read(num_entries * entry_size)
    if len(table) < entry_size:
        return None
    actual_entries = len(table) // entry_size

    wanted_tags = {256, 257, 258, 271, 272, 277, 339, 700}
    out: dict = {
        "width": None,
        "height": None,
        "bits_per_sample": None,
        "bps_count": 0,
        "make": None,
        "model": None,
        "samples_per_pixel": None,
        "sample_format": None,
        "xmp": b"",
    }

    for i in range(actual_entries):
        chunk = table[i * entry_size : (i + 1) * entry_size]
        if is_big:
            tag, typ, count = struct.unpack(endian + "HHQ", chunk[:12])
            val_or_off = chunk[12:20]
        else:
            tag, typ, count = struct.unpack(endian + "HHI", chunk[:8])
            val_or_off = chunk[8:12]

        if tag not in wanted_tags:
            continue
        elem_sz = _TIFF_TYPE_SIZES.get(typ)
        if elem_sz is None or count <= 0:
            continue
        total_bytes = int(count) * elem_sz
        max_cap = 262144 if tag == 700 else 1024
        read_len = min(total_bytes, max_cap)
        if total_bytes <= inline_max:
            raw = val_or_off[:read_len]
        else:
            off = struct.unpack(endian + ("Q" if is_big else "I"), val_or_off)[0]
            try:
                fp.seek(off, os.SEEK_SET)
                raw = fp.read(read_len)
            except OSError:
                continue

        if tag == 256:
            vals = _decode_tiff_ints(raw, endian, typ, 1)
            if vals:
                out["width"] = vals[0]
        elif tag == 257:
            vals = _decode_tiff_ints(raw, endian, typ, 1)
            if vals:
                out["height"] = vals[0]
        elif tag == 258:
            vals = _decode_tiff_ints(raw, endian, typ, min(int(count), 16))
            if vals:
                out["bits_per_sample"] = vals[0]
                out["bps_count"] = int(count)
        elif tag == 271:
            out["make"] = raw.split(b"\x00", 1)[0].decode("utf-8", errors="ignore").strip()
        elif tag == 272:
            out["model"] = raw.split(b"\x00", 1)[0].decode("utf-8", errors="ignore").strip()
        elif tag == 277:
            vals = _decode_tiff_ints(raw, endian, typ, 1)
            if vals:
                out["samples_per_pixel"] = vals[0]
        elif tag == 339:
            vals = _decode_tiff_ints(raw, endian, typ, 1)
            if vals:
                out["sample_format"] = vals[0]
        elif tag == 700:
            out["xmp"] = raw

    if out["samples_per_pixel"] is None and out["bps_count"] > 0:
        out["samples_per_pixel"] = out["bps_count"]
    if out["sample_format"] is None and out["bits_per_sample"] is not None:
        out["sample_format"] = 1
    return out


def _scan_jpeg_stream(fp) -> dict:
    """Escanea marcadores JPEG (APP1 Exif/FLIR/XMP y SOF) deteniéndose antes de SOS."""
    info: dict = {
        "valid_jpeg": False,
        "has_flir_app1": False,
        "width": None,
        "height": None,
        "bits_per_sample": None,
        "samples_per_pixel": None,
        "make": None,
        "model": None,
        "band_name": None,
        "image_source": None,
        "odm_lwir": False,
    }
    if fp.read(2) != b"\xff\xd8":
        return info
    info["valid_jpeg"] = True

    while True:
        b = fp.read(1)
        if not b:
            break
        if b != b"\xff":
            continue
        while True:
            m_byte = fp.read(1)
            if not m_byte:
                return info
            if m_byte != b"\xff":
                break
        marker = m_byte[0]
        if marker in (0xD9, 0xDA):  # EOI o SOS
            break
        if marker == 0x00 or marker == 0x01 or (0xD0 <= marker <= 0xD8):
            continue

        len_buf = fp.read(2)
        if len(len_buf) < 2:
            break
        seg_len = struct.unpack(">H", len_buf)[0]
        if seg_len < 2:
            break
        payload_len = seg_len - 2

        if marker in _SOF_MARKERS:
            sof_hdr = fp.read(min(6, payload_len))
            rem = payload_len - len(sof_hdr)
            if rem > 0:
                fp.seek(rem, os.SEEK_CUR)
            if len(sof_hdr) >= 6 and info["width"] is None:
                prec, h, w, comps = struct.unpack(">BHHB", sof_hdr[:6])
                info["bits_per_sample"] = int(prec)
                info["height"] = int(h)
                info["width"] = int(w)
                info["samples_per_pixel"] = int(comps)
        elif marker == 0xE1:  # APP1
            payload = fp.read(payload_len)
            if len(payload) < payload_len:
                break
            if payload.startswith(b"FLIR\x00"):
                info["has_flir_app1"] = True
            elif payload.startswith(b"Exif\x00\x00") and len(payload) > 14:
                try:
                    ifd = _parse_tiff_ifd0_stream(io.BytesIO(payload[6:]))
                except Exception:
                    ifd = None
                if ifd:
                    if ifd.get("make") and not info["make"]:
                        info["make"] = ifd["make"]
                    if ifd.get("model") and not info["model"]:
                        info["model"] = ifd["model"]
            elif payload.startswith(b"http://ns.adobe.com/xap/1.0/\x00") or b"<x:xmpmeta" in payload:
                xmp_idx = payload.find(b"<x:xmpmeta")
                xmp_raw = payload[xmp_idx:] if xmp_idx >= 0 else payload
                parsed = _parse_xmp_bytes(xmp_raw)
                if parsed["band_name"] and not info["band_name"]:
                    info["band_name"] = parsed["band_name"]
                if parsed["image_source"] and not info["image_source"]:
                    info["image_source"] = parsed["image_source"]
                if parsed["make"] and not info["make"]:
                    info["make"] = parsed["make"]
                if parsed["model"] and not info["model"]:
                    info["model"] = parsed["model"]
                if parsed["odm_lwir"]:
                    info["odm_lwir"] = True
        else:
            fp.seek(payload_len, os.SEEK_CUR)

    return info


def has_odm_lwir_band_tag(path: str | Path) -> bool:
    """True si el archivo ya contiene XMP ``Camera:BandName`` o ``<FLIR:BandName>`` == ``LWIR``
    en un formato que ``opendm/photo.py::ODM_Photo`` reconoce directamente como térmico."""
    p = str(path)
    ext = os.path.splitext(p)[1].lower()
    try:
        with open(p, "rb") as fp:
            if ext in (".jpg", ".jpeg"):
                return bool(_scan_jpeg_stream(fp).get("odm_lwir"))
            if ext in (".tif", ".tiff"):
                ifd = _parse_tiff_ifd0_stream(fp)
                if ifd and ifd.get("xmp"):
                    return bool(_parse_xmp_bytes(ifd["xmp"]).get("odm_lwir"))
    except OSError:
        return False
    return False


def _is_known_thermal_make_model(
    make: Optional[str],
    model: Optional[str],
    width: Optional[int],
    height: Optional[int],
) -> bool:
    if lookup_thermal_sensor_profile(make, model, width, height) is not None:
        return True
    if not width or not height or width > 2048 or height > 2048:
        return False
    combined = f"{make or ''} {model or ''}".strip().lower()
    if not combined:
        return False
    return any(kw in combined for kw in _PURE_THERMAL_KEYWORDS)


def inspect_image_thermal(path: str | Path) -> ThermalInspection:
    """Inspecciona una imagen (JPEG o TIFF) y determina si es térmica y su backend probable.

    Nunca propaga errores de E/S o archivos truncados.
    """
    p_str = str(path)
    bname = os.path.basename(p_str)
    bname_u = bname.upper()
    stem_u, dot, ext_u = bname_u.rpartition(".")
    if not dot:
        return ThermalInspection(is_thermal=False)
    ext_u = "." + ext_u

    if bname_u.endswith(_NON_THERMAL_FAST_SUFFIXES) or "_MS_" in bname_u or stem_u.endswith("_MASK"):
        return ThermalInspection(is_thermal=False)

    is_t_jpg = bname_u.endswith(("_T.JPG", "_T.JPEG"))

    if ext_u in (".JPG", ".JPEG"):
        jinfo: dict = {}
        try:
            with open(p_str, "rb") as fp:
                jinfo = _scan_jpeg_stream(fp)
        except OSError:
            jinfo = {}

        has_flir = bool(jinfo.get("has_flir_app1"))
        band_name = jinfo.get("band_name")
        img_src = jinfo.get("image_source")
        w = jinfo.get("width")
        h = jinfo.get("height")
        make = jinfo.get("make")
        model = jinfo.get("model")
        bps = jinfo.get("bits_per_sample")
        spp = jinfo.get("samples_per_pixel")

        if band_name and band_name in _OPTICAL_BAND_NAMES and not has_flir and not is_t_jpg:
            return ThermalInspection(
                is_thermal=False,
                width=w,
                height=h,
                has_flir_app1=False,
                band_name=band_name,
                make=make,
                model=model,
                bits_per_sample=bps,
                samples_per_pixel=spp,
            )

        if has_flir:
            return ThermalInspection(
                is_thermal=True,
                backend_guess=BACKEND_FLIR_RJPEG,
                width=w,
                height=h,
                has_flir_app1=True,
                band_name=band_name,
                make=make,
                model=model,
                bits_per_sample=bps,
                samples_per_pixel=spp,
            )

        if is_t_jpg:
            return ThermalInspection(
                is_thermal=True,
                backend_guess=BACKEND_DJI_DIRP,
                width=w,
                height=h,
                has_flir_app1=False,
                band_name=band_name,
                make=make,
                model=model,
                bits_per_sample=bps,
                samples_per_pixel=spp,
            )

        prof = lookup_thermal_sensor_profile(make, model, w, h)
        make_l = str(make or "").strip().lower()
        is_flir_meta = (
            band_name == "lwir"
            or img_src == "infraredcamera"
            or (prof is not None and prof.backend_hint == BACKEND_FLIR_RJPEG)
            or (make_l in ("flir", "teledyne") and bool(w and h and max(w, h) <= 1280))
        )
        if is_flir_meta:
            return ThermalInspection(
                is_thermal=True,
                backend_guess=BACKEND_FLIR_RJPEG,
                width=w,
                height=h,
                has_flir_app1=False,
                band_name=band_name,
                make=make,
                model=model,
                bits_per_sample=bps,
                samples_per_pixel=spp,
            )

        return ThermalInspection(
            is_thermal=False,
            width=w,
            height=h,
            has_flir_app1=False,
            band_name=band_name,
            make=make,
            model=model,
            bits_per_sample=bps,
            samples_per_pixel=spp,
        )

    if ext_u in (".TIF", ".TIFF"):
        try:
            with open(p_str, "rb") as fp:
                ifd = _parse_tiff_ifd0_stream(fp)
        except OSError:
            ifd = None
        if not ifd:
            return ThermalInspection(is_thermal=False)

        w = ifd.get("width")
        h = ifd.get("height")
        bps = ifd.get("bits_per_sample")
        spp = ifd.get("samples_per_pixel")
        sfmt = ifd.get("sample_format")
        make = ifd.get("make")
        model = ifd.get("model")
        xmp_info = _parse_xmp_bytes(ifd.get("xmp") or b"")
        band_name = xmp_info.get("band_name")
        if not make and xmp_info.get("make"):
            make = xmp_info["make"]
        if not model and xmp_info.get("model"):
            model = xmp_info["model"]

        if band_name and band_name in _OPTICAL_BAND_NAMES:
            return ThermalInspection(
                is_thermal=False,
                width=w,
                height=h,
                band_name=band_name,
                make=make,
                model=model,
                bits_per_sample=bps,
                sample_format=sfmt,
                samples_per_pixel=spp,
            )

        is_therm_tif = bool(
            spp == 1
            and (
                band_name == "lwir"
                or (sfmt == 3 and w is not None and h is not None and 0 < w <= 2048 and 0 < h <= 2048)
                or (bps == 16 and _is_known_thermal_make_model(make, model, w, h))
            )
        )
        return ThermalInspection(
            is_thermal=is_therm_tif,
            backend_guess=BACKEND_RADIOMETRIC_TIFF if is_therm_tif else None,
            width=w,
            height=h,
            band_name=band_name,
            make=make,
            model=model,
            bits_per_sample=bps,
            sample_format=sfmt,
            samples_per_pixel=spp,
        )

    return ThermalInspection(is_thermal=False)


def is_thermal_image(path: str | Path) -> bool:
    """Clasifica si ``path`` es una imagen térmica con fast-path O(1) para sufijos DJI."""
    bname_u = os.path.basename(str(path)).upper()
    stem_u, dot, ext_u = bname_u.rpartition(".")
    if not dot:
        return False

    if bname_u.endswith(_NON_THERMAL_FAST_SUFFIXES) or "_MS_" in bname_u or stem_u.endswith("_MASK"):
        return False

    if bname_u.endswith("_T.JPG"):
        return True

    if not non_dirp_enabled():
        return False

    if bname_u.endswith("_T.JPEG"):
        return True

    if ("." + ext_u) not in (".JPG", ".JPEG", ".TIF", ".TIFF"):
        return False

    return inspect_image_thermal(path).is_thermal


def _to_finite_float(val) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f if math.isfinite(f) else None
    s = str(val).strip()
    if not s:
        return None
    parts = s.split()
    try:
        f = float(parts[0])
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _validate_flir_planck_sample(sample_paths: list[str]) -> None:
    """Valida con 1 llamada ``exiftool -j -n`` que existan ``RawThermalImage`` y constantes Planck."""
    exiftool_bin = resolve_exiftool_bin()
    if not sample_paths or not exiftool_bin:
        return
    tag_args = [f"-{t}" for t in FLIR_REQUIRED_RADIOMETRIC_TAGS] + ["-RawThermalImage"]
    r = subprocess.run(
        [exiftool_bin, "-charset", "filename=UTF8", "-j", "-n", *tag_args, "-@", "-"],
        input="\n".join(sample_paths),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    if r.returncode != 0:
        raise ValueError(
            f"JPEG FLIR sin radiometría completa (RawThermalImage/Planck*): exiftool falló ({r.stderr.strip()[:240]})"
        )
    try:
        items = json.loads(r.stdout)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"JPEG FLIR sin radiometría completa (RawThermalImage/Planck*): JSON inválido ({exc})"
        ) from exc

    if not isinstance(items, list) or len(items) != len(sample_paths):
        raise ValueError(
            "JPEG FLIR sin radiometría completa (RawThermalImage/Planck*): respuesta incompleta de exiftool"
        )

    for item in items:
        fname = os.path.basename(str(item.get("SourceFile") or ""))
        missing: list[str] = []
        if not item.get("RawThermalImage"):
            missing.append("RawThermalImage")
        raw_type = str(item.get("RawThermalImageType") or "").strip()
        if not raw_type:
            missing.append("RawThermalImageType")
        for num_tag in FLIR_REQUIRED_RADIOMETRIC_TAGS:
            if num_tag == "RawThermalImageType":
                continue
            fval = _to_finite_float(item.get(num_tag))
            if fval is None:
                missing.append(num_tag)
        if missing:
            raise ValueError(
                f"JPEG FLIR sin radiometría completa (RawThermalImage/Planck*) en {fname}: faltan {', '.join(missing)}"
            )


def detect_thermal_backend(
    paths: Iterable[str | Path],
    *,
    override: Optional[str] = None,
    probe_exiftool: bool = True,
) -> str:
    """Detecta el backend térmico único de ``paths`` y rechaza mezclas o FLIR sin Planck."""
    path_list = [str(p) for p in paths]
    eff_override = override if override is not None else os.environ.get("THERMAL_BACKEND", "")
    eff_override = str(eff_override or "").strip().lower()
    if eff_override and eff_override != "auto":
        if eff_override not in VALID_BACKENDS:
            raise ValueError(f"Backend térmico desconocido: {eff_override!r} (válidos: {', '.join(VALID_BACKENDS)})")
        if eff_override == BACKEND_FLIR_RJPEG and probe_exiftool and path_list:
            _validate_flir_planck_sample(path_list[:5])
        return eff_override

    if not non_dirp_enabled():
        return BACKEND_DJI_DIRP

    if not path_list:
        raise ValueError("No se encontraron imágenes térmicas para detectar backend.")

    backends_found: set[str] = set()
    flir_candidates: list[str] = []

    for p in path_list:
        insp = inspect_image_thermal(p)
        if insp.is_thermal and insp.backend_guess:
            backends_found.add(insp.backend_guess)
            if insp.backend_guess == BACKEND_FLIR_RJPEG:
                flir_candidates.append(p)
        else:
            ext_l = os.path.splitext(p)[1].lower()
            if ext_l in (".tif", ".tiff"):
                backends_found.add(BACKEND_RADIOMETRIC_TIFF)
            elif ext_l in (".jpg", ".jpeg") and insp.has_flir_app1:
                backends_found.add(BACKEND_FLIR_RJPEG)
                flir_candidates.append(p)

    if not backends_found:
        raise ValueError("No se detectó ningún backend térmico válido en los archivos proporcionados.")

    if len(backends_found) > 1:
        raise ValueError(f"Se detectaron backends térmicos mezclados: {', '.join(sorted(backends_found))}")

    backend = next(iter(backends_found))
    if backend == BACKEND_FLIR_RJPEG and probe_exiftool:
        sample = flir_candidates[:5] if flir_candidates else path_list[:5]
        _validate_flir_planck_sample(sample)

    return backend


def _mm_per_exif_unit(unit_val: Optional[float]) -> Optional[float]:
    if unit_val is None:
        return None
    u = int(round(unit_val))
    if u == 2:
        return 25.4
    if u == 3:
        return 10.0
    if u == 4:
        return 1.0
    if u == 5:
        return 0.001
    return None


def compute_thermal_focal_ratio(
    exif: dict,
    width: int,
    height: int,
) -> tuple[Optional[float], str, Optional[ThermalSensorProfile]]:
    """Resuelve ``focal_ratio = f / sensor_width`` físico en el rango válido ``[0.35, 6.0]``."""
    w = int(width or 0)
    h = int(height or 0)
    profile = lookup_thermal_sensor_profile(exif.get("Make"), exif.get("Model"), w, h)
    if w <= 0 or h <= 0:
        return None, "invalid_dims", profile

    def _valid(r: Optional[float]) -> bool:
        return r is not None and math.isfinite(r) and 0.35 <= r <= 6.0

    # (1) FocalLengthIn35mmFormat / FocalLengthIn35mmFilm
    f35 = _to_finite_float(exif.get("FocalLengthIn35mmFormat"))
    if f35 is None:
        f35 = _to_finite_float(exif.get("FocalLengthIn35mmFilm"))
    if f35 is not None and f35 > 0:
        r1 = f35 / 36.0
        if _valid(r1):
            return float(r1), "exif_focal_35mm", profile

    focal_mm = _to_finite_float(exif.get("FocalLength"))

    # (2) FocalLength + FocalPlaneXResolution + FocalPlaneResolutionUnit
    fp_x = _to_finite_float(exif.get("FocalPlaneXResolution"))
    fp_unit = _to_finite_float(exif.get("FocalPlaneResolutionUnit"))
    mm_per_u = _mm_per_exif_unit(fp_unit)
    if focal_mm is not None and focal_mm > 0 and fp_x is not None and fp_x > 0 and mm_per_u is not None:
        sensor_w_mm = w * (1.0 / fp_x) * mm_per_u
        if sensor_w_mm > 0:
            r2 = focal_mm / sensor_w_mm
            if _valid(r2):
                return float(r2), "exif_focal_plane", profile

    # (3) FocalLength (o profile.default_focal_mm) + perfil de sensor térmico
    eff_focal_mm = (
        focal_mm
        if (focal_mm is not None and focal_mm > 0)
        else (profile.default_focal_mm if profile is not None else None)
    )
    if eff_focal_mm is not None and eff_focal_mm > 0 and profile is not None and profile.pixel_pitch_um > 0:
        sensor_w_mm = w * profile.pixel_pitch_um / 1000.0
        if sensor_w_mm > 0:
            r3 = eff_focal_mm / sensor_w_mm
            if _valid(r3):
                return float(r3), f"sensor_profile:{profile.name}", profile

    # (4) CalibratedFocalLength / max(width, height)
    cal_f = _to_finite_float(exif.get("CalibratedFocalLength"))
    max_dim = float(max(w, h))
    if cal_f is not None and cal_f > 0 and max_dim > 0:
        r4 = cal_f / max_dim
        if _valid(r4):
            return float(r4), "calibrated_focal_px", profile

    return None, "unresolved", profile


@lru_cache(maxsize=1)
def _load_opensfm_sensor_data() -> dict[str, float]:
    merged = dict(_FALLBACK_SENSOR_DATA)
    candidates: list[str] = []
    odm_dir = os.environ.get("RAPTOR_ODM_DIR", "").strip()
    if odm_dir and not is_unc_path(odm_dir):
        candidates.extend(
            [
                os.path.join(odm_dir, "SuperBuild", "install", "bin", "opensfm", "opensfm", "data", "sensor_data.json"),
                os.path.join(odm_dir, "SuperBuild", "src", "opensfm", "opensfm", "data", "sensor_data.json"),
            ]
        )
    candidates.extend(_OPENSFM_SENSOR_DATA_PATHS)
    for candidate in candidates:
        if os.path.isfile(candidate):
            try:
                with open(candidate, encoding="utf-8") as fh:
                    raw = json.load(fh)
                if isinstance(raw, dict):
                    for k, v in raw.items():
                        fv = _to_finite_float(v)
                        if fv is not None and fv > 0:
                            merged[str(k).lower()] = fv
                break
            except (OSError, json.JSONDecodeError, TypeError, ValueError):
                continue
    return merged


def predict_odm_camera_id(
    exif: dict,
    width: int,
    height: int,
    *,
    sensor_data: Optional[dict] = None,
) -> Optional[str]:
    """Replica exactamente ``opendm/photo.py::extract_focal`` + ``camera_id`` (sin prefijo ``v2 ``)."""
    try:
        w = int(width)
        h = int(height)
    except (TypeError, ValueError):
        return None
    if w <= 0 or h <= 0:
        return None

    make = str(exif.get("Make") or "").strip()
    model = str(exif.get("Model") or "").strip()

    model_for_sensor = model
    if make and make != "unknown":
        model_for_sensor = model_for_sensor.replace(make, "")
    sensor_string = f"{make.strip()} {model_for_sensor.strip()}".strip().lower()

    sensor_w: Optional[float] = None
    fp_unit = _to_finite_float(exif.get("FocalPlaneResolutionUnit"))
    fp_x = _to_finite_float(exif.get("FocalPlaneXResolution"))
    if fp_unit is not None and fp_x is not None:
        mm_per_u = _mm_per_exif_unit(fp_unit)
        if mm_per_u is not None:
            px_per_u = fp_x
            if px_per_u <= 0:
                fp_y = _to_finite_float(exif.get("FocalPlaneYResolution"))
                if fp_y is not None:
                    px_per_u = fp_y
            if px_per_u > 0:
                sensor_w = w * (1.0 / px_per_u) * mm_per_u

    f35 = _to_finite_float(exif.get("FocalLengthIn35mmFormat"))
    if f35 is None:
        f35 = _to_finite_float(exif.get("FocalLengthIn35mmFilm"))

    focal = _to_finite_float(exif.get("FocalLength"))
    if focal is None:
        lens = exif.get("Lens") or exif.get("@aux:Lens") or exif.get("XMP:Lens")
        if lens:
            m_lens = re.search(r"([\d\.]+)mm", str(lens))
            if m_lens:
                focal = _to_finite_float(m_lens.group(1))

    if f35 is not None and f35 > 0:
        odm_focal_ratio = f35 / 36.0
    else:
        if not sensor_w:
            if sensor_data is not None:
                sdata = {str(k).lower(): float(v) for k, v in sensor_data.items() if _to_finite_float(v)}
            else:
                sdata = _load_opensfm_sensor_data()
            sensor_w = sdata.get(sensor_string)
        if sensor_w and focal:
            odm_focal_ratio = focal / sensor_w
        else:
            odm_focal_ratio = 0.85

    raw_proj = (
        exif.get("XMP:ModelType")
        or exif.get("Camera:ModelType")
        or exif.get("@Camera:ModelType")
        or exif.get("ModelType")
    )
    proj = "brown"
    if raw_proj is not None:
        cand = str(raw_proj).strip().lower()
        if cand == "fisheye":
            cand = "fisheye_opencv"
        if cand in _ODM_PROJECTIONS:
            proj = cand

    cam_id = f"{make.strip()} {model.strip()} {int(w)} {int(h)} {proj} {str(float(odm_focal_ratio))[:6]}".lower()
    if len(cam_id.split(" ")) < 6:
        return None
    return cam_id


def is_low_res_thermal_sensor(width: int, height: int) -> bool:
    """True para sensores térmicos de baja resolución (<=400 px lado mayor o <=120 kpx)."""
    w = int(width or 0)
    h = int(height or 0)
    if w <= 0 or h <= 0:
        return False
    return (max(w, h) <= 400) or (w * h <= 120_000)


def compute_natural_gsd_cm(
    width: int,
    height: int,
    focal_ratio: Optional[float],
    median_relative_alt_m: Optional[float],
) -> Optional[float]:
    """Calcula el GSD físico natural en cm/px a partir de altura relativa y ``focal_ratio``."""
    w = int(width or 0)
    h = int(height or 0)
    max_dim = max(w, h)
    if (
        max_dim <= 0
        or focal_ratio is None
        or focal_ratio <= 0
        or median_relative_alt_m is None
        or median_relative_alt_m <= 0
    ):
        return None
    return round((float(median_relative_alt_m) / (float(focal_ratio) * float(max_dim))) * 100.0, 1)


def estimate_thermal_odm_overrides(
    width: int,
    height: int,
    focal_ratio: Optional[float],
    median_relative_alt_m: Optional[float],
    *,
    backend: str,
    preset_res_cm: float = 4.0,
    preset_feature_quality: str = "high",
    preset_matcher_neighbors: int = 8,
) -> dict:
    """Calcula overrides recomendados para ODM en sensores térmicos no-DIRP de baja resolución."""
    _ = preset_feature_quality
    if backend == BACKEND_DJI_DIRP:
        return {}

    if not is_low_res_thermal_sensor(width, height):
        return {}

    overrides: dict = {
        "feature_quality": "ultra",
        "matcher_neighbors": max(int(preset_matcher_neighbors), 16),
    }
    natural_gsd_cm = compute_natural_gsd_cm(width, height, focal_ratio, median_relative_alt_m)
    if natural_gsd_cm is not None and natural_gsd_cm > float(preset_res_cm):
        overrides["orthophoto_resolution_cm"] = natural_gsd_cm
    return overrides


def sensor_vals_to_temp(
    raw,
    *,
    Emissivity: float = 1.0,
    ObjectDistance: float = 1.0,
    AtmosphericTemperature: float = 20.0,
    ReflectedApparentTemperature: float = 20.0,
    IRWindowTemperature: float = 20.0,
    IRWindowTransmission: float = 1.0,
    RelativeHumidity: float = 50.0,
    PlanckR1: float = 21106.77,
    PlanckB: float = 1501.0,
    PlanckF: float = 1.0,
    PlanckO: float = -7340.0,
    PlanckR2: float = 0.012545258,
):
    """Fórmula Planck + transmisión atmosférica idéntica a ``opendm/thermal_tools/thermal_utils.py``."""
    import numpy as np

    ata1 = 0.006569
    ata2 = 0.01262
    atb1 = -0.002276
    atb2 = -0.00667
    atx = 1.9

    emiss_wind = 1.0 - IRWindowTransmission
    refl_wind = 0.0

    h2o = (RelativeHumidity / 100.0) * math.exp(
        1.5587
        + 0.06939 * AtmosphericTemperature
        - 0.00027816 * (AtmosphericTemperature**2)
        + 0.00000068455 * (AtmosphericTemperature**3)
    )
    half_dist_sqrt = math.sqrt(max(0.0, ObjectDistance) / 2.0)
    tau1 = atx * math.exp(-half_dist_sqrt * (ata1 + atb1 * math.sqrt(max(0.0, h2o)))) + (1.0 - atx) * math.exp(
        -half_dist_sqrt * (ata2 + atb2 * math.sqrt(max(0.0, h2o)))
    )
    tau2 = tau1

    raw_refl1 = (
        PlanckR1 / (PlanckR2 * (math.exp(PlanckB / (ReflectedApparentTemperature + 273.15)) - PlanckF)) - PlanckO
    )
    raw_refl1_attn = (1.0 - Emissivity) / Emissivity * raw_refl1

    raw_atm1 = PlanckR1 / (PlanckR2 * (math.exp(PlanckB / (AtmosphericTemperature + 273.15)) - PlanckF)) - PlanckO
    raw_atm1_attn = (1.0 - tau1) / Emissivity / tau1 * raw_atm1

    raw_wind = PlanckR1 / (PlanckR2 * (math.exp(PlanckB / (IRWindowTemperature + 273.15)) - PlanckF)) - PlanckO
    raw_wind_attn = emiss_wind / Emissivity / tau1 / IRWindowTransmission * raw_wind

    raw_refl2 = raw_refl1
    raw_refl2_attn = refl_wind / Emissivity / tau1 / IRWindowTransmission * raw_refl2

    raw_atm2 = raw_atm1
    raw_atm2_attn = (1.0 - tau2) / Emissivity / tau1 / IRWindowTransmission / tau2 * raw_atm2

    raw_arr = np.asarray(raw, dtype=np.float64)
    raw_obj = (
        raw_arr / Emissivity / tau1 / IRWindowTransmission / tau2
        - raw_atm1_attn
        - raw_atm2_attn
        - raw_wind_attn
        - raw_refl1_attn
        - raw_refl2_attn
    )
    with np.errstate(divide="ignore", invalid="ignore"):
        denom = PlanckR2 * (raw_obj + PlanckO)
        val_to_log = np.where(denom != 0.0, PlanckR1 / denom + PlanckF, np.nan)
        valid = np.isfinite(val_to_log) & (val_to_log > 0.0)
        if not np.any(valid):
            raise ValueError("Radiometría FLIR inválida: argumento logarítmico <= 0 en ecuación de Planck.")
        log_val = np.where(valid, np.log(val_to_log), np.nan)
        temp_c = np.where(valid & (log_val != 0.0), PlanckB / log_val - 273.15, np.nan)
    return np.asarray(temp_c, dtype=np.float32)


def _decode_raw_thermal_bytes(
    image_bytes: bytes,
    raw_type: str,
    width: Optional[int],
    height: Optional[int],
    byte_order: Optional[str],
    raw_median: Optional[float],
):
    import numpy as np

    arr = None
    is_png = image_bytes.startswith(b"\x89PNG\r\n\x1a\n") or raw_type.upper() == "PNG"
    is_tiff = image_bytes[:4] in (b"II*\x00", b"MM\x00*") or raw_type.upper() == "TIFF"

    if is_tiff or is_png:
        try:
            from osgeo import gdal

            gdal.UseExceptions()
            vsi_path = f"/vsimem/raptor_flir_{uuid.uuid4().hex}.img"
            gdal.FileFromMemBuffer(vsi_path, image_bytes)
            try:
                ds = gdal.Open(vsi_path)
                if ds is not None:
                    arr = ds.GetRasterBand(1).ReadAsArray()
                    ds = None
            finally:
                try:
                    gdal.Unlink(vsi_path)
                except Exception:
                    pass
        except ImportError:
            pass

        if arr is None:
            try:
                from PIL import Image

                with Image.open(io.BytesIO(image_bytes)) as im:
                    arr = np.asarray(im)
            except ImportError:
                pass

    if arr is None:
        if not width or not height or width <= 0 or height <= 0:
            raise ValueError("No se pudo decodificar RawThermalImage (dimensiones desconocidas).")
        expected = int(width) * int(height) * 2
        if len(image_bytes) < expected:
            raise ValueError(
                f"RawThermalImage truncado: {len(image_bytes)} bytes < {expected} esperados ({width}x{height})."
            )
        dt = ">u2" if str(byte_order or "").upper() in ("MM", "BIG", "BIG-ENDIAN") else "<u2"
        arr = np.frombuffer(image_bytes[:expected], dtype=dt).reshape((int(height), int(width)))

    if arr.ndim == 3:
        arr = arr[:, :, 0]
    arr = np.asarray(arr)

    # Las cámaras FLIR con RawThermalImageType=PNG escriben uint16 little-endian dentro
    # de IDAT (PNG es big-endian, así que los decodificadores estándar invierten los bytes).
    if is_png and arr.dtype == np.uint16:
        if raw_median is not None and raw_median > 0:
            med_orig = float(np.median(arr))
            swapped = arr.byteswap()
            med_swap = float(np.median(swapped))
            if abs(med_swap - raw_median) * 4.0 < abs(med_orig - raw_median):
                arr = swapped
        elif raw_type.strip().upper() == "PNG":
            arr = arr.byteswap()

    return arr


def extract_flir_temperature_c(path: str | Path):
    """Extrae la matriz ``Float32 °C`` de un R-JPEG FLIR usando ``exiftool`` + Planck."""
    p_str = str(path)
    if not os.path.isfile(p_str):
        raise FileNotFoundError(f"No existe la imagen térmica FLIR: {p_str}")

    exiftool_bin = resolve_exiftool_bin() or "exiftool"
    cmd = [
        exiftool_bin,
        "-charset",
        "filename=UTF8",
        "-b",
        "-n",
        "-j",
        "-RawThermalImage",
        "-RawThermalImageType",
        "-RawThermalImageWidth",
        "-RawThermalImageHeight",
        "-ExifByteOrder",
        "-RawValueMedian",
        "-PlanckR1",
        "-PlanckR2",
        "-PlanckB",
        "-PlanckF",
        "-PlanckO",
        "-Emissivity",
        "-ObjectDistance",
        "-ReflectedApparentTemperature",
        "-AtmosphericTemperature",
        "-IRWindowTemperature",
        "-IRWindowTransmission",
        "-RelativeHumidity",
        p_str,
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=30)
    if r.returncode != 0:
        raise RuntimeError(f"exiftool falló extrayendo RawThermalImage de {p_str}: {r.stderr.strip()[:240]}")

    items = json.loads(r.stdout)
    if not isinstance(items, list) or not items:
        raise ValueError(f"exiftool no devolvió metadatos para {p_str}")
    j = items[0]

    missing = [
        t
        for t in FLIR_REQUIRED_RADIOMETRIC_TAGS
        if ((not str(j.get(t) or "").strip()) if t == "RawThermalImageType" else (_to_finite_float(j.get(t)) is None))
    ]
    raw_b64 = j.get("RawThermalImage")
    if not raw_b64 or not isinstance(raw_b64, str):
        missing.insert(0, "RawThermalImage")
    if missing:
        raise ValueError(
            f"JPEG FLIR sin radiometría completa (RawThermalImage/Planck*) en {os.path.basename(p_str)}: "
            f"faltan {', '.join(missing)}"
        )

    b64_payload = raw_b64[7:] if raw_b64.startswith("base64:") else raw_b64
    image_bytes = base64.b64decode(b64_payload)

    w_raw = _to_finite_float(j.get("RawThermalImageWidth"))
    h_raw = _to_finite_float(j.get("RawThermalImageHeight"))
    raw_arr = _decode_raw_thermal_bytes(
        image_bytes,
        str(j.get("RawThermalImageType") or ""),
        int(w_raw) if w_raw else None,
        int(h_raw) if h_raw else None,
        j.get("ExifByteOrder"),
        _to_finite_float(j.get("RawValueMedian")),
    )

    # En Image::ExifTool::FLIR, ValueConv (-n) normaliza RelativeHumidity a fracción <= 2.0 (ej. 0.5 para 50 %).
    rh = float(_to_finite_float(j["RelativeHumidity"]))
    if 0.0 < rh <= 2.0:
        rh *= 100.0

    return sensor_vals_to_temp(
        raw_arr,
        Emissivity=float(_to_finite_float(j["Emissivity"])),
        ObjectDistance=float(_to_finite_float(j["ObjectDistance"])),
        AtmosphericTemperature=float(_to_finite_float(j["AtmosphericTemperature"])),
        ReflectedApparentTemperature=float(_to_finite_float(j["ReflectedApparentTemperature"])),
        IRWindowTemperature=float(_to_finite_float(j["IRWindowTemperature"])),
        IRWindowTransmission=float(_to_finite_float(j["IRWindowTransmission"])),
        RelativeHumidity=rh,
        PlanckR1=float(_to_finite_float(j["PlanckR1"])),
        PlanckB=float(_to_finite_float(j["PlanckB"])),
        PlanckF=float(_to_finite_float(j["PlanckF"])),
        PlanckO=float(_to_finite_float(j["PlanckO"])),
        PlanckR2=float(_to_finite_float(j["PlanckR2"])),
    )

"""Elekta XVI (CBCT) files: read, pair with the reference CT, check, export.

XVI keeps its CBCT data outside DICOM, in a folder per patient:
  IMAGES/img_<TreatmentUID>/                 *.his projections (raw detector images; not reconstructed here)
  IMAGES/img_<TreatmentUID>/Reconstruction/  <ScanUID>.SCAN  reconstructed volume (AVS field, maybe NKI compressed)
                                             <ScanUID>.INI / .INI.XVI  text: ReferenceUID, registration, approvals
  CT_SET/<ReferenceUID>/                     the reference CT as XVI uses it: *.REFSCAN (volume), *.DELINEATION
                                             (structures copied from the planning system), DICOM slices
Volumes are AVS "field" files: a text header ending in two form feeds (0x0c 0x0c), then the data (big-endian
or NKI compressed int16), then the coordinates (uniform: min/max per axis; rectilinear: every grid line), in cm.

Grey values of a .SCAN are NOT Hounsfield units. Nothing here converts them: an export keeps the raw values.

Geometry (checked on every export, never assumed): the INI gives OnlineToRefTransformUnMatched (the CBCT as
scanned, couch position as it was) and OnlineToRefTransformCorrection (after the clinical match), 4x4 in cm,
row-vector convention (p_ref = p_online * M); axis i of the .SCAN file (dim1) is the online x axis. Checks:
  * REFSCAN grid lines vs the DICOM CT: is the XVI reference frame the CT's DICOM frame (in cm)? Its grey values
    vs HU give the value scale (on the test data REFSCAN = HU + 1024).
  * axis order: edges (gradient magnitude) of CBCT and CT must correlate clearly better with the matrix's axis
    order than with any of the 47 other orders / flips (once per CT).
  * position: the stated position must beat the same scan moved 2 cm along each axis. As scanned, a patient can
    lie off by the set-up error; then the clinical match must pass instead.
The clinical match is meant for patient set-up near the target and may include couch corrections: it is
reported and can be applied, but it is not a global rigid registration.

The NKI decompression follows the published algorithm of the NKI/AVL (modes 1-4: 7-bit and 15-bit
differences, 16-bit literals, run lengths, 4-bit runs; CRC check in modes 2 and 4). A small C version is built
on first use (gcc) and cached; without a compiler a pure-Python version is used (slow).
"""
import configparser
import ctypes
import hashlib
import os
import re
import subprocess
import sys

import numpy as np

from . import uids as U

VOLUME_EXT = (".SCAN", ".REFSCAN")
TEXT_EXT = (".INI", ".INI.XVI", ".XML")
DTYPES = {"xdr_integer": ">i4", "xdr_int": ">i4", "xdr_short": ">i2", "xdr_real": ">f4", "xdr_float": ">f4",
          "xdr_byte": "u1", "byte": "u1"}

# identifying keys in XVI text files (INI keys, XML tags). Values are never shown, only counted.
ID_KEYS = re.compile(r"^(PatientID|FirstName|LastName|MiddleName|DOB|BirthDate|PatientName|TitleBarString|"
                     r"StatusLineText|AcquisitionDate|ReconstructionDate|DateTime|\w*ApprovalDate|\w*ApprovalBy|"
                     r"\w*Directory|ID)$", re.I)
PLACEHOLDER = re.compile(r"^(|anonymi[sz]ed|patient|anon\w*|0+|[?.\-\s]*|20200101.*|01\.01\.2020)$", re.I)


class XviError(Exception):
    pass


# ------------------------------------------------------------------------------------------- AVS field files
def read_header(path):
    """(header dict, data offset). Raises XviError if there is no AVS header."""
    with open(path, "rb") as f:
        b = f.read(65536)
    i = b.find(b"\x0c\x0c")
    if i < 0 or not b.startswith(b"#"):
        raise XviError("not an AVS field file (no header)")
    h = {}
    for line in b[:i].decode("latin1").splitlines():
        if "=" in line and not line.startswith("# "):
            k, _, v = line.partition("=")
            h[k.strip()] = v.strip()
    return h, i + 2


def _layout(h):
    ndim = int(h.get("ndim", 0))
    dims = [int(h[f"dim{k}"]) for k in range(1, ndim + 1)]
    n = int(np.prod(dims)) * int(h.get("veclen", 1) or 1)
    coord_bytes = (4 * sum(dims)) if h.get("field") == "rectilinear" else 8 * ndim
    return dims, n, coord_bytes


def check_volume(path):
    """Is the file complete? -> dict(ok, problem, dims, data, compressed). Reads only the header (and, for
    compressed files, the 20-byte NKI header)."""
    try:
        h, off = read_header(path)
        dims, n, coord_bytes = _layout(h)
    except (XviError, KeyError, ValueError, OSError) as e:
        return {"ok": False, "problem": f"unreadable header ({e})", "dims": None}
    size = os.path.getsize(path)
    out = {"dims": dims, "data": h.get("data"), "field": h.get("field"),
           "compressed": int(h.get("nki_compression", 0) or 0), "ok": True, "problem": ""}
    if out["compressed"]:
        with open(path, "rb") as f:
            f.seek(off)
            nk = f.read(20)
        if len(nk) < 8:
            return {**out, "ok": False, "problem": "truncated (no compressed data)"}
        org, mode = np.frombuffer(nk[:8], "<u4")
        if org != n:
            return {**out, "ok": False, "problem": f"compressed header says {org} voxels, dims say {n}"}
        if mode in (2, 4) and len(nk) == 20:
            csize = int(np.frombuffer(nk[8:12], "<u4")[0])
            have = size - off - coord_bytes - 20
            if have < csize:
                return {**out, "ok": False, "problem": f"truncated: {have} of {csize} compressed bytes present"}
    else:
        want = off + n * np.dtype(DTYPES.get(h.get("data"), ">i2")).itemsize + coord_bytes
        if size < want:
            return {**out, "ok": False, "problem": f"truncated: {size} of {want} bytes present "
                                                    f"({100 * size / want:.0f}%)"}
    return out


def read_volume(path):
    """-> (array shaped (dim3, dim2, dim1) = index [k, j, i], header, coords). coords: uniform -> list of
    (min, max) per axis in cm; rectilinear -> list of grid-line arrays per axis in cm."""
    st = check_volume(path)
    if not st["ok"]:
        raise XviError(st["problem"])
    h, off = read_header(path)
    dims, n, coord_bytes = _layout(h)
    with open(path, "rb") as f:
        f.seek(off)
        raw = f.read()
    body, tail = raw[:len(raw) - coord_bytes], raw[len(raw) - coord_bytes:]
    if st["compressed"]:
        data = nki_decompress(body, n)
    else:
        dt = DTYPES.get(h.get("data"))
        if dt is None:
            raise XviError(f"data type {h.get('data')} not supported")
        data = np.frombuffer(body, dt, count=n).astype(dt.replace(">", "<"))
    arr = data.reshape(dims[::-1])
    c = np.frombuffer(tail, ">f4").astype(float)
    if h.get("field") == "rectilinear":
        coords, k = [], 0
        for d in dims:
            coords.append(c[k:k + d])
            k += d
    else:
        coords = [(c[2 * a], c[2 * a + 1]) for a in range(len(dims))]
    return arr, h, coords


def matrices(h):
    """4x4 matrices written in a volume header (#$$ScanToSiddon ...)."""
    out = {}
    for k, v in h.items():
        if k.startswith("#$$"):
            nums = [float(x) for x in v.split()]
            if len(nums) == 16:
                out[k[3:]] = np.array(nums).reshape(4, 4)
    return out


# ------------------------------------------------------------------------------------------- NKI decompression
_CRC = None


def _crc_table():
    global _CRC
    if _CRC is None:
        t = []
        for i in range(256):
            c = i
            for _ in range(8):
                c = (c >> 1) ^ 0xEDB88320 if c & 1 else c >> 1
            t.append(c)
        _CRC = t
    return _CRC


C_SOURCE = r"""
#include <stdint.h>
#include <string.h>
static uint32_t T[256];
static void mk(void){ for(uint32_t i=0;i<256;i++){ uint32_t c=i; for(int k=0;k<8;k++) c = (c&1)? (c>>1)^0xEDB88320u : c>>1; T[i]=c; } }
#define CRC(v) do{ crc = T[(uint8_t)(crc ^ (uint8_t)(v))] ^ (crc>>8); crc = T[(uint8_t)(crc ^ (uint8_t)((v)>>8))] ^ (crc>>8); }while(0)
/* returns pixels written, -1 bad mode, -2 input overrun, -3 output overrun, -4 crc error */
long nki_decode(const int8_t *src, long size, int16_t *dst, long npix){
  if(size < 10) return -2;
  uint32_t hdr[5]; memcpy(hdr, src, size >= 20 ? 20 : 8);
  int mode = (int)hdr[1]; long hlen = (mode==2||mode==4) ? 20 : 8;
  if(mode<1 || mode>4) return -1;
  int fourbit = (mode>=3); int lo = fourbit ? -63 : -64;
  if(!T[1]) mk();
  const int8_t *s = src + hlen, *end = src + size;
  if(mode==2||mode==4){ long cs = (long)hdr[2]; if(hlen+cs < size) end = src + hlen + cs; }
  uint32_t crc = 0; long n = 0; int16_t v;
  if(s+2 > end) return -2;
  v = (int16_t)((uint8_t)s[0] | ((uint8_t)s[1]<<8)); dst[n++] = v; CRC((uint16_t)v); s += 2;
  while(n < npix){
    if(s >= end) return -2;
    int c = s[0];
    if(c >= lo && c <= 63){ v = (int16_t)(dst[n-1] + c); dst[n++] = v; CRC((uint16_t)v); s += 1; }
    else if(c == 0x7f){ if(s+3 > end) return -2; v = (int16_t)(((uint8_t)s[1]<<8) | (uint8_t)s[2]); dst[n++] = v; CRC((uint16_t)v); s += 3; }
    else if((c & 0xff) == 0x80){ if(s+2 > end) return -2; int r = (uint8_t)s[1]; if(n + r > npix) return -3;
      for(int k=0;k<r;k++){ v = dst[n-1]; dst[n++] = v; CRC((uint16_t)v); } s += 2; }
    else if(fourbit && (c & 0xff) == 0xC0){ if(s+2 > end) return -2; int r = (uint8_t)s[1]; if(n + r > npix) return -3;
      s += 2; for(int k=0;k<r/2;k++){ if(s >= end) return -2; int b = *s++; int hi = b >> 4; int lw = (b & 8) ? (b | ~0x0f) : (b & 0x0f);
        v = (int16_t)(dst[n-1] + hi); dst[n++] = v; CRC((uint16_t)v); v = (int16_t)(dst[n-1] + lw); dst[n++] = v; CRC((uint16_t)v); } }
    else { if(s+2 > end) return -2; int16_t d = (int16_t)(((c ^ 0x40) << 8) + (uint8_t)s[1]); v = (int16_t)(dst[n-1] + d); dst[n++] = v; CRC((uint16_t)v); s += 2; }
  }
  if((mode==2||mode==4) && crc != hdr[3]) return -4;
  return n;
}
"""
_LIB = {"lib": None, "tried": False}


def _clib():
    if _LIB["tried"]:
        return _LIB["lib"]
    _LIB["tried"] = True
    try:
        cache = os.path.join(os.path.expanduser("~"), ".cache", "orin-agent")
        os.makedirs(cache, exist_ok=True)
        tag = hashlib.sha1(C_SOURCE.encode()).hexdigest()[:12]
        so = os.path.join(cache, f"nki_{tag}.so")
        if not os.path.exists(so):
            src = so[:-3] + ".c"
            with open(src, "w") as f:
                f.write(C_SOURCE)
            subprocess.run(["gcc", "-O2", "-shared", "-fPIC", "-o", so, src], check=True, capture_output=True,
                           timeout=120)
        lib = ctypes.CDLL(so)
        lib.nki_decode.restype = ctypes.c_long
        lib.nki_decode.argtypes = [ctypes.c_void_p, ctypes.c_long, ctypes.c_void_p, ctypes.c_long]
        _LIB["lib"] = lib
    except Exception as e:      # no compiler: Python fallback
        print(f"  (NKI decoder: C version not available - {type(e).__name__}; using Python, slow)", file=sys.stderr)
    return _LIB["lib"]


NKI_ERRORS = {-1: "unknown compression mode", -2: "compressed data ends early (file truncated?)",
              -3: "compressed data longer than the image", -4: "checksum wrong (file damaged)"}


def nki_decompress(buf, npix, use_c=True):
    """NKI private compression -> int16 array of npix values. Raises XviError on damaged data."""
    lib = _clib() if use_c else None
    if lib is not None:
        src = np.frombuffer(buf, np.int8)
        out = np.zeros(npix, np.int16)
        r = lib.nki_decode(src.ctypes.data, len(src), out.ctypes.data, npix)
        if r < 0:
            raise XviError(NKI_ERRORS.get(r, f"decoder error {r}"))
        return out
    return _nki_python(bytes(buf), npix)


def _nki_python(b, npix):
    if len(b) < 10:
        raise XviError(NKI_ERRORS[-2])
    org, mode = np.frombuffer(b[:8], "<u4")
    mode = int(mode)
    if mode not in (1, 2, 3, 4):
        raise XviError(NKI_ERRORS[-1])
    hlen = 20 if mode in (2, 4) else 8
    end = len(b)
    if mode in (2, 4):
        cs, crc_want = int(np.frombuffer(b[8:12], "<u4")[0]), int(np.frombuffer(b[12:16], "<u4")[0])
        end = min(end, hlen + cs)
    four, lo = mode >= 3, (-63 if mode >= 3 else -64)
    T = _crc_table()
    out = np.zeros(npix, np.int16)
    s = hlen
    v = int.from_bytes(b[s:s + 2], "little", signed=True)
    vals = [v]
    s += 2

    def w(x):
        return ((x + 32768) & 0xFFFF) - 32768
    while len(vals) < npix:
        if s >= end:
            raise XviError(NKI_ERRORS[-2])
        c = b[s] - 256 if b[s] > 127 else b[s]
        if lo <= c <= 63:
            v = w(v + c); vals.append(v); s += 1
        elif c == 0x7f:
            v = w((b[s + 1] << 8) | b[s + 2]); vals.append(v); s += 3
        elif c & 0xff == 0x80:
            r = b[s + 1]
            if len(vals) + r > npix:
                raise XviError(NKI_ERRORS[-3])
            vals.extend([v] * r); s += 2
        elif four and c & 0xff == 0xC0:
            r = b[s + 1]
            if len(vals) + r > npix:
                raise XviError(NKI_ERRORS[-3])
            s += 2
            for _ in range(r // 2):
                x = b[s] - 256 if b[s] > 127 else b[s]
                s += 1
                v = w(v + (x >> 4)); vals.append(v)
                lw = (x | ~0x0f) if x & 8 else (x & 0x0f)
                v = w(v + lw); vals.append(v)
        else:
            d = w(((c ^ 0x40) << 8) + b[s + 1])
            v = w(v + d); vals.append(v); s += 2
    out[:] = vals[:npix]
    if mode in (2, 4):
        crc = 0
        for x in out.astype("<i2").tobytes():
            crc = T[(crc ^ x) & 0xff] ^ (crc >> 8)
        if crc != crc_want:
            raise XviError(NKI_ERRORS[-4])
    return out


def nki_compress(values, mode=2):
    """Encoder (modes 1/2, no 4-bit runs) - used by the tests to make compressed files."""
    v = [int(x) for x in np.asarray(values, np.int16)]
    body = bytearray(int(v[0] & 0xffff).to_bytes(2, "little"))
    i = 1
    while i < len(v):
        if v[i] == v[i - 1]:
            r = 1
            while i + r < len(v) and v[i + r] == v[i - 1] and r < 255:
                r += 1
            if r >= 2:
                body += bytes([0x80, r]); i += r
                continue
        d = v[i] - v[i - 1]
        if -64 <= d <= 63:
            body += (d & 0xff).to_bytes(1, "little")
        else:
            body += bytes([0x7f, (v[i] >> 8) & 0xff, v[i] & 0xff])
        i += 1
    if mode == 1:
        return np.array([len(v), 1], "<u4").tobytes() + bytes(body)
    T, crc = _crc_table(), 0
    for x in np.asarray(v, "<i2").tobytes():
        crc = T[(crc ^ x) & 0xff] ^ (crc >> 8)
    return np.array([len(v), 2, len(body), crc, 0], "<u4").tobytes() + bytes(body)


def write_volume(path, arr, coords, field="uniform", compress=False, extra=None):
    """AVS field writer (tests). arr shaped (dim3, dim2, dim1)."""
    dims = list(arr.shape[::-1])
    data = "xdr_short" if arr.dtype == np.int16 else "xdr_integer"
    lines = ["# AVS wants to have the first line starting with its name", ""] + list(extra or []) + \
            [f"ndim={len(dims)}"] + [f"dim{k + 1}={d}" for k, d in enumerate(dims)] + \
            [f"nspace={len(dims)}", "veclen=1", f"data={data}", f"field={field}"]
    if compress:
        lines.append("nki_compression=2")
    with open(path, "wb") as f:
        f.write(("\n".join(lines) + "\n").encode("latin1") + b"\x0c\x0c")
        if compress:
            f.write(nki_compress(arr.ravel()))
        else:
            f.write(arr.astype(">i2" if data == "xdr_short" else ">i4").tobytes())
        if field == "rectilinear":
            for c in coords:
                f.write(np.asarray(c, ">f4").tobytes())
        else:
            for lo, hi in coords:
                f.write(np.array([lo, hi], ">f4").tobytes())


# ------------------------------------------------------------------------------------------- INI / text files
def read_ini(path):
    """{section: {key: value}} (keys case-sensitive). Tolerates the XVI quirks (duplicate keys, ; comments)."""
    cp = configparser.RawConfigParser(strict=False, interpolation=None, inline_comment_prefixes=None)
    cp.optionxform = str
    try:
        with open(path, encoding="latin1", errors="replace") as f:
            cp.read_string(f.read())
    except (configparser.Error, OSError):
        return {}
    return {s: dict(cp.items(s)) for s in cp.sections()}


def matrix(text):
    nums = [float(x) for x in re.findall(r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?", text or "")]
    return np.array(nums).reshape(4, 4) if len(nums) == 16 else None


def _date(v):
    """XVI dates: dd.mm.yyyy or yyyymmdd[.xxx] -> datetime.date or None."""
    import datetime as dt
    v = (v or "").strip()
    for rx, order in ((r"(\d{2})\.(\d{2})\.(\d{4})", "dmy"), (r"(\d{4})(\d{2})(\d{2})", "ymd")):
        m = re.match(rx, v)
        if m:
            a, b, c = (int(x) for x in m.groups())
            try:
                return dt.date(c, b, a) if order == "dmy" else dt.date(a, b, c)
            except ValueError:
                return None
    return None


def identifiers_in_text(path):
    """Identifying keys with a real-looking value in an XVI text file: {key: count}. Values never returned."""
    hits = {}
    try:
        with open(path, encoding="latin1", errors="replace") as f:
            text = f.read(400000)
    except OSError:
        return hits
    if path.upper().endswith(".XML"):
        pairs = re.findall(r"<(\w+)>([^<]*)<", text)
    else:
        pairs = [(k.strip(), v.strip()) for k, eq, v in (l.partition("=") for l in text.splitlines()) if eq]
    for k, v in pairs:
        v = v.split(";")[0].strip()
        if not ID_KEYS.match(k) or PLACEHOLDER.match(v):
            continue
        if k.lower().endswith("directory"):
            m = re.search(r"patient_(\d+)", v, re.I)
            if not m or set(m.group(1)) == {"0"}:
                continue
            k = f"{k} (patient number in path)"
        if k == "TitleBarString" and "anonymized" in v.lower() and not re.search(r"\d{5,}", v):
            continue
        hits[k] = hits.get(k, 0) + 1
    return hits


# ------------------------------------------------------------------------------------------- the case
def _rel(p, root):
    return os.path.relpath(p, root).replace(os.sep, "/")


def find(root):
    """All XVI data below root -> {"scans": [...], "refs": {ref uid: {...}}, "text_files": [...]}.
    Reads headers and INI files only (fast)."""
    scans, refs, texts = [], {}, []
    for d, dirs, fs in os.walk(root):
        dirs.sort()
        up = {f.upper(): f for f in fs}
        for f in sorted(fs):
            u = f.upper()
            if u.endswith(TEXT_EXT):
                texts.append(os.path.join(d, f))
            if u.endswith(".REFSCAN"):
                uid = os.path.basename(d)
                refs[uid] = {"uid": uid, "folder": _rel(d, root), "refscan": os.path.join(d, f),
                             "check": check_volume(os.path.join(d, f)),
                             "delineation": next((os.path.join(d, x) for x in fs if x.upper().endswith(".DELINEATION")),
                                                 None),
                             "dicom_files": sum(1 for x in fs if x.lower().endswith(".dcm"))}
            if not u.endswith(".SCAN"):
                continue
            p = os.path.join(d, f)
            stem = f[:-5]
            ini = read_ini(os.path.join(d, up.get((stem + ".INI").upper(), stem + ".INI")))
            ini_x = read_ini(os.path.join(d, up.get((stem + ".INI.XVI").upper(), stem + ".INI.XVI")))
            # the treatment-level INI (<TreatmentUID>.INI) holds the identification and acquisition fields
            tuid = os.path.basename(os.path.dirname(d))[4:] if os.path.basename(os.path.dirname(d)).startswith("img_") \
                else ""
            t_ini = read_ini(os.path.join(d, up.get((tuid + ".INI").upper(), tuid + ".INI"))) if tuid else {}
            ident = {**t_ini.get("IDENTIFICATION", {}), **ini.get("IDENTIFICATION", {})}
            recon = t_ini.get("RECONSTRUCTION", {})
            al = ini_x.get("ALIGNMENT", {})
            scans.append({
                "path": p, "folder": _rel(d, root), "scan_uid": stem,
                "treatment_uid": ident.get("TreatmentUID", tuid),
                "reference_uid": ident.get("ReferenceUID", ""),
                "reference_dir": os.path.basename(os.path.normpath(
                    ini.get("XVI", {}).get("ReferenceCacheDirectory", "").replace("\\", "/"))),
                "treatment": ident.get("TreatmentID", ""), "date": _date(recon.get("AcquisitionDate", "")),
                "kv": recon.get("TubeKV", ""), "ma": recon.get("TubeMA", ""),
                "voxel_cm": recon.get("ReconstructionVoxelSize", ""),
                "phases": ini_x.get("RECONSTRUCTION", {}).get("RespirationCorrelatedPhases", ""),
                "unmatched": matrix(al.get("OnlineToRefTransformUnMatched")),
                "correction": matrix(al.get("OnlineToRefTransformCorrection")),
                "align": al.get("Align.correction", ""),
                "couch": [al.get(k, "") for k in ("CouchShiftLat", "CouchShiftLong", "CouchShiftHeight")],
                "approved": al.get("CorrectionApprovalStatus", "") == "1",
                "protocol": ini_x.get("REFERENCE", {}).get("RegistrationProtocol", ""),
                "check": check_volume(p),
            })
    return {"scans": scans, "refs": refs, "text_files": texts}


def delineation_names(path):
    """Structure names in a .DELINEATION (VRML; names stored as /-separated byte codes)."""
    names = []
    try:
        with open(path, encoding="latin1", errors="replace") as f:
            text = f.read(2_000_000)
    except OSError:
        return names
    for rec in re.findall(r'"((?:\d{3}/){32,}\d{0,3})"?', text):
        codes = [int(x) for x in rec.strip("/").split("/") if x]
        name = bytes(c for c in codes[32:] if 31 < c < 127).decode("latin1").strip()
        if name and name not in names:
            names.append(name)
    return names


def match_reference(scan, refs, series_by_uid, series_in_folder):
    """Which DICOM CT is this CBCT's reference? -> (series id or None, how, ref record or None).
    series_by_uid: {SeriesInstanceUID / FrameOfReferenceUID / StudyInstanceUID: series id};
    series_in_folder: function(folder) -> CT series ids lying in that folder."""
    ru = scan["reference_uid"] or scan["reference_dir"]
    ref, how_ref = U.find_uid(ru, refs)
    sid, how = U.find_uid(ru, series_by_uid)
    if sid:
        return sid, ("ReferenceUID = UID of the CT" if how == "exact" else
                     "ReferenceUID matches the CT's UID (one of them cut off)"), ref
    if ref:
        cands = series_in_folder(ref["folder"])
        if len(cands) == 1:
            return cands[0], (f"CT in the reference folder {ref['folder']}" +
                              (" (folder name cut off)" if how_ref == "truncated" else "")), ref
        if len(cands) > 1:
            return None, f"{len(cands)} CT series in the reference folder - ambiguous", ref
        return None, "reference folder found but no DICOM CT in it (REFSCAN only)", ref
    return None, "reference CT not in this data (ReferenceUID matches no CT and no CT_SET folder)", None


# ------------------------------------------------------------------------------------------- geometry
def _row_affine(M):
    """Row-vector 4x4 (cm) -> (A 3x3, t mm) with p_out = A @ p_in + t (p in mm)."""
    return M[:3, :3].T.copy(), M[3, :3] * 10.0


def scan_image(arr, coords, M):
    """SimpleITK image of a .SCAN placed with matrix M (online -> reference frame). Axis i of the file
    (dim1, fastest) is the online x axis; positions from the uniform extents (cm)."""
    import SimpleITK as sitk
    A, t = _row_affine(M)
    u, _, vt = np.linalg.svd(A)                    # orthonormal (the INI rounds to 3 decimals)
    A = u @ vt
    lo = np.array([c[0] for c in coords]) * 10.0
    sp = np.array([(c[1] - c[0]) / max(n - 1, 1) for c, n in zip(coords, arr.shape[::-1])]) * 10.0
    img = sitk.GetImageFromArray(arr)
    img.SetSpacing([float(abs(x)) for x in sp])
    sign = np.sign(sp)
    sign[sign == 0] = 1
    D = A @ np.diag(sign)
    img.SetDirection([float(x) for x in D.ravel()])
    img.SetOrigin([float(x) for x in (A @ lo + t)])
    return img


def refscan_vs_ct(ref_path, ct_img):
    """Is the XVI reference frame the DICOM frame (in cm)? Compares REFSCAN grid lines with the CT and the grey
    values with HU. -> dict(ok, offset_mm, value_fit, note)."""
    import SimpleITK as sitk
    arr, h, coords = read_volume(ref_path)
    if len(coords) != 3 or not hasattr(coords[0], "__len__"):
        return {"ok": False, "note": "REFSCAN has no grid lines"}
    ct = sitk.GetArrayFromImage(ct_img)
    org, sp, D = np.array(ct_img.GetOrigin()), np.array(ct_img.GetSpacing()), np.array(ct_img.GetDirection()).reshape(3, 3)
    ct_lines = [org[a] + D[a, a] * sp[a] * np.arange(ct.shape[2 - a]) for a in range(3)]
    best = None
    for a in range(3):                                   # REFSCAN axis a vs CT axis a, sign +/-
        g = np.asarray(coords[a]) * 10.0
        if len(g) != len(ct_lines[a]):
            return {"ok": False, "note": f"REFSCAN size {arr.shape[::-1]} differs from the CT {ct.shape[::-1]}"}
    offs = [float(np.median(np.asarray(coords[a]) * 10.0 - ct_lines[a])) for a in range(3)]
    flips = [float(np.median(-np.asarray(coords[a]) * 10.0 - ct_lines[a])) for a in range(3)]
    sgn = [1 if abs(o) <= abs(f) else -1 for o, f in zip(offs, flips)]
    off = [o if s_ == 1 else f for o, f, s_ in zip(offs, flips, sgn)]
    x, y = ct.ravel()[::97].astype(float), arr.ravel()[::97].astype(float)
    if arr.shape == ct.shape:
        # same voxel order? try the flips found above
        a2 = arr
        for ax, s_ in zip((2, 1, 0), sgn):
            if s_ < 0:
                a2 = np.flip(a2, ax)
        y = a2.ravel()[::97].astype(float)
    k, b = np.polyfit(x, y, 1)
    r = float(np.corrcoef(x, y)[0, 1])
    ok = r > 0.98 and all(abs(o) < 1.0 for o in off)
    return {"ok": ok, "axis_sign": sgn, "offset_mm": [round(o, 2) for o in off], "r": round(r, 4),
            "value_fit": f"REFSCAN = {k:.3f} * HU + {b:.1f}",
            "note": ("XVI reference frame = DICOM frame of the CT" + ("" if all(s_ == 1 for s_ in sgn) else
                     f" with axis signs {sgn}")) if ok else "REFSCAN does not line up with the CT"}


class QC:
    """Is a CBCT where its matrix puts it? Compares edges (gradient magnitude) of CBCT and CT inside the CBCT
    field of view on a ~3 mm grid - grey values alone hardly change when a lung scan is moved by 2 cm."""

    def __init__(self, ct_img):
        import SimpleITK as sitk
        f = [max(1, int(round(3.0 / s_))) for s_ in ct_img.GetSpacing()]
        self.small = sitk.Shrink(ct_img, f)
        self.A0 = sitk.GetArrayFromImage(self.small).astype(np.float32)
        self.g0 = sitk.GetArrayFromImage(sitk.GradientMagnitude(sitk.Cast(self.small, sitk.sitkFloat32)))

    @staticmethod
    def reduce(arr, coords):
        """CBCT on a ~2 mm grid (and its extents) for the comparisons."""
        sp = abs(coords[0][1] - coords[0][0]) * 10 / max(arr.shape[2] - 1, 1)
        step = max(1, int(round(2.0 / max(sp, 1e-6))))
        sa = arr[::step, ::step, ::step]
        sc = [(c[0], c[0] + (c[1] - c[0]) * ((n - 1) // step * step) / max(n - 1, 1))
              for c, n in zip(coords, arr.shape[::-1])]
        return sa, sc

    def score(self, sa, sc, M, keep=False):
        """(edge correlation, grey value correlation, resampled CBCT or None)."""
        import SimpleITK as sitk
        cb = sitk.Resample(scan_image(sa, sc, M), self.small, sitk.Transform(), sitk.sitkLinear, -99999.0,
                           sitk.sitkFloat32)
        b = sitk.GetArrayFromImage(cb)
        m = b > -99998
        if m.sum() < 500:
            return float("nan"), float("nan"), None
        bb = np.where(m, b, np.float32(b[m].mean())).astype(np.float32)
        g = sitk.GetArrayFromImage(sitk.GradientMagnitude(sitk.GetImageFromArray(bb)))
        inner = sitk.GetArrayFromImage(sitk.BinaryErode(sitk.GetImageFromArray(m.astype(np.uint8)), [2, 2, 2])) > 0
        body = m & (self.A0 > -950)
        rv = float(np.corrcoef(self.A0[body], b[body])[0, 1]) if body.sum() > 100 else float("nan")
        rg = float(np.corrcoef(self.g0[inner], g[inner])[0, 1]) if inner.sum() > 100 else float("nan")
        return rg, rv, (b if keep else None)

    def position(self, sa, sc, M, shift_mm=20.0, png=None):
        """The stated position must beat the same scan moved 2 cm along each axis."""
        rg, rv, b = self.score(sa, sc, M, keep=bool(png))
        shifted = []
        for ax in range(3):
            for s_ in (-1, 1):
                m2 = M.copy()
                m2[3, ax] += s_ * shift_mm / 10.0
                shifted.append(self.score(sa, sc, m2)[0])
        bs = float(np.nanmax(shifted))
        if png and b is not None:
            _qc_png(png, self.A0, b)
        return {"r_edges": round(rg, 3), "r_values": round(rv, 3), "best_moved_2cm": round(bs, 3),
                "ok": bool(rg == rg and rg > 0.15 and rg > bs + 0.02)}

    def orientation(self, sa, sc, M):
        """The axis order of the matrix must beat the 47 other axis orders / flips (same position)."""
        import itertools
        rg = self.score(sa, sc, M)[0]
        R0, others = np.round(M[:3, :3]), []
        for perm in itertools.permutations(range(3)):
            for signs in itertools.product((1, -1), repeat=3):
                R = np.zeros((3, 3))
                for i in range(3):
                    R[i, perm[i]] = signs[i]
                if np.allclose(R, R0):
                    continue
                m2 = M.copy()
                m2[:3, :3] = R
                others.append(self.score(sa, sc, m2)[0])
        bo = float(np.nanmax(others))
        return {"r_edges": round(rg, 3), "best_other_axis_order": round(bo, 3),
                "ok": bool(rg == rg and rg > bo + 0.05)}


def _qc_png(path, ct, cb):
    """Checkerboard of CT and CBCT in three planes through the CBCT centre (for a person to look at)."""
    from PIL import Image
    m = cb > -99998
    if not m.any():
        return
    zc, yc, xc = (int(np.mean(i)) for i in np.nonzero(m))

    def norm(a, mm):
        v = a[mm] if mm.any() else a.ravel()
        lo, hi = np.percentile(v, (2, 98))
        return np.clip((a - lo) / max(hi - lo, 1e-6), 0, 1)
    tiles = []
    for sl in (np.s_[zc, :, :], np.s_[:, yc, :], np.s_[:, :, xc]):
        a, b, mm = ct[sl].astype(float), cb[sl], m[sl]
        a, b = norm(a, mm), norm(np.where(mm, b, 0), mm)
        yy, xx = np.indices(a.shape)
        chk = ((yy // 32 + xx // 32) % 2 == 0) & mm
        out = np.where(chk, b, a)
        if len(tiles):                        # coronal / sagittal: head up (array rows run from feet to head)
            out = out[::-1]
        im = Image.fromarray((out * 255).astype(np.uint8)).resize((320, 320))
        tiles.append(im)
    canvas = Image.new("L", (960, 320))
    for k, im in enumerate(tiles):
        canvas.paste(im, (320 * k, 0))
    canvas.save(path)

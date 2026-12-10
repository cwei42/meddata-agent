"""Dataset checks: complete files, duplicates, consistency between linked objects, identifiers outside DICOM.

All checks are rules on headers, file sizes and names (no model). Results name series, folders and counts -
never identifying values. Dates appear only as differences in days.
"""
import datetime as dt
import os
import re
from collections import defaultdict

from . import uids as U
from . import xvi as X

UNCOMPRESSED = {"1.2.840.10008.1.2", "1.2.840.10008.1.2.1", "1.2.840.10008.1.2.2", ""}
DUP_SUFFIX = re.compile(r"^(.+?)[ _.\-]*(old|alt|copy|kopie|backup|bak|\(\d+\)|v\d+|\d{1,2})$", re.I)


def _int(x, d=0):
    try:
        return int(float(x))
    except (TypeError, ValueError):
        return d


def _date(s):
    try:
        return dt.datetime.strptime(str(s)[:8], "%Y%m%d").date()
    except (TypeError, ValueError):
        return None


def top_folder(rel):
    return rel.replace(os.sep, "/").split("/")[0] if rel not in ("", ".") else "."


# ------------------------------------------------------------------------------------------- completeness
def _pixel_element(path):
    """(value start, declared length, file size) of the PixelData element, read from the bytes after the
    header; None if there is none. Only the header and 12 bytes are read."""
    import struct
    import pydicom
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        pydicom.dcmread(f, stop_before_pixels=True, force=True)
        pos = f.tell()
        b = f.read(12)
    if len(b) < 8 or b[:4] != bytes([0xE0, 0x7F, 0x10, 0x00]):
        return None
    if b[4:6] in (b"OB", b"OW", b"UN") and len(b) == 12:
        return pos + 12, struct.unpack("<I", b[8:12])[0], size
    return pos + 8, struct.unpack("<I", b[4:8])[0], size


def truncated_dicom(root, instances):
    """Image files whose pixel data is cut off (the file ends before the pixel data does, or the pixel data is
    shorter than rows x columns x frames needs). -> [(path, percent present)]"""
    out = []
    for i in instances:
        if not _int(i.get("rows")):
            continue
        try:
            pe = _pixel_element(os.path.join(root, i["path"]))
        except Exception:
            out.append((i["path"], 0.0))
            continue
        if pe is None:
            continue
        start, length, size = pe
        if length == 0xFFFFFFFF:                       # encapsulated (compressed): only the end of file is known
            continue
        if start + length > size:
            out.append((i["path"], 100 * max(size - start, 0) / max(length, 1)))
            continue
        r, c, b = _int(i.get("rows")), _int(i.get("cols")), _int(i.get("bits"))
        if i.get("transfer_syntax", "") in UNCOMPRESSED and r and c and b:
            need = r * c * max(_int(i.get("frames"), 1), 1) * max(_int(i.get("samples"), 1), 1) * b // 8
            if length < need:
                out.append((i["path"], 100 * length / need))
    return out


# ------------------------------------------------------------------------------------------- duplicates
def duplicates(instances, rows):
    """Same files or same patient in several top folders, and folder names like 'X_old' next to 'X'."""
    by_sop = defaultdict(set)
    for i in instances:
        if i.get("sop_uid"):
            by_sop[i["sop_uid"]].add(top_folder(i["folder"]))
    shared = defaultdict(int)                        # (folder a, folder b) -> files present in both
    for fol in by_sop.values():
        if len(fol) > 1:
            f = sorted(fol)
            for a in range(len(f)):
                for b in range(a + 1, len(f)):
                    shared[(f[a], f[b])] += 1
    pat_folders = defaultdict(set)                   # patient pseudonym -> top folders
    for r in rows:
        pat_folders[r["patient"]].add(top_folder(r.get("folder", "")))
    tops = {top_folder(i["folder"]) for i in instances}
    lines = [f"{a} and {b}: {n} identical DICOM files (same SOPInstanceUID)" for (a, b), n in sorted(shared.items())]
    lines += [f"patient {p} lies in {len(f)} top folders: {', '.join(sorted(f))}"
              for p, f in sorted(pat_folders.items()) if len(f) > 1 and "." not in f]
    return lines, tops


def name_twins(names):
    """Folder names that look like a second copy of another one ('889_old' next to '889')."""
    names = set(names)
    out = []
    for n in sorted(names):
        m = DUP_SUFFIX.match(n)
        if m and m.group(1) in names and m.group(1) != n:
            out.append((n, m.group(1)))
    return out


# ------------------------------------------------------------------------------------------- consistency
def consistency(C, rows, by_id):
    """Objects of one plan that do not fit together: other patient, other body part, far apart in time."""
    out = []
    for p in sorted(C.plans, key=lambda p_: (C.plans[p_]["patient"], C.plans[p_]["order"])):
        mem = [x for x in [p] + C.members(p) if x in by_id]
        pats = {by_id[x]["patient"] for x in mem}
        name = C.plans[p].get("name") or C.plan_label(p)
        if len(pats) > 1:
            out.append(f"plan {name}: series of {len(pats)} different patients ({', '.join(sorted(pats))})")
        parts = defaultdict(list)
        for x in mem:
            bp = str(C.head(x).get("BodyPartExamined", "") or "").strip().upper()
            if bp and by_id[x]["modality"] in ("CT", "MR", "PT", "RTDOSE", "RTSTRUCT", "RTPLAN"):
                parts[bp].append(x)
        if len(parts) > 1:
            out.append(f"plan {name}: different body parts - " +
                       "; ".join(f"{k}: {', '.join(v[:4])}" for k, v in sorted(parts.items())))
        days = {x: _date(C.head(x).get("StudyDate", "") or C.head(x).get("SeriesDate", "")) for x in mem}
        days = {x: d for x, d in days.items() if d}
        if len(days) > 1:
            lo, hi = min(days.values()), max(days.values())
            if (hi - lo).days > 60:
                first = min(days, key=days.get)
                last = max(days, key=days.get)
                out.append(f"plan {name}: objects {(hi - lo).days} days apart ({first} ... {last}) - "
                           "maybe two courses mixed")
    return out


def xvi_consistency(xv, matches, ct_dates):
    """CBCT vs reference CT: missing reference, CBCT before the CT or long after it, damaged volumes, two CT
    sets in one patient. matches: scan index -> (sid, how); ct_dates: sid -> date."""
    out = []
    for k, s in enumerate(xv["scans"]):
        tag = f"CBCT X{k + 1:02d} ({s['folder']})"
        sid, how = matches[k][:2]
        if not s["check"]["ok"]:
            out.append(f"{tag}: {s['check']['problem']}")
        if not sid:
            out.append(f"{tag}: {how}")
            continue
        d, c = s.get("date"), ct_dates.get(sid)
        if d and c:
            gap = (d - c).days
            if gap < 0:
                out.append(f"{tag}: acquired {-gap} days BEFORE its reference CT {sid} - wrong pairing or dates")
            elif gap > 180:
                out.append(f"{tag}: {gap} days after its reference CT {sid} - maybe another course")
    for r in xv["refs"].values():
        if not r["check"]["ok"]:
            out.append(f"reference CT folder {r['folder']}: REFSCAN {r['check']['problem']}")
    by_top = defaultdict(set)
    for r in xv["refs"].values():
        by_top[top_folder(r["folder"])].add(r["uid"])
    for t, u in sorted(by_top.items()):
        if len(u) > 1:
            out.append(f"info (not an error): {t} has {len(u)} reference CT sets (CT_SET, e.g. re-planning or a "
                       "second course); each CBCT is paired with its own set by its ReferenceUID")
    return out


# ------------------------------------------------------------------------------------------- privacy outside DICOM
def non_dicom_identifiers(root, paths, name_tokens=()):
    """XVI text files with identifying values; file/folder names with long numbers or name parts.
    -> (lines, files with hits). Values never returned."""
    keys, files_hit = defaultdict(int), set()
    for rel in paths:
        if rel.upper().endswith(X.TEXT_EXT):
            h = X.identifiers_in_text(os.path.join(root, rel))
            for k, n in h.items():
                keys[k] += n
            if h:
                files_hit.add(rel)
    names = set()
    for rel in paths:
        names.update(rel.replace(os.sep, "/").split("/"))
    toks = [t.lower() for t in name_tokens if len(t) >= 3]
    long_num = sum(1 for n in names if re.search(r"(?<![\d.])\d{7,10}(?![\d.])", n))
    with_name = sum(1 for n in names if any(t in n.lower() for t in toks))
    lines = []
    if keys:
        lines.append(f"identifying fields with real-looking values in {len(files_hit)} non-DICOM text files: " +
                     ", ".join(f"{k} ({n}x)" for k, n in sorted(keys.items(), key=lambda kv: -kv[1])))
    if long_num:
        lines.append(f"{long_num} file/folder names contain a 7-10 digit number (could be a patient ID)")
    if with_name:
        lines.append(f"{with_name} file/folder names contain a part of a patient name")
    return lines, files_hit

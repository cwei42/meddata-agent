"""DICOM toolset: read-only questions about one scanned DICOM folder.

params: {"folder": "/path/to/dicom"}
Only masked, non-identifying information is exposed. `redact` masks every
patient-name part found in the folder, in tool output and in final answers.
"""
import base64
import io
import json
import os
import re
import sys

import numpy as np
import pydicom
import pydicom.datadict

from harness import ToolResult, Toolset, tool
from . import layout as L

HERE_DIR = os.path.dirname(os.path.abspath(__file__))
from . import scan as S
from . import uids as U
from . import journal as J
from . import case as CM
from . import checks as K
from . import xvi as X
from . import xvi_export as XE

SAFE_TAGS = [
    "Modality", "BodyPartExamined", "ImageType", "SliceThickness", "SpacingBetweenSlices", "PixelSpacing",
    "Rows", "Columns", "NumberOfFrames", "Manufacturer", "ManufacturerModelName", "MagneticFieldStrength",
    "ScanningSequence", "SequenceVariant", "SequenceName", "RepetitionTime", "EchoTime", "InversionTime",
    "FlipAngle", "DiffusionBValue", "ContrastBolusAgent", "KVP", "ConvolutionKernel", "ReconstructionDiameter",
    "PatientPosition", "PhotometricInterpretation", "BitsStored", "BurnedInAnnotation",
]
MOD_ALIASES = {"PET": {"PT"}, "MRI": {"MR"}, "XRAY": {"CR", "DX"}, "X-RAY": {"CR", "DX"}, "RÖNTGEN": {"CR", "DX"},
               "ULTRASOUND": {"US"}, "SONO": {"US"}, "MAMMO": {"MG"}, "ANGIO": {"XA"}, "NUCLEAR": {"NM"},
               "SPECT": {"NM"}, "RT": {"RTPLAN", "RTDOSE", "RTSTRUCT", "RTIMAGE", "RTRECORD"}}


LAST_SCAN = {}   # folder -> (rows, files) of the last scan


def setup(params):
    root = L.input_dir(params["folder"])     # case folder or its original/ -> original/
    L.use_session_tmp(root)                  # temp files stay inside the encrypted space
    if not os.path.isdir(root):
        raise SystemExit(f"DICOM folder not found: {root}")
    print(f"Scanning {root} ...", file=sys.stderr)
    res = S.scan(root)
    tree, rows, files = S.build_tree(res["instances"], show_phi=False)
    by_id = {r["id"]: r for r in rows}
    LAST_SCAN[root] = (rows, files)          # lets the python toolset use the same series ids without rescanning

    all_tokens = set()
    for inst in res["instances"]:
        all_tokens |= S.name_tokens(inst["patient_name"])
    # Test and phantom data often carry anatomy as "patient name" (LUNG^TG244, boost^breast). Masking those words
    # would destroy every structure name ("Lung_L" -> "[NAME]_L"), so words of the anatomy / RT vocabulary are kept.
    from . import structnames as _N
    vocab = {w for syn in _N.SYNONYMS for w in re.findall(r"[a-z]+", syn)}
    vocab |= {w.lower() for std in _N.STANDARD_NAMES for w in re.findall(r"[A-Za-z][a-z]+|[A-Z]+", std)}
    vocab |= {"ptv", "ctv", "gtv", "itv", "body", "boost", "plan", "test", "phantom", "case", "anon", "thorax",
              "abdomen", "pelvis", "head", "neck", "breast", "chest", "brain", "lung", "lungs", "prostate", "rectum",
              "anal", "bladder", "spine", "tumor", "bed", "nodes", "imrt", "vmat", "sbrt", "and"}
    all_tokens = {t for t in all_tokens if t.lower() not in vocab}

    def redact(text):
        return S.mask_name(text, all_tokens)[0] if all_tokens else text

    def read_mid(sid, pixels=False):
        paths = files[sid]
        return pydicom.dcmread(os.path.join(root, paths[len(paths) // 2]), stop_before_pixels=not pixels), len(paths)

    # ---- how the series belong together: UID references first, weaker evidence named (case.py) ----------------
    C = CM.Case(root, res, rows, files, redact)
    folder_of, in_folder, head = C.folder, C.in_folder, C.head
    rts = [r["id"] for r in rows if r["modality"] == "RTSTRUCT"]

    nd = res.get("non_dicom_by_folder") or {}
    not_dicom_note = ""
    if nd:
        items = sorted(nd.items(), key=lambda kv: -sum(kv[1].values()))
        not_dicom_note = (f"\nnot DICOM (not read, no tool works on them): {sum(sum(v.values()) for v in nd.values())} "
                          "files - " + "; ".join(
                              f"{redact(f)}: " + ", ".join(f"{n} {e}" for e, n in sorted(v.items(), key=lambda x: -x[1]))
                              for f, v in items[:10]) + (" ..." if len(items) > 10 else ""))

    def own_refs(sid):
        """Image series an RTSTRUCT names by UID."""
        return C.refs_to(sid, "image")

    def plan_label(sid):
        return C.plan_label(sid)

    def plan_names():
        return C.all_plan_names()

    def rt_refs(sid):
        """What an object points to (UID references), and its plan when that was found another way."""
        out = [t if k == "image" else f"{k} {t}" for t, k in C.refs.get(sid, []) if t in by_id]
        out += [f"{k} reference broken (UID not in this data)" for k in C.broken_refs(sid)]
        if C.how.get(sid) and not C.how[sid].startswith(("UID", "itself")):
            out.append(f"plan {C.plan_label(sid)} (by {C.how[sid]})")
        return list(dict.fromkeys(out))

    def tag_value(ds, kw):
        """A header value for the model: identifying fields and person names are never shown."""
        el = ds.data_element(kw) if kw in ds else None
        if el is None:
            return None
        if CM.identifying(kw, el.VR):
            return "(present - identifying, value not shown; use check_identifiers)"
        if el.VR == "SQ":
            items = list(el.value or [])
            keys = sorted({x.keyword for it in items for x in it if x.keyword})[:12]
            return f"sequence of {len(items)} item(s)" + (f"; fields: {', '.join(keys)}" if keys else "")
        if el.VR in ("OB", "OW", "OF", "OD", "UN"):
            return f"(binary, {len(el.value or b'')} bytes)"
        return redact(str(el.value))[:200]

    @tool("list_series",
          "List series (one line each: id, modality, category, description, file count, slice thickness, "
          "plan = the structure set it belongs to (from UID references, else named evidence), refs = what it "
          "points to, folder = where the files lie). The header lists the plans ordered by date with their "
          "labels. Series ids are numbered in scan order. Optional filters narrow the list.",
          {"type": "object", "properties": {
              "modality": {"type": "string", "description": "DICOM code: CT, MR, PT (=PET), NM, US, CR/DX (X-ray), MG, "
                                                            "XA, RTPLAN, RTSTRUCT, RTDOSE, SR, SEG, OT. Several allowed, "
                                                            "e.g. 'CR/DX'. Common names like PET also work."},
              "category": {"type": "string", "description": "image, multiframe_image, localizer, derived_image, "
                                                            "dose_report, secondary_capture, structured_report, "
                                                            "document, presentation_state, rt, registration, "
                                                            "segmentation, other"},
              "text": {"type": "string", "description": "case-insensitive substring of description/protocol"},
              "plan": {"type": "string", "description": "only this plan, a name from the header (several: "
                                                        "comma-separated)"},
              "folder": {"type": "string", "description": "a folder path as shown in folder= ('Fx6/FD' = that "
                                                          "folder), or one folder name ('FD' = every folder "
                                                          "with that name)"},
              "where": {"type": "string", "description": "any DICOM header field, e.g. 'Manufacturer=ViewRay' or "
                                                         "'ImageType=DERIVED; SliceThickness=3' (substring, ';' "
                                                         "between conditions). Identifying fields cannot be used."},
              "patient": {"type": "string", "description": "patient pseudonym, e.g. P003"}}})
    def list_series(modality=None, category=None, text=None, patient=None, folder=None, plan=None, where=None):
        mods = None
        if modality:
            mods = set()
            for k in re.split(r"[/,;|\s]+", modality.strip().upper()):
                if k:
                    mods |= MOD_ALIASES.get(k, {k})
        conds = []
        for c_ in [x for x in str(where or "").split(";") if x.strip()]:
            kw, eq, val = c_.partition("=")
            kw, val = kw.strip(), val.strip()
            if not pydicom.datadict.tag_for_keyword(kw):
                return f"NOT RUN: '{kw}' is not a DICOM keyword (e.g. Manufacturer, ImageType, SliceThickness)"
            if CM.identifying(kw):
                return f"NOT RUN: {kw} can identify people - it cannot be used as a filter (use check_identifiers)"
            if pydicom.datadict.dictionary_VR(pydicom.datadict.tag_for_keyword(kw)) == "SQ":
                return (f"NOT RUN: {kw} is a sequence and cannot be filtered; read it with get_series_details "
                        f"tags='{kw}'")
            if not eq or not val:
                return f"NOT RUN: '{c_.strip()}' has no value - write {kw}=<text>, e.g. 'Manufacturer=ViewRay'"
            conds.append((kw, val.lower()))
        wanted = set(x.strip() for x in str(plan or "").split(",") if x.strip())
        exact_folder = bool(folder) and any(in_folder(folder_of(r["id"]), folder) for r in rows)
        out, ids = [], []
        for r in rows:
            if mods and r["modality"].upper() not in mods:
                continue
            if category and r["category"] != category:
                continue
            if patient and r["patient"].upper() != patient.upper():
                continue
            if text and text.lower() not in (r["series_description"] + " " + r["protocol_name"]).lower():
                continue
            fol = folder_of(r["id"])
            if folder and not (in_folder(fol, folder) or (not exact_folder and folder.lower() in fol.lower())):
                continue
            if wanted and not wanted & set(C.plan_names(r["id"])):
                continue
            if conds and not all(v in str(head(r["id"]).get(k, "") or "").lower() for k, v in conds):
                continue
            pl = plan_label(r["id"])
            prot = r["protocol_name"] if r["protocol_name"] and r["protocol_name"] != r["series_description"] else ""
            refs = rt_refs(r["id"])
            if r["modality"] == "RTDOSE":
                size = f"dose grid {r['frames']} planes" if r["frames"] else "dose grid"
            elif r["modality"] in ("RTSTRUCT", "RTPLAN", "SR", "PR", "KO", "REG"):
                size = f"{r['n_files']} file" + ("s" if r["n_files"] != 1 else "")
            elif r["frames"] and r["n_files"] == 1:
                size = f"1 multi-frame file, {r['frames']} frames"
            else:
                size = f"slices={r['n_files']}"
            ids.append(r["id"])
            out.append(f"{r['id']} | {r['modality']} | {r['category']} | {r['series_description'] or '-'}"
                       f"{' / ' + prot if prot else ''} | {size}"
                       f"{' | thick=' + r['slice_thickness'] if r['slice_thickness'] else ''}"
                       f" | plan={pl or '?'}{' | refs=' + ','.join(refs) if refs else ''} | folder={fol}"
                       f"{' | ' + r['part'] if r.get('part') else ''}"
                       f"{' | PHI-flag' if r['phi_in_text'] else ''}")
        if not out:
            used = [k for k, v in (("modality", modality), ("category", category), ("text", text),
                                   ("patient", patient), ("folder", folder), ("plan", plan), ("where", where)) if v]
            msg = f"no series matches {', '.join(used) or 'the filters'} ({len(rows)} series in all) - try fewer filters"
            if folder:
                msg += ". Folders: " + ", ".join(sorted({folder_of(r["id"]) for r in rows})[:60])
            return msg
        more = f"\n... {len(out) - 80} more (use filters)" if len(out) > 80 else ""
        counts = {}
        for sid in ids:
            counts[by_id[sid]["modality"]] = counts.get(by_id[sid]["modality"], 0) + 1
        head_ = f"{len(out)} series (" + ", ".join(f"{v} {k}" for k, v in sorted(counts.items())) + ")"
        shown = {p_ for sid in ids for p_ in C.plan_of.get(sid, [])}
        unassigned = sum(1 for sid in ids if not C.plan_of.get(sid))
        if shown:
            order = sorted(shown, key=lambda p_: (C.plans[p_]["patient"], C.plans[p_]["order"]))
            head_ += (f"\n{len(shown)} plans (one per structure set; ordered by date, day = days after the "
                      f"patient's first plan; use the names for plan= / structure_set=):\n" +
                      "\n".join("  " + C.describe_plan(p_) + f", {len([x for x in C.members(p_) if x in ids])} "
                                 f"series" for p_ in order[:60]) +
                      (f"\n  ({unassigned} series without a plan: plan=?)" if unassigned else ""))
        return head_ + "\n" + "\n".join(out[:80]) + more + not_dicom_note

    @tool("get_series_details",
          "Header fields of one series: technical fields (TR/TE, slice thickness, orientation, kVp, kernel ...), "
          "its plan and how that was found, what it references and what references it. tags='Keyword1, "
          "Keyword2' reads any other DICOM fields (sequences are summarised). Identifying fields are never shown.",
          {"type": "object", "properties": {
              "series_id": {"type": "string"},
              "tags": {"type": "string", "description": "optional DICOM keywords, comma-separated, e.g. "
                                                        "'DoseSummationType, DoseComment, RTPlanLabel'"}},
           "required": ["series_id"]})
    def get_series_details(series_id, tags=None):
        if series_id not in by_id:
            return f"unknown series id {series_id}"
        r = by_id[series_id]
        ds, n = read_mid(series_id)
        d = {"id": series_id, "category": r["category"], "sop_class": r["sop_name"],
             "description": r["series_description"], "protocol": r["protocol_name"], "files": n,
             "folder": folder_of(series_id)}
        refs = rt_refs(series_id)
        if refs:
            d["references"] = refs
        back = [f"{s_} ({by_id[s_]['modality']})" for s_, _ in C.referenced_by(series_id)]
        if back:
            d["referenced_by"] = back
        if C.plan_of.get(series_id):
            d["plan"] = plan_label(series_id)
            d["plan_found_by"] = C.how[series_id]
            d["other_series_of_this_plan"] = [x for p_ in C.plan_of[series_id] for x in C.members(p_)
                                              if x != series_id]
        if tags:
            for kw in [x.strip() for x in re.split(r"[,;\s]+", tags) if x.strip()]:
                if not pydicom.datadict.tag_for_keyword(kw):
                    d[kw] = "(not a DICOM keyword)"
                    continue
                v = tag_value(ds, kw)
                d[kw] = v if v is not None else "(not in this series)"
            return json.dumps(d, ensure_ascii=False)
        for t in SAFE_TAGS:
            v = S.s(ds, t)
            if v:
                d[t] = v[:80]
        iop = ds.get("ImageOrientationPatient")
        if iop is not None and len(iop) == 6:
            nv = np.cross(np.array(iop[:3], float), np.array(iop[3:], float))
            d["orientation"] = ["sagittal", "coronal", "axial"][int(np.argmax(np.abs(nv)))]
        return json.dumps(d, ensure_ascii=False)

    @tool("lookup_uid",
          "Look up a UID in the DICOM standard dictionary (offline): what a SOP class UID means (CT image, RT "
          "plan, treatment record ...) and its category here, what a transfer syntax is (compressed, lossy), "
          "well-known frames of reference. Also searches by words, e.g. 'RT treatment record' or 'JPEG 2000'. "
          "Instance UIDs (Study/Series/SOP Instance, Frame of Reference) are not in the dictionary.",
          {"type": "object", "properties": {"query": {"type": "string",
                                                      "description": "a UID, or words of its name"}},
           "required": ["query"]})
    def lookup_uid(query):
        res = U.lookup(query)
        uid = res.get("uid")
        if uid and res.get("type") == "SOP Class":
            used = [r["id"] for r in rows if r.get("sop_class_uid") == uid]
            res["series_in_this_case"] = used[:20] if used else "none"
        return json.dumps(res, ensure_ascii=False)

    @tool("show_journal",
          "The operation log of this case: which steps ran (tool, arguments, approval, time), which files they "
          "created or replaced, and what was undone. Use it for questions like 'what did you do?', 'what has "
          "been changed?'. Undoing is done by the user in the console menu, not by you.",
          {"type": "object", "properties": {
              "last": {"type": "integer", "description": "number of newest entries (default 20)"},
              "writes_only": {"type": "boolean", "description": "only steps that wrote files (default false)"}}})
    def show_journal(last=20, writes_only=False):
        case = L.case_dir(root)
        if not case:
            return "no operation log: this folder is not a case in the session space"
        j = J.Journal(case)
        text = j.summary(int(last or 20), kinds=("write", "cli") if writes_only else None)
        nxt = j.last_undoable()
        return text + ("\n\nnext undo (console menu): " + j.describe(nxt) if nxt else "")

    @tool("view_thumbnail", "Look at the middle image of a series (returned to you as a picture).",
          {"type": "object", "properties": {"series_id": {"type": "string"}}, "required": ["series_id"]})
    def view_thumbnail(series_id):
        if series_id not in by_id:
            return f"unknown series id {series_id}"
        try:
            ds, _ = read_mid(series_id, pixels=True)
            a = ds.pixel_array
        except Exception as e:
            return f"no viewable image in this series ({type(e).__name__})"
        if a.ndim == 4 or (a.ndim == 3 and a.shape[-1] not in (3, 4)):
            a = a[a.shape[0] // 2]
        a = a.astype(float)
        if a.ndim == 2:
            try:
                from pydicom.pixels import apply_voi_lut
                a = apply_voi_lut(a, ds).astype(float)
            except Exception:
                pass
            lo, hi = np.percentile(a, (1, 99))
            a = np.clip((a - lo) / max(hi - lo, 1e-6), 0, 1) * 255
            if S.s(ds, "PhotometricInterpretation") == "MONOCHROME1":
                a = 255 - a
        from PIL import Image
        img = Image.fromarray(a.astype(np.uint8)[..., :3] if a.ndim == 3 else a.astype(np.uint8))
        img.thumbnail((448, 448))
        buf = io.BytesIO()
        img.convert("RGB").save(buf, format="PNG")
        return ToolResult(f"thumbnail of {series_id} attached ({img.size[0]}x{img.size[1]})",
                          ["data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()])

    ID_FIELDS = ["PatientName", "PatientID", "OtherPatientIDs", "PatientBirthDate", "PatientSex", "PatientAge",
                 "PatientAddress", "PatientTelephoneNumbers", "AccessionNumber", "InstitutionName",
                 "InstitutionAddress", "ReferringPhysicianName", "PerformingPhysicianName", "OperatorsName",
                 "PhysiciansOfRecord", "ReviewerName", "StationName", "DeviceSerialNumber", "StudyDate",
                 "SeriesDate", "AcquisitionDate", "StudyID"]

    @tool("check_identifiers",
          "Check whether the files contain personal identifiers: patient name, ID, birth date, address, accession, "
          "institution, staff names, device serial, dates, private tags. Reports which fields are filled and in how "
          "many series - never the values. Use it for EVERY question about names, IDs, birth dates or anonymization; "
          "the P001-style ids are only labels of this tool, the files themselves may still contain identifiers.")
    def check_identifiers():
        filled = {f: 0 for f in ID_FIELDS}
        other_pn, private, removed, shapes, n = 0, 0, 0, {}, 0
        for sid in files:
            try:
                ds = head(sid)
            except Exception:
                continue
            n += 1
            for f in ID_FIELDS:
                if str(ds.get(f, "") or "").strip():
                    filled[f] += 1
            if str(ds.get("PatientIdentityRemoved", "")).upper() == "YES":
                removed += 1
            pn = str(ds.get("PatientName", "") or "").strip()
            if pn:   # describe the form of the name, never the name itself
                shape = ("code-like (digits / hex)" if re.search(r"\d", pn) or re.fullmatch(r"[0-9a-f-]{16,}", pn)
                         else "starts with ANON" if pn.upper().startswith("ANON")
                         else "looks like a person's name (letters, family^given)")
                shapes[shape] = shapes.get(shape, 0) + 1
            for el in ds.iterall():
                if el.tag.is_private:
                    private += 1
                    break
                if el.VR == "PN" and el.keyword not in ID_FIELDS and str(el.value or "").strip():
                    other_pn += 1
                    break
        lines = [f"{n} series checked (one file each); values are never shown"]
        hit = [f"{f}: filled in {c} of {n} series" for f, c in filled.items() if c]
        lines += hit or ["no identifying field is filled"]
        if shapes:
            lines.append("PatientName form: " + "; ".join(f"{k} in {v} series" for k, v in shapes.items()))
        if other_pn:
            lines.append(f"other person-name fields filled in {other_pn} series")
        lines.append(f"private tags in {private} series; PatientIdentityRemoved=YES in {removed} series")
        strong = [f for f in ("PatientBirthDate", "PatientAddress", "PatientTelephoneNumbers", "OtherPatientIDs")
                  if filled[f]]
        if any(k.startswith("looks like a person") for k in shapes):
            strong.insert(0, "PatientName (name-like)")
        weak = [f for f in ("PatientName", "PatientID", "AccessionNumber") if filled[f] and not
                (f == "PatientName" and strong and strong[0].startswith("PatientName"))]
        if strong:
            verdict = ("contains direct patient identifiers (" + ", ".join(strong) + ") - treat the data as "
                       "identifiable")
        elif weak:
            verdict = ("contains " + ", ".join(weak) + " - these may be pseudonyms or real identifiers; "
                       "the files are not proven anonymous")
        else:
            verdict = "no patient identifiers found in the checked headers"
        nd_lines, nd_hit = K.non_dicom_identifiers(root, res.get("non_dicom_files") or [], all_tokens)
        if nd_lines:
            lines += ["outside DICOM (not touched by DICOM anonymization):"] + ["  " + x for x in nd_lines]
            if nd_hit:
                verdict += ("; non-DICOM files (e.g. XVI .INI/.XML) still hold identifying values - "
                            "the case is not anonymous as a whole")
        lines.append("verdict: " + verdict)
        return "\n".join(lines)

    from . import structnames as N
    names_map, _ = N.load_mapping(params.get("structure_names"))

    @tool("list_structures",
          "List the structures (ROI names) of an RTSTRUCT series with their standard AAPM TG-263 name and how "
          "sure the mapping is (standard/mapping/synonym = sure, target/helper = review, unmapped = kept as is).",
          {"type": "object", "properties": {"series_id": {"type": "string", "description": "plan name (as list_series shows it) or RTSTRUCT series id"}},
           "required": ["series_id"]})
    def list_structures(series_id):
        asked = series_id
        p_ = C.plan_by_name(series_id)
        if p_ is not None:
            series_id = next((x for x in [p_] + C.members(p_) if by_id.get(x, {}).get("modality") == "RTSTRUCT"),
                             None)
            if series_id is None:
                return f"plan {asked} has no RTSTRUCT (no structures)"
        r = by_id.get(series_id)
        if not r:
            return f"unknown series id {series_id}"
        if r["modality"] != "RTSTRUCT":
            return f"{series_id} is {r['modality']}, not RTSTRUCT"
        lines = [f"[{series_id} {plan_label(series_id)}]"] if plan_label(series_id) else []
        for path in files[series_id]:
            try:
                names = N.rtstruct_roi_names(os.path.join(root, path))
            except Exception as e:
                return f"cannot read RTSTRUCT ({type(e).__name__})"
            for x in N.standardize_all(names, names_map):
                lines.append(f"{x['original']} -> {x['standard']} [{x['status']}] {x['note']}".rstrip())
        n = len(lines) - (1 if lines and lines[0].startswith("[") else 0)
        return f"{n} structures:\n" + "\n".join(lines)

    # ---- write tool: organize (output path fixed by config, never chosen by the model)
    out_dir = os.path.abspath(os.path.expanduser(params.get("output") or L.out(root, "organized")))
    from . import organize as O
    state = {"plan": None}
    OVERWRITE = {"type": "boolean", "description": "true = replace an earlier result in that folder (only when the "
                                                   "user asked for a new run; the earlier result goes to the recycle "
                                                   "bin, the user must approve)"}

    def prepare_out(out, overwrite):
        """'' if the folder can be written. An earlier result is replaced only with overwrite=true
        (inside the case folder only, never the originals); it is moved to the recycle bin, not deleted."""
        err = O.check_output(root, out)
        if err.startswith("output folder is not empty") and overwrite:
            case = L.case_dir(root)
            if case and os.path.commonpath([case, out]) == case and os.path.abspath(out) != os.path.abspath(case):
                J.move_to_trash(case, out, os.path.basename(out))
                return ""
        if err.startswith("output folder is not empty"):
            return err + " (an earlier result) - call again with overwrite=true to replace it"
        return err

    @tool("organize_dicom",
          f"Copy all DICOM files into a clean Patient/Study/Series folder structure at {out_dir}. "
          "Originals are not changed. Call with dry_run=true first to see the plan; "
          "dry_run=false performs the copy.",
          {"type": "object", "properties": {
              "dry_run": {"type": "boolean", "description": "true = only show the plan (default)"},
              "overwrite": OVERWRITE}},
          read_only=False, safe_when=lambda a: a.get("dry_run", True) is not False,
          deletes=lambda a: a.get("dry_run", True) is False and bool(a.get("overwrite")))
    def organize_dicom(dry_run=True, overwrite=False):
        if state["plan"] is None:
            state["plan"] = O.make_plan(root, res, tree, rows, files)
        text = O.describe_plan(state["plan"], out_dir)
        if dry_run is not False:
            err = O.check_output(root, out_dir)
            return text + (f"\n\nWARNING: {err}" if err else "\n\n(dry run - nothing copied)")
        err = prepare_out(out_dir, overwrite)
        if err:
            return f"cannot organize: {err}"
        r = O.execute(state["plan"], out_dir, mask=redact)
        return (f"done: {r['copied']} files copied to {r['out']}, {r['duplicates']} duplicates skipped, "
                f"{len(r['failed'])} failed verification. manifest.csv and summary.txt written.")

    # ---- write tool: anonymized DICOM copy
    anon_dir = os.path.abspath(os.path.expanduser(params.get("anon_output") or L.out(root, "anonymized")))
    from . import anonymize as A

    @tool("anonymize_dicom",
          f"Write an anonymized DICOM copy (Patient/Study/Series folders) to {anon_dir}. Uses dicognito plus "
          "extra rules; every output file is re-checked. Pixel data unchanged. dry_run=true shows the plan; "
          "dry_run=false writes.",
          {"type": "object", "properties": {"dry_run": {"type": "boolean", "description": "true = only show plan"},
                                            "overwrite": OVERWRITE}},
          read_only=False, safe_when=lambda a: a.get("dry_run", True) is not False,
          deletes=lambda a: a.get("dry_run", True) is False and bool(a.get("overwrite")))
    def anonymize_dicom(dry_run=True, overwrite=False):
        plan = O.make_plan(root, res, tree, rows, files, include_year=False)
        if dry_run is not False:
            err = O.check_output(root, anon_dir)
            return (O.describe_plan(plan, anon_dir) + "\n\nnames/IDs replaced, dates shifted, UIDs remapped, "
                    "free text masked, private tags removed. Pixel data unchanged."
                    + (f"\nWARNING: {err}" if err else "\n(dry run - nothing written)"))
        err = prepare_out(anon_dir, overwrite)
        if err:
            return f"cannot anonymize: {err}"
        r = A.run(root, anon_dir, res, tree, rows, files)
        nd = len(res.get("non_dicom_files") or [])
        return (f"done: {r['written']} files written to {r['out']}; verification problems: {len(r['problems'])}; "
                f"failed: {len(r['failed'])}; series to review for burned-in text: {len(r['risky_series'])}; "
                f"reference links kept: {r['chain']['kept']} of {r['chain']['total']}"
                + (f" ({len(r['chain']['lost'])} LOST)" if r["chain"]["lost"] else "")
                + (f", {r['chain']['broken_before']} already broken in the original" if r["chain"]["broken_before"]
                   else "")
                + (f"; {nd} non-DICOM files NOT anonymized and not copied (e.g. XVI .INI - may hold identifiers)"
                   if nd else "") + ". Details in anonymization_report.txt.")

    # ---- Elekta XVI CBCT (not DICOM) and dataset checks
    xv_state = {}
    cts = [r for r in rows if r["modality"] == "CT" and r["category"] in ("image", "derived_image")]

    def xvi_data():
        """XVI scans, reference CT sets and the DICOM CT each CBCT belongs to (read once)."""
        if "xv" not in xv_state:
            xv = X.find(root)
            table, seen = {}, {}
            for r in cts:
                i = C.inst_by_path.get(files[r["id"]][0], {})
                for u in (i.get("series_uid"), i.get("for_uid"), i.get("study_uid")):
                    if u:
                        seen.setdefault(u, set()).add(r["id"])
            table = {u: next(iter(v)) for u, v in seen.items() if len(v) == 1}    # unique UIDs only

            def cts_in(fol):
                return [r["id"] for r in cts if in_folder(folder_of(r["id"]), fol)]
            xv_state["xv"] = xv
            xv_state["match"] = [X.match_reference(s, xv["refs"], table, cts_in) for s in xv["scans"]]
        return xv_state["xv"], xv_state["match"]

    def ct_date(sid):
        """Study date of a CT, or None when its dates were shifted by an anonymizer (not comparable)."""
        ds = head(sid)
        if str(ds.get("PatientIdentityRemoved", "")).upper() == "YES" or "DeidentificationMethod" in ds:
            return None
        return K._date(ds.get("StudyDate", ""))

    def scan_ids(q, n):
        q = str(q or "all").strip()
        if q.lower() == "all":
            return list(range(n)), []
        idx, bad = [], []
        for x in [y.strip().upper() for y in q.split(",") if y.strip()]:
            m = re.fullmatch(r"X?0*(\d+)", x)
            if m and 1 <= int(m.group(1)) <= n:
                idx.append(int(m.group(1)) - 1)
            else:
                bad.append(x)
        return idx, bad

    @tool("list_xvi",
          "CBCT scans of an Elekta XVI system (not DICOM: .SCAN volumes, .INI files): one line each with id "
          "(X01 ...), folder, size, file state (complete / truncated / compressed), the DICOM CT it was matched "
          "to (from the ReferenceUID in its INI) and how, days after that CT, and the clinical match (shift in "
          "cm, rotation in degrees, approved or not). Also the reference CT sets (CT_SET) with the structures XVI "
          "copied from the planning system, and problems found. XVI grey values are not HU.")
    def list_xvi():
        xv, match = xvi_data()
        if not xv["scans"] and not xv["refs"]:
            return "no XVI data in this case (no .SCAN or .REFSCAN files)"
        lines = [f"{len(xv['scans'])} XVI CBCT scans (reconstructed volumes; .his projections are not read), "
                 f"{len(xv['refs'])} reference CT sets"]
        for k, s in enumerate(xv["scans"]):
            ch, sid, how = s["check"], match[k][0], match[k][1]
            dims = "x".join(map(str, ch["dims"] or [])) or "?"
            state = "complete" if ch["ok"] else ch["problem"]
            if ch["ok"] and ch.get("compressed"):
                state += " (NKI compressed)"
            d, c = s.get("date"), ct_date(sid) if sid else None
            when = (f"day {(d - c).days:+d} after the CT" if d and c else
                    "days to the CT unknown (CT dates shifted by anonymization)" if d and sid else "")
            al = s["align"].split(",")
            mt = ""
            if len(al) >= 6:
                mt = (f"clinical match T {','.join(x.strip() for x in al[:3])} cm R "
                      f"{','.join(x.strip() for x in al[3:6])} deg ({'approved' if s['approved'] else 'not approved'}"
                      f"{', ' + s['protocol'] if s['protocol'] else ''})")
            ph = f"4D, {s['phases']} phases" if s["phases"] not in ("", "0", "1") else ""
            lines.append(" | ".join(x for x in [f"X{k + 1:02d}", redact(s["folder"]), dims, state,
                                                f"reference: {sid or '-'} ({how})", when, mt, ph] if x))
        for r in xv["refs"].values():
            ch = r["check"]
            ct = [match[k][0] for k, s in enumerate(xv["scans"]) if match[k][2] is r and match[k][0]]
            names = X.delineation_names(r["delineation"]) if r["delineation"] else []
            lines.append(f"reference set {redact(r['folder'])}: REFSCAN {'x'.join(map(str, ch['dims'] or []))} "
                         f"{'complete' if ch['ok'] else ch['problem']}, {r['dicom_files']} DICOM slices"
                         f"{', DICOM CT ' + ct[0] if ct else ''}"
                         + (f", {len(names)} structures copied from the planning CT (XVI .DELINEATION, not "
                            f"drawn on the CBCT): {', '.join(names[:25])}" if names else ""))
        probs = K.xvi_consistency(xv, match, {sid: ct_date(sid) for sid, *_ in match if sid})
        if probs:
            lines.append("problems:\n" + "\n".join("  ! " + p for p in probs))
        lines.append("note: XVI grey values are not HU; the clinical match is a set-up correction near the target "
                     "(may include couch limits), not a global registration. The geometry (CBCT vs CT) is checked "
                     "only when export_xvi writes a scan - nothing here is a geometry check.")
        return "\n".join(lines)

    @tool("check_dataset",
          "Check the whole case for problems before using it: truncated or unreadable files (DICOM and XVI), "
          "duplicates (same files or same patient in several folders, folders like 'X_old'), objects of one plan "
          "that do not fit together (other patient, other body part, far apart in time), broken or cut-off UID "
          "references, CBCT whose reference CT is missing or from another course, files that are not DICOM.")
    def check_dataset():
        out = []
        trunc = K.truncated_dicom(root, res["instances"])
        if trunc:
            out.append(f"truncated DICOM files (pixel data incomplete): {len(trunc)} - " +
                       "; ".join(f"{redact(p)} ({pc:.0f}%)" for p, pc in trunc[:10]))
        if res.get("unreadable"):
            out.append(f"DICOM files whose header cannot be read: {len(res['unreadable'])} - " +
                       "; ".join(redact(x) for x in res["unreadable"][:10]))
        dup, tops = K.duplicates(res["instances"], rows)
        twins = K.name_twins(tops | {K.top_folder(f) for f in (res.get("non_dicom_by_folder") or {})})
        out += [f"duplicate: {x}" for x in dup]
        out += [f"duplicate?: folder {a} looks like a second copy of {b}" for a, b in twins]
        out += [f"consistency: {x}" for x in K.consistency(C, rows, by_id)]
        broken = [(sid, k) for sid in by_id for k in C.broken_refs(sid)]
        if broken:
            out.append(f"broken references: {len(broken)} (" + ", ".join(f"{s} -> {k}" for s, k in broken[:12]) +
                       ") - the referenced object is not in this data")
        cut = {s: n for s, n in C.truncated_refs.items() if n}
        if cut:
            out.append("cut-off UIDs: references matched by the start of the UID only in " +
                       ", ".join(f"{s} ({n})" for s, n in sorted(cut.items())))
        xv, match = xvi_data()
        if xv["scans"] or xv["refs"]:
            out += [f"XVI: {x}" for x in K.xvi_consistency(xv, match, {sid: ct_date(sid) for sid, *_ in match if sid})]
        nd = res.get("non_dicom_by_folder") or {}
        n_nd = sum(sum(v.values()) for v in nd.values())
        head_ = (f"checked {len(rows)} series, {len(res['instances'])} DICOM files"
                 + (f", {len(xv['scans'])} XVI CBCT" if xv["scans"] else "")
                 + (f"; {n_nd} files are not DICOM (see list_series / list_xvi)" if n_nd else ""))
        return head_ + ("\n" + "\n".join("! " + x for x in out) if out else "\nno problems found")

    xvi_dir = os.path.abspath(os.path.expanduser(params.get("xvi_output") or L.out(root, "xvi")))

    @tool("export_xvi",
          f"Export XVI CBCT volumes (.SCAN) to MHA in the coordinates of their DICOM reference CT, into {xvi_dir}: "
          "raw XVI grey values (NOT HU), plus a JSON file (matrices, how the CT was found, checks) and a QC picture "
          "(CT/CBCT checkerboard). alignment='scanner' (default) = as scanned on the couch; 'clinical' = after the "
          "clinical match. Every export checks the geometry against the CT (REFSCAN grid, correlation inside the "
          "CBCT field of view) and says if it fails. dry_run=true shows the plan; dry_run=false writes.",
          {"type": "object", "properties": {
              "scans": {"type": "string", "description": "XVI ids from list_xvi, e.g. 'X01,X03', or 'all' (default)"},
              "alignment": {"type": "string", "enum": ["scanner", "clinical"]},
              "dry_run": {"type": "boolean", "description": "true = only show plan"},
              "overwrite": OVERWRITE}},
          read_only=False, safe_when=lambda a: a.get("dry_run", True) is not False,
          deletes=lambda a: a.get("dry_run", True) is False and bool(a.get("overwrite")))
    def export_xvi(scans="all", alignment="scanner", dry_run=True, overwrite=False):
        xv, match = xvi_data()
        if not xv["scans"]:
            return "no XVI CBCT (.SCAN) in this case"
        idx, bad = scan_ids(scans, len(xv["scans"]))
        if bad or not idx:
            return f"unknown XVI id(s) {', '.join(bad) or scans} - ids are X01..X{len(xv['scans']):02d} (list_xvi)"
        al = "clinical" if str(alignment).lower().startswith("clin") else "scanner"
        plan = []
        for k in idx:
            s, (sid, how, _r) = xv["scans"][k], match[k]
            if not s["check"]["ok"]:
                plan.append(f"X{k + 1:02d}: skipped - {s['check']['problem']}")
            elif s["unmatched"] is None:
                plan.append(f"X{k + 1:02d}: skipped - no geometry in its INI (OnlineToRefTransform missing)")
            else:
                plan.append(f"X{k + 1:02d} -> X{k + 1:02d}_cbct.mha on {sid or 'no DICOM CT (XVI frame, unchecked)'} "
                            f"({how}), alignment {al}")
        if dry_run is not False:
            err = O.check_output(root, xvi_dir)
            return ("\n".join(plan) + "\nvalues stay raw XVI grey values (not HU)" +
                    (f"\nWARNING: {err}" if err else "\n(dry run - nothing written)"))
        err = prepare_out(xvi_dir, overwrite)
        if err:
            return f"cannot export: {err}"
        r = XE.run(root, xvi_dir, xv, match, idx, al, files, C.inst_by_path)
        return (f"done: {r['written']} CBCT written to {xvi_dir}, {r['skipped']} skipped.\n" +
                "\n".join(r["lines"]) + "\nDetails in xvi_report.txt; QC pictures X??_qc.png.")

    # ---- write tool: MHA export with plastimatch
    mha_dir = os.path.abspath(os.path.expanduser(params.get("mha_output") or L.out(root, "mha")))
    from . import export_mha as E

    def scope_ids(scope):
        """Series ids for an export scope (plans, folders, ids) plus the images its RTSTRUCTs name.
        Returns (ids, unknown parts)."""
        ids, bad = set(), []
        for p in [x.strip() for x in str(scope).split(",") if x.strip()]:
            hit = {p} if p in by_id else {r["id"] for r in rows
                                          if p.lower() in [n_.lower() for n_ in C.plan_names(r["id"])]}
            hit = hit or {r["id"] for r in rows if in_folder(folder_of(r["id"]), p)}
            ids |= hit
            if not hit:
                bad.append(p)
        for sid in list(ids):
            if by_id[sid]["modality"] == "RTSTRUCT":
                ids |= {x for x in own_refs(sid) if x in by_id}
        return ids, bad

    @tool("export_mha",
          f"Convert image series to MHA and RTSTRUCTs to one MHA mask per structure (plastimatch), into {mha_dir}. "
          "Each RTSTRUCT is put on the image series it references (found automatically) - normally leave "
          "reference_series_id out. reference_modality='CT' or 'MR' puts the masks on the CT or MR of the same "
          "plan instead (use it when the user asks for CT or MR). Pass reference_series_id only when the export "
          "says a reference was not found. dry_run=true shows the plan; dry_run=false writes.",
          {"type": "object", "properties": {
              "dry_run": {"type": "boolean", "description": "true = only show plan"},
              "reference_modality": {"type": "string", "enum": ["auto", "CT", "MR"],
                                     "description": "auto (default) = the series each RTSTRUCT names; CT or MR = "
                                                    "that modality from the same plan folder"},
              "reference_series_id": {"type": "string", "description": "optional fallback image series id, used "
                                      "only for RTSTRUCTs whose own referenced series is missing"},
              "scope": {"type": "string", "description": "optional: export only part of the case - plan names as "
                                                         "list_series shows them, a folder path ('Fx6/FD') or "
                                                         "folder name ('FD' = all such folders), or series ids; "
                                                         "several comma-separated. Without it: everything."},
              "overwrite": OVERWRITE}},
          read_only=False, safe_when=lambda a: a.get("dry_run", True) is not False,
          deletes=lambda a: a.get("dry_run", True) is False and bool(a.get("overwrite")))
    def export_mha(dry_run=True, reference_series_id=None, reference_modality="auto", overwrite=False, scope=None):
        if reference_series_id and reference_series_id not in by_id:
            return f"unknown series id {reference_series_id}"
        only = None
        if scope:
            only, bad = scope_ids(scope)
            if bad or not only:
                fols = sorted({folder_of(r["id"]) for r in rows})
                return (f"NOT RUN: scope '{', '.join(bad) or scope}' matches nothing. Plans: "
                        f"{', '.join(plan_names()) or 'none'}. Folders: {', '.join(fols[:60])}. Series ids from "
                        f"list_series also work.")
        mod =(reference_modality or "auto").upper().replace("MRI", "MR")
        if mod not in ("AUTO", "CT", "MR"):
            return "reference_modality must be auto, CT or MR"
        refs = {"*": reference_series_id} if reference_series_id else {}
        err = O.check_output(root, mha_dir) if dry_run is not False else prepare_out(mha_dir, overwrite)
        if dry_run is not False:
            return E.describe([r for r in rows if only is None or r["id"] in only], mha_dir, root=root, files=files,
                              inst_by_path=C.inst_by_path, references=refs,
                              reference_modality=None if mod == "AUTO" else mod) + \
                (f"\nscope: {scope} ({len(only)} series)" if only else "") + \
                f"\nreference for RTSTRUCT: {'each its own series' if mod == 'AUTO' else mod + ' of the same plan'}" + \
                (f" (fallback {reference_series_id})" if refs else "") + \
                (f"\nWARNING: {err}" if err else "\n(dry run - nothing written)")
        if err:
            return f"cannot export: {err}"
        r = E.run(root, mha_dir, res, tree, rows, files, references=refs, redact=redact, only=only,
                  mapping_path=params.get("structure_names"),
                  reference_modality=None if mod == "AUTO" else mod)
        return (f"done: {r['images']} images, {r['rtstructs']} RTSTRUCTs ({'; '.join(r['rt_details']) or '-'}), "
                f"{r['skipped']} skipped, {len(r['failed'])} failed. See export_report.txt in {r['out']}.")

    # ---- structure tools on the MHA export (deterministic: merge, margins, stats, Dice, dose, labels, ...)
    derived_dir = os.path.abspath(os.path.expanduser(params.get("derived_output") or L.out(root, "structures")))
    from . import mha_tools as MT
    from . import structure_ops as OPS

    def export():
        try:
            ex = MT.Export(mha_dir, derived=derived_dir)
        except FileNotFoundError:
            return None, ("no MHA export yet - the structure tools work on it. Ask the user whether to run "
                          "export_mha (show its dry run first).")
        for s in ex.structures:
            s["plan"] = plan_label(s["rtstruct"])
        return ex, None

    def pick_sets(ex, structure_set):
        """Keep only the structures of one plan/fraction: an RTSTRUCT id, a folder part like 'Fx30', or
        'baseline' (the folder without a fraction number). Returns (export, error)."""
        if not structure_set:
            return ex, None
        q = str(structure_set).strip()
        sets = sorted({s["rtstruct"] for s in ex.structures if s["rtstruct"] in by_id})
        parts = [x.strip() for x in q.split(",") if x.strip()]
        keep = {rt for rt in sets if rt in parts or plan_label(rt) in parts}
        if not keep:
            return None, (f"no structure set matches '{q}'. Structure sets: " +
                          ", ".join(f"{rt} ({plan_label(rt)})" for rt in sets))
        import copy
        ex2 = copy.copy(ex)
        ex2.structures = [s for s in ex.structures if s["rtstruct"] in keep]
        return ex2, None

    def num(s):
        v = [float(x) for x in str(s).split(",") if x.strip()]
        return v[0] if len(v) == 1 else v

    def guarded(fn):
        """Common wrapper: export must exist, structure_set narrows to one plan, errors become text."""
        def run(*a, structure_set=None, **k):
            ex, err = export()
            if err:
                return err
            ex, err = pick_sets(ex, structure_set)
            if err:
                return err
            try:
                out = fn(ex, *a, **k)
            except (ValueError, FileExistsError) as e:
                return f"not done: {e}"
            if isinstance(out, tuple):
                text, written = out
                return text + (f"\n{len(written)} file(s) written in {derived_dir}" if written else "")
            return out
        return run

    SEL = {"type": "string", "description": "structure name (TG-263 or original) or pattern like 'GTV*'; "
                                            "several with ','. 'OARS' = all organs at risk, 'TARGETS' = all "
                                            "GTV/CTV/ITV/PTV"}
    PAT = {"type": "string", "description": "optional patient, e.g. P001"}
    SET = {"type": "string", "description": "one plan only: a plan name as list_series shows it, or an RTSTRUCT id "
                                            "(several: comma-separated). Without it every structure set is included."}
    SETS_NOTE = (" Works on the existing MHA export. Each result line starts with [RTSTRUCT plan]; one call covers "
                 "all structure sets (or pass structure_set).")

    def with_sets_note(text):
        """Results from several structure sets are different plans: say so in the result itself."""
        sets = sorted(set(re.findall(r"\[(P\d{3}-S\d{2}-\d{2,3})\b", text or "")))
        if len(sets) > 1:
            text += (f"\n({len(sets)} structure sets = {len(sets)} different plans: report each line with its "
                     "plan; never add values of different plans together)")
        return text

    dose_by_plan = {}                          # plan id -> the one RTDOSE of that plan
    for r in rows:
        if r["modality"] == "RTDOSE":
            for p_ in C.plan_of.get(r["id"], []):
                dose_by_plan.setdefault(p_, []).append(r["id"])
    dose_by_plan = {k: v[0] for k, v in dose_by_plan.items() if len(v) == 1}

    def own_structure_set(sid):
        """The structure set of the plan a series belongs to, or None (a plan can be an RT plan of its own)."""
        return next((p_ for p_ in C.plan_of.get(sid, []) if by_id.get(p_, {}).get("modality") == "RTSTRUCT"), None)

    @tool("measure_structures",
          "Measure structures. Without image_series_id: volume (ml), centroid, extent, number of parts. With an "
          "image: HU statistics inside each structure; with an RTDOSE: dose metrics (Dmean, D98/D95/D50/D2, Vx). "
          "image_series_id='plan_dose' = for each structure the RTDOSE of its own plan (usual for dose questions). "
          "A given RTDOSE is used only with the structure set of its own plan." + SETS_NOTE,
          {"type": "object", "properties": {
              "select": SEL, "image_series_id": {"type": "string", "description": "optional: series id, or "
                                                                                  "'plan_dose'"},
              "v_levels": {"type": "string", "description": "dose levels in Gy for Vx, e.g. '20,30'"},
              "structure_set": SET, "patient": PAT}, "required": ["select"]})
    def measure_structures(select, image_series_id=None, v_levels="", structure_set=None, patient=None):
        img = (image_series_id or "").strip()
        if not img:
            return with_sets_note(guarded(lambda ex: OPS.stats(ex, select, patient))(structure_set=structure_set))
        note = ""
        if img.lower() in ("plan_dose", "dose", "own_dose", "rtdose"):
            img = lambda s_: dose_by_plan.get(s_["rtstruct"])
        elif img in by_id and by_id[img]["modality"] == "RTDOSE" and not structure_set:
            same = own_structure_set(img)
            if same:
                structure_set = same
                note = f"(dose {img} is from {plan_label(img)}: used with its structure set {same})\n"
        v = tuple(float(x) for x in str(v_levels or "").split(",") if x.strip())
        out = guarded(lambda ex: OPS.values(ex, select, img or None, patient, v_levels=v))(
            structure_set=structure_set)
        return note + with_sets_note(out)

    @tool("compare_structures", "Dice, Jaccard, Hausdorff, HD95 and mean surface distance between two structures "
                                "(per structure set when both are in the same set)." + SETS_NOTE,
          {"type": "object", "properties": {"a": SEL, "b": SEL, "structure_set": SET, "patient": PAT},
           "required": ["a", "b"]})
    @guarded
    def compare_structures(ex, a, b, patient=None):
        return with_sets_note(OPS.compare(ex, a, b, patient))

    @tool("structure_op", f"Make a new structure from existing ones, saved in {derived_dir}: op=union / "
                          "intersection / minus (first minus the others), or op=expand (mm > 0 grows, mm < 0 "
                          "shrinks; 'x,y,z' for different margins). mm also adds a margin after union etc. "
                          "rtstruct=true also writes an RTSTRUCT. Example: all GTVs -> select='GTV*', name='GTV_all'.",
          {"type": "object", "properties": {
              "select": SEL, "op": {"type": "string", "enum": ["union", "intersection", "minus", "expand"]},
              "mm": {"type": "string", "description": "margin in mm: '5', '-3' or '5,5,10' (default 0)"},
              "name": {"type": "string", "description": "name of the new structure"},
              "rtstruct": {"type": "boolean"}, "structure_set": SET, "patient": PAT},
           "required": ["select", "op"]}, read_only=False)
    @guarded
    def structure_op(ex, select, op="union", mm="0", name=None, rtstruct=False, patient=None):
        m = num(mm or "0")
        if op == "expand" and not m:
            raise ValueError("op=expand needs mm (e.g. '5' or '-3')")
        if not name:
            label = ",".join(f"{x:g}" for x in m) if isinstance(m, list) else f"{m:+g}"
            name = f"{select.strip('*?')}{label}mm" if op == "expand" else f"{op}_{select.strip('*?')}"
        rt = OPS.rtstruct_writer(root, files, derived_dir) if rtstruct else None
        return OPS.merge(ex, derived_dir, select, name, "union" if op == "expand" else op, m, patient, rt)

    @tool("make_labelmap", "One multi-label file from several structures (e.g. for deep learning) + label table. "
                           "Later labels win where structures overlap.",
          {"type": "object", "properties": {
              "labels": {"type": "string", "description": "structures=value, e.g. 'PTV=1; GTV*=2' "
                                                          "(';' between labels)"},
              "name": {"type": "string"}, "structure_set": SET, "patient": PAT}, "required": ["labels"]}, read_only=False)
    @guarded
    def make_labelmap(ex, labels, name="labels", patient=None):
        return OPS.labelmap(ex, derived_dir, str(labels), name or "labels", patient)

    @tool("transform_images", "Write transformed copies of the exported images and masks: op=crop (to the box of "
                              "a structure plus margin_mm) or op=resample (to a new spacing in mm; linear for "
                              "images, nearest for masks).",
          {"type": "object", "properties": {
              "op": {"type": "string", "enum": ["crop", "resample"]},
              "select": {**SEL, "description": "op=crop: the structure to crop to"},
              "margin_mm": {"type": "number", "description": "op=crop: margin around the structure (default 20)"},
              "spacing": {"type": "string", "description": "op=resample: '1,1,1' or '2'"},
              "structure_set": SET, "patient": PAT}, "required": ["op"]}, read_only=False)
    @guarded
    def transform_images(ex, op, select=None, margin_mm=20, spacing=None, patient=None):
        if op == "crop":
            if not select:
                raise ValueError("op=crop needs select (the structure to crop to)")
            return OPS.crop(ex, derived_dir, select, float(margin_mm or 20), patient)
        if op == "resample":
            if not spacing:
                raise ValueError("op=resample needs spacing, e.g. '1,1,1'")
            sp = num(spacing)
            return OPS.resample_all(ex, derived_dir, sp if isinstance(sp, list) else [sp] * 3, patient)
        raise ValueError("op must be crop or resample")

    @tool("export_dvh", "Cumulative DVH (CSV) of structures for an RTDOSE series (used with the structure set "
                        "of the same plan unless structure_set says otherwise).",
          {"type": "object", "properties": {"select": SEL, "dose_series_id": {"type": "string"},
                                            "structure_set": SET, "patient": PAT},
           "required": ["select", "dose_series_id"]}, read_only=False)
    def export_dvh(select, dose_series_id, structure_set=None, patient=None):
        if not structure_set and dose_series_id in by_id:
            structure_set = own_structure_set(dose_series_id)
        return guarded(lambda ex: OPS.write_dvh(ex, derived_dir, select, dose_series_id, patient))(
            structure_set=structure_set)

    # allowed values from the data: offered to the model (enum) and checked by the harness before a tool runs
    list_series.choices = lambda: {"plan": plan_names()}
    list_series.multi = ("plan",)
    list_structures.choices = lambda: {"series_id": plan_names() + sorted(rts)}
    structure_tools = [measure_structures, compare_structures, structure_op, make_labelmap, transform_images,
                       export_dvh]
    for t_ in structure_tools:
        if "structure_set" in t_.parameters.get("properties", {}):
            t_.choices = lambda: {"structure_set": plan_names() + sorted(rts)}
            t_.multi = ("structure_set",)
    gl = params.get("glossary") or os.path.join(os.path.dirname(os.path.dirname(HERE_DIR)), "configs", "glossary.md")
    glossary = open(gl, encoding="utf-8").read() if os.path.isfile(gl) else ""

    n_st = sum(len(p["studies"]) for p in tree)
    return Toolset(name="dicom", tools=[list_series, get_series_details, lookup_uid, show_journal, view_thumbnail, list_structures,
                                        check_identifiers, check_dataset, list_xvi, organize_dicom,
                                        anonymize_dicom, export_mha, measure_structures, compare_structures,
                                        structure_op, make_labelmap, transform_images, export_dvh, export_xvi],
                   redact=redact, instructions=glossary,
                   describe=f"{len(tree)} patients, {n_st} studies, {len(rows)} series in {root}")

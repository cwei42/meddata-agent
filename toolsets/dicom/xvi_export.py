"""Export XVI CBCT volumes to MHA in the coordinates of their DICOM reference CT, with geometry checks.

Per scan: X01_cbct.mha (raw XVI grey values, NOT HU), X01.json (matrices, how the CT was found, checks),
X01_qc.png (CT/CBCT checkerboard in three planes). xvi_report.txt sums up. See xvi.py for the conventions.
"""
import datetime as dt
import json
import os

import numpy as np

from . import layout as L
from . import xvi as X


def read_ct(root, files, inst_by_path, sid):
    import SimpleITK as sitk
    paths = sorted(files[sid], key=lambda p: (inst_by_path.get(p, {}).get("slice_z") is None,
                                              inst_by_path.get(p, {}).get("slice_z") or 0))
    r = sitk.ImageSeriesReader()
    r.SetFileNames([os.path.join(root, p) for p in paths])
    return r.Execute()


def run(root, out, xv, match, idx, alignment, files, inst_by_path):
    import SimpleITK as sitk
    os.makedirs(out, exist_ok=True)
    cts, ref_checks, lines, report, qcs, orient = {}, {}, [], [], {}, {}
    written = skipped = 0
    for k in idx:
        s, (sid, how, ref) = xv["scans"][k], match[k]
        tag = f"X{k + 1:02d}"
        if not s["check"]["ok"] or s["unmatched"] is None:
            skipped += 1
            why = s["check"]["problem"] or "no geometry in its INI"
            lines.append(f"{tag}: skipped - {why}")
            continue
        try:
            arr, h, coords = X.read_volume(s["path"])
        except X.XviError as e:
            skipped += 1
            lines.append(f"{tag}: skipped - {e}")
            continue
        use_corr = alignment == "clinical" and s["correction"] is not None
        M = s["correction"] if use_corr else s["unmatched"]
        img = X.scan_image(arr, coords, M)
        info = {"tool": f"orin-agent {L.version()}", "written": f"{dt.datetime.now():%Y-%m-%d %H:%M}",
                "source_folder": s["folder"], "values": "raw XVI grey values, NOT Hounsfield units",
                "value_range": [int(arr.min()), int(arr.max())], "size": list(arr.shape[::-1]),
                "spacing_mm": list(img.GetSpacing()), "alignment": "clinical match" if use_corr else
                "as scanned (OnlineToRefTransformUnMatched)",
                "reference_ct": sid, "reference_found_by": how,
                "matrix_unmatched_cm_rowvector": s["unmatched"].tolist(),
                "matrix_correction_cm_rowvector": None if s["correction"] is None else s["correction"].tolist(),
                "clinical_match": s["align"], "match_approved": s["approved"], "protocol": s["protocol"]}
        if alignment == "clinical" and not use_corr:
            info["note"] = "no clinical match in the INI - written as scanned"
        verdict = "geometry not checked (no DICOM CT)"
        png = os.path.join(out, f"{tag}_qc.png")
        if sid:
            if sid not in cts:
                cts[sid] = read_ct(root, files, inst_by_path, sid)
            ct = cts[sid]
            if ref is not None and id(ref) not in ref_checks and ref["check"]["ok"]:
                try:
                    ref_checks[id(ref)] = X.refscan_vs_ct(ref["refscan"], ct)
                except Exception as e:
                    ref_checks[id(ref)] = {"ok": False, "note": f"REFSCAN check failed ({type(e).__name__})"}
            info["refscan_check"] = ref_checks.get(id(ref))
            if sid not in qcs:
                qcs[sid] = X.QC(ct)
            Q = qcs[sid]
            sa, sc = Q.reduce(arr, coords)
            pos = {"scanner": Q.position(sa, sc, s["unmatched"], png=None if use_corr else png)}
            if s["correction"] is not None:
                pos["clinical"] = Q.position(sa, sc, s["correction"], png=png if use_corr else None)
            if sid not in orient:            # the axis convention is the same for all scans: tested once per CT
                best = max(pos, key=lambda k_: pos[k_]["r_edges"] if pos[k_]["r_edges"] == pos[k_]["r_edges"] else -1)
                orient[sid] = Q.orientation(sa, sc, s["correction"] if best == "clinical" else s["unmatched"])
            info["qc"] = {"axis_order": orient[sid], **pos}
            conv, mine, clin = orient[sid]["ok"], pos["clinical" if use_corr else "scanner"], pos.get("clinical")
            nums = (f"edge correlation {mine['r_edges']}, moved 2 cm {mine['best_moved_2cm']}; axis order "
                    f"{orient[sid]['r_edges']} vs others {orient[sid]['best_other_axis_order']}")
            if conv and mine["ok"]:
                verdict, ok = f"geometry OK ({nums})", True
            elif conv and not use_corr and clin and clin["ok"]:
                verdict, ok = (f"geometry OK - as scanned the patient lay off by the set-up error that the clinical "
                               f"match corrected ({s['align']}); confirmed by the clinical match "
                               f"(edge correlation {clin['r_edges']} vs moved {clin['best_moved_2cm']})"), True
            else:
                verdict, ok = (f"GEOMETRY CHECK FAILED ({nums}) - do not use without checking the QC picture"), False
            info["qc"]["ok"] = ok
        sitk.WriteImage(img, os.path.join(out, f"{tag}_cbct.mha"))
        with open(os.path.join(out, f"{tag}.json"), "w", encoding="utf-8") as f:
            json.dump(info, f, indent=1, default=str)
        written += 1
        lines.append(f"{tag}: on {sid or 'XVI frame'} - {verdict}")
        report.append(f"{tag} {s['folder']}\n  reference: {sid} ({how})\n  {verdict}\n"
                      f"  REFSCAN: {(info.get('refscan_check') or {}).get('note', '-')}"
                      f" {(info.get('refscan_check') or {}).get('value_fit', '')}")
    with open(os.path.join(out, "xvi_report.txt"), "w", encoding="utf-8") as f:
        f.write(f"XVI export {dt.datetime.now():%Y-%m-%d %H:%M}, orin-agent {L.version()}, alignment {alignment}\n"
                "values: raw XVI grey values (NOT HU)\n\n" + "\n".join(report + [""] + lines) + "\n")
    return {"written": written, "skipped": skipped, "lines": lines}

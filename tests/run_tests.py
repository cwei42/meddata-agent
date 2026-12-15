#!/usr/bin/env python3
"""
Regression tests (synthetic data only - no patient data). Run after every code change:

    ~/dicom-env/bin/python tests/run_tests.py            # exit code 0 = all passed

1. anonymization: identifiers planted in many places (tags, private tags, nested sequences, free text,
   RTSTRUCT labels) must not appear ANYWHERE in the output files (raw byte search), RTSTRUCT -> CT references
   must still match, dates shifted with intervals kept, no private tags left
2. export check: finds the identifiers in the original, finds none in the anonymized output, checks names
3. folder layout (case/original -> case/<step>)
4. structure tools: union / intersection / minus exact, margins against analytic spheres, label parsing
"""
import datetime as dt
import os
import shutil
import sys
import tempfile
import traceback

import numpy as np
import pydicom
from pydicom.dataset import Dataset, FileDataset, FileMetaDataset
from pydicom.uid import CTImageStorage, ExplicitVRLittleEndian, RTStructureSetStorage, generate_uid

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

PHI = {"name": "MUSTERMANN^ERIKA", "id": "PID48213", "birth": "19650312", "acc": "ACC778899",
       "physician": "DOKTOR^HEINRICH", "serial": "SN-445566", "institution": "Klinik Sonnenhof"}
# what must never appear in any anonymized output file (lower case, raw bytes)
FORBIDDEN = ["mustermann", "erika", "pid48213", "19650312", "1965-03-12", "acc778899", "doktor", "heinrich",
             "sn-445566", "sonnenhof"]
RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail and not ok else ""))


# ------------------------------------------------------------------ synthetic data with planted identifiers
def _file(path, sop_class):
    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = sop_class
    meta.MediaStorageSOPInstanceUID = generate_uid()
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds = FileDataset(path, {}, file_meta=meta, preamble=b"\0" * 128)
    ds.SOPClassUID, ds.SOPInstanceUID = sop_class, meta.MediaStorageSOPInstanceUID
    return ds


def _patient(ds, study, for_uid, modality):
    ds.PatientName, ds.PatientID, ds.PatientBirthDate = PHI["name"], PHI["id"], PHI["birth"]
    ds.PatientSex, ds.OtherPatientIDs = "F", PHI["id"] + "-X"
    ds.StudyInstanceUID, ds.StudyDate, ds.StudyTime, ds.StudyID = study, "20240115", "101500", "1"
    ds.AccessionNumber, ds.ReferringPhysicianName = PHI["acc"], PHI["physician"]
    ds.InstitutionName, ds.InstitutionAddress = PHI["institution"], "Hauptstrasse 1, Sonnenhof"
    # staff name deliberately uncommon: dicognito invents common names ("ANNA"), and the verification then
    # flags the invented name as the original one (a harmless false alarm that made this test flaky)
    ds.OperatorsName, ds.PerformingPhysicianName = "TECHNIKER^ZYPRIANA", PHI["physician"]
    ds.DeviceSerialNumber, ds.StationName = PHI["serial"], "CT-SONNENHOF-1"
    ds.FrameOfReferenceUID, ds.Modality = for_uid, modality
    ds.StudyDescription = "Thorax Erika Mustermann"
    # nested sequence with identifiers
    item = Dataset()
    item.RequestedProcedureDescription = f"CT for {PHI['name']}"
    item.RequestingPhysician = PHI["physician"]
    item.ScheduledProcedureStepID = PHI["acc"]
    ds.RequestAttributesSequence = [item]
    # private tags with identifiers
    ds.add_new(0x00110010, "LO", "ACME private")
    ds.add_new(0x00111001, "LO", f"{PHI['name']} {PHI['id']}")


def make_phi_dataset(out):
    os.makedirs(out)
    study, for_uid, series = generate_uid(), generate_uid(), generate_uid()
    sops = []
    for k in range(4):
        ds = _file(os.path.join(out, f"Mustermann_CT{k}.dcm"), CTImageStorage)
        _patient(ds, study, for_uid, "CT")
        ds.SeriesInstanceUID, ds.SeriesNumber, ds.InstanceNumber = series, 2, k + 1
        ds.SeriesDescription = "CT Mustermann planning"
        ds.ImageComments = f"pat {PHI['id']} born 1965-03-12"
        ds.SeriesDate = ds.ContentDate = ds.AcquisitionDate = "20240115"
        ds.ImagePositionPatient, ds.ImageOrientationPatient = [0, 0, float(k * 3)], [1, 0, 0, 0, 1, 0]
        ds.PixelSpacing, ds.SliceThickness, ds.Rows, ds.Columns = [1, 1], 3, 16, 16
        ds.SamplesPerPixel, ds.PhotometricInterpretation = 1, "MONOCHROME2"
        ds.BitsAllocated, ds.BitsStored, ds.HighBit, ds.PixelRepresentation = 16, 16, 15, 1
        ds.RescaleIntercept, ds.RescaleSlope = 0, 1
        ds.PixelData = (np.arange(256, dtype=np.int16).reshape(16, 16) % 50).tobytes()
        ds.save_as(ds.filename, enforce_file_format=True)
        sops.append(ds.SOPInstanceUID)
    rs = _file(os.path.join(out, "RS_Mustermann.dcm"), RTStructureSetStorage)
    _patient(rs, study, for_uid, "RTSTRUCT")
    rs.SeriesInstanceUID, rs.SeriesNumber = generate_uid(), 9
    rs.SeriesDescription, rs.StructureSetLabel = "RT Mustermann", "Plan Mustermann"
    rs.StructureSetName, rs.StructureSetDate, rs.StructureSetTime = f"for {PHI['id']}", "20240116", "090000"
    rf = Dataset()
    rf.FrameOfReferenceUID = for_uid
    st = Dataset()
    st.ReferencedSOPClassUID, st.ReferencedSOPInstanceUID = "1.2.840.10008.3.1.2.3.1", study
    se = Dataset()
    se.SeriesInstanceUID = series
    se.ContourImageSequence = []
    for s in sops:
        ci = Dataset()
        ci.ReferencedSOPClassUID, ci.ReferencedSOPInstanceUID = CTImageStorage, s
        se.ContourImageSequence.append(ci)
    st.RTReferencedSeriesSequence = [se]
    rf.RTReferencedStudySequence = [st]
    rs.ReferencedFrameOfReferenceSequence = [rf]
    roi = Dataset()
    roi.ROINumber, roi.ReferencedFrameOfReferenceUID, roi.ROIName = 1, for_uid, "GTV"
    roi.ROIDescription = "drawn by Dr Heinrich"
    rs.StructureSetROISequence = [roi]
    rc = Dataset()
    rc.ReferencedROINumber, rc.ROIDisplayColor = 1, [255, 0, 0]
    c = Dataset()
    c.ContourGeometricType, c.NumberOfContourPoints = "CLOSED_PLANAR", 4
    c.ContourData = [2, 2, 3, 10, 2, 3, 10, 10, 3, 2, 10, 3]
    ci = Dataset()
    ci.ReferencedSOPClassUID, ci.ReferencedSOPInstanceUID = CTImageStorage, sops[1]
    c.ContourImageSequence = [ci]
    rc.ContourSequence = [c]
    rs.ROIContourSequence = [rc]
    obs = Dataset()
    obs.ObservationNumber, obs.ReferencedROINumber, obs.RTROIInterpretedType = 1, 1, "GTV"
    obs.ROIInterpreter = PHI["physician"]
    rs.RTROIObservationsSequence = [obs]
    rs.save_as(rs.filename, enforce_file_format=True)
    return series


# ------------------------------------------------------------------ tests
def test_anonymization(tmp):
    from toolsets.dicom import anonymize as A
    from toolsets.dicom import export_check as X
    from toolsets.dicom.common import Scanned
    src = os.path.join(tmp, "phi_case", "original")
    ct_series = make_phi_dataset(src)
    sc = Scanned(src)
    out = os.path.join(tmp, "phi_case", "anonymized")
    r = A.run(sc.root, out, sc.res, sc.tree, sc.rows, sc.files)
    check("anonymize: all files written", r["written"] == 5 and not r["failed"], f"{r['written']} written")
    check("anonymize: own verification clean", not r["problems"], f"{r['problems'][:3]}")
    files = [os.path.join(d, f) for d, _, fs in os.walk(out) for f in fs]
    leaks = []
    for f in files:
        data = open(f, "rb").read().lower()
        leaks += [f"{os.path.basename(f)}:{t}" for t in FORBIDDEN if t.encode() in data]
        leaks += [f"name:{t}" for t in FORBIDDEN if t in os.path.relpath(f, out).lower()]
    check("anonymize: no planted identifier anywhere in output bytes or file names", not leaks,
          ", ".join(sorted(set(leaks))[:8]))
    dcm = [pydicom.dcmread(f) for f in files if f.endswith(".dcm")]
    check("anonymize: PatientName = ANON^...", all(str(d.PatientName).startswith("ANON^") for d in dcm))
    check("anonymize: no private tags", not any(el.tag.is_private for d in dcm for el in d.iterall()))
    check("anonymize: DeidentificationMethod has tool version",
          all("orin-agent" in str(d.get("DeidentificationMethod", "")) for d in dcm))
    cts = [d for d in dcm if d.Modality == "CT"]
    rs = [d for d in dcm if d.Modality == "RTSTRUCT"][0]
    ref = rs.ReferencedFrameOfReferenceSequence[0].RTReferencedStudySequence[0].RTReferencedSeriesSequence[0]
    check("anonymize: RTSTRUCT still references the (new) CT series UID",
          ref.SeriesInstanceUID == cts[0].SeriesInstanceUID and ref.SeriesInstanceUID != ct_series)
    ct_sops = {d.SOPInstanceUID for d in cts}
    check("anonymize: contour image references point to the new CT SOP UIDs",
          all(ci.ReferencedSOPInstanceUID in ct_sops for ci in ref.ContourImageSequence))
    # dicognito shifts date AND time, so compare full timestamps: 15 Jan 10:15 -> 16 Jan 09:00 = 22 h 45 min
    # (dates alone may differ by 0 or 1 day once the shifted time crosses midnight)
    d0 = dt.datetime.strptime(cts[0].StudyDate + str(cts[0].StudyTime)[:6], "%Y%m%d%H%M%S")
    d1 = dt.datetime.strptime(rs.StructureSetDate + str(rs.StructureSetTime)[:6], "%Y%m%d%H%M%S")
    check("anonymize: dates shifted, date+time interval kept (22 h 45 min)",
          cts[0].StudyDate != "20240115" and d1 - d0 == dt.timedelta(hours=22, minutes=45),
          f"{d0} / {d1}")
    ids = X.identifiers(src)
    check("export check: identifiers read from original",
          "mustermann" in ids["names"] and PHI["id"].lower() in ids["ids"] and "1965-03-12" in ids["dates"])
    check("export check: finds identifiers in original", len(X.scan(src, ids)["hits"]) >= 5)
    ra = X.scan(out, ids)
    check("export check: anonymized output clean", not ra["hits"], X.summary(ra))
    check("export check: case-name check", X.scan_name("Mustermann_2024", ids) and not X.scan_name("case-01", ids))
    p = os.path.join(tmp, "leak.json")
    open(p, "w").write('{"note": "patient Erika"}')
    check("export check: finds a name in a text file", X.scan(tmp, ids)["hits"] and
          any(h[0] == "leak.json" for h in X.scan(tmp, ids)["hits"]))


def test_layout(tmp):
    from toolsets.dicom import layout as L
    case = os.path.join(tmp, "phi_case")
    check("layout: case folder -> original", L.input_dir(case) == os.path.join(case, "original"))
    check("layout: original -> case/mha", L.out(os.path.join(case, "original"), "mha") == os.path.join(case, "mha"))
    other = os.path.join(tmp, "plain")
    os.makedirs(other)
    check("layout: non-case folder keeps <folder>_mha", L.out(other, "mha") == other + "_mha")
    check("layout: version string", L.version() not in ("", "unknown"), L.version())
    check("layout: temp files outside the vault stay default", L.use_session_tmp(other) == tempfile.gettempdir())


def _sphere(r, size=64, sp=1.0, center=None):
    import SimpleITK as sitk
    c = np.array(center if center is not None else [size / 2] * 3)
    z, y, x = np.indices((size, size, size)) * sp
    a = (((x - c[0]) ** 2 + (y - c[1]) ** 2 + (z - c[2]) ** 2) <= r * r).astype(np.uint8)
    img = sitk.GetImageFromArray(a)
    img.SetSpacing((sp, sp, sp))
    return img


def test_structures():
    import SimpleITK as sitk
    from toolsets.dicom import mha_tools as T
    from toolsets.dicom.structure_ops import parse_labels
    a, b = _sphere(10, center=(28, 32, 32)), _sphere(10, center=(36, 32, 32))
    na, nb = (sitk.GetArrayViewFromImage(x).sum() for x in (a, b))
    inter = int((sitk.GetArrayViewFromImage(a) & sitk.GetArrayViewFromImage(b)).sum())
    u = sitk.GetArrayViewFromImage(T.combine([a, b])[0]).sum()
    i = sitk.GetArrayViewFromImage(T.combine([a, b], "intersection")[0]).sum()
    m = sitk.GetArrayViewFromImage(T.combine([a, b], "minus")[0]).sum()
    check("structures: union / intersection / minus exact", u == na + nb - inter and i == inter and m == na - inter)
    r10, r15 = _sphere(10), _sphere(15)
    # 1 mm voxels: a voxelised sphere differs from the true one by up to ~1 voxel at the surface
    grow = T.compare(T.margin(r10, 5), r15)
    check("structures: sphere r10 + 5 mm vs r15: Dice > 0.95, mean surface dist < 0.5 mm",
          grow["dice"] > 0.95 and grow["mean_surface_distance_mm"] < 0.5, str(grow))
    shrink = T.compare(T.margin(r15, -5), r10)
    check("structures: sphere r15 - 5 mm vs r10: Dice > 0.90, mean surface dist < 0.5 mm",
          shrink["dice"] > 0.90 and shrink["mean_surface_distance_mm"] < 0.5, str(shrink))
    aniso = T.structure_stats(T.margin(r10, (0, 0, 4)))
    check("structures: margin 0,0,4 grows z only", aniso["extent_mm"][2] - aniso["extent_mm"][0] in (8.0, 9.0, 10.0),
          str(aniso["extent_mm"]))
    lab, table, _ = T.labelmap([("A", a, 1), ("B", b, 2)])
    check("structures: label map values + table", set(np.unique(sitk.GetArrayViewFromImage(lab))) == {0, 1, 2}
          and table[2] == "B")
    check("structures: label parsing (4 forms)",
          parse_labels("PTV=1, GTV*=2") == [("PTV", "PTV", 1), ("GTV", "GTV*", 2)]
          and parse_labels("1=PTV; 2=GTV,GTVn1") == [("PTV", "PTV", 1), ("GTV", "GTV,GTVn1", 2)]
          and parse_labels("GTV=GTV*,PTV=PTV") == [("GTV", "GTV*", None), ("PTV", "PTV", None)]
          and parse_labels("PTV=1,GTV,GTVn1=2") == [("PTV", "PTV", 1), ("GTV", "GTV,GTVn1", 2)])


def test_empty_stays_empty():
    """dicognito must not invent values for attributes that were empty (e.g. a fake clinic name)."""
    from dicognito.anonymizer import Anonymizer
    from toolsets.dicom import anonymize as A
    ds = Dataset()
    ds.file_meta = FileMetaDataset()
    ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds.file_meta.MediaStorageSOPClassUID = CTImageStorage
    ds.file_meta.MediaStorageSOPInstanceUID = ds.SOPInstanceUID = generate_uid()
    ds.SOPClassUID = CTImageStorage
    ds.PatientName, ds.PatientID, ds.Modality, ds.StudyDate = "", "", "CT", "20240115"
    ds.InstitutionName, ds.OperatorsName = "", ""          # InstitutionAddress absent on purpose
    ds.ReferringPhysicianName = PHI["physician"]
    item = Dataset()
    item.InstitutionName = ""
    ds.ReferencedStudySequence = [item]
    A.anonymize_dataset(ds, Anonymizer(seed="test"))
    check("anonymize: empty attributes stay empty, none invented (clinic, address, operator)",
          not ds.InstitutionName and "InstitutionAddress" not in ds and not ds.OperatorsName
          and not ds.ReferencedStudySequence[0].InstitutionName,
          f"{ds.get('InstitutionName')!r} {ds.get('InstitutionAddress')!r} {ds.get('OperatorsName')!r}")
    check("anonymize: filled attributes are still replaced, patient keeps a pseudonym",
          str(ds.ReferringPhysicianName) != PHI["physician"] and str(ds.PatientID) != ""
          and str(ds.PatientName).startswith("ANON^"))


GERMAN_NAMES = {   # clinical German names seen at LMU -> expected TG-263 name
    "Rückenmark": "SpinalCord", "Myelon+5mm": "SpinalCord_PRV05", "N. opticus li": "OpticNrv_L",
    "Gl. parotis rechts": "Parotid_R", "Speiseröhre": "Esophagus", "OESOPHAGUS": "Esophagus",
    "Plexus_re": "BrachialPlex_R", "Lunge li": "Lung_L", "Lungen bds": "Lungs", "Lunge-GTV": "Lungs-GTV",
    "Lungen ohne PTV": "Lungs-PTV", "HERZ": "Heart", "GROßE_GEFÄßE": "GreatVes", "ZENTRALEATEMWEGE": "Bronchus",
    "Hüftkopf rechts": "Femur_Head_R", "Harnblase": "Bladder", "Boundary": "External", "Außenkontur": "External",
    "GTV_Primarius": "GTVp", "GTV_LN_2R_4R": "GTVn_2R4R", "CTV LAW": "CTVn", "PTV_50,4": "PTV_5040",
    "PTV2_45Gy": "PTV2_4500", "H_RING": "zRING", "H_LUNGEN_BDS_GTV": "zLUNGEN_BDS_GTV", "PTV-Ring": "zPTV_Ring",
    "Luft": "zLuft", "zPTV_opt": "zPTV_opt",
}


def test_cli():
    """Every command-line tool in cli/ starts (imports resolve from the repo root) and shows its help."""
    import subprocess
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    bad = []
    for f in sorted(os.listdir(os.path.join(root, "cli"))):
        if f.endswith(".py"):
            p = subprocess.run([sys.executable, os.path.join(root, "cli", f), "--help"], capture_output=True,
                               text=True, cwd="/tmp" if os.path.isdir("/tmp") else None, timeout=120)
            if p.returncode != 0 or "usage" not in p.stdout.lower():
                bad.append(f"{f}: {(p.stderr or p.stdout).strip().splitlines()[-1:]}")
    check("cli: all command-line tools start and show --help", not bad, "; ".join(bad))


def test_identifiers_and_names(tmp):
    """check_identifiers finds planted identifiers (without showing them); suffix markers in structure names."""
    from harness import load_toolsets
    from toolsets.dicom import structnames as N
    src = os.path.join(tmp, "phi_case", "original")
    if os.path.isdir(src):
        ts = load_toolsets([{"name": "dicom", "params": {"folder": src}}])[0]
        T = {t.name: t for t in ts.tools}
        out = T["check_identifiers"].fn()
        leaked = [v for v in ("MUSTERMANN", "ERIKA", "PID48213", "19650312") if v.lower() in out.lower()]
        check("identifiers: planted name / ID / birth date reported as present, values not shown",
              "direct patient identifiers" in out and "PatientBirthDate" in out and not leaked, out[-200:])
    want = {"Heart_P": "Heart", "Lung left_P": "Lung_L", "Total Lung_P": "Lungs", "Rectum_old": "Rectum",
            "Parotis_li_neu": "Parotid_L"}
    wrong = {n: N.standardize(n)["standard"] for n, s in want.items() if N.standardize(n)["standard"] != s}
    check("names: site/version suffixes (_P, _old, _neu) ignored", not wrong, str(wrong))


def test_thinking_harness():
    """Thinking models: empty answer -> asked once, then reasoning used; tool call written as text -> executed."""
    from harness import Agent, Toolset, tool
    from harness.core import text_tool_calls

    @tool("list_series", "x")
    def list_series():
        return "50 series"

    class Stub:
        def __init__(self, replies):
            self.replies, self.calls = list(replies), 0

        def chat(self, msgs, schemas):
            self.calls += 1
            return self.replies.pop(0)

    calls, rest = text_tool_calls("Let me check.\n<tool_call>\n<function=list_series>\n</function>\n</tool_call>",
                                  {"list_series": list_series})
    check("thinking: a tool call written as text is recognised", len(calls) == 1 and rest == "Let me check.",
          f"{calls} {rest!r}")
    m = Stub([{"content": "", "reasoning_content": "thinking..."}, {"content": "There are 50 series."}])
    ans = Agent(m, [Toolset("t", [list_series])], "sys").ask("How many?")
    check("thinking: an empty answer is asked for once", m.calls == 2 and ans == "There are 50 series.", ans)
    m = Stub([{"content": "", "reasoning_content": "a\n\nSo the answer is 50 series."},
              {"content": "", "reasoning_content": "b\n\nThe answer is 50 series."}])
    ans = Agent(m, [Toolset("t", [list_series])], "sys").ask("How many?")
    check("thinking: still empty -> the end of the reasoning, marked", ans.startswith("(no final answer written")
          and "50 series" in ans, ans)


def test_harness_text():
    from harness.core import TOOLS_NOTE
    a = "Report text.\n[tools used for this answer: list_series, resample_images, export_mha]"
    check("harness: a copied '[tools used ...]' line is removed from answers",
          TOOLS_NOTE.sub("", a).strip() == "Report text.")

    # numbers without a tool call in the turn -> the model is sent back once
    from harness import Agent, Toolset, tool

    class Stub:
        def __init__(self, replies):
            self.replies, self.calls = list(replies), 0

        def chat(self, msgs, schemas):
            self.calls += 1
            return {"content": self.replies.pop(0)}

    @tool("dummy", "x")
    def dummy():
        return "1"

    m = Stub(["For Fx6 the GTVp volume is 124.32 ml.", "I do not know without a tool."])
    ans = Agent(m, [Toolset("t", [dummy])], "sys").ask("And in Fx6?")
    check("harness: a value given without any tool call is pushed back once",
          m.calls == 2 and ans == "I do not know without a tool.", f"{m.calls} calls, answer {ans!r}")
    m = Stub(["The RTSTRUCT is P001-S01-09.", "I do not know."])
    ans = Agent(m, [Toolset("t", [dummy])], "sys").ask("Which RTSTRUCT belongs to P001-S01-11?")
    check("harness: a series id that appears nowhere is pushed back", m.calls == 2, f"{m.calls} calls")
    # "done" after only a dry run -> pushed back
    @tool("fake_export", "x", {"type": "object", "properties": {"dry_run": {"type": "boolean"}}},
          read_only=False, safe_when=lambda a: a.get("dry_run", True) is not False)
    def fake_export(dry_run=True):
        return "plan: 34 images (dry run - nothing written)"

    class StubCall(Stub):
        def chat(self, msgs, schemas):
            self.calls += 1
            r = self.replies.pop(0)
            return r if isinstance(r, dict) else {"content": r}

    call = {"content": "", "tool_calls": [{"id": "1", "type": "function", "function": {
        "name": "fake_export", "arguments": "{\"dry_run\": true}"}}]}
    m = StubCall([call, "The export has been completed.", "Dry run only: 34 images would be exported. Run it?"])
    from harness import Policy
    ans = Agent(m, [Toolset("t", [fake_export])], "sys", Policy(allow_write=True)).ask("Export it")
    check("harness: 'completed' after only a dry run is pushed back", m.calls == 3 and ans.startswith("Dry run"),
          f"{m.calls} calls, answer {ans!r}")
    m = Stub(["There are 8 structure sets."])
    ans = Agent(m, [Toolset("t", [dummy])], "sys").ask("How many?")
    check("harness: answers without measured values are not pushed back", m.calls == 1)

    # "can you ...?" asks whether: a write runs only as its dry run, nobody is asked to approve
    from harness.core import ability_question
    yes = ["Can you run the anonymization?", "Could you export the MHA files?", "能不能导出 MHA？",
           "Kannst du das anonymisieren?", "可以帮我匿名化吗"]
    no = ["Export the structures as MHA masks.", "How many series are there?", "Run the anonymization.",
          "Which plan can be used?"]
    bad = [q for q in yes if not ability_question(q)] + [q for q in no if ability_question(q)]
    check("harness: 'can you ...?' questions are recognised", not bad, f"misread: {bad}")
    asked, ran = [], []

    @tool("fake_anon", "x", {"type": "object", "properties": {"dry_run": {"type": "boolean"},
                                                            "overwrite": {"type": "boolean"}}},
          read_only=False, safe_when=lambda a: a.get("dry_run", True) is not False,
          deletes=lambda a: a.get("dry_run", True) is False and bool(a.get("overwrite")))
    def fake_anon(dry_run=True, overwrite=False):
        ran.append(dry_run)
        return "plan: 12 files" if dry_run else "anonymized 12 files"

    call = {"content": "", "tool_calls": [{"id": "1", "type": "function", "function": {
        "name": "fake_anon", "arguments": "{\"dry_run\": false}"}}]}
    m = StubCall([call, "Yes: it would anonymize 12 files. Shall I run it?"])
    a = Agent(m, [Toolset("t", [fake_anon])], "sys", Policy(allow_write=True),
              confirm=lambda n, args: asked.append(n) or True)
    ans = a.ask("Can you run the anonymization?")
    check("harness: 'can you ...?' runs only the dry run and asks no approval",
          ran == [True] and not asked and ans.endswith("run it?"), f"ran={ran} asked={asked} answer={ans!r}")
    m = StubCall([call, "Anonymized 12 files."])
    a = Agent(m, [Toolset("t", [fake_anon])], "sys", Policy(allow_write=True),
              confirm=lambda n, args: asked.append(n) or True)
    a.ask("Run the anonymization.")
    check("harness: a plain request writes without asking", not asked and ran[-1] is False,
          f"ran={ran} asked={asked}")
    call_ow = {"content": "", "tool_calls": [{"id": "1", "type": "function", "function": {
        "name": "fake_anon", "arguments": "{\"dry_run\": false, \"overwrite\": true}"}}]}
    del ran[:]
    m = StubCall([call_ow, "Not replaced."])
    a = Agent(m, [Toolset("t", [fake_anon])], "sys", Policy(allow_write=True),
              confirm=lambda n, args: asked.append(n) or False)
    a.ask("Run the anonymization again and replace the old one.")
    check("harness: replacing (deleting) an earlier result asks first, and a no stops it",
          asked == ["fake_anon"] and not ran, f"ran={ran} asked={asked}")
    del asked[:]
    m = StubCall([call, "Anonymized 12 files."])
    a = Agent(m, [Toolset("t", [fake_anon])], "sys", Policy(allow_write=True, confirm_writes=True),
              confirm=lambda n, args: asked.append(n) or True)
    a.ask("Run the anonymization.")
    check("harness: confirm_writes=true asks before every write", asked == ["fake_anon"], f"asked={asked}")
    del asked[:]
    m = StubCall([call, "Anonymized 12 files."])
    a = Agent(m, [Toolset("t", [fake_anon])], "sys", Policy(allow_write=True))
    a.ask("Run the anonymization.")
    check("harness: without a confirm function a plain write still runs", ran[-1] is False, f"ran={ran}")


def test_structure_categories():
    from toolsets.dicom.mha_tools import Export
    ex = Export.__new__(Export)
    ex.structures = [dict(patient="P001", rtstruct="R1", name=n, standard=s, naming=k) for n, s, k in [
        ("BODY", "External", "synonym"), ("Herz", "Heart", "synonym"), ("Lunge li", "Lung_L", "synonym"),
        ("Myelon", "SpinalCord", "synonym"), ("PTV_60", "PTV_6000", "target"), ("GTVp", "GTVp", "target"),
        ("Ring", "zRing", "helper"), ("Tumor Bed", "Tumor Bed", "unmapped"), ("Iso", "Iso", "point")]]
    got = lambda q: sorted(s["standard"] for s in ex.find(q))
    check("structures: select='OARS' = organs only (no External, targets, helpers, unknown names)",
          got("OARS") == ["Heart", "Lung_L", "SpinalCord"], str(got("OARS")))
    check("structures: select='TARGETS' = GTV/CTV/PTV", got("TARGETS") == ["GTVp", "PTV_6000"], str(got("TARGETS")))
    check("structures: 'organs at risk' works as well", got("organs at risk") == got("OARS"))


def test_german_names():
    from toolsets.dicom import structnames as N
    wrong = {n: N.standardize(n)["standard"] for n, want in GERMAN_NAMES.items()
             if N.standardize(n)["standard"] != want}
    check(f"names: {len(GERMAN_NAMES)} German clinical names -> TG-263", not wrong, str(wrong)[:300])


def test_uids():
    from pydicom._uid_dict import UID_dictionary as D
    from toolsets.dicom import uids as U
    from toolsets.dicom.export_mha import plan_export
    # the hand-set table and the derived categories agree (Enhanced CT/MR stay 'image' by hand)
    hand_only = {"1.2.840.10008.5.1.4.1.1.2.1", "1.2.840.10008.5.1.4.1.1.4.1"}
    diff = {u: (c, U.derive_category(u, D[u][0])) for u, (_, c) in U.OVERRIDES.items()
            if u not in hand_only and U.derive_category(u, D[u][0]) != c}
    check(f"uids: {len(U.OVERRIDES) - len(hand_only)} hand-set SOP classes = derived category", not diff, str(diff))
    storage = [u for u, e in D.items() if e[1] == "SOP Class" and "Storage" in e[0]]
    cats = {u: U.sop_category(u)[1] for u in storage}
    check(f"uids: all {len(storage)} storage SOP classes get a known category",
          all(c in U.CATEGORY_HELP for c in cats.values()))
    want = {"1.2.840.10008.5.1.4.1.1.130": "multiframe_image", "1.2.840.10008.5.1.4.1.1.2.2": "multiframe_image",
            "1.2.840.10008.5.1.4.1.1.481.4": "rt", "1.2.840.10008.5.1.4.1.1.481.7": "rt",
            "1.2.840.10008.5.1.4.1.1.481.10": "rt", "1.2.840.10008.5.1.4.34.7": "rt",
            "1.2.840.10008.5.1.4.1.1.88.59": "structured_report", "1.2.840.10008.5.1.4.1.1.88.68": "dose_report",
            "1.2.840.10008.5.1.4.1.1.7.2": "secondary_capture", "1.2.840.10008.5.1.4.1.1.66.5": "segmentation",
            "1.2.840.10008.5.1.4.1.1.104.3": "document", "1.2.840.10008.5.1.4.1.1.11.2": "presentation_state",
            "1.2.840.10008.5.1.4.1.1.13.1.3": "image", "1.2.840.10008.5.1.4.1.1.9.1.1": "other",
            "1.2.840.10008.5.1.4.1.1.66": "other", "1.2.840.10008.5.1.4.1.1.2.1": "image"}
    bad = {u: (c, U.sop_category(u)[1]) for u, c in want.items() if U.sop_category(u)[1] != c}
    check("uids: new classes (treatment record, Enhanced PET, KOS, dose SR ...) classified right", not bad, str(bad))
    r = U.lookup("1.2.840.10008.5.1.4.1.1.481.3")
    check("uids: lookup by UID", r.get("name") == "RT Structure Set Storage" and r.get("category") == "rt", str(r))
    r = U.lookup("rt treatment record")
    found = {x["uid"] for x in r["results"]}
    check("uids: lookup by words", {"1.2.840.10008.5.1.4.1.1.481.4", "1.2.840.10008.5.1.4.1.1.481.7"} <= found,
          str(found))
    r = U.lookup("1.2.826.0.1.3680043.8.498.12345")
    check("uids: instance UID is not looked up as a standard UID", r.get("found") is False, str(r))
    a, b = U.lookup("1.2.840.10008.1.2.4.90"), U.lookup("1.2.840.10008.1.2.1")
    check("uids: transfer syntax compressed / lossless", a.get("compressed") is True and a.get("lossy") is False
          and b.get("compressed") is False, f"{a} {b}")
    rows = [{"id": "A", "modality": "CT", "category": "multiframe_image"},
            {"id": "B", "modality": "CT", "category": "image"}]
    todo, skipped = plan_export(rows)
    check("uids: multi-frame enhanced images are not exported to MHA yet",
          [r["id"] for r, _ in todo] == ["B"] and [r["id"] for r, _ in skipped] == ["A"])


def test_journal(tmp):
    import json as _json
    from harness import Agent, Policy, Toolset, tool
    from toolsets.dicom import journal as J
    case = os.path.join(tmp, "case_j")
    os.makedirs(os.path.join(case, "original"))
    orig = os.path.join(case, "original", "a.dcm")
    open(orig, "w").write("ORIGINAL")
    os.makedirs(os.path.join(case, "work"))
    open(os.path.join(case, "work", "w.txt"), "w").write("1")
    open(os.path.join(case, "work", "old.txt"), "w").write("old")
    mha = os.path.join(case, "mha")

    @tool("fake_export", "x", {"type": "object", "properties": {"dry_run": {"type": "boolean"},
                                                              "overwrite": {"type": "boolean"}}},
          read_only=False, safe_when=lambda a: a.get("dry_run", True) is not False,
          deletes=lambda a: a.get("dry_run", True) is False and bool(a.get("overwrite")))
    def fake_export(dry_run=True, overwrite=False):
        if dry_run:
            return "plan: 1 file"
        if os.path.isdir(mha):
            if not overwrite:
                return "output folder is not empty"
            J.move_to_trash(case, mha, "mha")
        os.makedirs(mha)
        open(os.path.join(mha, "x.mha"), "w").write("abcd" if overwrite else "abc")
        return "exported 1 file"

    @tool("look", "x", {"type": "object", "properties": {"text": {"type": "string"}}})
    def look(text=""):
        return "nothing"

    @tool("run_python", "x", {"type": "object", "properties": {"code": {"type": "string"}}}, read_only=False)
    def run_python(code=""):
        open(os.path.join(case, "work", "w.txt"), "w").write("2")
        os.remove(os.path.join(case, "work", "old.txt"))
        open(os.path.join(case, "work", "new.txt"), "w").write("n")
        return "ok"

    class StubCall:
        def __init__(self, replies):
            self.replies = list(replies)

        def chat(self, msgs, schemas):
            r = self.replies.pop(0)
            return r if isinstance(r, dict) else {"content": r}

    def call(name, **args):
        return {"content": "", "tool_calls": [{"id": "1", "type": "function", "function": {
            "name": name, "arguments": _json.dumps(args)}}]}

    j = J.Journal(case, redact=lambda t: t.replace("MUSTERMANN", "[NAME]"))
    ts = Toolset("t", [fake_export, look, run_python])

    def agent(replies, ok=True):
        return Agent(StubCall(replies), [ts], "sys", Policy(allow_write=True), journal=j,
                     confirm=lambda n, a: ok)

    agent([call("fake_export", dry_run=False), "done"]).ask("Export it")
    agent([call("fake_export", dry_run=False, overwrite=True), "done"]).ask("Export again, replace it")
    agent([call("fake_export", dry_run=False, overwrite=True), "not done"], ok=False).ask("Replace it")
    agent([call("look", text="MUSTERMANN"), "nothing"]).ask("Look")
    agent([call("run_python", code="print(1)"), "ok"]).ask("Run code")
    e = j.entries()
    kinds = [(x["tool"], x["kind"], x["status"]) for x in e]
    check("journal: every call is logged (write, replace, declined, read, code)", kinds == [
        ("fake_export", "write", "done"), ("fake_export", "write", "done"), ("fake_export", "write", "declined"),
        ("look", "read", "done"), ("run_python", "write", "done")], str(kinds))
    check("journal: created files with size and sha256",
          e[0].get("created") and e[0]["created"][0]["path"] == "mha/x.mha" and len(e[0]["created"][0]["sha256"]) == 64,
          str(e[0].get("created")))
    check("journal: overwrite moves the earlier result to the bin and is logged as approved",
          e[1].get("approved") is True and e[1].get("moved_to_trash", [{}])[0].get("from") == "mha"
          and os.path.isdir(os.path.join(case, e[1]["moved_to_trash"][0]["to"])), str(e[1]))
    check("journal: names are redacted in the log", "MUSTERMANN" not in open(j.path, encoding="utf-8").read())
    check("journal: free code keeps a copy of work/ as it was", e[4].get("backup", {}).get("folder") == "work",
          str(e[4]))
    rd = lambda p: open(os.path.join(case, p)).read() if os.path.exists(os.path.join(case, p)) else None
    ok1, _ = j.undo_last()
    check("journal: undo free code restores work/", ok1 and rd("work/w.txt") == "1" and rd("work/old.txt") == "old"
          and rd("work/new.txt") is None, f"{rd('work/w.txt')} {rd('work/old.txt')} {rd('work/new.txt')}")
    ok2, _ = j.undo_last()
    check("journal: undo an overwrite brings the earlier result back", ok2 and rd("mha/x.mha") == "abc",
          str(rd("mha/x.mha")))
    ok3, _ = j.undo_last()
    check("journal: undo the first write removes its output (into the bin)", ok3 and not os.path.exists(mha))
    ok4, msg4 = j.undo_last()
    check("journal: nothing left to undo, originals untouched",
          not ok4 and msg4 == "nothing to undo" and open(orig).read() == "ORIGINAL", msg4)
    s_ = j.summary()
    check("journal: summary shows the undone steps", s_.count("[undone]") == 3 and s_.count("undid #") == 3, s_)
    try:
        J.move_to_trash(case, os.path.join(case, "original"), "original")
        refused = False
    except ValueError:
        refused = True
    check("journal: the originals can never be moved to the bin", refused and os.path.isfile(orig))


def _rt_set(out, label, series_desc="MR daily", date="20240110", plan=False, broken=False, fractions=None):
    """A small image series (4 slices, origin 0/0/0) and an RTSTRUCT with this label that names it; plan=True adds
    an RTPLAN (-> structure set) and an RTDOSE (-> plan); broken=True gives those two dangling UID references."""
    os.makedirs(out)
    study, for_uid, series = generate_uid(), generate_uid(), generate_uid()
    sops = []
    for k in range(4):
        ds = _file(os.path.join(out, f"IM{k}.dcm"), CTImageStorage)
        _patient(ds, study, for_uid, "CT")
        ds.SeriesInstanceUID, ds.SeriesNumber, ds.InstanceNumber = series, 2, k + 1
        ds.SeriesDescription = series_desc
        ds.ImagePositionPatient, ds.ImageOrientationPatient = [0, 0, float(k * 3)], [1, 0, 0, 0, 1, 0]
        ds.PixelSpacing, ds.SliceThickness, ds.Rows, ds.Columns = [1, 1], 3, 16, 16
        ds.SamplesPerPixel, ds.PhotometricInterpretation = 1, "MONOCHROME2"
        ds.BitsAllocated, ds.BitsStored, ds.HighBit, ds.PixelRepresentation = 16, 16, 15, 1
        ds.RescaleIntercept, ds.RescaleSlope = 0, 1
        ds.PixelData = np.zeros((16, 16), dtype=np.int16).tobytes()
        ds.save_as(ds.filename, enforce_file_format=True)
        sops.append(ds.SOPInstanceUID)
    rs = _file(os.path.join(out, "RS.dcm"), RTStructureSetStorage)
    _patient(rs, study, for_uid, "RTSTRUCT")
    rs.SeriesInstanceUID, rs.SeriesNumber, rs.SeriesDescription = generate_uid(), 9, "structures"
    rs.StructureSetLabel, rs.StructureSetDate, rs.StructureSetTime = label, date, "090000"
    rf, st, se = Dataset(), Dataset(), Dataset()
    rf.FrameOfReferenceUID = for_uid
    st.ReferencedSOPClassUID, st.ReferencedSOPInstanceUID = "1.2.840.10008.3.1.2.3.1", study
    se.SeriesInstanceUID, se.ContourImageSequence = series, []
    st.RTReferencedSeriesSequence, rf.RTReferencedStudySequence = [se], [st]
    rs.ReferencedFrameOfReferenceSequence = [rf]
    roi = Dataset()
    roi.ROINumber, roi.ReferencedFrameOfReferenceUID, roi.ROIName = 1, for_uid, "GTV"
    rs.StructureSetROISequence = [roi]
    rs.save_as(rs.filename, enforce_file_format=True)
    if not plan:
        return
    rp = _file(os.path.join(out, "RP.dcm"), "1.2.840.10008.5.1.4.1.1.481.5")
    _patient(rp, study, for_uid, "RTPLAN")
    rp.SeriesInstanceUID, rp.SeriesNumber, rp.SeriesDescription = generate_uid(), 10, "plan"
    rp.RTPlanLabel, rp.RTPlanDate = label, date
    it = Dataset()
    it.ReferencedSOPClassUID = RTStructureSetStorage
    it.ReferencedSOPInstanceUID = generate_uid() if broken else rs.SOPInstanceUID
    rp.ReferencedStructureSetSequence = [it]
    if fractions:
        fg = Dataset()
        fg.FractionGroupNumber, fg.NumberOfFractionsPlanned = 1, fractions
        rp.FractionGroupSequence = [fg]
    rp.save_as(rp.filename, enforce_file_format=True)
    rd = _file(os.path.join(out, "RD.dcm"), "1.2.840.10008.5.1.4.1.1.481.2")
    _patient(rd, study, for_uid, "RTDOSE")
    rd.SeriesInstanceUID, rd.SeriesNumber, rd.SeriesDescription = generate_uid(), 11, "dose"
    rd.DoseSummationType, rd.DoseUnits, rd.DoseType = "PLAN", "GY", "PHYSICAL"
    it = Dataset()
    it.ReferencedSOPClassUID = "1.2.840.10008.5.1.4.1.1.481.5"
    it.ReferencedSOPInstanceUID = generate_uid() if broken else rp.SOPInstanceUID
    rd.ReferencedRTPlanSequence = [it]
    rd.save_as(rd.filename, enforce_file_format=True)


def test_choices(tmp):
    """Allowed values from the data (enum, check, list back to the model); whole folder paths; FD / FP plans."""
    import json as _json
    from harness import Agent, Toolset, tool
    ran = []

    @tool("pick", "x", {"type": "object", "properties": {"plan": {"type": "string"}, "big": {"type": "string"},
                                                         "one": {"type": "string"}}})
    def pick(plan=None, big=None, one=None):
        ran.append((plan, big))
        return f"ok {plan} {big}"
    pick.choices = lambda: {"plan": ["Fx1", "Fx6 FD", "Fx6 FP"], "big": [f"v{i}" for i in range(50)],
                            "one": ["a", "b"]}
    pick.multi = ("plan",)
    sch = pick.schema()["function"]["parameters"]["properties"]
    check("choices: few single values are offered as enum, many are not; list arguments get them in the text",
          sch["one"].get("enum") == ["a", "b"] and "enum" not in sch["big"] and "enum" not in sch["plan"]
          and "Values: Fx1, Fx6 FD, Fx6 FP" in sch["plan"].get("description", ""), str(sch))
    a, err = pick.check({"plan": "fx6 fd, FX6  FP"})
    check("choices: case / spaces do not matter, comma lists are allowed where the argument takes several",
          err is None and a["plan"] == "Fx6 FD,Fx6 FP", f"{a} {err}")
    _, err = pick.check({"one": "a,b"})
    check("choices: a comma list for a single-value argument is not run", bool(err) and "(one value)" in err, str(err))

    class Stub:
        def __init__(self, replies):
            self.replies, self.msgs = list(replies), None

        def chat(self, msgs, schemas):
            self.msgs = msgs
            r = self.replies.pop(0)
            return r if isinstance(r, dict) else {"content": r}

    def call(**args):
        return {"content": "", "tool_calls": [{"id": "1", "type": "function", "function": {
            "name": "pick", "arguments": _json.dumps(args)}}]}

    m = Stub([call(plan="Fraction 6 delivered"), call(plan="Fx6 FD"), "done"])
    Agent(m, [Toolset("t", [pick], instructions="FD = delivered dose")], "sys").ask("delivered dose of fraction 6")
    tools_out = [x["content"] for x in m.msgs if x.get("role") == "tool"]
    check("choices: a value not in the data is not run; the model gets the values and picks one itself",
          ran == [("Fx6 FD", None)] and tools_out[0].startswith("NOT RUN") and "Fx6 FD, Fx6 FP" in tools_out[0],
          f"{ran} {tools_out[:1]}")
    check("choices: toolset instructions (glossary) are added to the system prompt",
          m.msgs[0]["content"].endswith("FD = delivered dose"), m.msgs[0]["content"][-60:])

    # a baseline plan, FD / FP folders inside a fraction folder, and a fraction with broken UID references
    from toolsets import dicom
    case = os.path.join(tmp, "case_fdfp")
    o = os.path.join(case, "original")
    _rt_set(os.path.join(o, "Plan"), "AKZ01_NSCLC_35x2Gy", date="20240101", plan=True, fractions=35)
    _rt_set(os.path.join(o, "Fx6", "FD"), "AKZ01_FX6_ADAPT", date="20240110", plan=True)
    _rt_set(os.path.join(o, "Fx6", "FP"), "AKZ01_FX6_ADAPT", date="20240110", plan=True)
    _rt_set(os.path.join(o, "Fx12"), "AKZ01_FX12_ADAPT", date="20240117", plan=True, broken=True)
    ts = dicom.setup({"folder": case})
    t = {x.name: x for x in ts.tools}
    ls = t["list_series"].call({}).text
    line = lambda mod, fol: next((x for x in ls.split("\n") if f"| {mod} |" in x and f"folder={fol}" in x), "")
    sid = lambda mod, fol: line(mod, fol).split(" | ")[0]
    check("folders: the whole path is shown (Fx6/FD, Fx6/FP)", "folder=Fx6/FD" in ls and "folder=Fx6/FP" in ls, ls)
    names = t["list_series"].allowed_values()["plan"]
    check("plans: named after their own label, same label told apart by folder (no naming rules)",
          sorted(names) == ["AKZ01_FX12_ADAPT", "AKZ01_FX6_ADAPT FD", "AKZ01_FX6_ADAPT FP", "AKZ01_NSCLC_35x2Gy"],
          str(names))
    check("plans: image, structure set, plan and dose of FD linked by UID references",
          all("plan=AKZ01_FX6_ADAPT FD" in line(m_, "Fx6/FD") for m_ in ("CT", "RTSTRUCT", "RTPLAN", "RTDOSE")), ls)
    check("plans: ordered by date, day relative to the first plan, fractions planned from the RT plan",
          "AKZ01_NSCLC_35x2Gy: #1, day +0, label 'AKZ01_NSCLC_35x2Gy', 35 fractions planned" in ls
          and "AKZ01_FX12_ADAPT: #4, day +16" in ls, ls)
    d12 = _json.loads(t["get_series_details"].call({"series_id": sid("RTDOSE", "Fx12")}).text)
    p12 = _json.loads(t["get_series_details"].call({"series_id": sid("RTPLAN", "Fx12")}).text)
    check("plans: broken UID references -> weaker evidence, named (same frame of reference)",
          d12.get("plan") == "AKZ01_FX12_ADAPT" and d12.get("plan_found_by") == "same frame of reference"
          and p12.get("plan_found_by") == "same frame of reference as the structure set"
          and any("broken" in x for x in d12.get("references", [])), f"{d12} {p12}")
    rs6 = _json.loads(t["get_series_details"].call({"series_id": sid("RTSTRUCT", "Fx6/FD")}).text)
    check("details: what references a series is shown (structure set <- plan)",
          any(sid("RTPLAN", "Fx6/FD") in x for x in rs6.get("referenced_by", [])), str(rs6))
    tg = _json.loads(t["get_series_details"].call({"series_id": sid("RTPLAN", "Plan"),
                                                   "tags": "RTPlanLabel, PatientName, FractionGroupSequence"}).text)
    check("details: any DICOM field by keyword; person names never shown; sequences summarised",
          tg.get("RTPlanLabel") == "AKZ01_NSCLC_35x2Gy" and "not shown" in tg.get("PatientName", "")
          and str(tg.get("FractionGroupSequence", "")).startswith("sequence of 1"), str(tg))
    wh = t["list_series"].call({"where": "DoseSummationType=PLAN"}).text
    check("list_series: where= filters on any header field; identifying fields refused",
          wh.startswith("4 series (4 RTDOSE)") and
          t["list_series"].call({"where": "PatientName=MUSTER"}).text.startswith("NOT RUN"), wh[:80])
    nr = [t["list_series"].call({"where": w}).text for w in
          ("Manufacturer", "DoseSummationType=", "OtherPatientIDsSequence=4711", "StructureSetDate=2024",
           "PatientWeight=70", "FractionGroupSequence=1")]
    check("list_series: where= refuses no value, identifying fields, dates and sequences",
          all(x.startswith("NOT RUN") for x in nr), " / ".join(x[:50] for x in nr))
    tg2 = _json.loads(t["get_series_details"].call({"series_id": sid("RTPLAN", "Plan"),
                                                    "tags": "RTPlanDate, PatientSex, RTPlanLabel"}).text)
    check("details: dates and other identifying fields are never shown",
          "not shown" in tg2.get("RTPlanDate", "") and "not shown" in tg2.get("PatientSex", "")
          and tg2.get("RTPlanLabel") == "AKZ01_NSCLC_35x2Gy", str(tg2))
    fd = t["list_series"].call({"folder": "FD"}).text
    check("folders: folder='FD' = only the FD folders",
          "folder=Fx6/FD" in fd and "folder=Fx6/FP" not in fd and "folder=Fx12" not in fd, fd)
    dry = t["export_mha"].call({"scope": "AKZ01_FX6_ADAPT FD"}).text
    check("export: scope=<plan> exports only that plan",
          "RTSTRUCTs to convert: 1" in dry and "scope: AKZ01_FX6_ADAPT FD (4 series)" in dry, dry)
    bad = t["export_mha"].call({"scope": "delivered"}).text
    check("export: an unknown scope is not run and lists plans and folders",
          bad.startswith("NOT RUN") and "AKZ01_FX6_ADAPT FD" in bad and "Fx6/FP" in bad, bad)
    check("tools: general structure tools replace the special ones",
          {"measure_structures", "structure_op", "transform_images"} <= set(t) and
          not {"structure_stats", "structure_values", "merge_structures", "expand_structure", "crop_to_structure",
               "resample_images"} & set(t), str(sorted(t)))
    check("glossary: FD / FP vocabulary is part of the dicom instructions", "FD = delivered dose" in ts.instructions)
    a_, bad_ = t["list_structures"].check({"series_id": "akz01_fx6_adapt fd"})
    ls_fd = t["list_structures"].call(a_).text
    check("list_structures: a plan name selects its RTSTRUCT (case-insensitive), result names the set",
          not bad_ and ls_fd.startswith("1 structures:") and f"[{sid('RTSTRUCT', 'Fx6/FD')} AKZ01_FX6_ADAPT FD]" in ls_fd
          and "GTV" in ls_fd, f"{bad_} {ls_fd}")
    _, bad_ = t["list_structures"].check({"series_id": "Fraction 6"})
    check("list_structures: an unknown name is not run and lists the plan names",
          bool(bad_) and "AKZ01_FX6_ADAPT FD" in bad_, str(bad_))


def _ct(out, n, z0, series, study, for_uid, desc, name="CT"):
    """n CT slices at z0, z0+3, ... in folder out (series / FoR given, so phases can share one series)."""
    os.makedirs(out, exist_ok=True)
    for k in range(n):
        ds = _file(os.path.join(out, f"{name}{k}.dcm"), CTImageStorage)
        _patient(ds, study, for_uid, "CT")
        ds.SeriesInstanceUID, ds.SeriesNumber, ds.InstanceNumber = series, 2, k + 1
        ds.SeriesDescription = desc
        ds.ImagePositionPatient, ds.ImageOrientationPatient = [0, 0, float(z0 + k * 3)], [1, 0, 0, 0, 1, 0]
        ds.PixelSpacing, ds.SliceThickness, ds.Rows, ds.Columns = [1, 1], 3, 16, 16
        ds.SamplesPerPixel, ds.PhotometricInterpretation = 1, "MONOCHROME2"
        ds.BitsAllocated, ds.BitsStored, ds.HighBit, ds.PixelRepresentation = 16, 16, 15, 1
        ds.RescaleIntercept, ds.RescaleSlope = 0, 1
        ds.PixelData = np.zeros((16, 16), dtype=np.int16).tobytes()
        ds.save_as(ds.filename, enforce_file_format=True)


def test_cbct_like(tmp):
    """4D phases in one series, non-DICOM projections, structure set with rewritten UIDs (geometry, frame of reference)."""
    import json as _json
    from toolsets import dicom
    case = os.path.join(tmp, "case_cbct")
    o = os.path.join(case, "original", "pat")
    study = generate_uid()
    # 4D CT: two phases share ONE SeriesInstanceUID, told apart only by SeriesDescription
    s4, f4 = generate_uid(), generate_uid()
    _ct(os.path.join(o, "4DCT"), 6, 0, s4, study, f4, "Thorax RPM 0%", "A")
    _ct(os.path.join(o, "4DCT"), 6, 0, s4, study, f4, "Thorax RPM 50%", "B")
    # raw projections that are not DICOM
    os.makedirs(os.path.join(o, "IMAGES"))
    for k in range(3):
        open(os.path.join(o, "IMAGES", f"p{k}.his"), "wb").write(b"\0" * 64)
    # planning CT (own FoR) and a structure set whose UIDs were rewritten: image reference broken, other FoR,
    # contours on the CT's slices; an RT plan in another folder with another label but the structure set's FoR
    sct, fct, frs = generate_uid(), generate_uid(), generate_uid()
    _ct(os.path.join(o, "CT_SET", "ct"), 8, 100, sct, study, fct, "Thorax nativ")
    rs = _file(os.path.join(o, "CT_SET", "rs", "RS.dcm"), RTStructureSetStorage)
    os.makedirs(os.path.dirname(rs.filename))
    _patient(rs, study, frs, "RTSTRUCT")
    rs.SeriesInstanceUID, rs.SeriesNumber, rs.StructureSetLabel = generate_uid(), 9, "Lunge re"
    rf, st, se = Dataset(), Dataset(), Dataset()
    rf.FrameOfReferenceUID = frs
    st.ReferencedSOPClassUID, st.ReferencedSOPInstanceUID = "1.2.840.10008.3.1.2.3.1", study
    se.SeriesInstanceUID, se.ContourImageSequence = generate_uid(), []
    st.RTReferencedSeriesSequence, rf.RTReferencedStudySequence = [se], [st]
    rs.ReferencedFrameOfReferenceSequence = [rf]
    roi, rc = Dataset(), Dataset()
    roi.ROINumber, roi.ReferencedFrameOfReferenceUID, roi.ROIName = 1, frs, "PTV"
    cs = []
    for k in range(1, 7):
        c = Dataset()
        z = float(100 + k * 3)
        c.ContourGeometricType, c.NumberOfContourPoints = "CLOSED_PLANAR", 4
        c.ContourData = [4, 4, z, 10, 4, z, 10, 10, z, 4, 10, z]
        cs.append(c)
    rc.ReferencedROINumber, rc.ContourSequence = 1, cs
    rs.StructureSetROISequence, rs.ROIContourSequence = [roi], [rc]
    rs.save_as(rs.filename, enforce_file_format=True)
    rp = _file(os.path.join(o, "PLAN", "RP.dcm"), "1.2.840.10008.5.1.4.1.1.481.5")
    os.makedirs(os.path.dirname(rp.filename))
    _patient(rp, study, frs, "RTPLAN")
    rp.SeriesInstanceUID, rp.SeriesNumber, rp.RTPlanLabel = generate_uid(), 10, "Met UL"
    rp.FrameOfReferenceUID = frs
    it = Dataset()
    it.ReferencedSOPClassUID, it.ReferencedSOPInstanceUID = RTStructureSetStorage, generate_uid()
    rp.ReferencedStructureSetSequence = [it]
    rp.save_as(rp.filename, enforce_file_format=True)

    ts = dicom.setup({"folder": case})
    t = {x.name: x for x in ts.tools}
    ls = t["list_series"].call({}).text
    phases = [x for x in ls.split("\n") if "folder=pat/4DCT" in x]
    check("4D: phases sharing one SeriesInstanceUID become separate series (one image per position each)",
          len(phases) == 2 and all("slices=6" in x and "split by series_description" in x for x in phases)
          and "RPM 0%" in phases[0] and "RPM 50%" in phases[1], "\n".join(phases) or ls)
    check("not DICOM: files that are not read are listed by folder and extension",
          "not DICOM" in ls and "pat/IMAGES: 3 .his" in ls, ls[-200:])
    ct_id = next(x.split(" | ")[0] for x in ls.split("\n") if "Thorax nativ" in x)
    d_ct = _json.loads(t["get_series_details"].call({"series_id": ct_id}).text)
    rp_id = next(x.split(" | ")[0] for x in ls.split("\n") if "| RTPLAN |" in x)
    d_rp = _json.loads(t["get_series_details"].call({"series_id": rp_id}).text)
    check("plans: broken image reference -> the image the contours lie on (geometry, named)",
          d_ct.get("plan") == "Lunge re" and str(d_ct.get("plan_found_by", "")).startswith("same geometry"),
          str(d_ct))
    check("plans: RT plan joins the structure set with the same frame of reference (other label, other folder)",
          d_rp.get("plan") == "Lunge re" and d_rp.get("plan_found_by") == "same frame of reference as the structure set",
          str(d_rp))
    dry = t["export_mha"].call({}).text
    check("export dry run: says which image an RTSTRUCT goes on, and why (same geometry, UIDs differ)",
          "RTSTRUCTs to convert: 1" in dry and f"on {ct_id} (same geometry" in dry, dry)
    dry_bad = t["export_mha"].call({"reference_series_id": next(x.split(" | ")[0] for x in phases)}).text
    check("export dry run: a given reference the contours do not fit is refused before running",
          "RTSTRUCTs to convert: 0" in dry_bad and "do not lie on its slices" in dry_bad, dry_bad)


def _box_ct(out, series, study, for_uid):
    """48x48x20 CT, 2 mm pixels, 2.5 mm slices from z=0: air, a body box (0 HU) and an off-centre insert (500 HU)."""
    os.makedirs(out, exist_ok=True)
    xs = -47 + 2.0 * np.arange(48)
    X_, Y_ = np.meshgrid(xs, xs)
    for k in range(20):
        z = 2.5 * k
        ds = _file(os.path.join(out, f"CT{k}.dcm"), CTImageStorage)
        _patient(ds, study, for_uid, "CT")
        ds.SeriesInstanceUID, ds.SeriesNumber, ds.InstanceNumber, ds.SeriesDescription = series, 3, k + 1, "Thorax"
        ds.ImagePositionPatient, ds.ImageOrientationPatient = [-47.0, -47.0, z], [1, 0, 0, 0, 1, 0]
        ds.PixelSpacing, ds.SliceThickness, ds.Rows, ds.Columns = [2, 2], 2.5, 48, 48
        ds.SamplesPerPixel, ds.PhotometricInterpretation = 1, "MONOCHROME2"
        ds.BitsAllocated, ds.BitsStored, ds.HighBit, ds.PixelRepresentation = 16, 16, 15, 1
        ds.RescaleIntercept, ds.RescaleSlope = 0, 1
        ds.PixelData = _box_hu(X_, Y_, np.full_like(X_, z)).astype(np.int16).tobytes()
        ds.save_as(ds.filename, enforce_file_format=True)
    return xs


def _box_hu(x, y, z):
    v = np.full(np.shape(x), -1000.0)
    v[(x > -36) & (x < 24) & (y > -30) & (y < 18) & (z > 4) & (z < 44)] = 0
    v[(x > 4) & (x < 18) & (y > -16) & (y < -2) & (z > 14) & (z < 30)] = 500
    v[(x > -30) & (x < -16) & (y > 8) & (y < 24) & (z > 28) & (z < 40)] = 300
    v[(x > -10) & (x < 0) & (y > 6) & (y < 16) & (z > 6) & (z < 18)] = -600
    return v


def test_xvi_and_checks(tmp):
    """XVI CBCT (NKI compression, cut-off ReferenceUID, truncated volume, identifiers in INI), dataset checks,
    reference chain after anonymization."""
    import json as _json
    from toolsets import dicom
    from toolsets.dicom import xvi as XV
    rng = np.random.default_rng(1)
    v = np.cumsum(rng.integers(-3, 4, 5000)).astype(np.int16)
    v[100:400] = 7
    v[1000] = 30000
    v[1001] = -30000
    for mode in (1, 2):
        buf = XV.nki_compress(v, mode)
        okp = np.array_equal(XV._nki_python(buf, len(v)), v)
        okc = XV._clib() is None or np.array_equal(XV.nki_decompress(buf, len(v)), v)
        check(f"NKI mode {mode}: decoded = original (Python{' and C' if XV._clib() else ''})", okp and okc)
    buf = XV.nki_compress(v, 2)
    errs = []
    for bad in (buf[:len(buf) // 2], buf[:30] + bytes([buf[30] ^ 0x01]) + buf[31:]):
        try:
            XV.nki_decompress(bad, len(v))
            errs.append("no error")
        except XV.XviError as e:
            errs.append(str(e))
    check("NKI: truncated or damaged data raise an error (never a silent wrong image)",
          all(e != "no error" for e in errs), str(errs))
    U = __import__("toolsets.dicom.uids", fromlist=["x"])
    check("UIDs: a cut-off UID matches the full one, a short or different one does not",
          U.uid_match("1.2.3.4.5.6.7.8.9.10.11.12", "1.2.3.4.5.6.7.8.9.10.11.12.13.14") == "truncated"
          and U.uid_match("1.2.3", "1.2.3.4.5") == "" and U.uid_match("1.2.3.4.5.6.7.8.9.10.11.99",
                                                                        "1.2.3.4.5.6.7.8.9.10.11.12.13") == "")

    case = os.path.join(tmp, "case_xvi")
    o = os.path.join(case, "original", "pat")
    study, ser, foru = generate_uid(), generate_uid(), generate_uid()
    xs = _box_ct(os.path.join(o, "CT_SET", ser), ser, study, foru)
    # REFSCAN: the CT as XVI keeps it (grid lines in cm, values HU + 1000)
    zs = 2.5 * np.arange(20)
    Z_, Y_, X_ = np.meshgrid(zs, xs, xs, indexing="ij")
    XV.write_volume(os.path.join(o, "CT_SET", ser, "ref.REFSCAN"), (_box_hu(X_, Y_, Z_) + 1000).astype(np.int16),
                    [xs / 10, xs / 10, zs / 10], field="rectilinear")
    # RTSTRUCT on the CT with a CUT-OFF series UID, RTPLAN -> RTSTRUCT with the full SOP UID
    rs = _file(os.path.join(o, "RT", "RS.dcm"), RTStructureSetStorage)
    os.makedirs(os.path.dirname(rs.filename))
    _patient(rs, study, foru, "RTSTRUCT")
    rs.SeriesInstanceUID, rs.SeriesNumber, rs.StructureSetLabel = generate_uid(), 9, "Lunge"
    rf, st, se = Dataset(), Dataset(), Dataset()
    rf.FrameOfReferenceUID = foru
    st.ReferencedSOPClassUID, st.ReferencedSOPInstanceUID = "1.2.840.10008.3.1.2.3.1", study
    se.SeriesInstanceUID, se.ContourImageSequence = ser[:max(24, len(ser) - 6)], []
    st.RTReferencedSeriesSequence, rf.RTReferencedStudySequence = [se], [st]
    rs.ReferencedFrameOfReferenceSequence = [rf]
    roi, rc, c = Dataset(), Dataset(), Dataset()
    roi.ROINumber, roi.ReferencedFrameOfReferenceUID, roi.ROIName = 1, foru, "PTV"
    c.ContourGeometricType, c.NumberOfContourPoints, c.ContourData = "CLOSED_PLANAR", 4, \
        [5, -15, 20.0, 17, -15, 20.0, 17, -3, 20.0, 5, -3, 20.0]
    rc.ReferencedROINumber, rc.ContourSequence = 1, [c]
    rs.StructureSetROISequence, rs.ROIContourSequence = [roi], [rc]
    rs.save_as(rs.filename, enforce_file_format=True)
    rp = _file(os.path.join(o, "RT", "RP.dcm"), "1.2.840.10008.5.1.4.1.1.481.5")
    _patient(rp, study, foru, "RTPLAN")
    rp.SeriesInstanceUID, rp.SeriesNumber, rp.RTPlanLabel, rp.FrameOfReferenceUID = generate_uid(), 10, "Lunge", foru
    it = Dataset()
    it.ReferencedSOPClassUID, it.ReferencedSOPInstanceUID = RTStructureSetStorage, rs.SOPInstanceUID
    rp.ReferencedStructureSetSequence = [it]
    rp.save_as(rp.filename, enforce_file_format=True)
    # a truncated CT slice in its own series
    bad = os.path.join(o, "BROKEN")
    _ct(bad, 2, 0, generate_uid(), study, foru, "broken")
    with open(os.path.join(bad, "CT1.dcm"), "r+b") as f:
        f.truncate(os.path.getsize(f.name) - 300)
    # XVI CBCT: online frame -> DICOM (cm, row vectors): x_d = z_o + tx, y_d = y_o + ty, z_d = -x_o + tz
    tuid, suid = "1.3.46.423632.1358" + "2" * 12 + ".11", "1.3.46.423632.1358" + "2" * 12 + ".11.5.2018"
    rec = os.path.join(o, "IMAGES", f"img_{tuid}", "Reconstruction")
    os.makedirs(rec)
    M = "0 0 -1 0  0 1 0 0  1 0 0 0  0.0 0.0 2.4 1"
    Mc = "0 0 -1 0  0 1 0 0  1 0 0 0  0.3 0.0 2.4 1"
    n1, n2, n3, sp = 24, 40, 40, 0.2
    c1, c2, c3 = (np.arange(n) * sp - (n - 1) * sp / 2 for n in (n1, n2, n3))
    K3, J3, I3 = np.meshgrid(c3, c2, c1, indexing="ij")                 # arr[k, j, i]: i = online x (dim1)
    cb = (_box_hu(K3 * 10, J3 * 10, (-I3 + 2.4) * 10) + 1000).astype(np.int16)
    ext = [(c1[0], c1[-1]), (c2[0], c2[-1]), (c3[0], c3[-1])]
    XV.write_volume(os.path.join(rec, suid + ".SCAN"), cb, ext, compress=True,
                    extra=["#$$ScanToSiddon= 0 -1 0 0 0 0 -1 0 1 0 0 0 0 0 0 1"])
    open(os.path.join(rec, suid + ".INI"), "w").write(
        f"[IDENTIFICATION]\nPatientID=1234567\nTreatmentUID={tuid}\nReferenceUID={ser[:max(24, len(ser) - 4)]}\n"
        f"ScanUID={suid}\n[XVI]\nReferenceCacheDirectory=D:\\XVIClinical\\patient_1234567\\CT_SET\\{ser}\\\n")
    open(os.path.join(rec, suid + ".INI.XVI"), "w").write(
        f"[ALIGNMENT]\nOnlineToRefTransformUnMatched={M}\nOnlineToRefTransformCorrection={Mc}\n"
        "Align.correction=0.3, 0.0, 0.0, 0.0, 0.0, 0.0\nCorrectionApprovalStatus=1\nCorrectionApprovalBy=abc\n")
    open(os.path.join(rec, tuid + ".INI"), "w").write(
        "[IDENTIFICATION]\nFirstName=Erika\nLastName=Musterfrau\nDOB=01.02.1950\n"
        "[RECONSTRUCTION]\nAcquisitionDate=03.04.2016\nTubeKV=120\n")
    # a second CBCT, truncated
    rec2 = os.path.join(o, "IMAGES", "img_1.3.46.423632.99999999999999999.1", "Reconstruction")
    os.makedirs(rec2)
    XV.write_volume(os.path.join(rec2, "s2.SCAN"), cb.astype(np.int32), ext)
    with open(os.path.join(rec2, "s2.SCAN"), "r+b") as f:
        f.truncate(os.path.getsize(f.name) // 2)
    open(os.path.join(rec2, "s2.INI.XVI"), "w").write(f"[ALIGNMENT]\nOnlineToRefTransformUnMatched={M}\n")
    # a second copy of the patient folder
    shutil.copytree(os.path.join(o, "RT"), os.path.join(case, "original", "pat_old", "RT"))

    ts = dicom.setup({"folder": case})
    t = {x.name: x for x in ts.tools}
    lx = t["list_xvi"].call({}).text
    x1 = next((l for l in lx.split("\n") if l.startswith("X01")), "")
    x2 = next((l for l in lx.split("\n") if l.startswith("X02")), "")
    check("XVI: CBCT listed, NKI compressed volume complete, reference CT found from a cut-off ReferenceUID",
          "complete (NKI compressed)" in x1 and "reference: P001-S" in x1 and "cut off" in x1, lx)
    check("XVI: truncated volume reported", "truncated" in x2, lx)
    check("XVI: clinical match and its approval shown; values called not HU",
          "clinical match T 0.3" in x1 and "approved" in x1 and "not HU" in lx, x1)
    ci = t["check_identifiers"].call({}).text
    check("identifiers outside DICOM: INI PatientID / names / birth date / dates / path number counted, no values",
          all(k in ci for k in ("PatientID", "FirstName", "DOB", "AcquisitionDate", "patient number in path"))
          and "1234567" not in ci and "Musterfrau" not in ci and "not anonymous as a whole" in ci, ci)
    cd = t["check_dataset"].call({}).text
    check("check_dataset: truncated DICOM, truncated XVI, duplicate folder, cut-off UID reference",
          "truncated DICOM files" in cd and "XVI: CBCT X02" in cd and "truncated: " in cd
          and "pat_old" in cd and "cut-off UIDs" in cd, cd)
    dry = t["export_xvi"].call({"scans": "X01,X02"}).text
    check("export_xvi dry run: X01 on the CT, X02 skipped (truncated)",
          "X01 -> X01_cbct.mha on P001-S" in dry and "X02: skipped - truncated" in dry, dry)
    try:
        import SimpleITK as sitk
        have_sitk = True
    except ImportError:
        have_sitk = False
    if have_sitk:
        res_ = t["export_xvi"].call({"scans": "X01", "dry_run": False}).text
        out = os.path.join(case, "xvi")
        info = _json.load(open(os.path.join(out, "X01.json"))) if os.path.isfile(os.path.join(out, "X01.json")) else {}
        q, rc_ = info.get("qc") or {}, info.get("refscan_check") or {}
        q = {**q, "ok": q.get("ok") and (q.get("axis_order") or {}).get("ok") and (q.get("scanner") or {}).get("ok")}
        check("export_xvi: geometry check passes (CBCT correlates with the CT, clearly better than 2 cm shifted)",
              q.get("ok") is True and "geometry OK" in res_, f"{res_} {q}")
        check("export_xvi: REFSCAN lines up with the CT; value scale measured (HU + 1000)",
              rc_.get("ok") is True and "1.000 * HU + 1000" in rc_.get("value_fit", ""), str(rc_))
        img = sitk.ReadImage(os.path.join(out, "X01_cbct.mha"))
        idx = img.TransformPhysicalPointToIndex((11.0, -9.0, 22.0))       # centre of the 500 HU insert
        check("export_xvi: the insert lies where it is in the CT (raw value 1500 at its DICOM position)",
              int(img[idx]) == 1500 and os.path.isfile(os.path.join(out, "X01_qc.png")), str(int(img[idx])))
    an = t["anonymize_dicom"].call({"dry_run": False}).text
    check("anonymization: reference chain checked (cut-off UID link lost and explained, full link kept); "
          "non-DICOM files named as not anonymized",
          "reference links kept: " in an and "LOST" in an and "NOT anonymized" in an, an)
    rep = open(os.path.join(case, "anonymized", "anonymization_report.txt"), encoding="utf-8").read()
    check("anonymization report: lost link explained, identifiers in INI files listed",
          "cut-off UID" in rep and "PatientID" in rep and "NOT DICOM" in rep, rep[-1200:])


def test_console_selection(tmp):
    """Import step: pick files/folders on the drive instead of copying everything."""
    import console as CON
    root = os.path.join(tmp, "usb")
    for rel in ["P1/CT/a.dcm", "P1/CT/b.dcm", "P1/RS/s.dcm", "P2/CT/c.dcm", "notes.txt"]:
        f = os.path.join(root, rel)
        os.makedirs(os.path.dirname(f), exist_ok=True)
        open(f, "wb").write(b"x" * 10)
    j = lambda *a: os.path.join(root, *a)
    rel = lambda s: sorted(os.path.relpath(f, root).replace(os.sep, "/") for f in s.files())
    s = CON.Selection(root)
    s.toggle(j("P1"))
    check("selection: a folder means everything in it", rel(s) == ["P1/CT/a.dcm", "P1/CT/b.dcm", "P1/RS/s.dcm"], rel(s))
    check("selection: single folder -> its contents are copied", s.base() == j("P1"), s.base())
    s.toggle(j("P1", "CT", "b.dcm"))
    check("selection: un-pick one file inside a picked folder",
          rel(s) == ["P1/CT/a.dcm", "P1/RS/s.dcm"] and s.partly(j("P1")) and s.picked(j("P1", "RS")), rel(s))
    s.toggle(j("P2", "CT"))
    check("selection: picks in two folders, common parent kept", s.base() == root and
          rel(s) == ["P1/CT/a.dcm", "P1/RS/s.dcm", "P2/CT/c.dcm"], (s.base(), rel(s)))
    s.toggle(j("P1"))
    check("selection: picking a partly picked folder takes all of it", rel(s) == [
        "P1/CT/a.dcm", "P1/CT/b.dcm", "P1/RS/s.dcm", "P2/CT/c.dcm"] and len(s.sel) == 2, s.sel)
    check("selection: number ranges", CON._parse_numbers("1,3-5 9", 6) == [1, 3, 4, 5]
          and CON._parse_numbers("o 2", 6) is None)
    out = os.path.join(tmp, "case_sel", "original")
    s2 = CON.Selection(root)
    s2.toggle(j("P1", "RS"))
    s2.toggle(j("notes.txt"))
    ok = CON.copy_tree(s2.base(), out, files=s2.files())
    got = sorted(os.path.relpath(os.path.join(r, f), out).replace(os.sep, "/") for r, _, fs in os.walk(out) for f in fs)
    check("import copies only the selection, paths kept below the common folder",
          ok and got == ["P1/RS/s.dcm", "notes.txt"], got)


def main():
    tmp = tempfile.mkdtemp(prefix="orin_tests_")
    print(f"orin-agent regression tests (synthetic data) in {tmp}")
    for name, fn in [("anonymization + export check", lambda: test_anonymization(tmp)),
                     ("layout", lambda: test_layout(tmp)), ("structures", test_structures),
                     ("German structure names", test_german_names),
                     ("anonymizer: empty attributes", test_empty_stays_empty),
                     ("harness", test_harness_text), ("structure classes", test_structure_categories), ("UID dictionary", test_uids), ("operation log", lambda: test_journal(tmp)), ("allowed values, folders, FD/FP", lambda: test_choices(tmp)), ("CBCT-like case", lambda: test_cbct_like(tmp)), ("XVI and dataset checks", lambda: test_xvi_and_checks(tmp)),
                     ("import: choose files", lambda: test_console_selection(tmp)),
                     ("command-line tools", test_cli),
                     ("identifiers and names", lambda: test_identifiers_and_names(tmp)),
                     ("thinking mode", test_thinking_harness)]:
        print(f"\n[{name}]")
        try:
            fn()
        except Exception as e:
            check(f"{name}: crashed", False, f"{type(e).__name__}: {e}")
            traceback.print_exc()
    shutil.rmtree(tmp, ignore_errors=True)
    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed" + (f", {len(failed)} FAILED" if failed else ""))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()

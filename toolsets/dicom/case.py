"""Case model: how the series of a scanned folder belong together - no vendor or clinic naming rules.

References come from the DICOM content, UIDs first:
  RTSTRUCT -> image series (RTReferencedSeriesSequence)        RTPLAN -> RTSTRUCT (ReferencedStructureSetSequence)
  RTDOSE   -> RTPLAN / RTSTRUCT                                RT records -> RTPLAN      SEG -> image series
Only where a UID reference is missing (anonymizers often break them) weaker evidence is used, and named:
same label (RTPLAN label = structure set label), same frame of reference, same image origin, same folder.
A tie is left open rather than guessed.

A "plan" here is one structure set with everything that belongs to it (its images, RT plans, doses, records).
RT plans without a structure set in the data are plans of their own. Plans are named after their own label
(structure set label, else RT plan label, else the folder), ordered by date and shown with the day relative to
the patient's first plan - exact dates are not shown (they identify). Reading labels such as 'AKZ01_FX6_ADAPT'
as "fraction 6" is left to the model.
"""
import datetime as dt
import os
import posixpath
import re

import pydicom
import pydicom.datadict

from . import uids as U

ID_FIELDS = {"PatientName", "PatientID", "OtherPatientIDs", "OtherPatientNames", "PatientBirthDate", "PatientSex",
             "PatientAge", "PatientAddress", "PatientTelephoneNumbers", "PatientMotherBirthName", "AccessionNumber",
             "InstitutionName", "InstitutionAddress", "ReferringPhysicianName", "PerformingPhysicianName",
             "OperatorsName", "PhysiciansOfRecord", "ReviewerName", "StationName", "DeviceSerialNumber",
             "StudyDate", "SeriesDate", "AcquisitionDate", "ContentDate", "StructureSetDate", "RTPlanDate",
             "InstanceCreationDate", "StudyTime", "SeriesTime", "AcquisitionTime", "ContentTime",
             "StudyID", "IssuerOfPatientID", "PatientComments", "RequestingPhysician", "ScheduledPerformingPhysicianName",
             "NameOfPhysiciansReadingStudy", "PerformingPhysicianIdentificationSequence",
             "OtherPatientIDsSequence", "PatientBirthTime", "PatientBirthName", "EthnicGroup", "PatientWeight",
             "PatientSize", "Occupation", "AdditionalPatientHistory", "MedicalRecordLocator", "MilitaryRank",
             "BranchOfService", "CountryOfResidence", "RegionOfResidence", "PatientReligiousPreference",
             "PatientInsurancePlanCodeSequence", "ReferencedPatientSequence", "ResponsiblePerson",
             "ResponsibleOrganization", "InstitutionalDepartmentName", "InstitutionCodeSequence", "AdmissionID",
             "IssuerOfAdmissionID", "RequestingService", "PatientState", "PregnancyStatus",
             "PatientPrimaryLanguageCodeSequence", "PersonName", "PersonAddress", "PersonTelephoneNumbers",
             "PersonIdentificationCodeSequence", "ContentCreatorName", "DeviceUID"}
DATE_VRS = {"DA", "DT", "TM"}         # dates and times identify too (exact dates are never shown)


def identifying(kw, vr=None):
    """True for a field the model must never see or filter on: listed fields, person names, dates and times."""
    if kw in ID_FIELDS:
        return True
    if vr is None:
        try:
            vr = pydicom.datadict.dictionary_VR(pydicom.datadict.tag_for_keyword(kw))
        except Exception:
            vr = ""
    return vr == "PN" or vr in DATE_VRS


def _s(ds, kw):
    v = ds.get(kw)
    return "" if v is None else str(v).strip()


def contour_planes(ds):
    """Positions (z, 0.1 mm) of the contour planes of an RTSTRUCT dataset."""
    out = set()
    for roi in ds.get("ROIContourSequence", []):
        for c in roi.get("ContourSequence", []):
            d = c.get("ContourData")
            if d is not None and len(d) >= 3:
                out.add(round(float(d[2]), 1))
    return out


def geometry_match(planes, slice_zs, tol=0.2):
    """Do the contour planes lie on the slices of an image series? Returns (ok, 'n of m planes on its slices').
    Used only where UID references do not link a structure set to its image (anonymizers often rewrite them)."""
    zs = sorted(z for z in slice_zs if z is not None)
    if len(planes) < 5 or len(zs) < 5 or len({round(z, 2) for z in zs}) < len(zs):
        return False, ""
    # a plane or two beyond the image (body / couch contours drawn one slice further) still fits
    on = sum(1 for p in planes if any(abs(p - z) <= tol for z in zs))
    ok = on >= 0.95 * len(planes)
    return ok, f"{on} of {len(planes)} contour planes lie on its slices"


class Case:
    def __init__(self, root, res, rows, files, redact=lambda t: t):
        self.root, self.rows, self.files, self.redact = root, rows, files, redact
        self.by_id = {r["id"]: r for r in rows}
        self._heads = {}
        inst_by_path = {i["path"]: i for i in res["instances"]}
        self.inst_by_path = inst_by_path
        self.uid_to_id = {inst_by_path[p[0]]["series_uid"]: sid for sid, p in files.items()
                          if p[0] in inst_by_path and inst_by_path[p[0]].get("series_uid")}
        self.sop_to_id = {i["sop_uid"]: sid for sid, ps in files.items() for p in ps
                          for i in [inst_by_path.get(p)] if i and i.get("sop_uid")}
        self.refs = {}            # sid -> [(target sid, kind)]   UID references only
        self.truncated_refs = {}  # sid -> number of references matched by a cut-off UID (see uids.find_uid)
        self._build_refs()
        self.plan_of, self.how = {}, {}    # sid -> [plan ids], sid -> how it was matched
        self.plans = {}                    # plan id -> {"label", "name", "order", "day", ...}
        self._build_plans()

    # ------------------------------------------------------------------ basics
    def head(self, sid):
        if sid not in self._heads:
            try:
                self._heads[sid] = pydicom.dcmread(os.path.join(self.root, self.files[sid][0]),
                                                   stop_before_pixels=True)
            except Exception:
                self._heads[sid] = pydicom.Dataset()
        return self._heads[sid]

    def folder(self, sid):
        """Folder of a series inside the case, the whole path (e.g. 'Fx6/FD'); names masked."""
        dirs = {posixpath.dirname(p.replace("\\", "/")) for p in self.files[sid]}
        d = posixpath.commonpath(sorted(dirs)) if len(dirs) > 1 else dirs.pop()
        return self.redact(d) if d else "."

    @staticmethod
    def in_folder(fol, q):
        """'Fx6/FD' (a path) = that folder and below; 'FD' (one name) = every folder with that name."""
        q, f = str(q).strip().strip("/").lower(), fol.lower()
        if "/" in q:
            return f == q or f.startswith(q + "/")
        return q in f.split("/")

    def modality(self, sid):
        return self.by_id[sid]["modality"]

    def origin(self, sid):
        """(x, y, lowest z) of a volume, rounded to 0.1 mm; None for non-volume objects."""
        try:
            ipp = self.head(sid).get("ImagePositionPatient")
            if ipp is None or len(ipp) != 3:
                return None
            zs = [self.inst_by_path[p]["slice_z"] for p in self.files[sid]
                  if self.inst_by_path.get(p, {}).get("slice_z") is not None]
            z = min(zs) if len(zs) > 1 else float(ipp[2])
            return round(float(ipp[0]), 1), round(float(ipp[1]), 1), round(z, 1)
        except Exception:
            return None

    def frame_of_reference(self, sid):
        ds = self.head(sid)
        f = _s(ds, "FrameOfReferenceUID")
        if not f:
            for fr in ds.get("ReferencedFrameOfReferenceSequence", []):
                f = _s(fr, "FrameOfReferenceUID")
                if f:
                    break
        return f

    def date(self, sid):
        """(date, time) of the object as written (used only for ordering)."""
        ds = self.head(sid)
        for d_kw, t_kw in (("StructureSetDate", "StructureSetTime"), ("RTPlanDate", "RTPlanTime"),
                           ("ContentDate", "ContentTime"), ("SeriesDate", "SeriesTime"),
                           ("AcquisitionDate", "AcquisitionTime"), ("StudyDate", "StudyTime")):
            d = _s(ds, d_kw)
            if len(d) >= 8 and d[:8].isdigit():
                return d[:8], _s(ds, t_kw)[:6]
        return "", ""

    def geometry_images(self, rt):
        """Image series of the same patient whose slices the contours of an RTSTRUCT lie on: {sid: how}."""
        if not hasattr(self, "_geo"):
            self._geo = {}
        if rt not in self._geo:
            planes, out = contour_planes(self.head(rt)), {}
            for r in self.rows:
                if (r["patient"] != self.by_id[rt]["patient"] or r["modality"] not in ("CT", "MR", "PT")
                        or r["category"] not in ("image", "derived_image")):
                    continue
                zs = [self.inst_by_path.get(p, {}).get("slice_z") for p in self.files[r["id"]]]
                ok, how = geometry_match(planes, zs)
                if ok:
                    out[r["id"]] = how
            self._geo[rt] = out
        return self._geo[rt]

    # ------------------------------------------------------------------ references (UID only)
    def _lookup(self, table, uid, sid):
        """UID -> series id; a cut-off UID that fits exactly one entry also counts (noted per series)."""
        hit, how = U.find_uid(uid, table)
        if how == "truncated":
            self.truncated_refs[sid] = self.truncated_refs.get(sid, 0) + 1
        return hit or "missing"

    def _build_refs(self):
        for r in self.rows:
            sid, ds, out = r["id"], self.head(r["id"]), []
            for fr in ds.get("ReferencedFrameOfReferenceSequence", []):
                for st in fr.get("RTReferencedStudySequence", []):
                    for se in st.get("RTReferencedSeriesSequence", []):
                        out.append((self._lookup(self.uid_to_id, _s(se, "SeriesInstanceUID"), sid), "image"))
            for kw, kind in (("ReferencedStructureSetSequence", "structures"), ("ReferencedRTPlanSequence", "plan"),
                             ("ReferencedDoseSequence", "dose")):
                for it in ds.get(kw, []):
                    out.append((self._lookup(self.sop_to_id, _s(it, "ReferencedSOPInstanceUID"), sid), kind))
            for it in ds.get("ReferencedSeriesSequence", []):          # SEG, SR, PR, KO ...
                out.append((self._lookup(self.uid_to_id, _s(it, "SeriesInstanceUID"), sid), "series"))
            out = [(t, k) for t, k in out if t != sid]
            self.refs[sid] = list(dict.fromkeys(out))

    def refs_to(self, sid, kind=None):
        return [t for t, k in self.refs.get(sid, []) if t in self.by_id and (kind is None or k == kind)]

    def referenced_by(self, sid):
        return [(s, k) for s, rr in self.refs.items() for t, k in rr if t == sid]

    def broken_refs(self, sid):
        return [k for t, k in self.refs.get(sid, []) if t == "missing"]

    # ------------------------------------------------------------------ plans
    def _assign(self, sid, plans, how):
        plans = list(dict.fromkeys(p for p in plans if p))
        if plans and sid not in self.plan_of:
            self.plan_of[sid], self.how[sid] = plans, how

    def _tie(self, sid, cands):
        """Several candidate plans: the one in the same folder, else none."""
        cands = list(dict.fromkeys(cands))
        if len(cands) <= 1:
            return cands
        near = [p for p in cands if self.folder(p) == self.folder(sid)]
        return near if len(near) == 1 else []

    def _build_plans(self):
        rows, mod = self.rows, self.modality
        rts = [r["id"] for r in rows if mod(r["id"]) == "RTSTRUCT"]
        for rt in rts:
            self._assign(rt, [rt], "itself")
        # images an RTSTRUCT names (UID); a shared image belongs to every structure set that names it
        named = {}
        for rt in rts:
            for img in self.refs_to(rt, "image"):
                named.setdefault(img, []).append(rt)
        for img, ps in named.items():
            near = self._tie(img, ps) if len(ps) > 1 else ps
            self._assign(img, near or ps, "UID reference" if len(ps) == 1 or near else "UID reference (shared)")
        # structure sets whose image reference is broken: the image their contours lie on (geometry)
        for rt in rts:
            if self.refs_to(rt, "image"):
                continue
            hit = [img for img in self.geometry_images(rt) if img not in self.plan_of]
            hit = self._tie(rt, hit) if len(hit) > 1 else hit
            if hit:
                named.setdefault(hit[0], []).append(rt)
                self._assign(hit[0], [rt], "same geometry (" + self.geometry_images(rt)[hit[0]] + ")")
        # RT plans: UID > same frame of reference > same label > same folder; none -> a plan of its own
        labels = {rt: _s(self.head(rt), "StructureSetLabel").upper() for rt in rts}
        for r in rows:
            sid = r["id"]
            if mod(sid) != "RTPLAN":
                continue
            st = [x for x in self.refs_to(sid, "structures") if x in rts]
            if st:
                self._assign(sid, st[:1], "UID reference")
                continue
            fr = _s(self.head(sid), "FrameOfReferenceUID")
            hit = self._tie(sid, [rt for rt in rts if fr and U.uid_match(self.frame_of_reference(rt), fr)
                                  and self.by_id[rt]["patient"] == r["patient"]])
            if hit:
                self._assign(sid, hit, "same frame of reference as the structure set")
                continue
            lab = _s(self.head(sid), "RTPlanLabel").upper()
            hit = self._tie(sid, [rt for rt in rts if lab and labels[rt] == lab
                                  and self.by_id[rt]["patient"] == r["patient"]])
            if hit:
                self._assign(sid, hit, "same label as the structure set")
                continue
            hit = [rt for rt in rts if self.folder(rt) == self.folder(sid)]
            if len(hit) == 1:
                self._assign(sid, hit, "same folder")
            else:
                self._assign(sid, [sid], "itself (no structure set found)")
        # doses and records: UID to plan or structure set > same frame of reference + folder > same folder
        for r in rows:
            sid = r["id"]
            if mod(sid) not in ("RTDOSE", "RTRECORD") and "record" not in r.get("sop_name", "").lower():
                continue
            via = [p for x in self.refs_to(sid, "plan") + self.refs_to(sid, "structures")
                   for p in self.plan_of.get(x, [])]
            if via:
                self._assign(sid, via[:1], "UID reference")
                continue
            fr = self.frame_of_reference(sid)
            hit = self._tie(sid, [p for p in set(sum(self.plan_of.values(), []))
                                  if fr and U.uid_match(self.frame_of_reference(p), fr)])
            if hit:
                self._assign(sid, hit, "same frame of reference")
                continue
            hit = list({p for x, ps in self.plan_of.items() if self.folder(x) == self.folder(sid) for p in ps})
            if len(hit) == 1:
                self._assign(sid, hit, "same folder")
        # remaining series: SEG etc. by UID > same image origin (derived images) > tie by folder
        by_origin = {}
        for img, ps in named.items():
            o = self.origin(img)
            if o:
                for p in ps:
                    by_origin.setdefault(o, []).append(p)
        for r in rows:
            sid = r["id"]
            if sid in self.plan_of:
                continue
            via = [p for x in self.refs_to(sid) for p in self.plan_of.get(x, [])]
            if via:
                self._assign(sid, self._tie(sid, via) or via[:1], "UID reference")
                continue
            o = self.origin(sid)
            cand = list(dict.fromkeys(by_origin.get(o, []))) if o else []
            hit = self._tie(sid, cand) if len(cand) > 1 else cand
            if hit:
                self._assign(sid, hit, "same image origin" + (" and folder" if len(cand) > 1 else ""))
        self._name_plans()

    def _name_plans(self):
        ids = sorted({p for ps in self.plan_of.values() for p in ps})
        multi = len({r["patient"] for r in self.rows}) > 1
        base = {}
        for p in ids:
            ds = self.head(p)
            lab = _s(ds, "StructureSetLabel") or _s(ds, "RTPlanLabel") or _s(ds, "StructureSetName") or \
                _s(ds, "RTPlanName")
            if not lab:
                plans = [x for x, ps in self.plan_of.items() if p in ps and self.modality(x) == "RTPLAN"]
                lab = _s(self.head(plans[0]), "RTPlanLabel") if plans else ""
            lab = self.redact(lab).replace(",", " ").strip()
            seg = self.folder(p).split("/")[-1]
            useful = lab and re.sub(r"\[NAME\]|[\s_\-^.]", "", lab)       # a label that is only a masked name: no
            base[p] = lab if useful else (seg if re.search(r"[A-Za-z]", seg) and "[NAME]" not in seg
                                          else f"plan of {p}")
            self.plans[p] = {"id": p, "label": lab, "patient": self.by_id[p]["patient"], "folder": self.folder(p)}
        groups = {}
        for p in ids:
            groups.setdefault((self.by_id[p]["patient"], base[p].upper()), []).append(p)
        for (pat, _), group in groups.items():
            for p in group:
                name = base[p]
                if len(group) > 1:
                    segs = {q: self.folder(q).split("/") for q in group}
                    own = [s for s in segs[p] if all(s not in segs[o] for o in group if o != p)]
                    name = f"{name} {own[-1]}" if own else f"{name} {p}"
                self.plans[p]["name"] = (f"{pat} " if multi else "") + name
            names = [self.plans[p]["name"] for p in group]
            if len(set(names)) < len(names):
                for p in group:
                    self.plans[p]["name"] = (f"{pat} " if multi else "") + f"{base[p]} {p}"
        # order by date per patient; day relative to the patient's first plan
        for pat in {pl["patient"] for pl in self.plans.values()}:
            mine = [p for p in ids if self.plans[p]["patient"] == pat]
            dated = {p: self._plan_date(p) for p in mine}
            mine.sort(key=lambda p: (dated[p] == ("", ""), dated[p], self.plans[p]["name"]))
            first = next((dated[p][0] for p in mine if dated[p][0]), "")
            for i, p in enumerate(mine, 1):
                self.plans[p]["order"] = i
                d = dated[p][0]
                try:
                    self.plans[p]["day"] = (dt.datetime.strptime(d, "%Y%m%d") -
                                            dt.datetime.strptime(first, "%Y%m%d")).days if d and first else None
                except ValueError:
                    self.plans[p]["day"] = None
            for p in mine:
                rtplans = [x for x, ps in self.plan_of.items() if p in ps and self.modality(x) == "RTPLAN"]
                nf = ""
                for x in rtplans:
                    for fg in self.head(x).get("FractionGroupSequence", []):
                        nf = nf or _s(fg, "NumberOfFractionsPlanned")
                self.plans[p]["fractions_planned"] = nf
                self.plans[p]["rtplan_label"] = self.redact(_s(self.head(rtplans[0]), "RTPlanLabel")) if rtplans else ""

    def _plan_date(self, p):
        d = self.date(p)
        if d[0]:
            return d
        for x, ps in self.plan_of.items():
            if p in ps and self.date(x)[0]:
                return self.date(x)
        return "", ""

    # ------------------------------------------------------------------ queries
    def plan_names(self, sid):
        return [self.plans[p]["name"] for p in self.plan_of.get(sid, []) if p in self.plans]

    def plan_label(self, sid):
        return " + ".join(self.plan_names(sid))

    def all_plan_names(self):
        return [pl["name"] for pl in sorted(self.plans.values(), key=lambda x: (x["patient"], x["order"]))]

    def plan_by_name(self, name):
        for p, pl in self.plans.items():
            if pl["name"].lower() == str(name).strip().lower():
                return p
        return None

    def members(self, p):
        return [x for x, ps in self.plan_of.items() if p in ps]

    def describe_plan(self, p):
        pl = self.plans[p]
        day = f"day +{pl['day']}" if pl.get("day") is not None else "no date"
        bits = [f"#{pl['order']}", day, f"label '{pl['label'] or '-'}'"]
        if pl.get("rtplan_label") and pl["rtplan_label"] != pl["label"]:
            bits.append(f"RT plan label '{pl['rtplan_label']}'")
        bits.append(f"{pl['fractions_planned']} fractions planned" if pl.get("fractions_planned") else
                    "fractions not in the data")
        bits.append(f"folder {pl['folder']}")
        return f"{pl['name']}: " + ", ".join(bits)

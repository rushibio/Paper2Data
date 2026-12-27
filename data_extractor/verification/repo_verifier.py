from __future__ import annotations
import asyncio
import re
from typing import Literal, Optional
import httpx
from bs4 import BeautifulSoup
from pydantic import BaseModel
from data_extractor.schemas import PaperAnalysis, PaperMetadata
from data_extractor.doc_intelligence.link_firewall import is_safe_url

_NCBI_LOCK = asyncio.Lock()
UA_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; GenomicDataExtractor/2.0)"}


class VerificationResult(BaseModel):
    paper_id: str
    cohort_name: str
    accession_or_filename: str
    url: str
    repository: str
    verified_access_level: Literal["OPEN", "CONTROLLED", "UNKNOWN"] = "UNKNOWN"
    verification_status: Literal[
        "VERIFIED_MATCH",
        "VERIFIED_REUSED_OR_MISMATCH",
        "EXISTS_UNLINKED",
        "OPEN_SUPP_VERIFIED",
        "CONTROLLED_TRE_CONFIRMED",
        "NOT_FOUND",
        "RATE_LIMITED",
        "UNVERIFIED",
    ]
    http_status: Optional[int] = None
    repo_title: str = ""
    organism: str = ""
    assay_hint: str = ""
    linked_to_paper: bool = False
    notes: str = ""


def _title_overlap(paper_title: str | None, repo_title: str | None) -> float:
    if not paper_title or not repo_title:
        return 0.0
    stop = {"the", "and", "for", "with", "from", "that", "this", "using", "analysis", "study", "cancer", "colorectal"}
    p_toks = {w for w in re.findall(r"[a-z0-9]{4,}", paper_title.lower()) if w not in stop}
    r_toks = {w for w in re.findall(r"[a-z0-9]{4,}", repo_title.lower()) if w not in stop}
    if not p_toks or not r_toks:
        return 0.0
    return len(p_toks & r_toks) / min(len(p_toks), len(r_toks))


async def _ncbi_get(client: httpx.AsyncClient, url: str, params: dict) -> httpx.Response:
    for attempt in range(3):
        async with _NCBI_LOCK:
            await asyncio.sleep(0.45)
            r = await client.get(url, params=params, timeout=20.0)
        if r.status_code != 429:
            return r
        await asyncio.sleep(1.5 * (attempt + 1))
    return r


async def _verify_ncbi(
    acc: str, db_name: str, meta: PaperMetadata, client: httpx.AsyncClient
) -> tuple[str, str, int | None, str, str, str, bool, str]:
    """Query NCBI E-utilities for GEO (gds), SRA (sra), BioProject (bioproject), or dbGaP (gap)."""
    access = "CONTROLLED" if db_name == "gap" else "OPEN"
    term_acc = acc.split(".")[0] if db_name == "gap" else acc
    query_term = f"{term_acc}[Accession]" if db_name != "gap" else f"{term_acc}"
    try:
        sr = await _ncbi_get(
            client,
            "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi",
            {"db": db_name, "term": query_term, "retmode": "json", "retmax": 3},
        )
        if sr.status_code == 429:
            return "RATE_LIMITED", access, 429, "", "", "", False, "NCBI esearch rate-limited (429)"
        if sr.status_code != 200:
            return "UNVERIFIED", access, sr.status_code, "", "", "", False, f"NCBI esearch HTTP {sr.status_code}"

        idlist = sr.json().get("esearchresult", {}).get("idlist", [])
        if not idlist:
            return "NOT_FOUND", access, 200, "", "", "", False, f"No record in NCBI {db_name}"

        sumr = await _ncbi_get(
            client,
            "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi",
            {"db": db_name, "id": idlist[0], "retmode": "json"},
        )
        if sumr.status_code == 429:
            return "RATE_LIMITED", access, 429, "", "", "", False, "NCBI esummary rate-limited (429)"
        if sumr.status_code != 200:
            return "EXISTS_UNLINKED", access, sumr.status_code, "", "", "", False, "Found ID; esummary failed"

        doc = sumr.json().get("result", {}).get(idlist[0], {})
        raw_blob = str(doc)

        # dbGaP nests fields under d_study_results
        if db_name == "gap":
            title = str(doc.get("d_study_results", {}).get("d_study_name") or doc.get("title") or "")[:300]
            organism = "Homo sapiens"
            assay = str(doc.get("d_study_results", {}).get("d_study_molecular_data_type") or "dbGaP Controlled")[:120]
        else:
            title = str(doc.get("title") or doc.get("project_title") or doc.get("project_description") or "")[:300]
            organism = str(doc.get("taxon") or doc.get("organism_name") or "")[:120]
            assay = str(doc.get("gdstype") or doc.get("project_data_type") or db_name)[:120]

        pmids = [str(p) for p in (doc.get("pubmedids") or [])]
        if not pmids and meta.pmid and str(meta.pmid) in raw_blob:
            pmids.append(str(meta.pmid))

        # Secondary check: NCBI elink from target DB -> pubmed for BioProject/dbGaP/SRA
        if not pmids and meta.pmid:
            lr = await _ncbi_get(
                client,
                "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/elink.fcgi",
                {"dbfrom": db_name, "db": "pubmed", "id": idlist[0], "retmode": "json"},
            )
            if lr.status_code == 200:
                for ls in lr.json().get("linksets") or []:
                    for ldb in ls.get("linksetdbs") or []:
                        pmids.extend(str(x) for x in (ldb.get("links") or []))

        linked = (
            bool(meta.pmid and str(meta.pmid) in pmids)
            or bool(meta.doi and meta.doi.lower() in raw_blob.lower())
            or _title_overlap(meta.title, title) >= 0.40
        )
        if linked:
            return "VERIFIED_MATCH", access, 200, title, organism, assay, True, f"NCBI {db_name} matched via PMID/DOI/title"
        if pmids and meta.pmid and str(meta.pmid) not in pmids:
            return "VERIFIED_REUSED_OR_MISMATCH", access, 200, title, organism, assay, False, f"Linked to different PMID(s): {pmids[:3]}"
        return "EXISTS_UNLINKED", access, 200, title, organism, assay, False, f"NCBI {db_name} exists; paper link unconfirmed"
    except Exception as e:
        return "UNVERIFIED", access, None, "", "", "", False, f"NCBI error: {type(e).__name__}"


async def _verify_gsa_human(
    acc: str, meta: PaperMetadata, client: httpx.AsyncClient
) -> tuple[str, str, int | None, str, str, str, bool, str]:
    """Verify NGDC GSA-Human (HRA*) study via browse page HTML metadata."""
    url = f"https://ngdc.cncb.ac.cn/gsa-human/browse/{acc.upper()}"
    try:
        r = await client.get(url, headers=UA_HEADERS, timeout=25.0, follow_redirects=True)
        if r.status_code == 404:
            return "NOT_FOUND", "CONTROLLED", 404, "", "Homo sapiens", "GSA-Human", False, "GSA-Human HTTP 404"
        if r.status_code != 200:
            return "UNVERIFIED", "CONTROLLED", r.status_code, "", "Homo sapiens", "GSA-Human", False, f"GSA-Human HTTP {r.status_code}"

        soup = BeautifulSoup(r.text, "lxml")
        text = " ".join(soup.get_text(" ", strip=True).split())
        if acc.upper() not in text.upper():
            # NGDC GSA-Human browse pages are JS-rendered SPAs; HTTP 200 without text is UNVERIFIED, not NOT_FOUND
            return "UNVERIFIED", "CONTROLLED", 200, "", "Homo sapiens", "GSA-Human Controlled", False, "GSA-Human browse page is JS-rendered (HTTP 200); requires browser/API verification"

        # Extract title if visible in table/header
        title = ""
        m = re.search(r"Study\s+Title[:\s]+(.{15,240}?)(?:Disease|Description|Release|Data\s+Access|Submitter)", text, re.I)
        if m:
            title = m.group(1).strip()

        linked = (
            bool(meta.pmid and str(meta.pmid) in text)
            or bool(meta.doi and meta.doi.lower() in text.lower())
            or _title_overlap(meta.title, title) >= 0.40
        )
        status = "VERIFIED_MATCH" if linked else "EXISTS_UNLINKED"
        note = "GSA-Human study matched via PMID/DOI/title" if linked else "GSA-Human study exists (controlled); paper link unconfirmed"
        return status, "CONTROLLED", 200, title, "Homo sapiens", "GSA-Human Controlled", linked, note
    except Exception as e:
        return "UNVERIFIED", "CONTROLLED", None, "", "Homo sapiens", "GSA-Human", False, f"GSA-Human error: {type(e).__name__}: {e}"


async def _verify_zenodo(
    acc_or_url: str, meta: PaperMetadata, client: httpx.AsyncClient
) -> tuple[str, str, int | None, str, str, str, bool, str]:
    m = re.search(r"zenodo\.(\d+)|records/(\d+)", acc_or_url, re.I)
    if not m:
        return "UNVERIFIED", "OPEN", None, "", "", "Zenodo", False, "Could not parse Zenodo record ID"
    rec_id = m.group(1) or m.group(2)
    try:
        r = await client.get(f"https://zenodo.org/api/records/{rec_id}", headers=UA_HEADERS, timeout=20.0)
        if r.status_code == 404:
            return "NOT_FOUND", "OPEN", 404, "", "", "Zenodo", False, "Zenodo record 404"
        if r.status_code != 200:
            return "UNVERIFIED", "OPEN", r.status_code, "", "", "Zenodo", False, f"Zenodo API HTTP {r.status_code}"
        md = r.json().get("metadata") or {}
        title = str(md.get("title") or "")[:300]
        access = "OPEN" if md.get("access_right", "open") == "open" else "CONTROLLED"
        rel_ids = str(md.get("related_identifiers") or "")
        linked = (
            bool(meta.doi and meta.doi.lower() in rel_ids.lower())
            or _title_overlap(meta.title, title) >= 0.35
        )
        status = "VERIFIED_MATCH" if linked else "EXISTS_UNLINKED"
        return status, access, 200, title, "", "Zenodo Dataset/Code", linked, f"Zenodo API resolved (access={access})"
    except Exception as e:
        return "UNVERIFIED", "OPEN", None, "", "", "Zenodo", False, f"Zenodo error: {type(e).__name__}"


async def _verify_ega(
    acc: str, meta: PaperMetadata, client: httpx.AsyncClient
) -> tuple[str, str, int | None, str, str, str, bool, str]:
    endpoint = "studies" if acc.upper().startswith("EGAS") else "datasets"
    try:
        r = await client.get(f"https://ega-archive.org/metadata/v2/{endpoint}/{acc.upper()}", timeout=15.0)
        if r.status_code == 200:
            data = r.json()
            res = (data.get("response") or {}).get("result") or []
            rec = res[0] if isinstance(res, list) and res else (data if isinstance(data, dict) else {})
            title = str(rec.get("title") or rec.get("description") or "")[:300]
            linked = _title_overlap(meta.title, title) >= 0.4 or (meta.doi and meta.doi.lower() in str(rec).lower())
            return ("VERIFIED_MATCH" if linked else "EXISTS_UNLINKED"), "CONTROLLED", 200, title, "Homo sapiens", "EGA Controlled", bool(linked), "EGA metadata v2 resolved"
        wr = await client.get(f"https://ega-archive.org/{endpoint}/{acc.upper()}", timeout=15.0)
        if wr.status_code == 200 and acc.upper() in wr.text:
            return "EXISTS_UNLINKED", "CONTROLLED", 200, "", "Homo sapiens", "EGA Controlled", False, "EGA landing page HTTP 200"
        return ("NOT_FOUND" if wr.status_code == 404 else "UNVERIFIED"), "CONTROLLED", wr.status_code, "", "", "", False, f"EGA HTTP {wr.status_code}"
    except Exception as e:
        return "UNVERIFIED", "CONTROLLED", None, "", "", "", False, f"EGA error: {type(e).__name__}"


async def _verify_ena(
    acc: str, meta: PaperMetadata, client: httpx.AsyncClient
) -> tuple[str, str, int | None, str, str, str, bool, str]:
    try:
        r = await client.get(
            "https://www.ebi.ac.uk/ena/portal/api/search",
            params={"result": "study", "query": f'study_accession="{acc.upper()}"', "fields": "study_title,description", "format": "json"},
            timeout=15.0,
        )
        if r.status_code == 200 and r.json():
            rec = r.json()[0]
            title = str(rec.get("study_title") or "")[:300]
            linked = _title_overlap(meta.title, title) >= 0.4
            return ("VERIFIED_MATCH" if linked else "EXISTS_UNLINKED"), "OPEN", 200, title, "", "ENA Study", linked, "ENA Portal API resolved"
        return ("NOT_FOUND" if r.status_code == 200 else "UNVERIFIED"), "OPEN", r.status_code, "", "", "", False, f"ENA HTTP {r.status_code}"
    except Exception as e:
        return "UNVERIFIED", "OPEN", None, "", "", "", False, f"ENA error: {type(e).__name__}"


async def verify_paper_datasets(
    meta: PaperMetadata,
    analysis: PaperAnalysis,
    client: httpx.AsyncClient,
    supp_inspections: list | None = None,
) -> list[VerificationResult]:
    results: list[VerificationResult] = []
    seen: set[tuple[str, str]] = set()
    insp_list = supp_inspections or []
    parsed_supps = [s for s in insp_list if s.download_status == "FILE_PARSED"]
    mut_supps = [s for s in parsed_supps if s.table_classification in ("PATIENT_LEVEL_SOMATIC_MUTATION_TABLE", "SAMPLE_LEVEL_VARIANT_TABLE")]

    for cohort in analysis.cohorts:
        for ds in cohort.datasets:
            acc = (ds.accession_or_filename or "").strip()
            url = (ds.url or "").strip()
            host = (ds.repository_or_host or "").strip()
            key = (cohort.cohort_name, acc or url or host)
            if key in seen or (acc in ("", "NOT_AVAILABLE") and url in ("", "NOT_AVAILABLE") and ds.resource_type != "CONTROLLED_RESEARCH_ENVIRONMENT"):
                continue
            seen.add(key)

            # 1. Controlled Research Environment (e.g., Genomics England Research Environment)
            if ds.resource_type == "CONTROLLED_RESEARCH_ENVIRONMENT" or "genomics england" in host.lower():
                ds.resource_type = "CONTROLLED_RESEARCH_ENVIRONMENT"
                ds.access_level = "CONTROLLED"
                results.append(
                    VerificationResult(
                        paper_id=meta.paper_id,
                        cohort_name=cohort.cohort_name,
                        accession_or_filename=acc or "TRE_ACCESS_APPLICATION",
                        url=url or "https://www.genomicsengland.co.uk/research/academic/join-gecip",
                        repository=host or "Controlled Research Environment",
                        verified_access_level="CONTROLLED",
                        verification_status="CONTROLLED_TRE_CONFIRMED",
                        http_status=None,
                        organism="Homo sapiens",
                        assay_hint="Trusted Research Environment",
                        linked_to_paper=True,
                        notes="Controlled-access research environment (no public repository accession)",
                    )
                )
                continue

            # 2. Dedicated Repository Adapters
            if re.match(r"^HRA\d+$", acc, re.I):
                status, access, code, title, org, assay, linked, notes = await _verify_gsa_human(acc, meta, client)
                repo = "GSA-Human (NGDC)"
                url = f"https://ngdc.cncb.ac.cn/gsa-human/browse/{acc.upper()}"
            elif re.match(r"^phs\d+", acc, re.I):
                status, access, code, title, org, assay, linked, notes = await _verify_ncbi(acc, "gap", meta, client)
                repo = "dbGaP"
                url = f"https://www.ncbi.nlm.nih.gov/projects/gap/cgi-bin/study.cgi?study_id={acc}"
            elif re.match(r"^GSE\d+$", acc, re.I):
                status, access, code, title, org, assay, linked, notes = await _verify_ncbi(acc, "gds", meta, client)
                repo = "GEO"
            elif re.match(r"^(SRP|SRR|SRS)\d+$", acc, re.I):
                status, access, code, title, org, assay, linked, notes = await _verify_ncbi(acc, "sra", meta, client)
                repo = "SRA"
            elif re.match(r"^PRJNA\d+$", acc, re.I):
                status, access, code, title, org, assay, linked, notes = await _verify_ncbi(acc, "bioproject", meta, client)
                repo = "BioProject"
            elif re.match(r"^(EGAS|EGAD)\d+$", acc, re.I):
                status, access, code, title, org, assay, linked, notes = await _verify_ega(acc, meta, client)
                repo = "EGA"
            elif re.match(r"^(PRJEB|ERP|ERR)\d+$", acc, re.I):
                status, access, code, title, org, assay, linked, notes = await _verify_ena(acc, meta, client)
                repo = "ENA"
            elif "zenodo" in acc.lower() or "zenodo.org" in url.lower():
                status, access, code, title, org, assay, linked, notes = await _verify_zenodo(acc or url, meta, client)
                repo = "Zenodo"
            elif ds.resource_type == "OPEN_SUPP_TABLE" and parsed_supps:
                status = "OPEN_SUPP_VERIFIED"
                access = "OPEN"
                code = 200
                title = f"{len(parsed_supps)} parsed sheet(s); {len(mut_supps)} patient-level mutation sheet(s)"
                org = ""
                assay = "Supplementary Table"
                linked = True
                notes = (
                    f"Inspected files: {', '.join(sorted(set(s.filename for s in parsed_supps))[:4])}"
                )
                repo = host or "Supplementary File"
            else:
                status, access, code, title, org, assay, linked, notes = (
                    "UNVERIFIED", ds.access_level, None, "", "", "", False, "No dedicated repository adapter or downloaded file"
                )
                repo = host or "UNKNOWN"

            # Sync verified access level and canonical resource_type back onto the dataset entry
            if access in ("OPEN", "CONTROLLED"):
                ds.access_level = access
            if repo in ("GEO", "SRA", "BioProject", "ENA"):
                ds.resource_type = "PUBLIC_RAW_REPO"
            elif repo in ("Zenodo", "Figshare", "cBioPortal"):
                ds.resource_type = "PUBLIC_PORTAL"
            elif repo in ("EGA", "dbGaP", "GSA-Human (NGDC)"):
                ds.resource_type = "CONTROLLED_REPO"

            if cohort.cohort_origin == "REUSED_PUBLIC" and status == "VERIFIED_MATCH":
                status = "VERIFIED_REUSED_OR_MISMATCH"
                notes = f"{notes} (Paper flags cohort as REUSED_PUBLIC)"

            results.append(
                VerificationResult(
                    paper_id=meta.paper_id,
                    cohort_name=cohort.cohort_name,
                    accession_or_filename=acc or "NOT_AVAILABLE",
                    url=url or "NOT_AVAILABLE",
                    repository=repo,
                    verified_access_level=access,
                    verification_status=status,
                    http_status=code,
                    repo_title=title,
                    organism=org,
                    assay_hint=assay,
                    linked_to_paper=linked,
                    notes=notes,
                )
            )
    return results

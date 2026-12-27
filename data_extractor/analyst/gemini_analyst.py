from __future__ import annotations
import json
import os
import re
import time
from google import genai
from google.genai import types
from data_extractor.schemas import DocIR, PaperAnalysis, ResearchScope, SuppFileInspection
from data_extractor.retrieval.discovery import DiscoveryResult
from data_extractor.retrieval.evidence_compiler import EvidenceItem


def get_gemini_client(api_key: str | None = None) -> genai.Client:
    key = api_key or os.environ.get("GEMINI_API_KEY")
    if not key:
        try:
            from google.colab import userdata
            key = userdata.get("GEMINI_API_KEY")
        except Exception:
            pass
    if not key:
        raise ValueError("Set GEMINI_API_KEY in os.environ or Colab Secrets before running.")
    return genai.Client(api_key=key)


def _normalize_accession_urls(analysis: PaperAnalysis) -> PaperAnalysis:
    for c in analysis.cohorts:
        for ds in c.datasets:
            acc = (ds.accession_or_filename or "").strip()
            if ds.url not in ("", "NOT_AVAILABLE", None):
                continue
            if re.match(r"^EGAS\d+$", acc, re.I):
                ds.url = f"https://ega-archive.org/studies/{acc.upper()}"
            elif re.match(r"^EGAD\d+$", acc, re.I):
                ds.url = f"https://ega-archive.org/datasets/{acc.upper()}"
            elif re.match(r"^GSE\d+$", acc, re.I):
                ds.url = f"https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc={acc.upper()}"
            elif re.match(r"^(SRP|SRR|PRJNA)\d+$", acc, re.I):
                ds.url = f"https://www.ncbi.nlm.nih.gov/sra/?term={acc.upper()}"
            elif re.match(r"^(PRJEB|ERP|ERR)\d+$", acc, re.I):
                ds.url = f"https://www.ebi.ac.uk/ena/browser/view/{acc.upper()}"
            elif re.match(r"^phs\d+", acc, re.I):
                ds.url = f"https://www.ncbi.nlm.nih.gov/projects/gap/cgi-bin/study.cgi?study_id={acc}"
            elif re.match(r"^OEP\d+$", acc, re.I):
                ds.url = f"https://www.biosino.org/node/project/detail/{acc.upper()}"
            elif re.match(r"^HRA\d+$", acc, re.I):
                ds.url = f"https://ngdc.cncb.ac.cn/gsa-human/browse/{acc.upper()}"
    return analysis


def analyze_paper_evidence(
    client: genai.Client,
    docir: DocIR,
    scope: ResearchScope,
    discovery: DiscoveryResult,
    evidence_items: list[EvidenceItem],
    model: str = "gemini-3.5-flash-lite",
    audit_dir: str | None = None,
    supp_inspections: list[SuppFileInspection] | None = None,
    max_retries: int = 3,
) -> PaperAnalysis:
    if not evidence_items:
        return PaperAnalysis(
            decision="INSUFFICIENT_EVIDENCE",
            decision_reason=f"No text blocks extracted (fetch_source={docir.metadata.fetch_source}).",
            cohorts=[],
        )

    evidence_dump = "\n\n".join(
        f"[{ev.evidence_id}] (Section: {ev.section} | Source: {ev.source_type} | Page: {ev.page})\n{ev.text}"
        for ev in evidence_items
    )
    supp_links_dump = json.dumps([lk.model_dump() for lk in docir.supplementary_links], indent=2)

    # Compact summary of actual downloaded & inspected supplementary sheets
    insp_summary = [
        {
            "filename": s.filename,
            "sheet_name": s.sheet_name,
            "download_status": s.download_status,
            "table_classification": s.table_classification,
            "matched_id_columns": s.matched_id_columns,
            "matched_mutation_columns": s.matched_mutation_columns,
            "matched_summary_columns": s.matched_summary_columns,
            "failure_reason": s.failure_reason,
        }
        for s in (supp_inspections or [])
    ]

    prompt = f"""You are a precision bioinformatics dataset triage and extraction analyst.
Analyze ONLY the compiled evidence and supplementary inspection results below.
Never invent accessions, sample sizes, countries, or URLs. Use "NOT_AVAILABLE" or null when absent.

RESEARCHER SCOPE:
- Include cancers: {scope.include_cancers}
- Exclude cancers: {scope.exclude_cancers}
- Target sequencing techniques: {scope.target_techniques}
- Target countries/cohorts: {scope.target_countries}
- Exclude sample types: {scope.exclude_sample_types}

PAPER METADATA:
- Paper ID / DOI: {docir.paper_id}
- Title: {docir.metadata.title}
- Year / Journal: {docir.metadata.year} / {docir.metadata.journal}
- Fetch Source: {docir.metadata.fetch_source}

PRE-DETECTED CANDIDATE ACCESSIONS:
{json.dumps(discovery.candidate_accessions, indent=2)}

PRE-FILTERED DATA / SUPPLEMENTARY LINKS:
{supp_links_dump}

DETERMINISTIC SUPPLEMENTARY FILE INSPECTION (ACTUAL DOWNLOADED HEADERS):
{json.dumps(insp_summary[:30], indent=2)}

COMPILED EVIDENCE PACKAGE:
{evidence_dump}

STRICT EXTRACTION RULES:
1. DECISION: KEEP (human cohort matching include_cancers AND at least one target_technique), REVIEW_PARTIAL (pan-cancer with both included & excluded cancers, or abstract_only), REJECT (excluded cancers, non-target assays only like pure scRNA-seq without target DNA sequencing unless requested, cell lines/animals/reviews), INSUFFICIENT_EVIDENCE.
2. PATIENT-LEVEL MUTATION DATA: Do NOT set patient_level_mutation_data="YES" merely because the paper performed WES, WGS, TGS, or scRNA-seq. Set "YES" ONLY if (a) DETERMINISTIC SUPPLEMENTARY FILE INSPECTION shows a PATIENT_LEVEL_SOMATIC_MUTATION_TABLE or SAMPLE_LEVEL_VARIANT_TABLE, OR (b) the evidence explicitly states individual/patient-level somatic mutation calls/MAF/VCF tables are publicly provided or deposited. Binary clinical status flags (e.g. KRAS/BRAF mutated Yes/No in a clinical table or scRNA-seq cohort) are NOT patient-level somatic mutation tables—mark "NO" unless variant-level calls/MAF/VCF or a verified mutation table exist. Always explain in patient_level_mutation_basis.
3. SAMPLE COUNTS (STRICT NON-COPYING): Store patient_count, tumour_sample_count, normal_sample_count, sequencing_sample_count, and total_specimen_count independently. NEVER copy patient_count into tumour_sample_count (or vice versa) unless the text explicitly states that exact tumour/specimen count. If a quantity is not explicitly stated in the evidence, leave it null.
4. CONTROLLED RESEARCH ENVIRONMENTS: For trusted research environments with no public repository accession (e.g., Genomics England Research Environment), use resource_type="CONTROLLED_RESEARCH_ENVIRONMENT" and access_level="CONTROLLED".
5. PUBLIC VS CONTROLLED ACCESS: GEO (GSE), SRA (SRP/SRR), BioProject (PRJNA), ENA (PRJEB), and public Zenodo/Figshare records are OPEN (not CONTROLLED) unless the text explicitly says controlled access. EGA (EGAS/EGAD), dbGaP (phs), and NGDC GSA-Human (HRA) are CONTROLLED.
6. Every cohort MUST cite supporting_evidence_ids and an exact verbatim evidence_quote from the evidence above.
"""

    last_err = None
    for attempt in range(1, max_retries + 1):
        try:
            resp = client.models.generate_content(
                model=model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=PaperAnalysis,
                    temperature=0.0,
                ),
            )
            finish_reason = str(resp.candidates[0].finish_reason) if resp.candidates else "UNKNOWN"
            if audit_dir:
                os.makedirs(audit_dir, exist_ok=True)
                with open(os.path.join(audit_dir, "llm_io.json"), "w", encoding="utf-8") as f:
                    json.dump(
                        {
                            "model": model,
                            "attempt": attempt,
                            "prompt_chars": len(prompt),
                            "evidence_count": len(evidence_items),
                            "finish_reason": finish_reason,
                            "raw_response": resp.text,
                        },
                        f,
                        indent=2,
                    )
            if "MAX_TOKENS" in finish_reason.upper():
                raise ValueError(f"LLM output truncated ({finish_reason})")
            parsed = PaperAnalysis.model_validate_json(resp.text)
            return _normalize_accession_urls(parsed)
        except Exception as e:
            last_err = e
            if attempt < max_retries:
                time.sleep(2 ** attempt)
    raise RuntimeError(f"LLM analysis failed after {max_retries} attempts: {last_err}")

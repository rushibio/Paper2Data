from __future__ import annotations
import re
from pydantic import BaseModel
from data_extractor.schemas import DocIR, ResearchScope

# Stream C: Broad, general-purpose genomic repository & dataset DOI patterns
ACCESSION_PATTERNS = {
    "GEO": re.compile(r"\b(GSE\d{3,}|GSM\d{4,}|GDS\d{3,})\b"),
    "SRA": re.compile(r"\b(SRP\d{4,}|SRR\d{5,}|SRS\d{5,}|PRJNA\d{4,})\b"),
    "ENA": re.compile(r"\b(PRJEB\d{4,}|ERP\d{4,}|ERR\d{5,})\b"),
    "EGA": re.compile(r"\b(EGAS\d{8,}|EGAD\d{8,}|EGAC\d{8,})\b"),
    "dbGaP": re.compile(r"\b(phs\d{6}(?:\.v\d+)?)\b", re.I),
    "NODE": re.compile(r"\b(OEP\d{6,}|OED\d{6,}|OEZ\d{6,})\b"),
    "GSA_NGDC": re.compile(r"\b(HRA\d{6,}|PRJCA\d{6,}|CRA\d{6,}|OMIX\d{6,})\b"),
    "DDBJ_JGA": re.compile(r"\b(JGAS\d{6,}|JGAD\d{6,}|DRA\d{6,}|PRJDB\d{4,})\b"),
    "BioStudies": re.compile(r"\b(S-BSST\d+|E-MTAB-\d+)\b"),
    "ProteomeXchange": re.compile(r"\b(PXD\d{6,}|IPX\d{7,})\b"),
    "Dataset_DOI": re.compile(r"\b(10\.6084/m9\.figshare\.[^\s,;)\]]+|10\.5281/zenodo\.\d+|10\.5061/dryad\.[^\s,;)\]]+)\b", re.I),
}

DATASET_TRIGGER_RE = re.compile(
    r"(data\s+availab|data\s+access|resource\s+availab|deposited|accession|supplementary\s+(?:table|file|data|material)|"
    r"additional\s+file|table\s+s\d+|somatic\s+mutation|maf\b|\.xlsx?|\.csv|\.tsv|"
    r"cbioportal|figshare|zenodo|ega\b|dbgap|geo\b|sra\b|ena\b|node\b|gsa-human|patient[- ]level)",
    re.I,
)


class DiscoveryResult(BaseModel):
    matched_include_cancers: list[str] = []
    matched_exclude_cancers: list[str] = []
    matched_techniques: list[str] = []
    matched_exclude_samples: list[str] = []
    candidate_accessions: dict[str, list[str]] = {}
    stream_a_block_ids: list[str] = []
    stream_b_block_ids: list[str] = []
    stream_c_block_ids: list[str] = []


def _compile_terms(terms: list[str]) -> re.Pattern | None:
    cleaned = [re.escape(t.strip()) for t in terms if t and t.strip()]
    return re.compile(r"\b(?:" + "|".join(cleaned) + r")\b", re.I) if cleaned else None


def run_three_stream_discovery(docir: DocIR, scope: ResearchScope) -> DiscoveryResult:
    inc_re = _compile_terms(scope.include_cancers)
    exc_re = _compile_terms(scope.exclude_cancers)
    tech_re = _compile_terms(scope.target_techniques)
    exc_samp_re = _compile_terms(scope.exclude_sample_types)

    inc_hits, exc_hits, tech_hits, samp_hits = set(), set(), set(), set()
    accessions: dict[str, set[str]] = {}
    a_ids, b_ids, c_ids = [], [], []

    for blk in docir.blocks:
        txt = blk.text

        if inc_re:
            found = inc_re.findall(txt)
            if found:
                inc_hits.update(m.lower() for m in found)
                a_ids.append(blk.block_id)
        if exc_re:
            found_exc = exc_re.findall(txt)
            if found_exc:
                exc_hits.update(m.lower() for m in found_exc)

        if tech_re:
            found_t = tech_re.findall(txt)
            if found_t:
                tech_hits.update(m.lower() for m in found_t)
                b_ids.append(blk.block_id)
        if exc_samp_re:
            found_s = exc_samp_re.findall(txt)
            if found_s:
                samp_hits.update(m.lower() for m in found_s)

        c_matched = bool(blk.links) or blk.section_priority in (1, 4)
        for repo_name, pat in ACCESSION_PATTERNS.items():
            acc_found = pat.findall(txt)
            if acc_found:
                accessions.setdefault(repo_name, set()).update(acc_found)
                c_matched = True
        if DATASET_TRIGGER_RE.search(txt):
            c_matched = True
        if c_matched:
            c_ids.append(blk.block_id)

    return DiscoveryResult(
        matched_include_cancers=sorted(inc_hits),
        matched_exclude_cancers=sorted(exc_hits),
        matched_techniques=sorted(tech_hits),
        matched_exclude_samples=sorted(samp_hits),
        candidate_accessions={k: sorted(v) for k, v in accessions.items()},
        stream_a_block_ids=a_ids,
        stream_b_block_ids=b_ids,
        stream_c_block_ids=c_ids,
    )

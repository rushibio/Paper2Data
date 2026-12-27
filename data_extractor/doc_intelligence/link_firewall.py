from __future__ import annotations
import re
from urllib.parse import urlparse
from typing import Optional
from data_extractor.schemas import LinkItem

SECTION_PRIORITY_RULES = [
    (re.compile(r"data\s+availab|data\s+access|data\s+deposition|accession|resource\s+availab|key\s+resources", re.I), 1),
    (re.compile(r"method|material|patient|cohort|sequencing|star\s+methods", re.I), 2),
    (re.compile(r"result", re.I), 3),
    (re.compile(r"supplement|additional\s+file|supporting\s+info|extended\s+data", re.I), 4),
    (re.compile(r"abstract|summary|title", re.I), 2),
    (re.compile(r"reference|bibliography|literature\s+cited", re.I), 9),
]

REF_HEADING_RE = re.compile(
    r"(?:^|\n)\s*(?:\d+\.?\s*)?(?:references|bibliography|literature\s+cited)\s*(?:\n|$)",
    re.I,
)

# Dataset DOIs that MUST NEVER be blocked by the general doi.org rule
DATASET_DOI_RE = re.compile(
    r"doi\.org/(10\.6084/|10\.5281/zenodo|10\.5061/dryad|10\.17632/|10\.7910/dvn|10\.25452/|10\.7303/syn|10\.6019/)",
    re.I,
)

BLOCKED_URL_RE = re.compile(
    r"(orcid\.org|twitter\.com|x\.com|facebook\.com|linkedin\.com|creativecommons\.org|"
    r"crossref\.org|scholar\.google|pubmed\.ncbi\.nlm\.nih\.gov|mailto:|"
    r"rightslink|copyright\.com|altmetric|dimensions\.ai|googletagmanager|doubleclick)",
    re.I,
)

SUPP_FILE_RE = re.compile(
    r"(\.xlsx?|\.csv|\.tsv|\.maf|\.vcf|\.txt|\.zip|\.tar\.gz|"
    r"supp|additional.?file|table.?s\d|moesm|mmc\d|s\d{3,}|/s1$|#supplementary|static-content\.springer\.com/esm)",
    re.I,
)
OPEN_PORTAL_RE = re.compile(
    r"(figshare\.com|zenodo\.org|cbioportal\.org|synapse\.org|datadryad\.org|mendeley\.com/datasets|osf\.io|biosino\.org/node)",
    re.I,
)
CONTROLLED_REPO_RE = re.compile(
    r"(ega-archive\.org|ncbi\.nlm\.nih\.gov/projects/gap|dbgap|ngdc\.cncb\.ac\.cn/gsa-human|humandbs\.biosciencedbc\.jp)",
    re.I,
)
PUBLIC_RAW_REPO_RE = re.compile(
    r"(ncbi\.nlm\.nih\.gov/geo|ncbi\.nlm\.nih\.gov/sra|ncbi\.nlm\.nih\.gov/bioproject|"
    r"ebi\.ac\.uk/ena|ebi\.ac\.uk/biostudies|ebi\.ac\.uk/arrayexpress|ngdc\.cncb\.ac\.cn/gsa|ddbj\.nig\.ac\.jp)",
    re.I,
)


def get_section_priority(section_name: str) -> int:
    for pattern, prio in SECTION_PRIORITY_RULES:
        if pattern.search(section_name or ""):
            return prio
    return 5


def is_safe_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
        host = (parsed.hostname or "").lower()
        if not host or host in ("localhost", "127.0.0.1", "0.0.0.0") or host.startswith("192.168.") or host.startswith("10."):
            return False
        return True
    except Exception:
        return False


def classify_link(url: str, anchor: str = "", section: str = "") -> Optional[LinkItem]:
    url = (url or "").strip()
    if not url or not is_safe_url(url):
        return None

    # Allow known dataset DOIs before applying general publisher/citation blocks
    if DATASET_DOI_RE.search(url):
        return LinkItem(anchor=anchor, url=url, link_class="OPEN_PORTAL")

    if BLOCKED_URL_RE.search(url):
        return None
    if re.search(r"doi\.org/10\.", url, re.I) and get_section_priority(section) not in (1, 4):
        return None

    # Guardrail against false-positive .pdf citation links
    if url.lower().endswith(".pdf"):
        in_supp = get_section_priority(section) in (1, 4)
        looks_like_supp = bool(SUPP_FILE_RE.search(url) or SUPP_FILE_RE.search(anchor))
        if not (in_supp or looks_like_supp):
            return None
        return LinkItem(anchor=anchor, url=url, link_class="SUPPLEMENTARY_FILE")

    if CONTROLLED_REPO_RE.search(url):
        return LinkItem(anchor=anchor, url=url, link_class="CONTROLLED_REPO")
    if PUBLIC_RAW_REPO_RE.search(url):
        return LinkItem(anchor=anchor, url=url, link_class="PUBLIC_RAW_REPO")
    if OPEN_PORTAL_RE.search(url):
        return LinkItem(anchor=anchor, url=url, link_class="OPEN_PORTAL")
    if SUPP_FILE_RE.search(url) or SUPP_FILE_RE.search(anchor):
        return LinkItem(anchor=anchor, url=url, link_class="SUPPLEMENTARY_FILE")

    if get_section_priority(section) in (1, 4):
        return LinkItem(anchor=anchor, url=url, link_class="UNKNOWN_DATA_URL")
    return None

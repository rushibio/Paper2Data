from __future__ import annotations
import csv
import os
import re
from urllib.parse import urlparse
import httpx
import openpyxl
from data_extractor.schemas import AcquisitionAttempt, DocBlock, LinkItem

TABULAR_EXT_RE = re.compile(r"\.(xlsx|csv|tsv|maf|txt)(\?.*)?$", re.I)
MUTATION_COL_RE = re.compile(
    r"(hugo_symbol|gene|sample|patient|tumor_sample|variant|mutation|protein_change|aa_change|chromosome|pos|ref|alt|maf)",
    re.I,
)
CLINICAL_COL_RE = re.compile(r"(age|sex|gender|stage|subtype|survival|country|cohort|diagnosis|histology)", re.I)

MAX_SUPP_BYTES = 15 * 1024 * 1024  # 15 MB cap per file
MAX_SUPP_FILES = 6


def _inspect_local_table(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    summary_parts = []
    try:
        if ext == ".xlsx":
            wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
            for sname in wb.sheetnames[:8]:
                ws = wb[sname]
                rows = []
                for idx, row in enumerate(ws.iter_rows(values_only=True)):
                    vals = [str(v).strip() for v in row if v is not None and str(v).strip()][:15]
                    if vals:
                        rows.append(" | ".join(vals))
                    if idx >= 4:
                        break
                header_str = " ; ".join(rows[:3])
                has_mut = bool(MUTATION_COL_RE.search(header_str))
                has_clin = bool(CLINICAL_COL_RE.search(header_str))
                tag = []
                if has_mut:
                    tag.append("MUTATION_COLS_DETECTED")
                if has_clin:
                    tag.append("CLINICAL_COLS_DETECTED")
                summary_parts.append(f"Sheet '{sname}' [{', '.join(tag) or 'GENERAL'}]: {header_str[:500]}")
            wb.close()
        else:
            delim = "\t" if ext in (".tsv", ".maf", ".txt") else ","
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                lines = [f.readline().strip() for _ in range(6)]
            lines = [ln for ln in lines if ln and not ln.startswith("#")]
            if lines:
                headers = next(csv.reader([lines[0]], delimiter=delim), [])[:20]
                h_str = " | ".join(headers)
                tags = []
                if MUTATION_COL_RE.search(h_str):
                    tags.append("MUTATION_COLS_DETECTED")
                if CLINICAL_COL_RE.search(h_str):
                    tags.append("CLINICAL_COLS_DETECTED")
                summary_parts.append(f"Headers [{', '.join(tags) or 'GENERAL'}]: {h_str[:500]}")
                if len(lines) > 1:
                    summary_parts.append(f"Sample row: {lines[1][:300]}")
    except Exception as e:
        summary_parts.append(f"Inspection error: {type(e).__name__}: {e}")
    return "\n".join(summary_parts)


async def download_and_inspect_supplements(
    links: list[LinkItem],
    paper_dir: str,
    client: httpx.AsyncClient,
) -> tuple[list[DocBlock], list[AcquisitionAttempt], list[str]]:
    supp_dir = os.path.join(paper_dir, "supplements")
    os.makedirs(supp_dir, exist_ok=True)

    candidate_links = [
        lk for lk in links if lk.link_class == "SUPPLEMENTARY_FILE" and TABULAR_EXT_RE.search(lk.url)
    ][:MAX_SUPP_FILES]

    blocks: list[DocBlock] = []
    attempts: list[AcquisitionAttempt] = []
    saved_files: list[str] = []

    for idx, lk in enumerate(candidate_links, start=1):
        att = AcquisitionAttempt(source_name="supplementary_download", url=lk.url)
        try:
            r = await client.get(lk.url, timeout=25.0)
            att.http_status = r.status_code
            att.content_type = r.headers.get("content-type", "")
            att.file_size_bytes = len(r.content)

            if r.status_code != 200 or "text/html" in att.content_type.lower():
                att.outcome = "PAYWALLED" if r.status_code in (401, 403) else "ERROR"
                attempts.append(att)
                continue
            if att.file_size_bytes > MAX_SUPP_BYTES or att.file_size_bytes < 50:
                att.outcome = "REJECTED_SIZE"
                attempts.append(att)
                continue

            fname = os.path.basename(urlparse(lk.url).path) or f"supp_{idx}.csv"
            fname = re.sub(r"[^a-zA-Z0-9_.-]", "_", fname)
            fpath = os.path.join(supp_dir, fname)
            with open(fpath, "wb") as f:
                f.write(r.content)

            att.saved_path = fpath
            att.outcome = "OK"
            attempts.append(att)
            saved_files.append(fpath)

            inspection = _inspect_local_table(fpath)
            blocks.append(
                DocBlock(
                    block_id=f"ST{idx:03d}",
                    source_type="supplementary",
                    source_document=f"supplement:{fname}",
                    section=f"Inspected Supplementary Table ({fname})",
                    section_priority=1,  # High priority so LLM always sees real table headers
                    text=f"Downloaded supplementary file '{fname}' ({att.file_size_bytes} bytes) [LINK: {lk.url}]\n{inspection}",
                    links=[lk],
                )
            )
        except Exception as e:
            att.outcome = f"ERROR: {type(e).__name__}"
            attempts.append(att)

    return blocks, attempts, saved_files

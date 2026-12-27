from __future__ import annotations
import csv
import io
import os
import re
import xml.etree.ElementTree as ET
import zipfile
from urllib.parse import quote, urljoin
import httpx
import openpyxl
import pymupdf
from bs4 import BeautifulSoup
from data_extractor.schemas import DocIR, SuppFileInspection
from data_extractor.doc_intelligence.link_firewall import is_safe_url

MAX_DOWNLOAD_BYTES = 100 * 1024 * 1024  # 100 MB cap
HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"}
S3_BUCKET_URL = "https://pmc-oa-opendata.s3.amazonaws.com"
S3_NS = {"s3": "http://s3.amazonaws.com/doc/2006-03-01/"}

SUPPORTED_EXT_RE = re.compile(r"\.(xlsx|xlsm|xls|csv|tsv|maf|txt|zip|pdf)$", re.I)
TABULAR_EXT_RE = re.compile(r"\.(xlsx|xlsm|xls|csv|tsv|maf|txt|zip)$", re.I)

PATIENT_ID_RE = re.compile(
    r"^(?:patient|case|subject|donor|participant)(?:[_\s-]?(?:id|name|code|no|number))?$|"
    r"patient_id|case_id|donor_id|subject_id",
    re.I,
)
SAMPLE_ID_RE = re.compile(
    r"^(?:sample|specimen|tumor_sample|tumour_sample|barcode|biosample)(?:[_\s-]?(?:id|name|code|barcode|no))?$|"
    r"tumor_sample_barcode|matched_norm_sample_barcode|sample_id|specimen_id",
    re.I,
)
GENE_COL_RE = re.compile(r"^(?:hugo_symbol|gene(?:_symbol|_name|_id)?|symbol|ensembl_id)$", re.I)
MUTATION_COORD_RE = re.compile(
    r"^(?:chromosome|chr|chrom|start_position|end_position|pos|position|"
    r"reference_allele|ref(?:_allele)?|tumor_seq_allele[12]|alt(?:_allele)?|"
    r"variant_classification|variant_type|consequence|hgvsp(?:_short)?|hgvsc|"
    r"protein_change|amino_acid(?:_change)?|aa_change|vaf|af|ccf|t_alt_count|t_depth|"
    r"somatic_mutation|mutation_type)$",
    re.I,
)
SUMMARY_STAT_RE = re.compile(
    r"freq(?:uency)?|percent|pct|proportion|mutated_samples|n_mutated|num_patients|"
    r"count|q_?value|p_?value|fdr|padj|enrichment|log2?fc|fold_change|odds_ratio",
    re.I,
)
CLINICAL_COL_RE = re.compile(
    r"^(?:age|sex|gender|stage|tnm|ajcc|grade|histology|location|site|msi|mmr|"
    r"os_?months?|os_?days?|os_?status|dfs|pfs|rfs|survival|vital_status|treatment|chemo|therapy)$",
    re.I,
)
METADATA_COL_RE = re.compile(
    r"^(?:batch|library|tissue|run|srr|gsm|biosample|platform|sequencer|coverage|"
    r"depth|purity|ploidy|cell_type|cluster|n_cells|umi|reads)$",
    re.I,
)


def _detect_magic(raw: bytes, content_type: str, filename: str) -> str:
    if not raw:
        return "EMPTY"
    head = raw[:512]
    head_l = head.lstrip().lower()
    if head_l.startswith((b"<!doctype html", b"<html", b"<head", b"<script", b"<!--")) or b"<html" in head_l[:250]:
        return "HTML_PAGE"
    if raw.startswith(b"%PDF"):
        return "PDF"
    if raw.startswith(b"PK\x03\x04"):
        return "XLSX" if filename.lower().endswith((".xlsx", ".xlsm")) else "ZIP_OR_OOXML"
    if raw.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return "XLS_OLE2"
    if raw.startswith(b"\x1f\x8b"):
        return "GZIP"
    if "text/html" in (content_type or "").lower():
        return "HTML_PAGE"
    try:
        head.decode("utf-8")
        return "TEXT_TABULAR"
    except UnicodeDecodeError:
        return "BINARY_OTHER"


def _infer_col_dtypes(headers: list[str], data_rows: list[list[str]]) -> list[str]:
    dtypes = []
    for idx, h in enumerate(headers[:15]):
        vals = [r[idx].strip() for r in data_rows if idx < len(r) and r[idx].strip()]
        if not vals:
            dtypes.append(f"{h}:empty")
            continue
        num_cnt = 0
        for v in vals:
            try:
                float(v.replace(",", "").replace("%", ""))
                num_cnt += 1
            except ValueError:
                pass
        dtype = "numeric" if num_cnt >= max(1, int(0.8 * len(vals))) else "string"
        dtypes.append(f"{h}:{dtype}")
    return dtypes


def _classify_table(
    headers: list[str], data_rows: list[list[str]]
) -> tuple[str, str, list[str], list[str], list[str]]:
    clean_h = [str(h).strip() for h in headers if h is not None and str(h).strip()]
    pat_cols = [h for h in clean_h if PATIENT_ID_RE.search(h)]
    smp_cols = [h for h in clean_h if SAMPLE_ID_RE.search(h)]
    id_cols = sorted(set(pat_cols + smp_cols))
    gene_cols = [h for h in clean_h if GENE_COL_RE.search(h)]
    coord_cols = [h for h in clean_h if MUTATION_COORD_RE.search(h)]
    mut_cols = sorted(set(gene_cols + coord_cols))
    sum_cols = [h for h in clean_h if SUMMARY_STAT_RE.search(h)]
    clin_cols = [h for h in clean_h if CLINICAL_COL_RE.search(h)]
    meta_cols = [h for h in clean_h if METADATA_COL_RE.search(h)]

    if pat_cols and (len(coord_cols) >= 2 or (gene_cols and coord_cols)):
        return "PATIENT_LEVEL_SOMATIC_MUTATION_TABLE", f"Patient IDs {pat_cols[:3]} + variant columns {coord_cols[:5]}", id_cols, mut_cols, sum_cols
    if smp_cols and (len(coord_cols) >= 2 or (gene_cols and coord_cols)):
        return "SAMPLE_LEVEL_VARIANT_TABLE", f"Sample IDs {smp_cols[:3]} + variant columns {coord_cols[:5]}", id_cols, mut_cols, sum_cols
    deg_cols = [h for h in clean_h if re.search(r"log2?fc|log2?foldchange|avg_log|basemean|tpm|fpkm", h, re.I)]
    if (gene_cols or coord_cols) and sum_cols and not id_cols and not deg_cols:
        return "GENE_LEVEL_MUTATION_SUMMARY", f"Gene/variant columns {mut_cols[:4]} + summary stats {sum_cols[:4]} without per-patient IDs", id_cols, mut_cols, sum_cols
    if gene_cols and not coord_cols and len(clean_h) >= 6:
        dtypes = _infer_col_dtypes(clean_h, data_rows)
        num_cols = sum(1 for d in dtypes[1:] if d.endswith(":numeric"))
        if num_cols >= 5:
            return "EXPRESSION_MATRIX", f"Gene column {gene_cols[:2]} + {num_cols} numeric columns", id_cols, mut_cols, sum_cols
    if (id_cols and clin_cols) or len(clin_cols) >= 3:
        return "CLINICAL_CHARACTERISTICS_TABLE", f"IDs {id_cols[:3]} + clinical columns {clin_cols[:5]}", id_cols, mut_cols, sum_cols
    if (id_cols and meta_cols) or len(meta_cols) >= 3:
        return "SAMPLE_METADATA_TABLE", f"IDs {id_cols[:3]} + metadata columns {meta_cols[:5]}", id_cols, mut_cols, sum_cols
    if len(clean_h) <= 3 and any(len(r[0]) > 80 for r in data_rows[:3] if r):
        return "SUPPLEMENTARY_NARRATIVE_TABLE", "Narrative / legend layout", id_cols, mut_cols, sum_cols
    return "OTHER_TABLE", f"Headers: {clean_h[:6]}", id_cols, mut_cols, sum_cols


def _inspect_file_bytes(
    raw: bytes,
    filename: str,
    paper_id: str,
    source_url: str,
    final_url: str,
    redirect_chain: list[str],
    http_status: int | None,
    content_type: str,
    content_length: int | None,
    content_disposition: str,
    magic_type: str,
    saved_path: str,
) -> list[SuppFileInspection]:
    ext = os.path.splitext(filename.lower())[1]
    base_meta = dict(
        paper_id=paper_id, filename=filename, source_url=source_url, final_url=final_url,
        redirect_chain=redirect_chain, http_status=http_status, content_type=content_type,
        content_length=content_length, content_disposition=content_disposition,
        magic_type=magic_type, file_size_bytes=len(raw), saved_path=saved_path,
    )
    results: list[SuppFileInspection] = []

    if ext in (".xlsx", ".xlsm") and magic_type in ("XLSX", "ZIP_OR_OOXML"):
        try:
            wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
            for sname in wb.sheetnames[:20]:
                ws = wb[sname]
                s_state = getattr(ws, "sheet_state", "visible")
                all_rows: list[list[str]] = []
                total_rows = 0
                for row in ws.iter_rows(values_only=True):
                    if any(c is not None and str(c).strip() != "" for c in row):
                        total_rows += 1
                        if len(all_rows) < 25:
                            all_rows.append([" ".join(str(c).split()) if c is not None else "" for c in row])
                if not all_rows:
                    continue
                header_idx = next((i for i, r in enumerate(all_rows[:8]) if sum(1 for x in r if x) >= 3), 0)
                headers = all_rows[header_idx]
                data_rows = all_rows[header_idx + 1 : header_idx + 8]
                tclass, ev, id_c, mut_c, sum_c = _classify_table(headers, data_rows)
                results.append(
                    SuppFileInspection(
                        **base_meta,
                        download_status="FILE_PARSED", sheet_name=sname, sheet_state=s_state,
                        row_count=total_rows, table_classification=tclass, classification_evidence=ev,
                        matched_id_columns=id_c[:10], matched_mutation_columns=mut_c[:12],
                        matched_summary_columns=sum_c[:10], sample_headers=[h for h in headers if h][:15],
                        column_dtypes=_infer_col_dtypes([h for h in headers if h], data_rows),
                        representative_rows=[" | ".join(r[:8])[:180] for r in data_rows[:3]],
                    )
                )
            wb.close()
            if results:
                return results
        except Exception as e:
            return [SuppFileInspection(**base_meta, download_status="FILE_DOWNLOADED", exception_type=type(e).__name__, failure_reason=f"XLSX parse error: {e}")]

    if ext in (".csv", ".tsv", ".maf", ".txt") and magic_type == "TEXT_TABULAR":
        try:
            text = raw.decode("utf-8", errors="replace")
            all_lines = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
            if all_lines:
                delim = "\t" if ext in (".tsv", ".maf") or all_lines[0].count("\t") >= all_lines[0].count(",") else ","
                parsed = list(csv.reader(all_lines[:25], delimiter=delim))
                headers, data_rows = parsed[0], parsed[1:8]
                tclass, ev, id_c, mut_c, sum_c = _classify_table(headers, data_rows)
                return [
                    SuppFileInspection(
                        **base_meta,
                        download_status="FILE_PARSED", sheet_name="default", sheet_state="visible",
                        row_count=len(all_lines), table_classification=tclass, classification_evidence=ev,
                        matched_id_columns=id_c[:10], matched_mutation_columns=mut_c[:12],
                        matched_summary_columns=sum_c[:10], sample_headers=[h for h in headers if h][:15],
                        column_dtypes=_infer_col_dtypes([h for h in headers if h], data_rows),
                        representative_rows=[" | ".join(r[:8])[:180] for r in data_rows[:3]],
                    )
                ]
        except Exception as e:
            return [SuppFileInspection(**base_meta, download_status="FILE_DOWNLOADED", exception_type=type(e).__name__, failure_reason=f"Text parse error: {e}")]

    if magic_type == "PDF":
        try:
            doc = pymupdf.open(stream=raw, filetype="pdf")
            pages = len(doc)
            preview = " ".join((doc[0].get_text("text") or "").split())[:220] if pages else ""
            doc.close()
            return [
                SuppFileInspection(
                    **base_meta,
                    download_status="FILE_PARSED", sheet_name=f"PDF ({pages} pages)",
                    row_count=pages, table_classification="SUPPLEMENTARY_NARRATIVE_TABLE",
                    classification_evidence=f"Parsed PDF ({pages} pages)",
                    representative_rows=[preview] if preview else [],
                )
            ]
        except Exception as e:
            return [SuppFileInspection(**base_meta, download_status="INVALID_FILE", exception_type=type(e).__name__, failure_reason=f"PDF parse error: {e}")]

    return [
        SuppFileInspection(
            **base_meta,
            download_status="FILE_DOWNLOADED", table_classification="NOT_TABULAR",
            failure_reason=f"Downloaded valid binary ({magic_type}) without tabular parser",
        )
    ]


async def _stream_to_file_with_audit(
    url: str, dest_path: str, client: httpx.AsyncClient, read_timeout: float = 60.0
) -> dict:
    info = {
        "source_url": url, "final_url": url, "redirect_chain": [],
        "http_status": None, "content_type": "", "content_length": None,
        "content_disposition": "", "size": 0, "head": b"", "status": "HTTP_ERROR",
        "exception_type": "", "failure_reason": "",
    }
    if not is_safe_url(url):
        info["status"], info["failure_reason"] = "INVALID_FILE", "Blocked unsafe URL"
        return info
    timeout_cfg = httpx.Timeout(connect=20.0, read=read_timeout, write=30.0, pool=30.0)
    try:
        async with client.stream("GET", url, headers=HEADERS, timeout=timeout_cfg, follow_redirects=True) as r:
            info["http_status"] = r.status_code
            info["final_url"] = str(r.url)
            info["redirect_chain"] = [f"{h.status_code}:{h.url}" for h in r.history]
            info["content_type"] = r.headers.get("content-type", "")
            info["content_disposition"] = r.headers.get("content-disposition", "")
            cl = r.headers.get("content-length")
            info["content_length"] = int(cl) if cl and cl.isdigit() else None

            if r.status_code == 401:
                info["status"], info["failure_reason"] = "AUTHENTICATION_REQUIRED", "HTTP 401"
                return info
            if r.status_code == 403:
                info["status"], info["failure_reason"] = "ACCESS_RESTRICTED", "HTTP 403 Forbidden"
                return info
            if r.status_code == 429:
                info["status"], info["failure_reason"] = "RATE_LIMITED", "HTTP 429 Too Many Requests"
                return info
            if r.status_code != 200:
                info["status"], info["failure_reason"] = "HTTP_ERROR", f"HTTP {r.status_code}"
                return info
            if info["content_length"] and info["content_length"] > MAX_DOWNLOAD_BYTES:
                info["status"], info["failure_reason"] = "INVALID_FILE", f"Exceeds {MAX_DOWNLOAD_BYTES//(1024*1024)} MB cap"
                return info

            total = 0
            head_buf = bytearray()
            with open(dest_path, "wb") as out_f:
                async for chunk in r.aiter_bytes(chunk_size=65536):
                    total += len(chunk)
                    if len(head_buf) < 512:
                        head_buf.extend(chunk[: 512 - len(head_buf)])
                    if total > MAX_DOWNLOAD_BYTES:
                        info["status"], info["failure_reason"] = "INVALID_FILE", f"Exceeded {MAX_DOWNLOAD_BYTES//(1024*1024)} MB cap"
                        return info
                    out_f.write(chunk)
            info["size"] = total
            info["head"] = bytes(head_buf)
            info["status"] = "OK"
            return info
    except httpx.TimeoutException as e:
        info["status"], info["exception_type"], info["failure_reason"] = "TIMEOUT", type(e).__name__, f"ReadTimeout after {read_timeout}s"
        return info
    except Exception as e:
        info["status"], info["exception_type"], info["failure_reason"] = "NETWORK_ERROR", type(e).__name__, str(e)[:200]
        return info


def _extract_zip_members(
    zip_path: str,
    prefix: str,
    paper_id: str,
    res: dict,
    supp_dir: str,
    seen_files: set[str],
) -> list[SuppFileInspection]:
    out: list[SuppFileInspection] = []
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            members = [m for m in zf.infolist() if not m.is_dir() and not os.path.basename(m.filename).startswith(".")]
            members.sort(key=lambda m: (1 if m.filename.lower().endswith(".pdf") else 0, m.filename))
            for zm in members[:20]:
                zn = os.path.basename(zm.filename)
                if not zn or not SUPPORTED_EXT_RE.search(zn) or zn in seen_files:
                    continue
                seen_files.add(zn)
                zb = zf.read(zm.filename)
                zp = os.path.join(supp_dir, re.sub(r"[^a-zA-Z0-9_.-]", "_", zn))
                with open(zp, "wb") as zout:
                    zout.write(zb)
                zm_magic = _detect_magic(zb, "", zn)
                if zm_magic == "ZIP_OR_OOXML" and zn.lower().endswith(".zip"):
                    out.extend(_extract_zip_members(zp, f"{zn}::", paper_id, res, supp_dir, seen_files))
                else:
                    out.extend(
                        _inspect_file_bytes(
                            zb, f"{prefix}{zn}", paper_id, res["source_url"], res["final_url"],
                            res["redirect_chain"], res["http_status"], res["content_type"],
                            res["content_length"], res["content_disposition"], zm_magic, zp,
                        )
                    )
    except Exception as e:
        out.append(
            SuppFileInspection(
                paper_id=paper_id, filename=os.path.basename(zip_path),
                source_url=res["source_url"], final_url=res["final_url"],
                redirect_chain=res["redirect_chain"], download_status="INVALID_FILE",
                http_status=res["http_status"], content_type=res["content_type"],
                file_size_bytes=res["size"], saved_path=zip_path,
                exception_type=type(e).__name__, failure_reason=f"ZIP extract error: {e}",
            )
        )
    return out


async def _discover_pmc_s3_files(pmcid: str, client: httpx.AsyncClient) -> list[tuple[str, str]]:
    """Query NCBI's official public AWS S3 bucket (pmc-oa-opendata) for {pmcid}.* supplementary files."""
    if not pmcid:
        return []
    try:
        r = await client.get(
            f"{S3_BUCKET_URL}/",
            params={"list-type": "2", "prefix": f"{pmcid.upper()}.", "max-keys": "200"},
            timeout=20.0,
        )
        if r.status_code != 200:
            return []
        root = ET.fromstring(r.text)
        keys = [el.text for el in root.findall(".//s3:Key", S3_NS) if el.text]
        if not keys:
            return []

        # Pick the latest version folder (e.g., PMC9055073.2/ over PMC9055073.1/)
        versions = sorted({k.split("/")[0] for k in keys if "/" in k}, reverse=True)
        latest_prefix = versions[0] + "/"
        latest_keys = [k for k in keys if k.startswith(latest_prefix)]

        found: list[tuple[str, str]] = []
        for k in latest_keys:
            fname = os.path.basename(k)
            if not fname or not SUPPORTED_EXT_RE.search(fname):
                continue
            # Skip the main article PDF (usually named PMCxxxx.pdf or article PDF without MOESM/supp/Table/Data)
            if re.match(rf"^{re.escape(pmcid)}(?:\.\d+)?\.(pdf|txt|xml|nxml)$", fname, re.I):
                continue
            url = f"{S3_BUCKET_URL}/{quote(k, safe='/')}"
            found.append((fname, url))

        # Prioritize tabular & ZIP files ahead of supplementary PDFs
        found.sort(key=lambda x: (0 if TABULAR_EXT_RE.search(x[0]) else 1, x[0]))
        return found
    except Exception:
        return []


async def download_and_inspect_supplements(
    docir: DocIR,
    art_dir: str,
    client: httpx.AsyncClient,
) -> list[SuppFileInspection]:
    """
    Route 1 (Primary, zero WAF): NCBI PMC OA Open Data AWS S3 bucket (pmc-oa-opendata.s3.amazonaws.com)
    Route 2 (Fallback): Non-constructed direct supplementary URLs from JATS XML
    """
    supp_dir = os.path.join(art_dir, "supplements")
    os.makedirs(supp_dir, exist_ok=True)
    inspections: list[SuppFileInspection] = []
    seen_files: set[str] = set()

    candidates: list[tuple[str, str]] = []
    if docir.metadata.pmcid:
        candidates.extend(await _discover_pmc_s3_files(docir.metadata.pmcid, client))

    # Add non-PMC direct supplementary links from XML (skipping /articles/instance/ JS-challenge URLs)
    for lk in docir.supplementary_links:
        if lk.link_class == "SUPPLEMENTARY_FILE" and "/articles/instance/" not in lk.url:
            bn = os.path.basename(lk.url.split("?")[0])
            if bn and SUPPORTED_EXT_RE.search(bn) and not any(c[0] == bn for c in candidates):
                candidates.append((bn, lk.url))

    for fname, url in candidates[:15]:
        if fname in seen_files:
            continue
        dest = os.path.join(supp_dir, re.sub(r"[^a-zA-Z0-9_.-]", "_", fname))
        res = await _stream_to_file_with_audit(url, dest, client, read_timeout=60.0)
        if res["status"] != "OK":
            inspections.append(
                SuppFileInspection(
                    paper_id=docir.paper_id, filename=fname, source_url=res["source_url"],
                    final_url=res["final_url"], redirect_chain=res["redirect_chain"],
                    download_status=res["status"], http_status=res["http_status"],
                    content_type=res["content_type"], exception_type=res["exception_type"],
                    failure_reason=res["failure_reason"],
                )
            )
            continue

        magic = _detect_magic(res["head"], res["content_type"], fname)
        if magic == "HTML_PAGE":
            is_pmc_wait = b"preparing to download" in res["head"].lower()
            inspections.append(
                SuppFileInspection(
                    paper_id=docir.paper_id, filename=fname, source_url=res["source_url"],
                    final_url=res["final_url"], redirect_chain=res["redirect_chain"],
                    download_status="HTML_LANDING_PAGE", http_status=res["http_status"],
                    content_type=res["content_type"], magic_type=magic, file_size_bytes=res["size"],
                    failure_reason="PMC JS download interstitial ('Preparing to download ...')" if is_pmc_wait else "HTTP 200 returned HTML page instead of file",
                )
            )
            continue

        seen_files.add(fname)
        if magic == "ZIP_OR_OOXML" and fname.lower().endswith(".zip"):
            inspections.extend(_extract_zip_members(dest, f"{fname}::", docir.paper_id, res, supp_dir, seen_files))
        else:
            with open(dest, "rb") as rf:
                raw = rf.read()
            inspections.extend(
                _inspect_file_bytes(
                    raw, fname, docir.paper_id, res["source_url"], res["final_url"],
                    res["redirect_chain"], res["http_status"], res["content_type"],
                    res["content_length"], res["content_disposition"], magic, dest,
                )
            )

    return inspections

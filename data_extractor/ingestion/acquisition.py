from __future__ import annotations
import hashlib
import os
import re
import httpx
from data_extractor.schemas import AcquisitionAttempt, DocBlock, DocIR, LinkItem, PaperMetadata
from data_extractor.doc_intelligence.xml_parser import parse_jats_xml_to_docir
from data_extractor.doc_intelligence.pdf_parser import parse_pdf_to_docir
from data_extractor.doc_intelligence.html_parser import parse_html_to_docir
from data_extractor.doc_intelligence.link_firewall import classify_link, get_section_priority
from data_extractor.ingestion.supp_inspector import download_and_inspect_supplements

BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; AcademicDataExtractor/2.0; +https://europepmc.org)",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

ACC_VALID_RE = re.compile(
    r"^(GSE\d+|GSM\d+|SRP\d+|SRR\d+|PRJNA\d+|PRJEB\d+|ERP\d+|EGAS\d+|EGAD\d+|phs\d+|HRA\d+|PRJCA\d+|OEP\d+|OMIX\d+|JGAS\d+|E-MTAB-\d+|PXD\d+)$",
    re.I,
)


def _paper_cache_dir(cache_root: str, paper_id: str) -> str:
    h = hashlib.md5(paper_id.encode()).hexdigest()[:12]
    safe = re.sub(r"[^a-zA-Z0-9_.-]", "_", paper_id)[:40]
    pdir = os.path.join(cache_root, f"{safe}_{h}")
    os.makedirs(pdir, exist_ok=True)
    return pdir


async def _fetch_bioc_pmc(pmcid: str, paper_dir: str, metadata: PaperMetadata, client: httpx.AsyncClient) -> tuple[DocIR | None, AcquisitionAttempt]:
    url = f"https://www.ncbi.nlm.nih.gov/research/bionlp/RESTful/pmcoa.cgi/BioC_json/{pmcid}/unicode"
    att = AcquisitionAttempt(source_name="ncbi_pmc_bioc", url=url)
    try:
        r = await client.get(url, timeout=25.0)
        att.http_status = r.status_code
        att.content_type = r.headers.get("content-type", "")
        att.file_size_bytes = len(r.content)
        if r.status_code == 200 and r.text.strip().startswith(("[", "{")):
            path = os.path.join(paper_dir, "pmc_bioc.json")
            with open(path, "w", encoding="utf-8") as f:
                f.write(r.text)
            att.saved_path = path
            data = r.json()
            docs = data if isinstance(data, list) else data.get("documents", [])
            blocks: list[DocBlock] = []
            for d in docs:
                for idx, p in enumerate(d.get("passages", []), start=1):
                    txt = (p.get("text") or "").strip()
                    inf = p.get("infons") or {}
                    sec = inf.get("section_type") or inf.get("type") or "Body"
                    prio = get_section_priority(sec)
                    if prio == 9 or len(txt) < 20:
                        continue
                    blocks.append(
                        DocBlock(
                            block_id=f"BC{idx:04d}",
                            source_document="ncbi_pmc_bioc",
                            section=sec,
                            section_priority=prio,
                            text=txt,
                        )
                    )
            if sum(len(b.text) for b in blocks) >= 4000:
                att.outcome = "OK"
                metadata.fetch_source = "ncbi_pmc_bioc"
                metadata.acquisition_status = "FULL_TEXT_RETRIEVED"
                return DocIR(paper_id=metadata.paper_id, metadata=metadata, blocks=blocks), att
            att.outcome = "REJECTED_SHORT"
        else:
            att.outcome = "NOT_FOUND"
    except Exception as e:
        att.outcome = f"ERROR: {type(e).__name__}"
    return None, att


async def _fetch_epmc_enrichments(metadata: PaperMetadata, client: httpx.AsyncClient) -> tuple[list[DocBlock], list[LinkItem], list[AcquisitionAttempt]]:
    blocks: list[DocBlock] = []
    links: list[LinkItem] = []
    attempts: list[AcquisitionAttempt] = []
    accs: set[str] = set()

    # 1. Europe PMC Annotations API (Accession Numbers — works even on paywalled papers)
    art_id = f"PMC:{metadata.pmcid}" if metadata.pmcid else (f"MED:{metadata.pmid}" if metadata.pmid else None)
    if art_id:
        url = f"https://www.ebi.ac.uk/europepmc/annotations_api/annotationsByArticleIds?articleIds={art_id}&type=Accession+Numbers&format=JSON"
        att = AcquisitionAttempt(source_name="epmc_annotations_api", url=url)
        try:
            r = await client.get(url, timeout=15.0)
            att.http_status = r.status_code
            att.file_size_bytes = len(r.content)
            if r.status_code == 200:
                payload = r.json()
                for item in payload if isinstance(payload, list) else []:
                    for ann in item.get("annotations", []):
                        exact = (ann.get("exact") or "").strip()
                        if ACC_VALID_RE.match(exact):
                            accs.add(exact)
                att.outcome = f"OK ({len(accs)} accs)"
            else:
                att.outcome = "NOT_FOUND"
        except Exception as e:
            att.outcome = f"ERROR: {type(e).__name__}"
        attempts.append(att)

    # 2. Europe PMC Database Links API (curated ENA/GEO/EGA/BioStudies links)
    if metadata.pmid:
        url = f"https://www.ebi.ac.uk/europepmc/webservices/rest/MED/{metadata.pmid}/databaseLinks?format=json&pageSize=25"
        att = AcquisitionAttempt(source_name="epmc_database_links", url=url)
        try:
            r = await client.get(url, timeout=15.0)
            att.http_status = r.status_code
            att.file_size_bytes = len(r.content)
            if r.status_code == 200:
                dbl = r.json().get("dbCrossReferenceList", {}).get("dbCrossReference", [])
                for db_group in dbl:
                    for info in db_group.get("dbCrossReferenceInfo", []):
                        val = (info.get("info1") or "").strip()
                        if ACC_VALID_RE.match(val):
                            accs.add(val)
                att.outcome = f"OK (total_accs={len(accs)})"
            else:
                att.outcome = "NOT_FOUND"
        except Exception as e:
            att.outcome = f"ERROR: {type(e).__name__}"
        attempts.append(att)

    if accs:
        blocks.append(
            DocBlock(
                block_id="META_EPMC_ACC",
                source_type="metadata_enrichment",
                source_document="europepmc_indexed_accessions",
                section="Data Availability (Europe PMC Indexed Accessions)",
                section_priority=1,
                text="Europe PMC indexed repository accessions for this article: " + ", ".join(sorted(accs)),
            )
        )

    # 3. NCBI FAIR-SMART supplementary list (for PMC articles)
    if metadata.pmcid:
        url = f"https://www.ncbi.nlm.nih.gov/research/bionlp/RESTful/supplmat.cgi/BioC_json/{metadata.pmcid}/list"
        att = AcquisitionAttempt(source_name="ncbi_fair_smart", url=url)
        try:
            r = await client.get(url, timeout=15.0)
            att.http_status = r.status_code
            att.file_size_bytes = len(r.content)
            if r.status_code == 200:
                data = r.json()
                items = data if isinstance(data, list) else data.get("files", [])
                for item in items:
                    fname = item.get("filename") or item.get("name") or str(item)
                    furl = item.get("url") or f"https://pmc.ncbi.nlm.nih.gov/articles/instance/{metadata.pmcid}/bin/{fname}"
                    lk = classify_link(furl, anchor=fname, section="Supplementary Materials")
                    if lk:
                        links.append(lk)
                att.outcome = f"OK ({len(links)} files)"
            else:
                att.outcome = "NOT_FOUND"
        except Exception as e:
            att.outcome = f"ERROR: {type(e).__name__}"
        attempts.append(att)

    return blocks, links, attempts


async def acquire_document_package(
    metadata: PaperMetadata,
    cache_root: str = "data_extractor/cache",
    client: httpx.AsyncClient | None = None,
) -> tuple[DocIR, str]:
    """Independent Document Acquisition Service. Returns (DocIR, paper_cache_dir)."""
    paper_dir = _paper_cache_dir(cache_root, metadata.paper_id)
    attempts: list[AcquisitionAttempt] = []
    docir: DocIR | None = None

    # Priority 1: Local PDF
    if metadata.fetch_source == "local_pdf" and os.path.isfile(metadata.input_query):
        docir = parse_pdf_to_docir(metadata.input_query, metadata)
        docir.metadata.acquisition_status = "FULL_TEXT_RETRIEVED"
        attempts.append(
            AcquisitionAttempt(
                source_name="local_pdf",
                url=metadata.input_query,
                http_status=200,
                file_size_bytes=os.path.getsize(metadata.input_query),
                saved_path=metadata.input_query,
                outcome="OK",
            )
        )
        docir.acquisition_attempts = attempts
        return docir, paper_dir

    close_client = client is None
    client = client or httpx.AsyncClient(timeout=30.0, follow_redirects=True, headers=BROWSER_HEADERS)

    try:
        # Priority 2: Europe PMC JATS XML (saved to disk!)
        if metadata.pmcid:
            xml_url = f"https://www.ebi.ac.uk/europepmc/webservices/rest/{metadata.pmcid}/fullTextXML"
            att = AcquisitionAttempt(source_name="europepmc_xml", url=xml_url)
            try:
                r = await client.get(xml_url)
                att.http_status = r.status_code
                att.content_type = r.headers.get("content-type", "")
                att.file_size_bytes = len(r.content)
                if r.status_code == 200 and "<article" in r.text[:600]:
                    xml_path = os.path.join(paper_dir, "article.xml")
                    with open(xml_path, "w", encoding="utf-8") as f:
                        f.write(r.text)
                    att.saved_path = xml_path
                    parsed = parse_jats_xml_to_docir(r.text, metadata)
                    if sum(len(b.text) for b in parsed.blocks) >= 3000:
                        att.outcome = "OK"
                        metadata.fetch_source = "europepmc_xml"
                        metadata.acquisition_status = "FULL_TEXT_RETRIEVED"
                        docir = parsed
                    else:
                        att.outcome = "REJECTED_SHORT"
                else:
                    att.outcome = "NOT_FOUND"
            except Exception as e:
                att.outcome = f"ERROR: {type(e).__name__}"
            attempts.append(att)

        # Priority 3: NCBI PMC BioC API (fallback when Europe PMC XML is unavailable)
        if docir is None and metadata.pmcid:
            docir, att = await _fetch_bioc_pmc(metadata.pmcid, paper_dir, metadata, client)
            attempts.append(att)

        # Priority 4: Open-Access PDFs (Unpaywall + OpenAlex)
        if docir is None and metadata.oa_pdf_urls:
            for pdf_url in metadata.oa_pdf_urls[:3]:
                att = AcquisitionAttempt(source_name="oa_pdf", url=pdf_url)
                try:
                    r = await client.get(pdf_url, timeout=25.0)
                    att.http_status = r.status_code
                    att.content_type = r.headers.get("content-type", "")
                    att.file_size_bytes = len(r.content)
                    if r.status_code == 200 and ("pdf" in att.content_type.lower() or r.content[:4] == b"%PDF"):
                        pdf_path = os.path.join(paper_dir, "article.pdf")
                        with open(pdf_path, "wb") as f:
                            f.write(r.content)
                        att.saved_path = pdf_path
                        parsed = parse_pdf_to_docir(pdf_path, metadata)
                        if sum(len(b.text) for b in parsed.blocks) >= 3000:
                            att.outcome = "OK"
                            metadata.fetch_source = "oa_pdf"
                            metadata.acquisition_status = "FULL_TEXT_RETRIEVED"
                            docir = parsed
                            attempts.append(att)
                            break
                        att.outcome = "REJECTED_SHORT"
                    else:
                        att.outcome = "PAYWALLED" if r.status_code in (401, 403) else "NOT_PDF"
                except Exception as e:
                    att.outcome = f"ERROR: {type(e).__name__}"
                attempts.append(att)

        # Priority 5: Publisher HTML Landing Page via doi.org (extracts full text OR supp links/Data Avail)
        html_supp_links: list[LinkItem] = []
        html_extra_blocks: list[DocBlock] = []
        if metadata.publisher_url and docir is None:
            att = AcquisitionAttempt(source_name="publisher_html", url=metadata.publisher_url)
            try:
                r = await client.get(metadata.publisher_url, timeout=20.0)
                att.http_status = r.status_code
                att.content_type = r.headers.get("content-type", "")
                att.file_size_bytes = len(r.content)
                if r.status_code == 200 and "html" in att.content_type.lower():
                    html_path = os.path.join(paper_dir, "landing.html")
                    with open(html_path, "w", encoding="utf-8") as f:
                        f.write(r.text)
                    att.saved_path = html_path
                    parsed_html, is_ft = parse_html_to_docir(r.text, str(r.url), metadata)
                    if is_ft:
                        att.outcome = "OK_FULL_TEXT"
                        metadata.fetch_source = "publisher_html"
                        metadata.acquisition_status = "FULL_TEXT_RETRIEVED"
                        docir = parsed_html
                    else:
                        att.outcome = "PAYWALLED_LANDING_ONLY"
                        html_supp_links = parsed_html.supplementary_links
                        html_extra_blocks = [b for b in parsed_html.blocks if b.section_priority in (1, 4)]
                else:
                    att.outcome = "ACCESS_RESTRICTED" if r.status_code in (401, 403) else f"HTTP_{r.status_code}"
            except Exception as e:
                att.outcome = f"ERROR: {type(e).__name__}"
            attempts.append(att)

        # Priority 6: Abstract-only / Access-restricted fallback
        if docir is None:
            restricted = any(a.outcome in ("PAYWALLED", "PAYWALLED_LANDING_ONLY", "ACCESS_RESTRICTED") for a in attempts)
            metadata.fetch_source = "abstract_only" if metadata.abstract else "failed"
            metadata.acquisition_status = "ACCESS_RESTRICTED" if restricted else ("ABSTRACT_ONLY" if metadata.abstract else "FAILED")
            blocks = []
            if metadata.abstract:
                blocks.append(DocBlock(block_id="B0001", section="Abstract", section_priority=2, text=metadata.abstract))
            blocks.extend(html_extra_blocks)
            docir = DocIR(paper_id=metadata.paper_id, metadata=metadata, blocks=blocks, supplementary_links=html_supp_links)

        # Always run Europe PMC indexed-accessions & FAIR-SMART enrichment
        e_blocks, fs_links, e_attempts = await _fetch_epmc_enrichments(metadata, client)
        attempts.extend(e_attempts)
        docir.blocks.extend(e_blocks)

        existing_urls = {lk.url for lk in docir.supplementary_links}
        for lk in fs_links:
            if lk.url not in existing_urls:
                docir.supplementary_links.append(lk)
                existing_urls.add(lk.url)
                docir.blocks.append(
                    DocBlock(
                        block_id=f"FS{len(docir.blocks)+1:04d}",
                        source_type="supplementary",
                        source_document="ncbi_fair_smart",
                        section="Supplementary Materials (FAIR-SMART)",
                        section_priority=4,
                        text=f"Supplementary file: {lk.anchor} [LINK: {lk.url}]",
                        links=[lk],
                    )
                )

        # Download & inspect open supplementary tables (.xlsx, .csv, .tsv, .maf)
        st_blocks, st_attempts, saved_supps = await download_and_inspect_supplements(
            docir.supplementary_links, paper_dir, client
        )
        attempts.extend(st_attempts)
        docir.blocks.extend(st_blocks)
        docir.downloaded_supplements = saved_supps
        if saved_supps and docir.metadata.acquisition_status != "FULL_TEXT_RETRIEVED":
            docir.metadata.acquisition_status = "SUPPLEMENTARY_RETRIEVED"

        docir.acquisition_attempts = attempts

        # Persist canonical DocIR JSON to disk
        with open(os.path.join(paper_dir, "docir.json"), "w", encoding="utf-8") as f:
            f.write(docir.model_dump_json(indent=2))
    finally:
        if close_client:
            await client.aclose()

    return docir, paper_dir

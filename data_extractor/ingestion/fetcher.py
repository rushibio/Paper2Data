from __future__ import annotations
import asyncio
import os
import re
import httpx
from bs4 import BeautifulSoup
from data_extractor.schemas import DocBlock, DocIR, LinkItem, PaperMetadata
from data_extractor.doc_intelligence.xml_parser import parse_jats_xml_to_docir
from data_extractor.doc_intelligence.pdf_parser import parse_pdf_to_docir
from data_extractor.doc_intelligence.link_firewall import classify_link, get_section_priority

URL_RE = re.compile(r"https?://[^\s<>\"'\)\]]+")
ACC_RE = re.compile(
    r"\b(GSE\d{3,}|GSM\d{4,}|SRP\d{4,}|SRR\d{5,}|PRJNA\d{4,}|PRJEB\d{4,}|"
    r"ERP\d{4,}|EGAS\d{8,}|EGAD\d{8,}|phs\d{6}(?:\.v\d+)?|OEP\d{6,}|HRA\d{6,}|PRJCA\d{6,}|E-MTAB-\d+)\b",
    re.I,
)


def _artifact_dir(paper_id: str, cache_dir: str) -> str:
    safe = re.sub(r"[^a-zA-Z0-9_.-]", "_", paper_id)[:80]
    path = os.path.join(cache_dir, "artifacts", safe)
    os.makedirs(path, exist_ok=True)
    return path


def _parse_bioc_xml_to_docir(xml_text: str, metadata: PaperMetadata) -> DocIR:
    soup = BeautifulSoup(xml_text, "lxml-xml")
    blocks: list[DocBlock] = []
    ref_blocks: list[DocBlock] = []
    supp_links: dict[str, LinkItem] = {}
    counter = 1

    for passage in soup.find_all("passage"):
        infons = {i.get("key", ""): i.get_text(strip=True) for i in passage.find_all("infon")}
        sec = infons.get("section_type") or infons.get("type") or "Body"
        prio = get_section_priority(sec)
        text_tag = passage.find("text")
        text = " ".join(text_tag.get_text(" ", strip=True).split()) if text_tag else ""
        if len(text) < 20:
            continue

        if prio == 9 or sec.upper() == "REF":
            ref_blocks.append(
                DocBlock(
                    block_id=f"R{len(ref_blocks)+1:04d}",
                    source_type="reference",
                    section="References",
                    section_priority=9,
                    text=text[:2000],
                )
            )
            continue

        p_links: list[LinkItem] = []
        for raw_url in URL_RE.findall(text):
            cleaned_url = raw_url.rstrip(".,;:")
            classified = classify_link(cleaned_url, anchor=cleaned_url, section=sec)
            if classified:
                p_links.append(classified)
                supp_links[classified.url] = classified

        blocks.append(
            DocBlock(
                block_id=f"B{counter:04d}",
                source_type="supplementary" if prio == 4 else "main_paper",
                section=sec,
                section_priority=prio,
                text=text,
                links=p_links,
            )
        )
        counter += 1

    return DocIR(
        paper_id=metadata.paper_id,
        metadata=metadata,
        blocks=blocks,
        reference_blocks=ref_blocks,
        supplementary_links=list(supp_links.values()),
    )


async def fetch_fair_smart_supplements(pmcid: str, client: httpx.AsyncClient) -> list[LinkItem]:
    found: list[LinkItem] = []
    if not pmcid:
        return found
    try:
        url = f"https://www.ncbi.nlm.nih.gov/research/bionlp/RESTful/supplmat.cgi/BioC_json/{pmcid}/list"
        r = await client.get(url, timeout=15.0)
        if r.status_code == 200:
            data = r.json()
            for item in data if isinstance(data, list) else data.get("files", []):
                fname = (item.get("file_name") or item.get("filename") or item.get("name") or item.get("file") or "").strip() if isinstance(item, dict) else str(item).strip()
                if not fname or fname.startswith("{"):
                    continue
                furl = item.get("url") or f"https://pmc.ncbi.nlm.nih.gov/articles/instance/{pmcid}/bin/{fname}"
                lk = classify_link(furl, anchor=fname, section="Supplementary Materials")
                if lk:
                    found.append(lk)
    except Exception:
        pass
    return found


async def fetch_epmc_indexed_accessions(
    pmid: str | None, pmcid: str | None, client: httpx.AsyncClient
) -> list[str]:
    found: set[str] = set()
    art_ids = [f"PMC:{pmcid}"] if pmcid else ([f"MED:{pmid}"] if pmid else [])
    if not art_ids:
        return []
    try:
        r = await client.get(
            "https://www.ebi.ac.uk/europepmc/annotations_api/annotationsByArticleIds",
            params={"articleIds": ",".join(art_ids), "type": "Accession Numbers", "format": "JSON"},
            timeout=15.0,
        )
        if r.status_code == 200:
            payload = r.json()
            for item in payload if isinstance(payload, list) else []:
                for ann in item.get("annotations", []):
                    exact = (ann.get("exact") or "").strip()
                    if ACC_RE.fullmatch(exact):
                        found.add(exact)
    except Exception:
        pass
    return sorted(found)


async def fetch_pmid_database_links(pmid: str | None, client: httpx.AsyncClient) -> list[str]:
    """Paywall-safe accession lookup via Europe PMC databaseLinks + NCBI elink."""
    if not pmid:
        return []
    found: set[str] = set()

    # A. Europe PMC databaseLinks
    try:
        r = await client.get(
            f"https://www.ebi.ac.uk/europepmc/webservices/rest/MED/{pmid}/databaseLinks",
            params={"format": "json", "pageSize": 50},
            timeout=15.0,
        )
        if r.status_code == 200:
            for grp in (r.json().get("dbCrossReferenceList") or {}).get("dbCrossReference", []):
                for info in grp.get("dbCrossReferenceInfo") or []:
                    acc = (info.get("info1") or "").strip()
                    if ACC_RE.fullmatch(acc):
                        found.add(acc)
    except Exception:
        pass

    # B. NCBI elink (pubmed -> bioproject, gds, sra) + esummary
    for target_db in ("bioproject", "gds", "sra"):
        try:
            await asyncio.sleep(0.35)
            lr = await client.get(
                "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/elink.fcgi",
                params={"dbfrom": "pubmed", "db": target_db, "id": pmid, "retmode": "json"},
                timeout=15.0,
            )
            if lr.status_code != 200:
                continue
            ids = []
            for ls in lr.json().get("linksets") or []:
                for ldb in ls.get("linksetdbs") or []:
                    ids.extend(str(x) for x in (ldb.get("links") or [])[:5])
            if not ids:
                continue
            await asyncio.sleep(0.35)
            sr = await client.get(
                "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi",
                params={"db": target_db, "id": ",".join(ids[:5]), "retmode": "json"},
                timeout=15.0,
            )
            if sr.status_code == 200:
                res = sr.json().get("result") or {}
                for uid in ids[:5]:
                    for m in ACC_RE.findall(str(res.get(uid, ""))):
                        found.add(m)
        except Exception:
            pass
    return sorted(found)


async def acquire_docir(
    metadata: PaperMetadata,
    cache_dir: str = "data_extractor/cache",
    client: httpx.AsyncClient | None = None,
) -> DocIR:
    """Priority: Local PDF -> Europe PMC XML -> PMC BioC XML -> OA PDF -> Abstract fallback."""
    art_dir = _artifact_dir(metadata.paper_id, cache_dir)
    docir: DocIR | None = None

    # Priority 1: Local PDF
    if metadata.fetch_source == "local_pdf" and os.path.isfile(metadata.input_query):
        return parse_pdf_to_docir(metadata.input_query, metadata)

    close_client = client is None
    client = client or httpx.AsyncClient(timeout=30.0, follow_redirects=True)

    try:
        # Priority 2: Europe PMC Full-Text JATS XML (with retry + cached raw.xml fallback)
        raw_xml_path = os.path.join(art_dir, "raw.xml")
        if metadata.pmcid:
            for attempt in range(2):
                try:
                    r = await client.get(
                        f"https://www.ebi.ac.uk/europepmc/webservices/rest/{metadata.pmcid}/fullTextXML",
                        timeout=45.0,
                    )
                    if r.status_code == 200 and "<article" in r.text[:600]:
                        with open(raw_xml_path, "w", encoding="utf-8") as f:
                            f.write(r.text)
                        metadata.fetch_source = "europepmc_xml"
                        docir = parse_jats_xml_to_docir(r.text, metadata)
                        break
                except Exception:
                    await asyncio.sleep(2.0 * (attempt + 1))
            if docir is None and os.path.isfile(raw_xml_path):
                with open(raw_xml_path, encoding="utf-8") as f:
                    cached_xml = f.read()
                if "<article" in cached_xml[:600]:
                    metadata.fetch_source = "europepmc_xml"
                    docir = parse_jats_xml_to_docir(cached_xml, metadata)

        # Priority 3: NCBI PMC BioC XML (with try/except fallback)
        if docir is None and metadata.pmcid:
            try:
                r = await client.get(
                    f"https://www.ncbi.nlm.nih.gov/research/bionlp/RESTful/pmcoa.cgi/BioC_xml/{metadata.pmcid}/unicode",
                    timeout=45.0,
                )
                if r.status_code == 200 and "<collection" in r.text[:600]:
                    with open(os.path.join(art_dir, "bioc.xml"), "w", encoding="utf-8") as f:
                        f.write(r.text)
                    parsed = _parse_bioc_xml_to_docir(r.text, metadata)
                    if parsed.blocks:
                        metadata.fetch_source = "pmc_bioc_xml"
                        docir = parsed
            except Exception:
                pass

        # Priority 4: Open-Access PDFs (magic-byte validated %PDF)
        candidate_pdfs = list(getattr(metadata, "oa_pdf_urls", []) or [])
        if metadata.oa_pdf_url and metadata.oa_pdf_url not in candidate_pdfs:
            candidate_pdfs.insert(0, metadata.oa_pdf_url)

        if docir is None and candidate_pdfs:
            for pdf_url in candidate_pdfs:
                try:
                    r = await client.get(pdf_url, headers={"User-Agent": "Mozilla/5.0"})
                    if r.status_code == 200 and r.content[:4] == b"%PDF":
                        pdf_path = os.path.join(art_dir, "raw.pdf")
                        with open(pdf_path, "wb") as f:
                            f.write(r.content)
                        metadata.fetch_source = "oa_pdf"
                        docir = parse_pdf_to_docir(pdf_path, metadata)
                        break
                except Exception:
                    continue

        # Priority 5: Abstract-only fallback (never silently dropped)
        if docir is None:
            metadata.fetch_source = "abstract_only" if metadata.abstract else "failed"
            blocks = []
            if metadata.abstract:
                blocks.append(
                    DocBlock(
                        block_id="B0001",
                        section="Abstract",
                        section_priority=2,
                        text=metadata.abstract,
                    )
                )
            docir = DocIR(paper_id=metadata.paper_id, metadata=metadata, blocks=blocks)

        # Enrichment A: NCBI FAIR-SMART supplementary list (if PMCID exists)
        if metadata.pmcid:
            fs_links = await fetch_fair_smart_supplements(metadata.pmcid, client)
            existing_urls = {l.url for l in docir.supplementary_links}
            for lk in fs_links:
                if lk.url not in existing_urls:
                    docir.supplementary_links.append(lk)
                    docir.blocks.append(
                        DocBlock(
                            block_id=f"FS{len(docir.blocks)+1:04d}",
                            source_type="supplementary",
                            section="Supplementary Materials (FAIR-SMART)",
                            section_priority=4,
                            text=f"Supplementary file: {lk.anchor} [LINK: {lk.url}]",
                            links=[lk],
                        )
                    )

        # Enrichment B: Paywall-safe indexed accessions (EPMC annotations + EPMC databaseLinks + NCBI elink)
        epmc_accs = await fetch_epmc_indexed_accessions(metadata.pmid, metadata.pmcid, client)
        pmid_accs = await fetch_pmid_database_links(metadata.pmid, client)
        all_indexed = sorted(set(epmc_accs) | set(pmid_accs))
        if all_indexed:
            docir.blocks.append(
                DocBlock(
                    block_id=f"PL{len(docir.blocks)+1:04d}",
                    source_type="main_paper",
                    section="Data Availability (Indexed Database Links)",
                    section_priority=1,
                    text="Database accessions linked to this article via Europe PMC / NCBI elink: "
                    + ", ".join(all_indexed),
                )
            )
    finally:
        if close_client:
            await client.aclose()

    return docir

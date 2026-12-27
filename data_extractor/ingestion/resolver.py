from __future__ import annotations
import hashlib
import os
import re
import httpx
from data_extractor.schemas import PaperMetadata

DOI_RE = re.compile(r"(10\.\d{4,9}/[-._;()/:A-Z0-9]+)", re.I)


def normalize_doi(raw: str) -> str | None:
    m = DOI_RE.search(raw or "")
    return m.group(1).rstrip(".,); ").lower() if m else None


def file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return f"pdf:{h.hexdigest()[:16]}"


async def resolve_paper(
    input_item: str,
    contact_email: str = "researcher@example.com",
    client: httpx.AsyncClient | None = None,
) -> PaperMetadata:
    if os.path.isfile(input_item) and input_item.lower().endswith(".pdf"):
        return PaperMetadata(
            paper_id=file_sha256(input_item),
            input_query=input_item,
            title=os.path.basename(input_item),
            fetch_source="local_pdf",
            acquisition_status="FULL_TEXT_RETRIEVED",
        )

    doi = normalize_doi(input_item)
    close_client = client is None
    client = client or httpx.AsyncClient(timeout=20.0, follow_redirects=True)

    meta = PaperMetadata(
        paper_id=doi or f"query:{hashlib.md5(input_item.encode()).hexdigest()[:12]}",
        input_query=input_item,
        doi=doi,
    )

    try:
        # 1. Europe PMC Core Search
        if doi:
            q = f'DOI:"{doi}"'
        elif input_item.strip().isdigit():
            q = f"EXT_ID:{input_item.strip()}"
        elif input_item.strip().upper().startswith("PMC"):
            q = f"PMCID:{input_item.strip().upper()}"
        else:
            q = f'TITLE:"{input_item.strip()}"'

        r = await client.get(
            "https://www.ebi.ac.uk/europepmc/webservices/rest/search",
            params={"query": q, "format": "json", "resultType": "core", "pageSize": 1},
        )
        if r.status_code == 200:
            results = r.json().get("resultList", {}).get("result", [])
            if results:
                hit = results[0]
                meta.doi = normalize_doi(hit.get("doi")) or meta.doi
                if meta.doi:
                    meta.paper_id = meta.doi
                meta.pmid = hit.get("pmid")
                meta.pmcid = hit.get("pmcid")
                meta.title = hit.get("title")
                meta.year = int(hit["pubYear"]) if str(hit.get("pubYear", "")).isdigit() else None
                meta.journal = hit.get("journalTitle") or ((hit.get("journalInfo") or {}).get("journal") or {}).get("title")
                meta.abstract = hit.get("abstractText")

        if meta.doi:
            meta.publisher_url = f"https://doi.org/{meta.doi}"

        # 2. Unpaywall (collect ALL OA PDF URLs)
        oa_urls: list[str] = []
        if meta.doi:
            ur = await client.get(f"https://api.unpaywall.org/v2/{meta.doi}", params={"email": contact_email})
            if ur.status_code == 200:
                udata = ur.json()
                for loc in [udata.get("best_oa_location")] + (udata.get("oa_locations") or []):
                    if isinstance(loc, dict) and loc.get("url_for_pdf"):
                        oa_urls.append(loc["url_for_pdf"])

        # 3. OpenAlex (collect additional OA PDFs & landing URL)
        if meta.doi:
            oar = await client.get(
                f"https://api.openalex.org/works/https://doi.org/{meta.doi}",
                params={"mailto": contact_email},
            )
            if oar.status_code == 200:
                oadata = oar.json()
                for loc in [oadata.get("best_oa_location")] + (oadata.get("locations") or []):
                    if isinstance(loc, dict) and loc.get("pdf_url"):
                        oa_urls.append(loc["pdf_url"])

        meta.oa_pdf_urls = list(dict.fromkeys(oa_urls))
    finally:
        if close_client:
            await client.aclose()

    return meta

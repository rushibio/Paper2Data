from __future__ import annotations
import re
from urllib.parse import urljoin
from bs4 import BeautifulSoup
from data_extractor.schemas import DocBlock, DocIR, LinkItem, PaperMetadata
from data_extractor.doc_intelligence.link_firewall import classify_link, get_section_priority


def parse_html_to_docir(html_text: str, base_url: str, metadata: PaperMetadata) -> DocIR:
    """Parse publisher HTML landing pages (Data Availability, Methods, Supplementary links)."""
    soup = BeautifulSoup(html_text, "lxml")

    # Strip scripts, styles, nav, footer, and reference sections
    for junk in soup(["script", "style", "nav", "header", "footer", "aside"]):
        junk.decompose()

    ref_blocks: list[DocBlock] = []
    for ref_sec in soup.find_all(["section", "div"], attrs={"id": re.compile(r"ref|bib", re.I)}):
        txt = " ".join(ref_sec.get_text(" ", strip=True).split())
        if txt:
            ref_blocks.append(
                DocBlock(
                    block_id=f"R{len(ref_blocks)+1:03d}",
                    source_type="reference",
                    section="References",
                    section_priority=9,
                    text=txt[:2500],
                )
            )
        ref_sec.decompose()

    blocks: list[DocBlock] = []
    supp_links: dict[str, LinkItem] = {}
    counter = 1

    # Keep abstract if already known
    if metadata.abstract:
        blocks.append(DocBlock(block_id=f"B{counter:04d}", section="Abstract", section_priority=2, text=metadata.abstract))
        counter += 1

    current_section = "Publisher HTML"
    for el in soup.find_all(["h1", "h2", "h3", "h4", "p", "li", "table"]):
        if el.name in ("h1", "h2", "h3", "h4"):
            heading = " ".join(el.get_text(" ", strip=True).split())
            if heading:
                current_section = heading[:120]
            continue

        prio = get_section_priority(current_section)
        if prio == 9:
            continue

        el_links: list[LinkItem] = []
        for a in el.find_all("a", href=True):
            full_url = urljoin(base_url, a["href"].strip())
            anchor = a.get_text(" ", strip=True)
            classified = classify_link(full_url, anchor=anchor, section=current_section)
            if classified:
                el_links.append(classified)
                supp_links[classified.url] = classified
                a.append(f" [LINK: {classified.url}]")

        text = " ".join(el.get_text(" ", strip=True).split())
        if len(text) < 30 and not el_links:
            continue
        if len(text) > 3000:
            text = text[:3000] + " ...[truncated]"

        blocks.append(
            DocBlock(
                block_id=f"B{counter:04d}",
                source_type="supplementary" if prio == 4 else "main_paper",
                section=current_section,
                section_priority=prio,
                text=text,
                links=el_links,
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

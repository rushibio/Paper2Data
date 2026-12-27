from __future__ import annotations
from bs4 import BeautifulSoup
from data_extractor.schemas import DocBlock, DocIR, LinkItem, PaperMetadata
from data_extractor.doc_intelligence.link_firewall import classify_link, get_section_priority


def _get_href(tag) -> str:
    for k, v in (tag.attrs or {}).items():
        if k.lower().endswith("href") and isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _resolve_pmc_asset(href: str, pmcid: str | None) -> str:
    if href and not href.startswith("http") and pmcid:
        return f"https://pmc.ncbi.nlm.nih.gov/articles/instance/{pmcid}/bin/{href}"
    return href


def parse_jats_xml_to_docir(xml_text: str, metadata: PaperMetadata) -> DocIR:
    soup = BeautifulSoup(xml_text, "lxml-xml")
    blocks: list[DocBlock] = []
    ref_blocks: list[DocBlock] = []
    supp_links: dict[str, LinkItem] = {}
    counter = 1

    # 1. Abstract
    abstract_tag = soup.find("abstract")
    if abstract_tag:
        text = " ".join(abstract_tag.get_text(" ", strip=True).split())
        if text:
            blocks.append(DocBlock(block_id=f"B{counter:04d}", section="Abstract", section_priority=2, text=text))
            counter += 1

    # 2. Isolate References into reference_blocks
    for ref_list in soup.find_all("ref-list"):
        ref_txt = " ".join(ref_list.get_text(" ", strip=True).split())
        if ref_txt:
            ref_blocks.append(
                DocBlock(
                    block_id=f"R{len(ref_blocks)+1:03d}",
                    source_type="reference",
                    section="References",
                    section_priority=9,
                    text=ref_txt[:3000],
                )
            )
        ref_list.decompose()  # Physically isolate references before body/back link scan

    # 3. Body + Back sections, notes, footnotes, table-wraps, and figure captions
    containers = []
    for container_name in ("body", "back"):
        container = soup.find(container_name)
        if container:
            containers.extend(container.find_all(["sec", "notes", "fn-group", "table-wrap", "fig"]))

    seen_ids = set()
    for node in containers:
        tag_name = node.name.lower()
        sec_type = node.get("sec-type") or node.get("notes-type") or tag_name
        title_tag = node.find(["title", "label"], recursive=False)
        sec_title = (title_tag.get_text(" ", strip=True) if title_tag else sec_type) or "Section"
        prio = get_section_priority(f"{sec_title} {sec_type}")
        if prio == 9:
            continue

        # Capture direct paragraphs, footnote paragraphs, or table/fig captions
        target_elems = node.find_all(["p", "fn", "caption"], recursive=False)
        if tag_name == "table-wrap":
            target_elems = [node]  # Keep caption + table rows together

        for elem in target_elems:
            if id(elem) in seen_ids:
                continue
            seen_ids.add(id(elem))

            p_links: list[LinkItem] = []
            for a in elem.find_all(["ext-link", "uri", "media"]):
                url = _resolve_pmc_asset(_get_href(a) or a.get_text(strip=True), metadata.pmcid)
                anchor = a.get_text(" ", strip=True) or url
                classified = classify_link(url, anchor=anchor, section=sec_title)
                if classified:
                    p_links.append(classified)
                    supp_links[classified.url] = classified
                    a.append(f" [LINK: {classified.url}]")

            text = " ".join(elem.get_text(" ", strip=True).split())
            if len(text) < 20:
                continue
            if len(text) > 3500:
                text = text[:3500] + " ...[table truncated]"

            blocks.append(
                DocBlock(
                    block_id=f"B{counter:04d}",
                    source_type="supplementary" if prio == 4 else "main_paper",
                    section=sec_title,
                    section_priority=prio,
                    text=text,
                    links=p_links,
                )
            )
            counter += 1

    # 4. Explicit supplementary-material tags
    for sm in soup.find_all(["supplementary-material", "inline-supplementary-material"]):
        caption = " ".join(sm.get_text(" ", strip=True).split())
        href = _get_href(sm)
        if not href:
            media = sm.find("media")
            if media:
                href = _get_href(media)
        href = _resolve_pmc_asset(href, metadata.pmcid)

        classified = classify_link(href, anchor=caption[:80] or href, section="Supplementary Materials")
        sm_links = [classified] if classified else []
        if classified:
            supp_links[classified.url] = classified
            caption = f"{caption} [LINK: {classified.url}]".strip()
        if caption:
            blocks.append(
                DocBlock(
                    block_id=f"B{counter:04d}",
                    source_type="supplementary",
                    section="Supplementary Materials",
                    section_priority=4,
                    text=caption,
                    links=sm_links,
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

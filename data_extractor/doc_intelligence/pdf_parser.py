from __future__ import annotations
import re
import pymupdf
from data_extractor.schemas import DocBlock, DocIR, LinkItem, PaperMetadata
from data_extractor.doc_intelligence.link_firewall import (
    REF_HEADING_RE,
    classify_link,
    get_section_priority,
)

HEADING_RE = re.compile(
    r"^(?:\d+\.?\d*\s+)?(Abstract|Simple Summary|Introduction|Materials and Methods|Methods|"
    r"STAR[\s★*]+Methods|Online Methods|Resource Availability|Key Resources Table|"
    r"Lead Contact|Data and Code Availability|Results|Discussion|Conclusions?|"
    r"Data Availability.*|Supplementary Materials.*|References|Bibliography)$",
    re.I,
)

# Headings that legitimately appear AFTER References in Cell Press / Nature PDFs
POST_REF_RESUME_RE = re.compile(
    r"(?:^|\n)\s*(?:STAR[\s★*]+Methods|Online Methods|Resource Availability|"
    r"Key Resources Table|Data and Code Availability|Data Availability|"
    r"Lead Contact|Method Details|Quantification and Statistical Analysis)\b",
    re.I,
)


def parse_pdf_to_docir(pdf_path: str, metadata: PaperMetadata) -> DocIR:
    doc = pymupdf.open(pdf_path)
    blocks: list[DocBlock] = []
    ref_blocks: list[DocBlock] = []
    supp_links: dict[str, LinkItem] = {}

    current_section = "Front Matter"
    in_references = False
    counter = 1

    for page_idx, page in enumerate(doc, start=1):
        raw_text = page.get_text("text") or ""

        # If we were inside References, check if STAR Methods / Data Availability starts on this page
        if in_references:
            resume_match = POST_REF_RESUME_RE.search(raw_text)
            if resume_match:
                ref_part = raw_text[: resume_match.start()]
                main_part = raw_text[resume_match.start() :]
                in_references = False
                current_section = resume_match.group(0).strip()
            else:
                ref_part = raw_text
                main_part = ""
        else:
            ref_match = REF_HEADING_RE.search(raw_text)
            if ref_match:
                main_part = raw_text[: ref_match.start()]
                ref_part = raw_text[ref_match.start() :]
                in_references = True
            else:
                main_part = raw_text
                ref_part = ""

        # Extract embedded clickable links on non-reference content
        page_kept_links: list[LinkItem] = []
        if main_part.strip():
            for lk in page.get_links():
                uri = lk.get("uri")
                if not uri:
                    continue
                anchor = page.get_textbox(lk["from"]).strip() if lk.get("from") else ""
                classified = classify_link(uri, anchor=anchor, section=current_section)
                if classified:
                    page_kept_links.append(classified)
                    supp_links[classified.url] = classified

            paragraphs = [p.strip() for p in re.split(r"\n\s*\n", main_part) if p.strip()]
            for p_idx, para in enumerate(paragraphs):
                first_line = para.splitlines()[0].strip()
                if HEADING_RE.match(first_line):
                    current_section = first_line
                elif re.search(r"data\s+(?:and\s+code\s+)?availab|resource\s+availab|key\s+resources", first_line, re.I):
                    current_section = "Data Availability"
                prio = get_section_priority(current_section)

                clean_para = " ".join(para.split())
                attached_links: list[LinkItem] = []
                if p_idx == len(paragraphs) - 1 and page_kept_links:
                    attached_links = page_kept_links
                    link_str = " ".join(f"[LINK: {l.url}]" for l in page_kept_links)
                    clean_para = f"{clean_para} {link_str}"

                if len(clean_para) >= 25:
                    blocks.append(
                        DocBlock(
                            block_id=f"B{counter:04d}",
                            source_type="supplementary" if prio == 4 else "main_paper",
                            section=current_section,
                            section_priority=prio,
                            page=page_idx,
                            text=clean_para,
                            links=attached_links,
                        )
                    )
                    counter += 1

        if ref_part.strip():
            ref_blocks.append(
                DocBlock(
                    block_id=f"R{page_idx:03d}",
                    source_type="reference",
                    section="References",
                    section_priority=9,
                    page=page_idx,
                    text=" ".join(ref_part.split())[:2000],
                )
            )

    doc.close()
    return DocIR(
        paper_id=metadata.paper_id,
        metadata=metadata,
        blocks=blocks,
        reference_blocks=ref_blocks,
        supplementary_links=list(supp_links.values()),
    )

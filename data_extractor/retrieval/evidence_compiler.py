from __future__ import annotations
from pydantic import BaseModel
from data_extractor.schemas import DocBlock, DocIR, ResearchScope
from data_extractor.storage.db import StateDB
from data_extractor.retrieval.discovery import DiscoveryResult


class EvidenceItem(BaseModel):
    evidence_id: str
    block_ids: list[str]
    section: str
    section_priority: int
    page: int | None = None
    source_type: str
    text: str
    links: list[str] = []


class CompiledEvidencePackage(BaseModel):
    items: list[EvidenceItem]
    blocks_total: int
    blocks_candidate: int
    blocks_included: int
    blocks_dropped_budget: int
    total_chars: int


def _safe_fts_query(terms: list[str]) -> str:
    clean = [f'"{t.replace(chr(34), "").strip()}"' for t in terms if t and t.strip()]
    return " OR ".join(dict.fromkeys(clean))


def compile_evidence_package(
    docir: DocIR,
    discovery: DiscoveryResult,
    scope: ResearchScope,
    db: StateDB,
    max_chars: int = 24000,
) -> CompiledEvidencePackage:
    if not docir.blocks:
        return CompiledEvidencePackage(items=[], blocks_total=0, blocks_candidate=0, blocks_included=0, blocks_dropped_budget=0, total_chars=0)

    block_index = {b.block_id: i for i, b in enumerate(docir.blocks)}
    selected_indices: set[int] = set()

    # 1. Always include Abstract, Data Availability (prio 1), and Supplementary (prio 4)
    for i, b in enumerate(docir.blocks):
        if b.section_priority in (1, 4) or b.section.lower() == "abstract":
            selected_indices.add(i)

    # 2. Wire Stream C (datasets/accessions) + neighbors in same section
    for bid in discovery.stream_c_block_ids:
        idx = block_index.get(bid)
        if idx is None:
            continue
        sec = docir.blocks[idx].section
        for nb in (idx - 1, idx, idx + 1):
            if 0 <= nb < len(docir.blocks) and docir.blocks[nb].section == sec:
                selected_indices.add(nb)

    # 3. Wire Stream A (disease) & Stream B (technique) intersection + top Methods/Results hits
    ab_overlap = set(discovery.stream_a_block_ids) & set(discovery.stream_b_block_ids)
    for bid in list(ab_overlap)[:10] + discovery.stream_b_block_ids[:6]:
        idx = block_index.get(bid)
        if idx is not None:
            selected_indices.add(idx)

    # 4. SQLite FTS5 BM25 lexical search
    fts_terms = (
        scope.include_cancers[:6]
        + scope.target_techniques[:6]
        + ["cohort", "patients", "somatic", "mutation", "sequencing", "supplementary", "availability", "accession"]
    )
    fts_q = _safe_fts_query(fts_terms)
    if fts_q:
        try:
            rows = db.conn.execute(
                "SELECT block_id FROM doc_blocks_fts "
                "WHERE paper_id = ? AND doc_blocks_fts MATCH ? "
                "ORDER BY bm25(doc_blocks_fts) LIMIT 15",
                (docir.paper_id, fts_q),
            ).fetchall()
            for r in rows:
                idx = block_index.get(r["block_id"])
                if idx is not None:
                    selected_indices.add(idx)
        except Exception:
            pass

    # 5. Enforce char budget strictly by section priority (Data Avail & Supp never dropped first)
    priority_order = {1: 0, 4: 1, 2: 2, 3: 3, 5: 4}
    ranked_indices = sorted(
        selected_indices,
        key=lambda i: (priority_order.get(docir.blocks[i].section_priority, 5), i),
    )

    kept_indices: list[int] = []
    dropped = 0
    total_chars = 0
    for idx in ranked_indices:
        b = docir.blocks[idx]
        # Never drop Priority 1 (Data Availability / Indexed Accessions)
        if b.section_priority != 1 and total_chars + len(b.text) > max_chars and kept_indices:
            dropped += 1
            continue
        kept_indices.append(idx)
        total_chars += len(b.text)

    # 6. Restore reading order and merge consecutive blocks in the same section
    kept_indices.sort()
    evidence_items: list[EvidenceItem] = []
    for idx in kept_indices:
        b: DocBlock = docir.blocks[idx]
        links = [lk.url for lk in b.links]
        if (
            evidence_items
            and evidence_items[-1].section == b.section
            and evidence_items[-1].source_type == b.source_type
            and len(evidence_items[-1].text) + len(b.text) < 3000
        ):
            prev = evidence_items[-1]
            prev.block_ids.append(b.block_id)
            prev.text = f"{prev.text}\n{b.text}"
            prev.links = list(dict.fromkeys(prev.links + links))
        else:
            evidence_items.append(
                EvidenceItem(
                    evidence_id=f"E{len(evidence_items) + 1:03d}",
                    block_ids=[b.block_id],
                    section=b.section,
                    section_priority=b.section_priority,
                    page=b.page,
                    source_type=b.source_type,
                    text=b.text,
                    links=links,
                )
            )

    return CompiledEvidencePackage(
        items=evidence_items,
        blocks_total=len(docir.blocks),
        blocks_candidate=len(selected_indices),
        blocks_included=len(kept_indices),
        blocks_dropped_budget=dropped,
        total_chars=total_chars,
    )

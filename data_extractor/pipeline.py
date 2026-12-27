from __future__ import annotations
import asyncio
import json
import os
import re
import traceback
import httpx
import pandas as pd
import yaml

from data_extractor.schemas import PaperMetadata, ResearchScope
from data_extractor.storage.db import StateDB
from data_extractor.storage.exporter import export_results
from data_extractor.ingestion.resolver import resolve_paper
from data_extractor.ingestion.fetcher import acquire_docir
from data_extractor.doc_intelligence.supp_inspector import download_and_inspect_supplements
from data_extractor.retrieval.discovery import run_three_stream_discovery
from data_extractor.retrieval.evidence_compiler import compile_evidence_package
from data_extractor.analyst.gemini_analyst import get_gemini_client, analyze_paper_evidence
from data_extractor.verification.repo_verifier import verify_paper_datasets


def load_scope(config_path: str = "data_extractor/config.yaml") -> ResearchScope:
    with open(config_path) as f:
        return ResearchScope(**yaml.safe_load(f))


def load_inputs_from_csv(csv_path: str, column: str = "doi") -> list[str]:
    df = pd.read_csv(csv_path)
    if column not in df.columns:
        raise ValueError(f"Column '{column}' not found in {csv_path}. Available: {list(df.columns)}")
    return [str(x).strip() for x in df[column].dropna().tolist() if str(x).strip()]


def _paper_artifact_dir(paper_id: str, cache_dir: str = "data_extractor/cache") -> str:
    safe = re.sub(r"[^a-zA-Z0-9_.-]", "_", paper_id)[:80]
    path = os.path.join(cache_dir, "artifacts", safe)
    os.makedirs(path, exist_ok=True)
    return path


def _unpack_compiled_evidence(compiled):
    if isinstance(compiled, list):
        return compiled, {}
    if isinstance(compiled, tuple):
        return (compiled[0] if compiled else []), (compiled[1] if len(compiled) > 1 else {})
    for attr in ("items", "evidence_items", "evidence", "windows"):
        val = getattr(compiled, attr, None)
        if isinstance(val, list):
            stats = {k: v for k, v in compiled.model_dump().items() if k != attr} if hasattr(compiled, "model_dump") else {}
            return val, stats
    raise TypeError(f"Unexpected return type from compile_evidence_package: {type(compiled)}")


async def _process_one(
    item: str,
    scope: ResearchScope,
    db: StateDB,
    gemini_client,
    http_client: httpx.AsyncClient,
    jsonl_path: str,
    model: str,
    force: bool,
    sem: asyncio.Semaphore,
) -> dict:
    async with sem:
        meta: PaperMetadata | None = None
        try:
            meta = await resolve_paper(item, contact_email=scope.contact_email, client=http_client)
            if not force and db.is_completed(meta.paper_id):
                print(f"[SKIP] Already completed: {meta.paper_id}")
                return {"paper_id": meta.paper_id, "status": "SKIPPED"}

            art_dir = _paper_artifact_dir(meta.paper_id)
            db.upsert_paper_metadata(meta, status="METADATA_RESOLVED")

            # Stage 2: Full-text acquisition + DocIR
            docir = await acquire_docir(meta, client=http_client)
            with open(os.path.join(art_dir, "docir.json"), "w", encoding="utf-8") as f:
                f.write(docir.model_dump_json(indent=2))
            db.upsert_paper_metadata(docir.metadata, status="DOCIR_BUILT")
            db.index_docir(docir)

            # Stage 2.5: Supplementary download, magic-byte validation & sheet inspection
            supp_inspections = await download_and_inspect_supplements(docir, art_dir, http_client)
            db.save_supp_inspections(docir.paper_id, supp_inspections)

            # Stage 3: 3-stream discovery + FTS5 evidence compilation
            discovery = run_three_stream_discovery(docir, scope)
            compiled = compile_evidence_package(docir, discovery, scope, db)
            evidence, compile_stats = _unpack_compiled_evidence(compiled)
            with open(os.path.join(art_dir, "evidence.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {"stats": compile_stats, "items": [e.model_dump() for e in evidence]},
                    f,
                    indent=2,
                )
            db.upsert_paper_metadata(docir.metadata, status="EVIDENCE_COMPILED")

            # Stage 4: Quote-first Gemini analysis (grounded in actual supp inspection)
            analysis = await asyncio.to_thread(
                analyze_paper_evidence,
                gemini_client,
                docir,
                scope,
                discovery,
                evidence,
                model,
                art_dir,
                supp_inspections,
            )
            db.upsert_paper_metadata(docir.metadata, status="LLM_ANALYZED")

            # Stage 5: Independent repository verification (updates verified access levels)
            verifications = await verify_paper_datasets(docir.metadata, analysis, http_client, supp_inspections)
            db.save_verifications(docir.paper_id, verifications)
            db.save_analysis(docir.paper_id, analysis)

            record = {
                "paper_id": docir.paper_id,
                "title": docir.metadata.title,
                "fetch_source": docir.metadata.fetch_source,
                "decision": analysis.decision,
                "cohorts": [c.model_dump() for c in analysis.cohorts],
                "verifications": [v.model_dump() for v in verifications],
                "supp_inspections": [s.model_dump() for s in supp_inspections],
            }
            with open(jsonl_path, "a", encoding="utf-8") as jf:
                jf.write(json.dumps(record) + "\n")

            parsed_cnt = sum(1 for s in supp_inspections if s.download_status == "FILE_PARSED")
            mut_cnt = sum(1 for s in supp_inspections if s.table_classification in ("PATIENT_LEVEL_SOMATIC_MUTATION_TABLE", "SAMPLE_LEVEL_VARIANT_TABLE"))
            v_ok = sum(1 for v in verifications if v.verification_status in ("VERIFIED_MATCH", "OPEN_SUPP_VERIFIED", "CONTROLLED_TRE_CONFIRMED"))
            tag = "[COMPLETED]" if docir.metadata.fetch_source not in ("abstract_only", "failed") else "[PARTIAL_ABSTRACT]"
            print(
                f"{tag} {docir.paper_id} | {docir.metadata.fetch_source} | {analysis.decision} | "
                f"supp_parsed={parsed_cnt} (mut_tables={mut_cnt}) | verified={v_ok}/{len(verifications)}"
            )
            return record

        except Exception as e:
            pid = meta.paper_id if meta else item
            err_msg = f"{type(e).__name__}: {e}"
            if meta:
                db.upsert_paper_metadata(meta, status="FAILED")
                db.conn.execute(
                    "UPDATE papers SET decision = 'FAILED', decision_reason = ? WHERE paper_id = ?",
                    (err_msg[:500], meta.paper_id),
                )
                db.conn.commit()
            print(f"[FAILED] {pid} -> {err_msg}")
            traceback.print_exc(limit=2)
            return {"paper_id": pid, "status": "FAILED", "error": err_msg}


async def run_pipeline(
    inputs: list[str],
    config_path: str = "data_extractor/config.yaml",
    db_path: str = "data_extractor/cache/extractor.db",
    out_dir: str = "data_extractor/output",
    model: str = "gemini-3.5-flash-lite",
    concurrency: int = 2,
    force: bool = False,
) -> dict[str, str]:
    scope = load_scope(config_path)
    db = StateDB(db_path=db_path)
    gemini_client = get_gemini_client()
    os.makedirs(out_dir, exist_ok=True)
    jsonl_path = os.path.join(out_dir, f"{scope.project_name}_results.jsonl")

    sem = asyncio.Semaphore(concurrency)
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as http_client:
        tasks = [
            _process_one(
                item=inp,
                scope=scope,
                db=db,
                gemini_client=gemini_client,
                http_client=http_client,
                jsonl_path=jsonl_path,
                model=model,
                force=force,
                sem=sem,
            )
            for inp in inputs
        ]
        await asyncio.gather(*tasks)

    exports = export_results(db, out_dir=out_dir, prefix=scope.project_name)
    db.close()

    print("\n=== EXPORT COMPLETE ===")
    for k, v in exports.items():
        print(f"  {k}: {v}")
    return exports

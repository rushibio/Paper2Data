from __future__ import annotations
import os
import pandas as pd
from data_extractor.storage.db import StateDB

FETCH_STATUS_MAP = {
    "local_pdf": ("LOCAL_PDF_PARSED", "Full text parsed from uploaded PDF"),
    "europepmc_xml": ("FULLTEXT_XML", "Full text parsed (Europe PMC XML)"),
    "pmc_bioc_xml": ("FULLTEXT_XML", "Full text parsed (PMC BioC XML)"),
    "oa_pdf": ("FULLTEXT_PDF", "Full text parsed (Open-Access PDF)"),
    "abstract_only": ("PAYWALLED_UPLOAD_PDF", "Paywall restriction — upload local PDF to extract full text"),
    "failed": ("UNFETCHABLE_UPLOAD_PDF", "Unable to download — verify DOI or upload local PDF"),
    "UNRESOLVED": ("UNFETCHABLE_UPLOAD_PDF", "Identifier unresolved — verify DOI or upload local PDF"),
}


def _enrich_fetch_labels(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty or "fetch_source" not in df.columns:
        return df
    mapped = df["fetch_source"].map(lambda s: FETCH_STATUS_MAP.get(str(s), ("OTHER", str(s))))
    df.insert(df.columns.get_loc("fetch_source") + 1, "acquisition_status", [m[0] for m in mapped])
    df.insert(df.columns.get_loc("acquisition_status") + 1, "action_note", [m[1] for m in mapped])
    return df


def _uniq_join(series: pd.Series, sep: str = "; ") -> str:
    vals = []
    for x in series.dropna().tolist():
        s = str(x).strip()
        if s and s.upper() != "NOT_AVAILABLE" and s not in vals:
            vals.append(s)
    return sep.join(vals) if vals else "NONE"


def _first_non_null(series: pd.Series):
    for x in series.dropna().tolist():
        if str(x).strip() != "":
            return x
    return None


def _build_paper_summary(
    df_papers: pd.DataFrame,
    df_cohorts: pd.DataFrame,
    df_verif: pd.DataFrame,
    df_supp: pd.DataFrame,
) -> pd.DataFrame:
    """Build a clean 1-row-per-DOI executive report showing what is present vs. absent."""
    rows = []
    for _, p in df_papers.iterrows():
        pid = p["paper_id"]
        c_sub = df_cohorts[df_cohorts["paper_id"] == pid] if not df_cohorts.empty else pd.DataFrame()
        v_sub = df_verif[df_verif["paper_id"] == pid] if not df_verif.empty else pd.DataFrame()
        s_sub = df_supp[df_supp["paper_id"] == pid] if not df_supp.empty else pd.DataFrame()

        # Supplementary presence/absence breakdown
        s_parsed = s_sub[s_sub["download_status"] == "FILE_PARSED"] if not s_sub.empty else pd.DataFrame()
        s_failed = s_sub[~s_sub["download_status"].isin(["FILE_PARSED", "FILE_DOWNLOADED"])] if not s_sub.empty else pd.DataFrame()
        n_files_parsed = int(s_parsed["filename"].nunique()) if not s_parsed.empty else 0
        n_sheets_parsed = int(len(s_parsed))
        n_files_skipped = int(s_failed["filename"].nunique()) if not s_failed.empty else 0

        mut_sheets = s_parsed[s_parsed["table_classification"].isin([
            "PATIENT_LEVEL_SOMATIC_MUTATION_TABLE", "SAMPLE_LEVEL_VARIANT_TABLE"
        ])] if not s_parsed.empty else pd.DataFrame()
        clin_sheets = s_parsed[s_parsed["table_classification"].isin([
            "CLINICAL_CHARACTERISTICS_TABLE", "SAMPLE_METADATA_TABLE"
        ])] if not s_parsed.empty else pd.DataFrame()
        gene_sum_sheets = s_parsed[s_parsed["table_classification"] == "GENE_LEVEL_MUTATION_SUMMARY"] if not s_parsed.empty else pd.DataFrame()
        expr_sheets = s_parsed[s_parsed["table_classification"] == "EXPRESSION_MATRIX"] if not s_parsed.empty else pd.DataFrame()

        mut_locations = "; ".join(
            f"{r['filename']} [{r['sheet_name']}] ({r['row_count']} rows)"
            for _, r in mut_sheets.iterrows()
        ) if not mut_sheets.empty else "NONE"
        clin_locations = "; ".join(
            f"{r['filename']} [{r['sheet_name']}] ({r['row_count']} rows)"
            for _, r in clin_sheets.iterrows()
        ) if not clin_sheets.empty else "NONE"

        # Repositories & access summary
        open_repos, controlled_repos = [], []
        if not v_sub.empty:
            for _, vr in v_sub.iterrows():
                acc = str(vr.get("accession_or_filename") or "").strip()
                repo = str(vr.get("repository") or "").strip()
                vst = str(vr.get("verification_status") or "").strip()
                alvl = str(vr.get("verified_access_level") or "").strip()
                is_tre = vst == "CONTROLLED_TRE_CONFIRMED"
                if (not acc or acc == "NOT_AVAILABLE") and not is_tre:
                    continue
                label = f"{repo}:TRE ({vst})" if (is_tre and (not acc or acc == "NOT_AVAILABLE")) else f"{repo}:{acc} ({vst})"
                if alvl == "CONTROLLED" or vst == "CONTROLLED_TRE_CONFIRMED":
                    if label not in controlled_repos:
                        controlled_repos.append(label)
                elif repo not in ("PMC", "Supplementary File", "Publisher Supplementary Material"):
                    if label not in open_repos:
                        open_repos.append(label)

        if not controlled_repos and not c_sub.empty:
            tre_rows = c_sub[c_sub["resource_type"] == "CONTROLLED_RESEARCH_ENVIRONMENT"]
            for _, tr in tre_rows.iterrows():
                host = str(tr.get("repository_or_host") or "Controlled Research Environment").strip()
                lbl = f"{host}:TRE (CONTROLLED_RESEARCH_ENVIRONMENT)"
                if lbl not in controlled_repos:
                    controlled_repos.append(lbl)

        # Plain-English "what is missing" checklist
        missing = []
        if mut_sheets.empty:
            missing.append("No open patient/sample-level mutation table in supplements")
        if clin_sheets.empty:
            missing.append("No parsed clinical/sample metadata sheet")
        if not open_repos and not controlled_repos:
            missing.append("No repository accession verified")
        if n_files_skipped:
            skip_reasons = "; ".join(
                f"{r['filename']} ({r['failure_reason']})"
                for _, r in s_failed.drop_duplicates(subset=["filename"]).iterrows()
            )
            missing.append(f"Skipped/failed supp: {skip_reasons}")

        rows.append({
            "paper_id": pid,
            "title": p.get("title"),
            "year": p.get("year"),
            "decision": p.get("decision"),
            "acquisition_status": p.get("acquisition_status"),
            "cohort_names": _uniq_join(c_sub["cohort_name"]) if not c_sub.empty else "NONE",
            "country_or_region": _uniq_join(c_sub["country_or_region"]) if not c_sub.empty else "NOT_AVAILABLE",
            "assays_performed": _uniq_join(c_sub["assays_performed"]) if not c_sub.empty else "NOT_AVAILABLE",
            "patient_count": _first_non_null(c_sub["patient_count"]) if not c_sub.empty else None,
            "tumour_sample_count": _first_non_null(c_sub["tumour_sample_count"]) if not c_sub.empty else None,
            "normal_sample_count": _first_non_null(c_sub["normal_sample_count"]) if not c_sub.empty else None,
            "total_specimen_count": _first_non_null(c_sub["total_specimen_count"]) if not c_sub.empty else None,
            "supp_files_parsed": n_files_parsed,
            "supp_sheets_parsed": n_sheets_parsed,
            "supp_files_skipped": n_files_skipped,
            "open_mutation_table_present": "YES" if not mut_sheets.empty else "NO",
            "open_mutation_table_files": mut_locations,
            "clinical_table_present": "YES" if not clin_sheets.empty else "NO",
            "clinical_table_files": clin_locations,
            "gene_summary_table_present": "YES" if not gene_sum_sheets.empty else "NO",
            "expression_matrix_present": "YES" if not expr_sheets.empty else "NO",
            "open_repositories": "; ".join(open_repos) if open_repos else "NONE",
            "controlled_repos_or_tre": "; ".join(controlled_repos) if controlled_repos else "NONE",
            "what_is_missing_or_notes": " | ".join(missing) if missing else "Complete: open mutation + clinical tables & verified repos",
        })

    return pd.DataFrame(rows)


def export_results(
    db: StateDB,
    out_dir: str = "data_extractor/output",
    prefix: str = "DataExtractor",
) -> dict[str, str]:
    os.makedirs(out_dir, exist_ok=True)

    df_papers = _enrich_fetch_labels(
        pd.read_sql_query(
            """
            SELECT paper_id, doi, pmid, pmcid, title, year, journal,
                   fetch_source, status, decision, decision_reason, updated_at
            FROM papers ORDER BY updated_at DESC
            """,
            db.conn,
        )
    )

    df_cohorts = _enrich_fetch_labels(
        pd.read_sql_query(
            """
            SELECT
                p.paper_id, p.title, p.year, p.decision, p.fetch_source,
                c.cohort_name, c.country_or_region,
                c.sample_size_n, c.sample_size_unit, c.patient_count,
                c.tumour_sample_count, c.normal_sample_count, c.sequencing_sample_count,
                c.total_specimen_count, c.cancer_subtypes, c.cohort_origin, c.assays_performed,
                c.patient_level_mutation_data, c.patient_level_mutation_basis,
                c.resource_type, c.repository_or_host, c.accession_or_filename, c.url, c.access_level,
                v.verification_status, v.verified_access_level, v.linked_to_paper,
                v.http_status, v.notes AS verification_notes
            FROM cohorts_datasets c
            JOIN papers p ON p.paper_id = c.paper_id
            LEFT JOIN dataset_verifications v
                ON v.paper_id = c.paper_id
               AND v.cohort_name = c.cohort_name
               AND (v.accession_or_filename = c.accession_or_filename OR v.url = c.url)
            ORDER BY p.decision, p.paper_id, c.id
            """,
            db.conn,
        )
    )

    df_audit = pd.read_sql_query(
        """
        SELECT p.paper_id, p.title, p.decision,
               e.cohort_name, e.supporting_evidence_ids, e.evidence_quote
        FROM evidence_audit e JOIN papers p ON p.paper_id = e.paper_id
        ORDER BY p.paper_id, e.id
        """,
        db.conn,
    )

    df_verif = pd.read_sql_query(
        """
        SELECT paper_id, cohort_name, repository, accession_or_filename, url,
               verified_access_level, verification_status, http_status,
               linked_to_paper, repo_title, organism, assay_hint, notes
        FROM dataset_verifications ORDER BY paper_id, id
        """,
        db.conn,
    )

    df_supp = pd.read_sql_query(
        """
        SELECT paper_id, filename, sheet_name, sheet_state, row_count, download_status,
               http_status, content_type, content_length, content_disposition, magic_type,
               file_size_bytes, table_classification, classification_evidence,
               matched_id_columns, matched_mutation_columns, sample_headers, column_dtypes,
               exception_type, failure_reason, source_url, final_url, redirect_chain
        FROM supplementary_inspections ORDER BY paper_id, filename, id
        """,
        db.conn,
    )

    df_summary = _build_paper_summary(df_papers, df_cohorts, df_verif, df_supp)

    summary_csv = os.path.join(out_dir, f"{prefix}_Paper_Summary.csv")
    manifest_csv = os.path.join(out_dir, f"{prefix}_Paper_Manifest.csv")
    catalogue_csv = os.path.join(out_dir, f"{prefix}_Cohort_Dataset_Catalogue.csv")
    supp_csv = os.path.join(out_dir, f"{prefix}_Supplementary_Inspection.csv")
    excel_path = os.path.join(out_dir, f"{prefix}_Output.xlsx")

    df_summary.to_csv(summary_csv, index=False)
    df_papers.to_csv(manifest_csv, index=False)
    df_cohorts.to_csv(catalogue_csv, index=False)
    df_supp.to_csv(supp_csv, index=False)

    with pd.ExcelWriter(excel_path, engine="openpyxl") as writer:
        df_summary.to_excel(writer, sheet_name="1_Paper_Summary", index=False)
        df_papers.to_excel(writer, sheet_name="2_Paper_Manifest", index=False)
        df_cohorts.to_excel(writer, sheet_name="3_Cohort_Dataset_Catalogue", index=False)
        df_audit.to_excel(writer, sheet_name="4_Evidence_Audit_Log", index=False)
        df_verif.to_excel(writer, sheet_name="5_Repository_Verification", index=False)
        df_supp.to_excel(writer, sheet_name="6_Supplementary_Inspection", index=False)

    return {
        "summary_csv": summary_csv,
        "manifest_csv": manifest_csv,
        "catalogue_csv": catalogue_csv,
        "supp_csv": supp_csv,
        "excel": excel_path,
        "papers_count": str(len(df_papers)),
        "cohorts_count": str(len(df_cohorts)),
        "verifications_count": str(len(df_verif)),
        "supp_inspections_count": str(len(df_supp)),
    }

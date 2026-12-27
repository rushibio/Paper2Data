from __future__ import annotations
import json
import sqlite3
from data_extractor.schemas import DocIR, PaperAnalysis, PaperMetadata, SuppFileInspection


class StateDB:
    def __init__(self, db_path: str = "data_extractor/cache/extractor.db"):
        self.db_path = db_path
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self._init_tables()

    def _init_tables(self) -> None:
        cur = self.conn.cursor()
        cur.executescript(
            """
            CREATE TABLE IF NOT EXISTS papers (
                paper_id TEXT PRIMARY KEY,
                input_query TEXT, doi TEXT, pmid TEXT, pmcid TEXT,
                title TEXT, year INTEGER, journal TEXT, fetch_source TEXT,
                status TEXT, decision TEXT, decision_reason TEXT, raw_json TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS doc_blocks_fts USING fts5(
                paper_id UNINDEXED, block_id UNINDEXED, source_type UNINDEXED,
                section, section_priority UNINDEXED, page UNINDEXED, text, links_json UNINDEXED,
                tokenize='porter unicode61'
            );
            CREATE TABLE IF NOT EXISTS cohorts_datasets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                paper_id TEXT, cohort_name TEXT, country_or_region TEXT,
                sample_size_n INTEGER, sample_size_unit TEXT,
                patient_count INTEGER, tumour_sample_count INTEGER,
                normal_sample_count INTEGER, sequencing_sample_count INTEGER,
                total_specimen_count INTEGER,
                cancer_subtypes TEXT, cohort_origin TEXT, assays_performed TEXT,
                patient_level_mutation_data TEXT, patient_level_mutation_basis TEXT,
                resource_type TEXT, repository_or_host TEXT,
                accession_or_filename TEXT, url TEXT, access_level TEXT,
                FOREIGN KEY(paper_id) REFERENCES papers(paper_id)
            );
            CREATE TABLE IF NOT EXISTS evidence_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                paper_id TEXT, cohort_name TEXT, supporting_evidence_ids TEXT, evidence_quote TEXT,
                FOREIGN KEY(paper_id) REFERENCES papers(paper_id)
            );
            CREATE TABLE IF NOT EXISTS dataset_verifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                paper_id TEXT, cohort_name TEXT, accession_or_filename TEXT, url TEXT,
                repository TEXT, verified_access_level TEXT, verification_status TEXT,
                http_status INTEGER, repo_title TEXT, organism TEXT, assay_hint TEXT,
                linked_to_paper INTEGER, notes TEXT,
                FOREIGN KEY(paper_id) REFERENCES papers(paper_id)
            );
            CREATE TABLE IF NOT EXISTS supplementary_inspections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                paper_id TEXT, filename TEXT, source_url TEXT, final_url TEXT,
                redirect_chain TEXT, download_status TEXT, http_status INTEGER,
                content_type TEXT, content_length INTEGER, content_disposition TEXT,
                magic_type TEXT, file_size_bytes INTEGER, saved_path TEXT,
                sheet_name TEXT, sheet_state TEXT, row_count INTEGER,
                table_classification TEXT, classification_evidence TEXT,
                matched_id_columns TEXT, matched_mutation_columns TEXT,
                matched_summary_columns TEXT, sample_headers TEXT, column_dtypes TEXT,
                representative_rows TEXT, exception_type TEXT, failure_reason TEXT,
                FOREIGN KEY(paper_id) REFERENCES papers(paper_id)
            );
            """
        )
        self._migrate_tables()
        self.conn.commit()

    def _migrate_tables(self) -> None:
        migrations = {
            "cohorts_datasets": [
                ("sample_size_unit", "TEXT"),
                ("patient_count", "INTEGER"),
                ("tumour_sample_count", "INTEGER"),
                ("normal_sample_count", "INTEGER"),
                ("sequencing_sample_count", "INTEGER"),
                ("total_specimen_count", "INTEGER"),
                ("patient_level_mutation_basis", "TEXT"),
            ],
            "dataset_verifications": [
                ("verified_access_level", "TEXT"),
                ("organism", "TEXT"),
                ("assay_hint", "TEXT"),
            ],
            "supplementary_inspections": [
                ("redirect_chain", "TEXT"),
                ("content_length", "INTEGER"),
                ("content_disposition", "TEXT"),
                ("sheet_state", "TEXT"),
                ("row_count", "INTEGER"),
                ("classification_evidence", "TEXT"),
                ("column_dtypes", "TEXT"),
                ("exception_type", "TEXT"),
            ],
        }
        for table, cols in migrations.items():
            existing = {
                row["name"]
                for row in self.conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            for col_name, col_type in cols:
                if col_name not in existing:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_type}")

    def is_completed(self, paper_id: str) -> bool:
        row = self.conn.execute("SELECT status FROM papers WHERE paper_id = ?", (paper_id,)).fetchone()
        return bool(row and row["status"] == "COMPLETED")

    def upsert_paper_metadata(self, meta: PaperMetadata, status: str) -> None:
        self.conn.execute(
            """
            INSERT INTO papers (paper_id, input_query, doi, pmid, pmcid, title, year, journal, fetch_source, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(paper_id) DO UPDATE SET
                doi=excluded.doi, pmid=excluded.pmid, pmcid=excluded.pmcid,
                title=excluded.title, year=excluded.year, journal=excluded.journal,
                fetch_source=excluded.fetch_source, status=excluded.status,
                updated_at=CURRENT_TIMESTAMP
            """,
            (meta.paper_id, meta.input_query, meta.doi, meta.pmid, meta.pmcid,
             meta.title, meta.year, meta.journal, meta.fetch_source, status),
        )
        self.conn.commit()

    def index_docir(self, docir: DocIR) -> None:
        self.conn.execute("DELETE FROM doc_blocks_fts WHERE paper_id = ?", (docir.paper_id,))
        rows = [
            (docir.paper_id, b.block_id, b.source_type, b.section, b.section_priority,
             b.page if b.page is not None else -1, b.text, json.dumps([lk.model_dump() for lk in b.links]))
            for b in docir.blocks
        ]
        self.conn.executemany(
            "INSERT INTO doc_blocks_fts (paper_id, block_id, source_type, section, section_priority, page, text, links_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        self.conn.commit()

    def save_supp_inspections(self, paper_id: str, inspections: list[SuppFileInspection]) -> None:
        self.conn.execute("DELETE FROM supplementary_inspections WHERE paper_id = ?", (paper_id,))
        for s in inspections:
            self.conn.execute(
                """
                INSERT INTO supplementary_inspections (
                    paper_id, filename, source_url, final_url, redirect_chain,
                    download_status, http_status, content_type, content_length, content_disposition,
                    magic_type, file_size_bytes, saved_path, sheet_name, sheet_state, row_count,
                    table_classification, classification_evidence, matched_id_columns,
                    matched_mutation_columns, matched_summary_columns, sample_headers,
                    column_dtypes, representative_rows, exception_type, failure_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    s.paper_id, s.filename, s.source_url, s.final_url, " -> ".join(s.redirect_chain),
                    s.download_status, s.http_status, s.content_type, s.content_length, s.content_disposition,
                    s.magic_type, s.file_size_bytes, s.saved_path, s.sheet_name, s.sheet_state, s.row_count,
                    s.table_classification, s.classification_evidence, "; ".join(s.matched_id_columns),
                    "; ".join(s.matched_mutation_columns), "; ".join(s.matched_summary_columns),
                    "; ".join(s.sample_headers), "; ".join(s.column_dtypes),
                    " || ".join(s.representative_rows), s.exception_type, s.failure_reason,
                ),
            )
        self.conn.commit()

    def save_verifications(self, paper_id: str, verifications: list) -> None:
        self.conn.execute("DELETE FROM dataset_verifications WHERE paper_id = ?", (paper_id,))
        for v in verifications:
            self.conn.execute(
                """
                INSERT INTO dataset_verifications (
                    paper_id, cohort_name, accession_or_filename, url, repository,
                    verified_access_level, verification_status, http_status,
                    repo_title, organism, assay_hint, linked_to_paper, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (v.paper_id, v.cohort_name, v.accession_or_filename, v.url, v.repository,
                 v.verified_access_level, v.verification_status, v.http_status,
                 v.repo_title, v.organism, v.assay_hint, 1 if v.linked_to_paper else 0, v.notes),
            )
        self.conn.commit()

    def save_analysis(self, paper_id: str, analysis: PaperAnalysis) -> None:
        self.conn.execute("DELETE FROM cohorts_datasets WHERE paper_id = ?", (paper_id,))
        self.conn.execute("DELETE FROM evidence_audit WHERE paper_id = ?", (paper_id,))
        for cohort in analysis.cohorts:
            for ds in (cohort.datasets or [None]):
                self.conn.execute(
                    """
                    INSERT INTO cohorts_datasets (
                        paper_id, cohort_name, country_or_region,
                        sample_size_n, sample_size_unit, patient_count,
                        tumour_sample_count, normal_sample_count, sequencing_sample_count,
                        total_specimen_count, cancer_subtypes, cohort_origin, assays_performed,
                        patient_level_mutation_data, patient_level_mutation_basis,
                        resource_type, repository_or_host, accession_or_filename, url, access_level
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        paper_id, cohort.cohort_name, cohort.country_or_region,
                        cohort.sample_size_n, cohort.sample_size_unit, cohort.patient_count,
                        cohort.tumour_sample_count, cohort.normal_sample_count, cohort.sequencing_sample_count,
                        cohort.total_specimen_count, "; ".join(cohort.cancer_subtypes), cohort.cohort_origin,
                        "; ".join(cohort.assays_performed), cohort.patient_level_mutation_data,
                        cohort.patient_level_mutation_basis,
                        ds.resource_type if ds else "NOT_AVAILABLE",
                        ds.repository_or_host if ds else "NOT_AVAILABLE",
                        ds.accession_or_filename if ds else "NOT_AVAILABLE",
                        ds.url if ds else "NOT_AVAILABLE",
                        ds.access_level if ds else "UNKNOWN",
                    ),
                )
            self.conn.execute(
                "INSERT INTO evidence_audit (paper_id, cohort_name, supporting_evidence_ids, evidence_quote) VALUES (?, ?, ?, ?)",
                (paper_id, cohort.cohort_name, ", ".join(cohort.supporting_evidence_ids), cohort.evidence_quote),
            )
        self.conn.execute(
            "UPDATE papers SET status = 'COMPLETED', decision = ?, decision_reason = ?, raw_json = ?, updated_at = CURRENT_TIMESTAMP WHERE paper_id = ?",
            (analysis.decision, analysis.decision_reason, analysis.model_dump_json(), paper_id),
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

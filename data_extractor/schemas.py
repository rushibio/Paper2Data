from __future__ import annotations
from typing import Literal, Optional
from pydantic import BaseModel, Field


class ResearchScope(BaseModel):
    project_name: str = "genomic_discovery"
    contact_email: str = "researcher@example.com"
    include_cancers: list[str]
    exclude_cancers: list[str] = []
    target_techniques: list[str] = ["WGS", "WES", "WXS", "TGS"]
    target_countries: list[str] = []
    exclude_sample_types: list[str] = ["cell line", "organoid", "PDX", "mouse", "review"]


class LinkItem(BaseModel):
    anchor: str = ""
    url: str
    link_class: Literal[
        "SUPPLEMENTARY_FILE",
        "OPEN_PORTAL",
        "CONTROLLED_REPO",
        "PUBLIC_RAW_REPO",
        "UNKNOWN_DATA_URL",
    ]


class DocBlock(BaseModel):
    block_id: str
    source_type: Literal["main_paper", "supplementary", "reference"] = "main_paper"
    section: str = "Unknown"
    section_priority: int = 5
    page: Optional[int] = None
    text: str
    links: list[LinkItem] = []


class PaperMetadata(BaseModel):
    paper_id: str
    input_query: str
    doi: Optional[str] = None
    pmid: Optional[str] = None
    pmcid: Optional[str] = None
    title: Optional[str] = None
    year: Optional[int] = None
    journal: Optional[str] = None
    abstract: Optional[str] = None
    publisher_url: Optional[str] = None
    oa_pdf_urls: list[str] = []
    fetch_source: str = "UNRESOLVED"

    @property
    def oa_pdf_url(self) -> Optional[str]:
        return self.oa_pdf_urls[0] if self.oa_pdf_urls else None

    @oa_pdf_url.setter
    def oa_pdf_url(self, value: Optional[str]) -> None:
        if value and value not in self.oa_pdf_urls:
            self.oa_pdf_urls.insert(0, value)


class DocIR(BaseModel):
    paper_id: str
    metadata: PaperMetadata
    blocks: list[DocBlock] = []
    reference_blocks: list[DocBlock] = []
    supplementary_links: list[LinkItem] = []


class SuppFileInspection(BaseModel):
    paper_id: str
    filename: str
    source_url: str
    final_url: str = ""
    redirect_chain: list[str] = []
    download_status: Literal[
        "FILE_PARSED",
        "FILE_DOWNLOADED",
        "HTML_LANDING_PAGE",
        "ACCESS_RESTRICTED",
        "AUTHENTICATION_REQUIRED",
        "RATE_LIMITED",
        "HTTP_ERROR",
        "NETWORK_ERROR",
        "TIMEOUT",
        "INVALID_FILE",
    ]
    http_status: Optional[int] = None
    content_type: str = ""
    content_length: Optional[int] = None
    content_disposition: str = ""
    magic_type: str = ""
    file_size_bytes: int = 0
    saved_path: str = ""
    sheet_name: str = ""
    sheet_state: str = ""
    row_count: int = 0
    table_classification: Literal[
        "PATIENT_LEVEL_SOMATIC_MUTATION_TABLE",
        "SAMPLE_LEVEL_VARIANT_TABLE",
        "GENE_LEVEL_MUTATION_SUMMARY",
        "CLINICAL_CHARACTERISTICS_TABLE",
        "SAMPLE_METADATA_TABLE",
        "EXPRESSION_MATRIX",
        "SUPPLEMENTARY_NARRATIVE_TABLE",
        "OTHER_TABLE",
        "NOT_TABULAR",
    ] = "NOT_TABULAR"
    classification_evidence: str = ""
    matched_id_columns: list[str] = []
    matched_mutation_columns: list[str] = []
    matched_summary_columns: list[str] = []
    sample_headers: list[str] = []
    column_dtypes: list[str] = []
    representative_rows: list[str] = []
    exception_type: str = ""
    failure_reason: str = ""


class DatasetRef(BaseModel):
    resource_type: Literal[
        "OPEN_SUPP_TABLE",
        "PUBLIC_PORTAL",
        "CONTROLLED_REPO",
        "CONTROLLED_RESEARCH_ENVIRONMENT",
        "PUBLIC_RAW_REPO",
        "NOT_AVAILABLE",
    ]
    repository_or_host: str = "NOT_AVAILABLE"
    accession_or_filename: str = "NOT_AVAILABLE"
    url: str = "NOT_AVAILABLE"
    access_level: Literal["OPEN", "CONTROLLED", "UNKNOWN"] = "UNKNOWN"


class CohortEntry(BaseModel):
    cohort_name: str = "Main Cohort"
    country_or_region: str = "NOT_AVAILABLE"
    sample_size_n: Optional[int] = None
    sample_size_unit: Literal[
        "PATIENTS",
        "TUMOUR_SAMPLES",
        "NORMAL_SAMPLES",
        "SEQUENCING_SAMPLES",
        "TOTAL_SPECIMENS",
        "MIXED_OR_UNCLEAR",
        "NOT_AVAILABLE",
    ] = "NOT_AVAILABLE"
    patient_count: Optional[int] = None
    tumour_sample_count: Optional[int] = None
    normal_sample_count: Optional[int] = None
    sequencing_sample_count: Optional[int] = None
    total_specimen_count: Optional[int] = None
    cancer_subtypes: list[str] = []
    cohort_origin: Literal["NEW_COHORT", "REUSED_PUBLIC", "BOTH", "UNCLEAR"] = "UNCLEAR"
    assays_performed: list[str] = []
    patient_level_mutation_data: Literal["YES", "NO", "UNCLEAR"] = "UNCLEAR"
    patient_level_mutation_basis: str = Field(
        default="NOT_AVAILABLE",
        description="Cite exact inspected supplementary file/sheet or verbatim text justifying YES/NO/UNCLEAR.",
    )
    datasets: list[DatasetRef] = []
    supporting_evidence_ids: list[str] = []
    evidence_quote: str = Field(
        description="Exact verbatim sentence from the compiled evidence justifying this cohort."
    )


class PaperAnalysis(BaseModel):
    decision: Literal["KEEP", "REVIEW_PARTIAL", "REJECT", "INSUFFICIENT_EVIDENCE"]
    decision_reason: str
    cohorts: list[CohortEntry] = []

# Paper2Data - Genomic Literature Data Extractor

[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/rushibio/Paper2Data/blob/main/DataExtractor_Colab.ipynb)

A vectorless, evidence-backed pipeline for extracting genomic cohorts, non-conflated sample counts, verified repository accessions, and patient- or sample-level somatic mutation tables from biomedical literature.

## Quick Start (Google Colab)
1. Click **Open in Colab** above.
2. Add `GEMINI_API_KEY` to **Colab Secrets** (key icon in the left sidebar) and enable notebook access.
3. Run the setup cell to clone the repository and install dependencies, then launch `launch_colab_ui()`.

## Repository Layout
- `DataExtractor_Colab.ipynb` - 2-cell Colab launcher.
- `requirements.txt` - Python dependencies (including `pydantic`, `httpx`, `openpyxl`, `pymupdf`, `google-genai`, `ipywidgets`, `nest-asyncio`).
- `data_extractor/pipeline.py` - End-to-end extraction, verification, and export runner.
- `data_extractor/ingestion/fetcher.py` - Multi-source metadata and full-text acquisition with retry/cache fallbacks.
- `data_extractor/doc_intelligence/supp_inspector.py` - NCBI `pmc-oa-opendata` S3 supplementary acquisition, archive unpacking, and table classification.
- `data_extractor/storage/db.py` - SQLite state store with automatic schema migration.
- `data_extractor/storage/exporter.py` - CSV and 6-sheet Excel workbook exporter (`1_Paper_Summary` first).
- `data_extractor/ui/colab_app.py` - Interactive Colab widget UI and export download buttons.

## Outputs
- `Paper_Summary.csv` - 1 row per paper (presence/absence of mutation tables, clinical sheets, repositories, and skip reasons).
- `Paper_Manifest.csv` & `Cohort_Dataset_Catalogue.csv` - Paper metadata and cohort-level records.
- `Supplementary_Inspection.csv` - Sheet-level audit log.
- `Output.xlsx` - 6-sheet workbook (`1_Paper_Summary` through `6_Supplementary_Inspection`).

## Notes & Scope
- No LangChain, LlamaIndex, or vector DBs (FAISS/Chroma).
- Controlled/TRE datasets (e.g., Genomics England, dbGaP, GSA-Human) remain flagged as restricted rather than fabricated as open downloads.

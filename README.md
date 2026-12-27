# Genomic Data Extractor

A Python-based tool for extracting genomic cohort, assay,
dataset and repository information from scientific literature.

## Project status

Development / experimental release.

## Main objectives

- DOI, PMID and PMCID-based paper discovery
- Supplementary file discovery and parsing
- Cohort and sample metadata extraction
- Genomic assay and dataset identification
- Repository accession detection
- Evidence-backed data extraction
- Structured Excel and CSV exports

## Repository structure

```text
genomic-data-extractor/
├── data_extractor/
├── requirements.txt
├── README.md
└── DataExtractor_Colab.ipynb
```

## Installation

```bash
git clone https://github.com/rushibio/genomic-data-extractor.git
cd genomic-data-extractor
pip install -r requirements.txt
```

## Important

This is an experimental research tool. Extracted information
and repository accessions should be checked against the
original publication and official repository records.

Do not commit API keys, access tokens, controlled-access
data, private patient data, local databases or downloaded
research datasets.

## Author

rushibio

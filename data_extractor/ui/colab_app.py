from __future__ import annotations
import asyncio
import os
import traceback
import yaml
import pandas as pd
import ipywidgets as widgets
from IPython.display import display, HTML, clear_output
from data_extractor.pipeline import run_pipeline, load_inputs_from_csv

CSS = """
<style>
.de-header {
    background: linear-gradient(135deg, #0f172a 0%, #1e3a5f 100%);
    color: #f8fafc; padding: 18px 22px; border-radius: 10px; margin-bottom: 14px;
    font-family: system-ui, -apple-system, sans-serif;
}
.de-header h2 { margin: 0 0 4px 0; font-size: 20px; font-weight: 700; }
.de-header p  { margin: 0; font-size: 13px; color: #cbd5e1; }
.de-cards { display: flex; gap: 12px; flex-wrap: wrap; margin: 12px 0; font-family: system-ui, sans-serif; }
.de-card {
    background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 8px;
    padding: 12px 16px; min-width: 130px; flex: 1;
}
.de-card .val { font-size: 22px; font-weight: 700; color: #0f172a; }
.de-card .lbl { font-size: 11px; text-transform: uppercase; letter-spacing: 0.04em; color: #64748b; }
.de-card.keep .val { color: #15803d; }
.de-card.warn .val { color: #b45309; }
.de-card.verif .val { color: #1d4ed8; }
.de-table-wrap { overflow-x: auto; border: 1px solid #e2e8f0; border-radius: 8px; margin-top: 10px; }
.de-table { border-collapse: collapse; width: 100%; font-family: system-ui, sans-serif; font-size: 12.5px; }
.de-table th { background: #f1f5f9; color: #334155; text-align: left; padding: 8px 10px; border-bottom: 1px solid #cbd5e1; }
.de-table td { padding: 7px 10px; border-bottom: 1px solid #f1f5f9; color: #1e293b; vertical-align: top; }
.de-badge { display: inline-block; padding: 2px 7px; border-radius: 999px; font-size: 11px; font-weight: 600; }
.b-keep { background: #dcfce7; color: #166534; }
.b-rev  { background: #fef3c7; color: #92400e; }
.b-rej  { background: #fee2e2; color: #991b1b; }
</style>
"""


def _badge(decision: str) -> str:
    d = str(decision or "")
    cls = "b-keep" if d == "KEEP" else ("b-rev" if "REVIEW" in d else "b-rej")
    return f'<span class="de-badge {cls}">{d}</span>'


def _render_summary_html(exports: dict[str, str]) -> str:
    df_m = pd.read_csv(exports["manifest_csv"])
    df_c = pd.read_csv(exports["catalogue_csv"])

    total = len(df_m)
    keeps = int((df_m["decision"] == "KEEP").sum()) if total else 0
    paywalled = int((df_m["acquisition_status"] == "PAYWALLED_UPLOAD_PDF").sum()) if "acquisition_status" in df_m else 0
    verified = int(df_c["verification_status"].isin(["VERIFIED_MATCH", "OPEN_SUPP_VERIFIED"]).sum()) if "verification_status" in df_c else 0

    cards = f"""
    <div class="de-cards">
      <div class="de-card"><div class="val">{total}</div><div class="lbl">Papers Screened</div></div>
      <div class="de-card keep"><div class="val">{keeps}</div><div class="lbl">Keep (Matched)</div></div>
      <div class="de-card warn"><div class="val">{paywalled}</div><div class="lbl">Paywalled (Upload PDF)</div></div>
      <div class="de-card verif"><div class="val">{verified}</div><div class="lbl">Verified Datasets</div></div>
    </div>
    """

    cols = [c for c in [
        "paper_id", "decision", "acquisition_status", "cohort_name",
        "country_or_region", "sample_size_n", "assays_performed",
        "repository_or_host", "accession_or_filename", "verification_status", "action_note"
    ] if c in df_c.columns]

    rows_html = []
    for _, r in df_c[cols].head(50).iterrows():
        cells = []
        for c in cols:
            val = "" if pd.isna(r[c]) else str(r[c])
            cells.append(f"<td>{_badge(val)}</td>" if c == "decision" else f"<td>{val[:110]}</td>")
        rows_html.append("<tr>" + "".join(cells) + "</tr>")

    header_html = "".join(f"<th>{c.replace('_', ' ').title()}</th>" for c in cols)
    table = f'<div class="de-table-wrap"><table class="de-table"><thead><tr>{header_html}</tr></thead><tbody>{"".join(rows_html)}</tbody></table></div>'
    return CSS + cards + table


def launch_colab_ui() -> None:
    import nest_asyncio
    nest_asyncio.apply()

    display(HTML(CSS + """
    <div class="de-header">
      <h2>Genomic Literature Data Extractor</h2>
      <p>Vectorless, evidence-backed genomic cohort & dataset discovery from DOIs, PMIDs, Titles, or uploaded PDFs.</p>
    </div>
    """))

    w_project = widgets.Text(value="crc_discovery", description="Project:", layout=widgets.Layout(width="48%"))
    w_email = widgets.Text(value="researcher@example.com", description="Email:", layout=widgets.Layout(width="48%"))

    w_disease = widgets.Text(
        value="colorectal cancer, CRC, colon cancer, rectal cancer, COAD, READ",
        description="Disease/Organ:",
        style={"description_width": "120px"},
        layout=widgets.Layout(width="97%"),
    )
    w_exclude_disease = widgets.Text(
        value="cholangiocarcinoma, CCA, biliary tract",
        description="Exclude Disease:",
        style={"description_width": "120px"},
        layout=widgets.Layout(width="97%"),
    )
    w_techniques = widgets.Text(
        value="WGS, whole-genome sequencing, WES, WXS, whole-exome sequencing, TGS, targeted sequencing",
        description="Techniques:",
        style={"description_width": "120px"},
        layout=widgets.Layout(width="97%"),
    )
    w_countries = widgets.Text(
        value="China, Japan, Singapore, Taiwan, Thailand, Hong Kong, Malaysia, South Korea, USA, MSK",
        description="Countries/Opt:",
        style={"description_width": "120px"},
        layout=widgets.Layout(width="97%"),
    )
    w_exclude_samples = widgets.Text(
        value="cell line, organoid, PDX, mouse, review, meta-analysis",
        description="Exclude Types:",
        style={"description_width": "120px"},
        layout=widgets.Layout(width="97%"),
    )

    w_papers = widgets.Textarea(
        value="",
        placeholder="Paste DOIs, PMIDs, PMCIDs, or Paper Titles (one per line)...",
        description="DOIs / Titles:",
        style={"description_width": "120px"},
        layout=widgets.Layout(width="97%", height="110px"),
    )

    w_upload = widgets.FileUpload(
        accept=".pdf,.csv",
        multiple=True,
        description="Upload PDF / CSV",
        layout=widgets.Layout(width="220px"),
    )
    w_force = widgets.Checkbox(value=False, description="Force re-run completed papers", indent=False)
    w_run = widgets.Button(description="Run Extraction", button_style="primary", icon="play", layout=widgets.Layout(width="180px"))

    out_log = widgets.Output()
    out_results = widgets.Output()

    def _save_uploads() -> list[str]:
        upload_dir = "data_extractor/uploads"
        os.makedirs(upload_dir, exist_ok=True)
        extra_inputs: list[str] = []
        uploaded = w_upload.value
        if not uploaded:
            return extra_inputs

        # Support both ipywidgets v7 (dict: {fname: {'content': ...}}) and v8 (tuple of objects/dicts)
        pairs = (
            [(k, v["content"]) for k, v in uploaded.items()]
            if isinstance(uploaded, dict)
            else [(f["name"] if isinstance(f, dict) else f.name, f["content"] if isinstance(f, dict) else f.content) for f in uploaded]
        )
        for fname, content in pairs:
            fpath = os.path.join(upload_dir, fname)
            with open(fpath, "wb") as f:
                f.write(bytes(content))
            if fname.lower().endswith(".pdf"):
                extra_inputs.append(fpath)
            elif fname.lower().endswith(".csv"):
                df_in = pd.read_csv(fpath)
                col = next((c for c in df_in.columns if c.lower() in ("doi", "pmid", "pmcid", "paper_id", "title")), df_in.columns[0])
                extra_inputs.extend(load_inputs_from_csv(fpath, column=col))
        return extra_inputs

    def _download_button(label: str, filepath: str) -> widgets.Button:
        btn = widgets.Button(description=label, button_style="success", icon="download", layout=widgets.Layout(width="220px"))
        def _dl(_):
            try:
                from google.colab import files
                files.download(filepath)
            except Exception:
                print(f"Saved at: {filepath}")
        btn.on_click(_dl)
        return btn

    def _on_click(_):
        w_run.disabled = True
        w_run.description = "Running..."
        with out_log:
            clear_output(wait=True)
            try:
                papers = [line.strip() for line in w_papers.value.splitlines() if line.strip()]
                papers.extend(_save_uploads())
                if not papers:
                    print("Please paste at least one DOI/PMID/Title or upload a PDF/CSV file.")
                    return

                proj = w_project.value.strip() or "genomic_discovery"
                cfg = {
                    "project_name": proj,
                    "contact_email": w_email.value.strip() or "researcher@example.com",
                    "include_cancers": [x.strip() for x in w_disease.value.split(",") if x.strip()],
                    "exclude_cancers": [x.strip() for x in w_exclude_disease.value.split(",") if x.strip()],
                    "target_techniques": [x.strip() for x in w_techniques.value.split(",") if x.strip()],
                    "target_countries": [x.strip() for x in w_countries.value.split(",") if x.strip()],
                    "exclude_sample_types": [x.strip() for x in w_exclude_samples.value.split(",") if x.strip()],
                }
                cfg_path = f"data_extractor/config_{proj}.yaml"
                with open(cfg_path, "w") as f:
                    yaml.safe_dump(cfg, f)

                print(f"Starting extraction on {len(papers)} paper(s)...")
                loop = asyncio.get_event_loop()
                exports = loop.run_until_complete(
                    run_pipeline(
                        inputs=papers,
                        config_path=cfg_path,
                        db_path=f"data_extractor/cache/{proj}.db",
                        out_dir="data_extractor/output",
                        concurrency=3,
                        force=w_force.value,
                    )
                )

                with out_results:
                    clear_output(wait=True)
                    display(HTML(_render_summary_html(exports)))
                    display(widgets.HBox([
                        _download_button("Download Paper Summary CSV", exports["summary_csv"]),
                        _download_button("Download Manifest CSV", exports["manifest_csv"]),
                        _download_button("Download Catalogue CSV", exports["catalogue_csv"]),
                        _download_button("Download Supp Inspection CSV", exports["supp_csv"]),
                        _download_button("Download 6-Sheet Excel", exports["excel"]),
                    ]))
            except Exception:
                print("ERROR during extraction:")
                traceback.print_exc()
            finally:
                w_run.disabled = False
                w_run.description = "Run Extraction"

    w_run.on_click(_on_click)

    display(widgets.VBox([
        widgets.HBox([w_project, w_email]),
        w_disease,
        w_exclude_disease,
        w_techniques,
        w_countries,
        w_exclude_samples,
        w_papers,
        widgets.HBox([w_upload, w_force, w_run]),
        out_log,
        out_results,
    ]))

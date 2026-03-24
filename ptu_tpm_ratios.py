"""
PTU-to-TPM Ratio Fetcher for Azure OpenAI / Foundry Models

Pulls the PTU-to-TPM throughput tables from Microsoft's official documentation,
parses them into structured data, and outputs JSON + CSV for reporting.

Usage:
    python ptu_tpm_ratios.py                  # Fetch live data, output JSON + CSV
    python ptu_tpm_ratios.py --format json     # JSON only to stdout
    python ptu_tpm_ratios.py --format csv      # CSV only to stdout
    python ptu_tpm_ratios.py --output-dir ./   # Write files to specific directory
    python ptu_tpm_ratios.py --fallback        # Use embedded fallback data (offline)
    python ptu_tpm_ratios.py --check-changed   # Exit 0 if data changed since last run

Requirements:
    pip install requests  (only standard library needed for --fallback mode)
"""

import argparse
import csv
import hashlib
import io
import json
import os
import re
import sys
from datetime import datetime, timezone
from typing import Any


# ── Source URLs ──────────────────────────────────────────────────────────────
DOCS_RAW_URL = (
    "https://raw.githubusercontent.com/MicrosoftDocs/azure-ai-docs/"
    "main/articles/foundry/openai/how-to/provisioned-throughput-onboarding.md"
)

DOCS_PAGE_URL = (
    "https://learn.microsoft.com/en-us/azure/foundry/openai/"
    "how-to/provisioned-throughput-onboarding"
)


# ── Embedded fallback data (updated 2026-03-24) ─────────────────────────────
# This is a snapshot of the docs data. The script will prefer live data but
# falls back here when offline or if parsing fails.
FALLBACK_DATA = {
    "source": "embedded_fallback",
    "snapshot_date": "2026-03-24",
    "docs_url": DOCS_PAGE_URL,
    "tables": {
        "latest_azure_openai_models": {
            "models": [
                "gpt-5.4", "gpt-5.3-codex", "gpt-5.2", "gpt-5.2-codex",
                "gpt-5.1", "gpt-5.1-codex", "gpt-5", "gpt-5-mini",
                "gpt-4.1", "gpt-4.1-mini", "gpt-4.1-nano", "o3", "o4-mini",
            ],
            "data": {
                "global_datazone_min_ptu":       [15, 15, 15, 15, 15, 15, 15, 15, 15, 15, 15, 15, 15],
                "global_datazone_scale_increment":[5,  5,  5,  5,  5,  5,  5,  5,  5,  5,  5,  5,  5],
                "regional_min_ptu":              [50, 50, 50, 50, 50, 50, 50, 25, 50, 25, 25, 50, 25],
                "regional_scale_increment":      [50, 50, 50, 50, 50, 50, 50, 25, 50, 25, 25, 50, 25],
                "input_tpm_per_ptu":             [2400, 3400, 3400, 3400, 4750, 4750, 4750, 23750, 3000, 14900, 59400, 3000, 5400],
            },
        },
        "previous_azure_openai_models": {
            "models": ["gpt-4o", "gpt-4o-mini", "o3-mini", "o1"],
            "data": {
                "global_datazone_min_ptu":       [15, 15, 15, 15],
                "global_datazone_scale_increment":[5,  5,  5,  5],
                "regional_min_ptu":              [50, 25, 25, 25],
                "regional_scale_increment":      [50, 25, 25, 50],
                "input_tpm_per_ptu":             [2500, 37000, 2500, 230],
            },
        },
        "direct_from_azure_models": {
            "models": [
                "Llama-3.3-70B-Instruct", "DeepSeek-R1",
                "DeepSeek-V3-0324", "DeepSeek-R1-0528",
            ],
            "data": {
                "global_datazone_min_ptu":       [100, 100, 100, 100],
                "global_datazone_scale_increment":[100, 100, 100, 100],
                "regional_min_ptu":              [None, None, None, None],
                "regional_scale_increment":      [None, None, None, None],
                "input_tpm_per_ptu":             [8450, 4000, 4000, 4000],
            },
            "notes": {
                "Llama-3.3-70B-Instruct": (
                    "One output token counts as four input tokens towards "
                    "utilization limit."
                ),
            },
        },
    },
}


# ── Row-label → key mapping ─────────────────────────────────────────────────
ROW_KEY_MAP = {
    "global & data zone provisioned minimum deployment": "global_datazone_min_ptu",
    "global & data zone provisioned scale increment":    "global_datazone_scale_increment",
    "regional provisioned minimum deployment":           "regional_min_ptu",
    "regional provisioned scale increment":              "regional_scale_increment",
    "input tpm per ptu":                                 "input_tpm_per_ptu",
    "latency target value":                              "latency_target",
}


def fetch_markdown(url: str, timeout: int = 30) -> str:
    """Download the raw markdown from GitHub."""
    import requests

    resp = requests.get(url, timeout=timeout)
    resp.raise_for_status()
    return resp.text


def _parse_number(s: str) -> int | None:
    """Parse a number like '3,400' or '23,750' or 'NA' → int | None."""
    s = s.strip().lower()
    s = re.sub(r"<sup>\d+</sup>", "", s)  # strip footnote markers
    if s in ("na", "n/a", "-", ""):
        return None
    s = s.replace(",", "")
    try:
        return int(s)
    except ValueError:
        return None


def _parse_table(block: str) -> dict[str, Any] | None:
    """
    Parse one markdown table block into structured data.
    Returns {"models": [...], "data": {key: [values]}} or None on failure.
    """
    lines = [ln.strip() for ln in block.strip().splitlines() if ln.strip()]
    table_lines = [ln for ln in lines if ln.startswith("|")]

    if len(table_lines) < 3:
        return None

    header_line = table_lines[0]
    data_lines = table_lines[2:]  # skip separator

    # Extract model names from header
    cols = [c.strip().strip("*").strip() for c in header_line.split("|")]
    cols = [c for c in cols if c]  # remove empties from leading/trailing |
    models = cols[1:]  # first column is the row label ("Topic")

    result: dict[str, Any] = {"models": models, "data": {}}
    notes: dict[str, str] = {}

    for line in data_lines:
        cells = [c.strip() for c in line.split("|")]
        cells = [c for c in cells if c != ""]
        if not cells:
            continue

        row_label = cells[0].strip().lower()
        values = cells[1:]

        matched_key = None
        for pattern, key in ROW_KEY_MAP.items():
            if pattern in row_label:
                matched_key = key
                break

        if matched_key is None:
            continue

        if matched_key == "latency_target":
            result["data"][matched_key] = [v.strip() for v in values]
        else:
            result["data"][matched_key] = [_parse_number(v) for v in values]

    if notes:
        result["notes"] = notes

    return result if result["data"] else None


def parse_all_tables(md: str) -> dict[str, Any]:
    """
    Find and parse the three PTU tables from the full markdown document.
    Returns the same structure as FALLBACK_DATA["tables"].
    """
    tables: dict[str, Any] = {}

    # Split on ## headings to find the three table sections
    # Latest Azure OpenAI models
    latest_match = re.search(
        r"##\s*\n*Latest Azure OpenAI models(.*?)(?=##\s|\Z)",
        md,
        re.DOTALL | re.IGNORECASE,
    )
    if latest_match:
        parsed = _parse_table(latest_match.group(1))
        if parsed:
            tables["latest_azure_openai_models"] = parsed

    # Previous Azure OpenAI models
    prev_match = re.search(
        r"##\s*Previous Azure OpenAI models(.*?)(?=##\s|\Z)",
        md,
        re.DOTALL | re.IGNORECASE,
    )
    if prev_match:
        parsed = _parse_table(prev_match.group(1))
        if parsed:
            tables["previous_azure_openai_models"] = parsed

    # Direct from Azure models
    direct_match = re.search(
        r"##\s*\n*Direct from Azure models(.*?)(?=##\s|\Z)",
        md,
        re.DOTALL | re.IGNORECASE,
    )
    if direct_match:
        parsed = _parse_table(direct_match.group(1))
        if parsed:
            tables["direct_from_azure_models"] = parsed

    return tables


def build_output(tables: dict, source: str) -> dict:
    """Build the final JSON output structure."""
    now = datetime.now(timezone.utc).isoformat()

    # Build a flat per-model list for easy reporting
    flat_models = []
    for table_name, table_data in tables.items():
        models = table_data["models"]
        data = table_data["data"]
        notes = table_data.get("notes", {})

        for i, model in enumerate(models):
            entry: dict[str, Any] = {
                "model": model,
                "category": table_name,
                "input_tpm_per_ptu": (
                    data.get("input_tpm_per_ptu", [None] * len(models))[i]
                ),
                "global_datazone_min_ptu": (
                    data.get("global_datazone_min_ptu", [None] * len(models))[i]
                ),
                "global_datazone_scale_increment": (
                    data.get("global_datazone_scale_increment", [None] * len(models))[i]
                ),
                "regional_min_ptu": (
                    data.get("regional_min_ptu", [None] * len(models))[i]
                ),
                "regional_scale_increment": (
                    data.get("regional_scale_increment", [None] * len(models))[i]
                ),
            }
            latency = data.get("latency_target")
            if latency and i < len(latency):
                entry["latency_target"] = latency[i]

            if model in notes:
                entry["note"] = notes[model]

            flat_models.append(entry)

    return {
        "metadata": {
            "source": source,
            "fetched_utc": now,
            "docs_url": DOCS_PAGE_URL,
            "github_raw_url": DOCS_RAW_URL,
            "model_count": len(flat_models),
        },
        "models": flat_models,
    }


def to_csv(output: dict) -> str:
    """Convert the flat model list to CSV string."""
    buf = io.StringIO()
    if not output["models"]:
        return ""

    fieldnames = list(output["models"][0].keys())
    # Ensure consistent column order
    priority = [
        "model", "category", "input_tpm_per_ptu",
        "global_datazone_min_ptu", "global_datazone_scale_increment",
        "regional_min_ptu", "regional_scale_increment",
        "latency_target", "note",
    ]
    fieldnames = [f for f in priority if f in fieldnames]
    # Add any remaining fields
    for f in output["models"][0]:
        if f not in fieldnames:
            fieldnames.append(f)

    writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for row in output["models"]:
        writer.writerow(row)

    return buf.getvalue()


def compute_hash(data: dict) -> str:
    """Deterministic hash of the models data for change detection."""
    serialized = json.dumps(data.get("models", []), sort_keys=True)
    return hashlib.sha256(serialized.encode()).hexdigest()[:16]


def main():
    parser = argparse.ArgumentParser(
        description="Fetch Azure OpenAI PTU-to-TPM ratio data from Microsoft docs"
    )
    parser.add_argument(
        "--format",
        choices=["json", "csv", "both"],
        default="both",
        help="Output format (default: both, writes files)",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help="Directory to write output files (default: script directory)",
    )
    parser.add_argument(
        "--fallback",
        action="store_true",
        help="Use embedded fallback data instead of fetching live",
    )
    parser.add_argument(
        "--check-changed",
        action="store_true",
        help="Exit code 0 if data changed since last run, 1 if unchanged",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress informational messages",
    )
    args = parser.parse_args()

    out_dir = args.output_dir or os.path.dirname(os.path.abspath(__file__))
    log = (lambda msg: None) if args.quiet else (lambda msg: print(msg, file=sys.stderr))

    # ── Fetch or use fallback ────────────────────────────────────────────
    source = "embedded_fallback"
    tables = FALLBACK_DATA["tables"]

    if not args.fallback:
        try:
            log(f"Fetching docs from {DOCS_RAW_URL} ...")
            md = fetch_markdown(DOCS_RAW_URL)
            parsed = parse_all_tables(md)
            if parsed:
                tables = parsed
                source = "live_github_docs"
                log(f"Parsed {sum(len(t['models']) for t in tables.values())} models from live docs")
            else:
                log("WARNING: Live fetch succeeded but parsing returned no tables. Using fallback.")
        except Exception as e:
            log(f"WARNING: Could not fetch live docs ({e}). Using embedded fallback.")

    # ── Build output ─────────────────────────────────────────────────────
    output = build_output(tables, source)

    # ── Change detection ─────────────────────────────────────────────────
    hash_file = os.path.join(out_dir, ".ptu_tpm_hash")
    current_hash = compute_hash(output)

    if args.check_changed:
        old_hash = ""
        if os.path.exists(hash_file):
            with open(hash_file, "r") as f:
                old_hash = f.read().strip()
        changed = current_hash != old_hash
        if changed:
            log("Data has CHANGED since last run")
            with open(hash_file, "w") as f:
                f.write(current_hash)
            sys.exit(0)
        else:
            log("Data is UNCHANGED since last run")
            sys.exit(1)

    # ── Write / print output ─────────────────────────────────────────────
    json_str = json.dumps(output, indent=2)
    csv_str = to_csv(output)

    if args.format == "json":
        print(json_str)
    elif args.format == "csv":
        print(csv_str)
    else:
        # Write both files
        json_path = os.path.join(out_dir, "ptu_tpm_ratios.json")
        csv_path = os.path.join(out_dir, "ptu_tpm_ratios.csv")

        with open(json_path, "w") as f:
            f.write(json_str)
        log(f"Wrote {json_path}")

        with open(csv_path, "w") as f:
            f.write(csv_str)
        log(f"Wrote {csv_path}")

        # Save hash for change detection
        with open(hash_file, "w") as f:
            f.write(current_hash)

        # Print summary table
        print(f"\n{'Model':<30} {'Input TPM/PTU':>15} {'Category'}")
        print("-" * 72)
        for m in output["models"]:
            tpm = m.get("input_tpm_per_ptu")
            tpm_str = f"{tpm:,}" if tpm is not None else "N/A"
            print(f"{m['model']:<30} {tpm_str:>15} {m['category']}")
        print(f"\nSource: {source} | {output['metadata']['fetched_utc']}")


if __name__ == "__main__":
    main()

# PTU-to-TPM Ratio Fetcher for Azure OpenAI / Foundry Models

Programmatically pulls the **Provisioned Throughput Unit (PTU) to Tokens Per Minute (TPM)** ratio data from Microsoft's official documentation and outputs it as structured JSON and CSV for use in reporting pipelines.

## Background

Microsoft publishes PTU-to-TPM throughput tables in their [Provisioned Throughput Onboarding](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/provisioned-throughput-onboarding#latest-azure-openai-models) documentation, but does **not** expose this data through any REST API. This script bridges that gap by:

1. Fetching the raw markdown source from the [MicrosoftDocs/azure-ai-docs](https://github.com/MicrosoftDocs/azure-ai-docs) GitHub repo
2. Parsing the three throughput tables (Latest, Previous, and Direct from Azure models)
3. Outputting structured JSON and CSV files suitable for reporting tools

An embedded fallback snapshot is included so the script works offline.

## Requirements

- Python 3.10+
- `requests` library (`pip install requests`) — only needed for live fetching; `--fallback` mode uses standard library only

## Usage

```bash
# Default: fetch live data, write ptu_tpm_ratios.json + ptu_tpm_ratios.csv
python ptu_tpm_ratios.py

# JSON only to stdout (pipe to jq, Power BI, etc.)
python ptu_tpm_ratios.py --format json

# CSV only to stdout
python ptu_tpm_ratios.py --format csv

# Write files to a specific directory
python ptu_tpm_ratios.py --output-dir /path/to/reports

# Use embedded fallback data (no network call)
python ptu_tpm_ratios.py --fallback

# Change detection: exit code 0 = data changed, 1 = unchanged
python ptu_tpm_ratios.py --check-changed

# Suppress informational messages
python ptu_tpm_ratios.py --quiet --format json
```

## Output Fields

Each model record contains:

| Field | Type | Description |
|-------|------|-------------|
| `model` | string | Model name (e.g., `gpt-4.1`, `o4-mini`) |
| `category` | string | Table source: `latest_azure_openai_models`, `previous_azure_openai_models`, or `direct_from_azure_models` |
| `input_tpm_per_ptu` | int/null | Input tokens per minute you get **per PTU** |
| `global_datazone_min_ptu` | int/null | Minimum PTU for Global/Data Zone provisioned deployments |
| `global_datazone_scale_increment` | int/null | PTU scale increment for Global/Data Zone deployments |
| `regional_min_ptu` | int/null | Minimum PTU for Regional provisioned deployments (`null` if not supported) |
| `regional_scale_increment` | int/null | PTU scale increment for Regional deployments (`null` if not supported) |
| `latency_target` | string | SLA latency target (e.g., `99% > 50 Tokens Per Second`) |
| `note` | string | Model-specific notes (e.g., output-to-input token ratio exceptions) |

### Example JSON output

```json
{
  "metadata": {
    "source": "live_github_docs",
    "fetched_utc": "2026-03-24T22:23:18.340264+00:00",
    "docs_url": "https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/provisioned-throughput-onboarding",
    "model_count": 20
  },
  "models": [
    {
      "model": "gpt-4.1",
      "category": "latest_azure_openai_models",
      "input_tpm_per_ptu": 3000,
      "global_datazone_min_ptu": 15,
      "global_datazone_scale_increment": 5,
      "regional_min_ptu": 50,
      "regional_scale_increment": 50,
      "latency_target": "99% > 80 Tokens Per Second"
    }
  ]
}
```

## Automation Examples

### Scheduled Task (Windows)

Run daily and only refresh reports when data changes:

```powershell
python C:\Users\abeabraham\ptu_tpm_ratios\ptu_tpm_ratios.py --check-changed --quiet
if ($LASTEXITCODE -eq 0) {
    # Data changed — trigger report refresh
    python C:\Users\abeabraham\ptu_tpm_ratios\ptu_tpm_ratios.py --output-dir C:\Reports
}
```

### GitHub Actions

```yaml
name: Refresh PTU-TPM Data
on:
  schedule:
    - cron: '0 8 * * *'  # daily at 8am UTC
jobs:
  refresh:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: '3.12'
      - run: pip install requests
      - run: python ptu_tpm_ratios.py --output-dir ./data
      - uses: stefanzweifel/git-auto-commit-action@v5
        with:
          commit_message: "chore: refresh PTU-TPM ratio data"
          file_pattern: data/*
```

### Power BI

Use the JSON output as a web data source or run the script as a Python data source:

```python
import subprocess, json, pandas as pd

result = subprocess.run(
    ["python", "ptu_tpm_ratios.py", "--format", "json", "--quiet"],
    capture_output=True, text=True
)
data = json.loads(result.stdout)
df = pd.DataFrame(data["models"])
```

Or point Power BI directly at the generated `ptu_tpm_ratios.csv` file and set up a scheduled refresh.

## How It Works

1. **Fetch** — Downloads the raw markdown from `MicrosoftDocs/azure-ai-docs` on GitHub
2. **Parse** — Uses regex + string splitting to extract the three markdown tables and their row data
3. **Normalize** — Maps row labels to consistent keys, parses numbers, handles `NA` values
4. **Output** — Produces a flat per-model JSON array and corresponding CSV
5. **Change detection** — Hashes the model data and compares to a stored hash file (`.ptu_tpm_hash`) to detect when Microsoft updates the tables

If the live fetch fails (network issues, repo restructuring), the script falls back to an embedded data snapshot.

## Limitations

- The data is scraped from documentation markdown, not from an official API — table format changes could break parsing
- The `input_tpm_per_ptu` value represents **input** token throughput; output tokens consume more capacity (the ratio varies by model, as noted in the docs)
- The embedded fallback snapshot must be manually updated when new models are added

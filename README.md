# eLMSG Genome Downloader

A zero-dependency Python 3 script for fast, reliable bulk downloading of genome sequences from [eLMSG](https://www.biosino.org/elmsg/) (eLibrary of Microbial Systematics and Genomics) using accession numbers.

## What's New in v2.0

- **Zero external dependencies**: uses Python 3.8+ standard library only (`requests` and `beautifulsoup4` are no longer required).
- **Fast-path direct downloads**: resolves the genome name from the search page and downloads `/elmsg/userfiles/sequence/<name>.fa.fasta` directly, skipping slow `/elmsg/record/` pages (often 3–5× faster).
- **Recovers disabled-button genomes**: some eLMSG entries (e.g. deep-sea sediment catalogs such as MEER) display a disabled `Download` button with no `href` even though the underlying `.fa.fasta` file is publicly hosted. v2.0 fetches them automatically.
- **Automatic fallback**: if the fast-path returns HTTP 404, falls back to the record page (for UUID-named files) and optionally probes alternative extensions (`.fasta`, `.fna.fasta`, `.fa`, `.fna`).
- **Robust & resumable**: configurable concurrency (`--workers`), exponential-backoff retries on transient errors (429 / 5xx / timeouts), atomic `.tmp` writes, FASTA header & `Content-Length` validation, and automatic skipping of valid existing files.
- **Gzip by default**: streams downloads directly to `<accession>.fa.gz` (use `--no-gzip` for uncompressed `.fasta`).
- **Structured ledger**: writes `manifest.tsv`, `failed_accessions.txt`, and `unavailable_accessions.txt` for easy tracking and retrying.

## Requirements

- Python 3.8+
- Internet connection

No `pip install` needed.

## Usage

1. Prepare a text file containing one eLMSG accession per line (comments starting with `#` are ignored).
2. Run:

```bash
# Default: 4 workers, outputs <accession>.fa.gz into current directory
python3 bulk_downloader.py your_accessions.txt

# Recommended: specify an output directory
python3 bulk_downloader.py your_accessions.txt -o ./genomes --workers 4

# Smoke test the first 5 accessions
python3 bulk_downloader.py your_accessions.txt -o ./test_out --limit 5 --workers 2

# Save uncompressed .fasta files
python3 bulk_downloader.py your_accessions.txt -o ./genomes --no-gzip

# Retry only transient failures from a previous run
python3 bulk_downloader.py --retry-failed ./genomes/manifest.tsv -o ./genomes
```

### Example

```bash
python3 bulk_downloader.py example_accessions.txt -o ./example_out
```

### Options

| Flag | Default | Description |
| :--- | :--- | :--- |
| `-o, --outdir` | `.` | Output directory for genome files and logs |
| `-w, --workers` | `4` | Number of concurrent worker threads |
| `--delay` | `0.05` | Polite per-request delay (seconds) |
| `--timeout` | `30` | HTTP timeout per request (seconds) |
| `--retries` | `4` | Max retries on transient errors (429/5xx/network); 404 is not retried |
| `--gzip` / `--no-gzip` | `--gzip` | Save `<accession>.fa.gz` (default) or uncompressed `<accession>.fasta` |
| `--limit N` | `0` (all) | Only process the first `N` accessions |
| `--retry-failed TSV` | — | Re-run only `FAILED` entries from a previous `manifest.tsv` |
| `--no-fallback-ext` | off | Disable probing alternative extensions for disabled entries |
| `--force` | off | Re-download even if a valid output file already exists |

## Output Files

- `<accession>.fa.gz` (or `<accession>.fasta`): validated genome sequence, named by accession to avoid collisions between identically named bins (e.g. `Bin.1`).
- `manifest.tsv`: per-accession record (`accession`, `msg_id`, `name`, `method`, `url`, `status`, `raw_bytes`, `saved_bytes`, `contigs`, `elapsed_s`, `error`).
- `failed_accessions.txt`: retryable errors (`status=FAILED`).
- `unavailable_accessions.txt`: entries confirmed missing or without downloadable files on eLMSG (`NO_RECORD`, `DISABLED_NO_FILE`, `NO_LINK`).

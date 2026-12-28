#!/usr/bin/env python3
"""Bulk downloader for genome sequences from eLMSG (biosino.org/elmsg).

Zero third-party dependencies (Python 3.8+ standard library only).

Key improvements in v2.0:
  - Fast-path direct download (<name>.fa.fasta) from search results, bypassing
    slow /elmsg/record/ pages and recovering genomes whose web UI button is
    incorrectly marked "disabled" (e.g. MEER deep-sea catalog).
  - Automatic fallback to the record page (e.g. UUID-named files) and optional
    alternative filename extensions when fast-path returns HTTP 404.
  - Controlled concurrency (--workers), exponential-backoff retries on transient
    errors (never retrying 404), atomic .tmp writes, and gzip output (.fa.gz) by
    default.
  - Resume support, FASTA content validation, manifest.tsv ledger, and automatic
    generation of failed_accessions.txt / unavailable_accessions.txt.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import gzip
import html
import os
import re
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, List, Optional, Tuple

__version__ = "2.0.0"

BASE_URL = "https://www.biosino.org"
SEARCH_URL = f"{BASE_URL}/elmsg/search"
SEQ_BASE_URL = f"{BASE_URL}/elmsg/userfiles/sequence/"

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/125.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

FALLBACK_EXTS = (".fasta", ".fna.fasta", ".fa", ".fna")
RETRYABLE_HTTP_CODES = {408, 425, 429, 500, 502, 503, 504}
CHUNK_SIZE = 65536

MANIFEST_FIELDS = [
    "accession",
    "msg_id",
    "name",
    "method",
    "url",
    "status",
    "raw_bytes",
    "saved_bytes",
    "contigs",
    "elapsed_s",
    "error",
]

# Precompiled HTML regexes matching eLMSG search and record pages
RE_SEARCH_RESULT = re.compile(
    r'<a[^>]*class=["\'][^"\']*\btitle\b[^"\']*["\'][^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)
RE_SEARCH_RESULT_REV = re.compile(
    r'<a[^>]*href=["\']([^"\']+)["\'][^>]*class=["\'][^"\']*\btitle\b[^"\']*["\'][^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)
RE_RECORD_DL_BTN = re.compile(
    r'<a[^>]*href=["\']([^"\']+)["\'][^>]*class=["\'][^"\']*\bbtn-success\b[^"\']*["\'][^>]*>',
    re.IGNORECASE,
)
RE_RECORD_DL_BTN_REV = re.compile(
    r'<a[^>]*class=["\'][^"\']*\bbtn-success\b[^"\']*["\'][^>]*href=["\']([^"\']+)["\'][^>]*>',
    re.IGNORECASE,
)
RE_SEQ_HREF = re.compile(
    r'href=["\'](/elmsg/userfiles/sequence/[^"\']+)["\']',
    re.IGNORECASE,
)
RE_RECORD_ACC = re.compile(r'<em[^>]*class=["\'][^"\']*\btype\b[^"\']*["\'][^>]*>([^<]+)</em>', re.IGNORECASE)
RE_TAG = re.compile(r"<[^>]+>")
RE_MSG_ID = re.compile(r"/elmsg/record/([A-Za-z0-9_.-]+)")


class PermanentHTTPError(Exception):
    def __init__(self, code: int, msg: str = ""):
        super().__init__(f"HTTP {code}" + (f": {msg}" if msg else ""))
        self.code = code


class InvalidFastaError(Exception):
    pass


def fmt_size(n: int) -> str:
    v = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if v < 1024 or unit == "TB":
            return f"{v:.2f} {unit}" if unit != "B" else f"{int(v)} B"
        v /= 1024.0
    return f"{n} B"


def clean_html_text(raw: str) -> str:
    text = RE_TAG.sub("", raw)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def sanitize_accession(acc: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", acc.strip())


def out_filename(acc: str, use_gzip: bool) -> str:
    base = sanitize_accession(acc)
    return f"{base}.fa.gz" if use_gzip else f"{base}.fasta"


def build_seq_url(name: str, ext: str = ".fa.fasta") -> str:
    return SEQ_BASE_URL + urllib.parse.quote(name + ext, safe="._-")


def parse_search_results(page_html: str) -> List[Tuple[str, str, str]]:
    """Return list of (msg_id, record_url, display_name) from search HTML."""
    matches = RE_SEARCH_RESULT.findall(page_html)
    if not matches:
        matches = RE_SEARCH_RESULT_REV.findall(page_html)
    results: List[Tuple[str, str, str]] = []
    seen = set()
    for href, inner in matches:
        href = html.unescape(href.strip())
        if "/elmsg/record/" not in href:
            continue
        rec_url = urllib.parse.urljoin(BASE_URL, href)
        m_id = RE_MSG_ID.search(href)
        msg_id = m_id.group(1) if m_id else ""
        name = clean_html_text(inner)
        key = (msg_id, rec_url)
        if key not in seen:
            seen.add(key)
            results.append((msg_id, rec_url, name))
    return results


def parse_record_page(page_html: str) -> Tuple[Optional[str], Optional[str], bool]:
    """Return (download_url_or_None, accession_in_page_or_None, is_disabled)."""
    m_acc = RE_RECORD_ACC.search(page_html)
    page_acc = clean_html_text(m_acc.group(1)) if m_acc else None

    m_btn = RE_RECORD_DL_BTN.search(page_html) or RE_RECORD_DL_BTN_REV.search(page_html)
    if m_btn:
        href = html.unescape(m_btn.group(1).strip())
        return urllib.parse.urljoin(BASE_URL, href), page_acc, False

    m_seq = RE_SEQ_HREF.search(page_html)
    if m_seq:
        href = html.unescape(m_seq.group(1).strip())
        return urllib.parse.urljoin(BASE_URL, href), page_acc, False

    is_disabled = bool(re.search(r'<a[^>]*\bdisabled\b[^>]*>\s*Download\s*</a>', page_html, re.IGNORECASE))
    return None, page_acc, is_disabled


def fetch_text(url: str, timeout: int, retries: int, delay: float) -> str:
    last_err: Optional[Exception] = None
    for attempt in range(retries + 1):
        if delay > 0:
            time.sleep(delay)
        req = urllib.request.Request(url, headers=DEFAULT_HEADERS)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                charset = resp.headers.get_content_charset() or "utf-8"
                data = resp.read()
                return data.decode(charset, errors="replace")
        except urllib.error.HTTPError as e:
            code = e.code
            if code in RETRYABLE_HTTP_CODES and attempt < retries:
                last_err = e
                time.sleep(min(30.0, 1.5 * (2 ** attempt)))
                continue
            raise PermanentHTTPError(code, str(e.reason)) from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last_err = e
            if attempt < retries:
                time.sleep(min(30.0, 1.5 * (2 ** attempt)))
                continue
            raise
    raise RuntimeError(f"Failed fetching {url}: {last_err}")


def is_valid_existing_file(path: str, use_gzip: bool) -> bool:
    if not os.path.isfile(path) or os.path.getsize(path) == 0:
        return False
    try:
        if use_gzip:
            with gzip.open(path, "rb") as fh:
                head = fh.read(64)
        else:
            with open(path, "rb") as fh:
                head = fh.read(64)
        return head.lstrip().startswith(b">")
    except (OSError, EOFError):
        return False


def download_fasta_atomic(
    url: str,
    dest_path: str,
    acc: str,
    use_gzip: bool,
    timeout: int,
    retries: int,
    delay: float,
) -> Tuple[int, int, int]:
    """Stream FASTA to temp file, validate, and atomically replace dest_path.

    Returns (raw_bytes, saved_bytes, contig_count).
    Raises PermanentHTTPError on non-retryable HTTP status (e.g. 404).
    """
    headers = dict(DEFAULT_HEADERS)
    headers["Accept-Encoding"] = "identity"
    tmp_path = f"{dest_path}.{os.getpid()}.{threading.get_ident()}.tmp"

    last_err: Optional[Exception] = None
    for attempt in range(retries + 1):
        if delay > 0:
            time.sleep(delay)
        req = urllib.request.Request(url, headers=headers)
        raw_bytes = 0
        contigs = 0
        first_chunk = True
        prev_tail_nl = True
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                cl_hdr = resp.headers.get("Content-Length")
                expected_len = int(cl_hdr.strip()) if cl_hdr and cl_hdr.strip().isdigit() else None

                out_dir = os.path.dirname(dest_path)
                if out_dir:
                    os.makedirs(out_dir, exist_ok=True)

                with open(tmp_path, "wb") as raw_fh:
                    if use_gzip:
                        gz_fh = gzip.GzipFile(
                            filename=f"{sanitize_accession(acc)}.fasta",
                            mode="wb",
                            fileobj=raw_fh,
                            compresslevel=6,
                            mtime=0,
                        )
                    else:
                        gz_fh = None

                    writer = gz_fh if gz_fh is not None else raw_fh
                    try:
                        while True:
                            chunk = resp.read(CHUNK_SIZE)
                            if not chunk:
                                break
                            if first_chunk:
                                first_chunk = False
                                stripped = chunk.lstrip()
                                if not stripped:
                                    # Wait for non-whitespace in next chunk if needed
                                    first_chunk = True
                                    raw_bytes += len(chunk)
                                    writer.write(chunk)
                                    continue
                                if not stripped.startswith(b">"):
                                    preview = stripped[:80].decode("latin1", errors="replace")
                                    raise InvalidFastaError(f"Response is not FASTA (starts with {preview!r})")
                            if prev_tail_nl and chunk.startswith(b">"):
                                contigs += 1
                            contigs += chunk.count(b"\n>")
                            prev_tail_nl = chunk.endswith(b"\n")
                            raw_bytes += len(chunk)
                            writer.write(chunk)
                    finally:
                        if gz_fh is not None:
                            gz_fh.close()

            if raw_bytes == 0 or contigs == 0:
                raise InvalidFastaError("Empty FASTA response or 0 contig headers")
            if expected_len is not None and raw_bytes != expected_len:
                raise IOError(f"Incomplete download: got {raw_bytes} of {expected_len} bytes")

            saved_bytes = os.path.getsize(tmp_path)
            os.replace(tmp_path, dest_path)
            return raw_bytes, saved_bytes, contigs

        except urllib.error.HTTPError as e:
            _safe_unlink(tmp_path)
            if e.code in RETRYABLE_HTTP_CODES and attempt < retries:
                last_err = e
                time.sleep(min(30.0, 1.5 * (2 ** attempt)))
                continue
            raise PermanentHTTPError(e.code, str(e.reason)) from e
        except InvalidFastaError:
            _safe_unlink(tmp_path)
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            _safe_unlink(tmp_path)
            last_err = e
            if attempt < retries:
                time.sleep(min(30.0, 1.5 * (2 ** attempt)))
                continue
            raise
    raise RuntimeError(f"Failed downloading {url}: {last_err}")


def _safe_unlink(path: str) -> None:
    try:
        if os.path.exists(path):
            os.unlink(path)
    except OSError:
        pass


def process_accession(
    acc: str,
    outdir: str,
    use_gzip: bool,
    timeout: int,
    retries: int,
    delay: float,
    fallback_ext: bool,
    force: bool,
) -> Dict[str, object]:
    t0 = time.time()
    dest_path = os.path.join(outdir, out_filename(acc, use_gzip))
    row: Dict[str, object] = {
        "accession": acc,
        "msg_id": "",
        "name": "",
        "method": "",
        "url": "",
        "status": "",
        "raw_bytes": 0,
        "saved_bytes": 0,
        "contigs": 0,
        "elapsed_s": 0.0,
        "error": "",
    }

    if not force and is_valid_existing_file(dest_path, use_gzip):
        row["status"] = "SKIPPED"
        row["method"] = "existing"
        row["saved_bytes"] = os.path.getsize(dest_path)
        row["elapsed_s"] = round(time.time() - t0, 3)
        return row

    try:
        # 1) Search eLMSG for the accession
        s_url = f"{SEARCH_URL}?{urllib.parse.urlencode({'keyword': acc})}"
        search_html = fetch_text(s_url, timeout=timeout, retries=retries, delay=delay)
        results = parse_search_results(search_html)
        if not results:
            row["status"] = "NO_RECORD"
            row["error"] = "no search result"
            row["elapsed_s"] = round(time.time() - t0, 3)
            return row

        # Disambiguate if multiple records matched the search query
        chosen: Optional[Tuple[str, str, str]] = None
        prefetched_rec_html: Optional[str] = None
        if len(results) == 1:
            chosen = results[0]
        else:
            for msg_id, rec_url, name in results:
                rec_html = fetch_text(rec_url, timeout=timeout, retries=retries, delay=delay)
                _, page_acc, _ = parse_record_page(rec_html)
                if page_acc and page_acc.strip().lower() == acc.strip().lower():
                    chosen = (msg_id, rec_url, name)
                    prefetched_rec_html = rec_html
                    break
            if chosen is None:
                row["status"] = "NO_RECORD"
                row["error"] = f"ambiguous search ({len(results)} results, none matched exact accession)"
                row["elapsed_s"] = round(time.time() - t0, 3)
                return row

        msg_id, rec_url, name = chosen
        row["msg_id"] = msg_id
        row["name"] = name

        # 2) Fast-path: try direct <name>.fa.fasta unless record page already fetched with a link
        fast_err: Optional[str] = None
        if prefetched_rec_html is None and name:
            fast_url = build_seq_url(name, ".fa.fasta")
            try:
                raw_b, saved_b, contigs = download_fasta_atomic(
                    fast_url, dest_path, acc, use_gzip, timeout, retries, delay
                )
                row.update(
                    method="fast_path",
                    url=fast_url,
                    status="OK",
                    raw_bytes=raw_b,
                    saved_bytes=saved_b,
                    contigs=contigs,
                    elapsed_s=round(time.time() - t0, 3),
                )
                return row
            except PermanentHTTPError as e:
                if e.code != 404:
                    fast_err = str(e)
            except InvalidFastaError as e:
                fast_err = str(e)

        # 3) Fallback: inspect the record page for an active download link (e.g. UUID files)
        rec_html = prefetched_rec_html or fetch_text(rec_url, timeout=timeout, retries=retries, delay=delay)
        dl_url, _, is_disabled = parse_record_page(rec_html)
        if dl_url:
            raw_b, saved_b, contigs = download_fasta_atomic(
                dl_url, dest_path, acc, use_gzip, timeout, retries, delay
            )
            row.update(
                method="record_link",
                url=dl_url,
                status="OK",
                raw_bytes=raw_b,
                saved_bytes=saved_b,
                contigs=contigs,
                elapsed_s=round(time.time() - t0, 3),
            )
            return row

        # 4) Optional fallback: probe a few alternative extensions for disabled records
        if fallback_ext and name:
            for ext in FALLBACK_EXTS:
                cand_url = build_seq_url(name, ext)
                try:
                    raw_b, saved_b, contigs = download_fasta_atomic(
                        cand_url, dest_path, acc, use_gzip, timeout, retries, delay
                    )
                    row.update(
                        method=f"fallback_ext({ext})",
                        url=cand_url,
                        status="OK",
                        raw_bytes=raw_b,
                        saved_bytes=saved_b,
                        contigs=contigs,
                        elapsed_s=round(time.time() - t0, 3),
                    )
                    return row
                except PermanentHTTPError as e:
                    if e.code == 404:
                        continue
                    fast_err = str(e)
                except InvalidFastaError as e:
                    fast_err = str(e)

        row["status"] = "DISABLED_NO_FILE" if is_disabled else "NO_LINK"
        row["error"] = fast_err or "download button disabled and no accessible sequence file found"
        row["elapsed_s"] = round(time.time() - t0, 3)
        return row

    except Exception as e:
        row["status"] = "FAILED"
        row["error"] = f"{type(e).__name__}: {e}"
        row["elapsed_s"] = round(time.time() - t0, 3)
        return row


def read_accessions(path: str) -> List[str]:
    accs: List[str] = []
    seen = set()
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            acc = s.split()[0]
            if acc not in seen:
                seen.add(acc)
                accs.append(acc)
    return accs


def read_failed_from_manifest(manifest_path: str) -> List[str]:
    latest: Dict[str, str] = {}
    with open(manifest_path, encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh, delimiter="\t")
        for r in reader:
            acc = (r.get("accession") or "").strip()
            status = (r.get("status") or "").strip()
            if acc:
                latest[acc] = status
    return [acc for acc, st in latest.items() if st == "FAILED"]


def write_summary_lists(manifest_path: str, outdir: str) -> Dict[str, int]:
    latest: Dict[str, str] = {}
    if os.path.isfile(manifest_path):
        with open(manifest_path, encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh, delimiter="\t")
            for r in reader:
                acc = (r.get("accession") or "").strip()
                st = (r.get("status") or "").strip()
                if acc:
                    latest[acc] = st

    counts: Dict[str, int] = {}
    failed: List[str] = []
    unavail: List[str] = []
    for acc, st in latest.items():
        counts[st] = counts.get(st, 0) + 1
        if st == "FAILED":
            failed.append(acc)
        elif st in ("NO_RECORD", "DISABLED_NO_FILE", "NO_LINK"):
            unavail.append(acc)

    failed_path = os.path.join(outdir, "failed_accessions.txt")
    unavail_path = os.path.join(outdir, "unavailable_accessions.txt")
    with open(failed_path, "w", encoding="utf-8", newline="\n") as fh:
        for a in failed:
            fh.write(a + "\n")
    with open(unavail_path, "w", encoding="utf-8", newline="\n") as fh:
        for a in unavail:
            fh.write(a + "\n")
    return counts


def read_latest_manifest_statuses(manifest_path: str) -> Dict[str, str]:
    latest: Dict[str, str] = {}
    if os.path.isfile(manifest_path):
        with open(manifest_path, encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh, delimiter="\t")
            for r in reader:
                acc = (r.get("accession") or "").strip()
                st = (r.get("status") or "").strip()
                if acc:
                    latest[acc] = st
    return latest


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Bulk download genome FASTA sequences from eLMSG (zero external dependencies)."
    )
    ap.add_argument("input_file", nargs="?", help="Text file with one eLMSG accession per line.")
    ap.add_argument("-o", "--outdir", default=".", help="Output directory (default: current directory).")
    ap.add_argument("-w", "--workers", type=int, default=4, help="Concurrent worker threads (default: 4).")
    ap.add_argument("--delay", type=float, default=0.05, help="Per-request polite delay in seconds (default: 0.05).")
    ap.add_argument("--timeout", type=int, default=30, help="HTTP timeout per request in seconds (default: 30).")
    ap.add_argument("--retries", type=int, default=4, help="Max retries on transient errors (default: 4).")
    gz_group = ap.add_mutually_exclusive_group()
    gz_group.add_argument("--gzip", dest="use_gzip", action="store_true", help="Save as <accession>.fa.gz (default).")
    gz_group.add_argument("--no-gzip", dest="use_gzip", action="store_false", help="Save uncompressed <accession>.fasta.")
    ap.set_defaults(use_gzip=True)
    ap.add_argument("--limit", type=int, default=0, help="Only process the first N accessions (for smoke tests).")
    ap.add_argument(
        "--retry-failed",
        metavar="MANIFEST_TSV",
        help="Re-run only accessions whose latest status is FAILED in MANIFEST_TSV.",
    )
    ap.add_argument(
        "--no-fallback-ext",
        action="store_true",
        help="Do not probe alternative extensions (.fasta, .fna.fasta, .fa, .fna) when disabled.",
    )
    ap.add_argument("--force", action="store_true", help="Re-download even if output file already exists.")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return ap.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    if args.workers < 1:
        print("[ERROR] --workers must be >= 1", file=sys.stderr)
        return 2

    if args.retry_failed:
        if not os.path.isfile(args.retry_failed):
            print(f"[ERROR] Manifest not found: {args.retry_failed}", file=sys.stderr)
            return 2
        accessions = read_failed_from_manifest(args.retry_failed)
        if not accessions:
            print("[INFO] No FAILED accessions found in manifest.")
            return 0
    elif args.input_file:
        if not os.path.isfile(args.input_file):
            print(f"[ERROR] Input file not found: {args.input_file}", file=sys.stderr)
            return 2
        accessions = read_accessions(args.input_file)
    else:
        print("[ERROR] Provide input_file or --retry-failed MANIFEST_TSV", file=sys.stderr)
        return 2

    if args.limit and args.limit > 0:
        accessions = accessions[: args.limit]

    total = len(accessions)
    os.makedirs(args.outdir, exist_ok=True)
    manifest_path = os.path.join(args.outdir, "manifest.tsv")
    need_header = not os.path.isfile(manifest_path) or os.path.getsize(manifest_path) == 0
    existing_statuses = read_latest_manifest_statuses(manifest_path)

    print(
        f"[START] v{__version__} | items={total} | workers={args.workers} | "
        f"gzip={args.use_gzip} | outdir={args.outdir}",
        flush=True,
    )

    run_counts: Dict[str, int] = {}
    run_raw_bytes = 0
    run_saved_bytes = 0
    t_start = time.time()
    interrupted = False
    done = 0

    prev_sigint = signal.getsignal(signal.SIGINT)
    lock = threading.Lock()

    with open(manifest_path, "a", encoding="utf-8", newline="") as mfh:
        writer = csv.DictWriter(mfh, fieldnames=MANIFEST_FIELDS, delimiter="\t", lineterminator="\n")
        if need_header:
            writer.writeheader()
            mfh.flush()

        executor = concurrent.futures.ThreadPoolExecutor(max_workers=args.workers)
        try:
            future_map = {
                executor.submit(
                    process_accession,
                    acc,
                    args.outdir,
                    args.use_gzip,
                    args.timeout,
                    args.retries,
                    args.delay,
                    not args.no_fallback_ext,
                    args.force,
                ): acc
                for acc in accessions
            }
            for fut in concurrent.futures.as_completed(future_map):
                row = fut.result()
                done += 1
                st = str(row["status"])
                # Preserve existing OK metadata instead of overwriting it with SKIPPED
                if not (st == "SKIPPED" and existing_statuses.get(str(row["accession"])) == "OK"):
                    with lock:
                        writer.writerow(row)
                        mfh.flush()
                run_counts[st] = run_counts.get(st, 0) + 1
                run_raw_bytes += int(row["raw_bytes"])
                run_saved_bytes += int(row["saved_bytes"])

                if st == "OK":
                    print(
                        f"[{done}/{total}] OK {row['accession']} ({row['method']}) "
                        f"{fmt_size(int(row['raw_bytes']))} -> {fmt_size(int(row['saved_bytes']))}, "
                        f"{row['contigs']} contigs, {row['elapsed_s']}s",
                        flush=True,
                    )
                elif st == "SKIPPED":
                    print(
                        f"[{done}/{total}] SKIP {row['accession']} (exists, {fmt_size(int(row['saved_bytes']))})",
                        flush=True,
                    )
                else:
                    print(
                        f"[{done}/{total}] {st} {row['accession']} | {row['error']}",
                        flush=True,
                    )
        except KeyboardInterrupt:
            interrupted = True
            print("\n[INTERRUPT] Stopping gracefully; waiting for active requests...", file=sys.stderr, flush=True)
            for f in future_map:
                f.cancel()
        finally:
            signal.signal(signal.SIGINT, prev_sigint)
            executor.shutdown(wait=True, cancel_futures=True)

    elapsed_total = time.time() - t_start
    all_counts = write_summary_lists(manifest_path, args.outdir)
    print(
        f"\n[DONE] processed={done}/{total} | elapsed={elapsed_total:.1f}s | "
        f"raw={fmt_size(run_raw_bytes)} | saved={fmt_size(run_saved_bytes)}",
        flush=True,
    )
    print(f"  This run : {run_counts}", flush=True)
    print(f"  Manifest : {all_counts} ({manifest_path})", flush=True)
    if interrupted:
        return 130
    return 1 if run_counts.get("FAILED", 0) > 0 else 0


if __name__ == "__main__":
    sys.exit(main())

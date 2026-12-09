"""
Description: Download scenes from the USGS M2M API.

Pipeline: download-options -> product selection -> download-request / download-retrieve
-> parallel HTTP download (with retries) -> extraction.

Last modified: 2026
Author: Luc Godin
"""

from __future__ import annotations

import datetime
import gzip
import logging
import re
import tarfile
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from shutil import copyfileobj
from typing import TYPE_CHECKING

import requests
from tqdm import tqdm

import usgsxplore.errors as err

if TYPE_CHECKING:
    from usgsxplore.api import API

logger = logging.getLogger(__name__)

CHUNK_SIZE = 2**20
RETRIES = 3
POLL_DELAY = 30  # seconds between two download-retrieve calls
MAX_POLLS = 100


def download_scenes(
    api: API,
    dataset: str,
    entity_ids: list[str],
    output_dir: str | Path = ".",
    product_number: int | None = None,
    overwrite: bool = False,
    max_workers: int = 4,
    show_progress: bool = True,
    extract: bool = True,
) -> None:
    """Download scenes identified by their entity IDs.

    :param api: authenticated API client
    :param dataset: dataset alias (e.g. "hj2_oli_sr")
    :param entity_ids: entity IDs to download
    :param output_dir: directory where files are saved
    :param product_number: index of the product to download when several are available
    :param overwrite: if False, skip scenes already present in output_dir
    :param max_workers: number of concurrent download threads
    :param show_progress: display a progress bar
    :param extract: extract downloaded archives (.tar.gz, .gz) and remove them
    :raises DownloadOptionsError: if no product is available or the product choice is ambiguous
    :raises DownloadError: if some scenes could not be downloaded after retries
    """
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    if not overwrite:
        existing = [f.name for f in output_dir.iterdir() if not f.name.endswith(".part")]
        done = {eid for eid in entity_ids if any(n.startswith(eid) for n in existing)}
        if done:
            logger.info("Skipping %d scene(s) already present in %s", len(done), output_dir)
        entity_ids = [eid for eid in entity_ids if eid not in done]
    if not entity_ids:
        logger.info("Nothing to download (use overwrite to replace existing files)")
        return

    options = api.request("download-options", {"datasetName": dataset, "entityIds": entity_ids})
    products = _select_products(options, product_number)
    total_size = sum(p.get("filesize") or 0 for p in products)
    logger.info("Product   : %s", products[0]["productName"])
    logger.info("Available : %d / %d scenes  (%.1f GB)", len(products), len(entity_ids), total_size / 1e9)

    stop = threading.Event()
    done: list[str] = []
    pbar = tqdm(total=total_size, unit="B", unit_scale=True, desc="Downloading", disable=not show_progress)
    label = datetime.datetime.now(tz=datetime.UTC).strftime("%Y%m%d_%H%M%S")

    def _worker(url: str, entity_id: str) -> None:
        try:
            _download_file(url, entity_id, output_dir, extract, pbar, stop)
            done.append(entity_id)
        except Exception as e:
            logger.error("Failed to download %s: %s", entity_id, e)

    try:
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            try:
                for url, entity_id in _request_links(api, products, label):
                    executor.submit(_worker, url, entity_id)
            except err.USGSError as e:
                logger.error("%s", e)
    except KeyboardInterrupt:
        stop.set()
        raise
    finally:
        pbar.close()
        api.request("download-order-remove", {"label": label})

    logger.info("Downloaded %d / %d scene(s)", len(done), len(entity_ids))
    failed = sorted(set(entity_ids) - set(done))
    if failed:
        raise err.DownloadError(f"{len(failed)} scene(s) not downloaded: {', '.join(failed)}")
    logger.info("Saved to %s", output_dir.resolve())


def _select_products(options: list[dict], product_number: int | None) -> list[dict]:
    """Keep the available options sharing the product code chosen on the first available entity."""
    available = [o for o in options if o.get("available")]
    if not available:
        raise err.DownloadOptionsError(f"None of the {len(options)} requested scene(s) is available for download")

    variants = [o for o in available if o["entityId"] == available[0]["entityId"]]
    if len(variants) > 1:
        names = "\n".join(f"  {i}: {p['productName']}" for i, p in enumerate(variants))
        if product_number is None:
            raise err.DownloadOptionsError(f"Multiple products available, choose one with --product-number:\n{names}")
        if not 0 <= product_number < len(variants):
            raise err.DownloadOptionsError(f"Invalid product_number {product_number}, valid choices:\n{names}")
        code = variants[product_number]["productCode"]
    else:
        code = variants[0]["productCode"]
    return [o for o in available if o["productCode"] == code]


def _request_links(api: API, products: list[dict], label: str) -> Iterator[tuple[str, str]]:
    """Request the products and yield (url, entity_id) as soon as each download is ready."""
    result = api.request(
        "download-request",
        {"downloads": [{"entityId": p["entityId"], "productId": p["id"]} for p in products], "label": label},
    )
    # Failed downloads are absent from both, so only the ones we can actually get are awaited
    wanted = {str(i) for i in [*result.get("newRecords", []), *result.get("duplicateProducts", [])]}
    seen: set[str] = set()

    def _new(downloads: list[dict]) -> Iterator[tuple[str, str]]:
        for dl in downloads:
            dl_id = str(dl["downloadId"])
            if dl_id in wanted and dl_id not in seen and dl.get("url"):
                seen.add(dl_id)
                yield dl["url"], dl["entityId"]

    yield from _new(result.get("availableDownloads", []))
    for _ in range(MAX_POLLS):
        if seen >= wanted:
            return
        retrieve = api.request("download-retrieve", {"label": label})
        yield from _new(retrieve.get("available", []) + retrieve.get("requested", []))
        if seen >= wanted:
            return
        logger.info("%d download(s) not yet available, retrying in %ds", len(wanted - seen), POLL_DELAY)
        time.sleep(POLL_DELAY)
    raise err.USGSError(f"{len(wanted - seen)} download(s) not available after {MAX_POLLS} retries")


def _download_file(
    url: str, entity_id: str, output_dir: Path, extract: bool, pbar: tqdm, stop: threading.Event
) -> None:
    """Download `url` to `output_dir` with retries, writing to a .part file renamed once complete."""
    part = output_dir / f"{entity_id}.part"
    logger.info("Starting download of %s", entity_id)
    for attempt in range(1, RETRIES + 1):
        written = 0
        try:
            with requests.get(url, stream=True, timeout=60) as r:
                r.raise_for_status()
                match = re.search(r'filename="?([^";]+)', r.headers.get("Content-Disposition", ""))
                # Name files after the entity_id so they can be matched back to the scene
                extension = match.group(1).partition(".")[2] if match else ""
                final = output_dir / (f"{entity_id}.{extension}" if extension else entity_id)
                with open(part, "wb") as f:
                    for chunk in r.iter_content(chunk_size=CHUNK_SIZE):
                        if stop.is_set():
                            raise KeyboardInterrupt
                        f.write(chunk)
                        written += len(chunk)
                        pbar.update(len(chunk))
            part.replace(final)
            break
        except (requests.RequestException, OSError):
            pbar.update(-written)
            if attempt == RETRIES:
                raise
            logger.warning("Download of %s failed (attempt %d/%d), retrying", entity_id, attempt, RETRIES)
            time.sleep(5 * attempt)
        finally:
            part.unlink(missing_ok=True)

    if extract and final.name.lower().endswith((".gz", ".tgz")):
        _extract(final)
    logger.info("Finished %s -> %s", entity_id, final.name)


def _extract(archive: Path) -> None:
    """Extract a .tar.gz / .tgz / .gz archive next to itself, then remove it."""
    if tarfile.is_tarfile(archive):
        with tarfile.open(archive, "r:*") as tar:
            tar.extractall(path=archive.parent, filter="data")
    else:
        with gzip.open(archive, "rb") as f_in, open(archive.with_suffix(""), "wb") as f_out:
            copyfileobj(f_in, f_out)
    archive.unlink()

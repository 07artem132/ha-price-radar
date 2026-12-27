"""One-shot D10 audit of the public Open Prices Parquet. No disk cache or row output."""

import argparse
import io
import os
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from tools._open_prices_coverage_stats import COUNTRY, UKRAINE, report

REVISION = "0959d1e9a7c24b121281f6cdd01ea7b1a4ae94c9"
URL = f"https://huggingface.co/datasets/openfoodfacts/open-prices/resolve/{REVISION}/prices.parquet"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class PublicParquet(io.RawIOBase):
    """Read only requested byte ranges; reject a full-body fallback before reading it."""

    def __init__(self):
        super().__init__()
        self.opener = build_opener(NoRedirect())
        self.next_request = 0
        self.requests = self.bytes = self.offset = 0
        with self.request(URL, method="HEAD") as response:
            headers = response.headers
            if response.code not in (302, 307) or headers.get("x-repo-commit") != REVISION:
                raise OSError("Expected an immutable public Hugging Face Parquet redirect")
            self.url = headers["Location"]
            self.size = int(headers["x-linked-size"])
        if urlsplit(self.url).scheme != "https" or urlsplit(self.url).hostname != "us.aws.cdn.hf.co":
            raise OSError("Unexpected Hugging Face CDN origin")

    def request(self, url, **kwargs):
        time.sleep(max(0, self.next_request - time.monotonic()))
        self.next_request = time.monotonic() + 1
        self.requests += 1
        try:
            return self.opener.open(Request(url, **kwargs), timeout=30)
        except HTTPError as error:
            if error.code in (302, 307):
                return error
            error.close()
            raise OSError(f"Public Open Prices endpoint returned HTTP {error.code}") from None

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.offset

    def seek(self, offset, whence=os.SEEK_SET):
        base = {os.SEEK_SET: 0, os.SEEK_CUR: self.offset, os.SEEK_END: self.size}[whence]
        if base + offset < 0:
            raise ValueError("Negative file offset")
        self.offset = base + offset
        return self.offset

    def read(self, size=-1):
        start = self.offset
        end = self.size - 1 if size < 0 else min(self.size, start + size) - 1
        if end < start:
            return b""
        if start == 0 and end == self.size - 1:
            raise OSError("Full-file reads are forbidden for this audit")
        span = f"{start}-{end}"
        with self.request(self.url, headers={"Range": f"bytes={span}", "Accept-Encoding": "identity"}) as response:
            if response.code != 206 or response.headers.get("Content-Range") != f"bytes {span}/{self.size}":
                raise OSError("Server did not return the requested Parquet range")
            data = response.read(end - start + 1)
        if len(data) != end - start + 1:
            raise OSError("Incomplete public Parquet range")
        self.bytes += len(data)
        self.offset = end + 1
        return data


def select_ukraine(dataset):
    # Locate UA by the OSM country code, not the currency or product code.
    country = next(i for i in range(len(dataset.schema)) if dataset.schema.column(i).path == COUNTRY)
    selected = []
    missing = read = 0
    for group in range(dataset.num_row_groups):
        meta = dataset.metadata.row_group(group)
        stats = meta.column(country).statistics
        if stats is not None and stats.null_count == meta.num_rows:
            missing += meta.num_rows
            continue
        if stats is not None and stats.has_min_max and stats.null_count is not None:
            if stats.min and not any(stats.min <= code <= stats.max for code in UKRAINE):
                missing += stats.null_count
                continue
        read += 1
        values = dataset.read_row_group(group, columns=[COUNTRY], use_threads=False).column(0)
        rows = []
        for index, code in enumerate(values.to_pylist()):
            if code in UKRAINE:
                rows.append(index)
            elif not code:
                missing += 1
        if rows:
            selected.append((group, rows))
    return selected, missing, read


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True,
                        help="explicitly opt in to the country and column projection of the pinned public release")
    parser.parse_args()

    import pyarrow.parquet as pq

    with PublicParquet() as source:
        dataset = pq.ParquetFile(source, pre_buffer=False)
        report(dataset, source, *select_ukraine(dataset))

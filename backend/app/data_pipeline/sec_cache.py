"""Download SEC files into the local cache and read them back with their checksums.

Every command that reads SEC data goes through here: a file is stored under the
SHA-256 of its bytes, a reference names the file and its checksum, and a reference
whose file is missing or changed stops the command (CacheIntegrityError).
"""

import hashlib
import json
import re
from threading import Event, Lock
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from app.data_pipeline.source_files import ROOT, sha256

CACHE = ROOT / "data/raw/sec"
# SEC allows at most ten requests per second; the reviews stay well below.
REQUEST_INTERVAL = 0.25


class SecAccessDenied(ValueError):
    """SEC refused the request (HTTP 403); every concurrent download must stop."""


class CacheIntegrityError(ValueError):
    """A cached SEC file is missing from the cache folder or its bytes changed."""


def fetch(url, user_agent, json_response=True):
    for attempt in range(3):
        try:
            sleep(REQUEST_INTERVAL)  # At most four requests/second, sequentially.
            with urlopen(
                Request(
                    url,
                    headers={"User-Agent": user_agent, "Accept": "application/json"},
                ),
                timeout=45,
            ) as response:
                body = response.read(100_000_001)
                if len(body) > 100_000_000:
                    raise ValueError("SEC response exceeds the per-file 100 MB guard")
                if json_response:
                    json.loads(body)  # Never cache an HTML error response as JSON.
                return body
        except HTTPError as exc:
            if exc.code == 403:
                raise SecAccessDenied(
                    "SEC HTTP 403; request stopped, no bypass attempted"
                ) from None
            if exc.code not in (429, 500, 502, 503, 504) or attempt == 2:
                raise ValueError(
                    f"SEC HTTP {exc.code}; request stopped, no bypass attempted"
                ) from None
        except (URLError, TimeoutError):
            if attempt == 2:
                raise ValueError("SEC request failed after three attempts") from None
        sleep(2**attempt)
    raise RuntimeError("Unreachable")


def cache_response(url, user_agent, json_response=True):
    body = fetch(url, user_agent, json_response)
    digest = hashlib.sha256(body).hexdigest()
    path = CACHE / (digest + (".json" if json_response else ".htm"))
    if not path.exists() or sha256(path) != digest:
        path.write_bytes(body)
    return {"url": url, "sha256": digest, "file": path.name}


def user_agent():
    from app.core.config import settings

    if not settings.sec_user_agent or "@" not in settings.sec_user_agent:
        raise ValueError(
            "Set SEC_USER_AGENT with an application name and contact address"
        )
    return settings.sec_user_agent


def cached(url, previous=None, json_response=True):
    if previous and previous["url"] == url:
        path = CACHE / previous["file"]
        if (
            path.is_file()
            and path.parent == CACHE
            and sha256(path) == previous["sha256"]
        ):
            return previous
    return cache_response(url, user_agent(), json_response)


def verify_reference(reference):
    path = CACHE / reference["file"]
    if path.parent != CACHE or sha256(path) != reference["sha256"]:
        raise CacheIntegrityError("SEC cache checksum mismatch")
    return path


class RequestGate:
    """Space requests of concurrent download workers to four per second.

    After SEC denies access (HTTP 403) every worker stops; no bypass is attempted.
    """

    def __init__(self, stopped_message):
        self.lock = Lock()
        self.stopped = Event()
        self.last_request = 0.0
        self.stopped_message = stopped_message

    def check_running(self):
        if self.stopped.is_set():
            raise ValueError(self.stopped_message)

    def wait_turn(self):
        with self.lock:
            self.check_running()
            sleep(max(0, self.last_request + REQUEST_INTERVAL - monotonic()))
            self.check_running()
            self.last_request = monotonic()

    def run_alone(self, download, interval):
        """Run a multi-request download while no other worker sends requests."""
        with self.lock:
            self.check_running()
            sleep(max(0, self.last_request + interval - monotonic()))
            try:
                download()
            finally:
                self.last_request = monotonic()

    def fetch(self, url):
        """Download one statement file through the gate; stop all workers on 403."""
        self.wait_turn()
        try:
            return cached(url, json_response=False)
        except SecAccessDenied:
            self.stopped.set()
            raise


def cache_instance(cik, accession, evidence):
    """Discover the original instance in the SEC filing directory; never guess its contents."""
    base = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/"
    evidence["directory"] = cached(base + "index.json", evidence.get("directory"))
    directory = json.loads(
        verify_reference(evidence["directory"]).read_text(encoding="utf-8")
    )
    candidates = [
        item["name"]
        for item in directory["directory"]["item"]
        if re.fullmatch(r"[A-Za-z0-9_.-]+[.]xml", item["name"])
        and not item["name"].endswith(("_cal.xml", "_def.xml", "_lab.xml", "_pre.xml"))
        and item["name"] != "FilingSummary.xml"
    ]
    # SEC's extracted inline instance ends in _htm.xml. Earlier filings contain one ordinary instance.
    extracted = [name for name in candidates if name.endswith("_htm.xml")]
    candidates = extracted or candidates
    if len(candidates) != 1:
        raise ValueError(f"No unique original XBRL instance: {cik}:{accession}")
    evidence["instance"] = cached(
        base + candidates[0], evidence.get("instance"), json_response=False
    )
    return evidence["instance"]

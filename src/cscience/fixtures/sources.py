"""Resolve local, repository and linked media with a shared, verified download cache."""

from __future__ import annotations

import hashlib
import random
import shutil
import sys
import time
import urllib.error
import urllib.request
import wave
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.client import IncompleteRead
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote, urlparse

from PIL import Image

# Change this only after committing new repository media, then refresh its checksums.
MEDIA_REVISION = "555d597ec9d159c8b4231ecbb20fd482c890e6b6"
MEDIA_URL = f"https://raw.githubusercontent.com/net-cscience/cscience-fixtures/{MEDIA_REVISION}/"
DEFAULT_DOWNLOAD_USER_AGENT = (
    "CScienceFixtures/0.1 (+https://github.com/net-cscience/cscience-fixtures)"
)
_TRANSIENT_HTTP_STATUS_CODES = {429, 500, 502, 503, 504}


@dataclass(frozen=True, slots=True, kw_only=True)
class DownloadOptions:
    """Network and cache policy shared by install and build."""

    repository: Path | None = None
    offline: bool = False
    download_cache_dir: Path | None = None
    request_timeout_seconds: float = 60.0
    request_delay_seconds: float = 1.0
    download_retries: int = 5
    max_retry_after_seconds: float = 300.0
    user_agent: str = DEFAULT_DOWNLOAD_USER_AGENT

    def __post_init__(self):
        if self.request_timeout_seconds <= 0 or self.request_delay_seconds < 0:
            raise ValueError("Timeout must be positive and request delay nonnegative.")
        if self.download_retries < 0 or self.max_retry_after_seconds <= 0:
            raise ValueError("Invalid retry settings.")


def digest(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def validate(path: Path, kind: str, sha256: str) -> None:
    if not path.is_file() or not path.stat().st_size:
        raise ValueError(f"Missing or empty fixture: {path}")
    if sha256 and digest(path) != sha256:
        raise ValueError(f"SHA-256 mismatch for {path.name}")
    if kind == "image":
        with Image.open(path) as image:
            image.verify()
    elif kind == "wav":
        read_wav_info(path)
    elif kind == "video" and not sha256:
        with path.open("rb") as handle:
            head = handle.read(256).lstrip().lower()
        if head.startswith((b"<", b"version https://git-lfs.")):
            raise ValueError(f"Expected a video file at {path}.")


def safe_join(root: Path, relative: str) -> Path:
    base = root.expanduser().resolve()
    candidate = (base / relative).resolve()
    if not candidate.is_relative_to(base) or candidate == base:
        raise ValueError(f"Path escapes the fixture directory: {relative}")
    return candidate


@dataclass(slots=True)
class SourceResolver:
    config: DownloadOptions
    cache_root: Path
    _last_download_at: float | None = field(default=None, init=False)

    def resolve(self, source_type: str, source: str, parent: Path, kind: str, sha256: str) -> Path:
        if source_type == "local":
            path = parent / Path(source).expanduser()
            validate(path, kind, sha256)
            return path.resolve()
        if source_type == "repo":
            root = self.config.repository
            if root is None:
                checkout = Path(__file__).resolve().parents[3]
                if (checkout / "images").is_dir() and (
                    checkout / "src/cscience/fixtures/sources.py"
                ).resolve() == Path(__file__).resolve():
                    root = checkout
            if root is not None:
                path = safe_join(Path(root), source)
                validate(path, kind, sha256)
                return path
            source = MEDIA_URL + quote(source)
        elif source_type != "url":
            raise ValueError(f"Unsupported source type: {source_type}")
        parsed = urlparse(source)
        if parsed.scheme not in ("https", "http") or not parsed.netloc:
            raise ValueError("Expected an HTTP or HTTPS fixture URL.")
        return self._download_source(source, kind, sha256)

    def _download_source(self, url: str, kind: str, sha256: str) -> Path:
        root = self.config.download_cache_dir or self.cache_root
        suffix = Path(urlparse(url).path).suffix.lower()
        if not suffix[1:].isalnum() or len(suffix) > 10:
            suffix = ".img"
        key = hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]
        cache_path = Path(root).expanduser() / f"{key}{suffix}"
        if cache_path.is_file():
            try:
                validate(cache_path, kind, sha256)
                return cache_path
            except (OSError, ValueError) as exc:
                if self.config.offline:
                    raise ValueError(f"Invalid offline cache for {url}: {exc}") from exc

        if self.config.offline:
            raise FileNotFoundError(f"No cached fixture for {url} in offline mode.")
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        accept = {"image": "image/*", "wav": "audio/*", "video": "video/*"}.get(kind, "*/*")
        request = urllib.request.Request(
            url, headers={"User-Agent": self.config.user_agent, "Accept": f"{accept},*/*;q=0.8"}
        )
        for attempt in range(self.config.download_retries + 1):
            self._throttle_downloads()
            retry_after = None
            try:
                with urllib.request.urlopen(
                    request, timeout=self.config.request_timeout_seconds
                ) as response:
                    media_type = response.headers.get_content_type()
                    if media_type in ("text/html", "application/xhtml+xml"):
                        raise ValueError(f"Expected media, received {media_type} from {url}")
                    handle = NamedTemporaryFile(dir=cache_path.parent, suffix=".part", delete=False)
                    temporary = Path(handle.name)
                    try:
                        with handle:
                            shutil.copyfileobj(response, handle)
                        expected = response.headers.get("Content-Length")
                        if expected is not None and temporary.stat().st_size != int(expected):
                            raise IncompleteRead(b"")
                        validate(temporary, kind, sha256)
                        temporary.replace(cache_path)
                    finally:
                        temporary.unlink(missing_ok=True)
                    return cache_path
            except urllib.error.HTTPError as error:
                error.close()
                if error.code not in _TRANSIENT_HTTP_STATUS_CODES:
                    raise RuntimeError(f"HTTP {error.code} while downloading {url}") from error
                retry_after = _parse_retry_after(error.headers.get("Retry-After"))
                last_error = error
            except (urllib.error.URLError, TimeoutError, ConnectionError, IncompleteRead) as error:
                last_error = error
            if attempt == self.config.download_retries:
                raise RuntimeError(f"Download failed for {url}: {last_error}") from last_error
            delay = self._retry_delay_seconds(attempt=attempt + 1, retry_after=retry_after)
            print(f"Retrying {url} in {delay:.1f}s ({last_error})", file=sys.stderr)
            time.sleep(delay)
        raise RuntimeError("Invalid retry settings.")

    def _throttle_downloads(self) -> None:
        delay = self.config.request_delay_seconds

        if delay <= 0:
            return

        now = time.monotonic()

        if self._last_download_at is not None:
            elapsed = now - self._last_download_at
            remaining = delay - elapsed

            if remaining > 0:
                time.sleep(remaining)

        self._last_download_at = time.monotonic()

    def _retry_delay_seconds(
        self,
        *,
        attempt: int,
        retry_after: float | None,
    ) -> float:
        if retry_after is not None:
            if retry_after > self.config.max_retry_after_seconds:
                raise RuntimeError(
                    f"Server requested Retry-After={retry_after:.0f}s, "
                    f"which is above the configured maximum of "
                    f"{self.config.max_retry_after_seconds:.0f}s. "
                    "Run the command later or increase --max-retry-after."
                )

            return retry_after

        base = max(self.config.request_delay_seconds, 1.0)
        exponential = base * (2 ** max(attempt - 1, 0))
        jitter = random.uniform(0.0, min(1.0, exponential * 0.25))

        return min(exponential + jitter, self.config.max_retry_after_seconds)


def read_wav_info(source_path: Path) -> dict[str, int | float | str]:
    try:
        with wave.open(str(source_path), "rb") as audio:
            channels = audio.getnchannels()
            sample_width_bytes = audio.getsampwidth()
            sample_rate_hz = audio.getframerate()
            frame_count = audio.getnframes()
            compression_type = audio.getcomptype()
    except (wave.Error, EOFError, OSError) as error:
        raise ValueError(f"Source is not a valid WAV file: {source_path}") from error

    duration_seconds = frame_count / sample_rate_hz if sample_rate_hz > 0 else 0.0

    return {
        "channels": channels,
        "sample_width_bytes": sample_width_bytes,
        "sample_rate_hz": sample_rate_hz,
        "frame_count": frame_count,
        "duration_seconds": duration_seconds,
        "compression_type": compression_type,
    }


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None

    try:
        return max(float(value), 0.0)
    except ValueError:
        pass

    try:
        retry_time = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None

    if retry_time.tzinfo is None:
        retry_time = retry_time.replace(tzinfo=timezone.utc)

    return max((retry_time - datetime.now(timezone.utc)).total_seconds(), 0.0)

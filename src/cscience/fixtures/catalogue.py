"""Select fixtures from the packaged catalogue or an external CSV or JSON file."""

from __future__ import annotations

import re
import shutil
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlparse

from .manifest import FixtureManifest, column_name
from .sources import DownloadOptions, SourceResolver, digest, validate

DATA = Path(__file__).with_name("data")
CATALOGUE = DATA / "catalogue.csv"
RECIPES = DATA / "fixture-images.csv"
KINDS = ("image", "video", "audio", "metadata", "file")


def tokens(values: str | Iterable[str]) -> tuple[str, ...]:
    if isinstance(values, str):
        values = [values]
    return tuple(
        dict.fromkeys(
            part.strip().casefold()
            for value in values
            for part in re.split("[,;|]", value)
            if part.strip()
        )
    )


def safe_name(value: str) -> str:
    if (
        not value
        or value in {".", ".."}
        or value.endswith((".", " "))
        or re.search(r'[\\/:*?"<>|\x00-\x1f]', value)
        or re.fullmatch(r"(?i:con|prn|aux|nul|com[1-9]|lpt[1-9])", value.split(".")[0])
    ):
        raise ValueError(f"Unsafe fixture name: {value!r}")
    return value


def cells(row: dict) -> dict:
    normalized = {}
    for key, value in row.items():
        if key is None:
            raise ValueError("Too many CSV fields.")
        field = column_name(key)
        if field == "labels" and isinstance(value, list):
            if not all(isinstance(x, str) for x in value):
                raise ValueError("Expected text labels.")
            value = ";".join(value)
        if isinstance(value, (dict, list)):
            raise ValueError(f"Expected a scalar value for {key}.")
        normalized[field] = "" if value is None else str(value).strip()
    return normalized


def flagged(value: str) -> bool:
    if value.lower() in ("1", "yes", "y", "true", "x"):
        return True
    if value.lower() in ("0", "no", "n", "false", "null", "none", "-", ""):
        return False
    raise ValueError(f"Invalid nsfw flag: {value!r}")


@dataclass(frozen=True, slots=True)
class Fixture:
    id: str
    kind: str
    source_type: str
    source: str
    labels: tuple[str, ...]
    sha256: str = ""
    caption: str = ""
    nsfw: bool = False
    provider: str = ""
    author: str = ""
    license: str = ""
    landing_url: str = ""
    classes: str = ""
    notes: str = ""

    @property
    def filename(self) -> str:
        path = urlparse(self.source).path if self.source_type == "url" else self.source
        suffix = Path(path).suffix.lower()
        return safe_name(self.id if self.id.lower().endswith(suffix) else self.id + suffix)

    @classmethod
    def parse(cls, row: dict) -> Fixture:
        identifier = safe_name(row["id"])
        source = row["source"]
        source_type = row["source_type"]
        if not source or source_type not in ("repo", "local", "url"):
            raise ValueError(f"Expected a repo, local or url source for {identifier}.")
        if source_type == "repo" and (
            source.startswith("/") or "\\" in source or ":" in source or ".." in source.split("/")
        ):
            raise ValueError("Expected a repository-relative path.")
        checksum = row.get("sha256", "").lower()
        if (checksum or source_type == "repo") and not re.fullmatch("[0-9a-f]{64}", checksum):
            raise ValueError(f"Expected SHA-256 for {identifier}.")
        kind = row.get("kind") or "file"
        if kind not in KINDS:
            raise ValueError(f"Unsupported fixture kind: {kind}")
        return cls(
            identifier,
            kind,
            source_type,
            source,
            tokens(row.get("labels", "")),
            checksum,
            row.get("caption", ""),
            flagged(row.get("nsfw", "")),
            **{
                k: row.get(k, "")
                for k in ("provider", "author", "license", "landing_url", "classes", "notes")
            },
        )


def select(
    *,
    labels: str | Iterable[str] = (),
    ids: str | Iterable[str] = (),
    kind: str | None = None,
    sources: Path | str | None = None,
    include_nsfw: bool = False,
) -> tuple[Fixture, ...]:
    """Select in manifest order. All labels must match. IDs form an allowlist."""
    path = Path(sources).expanduser() if sources is not None else CATALOGUE
    wanted, allowed = set(tokens(labels)), set(tokens(ids))
    if (labels and not wanted) or (ids and not allowed):
        raise ValueError("Empty label or ID filter.")
    if kind is not None and kind not in KINDS:
        raise ValueError(f"Unsupported fixture kind: {kind}")
    seen = set()
    selected = []
    for index, raw in enumerate(FixtureManifest.read(path).rows, 1):
        try:
            item = Fixture.parse(cells(raw))
            key = item.id.casefold()
            if key in seen:
                raise ValueError(f"Duplicate fixture ID {item.id!r}.")
            seen.add(key)
        except (ValueError, KeyError) as exc:
            raise ValueError(f"Invalid fixture record {index} in {path}: {exc}") from exc
        if (
            (not item.nsfw or include_nsfw)
            and (kind is None or item.kind == kind)
            and (not allowed or key in allowed)
            and wanted.issubset(item.labels)
        ):
            selected.append(item)
    return tuple(selected)


def install(
    output_dir: str | Path,
    *,
    labels: str | Iterable[str] = (),
    ids: str | Iterable[str] = (),
    kind: str | None = None,
    sources: str | Path | None = None,
    include_nsfw: bool = False,
    offline: bool = False,
    repository: Path | str | None = None,
    cache_dir: Path | str | None = None,
    force: bool = False,
    download_retries: int = 5,
    request_timeout_seconds: float = 60.0,
    request_delay_seconds: float = 1.0,
) -> tuple[Path, ...]:
    """Install original files atomically, reusing verified files and the download cache."""
    path = Path(sources).expanduser() if sources is not None else CATALOGUE
    selected = select(labels=labels, ids=ids, kind=kind, sources=path, include_nsfw=include_nsfw)
    if not selected:
        raise ValueError("No fixtures match the requested filters.")
    if len({item.filename.casefold() for item in selected}) != len(selected):
        raise ValueError("Selected fixtures would overwrite each other.")
    root = Path(output_dir).expanduser().resolve()
    options = DownloadOptions(
        repository=Path(repository) if repository else None,
        offline=offline,
        download_cache_dir=Path(cache_dir) if cache_dir else None,
        download_retries=download_retries,
        request_delay_seconds=request_delay_seconds,
        request_timeout_seconds=request_timeout_seconds,
    )
    resolver = SourceResolver(options, Path.cwd() / ".cache/fixture-files")
    root.mkdir(parents=True, exist_ok=True)
    outputs = []
    for item in selected:
        dest = root / item.filename
        if dest.is_symlink() or (dest.exists() and not dest.is_file()):
            raise ValueError(f"Unsafe fixture destination: {dest}")
        outputs.append(dest)
        if item.sha256 and dest.is_file() and digest(dest) == item.sha256:
            continue
        check = "wav" if item.filename.endswith(".wav") else item.kind
        source = resolver.resolve(item.source_type, item.source, path.parent, check, item.sha256)
        if dest.is_file():
            if digest(dest) == digest(source):
                continue
            if not force:
                raise FileExistsError(
                    f"Different file exists at {dest}. Use --force to replace it."
                )
        handle = NamedTemporaryFile(dir=root, delete=False, suffix=".part")
        temp = Path(handle.name)
        try:
            with handle, source.open("rb") as stream:
                shutil.copyfileobj(stream, handle)
            validate(temp, check, item.sha256)
            temp.replace(dest)
        finally:
            temp.unlink(missing_ok=True)
    return tuple(outputs)

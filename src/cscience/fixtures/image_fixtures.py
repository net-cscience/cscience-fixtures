from __future__ import annotations

import base64
import json
import shutil
import sys
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Literal

from PIL import Image, ImageOps

from .catalogue import DATA, RECIPES, Fixture, cells, safe_name, select, tokens
from .manifest import FixtureManifest, column_name
from .sources import DownloadOptions, SourceResolver, read_wav_info, safe_join

SourceType = Literal["local", "url", "repo"]
ImageOutputFormat = Literal["jpg", "png"]
OutputFormat = Literal["jpg", "png", "wav"]
SerializedOutputFormat = Literal["base_64.txt", "fixture.json"]
SmallImageMode = Literal["error", "skip", "upscale"]
ErrorMode = Literal["fail-fast", "collect", "ignore"]

_TRUE_VALUES = {"1", "true", "yes", "y", "x"}
_FALSE_VALUES = {"", "0", "false", "no", "n", "none", "null", "-"}


@dataclass(frozen=True, slots=True)
class Resolution:
    width: int
    height: int

    @classmethod
    def parse(cls, value: str) -> "Resolution":
        normalized = value.strip().lower().replace("×", "x")
        normalized = normalized.split("(", maxsplit=1)[0].strip(" _\t")
        parts = [part.strip(" _\t") for part in normalized.split("x")]

        if len(parts) != 2:
            raise ValueError(f"Invalid resolution column: {value}")

        try:
            width = int(parts[0])
            height = int(parts[1])
        except ValueError as error:
            raise ValueError(f"Invalid resolution column: {value}") from error

        if width <= 0 or height <= 0:
            raise ValueError(f"Resolution must be positive: {value}")

        return cls(width=width, height=height)

    @property
    def filename(self) -> str:
        return f"{self.width}x{self.height}"

    @property
    def aspect_ratio(self) -> float:
        return self.width / self.height

    @property
    def aspect_name(self) -> str:
        if self.width == self.height:
            return "1_1"

        ratio = self.aspect_ratio

        if abs(ratio - 16 / 9) < 0.01:
            return "16_9"

        if abs(ratio - 4 / 3) < 0.01:
            return "4_3"

        raise ValueError(
            f"Unsupported aspect ratio for {self.filename}. "
            "Supported aspects are 16:9, 4:3, and 1:1."
        )


@dataclass(frozen=True, slots=True)
class ImageFixtureRow:
    identifier: str
    package: str
    source_type: SourceType
    source: str
    resolutions: tuple[Resolution, ...]
    goal_format: OutputFormat | None
    goal_format_serialized: SerializedOutputFormat | None
    labels: tuple[str, ...] = ()
    sha256: str = ""
    nsfw: bool = False
    in_source_resolution: bool = False
    anchor_x: float = 0.5
    anchor_y: float = 0.5
    license: str = ""
    author: str = ""
    landing_url: str = ""
    provider: str = ""
    classes: str = ""
    notes: str = ""

    @classmethod
    def from_csv_row(cls, row: dict[str, str]) -> "ImageFixtureRow":
        normalized_row = cells(row)

        identifier = _require(normalized_row, "id")
        package = _require(normalized_row, "package")
        source_type = _require(normalized_row, "source_type")
        source = _require(normalized_row, "source")

        fixture = Fixture.parse(normalized_row)
        safe_name(package)
        goal_format = _parse_goal_format(normalized_row, identifier)
        goal_format_serialized = _parse_serialized_goal_format(
            normalized_row,
            identifier,
        )
        resolutions = _selected_resolutions(normalized_row)
        in_source_resolution = _parse_bool(
            normalized_row,
            "in_source_resolution",
            identifier,
        )

        if goal_format in {"jpg", "png"} and not resolutions and not in_source_resolution:
            raise ValueError(
                f"No output resolutions selected for row {identifier}, but "
                f"goal_format is {goal_format!r}."
            )

        if goal_format == "wav" and (resolutions or in_source_resolution):
            raise ValueError(
                f"Image resolution options are not supported for WAV row {identifier}."
            )

        if goal_format is None and goal_format_serialized is None:
            raise ValueError(
                f"Neither goal_format nor goal_format_serialized is set for row {identifier}."
            )

        return cls(
            identifier=identifier,
            package=package,
            source_type=source_type,  # type: ignore[arg-type]
            source=source,
            resolutions=resolutions,
            goal_format=goal_format,
            goal_format_serialized=goal_format_serialized,
            nsfw=fixture.nsfw,
            labels=fixture.labels,
            sha256=fixture.sha256,
            in_source_resolution=in_source_resolution,
            anchor_x=_parse_anchor(normalized_row, "anchor_x", identifier),
            anchor_y=_parse_anchor(normalized_row, "anchor_y", identifier),
            license=normalized_row.get("license", ""),
            author=normalized_row.get("author", ""),
            landing_url=normalized_row.get("landing_url", ""),
            provider=normalized_row.get("provider", ""),
            classes=normalized_row.get("classes", ""),
            notes=normalized_row.get("notes", ""),
        )


@dataclass(frozen=True, slots=True)
class ImageFixtureConfig(DownloadOptions):
    sources_csv: Path | None = None
    workspace_root: Path = field(default_factory=Path.cwd)
    output_format_override: OutputFormat | None = None
    jpeg_quality: int = 95
    small_image_mode: SmallImageMode = "error"
    package_filter: str | None = None
    output_dir: Path | None = None
    include_nsfw: bool = False
    update_source_info: bool = False

    error_mode: ErrorMode = "fail-fast"
    labels: tuple[str, ...] = ()
    ids: tuple[str, ...] = ()
    sizes: tuple[str, ...] = ()


@dataclass(slots=True)
class ImageFixtureBuilder:
    config: ImageFixtureConfig
    _resolver: SourceResolver = field(init=False)
    _source_info_updates: dict[
        tuple[str, str, str],
        dict[str, str],
    ] = field(default_factory=dict)

    def __post_init__(self):
        if not 1 <= self.config.jpeg_quality <= 100:
            raise ValueError("JPEG quality must be between 1 and 100.")
        self._resolver = SourceResolver(
            self.config, self.config.workspace_root / ".cache/fixture-files"
        )

    def run(self) -> tuple[Path, ...]:
        if self.config.update_source_info and not self.config.sources_csv:
            raise ValueError("Updating source information requires an explicit --sources manifest.")
        rows = self._read_rows()
        if not rows:
            raise ValueError("No fixture rows selected.")

        failures: list[str] = []
        outputs = []
        self._source_info_updates.clear()
        for row in rows:
            print(f"Building fixtures for {row.package}/{row.identifier}...")

            try:
                source_info, directory = self._build_row(row)
                outputs.append(directory)

                if self.config.update_source_info and source_info:
                    key = (row.package, row.identifier, row.source)
                    self._source_info_updates[key] = source_info
            except Exception as error:
                message = f"{row.package}/{row.identifier}: {error}"
                failures.append(message)

                if self.config.error_mode == "fail-fast":
                    raise

                print(f"[ERROR] {message}", file=sys.stderr)

        if self.config.update_source_info and self._source_info_updates:
            FixtureManifest.read(self.config.sources_csv).update_source_info(
                self._source_info_updates
            )

        if failures:
            print("", file=sys.stderr)
            print("Fixture build finished with errors:", file=sys.stderr)

            for failure in failures:
                print(f"  - {failure}", file=sys.stderr)

            if self.config.error_mode == "collect":
                raise RuntimeError(
                    f"Fixture build failed for {len(failures)} row(s). See the error summary above."
                )

        return tuple(outputs)

    def _build_row(self, row: ImageFixtureRow) -> tuple[dict[str, str], Path]:
        output_format = self.config.output_format_override or row.goal_format
        output_root = self._resolve_output_root(row.package, output_format)
        fixture_output_dir = safe_join(output_root, row.identifier)
        source_path = self._resolver.resolve(
            row.source_type,
            row.source,
            self.config.sources_csv.parent if self.config.sources_csv else DATA,
            "image" if output_format in {"jpg", "png"} else output_format or "file",
            row.sha256,
        )
        fixture_output_dir.mkdir(parents=True, exist_ok=True)

        metadata: dict[str, object] = {
            "id": row.identifier,
            "package": row.package,
            "source_type": row.source_type,
            "source": row.source,
            "labels": row.labels,
            "sha256": row.sha256,
            "license": row.license,
            "author": row.author,
            "landing_url": row.landing_url,
            "provider": row.provider,
            "classes": row.classes,
            "notes": row.notes,
            "nsfw": row.nsfw,
            "in_source_resolution": row.in_source_resolution,
            "goal_format": output_format,
            "goal_format_serialized": row.goal_format_serialized,
        }

        source_info: dict[str, str] = {}

        if output_format in {"jpg", "png"}:
            source_info.update(
                self._build_image_fixture(
                    row=row,
                    source_path=source_path,
                    fixture_output_dir=fixture_output_dir,
                    output_format=output_format,
                    metadata=metadata,
                )
            )
        elif output_format == "wav":
            source_info.update(
                self._build_wav_fixture(
                    row=row,
                    source_path=source_path,
                    fixture_output_dir=fixture_output_dir,
                    metadata=metadata,
                )
            )
        elif output_format is not None:
            raise ValueError(f"Unsupported output format: {output_format}")

        if row.goal_format_serialized is not None:
            serialized_path = fixture_output_dir / row.goal_format_serialized
            as_json = row.goal_format_serialized == "fixture.json"
            serialized_path.write_text(
                serialize_fixture(source_path, as_json=as_json), encoding="ascii"
            )
            metadata["serialized_output"] = {
                "format": "json" if as_json else "base64",
                "path": serialized_path.name,
            }

        (fixture_output_dir / "metadata.json").write_text(
            json.dumps(metadata, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

        return source_info, fixture_output_dir

    def _build_image_fixture(
        self,
        *,
        row: ImageFixtureRow,
        source_path: Path,
        fixture_output_dir: Path,
        output_format: ImageOutputFormat,
        metadata: dict[str, object],
    ) -> dict[str, str]:
        with Image.open(source_path) as raw_image:
            image = ImageOps.exif_transpose(raw_image).convert("RGB")

        metadata["media_type"] = "image"
        metadata["source_size"] = {
            "width": image.width,
            "height": image.height,
        }
        metadata["anchor"] = {
            "x": row.anchor_x,
            "y": row.anchor_y,
        }
        metadata["outputs"] = {}

        if row.resolutions:
            metadata["outputs"] = self._build_image_outputs(
                row=row,
                image=image,
                image_output_dir=fixture_output_dir,
                output_format=output_format,
            )

        if row.in_source_resolution:
            metadata["source_resolution_output"] = self._build_source_resolution_output(
                image=image,
                image_output_dir=fixture_output_dir,
                output_format=output_format,
            )

        return {
            "source_resolution": f"{image.width}x{image.height}",
        }

    def _build_wav_fixture(
        self,
        *,
        row: ImageFixtureRow,
        source_path: Path,
        fixture_output_dir: Path,
        metadata: dict[str, object],
    ) -> dict[str, str]:
        audio_info = read_wav_info(source_path)
        output_file = fixture_output_dir / f"{row.identifier}.wav"
        shutil.copyfile(source_path, output_file)

        metadata["media_type"] = "audio"
        metadata["source_audio"] = audio_info
        metadata["audio_output"] = {
            "format": "wav",
            "path": output_file.name,
        }

        return {
            "source_sample_rate": str(audio_info["sample_rate_hz"]),
            "source_channels": str(audio_info["channels"]),
            "source_duration_seconds": f"{audio_info['duration_seconds']:.6f}",
        }

    def _build_source_resolution_output(
        self,
        *,
        image: Image.Image,
        image_output_dir: Path,
        output_format: ImageOutputFormat,
    ) -> dict[str, str]:
        resolution = f"{image.width}x{image.height}"
        output_file = image_output_dir / "source" / f"{resolution}.{output_format}"
        output_file.parent.mkdir(parents=True, exist_ok=True)
        self._save_image(image, output_file, output_format)

        return {
            "resolution": resolution,
            "path": str(output_file.relative_to(image_output_dir)),
        }

    def _build_image_outputs(
        self,
        *,
        row: ImageFixtureRow,
        image: Image.Image,
        image_output_dir: Path,
        output_format: ImageOutputFormat,
    ) -> dict[str, object]:
        outputs: dict[str, object] = {}
        grouped = self._group_by_aspect(row.resolutions)

        for aspect_name, resolutions in grouped.items():
            aspect_ratio = resolutions[0].aspect_ratio

            crop_box = self._compute_crop_box(
                image_size=image.size,
                aspect_ratio=aspect_ratio,
                anchor_x=row.anchor_x,
                anchor_y=row.anchor_y,
            )

            crop = image.crop(crop_box)
            files: list[dict[str, str]] = []

            for resolution in sorted(
                resolutions,
                key=lambda item: item.width * item.height,
                reverse=True,
            ):
                if self._would_upscale(crop, resolution):
                    match self.config.small_image_mode:
                        case "error":
                            raise ValueError(
                                f"Source {row.identifier} is too small for "
                                f"{resolution.filename}. "
                                f"Crop size is {crop.width}x{crop.height}. "
                                "Use --on-small skip or --on-small upscale."
                            )
                        case "skip":
                            print(
                                f"Skipping {row.identifier}/{resolution.filename}: "
                                f"crop size is {crop.width}x{crop.height}."
                            )
                            continue
                        case "upscale":
                            pass

                output_file = (
                    image_output_dir / aspect_name / f"{resolution.filename}.{output_format}"
                )
                output_file.parent.mkdir(parents=True, exist_ok=True)

                resized = crop.resize(
                    (resolution.width, resolution.height),
                    Image.Resampling.LANCZOS,
                )
                self._save_image(resized, output_file, output_format)

                files.append(
                    {
                        "resolution": resolution.filename,
                        "path": str(output_file.relative_to(image_output_dir)),
                    }
                )

            outputs[aspect_name] = {
                "crop_box": {
                    "left": crop_box[0],
                    "top": crop_box[1],
                    "right": crop_box[2],
                    "bottom": crop_box[3],
                },
                "crop_size": {
                    "width": crop_box[2] - crop_box[0],
                    "height": crop_box[3] - crop_box[1],
                },
                "files": files,
            }

        return outputs

    def _resolve_output_root(self, package: str, output_format: OutputFormat | None) -> Path:
        if self.config.output_dir is not None:
            return self.config.output_dir.expanduser().resolve()
        root = self.config.workspace_root.expanduser().resolve()
        package_dir = root / "packages" / package
        if not package_dir.is_dir():
            package_dir = root / package
        if not package_dir.is_dir():
            raise FileNotFoundError(f"Could not find {package} under {root}. Specify --out-dir.")
        fixture_directory = "audio-gen" if output_format == "wav" else "images-gen"
        return safe_join(root, str(package_dir / "tests" / "fixtures" / fixture_directory))

    def _read_rows(self) -> list[ImageFixtureRow]:
        manifest = FixtureManifest.read(self.config.sources_csv or RECIPES)
        catalogue = (
            None if self.config.sources_csv else {f.id: f for f in select(include_nsfw=True)}
        )
        rows = []
        destinations = set()
        wanted, ids = set(tokens(self.config.labels)), set(tokens(self.config.ids))
        sizes = {Resolution.parse(x) for x in self.config.sizes}
        first_record = 1 if manifest.columns is None else 2
        for number, raw_row in enumerate(manifest.rows, start=first_record):
            try:
                normalized = _recipe_cells(raw_row)
                if catalogue is not None:
                    record = asdict(catalogue[normalized["id"]])
                    record["labels"] = list(record["labels"])
                    normalized.update(cells(record))
                if self.config.package_filter and self.config.package_filter != normalized.get(
                    "package"
                ):
                    continue
                if (
                    _parse_bool(normalized, "nsfw", normalized.get("id", str(number)))
                    and not self.config.include_nsfw
                ):
                    continue
                if (ids and normalized.get("id", "").casefold() not in ids) or not wanted.issubset(
                    tokens(normalized.get("labels", ""))
                ):
                    continue
                row = ImageFixtureRow.from_csv_row(normalized)
                if sizes:
                    if not sizes.issubset(row.resolutions):
                        raise ValueError(f"Requested size unavailable for {row.identifier}")
                    row = replace(
                        row,
                        resolutions=tuple(r for r in row.resolutions if r in sizes),
                        in_source_resolution=False,
                    )
                key = (
                    None if self.config.output_dir else row.package.casefold(),
                    row.identifier.casefold(),
                )
                if key in destinations:
                    raise ValueError(f"Duplicate output {row.identifier}. Select one --package.")
                destinations.add(key)
                rows.append(row)
            except (KeyError, ValueError) as error:
                raise ValueError(
                    f"Invalid fixture record {number} in {manifest.path}: {error}"
                ) from error
        return rows

    def _save_image(
        self,
        image: Image.Image,
        output_file: Path,
        output_format: ImageOutputFormat,
    ) -> None:
        match output_format:
            case "jpg":
                image.save(
                    output_file,
                    format="JPEG",
                    quality=self.config.jpeg_quality,
                    optimize=True,
                )
            case "png":
                image.save(output_file, format="PNG", optimize=True)
            case _:
                raise ValueError(f"Unsupported output format: {output_format}")

    @staticmethod
    def _group_by_aspect(
        resolutions: tuple[Resolution, ...],
    ) -> dict[str, list[Resolution]]:
        grouped: dict[str, list[Resolution]] = {}

        for resolution in resolutions:
            grouped.setdefault(resolution.aspect_name, []).append(resolution)

        return grouped

    @staticmethod
    def _compute_crop_box(
        image_size: tuple[int, int],
        aspect_ratio: float,
        anchor_x: float,
        anchor_y: float,
    ) -> tuple[int, int, int, int]:
        image_width, image_height = image_size

        anchor_x = min(max(anchor_x, 0.0), 1.0)
        anchor_y = min(max(anchor_y, 0.0), 1.0)

        image_ratio = image_width / image_height

        if image_ratio >= aspect_ratio:
            crop_height = image_height
            crop_width = round(crop_height * aspect_ratio)
        else:
            crop_width = image_width
            crop_height = round(crop_width / aspect_ratio)

        center_x = round(anchor_x * image_width)
        center_y = round(anchor_y * image_height)

        left = center_x - crop_width // 2
        top = center_y - crop_height // 2

        left = min(max(left, 0), image_width - crop_width)
        top = min(max(top, 0), image_height - crop_height)

        return left, top, left + crop_width, top + crop_height

    @staticmethod
    def _would_upscale(image: Image.Image, resolution: Resolution) -> bool:
        return resolution.width > image.width or resolution.height > image.height


def build_fixtures(
    package: str,
    *,
    workspace_root: Path | str | None = None,
    output_dir: Path | str | None = None,
    sources: Path | str | None = None,
    labels: str | Iterable[str] = (),
    ids: str | Iterable[str] = (),
    sizes: Iterable[str] = (),
    small_image_mode: SmallImageMode = "error",
    offline: bool = False,
    repository: Path | str | None = None,
    cache_dir: Path | str | None = None,
    include_nsfw: bool = False,
) -> tuple[Path, ...]:
    """Prepare one package's test fixtures and return the generated directories."""
    config = ImageFixtureConfig(
        sources_csv=Path(sources) if sources is not None else None,
        package_filter=safe_name(package),
        workspace_root=Path(workspace_root) if workspace_root else Path.cwd(),
        output_dir=Path(output_dir) if output_dir else None,
        labels=tokens(labels),
        ids=tokens(ids),
        sizes=tokens(sizes),
        small_image_mode=small_image_mode,
        offline=offline,
        repository=Path(repository) if repository else None,
        download_cache_dir=Path(cache_dir) if cache_dir else None,
        include_nsfw=include_nsfw,
    )
    return ImageFixtureBuilder(config).run()


def serialize_fixture(source: Path, *, as_json: bool = False) -> str:
    encoded = base64.b64encode(source.read_bytes()).decode("ascii")
    if as_json:
        return json.dumps({"encoding": "base64", "data": encoded}) + "\n"
    return encoded + "\n"


def _recipe_cells(record: dict) -> dict[str, str]:
    fields = dict(record)
    for key in record:
        if key is not None and column_name(key) == "resolutions":
            sizes = fields.pop(key)
            if not isinstance(sizes, list) or not all(isinstance(size, str) for size in sizes):
                raise ValueError("resolutions must be an array of strings such as 640x480.")
            for size in sizes:
                fields[Resolution.parse(size).filename] = "1"
    return cells(fields)


def _require(row: dict[str, str], key: str) -> str:
    value = row.get(key, "").strip()

    if not value:
        raise ValueError(f"Missing required fixture field: {key}")

    return value


def _parse_bool(row: dict[str, str], key: str, identifier: str) -> bool:
    value = row.get(key, "").strip().lower()

    if value in _TRUE_VALUES:
        return True

    if value in _FALSE_VALUES:
        return False

    raise ValueError(f"Invalid boolean value for {key} in row {identifier}: {value!r}")


def _parse_anchor(row: dict[str, str], key: str, identifier: str) -> float:
    value = row.get(key, "").strip()

    if not value:
        return 0.5

    normalized = value.replace(",", ".")

    try:
        anchor = float(normalized)
    except ValueError as error:
        raise ValueError(f"Invalid {key} for row {identifier}: {value}") from error

    if not 0.0 <= anchor <= 1.0:
        raise ValueError(f"{key} must be between 0.0 and 1.0 for row {identifier}")

    return anchor


def _parse_goal_format(
    row: dict[str, str],
    identifier: str,
) -> OutputFormat | None:
    value = row.get("goal_format", "").strip().lower()

    if value in _FALSE_VALUES:
        return None

    if value == "jpeg":
        return "jpg"

    if value not in {"jpg", "png", "wav"}:
        raise ValueError(
            f"Invalid goal_format for row {identifier}: {value!r}. "
            "Supported values are jpg, png, wav, or None."
        )

    return value  # type: ignore[return-value]


def _parse_serialized_goal_format(
    row: dict[str, str],
    identifier: str,
) -> SerializedOutputFormat | None:
    value = row.get("goal_format_serialized", "").strip().lower()

    if value in _FALSE_VALUES:
        return None

    if value in {"base64.txt", "base_64", "base64"}:
        value = "base_64.txt"

    if value in {"json", "fixture.json"}:
        return "fixture.json"

    if value != "base_64.txt":
        raise ValueError(
            f"Invalid goal_format_serialized for row {identifier}: {value!r}. "
            "Supported values are base_64.txt, json, or None."
        )

    return "base_64.txt"


def _selected_resolutions(row: dict[str, str]) -> tuple[Resolution, ...]:
    reserved_columns = {
        "id",
        "package",
        "source_type",
        "source",
        "anchor_x",
        "anchor_y",
        "license",
        "author",
        "landing_url",
        "provider",
        "classes",
        "notes",
        "nsfw",
        "goal_format",
        "goal_format_serialized",
        "source_resolution",
        "source_sample_rate",
        "source_channels",
        "source_duration_seconds",
        "in_source_resolution",
        "swap_sides",
        "labels",
        "sha256",
        "kind",
        "caption",
    }

    selected: list[Resolution] = []

    for column, value in row.items():
        if column in reserved_columns or not column:
            continue

        if value.strip().lower() not in _TRUE_VALUES:
            continue

        selected.append(Resolution.parse(column))

    return tuple(selected)

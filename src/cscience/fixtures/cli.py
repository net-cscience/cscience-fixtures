"""Select, install, and build media fixtures."""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .catalogue import KINDS, install, select, tokens
from .image_fixtures import ImageFixtureBuilder, ImageFixtureConfig, serialize_fixture
from .sources import DEFAULT_DOWNLOAD_USER_AGENT


def _filter(value: str) -> str:
    if not tokens(value):
        raise argparse.ArgumentTypeError("Enter a nonempty filter.")
    return value


def _selection(parser: argparse.ArgumentParser, *, build: bool = False) -> None:
    parser.add_argument(
        "--sources",
        type=Path,
        help="Custom CSV or JSON " + ("build manifest." if build else "catalogue."),
    )
    parser.add_argument(
        "--label",
        action="append",
        type=_filter,
        default=[],
        help="Require a label. Repeat to match all supplied labels.",
    )
    parser.add_argument(
        "--id",
        action="append",
        type=_filter,
        default=[],
        help="Select an ID. Repeat for additional IDs.",
    )
    parser.add_argument("--nsfw", action="store_true", help="Include explicitly flagged rows.")
    if not build:
        parser.add_argument("--kind", choices=KINDS)


def _downloads(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--repository", type=Path, help="Local cscience-fixtures checkout for repository assets."
    )
    parser.add_argument(
        "--offline", action="store_true", help="Allow only local files and verified cache hits."
    )
    parser.add_argument("--cache-dir", "--download-cache-dir", type=Path)
    parser.add_argument("--request-timeout", type=float, default=60)
    parser.add_argument("--request-delay", type=float, default=1)
    parser.add_argument("--download-retries", type=int, default=5)


def _filters(args: argparse.Namespace) -> dict:
    return dict(
        sources=args.sources, labels=args.label, ids=args.id, kind=args.kind, include_nsfw=args.nsfw
    )


def _list(args: argparse.Namespace) -> None:
    rows = select(**_filters(args))
    if args.json:
        print(json.dumps([asdict(f) for f in rows], ensure_ascii=False, indent=2))
        return
    for item in rows:
        print(item.id, item.kind, item.source_type, ",".join(item.labels), item.source, sep="\t")


def _install(args: argparse.Namespace) -> None:
    for path in install(
        args.out_dir,
        **_filters(args),
        force=args.force,
        repository=args.repository,
        offline=args.offline,
        cache_dir=args.cache_dir,
        download_retries=args.download_retries,
        request_timeout_seconds=args.request_timeout,
        request_delay_seconds=args.request_delay,
    ):
        print(path)


def run_to_base64(args: argparse.Namespace) -> None:
    source = args.image.expanduser()
    as_json = args.format == "json"
    out = (args.out or source.with_suffix(".json" if as_json else ".txt")).expanduser()
    if out.resolve() == source.resolve():
        raise ValueError(f"Fixture output would overwrite the source: {source}")
    encoded = serialize_fixture(source, as_json=as_json)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(encoded, encoding="ascii")


def run_build_image_fixtures(args: argparse.Namespace) -> None:
    config = ImageFixtureConfig(
        sources_csv=args.sources.expanduser() if args.sources else None,
        workspace_root=args.workspace_root.expanduser(),
        output_format_override=args.format,
        jpeg_quality=args.jpeg_quality,
        small_image_mode=args.on_small,
        package_filter=args.package,
        output_dir=args.out_dir,
        include_nsfw=args.nsfw,
        update_source_info=args.update_source_info,
        error_mode=args.on_error,
        download_cache_dir=args.cache_dir,
        request_timeout_seconds=args.request_timeout,
        request_delay_seconds=args.request_delay,
        download_retries=args.download_retries,
        max_retry_after_seconds=args.max_retry_after,
        user_agent=args.user_agent,
        repository=args.repository,
        offline=args.offline,
        labels=tuple(args.label),
        ids=tuple(args.id),
        sizes=tuple(args.size),
    )
    ImageFixtureBuilder(config).run()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fixtures", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list", help="Inspect catalogue rows without downloading files.")
    _selection(listing)
    listing.add_argument("--json", action="store_true", help="Show all fields as JSON.")
    listing.set_defaults(handler=_list)
    installer = commands.add_parser(
        "install", help="Install selected originals, keeping their file extensions."
    )
    _selection(installer)
    _downloads(installer)
    installer.add_argument("--out-dir", "--output", "-o", type=Path, required=True)
    installer.add_argument("--force", action="store_true", help="Replace conflicting files.")
    installer.set_defaults(handler=_install)
    add_build_image_fixtures_parser(commands)
    add_to_base64_parser(commands)
    return parser


def add_to_base64_parser(subparsers: Any, *, aliases: tuple[str, ...] = ("to_base64",)) -> None:
    parser = subparsers.add_parser(
        "to-base64",
        aliases=aliases,
        help="Encode a file as a base64 text or JSON fixture.",
    )

    parser.add_argument(
        "--image",
        type=Path,
        required=True,
        help="Input file to encode.",
    )

    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Output file. Defaults to the input filename with the selected suffix.",
    )

    parser.add_argument(
        "--format", choices=("txt", "json"), default="txt", help="Serialized fixture format."
    )
    parser.set_defaults(handler=run_to_base64)


def add_build_image_fixtures_parser(subparsers: Any, *, name: str = "build") -> None:
    parser = subparsers.add_parser(
        name,
        aliases=["build-fixtures", "build-image-fixtures", "build_image_fixtures"]
        if name == "build"
        else [],
        help="Build crops, WAV files and serialized fixtures for a package.",
    )
    _selection(parser, build=True)
    _downloads(parser)
    parser.add_argument(
        "--size",
        action="append",
        default=[],
        help="Limit image output to a recipe size e.g. 640x480. Repeatable.",
    )
    parser.add_argument("--max-retry-after", type=float, default=300)
    parser.add_argument("--user-agent", default=DEFAULT_DOWNLOAD_USER_AGENT)
    parser.add_argument(
        "--workspace-root",
        "--root",
        type=Path,
        default=Path.cwd(),
        help="Workspace root. Defaults to the current working directory.",
    )

    parser.add_argument(
        "--package",
        default=None,
        help="Optional package filter. If omitted, all manifest rows are processed.",
    )

    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help=(
            "Optional output override. If omitted, files are written to "
            "<package>/tests/fixtures/images-gen."
        ),
    )

    parser.add_argument(
        "--format",
        choices=["jpg", "png", "wav"],
        default=None,
        help=("Optional output-format override. If omitted, each row uses its goal format column."),
    )

    parser.add_argument(
        "--update-source-info",
        action="store_true",
        help=(
            "Write detected source information, such as the EXIF-corrected "
            "source resolution, back to the source manifest."
        ),
    )

    parser.add_argument(
        "--jpeg-quality",
        type=int,
        default=95,
        help="JPEG quality for JPG outputs. Must be between 1 and 100.",
    )

    parser.add_argument(
        "--on-small",
        choices=["error", "skip", "upscale"],
        default="error",
        help="What to do if the source crop is smaller than a requested output.",
    )

    parser.add_argument(
        "--on-error",
        choices=["fail-fast", "collect", "ignore"],
        default="fail-fast",
        help=(
            "How row failures are handled. 'fail-fast' aborts immediately, "
            "'collect' processes all rows and fails at the end, and 'ignore' "
            "processes all rows and returns success."
        ),
    )

    parser.set_defaults(handler=run_build_image_fixtures)


def main(argv: Sequence[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args.handler(args)
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")


if __name__ == "__main__":
    main()

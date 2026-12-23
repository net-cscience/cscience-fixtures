"""Prepare a captioned ImageFolder directory for a Stable Diffusion experiment."""

import argparse
import json
from pathlib import Path

from cscience.fixtures import install, select


def prepare(output: Path, labels: list[str], *, offline: bool, repository: Path | None) -> int:
    required = ["stable-diffusion", *labels]
    rows = select(labels=required, kind="image")
    if not rows or any(not row.caption for row in rows):
        raise ValueError("Select a nonempty set of captioned images.")
    expected = {row.filename for row in rows} | {"metadata.jsonl"}
    if output.exists() and any(p.name not in expected for p in output.iterdir()):
        raise ValueError("Use a fresh output directory for a different selection.")
    paths = install(output, labels=required, kind="image", offline=offline, repository=repository)
    records = [
        json.dumps({"file_name": path.name, "text": row.caption}, ensure_ascii=False)
        for row, path in zip(rows, paths, strict=True)
    ]
    (output / "metadata.jsonl").write_text("\n".join(records) + "\n", encoding="utf-8")
    return len(paths)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument(
        "--label", action="append", help="Additional required label. Defaults to smoke."
    )
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--repository", type=Path)
    args = parser.parse_args()
    count = prepare(
        args.output, args.label or ["smoke"], offline=args.offline, repository=args.repository
    )
    print(f"Prepared {count} image-caption pairs in {args.output}.")

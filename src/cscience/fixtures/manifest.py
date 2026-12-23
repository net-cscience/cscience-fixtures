"""Read fixture source records and update their measured media properties."""

import codecs
import csv
import json
import stat
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile


def column_name(value: str) -> str:
    return value.strip().lower().replace(" ", "_").replace("-", "_").replace("×", "x")


@dataclass
class FixtureManifest:
    path: Path
    rows: list[dict]
    columns: list[str] | None
    encoding: str

    @classmethod
    def read(cls, path: Path) -> "FixtureManifest":
        with path.open("rb") as handle:
            encoding = "utf-8-sig" if handle.read(3) == codecs.BOM_UTF8 else "utf-8"
        with path.open(encoding=encoding, newline="") as handle:
            if path.suffix.lower() == ".json":
                try:
                    rows = json.load(handle)
                except json.JSONDecodeError as error:
                    raise ValueError(f"Invalid fixture JSON in {path}: {error}") from error
                if not isinstance(rows, list):
                    raise ValueError(f"Expected an array of fixture records in {path}.")
                for index, row in enumerate(rows, start=1):
                    if not isinstance(row, dict):
                        raise ValueError(
                            f"Expected an object for fixture record {index} in {path}."
                        )
                return cls(path, rows, None, encoding)

            reader = csv.DictReader(handle)
            if reader.fieldnames is None:
                raise ValueError(f"Fixture CSV has no header: {path}")
            return cls(path, list(reader), list(reader.fieldnames), encoding)

    def update_source_info(self, updates: dict[tuple[str, str, str], dict[str, str]]) -> None:
        updated = 0
        for row in self.rows:
            fields = {column_name(key): key for key in row if key is not None}
            identity = tuple(
                str(row.get(fields.get(key), "")).strip() for key in ("package", "id", "source")
            )
            if identity not in updates:
                continue

            for field, value in updates[identity].items():
                if self.columns is None:
                    key = fields.get(field, field)
                    if field == "source_duration_seconds":
                        row[key] = float(value)
                    elif field in {"source_sample_rate", "source_channels"}:
                        row[key] = int(value)
                    else:
                        row[key] = value
                else:
                    key = fields.get(field, field.replace("_", "-"))
                    if key not in self.columns:
                        self.columns.append(key)
                    row[key] = value
            updated += 1

        # Replace only after the complete document is written, including on Windows.
        handle = NamedTemporaryFile(
            dir=self.path.parent, delete=False, mode="w", encoding=self.encoding, newline=""
        )
        temporary = Path(handle.name)
        try:
            with handle:
                if self.columns is None:
                    json.dump(self.rows, handle, indent=2, ensure_ascii=False)
                    handle.write("\n")
                else:
                    writer = csv.DictWriter(handle, fieldnames=self.columns)
                    writer.writeheader()
                    writer.writerows(self.rows)
            temporary.chmod(stat.S_IMODE(self.path.stat().st_mode))
            temporary.replace(self.path)
        finally:
            temporary.unlink(missing_ok=True)
        print(f"Updated source information for {updated} fixture row(s) in {self.path}.")

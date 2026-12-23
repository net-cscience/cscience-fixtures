import base64
import csv
import json
import shutil
import subprocess
import sysconfig
import wave

import pytest
from PIL import Image


def run(*args, command="fixtures", cwd=None, check=True):
    script = shutil.which(command, path=sysconfig.get_path("scripts"))
    assert script is not None, f"Install cscience-fixtures to run {command}"
    return subprocess.run(
        [script, *map(str, args)], cwd=cwd, text=True, capture_output=True, check=check
    )


def test_tools_and_existing_entry_points(tmp_path):
    for command in ("to-base64", "build", "list", "install"):
        assert command in run("--help").stdout
        assert "--help" in run(command, "--help").stdout
    assert run(check=False).returncode == 2

    source = tmp_path / "source.bin"
    source.write_bytes(b"\0fixture\xff")
    run("to-base64", "--image", source)
    assert base64.b64decode(source.with_suffix(".txt").read_text()) == source.read_bytes()
    run("to-base64", "--image", source, "--format", "json")
    payload = json.loads(source.with_suffix(".json").read_text())
    assert (
        payload["encoding"] == "base64" and base64.b64decode(payload["data"]) == source.read_bytes()
    )
    run("to_base64", "--image", source, command="cscience-fixtures")


@pytest.mark.parametrize("ext", ["csv", "json"])
def test_build_and_update_manifest(tmp_path, ext):
    package = "cscience-feature-test"
    (tmp_path / "packages" / package).mkdir(parents=True)
    sources = tmp_path / "sources"
    sources.mkdir()
    Image.new("RGB", (24, 18), "teal").save(sources / "frame.png")
    with wave.open(str(sources / "sample.wav"), "wb") as audio:
        audio.setparams((1, 1, 8000, 0, "NONE", "not compressed"))
        audio.writeframes(bytes(800))
    common = {"package": package, "source_type": "local"}
    image = dict(
        common,
        id="frame",
        source="frame.png",
        goal_format="png",
        nsfw=False,
        anchor_x=0.5,
        notes="Grün",
        goal_format_serialized="base_64.txt",
    )
    audio = dict(common, id="sound", source="sample.wav", goal_format="wav")
    skipped = dict(common, id="skipped", nsfw=True, source="absent", goal_format="wav")
    other = dict(audio, package="other", source="also-absent")
    records = [image, audio, skipped, other]
    manifest = sources / f"records.{ext}"
    if ext == "json":
        image["resolutions"] = ["16x12"]
        image["goal_format_serialized"] = "json"
        manifest.write_text(json.dumps(records), encoding="utf-8")
    else:
        image["16x12"] = 1
        with manifest.open("w", newline="", encoding="utf-8-sig") as file:
            writer = csv.DictWriter(file, fieldnames=list(image))
            writer.writeheader()
            writer.writerows(records)
    options = (
        "--sources",
        manifest,
        "--root",
        tmp_path,
        "--package",
        package,
        "--update-source-info",
    )
    if ext == "json":
        run("build-fixtures", *options, cwd=tmp_path)
    else:
        run("build_image_fixtures", *options, command="fixtures", cwd=tmp_path)
    root = tmp_path / "packages" / package / "tests" / "fixtures"
    frame = root / "images-gen/frame"
    with Image.open(frame / "4_3/16x12.png") as generated:
        assert generated.size == (16, 12)
    if ext == "json":
        encoded = json.loads((frame / "fixture.json").read_text())["data"]
    else:
        encoded = (frame / "base_64.txt").read_bytes()
    assert base64.b64decode(encoded) == (sources / "frame.png").read_bytes()
    assert (root / "audio-gen/sound/sound.wav").read_bytes() == (
        sources / "sample.wav"
    ).read_bytes()
    assert not (root / "audio-gen/skipped").exists()
    if ext == "json":
        refreshed = json.loads(manifest.read_text(encoding="utf-8"))
        assert refreshed[0] == dict(image, source_resolution="24x18")
        assert refreshed[1] == dict(
            audio, source_sample_rate=8000, source_channels=1, source_duration_seconds=0.1
        )
        assert refreshed[2:] == [skipped, other]
    else:
        assert manifest.read_bytes().startswith(b"\xef\xbb\xbf")
        with manifest.open(encoding="utf-8-sig", newline="") as file:
            refreshed = list(csv.DictReader(file))
        assert refreshed[0]["source-resolution"] == "24x18"
        assert refreshed[1]["source-sample-rate"] == "8000"


@pytest.mark.parametrize(
    "value,diagnostic",
    [
        ({}, "array"),
        ([123], "object"),
        ([{"resolutions": "16x12"}], "record 1"),
        ("broken", "Invalid fixture JSON"),
    ],
)
def test_invalid_json_manifest(tmp_path, value, diagnostic):
    manifest = tmp_path / "sources.json"
    manifest.write_text(value if isinstance(value, str) else json.dumps(value))
    result = run("build-fixtures", "--sources", manifest, check=False)
    assert result.returncode == 1 and diagnostic in result.stderr and str(manifest) in result.stderr
    assert "Traceback" not in result.stderr

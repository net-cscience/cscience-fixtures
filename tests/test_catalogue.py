import hashlib
import io
import json
import urllib.error
from email.message import Message
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image

from cscience.fixtures import FixtureRepository, build_fixtures, install, select
from cscience.fixtures.catalogue import DATA, RECIPES
from cscience.fixtures.cli import main
from cscience.fixtures.manifest import FixtureManifest
from cscience.fixtures.sources import digest

ROOT = Path(__file__).resolve().parents[1]


def test_repository_inventory():
    items = select(include_nsfw=True)
    assert all(item.sha256 for item in items if not item.nsfw)
    assert len({f.filename.casefold() for f in items}) == len(items)
    for item in items:
        if item.source_type != "url":
            base = ROOT if item.source_type == "repo" else DATA
            assert digest(base / item.source) == item.sha256
    expected = {
        p.relative_to(ROOT).as_posix()
        for d in ("images", "videos")
        for p in (ROOT / d).rglob("*")
        if p.suffix in {".mp4", ".jpg", ".tsv", ".csv"}
    }
    assert {x.source for x in items if x.source_type == "repo"} == expected
    recipes = FixtureManifest.read(RECIPES).rows
    assert len({(r["package"], r["id"]) for r in recipes}) == len(recipes)
    assert {r["id"] for r in recipes} <= {f.id for f in items}
    assert all(not item.nsfw for item in select())
    assert any(item.nsfw for item in items)


def test_labelled_install_and_query(tmp_path, capsys):
    labels = ["Stable-Diffusion", "smoke"]
    rows = select(labels=labels, kind="image")
    assert len(rows) == 12 and all(r.caption and r.source_type == "repo" for r in rows)
    assert len(select(labels="stable-diffusion;linked;dog")) == 2
    main(["list", "--json", "--label", "stable-diffusion", "--label", "linked", "--kind", "image"])
    assert len(json.loads(capsys.readouterr().out)) == 3
    main(
        [
            "install",
            "--label",
            "stable-diffusion",
            "--label",
            "smoke",
            "--offline",
            "--repository",
            str(ROOT),
            "-o",
            str(tmp_path),
        ]
    )
    files = install(tmp_path, labels=labels, offline=True, repository=tmp_path / "missing")
    assert [digest(p) for p in files] == [r.sha256 for r in rows]
    repo = FixtureRepository(
        files, key_builder=lambda p: (p.stem, p.suffix[1:]), loader=lambda p: p
    )
    assert repo.get_qualified(rows[0].filename.upper()) == files[0]
    assert len(repo.query("jpg")) == 12
    assert len(repo.query_regex("red_ball")) == 3
    files[0].write_bytes(b"different")
    with pytest.raises(FileExistsError):
        install(tmp_path, labels=labels, repository=ROOT, offline=True)
    install(tmp_path, labels=labels, force=True, repository=ROOT, offline=True)
    assert digest(files[0]) == rows[0].sha256


def test_video_and_audio(tmp_path):
    (video,) = install(tmp_path, kind="video", labels="v3c-19576", offline=True, repository=ROOT)
    assert video.name == "v_19576.mp4"
    assert len(install(tmp_path, labels="ljspeech", offline=True)) == 2
    with pytest.raises(ValueError, match="No fixtures"):
        install(tmp_path, labels="does-not-exist")
    assert len(select(labels="v3c", kind="video")) == 3


def test_offline_recipe(tmp_path):
    (item,) = select(ids="flickr30k_dog_1_1187593464")
    paths = build_fixtures(
        "cscience-feature-clip",
        output_dir=tmp_path,
        labels="flickr30k",
        sizes=["320x240"],
        repository=ROOT,
        offline=True,
    )
    assert paths == (tmp_path / item.id,)
    assert (paths[0] / "4_3/320x240.jpg").is_file()
    assert json.loads((paths[0] / "metadata.json").read_text())["sha256"] == item.sha256


def test_retry_integrity_cache_and_offline(tmp_path, monkeypatch):
    data = io.BytesIO()
    Image.new("RGB", (16, 16)).save(data, "PNG")
    payload = data.getvalue()
    sources = tmp_path / "catalogue.json"
    row = dict(
        id="dog",
        source_type="url",
        source="https://example.org/dog.png",
        kind="image",
        sha256=hashlib.sha256(payload).hexdigest(),
        labels=["Smoke", "dog"],
    )
    sources.write_text(json.dumps([row, dict(row, id="hidden", nsfw=True)]))
    assert len(select(sources=sources, labels="smoke", include_nsfw=True)) == 2
    args = dict(
        sources=sources,
        labels=["smoke", "dog"],
        cache_dir=tmp_path / "cache",
        request_delay_seconds=0,
    )
    headers = Message()
    headers["Content-Type"] = "image/png"
    headers["Retry-After"] = "0"
    response = io.BytesIO(payload)
    response.headers = headers
    failure = urllib.error.HTTPError(row["source"], 429, "retry", headers, None)
    with patch("urllib.request.urlopen", side_effect=[failure, response]) as get:
        (file,) = install(tmp_path / "first", **args)
        assert get.call_count == 2 and file.read_bytes() == payload
    with patch("urllib.request.urlopen", side_effect=AssertionError):
        assert len(install(tmp_path / "second", offline=True, **args)) == 1
        (cache_file,) = (tmp_path / "cache").iterdir()
        cache_file.write_bytes(b"corrupt")
        with pytest.raises(ValueError, match="SHA-256"):
            install(tmp_path / "third", offline=True, **args)
        cache_file.unlink()
        with pytest.raises(FileNotFoundError, match="offline"):
            install(tmp_path / "third", offline=True, **args)
    bad_response = io.BytesIO(b"tampered")
    bad_response.headers = headers
    with (
        patch("urllib.request.urlopen", return_value=bad_response),
        pytest.raises(ValueError, match="SHA-256"),
    ):
        install(tmp_path / "third", **args)
    assert not list((tmp_path / "third").iterdir())
    assert not list((tmp_path / "cache").iterdir())


@pytest.mark.parametrize("bad_id", ["../bad", r"..\bad", "con", "abc.", "/absolute", "A"])
def test_prevent_collisions_and_traversal(tmp_path, bad_id):
    path = tmp_path / "sources.csv"
    path.write_text(f"id,source_type,source\na,local,a.bin\n{bad_id},local,b.bin\n")
    with pytest.raises(ValueError, match="Unsafe|Duplicate"):
        install(tmp_path / "out", sources=path)
    assert not (tmp_path / "out").exists()

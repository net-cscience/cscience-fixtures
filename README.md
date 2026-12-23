# CScience fixtures

Use `cscience-fixtures` to select labelled originals, install experiment data or build test inputs. It requires Python 3.11+ and Pillow. The wheel contains the [catalogue](src/cscience/fixtures/data/catalogue.csv), [build recipes](src/cscience/fixtures/data/fixture-images.csv) and two small speech samples. The larger media stay in Git or at their original URLs.

## Install and select

From a checkout, use `uv sync --locked` followed by `uv run fixtures …`. In another project, install the package as a development dependency. For reproducible experiments, replace `main` with a commit and commit the lockfile.

```bash
uv add --dev "cscience-fixtures @ git+https://github.com/net-cscience/cscience-fixtures.git@main"
uv run fixtures list --kind image --label stable-diffusion --label linked
uv run fixtures install --label stable-diffusion --label linked --label dog -o installed/dogs
uv run fixtures install --kind video --label v3c-19576 -o installed/videos
```

Labels match whole terms case-insensitively. All repeated `--label` filters must match. Repeated `--id` options select any of those IDs. `list --json` includes captions, sources and checksums without network access. Unfiltered `install` requests every unmarked item, including all thumbnails and videos. Marked rows require explicit `--nsfw`. The three inherited marked URLs have no verified checksum.

| Selection | Contents |
|---|---|
| `stable-diffusion` + `smoke` | 12 captioned Flickr30k images including visually similar dogs and cars |
| `stable-diffusion` + `linked` | Three externally hosted images, two also labelled `dog` |
| `clip-text-diffusion` | The 12 repository images used for retrieval experiments |
| `core-smoke` | Three images for CLIP and CLIP Spatial tests |
| `v3c-19576` | One video, its shot boundaries and its thumbnails |
| `ljspeech` | Two packaged WAV files, usable offline |

## Python and pytest

```python
import pytest
from cscience.fixtures import install, select

@pytest.fixture(scope="session")
def images(tmp_path_factory):
    return install(tmp_path_factory.mktemp("gallery"), labels=["stable-diffusion", "smoke"], kind="image")

def test_gallery(images):
    assert len(images) == len(select(labels=["stable-diffusion", "smoke"]))
```

`install` returns paths in catalogue order. Filenames use the ID and original extension. Existing verified files are reused. Conflicting files require `force=True` or `--force`. Use a fresh directory when changing filters because unrelated files are preserved.

## Stable Diffusion example

Run from this checkout to create an ImageFolder dataset with one `file_name` and `text` per line in `metadata.jsonl`. This example prepares reference images and captions. Model inference and training are separate steps.

```bash
uv run python examples/stable_diffusion.py installed/sd-smoke --offline
uv run python examples/stable_diffusion.py installed/sd-dogs --label linked --label dog
```

## Build test variants

Run these commands in the consuming workspace. `install` copies originals. `build` applies recipes and writes per-ID metadata, aspect-ratio crops, source-resolution images, WAVs or serialized bytes.

```bash
uv run fixtures build --package cscience-feature-clip --label core-smoke --size 1920x1080 --on-small upscale
uv run fixtures build --package cscience-feature-clip-spatial --on-small upscale
uv run fixtures build --sources my-fixtures.json --out-dir installed/custom --update-source-info
uv run fixtures to-base64 --image frame.jpg --format json
```

```python
from cscience.fixtures import build_fixtures

directories = build_fixtures(
    "cscience-feature-clip-spatial", labels="core-smoke",
    sizes=["640x480"], small_image_mode="upscale",
)
```

The default destination is `packages/<package>/tests/fixtures/images-gen` or `audio-gen` for WAVs. Supply `output_dir` or `--out-dir` to use a standalone directory. `FixtureRepository` provides lookup by key, parts and regular expression. The CLI retains `build-image-fixtures`, `build_image_fixtures`, `build-fixtures` and `to_base64`.

For a standalone recipe, save the following array beside `frame.png`. CSV uses one column per size, with `1` for enabled sizes. Use `goal_format` of `wav` without resolutions for audio. `goal_format_serialized` accepts `base_64.txt` or `json` and encodes the original bytes. `--update-source-info` only updates a supplied manifest.

```json
[{"id":"frame","package":"example","source_type":"local","source":"frame.png",
  "labels":["test","indoor"],"goal_format":"jpg","resolutions":["320x240"],
  "anchor_x":0.5,"anchor_y":0.5,"goal_format_serialized":"json"}]
```

## Maintain the catalogue

Add one row per original to the [CSV](src/cscience/fixtures/data/catalogue.csv). Each unique `id` can occur in multiple packages' build recipes. Use semicolon-separated labels. A custom `--sources` catalogue also accepts a JSON array with label lists. Keep attribution and source information with the record. Imported licence fields reproduce source metadata. See the [Flickr30k notice](images/flickr30k/LICENSE) and [LJ Speech notes](src/cscience/fixtures/data/audio/ljspeech/README.md).

| `source_type` | `source` | Use |
|---|---|---|
| `repo` | Path relative to the checkout | Small stable reference media. Record the SHA-256 of the original bytes. |
| `url` | HTTP(S) URL | External or larger data. Prefer HTTPS and record SHA-256, caption and provenance. |
| `local` | Path relative to the manifest, or absolute | Local experiments and packaged WAVs |

Repository sources use an editable checkout or `--repository PATH` when supplied. Otherwise they download individually at `MEDIA_REVISION` in [sources.py](src/cscience/fixtures/sources.py). Commit new repository files first, then set that revision to their commit and refresh the catalogue checksums. Keep original filenames and paths stable for consumers. Git ignores generated files under `installed/`, `runs/` and `.cache/`.

Both commands cache URL responses under `.cache/fixture-files`. Use `--cache-dir` to share a cache and `--offline` to prohibit downloads. A missing or invalid checksum-pinned file fails offline. The downloader retries transient errors and verifies each file before replacement.

```bash
uv run --locked pytest -q
uv run --locked ruff check .
uv build
```

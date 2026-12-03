"""The `stt_url` the docs show is a base URL: the shell adds `/inference` (S27: every example once
ended in `/inference`, which would have posted to `/inference/inference`)."""

import re
from pathlib import Path

import pytest

from tumbleweed.voice.endpoint import SttEndpoint

ROOT = Path(__file__).resolve().parents[2]
FILES = ("README.md", "docs/DECISIONS.md")


@pytest.mark.parametrize("name", FILES)
def test_every_documented_stt_url_is_a_base_url(name: str) -> None:
    text = (ROOT / name).read_text(encoding="utf-8")
    urls = re.findall(r'stt_url\s*=\s*"([^"]+)"', text)
    for url in urls:
        endpoint = SttEndpoint(url)
        assert endpoint.inference_url.count("/inference") == 1, (name, url)


def test_the_docs_show_at_least_one_example() -> None:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    assert re.search(r'stt_url\s*=\s*"http://10\.0\.2\.2:8080"', text)

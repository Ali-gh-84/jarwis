"""Run the real Google result extraction script in Node with a tiny fake DOM.

This checks the JS itself (ordering, ad filtering, Google redirect unwrapping,
deduplication) without a live browser or network. Skipped when Node is absent.
"""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from jarvis.tools.browser.search import EXTRACT_RESULTS_JS

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")

HARNESS = r"""
const fs = require('fs');
const payload = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const extract = fs.readFileSync(process.argv[3], 'utf8');

function makeH3(entry) {
  const anchor = {
    href: entry.href,
    closest: (sel) => {
      if (sel === 'a') return anchor;
      if (sel.includes('#tads') || sel.includes('data-text-ad')) {
        return entry.ad ? {} : null;
      }
      return null;
    },
  };
  return {
    innerText: entry.title,
    closest: (sel) => (sel === 'a' ? anchor : null),
  };
}

const h3s = payload.map(makeH3);
const searchRoot = { querySelectorAll: (sel) => (sel === 'a h3' ? h3s : []) };
global.document = {
  querySelectorAll: (sel) => (sel.includes('#search') ? [searchRoot] : []),
};
const result = eval(extract);
process.stdout.write(JSON.stringify(result));
"""


def run_extract(tmp_path, entries):
    harness = tmp_path / "harness.js"
    harness.write_text(HARNESS, encoding="utf-8")
    payload = tmp_path / "entries.json"
    payload.write_text(json.dumps(entries), encoding="utf-8")
    script = tmp_path / "extract.js"
    script.write_text(EXTRACT_RESULTS_JS, encoding="utf-8")
    completed = subprocess.run(
        ["node", str(harness), str(payload), str(script)],
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    )
    return json.loads(completed.stdout)


def test_script_returns_organic_results_in_display_order(tmp_path):
    results = run_extract(
        tmp_path,
        [
            {"title": "First | FastAPI", "href": "https://fastapi.tiangolo.com/"},
            {"title": "Second | Tutorial", "href": "https://example.com/tutorial"},
            {"title": "Third | GitHub", "href": "https://github.com/fastapi/fastapi"},
        ],
    )
    assert [item["title"] for item in results] == [
        "First | FastAPI",
        "Second | Tutorial",
        "Third | GitHub",
    ]
    assert results[0]["url"] == "https://fastapi.tiangolo.com/"


def test_script_filters_ads_and_google_internal_links(tmp_path):
    results = run_extract(
        tmp_path,
        [
            {"title": "Sponsored FastAPI Hosting", "href": "https://ads.example.com/",
             "ad": True},
            {"title": "Google account", "href": "https://accounts.google.com/ServiceLogin"},
            {"title": "Real result", "href": "https://real.example.com/"},
            {"title": "Ad with adurl", "href": "https://tracker.example.com/?adurl=1"},
        ],
    )
    assert [item["url"] for item in results] == ["https://real.example.com/"]


def test_script_unwraps_google_redirect_links(tmp_path):
    results = run_extract(
        tmp_path,
        [
            {
                "title": "Redirected",
                "href": "https://www.google.com/url?q=https%3A%2F%2Ftarget.example.com%2Fpage&sa=U",
            }
        ],
    )
    assert results == [{"title": "Redirected", "url": "https://target.example.com/page"}]


def test_script_deduplicates_and_skips_empty_titles(tmp_path):
    results = run_extract(
        tmp_path,
        [
            {"title": "One", "href": "https://same.example.com/"},
            {"title": "Duplicate", "href": "https://same.example.com/"},
            {"title": "   ", "href": "https://empty-title.example.com/"},
            {"title": "Two", "href": "https://two.example.com/"},
        ],
    )
    assert [item["url"] for item in results] == [
        "https://same.example.com/",
        "https://two.example.com/",
    ]


def test_script_skips_non_http_links(tmp_path):
    results = run_extract(
        tmp_path,
        [
            {"title": "Script", "href": "javascript:alert(1)"},
            {"title": "File", "href": "file:///C:/secret.txt"},
            {"title": "Valid", "href": "https://valid.example.com/"},
        ],
    )
    assert [item["url"] for item in results] == ["https://valid.example.com/"]

"""Browser flow check for `litschema verify` (not part of the pytest suite).

Drives the auditing workflow and asserts BOTH halves of every action: what
lands in curated.json, and what the user actually sees. The second half matters
— a stale version-1 key once left every field rendering as unreviewed while the
writes succeeded with 200 OK, so file-only assertions passed while the app was
unusable.

It runs against a *copy* of a fixture project in a temp directory, and starts
its own server against that copy. Nothing outside the temp directory is read or
written. An earlier version deleted review files across every run of a
hard-coded article in whatever project it was pointed at, while documenting
itself as safe to run against a real one; review work is not reproducible and
deleting it is not recoverable.

Needs playwright, which is not a project dependency, so it runs on demand:

    uv run --with playwright python tests/browser_verify_flow.py
    uv run --with playwright python tests/browser_verify_flow.py --project <dir>
    uv run --with playwright python tests/browser_verify_flow.py --keep  # leave the copy

Targets are derived from whatever the project contains rather than hard-coded,
so pointing it at another project exercises that project's documents.

This file is where the verifier's *behavioural* claims are pinned.
`tests/test_verifier_static.py` asserts that certain strings appear in
index.html, which cannot detect any of the defects it nominally guards — it
passed through a v1 status key that made every field render unreviewed, a
temporal dead zone that killed the settings button, and a routing bug that sent
`?view=review` to the data view. Claims about what the app *does* belong here;
claims about what it *contains* (a removed surface staying removed) can stay
there.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from playwright.sync_api import TimeoutError as PlaywrightTimeout
from playwright.sync_api import sync_playwright

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PROJECT = REPO_ROOT / "tests" / "fixtures" / "projects" / "verifier_flow"

RUN_A = "01FLOWRUN0000000000000000"
RUN_B = "01FLOWRUN0000000000000001"

failures: list[str] = []
page_errors: list[str] = []
# Set while the flow is deliberately aborting requests to prove that failures
# get reported. Errors recorded inside that window are ours, not the page's.
injecting_failures = False


def check(label: str, ok: bool, detail: str = "") -> None:
    print(("  PASS  " if ok else "  FAIL  ") + label + (f"  [{detail}]" if detail else ""))
    if not ok:
        failures.append(label)


# ── isolated project + server ────────────────────────────────────────────────


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_until_up(base: str, timeout: float = 60.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{base}/api/articles", timeout=2):
                return True
        except (urllib.error.URLError, OSError):
            time.sleep(0.4)
    return False


class Harness:
    """A throwaway copy of a project, served by its own `litschema verify`."""

    def __init__(self, source: Path, keep: bool) -> None:
        self.source = source
        self.keep = keep
        self.tmp = Path(tempfile.mkdtemp(prefix="litschema-flow-"))
        self.project = self.tmp / source.name
        shutil.copytree(source, self.project)
        is_default = source.resolve() == DEFAULT_PROJECT.resolve()
        self.render_article = self._add_render_article() if is_default else None
        self.graded_article = self._add_grade() if is_default else None
        self.values_article = self._add_values_article("zhao-2020-rotation") if is_default else None
        self.stale_article = (
            self._add_values_article("zuniga-2019-fallow", crops=None) if is_default else None
        )
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.server: subprocess.Popen | None = None
        self.cfg = self._isolated_config()

    def _isolated_config(self):
        """The copy's config, once it is proven to stay inside the copy.

        Copying a directory does not isolate a project whose `litschema.yaml`
        names absolute paths: the copied config still points the verifier at
        the original article store, and this flow would write reviews there.
        Refuse rather than damage — the whole reason this runs against a copy
        is that review work cannot be recovered.
        """
        sys.path.insert(0, str(REPO_ROOT / "src"))
        from litschema.config import load_config

        cfg = load_config(self.project / "litschema.yaml", reload=True)
        root = self.project.resolve()
        escaping = {
            name: path
            for name, path in (
                ("project_root", cfg.project_root),
                ("data_dir", cfg.data_dir),
                ("article_store_dir", cfg.article_store_dir),
                ("schema_dir", cfg.schema_dir),
            )
            if not path.resolve().is_relative_to(root)
        }
        if escaping:
            listed = "\n  ".join(f"{name}: {path}" for name, path in sorted(escaping.items()))
            # Constructed before the caller's try/finally, so clean up here.
            shutil.rmtree(self.tmp, ignore_errors=True)
            raise SystemExit(
                "refusing to run: this project's config names paths outside the "
                f"temporary copy, so the flow would write to the real project.\n  {listed}\n"
                "Use relative paths in litschema.yaml, or run against a copy you made."
            )
        return cfg

    def _add_render_article(self) -> str:
        """An article whose prepared text is a converter table, cited by row.

        Built from the okafor fixture's run so it matches the fixture schema.
        A `<br>` line is appended after the table for the escaping check.
        """
        papers = self.project / "data" / "papers"
        src = papers / "okafor-2023-biochar-trial"
        article_id = "malecka-2014-tillage-ph"
        dest = papers / article_id
        shutil.copytree(src, dest)
        text = (REPO_ROOT / "tests" / "fixtures" / "render" / "malecka-p4l128.md").read_text()
        (dest / "article.md").write_text(text.rstrip("\n") + "\n\nMeans of four<br>replicates.\n")
        run = dest / "extraction-runs" / "01FLOWRUN0000000000000000"
        meta = json.loads((dest / "article-metadata.json").read_text())
        meta["id"] = article_id
        meta["bib_metadata"]["title"] = "Tillage effects on soil pH"
        (dest / "article-metadata.json").write_text(json.dumps(meta, indent=2))
        extraction = json.loads((run / "agent-extraction.json").read_text())
        extraction.update(article_id=article_id, site_name="Nonexistent Farm Station",
                          mean_annual_temperature_c=7.56)
        (run / "agent-extraction.json").write_text(json.dumps(extraction, indent=2))
        mp_line = next(i for i, line in enumerate(text.splitlines(), 1) if line.startswith("|MP|"))
        reasoning = {
            "confidence": 0.5,
            "confidence_reasoning": "flow fixture",
            "fields": [
                {"path": ".mean_annual_temperature_c", "source_lines": f"L{mp_line}", "value": "7.56"},
                {"path": ".site_name", "source_lines": "L9", "value": "Nonexistent Farm Station"},
            ],
        }
        (run / "agent-reasoning.json").write_text(json.dumps(reasoning, indent=2))
        run_meta = json.loads((run / "run.json").read_text())
        run_meta["article_id"] = article_id
        (run / "run.json").write_text(json.dumps(run_meta, indent=2))
        return article_id

    def _add_grade(self) -> str:
        """A current grade for the okafor run, with basis on every reasoning entry.

        Bands: site_name high, replicates low, tillage can't verify,
        measurements[0] check. site_country is high but inferred.
        """
        sys.path.insert(0, str(REPO_ROOT / "src"))
        from litschema.articles import article_files
        from litschema.config import load_config
        from litschema.grading import BANDS, GRADE_VERSION, input_hashes, write_grade
        from litschema.runs import active_run

        article_id = "okafor-2023-biochar-trial"
        cfg = load_config(self.project / "litschema.yaml", reload=True)
        run = active_run(article_files(cfg, article_id))
        bases = {
            ".site_name": ("stated", None),
            ".site_country": ("inferred", "Country taken from the Nsukka place name."),
            ".mean_annual_temperature_c": ("stated", None),
            ".crops": ("normalized", "Crop names mapped onto the crop list."),
            ".replicates": ("converted", "The word three written as 3."),
            ".tillage": ("normalized", "No-till mapped to no_till."),
            ".measurements[0]": ("converted", "Depth 0-20 cm split into min and max."),
        }
        reasoning = json.loads(run.reasoning.read_text())
        reasoning.pop("confidence", None)
        reasoning.pop("confidence_reasoning", None)
        for entry in reasoning["fields"]:
            entry.pop("note", None)
            basis, note = bases[entry["path"]]
            entry["basis"] = basis
            if note:
                entry["note"] = note
        run.reasoning.write_text(json.dumps(reasoning, indent=2))
        write_grade(run, {
            "version": GRADE_VERSION,
            "grade_id": "01FLOWGRADE00000000000000",
            "article_id": article_id,
            "run_id": run.run_id,
            "created_at": "2026-09-28T00:00:00+00:00",
            "grader": {"harness": "claude-code", "model": "claude-flow-1",
                       "requested_model": "claude-flow-1", "rubric_sha256": "sha256:flow",
                       "bands": dict(BANDS)},
            "inputs": input_hashes(run),
            "fields": [
                {"path": "site_name", "confidence": 0.97},
                {"path": "site_country", "confidence": 0.93},
                {"path": "replicates", "confidence": 0.3,
                 "issue": "L9 gives four replicates, not three."},
                {"path": "tillage", "confidence": None,
                 "issue": "The tillage system is only shown in a figure."},
                {"path": "measurements[0]", "confidence": 0.72,
                 "issue": "The depth range is inferred from the table caption."},
            ],
            "ungraded": [],
            "usage": {},
        })
        return article_id

    def _add_values_article(self, article_id: str, crops: tuple[str, ...] | None = ("maize", "cowpea", "<b>yam</b>")) -> str:
        """An ungraded okafor copy with missing fields and a second, inactive run."""
        papers = self.project / "data" / "papers"
        dest = papers / article_id
        shutil.copytree(DEFAULT_PROJECT / "data" / "papers" / "okafor-2023-biochar-trial", dest)
        meta = json.loads((dest / "article-metadata.json").read_text())
        meta["id"] = article_id
        (dest / "article-metadata.json").write_text(json.dumps(meta, indent=2))
        first = dest / "extraction-runs" / RUN_A
        extraction = json.loads((first / "agent-extraction.json").read_text())
        extraction["article_id"] = article_id
        for name in ("site_country", "tillage"):
            del extraction[name]
        del extraction["crops"]
        if crops is not None:
            extraction["crops"] = list(crops)
        del extraction["measurements"][0]["standard_error"]
        (first / "agent-extraction.json").write_text(json.dumps(extraction, indent=2))
        run_meta = json.loads((first / "run.json").read_text())
        run_meta["article_id"] = article_id
        (first / "run.json").write_text(json.dumps(run_meta, indent=2))
        second = dest / "extraction-runs" / RUN_B
        shutil.copytree(first, second)
        (second / "run.json").write_text(json.dumps({**run_meta, "run_id": RUN_B}, indent=2))
        return article_id

    def curated(self, article: str) -> dict:
        path = self.project / "data" / "papers" / article / "curated.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def activate(self, article: str, run_id: str) -> None:
        from litschema.articles import ArticleFiles
        from litschema.runs import activate_run

        activate_run(ArticleFiles(self.cfg, article), run_id)

    def add_version_1_grade(self, article_id: str) -> None:
        """A version-1 grade (verdicts) and an old free-text note on an old run."""
        from litschema.articles import article_files
        from litschema.config import load_config
        from litschema.grading import input_hashes, write_grade
        from litschema.runs import active_run

        cfg = load_config(self.project / "litschema.yaml", reload=True)
        run = active_run(article_files(cfg, article_id))
        reasoning = json.loads(run.reasoning.read_text())
        for entry in reasoning["fields"]:
            if entry["path"] == ".site_name":
                entry["reasoning"] = "Station name from the site description."
        run.reasoning.write_text(json.dumps(reasoning, indent=2))
        write_grade(run, {
            "version": 1,
            "grade_id": "01FLOWGRADEV1000000000000",
            "article_id": article_id,
            "run_id": run.run_id,
            "created_at": "2026-09-27T00:00:00+00:00",
            "grader": {"harness": "claude-code", "model": "claude-flow-0",
                       "requested_model": "claude-flow-0", "rubric_sha256": "sha256:old"},
            "inputs": input_hashes(run),
            "fields": [
                {"path": "site_name", "verdict": "partial", "confidence": 0.8,
                 "reasoning": "L9 names a station, not a farm."},
                {"path": "mean_annual_temperature_c", "verdict": "supported",
                 "confidence": 0.9, "reasoning": "Stated in the table."},
            ],
            "ungraded": [],
            "usage": {},
        })

    def start(self) -> None:
        self.server = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "litschema.cli",
                "--config",
                str(self.project / "litschema.yaml"),
                "verify",
                "--port",
                str(self.port),
                # Headless: this flow drives its own Chromium. Without it,
                # every run popped a real browser window on the user's desktop.
                "--no-browser",
            ],
            cwd=REPO_ROOT,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
        )
        if not wait_until_up(self.base):
            raise SystemExit(f"verify did not come up on {self.base}")

    def stop(self) -> None:
        if self.server is not None:
            self.server.terminate()
            try:
                self.server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.server.kill()
        if self.keep:
            print(f"\n[kept] {self.project}")
        else:
            shutil.rmtree(self.tmp, ignore_errors=True)

    def stored(self, article: str) -> dict:
        """The decisions on disk for this article, as its active run sees them.

        Read from curated.json through the product's own reader, keyed by the
        active run's paths.
        """
        from litschema.articles import ArticleFiles
        from litschema.reviews import read_reviews
        from litschema.runs import active_run

        run = active_run(ArticleFiles(self.cfg, article))
        return read_reviews(run) if run is not None else {}


def api(base: str, path: str):
    with urllib.request.urlopen(f"{base}{path}", timeout=10) as response:
        return json.loads(response.read())


# ── the flow ─────────────────────────────────────────────────────────────────


def await_document(page) -> None:
    """Wait for the document to be loaded, not merely for its panels to exist.

    Fixed sleeps went marginal as soon as document load grew another request,
    which showed up as an intermittent section-verify failure rather than as
    anything to do with the fetch that caused it.
    """
    page.wait_for_selector("#panels", state="visible", timeout=20000)
    page.wait_for_function(
        "() => state.extraction !== null && state.currentRunId !== null"
        " && Object.keys(state.schemaFields || {}).length > 0",
        timeout=20000,
    )
    page.wait_for_load_state("networkidle")


def status_class(page, path: str) -> str:
    btn = page.locator(f'button.field-status[data-path="{path}"]').first
    return btn.get_attribute("class") or ""


def run_flow(harness: Harness) -> None:
    base = harness.base
    articles = api(base, "/api/articles")["articles"]
    extracted = [a for a in articles if a.get("has_extraction") is not False]
    if not extracted:
        raise SystemExit("the project has no extracted articles to drive")
    article = extracted[0]["article_id"]
    extraction = api(base, f"/api/article/{article}")
    print(f"project: {harness.project.name}   article: {article}")

    def stored() -> dict:
        return harness.stored(article)

    # Pick targets out of the document instead of naming them: the same flow
    # then works against any project, and nothing silently no-ops when a field
    # is renamed.
    def leaves(node, prefix=""):
        if isinstance(node, dict):
            for key, value in node.items():
                yield from leaves(value, f"{prefix}.{key}" if prefix else key)
        elif isinstance(node, list):
            for index, item in enumerate(node):
                yield from leaves(item, f"{prefix}[{index}]")
        elif prefix:
            yield prefix, node

    all_leaves = list(leaves(extraction))
    # Exclude enum-ranged slots from the "string" pool: their editor is a
    # <select>, which `fill()` cannot drive. Schema metadata is the only place
    # that distinction exists — the raw value is a plain string either way.
    schema_fields = api(base, "/api/schema/fields").get("fields", {})

    def kind_of(path):
        generic = re.sub(r"\[\d+\]", "[]", path)
        entry = schema_fields.get(path) or schema_fields.get(generic) or {}
        return entry.get("kind")

    strings = [
        p for p, v in all_leaves
        if isinstance(v, str) and p != "article_id" and kind_of(p) != "enum"
    ]
    numbers = [p for p, v in all_leaves if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if not strings or not numbers:
        raise SystemExit("need at least one string and one numeric leaf to drive the flow")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1500, "height": 950})
        def record(message: str) -> None:
            if not injecting_failures:
                page_errors.append(message)

        page.on("response", lambda r: record(f"HTTP {r.status} {r.url}") if r.status >= 400 else None)
        page.on("pageerror", lambda e: record(str(e)))
        page.on("console", lambda m: record(m.text) if m.type == "error" else None)

        print("\n[overview]")
        page.goto(base, wait_until="networkidle")
        page.wait_for_selector("#overview-route", state="visible", timeout=20000)
        rows = page.locator("#overview-rows tr[data-article]")
        check("lists every document", rows.count() == len(articles),
              f"{rows.count()} rows, {len(articles)} articles")

        unextracted = [a for a in articles if a.get("has_extraction") is False]
        if unextracted:
            row = page.locator(
                f'#overview-rows tr[data-article="{unextracted[0]["article_id"]}"]'
            )
            check("an unextracted document is listed, not hidden", row.count() == 1)
            check("and reads as not extracted", "not extracted" in row.inner_text().lower(),
                  row.inner_text().replace("\n", " ")[:70])

        print("\n[a filter from a URL does not run until confirmed]")
        # A filter is JavaScript this app evaluates. One that arrived in a link
        # is not the user's, so a crafted verifier URL must not execute code
        # against the local project the moment the page opens. The live preview
        # counts as execution too.
        payload = "(window.__FLOW_RAN__ = true) || true"
        page.goto(f"{base}/?filter={urllib.parse.quote(payload)}", wait_until="networkidle")
        page.wait_for_timeout(1500)
        check("not evaluated on load", page.evaluate("() => !window.__FLOW_RAN__"))
        check("but shown to the user", page.locator("#filter-input").input_value() == payload)
        check("in Expression mode", page.locator("#filter-input").is_visible()
              and page.locator("#ov-filterbar").get_attribute("data-mode") == "expression")
        check("with a prompt to apply it", "Apply" in page.locator("#filter-msg").inner_text(),
              page.locator("#filter-msg").inner_text())
        page.locator("#btn-filter-apply").click()
        page.wait_for_timeout(1000)
        check("and runs once confirmed", page.evaluate("() => !!window.__FLOW_RAN__"))
        page.goto(base, wait_until="networkidle")
        page.wait_for_selector("#overview-route", state="visible", timeout=20000)
        page.wait_for_timeout(700)

        print("\n[one filter bar: search and expression]")
        before = rows.count()
        page.locator("#ov-mode-search").click()
        check("Search mode shows the text input", page.locator("#ov-search").is_visible()
              and not page.locator("#filter-input").is_visible())
        page.locator("#ov-mode-expression").click()
        check("Expression mode shows the expression input", page.locator("#filter-input").is_visible()
              and not page.locator("#ov-search").is_visible())
        page.locator("#filter-input").fill(f"article_id === {json.dumps(article)}")
        page.wait_for_timeout(500)
        count_text = page.locator("#filter-count").inner_text()
        check("typing previews the match count", count_text == f"1/{len(articles)}", count_text)
        check("preview alone does not filter the rows", rows.count() == before, str(rows.count()))
        page.locator("#filter-input").press("Enter")
        page.wait_for_timeout(500)
        check("Enter narrows the rows immediately", rows.count() == 1, f"{before} -> {rows.count()}")
        check("and the applied expression shows as a chip", page.locator("#ov-filter-active").is_visible())
        page.locator("#ov-mode-search").click()
        check("the chip stays in Search mode", page.locator("#ov-filter-active").is_visible())
        page.locator("#ov-search").fill("zzzz-no-such-document")
        page.wait_for_timeout(300)
        check("text search and expression combine", rows.count() == 0, str(rows.count()))
        page.locator("#ov-search").fill("")
        page.wait_for_timeout(300)
        check("clearing the text leaves the expression", rows.count() == 1, str(rows.count()))
        page.locator("#ov-filter-clear").click()
        page.wait_for_timeout(300)
        check("x clears and restores every row", rows.count() == before, str(rows.count()))
        check("and removes the chip", not page.locator("#ov-filter-active").is_visible())
        page.locator("#ov-mode-expression").click()
        page.locator("#filter-input").fill("year >= (")
        page.wait_for_timeout(400)
        check("an invalid expression shows its error under the bar",
              page.locator("#filter-msg").is_visible() and page.locator("#filter-msg").inner_text() != "",
              page.locator("#filter-msg").inner_text())
        page.locator("#filter-input").fill("")
        page.reload(wait_until="networkidle")
        page.wait_for_selector("#overview-route", state="visible", timeout=20000)
        check("the mode survives a reload",
              page.locator("#ov-filterbar").get_attribute("data-mode") == "expression")
        page.locator("#btn-filter-help").click()
        page.wait_for_timeout(300)
        on_top = page.evaluate("""() => {
          const box = document.querySelector('#filter-help-modal .filter-help-modal');
          const r = box.getBoundingClientRect();
          return box.contains(document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2));
        }""")
        check("filter help opens on top of everything", on_top)
        page.keyboard.press("Escape")
        page.locator("#ov-mode-search").click()

        print("\n[document-scoped controls belong to the document]")
        hidden_on_overview = [
            sel for sel in ("#app-nav", "#btn-overview", "#switcher-btn", "#view-mode-review", "#stat-citations")
            if page.locator(sel).count() and page.locator(sel).first.is_visible()
        ]
        check("document controls are hidden on the overview", not hidden_on_overview,
              ", ".join(hidden_on_overview))

        print("\n[open a document]")
        page.locator(f'#overview-rows tr[data-article="{article}"]').click()
        await_document(page)
        check("routed to document", f"#/doc/{article}" in page.url)
        check("document is pinned to one run",
              bool(page.evaluate("() => state.currentRunId")),
              str(page.evaluate("() => state.currentRunId")))
        check("document controls appear with the document",
              page.locator("#switcher-btn").is_visible() and page.locator("#btn-overview").is_visible())

        print("\n[the document says what produced it]")
        run_meta = next(a for a in articles if a["article_id"] == article).get("active_run") or {}
        chip = page.locator("#run-chip").first
        if chip.count():
            # The chip reads as the model; the opaque run id and the rest of the
            # provenance are on demand, in its tooltip.
            text = chip.inner_text()
            tooltip = chip.get_attribute("title") or ""
            if run_meta.get("model"):
                check("chip names the model", run_meta["model"] in text, f"{text!r}")
            check("run id is available but not shouted",
                  run_meta.get("run_id", "") in tooltip and run_meta.get("run_id", "") not in text,
                  tooltip.replace("\n", " | ")[:90])
            for label in ("effort", "provider", "created_at"):
                if run_meta.get(label):
                    check(f"tooltip carries {label}", str(run_meta[label]) in tooltip,
                          tooltip.replace("\n", " | ")[:90])
        else:
            check("provenance chip present", False, "no run chip rendered")

        print("\n[there is a way back]")
        # The overview's own view (sort, text, status) lives in its hash; leaving
        # a document through the app bar or Esc returns to that view.
        overview_hash = "#/?sort=fields&dir=desc"
        page.goto(f"{base}/{overview_hash}", wait_until="networkidle")
        page.wait_for_selector("#overview-route", state="visible", timeout=20000)
        page.locator(f'#overview-rows tr[data-article="{article}"]').click()
        await_document(page)
        page.locator("#btn-overview").click()
        page.wait_for_timeout(700)
        check("Overview returns to the overview", page.locator("#overview-route").is_visible())
        check("and keeps the overview's hash query", page.url.endswith(overview_hash), page.url)
        page.go_back()
        await_document(page)
        check("browser back reopens the document", f"#/doc/{article}" in page.url, page.url)
        page.locator("body").click(position={"x": 5, "y": 300})
        page.keyboard.press("Escape")
        page.wait_for_timeout(700)
        check("Esc on a document returns to the overview",
              page.locator("#overview-route").is_visible() and page.url.endswith(overview_hash), page.url)
        page.goto(f"{base}/#/doc/{article}", wait_until="networkidle")
        await_document(page)
        page.locator("#search-box").click()
        page.keyboard.press("Escape")
        page.wait_for_timeout(500)
        check("Esc inside an input stays on the document", f"#/doc/{article}" in page.url, page.url)

        print("\n[document switcher]")
        other = next(a["article_id"] for a in articles if a["article_id"] != article)
        switcher = page.locator("#switcher-btn")
        check("switcher names the open document",
              switcher.get_attribute("title", timeout=2000) not in (None, "", "Jump to a document"),
              str(switcher.get_attribute("title")))
        switcher.click()
        check("click opens the list", page.locator("#switcher-pop").is_visible()
              and switcher.get_attribute("aria-expanded") == "true")
        check("focus moves to the search input",
              page.evaluate("() => document.activeElement.id") == "switcher-input")
        options = page.locator("#switcher-list li[role=option]")
        check("lists the queue", options.count() == len(articles), f"{options.count()} of {len(articles)}")
        check("marks the open document", page.locator("#switcher-list li.current").get_attribute("data-article") == article)
        page.keyboard.type(other)
        page.wait_for_timeout(200)
        check("typing filters the list", 0 < options.count() < len(articles), str(options.count()))
        check("the hint counts matches", page.locator("#switcher-hint").inner_text().startswith(f"{options.count()} of {len(articles)}"),
              page.locator("#switcher-hint").inner_text())
        page.keyboard.press("Enter")
        page.wait_for_function(f"() => location.hash.startsWith('#/doc/{other}')", timeout=10000)
        check("Enter opens the match", f"#/doc/{other}" in page.url, page.url)
        check("and closes the list", page.locator("#switcher-pop").is_hidden())
        switcher.click()
        page.keyboard.press("Escape")
        page.wait_for_timeout(200)
        check("Esc closes the list", page.locator("#switcher-pop").is_hidden())
        check("focus returns to the switcher", page.evaluate("() => document.activeElement.id") == "switcher-btn")
        check("and the document stays open", f"#/doc/{other}" in page.url, page.url)
        switcher.click()
        page.locator("#panel-right").click(position={"x": 20, "y": 20})
        check("a click outside closes the list", page.locator("#switcher-pop").is_hidden())

        print("\n[previous/next follow the filtered queue]")
        pair = [a["article_id"] for a in articles][:2]
        page.locator("#btn-overview").click()
        page.wait_for_selector("#overview-route", state="visible", timeout=20000)
        page.locator("#ov-mode-expression").click()
        page.locator("#filter-input").fill(f"{json.dumps(pair)}.includes(article_id)")
        page.locator("#filter-input").press("Enter")
        page.wait_for_timeout(500)
        page.locator(f'#overview-rows tr[data-article="{pair[0]}"]').click()
        page.wait_for_function(f"() => location.hash.startsWith('#/doc/{pair[0]}')", timeout=10000)
        page.wait_for_timeout(500)
        check("counter counts the filtered queue", page.locator("#nav-counter").inner_text() == "1/2",
              page.locator("#nav-counter").inner_text())
        page.locator("#btn-next").click()
        page.wait_for_function(f"() => location.hash.startsWith('#/doc/{pair[1]}')", timeout=10000)
        page.wait_for_timeout(300)
        check("next steps to the second match", page.locator("#nav-counter").inner_text() == "2/2",
              page.locator("#nav-counter").inner_text())
        check("and stops at the end", page.locator("#btn-next").is_disabled())
        page.locator("#btn-prev").click()
        page.wait_for_function(f"() => location.hash.startsWith('#/doc/{pair[0]}')", timeout=10000)
        check("previous steps back", f"#/doc/{pair[0]}" in page.url, page.url)
        switcher.click()
        check("the switcher lists the same queue", options.count() == 2, str(options.count()))
        page.keyboard.press("Escape")
        page.locator("#btn-overview").click()
        page.wait_for_selector("#overview-route", state="visible", timeout=20000)
        check("Overview keeps ?filter=", "filter=" in page.url, page.url)
        page.locator("#ov-filter-clear").click()
        page.locator("#ov-mode-search").click()

        print("\n[Audit/Data lives in the review pane]")
        page.goto(f"{base}/#/doc/{article}", wait_until="networkidle")
        await_document(page)
        toggle = page.locator("#extraction-panel-header #view-mode-data")
        check("the toggle sits in the review header", toggle.is_visible())
        toggle.click()
        page.wait_for_timeout(300)
        check("Data switches the pane", page.evaluate("() => state.viewMode") == "data"
              and page.locator("#extraction-panel-title").inner_text() == "Extraction Data")
        page.locator("#view-mode-review").click()
        page.wait_for_timeout(300)
        check("Audit switches back", page.evaluate("() => state.viewMode") == "review")

        print("\n[deep links honour the view they name]")
        for view, expected in (("review", "review"), ("data", "data")):
            page.goto(f"{base}/?view={view}#/doc/{article}", wait_until="networkidle")
            page.wait_for_timeout(700)
            check(f"?view={view} opens the {expected} view",
                  page.evaluate("() => state.viewMode") == expected,
                  str(page.evaluate("() => state.viewMode")))
        page.goto(f"{base}/#/doc/{article}", wait_until="networkidle")
        await_document(page)

        print("\n[verify a field]")
        target = strings[0]
        check("starts unreviewed", "status-empty" in status_class(page, target))
        page.locator(f'button.field-status[data-path="{target}"]').first.click()
        page.wait_for_timeout(1200)
        check("stored as an empty entry", stored().get(target) == {},
              json.dumps(stored().get(target)))
        # The visible half: a write that does not change the control reads as a no-op.
        check("control shows verified", "status-verified" in status_class(page, target),
              status_class(page, target))

        print("\n[verify survives a reload]")
        page.reload(wait_until="networkidle")
        await_document(page)
        check("still verified after reload", "status-verified" in status_class(page, target),
              status_class(page, target))

        print("\n[edit a field]")
        edit_target = strings[1] if len(strings) > 1 else strings[0]
        page.locator(f'button.row-edit-action[data-path="{edit_target}"]').first.click()
        page.wait_for_timeout(700)
        form = page.locator(f'.inline-edit-form[data-path="{edit_target}"]')
        check("inline edit opens", form.count() > 0)
        if form.count():
            form.locator("input, select, textarea").first.fill("EDITED BY THE FLOW")
            page.locator(".inline-edit-save").first.click()
            page.wait_for_timeout(1200)
            entry = stored().get(edit_target, {})
            check("stored as a replace override",
                  entry.get("override", {}).get("op") == "replace", json.dumps(entry))
            check("control shows edited", "status-flagged" in status_class(page, edit_target),
                  status_class(page, edit_target))
            check("edited value rendered",
                  "EDITED BY THE FLOW" in page.locator("#panel-right").inner_text())

        print("\n[numeric edit is typed, not stringified]")
        num_target = numbers[0]
        page.locator(f'button.row-edit-action[data-path="{num_target}"]').first.click()
        page.wait_for_timeout(700)
        numform = page.locator(f'.inline-edit-form[data-path="{num_target}"]')
        if numform.count():
            numform.locator("input, select, textarea").first.fill("23")
            page.locator(".inline-edit-save").first.click()
            page.wait_for_timeout(1200)
            value = stored().get(num_target, {}).get("override", {}).get("value")
            check("numeric slot stores a number",
                  isinstance(value, (int, float)) and not isinstance(value, bool),
                  f"{value!r} ({type(value).__name__})")
        else:
            check("numeric field editable", False, "no inline form")

        print("\n[progress reflects the work]")
        stat = page.locator("#stat-citations").inner_text()
        check("counter names verified and edited", "verified" in stat and "edited" in stat,
              stat[:60])

        print("\n[reasoning inherits to nested cells]")
        nested = next((p for p, _ in all_leaves if "[" in p), None)
        if nested:
            got = page.evaluate(
                "(path) => { const e = reasoningFor(path);"
                " return e ? (e.source_lines + '|' + (e.inheritedFrom || 'exact')) : null; }",
                nested,
            )
            check("nested cell has evidence", bool(got), f"{nested} -> {got}")

        print("\n[removing an array element tombstones, matching the export]")
        # Splicing renumbered every later element, so the reviewer's next click
        # landed on a different element than the one on screen, and the export
        # disagreed with what they approved.
        array_elem = next(
            (p for p in page.eval_on_selector_all(
                "button.row-edit-action[data-path]", "els => els.map(e => e.dataset.path)")
             if p.endswith("]")),
            None,
        )
        if array_elem:
            base_array = array_elem.split("[")[0]
            before = len(extraction.get(base_array, []))
            page.locator(f'button.row-edit-action[data-path="{array_elem}"]').first.click()
            page.wait_for_timeout(700)
            remove = page.locator(".inline-edit-remove")
            if remove.count():
                remove.first.click()
                page.wait_for_timeout(1200)
                after = page.evaluate(
                    "(k) => (effectiveExtraction() || {})[k]", base_array
                )
                check("array keeps its length", len(after or []) == before,
                      f"{before} -> {len(after or [])}")
                index = int(array_elem.split("[")[1].rstrip("]"))
                check("removed element is a null tombstone", (after or [None])[index] is None,
                      json.dumps(after)[:80])
            else:
                check("array element removable", False, "no remove control")

        print("\n[section-wide verify]")
        # Regression: bulk selection required an exact per-leaf reasoning entry,
        # so a section cited once at row level rendered its control disabled.
        toggles = page.locator('button.section-review-toggle[data-bulk-source="section"]')
        check("section controls present", toggles.count() > 0, f"{toggles.count()}")
        idx = next((i for i in range(toggles.count()) if not toggles.nth(i).is_disabled()), None)
        check("a section control is enabled", idx is not None)
        if idx is not None:
            section_path = toggles.nth(idx).get_attribute("data-path")
            before = len(stored())
            toggles.nth(idx).click()
            page.wait_for_timeout(2500)
            after = stored()
            check("section verify wrote several entries", len(after) > before,
                  f"{before} -> {len(after)}")
            # Read the status slot here, while the bulk action is the last thing
            # that touched it — a later single-field clear resets it, and this
            # check would then pass no matter what the bulk action said.
            chatter = page.locator("#save-status").inner_text().strip()
            check("a bulk action that succeeds says nothing", chatter == "", chatter[:60])
            check("section reads complete",
                  "section-complete" in (toggles.nth(idx).get_attribute("class") or ""),
                  toggles.nth(idx).get_attribute("class") or "")
            # A section scope covers both `section.leaf` and `section[0].leaf`,
            # depending on whether the section path names an array.
            under = {
                k: v for k, v in after.items()
                if k.startswith(f"{section_path}.") or k.startswith(f"{section_path}[")
            }
            added = {k: v for k, v in under.items() if not v.get("override")}
            check("added entries are plain verifications",
                  bool(added) and all(v == {} for v in added.values()),
                  json.dumps(added)[:90])

            # A field the bulk action verified must accept its next click. The
            # pointer never touched these controls — it was on the section header
            # — so nothing about them should need a warm-up hover first.
            if added:
                first_leaf = sorted(added)[0]
                page.locator(f'button.field-status[data-path="{first_leaf}"]').first.click()
                page.wait_for_timeout(1400)
                check("one click clears a bulk-verified field", first_leaf not in stored(),
                      f"{first_leaf} still stored")
                page.mouse.move(5, 5)
                page.wait_for_timeout(300)

        print("\n[a bulk action that fails says so]")
        global injecting_failures
        injecting_failures = True
        # Break the write path, then bulk-verify a section. Silence here is the
        # failure mode that matters: the section looks done and is not.
        page.route("**/api/curation/**", lambda route: route.abort()
                   if route.request.method == "PUT" else route.continue_())
        broken = next((i for i in range(toggles.count()) if not toggles.nth(i).is_disabled()), None)
        if broken is not None:
            toggles.nth(broken).click()
            page.wait_for_timeout(2500)
            failed_text = page.locator("#save-status").inner_text()
            check("failure is reported", "fail" in failed_text.lower(), failed_text[:70])
            check("and marked as an error, not neutral chatter",
                  page.locator("#save-status").get_attribute("data-status") == "error",
                  str(page.locator("#save-status").get_attribute("data-status")))
        page.unroute("**/api/curation/**")
        page.wait_for_timeout(300)
        injecting_failures = False

        print("\n[clear-arming follows the pointer, not the write]")
        # The control the pointer is on when it becomes verified must not clear
        # on the very next click; one it never touched must.
        fresh = next((p for p in strings if p not in stored()), None)
        if fresh:
            btn = page.locator(f'button.field-status[data-path="{fresh}"]').first
            btn.click()
            page.wait_for_timeout(1200)
            btn.click()  # pointer never left: this click must not undo it
            page.wait_for_timeout(1200)
            check("the click that verified a field cannot immediately undo it",
                  fresh in stored(), json.dumps(sorted(stored()))[:80])
            page.mouse.move(5, 5)
            page.wait_for_timeout(400)
            btn.click()  # pointer left and came back: now it clears
            page.wait_for_timeout(1200)
            check("it clears once the pointer has left and returned",
                  fresh not in stored(), json.dumps(sorted(stored()))[:80])

        print("\n[attribution is optional]")
        anon = [v for v in stored().values() if "reviewer" not in v]
        check("anonymous reviews saved without a reviewer", len(anon) > 0, f"{len(anon)} entries")
        attributable = next((p for p in strings if p not in stored()), None)
        if attributable:
            page.evaluate(
                "() => { document.querySelector('#reviewer-id').value = '0000-0002-1825-0097'; }"
            )
            page.locator(f'button.field-status[data-path="{attributable}"]').first.click()
            page.wait_for_timeout(1200)
            check("a connected reviewer is recorded",
                  stored().get(attributable, {}).get("reviewer") == "0000-0002-1825-0097",
                  json.dumps(stored().get(attributable)))

        print("\n[clear a review]")
        page.locator(f'button.field-status[data-path="{target}"]').first.click()
        page.wait_for_timeout(1200)
        check("entry removed", target not in stored(), json.dumps(sorted(stored())))
        check("control back to unreviewed", "status-empty" in status_class(page, target),
              status_class(page, target))

        if harness.render_article:
            rendered_flow(page, base, harness.render_article)
        if harness.graded_article:
            grade_flow(page, base, harness.graded_article)
        if harness.render_article:
            harness.add_version_1_grade(harness.render_article)
            version_1_grade_flow(page, base, harness.render_article)

        if harness.values_article:
            values_flow(page, harness, harness.values_article)
            view_only_flow(page, harness, harness.values_article)
            stale_tab_flow(page, harness, harness.stale_article)
            broken_review_flow(page, harness, harness.stale_article)
            guarded = guarded_page(browser)
            double_delete_flow(guarded, harness, harness.values_article)
            loading_flow(guarded, harness, harness.values_article, harness.stale_article)
            failed_review_flow(guarded, harness, harness.values_article)
            overlapping_reload_flow(guarded, harness, harness.values_article)
            two_tabs_flow(browser, harness, harness.values_article)
            seen_item_flow(guarded, harness, harness.values_article)
            second_enter_flow(browser, harness, harness.values_article)

        print("\n[console]")
        real = [e for e in page_errors if "favicon" not in e.lower()]
        check("no page errors", not real, "; ".join(real[:3])[:200])

        browser.close()


def rendered_flow(page, base: str, article: str) -> None:
    table_field = "mean_annual_temperature_c"
    paraphrase_field = "site_name"

    print("\n[rendered document]")
    page.goto(f"{base}/#/doc/{article}", wait_until="networkidle")
    await_document(page)
    check("Rendered is the default pane",
          page.locator('#pane-tabs [data-pane="rendered"]').get_attribute("aria-selected") == "true")
    left = page.locator("#panel-left")
    with contextlib.suppress(PlaywrightTimeout):
        page.wait_for_selector("#panel-left .rendered .blk", timeout=10000)
    check("prepared text renders as blocks", left.locator(".rendered .blk").count() > 0)
    check("HTML in prepared text is not shown as text", "<br>" not in left.inner_text())

    page.locator(f'tr.clickable[data-path="{table_field}"]').first.click()
    page.wait_for_timeout(600)
    row = left.locator(".rendered tr.reasoned-highlight")
    check("a cited table row is highlighted alone", row.count() == 1, f"{row.count()} rows")
    if row.count() == 1:
        check("its value cell is filled", row.locator("td.val-cell").count() == 1
              and row.locator("td.val-cell").inner_text().strip() == "7.56",
              row.inner_text().replace("\n", " ")[:60])

    page.locator(f'tr.clickable[data-path="{paraphrase_field}"]').first.click()
    page.wait_for_timeout(600)
    check("a paraphrased value tints its paragraph",
          left.locator(".rendered .blk.reasoned-highlight").count() == 1)
    marks = left.locator(".val-mark, td.val-cell").count()
    check("and marks nothing", marks == 0, f"{marks} marks")

    tabs = [page.locator("#pane-tabs [data-pane]").nth(i).get_attribute("data-pane")
            for i in range(page.locator("#pane-tabs [data-pane]").count())]
    check("the document pane offers Rendered and PDF only", tabs == ["rendered", "pdf"], str(tabs))

    print("\n[overview table]")
    page.goto(f"{base}/#/", wait_until="networkidle")
    page.wait_for_selector("#overview-route", state="visible", timeout=20000)
    page.locator("#overview-rows tr[data-article]").first.hover()
    page.mouse.wheel(0, 2000)
    page.wait_for_timeout(300)
    box = page.locator("#overview-table thead").bounding_box()
    check("header stays visible after scrolling", bool(box) and box["y"] >= 0, str(box))
    total = page.locator("#overview-rows tr[data-article]").count()
    page.locator('#ov-chips [data-status="not-started"]').click()
    page.wait_for_timeout(300)
    check("a status chip writes the URL", "status=not-started" in page.url, page.url)
    shown = page.locator("#overview-rows tr[data-article]").count()
    check("and narrows the rows", shown < total, f"{shown} of {total}")
    page.reload(wait_until="networkidle")
    page.wait_for_selector("#overview-route", state="visible", timeout=20000)
    check("the chip survives a reload",
          page.locator('#ov-chips [data-status="not-started"]').get_attribute("aria-pressed") == "true")

    print("\n[icons]")
    check("icons come from the bundled sprite",
          page.locator('use[href="/static/icons.svg#settings"]').count() >= 1)


def grade_flow(page, base: str, article: str) -> None:
    print("\n[grader bands]")
    page.goto(f"{base}/#/doc/{article}", wait_until="networkidle")
    await_document(page)
    check("a graded document has no flagged-first toggle",
          page.locator("#btn-review-order").count() == 0
          and page.locator("#panel-right [data-review-group]").count() == 0)
    order = page.locator("#panel-right tr.clickable[data-path]")
    check("rows follow document order", order.first.get_attribute("data-path") == "site_name",
          str(order.first.get_attribute("data-path")))
    marks = {
        b: page.locator(f'#panel-right .grade-mark[data-band="{b}"]').count()
        for b in ("high", "medium", "low", "cannot_verify")
    }
    check("band markers render, none for high",
          marks["low"] == 1 and marks["cannot_verify"] == 1
          and marks["medium"] >= 1 and marks["high"] == 0, json.dumps(marks))
    check_cell = "measurements[0].unit"
    check("a row's grade covers its cells",
          page.locator(f'#panel-right tr[data-path="{check_cell}"] .grade-mark').count() == 1)

    chip_title = page.locator("#run-chip").get_attribute("title") or ""
    check("the run chip names the grader model", "checked by claude-flow-1" in chip_title,
          chip_title.replace("\n", " | ")[:90])

    box = page.locator("#source-evidence-overlay")

    def select(path: str) -> str:
        page.locator(f'#panel-right tr[data-path="{path}"] td.value-cell').first.click()
        page.wait_for_timeout(600)
        return box.inner_text()

    text = select("site_name")
    check("a high field shows its band and confidence", "High \u00b7 97%" in text, text[:90])
    extractor = page.locator("#source-evidence-extractor").inner_text()
    graded = page.locator("#source-evidence-check")
    check("the check sits in its own block, apart from the extraction",
          graded.is_visible() and "High" in graded.inner_text()
          and "independent grader" in graded.inner_text().lower()
          and "High" not in extractor and "How it was extracted" in extractor,
          f"{extractor[:60]!r} | {graded.inner_text()[:60]!r}")
    check("the block carries its band", graded.get_attribute("data-band") == "high")
    check("and how it was extracted, with no note for a stated value",
          "How it was extracted: Stated" in text and box.locator(".evidence-basis-note").count() == 0,
          text[:120])
    check("and no extractor confidence score",
          not page.locator("#source-evidence-confidence").is_visible())

    text = select(check_cell)
    check("a check field shows its confidence and the grader's issue",
          "Medium \u00b7 72%" in text and "inferred from the table caption" in text, text[:90])
    check("the extractor's basis and note are visible, not collapsed",
          "How it was extracted: Converted" in text
          and "Depth 0-20 cm split into min and max." in text
          and box.locator("details").count() == 0, text[:160])

    text = select("tillage")
    check("a can't-verify field shows no number",
          "Can't verify" in text and "%" not in text and "only shown in a figure" in text, text[:90])

    text = select("site_country")
    check("an inferred value shows its note", "How it was extracted: Inferred" in text
          and "Country taken from the Nsukka place name." in text, text[:120])
    graded_text = page.locator("#source-evidence-check").inner_text()
    check("the grader block names its model",
          "independent grader" in graded_text.lower() and "claude-flow-1" in graded_text,
          graded_text[:90])
    check("and the extraction group doesn't",
          "claude-flow-1" not in page.locator("#source-evidence-extractor").inner_text())

    print("\n[jumping through flagged fields]")
    jump = page.locator("#flag-jump")
    flagged = page.evaluate("flaggedReviewPaths()")
    check("the counter shows how many unreviewed fields are flagged",
          jump.is_visible() and jump.inner_text() == f"{len(flagged)} flagged",
          jump.inner_text() if jump.is_visible() else "hidden")
    visited = []
    for _ in flagged:
        jump.click()
        visited.append(page.evaluate("state.selectedPath"))
    check("each click selects the next flagged field, in document order",
          visited == flagged, json.dumps(visited)[:90])
    jump.click()
    check("and wraps to the first", page.evaluate("state.selectedPath") == flagged[0])

    section_flow(page, "measurements[0]")
    multiline_edit_flow(page, "site_name")

    print("\n[flags on the overview]")
    page.goto(f"{base}/#/", wait_until="networkidle")
    page.wait_for_selector("#overview-route", state="visible", timeout=20000)
    row = page.locator(f'#overview-rows tr[data-article="{article}"] .ov-flags')
    check("the graded document counts check, low, and can't verify", row.count() == 1
          and row.inner_text().strip() == "3", row.inner_text() if row.count() else "none")
    page.locator('#overview-table th[data-sort="flags"]').click()
    page.locator('#overview-table th[data-sort="flags"]').click()
    page.wait_for_timeout(300)
    check("Flags sorts, most flagged first",
          page.locator("#overview-rows tr[data-article]").first.get_attribute("data-article") == article
          and "sort=flags" in page.url, page.url)
    page.locator('#ov-chips [data-status="flagged"]').click()
    page.wait_for_timeout(300)
    shown = page.locator("#overview-rows tr[data-article]")
    check("the Flagged chip keeps only flagged documents",
          shown.count() == 1 and shown.first.get_attribute("data-article") == article,
          f"{shown.count()} rows")
    page.locator('#ov-chips [data-status="all"]').click()


def section_flow(page, section_path: str) -> None:
    print("\n[collapsible sections]")
    section = page.locator(f'#panel-right .tv-section[data-section-path="{section_path}"]')
    toggle = section.locator(":scope > .tv-heading .tv-section-toggle")
    summary = section.locator(":scope > .tv-section-summary")
    body = section.locator(":scope > .tv-body")
    check("an unreviewed section starts open",
          section.count() == 1 and body.is_visible() and not summary.is_visible())
    toggle.click()
    page.wait_for_timeout(200)
    text = summary.inner_text() if summary.count() else ""
    check("collapsing hides the rows and shows a status summary",
          not body.is_visible() and summary.is_visible()
          and "unreviewed" in text and "flags" in text, text)
    check("the toggle reports the state", toggle.get_attribute("aria-expanded") == "false")
    summary.click()
    page.wait_for_timeout(200)
    check("clicking the summary opens the section", body.is_visible())

    section.locator(':scope > .tv-heading [data-section-action="verify"]').click()
    page.wait_for_timeout(1200)
    check("a section finished during the visit stays open", body.is_visible())
    page.locator("#panel-right tr.clickable[data-path]").first.click()
    page.wait_for_timeout(300)
    text = summary.inner_text() if summary.count() else ""
    check("and collapses once the reviewer selects a field outside it",
          "is-collapsed" in (section.get_attribute("class") or "")
          and "verified" in text and "unreviewed" not in text, text)
    page.reload(wait_until="networkidle")
    await_document(page)
    check("a section complete on load starts collapsed",
          "is-collapsed" in (section.get_attribute("class") or ""))
    toggle.click()
    page.wait_for_timeout(200)
    check("and reopens when the reviewer asks", body.is_visible())
    section.locator(':scope > .tv-heading [data-section-action="clear"]').click()
    page.wait_for_timeout(1200)
    check("clearing it leaves it open", body.is_visible())

    rows = section.locator("tr.clickable[data-path]")
    first = rows.first.get_attribute("data-path") if rows.count() else ""
    toggle.click()
    page.wait_for_timeout(200)
    page.locator("#panel-right tr.clickable[data-path]").first.click()
    page.wait_for_timeout(300)
    for _ in range(40):
        page.locator("#btn-next-unreviewed").click()
        page.wait_for_timeout(150)
        if page.locator("#panel-right tr.selected").first.get_attribute("data-path") == first:
            break
    check("Next opens a collapsed section to reach its field",
          body.is_visible() and page.locator(f'#panel-right tr.selected[data-path="{first}"]').count() == 1,
          str(first))


def multiline_edit_flow(page, path: str) -> None:
    print("\n[multiline edit]")
    page.locator(f'#panel-right .row-edit-action[data-path="{path}"]').first.click()
    page.wait_for_timeout(300)
    control = page.locator(f'#panel-right .inline-edit-form[data-path="{path}"] .inline-edit-input')
    check("free text edits in a textarea", control.evaluate("el => el.tagName") == "TEXTAREA")
    actions = page.locator(f'#panel-right tr[data-path="{path}"] td.status-cell .inline-edit-actions button')
    check("save, cancel and remove take the status cell",
          actions.count() == 3
          and page.locator(f'#panel-right tr[data-path="{path}"] td.status-cell .field-status').count() == 0,
          str(actions.count()))
    box = control.bounding_box()
    cell = page.locator(f'#panel-right tr[data-path="{path}"] td.value-cell').first.bounding_box()
    check("the text box spans the value cell", bool(box and cell) and box["width"] > cell["width"] - 20,
          f"{box and box['width']} of {cell and cell['width']}")
    # A field with several citations binds n/p and the arrow keys to citation
    # navigation; inside the editor they must edit text instead.
    page.evaluate("() => { state.sections = [{label: 'a'}, {label: 'b'}]; state.sectionIndex = 0; }")
    control.fill("first lin")
    control.press("ArrowLeft")
    control.press("ArrowRight")
    control.type("e np")
    check("typing n, p and arrows edits the text, not the citation",
          control.input_value() == "first line np"
          and page.evaluate("() => state.sectionIndex") == 0, repr(control.input_value()))
    control.fill("first line")
    control.press("Shift+Enter")
    control.type("second line")
    check("Shift+Enter adds a line break and keeps editing",
          control.is_visible() and control.input_value() == "first line\nsecond line",
          repr(control.input_value()))
    control.press("Enter")
    page.wait_for_timeout(800)
    cell = page.locator(f'#panel-right tr[data-path="{path}"] td.value-cell').first
    check("Enter saves, and the cell keeps the line break",
          cell.inner_text().strip() == "first line\nsecond line", repr(cell.inner_text()))
    page.locator(f'#panel-right .row-clear-edit-action[data-path="{path}"]').first.click()
    page.wait_for_timeout(800)
    check("clearing the edit restores the extracted value",
          "first line" not in cell.inner_text(), cell.inner_text()[:60])


def version_1_grade_flow(page, base: str, article: str) -> None:
    print("\n[version-1 grades still render]")
    page.goto(f"{base}/#/doc/{article}", wait_until="networkidle")
    await_document(page)
    with contextlib.suppress(Exception):
        page.wait_for_selector("#panel-right .grade-mark", timeout=10000)
    check("a partial verdict shows as check",
          page.locator('#panel-right .grade-mark[data-band="medium"]').count() == 1
          and page.locator('#panel-right .grade-mark[data-band="high"]').count() == 0)
    box = page.locator("#source-evidence-overlay")
    page.locator('#panel-right tr[data-path="site_name"] td.value-cell').first.click()
    page.wait_for_timeout(600)
    text = box.inner_text()
    check("its band and reason show, with no number",
          "Medium" in text and "%" not in text and "names a station, not a farm" in text, text[:90])
    details = box.locator("details.evidence-extraction")
    check("the old extractor note sits in a closed disclosure",
          details.count() == 1 and details.get_attribute("open") is None
          and "How it was extracted" in details.locator("summary").inner_text()
          and "Station name from the site description." not in text, str(details.count()))
    details.locator("summary").click()
    check("and opens to show it", "Station name from the site description." in box.inner_text())


SHOTS: Path | None = None

# Wraps fetch so a check can delay writes, hold or fail the review request, and
# list the writes the page sent.
FETCH_CONTROL = """
window.__sent = []; window.__writeDelay = 0; window.__failReview = false; window.__hold = null;
window.__readDelay = 0;
const realFetch = window.fetch;
window.fetch = async (url, options = {}) => {
  const method = options.method || "GET";
  const review = String(url).includes("/api/curation/");
  if (method !== "GET") {
    window.__sent.push(method + " " + url);
    if (window.__writeDelay) await new Promise(done => setTimeout(done, window.__writeDelay));
  } else if (review && window.__failReview) {
    return new Response("{}", { status: 500 });
  }
  const response = await realFetch(url, options);
  if (method === "GET" && review && window.__readDelay) {
    await new Promise(done => setTimeout(done, window.__readDelay));
  }
  if (method === "GET" && review && window.__hold) {
    const gate = window.__hold;
    window.__hold = null;
    await gate;
  }
  return response;
};
"""


def guarded_page(browser):
    page = browser.new_page(viewport={"width": 1500, "height": 950})
    page.set_default_timeout(8000)
    page.on("pageerror", lambda e: page_errors.append(str(e)))
    page.add_init_script(FETCH_CONTROL)
    return page


def review_bytes(harness: Harness, article: str) -> bytes | None:
    path = harness.project / "data" / "papers" / article / "curated.json"
    return path.read_bytes() if path.exists() else None


def write_review(harness: Harness, article: str, content: bytes | None) -> None:
    path = harness.project / "data" / "papers" / article / "curated.json"
    if content is None:
        path.unlink(missing_ok=True)
    else:
        path.write_bytes(content)


def send(harness: Harness, article: str, method: str, body: dict | None = None, suffix: str = "") -> None:
    request = urllib.request.Request(
        f"{harness.base}/api/curation/{article}/{RUN_A}{suffix}", method=method,
        data=json.dumps(body).encode() if body else None, headers={"Content-Type": "application/json"})
    urllib.request.urlopen(request, timeout=10).close()


def double_delete_flow(page, harness: Harness, article: str) -> None:
    print("\n[a second click can't delete the next added item]")
    write_review(harness, article, None)
    for index, value in enumerate(("s1", "s2", "s3")):
        send(harness, article, "PUT", {"path": f"crops[{3 + index}]", "override": {"op": "add", "value": value}})
    three = review_bytes(harness, article)
    send(harness, article, "DELETE", suffix="/crops[3]")
    two = review_bytes(harness, article)
    panel = page.locator("#panel-right")
    schema = harness.project / "schema" / "extraction.yaml"
    original = schema.read_text()

    def trial(label: str, delay: int, gap: int, *, drifted: bool) -> None:
        write_review(harness, article, three)
        open_review(page, harness.base, article)
        page.evaluate(f"window.__writeDelay = {delay}")
        if drifted:
            button = panel.locator('.row-clear-edit-action[data-path="crops[3]"]')
        else:
            panel.locator('.row-edit-action[data-path="crops[3]"]').click(force=True)
            button = panel.locator('.inline-edit-remove[data-path="crops[3]"]')
        box = button.bounding_box()
        x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        page.mouse.click(x, y)
        page.wait_for_timeout(gap)
        page.mouse.click(x, y)
        page.wait_for_timeout(delay + 900)
        sent = page.evaluate("window.__sent")
        check(f"{label}, server delay {delay} ms, second click after {gap} ms",
              len(sent) == 1 and sent[0].startswith("DELETE") and review_bytes(harness, article) == two,
              f"{len(sent)} sent, {[e['value'] for e in harness.curated(article)['added']]}")

    try:
        for drifted in (False, True):
            if drifted:
                schema.write_text(original + "\n# changed\n")
            for delay, gap in ((0, 0), (0, 150), (200, 0), (200, 80), (200, 150), (200, 300)):
                trial("one-click delete" if drifted else "delete in the editor", delay, gap, drifted=drifted)
    finally:
        schema.write_text(original)

    write_review(harness, article, three)
    open_review(page, harness.base, article)
    page.evaluate("window.__writeDelay = 300")
    panel.locator('.row-edit-action[data-path="crops[3]"]').click(force=True)
    page.evaluate("""async () => {
      const path = "crops[3]";
      const sameButton = document.querySelector(`.inline-edit-remove[data-path="${path}"]`);
      sameButton.click();
      sameButton.click();
      await removeInlineEdit(path);
      await clearAnnotation("crops[4]");
      await saveAnnotation("crops[4]", { override: { op: "add", value: "wrong" } });
    }""")
    page.wait_for_timeout(700)
    check("repeated calls on the old button send one request",
          len(page.evaluate("window.__sent")) == 1 and review_bytes(harness, article) == two,
          str(page.evaluate("window.__sent")))
    page.wait_for_timeout(800)
    check("the list's controls come back", panel.locator('[data-add-item="crops"]').is_enabled()
          and panel.locator('.field-status[data-path="crops[3]"]').is_enabled())

    write_review(harness, article, three)
    open_review(page, harness.base, article)
    page.evaluate("window.__writeDelay = 400")
    panel.locator('.row-edit-action[data-path="crops[4]"]').click(force=True)
    page.keyboard.type("s2 edited")
    page.keyboard.press("Enter")
    check("saving an added item blocks its list until the server answers",
          panel.locator('.row-edit-action[data-path="crops[3]"]').is_disabled()
          and panel.locator('[data-add-item="crops"]').is_disabled()
          and panel.locator('.field-status[data-path="site_name"]').is_enabled())
    page.evaluate("clearAnnotation('crops[3]')")
    page.wait_for_timeout(900)
    check("so a delete can't overtake it",
          [e["value"] for e in harness.curated(article)["added"]] == ["s1", "s2 edited", "s3"]
          and len(page.evaluate("window.__sent")) == 1)


def go(page, article: str) -> None:
    page.evaluate(f"location.hash = '#/doc/{article}'")


LIVE_CONTROLS = (
    "#panel-right .field-status, #panel-right .row-edit-action, #panel-right .section-review-toggle,"
    " #panel-right [data-add-item], #panel-right [data-add-field]")


def loading_flow(page, harness: Harness, first: str, second: str) -> None:
    print("\n[nothing can be decided while a paper loads]")
    write_review(harness, first, None)
    write_review(harness, second, None)
    send(harness, first, "PUT", {"path": "replicates"})
    before = {a: review_bytes(harness, a) for a in (first, second)}
    open_review(page, harness.base, first)
    page.evaluate("() => { window.__hold = new Promise(done => { window.__release = done; }); }")
    go(page, second)
    page.wait_for_timeout(700)
    page.locator("#view-mode-data").click()
    page.locator("#view-mode-review").click()
    controls = page.locator(LIVE_CONTROLS)
    check("redrawing during the load shows no live controls", controls.count() == 0, str(controls.count()))
    if controls.count():
        page.locator('#panel-right .field-status[data-path="site_name"]').click()
    page.evaluate("saveAnnotation('site_name')")
    page.evaluate("clearAnnotation('replicates')")
    page.wait_for_timeout(500)
    check("no write is sent", page.evaluate("window.__sent") == [], str(page.evaluate("window.__sent")))
    check("and neither paper's file changes", {a: review_bytes(harness, a) for a in before} == before)
    page.evaluate("window.__release()")
    page.wait_for_timeout(700)
    check("the controls appear once the review arrives", controls.count() > 0
          and not page.evaluate("state.viewOnly"))

    write_review(harness, first, None)
    write_review(harness, second, None)
    open_review(page, harness.base, second)
    page.evaluate("() => { window.__hold = new Promise(done => { window.__release = done; }); }")
    go(page, first)
    page.wait_for_timeout(600)
    send(harness, first, "PUT", {"path": "site_name"})
    saved = review_bytes(harness, first)
    go(page, second)
    page.wait_for_timeout(600)
    go(page, first)
    page.wait_for_timeout(700)
    check("the later load shows the saved decision", "status-verified" in status_class(page, "site_name"))
    page.evaluate("window.__release()")
    page.wait_for_timeout(500)
    check("a slow earlier load can't overwrite it", "status-verified" in status_class(page, "site_name"),
          status_class(page, "site_name"))
    check("and writes nothing", page.evaluate("window.__sent") == [] and review_bytes(harness, first) == saved)

    write_review(harness, first, None)
    open_review(page, harness.base, first)
    page.evaluate("window.__writeDelay = 500")
    page.locator('#panel-right .section-review-toggle[data-path="measurements[0]"]').click()
    go(page, second)
    page.wait_for_timeout(2500)
    sent = page.evaluate("window.__sent")
    check("a section verify stops when the paper changes",
          len(sent) == 1 and f"/{first}/" in sent[0] and review_bytes(harness, second) is None, str(sent))


def failed_review_flow(page, harness: Harness, article: str) -> None:
    print("\n[a failed review request leaves the paper view only]")
    write_review(harness, article, None)
    send(harness, article, "PUT", {"path": "site_name", "override": {"op": "replace", "value": "Corrected Farm"}})
    before = review_bytes(harness, article)
    page.goto("about:blank")
    page.goto(f"{harness.base}/#/", wait_until="networkidle")
    page.evaluate("window.__failReview = true")
    go(page, article)
    page.wait_for_timeout(1200)
    banner = page.locator("#review-error-warning")
    controls = page.locator(LIVE_CONTROLS)

    def is_view_only(label: str) -> None:
        check(f"{label}: the banner says the review didn't load", banner.is_visible()
              and "could not be loaded" in banner.inner_text(), banner.inner_text())
        check(f"{label}: no controls, and no notice naming an unknown base run",
              controls.count() == 0 and not page.locator("#view-only-notice").is_visible(), str(controls.count()))

    is_view_only("opening a paper")
    if controls.count():
        page.locator('#panel-right .field-status[data-path="site_name"]').click()
    page.evaluate("saveAnnotation('site_name')")
    page.wait_for_timeout(500)
    check("no write is sent and the file keeps the correction",
          page.evaluate("window.__sent") == [] and review_bytes(harness, article) == before)

    open_review(page, harness.base, article)
    page.evaluate("window.__failReview = true")
    page.locator('#panel-right .row-clear-edit-action[data-path="site_name"]').click(force=True)
    page.wait_for_timeout(900)
    is_view_only("a reload after a save")
    sent, before = page.evaluate("window.__sent"), review_bytes(harness, article)
    page.evaluate("saveAnnotation('replicates')")
    page.evaluate("clearAnnotation('site_name')")
    page.wait_for_timeout(500)
    check("and nothing more is sent", len(sent) == 1 and page.evaluate("window.__sent") == sent
          and review_bytes(harness, article) == before, str(sent))
    page.evaluate("window.__failReview = false")
    page.evaluate("loadAnnotations(state.currentId).then(renderExtractionPanel)")
    page.wait_for_timeout(500)
    check("a reload that works brings the review back", not banner.is_visible() and controls.count() > 0)


def shot(page, name: str) -> None:
    if SHOTS is not None:
        page.locator(".panel-right").screenshot(path=str(SHOTS / f"{name}.png"))


def open_review(page, base: str, article: str) -> None:
    page.goto("about:blank")
    page.goto(f"{base}/#/doc/{article}", wait_until="networkidle")
    await_document(page)


def add_item(page, list_path: str, text: str, key: str = "Enter") -> None:
    page.locator(f'#panel-right [data-add-item="{list_path}"]').click()
    page.keyboard.type(text)
    page.keyboard.press(key)
    page.wait_for_timeout(700)


def add_editor(page):
    return page.locator("#panel-right .add-row .inline-edit-input, #panel-right .add-row .inline-edit-select")


def values_flow(page, harness: Harness, article: str) -> None:
    global injecting_failures

    print("\n[approving a whole list]")
    open_review(page, harness.base, article)
    panel = page.locator("#panel-right")
    list_check = panel.locator('.field-cell button.section-review-toggle[data-path="crops"]')
    check("a list of two or more has a checkmark beside its name", list_check.count() == 1)
    check("a list value is shown as text, not HTML", panel.locator("td.value-cell b").count() == 0)
    panel.locator('.row-edit-action[data-path="crops[1]"]').click(force=True)
    page.keyboard.type("bambara")
    page.keyboard.press("Enter")
    page.wait_for_timeout(700)
    check("correcting an item leaves its neighbours unchecked",
          "status-empty" in status_class(page, "crops[0]")
          and "status-empty" in status_class(page, "crops[2]")
          and set(harness.curated(article)["values"]) == {"crops[1]"},
          json.dumps(harness.curated(article).get("values")))
    sent = []
    page.on("request", lambda r: sent.append(r.method) if r.method == "PUT" else None)
    list_check.click()
    page.wait_for_timeout(900)
    values = harness.curated(article)["values"]
    check("the list checkmark approves what's left",
          values.get("crops[0]", {}).get("value") == "maize"
          and values.get("crops[2]", {}).get("value") == "<b>yam</b>", json.dumps(values))
    check("with one request", sent == ["PUT"], str(sent))
    check("and keeps the correction", values.get("crops[1]", {}).get("value") == "bambara"
          and "status-flagged" in status_class(page, "crops[1]"))
    check("every item shows its state",
          "status-verified" in status_class(page, "crops[0]")
          and "status-verified" in status_class(page, "crops[2]"))
    check("and the list shows as done", "section-complete" in (list_check.get_attribute("class") or ""))

    print("\n[a removed item stays, crossed out]")
    panel.locator('.field-status[data-path="crops[1]"]').click()
    panel.locator('.inline-edit-remove[data-path="crops[1]"]').click()
    page.wait_for_timeout(700)
    row = panel.locator('tr[data-path="crops[1]"]')
    check("its row and the run's value stay", row.count() == 1 and "cowpea" in row.inner_text(),
          row.inner_text() if row.count() else "gone")
    check("the value is crossed out", row.locator("del").count() == 1)
    check("the file records the removal", [e["path"] for e in harness.curated(article)["removed"]] == ["crops[1]"])
    shot(page, "removed-item")
    page.locator("#view-mode-data").click()
    data_text = panel.inner_text()
    check("the data view leaves it out", "cowpea" not in data_text and "maize" in data_text)
    page.locator("#data-mode-json").click()
    check("and so does the JSON view", "null" not in panel.inner_text(), panel.inner_text()[-300:])
    page.locator("#data-mode-table").click()
    page.locator("#view-mode-review").click()
    restore = panel.locator('.row-clear-edit-action[data-path="crops[1]"]')
    check("it has a visible restore control",
          restore.get_attribute("aria-label") == "Restore item"
          and restore.evaluate("el => getComputedStyle(el).opacity") == "1")
    restore.click()
    page.wait_for_timeout(700)
    check("restoring brings it back unreviewed", row.locator("del").count() == 0
          and "status-empty" in status_class(page, "crops[1]")
          and not harness.curated(article).get("removed"), json.dumps(harness.curated(article)))

    print("\n[adding list items]")
    add_item(page, "crops", "sorghum")
    added = harness.curated(article).get("added")
    check("Enter saves an added entry", [(e["list"], e["value"]) for e in added] == [("crops", "sorghum")], json.dumps(added))
    row = panel.locator('tr[data-path="crops[3]"]')
    check("it appears after the run's items and reads as approved",
          row.count() == 1 and "sorghum" in row.inner_text()
          and "status-verified" in status_class(page, "crops[3]"))
    check("its source column is empty", row.locator(".source-cell").inner_text().strip() == "")
    row.locator(".value-cell").click()
    check("selecting it shows no evidence",
          page.locator("#source-evidence-lines").inner_text() == "No citation"
          and page.locator("#source-evidence-reasoning").inner_text().strip() == ""
          and page.locator("#panel-left .reasoned-highlight").count() == 0)
    row.locator(".field-status").click()
    page.wait_for_timeout(300)
    check("clicking its check doesn't delete it", len(harness.curated(article)["added"]) == 1
          and panel.locator('.inline-edit-form[data-path="crops[3]"]').count() == 1)
    page.keyboard.press("Escape")
    add_item(page, "crops", "never saved", "Escape")
    check("Esc cancels", add_editor(page).count() == 0 and len(harness.curated(article)["added"]) == 1
          and article in page.url)
    panel.locator('[data-add-item="crops"]').click()
    check("focus lands in the input", page.evaluate(
        "() => document.activeElement.matches('.add-row .inline-edit-input')"))
    check("and the input has a label",
          "Crops" in (add_editor(page).get_attribute("aria-label") or ""))
    shot(page, "list-add-item")
    injecting_failures = True
    status = page.locator("#save-status")
    page.keyboard.press("Enter")
    page.wait_for_timeout(700)
    check("a blank item shows the server's message", "blank" in status.inner_text(), status.inner_text())
    check("and keeps the editor open", add_editor(page).count() == 1)
    page.keyboard.type("sorghum")
    page.keyboard.press("Enter")
    page.wait_for_timeout(700)
    check("a repeated item shows the server's message", "already in crops" in status.inner_text(), status.inner_text())
    check("and keeps the typed text and the focus", add_editor(page).count() == 1
          and add_editor(page).input_value() == "sorghum"
          and page.evaluate("() => document.activeElement.matches('.add-row .inline-edit-input')"))
    injecting_failures = False
    page.locator("#panel-right .add-row .inline-edit-cancel").click()
    add_item(page, "crops", "<i>teff</i>")
    check("markup in an added value is escaped", panel.locator("td.value-cell i").count() == 0
          and "<i>teff</i>" in panel.locator('tr[data-path="crops[4]"]').inner_text())
    panel.locator('.row-edit-action[data-path="crops[4]"]').click(force=True)
    page.locator('.inline-edit-input[data-path="crops[4]"]').fill("teff")
    page.keyboard.press("Enter")
    page.wait_for_timeout(700)
    check("an added item can be edited and stays added",
          [e["value"] for e in harness.curated(article)["added"]] == ["sorghum", "teff"],
          json.dumps(harness.curated(article)["added"]))
    panel.locator('.row-edit-action[data-path="crops[3]"]').click(force=True)
    panel.locator('.inline-edit-remove[data-path="crops[3]"]').click()
    page.wait_for_timeout(700)
    check("an added item can be deleted, and the next one moves up",
          [e["value"] for e in harness.curated(article)["added"]] == ["teff"]
          and "teff" in panel.locator('tr[data-path="crops[3]"]').inner_text()
          and panel.locator('tr[data-path="crops[4]"]').count() == 0)
    listed = next(a for a in api(harness.base, "/api/articles")["articles"] if a["article_id"] == article)
    counts = page.evaluate("reviewStateCounts()")
    check("the page counts fields like the server",
          (counts["total"], counts["reviewed"]) == (listed["n_fields"], listed["n_reviewed"]),
          f'{counts} {listed["n_fields"]} {listed["n_reviewed"]}')

    print("\n[adding fields]")
    check("a list of records has no Add item", panel.locator('[data-add-item^="measurements"]').count() == 0)
    panel.locator('[data-add-field=""]').click()
    options = panel.locator("[data-add-choice]")
    names = [options.nth(i).get_attribute("data-add-choice") for i in range(options.count())]
    check("Add field offers only the simple fields the paper lacks", names == ["site_country", "tillage"], str(names))
    check("focus lands on the first choice", page.evaluate(
        "() => document.activeElement.dataset.addChoice") == "site_country")
    shot(page, "add-field-chooser")
    page.keyboard.press("Escape")
    check("Esc closes the chooser and stays on the document", options.count() == 0 and article in page.url)
    panel.locator('[data-add-field=""]').click()
    panel.locator('[data-add-choice="tillage"]').click()
    check("an enum field offers a dropdown", add_editor(page).evaluate("el => el.tagName") == "SELECT"
          and "no_till" in add_editor(page).inner_text())
    check("with the focus in it", page.evaluate(
        "() => document.activeElement.matches('.add-row .inline-edit-select')"))
    add_editor(page).select_option("no_till")
    add_editor(page).press("Enter")
    page.wait_for_timeout(700)
    entry = harness.curated(article)["values"].get("tillage", {})
    check("the chosen field is saved with no source", entry.get("value") == "no_till" and "source" not in entry, json.dumps(entry))
    check("and shows as an approved row", "status-verified" in status_class(page, "tillage"))
    panel.locator('[data-add-field="measurements[0]"]').click()
    names = [options.nth(i).get_attribute("data-add-choice") for i in range(options.count())]
    check("a record offers only its own missing fields", names == ["standard_error"], str(names))
    options.first.click()
    page.keyboard.type("0.4")
    page.keyboard.press("Enter")
    page.wait_for_timeout(700)
    saved = harness.curated(article)["values"].get("measurements[0].standard_error", {})
    check("and saves it as a number", saved.get("value") == 0.4, json.dumps(saved))
    check("a record with nothing missing has no Add field",
          panel.locator('[data-add-field="measurements[0]"]').count() == 0)
    page.reload(wait_until="networkidle")
    await_document(page)
    check("added values survive a reload", "teff" in panel.inner_text()
          and panel.locator('tr[data-path="tillage"]').count() == 1)

    print("\n[a changed schema turns Add off]")
    schema = harness.project / "schema" / "extraction.yaml"
    original = schema.read_text()
    schema.write_text(original + "\n# changed\n")
    page.reload(wait_until="networkidle")
    await_document(page)
    check("no Add controls", panel.locator("[data-add-item], [data-add-field]").count() == 0
          and "teff" in panel.inner_text())
    check("the list checkmark still works",
          panel.locator('.field-cell button.section-review-toggle[data-path="crops"]').is_enabled())
    schema.write_text(original)


KEPT = "undoing the review first"


def check_drift_advice(page, harness: Harness, article: str) -> None:
    """The banners and tooltips follow the review as it starts and ends."""
    curated = review_bytes(harness, article)

    def texts() -> list[str]:
        return [page.locator("#schema-error-warning").inner_text(),
                page.locator("#source-drift-warning").get_attribute("aria-label") or ""]

    def says(reviewed: bool) -> bool:
        return all((KEPT in t) == reviewed and ("re-extract" in t.lower()) != reviewed for t in texts())

    open_review(page, harness.base, article)
    check("both banners say the review keeps the run", says(True), str(texts()))
    write_review(harness, article, None)
    open_review(page, harness.base, article)
    check("an unreviewed paper's banners say re-extract", says(False), str(texts()))
    panel = page.locator("#panel-right")
    panel.locator('button.field-status[data-path="replicates"]').click()
    page.wait_for_timeout(700)
    check("the first decision changes both banners", review_bytes(harness, article) is not None
          and says(True), str(texts()))
    page.evaluate("() => { clearAnnotation('replicates'); }")
    page.wait_for_timeout(700)
    check("undoing the last one changes them back", review_bytes(harness, article) is None
          and says(False), str(texts()))
    page.goto(f"{harness.base}/#/", wait_until="networkidle")
    page.wait_for_selector("#overview-route", state="visible", timeout=20000)
    marks = page.locator(f'#overview-rows tr[data-article="{article}"] .ov-drift')
    titles = [marks.nth(i).get_attribute("title") or "" for i in range(marks.count())]
    check("an unreviewed paper's tooltips say re-extract", len(titles) == 2
          and all("re-extract" in t.lower() and KEPT not in t for t in titles), str(titles))
    write_review(harness, article, curated)


def view_only_flow(page, harness: Harness, article: str) -> None:
    print("\n[another run is view only]")
    before = harness.curated(article)
    harness.activate(article, RUN_B)
    # Drift on the base run must not be shown as drift on the run on screen.
    run_json = harness.project / "data" / "papers" / article / "extraction-runs" / RUN_A / "run.json"
    recorded = run_json.read_text()
    base_meta = json.loads(recorded)
    base_meta["schema_hash"] = "sha256:older"
    base_meta["inputs"]["prepared_text"] = "sha256:older"
    run_json.write_text(json.dumps(base_meta))
    open_review(page, harness.base, article)
    notice = page.locator("#view-only-notice")
    text = notice.inner_text() if notice.is_visible() else ""
    check("the page says which run the review is based on",
          text.startswith(f"View only. This review is based on run {RUN_A}."), text)
    check("and how to review it again", f"litschema runs activate {article} {RUN_A}" in text, text)
    controls = page.locator(
        "#panel-right .field-status, #panel-right .row-edit-action, #panel-right .row-clear-edit-action,"
        " #panel-right .section-review-toggle, #panel-right [data-add-item], #panel-right [data-add-field],"
        " #panel-right .inline-edit-remove, #panel-right .annotation-action")
    check("no check, edit, delete or Add buttons", controls.count() == 0, str(controls.count()))
    check("no review state", "verified" not in page.locator("#panel-right").inner_text()
          and not page.locator("#review-progress").inner_text().strip()
          and "cowpea" in page.locator("#panel-right").inner_text()
          and "teff" not in page.locator("#panel-right").inner_text())
    check("the base run's drift isn't shown on this run",
          not page.locator("#schema-error-warning").is_visible()
          and not page.locator("#source-drift-warning").is_visible())
    shot(page, "view-only")
    page.locator('#panel-right tr[data-path="crops[0]"] .value-cell').click()
    for key in ("v", "a", "e", "x", " ", "Enter", "Delete", "Backspace", "Shift+V"):
        page.keyboard.press(key)
    for call in ("saveAnnotation('crops[0]')", "clearAnnotation('crops[0]')",
                 "toggleFieldVerification('crops[0]')", "bulkVerifyScope('crops', 'list')",
                 "bulkVerifyScope('', 'section')", "clearVerifiedScope('')", "openInlineEdit('crops[0]')"):
        page.evaluate(call)
    page.wait_for_timeout(600)
    check("shortcuts and actions change nothing", harness.curated(article) == before
          and page.locator("#panel-right .inline-edit-form").count() == 0)
    page.goto(f"{harness.base}/#/", wait_until="networkidle")
    page.wait_for_selector("#overview-route", state="visible", timeout=20000)
    marks = page.locator(f'#overview-rows tr[data-article="{article}"] .ov-drift')
    titles = [marks.nth(i).get_attribute("title") or "" for i in range(marks.count())]
    check("the overview names the run its drift describes",
          len(titles) == 2 and all(RUN_A in t for t in titles), str(titles)[:160])
    check("and says the review keeps it", all(KEPT in t and "re-extract" not in t.lower() for t in titles),
          str(titles))
    harness.activate(article, RUN_A)
    check_drift_advice(page, harness, article)
    run_json.write_text(recorded)
    open_review(page, harness.base, article)
    check("activating the base run brings the review back", not notice.is_visible()
          and "status-verified" in status_class(page, "crops[0]"))


def stale_tab_flow(page, harness: Harness, article: str) -> None:
    global injecting_failures

    print("\n[a missing list, then a stale tab]")
    open_review(page, harness.base, article)
    panel = page.locator("#panel-right")
    panel.locator('[data-add-field=""]').click()
    panel.locator('[data-add-choice="crops"]').click()
    page.keyboard.type("millet")
    page.keyboard.press("Enter")
    page.wait_for_timeout(700)
    check("a missing list offered by Add field gets its first item",
          [(e["list"], e["value"]) for e in harness.curated(article)["added"]] == [("crops", "millet")]
          and panel.locator('tr[data-path="crops[0]"]').count() == 1)
    check("and the list then offers Add item", panel.locator('[data-add-item="crops"]').count() == 1)
    page.locator("#view-mode-data").click()
    check("the data view shows the added list", "millet" in panel.inner_text())
    page.locator("#view-mode-review").click()

    (harness.project / "data" / "papers" / article / "curated.json").unlink()
    open_review(page, harness.base, article)
    panel.locator('.row-edit-action[data-path="site_name"]').click(force=True)
    page.locator('.inline-edit-input[data-path="site_name"]').fill("typed by hand")
    request = urllib.request.Request(
        f"{harness.base}/api/curation/{article}/{RUN_B}", method="PUT",
        data=json.dumps({"path": "replicates"}).encode(), headers={"Content-Type": "application/json"})
    urllib.request.urlopen(request, timeout=10).close()
    injecting_failures = True
    page.locator('.inline-edit-input[data-path="site_name"]').press("Enter")
    page.wait_for_timeout(900)
    control = page.locator('.inline-edit-input[data-path="site_name"]')
    check("the server's message shows", f"based on run {RUN_B}" in page.locator("#save-status").inner_text(),
          page.locator("#save-status").inner_text())
    check("the typed text stays", control.count() == 1 and control.input_value() == "typed by hand")
    check("the page turns view only", page.locator("#view-only-notice").is_visible()
          and panel.locator(".field-status").count() == 0)
    injecting_failures = False


def broken_review_flow(page, harness: Harness, article: str) -> None:
    print("\n[an unreadable curated file]")
    path = harness.project / "data" / "papers" / article / "curated.json"
    path.write_text("{not json")
    open_review(page, harness.base, article)
    check("keeps its banner and is view only", page.locator("#review-error-warning").is_visible()
          and not page.locator("#view-only-notice").is_visible()
          and page.locator("#panel-right .field-status, #panel-right [data-add-field]").count() == 0)
    check("and isn't written", path.read_text() == "{not json")
    path.unlink()

    print("\n[a null list and an added record]")
    extraction_file = path.parent / "extraction-runs" / RUN_A / "agent-extraction.json"
    extraction = json.loads(extraction_file.read_text())
    extraction_file.write_text(json.dumps({**extraction, "crops": None}))
    request = urllib.request.Request(
        f"{harness.base}/api/curation/{article}/{RUN_A}", method="PUT",
        data=json.dumps({"path": "measurements[1]", "override": {
            "op": "add", "value": {"outcome": "bulk density", "unit": "g/cm3"}}}).encode(),
        headers={"Content-Type": "application/json"})
    urllib.request.urlopen(request, timeout=10).close()
    open_review(page, harness.base, article)
    panel = page.locator("#panel-right")
    row = panel.locator('tr[data-path="measurements[1].outcome"]')
    check("an added record shows as approved, with nothing to edit inside it",
          row.count() == 1 and "status-verified" in status_class(page, "measurements[1].outcome")
          and row.locator(".row-edit-action").count() == 0
          and panel.locator('[data-add-field="measurements[1]"]').count() == 0)
    check("a null list has no pencil", panel.locator('.row-edit-action[data-path="crops"]').count() == 0)
    add_item(page, "crops", "rye")
    check("and takes a first item", panel.locator('tr[data-path="crops[0]"]').count() == 1
          and [e["value"] for e in harness.curated(article)["added"] if e["list"] == "crops"] == ["rye"],
          json.dumps(harness.curated(article).get("added")))


def add_three(harness: Harness, article: str) -> bytes | None:
    write_review(harness, article, None)
    for index, value in enumerate(("s1", "s2", "s3")):
        send(harness, article, "PUT", {"path": f"crops[{3 + index}]", "override": {"op": "add", "value": value}})
    return review_bytes(harness, article)


def overlapping_reload_flow(page, harness: Harness, article: str) -> None:
    print("\n[a list stays blocked until the newest reload is on screen]")
    panel = page.locator("#panel-right")
    for label, fail in (("slow reload", False), ("failed reload", True)):
        add_three(harness, article)
        send(harness, article, "PUT", {"path": "replicates"})
        open_review(page, harness.base, article)
        page.evaluate("window.__readDelay = 1000")
        panel.locator('.row-edit-action[data-path="crops[3]"]').click(force=True)
        panel.locator('.inline-edit-remove[data-path="crops[3]"]').click()
        page.wait_for_timeout(900)
        if fail:
            page.evaluate("window.__readDelay = 0; window.__failReview = true")
        page.evaluate("() => { clearAnnotation('replicates'); }")
        page.wait_for_timeout(850)
        after = review_bytes(harness, article)
        if fail:
            page.wait_for_timeout(1200)
            check(f"{label}: no stale rows or controls are left", page.evaluate("state.viewOnly")
                  and panel.locator('tr[data-path="crops[3]"]').count() == 0
                  and page.locator(LIVE_CONTROLS).count() == 0)
        else:
            check(f"{label}: the list is still blocked", page.evaluate("listBusy('crops[3]')")
                  and panel.locator('.field-status[data-path="crops[3]"]').is_disabled())
        page.evaluate("() => { clearAnnotation('crops[3]'); }")
        page.wait_for_timeout(300)
        sent = page.evaluate("window.__sent")
        check(f"{label}: a second clear is not sent", len(sent) == 2
              and review_bytes(harness, article) == after, str(sent))
        if not fail:
            page.wait_for_timeout(2000)
            check(f"{label}: it unblocks on the current positions",
                  panel.locator('.field-status[data-path="crops[3]"]').is_enabled()
                  and "s2" in panel.locator('tr[data-path="crops[3]"]').inner_text()
                  and panel.locator('tr[data-path="crops[5]"]').count() == 0)


def two_tabs_flow(browser, harness: Harness, article: str) -> None:
    print("\n[a stale tab can't change an added item that moved]")
    three = add_three(harness, article)
    write_review(harness, article, three)

    def stale_tab(change):
        """Opens the article with s1, s2, s3 in one tab, then changes it in another."""
        write_review(harness, article, three)
        page, other = guarded_page(browser), guarded_page(browser)
        open_review(page, harness.base, article)
        open_review(other, harness.base, article)
        change(other)
        other.wait_for_timeout(900)
        other.close()
        return page, page.locator("#panel-right"), review_bytes(harness, article)

    def delete_first(other) -> None:
        other.locator('#panel-right .row-edit-action[data-path="crops[3]"]').click(force=True)
        other.locator('#panel-right .inline-edit-remove[data-path="crops[3]"]').click()

    def refused(page, label: str, before: bytes | None) -> None:
        page.wait_for_timeout(900)
        text = page.locator("#save-status").inner_text()
        check(f"{label} is refused with a message", "reload and try again" in text, text)
        check(f"{label} leaves the file alone", review_bytes(harness, article) == before
              and len(page.evaluate("window.__sent")) == 1)

    page, panel, before = stale_tab(delete_first)
    panel.locator('.row-edit-action[data-path="crops[4]"]').click(force=True)
    panel.locator('.inline-edit-remove[data-path="crops[4]"]').click()
    refused(page, "a delete", before)
    check("and the rows are reloaded", "s2" in panel.locator('tr[data-path="crops[3]"]').inner_text()
          or panel.locator('.inline-edit-form[data-path="crops[3]"]').count() == 1)
    page.close()

    page, panel, before = stale_tab(delete_first)
    panel.locator('.row-edit-action[data-path="crops[4]"]').click(force=True)
    page.keyboard.type("s2 edited")
    page.keyboard.press("Enter")
    refused(page, "an edit", before)
    control = panel.locator('.inline-edit-input[data-path="crops[3]"]')
    check("the typed text follows its item to the new position",
          control.count() == 1 and control.input_value() == "s2 edited")
    if control.count():
        control.press("Enter")
        page.wait_for_timeout(800)
    check("and saving again changes that item",
          [e["value"] for e in harness.curated(article)["added"]] == ["s2 edited", "s3"])
    page.close()

    page, panel, before = stale_tab(delete_first)
    panel.locator('.row-edit-action[data-path="crops[3]"]').click(force=True)
    page.keyboard.type("s1 edited")
    page.keyboard.press("Enter")
    refused(page, "an edit of a deleted item", before)
    check("its typed text moves to a new item", add_editor(page).count() == 1
          and add_editor(page).input_value() == "s1 edited")
    page.close()

    page, panel, before = stale_tab(lambda other: add_item(other, "crops", "theirs"))
    add_item(page, "crops", "mine")
    refused(page, "an add onto a taken position", before)
    check("the typed text stays, at the next free position", add_editor(page).count() == 1
          and add_editor(page).input_value() == "mine"
          and add_editor(page).get_attribute("data-path") == "crops[7]")
    page.close()

    page, panel, before = stale_tab(delete_first)
    add_item(page, "crops", "late")
    refused(page, "an add past the end", before)
    check("that text stays too", add_editor(page).count() == 1 and add_editor(page).input_value() == "late")
    page.close()

    page, panel, before = stale_tab(delete_first)
    panel.locator('.row-edit-action[data-path="crops[4]"]').click(force=True)
    page.keyboard.type("held open")
    page.evaluate("loadAnnotations(state.currentId).then(() => renderExtractionPanel())")
    page.wait_for_timeout(500)
    panel.locator(".inline-edit-input").press("Enter")
    refused(page, "an edit opened before a reload", before)
    page.close()


def seen_item_flow(page, harness: Harness, article: str) -> None:
    print("\n[a delete acts on the item the row shows]")
    schema = harness.project / "schema" / "extraction.yaml"
    original = schema.read_text()
    panel = page.locator("#panel-right")
    first = panel.locator('.row-clear-edit-action[data-path="crops[3]"]')
    row = panel.locator('tr[data-path="crops[3]"] .value-cell')

    def added() -> list:
        return [e["value"] for e in harness.curated(article).get("added", [])]

    def start() -> None:
        schema.write_text(original)
        add_three(harness, article)
        for name in ("outcome", "value", "unit", "depth_min_cm"):
            send(harness, article, "PUT", {"path": f"measurements[0].{name}"})
        schema.write_text(original + "\n# changed\n")
        open_review(page, harness.base, article)

    try:
        start()
        send(harness, article, "DELETE", suffix="/crops[3]")
        page.once("dialog", lambda d: d.accept())
        page.evaluate("""async () => {
          document.querySelector('#reviewer-id').value = '0000-0002-1825-0097';
          await runBackfill();
        }""")
        page.wait_for_timeout(400)
        check("attributing reviews redraws the rows it reloaded", row.inner_text() == "s2", row.inner_text())
        seen, before = row.inner_text(), added()
        first.click(force=True)
        page.wait_for_timeout(900)
        check("so a delete takes the item on screen", added() == [v for v in before if v != seen],
              f"saw {seen}, left {added()}")

        for label, values, changed in (
            ("text", ("s1", "s2"), None),
            ("a record", ({"outcome": "a"}, {"outcome": "b"}), "measurements"),
        ):
            write_review(harness, article, None)
            base = "crops[3]" if changed is None else "measurements[1]"
            name = base.split("[")[0]
            index = int(base.split("[")[1][:-1])
            schema.write_text(original)
            for i, value in enumerate(values):
                send(harness, article, "PUT", {"path": f"{name}[{index + i}]", "override": {"op": "add", "value": value}})
            schema.write_text(original + "\n# changed\n")
            open_review(page, harness.base, article)
            send(harness, article, "DELETE", suffix=f"/{base}")
            before = review_bytes(harness, article)
            page.evaluate("""async () => {
              applyAnnotationPayload(await fetchAnnotations(state.currentId));
            }""")
            if changed is None:
                first.click(force=True)
            else:
                page.evaluate(f"clearAnnotation('{base}')")
            page.wait_for_timeout(900)
            check(f"{label}: a row drawn before a reload is refused",
                  review_bytes(harness, article) == before
                  and "reload and try again" in page.locator("#save-status").inner_text(),
                  page.locator("#save-status").inner_text())

        print("\n[nothing else can be decided during a bulk clear]")
        start()
        page.evaluate("window.__writeDelay = 350")
        section = panel.locator('.tv-section[data-section-path="measurements[0]"]')
        if section.locator(':scope > .tv-body').is_hidden():
            section.locator(':scope > .tv-heading .tv-section-toggle').click()
        page.evaluate("() => { clearVerifiedScope('measurements[0]'); }")
        page.wait_for_timeout(100)
        send(harness, article, "DELETE", suffix="/crops[3]")
        page.wait_for_timeout(700)
        check("the page is blocked", first.is_disabled()
              and panel.locator('.field-status[data-path="site_name"]').is_disabled())
        box = first.bounding_box()
        page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        for call in ("clearAnnotation('crops[3]')", "saveAnnotation('site_name')",
                     "openInlineEdit('site_name')", "bulkVerifyScope('crops', 'list')"):
            page.evaluate(f"() => {{ {call}; }}")
        page.wait_for_timeout(2600)
        sent = page.evaluate("window.__sent")
        check("only the bulk clear was sent", len(sent) == 4
              and all("/measurements[0]." in entry for entry in sent), str(sent))
        check("and the other items are untouched", added() == ["s2", "s3"]
              and "site_name" not in harness.curated(article).get("values", {}), str(added()))
        check("the page unblocks on what it now shows", first.is_enabled() and row.inner_text() == "s2"
              and panel.locator('.field-status[data-path="site_name"]').is_enabled(), row.inner_text())
    finally:
        schema.write_text(original)


def second_enter_flow(browser, harness: Harness, article: str) -> None:
    print("\n[a second Enter or click can't re-create a deleted item]")

    def stale(only_one: bool):
        """s1 is being edited here and has been deleted elsewhere."""
        three = add_three(harness, article)
        if only_one:
            write_review(harness, article, None)
            send(harness, article, "PUT", {"path": "crops[3]", "override": {"op": "add", "value": "s1"}})
            send(harness, article, "PUT", {"path": "site_name"})
        else:
            assert three
        page = guarded_page(browser)
        open_review(page, harness.base, article)
        page.locator('#panel-right .row-edit-action[data-path="crops[3]"]').click(force=True)
        page.keyboard.type("s1 edited")
        send(harness, article, "DELETE", suffix="/crops[3]")
        return page, review_bytes(harness, article)

    def unwritten(page, label: str, before: bytes | None) -> None:
        page.wait_for_timeout(1000)
        sent = page.evaluate("window.__sent")
        check(f"{label}: nothing is written", review_bytes(harness, article) == before and len(sent) == 1, str(len(sent)))
        box = add_editor(page)
        check(f"{label}: the text is on screen, without the focus", box.count() == 1
              and box.input_value() == "s1 edited" and box.is_visible()
              and page.evaluate("() => !document.activeElement.matches('input, textarea, select, button')"))

    for only_one in (False, True):
        where = "the last item" if only_one else "one of three"
        for delay, gap in ((0, 0), (0, 60), (0, 150), (0, 300), (200, 150), (200, 300)):
            page, before = stale(only_one)
            page.evaluate(f"window.__writeDelay = {delay}")
            page.keyboard.press("Enter")
            page.wait_for_timeout(gap)
            page.keyboard.press("Enter")
            unwritten(page, f"{where}, Enter after {gap} ms, server delay {delay} ms", before)
            page.close()
        for delay, gap in ((0, 0), (0, 60), (0, 150), (0, 300), (200, 300)):
            page, before = stale(only_one)
            page.evaluate(f"window.__writeDelay = {delay}")
            box = page.locator('#panel-right .inline-edit-save[data-path="crops[3]"]').bounding_box()
            x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
            page.mouse.click(x, y)
            page.wait_for_timeout(gap)
            page.mouse.click(x, y)
            unwritten(page, f"{where}, save clicked again after {gap} ms, server delay {delay} ms", before)
            page.close()

    page, before = stale(False)
    page.keyboard.press("Enter")
    page.wait_for_timeout(1500)
    save = page.locator("#panel-right .add-row .inline-edit-save")
    check("the box can't be saved until someone goes into it", save.is_disabled())
    page.evaluate("() => { document.querySelector('.add-row .inline-edit-save')?.click(); }")
    page.evaluate("saveInlineEdit('crops[5]')")
    page.wait_for_timeout(400)
    check("even by its own handlers", review_bytes(harness, article) == before)
    add_editor(page).click()
    page.keyboard.press("Enter")
    page.wait_for_timeout(800)
    check("a click into it and Enter adds the text",
          [e["value"] for e in harness.curated(article)["added"]] == ["s2", "s3", "s1 edited"],
          json.dumps(harness.curated(article)["added"]))
    page.close()


def main() -> int:
    global SHOTS
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--project", type=Path, default=DEFAULT_PROJECT,
        help="project to copy and drive (default: the verifier_flow fixture)",
    )
    parser.add_argument(
        "--keep", action="store_true", help="leave the temp copy in place for inspection"
    )
    parser.add_argument("--shots", type=Path, help="save screenshots in this folder")
    args = parser.parse_args()
    SHOTS = args.shots
    if SHOTS is not None:
        SHOTS.mkdir(parents=True, exist_ok=True)

    harness = Harness(args.project, args.keep)
    try:
        harness.start()
        run_flow(harness)
    finally:
        harness.stop()

    print("\n" + ("FAILURES: " + ", ".join(failures) if failures else "ALL CHECKS PASSED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

"""The run page shows the skipped rows card and the language picker, and drops a stale export.

The UI has no JavaScript test runner, so this reads the source of the pages."""

import re
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[2]
SRC = PLUGIN / "static" / "ui" / "template" / "src"


def ui_source(relative):
    path = SRC / relative
    if not path.exists():
        pytest.skip("UI source is not part of this deployment")
    return path.read_text(encoding="utf-8")


def export_language_codes():
    source = (PLUGIN / "core" / "export" / "xlsx.py").read_text(encoding="utf-8")
    block = re.search(r"LANGUAGE_NAMES = \{(.*?)\n\}", source, re.DOTALL)
    assert block, "LANGUAGE_NAMES not found in core/export/xlsx.py"
    return re.findall(r'"([a-z]{2,3})":', block.group(1))


def test_drop_zone_accepts_every_file_type_of_the_route_and_shows_a_chip_for_each():
    source = ui_source("pages/NewRunPage.jsx")
    declared = re.search(r"const ACCEPTED_TYPES = \[(.*?)\]", source)
    assert declared
    types = re.findall(r"'(\.\w+)'", declared.group(1))
    routes = (PLUGIN / "routes" / "runs.py").read_text(encoding="utf-8")
    route_types = re.search(r"RUN_FILE_EXTENSIONS = \((.*?)\)", routes).group(1)
    assert types == re.findall(r'"(\.\w+)"', route_types) == [".xlsx", ".docx", ".pdf", ".png", ".jpg", ".jpeg"]
    assert "accept={ACCEPTED_TYPES.join(',')}" in source
    assert "ACCEPTED_TYPES.map(type => (" in source and "label={type}" in source
    assert "Only ${ACCEPTED_TYPES.join(', ')} files are supported" in source
    assert "later milestone" not in source.split("export default function")[1].split("Stepper")[0]


def test_language_picker_codes_equal_the_export_language_names():
    source = ui_source("components/LanguagePicker.jsx")
    declared = re.search(r"export const LANGUAGE_CODES = \[(.*?)\]", source, re.DOTALL)
    assert declared, "LANGUAGE_CODES is not exported"
    assert re.findall(r"'([a-z]{2,3})'", declared.group(1)) == export_language_codes()


def test_language_picker_posts_the_chosen_code_to_the_language_route():
    source = ui_source("components/LanguagePicker.jsx")
    assert "apiPost(`/runs/${runId}/language`, { language: next })" in source
    assert "setError(err.message)" in source
    assert "disabled={busy}" in source


def test_run_page_shows_the_language_picker_to_editors_only():
    source = ui_source("pages/RunPage.jsx")
    shown = re.search(r"\{me\.can_edit && canChangeLanguage\(run\) && \(\s*<LanguagePicker.*?/>\s*\)\}", source, re.DOTALL)
    assert shown, "the language picker is not behind can_edit and canChangeLanguage"
    assert source.count("<LanguagePicker") == 1
    assert "language={run.language}" in shown.group(0)
    assert "onChanged={updated => setState(" in shown.group(0)
    assert "`Language ${formatLanguage(run.language)}`" in source, "the language text stays for everyone"


def test_language_change_is_offered_only_once_questions_are_extracted():
    source = ui_source("lib/runs.js")
    locked = re.search(r"const LANGUAGE_LOCKED_STATUSES = \[(.*?)\]", source)
    assert locked and re.findall(r"'(\w+)'", locked.group(1)) == ["draft", "queued", "syncing", "extracting"]
    assert "export const canChangeLanguage = run => run.progress?.total > 0 && !LANGUAGE_LOCKED_STATUSES.includes(run.status)" in source
    routes = (PLUGIN / "routes" / "runs.py").read_text(encoding="utf-8")
    assert "{lifecycle.DRAFT, lifecycle.QUEUED, lifecycle.SYNCING, lifecycle.EXTRACTING}" in routes


def test_stored_export_older_than_the_language_change_is_not_the_newest_download():
    page = ui_source("pages/RunPage.jsx")
    helpers = ui_source("lib/runs.js")
    assert page.count("latestExport(") == 1
    assert "const stored = latestExport(run.exports, run.language_changed_at)" in page
    stale = re.search(r"export const isStaleExport = \(item, languageChangedAt\) => \((.*?)\n\)", helpers, re.DOTALL)
    assert stale and "Date.parse(item.created_at) < Date.parse(languageChangedAt)" in stale.group(1)
    assert ".filter(item => !isStaleExport(item, languageChangedAt))" in helpers


def test_download_links_and_buttons_read_the_stored_export_that_skips_the_stale_one():
    source = ui_source("pages/RunPage.jsx")
    assert "const storedHref = stored ? apiDownloadUrl(`/runs/${id}/exports/${stored.id}/download`) : null" in source
    assert "const viewerHref = storedHref || (hasQuestions ? apiDownloadUrl(`/runs/${id}/workbook`) : null)" in source
    assert "const newest = run.status === 'finished' ? stored : null" in source
    assert "partialHref={viewerHref}" in source
    assert "onClick={exportExcel}" in source, "an editor with no fresh export builds a new one"


def test_run_page_renders_the_skipped_rows_card_from_the_extraction_progress():
    source = ui_source("pages/RunPage.jsx")
    assert ("<SkippedRows skipped={run.progress?.extraction?.skipped} "
            "total={run.progress?.extraction?.skipped_total} />") in source


def test_ended_run_with_no_questions_still_shows_the_sources_card():
    page = ui_source("pages/RunPage.jsx")
    assert "{(live || !hasQuestions) && <SourcesUsed runId={run.id} sources={run.sources} summary={run.sources_summary} />}" in page
    assert page.count("<SourcesUsed") == 1
    assert "{hasQuestions && <ResultsSection run={run} />}" in page
    results = ui_source("components/ResultsSection.jsx")
    assert "{!live && <SourcesUsed runId={run.id} sources={run.sources} summary={run.sources_summary} inline />}" in results


def test_skipped_rows_card_lists_place_text_and_reason_and_hides_when_empty():
    source = ui_source("components/SkippedRows.jsx")
    assert "if (count === 0) return null" in source
    assert "Skipped rows ({count})" in source
    assert "{place(entry.location)}" in source and "{entry.text}" in source
    assert "REASONS[entry.reason] || entry.reason" in source
    assert "Showing the first ${items.length} of ${count}." in source
    declared = re.search(r"const REASONS = \{(.*?)\n\}", source, re.DOTALL)
    assert declared
    assert re.findall(r"^\s*(\w+):", declared.group(1), re.MULTILINE) == [
        "heading", "not_a_question", "page_failed", "page_image_not_supported", "image_too_large"]
    assert "page_image_not_supported: 'Page image format not supported'," in source
    assert "image_too_large: 'Image larger than 5 MB'," in source

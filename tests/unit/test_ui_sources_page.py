"""The Sources page offers the three source types and keeps edits behind the editor check.

The UI has no JavaScript test runner, so this reads the source of the components."""

import re
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "static" / "ui" / "template" / "src"


def ui_source(relative):
    path = SRC / relative
    if not path.exists():
        pytest.skip("UI source is not part of this deployment")
    return path.read_text(encoding="utf-8")


def test_add_card_offers_every_source_type_and_sends_its_settings():
    source = ui_source("components/AddSourceCard.jsx")
    for value in ("uploaded_files", "sharepoint", "other_toolkit"):
        assert f"value: '{value}'" in source
    assert "'/sources/credentials'" in source and "<ToolkitIndexFields" in source
    assert "'/sources/toolkits'" in ui_source("components/ToolkitIndexFields.jsx")
    assert re.search(r"apiPost\('/sources', \{[^}]*settings: settings\(\)", source)


def test_edit_form_has_the_enabled_switch_and_the_toolkit_pickers():
    source = ui_source("components/SourceDetail.jsx")
    assert re.search(r"<Switch checked=\{enabled\}", source)
    assert "const body = { name: name.trim(), role, enabled }" in source
    assert re.search(r"otherToolkit && <ToolkitIndexFields", source)
    assert "body.settings = { toolkit_id: Number(toolkit.toolkitId), index_name: toolkit.indexName }" in source


def test_credential_field_holds_a_title_and_never_a_secret_input():
    for relative in ("components/AddSourceCard.jsx", "components/SourceDetail.jsx"):
        source = ui_source(relative)
        assert "type=\"password\"" not in source and "type='password'" not in source
        assert "elitea_title" in source


def test_settings_form_and_patch_are_for_editors_only():
    source = ui_source("components/SourceDetail.jsx")
    block = re.search(r"\{canEdit && \(\s*<>\s*<Typography[^>]*>Settings</Typography>(.*?)</>", source, re.DOTALL)
    assert block and "<SourceSettings" in block.group(1)
    assert "apiPatch(`/sources/${source.id}`" in source
    assert "export const apiPatch" in ui_source("lib/api.js")


def test_catalog_search_serves_files_and_sharepoint_and_toolkit_sources_get_a_note():
    source = ui_source("components/SourceDetail.jsx")
    assert re.search(r"source\.type === 'other_toolkit' \? \(.*has no item list.*\) : <CatalogSearch source=\{source\} />", source, re.DOTALL)
    assert "source.type === 'sharepoint' && <CatalogSearch" not in source


def test_catalog_search_filters_only_when_categories_exist():
    source = ui_source("components/SourceDetail.jsx")
    assert re.search(r"result\.categories\.length > 0 && \(\s*<TextField[^>]*label=\"Category\"", source)


def test_running_sync_is_read_from_the_status_line_so_a_dead_sync_unlocks_the_page():
    for relative in ("pages/SourcesPage.jsx", "components/SourceDetail.jsx"):
        source = ui_source(relative)
        assert "sync_state === 'indexing'" not in source
        assert "status_line === 'syncing'" in source


def test_file_upload_is_only_for_uploaded_files_sources():
    source = ui_source("components/SourceDetail.jsx")
    assert "const uploadsFiles = source.type === 'uploaded_files'" in source
    assert "{uploadsFiles && canEdit && (" in source
    page = ui_source("pages/SourcesPage.jsx")
    assert "source.type === 'uploaded_files' && (" in page
    assert "sharepoint: 'SharePoint'" in page and "other_toolkit: 'Existing toolkit'" in page


def test_sync_sends_the_signed_in_users_tokens_of_the_source_credential():
    page = ui_source("pages/SourcesPage.jsx")
    tokens = ui_source("lib/oauthTokens.js")
    assert "await syncPayload(state.items.find(source => source.id === id))" in page
    assert "apiPost(`/sources/${id}/sync`, {})" not in page
    assert "'elitea_mcp_tokens_v1'" in tokens
    assert "key.startsWith(prefix)" in tokens and "`${configurationUuid}:`" in tokens
    assert "source?.type === 'sharepoint'" in tokens and "configuration_uuid" in tokens
    assert "localStorage" not in tokens

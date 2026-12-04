"""Config routes: create with every field, save as a new version, read versions, compare, copy, defaults, run labels."""

import pytest
from plugins.questionnaire_plugin.core.db.base import utcnow
from plugins.questionnaire_plugin.core.db.models import (
    CatalogItem,
    Config,
    ConfigVersion,
    Run,
    Source,
)
from plugins.questionnaire_plugin.tests.unit import test_contexts_api
from plugins.questionnaire_plugin.tests.unit.test_api_authz import (
    ADMIN,
    EDITOR,
    P1,
    P2,
    VIEWER,
    hdr,
)
from sqlalchemy import select

env = test_contexts_api.env
CONFLICT = "changed by someone else, reload"
EXCLUSION = {"kind": "text", "text": "skip the HR section"}
SETTINGS = {"max_references": 4, "show_suggestions": False}


def add_source(sf, project=P1, deleted=False, role="primary"):
    with sf() as s:
        row = Source(project_id=project, name="More", type="uploaded_files", scope={}, status="ok", is_deleted=deleted,
                     role=role)
        s.add(row)
        s.commit()
        return row.id


def add_catalog(sf, source_id, key="a.docx", name="A.docx", category=None, removed=False, project=P1):
    with sf() as s:
        s.add(CatalogItem(project_id=project, source_id=source_id, item_key=key, kind="file", name=name,
                          metadata_={"category": category} if category else {},
                          removed_at=utcnow() if removed else None))
        s.commit()


def document(source_id=1, key="a.docx", **extra):
    return {"kind": "document", "source_id": source_id, "key": key, **extra}


def category(source_id=1, value="Policy"):
    return {"kind": "category", "source_id": source_id, "category": value}


def full_body(**over):
    body = {"name": "Bank", "description": "For banks", "sources": [1], "exclusions": [EXCLUSION], "guidance": "Be brief.",
            "overall_context_ids": [], "group_contexts": [], "answer_settings": SETTINGS, "change_note": "first"}
    body.update(over)
    return body


def make(c, **over):
    response = c.post("/backend/configs", json=full_body(**over), headers=hdr(EDITOR))
    assert response.status_code == 201, response.get_json()
    return response.get_json()


def save(c, config_id, base, **over):
    fields = {k: v for k, v in full_body().items() if k not in ("name", "description")}
    fields.update(over)
    return c.put(f"/backend/configs/{config_id}", json={**fields, "base_version": base}, headers=hdr(EDITOR))


def test_create_a_config_with_sources_exclusions_guidance_and_contexts(env):
    c, _, sf = env
    first, second = test_contexts_api.new_context(c), test_contexts_api.new_context(c, name="Terms", text="Terms text")
    body = make(c, overall_context_ids=[first["id"]], group_contexts=[{"group": "Vendor", "context_ids": [second["id"]]}])
    assert body["current_version"] == 1
    latest = body["latest"]
    assert (latest["sources"], latest["exclusions"], latest["guidance"], latest["answer_settings"]) == (
        [1], [EXCLUSION], "Be brief.", SETTINGS)
    assert latest["overall_context_version_ids"] == [test_contexts_api.version_id_of(sf, first["id"])]
    assert latest["group_contexts"] == [{"group": "Vendor", "context_version_ids": [test_contexts_api.version_id_of(sf, second["id"])]}]
    assert latest["created_by"] == EDITOR and latest["change_note"] == "first"
    assert [e["name"] for e in body["contexts"]["overall"]] == ["Glossary"]
    assert c.get(f"/backend/configs/{body['id']}", headers=hdr(VIEWER)).get_json()["latest"] == latest


def test_a_name_and_description_only_config_keeps_version_zero_and_the_first_save_makes_version_one(env):
    c, _, sf = env
    body = c.post("/backend/configs", json={"name": "Empty", "description": "d"}, headers=hdr(EDITOR)).get_json()
    assert (body["current_version"], body["latest"]) == (0, None)
    with sf() as s:
        assert s.query(ConfigVersion).count() == 0
    assert save(c, body["id"], 0).get_json()["current_version"] == 1


LONG = "x" * 20001
TECHNICAL = [{"model": "gpt-SENTINEL"}, {"prompt": "SENTINEL"}, {"temperature": 0.2}, {"version": 3}, {"owner_user_id": 7},
             {"created_by": 7}, {"base_version": 0}]
BAD_VALUES = [
    {"sources": list(range(1, 12))}, {"sources": [True]}, {"sources": ["1"]}, {"sources": 1}, {"sources": [0]}, {"sources": [999]},
    {"exclusions": [{"kind": "regex", "text": "a"}]}, {"exclusions": [{"kind": "text", "text": "a" * 2001}]},
    {"exclusions": [{"kind": "text", "text": "  "}]}, {"exclusions": [{"kind": "text", "text": "a", "extra": 1}]},
    {"exclusions": [{"kind": "text", "text": "a"}] * 201}, {"exclusions": "a"}, {"exclusions": [{"kind": "text", "text": "a\x00b"}]},
    {"guidance": LONG}, {"guidance": 5}, {"guidance": "a\x00b"}, {"change_note": "n" * 501}, {"change_note": ["n"]},
    {"answer_settings": {"max_references": 0}}, {"answer_settings": {"max_references": 11}}, {"answer_settings": {"max_references": True}},
    {"answer_settings": {"max_references": "3"}}, {"answer_settings": {"show_suggestions": 1}}, {"answer_settings": {"model": "x"}},
    {"answer_settings": []}, {"overall_context_ids": [999]}, {"overall_context_ids": "a"},
    {"group_contexts": [{"group": "g", "context_ids": [999]}]}, {"group_contexts": [{"group": "", "context_ids": []}]},
    {"name": ""}, {"name": "n" * 256}, {"description": 5},
]


@pytest.mark.parametrize("extra", TECHNICAL + BAD_VALUES, ids=lambda e: next(iter(e)) + str(len(str(e))))
def test_a_config_refuses_technical_and_unknown_fields_and_bad_bounds(env, extra):
    c, _, sf = env
    response = c.post("/backend/configs", json=full_body(**extra), headers=hdr(EDITOR))
    assert response.status_code == 400, response.get_json()
    assert response.get_json()["ok"] is False and "SENTINEL" not in response.get_data(as_text=True)
    with sf() as s:
        assert s.query(Config).count() == 0 and s.query(ConfigVersion).count() == 0
    assert c.post("/backend/configs", json=full_body(), headers=hdr(EDITOR)).status_code == 201   # the rest of the body is valid


@pytest.mark.parametrize("extra", TECHNICAL[:-1] + BAD_VALUES[:-3], ids=lambda e: next(iter(e)) + str(len(str(e))))
def test_a_save_refuses_the_same_bad_input_and_writes_no_version(env, extra):
    c, _, sf = env
    config_id = make(c)["id"]
    response = save(c, config_id, 1, **extra)
    assert response.status_code == 400, response.get_json()
    with sf() as s:
        assert s.get(Config, config_id).current_version == 1 and s.query(ConfigVersion).count() == 1


def test_a_create_and_a_save_name_every_unknown_key_in_the_message(env):
    c, _, _ = env
    config_id = make(c)["id"]
    created = c.post("/backend/configs", json=full_body(exclusion=[], zebra=1), headers=hdr(EDITOR))
    saved = save(c, config_id, 1, exclusion=[], zebra=1)
    for response in (created, saved):
        assert response.status_code == 400, response.get_json()
        assert response.get_json()["error"].endswith("exclusion, zebra")


def test_a_group_with_no_contexts_is_kept_as_saved(env):
    c, _, _ = env
    context = test_contexts_api.new_context(c)
    groups = [{"group": "Empty", "context_ids": []}, {"group": "Vendor", "context_ids": [context["id"]]}]
    body = make(c, group_contexts=groups)
    assert [g["group"] for g in body["latest"]["group_contexts"]] == ["Empty", "Vendor"]
    assert body["latest"]["group_contexts"][0]["context_version_ids"] == []
    assert [(g["group"], len(g["contexts"])) for g in body["contexts"]["groups"]] == [("Empty", 0), ("Vendor", 1)]
    saved = save(c, body["id"], 1, group_contexts=groups[:1]).get_json()["latest"]
    assert saved["group_contexts"] == [{"group": "Empty", "context_version_ids": []}]


def test_the_version_list_holds_short_rows_and_the_detail_route_holds_the_body(env):
    c, _, _ = env
    config_id = make(c)["id"]
    save(c, config_id, 1, guidance="two", change_note="second")
    rows = c.get(f"/backend/configs/{config_id}/versions", headers=hdr(VIEWER)).get_json()["items"]
    assert [r["version"] for r in rows] == [2, 1]
    assert set(rows[0]) == {"id", "version", "change_note", "created_by", "created_at"} and rows[0]["change_note"] == "second"
    assert c.get(f"/backend/configs/{config_id}/versions/2", headers=hdr(VIEWER)).get_json()["guidance"] == "two"


def test_a_source_of_another_project_or_a_deleted_one_is_refused(env):
    c, _, sf = env
    foreign, gone = add_source(sf, project=P2), add_source(sf, deleted=True)
    for sources in ([foreign], [gone], [1, foreign]):
        response = c.post("/backend/configs", json=full_body(sources=sources), headers=hdr(EDITOR))
        assert response.status_code == 400 and "sources" in response.get_json()["error"]
    assert c.post("/backend/configs", json=full_body(sources=[1, add_source(sf)]), headers=hdr(EDITOR)).status_code == 201


@pytest.mark.parametrize("field,value", [
    ("sources", [1] * 10), ("exclusions", [EXCLUSION] * 200), ("guidance", "g" * 20000), ("change_note", "n" * 500),
    ("exclusions", [{"kind": "text", "text": "t" * 2000}]), ("guidance", "Привіт, світе 🌍 ǅ"),
    ("answer_settings", {"max_references": 10, "show_suggestions": True}), ("answer_settings", {}),
])
def test_values_at_the_cap_are_accepted_and_kept_as_sent(env, field, value):
    c, _, _ = env
    latest = make(c, **{field: value})["latest"]
    assert latest[field] == ([1] if field == "sources" else value)


def test_duplicate_sources_keep_the_first_place_and_blank_guidance_is_none(env):
    c, _, sf = env
    two = add_source(sf)
    latest = make(c, sources=[two, 1, two], guidance="   ", change_note=" ")["latest"]
    assert (latest["sources"], latest["guidance"], latest["change_note"]) == ([two, 1], None, None)


def test_defaults_come_from_the_admin_settings(env):
    c, _, _ = env
    assert c.get("/backend/configs/defaults", headers=hdr(VIEWER)).get_json() == {
        "run.max_references": 3, "run.show_suggestions": True}
    assert c.put("/backend/settings/run.max_references", json={"value": 5}, headers=hdr(ADMIN)).status_code == 200
    assert c.get("/backend/configs/defaults", headers=hdr(EDITOR)).get_json() == {
        "run.max_references": 5, "run.show_suggestions": True}
    assert c.get("/backend/configs/defaults", headers=hdr(ADMIN, project=P2)).get_json()["run.max_references"] == 3


def test_three_saves_make_three_read_only_versions(env):
    c, _, _ = env
    config_id = make(c)["id"]
    for base, guidance in ((1, "two"), (2, "three"), (3, "four")):
        assert save(c, config_id, base, guidance=guidance).get_json()["current_version"] == base + 1
    for number, guidance in ((1, "Be brief."), (2, "two"), (3, "three"), (4, "four")):
        one = c.get(f"/backend/configs/{config_id}/versions/{number}", headers=hdr(VIEWER)).get_json()
        assert (one["version"], one["guidance"]) == (number, guidance)
    listed = c.get(f"/backend/configs/{config_id}/versions", headers=hdr(VIEWER)).get_json()
    assert [v["version"] for v in listed["items"]] == [4, 3, 2, 1] and listed["total"] == 4
    page = c.get(f"/backend/configs/{config_id}/versions?limit=1&offset=1", headers=hdr(VIEWER)).get_json()
    assert [v["version"] for v in page["items"]] == [3]
    for number in (0, 5):
        assert c.get(f"/backend/configs/{config_id}/versions/{number}", headers=hdr(VIEWER)).status_code == 404
    for method in ("put", "post", "delete", "patch"):
        assert getattr(c, method)(f"/backend/configs/{config_id}/versions/1", json={}, headers=hdr(ADMIN)).status_code == 405
        assert getattr(c, method)(f"/backend/configs/{config_id}/versions", json={}, headers=hdr(ADMIN)).status_code == 405


def test_a_save_without_a_change_still_makes_a_version(env):
    c, _, _ = env
    config_id = make(c)["id"]
    assert save(c, config_id, 1).get_json()["current_version"] == 2


@pytest.mark.parametrize("base", [0, 2, -1, "1", True, None, 1.0])
def test_a_stale_or_malformed_base_version_is_refused_and_writes_nothing(env, base):
    c, _, sf = env
    config_id = make(c)["id"]
    response = save(c, config_id, base)
    assert response.status_code == (409 if base in (0, 2) else 400), response.get_json()
    if response.status_code == 409:
        assert response.get_json()["error"] == CONFLICT
    with sf() as s:
        assert s.get(Config, config_id).current_version == 1 and s.query(ConfigVersion).count() == 1


def test_a_save_without_base_version_is_refused(env):
    c, _, _ = env
    config_id = make(c)["id"]
    assert c.put(f"/backend/configs/{config_id}", json={"sources": [1]}, headers=hdr(EDITOR)).status_code == 400


def rename(c, config_id, headers=None, **fields):
    return c.put(f"/backend/configs/{config_id}", json=fields, headers=headers or hdr(EDITOR))


def test_a_rename_changes_the_config_and_makes_no_new_version(env):
    c, _, sf = env
    config = make(c)
    response = rename(c, config["id"], name="  Bank 日本 é  ", description="New text")
    assert response.status_code == 200, response.get_json()
    body = response.get_json()
    assert (body["name"], body["description"], body["current_version"]) == ("Bank 日本 é", "New text", 1)
    assert body["latest"] == config["latest"]
    with sf() as s:
        row = s.get(Config, config["id"])
        assert (row.name, row.current_version) == ("Bank 日本 é", 1) and s.query(ConfigVersion).count() == 1
    assert c.get(f"/backend/configs/{config['id']}", headers=hdr(VIEWER)).get_json()["name"] == "Bank 日本 é"


def test_a_rename_of_one_field_keeps_the_other_and_a_null_description_clears_it(env):
    c, _, _ = env
    config_id = make(c)["id"]
    assert rename(c, config_id, name="Only name").get_json()["description"] == "For banks"
    renamed = rename(c, config_id, description="Only text").get_json()
    assert (renamed["name"], renamed["description"]) == ("Only name", "Only text")
    cleared = rename(c, config_id, description=None).get_json()
    assert (cleared["name"], cleared["description"], cleared["current_version"]) == ("Only name", None, 1)


def test_a_rename_of_a_config_with_no_version_does_not_make_version_one(env):
    c, _, sf = env
    config_id = c.post("/backend/configs", json={"name": "Empty"}, headers=hdr(EDITOR)).get_json()["id"]
    body = rename(c, config_id, name="Still empty").get_json()
    assert (body["name"], body["current_version"], body["latest"]) == ("Still empty", 0, None)
    with sf() as s:
        assert s.query(ConfigVersion).count() == 0


def test_a_rename_after_later_versions_needs_no_base_version(env):
    c, _, _ = env
    config_id = make(c)["id"]
    assert save(c, config_id, 1).status_code == 200   # version 2
    assert rename(c, config_id, name="Late").status_code == 200


def test_a_save_with_a_name_makes_a_version_and_renames_together(env):
    c, _, sf = env
    config_id = make(c)["id"]
    response = save(c, config_id, 1, guidance="Changed", name="Renamed", description="Now")
    assert response.status_code == 200, response.get_json()
    body = response.get_json()
    assert (body["name"], body["description"], body["current_version"], body["latest"]["guidance"]) == ("Renamed", "Now", 2, "Changed")
    with sf() as s:
        assert s.query(ConfigVersion).count() == 2


def test_a_base_version_alone_with_a_name_still_makes_a_version(env):
    c, _, _ = env
    config_id = make(c)["id"]
    body = rename(c, config_id, name="Two", base_version=1).get_json()
    assert (body["name"], body["current_version"]) == ("Two", 2)


def test_a_stale_save_with_a_name_answers_conflict_and_does_not_rename(env):
    c, _, sf = env
    config_id = make(c)["id"]
    assert save(c, config_id, 0, name="Nope").status_code == 409
    with sf() as s:
        assert (s.get(Config, config_id).name, s.query(ConfigVersion).count()) == ("Bank", 1)


@pytest.mark.parametrize("fields", [
    {"name": ""}, {"name": "   "}, {"name": None}, {"name": 5}, {"name": ["a"]}, {"name": "n" * 256},
    {"description": 5}, {"description": "d" * 2001}, {"name": "Fine", "description": ["x"]},
    {"name": "Fine", "model": "SENTINEL"}, {"name": "Fine", "owner_user_id": 7}, {}, [],
], ids=lambda f: str(f)[:30])
def test_a_rename_refuses_bad_input_and_changes_nothing(env, fields):
    c, _, sf = env
    config_id = make(c)["id"]
    response = c.put(f"/backend/configs/{config_id}", json=fields, headers=hdr(EDITOR))
    assert response.status_code == 400, response.get_json()
    assert response.get_json()["ok"] is False and "SENTINEL" not in response.get_data(as_text=True)
    with sf() as s:
        row = s.get(Config, config_id)
        assert (row.name, row.description, row.current_version) == ("Bank", "For banks", 1)


def test_a_save_with_a_bad_field_and_a_name_changes_neither(env):
    c, _, sf = env
    config_id = make(c)["id"]
    assert save(c, config_id, 1, name="Renamed", sources=[999]).status_code == 400
    with sf() as s:
        assert (s.get(Config, config_id).name, s.get(Config, config_id).current_version) == ("Bank", 1)


def test_names_and_descriptions_at_the_cap_are_accepted_in_a_rename(env):
    c, _, _ = env
    config_id = make(c)["id"]
    body = rename(c, config_id, name="n" * 255, description="d" * 2000).get_json()
    assert (len(body["name"]), len(body["description"])) == (255, 2000)


def test_a_viewer_cannot_rename_a_config(env):
    c, _, sf = env
    config_id = make(c)["id"]
    response = rename(c, config_id, headers=hdr(VIEWER), name="Viewer")
    assert response.status_code == 403, response.get_json()
    with sf() as s:
        assert s.get(Config, config_id).name == "Bank"


def test_a_save_that_loses_the_race_answers_conflict(env):
    c, _, sf = env
    config_id = make(c)["id"]
    with sf() as s:
        s.add(ConfigVersion(project_id=P1, config_id=config_id, version=2, created_at=test_contexts_api.service.utcnow()))
        s.commit()
    assert save(c, config_id, 1).status_code == 409
    with sf() as s:
        assert s.get(Config, config_id).current_version == 1
    assert save(c, config_id, 1, guidance="again").status_code == 409


def test_a_save_replaces_the_whole_field_set(env):
    c, _, _ = env
    context = test_contexts_api.new_context(c)
    config_id = make(c, overall_context_ids=[context["id"]])["id"]
    latest = save(c, config_id, 1, sources=[], exclusions=[], guidance=None, answer_settings={}).get_json()["latest"]
    assert (latest["sources"], latest["exclusions"], latest["guidance"], latest["answer_settings"]) == ([], [], None, {})
    assert latest["overall_context_version_ids"] == [] and latest["group_contexts"] == []


def test_a_context_edit_after_a_save_does_not_change_the_saved_version(env):
    c, _, sf = env
    context = test_contexts_api.new_context(c)
    config_id = make(c, overall_context_ids=[context["id"]])["id"]
    old_version_id = test_contexts_api.version_id_of(sf, context["id"])
    c.put(f"/backend/contexts/{context['id']}", json={"text": "changed"}, headers=hdr(EDITOR))
    assert c.get(f"/backend/configs/{config_id}/versions/1", headers=hdr(VIEWER)).get_json()[
        "overall_context_version_ids"] == [old_version_id]
    assert save(c, config_id, 1, overall_context_ids=[context["id"]]).get_json()["latest"][
        "overall_context_version_ids"] == [test_contexts_api.version_id_of(sf, context["id"])]


def test_compare_lists_the_changed_fields(env):
    c, _, _ = env
    config_id = make(c)["id"]
    other = {"kind": "text", "text": "skip legal"}
    save(c, config_id, 1, guidance="Be long.", exclusions=[other])
    body = c.get(f"/backend/configs/{config_id}/compare?from=1&to=2", headers=hdr(VIEWER)).get_json()
    assert [ch["field"] for ch in body["changes"]] == ["exclusions", "guidance"]
    exclusions, guidance = body["changes"]
    assert (exclusions["added"], exclusions["removed"]) == ([other], [EXCLUSION])
    assert (guidance["old"], guidance["new"]) == ("Be brief.", "Be long.")
    assert c.get(f"/backend/configs/{config_id}/compare?from=2&to=2", headers=hdr(VIEWER)).get_json()["changes"] == []


@pytest.mark.parametrize("query,status", [
    ("", 400), ("from=1", 400), ("from=a&to=1", 400), ("from=1&to=%C2%B2", 400), ("from=0&to=1", 400), ("from=-1&to=1", 400),
    ("from=1&to=1.5", 400), ("from=1&to=" + "9" * 5000, 400), ("from=1&to=3", 404), ("from=1&to=2", 200)])
def test_compare_checks_both_version_numbers(env, query, status):
    c, _, _ = env
    config_id = make(c)["id"]
    save(c, config_id, 1)
    assert c.get(f"/backend/configs/{config_id}/compare?{query}", headers=hdr(VIEWER)).status_code == status


def test_compare_of_pure_values():
    from plugins.questionnaire_plugin.core.configs.compare import compare_versions
    old = {"sources": [1, 2], "exclusions": [], "guidance": None, "group_contexts": [{"group": "a", "context_version_ids": [1]}],
           "answer_settings": {"max_references": 3}}
    assert compare_versions(old, dict(old)) == []
    reordered = compare_versions(old, {**old, "sources": [2, 1]})
    assert reordered == [{"field": "sources", "old": [1, 2], "new": [2, 1], "added": [], "removed": [], "updated": []}]
    changed = compare_versions(old, {**old, "guidance": "g", "answer_settings": {"max_references": 4},
                                     "group_contexts": [{"group": "b", "context_version_ids": [2]}]})
    assert [ch["field"] for ch in changed] == ["guidance", "group_contexts", "answer_settings"]
    assert changed[1]["added"] == [{"group": "b", "context_version_ids": [2]}] and "added" not in changed[0]
    assert compare_versions({"guidance": ""}, {"guidance": None}) == []


def test_compare_counts_a_repeated_item_so_a_dropped_copy_is_not_a_reorder():
    from plugins.questionnaire_plugin.core.configs.compare import compare_versions
    same = {"kind": "text", "text": "skip HR"}
    other = {"kind": "text", "text": "skip IT"}
    dropped = compare_versions({"exclusions": [same, same]}, {"exclusions": [same]})
    assert [(ch["added"], ch["removed"]) for ch in dropped] == [([], [same])]
    gained = compare_versions({"sources": [1]}, {"sources": [1, 1]})
    assert [(ch["added"], ch["removed"]) for ch in gained] == [([1], [])]
    mixed = compare_versions({"exclusions": [same, same, other]}, {"exclusions": [other, same]})
    assert [(ch["added"], ch["removed"]) for ch in mixed] == [([], [same])]
    reordered = compare_versions({"exclusions": [same, same, other]}, {"exclusions": [other, same, same]})
    assert [(ch["added"], ch["removed"]) for ch in reordered] == [([], [])]


def test_copy_makes_a_new_config_and_keeps_the_original(env):
    c, _, _ = env
    original = make(c)
    copy = c.post(f"/backend/configs/{original['id']}/copy", headers=hdr(EDITOR))
    assert copy.status_code == 201
    body = copy.get_json()
    assert body["id"] != original["id"] and body["name"] == "Copy of Bank" and body["current_version"] == 1
    fields = ("sources", "exclusions", "guidance", "overall_context_version_ids", "group_contexts", "answer_settings")
    assert {k: body["latest"][k] for k in fields} == {k: original["latest"][k] for k in fields}
    assert save(c, body["id"], 1, guidance="changed").status_code == 200
    again = c.get(f"/backend/configs/{original['id']}", headers=hdr(VIEWER)).get_json()
    assert again["current_version"] == 1 and again["latest"]["guidance"] == "Be brief."
    assert c.get("/backend/configs", headers=hdr(VIEWER)).get_json()["total"] == 2


def test_copy_of_a_version_zero_config_stays_at_version_zero_and_a_long_name_is_cut(env):
    c, _, sf = env
    created = c.post("/backend/configs", json={"name": "n" * 255}, headers=hdr(EDITOR)).get_json()
    copy = c.post(f"/backend/configs/{created['id']}/copy", headers=hdr(EDITOR)).get_json()
    assert (copy["current_version"], copy["latest"], len(copy["name"])) == (0, None, 255)
    with sf() as s:
        assert s.query(ConfigVersion).count() == 0


def test_the_list_pages_newest_first_and_hides_deleted_configs(env):
    c, _, sf = env
    ids = [make(c, name=f"C{i}")["id"] for i in range(3)]
    with sf() as s:
        s.get(Config, ids[1]).is_deleted = True
        s.commit()
    body = c.get("/backend/configs?limit=1000&offset=-4", headers=hdr(VIEWER)).get_json()
    assert (body["total"], body["limit"], body["offset"]) == (2, 200, 0)
    assert [i["id"] for i in body["items"]] == [ids[2], ids[0]]
    assert c.get("/backend/configs?limit=0", headers=hdr(VIEWER)).get_json()["limit"] == 1
    assert c.get("/backend/configs", headers=hdr(ADMIN, project=P2)).get_json()["total"] == 0


@pytest.mark.parametrize("call", [
    lambda c, i, h: c.get(f"/backend/configs/{i}", headers=h),
    lambda c, i, h: c.get(f"/backend/configs/{i}/versions", headers=h),
    lambda c, i, h: c.get(f"/backend/configs/{i}/versions/1", headers=h),
    lambda c, i, h: c.get(f"/backend/configs/{i}/compare?from=1&to=1", headers=h),
    lambda c, i, h: c.post(f"/backend/configs/{i}/copy", headers=h),
    lambda c, i, h: c.put(f"/backend/configs/{i}", json={"base_version": 1}, headers=h),
    lambda c, i, h: c.put(f"/backend/configs/{i}", json={"name": "Again"}, headers=h),
])
def test_an_unknown_deleted_or_foreign_config_answers_not_found_before_any_other_check(env, call):
    c, _, sf = env
    config_id = make(c)["id"]
    assert call(c, config_id, hdr(EDITOR)).status_code in (200, 201)
    assert call(c, 999, hdr(EDITOR)).status_code == 404
    assert call(c, config_id, hdr(ADMIN, project=P2)).status_code == 404
    with sf() as s:
        s.get(Config, config_id).is_deleted = True
        s.commit()
    assert call(c, config_id, hdr(EDITOR)).status_code == 404


def test_post_to_configs_is_registered_once(env):
    c, _, _ = env
    rules = [r for r in c.application.url_map.iter_rules() if r.rule == "/backend/configs" and "POST" in r.methods]
    assert len(rules) == 1


def test_config_labels_name_the_config_and_version_of_each_run(env):
    from plugins.questionnaire_plugin.core.configs.service import config_labels
    c, _, sf = env
    config_id = make(c)["id"]
    save(c, config_id, 1)
    gone = make(c, name="Gone")["id"]
    with sf() as s:
        version_one = s.execute(select(ConfigVersion.id).where(ConfigVersion.config_id == config_id, ConfigVersion.version == 1)).scalar_one()
        s.get(Config, gone).is_deleted = True
        runs = [Run(project_id=P1, name="pinned", config_id=config_id, config_version_id=version_one),
                Run(project_id=P1, name="draft", config_id=config_id, status="draft"), Run(project_id=P1, name="none"),
                Run(project_id=P1, name="deleted", config_id=gone),
                Run(project_id=P1, name="started with no pin", config_id=config_id, status="queued")]
        s.add_all(runs)
        s.commit()
        pinned, draft, none, deleted, unpinned = runs
        labels = config_labels(s, P1, runs)
        assert config_labels(s, P1, [none]) == {} and config_labels(s, P1, []) == {}
        assert config_labels(s, P2, runs) == {}
    assert labels[pinned.id] == {"config_name": "Bank", "config_version": 1}
    assert labels[draft.id] == {"config_name": "Bank", "config_version": 2}
    assert labels[deleted.id]["config_name"] == "Gone" and none.id not in labels
    # a started run that pinned nothing never shows a version that a later save made
    assert labels[unpinned.id] == {"config_name": "Bank", "config_version": None}


def test_a_draft_clone_of_a_run_with_no_pinned_version_shows_no_version_in_list_and_detail(env):
    c, _, sf = env
    config_id = make(c)["id"]
    save(c, config_id, 1)
    with sf() as s:
        version_one = s.execute(select(ConfigVersion.id).where(ConfigVersion.config_id == config_id, ConfigVersion.version == 1)).scalar_one()
        unpinned = Run(project_id=P1, name="clone, no pin", config_id=config_id, status="draft", relation="clone")
        pinned = Run(project_id=P1, name="clone, pinned", config_id=config_id, config_version_id=version_one,
                     status="draft", relation="clone")
        fresh = Run(project_id=P1, name="new draft", config_id=config_id, status="draft")
        s.add_all([unpinned, pinned, fresh])
        s.commit()
        ids = (unpinned.id, pinned.id, fresh.id)
    listed = {row["id"]: row for row in c.get("/backend/runs", headers=hdr(EDITOR)).get_json()["items"]}
    assert [listed[i]["config_version"] for i in ids] == [None, 1, 2]
    for run_id, expected in zip(ids, (None, 1, 2)):
        detail = c.get(f"/backend/runs/{run_id}", headers=hdr(EDITOR))
        assert detail.status_code == 200, detail.get_json()
        assert detail.get_json()["config_version"] == expected


@pytest.mark.parametrize("big", [2**31, 2**63, 10**30])
def test_a_source_id_above_the_id_bound_is_refused_with_400_on_create_and_save(env, big):
    c, _, sf = env
    created = c.post("/backend/configs", json=full_body(sources=[big]), headers=hdr(EDITOR))
    assert created.status_code == 400, created.get_json()
    assert created.get_json()["error"].startswith("sources must be a list")
    config_id = make(c)["id"]
    saved = save(c, config_id, 1, sources=[big])
    assert saved.status_code == 400 and saved.get_json()["error"].startswith("sources must be a list")
    with sf() as s:
        assert s.query(Config).count() == 1 and s.query(ConfigVersion).count() == 1


def test_the_largest_source_id_passes_the_bound_and_then_is_unknown(env):
    c, _, _ = env
    response = c.post("/backend/configs", json=full_body(sources=[2**31 - 1]), headers=hdr(EDITOR))
    assert response.status_code == 400 and response.get_json()["error"] == "sources: one of the sources does not exist"


@pytest.mark.parametrize("query", ["from=1&to=2147483648", "from=2147483648&to=1", "from=1&to=9999999999"])
def test_compare_refuses_a_version_number_above_the_id_bound(env, query):
    c, _, _ = env
    config_id = make(c)["id"]
    response = c.get(f"/backend/configs/{config_id}/compare?{query}", headers=hdr(VIEWER))
    assert response.status_code == 400, response.get_json()


@pytest.mark.parametrize("number,status", [(2**31, 400), (10**30, 400), (2**31 - 1, 404), (1, 200)])
def test_a_version_read_refuses_a_number_above_the_id_bound(env, number, status):
    c, _, _ = env
    config_id = make(c)["id"]
    response = c.get(f"/backend/configs/{config_id}/versions/{number}", headers=hdr(VIEWER))
    assert response.status_code == status, response.get_json()


@pytest.mark.parametrize("field", ["name", "description"])
def test_a_nul_byte_in_a_name_or_description_is_refused_on_create_and_rename(env, field):
    c, _, sf = env
    created = c.post("/backend/configs", json=full_body(**{field: "a\x00b"}), headers=hdr(EDITOR))
    assert created.status_code == 400 and created.get_json()["error"].startswith(field), created.get_json()
    config = make(c)
    renamed = rename(c, config["id"], **{field: "a\x00b"})
    assert renamed.status_code == 400 and renamed.get_json()["error"].startswith(field), renamed.get_json()
    with sf() as s:
        row = s.get(Config, config["id"])
        assert (row.name, row.description) == ("Bank", "For banks") and s.query(Config).count() == 1


def test_compare_shows_an_edited_context_as_updated_not_added_and_removed(env):
    c, _, sf = env
    context = test_contexts_api.new_context(c)
    other = test_contexts_api.new_context(c, name="Terms", text="Terms text")
    group = [{"group": "Vendor", "context_ids": [other["id"]]}]
    config_id = make(c, overall_context_ids=[context["id"]], group_contexts=group)["id"]
    first = test_contexts_api.version_id_of(sf, context["id"])
    c.put(f"/backend/contexts/{context['id']}", json={"text": "changed"}, headers=hdr(EDITOR))
    c.put(f"/backend/contexts/{other['id']}", json={"text": "changed too"}, headers=hdr(EDITOR))
    assert save(c, config_id, 1, overall_context_ids=[context["id"]], group_contexts=group).status_code == 200
    second = test_contexts_api.version_id_of(sf, context["id"])
    body = c.get(f"/backend/configs/{config_id}/compare?from=1&to=2", headers=hdr(VIEWER)).get_json()
    overall, groups = body["changes"]
    assert overall["field"] == "overall_context_version_ids" and groups["field"] == "group_contexts"
    assert (overall["added"], overall["removed"]) == ([], [])
    assert overall["updated"] == [{"context_id": context["id"], "old": first, "new": second}]
    assert (groups["added"], groups["removed"]) == ([], [])
    assert [(u["old"]["group"], u["new"]["group"]) for u in groups["updated"]] == [("Vendor", "Vendor")]


def test_compare_still_lists_a_swapped_context_as_added_and_removed(env):
    c, _, sf = env
    first, second = test_contexts_api.new_context(c), test_contexts_api.new_context(c, name="Terms", text="Terms text")
    config_id = make(c, overall_context_ids=[first["id"]])["id"]
    assert save(c, config_id, 1, overall_context_ids=[second["id"]]).status_code == 200
    change = c.get(f"/backend/configs/{config_id}/compare?from=1&to=2", headers=hdr(VIEWER)).get_json()["changes"][0]
    assert change["added"] == [test_contexts_api.version_id_of(sf, second["id"])]
    assert change["removed"] == [test_contexts_api.version_id_of(sf, first["id"])] and change["updated"] == []


def test_compare_of_context_fields_matches_entries_by_context_id():
    from plugins.questionnaire_plugin.core.configs.compare import (
        compare_versions,
        context_version_ids,
    )
    old = {"overall_context_version_ids": [10, 20], "group_contexts": [{"group": "g", "context_version_ids": [30]},
                                                                      {"group": "h", "context_version_ids": [40]}]}
    new = {"overall_context_version_ids": [11, 21, 50], "group_contexts": [{"group": "g", "context_version_ids": [31]},
                                                                           {"group": "h", "context_version_ids": [41, 60]}]}
    assert context_version_ids(old, new) == [10, 20, 30, 40, 11, 21, 50, 31, 41, 60]
    assert context_version_ids({}, {"group_contexts": [{"group": "g"}]}) == []
    # 21 has no known context (a deleted version row): it stands for itself, so 20 and 21 are removed and added
    context_of = {10: 1, 11: 1, 20: 2, 30: 3, 31: 3, 40: 4, 41: 4, 50: 5}
    overall, groups = compare_versions(old, new, context_of)
    assert overall["added"] == [21, 50] and overall["removed"] == [20]
    assert overall["updated"] == [{"old": 10, "new": 11, "context_id": 1}]
    assert [g["group"] for g in groups["added"]] == ["h"] and [g["group"] for g in groups["removed"]] == ["h"]
    assert groups["updated"] == [{"old": {"group": "g", "context_version_ids": [30]}, "new": {"group": "g", "context_version_ids": [31]}}]
    # with no map nothing is matched by context, so the answer is the old added and removed
    plain = compare_versions(old, new)[0]
    assert plain["added"] == [11, 21, 50] and plain["removed"] == [10, 20] and plain["updated"] == []


# ------------------------------------------------------------------ catalog picks and the order of the sources


def config_of(c, config_id):
    return c.get(f"/backend/configs/{config_id}", headers=hdr(VIEWER)).get_json()


def refused(response, message):
    assert response.status_code == 400, response.get_json()
    assert response.get_json()["error"].startswith(message), response.get_json()


def version_count(sf):
    with sf() as s:
        return s.query(ConfigVersion).count()


def test_a_text_and_a_document_exclusion_are_stored_in_order_with_the_catalog_name(env):
    c, _, sf = env
    add_catalog(sf, 1, key="docs/a.docx", name="Policy A.docx")
    pick = document(key="docs/a.docx", name="a name the client made up")
    created = make(c, exclusions=[EXCLUSION, pick])
    stored = [EXCLUSION, {**document(key="docs/a.docx"), "name": "Policy A.docx"}]
    assert created["latest"]["exclusions"] == stored and created["missing_exclusions"] == []
    saved = save(c, created["id"], 1, exclusions=[pick, EXCLUSION]).get_json()
    assert saved["latest"]["exclusions"] == [stored[1], stored[0]]
    assert c.get(f"/backend/configs/{created['id']}/versions/2", headers=hdr(VIEWER)).get_json()["exclusions"] == [
        stored[1], stored[0]]


def test_a_category_exclusion_of_a_listed_category_is_stored(env):
    c, _, sf = env
    add_catalog(sf, 1, category="Policy")
    created = make(c, exclusions=[category()])
    assert created["latest"]["exclusions"] == [category()] and created["missing_exclusions"] == []
    assert save(c, created["id"], 1, exclusions=[category(), EXCLUSION]).status_code == 200


@pytest.mark.parametrize("bad", [
    {"kind": "regex", "text": "a"}, {"kind": "document", "source_id": 1}, {"kind": "document", "key": "a.docx"},
    {**document(), "extra": 1}, {**category(), "key": "a.docx"}, {**category(), "name": "A"}, {**document(), "text": "a"},
    {**document(key="k" * 1025)}, {**document(key="a\x00b")}, {**document(key="")}, {**document(key=5)},
    {**document(), "name": 5}, {**document(), "name": "n\x00"}, {**document(), "name": "n" * 1025},
    {**document(source_id="1")}, {**document(source_id=True)}, {**document(source_id=0)}, {**document(source_id=2**31)},
    {**document(source_id=None)}, {**category(value="c" * 256)}, {**category(value="c\x00")}, {**category(value="")},
    {**category(value=["Policy"])}, {"kind": "document"}, {"kind": ["document"], "source_id": 1, "key": "a.docx"}, "a.docx", None,
], ids=lambda b: str(b)[:40])
def test_a_catalog_exclusion_of_a_wrong_shape_is_refused_and_writes_no_version(env, bad):
    c, _, sf = env
    add_catalog(sf, 1, category="Policy")
    config_id = make(c)["id"]
    refused(c.post("/backend/configs", json=full_body(exclusions=[bad]), headers=hdr(EDITOR)), "each exclusion is")
    refused(save(c, config_id, 1, exclusions=[bad]), "each exclusion is")
    assert version_count(sf) == 1


def test_a_catalog_exclusion_at_the_caps_is_stored(env):
    c, _, sf = env
    add_catalog(sf, 1, key="k" * 1024, name="n" * 1024, category="c" * 255)
    latest = make(c, exclusions=[document(key="k" * 1024), category(value="c" * 255)])["latest"]
    assert latest["exclusions"] == [{**document(key="k" * 1024), "name": "n" * 1024}, category(value="c" * 255)]


def test_a_key_or_a_category_that_the_source_never_listed_is_refused(env):
    c, _, sf = env
    add_catalog(sf, 1, category="Policy")
    two = add_source(sf)
    add_catalog(sf, two, key="other.docx", name="Other", category="Legal")
    config_id = make(c)["id"]
    for pick, message in ((document(key="missing.docx"), "exclusions: a document is not in the catalog"),
                          (category(value="Missing"), "exclusions: a category is not in the catalog"),
                          (document(key="other.docx"), "exclusions: a document is not in the catalog"),
                          (category(value="Legal"), "exclusions: a category is not in the catalog")):
        refused(c.post("/backend/configs", json=full_body(sources=[1, two], exclusions=[pick]), headers=hdr(EDITOR)), message)
        refused(save(c, config_id, 1, sources=[1, two], exclusions=[pick]), message)
    assert version_count(sf) == 1


def test_a_catalog_row_of_another_project_does_not_count(env):
    c, _, sf = env
    add_catalog(sf, 1, key="foreign.docx", project=P2, category="Policy")
    config_id = make(c)["id"]
    refused(save(c, config_id, 1, exclusions=[document(key="foreign.docx")]), "exclusions: a document is not in the catalog")
    refused(save(c, config_id, 1, exclusions=[category()]), "exclusions: a category is not in the catalog")
    assert version_count(sf) == 1


def test_a_catalog_exclusion_of_a_source_that_is_not_in_the_body_is_refused(env):
    c, _, sf = env
    two = add_source(sf)
    add_catalog(sf, two, key="b.docx", name="B", category="Policy")
    config_id = make(c)["id"]
    for pick in (document(source_id=two, key="b.docx"), category(source_id=two)):
        refused(c.post("/backend/configs", json=full_body(exclusions=[pick]), headers=hdr(EDITOR)),
                "exclusions: a catalog entry needs its source in sources")
        refused(save(c, config_id, 1, sources=[1], exclusions=[pick]), "exclusions: a catalog entry needs its source in sources")
        refused(save(c, config_id, 1, sources=[], exclusions=[pick]), "exclusions: a catalog entry needs its source in sources")
    assert save(c, config_id, 1, sources=[1, two], exclusions=[document(source_id=two, key="b.docx"), category(source_id=two)]
                ).status_code == 200


def test_a_catalog_item_that_a_resync_removed_still_saves_and_is_listed_as_missing(env):
    c, _, sf = env
    add_catalog(sf, 1, key="gone.docx", name="Gone", removed=True)
    add_catalog(sf, 1, key="here.docx", name="Here", category="Policy")
    add_catalog(sf, 1, key="old.docx", name="Old", category="Retired", removed=True)
    picks = [EXCLUSION, document(key="gone.docx"), document(key="here.docx"), category(value="Retired"), category()]
    created = make(c, exclusions=picks)
    assert created["missing_exclusions"] == [1, 3]
    assert created["latest"]["exclusions"][1] == {**document(key="gone.docx"), "name": "Gone"}
    assert all("missing_exclusions" not in e for e in created["latest"]["exclusions"])
    assert config_of(c, created["id"])["missing_exclusions"] == [1, 3]
    version = c.get(f"/backend/configs/{created['id']}/versions/1", headers=hdr(VIEWER)).get_json()
    assert version["missing_exclusions"] == [1, 3]
    saved = save(c, created["id"], 1, exclusions=picks).get_json()
    assert saved["current_version"] == 2 and saved["missing_exclusions"] == [1, 3]


def test_a_later_resync_marks_a_stored_pick_without_changing_the_version(env):
    c, _, sf = env
    add_catalog(sf, 1, key="a.docx", category="Policy")
    config_id = make(c, exclusions=[document(), category()])["id"]
    assert config_of(c, config_id)["missing_exclusions"] == []
    with sf() as s:
        for row in s.query(CatalogItem).all():
            row.removed_at = utcnow()
        s.commit()
    body = config_of(c, config_id)
    assert body["missing_exclusions"] == [0, 1] and len(body["latest"]["exclusions"]) == 2
    assert [e["kind"] for e in body["latest"]["exclusions"]] == ["document", "category"]


def test_a_config_with_no_catalog_pick_lists_no_missing_exclusion(env):
    c, _, _ = env
    created = make(c)
    assert created["missing_exclusions"] == []
    empty = c.post("/backend/configs", json={"name": "Empty"}, headers=hdr(EDITOR)).get_json()
    assert empty["latest"] is None and empty["missing_exclusions"] == []
    assert c.get(f"/backend/configs/{created['id']}/versions/1", headers=hdr(VIEWER)).get_json()["missing_exclusions"] == []


def test_a_repeated_catalog_entry_is_stored_once_at_its_first_place():
    from plugins.questionnaire_plugin.core.configs.service import validate_config_body
    other = document(key="b.docx")
    body = validate_config_body({"name": "x", "exclusions": [document(), EXCLUSION, other, document(name="again"), category(),
                                                              EXCLUSION, category()]}, create=True)
    assert body["exclusions"] == [document(), EXCLUSION, other, category(), EXCLUSION]
    assert validate_config_body({"name": "x", "exclusions": [document(), document(source_id=2)]}, create=True)["exclusions"] == [
        document(), document(source_id=2)]


def test_a_viewer_cannot_save_a_catalog_exclusion(env):
    c, _, sf = env
    add_catalog(sf, 1)
    config_id = make(c)["id"]
    fields = {"sources": [1], "exclusions": [document()], "base_version": 1}
    assert c.put(f"/backend/configs/{config_id}", json=fields, headers=hdr(VIEWER)).status_code == 403
    assert c.post("/backend/configs", json=full_body(exclusions=[document()]), headers=hdr(VIEWER)).status_code == 403
    assert version_count(sf) == 1


@pytest.mark.parametrize("roles,order,saved", [
    (("primary", "additional"), (0, 1), True), (("primary", "additional"), (1, 0), False),
    (("additional", "additional"), (0, 1), True), (("additional", "additional"), (1, 0), True),
    (("primary", "primary"), (0, 1), True), (("primary", "primary"), (1, 0), True),
    (("primary", "additional", "primary"), (0, 1, 2), False), (("primary", "additional", "primary"), (0, 2, 1), True),
    (("additional", "primary", "additional"), (0, 1, 2), False), (("additional", "primary", "additional"), (1, 0, 2), True),
    (("additional",), (0,), True), ((), (), True),
])
def test_the_primary_sources_come_before_the_additional_ones_on_create_and_save(env, roles, order, saved):
    c, _, sf = env
    ids = [add_source(sf, role=role) for role in roles]
    sources = [ids[i] for i in order]
    config_id = make(c)["id"]
    created = c.post("/backend/configs", json=full_body(sources=sources), headers=hdr(EDITOR))
    update = save(c, config_id, 1, sources=sources)
    for response in (created, update):
        if saved:
            assert response.status_code in (200, 201), response.get_json()
            assert response.get_json()["latest"]["sources"] == sources
        else:
            refused(response, "sources: the primary sources come first")
    assert version_count(sf) == (3 if saved else 1)


def test_an_unknown_source_keeps_its_own_message_before_the_order_check(env):
    c, _, sf = env
    extra = add_source(sf, role="additional")
    refused(c.post("/backend/configs", json=full_body(sources=[extra, 999]), headers=hdr(EDITOR)),
            "sources: one of the sources does not exist")


def test_an_order_only_save_is_a_new_version_and_compare_shows_it_with_nothing_added_or_removed(env):
    c, _, sf = env
    two = add_source(sf)
    config_id = make(c, sources=[1, two])["id"]
    saved = save(c, config_id, 1, sources=[two, 1]).get_json()
    assert saved["current_version"] == 2 and saved["latest"]["sources"] == [two, 1]
    changes = c.get(f"/backend/configs/{config_id}/compare?from=1&to=2", headers=hdr(VIEWER)).get_json()["changes"]
    assert changes == [{"field": "sources", "old": [1, two], "new": [two, 1], "added": [], "removed": [], "updated": []}]


def test_an_order_only_save_of_catalog_picks_is_a_change_with_nothing_added_or_removed(env):
    c, _, sf = env
    add_catalog(sf, 1, category="Policy")
    config_id = make(c, exclusions=[document(), category()])["id"]
    save(c, config_id, 1, exclusions=[category(), document()])
    changes = c.get(f"/backend/configs/{config_id}/compare?from=1&to=2", headers=hdr(VIEWER)).get_json()["changes"]
    assert [(ch["field"], ch["added"], ch["removed"]) for ch in changes] == [("exclusions", [], [])]


def test_compare_lists_an_added_document_and_a_removed_category(env):
    c, _, sf = env
    add_catalog(sf, 1, key="a.docx", name="A", category="Policy")
    config_id = make(c, exclusions=[category()])["id"]
    save(c, config_id, 1, exclusions=[document()])
    change = c.get(f"/backend/configs/{config_id}/compare?from=1&to=2", headers=hdr(VIEWER)).get_json()["changes"][0]
    assert change["field"] == "exclusions"
    assert change["added"] == [{**document(), "name": "A"}] and change["removed"] == [category()]


def test_copy_keeps_the_source_order_and_the_catalog_picks(env):
    c, _, sf = env
    two = add_source(sf)
    add_catalog(sf, 1, key="a.docx", name="A", category="Policy")
    original = make(c, sources=[two, 1], exclusions=[EXCLUSION, document(), category()])
    copy = c.post(f"/backend/configs/{original['id']}/copy", headers=hdr(EDITOR)).get_json()
    assert copy["latest"]["sources"] == [two, 1]
    assert copy["latest"]["exclusions"] == original["latest"]["exclusions"] and copy["missing_exclusions"] == []


def test_a_version_that_a_role_change_put_out_of_order_stays_readable_and_copies_but_does_not_save_again(env):
    c, _, sf = env
    two = add_source(sf)
    add_catalog(sf, 1, key="a.docx", name="A")
    config = make(c, sources=[1, two], exclusions=[document()])
    with sf() as s:
        s.get(Source, 1).role = "additional"
        s.commit()
    assert config_of(c, config["id"])["latest"]["sources"] == [1, two]
    assert c.get(f"/backend/configs/{config['id']}/versions/1", headers=hdr(VIEWER)).get_json()["sources"] == [1, two]
    copy = c.post(f"/backend/configs/{config['id']}/copy", headers=hdr(EDITOR))
    assert copy.status_code == 201 and copy.get_json()["latest"]["sources"] == [1, two]
    assert copy.get_json()["latest"]["exclusions"] == config["latest"]["exclusions"]
    refused(save(c, config["id"], 1, sources=[1, two], exclusions=[document()]), "sources: the primary sources come first")
    assert save(c, config["id"], 1, sources=[two, 1], exclusions=[document()]).status_code == 200


def test_a_new_run_takes_the_config_sources_in_the_saved_order(env):
    c, _, sf = env
    two = add_source(sf)
    config_id = make(c, sources=[two, 1])["id"]
    run = c.post("/backend/runs", json={"name": "r", "config_id": config_id}, headers=hdr(EDITOR))
    assert run.status_code == 201, run.get_json()
    assert run.get_json()["source_ids"] == [two, 1]
    save(c, config_id, 1, sources=[1, two])
    again = c.post("/backend/runs", json={"name": "r", "config_id": config_id}, headers=hdr(EDITOR))
    assert again.get_json()["source_ids"] == [1, two]


# ------------------------------------------------------------------ exclusion check and answers

SOA = "Statement of Applicability"
OFFERED = "the exclusions or the catalog changed, reload"
NOTHING_OPEN = {"lines": [], "conflicts": [], "limits": [], "open": 0}


def text(value):
    return {"kind": "text", "text": value}


def answer_call(c, config_id, base, *answers, headers=None, **extra):
    return c.post(f"/backend/configs/{config_id}/exclusions/answers", json={"base_version": base, "answers": list(answers), **extra},
                  headers=headers or hdr(EDITOR))


def pick_of(source_id, key):
    return {"kind": "document", "source_id": source_id, "key": key}


def checked(c, config_id):
    return config_of(c, config_id)["exclusion_check"]


def test_a_config_read_shows_clear_choose_and_none_lines(env):
    c, _, sf = env
    add_catalog(sf, 1, key="soa.pdf", name="Org_StatementOfApplicabilityGlobal.pdf")
    add_catalog(sf, 1, key="ir1.docx", name="Incident Response Plan 2013.docx")
    add_catalog(sf, 1, key="ir2.docx", name="Incident Response Plan 2014.docx")
    config_id = make(c, exclusions=[text(SOA), text("Incident Response Plan"), text("Quarterly Revenue Forecast")])["id"]
    check = checked(c, config_id)
    assert [(line["position"], line["outcome"]) for line in check["lines"]] == [(0, "clear"), (1, "choose"), (2, "none")]
    assert check["open"] == 2 and check["lines"][0]["options"][0]["name"] == "Org_StatementOfApplicabilityGlobal.pdf"
    assert len(check["lines"][1]["options"]) == 2 and check["lines"][2]["options"] == []
    assert version_count(sf) == 1


def test_a_config_with_no_version_or_no_text_line_has_no_question(env):
    c, _, sf = env
    empty = c.post("/backend/configs", json={"name": "Empty"}, headers=hdr(EDITOR)).get_json()
    assert empty["exclusion_check"] == NOTHING_OPEN
    add_catalog(sf, 1, category="Policy")
    picks = make(c, exclusions=[category()])
    assert picks["exclusion_check"] == NOTHING_OPEN


def test_the_save_answer_carries_the_check_of_the_new_version(env):
    c, _, sf = env
    add_catalog(sf, 1, key="soa.pdf", name="Org_StatementOfApplicabilityGlobal.pdf")
    config_id = make(c)["id"]
    assert checked(c, config_id)["lines"][0]["outcome"] == "none"
    saved = save(c, config_id, 1, exclusions=[text(SOA)]).get_json()
    assert saved["exclusion_check"]["lines"][0]["outcome"] == "clear" and saved["exclusion_check"]["open"] == 0


def test_a_pick_answer_writes_one_version_and_the_question_is_not_asked_again(env):
    c, _, sf = env
    add_catalog(sf, 1, key="a.docx", name="Statement of Applicability 2013.docx")
    add_catalog(sf, 1, key="b.docx", name="Statement of Applicability 2014.docx")
    add_catalog(sf, 1, key="keep.pdf", name="Keep.pdf")
    config_id = make(c, exclusions=[pick_of(1, "keep.pdf"), text(SOA)])["id"]
    assert checked(c, config_id)["open"] == 1
    response = answer_call(c, config_id, 1, {"position": 1, "text": SOA, "pick": [pick_of(1, "a.docx"), pick_of(1, "b.docx")]})
    assert response.status_code == 200, response.get_json()
    body = response.get_json()
    assert body["current_version"] == 2 and body["latest"]["change_note"] == "clarifications answered"
    assert body["latest"]["exclusions"] == [{**pick_of(1, "keep.pdf"), "name": "Keep.pdf"},
                                            {**pick_of(1, "a.docx"), "name": "Statement of Applicability 2013.docx"},
                                            {**pick_of(1, "b.docx"), "name": "Statement of Applicability 2014.docx"}]
    assert body["exclusion_check"] == NOTHING_OPEN and version_count(sf) == 2
    assert checked(c, config_id) == NOTHING_OPEN
    assert c.get(f"/backend/configs/{config_id}/versions/1", headers=hdr(VIEWER)).get_json()["exclusions"] == [
        {**pick_of(1, "keep.pdf"), "name": "Keep.pdf"}, text(SOA)]


def test_a_pick_for_a_clear_line_and_a_repeated_pick_are_kept_once(env):
    c, _, sf = env
    add_catalog(sf, 1, key="soa.pdf", name="Statement of Applicability.pdf")
    config_id = make(c, exclusions=[pick_of(1, "soa.pdf"), text(SOA)])["id"]
    body = answer_call(c, config_id, 1, {"position": 1, "text": SOA, "pick": [pick_of(1, "soa.pdf")]}).get_json()
    assert [e["key"] for e in body["latest"]["exclusions"]] == ["soa.pdf"]


def test_a_remove_answer_drops_the_line_and_a_rephrase_is_checked_again(env):
    c, _, sf = env
    add_catalog(sf, 1, key="soa.pdf", name="Statement of Applicability.pdf")
    config_id = make(c, exclusions=[text("Quarterly Revenue Forecast"), text("Unknown Thing"), EXCLUSION])["id"]
    assert checked(c, config_id)["open"] == 3
    body = answer_call(c, config_id, 1, {"position": 0, "text": "Quarterly Revenue Forecast", "remove": True},
                       {"position": 1, "text": "Unknown Thing", "rephrase": "Statement of Applicability"}).get_json()
    assert body["latest"]["exclusions"] == [text("Statement of Applicability"), EXCLUSION]
    assert [(line["position"], line["outcome"]) for line in body["exclusion_check"]["lines"]] == [(0, "clear"), (1, "none")]
    again = answer_call(c, config_id, 2, {"position": 1, "text": "skip the HR section", "rephrase": "Nonsense Topic"})
    assert again.status_code == 200 and again.get_json()["current_version"] == 3


@pytest.mark.parametrize("answers,extra", [
    ([{"position": 0, "text": SOA}], {}),
    ([{"position": 0, "text": SOA, "remove": True, "rephrase": "x"}], {}),
    ([{"position": 0, "text": SOA, "remove": False}], {}),
    ([{"position": 0, "text": SOA, "pick": []}], {}),
    ([{"position": 0, "text": SOA, "pick": [{"kind": "text", "text": "x"}]}], {}),
    ([{"position": 0, "text": SOA, "pick": [{"kind": "document", "source_id": 1, "key": "a", "name": "n"}]}], {}),
    ([{"position": 0, "text": SOA, "pick": [pick_of(1, "k")] * 11}], {}),
    ([{"position": 0, "text": SOA, "rephrase": "  "}], {}),
    ([{"position": 0, "text": SOA, "rephrase": "a" * 2001}], {}),
    ([{"position": 0, "text": SOA, "rephrase": "a\x00b"}], {}),
    ([{"position": 0, "text": SOA, "rephrase": ["a"]}], {}),
    ([{"position": 0, "text": SOA, "remove": True, "zebra": 1}], {}),
    ([{"position": True, "text": SOA, "remove": True}], {}),
    ([{"position": -1, "text": SOA, "remove": True}], {}),
    ([{"position": "0", "text": SOA, "remove": True}], {}),
    ([{"position": 0, "text": None, "remove": True}], {}),
    ([{"position": 0, "text": SOA, "remove": True}, {"position": 0, "text": SOA, "remove": True}], {}),
    ([], {}), ("x", {}), ([{"position": i, "text": "t", "remove": True} for i in range(201)], {}),
    ([{"position": 0, "text": SOA, "remove": True}], {"zebra": 1}),
    ([{"position": 0, "text": SOA, "remove": True}], {"base_version": "1"}),
])
def test_a_malformed_answer_is_refused_and_writes_no_version(env, answers, extra):
    c, _, sf = env
    config_id = make(c, exclusions=[text(SOA)])["id"]
    body = {"base_version": 1, "answers": answers, **extra}
    response = c.post(f"/backend/configs/{config_id}/exclusions/answers", json=body, headers=hdr(EDITOR))
    assert response.status_code == 400, response.get_json()
    assert version_count(sf) == 1


def test_an_answer_that_is_not_an_object_or_has_no_body_is_refused(env):
    c, _, _ = env
    config_id = make(c)["id"]
    url = f"/backend/configs/{config_id}/exclusions/answers"
    assert c.post(url, json=[1], headers=hdr(EDITOR)).status_code == 400
    assert c.post(url, headers=hdr(EDITOR)).status_code == 400


def test_a_stale_base_a_changed_text_and_a_pick_no_longer_offered_are_refused(env):
    c, _, sf = env
    add_catalog(sf, 1, key="a.docx", name="Statement of Applicability 2013.docx")
    add_catalog(sf, 1, key="b.docx", name="Statement of Applicability 2014.docx")
    config_id = make(c, exclusions=[text(SOA)])["id"]
    line = {"position": 0, "text": SOA, "pick": [pick_of(1, "a.docx")]}
    stale = answer_call(c, config_id, 0, line)
    assert stale.status_code == 409 and stale.get_json()["error"] == CONFLICT
    changed = answer_call(c, config_id, 1, {**line, "text": "Statement of Applicability "})
    assert changed.status_code == 409 and changed.get_json()["error"] == OFFERED
    assert answer_call(c, config_id, 1, {**line, "position": 5}).status_code == 409
    assert answer_call(c, config_id, 1, {**line, "pick": [pick_of(1, "elsewhere.docx")]}).status_code == 409
    assert answer_call(c, config_id, 1, {**line, "pick": [{"kind": "category", "source_id": 1, "category": "Nope"}]}).status_code == 409
    with sf() as s:
        s.query(CatalogItem).filter(CatalogItem.item_key == "a.docx").update({"removed_at": utcnow()})
        s.commit()
    assert answer_call(c, config_id, 1, line).status_code == 409
    assert version_count(sf) == 1


def test_a_second_answer_on_the_same_base_answers_conflict(env):
    c, _, sf = env
    config_id = make(c, exclusions=[text("Quarterly Revenue Forecast")])["id"]
    line = {"position": 0, "text": "Quarterly Revenue Forecast", "remove": True}
    assert answer_call(c, config_id, 1, line).status_code == 200
    again = answer_call(c, config_id, 1, line)
    assert again.status_code == 409 and again.get_json()["error"] == CONFLICT and version_count(sf) == 2


def test_an_answer_that_makes_the_list_longer_than_200_is_refused_and_writes_nothing(env):
    c, _, sf = env
    with sf() as s:
        for n in range(10):
            s.add(CatalogItem(project_id=P1, source_id=1, item_key=f"soa{n}", kind="file", name=f"Statement of Applicability {n}",
                              metadata_={}))
        for n in range(199):
            s.add(CatalogItem(project_id=P1, source_id=1, item_key=f"other{n}", kind="file", name=f"Quarterly Report {n}", metadata_={}))
        s.commit()
    config_id = make(c, exclusions=[text(SOA)] + [document(key=f"other{n}") for n in range(199)])["id"]
    picks = [pick_of(1, f"soa{n}") for n in range(10)]
    response = answer_call(c, config_id, 1, {"position": 0, "text": SOA, "pick": picks})
    assert response.status_code == 400 and response.get_json()["error"] == "exclusions must be a list of at most 200 items"
    assert version_count(sf) == 1
    one = answer_call(c, config_id, 1, {"position": 0, "text": SOA, "pick": picks[:1]})
    assert one.status_code == 200 and len(one.get_json()["latest"]["exclusions"]) == 200


def test_the_answer_route_answers_not_found_for_a_foreign_or_deleted_config(env):
    c, _, sf = env
    config_id = make(c, exclusions=[text("Quarterly Revenue Forecast")])["id"]
    line = {"position": 0, "text": "Quarterly Revenue Forecast", "remove": True}
    assert answer_call(c, 999, 1, line).status_code == 404
    assert answer_call(c, config_id, 1, line, headers=hdr(ADMIN, project=P2)).status_code == 404
    with sf() as s:
        s.get(Config, config_id).is_deleted = True
        s.commit()
    assert answer_call(c, config_id, 1, line).status_code == 404
    assert version_count(sf) == 1


def test_the_text_of_another_project_catalog_is_not_offered(env):
    c, _, sf = env
    add_catalog(sf, 1, key="soa.pdf", name="Statement of Applicability.pdf", project=P2)
    config_id = make(c, exclusions=[text(SOA)])["id"]
    assert checked(c, config_id)["lines"][0]["outcome"] == "none"
    assert answer_call(c, config_id, 1, {"position": 0, "text": SOA, "pick": [pick_of(1, "soa.pdf")]}).status_code == 409


def test_a_deleted_source_gives_no_match_and_its_picks_stay_marked(env):
    c, _, sf = env
    two = add_source(sf)
    add_catalog(sf, two, key="soa.pdf", name="Statement of Applicability.pdf")
    config_id = make(c, sources=[1, two], exclusions=[text(SOA)])["id"]
    assert checked(c, config_id)["open"] == 0
    with sf() as s:
        s.get(Source, two).is_deleted = True
        s.commit()
    assert checked(c, config_id)["open"] == 1


# ------------------------------------------------------------------ guidance conflicts and sheet limits

PLAN = "Incident Response Plan.docx"
CITE = "Use the Statement of Applicability."
FULL = "Use the Org Statement of Applicability Global."
OVERLAP = "two choices of the body change the same item"
LIFTS_NOTHING = "this guidance line lifts no exclusion; keep the exclusion, keep the guidance or limit the exclusion"


def two_documents(sf):
    add_catalog(sf, 1, key="soa.pdf", name="Org_StatementOfApplicabilityGlobal.pdf")
    add_catalog(sf, 1, key="ir.docx", name=PLAN)


def stored(key="soa.pdf", **extra):
    name = {"soa.pdf": "Org_StatementOfApplicabilityGlobal.pdf", "ir.docx": PLAN}[key]
    return {**pick_of(1, key), "name": name, **extra}


def choice(line, position, text_, keep, **extra):
    return {"guidance_line": line, "position": position, "text": text_, "keep": keep, **extra}


def limit_of(target, index, sheet, to):
    return {"target": target, ("guidance_line" if target == "guidance" else "position"): index, "sheet": sheet, "to": to}


def decide(c, config_id, base, **lists):
    return c.post(f"/backend/configs/{config_id}/exclusions/answers", json={"base_version": base, **lists}, headers=hdr(EDITOR))


def decided(c, config_id, base, **lists):
    response = decide(c, config_id, base, **lists)
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def test_a_config_read_shows_a_guidance_conflict(env):
    c, _, sf = env
    two_documents(sf)
    config_id = make(c, exclusions=[pick_of(1, "soa.pdf")], guidance=f"Answer briefly. {CITE}")["id"]
    check = checked(c, config_id)
    assert check["limits"] == [] and check["lines"] == [] and check["open"] == 1
    assert check["conflicts"] == [{"guidance_line": 1, "guidance_text": CITE, "position": 0,
                                   "exclusion": "Org_StatementOfApplicabilityGlobal.pdf",
                                   "name": "Org_StatementOfApplicabilityGlobal.pdf", "sheet": None, "lifts": False}]


def test_keeping_the_exclusion_cuts_the_guidance_sentence(env):
    c, _, sf = env
    two_documents(sf)
    config_id = make(c, exclusions=[pick_of(1, "soa.pdf")], guidance=f"Answer briefly.  {CITE} Be exact.\nStay polite.")["id"]
    body = decided(c, config_id, 1, conflicts=[choice(1, 0, CITE, "exclusion")])
    assert body["latest"]["guidance"] == "Answer briefly. Be exact.\nStay polite."
    assert body["latest"]["exclusions"] == [stored()] and body["latest"]["change_note"] == "clarifications answered"
    assert checked(c, config_id)["open"] == 0 and version_count(sf) == 2


def test_keeping_the_guidance_removes_the_exclusion(env):
    c, _, sf = env
    two_documents(sf)
    config_id = make(c, exclusions=[pick_of(1, "soa.pdf"), EXCLUSION], guidance=CITE)["id"]
    body = decided(c, config_id, 1, conflicts=[choice(0, 0, CITE, "guidance")])
    assert body["latest"]["exclusions"] == [EXCLUSION] and body["latest"]["guidance"] == CITE
    assert body["exclusion_check"]["conflicts"] == [] and version_count(sf) == 2


def test_cutting_the_only_guidance_line_stores_no_guidance(env):
    c, _, sf = env
    two_documents(sf)
    config_id = make(c, exclusions=[pick_of(1, "soa.pdf")], guidance=CITE)["id"]
    assert decided(c, config_id, 1, conflicts=[choice(0, 0, CITE, "exclusion")])["latest"]["guidance"] is None


@pytest.mark.parametrize(("entry", "expected"), [
    (text(SOA), text(f"[Sheet: Legacy] {SOA}")),
    (text(f"[sheet:  ] {SOA}"), text(f"[Sheet: Legacy] [sheet:  ] {SOA}")),
    (pick_of(1, "soa.pdf"), stored(sheet="Legacy"))])
def test_limiting_the_exclusion_writes_the_sheet_on_it(env, entry, expected):
    c, _, sf = env
    two_documents(sf)
    config_id = make(c, exclusions=[entry], guidance=CITE)["id"]
    body = decided(c, config_id, 1, conflicts=[choice(0, 0, CITE, "limit_exclusion", sheet=" Legacy ")])
    assert body["latest"]["exclusions"] == [expected] and body["latest"]["guidance"] == CITE
    assert checked(c, config_id)["conflicts"] == []


def test_limiting_the_guidance_gives_the_sentence_its_own_line(env):
    c, _, sf = env
    two_documents(sf)
    config_id = make(c, exclusions=[pick_of(1, "soa.pdf")], guidance=f"Be brief. {FULL} Cite sources.\nKeep it short.")["id"]
    assert [conflict["lifts"] for conflict in checked(c, config_id)["conflicts"]] == [True]
    body = decided(c, config_id, 1, conflicts=[choice(1, 0, FULL, "limit_guidance", sheet="Legacy")])
    assert body["latest"]["guidance"] == f"Be brief.\n[Sheet: Legacy] {FULL}\nCite sources.\nKeep it short."
    assert body["latest"]["exclusions"] == [stored()] and body["exclusion_check"]["conflicts"] == []


@pytest.mark.parametrize(("entry", "guidance", "line"), [
    (pick_of(1, "soa.pdf"), CITE, CITE),
    (category(value="Templates"), "Use the templates.", "Use the templates."),
    (pick_of(1, "soa.pdf"), f"[Sheet: Ops] {CITE}", CITE),
    ({**pick_of(1, "soa.pdf"), "sheet": "Ops"}, f"[Sheet: Ops] {FULL}", FULL),
    (category(value="Templates"), "Use the Salary Table.", "Use the Salary Table.")],
    ids=["partial-name", "category", "limited-line-partial-name", "limited-exclusion", "document-of-the-category"])
def test_a_guidance_limit_that_would_lift_nothing_is_shown_and_refused(env, entry, guidance, line):
    c, _, sf = env
    two_documents(sf)
    add_catalog(sf, 1, key="rules.docx", name="Access Rules.docx", category="Templates")
    add_catalog(sf, 1, key="salary.pdf", name="Salary Table.pdf", category="Templates")
    config_id = make(c, exclusions=[entry], guidance=guidance)["id"]
    assert [(found["guidance_text"], found["lifts"]) for found in checked(c, config_id)["conflicts"]] == [(line, False)]
    refused(decide(c, config_id, 1, conflicts=[choice(0, 0, line, "limit_guidance", sheet="Legacy")]), LIFTS_NOTHING)
    assert version_count(sf) == 1


def test_cutting_a_sentence_of_a_limited_guidance_line_keeps_the_sheet_of_the_rest(env):
    c, _, sf = env
    two_documents(sf)
    config_id = make(c, exclusions=[{**pick_of(1, "soa.pdf"), "sheet": "Ops"}],
                     guidance=f"[Sheet: Ops] Be brief. {CITE} Cite sources.")["id"]
    body = decided(c, config_id, 1, conflicts=[choice(1, 0, CITE, "exclusion")])
    assert body["latest"]["guidance"] == "[Sheet: Ops] Be brief. Cite sources."
    assert body["exclusion_check"]["conflicts"] == []


def test_a_limits_answer_replaces_or_removes_a_written_sheet(env):
    c, _, sf = env
    two_documents(sf)
    config_id = make(c, exclusions=[{**pick_of(1, "soa.pdf"), "sheet": "Legacy"}, text("[Sheet: Old] Unknown Thing"),
                                    text("[Sheet: Alone]")], guidance="[Sheet: Gone] Be brief.\n[Sheet: Ops] Be exact.")["id"]
    wrong = decide(c, config_id, 1, limits=[limit_of("exclusion", 0, "legacy", None)])
    assert wrong.status_code == 409 and wrong.get_json()["error"] == OFFERED
    for target, index in (("exclusion", 7), ("guidance", 7)):
        assert decide(c, config_id, 1, limits=[limit_of(target, index, "Legacy", None)]).status_code == 409
    assert version_count(sf) == 1
    body = decided(c, config_id, 1, limits=[
        limit_of("guidance", 0, "Gone", "Access Control"), limit_of("guidance", 1, "Ops", None),
        limit_of("exclusion", 0, "Legacy", None), limit_of("exclusion", 1, "Old", "New"), limit_of("exclusion", 2, "Alone", None)])
    assert body["latest"]["guidance"] == "[Sheet: Access Control] Be brief.\nBe exact."
    assert body["latest"]["exclusions"] == [stored(), text("[Sheet: New] Unknown Thing")]


@pytest.mark.parametrize(("base", "lists"), [
    (0, {"conflicts": [choice(0, 0, CITE, "exclusion")]}),
    (1, {"conflicts": [choice(0, 0, "Use the Statement.", "exclusion")]}),
    (1, {"conflicts": [choice(1, 0, CITE, "exclusion")]}),
    (1, {"conflicts": [choice(0, 5, CITE, "guidance")]})])
def test_a_stale_base_or_a_conflict_that_is_not_there_answers_conflict(env, base, lists):
    c, _, sf = env
    two_documents(sf)
    config_id = make(c, exclusions=[pick_of(1, "soa.pdf")], guidance=CITE)["id"]
    response = decide(c, config_id, base, **lists)
    assert response.status_code == 409 and response.get_json()["error"] == (CONFLICT if base == 0 else OFFERED)
    assert version_count(sf) == 1


@pytest.mark.parametrize("lists", [
    {}, {"answers": [], "conflicts": [], "limits": []}, {"conflicts": "x"}, {"limits": None}, {"conflicts": ["x"]}, {"limits": [[1]]},
    {"conflicts": [choice(0, 0, CITE, "exclusion")] * 2},
    {"conflicts": [choice(0, i, CITE, "exclusion") for i in range(201)]},
    {"conflicts": [choice(0, 0, CITE, "both")]}, {"conflicts": [choice(0, 0, CITE, ["exclusion"])]},
    {"conflicts": [choice(0, 0, CITE, "limit_exclusion")]},
    {"conflicts": [choice(0, 0, CITE, "exclusion", sheet="Legacy")]},
    {"conflicts": [choice(True, 0, CITE, "exclusion")]}, {"conflicts": [choice(0, -1, CITE, "exclusion")]},
    {"conflicts": [choice(0, 0, None, "exclusion")]}, {"conflicts": [choice(0, 0, CITE, "exclusion", zebra=1)]},
    *({"conflicts": [choice(0, 0, CITE, "limit_guidance", sheet=sheet)]}
      for sheet in ("", "  ", "x" * 256, "a]b", "a\nb", "a\x00b", None, 7)),
    {"answers": [{"position": 0, "text": SOA, "pick": [{**pick_of(1, "soa.pdf"), "sheet": "Legacy"}]}]},
    {"limits": [limit_of("other", 0, "Legacy", None)]}, {"limits": [limit_of(["guidance"], 0, "Legacy", None)]},
    {"limits": [{"target": "guidance", "guidance_line": 0, "sheet": "Legacy"}]},
    {"limits": [limit_of("exclusion", 0, "", None)]}, {"limits": [limit_of("exclusion", 0, "Legacy", "a]b")]},
    {"limits": [limit_of("exclusion", 0, "Legacy", None)] * 2}])
def test_a_malformed_conflict_or_limit_choice_is_refused_and_writes_no_version(env, lists):
    c, _, sf = env
    two_documents(sf)
    config_id = make(c, exclusions=[pick_of(1, "soa.pdf")], guidance=CITE)["id"]
    response = decide(c, config_id, 1, **lists)
    assert response.status_code == 400, response.get_json()
    assert "unknown field" not in response.get_json()["error"] and version_count(sf) == 1


@pytest.mark.parametrize("answer", [
    {"position": 0, "text": SOA, "pick": [pick_of(1, "soa.pdf"), pick_of(1, "keep.pdf")]},
    {"position": 0, "text": SOA, "remove": True}])
def test_answers_and_conflict_choices_name_the_positions_of_the_base_version(env, answer):
    c, _, sf = env
    add_catalog(sf, 1, key="soa.pdf", name="Statement of Applicability 2013.docx")
    add_catalog(sf, 1, key="keep.pdf", name="Statement of Applicability 2014.docx")
    add_catalog(sf, 1, key="other.pdf", name="Quarterly Numbers.pdf")
    add_catalog(sf, 1, key="ir.docx", name=PLAN)
    config_id = make(c, exclusions=[text(SOA), pick_of(1, "other.pdf"), pick_of(1, "ir.docx")],
                     guidance="Use the Incident Response Plan.")["id"]
    body = decided(c, config_id, 1, answers=[answer],
                   conflicts=[choice(0, 2, "Use the Incident Response Plan.", "guidance")])
    picked = [e["key"] for e in body["latest"]["exclusions"]]
    assert picked == (["soa.pdf", "keep.pdf", "other.pdf"] if "pick" in answer else ["other.pdf"])
    assert version_count(sf) == 2


@pytest.mark.parametrize(("keep", "sheet", "message"), [
    ("limit_exclusion", "ops", "the item is already limited to that sheet"), ("limit_guidance", " Ops ", LIFTS_NOTHING)])
def test_a_limit_to_the_sheet_the_item_already_has_is_refused_and_writes_no_version(env, keep, sheet, message):
    c, _, sf = env
    two_documents(sf)
    config_id = make(c, exclusions=[{**pick_of(1, "soa.pdf"), "sheet": "Ops"}], guidance=f"[Sheet: Ops] {CITE}")["id"]
    refused(decide(c, config_id, 1, conflicts=[choice(0, 0, CITE, keep, sheet=sheet)]), message)
    assert version_count(sf) == 1


@pytest.mark.parametrize(("to", "sheet", "prefix"), [("HR", " ops ", "[Sheet: HR] "), (None, "Ops", "")],
                         ids=["moved-line", "unlimited-line"])
def test_an_exclusion_can_take_the_sheet_that_the_guidance_line_leaves_in_the_same_body(env, to, sheet, prefix):
    c, _, sf = env
    two_documents(sf)
    config_id = make(c, exclusions=[{**pick_of(1, "soa.pdf"), "sheet": "Ops"}], guidance=f"[Sheet: Ops] Be brief. {CITE}")["id"]
    body = decided(c, config_id, 1, conflicts=[choice(1, 0, CITE, "limit_exclusion", sheet=sheet)],
                   limits=[limit_of("guidance", 0, "Ops", to)])
    assert body["latest"]["guidance"] == f"{prefix}Be brief. {CITE}"
    assert body["latest"]["exclusions"] == [stored(sheet=sheet.strip())] and version_count(sf) == 2
    assert checked(c, config_id)["conflicts"] == []


@pytest.mark.parametrize(("held", "limits", "sheet"), [
    ({"sheet": "Ops"}, [limit_of("guidance", 0, "Ops", "HR")], "hr"),
    ({}, [], "ops"),
    ({}, [limit_of("guidance", 0, "Ops", "HR")], "HR")],
    ids=["both-limited-moved-line", "unlimited-exclusion", "unlimited-exclusion-moved-line"])
def test_an_exclusion_limit_to_the_sheet_the_guidance_line_will_have_is_refused(env, held, limits, sheet):
    c, _, sf = env
    two_documents(sf)
    config_id = make(c, exclusions=[{**pick_of(1, "soa.pdf"), **held}], guidance=f"[Sheet: Ops] Be brief. {CITE}")["id"]
    refused(decide(c, config_id, 1, conflicts=[choice(1, 0, CITE, "limit_exclusion", sheet=sheet)], limits=limits),
            "the item is already limited to that sheet")
    assert version_count(sf) == 1


def test_an_exclusion_can_take_the_sheet_of_a_sentence_that_the_body_cuts(env):
    c, _, sf = env
    two_documents(sf)
    sentence = "Use the Statement of Applicability and the Incident Response Plan."
    config_id = make(c, exclusions=[pick_of(1, "soa.pdf"), {**pick_of(1, "ir.docx"), "sheet": "Ops"}],
                     guidance=f"[Sheet: Ops] {sentence}")["id"]
    body = decided(c, config_id, 1, conflicts=[choice(0, 0, sentence, "limit_exclusion", sheet="Ops"),
                                               choice(0, 1, sentence, "exclusion")])
    assert body["latest"]["guidance"] is None and body["latest"]["exclusions"][0] == stored(sheet="Ops")
    assert body["exclusion_check"]["conflicts"] == [] and version_count(sf) == 2


def test_a_guidance_limit_to_the_new_sheet_of_a_limited_exclusion_is_refused(env):
    c, _, sf = env
    two_documents(sf)
    config_id = make(c, exclusions=[{**pick_of(1, "soa.pdf"), "sheet": "Ops"}], guidance=f"[Sheet: Ops] {FULL}")["id"]
    refused(decide(c, config_id, 1, conflicts=[choice(0, 0, FULL, "limit_guidance", sheet="HR")],
                   limits=[limit_of("exclusion", 0, "Ops", "HR")]), LIFTS_NOTHING)
    assert version_count(sf) == 1


def test_a_save_keeps_the_sheet_of_a_pick(env):
    c, _, sf = env
    add_catalog(sf, 1, category="Policy")
    config = make(c, exclusions=[document(sheet=" Legacy "), document(sheet="Ops"), document(sheet="LEGACY"), document(),
                                 {**category(), "sheet": "Ops"}, category()])
    assert [e.get("sheet") for e in config["latest"]["exclusions"]] == ["Legacy", "Ops", None, "Ops", None]
    again = save(c, config["id"], 1, exclusions=config["latest"]["exclusions"])
    assert again.get_json()["latest"]["exclusions"] == config["latest"]["exclusions"]
    for bad in (None, "", "a]b", "x" * 256, 3):
        refused(save(c, config["id"], 2, exclusions=[document(sheet=bad)]), "a sheet name is")
    refused(save(c, config["id"], 2, exclusions=[{**text("x"), "sheet": "Ops"}]), "each exclusion is")


def test_a_pick_answer_and_a_rephrase_keep_the_sheet_of_their_line(env):
    c, _, sf = env
    two_documents(sf)
    lines = [f"[Sheet: Legacy] {SOA}", "[Sheet: Ops] Unknown Thing", "[Sheet: Ops] Other Matter"]
    config_id = make(c, exclusions=[text(line) for line in lines])["id"]
    body = decided(c, config_id, 1, answers=[
        {"position": 0, "text": lines[0], "pick": [pick_of(1, "soa.pdf")]},
        {"position": 1, "text": lines[1], "rephrase": "Nonsense Topic"},
        {"position": 2, "text": lines[2], "rephrase": "[Sheet: New] Another Topic"}])
    assert body["latest"]["exclusions"] == [stored(sheet="Legacy"), text("[Sheet: Ops] Nonsense Topic"),
                                            text("[Sheet: New] Another Topic")]
    long = decide(c, config_id, 2, answers=[{"position": 1, "text": "[Sheet: Ops] Nonsense Topic", "rephrase": "a" * 2000}])
    assert long.status_code == 400 and version_count(sf) == 2


def test_a_limits_answer_and_an_answer_on_one_line_both_apply(env):
    c, _, sf = env
    two_documents(sf)
    line = f"[Sheet: Legacy] {SOA}"
    config_id = make(c, exclusions=[text(line)])["id"]
    body = decided(c, config_id, 1, answers=[{"position": 0, "text": line, "pick": [pick_of(1, "soa.pdf")]}],
                   limits=[limit_of("exclusion", 0, "Legacy", "Ops")])
    assert body["latest"]["exclusions"] == [stored(sheet="Ops")]


def test_a_limit_that_makes_the_guidance_too_long_is_refused(env):
    c, _, sf = env
    two_documents(sf)
    guidance = f"{FULL}\n" + "a" * (20000 - len(FULL) - 1)
    config_id = make(c, exclusions=[pick_of(1, "soa.pdf")], guidance=guidance)["id"]
    refused(decide(c, config_id, 1, conflicts=[choice(0, 0, FULL, "limit_guidance", sheet="Legacy")]),
            "guidance must be text of at most")
    assert version_count(sf) == 1


BOTH = "Use the Org Statement of Applicability Global and the Incident Response Plan."


@pytest.mark.parametrize(("guidance", "lists", "exclusions", "new_guidance"), [
    (f"{BOTH} Be brief.", {"conflicts": [choice(0, 0, BOTH, "exclusion"), choice(0, 1, BOTH, "exclusion")]},
     [stored(), stored("ir.docx")], "Be brief."),
    (f"{CITE}\n{CITE}", {"conflicts": [choice(0, 0, CITE, "guidance"), choice(1, 0, CITE, "guidance")]},
     [stored("ir.docx")], f"{CITE}\n{CITE}"),
    (f"{CITE}\n{CITE}", {"conflicts": [choice(0, 0, CITE, "limit_exclusion", sheet="Legacy"),
                                       choice(1, 0, CITE, "limit_exclusion", sheet="Legacy")]},
     [stored(sheet="Legacy"), stored("ir.docx")], f"{CITE}\n{CITE}"),
    (BOTH, {"conflicts": [choice(0, 0, BOTH, "limit_guidance", sheet="Legacy"),
                          choice(0, 1, BOTH, "limit_guidance", sheet="Legacy")]},
     [stored(), stored("ir.docx")], f"[Sheet: Legacy] {BOTH}")])
def test_choices_that_agree_are_applied_once(env, guidance, lists, exclusions, new_guidance):
    c, _, sf = env
    two_documents(sf)
    config_id = make(c, exclusions=[pick_of(1, "soa.pdf"), pick_of(1, "ir.docx")], guidance=guidance)["id"]
    body = decided(c, config_id, 1, **lists)
    assert body["latest"]["exclusions"] == exclusions and body["latest"]["guidance"] == new_guidance
    assert version_count(sf) == 2


def test_an_answer_and_a_cut_on_one_unclear_line_both_apply(env):
    c = env[0]
    unclear, named = "Penetration test report", "Use the penetration test report."
    config_id = make(c, exclusions=[text(unclear)], guidance=named)["id"]
    body = decided(c, config_id, 1, answers=[{"position": 0, "text": unclear, "rephrase": "Nonsense Topic"}],
                   conflicts=[choice(0, 0, named, "exclusion")])
    assert body["latest"]["exclusions"] == [text("Nonsense Topic")] and body["latest"]["guidance"] is None


GONE = "[Sheet: Gone] " + CITE + " Be brief."


@pytest.mark.parametrize("lists", [
    {"conflicts": [choice(0, 0, CITE, "limit_exclusion", sheet="A"), choice(2, 0, CITE, "limit_exclusion", sheet="B")]},
    {"conflicts": [choice(0, 0, CITE, "guidance"), choice(2, 0, CITE, "limit_exclusion", sheet="A")]},
    {"conflicts": [choice(0, 0, CITE, "exclusion"), choice(0, 1, CITE, "limit_guidance", sheet="A")]},
    {"conflicts": [choice(0, 0, CITE, "guidance")], "answers": [{"position": 0, "text": SOA, "remove": True}]},
    {"conflicts": [choice(0, 0, CITE, "limit_exclusion", sheet="A")], "answers": [{"position": 0, "text": SOA, "remove": True}]},
    {"conflicts": [choice(0, 0, CITE, "guidance")], "limits": [limit_of("exclusion", 0, "Gone", None)]},
    {"conflicts": [choice(0, 0, CITE, "limit_exclusion", sheet="A")], "limits": [limit_of("exclusion", 0, "Gone", None)]}])
def test_choices_that_disagree_are_refused_and_write_no_version(env, lists):
    c, _, sf = env
    two_documents(sf)
    config_id = make(c, exclusions=[pick_of(1, "soa.pdf"), pick_of(1, "ir.docx")], guidance=f"{CITE}\n{CITE}\n{CITE}")["id"]
    refused(decide(c, config_id, 1, **lists), OVERLAP)
    assert version_count(sf) == 1


@pytest.mark.parametrize("lists", [
    {"conflicts": [choice(0, 0, CITE, "exclusion")], "limits": [limit_of("guidance", 1, "Gone", None)]},
    {"conflicts": [choice(0, 0, CITE, "limit_guidance", sheet="A")], "limits": [limit_of("guidance", 0, "Gone", None)]},
    {"limits": [limit_of("guidance", 0, "Gone", "A"), limit_of("guidance", 1, "Gone", "A")]}])
def test_a_guidance_limit_and_another_change_of_its_line_are_refused(env, lists):
    c, _, sf = env
    two_documents(sf)
    config_id = make(c, exclusions=[{**pick_of(1, "soa.pdf"), "sheet": "Gone"}], guidance=GONE)["id"]
    refused(decide(c, config_id, 1, **lists), OVERLAP)
    assert version_count(sf) == 1


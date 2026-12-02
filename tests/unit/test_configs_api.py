"""Config routes: create with every field, save as a new version, read versions, compare, copy, defaults, run labels."""

import pytest
from plugins.questionnaire_plugin.core.db.models import (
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


def add_source(sf, project=P1, deleted=False):
    with sf() as s:
        row = Source(project_id=project, name="More", type="uploaded_files", scope={}, status="ok", is_deleted=deleted)
        s.add(row)
        s.commit()
        return row.id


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

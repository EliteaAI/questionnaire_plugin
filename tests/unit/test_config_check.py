"""Exclusion check: the matcher outcome of a text line against the live catalog rows of its sources."""

import random
import string
import time
import tracemalloc

import pytest
from plugins.questionnaire_plugin.core.configs import check as check_module
from plugins.questionnaire_plugin.core.configs.check import (
    CatalogRow,
    check_exclusions,
    check_lines,
    exclusion_scopes,
    find_conflicts,
    guidance_lines,
    live_catalog_rows,
    sheet_limit,
    tokens,
)
from plugins.questionnaire_plugin.core.db.base import utcnow
from plugins.questionnaire_plugin.core.db.models import (
    CatalogItem,
    ConfigVersion,
    Source,
)

SOA = "Statement of Applicability"
P1, P2 = 1, 2


def row(name, key=None, source_id=1, category=None):
    return CatalogRow(source_id, key or name, name, category)


def check(text, *rows):
    return check_lines([(0, text)], list(rows))[0]


def test_one_document_whose_name_holds_the_line_is_clear():
    line = check(SOA, row("Org_StatementOfApplicabilityGlobal.pdf"), row("Incident Response Plan.docx"))
    assert line["outcome"] == "clear" and line["position"] == 0 and line["text"] == SOA
    assert [(o["kind"], o["name"], o["key"], o["source_id"]) for o in line["options"]] == [
        ("document", "Org_StatementOfApplicabilityGlobal.pdf", "Org_StatementOfApplicabilityGlobal.pdf", 1)]


@pytest.mark.parametrize("text", ["Org_StatementOfApplicabilityGlobal.pdf", "org_StatementOfApplicabilityGlobal.PDF"])
def test_a_line_that_is_a_file_name_with_its_extension_is_clear(text):
    line = check(text, row("Org_StatementOfApplicabilityGlobal.pdf"), row("Incident Response Plan.docx"))
    assert line["outcome"] == "clear" and len(line["options"]) == 1 and line["options"][0]["score"] == 1.0


def test_a_line_that_is_a_spaced_file_name_with_its_extension_is_clear():
    line = check("Policy Manual.pdf", row("Policy Manual.pdf"))
    assert line["outcome"] == "clear" and line["options"][0]["score"] == 1.0


@pytest.mark.parametrize("text", ["Statment of Aplicability", "STATEMENT  OF   APPLICABILITY", "statement-of-applicability",
                                  "Statement of Applicability Global"])
def test_case_separators_and_small_typos_do_not_count_against_a_match(text):
    assert check(text, row("Org_StatementOfApplicabilityGlobal.pdf"))["outcome"] == "clear"


def test_non_ascii_names_and_full_width_letters_are_matched_after_normalizing():
    line = check("ＢＡＮＫ Политика безпеки", row("Звіт про доходи.pdf"), row("Bank Политика безпеки.docx"))
    assert line["outcome"] == "clear" and line["options"][0]["name"] == "Bank Политика безпеки.docx"


def test_two_similar_names_give_choose_with_both_best_first():
    line = check(SOA, row("Statement of Applicability 2013.docx"), row("Org_StatementOfApplicabilityGlobal.pdf"),
                 row("Statement of Applicability Draft Notes.docx"))
    assert line["outcome"] == "choose"
    scores = [o["score"] for o in line["options"]]
    assert len(scores) == 3 and scores == sorted(scores, reverse=True)
    assert line["options"][0]["name"] in ("Statement of Applicability 2013.docx", "Org_StatementOfApplicabilityGlobal.pdf")


def test_one_weak_match_gives_choose_with_one_option():
    line = check("Statement of Applicability Annex", row("Statement of Applicability.docx"), row("Other.pdf"))
    assert line["outcome"] == "choose" and len(line["options"]) == 1
    assert 0.5 <= line["options"][0]["score"] < 0.9


def test_a_line_with_no_match_gives_none():
    line = check("Quarterly Revenue Forecast", row("Statement of Applicability.docx"), row("Incident Response Plan.docx"))
    assert (line["outcome"], line["options"]) == ("none", [])


def test_a_line_against_an_empty_catalog_gives_none():
    assert check(SOA)["outcome"] == "none"


def test_a_category_line_is_clear_with_the_summed_count_of_two_sources():
    rows = [row("a.docx", source_id=1, category="Templates"), row("b.docx", source_id=1, category="Templates"),
            row("c.docx", source_id=2, category="Templates"), row("d.docx", source_id=2, category="Policies")]
    line = check("all templates", *rows)
    assert line["outcome"] == "clear"
    assert line["options"] == [{"kind": "category", "source_id": 1, "category": "Templates", "count": 2},
                               {"kind": "category", "source_id": 2, "category": "Templates", "count": 1}]


def test_a_line_that_matches_a_category_and_a_document_gives_the_category():
    line = check("Templates", row("Templates.docx", category="Policies"), row("a.docx", category="Templates"))
    assert line["outcome"] == "clear" and [o["kind"] for o in line["options"]] == ["category"]


def test_two_categories_that_the_line_names_equally_give_choose():
    line = check("Template", row("a.docx", category="Templates"), row("b.docx", category="Template!"))
    assert line["outcome"] in ("clear", "choose")
    assert {o["kind"] for o in line["options"]} == {"category"}


def test_a_line_under_four_characters_matches_only_an_equal_name():
    assert check("HR", row("HR.docx"))["outcome"] == "clear"
    assert check("HR", row("HR Policy.docx"))["outcome"] == "none"
    assert check("HR", row("Human Resources.docx"))["outcome"] == "none"


def test_a_number_in_a_line_is_not_matched_by_a_close_number():
    close = check("Policy 2013", row("Policy 2014.docx"))
    assert close["outcome"] == "choose" and close["options"][0]["score"] == 0.5
    both = check("Policy 2013 Annex", row("Policy 2014 Annex.docx"), row("Policy 2013 Annex.docx"))
    assert [o["name"] for o in both["options"]] == ["Policy 2013 Annex.docx", "Policy 2014 Annex.docx"]
    assert both["options"][0]["score"] == 1.0 and both["options"][1]["score"] < 0.9


def test_a_line_of_stop_words_only_still_has_words_to_match():
    assert tokens("of the") == ["of", "the"]
    assert check("of the", row("Other.pdf"))["outcome"] == "none"


@pytest.mark.parametrize("text,expected", [("Statement-of_Applicability", ["statement", "applicability"]),
                                            ("StatementOfApplicability", ["statement", "applicability"]),
                                            ("ISO27001Policy", ["iso27001", "policy"]), ("", []), ("  --  ", [])])
def test_tokens_split_camel_case_and_signs_and_drop_stop_words(text, expected):
    assert tokens(text) == expected


def test_a_name_loses_a_short_file_extension_only():
    assert tokens("Policy.v2.docx", name=True) == ["policy", "v2"]
    assert tokens("Policy.technicaldoc", name=True) == ["policy", "technicaldoc"]


def test_a_nul_byte_in_a_line_does_not_raise():
    assert check("Statement\x00of Applicability", row("Statement of Applicability.pdf"))["outcome"] in ("clear", "choose", "none")


def test_at_most_ten_options_are_returned_best_first():
    rows = [row(f"Statement of Applicability {n}.docx", key=f"k{n}") for n in range(25)]
    line = check(SOA, *rows)
    assert line["outcome"] == "choose" and len(line["options"]) == 10


def test_the_same_line_twice_gives_the_same_result():
    rows = [row("Statement of Applicability 2013.docx"), row("Org_StatementOfApplicabilityGlobal.pdf")]
    first = check_lines([(0, SOA), (1, SOA)], rows)
    assert first[0]["options"] == first[1]["options"]


# ------------------------------------------------------------------ catalog rows of a version


def add_source(s, project=P1, deleted=False):
    source = Source(project_id=project, name="S", type="uploaded_files", scope={}, status="ok", is_deleted=deleted)
    s.add(source)
    s.flush()
    return source.id


def add_item(s, source_id, name, key=None, removed=False, project=P1, category=None):
    s.add(CatalogItem(project_id=project, source_id=source_id, item_key=key or name, kind="file", name=name,
                      metadata_={"category": category} if category else {}, removed_at=utcnow() if removed else None))


def version(sources, *texts, entries=None, guidance=None):
    return ConfigVersion(project_id=P1, config_id=1, version=1, sources=sources, created_at=utcnow(), guidance=guidance,
                         exclusions=entries if entries is not None else [{"kind": "text", "text": t} for t in texts])


def test_removed_rows_a_deleted_source_and_a_row_of_another_project_give_no_match(session_factory):
    with session_factory() as s:
        live, gone = add_source(s), add_source(s, deleted=True)
        add_item(s, live, f"{SOA} removed.pdf", removed=True)
        add_item(s, gone, f"{SOA} gone.pdf")
        add_item(s, live, f"{SOA} foreign.pdf", key="foreign", project=P2)
        s.commit()
        result = check_exclusions(s, P1, version([live, gone], SOA))
        assert result["open"] == 1 and result["lines"][0]["outcome"] == "none"
        add_item(s, live, f"{SOA}.pdf", key="live")
        s.commit()
        again = check_exclusions(s, P1, version([live, gone], SOA))
    assert again["open"] == 0 and [o["key"] for o in again["lines"][0]["options"]] == ["live"]


def test_only_the_sources_of_the_version_are_read(session_factory):
    with session_factory() as s:
        listed, other = add_source(s), add_source(s)
        add_item(s, other, f"{SOA}.pdf")
        s.commit()
        assert check_exclusions(s, P1, version([listed], SOA))["lines"][0]["outcome"] == "none"
        assert live_catalog_rows(s, P1, []) == []


def test_a_version_with_no_text_line_or_no_version_has_no_question(session_factory):
    with session_factory() as s:
        empty = {"lines": [], "conflicts": [], "limits": [], "open": 0}
        assert check_exclusions(s, P1, None) == empty
        picks = ConfigVersion(project_id=P1, config_id=1, version=1, sources=[], created_at=utcnow(),
                              exclusions=[{"kind": "category", "source_id": 1, "category": "Policy"}])
        assert check_exclusions(s, P1, picks) == empty


def test_the_position_is_the_index_in_the_stored_list(session_factory):
    with session_factory() as s:
        source = add_source(s)
        s.commit()
        mixed = ConfigVersion(project_id=P1, config_id=1, version=1, sources=[source], created_at=utcnow(),
                              exclusions=[{"kind": "category", "source_id": source, "category": "Policy"},
                                          {"kind": "text", "text": "nothing here"}])
        assert [line["position"] for line in check_exclusions(s, P1, mixed)["lines"]] == [1]


# ------------------------------------------------------------------ speed


def catalog(count, seed=1):
    rng = random.Random(seed)
    words = ["".join(rng.choices(string.ascii_lowercase, k=rng.randint(4, 9))) for _ in range(2000)]
    return [row(" ".join(rng.choices(words, k=3)).title() + ".docx", key=f"k{i}", source_id=i % 10 + 1,
                category=f"Cat{i % 40}") for i in range(count)]


def lines(count, seed=2):
    rng = random.Random(seed)
    return [(i, " ".join("".join(rng.choices(string.ascii_lowercase, k=rng.randint(4, 9))) for _ in range(rng.randint(1, 3))))
            for i in range(count)]


def test_the_typical_case_of_20_lines_against_5000_rows_is_under_200_ms():
    rows, wanted = catalog(5000), lines(20)
    started = time.perf_counter()
    check_lines(wanted, rows)
    assert time.perf_counter() - started < 0.2


def test_the_upper_bound_of_200_lines_against_50000_rows_is_under_2_seconds():
    rows, wanted = catalog(50000), lines(200)
    started = time.perf_counter()
    check_lines(wanted, rows)
    assert time.perf_counter() - started < 2.0


def test_200_long_lines_of_distinct_words_against_50000_rows_are_under_2_seconds():
    rng = random.Random(3)

    def word():
        return "".join(rng.choices(string.ascii_lowercase, k=rng.randint(4, 9)))

    rows = catalog(50000)
    wanted = []
    for position in range(200):
        text = ""
        while len(text) < 2000:
            text += word() + " "
        wanted.append((position, text.strip()))
    started = time.perf_counter()
    result = check_lines(wanted, rows)
    assert time.perf_counter() - started < 2.0
    assert len(result) == 200


def test_200_lines_that_repeat_a_common_word_against_50000_rows_are_under_2_seconds():
    rows = [row(f"Policy Report Annex{n}.docx", key=f"k{n}") for n in range(50000)]
    text = "policy " * 285
    started = time.perf_counter()
    result = check_lines([(position, text.strip()) for position in range(200)], rows)
    assert time.perf_counter() - started < 2.0
    assert len(result) == 200


def test_many_distinct_lines_with_many_matches_do_not_hold_every_ranking_in_memory():
    rows = [row(f"Policy Report Annex{n}.docx", key=f"k{n}") for n in range(20000)]
    wanted = [(position, f"policy qx{chr(97 + position // 26)}{chr(97 + position % 26)}vz") for position in range(60)]
    tracemalloc.start()
    try:
        result = check_lines(wanted, rows)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert all(line["outcome"] == "choose" and len(line["options"]) == 10 for line in result)
    assert peak < 40_000_000


def test_a_repeated_word_gives_the_outcome_and_score_of_the_line_with_each_word_once():
    rows = [row("Annex Guide.docx")]
    once, repeated = check("policy annex", *rows), check("policy policy policy annex", *rows)
    assert once["outcome"] == repeated["outcome"] == "choose"
    assert once["options"] == repeated["options"] and once["options"][0]["score"] == 0.5


def test_late_close_words_of_a_long_line_decide_the_outcome_only_past_the_fuzzy_budget(monkeypatch):
    rng = random.Random(5)
    words = list(dict.fromkeys("".join(rng.choices(string.ascii_lowercase[:-1], k=8)) for _ in range(40)))[:40]
    assert len(words) == 40
    close = [w[:-1] + "z" for w in words]            # one letter changed: a close word, not an equal one
    name = " ".join(words[:14] + close[24:])
    line = " ".join(words)
    assert check(line, row(name))["outcome"] == "none"          # 14 of 40 equal words: 0.35, below the near score
    monkeypatch.setattr(check_module, "MAX_FUZZY_WORDS", 10000)
    assert check(line, row(name))["outcome"] == "choose"


@pytest.mark.parametrize("text,name", [("ASP.NET", "ASP.NET Core Guide.docx"), ("Vue.js", "Vue.js Guide.docx")])
def test_a_line_that_ends_in_a_dotted_word_keeps_it_when_no_name_has_that_extension(text, name):
    assert check(text, row(name))["outcome"] == "clear"


def test_a_line_ending_that_no_name_has_as_extension_stays_a_word_of_the_line():
    line = check("Policy.Draft", row("Policy Annex.docx"), row("Policy Draft.docx"))
    assert (line["options"][0]["name"], line["options"][0]["score"]) == ("Policy Draft.docx", 1.0)
    line = check("Data.Policy", row("Data Policy.docx"), row("Database Guide.docx"))
    assert line["outcome"] == "clear" and [o["name"] for o in line["options"]] == ["Data Policy.docx"]


def test_a_line_ending_that_a_name_has_as_extension_is_dropped_from_the_line():
    line = check("Policy Annex.DOCX", row("Policy Annex.docx"))
    assert line["outcome"] == "clear" and line["options"][0]["score"] == 1.0


def test_a_line_of_signs_only_matches_no_name():
    assert check("---", row("___.pdf"))["outcome"] == "none"
    assert check("", row("___.pdf"))["outcome"] == "none"


# ------------------------------------------------------------------ conflicts and sheet limits


STORED = "Org_StatementOfApplicabilityGlobal.pdf"


def pick(name=STORED, key=None, source_id=1, **extra):
    return {"kind": "document", "source_id": source_id, "key": key or name, "name": name, **extra}


def line_of(text):
    return {"kind": "text", "text": text}


def category(name="Templates", source_id=1):
    return {"kind": "category", "source_id": source_id, "category": name}


def found(guidance, exclusions, *rows):
    return find_conflicts(guidance, exclusions, list(rows))


@pytest.mark.parametrize(("guidance", "lifts"), [
    (f"Use {STORED} for scope.", True), ("Use the Org Statement Of Applicability Global pdf for scope.", True),
    ("Use the Statement of Applicability.", False)])
def test_a_guidance_line_that_names_an_excluded_document_is_a_conflict(guidance, lifts):
    assert found(guidance, [pick()]) == [{"guidance_line": 0, "guidance_text": guidance, "position": 0, "exclusion": STORED,
                                          "name": STORED, "sheet": None, "lifts": lifts}]


def test_sentences_and_new_lines_are_separate_guidance_lines():
    text = "Answer briefly. Use the Statement of Applicability!\nKeep v1.2 terms.\n\n  "
    pieces = guidance_lines(text)
    assert [(p.index, p.text) for p in pieces] == [
        (0, "Answer briefly."), (1, "Use the Statement of Applicability!"), (2, "Keep v1.2 terms.")]
    assert all(text[p.start:p.end] == p.text and p.sheet is None for p in pieces)
    assert [(c["guidance_line"], c["guidance_text"]) for c in found(text, [pick()])] == [(1, "Use the Statement of Applicability!")]
    assert guidance_lines(None) == [] and guidance_lines("") == []


def test_a_guidance_line_that_names_nothing_raises_no_conflict():
    assert found("Answer briefly and cite the source.", [pick()]) == []


@pytest.mark.parametrize("guidance", ["Use the templates.", "Use the Incident Response Plan."])
def test_a_category_pick_conflicts_with_its_name_and_the_names_of_its_documents(guidance):
    rows = (row("Incident Response Plan.docx", category="Templates"), row("Other Notes.docx", category="Notes"))
    assert [(c["exclusion"], c["lifts"]) for c in found(guidance, [category()], *rows)] == [("Templates", False)]
    assert found("Use the Other Notes.", [category()], *rows) == []


@pytest.mark.parametrize(("text", "guidance"), [("Statment of Aplicability", f"Use {STORED}."),
                                                ("Statment of Aplicability", "Skip the Statment of Aplicability.")])
def test_a_clear_text_line_conflicts_with_its_file_and_with_its_own_words(text, guidance):
    assert [c["position"] for c in found(guidance, [line_of(text)], row(STORED))] == [0]


@pytest.mark.parametrize(("name", "key"), [("of the", "x"), ("abc", "y"), ("Zzz.pdf", "/sites/Share Point/page"), ("q", "AB-1")])
def test_short_stop_word_and_path_names_never_match(name, key):
    guidance = "Use of the abc zzz and /sites/Share Point/page and AB-1. See ABC-12."
    conflicts = found(guidance, [pick(name, key), pick("Unrelated title", "ABC-12")])
    assert [(c["position"], c["guidance_line"]) for c in conflicts] == [(1, 1)]


def test_each_pair_of_guidance_line_and_exclusion_is_one_conflict():
    plan = "Incident Response Plan.docx"
    two = found("Use the Statement of Applicability and the Incident Response Plan.", [pick(), pick(plan)])
    assert [(c["guidance_line"], c["position"]) for c in two] == [(0, 0), (0, 1)]
    both = found("Use the Incident Response Plan.", [pick(plan), category()], row(plan, category="Templates"))
    assert [c["position"] for c in both] == [0, 1]


def test_the_conflicts_are_capped():
    names = [pick(f"Quarterly Report {n}001.pdf") for n in range(3)]
    guidance = "\n".join(["Use Quarterly Report 0001, Quarterly Report 1001 and Quarterly Report 2001."] * 100)
    assert len(found(guidance, names)) == 200


def test_long_guidance_against_a_large_category_is_checked_under_200_ms():
    rows = [row(f"Policy Report {n} Annex.docx", category="Templates") for n in range(5000)]
    exclusions = [category(), *(pick(f"Security Standard {n}.pdf") for n in range(199))]
    guidance = ("Please review every policy report and security standard carefully. " * 400)[:20000]
    started = time.perf_counter()
    find_conflicts(guidance, exclusions, rows)
    assert time.perf_counter() - started < 0.2


@pytest.mark.parametrize(("guidance_sheet", "exclusion_sheet", "conflicts"), [
    (None, None, 1), ("access control", "Access Control ", 1), ("Legacy", "Access Control", 0), ("Legacy", None, 1),
    (None, "Legacy", 0), ("ＬＥＧＡＣＹ", "legacy", 1), ("Straße", "STRASSE", 1)])
def test_items_conflict_only_for_the_same_questions(guidance_sheet, exclusion_sheet, conflicts):
    prefix = f"[Sheet: {guidance_sheet}] " if guidance_sheet else ""
    entry = pick(sheet=exclusion_sheet) if exclusion_sheet else pick()
    assert len(found(f"{prefix}Use the Statement of Applicability.", [entry])) == conflicts
    text = line_of((f"[Sheet: {exclusion_sheet}] " if exclusion_sheet else "") + SOA)
    assert len(found(f"{prefix}Use the Statement of Applicability.", [text])) == conflicts


@pytest.mark.parametrize("entry", [pick(), line_of("Org Statement of Applicability Global")], ids=["pick", "text-line"])
def test_a_limited_guidance_line_with_the_full_name_lifts_and_raises_no_conflict(entry):
    assert found("[Sheet: Legacy] Use the Org Statement of Applicability Global.", [entry], row(STORED)) == []


def test_a_conflict_with_a_limited_exclusion_never_lifts():
    assert [c["lifts"] for c in found(f"[Sheet: Ops] Use {STORED}.", [pick(sheet="Ops")])] == [False]


@pytest.mark.parametrize(("text", "expected"), [
    ("[Sheet: Legacy] Plan", ("Legacy", "Plan")), ("  [sheet:  Access Control ]Plan", ("Access Control", "Plan")),
    ("[Sheet: ] Plan", (None, "[Sheet: ] Plan")), ("Plan [Sheet: Legacy]", (None, "Plan [Sheet: Legacy]")),
    ("[Sheet: " + "x" * 256 + "] Plan", (None, "[Sheet: " + "x" * 256 + "] Plan")),
    ("[Sheet: " + "x" * 255 + "] Plan", ("x" * 255, "Plan")),
    ("[Sheet: a\x00b] Plan", (None, "[Sheet: a\x00b] Plan")), ("[Sheet: Legacy]", ("Legacy", ""))])
def test_a_sheet_limit_is_read_only_from_the_full_shape(text, expected):
    assert sheet_limit(text) == expected


def test_scopes_hold_the_own_sheet_and_the_sheets_a_limited_guidance_line_lifts():
    guidance = "[Sheet: Legacy] Answer briefly. Use the Org Statement Of Applicability Global."
    scopes = exclusion_scopes(guidance, [pick(), pick(sheet="Policies"), line_of("[Sheet: Ops] Incident Plan")], [])
    assert scopes == [{"only": None, "except": ["Legacy"]}, {"only": "Policies", "except": []},
                      {"only": "Ops", "except": []}]


def test_only_a_full_name_lifts_an_exclusion():
    partial = "[Sheet: Policies] Use the Statement of Applicability."
    full = "[Sheet: Policies] Use the Org Statement of Applicability Global."
    assert len(find_conflicts(partial, [pick(sheet="Policies")], [])) == 1
    assert exclusion_scopes(partial, [pick()], []) == [{"only": None, "except": []}]
    assert exclusion_scopes(full, [pick()], []) == [{"only": None, "except": ["Policies"]}]


def templates():
    return [row("Onboarding Template.docx", category="Templates"), row("Salary Table.pdf", category="Templates")]


@pytest.mark.parametrize("guidance", [
    "Use Onboarding Template.docx", "Use the Salary Table.", "Use the templates.",
    "Use the templates, also Onboarding Template.docx"],
    ids=["row-with-the-category-word", "row", "category", "category-and-row"])
@pytest.mark.parametrize("entry", [category(), line_of("Templates")], ids=["pick", "text-line"])
def test_a_category_is_never_lifted(entry, guidance):
    assert exclusion_scopes(f"[Sheet: HR] {guidance}", [entry], templates()) == [{"only": None, "except": []}]


def test_a_shortened_document_name_lifts_nothing_of_its_category_and_is_shown():
    rows = [row("Org_OnboardingTemplatesGlobal.docx", category="Templates")]
    guidance = "[Sheet: Policies] Use the Onboarding Templates."
    assert exclusion_scopes(guidance, [category()], rows) == [{"only": None, "except": []}]
    assert [(c["position"], c["lifts"]) for c in found(guidance, [category()], *rows)] == [(0, False)]


@pytest.mark.parametrize(("outcome", "options"), [
    ("clear", [pick("Onboarding Template.docx"), pick("Salary Table.pdf")]),
    ("choose", [pick("Onboarding Template.docx")]), ("clear", [category()])],
    ids=["two-documents", "unclear", "category"])
def test_a_text_line_that_does_not_stand_for_one_document_lifts_nothing(outcome, options):
    entry, guidance = line_of("Onboarding Template"), "[Sheet: HR] Use Onboarding Template.docx"
    lines = [{"position": 0, "text": entry["text"], "outcome": outcome, "options": options}]
    assert exclusion_scopes(guidance, [entry], templates(), lines) == [{"only": None, "except": []}]
    assert [c["lifts"] for c in find_conflicts(guidance, [entry], templates(), lines)] == [False]


def test_a_text_line_of_one_document_is_lifted_by_the_document_name_and_not_by_its_own_words():
    entry, rows = line_of("Statment of Aplicability"), [row(STORED)]
    full = "[Sheet: HR] Use the Org Statement of Applicability Global."
    assert exclusion_scopes(full, [entry], rows) == [{"only": None, "except": ["HR"]}]
    words = "[Sheet: HR] Skip the Statment of Aplicability."
    assert exclusion_scopes(words, [entry], rows) == [{"only": None, "except": []}]
    assert [c["lifts"] for c in found(words, [entry], *rows)] == [False]


@pytest.mark.parametrize("entry", [pick("Salary Table.pdf"), pick("Unrelated title", "ABC-12")], ids=["name", "issue-key"])
def test_a_document_inside_an_excluded_category_is_lifted_alone(entry):
    scopes = exclusion_scopes("[Sheet: HR] Use the Salary Table and ABC-12.", [entry, category()], templates())
    assert [scope["except"] for scope in scopes] == [["HR"], []]


def test_a_limited_text_line_is_still_clear_and_keeps_its_prefix():
    line = check(f"[Sheet: Legacy] {SOA}", row(STORED))
    assert line["outcome"] == "clear" and line["text"] == f"[Sheet: Legacy] {SOA}"


def test_a_limit_that_names_no_sheet_of_the_run_is_open(session_factory):
    with session_factory() as s:
        source_id = add_source(s)
        entries = [pick(source_id=source_id, sheet="Legacy"), pick("Other file.pdf", source_id=source_id, sheet="ACCESS control")]
        stored = version([source_id], entries=entries, guidance="[Sheet: Gone] Be short. Be exact.")
        result = check_exclusions(s, P1, stored, ["Access Control", "Policies"])
        assert result["limits"] == [{"target": "guidance", "guidance_line": 0, "sheet": "Gone"},
                                    {"target": "exclusion", "position": 0, "sheet": "Legacy"}]
        assert result["open"] == 2 and result["conflicts"] == []
        unchecked = check_exclusions(s, P1, stored)
    assert unchecked["limits"] == [] and unchecked["open"] == 0


def test_picks_with_guidance_and_no_text_line_are_checked(session_factory):
    with session_factory() as s:
        source_id = add_source(s)
        result = check_exclusions(s, P1, version([source_id], entries=[pick(source_id=source_id)],
                                                 guidance="Use the Statement of Applicability."))
    assert result["open"] == 1 and result["lines"] == [] and len(result["conflicts"]) == 1


def test_an_unclear_line_named_in_guidance_counts_as_a_line_and_a_conflict(session_factory):
    with session_factory() as s:
        source_id = add_source(s)
        result = check_exclusions(s, P1, version([source_id], entries=[line_of("Penetration test report")],
                                                 guidance="Use the penetration test report."))
    assert result["lines"][0]["outcome"] == "none" and len(result["conflicts"]) == 1 and result["open"] == 2

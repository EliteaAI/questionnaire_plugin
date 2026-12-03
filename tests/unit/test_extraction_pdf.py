"""The PDF and screenshot loaders: text pages, pages that need vision, refused files, and the row blocks of a page."""

import io
import zlib

import pytest
from plugins.questionnaire_plugin.core.extraction import pdf as pdf_module
from plugins.questionnaire_plugin.core.extraction.pdf import (
    MAX_PAGE_IMAGES,
    PAGE_IMAGE_NOT_SUPPORTED,
    load_image,
    load_pdf_pages,
    page_blocks,
)
from plugins.questionnaire_plugin.core.files import UnsafeWorkbook
from plugins.questionnaire_plugin.tests.fakes import jpeg_bytes, pdf_bytes, png_bytes
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NumberObject,
)

LONG = "Is the information security policy approved by management and reviewed every year?"


def test_a_text_page_keeps_its_lines_and_needs_no_vision():
    pages = load_pdf_pages(pdf_bytes([{"lines": ["Access control", "1. " + LONG, "2. Who approves access rights?"]}]))
    assert len(pages) == 1 and pages[0].sheet == "Page 1" and pages[0].kind == "page" and pages[0].page == 1
    assert pages[0].lines == ["Access control", "1. " + LONG, "2. Who approves access rights?"]
    assert not pages[0].needs_vision and pages[0].images == [] and pages[0].skipped == []


def test_every_page_is_one_part_in_order():
    pages = load_pdf_pages(pdf_bytes([{"lines": [LONG]}, {"lines": ["Second page: " + LONG]}, {"lines": ["Third " + LONG]}]))
    assert [(p.sheet, p.page) for p in pages] == [("Page 1", 1), ("Page 2", 2), ("Page 3", 3)]


def test_an_image_only_page_needs_vision_and_carries_its_jpeg():
    jpeg = jpeg_bytes(("1. Is there a policy?",))
    page, = load_pdf_pages(pdf_bytes([{"jpeg": jpeg}]))
    assert page.needs_vision and page.images == [(jpeg, "image/jpeg")] and page.lines == []


def test_a_scan_with_a_printed_footer_goes_to_vision_with_the_footer_text():
    jpeg = jpeg_bytes(("1. Is there a policy?",))
    page, = load_pdf_pages(pdf_bytes([{"jpeg": jpeg, "lines": ["Company Confidential - Page 3 of 12 - v2"]}]))
    assert page.needs_vision and page.lines == ["Company Confidential - Page 3 of 12 - v2"]


def test_a_page_with_an_image_and_a_full_text_layer_takes_the_text_path():
    lines = [f"{n}. {LONG}" for n in range(1, 5)]
    page, = load_pdf_pages(pdf_bytes([{"jpeg": jpeg_bytes(), "lines": lines}]))
    assert not page.needs_vision and page.images == [] and page.lines == lines


def test_a_page_with_no_text_and_no_image_cannot_be_read():
    page, = load_pdf_pages(pdf_bytes([{}]))
    assert not page.needs_vision and page.lines == []
    assert [(e["row"], e["reason"]) for e in page.skipped] == [(1, PAGE_IMAGE_NOT_SUPPORTED)]


def test_a_page_with_a_few_characters_and_no_image_cannot_be_read():
    page, = load_pdf_pages(pdf_bytes([{"lines": ["- 7 -"]}]))
    assert page.skipped[0]["reason"] == PAGE_IMAGE_NOT_SUPPORTED and page.skipped[0]["text"] == "- 7 -"


def test_a_page_keeps_at_most_four_images_in_page_order():
    jpegs = [jpeg_bytes((f"image {n}",)) for n in range(1, MAX_PAGE_IMAGES + 2)]
    page, = load_pdf_pages(pdf_bytes([{"jpeg": jpegs}]))
    assert [data for data, _ in page.images] == jpegs[:MAX_PAGE_IMAGES] and MAX_PAGE_IMAGES == 4


def test_a_page_with_exactly_four_images_keeps_them_all():
    jpegs = [jpeg_bytes((f"image {n}",)) for n in range(4)]
    page, = load_pdf_pages(pdf_bytes([{"jpeg": jpegs}]))
    assert [data for data, _ in page.images] == jpegs


def _jpeg_xobject(writer, data):
    stream = DecodedStreamObject()
    stream.set_data(data)
    stream.update({NameObject("/Type"): NameObject("/XObject"), NameObject("/Subtype"): NameObject("/Image"),
                   NameObject("/Width"): NumberObject(10), NameObject("/Height"): NumberObject(10),
                   NameObject("/ColorSpace"): NameObject("/DeviceGray"), NameObject("/BitsPerComponent"): NumberObject(8),
                   NameObject("/Filter"): NameObject("/DCTDecode")})
    return writer._add_object(stream)


def _pages_sharing_one_resources_dictionary(jpegs, draws):
    """One resources dictionary lists every image; page n draws the image names of ``draws[n]``, in that order."""
    writer = PdfWriter()
    table = DictionaryObject({NameObject(f"/Im{n}"): _jpeg_xobject(writer, data) for n, data in enumerate(jpegs)})
    shared = writer._add_object(DictionaryObject({NameObject("/XObject"): table}))
    for names in draws:
        page = writer.add_blank_page(width=200, height=200)
        content = DecodedStreamObject()
        content.set_data(" ".join(f"q 100 0 0 100 0 0 cm /{name} Do Q" for name in names).encode())
        page[NameObject("/Contents")] = writer._add_object(content)
        page[NameObject("/Resources")] = shared
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def test_a_page_gets_only_the_images_it_draws_from_a_shared_resources_dictionary():
    jpegs = [jpeg_bytes((f"image {n}",)) for n in range(3)]
    pages = load_pdf_pages(_pages_sharing_one_resources_dictionary(jpegs, [["Im0"], ["Im1"], []]))
    assert [[data for data, _ in p.images] for p in pages] == [[jpegs[0]], [jpegs[1]], []]
    assert pages[2].skipped[0]["reason"] == PAGE_IMAGE_NOT_SUPPORTED


def test_a_page_takes_its_images_in_draw_order_and_each_image_once():
    jpegs = [jpeg_bytes((f"image {n}",)) for n in range(2)]
    page, = load_pdf_pages(_pages_sharing_one_resources_dictionary(jpegs, [["Im1", "Im0", "Im1"]]))
    assert [data for data, _ in page.images] == [jpegs[1], jpegs[0]]


class _CountedName(str):
    """An image name that counts how often it is compared, so a list scan of the drawn names shows up."""

    compares = 0
    __hash__ = str.__hash__

    def __eq__(self, other):
        _CountedName.compares += 1
        return str.__eq__(self, other)


class _FakeObject:
    def __init__(self, entries, data=b""):
        self._entries, self._data = entries, data

    def get_object(self):
        return self

    def get(self, key, default=None):
        return self._entries.get(key, default)

    def get_data(self):
        return self._data


class _FakeTable(dict):
    def get_object(self):
        return self


class _FakeContents:
    def __init__(self, operations):
        self.operations = operations


class _FakePage:
    def __init__(self, names, table):
        self._resources = _FakeObject({"/XObject": _FakeTable(table)})
        self._contents = _FakeContents([([name], b"Do") for name in names])

    def get(self, key):
        return self._resources if key == "/Resources" else None

    def get_contents(self):
        return self._contents


def test_thousands_of_draw_operators_are_scanned_without_a_list_search_and_keep_four_images_in_order():
    count = 3000
    names = [_CountedName(f"/Im{n}") for n in range(count)]
    datas = {name: b"\xff\xd8\xff" + n.to_bytes(2, "big") for n, name in enumerate(names)}
    table = {name: _FakeObject({"/Subtype": "/Image", "/Filter": "/DCTDecode"}, datas[name]) for name in names}
    _CountedName.compares = 0
    found = pdf_module._jpeg_images(_FakePage(names + names, table))
    assert found == [(datas[name], "image/jpeg") for name in names[:MAX_PAGE_IMAGES]]
    assert _CountedName.compares < count


_JPEG_OBJECT = {"/Subtype": "/Image", "/Filter": "/DCTDecode"}
_NON_JPEG_OBJECTS = {
    "flate-image": ({"/Subtype": "/Image", "/Filter": "/FlateDecode"}, b"flate data"),
    "flate-then-dct": ({"/Subtype": "/Image", "/Filter": ["/FlateDecode", "/DCTDecode"]}, b"\xff\xd8\xff chained"),
    "bad-signature": ({"/Subtype": "/Image", "/Filter": "/DCTDecode"}, b"not a jpeg at all"),
}


def _jpeg_object(n):
    return _FakeObject(_JPEG_OBJECT, b"\xff\xd8\xff" + bytes([n]))


def _jpeg_data(*numbers):
    return [(b"\xff\xd8\xff" + bytes([n]), "image/jpeg") for n in numbers]


def test_a_jpeg_drawn_after_four_form_objects_is_still_found():
    forms = {f"/Fm{n}": _FakeObject({"/Subtype": "/Form"}) for n in range(1, 5)}
    table = {**forms, "/Im5": _jpeg_object(5)}
    assert pdf_module._jpeg_images(_FakePage([*forms, "/Im5"], table)) == _jpeg_data(5)


@pytest.mark.parametrize("kind", list(_NON_JPEG_OBJECTS), ids=list(_NON_JPEG_OBJECTS))
def test_a_jpeg_drawn_after_non_jpeg_images_is_still_found(kind):
    entries, data = _NON_JPEG_OBJECTS[kind]
    others = {f"/Ot{n}": _FakeObject(entries, data) for n in range(MAX_PAGE_IMAGES)}
    table = {**others, "/Im9": _jpeg_object(9)}
    assert pdf_module._jpeg_images(_FakePage([*others, "/Im9"], table)) == _jpeg_data(9)


def test_the_image_cap_counts_only_jpeg_images_with_other_objects_between_them():
    table = {"/Fm1": _FakeObject({"/Subtype": "/Form"}), "/Fm2": _FakeObject({"/Subtype": "/Form"}),
             "/Fl": _FakeObject(*_NON_JPEG_OBJECTS["flate-image"]), **{f"/J{n}": _jpeg_object(n) for n in range(1, 6)}}
    order = ["/Fm1", "/J1", "/Fl", "/J2", "/J1", "/Fm2", "/J3", "/J4", "/J5"]
    assert pdf_module._jpeg_images(_FakePage(order, table)) == _jpeg_data(1, 2, 3, 4)


def _form_xobject(writer):
    stream = DecodedStreamObject()
    stream.set_data(b"")
    stream.update({NameObject("/Type"): NameObject("/XObject"), NameObject("/Subtype"): NameObject("/Form"),
                   NameObject("/BBox"): ArrayObject([NumberObject(0), NumberObject(0), NumberObject(10), NumberObject(10)])})
    return writer._add_object(stream)


def test_a_scanned_page_that_draws_form_objects_before_its_scan_goes_to_vision():
    jpeg = jpeg_bytes(("1. Is there a policy?",))
    writer = PdfWriter()
    table = DictionaryObject({NameObject(f"/Fm{n}"): _form_xobject(writer) for n in range(1, 5)})
    table[NameObject("/Im5")] = _jpeg_xobject(writer, jpeg)
    page = writer.add_blank_page(width=200, height=200)
    content = DecodedStreamObject()
    content.set_data(" ".join(f"/{name} Do" for name in ["Fm1", "Fm2", "Fm3", "Fm4", "Im5"]).encode())
    page[NameObject("/Contents")] = writer._add_object(content)
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/XObject"): table})
    buf = io.BytesIO()
    writer.write(buf)
    part, = load_pdf_pages(buf.getvalue())
    assert part.needs_vision and part.images == [(jpeg, "image/jpeg")]
    assert part.skipped == []


class _BrokenObject:
    def get_object(self):
        raise ValueError("a damaged object")


@pytest.mark.parametrize("order", [
    ["/Fm1", "/Fm2", "/Fm3", "/Im1", "/Broken"],
    ["/Broken", "/Im1"],
], ids=["broken-after", "broken-before"])
def test_a_broken_object_drawn_around_a_jpeg_keeps_the_jpeg(order, caplog):
    table = {"/Fm1": _FakeObject({"/Subtype": "/Form"}), "/Fm2": _FakeObject({"/Subtype": "/Form"}),
             "/Fm3": _FakeObject({"/Subtype": "/Form"}), "/Im1": _jpeg_object(1), "/Broken": _BrokenObject()}
    with caplog.at_level("WARNING", logger=pdf_module.log.name):
        assert pdf_module._jpeg_images(_FakePage(order, table)) == _jpeg_data(1)
    assert [r.getMessage() for r in caplog.records] == ["1 image objects of a PDF page could not be read and were skipped"]


class _CountingObject(_FakeObject):
    """An object that appends (its name, "object" or "data") to the list it is given on each read."""

    def __init__(self, name, entries, data, calls):
        super().__init__(entries, data)
        self._name, self._calls = name, calls

    def get_object(self):
        self._calls.append((self._name, "object"))
        return self

    def get_data(self):
        self._calls.append((self._name, "data"))
        return super().get_data()


def test_thousands_of_non_jpeg_names_before_one_jpeg_are_each_read_once():
    count = 3000
    names = [f"/Fm{n}" for n in range(count)]
    calls = []
    table = {name: _CountingObject(name, {"/Subtype": "/Form"} if n % 2 else {"/Subtype": "/Image", "/Filter": "/DCTDecode"},
                                   b"not a jpeg", calls) for n, name in enumerate(names)}
    table["/Im"] = _jpeg_object(7)
    found = pdf_module._jpeg_images(_FakePage(names + names + ["/Im"], table))
    assert found == _jpeg_data(7)
    assert len(set(calls)) == len(calls)
    assert [kind for _, kind in calls].count("object") == count
    assert [kind for _, kind in calls].count("data") == count // 2


def test_an_image_that_is_not_a_jpeg_stream_is_not_sent():
    page, = load_pdf_pages(pdf_bytes([{"jpeg": b"not a jpeg at all"}]))
    assert page.images == [] and not page.needs_vision and page.skipped[0]["reason"] == PAGE_IMAGE_NOT_SUPPORTED


def _first_page_with_image_filter(jpeg, filters, stored):
    reader = PdfReader(io.BytesIO(pdf_bytes([{"jpeg": jpeg}])))
    page = reader.pages[0]
    image = page["/Resources"]["/XObject"]["/Im1"]
    image[NameObject("/Filter")] = ArrayObject([NameObject(name) for name in filters])
    image._data = stored
    return page


def test_an_image_with_a_filter_before_dct_is_not_read_so_a_small_file_cannot_inflate():
    jpeg = jpeg_bytes(("1. Is there a policy?",))
    assert pdf_module._jpeg_images(_first_page_with_image_filter(jpeg, ["/DCTDecode"], jpeg)) == [(jpeg, "image/jpeg")]
    flate_then_dct = _first_page_with_image_filter(jpeg, ["/FlateDecode", "/DCTDecode"], zlib.compress(jpeg))
    assert pdf_module._jpeg_images(flate_then_dct) == []


def test_a_page_whose_only_image_has_a_filter_before_dct_cannot_be_read(monkeypatch):
    jpeg = jpeg_bytes(("1. Is there a policy?",))
    page = _first_page_with_image_filter(jpeg, ["/FlateDecode", "/DCTDecode"], zlib.compress(jpeg))
    monkeypatch.setattr(pdf_module, "_text_lines", lambda _page: [])
    part = pdf_module._page(1, page)
    assert part.images == [] and not part.needs_vision and part.skipped[0]["reason"] == PAGE_IMAGE_NOT_SUPPORTED


# ------------------------------------------------------------ wrapped questions and page marks


def _text_page(*lines):
    page, = load_pdf_pages(pdf_bytes([{"lines": list(lines)}]))
    return page


WRAP_1 = "1. Does the organisation maintain an information security policy"


@pytest.mark.parametrize("physical,whole", [
    ([WRAP_1, "approved by management and reviewed annually"], WRAP_1 + " approved by management and reviewed annually"),
    ([WRAP_1, "approved by management and", "reviewed annually"], WRAP_1 + " approved by management and reviewed annually"),
    ([WRAP_1, "approved by management, and", "reviewed annually?"], WRAP_1 + " approved by management, and reviewed annually?"),
], ids=["two-lines", "three-lines", "comma-then-sentence-end"])
def test_a_question_wrapped_over_lines_is_one_line_and_one_block(physical, whole):
    page = _text_page(*physical, "2. Who approves access rights?")
    assert page.lines == [whole, "2. Who approves access rights?"]
    read, heading = page_blocks(page, page.lines)
    assert [block.cells for block in read.blocks] == [{"A": "1.", "B": whole[3:]}, {"A": "2.", "B": "Who approves access rights?"}]
    assert read.skipped == [] and heading == ""


def test_a_line_after_a_sentence_end_or_a_number_starts_a_new_line():
    page = _text_page("1. Is MFA on for every admin account?", "Who approves access rights to the data centre?",
                      "3. Are the logs kept for a year; or longer;", "Yes or no")
    assert page.lines == ["1. Is MFA on for every admin account?", "Who approves access rights to the data centre?",
                          "3. Are the logs kept for a year; or longer;", "Yes or no"]


def test_two_long_unnumbered_questions_without_a_final_dot_stay_two_lines():
    first = "Describe the backup process for every production system in the data centre"
    second = "Explain the restore process for every production system in the cloud region"
    assert _text_page(first, second).lines == [first, second]


def test_a_long_line_joins_the_next_line_when_it_starts_in_lower_case():
    first = "Describe the backup process for every production system in the data centre"
    assert _text_page(first, "and the cloud region").lines == [first + " and the cloud region"]


def test_a_short_line_joins_the_next_line_even_when_it_starts_in_upper_case():
    assert _text_page("1. Backup policy", "Describe the backup policy of the whole organisation").lines == [
        "1. Backup policy Describe the backup policy of the whole organisation"]


def test_a_long_numbered_line_joins_the_next_line_even_when_it_starts_in_upper_case():
    first = "4. Is data at rest protected with strong encryption such as"
    assert len(first) > 40
    assert _text_page(first, "GDPR approved AES-256?", "5. Who approves access rights?").lines == [
        first + " GDPR approved AES-256?", "5. Who approves access rights?"]


def test_a_heading_is_not_joined_with_the_unnumbered_line_below_it():
    page = _text_page("Access control", "Who approves access rights to the data centre?")
    assert page.lines == ["Access control", "Who approves access rights to the data centre?"]
    read, heading = page_blocks(page, page.lines)
    assert heading == "Access control" and [block.headings for block in read.blocks] == [("Access control",)]


def test_a_wrapped_question_does_not_give_its_second_line_as_the_heading_of_the_next_question():
    page = _text_page("Access control", WRAP_1, "approved by management and reviewed annually", "2. Who approves access rights?")
    read, heading = page_blocks(page, page.lines)
    assert [block.headings for block in read.blocks] == [("Access control",)] * 2
    assert [entry["reason"] for entry in read.skipped] == ["heading"] and heading == "Access control"


@pytest.mark.parametrize("mark", ["7", "Page 3 of 12", "page 3 / 12", "3 of 12", "Page 1 of 2 - Confidential",
                                  "Company Confidential - PAGE 3 OF 12 - v2"])
def test_a_page_mark_is_dropped_before_the_lines_join_so_it_never_glues_onto_a_question(mark):
    page = _text_page("Access control", "1. Is MFA on for every admin account?", "2. Describe the backup process", mark)
    assert page.lines == ["Access control", "1. Is MFA on for every admin account?", "2. Describe the backup process"]


def test_a_footer_on_page_one_is_not_the_section_of_the_questions_on_page_two():
    pages = load_pdf_pages(pdf_bytes([
        {"lines": ["Access control", "1. Is there a policy for access to the data centre?", "Page 1 of 2 - Confidential"]},
        {"lines": ["2. How often are the access rights of staff reviewed?", "Page 2 of 2 - Confidential"]}]))
    heading, groups = "", []
    for page in pages:
        read, heading = page_blocks(page, page.lines, heading)
        groups += [block.headings for block in read.blocks]
    assert groups == [("Access control",)] * 2 and heading == "Access control"


def _groups(pages):
    heading, groups = "", []
    for page in pages:
        read, heading = page_blocks(page, page.lines, heading)
        groups += [block.headings for block in read.blocks]
    return groups


def test_a_running_header_on_every_page_of_a_four_page_file_keeps_the_section_as_the_group():
    header = "Acme Security Questionnaire"
    pages = load_pdf_pages(pdf_bytes([
        {"lines": [header, "Access control", "1. Is MFA on for every admin account?"]},
        {"lines": [header.upper(), "2. Who approves access rights to the data centre?"]},
        {"lines": [header, "3. How often are the access rights of staff reviewed?"]},
        {"lines": [header, "4. Are the access logs of the data centre kept for a year?"]}]))
    assert all(header.lower() not in " ".join(page.lines).lower() for page in pages)
    assert _groups(pages) == [("Access control",)] * 4


def test_a_footer_without_a_page_number_never_glues_onto_the_last_question_of_a_page():
    footer = "Acme Security Questionnaire"
    pages = load_pdf_pages(pdf_bytes([
        {"lines": ["1. Is MFA on for every admin account?", "2. Describe the backup process", footer]},
        {"lines": ["3. Who approves access rights to the data centre?", "4. Describe the restore process", footer]},
        {"lines": ["5. How often are the access rights of staff reviewed?", "6. Describe the retention policy", footer]}]))
    assert [page.lines[-1] for page in pages] == ["2. Describe the backup process", "4. Describe the restore process",
                                                  "6. Describe the retention policy"]
    assert all(footer not in line for page in pages for line in page.lines)


def test_the_same_line_on_both_pages_of_a_two_page_file_is_kept():
    pages = load_pdf_pages(pdf_bytes([
        {"lines": ["Access control", "1. Is MFA on for every admin account?"]},
        {"lines": ["Access control", "2. Who approves access rights to the data centre?"]}]))
    assert [page.lines[0] for page in pages] == ["Access control", "Access control"]


def test_a_numbered_question_that_repeats_on_many_pages_is_kept():
    pages = load_pdf_pages(pdf_bytes([{"lines": ["1. Is there an owner for this section?"]} for _ in range(4)]))
    assert [page.lines for page in pages] == [["1. Is there an owner for this section?"]] * 4


def test_a_vision_page_keeps_a_repeated_line():
    jpeg = jpeg_bytes(("1. Is there a policy?",))
    pages = load_pdf_pages(pdf_bytes([{"jpeg": jpeg, "lines": ["Acme Questionnaire"]} for _ in range(3)]))
    assert [page.lines for page in pages] == [["Acme Questionnaire"]] * 3


def test_a_line_that_only_mentions_a_page_is_kept():
    page = _text_page("1. Is the policy on page 3 of the handbook still valid every year?")
    assert page.lines == ["1. Is the policy on page 3 of the handbook still valid every year?"]


def test_a_vision_page_keeps_its_raw_lines_with_the_page_mark():
    page, = load_pdf_pages(pdf_bytes([{"jpeg": jpeg_bytes(("1. Is there a policy?",)), "lines": ["Page 3 of 12", "Confidential"]}]))
    assert page.needs_vision and page.lines == ["Page 3 of 12", "Confidential"]


# ------------------------------------------------------------ edge lines: marks, headers and footers


def _skipped_texts(pages):
    return [(entry["row"], entry["reason"], entry["text"]) for page in pages for entry in page.skipped]


def test_a_line_of_only_digits_in_the_middle_of_a_page_is_kept():
    lines = ["1. Is MFA on for every admin account?", "2. Who approves access rights to the data centre?", "1200",
             "3. How often are the access rights of staff reviewed?", "4. Are the access logs kept for a year?"]
    assert _text_page(*lines).lines == lines


@pytest.mark.parametrize("lines,dropped", [
    (["Page 3 of 12", "1. Is MFA on for every admin account?", "2. Who approves access rights to the data centre?",
      "3. How often are the access rights of staff reviewed?"], "Page 3 of 12"),
    (["1. Is MFA on for every admin account?", "2. Who approves access rights to the data centre?",
      "3. How often are the access rights of staff reviewed?", "7", "Company Confidential"], "7"),
], ids=["first-line", "second-last-line"])
def test_a_page_mark_on_an_edge_line_is_dropped_with_no_skipped_entry(lines, dropped):
    page = _text_page(*lines)
    assert dropped not in page.lines and page.skipped == []


def test_a_question_that_mentions_a_page_in_the_middle_or_at_the_edge_is_kept_when_it_is_numbered():
    numbered = "4.2 Is the form on page 2 of 5 signed?"
    assert _text_page(numbered, "4.3 Who approves access rights to the data centre?").lines[0] == numbered
    middle = "See page 2 of 5 for the list of the systems that are in scope?"
    lines = ["1. Is MFA on for every admin account?", "2. Who approves access rights to the data centre?", middle,
             "3. How often are the access rights of staff reviewed?", "4. Are the access logs kept for a year?"]
    assert _text_page(*lines).lines == lines


def test_a_footer_that_ends_in_a_full_stop_is_dropped_once_and_never_glues_onto_a_question():
    footer = "Confidential - Acme Corp Ltd. All rights reserved."
    pages = load_pdf_pages(pdf_bytes([
        {"lines": [f"{n}. Describe the backup process of system number {n}", footer]} for n in range(1, 5)]))
    assert [page.lines for page in pages] == [[f"{n}. Describe the backup process of system number {n}"]
                                              for n in range(1, 5)]
    assert _skipped_texts(pages) == [(0, "not_a_question", footer)] and pages[0].skipped[0]["text"] == footer


def test_a_footer_with_a_page_number_is_one_repeat_and_never_becomes_a_heading():
    pages = load_pdf_pages(pdf_bytes([
        {"lines": [f"{n}. Is the policy number {n} reviewed every year?", f"Acme Security Questionnaire - Page {n}"]}
        for n in range(1, 4)]))
    assert all("Acme" not in line for page in pages for line in page.lines)
    assert _groups(pages) == [()] * 3
    assert _skipped_texts(pages) == [(0, "not_a_question", "Acme Security Questionnaire - Page 1")]
    read, _ = page_blocks(pages[0], pages[0].lines)
    assert [entry["row"] for entry in read.skipped] == [0] and [block.row for block in read.blocks] == [1]


def test_a_lower_case_wrapped_line_repeated_on_three_pages_is_kept_and_joined():
    pages = load_pdf_pages(pdf_bytes([
        {"lines": [f"{n}. Describe the backup process of the data centre number {n}", "and the cloud region"]}
        for n in range(1, 4)]))
    assert [page.lines for page in pages] == [[f"{n}. Describe the backup process of the data centre number {n} and the cloud region"]
                                              for n in range(1, 4)]
    assert _skipped_texts(pages) == []


def test_a_short_line_repeated_in_the_middle_of_three_pages_is_kept():
    pages = load_pdf_pages(pdf_bytes([
        {"lines": [f"{n}.1 Is MFA on for every admin account?", f"{n}.2 Who approves access rights to the data centre?",
                   "Yes or no", f"{n}.3 How often are the access rights of staff reviewed?",
                   f"{n}.4 Are the access logs kept for a year?"]} for n in range(1, 4)]))
    assert all(page.lines[2] == "Yes or no" for page in pages) and _skipped_texts(pages) == []


def test_a_header_on_two_pages_only_is_kept_and_the_skipped_list_stays_empty():
    pages = load_pdf_pages(pdf_bytes([
        {"lines": ["Acme Questionnaire", "1. Is MFA on for every admin account?"]},
        {"lines": ["Acme Questionnaire", "2. Who approves access rights to the data centre?"]}]))
    assert [page.lines[0] for page in pages] == ["Acme Questionnaire"] * 2 and _skipped_texts(pages) == []


def test_a_png_screenshot_is_one_page_that_needs_vision():
    png = png_bytes(("1. Is there a policy?",))
    page, = load_image(png)
    assert (page.sheet, page.page, page.needs_vision, page.images) == ("Page 1", 1, True, [(png, "image/png")])


def test_a_jpeg_screenshot_is_one_page_that_needs_vision():
    jpeg = jpeg_bytes()
    assert load_image(jpeg)[0].images == [(jpeg, "image/jpeg")]


@pytest.mark.parametrize("data", [b"", b"GIF89a....", b"plain text", b"\x89PNG", b"\xff\xd8", pdf_bytes([{}])])
def test_bytes_that_are_not_png_or_jpeg_are_refused(data):
    with pytest.raises(UnsafeWorkbook, match="PNG or JPEG"):
        load_image(data)


@pytest.mark.parametrize("data", [b"", b"PK\x03\x04 not a pdf", png_bytes(), b"%PD"])
def test_bytes_that_are_not_a_pdf_are_refused(data):
    with pytest.raises(UnsafeWorkbook, match="not a readable PDF"):
        load_pdf_pages(data)


def test_a_broken_pdf_is_refused():
    with pytest.raises(UnsafeWorkbook, match="not a readable PDF"):
        load_pdf_pages(b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF")


def test_an_encrypted_pdf_is_refused():
    with pytest.raises(UnsafeWorkbook, match="encrypted"):
        load_pdf_pages(pdf_bytes([{"lines": [LONG]}], password="secret"))


def test_a_pdf_with_more_pages_than_the_cap_is_refused_and_the_cap_is_accepted(monkeypatch):
    monkeypatch.setattr(pdf_module, "MAX_PDF_PAGES", 3)
    assert len(load_pdf_pages(pdf_bytes([{}] * 3))) == 3
    with pytest.raises(UnsafeWorkbook, match="more than 3 pages"):
        load_pdf_pages(pdf_bytes([{}] * 4))


def test_a_pdf_with_no_page_gives_no_part():
    assert load_pdf_pages(pdf_bytes([])) == []


def test_non_ascii_text_of_a_page_is_kept():
    page, = load_pdf_pages(pdf_bytes([{"lines": ["1. Ist die Richtlinie für Zugänge genehmigt? Café Ünïcode"]}]))
    assert page.lines == ["1. Ist die Richtlinie für Zugänge genehmigt? Café Ünïcode"]


class _Page:
    """A page whose text layer holds what pypdf could return, for the cleaning rules."""

    def __init__(self, text):
        self._text = text

    def extract_text(self):
        return self._text

    def get(self, key):
        return None


def test_a_nul_byte_is_removed_and_a_lone_surrogate_replaced_so_the_line_can_be_stored():
    page = pdf_module._page(1, _Page("1. Is\x00 it signed?\nBad \ud800 char in this long line of text\n   \n"))
    assert page.lines == ["1. Is it signed?", "Bad ? char in this long line of text"]
    assert all("\x00" not in line and line.encode("utf-8") for line in page.lines)


def test_a_text_layer_that_cannot_be_read_counts_as_empty():
    class Broken(_Page):
        def extract_text(self):
            raise ValueError("bad stream")

    page = pdf_module._page(4, Broken(""))
    assert page.skipped[0]["reason"] == PAGE_IMAGE_NOT_SUPPORTED and page.lines == []


# ------------------------------------------------------------ row blocks of a page


def _blocks(lines, heading=""):
    page, = load_image(png_bytes())
    return page_blocks(page, lines, heading)


def test_a_typed_number_goes_to_column_a_and_the_text_to_column_b():
    page, heading = _blocks(["1. Is there a policy?", "3.2 Who approves it?", "T-2 Is it signed?", "What is the scope?"])
    assert [b.cells for b in page.blocks] == [
        {"A": "1.", "B": "Is there a policy?"}, {"A": "3.2", "B": "Who approves it?"},
        {"A": "T-2", "B": "Is it signed?"}, {"B": "What is the scope?"}]
    assert [b.row for b in page.blocks] == [1, 2, 3, 4] and heading == ""


@pytest.mark.parametrize("line", ["2024 was the year we moved to a new office?", "1.5 million users have access?"])
def test_a_year_or_a_quantity_at_the_start_of_a_line_is_not_a_number(line):
    page, _ = _blocks([line])
    assert page.blocks[0].cells == {"B": line}


def test_a_short_line_without_a_number_or_sentence_end_is_a_heading_that_stays_in_force():
    page, heading = _blocks(["Access control", "1. Is MFA on?", "Logging", "2. Are logs kept?", "3. Who reads them?"])
    assert heading == "Logging"
    assert [(b.row, b.heading) for b in page.blocks] == [(2, "Access control"), (4, "Logging"), (5, "Logging")]
    assert [(e["row"], e["reason"], e["text"]) for e in page.skipped] == [(1, "heading", "Access control"), (3, "heading", "Logging")]


def test_the_heading_of_the_page_before_applies_to_the_first_lines():
    page, heading = _blocks(["1. Is MFA on?"], heading="Access control")
    assert page.blocks[0].heading == "Access control" and heading == "Access control" and page.skipped == []


@pytest.mark.parametrize("line", [
    "Please answer all questions.", "Answer every question:", "Do you have a policy?", "Zoë, see below;",
    "A line that is far too long to be a heading because it has more than eight words in it",
    "x" * 81, "12345", "---",
])
def test_a_line_that_does_not_look_like_a_heading_stays_a_text_row(line):
    page, heading = _blocks([line])
    assert [b.cells for b in page.blocks] == [{"B": line}] and heading == ""


def test_an_empty_list_of_lines_gives_a_page_with_no_blocks_and_the_same_heading():
    page, heading = _blocks([], heading="Logging")
    assert page.blocks == [] and page.skipped == [] and heading == "Logging"


def test_a_page_keeps_at_most_the_row_cap(monkeypatch):
    monkeypatch.setattr(pdf_module, "MAX_ROWS_PER_SHEET", 3)
    page, _ = _blocks([f"{n}. Question number {n}?" for n in range(1, 6)])
    assert [b.row for b in page.blocks] == [1, 2, 3]


def test_the_page_drops_its_images_once_the_blocks_are_made():
    page, _ = _blocks(["1. Is there a policy?"])
    assert page.images == [] and not page.needs_vision and page.lines == []

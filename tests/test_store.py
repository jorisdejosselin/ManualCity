from concurrent.futures import ThreadPoolExecutor

import pytest

from app.store import ManualError


def test_add_extracts_pages_and_outline(store, pdf):
    m = store.add(pdf(["Safety first", "How to descale the machine", "Error E15 means a leak"],
                      outline=[("Safety", 1), ("Descaling", 2), ("Errors", 3)]),
                  title="Dishwasher", brand="Bosch", model="SMV4", category="Kitchen")
    assert m["pages"] == 3 and m["text_pages"] == 3 and not m["scanned"]
    assert [t["title"] for t in store.outline(m["id"])] == ["Safety", "Descaling", "Errors"]
    assert store.outline(m["id"])[2]["page"] == 3
    assert store.path(m["id"]).exists()
    assert "descale" in store.pages(m["id"], 2, 2)[0]["text"]


def test_rejects_non_pdf_and_duplicates(store, pdf):
    with pytest.raises(ManualError, match="not a PDF"):
        store.add(b"<html>hello</html>", title="x")
    data = pdf(["Some manual text here"])
    store.add(data, title="First")
    with pytest.raises(ManualError, match="already in the collection"):
        store.add(data, title="Again")


def test_search_finds_page_and_narrows_by_manual_name(store, pdf):
    dish = store.add(pdf(["Intro", "To descale, use the descaling program"]), title="Dishwasher", category="Kitchen")
    coffee = store.add(pdf(["Descale the coffee machine monthly"]), title="Coffee machine", category="Kitchen")
    hits = store.search("descale")
    assert {h["manual_id"] for h in hits} == {dish["id"], coffee["id"]}
    hits = store.search("dishwasher descale")
    assert [(h["manual_id"], h["page"]) for h in hits] == [(dish["id"], 2)]
    assert "[[" in hits[0]["snippet"]
    assert store.search("descale", manual_id=coffee["id"])[0]["manual_id"] == coffee["id"]


def test_search_falls_back_to_any_word_and_handles_odd_input(store, pdf):
    store.add(pdf(["Reset the filter indicator"]), title="Fridge")
    assert store.search("filter zzzunknown")
    assert store.search('"); DROP TABLE manuals; --') == []
    assert store.search("") == []


def test_update_list_and_delete(store, pdf):
    m = store.add(pdf(["Washing machine text"]), title="Washer")
    store.update(m["id"], category="Laundry", brand="Miele", notes=None)
    assert store.list(category="laundry")[0]["brand"] == "Miele"
    assert store.list("miele")[0]["id"] == m["id"]
    assert store.categories() == ["Laundry"]
    with pytest.raises(ManualError):
        store.update(m["id"], title="  ")
    store.delete(m["id"])
    assert store.list() == [] and store.search("washing") == []
    assert not store.path(m["id"]).exists()
    with pytest.raises(ManualError, match="no manual"):
        store.get(m["id"])


def test_extras_and_descriptions(store, pdf):
    stove = store.add(pdf(["Cooking zones and oven functions"]), title="Stove", brand="Bosch", category="Kitchen")
    sheet = store.add(pdf(["1."]), title="Installation sheet", parent_id=stove["id"],
                      description="Diagrams: adjust the height of the feet, 850 to 865 mm, max torque 1.5 Nm")
    assert sheet["parent_id"] == stove["id"] and sheet["brand"] == "Bosch" and sheet["category"] == "Kitchen"
    assert [e["id"] for e in store.extras(stove["id"])] == [sheet["id"]]
    hit = store.search("torque")[0]
    assert hit["manual_id"] == sheet["id"] and hit["page"] == 1 and hit["title"] == "Stove · Installation sheet"
    store.update(sheet["id"], description="Plinth removal")
    assert store.search("plinth") and not store.search("torque")
    with pytest.raises(ManualError):
        store.update(stove["id"], parent_id=sheet["id"])
    store.update(sheet["id"], parent_id=0)
    assert store.get(sheet["id"])["parent_id"] is None
    store.update(sheet["id"], parent_id=stove["id"])
    store.delete(stove["id"])
    assert store.get(sheet["id"])["parent_id"] is None


def test_existing_database_gets_new_columns(tmp_path, pdf):
    import sqlite3
    from app.store import Store
    db = sqlite3.connect(tmp_path / "manuals.db")
    db.executescript("CREATE TABLE manuals (id INTEGER PRIMARY KEY, title TEXT NOT NULL, brand TEXT NOT NULL DEFAULT '',"
                     " model TEXT NOT NULL DEFAULT '', category TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '',"
                     " source_url TEXT NOT NULL DEFAULT '', filename TEXT NOT NULL DEFAULT '', sha256 TEXT NOT NULL UNIQUE,"
                     " size INTEGER NOT NULL, pages INTEGER NOT NULL, text_pages INTEGER NOT NULL,"
                     " outline TEXT NOT NULL DEFAULT '', added_at REAL NOT NULL);")
    db.close()
    store = Store(tmp_path)
    assert store.add(pdf(["Some text on the page"]), title="X", description="d")["description"] == "d"


def test_search_cuts_words_the_same_on_both_databases(store, pdf):
    from app.index import words_of
    assert words_of("Gerätehöhe SMV4/01, 1.5 Nm a_b") == ["geratehohe", "smv4", "01", "1", "5", "nm", "a", "b"]
    m = store.add(pdf(["Cover"]), title="Spüler SMV4HVX31E/01", description="Gerätehöhe 850-865 mm, 1.5 Nm, part 9000/A-12")
    for query in ("geratehohe", "Gerätehöhe", "865", "9000/A", "1.5 nm", "spuler 850"):
        assert [h["manual_id"] for h in store.search(query)] == [m["id"]], query
    assert "[[Gerätehöhe]]" in store.search("geratehohe")[0]["snippet"]
    assert store.list("smv4hv")[0]["id"] == m["id"] and store.list("01")
    assert not store.search("tehohe")  # the beginning of a word, not the middle


def test_rare_words_decide_and_snippets_are_short(store, pdf):
    filler = " ".join(f"the machine text{i}" for i in range(60))
    store.add(pdf([filler, filler, f"{filler} descale the {filler}", filler]), title="Coffee")
    hits = store.search("how to descale the thing")  # no page has every word
    assert hits[0]["page"] == 3
    hit = store.search("descale")[0]["snippet"]
    assert "[[descale]]" in hit and hit.startswith(" … ") and hit.endswith(" … ") and len(hit.split()) <= 28


def test_searches_at_the_same_time_do_not_mix_up_results(store, pdf):
    # The web page sends two requests for every search.
    first = store.add(pdf(["Descale the machine"]), title="Dishwasher")["id"]
    second = store.add(pdf(["Error E15 means a leak"]), title="Washing machine")["id"]

    def ask(i: int) -> list[int]:
        if i % 3 == 0:
            return [h["manual_id"] for h in store.search("descale")]
        if i % 3 == 1:
            return [h["manual_id"] for h in store.search("e15")]
        return [m["id"] for m in store.list("dishwasher")]

    with ThreadPoolExecutor(4) as pool:
        answers = list(pool.map(ask, range(3000)))
    assert all(a == [second if i % 3 == 1 else first] for i, a in enumerate(answers))

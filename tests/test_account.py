import json
import time
from typing import Any

import httpx
import pytest
from conftest import item, mock_http
from mcp import Client

from libby_mcp.account import Account
from libby_mcp.catalog import Catalog
from libby_mcp.server import create_server

pytestmark = pytest.mark.anyio

CARDS = [
    {
        "cardId": "111",
        "advantageKey": "spl",
        "cardName": "Me",
        "library": {"websiteId": "83", "name": "Seattle"},
        "lendingPeriods": {
            "book": {"options": [[7, "days"], [21, "days"]], "preference": [21, "days"]},
            "audiobook": {"options": [[7, "days"], [14, "days"]], "preference": [14, "days"]},
        },
    },
    {"cardId": "222", "library": {"websiteId": "100117", "name": "Burnaby"}},  # no key: resolved via the catalog
]
SYNC = {
    "result": "synchronized",
    "cards": CARDS,
    "loans": [
        {
            "id": "10",
            "cardId": "111",
            "title": "Sapiens",
            "firstCreatorName": "Yuval Noah Harari",
            "type": {"id": "audiobook"},
            "checkoutDate": "2026-10-01T00:00:00Z",
            "expireDate": "2026-10-15T00:00:00Z",
            "renewableOn": "2026-10-12T00:00:00Z",
        }
    ],
    "holds": [
        {
            "id": "20",
            "cardId": "222",
            "title": "Dune",
            "type": {"id": "ebook"},
            "holdListPosition": 3,
            "estimatedWaitDays": 12,
            "isAvailable": False,
            "placedDate": "2026-10-02T00:00:00Z",
        }
    ],
}


def chip(request: httpx.Request) -> dict:
    """POST /chip: a new token, or a refreshed one derived from the bearer token; same identity."""
    bearer = request.headers.get("Authorization", "").removeprefix("Bearer ")
    return {"identity": f"{bearer or 'new'}+", "chip": "c1"}


def routes(**overrides: Any) -> dict[str, Any]:
    return {
        "POST /chip": chip,
        "POST /chip/clone/code": {"result": "cloned"},
        "GET /chip/sync": SYNC,
        "/v2/libraries": {"items": [{"websiteId": 100117, "preferredKey": "burnaby"}]},  # int here, str in sync
        "/v2/media/42": item("42", "Sapiens", type={"id": "audiobook"}),
        **overrides,
    }


@pytest.fixture
def setup(tmp_path):
    def make(routes: dict[str, Any], *, token: str | None = None, read_only: bool = False, libraries=None):
        path = tmp_path / "identity.json"
        if token:
            path.write_text(json.dumps({"identity": token, "chip": "c1"}))
        calls: list[httpx.Request] = []
        http = mock_http(routes, calls)
        catalog = Catalog(http, backoff=0)
        server = create_server(catalog, libraries, Account(http, catalog, path), read_only=read_only)
        return server, calls, path

    return make


async def call(server, tool: str, **args: Any) -> tuple[bool, Any]:
    async with Client(server) as client:
        result = await client.call_tool(tool, args)
    body = result.structured_content
    if body is None:
        body = " ".join(c.text for c in result.content)
    return result.is_error, body


def linking(linked: dict[str, bool]):
    """Libby's side of a link: a code for the new identity; its sync shows cards once the phone entered it."""

    def code(request: httpx.Request) -> dict:
        return {"result": "regenerated", "code": "58437037", "expiry": time.time() + 60}

    def sync(request: httpx.Request) -> dict:
        return SYNC if linked["done"] else {"result": "synchronized", "cards": [], "loans": [], "holds": []}

    return {"GET /chip/clone/code": code, "GET /chip/sync": sync}


async def test_connect_gives_a_code_then_links_once_the_phone_entered_it(setup):
    linked = {"done": False}
    server, calls, path = setup(routes(**linking(linked)))

    error, body = await call(server, "connect_account")
    assert not error and not body["linked"] and body["code"] == "58437037"
    assert 0 < body["expires_in_seconds"] <= 60 and "Copy To Another Device" in body["next_step"]
    get_code = next(c for c in calls if c.url.path == "/chip/clone/code")
    assert get_code.method == "GET" and get_code.headers["Authorization"] == "Bearer new+"
    assert json.loads(path.read_text()) == {"pending": {"identity": "new+", "chip": "c1"}}

    error, body = await call(server, "connect_account")  # not entered yet: a new code, same pending identity
    assert not error and not body["linked"] and body["code"]
    assert json.loads(path.read_text()) == {"pending": {"identity": "new++", "chip": "c1"}}

    linked["done"] = True
    error, body = await call(server, "connect_account")
    assert not error and body["linked"]
    assert [(c["id"], c["library"]) for c in body["cards"]] == [("111", "spl"), ("222", "burnaby")]
    assert json.loads(path.read_text()) == {"identity": "new+++", "chip": "c1"}
    assert path.stat().st_mode & 0o777 == 0o600

    error, body = await call(server, "get_account")
    assert not error and body["loans"][0]["title"] == "Sapiens"


async def test_any_account_call_finishes_a_pending_link(setup):
    linked = {"done": False}
    server, _, path = setup(routes(**linking(linked)))
    await call(server, "connect_account")

    linked["done"] = True  # the user entered the code, then asked about their loans
    error, body = await call(server, "get_account")
    assert not error and body["loans"][0]["title"] == "Sapiens"
    assert "pending" not in json.loads(path.read_text())


async def test_a_fulfilled_code_copies_the_account_with_its_blessing(setup):
    state = {"blessed": False, "entered": False}

    def code(request: httpx.Request) -> dict:
        if state["entered"]:
            return {"result": "fulfilled", "blessing": "jwt"}
        return {"result": "regenerated", "code": "58437037", "expiry": time.time() + 60}

    def clone(request: httpx.Request) -> dict:
        assert json.loads(request.content) == {"blessing": "jwt"}
        state["blessed"] = True
        return {"result": "cloned"}

    def sync(request: httpx.Request) -> dict:
        return SYNC if state["blessed"] else {"result": "synchronized", "cards": []}

    server, _, path = setup(
        routes(**{"GET /chip/clone/code": code, "POST /chip/clone": clone, "GET /chip/sync": sync})
    )
    await call(server, "connect_account")
    state["entered"] = True
    error, body = await call(server, "connect_account")
    assert not error and body["linked"] and body["cards"]
    assert json.loads(path.read_text())["identity"]


async def test_a_link_in_progress_keeps_the_current_account(setup):
    linked = {"done": False}
    server, _, path = setup(routes(**linking(linked)), token="old")

    error, body = await call(server, "connect_account")
    assert not error and body["code"]
    saved = json.loads(path.read_text())
    assert saved["identity"] == "old" and saved["pending"] == {"identity": "new+", "chip": "c1"}


async def test_no_code_from_libby_is_an_error(setup):
    server, _, _ = setup(routes(**{"GET /chip/clone/code": {"result": "denied"}}))
    error, body = await call(server, "connect_account")
    assert error and "no setup code" in body and "denied" in body


async def test_not_connected_asks_for_a_setup_code(setup):
    server, _, _ = setup(routes())
    assert "Copy To Another Device" in server.instructions

    error, body = await call(server, "get_account")
    assert error and "setup code" in body and "connect_account" in body


async def test_saved_token_is_refreshed_before_use(setup):
    server, calls, path = setup(routes(), token="old")
    error, _ = await call(server, "get_account")

    assert not error
    refresh = next(c for c in calls if c.url.path == "/chip")
    assert refresh.headers["Authorization"] == "Bearer old"
    sync = next(c for c in calls if c.url.path == "/chip/sync")
    assert sync.headers["Authorization"] == "Bearer old+"
    assert json.loads(path.read_text()) == {"identity": "old+", "chip": "c1"}


async def test_rejected_token_is_refreshed_and_retried(setup):
    attempts = iter([(403, {"result": "unauthorized"}), (200, SYNC)])
    server, calls, _ = setup(routes(**{"GET /chip/sync": lambda _: next(attempts)}), token="old")
    error, body = await call(server, "get_account")

    assert not error and body["loans"]
    syncs = [c.headers["Authorization"] for c in calls if c.url.path == "/chip/sync"]
    assert syncs == ["Bearer old+", "Bearer old++"]


async def test_lost_link_asks_to_reconnect(setup):
    # Libby answers a refresh it can't honour with a fresh, unlinked identity instead of an error.
    lost = {"identity": "anon", "chip": "c2"}
    server, calls, path = setup(routes(**{"POST /chip": lost}), token="stale")
    error, body = await call(server, "get_account")

    assert error and "No Libby account is linked" in body
    assert not any(c.url.path == "/chip/sync" for c in calls)
    assert json.loads(path.read_text())["chip"] == "c2"


async def test_rejected_twice_asks_to_reconnect(setup):
    server, _, _ = setup(routes(**{"GET /chip/sync": (403, {"result": "unauthorized"})}), token="stale")
    error, body = await call(server, "get_account")
    assert error and "No Libby account is linked" in body


async def test_get_account_maps_loans_and_holds_to_libraries(setup):
    server, _, _ = setup(routes(), token="t")
    error, body = await call(server, "get_account")

    assert not error
    [loan] = body["loans"]
    assert (loan["title_id"], loan["library"], loan["expires"], loan["media_type"]) == (
        "10",
        "spl",
        "2026-10-15T00:00:00Z",
        "audiobook",
    )
    [hold] = body["holds"]
    assert (hold["library"], hold["position"], hold["estimated_wait_days"], hold["ready"]) == ("burnaby", 3, 12, False)


async def test_place_and_cancel_hold_use_the_chosen_card(setup):
    server, calls, _ = setup(routes(**{"POST /card/222/hold/42": {}, "DELETE /card/222/hold/42": {}}), token="t")

    assert not (await call(server, "place_hold", title_id="42", library="burnaby"))[0]
    assert not (await call(server, "cancel_hold", title_id="42", library="Burnaby"))[0]
    place = next(c for c in calls if c.method == "POST" and c.url.path == "/card/222/hold/42")
    assert json.loads(place.content) == {"days_to_suspend": 0, "email_address": ""}


async def test_write_tools_need_a_library_when_several_cards(setup):
    server, _, _ = setup(routes(), token="t")
    error, body = await call(server, "place_hold", title_id="42")
    assert error and "spl, burnaby" in body


async def test_borrow_sends_format_and_period(setup):
    server, calls, _ = setup(routes(**{"POST /card/111/loan/42": {}}), token="t")
    error, _ = await call(server, "borrow", title_id="42", library="spl", days=7)

    assert not error
    loan = next(c for c in calls if c.url.path == "/card/111/loan/42")
    assert json.loads(loan.content) == {"period": 7, "units": "days", "lucky_day": None, "title_format": "audiobook"}


async def test_borrow_defaults_to_the_cards_preferred_length(setup):
    server, calls, _ = setup(
        routes(**{"POST /card/111/loan/42": {}, "/v2/media/42": item("42", "Sapiens", type={"id": "ebook"})}),
        token="t",
    )
    error, _ = await call(server, "borrow", title_id="42", library="spl")

    assert not error
    loan = next(c for c in calls if c.url.path == "/card/111/loan/42")
    assert json.loads(loan.content)["period"] == 21


async def test_borrow_falls_back_without_a_card_preference(setup):
    server, calls, _ = setup(routes(**{"POST /card/222/loan/42": {}}), token="t")
    error, _ = await call(server, "borrow", title_id="42", library="burnaby")

    assert not error
    loan = next(c for c in calls if c.url.path == "/card/222/loan/42")
    assert json.loads(loan.content)["period"] == 14


async def test_cards_show_preferred_loan_days(setup):
    server, _, _ = setup(routes(), token="t")
    _, body = await call(server, "get_account")
    assert body["cards"][0]["loan_days"] == {"ebook": 21, "audiobook": 14}


async def test_libby_errors_are_reported(setup):
    failure = (400, {"result": "upstream_failure", "upstream": {"userExplanation": "This title is not available."}})
    server, _, _ = setup(routes(**{"POST /card/111/loan/42": failure}), token="t")

    error, body = await call(server, "borrow", title_id="42", library="spl")
    assert error and "This title is not available." in body


async def test_read_only_hides_write_tools(setup):
    server, _, _ = setup(routes(), read_only=True)
    async with Client(server) as client:
        names = {t.name for t in (await client.list_tools()).tools}
    assert {"connect_account", "get_account", "get_history"} <= names
    assert not names & {"place_hold", "cancel_hold", "borrow", "renew_loan", "return_loan"}


async def test_search_defaults_to_linked_card_libraries(setup):
    server, calls, _ = setup(
        routes(**{"/v2/libraries/spl/media": {"items": []}, "/v2/libraries/burnaby/media": {"items": []}}), token="t"
    )
    error, _ = await call(server, "search_titles", query="x")

    assert not error
    assert {c.url.path for c in calls if c.url.path.endswith("/media")} == {
        "/v2/libraries/spl/media",
        "/v2/libraries/burnaby/media",
    }


async def test_explicit_defaults_win_over_linked_cards(setup):
    server, calls, _ = setup(routes(**{"/v2/libraries/kcls/media": {"items": []}}), token="t", libraries=["kcls"])
    await call(server, "search_titles", query="x")
    assert not any(c.url.path == "/chip/sync" for c in calls)


def tagging(title_id: str, website: str, created: int, **extra: Any) -> dict:
    return {
        "titleId": title_id,
        "websiteId": website,
        "cardId": "111",
        "createTime": created,
        "titleFormat": "audiobook",
        "sortTitle": f"Sort {title_id}",
        "sortAuthor": "Author, Sort",
        "titleSubjects": [{"id": "36", "name": "History"}],
        "bisacCodes": [{"code": "POL062000", "heading": "Political Science / Geopolitics"}],
        **extra,
    }


BORROWED = [
    tagging("30", "83", 1_780_000_000_000),
    tagging("31", "100117", 1_790_000_000_000, titleFormat="book"),
    tagging("32", "83", 1_770_000_000_000),
]


def tag_routes(**overrides: Any) -> dict[str, Any]:
    tags = {
        "tags": [
            # The list endpoint previews only some taggings; the full tag has them all.
            {"name": "🧾", "uuid": "u1", "behaviors": {"borrowed": {}}, "totalTaggings": 3, "taggings": BORROWED[:1]},
            {
                "name": "Finished",
                "uuid": "u2",
                "behaviors": {},
                "totalTaggings": 1,
                "taggings": [tagging("30", "83", 1)],
            },
        ]
    }
    libraries = {"items": [{"websiteId": 83, "preferredKey": "spl"}, {"websiteId": 100117, "preferredKey": "burnaby"}]}
    return routes(
        **{
            "GET /tags": tags,
            "GET /tag/u1/🧾": {"tag": {"taggings": BORROWED}},
            "GET /chip/sync": {**SYNC, "loans": []},  # loans not in the tag show up in history too
            "/v2/media/bulk": [item("30", "Homo Deus", firstCreatorName="Yuval Noah Harari"), item("31", "Dune")],
            "/v2/libraries": libraries,
            **overrides,
        }
    )


async def test_get_history_lists_borrowed_titles_newest_first(setup):
    server, calls, _ = setup(tag_routes(), token="t")
    error, body = await call(server, "get_history", progress=False)

    assert not error
    assert body["total"] == 3
    items = body["items"]
    assert [(i["title_id"], i["library"], i["media_type"]) for i in items] == [
        ("31", "burnaby", "ebook"),
        ("30", "spl", "audiobook"),
        ("32", "spl", "audiobook"),
    ]
    assert items[1]["title"] == "Homo Deus" and items[1]["author"] == "Yuval Noah Harari"
    assert items[1]["tags"] == ["Finished"] and items[1]["first_borrowed"].startswith("2026-05-28")
    assert items[2]["title"] == "Sort 32"  # no longer in the catalog: falls back to the sort title
    assert items[1]["status"] == "returned" and items[1]["borrow_count"] == 1
    assert items[1]["categories"] == [{"code": "POL062000", "name": "Political Science / Geopolitics"}]
    full = next(c for c in calls if c.url.path.startswith("/tag/u1/"))
    assert full.url.raw_path == b"/tag/u1/%F0%9F%A7%BE" and full.headers["Authorization"] == "Bearer t+"


async def test_get_history_filters_by_library_and_limit(setup):
    server, _, _ = setup(tag_routes(), token="t")
    error, body = await call(server, "get_history", library="spl", limit=1)

    assert not error
    assert [i["title_id"] for i in body["items"]] == ["30"] and body["total"] == 3


async def test_get_history_without_borrowing_tag(setup):
    server, _, _ = setup(tag_routes(**{"GET /tags": {"tags": []}}), token="t")
    error, body = await call(server, "get_history")
    assert not error and body == {"items": [], "total": 0}


def progress_routes(**overrides: Any) -> dict[str, Any]:
    listened = {
        "timestamps": {"accessed": 1_791_094_899},
        "position": {"percentageOfBook": 0.3837, "timestamp": 1_791_094_873, "chapterIndex": 6},
        "statistics": {"accesses": 2, "readingTime": 1198},
    }
    unopened = {"timestamps": {"accessed": 0}, "position": None, "statistics": {"accesses": 1, "readingTime": 0}}
    prologue = {
        "timestamps": {"accessed": 1_762_141_240},
        "position": {"percentageOfBook": 0.035, "chapterIndex": 6, "chapterTitle": "Prologue"},
        "statistics": {"accesses": 2, "readingTime": 62},
    }
    return tag_routes(
        **{
            # Title 30 is a 12h33 audiobook; the catalog item carries its duration.
            "/v2/media/bulk": [
                item(
                    "30",
                    "Hong Kong",
                    firstCreatorName="Jan Morris",
                    formats=[{"duration": "12:33:20", "isbn": "97801"}],
                ),
                item("31", "Dune"),
            ],
            "GET /card/111/audiobook/data/30": listened,  # spl title, read through the user's spl card
            "GET /card/222/book/data/31": unopened,  # burnaby ebook: /book/ path, burnaby card
            "GET /card/222/book/data/33": prologue,
            "GET /card/111/audiobook/data/32": (404, {"result": "missing_stamp"}),
            **overrides,
        }
    )


async def test_get_history_adds_reading_statistics(setup):
    server, calls, _ = setup(progress_routes(), token="t")
    error, body = await call(server, "get_history")

    assert not error
    by_id = {i["title_id"]: i for i in body["items"]}
    hong_kong = by_id["30"]
    assert hong_kong["minutes_spent"] == 19  # 1198 s, rounded down like Libby
    assert (hong_kong["sessions"], hong_kong["marker_percent"], hong_kong["length_minutes"]) == (2, 38.4, 753)
    assert hong_kong["listened_percent"] == 2.7
    assert hong_kong["pace"] == 14.47  # marker far ahead of what was heard: skipped ahead
    assert hong_kong["marker_gap_percent"] == 35.7
    assert hong_kong["marker_chapter"] is None  # audiobook positions don't carry a real chapter
    assert hong_kong["isbns"] == ["97801"]
    assert hong_kong["marker_saved"].startswith("2026-10-04") and hong_kong["last_opened"].startswith("2026-10-04")
    dune = by_id["31"]
    assert (dune["minutes_spent"], dune["marker_percent"], dune["last_opened"], dune["pace"]) == (0, 0.0, None, None)
    assert by_id["32"]["marker_percent"] is None  # no reading record
    assert (dune["marker_chapter"], dune["marker_gap_percent"]) == (None, None)
    assert {c.url.path for c in calls if "/data/" in c.url.path} == {
        "/card/111/audiobook/data/30",
        "/card/222/book/data/31",
        "/card/111/audiobook/data/32",
    }


async def test_get_history_without_progress_skips_lookups(setup):
    server, calls, _ = setup(progress_routes(), token="t")
    error, body = await call(server, "get_history", progress=False)

    assert not error and all(i["marker_percent"] is None for i in body["items"])
    assert not any("/data/" in c.url.path for c in calls)


async def test_get_history_counts_borrows_and_status(setup):
    # Title 30: borrowed twice on the current spl card (logged), first on an old card (tag date only),
    # and on loan again now. Title 31 is on hold.
    log = {
        "page": 1,
        "pages": 1,
        "acts": [
            {"titleId": "30", "action": "borrow", "createTime": 1_785_000_000_000},
            {"titleId": "30", "action": "borrow", "createTime": 1_788_000_000_000},
        ],
    }
    loan = {**SYNC["loans"][0], "id": "30", "checkoutDate": "2026-10-22T16:28:20+00:00", "expireDate": "2026-11-12"}
    hold = {**SYNC["holds"][0], "id": "31", "holdListPosition": 1, "estimatedWaitDays": 3}
    server, _, _ = setup(
        tag_routes(
            **{
                "GET /chip/sync": {**SYNC, "loans": [loan], "holds": [hold]},
                "GET /chip/migrating/111/history": log,
                "GET /chip/migrating/222/history": (404, {"result": "unrecognized_route"}),
            }
        ),
        token="t",
    )
    error, body = await call(server, "get_history", progress=False)

    assert not error
    by_id = {i["title_id"]: i for i in body["items"]}
    assert by_id["30"]["borrow_count"] == 4  # tag date (old card) + two logged + current loan
    assert by_id["30"]["last_borrowed"].startswith("2026-10-22") and by_id["30"]["first_borrowed"].startswith(
        "2026-05-28"
    )
    assert (by_id["30"]["status"], by_id["30"]["due"]) == ("on_loan", "2026-11-12")
    assert (by_id["31"]["status"], by_id["31"]["hold_position"], by_id["31"]["hold_wait_days"]) == ("on_hold", 1, 3)
    assert body["items"][0]["title_id"] == "30"  # most recently borrowed first


async def test_get_history_ebook_chapter_title(setup):
    routes = progress_routes(
        **{"GET /tag/u1/🧾": {"tag": {"taggings": [tagging("33", "100117", 1_790_000_000_000, titleFormat="book")]}}}
    )
    server, _, _ = setup(routes, token="t")
    error, body = await call(server, "get_history")

    assert not error
    [ebook] = body["items"]
    assert (ebook["marker_percent"], ebook["marker_chapter"], ebook["marker_chapter_title"]) == (3.5, 6, "Prologue")
    assert ebook["marker_gap_percent"] is None  # no length for ebooks


def borrow_routes(**overrides: Any) -> dict[str, Any]:
    loan = {
        **SYNC["loans"][0],
        "id": "42",
        "websiteId": 83,
        "sortTitle": "Sapiens",
        "firstCreatorSortName": "Harari, Yuval Noah",
        "subjects": [{"id": 36, "name": "History"}],
        "checkoutDate": "2026-11-05T17:47:05Z",
    }
    return tag_routes(
        **{
            "POST /card/111/loan/42": {},
            "GET /chip/sync": {**SYNC, "loans": [loan]},
            "/v2/media/bulk": [item("42", "Sapiens", bisac=[{"code": "HIS037000", "description": "History / World"}])],
            "POST /tag/u1/🧾/tagging/42": {"result": "created"},
            **overrides,
        }
    )


async def test_borrow_adds_the_title_to_the_borrowing_tag(setup):
    server, calls, _ = setup(borrow_routes(), token="t")
    error, body = await call(server, "borrow", title_id="42", library="spl")

    assert not error and body == {"result": "Borrowed 42."}
    post = next(c for c in calls if c.method == "POST" and "/tagging/" in c.url.path)
    assert post.url.raw_path == b"/tag/u1/%F0%9F%A7%BE/tagging/42"
    tagging = json.loads(post.content)["tagging"]
    assert tagging["createTime"] == 1_793_900_825_000  # dated at checkout, not now
    assert (tagging["websiteId"], tagging["cardId"], tagging["titleFormat"]) == ("83", "111", "audiobook")
    assert tagging["sortAuthor"] == "Harari, Yuval Noah"
    assert tagging["titleSubjects"] == [{"id": "36", "name": "History"}]
    assert tagging["bisacCodes"] == [{"code": "HIS037000", "heading": "History / World"}]


async def test_borrow_leaves_an_already_tagged_title(setup):
    full = {"tag": {"taggings": [*BORROWED, tagging("42", "83", 1_700_000_000_000)]}}
    server, calls, _ = setup(borrow_routes(**{"GET /tag/u1/🧾": full}), token="t")
    error, _ = await call(server, "borrow", title_id="42", library="spl")

    assert not error
    assert not any("/tagging/" in c.url.path for c in calls)


async def test_borrow_stands_when_tagging_fails(setup):
    server, _, _ = setup(borrow_routes(**{"POST /tag/u1/🧾/tagging/42": (500, {"result": "boom"})}), token="t")
    error, body = await call(server, "borrow", title_id="42", library="spl")

    assert not error
    assert body["result"].startswith("Borrowed 42. It couldn't be added to Libby's borrowing history")


async def test_get_history_includes_untagged_loans(setup):
    # Title 42 was borrowed outside the Libby app, so it isn't in the borrowing tag.
    server, _, _ = setup(
        borrow_routes(**{"/v2/media/bulk": [item("42", "Sapiens", bisac=[{"code": "X1", "description": "Xs"}])]}),
        token="t",
    )
    error, body = await call(server, "get_history", progress=False)

    assert not error and body["total"] == 4
    first = body["items"][0]
    assert (first["title_id"], first["library"], first["status"]) == ("42", "spl", "on_loan")
    assert first["borrow_dates"] == ["2026-11-05T17:47:05+00:00"]
    assert first["categories"] == [{"code": "X1", "name": "Xs"}]  # from the catalog, as the loan has none


async def test_get_history_tag_added_during_a_loan_is_not_another_borrow(setup):
    # Title 30 borrowed on 22 Oct and tagged by hand on 5 Nov, while still on loan.
    loan = {**SYNC["loans"][0], "id": "30", "checkoutDate": "2026-10-22T23:09:56Z"}
    full = {"tag": {"taggings": [tagging("30", "83", 1_793_900_065_000)]}}
    server, _, _ = setup(tag_routes(**{"GET /chip/sync": {**SYNC, "loans": [loan]}, "GET /tag/u1/🧾": full}), token="t")
    error, body = await call(server, "get_history", progress=False)

    assert not error
    item30 = next(i for i in body["items"] if i["title_id"] == "30")
    assert item30["borrow_count"] == 1 and item30["borrow_dates"] == ["2026-10-22T23:09:56+00:00"]

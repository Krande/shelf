"""Two people saving the same item or note from the same starting point."""

import asyncio
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import text

from shelf.config import settings
from shelf.db import engine

from .helpers import get_me, login

Fields = dict[str, Any]

START: Fields = {"title": "T", "publisher": "P", "language": "L", "creators": ["A"]}


async def _item(client: AsyncClient) -> str:
    await login(client, "alice@example.com")
    slug = f"u-{(await get_me(client))['id'].replace('-', '')[:8]}"
    r = await client.post(
        f"/api/spaces/{slug}/items", json={"item_type": "document", "data": START}
    )
    assert r.status_code == 201, r.text
    return f"/api/items/{r.json()['id']}"


async def _save(
    client: AsyncClient,
    path: str,
    change: Fields,
    item_type: str = "document",
    *,
    start: Fields = START,
) -> Response:
    """Save as the form does: everything it holds, and what it opened with."""
    return await client.patch(
        path,
        json={
            "item_type": item_type,
            "data": _edit(start, change),
            "base": {"item_type": "document", "data": start},
        },
    )


async def _note(client: AsyncClient, item: str) -> str:
    r = await client.post(f"{item}/notes", json={"content_html": "<p>a</p>"})
    assert r.status_code == 201, r.text
    return f"/api/notes/{r.json()['id']}"


async def _token(client: AsyncClient) -> dict[str, str]:
    r = await client.post("/api/me/tokens", json={"name": "t", "scopes": ["search", "upload"]})
    return {"Authorization": f"Bearer {r.json()['plaintext']}"}


async def _together(
    client: AsyncClient, table: str, *saves: Any, meanwhile: str | None = None
) -> list[Response]:
    """Run the saves so that all have read the row before one can write it.

    `meanwhile` is a statement of the transaction they all wait for.
    """
    async with engine.connect() as conn:
        await conn.execute(text(f"SELECT 1 FROM {table} FOR UPDATE"))
        tasks = [asyncio.create_task(s) for s in saves]
        async with engine.connect() as watch:
            watch = await watch.execution_options(isolation_level="AUTOCOMMIT")
            async with asyncio.timeout(10):
                while len(saves) > await watch.scalar(  # noqa: ASYNC110
                    text(
                        "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type"
                        " = 'Lock' AND datname = current_database()"
                    )
                ):
                    await asyncio.sleep(0.01)
        if meanwhile is not None:
            await conn.execute(text(meanwhile))
        await conn.commit()
    return await asyncio.gather(*tasks)


# What the other person does while the form is open: a change to the
# metadata, or one of the steps in _meanwhile. None removes a field.
Step = Fields | str


def _edit(data: Fields, change: Fields) -> Fields:
    return {k: v for k, v in (data | change).items() if v is not None}


@pytest.mark.parametrize(
    ("others", "mine", "clash"),
    [
        pytest.param([], {"title": "T2"}, [], id="nobody else"),
        pytest.param([{"publisher": "Q"}], {"title": "T2"}, [], id="other field"),
        pytest.param([{"doi": "d"}], {"title": "T2"}, [], id="other field added"),
        pytest.param([{"publisher": None}], {"title": "T2"}, [], id="other field removed"),
        pytest.param([{"title": "T2"}], {"publisher": None}, [], id="removal beside a change"),
        pytest.param([{"title": "T2"}], {}, [], id="nothing changed in the later save"),
        pytest.param(
            [{"publisher": "Q"}, {"language": "M"}], {"title": "T2"}, [], id="three people"
        ),
        pytest.param([{"title": "X"}, {"title": "T"}], {"title": "T2"}, [], id="there and back"),
        pytest.param([{"title": "T2"}], {"title": "T2"}, [], id="same value twice"),
        pytest.param([{"publisher": None}], {"publisher": None}, [], id="same removal twice"),
        pytest.param(["token merge"], {"title": "T2"}, [], id="token merge of another field"),
        pytest.param(["mine"], {"title": "T2"}, [], id="sent again after a lost answer"),
        pytest.param(["tags"], {"title": "T2"}, [], id="tags set"),
        pytest.param(["trash"], {"title": "T2"}, [], id="trashed and restored"),
        pytest.param([{"title": "X"}], {"title": "T2"}, ["title"], id="same field"),
        pytest.param(
            [{"title": "X", "publisher": "Q"}], {"title": "T2"}, ["title"], id="same and another"
        ),
        pytest.param(
            [{"publisher": None}], {"publisher": "Q"}, ["publisher"], id="change of a removed field"
        ),
        pytest.param(
            [{"publisher": "Q"}],
            {"publisher": None},
            ["publisher"],
            id="removal of a changed field",
        ),
        pytest.param(
            [{"creators": ["A", "B"]}], {"creators": ["A", "C"]}, ["creators"], id="same list"
        ),
        pytest.param([{"doi": "d"}], {"doi": "e"}, ["doi"], id="same new field"),
    ],
)
async def test_edits_from_the_same_start(
    client: AsyncClient, others: list[Step], mine: Fields, clash: list[str]
) -> None:
    path = await _item(client)
    expected = START
    for step in others:
        expected = await _meanwhile(client, path, expected, mine if step == "mine" else step)
    r = await _save(client, path, mine)
    saved = (await client.get(path)).json()["data"]
    if clash:
        assert r.status_code == 409, r.text
        assert r.json()["fields"] == clash
        assert r.json()["current"] == {"item_type": "document", "data": expected}
        assert saved == expected
    else:
        assert r.status_code == 200, r.text
        assert saved == r.json()["data"] == _edit(expected, mine)


async def _meanwhile(client: AsyncClient, path: str, now: Fields, step: Step) -> Fields:
    """Do the step on an item holding `now`; what it holds afterwards."""
    if isinstance(step, dict):
        r = await _save(client, path, step, start=now)
        now = _edit(now, step)
    elif step == "token merge":
        r = await client.patch(
            path.replace("/api/", "/api/v1/"),
            headers=await _token(client),
            json={"data": {"doi": "d"}, "merge": True},
        )
        now = now | {"doi": "d"}
    elif step == "tags":
        space = (await client.get("/api/me/spaces")).json()[0]["slug"]
        tag = await client.post(f"/api/spaces/{space}/tags", json={"name": "tag"})
        r = await client.put(f"{path}/tags", json={"tag_ids": [tag.json()["id"]]})
    else:
        assert step == "trash"
        assert (await client.delete(path)).status_code == 204
        r = await client.post(f"{path}/restore")
    assert r.status_code == 200, r.text
    return now


async def test_the_type_is_guarded_like_a_field(client: AsyncClient) -> None:
    path = await _item(client)
    # Beside a change of the metadata, both stand.
    await _save(client, path, {"title": "T2"})
    r = await _save(client, path, {}, item_type="report")
    assert (r.json()["item_type"], r.json()["data"]["title"]) == ("report", "T2")
    r = await _save(client, path, {"title": "T3", "publisher": "Q"}, item_type="book")
    assert r.status_code == 409
    assert r.json()["fields"] == ["item_type", "title"]
    now = (await client.get(path)).json()
    assert (now["item_type"], now["data"]) == ("report", START | {"title": "T2"})


async def test_an_absent_field_is_not_a_null_one(client: AsyncClient) -> None:
    path = await _item(client)
    r = await client.patch(path, json={"data": START | {"doi": None, "": 1}})
    assert r.status_code == 200
    r = await _save(client, path, {"doi": "d"})
    assert (r.status_code, r.json()["fields"]) == (409, ["doi"])
    r = await _save(client, path, {"title": "T2"})
    assert r.json()["data"] == START | {"title": "T2", "doi": None, "": 1}


async def test_requests_without_a_base_replace_as_ever(client: AsyncClient) -> None:
    """Clients that don't know about `base` write the whole, whatever was
    saved since they read it, and get the same answer."""
    path = await _item(client)
    v1, headers = path.replace("/api/", "/api/v1/"), await _token(client)
    keys = (await client.get(path)).json().keys()
    v1_keys = (await client.get(v1, headers=headers)).json().keys()

    await _save(client, path, {"title": "T2"})
    r = await client.patch(path, json={"data": START | {"publisher": "Q"}})
    assert (r.status_code, r.json().keys()) == (200, keys)
    assert r.json()["data"] == START | {"publisher": "Q"}

    r = await client.patch(v1, headers=headers, json={"data": {"title": "only"}})
    assert (r.status_code, r.json().keys()) == (200, v1_keys)
    r = await client.patch(path, json={"item_type": "report"})
    assert r.status_code == 200
    now = (await client.get(path)).json()
    assert (now["item_type"], now["data"]) == ("report", {"title": "only"})

    note = await _note(client, path)
    before = (await client.get(f"{path}/notes")).json()[0]
    await client.put(note, json={"content_html": "<p>b</p>", "base_html": "<p>a</p>"})
    r = await client.put(note, json={"content_html": "<p>c</p>"})
    assert (r.status_code, r.json().keys()) == (200, before.keys())
    assert (await client.get(f"{path}/notes")).json()[0]["content_html"] == "<p>c</p>"


async def test_simultaneous_saves(client: AsyncClient) -> None:
    path = await _item(client)
    rs = await _together(
        client,
        "items",
        _save(client, path, {"title": "T2"}),
        _save(client, path, {"publisher": "Q"}),
    )
    assert [r.status_code for r in rs] == [200, 200]
    now = (await client.get(path)).json()["data"]
    assert now == START | {"title": "T2", "publisher": "Q"}


async def test_simultaneous_merges_by_token(client: AsyncClient) -> None:
    path = await _item(client)
    headers = await _token(client)
    v1 = path.replace("/api/", "/api/v1/")
    rs = await _together(
        client,
        "items",
        *(
            client.patch(v1, headers=headers, json={"data": d, "merge": True})
            for d in ({"title": "T2"}, {"publisher": "Q"})
        ),
    )
    assert [r.status_code for r in rs] == [200, 200]
    now = (await client.get(path)).json()["data"]
    assert now == START | {"title": "T2", "publisher": "Q"}


async def test_a_note_changed_meanwhile_is_not_replaced(client: AsyncClient) -> None:
    path = await _item(client)
    note = await _note(client, path)

    def save(new: str, base: str = "<p>a</p>") -> Any:
        return client.put(note, json={"content_html": new, "base_html": base})

    rs = await _together(client, "notes", save("<p>b</p>"), save("<p>c</p>"))
    assert sorted(r.status_code for r in rs) == [200, 409]
    kept, refused = sorted(rs, key=lambda r: r.status_code)
    saved = kept.json()["content_html"]
    assert refused.json()["content_html"] == saved
    # The same save again, after a lost answer.
    assert (await save(saved)).status_code == 200
    # Sharing changes updated_at, but not the text.
    await client.patch(f"{note}/visibility", json={"visibility": "private"})
    assert (await save("<p>d</p>", saved)).status_code == 200


@pytest.mark.parametrize("base", [{}, {"base_html": "<p>a</p>"}], ids=["no base", "base"])
@pytest.mark.parametrize("who", ["bob", "alice"])
async def test_a_note_made_private_while_a_save_waits(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, who: str, base: Fields
) -> None:
    """An editor's save that began on a shared note neither shows nor
    replaces the private one it finds; the author's own goes on."""
    await login(client, "bob@example.com")
    # Creating a space takes an admin.
    monkeypatch.setattr(settings, "admin_emails", ["alice@example.com"])
    await login(client, "alice@example.com")
    r = await client.post("/api/spaces", json={"name": "Shared", "slug": "shared"})
    assert r.status_code == 201, r.text
    r = await client.post(
        "/api/spaces/shared/members", json={"email": "bob@example.com", "role": "editor"}
    )
    assert r.status_code == 201, r.text
    r = await client.post("/api/spaces/shared/items", json={"item_type": "document", "data": START})
    item = f"/api/items/{r.json()['id']}"
    note = await _note(client, item)

    await login(client, f"{who}@example.com")
    [r] = await _together(
        client,
        "notes",
        client.put(note, json={"content_html": "<p>new</p>"} | base),
        meanwhile="UPDATE notes SET visibility = 'private', content_html = '<p>secret</p>'",
    )
    await login(client, "alice@example.com")
    [stored] = (await client.get(f"{item}/notes")).json()
    assert stored["visibility"] == "private"
    if who == "bob":
        assert (r.status_code, r.json()) == (404, {"detail": "Note not found"})
        assert stored["content_html"] == "<p>secret</p>"
    elif base:
        assert (r.status_code, r.json()["content_html"]) == (409, "<p>secret</p>")
        assert stored["content_html"] == "<p>secret</p>"
    else:
        assert r.status_code == 200
        assert stored["content_html"] == "<p>new</p>"

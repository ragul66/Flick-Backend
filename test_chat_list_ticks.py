"""
Chat list ticks, like WhatsApp: when my message is a chat's last line, its ticks show in front of
the preview (one tick → two ticks → read). Delta sync sends each row as it was stored at its last
change, so delivery and reading must record a change for the sender, or the list stays at one tick.
"""

import json
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, or_

from auth import create_access_token
from database import async_session_factory, init_db
from models import ConversationChangeLog, Message, User, UserSyncSequence

ALICE = "+919510000001"
BOB = "+919510000002"


@pytest.fixture(scope="module")
def client():
    from main import app
    with TestClient(app) as c:
        yield c


def _reset(client, bob_prefs=None):
    async def run():
        await init_db()
        async with async_session_factory() as db:
            ids = [ALICE, BOB]
            await db.execute(delete(Message).where(or_(Message.sender_id.in_(ids), Message.receiver_id.in_(ids))))
            await db.execute(delete(ConversationChangeLog).where(ConversationChangeLog.user_id.in_(ids)))
            await db.execute(delete(UserSyncSequence).where(UserSyncSequence.user_id.in_(ids)))
            await db.merge(User(id=ALICE, phone_number=ALICE, username="Alice", preferences=None))
            await db.merge(User(id=BOB, phone_number=BOB, username="Bob", preferences=json.dumps(bob_prefs) if bob_prefs else None))
            await db.commit()
    client.portal.call(run)


def _token(client, phone):
    async def tv():
        async with async_session_factory() as db:
            return (await db.get(User, phone)).token_version or 0
    return create_access_token(phone, phone, client.portal.call(tv))


def _h(token):
    return {"Authorization": f"Bearer {token}"}


def _sync(client, token, cursor=None):
    params = {"cursor": cursor} if cursor else {}
    res = client.get("/api/sync/conversations", headers=_h(token), params=params)
    assert res.status_code == 200, res.text
    return res.json()


def _row(page, peer):
    return next((r for r in page["created"] + page["updated"] if r["id"] == peer), None)


def _send(client, token, text="See you at 7"):
    return client.post("/api/messages/send", headers=_h(token), json={"receiver_id": BOB, "content": text}).json()["message_id"]


def _bob_reads(client, b):
    with client.websocket_connect(f"/ws/{BOB}?token={b}") as wb:
        wb.send_text(json.dumps({"type": "mark_read", "data": {"sender_id": ALICE}}))
        wb.send_text(json.dumps({"type": "ping"}))
        for _ in range(30):
            if json.loads(wb.receive_text()).get("type") == "pong":
                break


def test_my_last_message_shows_its_ticks_and_each_change_reaches_a_delta_sync(client):
    _reset(client)
    a, b = _token(client, ALICE), _token(client, BOB)
    start = _sync(client, a)

    # Bob's app is closed: one tick
    mid = _send(client, a)
    page = _sync(client, a, start["cursor"])
    row = _row(page, BOB)
    assert row["last_from_me"] is True
    assert row["last_status"] == "sent"
    assert row["last_message_id"] == mid

    # Bob's list: the last line is Alice's, so no ticks there
    bob_row = _row(_sync(client, b), ALICE)
    assert bob_row["last_from_me"] is False and bob_row["last_status"] is None

    # The push reached Bob's phone: Alice's next delta sync brings two ticks
    client.post("/api/messages/delivered", headers=_h(b), json={"message_ids": [mid]})
    page2 = _sync(client, a, page["cursor"])
    assert _row(page2, BOB)["last_status"] == "delivered"

    # Bob opens the chat: read
    _bob_reads(client, b)
    page3 = _sync(client, a, page2["cursor"])
    assert _row(page3, BOB)["last_status"] == "read"


def test_messages_waiting_for_an_offline_phone_get_two_ticks_when_it_connects(client):
    _reset(client)
    a, b = _token(client, ALICE), _token(client, BOB)
    _send(client, a)
    page = _sync(client, a)
    assert _row(page, BOB)["last_status"] == "sent"

    # Bob opens the app: the waiting message goes out over the socket
    with client.websocket_connect(f"/ws/{BOB}?token={b}") as wb:
        for _ in range(30):
            if json.loads(wb.receive_text()).get("type") == "chat_message":
                break
    # The rest of the hand-over (marking it delivered) runs in the background: wait for it
    row = None
    for _ in range(50):
        row = _row(_sync(client, a, page["cursor"]), BOB)
        if row:
            break
        time.sleep(0.1)
    assert row and row["last_status"] == "delivered"


def test_read_while_read_receipts_are_off_stays_two_ticks_in_the_list(client):
    # Like inside the chat: no read ticks when receipts are off (for either person)
    _reset(client, bob_prefs={"read_receipts": False})
    a, b = _token(client, ALICE), _token(client, BOB)
    _send(client, a)
    _bob_reads(client, b)
    row = _row(_sync(client, a), BOB)
    assert row["last_from_me"] is True
    assert row["last_status"] == "delivered"

"""Coverage tests for gmail_tools.py: credential resolution and the happy/error paths of every Gmail tool."""

import base64
import email
import sys
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools import gmail_tools as gt

MOD = "src.services.agents.internal_tools.gmail_tools"


class FakeHttpError(Exception):
    """Stand-in for googleapiclient.errors.HttpError (other test modules replace the real one with a MagicMock)."""

    def __init__(self, reason="quota exceeded"):
        super().__init__(reason)
        self.reason = reason


@pytest.fixture(autouse=True)
def _real_http_error(monkeypatch):
    monkeypatch.setattr(gt, "HttpError", FakeHttpError)


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode()


def _decode_raw(message: dict):
    return email.message_from_bytes(base64.urlsafe_b64decode(message["raw"]))


def _headers(**kw):
    return [{"name": k.replace("_", "-"), "value": v} for k, v in kw.items()]


@pytest.fixture
def service():
    svc = MagicMock()
    with (
        patch(f"{MOD}._get_gmail_service", new_callable=AsyncMock, return_value=svc),
        patch(f"{MOD}._get_typesafe_client", new_callable=AsyncMock, return_value=None),
    ):
        yield svc


def _messages(svc):
    return svc.users.return_value.messages.return_value


def _drafts(svc):
    return svc.users.return_value.drafts.return_value


CTX = SimpleNamespace(agent_id="agent-1")


# ---------------------------------------------------------------------------
# _get_typesafe_client
# ---------------------------------------------------------------------------


class TestGetTypesafeClient:
    async def test_none_context(self):
        assert await gt._get_typesafe_client(None) is None

    async def test_no_credentials(self):
        with patch(
            "src.services.agents.credential_resolver.CredentialResolver.get_typesafe_credentials",
            new_callable=AsyncMock,
            return_value=None,
        ):
            assert await gt._get_typesafe_client(SimpleNamespace(db_session=None)) is None

    async def test_builds_client(self):
        creds = {"api_key": "k"}
        with (
            patch(
                "src.services.agents.credential_resolver.CredentialResolver.get_typesafe_credentials",
                new_callable=AsyncMock,
                return_value=creds,
            ),
            patch("src.core.typesafe_client.make_typesafe_client", return_value="CLIENT") as mk,
        ):
            assert await gt._get_typesafe_client(SimpleNamespace(db_session=None)) == "CLIENT"
        mk.assert_called_once_with(creds)

    async def test_error_returns_none(self):
        with patch(
            "src.services.agents.credential_resolver.CredentialResolver.get_typesafe_credentials",
            new_callable=AsyncMock,
            side_effect=RuntimeError("boom"),
        ):
            assert await gt._get_typesafe_client(SimpleNamespace(db_session=None)) is None


# ---------------------------------------------------------------------------
# _get_gmail_service
# ---------------------------------------------------------------------------


def _result(first=None, one=None):
    res = MagicMock()
    res.scalars.return_value.first.return_value = first
    res.scalar_one_or_none.return_value = one
    return res


def _oauth_app(**kw):
    base = {
        "id": 7,
        "client_id": "cid",
        "client_secret": "csecret",
        "redirect_uri": "https://cb",
        "access_token": None,
        "refresh_token": None,
    }
    base.update(kw)
    return SimpleNamespace(**base)


def _user_token(**kw):
    base = {"access_token": None, "refresh_token": None, "token_expires_at": None}
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.fixture
def svc_env(monkeypatch):
    """Patch everything _get_gmail_service touches; returns a namespace of handles."""
    db = MagicMock()
    db.execute = AsyncMock()
    db.commit = AsyncMock()
    ctx = SimpleNamespace(db_session=db, agent_id=uuid.uuid4(), tenant_id=uuid.uuid4())

    creds_cls = MagicMock(name="Credentials")
    build = MagicMock(name="build", return_value="SERVICE")
    monkeypatch.setitem(sys.modules, "google.oauth2.credentials", SimpleNamespace(Credentials=creds_cls))
    monkeypatch.setitem(sys.modules, "googleapiclient.discovery", SimpleNamespace(build=build))
    monkeypatch.setattr("src.services.agents.security.decrypt_value", lambda v: v.removeprefix("enc:"))
    monkeypatch.setattr("src.services.agents.security.encrypt_value", lambda v: f"enc:{v}")

    personal = AsyncMock(return_value=None)
    monkeypatch.setattr(
        "src.services.agents.credential_resolver.CredentialResolver.get_personal_token_record",
        personal,
    )

    def setup(agent_tool, oauth_app=None, user_token=None):
        db.execute.side_effect = [_result(first=agent_tool), _result(one=oauth_app)]
        personal.return_value = user_token

    return SimpleNamespace(ctx=ctx, db=db, creds_cls=creds_cls, build=build, setup=setup)


TOOL = SimpleNamespace(oauth_app_id=7)


class TestGetGmailService:
    async def test_no_agent_tool(self, svc_env):
        svc_env.setup(None)
        with pytest.raises(ValueError, match="Gmail not configured"):
            await gt._get_gmail_service(svc_env.ctx)

    async def test_agent_tool_without_oauth_app(self, svc_env):
        svc_env.setup(SimpleNamespace(oauth_app_id=None))
        with pytest.raises(ValueError, match="Gmail not configured"):
            await gt._get_gmail_service(svc_env.ctx)

    async def test_oauth_app_missing(self, svc_env):
        svc_env.setup(TOOL, None)
        with pytest.raises(ValueError, match="not found or inactive"):
            await gt._get_gmail_service(svc_env.ctx)

    async def test_no_token_anywhere(self, svc_env):
        svc_env.setup(TOOL, _oauth_app())
        with pytest.raises(ValueError, match="No Gmail access token"):
            await gt._get_gmail_service(svc_env.ctx)
        svc_env.build.assert_not_called()

    async def test_user_token_json(self, svc_env):
        token = _user_token(access_token='{"access_token": "ua", "refresh_token": "ur"}')
        svc_env.setup(TOOL, _oauth_app(), token)

        assert await gt._get_gmail_service(svc_env.ctx) == "SERVICE"

        kwargs = svc_env.creds_cls.call_args.kwargs
        assert kwargs["token"] == "ua"
        assert kwargs["refresh_token"] == "ur"
        assert kwargs["client_id"] == "cid"
        assert kwargs["client_secret"] == "csecret"
        svc_env.build.assert_called_once_with("gmail", "v1", credentials=svc_env.creds_cls.return_value)

    async def test_user_token_broken_json_falls_back_to_raw(self, svc_env):
        token = _user_token(access_token="{not-json", refresh_token="enc:ur")
        svc_env.setup(TOOL, _oauth_app(client_secret=None), token)

        await gt._get_gmail_service(svc_env.ctx)

        kwargs = svc_env.creds_cls.call_args.kwargs
        assert kwargs["token"] == "{not-json"
        assert kwargs["refresh_token"] == "ur"
        assert kwargs["client_secret"] is None

    async def test_user_token_broken_json_without_refresh(self, svc_env):
        svc_env.setup(TOOL, _oauth_app(), _user_token(access_token="{not-json"))
        await gt._get_gmail_service(svc_env.ctx)
        assert svc_env.creds_cls.call_args.kwargs["refresh_token"] is None

    async def test_user_token_plain_not_expired(self, svc_env):
        token = _user_token(
            access_token="enc:ua",
            refresh_token="enc:ur",
            token_expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
        svc_env.setup(TOOL, _oauth_app(), token)

        await gt._get_gmail_service(svc_env.ctx)

        kwargs = svc_env.creds_cls.call_args.kwargs
        assert (kwargs["token"], kwargs["refresh_token"]) == ("ua", "ur")
        svc_env.db.commit.assert_not_awaited()

    async def test_expired_user_token_is_refreshed(self, svc_env):
        # Naive datetime in the past exercises the tz-normalisation branch.
        token = _user_token(
            access_token="enc:old",
            refresh_token="enc:ur",
            token_expires_at=datetime(2020, 1, 1),
        )
        svc_env.setup(TOOL, _oauth_app(), token)
        oauth = MagicMock()
        oauth.refresh_access_token = AsyncMock(
            return_value={"access_token": "fresh", "refresh_token": "newr", "expires_in": 3600}
        )

        with patch("src.services.oauth.gmail_oauth.GmailOAuth", return_value=oauth) as oauth_cls:
            await gt._get_gmail_service(svc_env.ctx)

        oauth_cls.assert_called_once_with(client_id="cid", client_secret="csecret", redirect_uri="https://cb")
        oauth.refresh_access_token.assert_awaited_once_with("ur")
        assert token.access_token == "enc:fresh"
        assert token.refresh_token == "enc:newr"
        assert token.token_expires_at > datetime.now(UTC)
        svc_env.db.commit.assert_awaited_once()
        assert svc_env.creds_cls.call_args.kwargs["token"] == "fresh"

    async def test_refresh_without_optional_fields(self, svc_env):
        expires = datetime(2020, 1, 1, tzinfo=UTC)
        token = _user_token(access_token="enc:old", refresh_token="enc:ur", token_expires_at=expires)
        svc_env.setup(TOOL, _oauth_app(client_secret=None), token)
        oauth = MagicMock()
        oauth.refresh_access_token = AsyncMock(return_value={"access_token": "fresh"})

        with patch("src.services.oauth.gmail_oauth.GmailOAuth", return_value=oauth) as oauth_cls:
            await gt._get_gmail_service(svc_env.ctx)

        assert oauth_cls.call_args.kwargs["client_secret"] is None
        assert token.refresh_token == "enc:ur"
        assert token.token_expires_at == expires

    async def test_refresh_failure_raises(self, svc_env):
        token = _user_token(access_token="enc:old", refresh_token="enc:ur", token_expires_at=datetime(2020, 1, 1))
        svc_env.setup(TOOL, _oauth_app(), token)
        oauth = MagicMock()
        oauth.refresh_access_token = AsyncMock(side_effect=RuntimeError("invalid_grant"))

        with (
            patch("src.services.oauth.gmail_oauth.GmailOAuth", return_value=oauth),
            pytest.raises(ValueError, match="refresh failed"),
        ):
            await gt._get_gmail_service(svc_env.ctx)
        svc_env.build.assert_not_called()

    async def test_app_token_json(self, svc_env):
        svc_env.setup(TOOL, _oauth_app(access_token='{"access_token": "aa", "refresh_token": "ar"}'))
        await gt._get_gmail_service(svc_env.ctx)
        kwargs = svc_env.creds_cls.call_args.kwargs
        assert (kwargs["token"], kwargs["refresh_token"]) == ("aa", "ar")

    async def test_app_token_broken_json(self, svc_env):
        svc_env.setup(TOOL, _oauth_app(access_token="{oops", refresh_token="enc:ar"))
        await gt._get_gmail_service(svc_env.ctx)
        kwargs = svc_env.creds_cls.call_args.kwargs
        assert (kwargs["token"], kwargs["refresh_token"]) == ("{oops", "ar")

    async def test_app_token_broken_json_without_refresh(self, svc_env):
        svc_env.setup(TOOL, _oauth_app(access_token="{oops"))
        await gt._get_gmail_service(svc_env.ctx)
        assert svc_env.creds_cls.call_args.kwargs["refresh_token"] is None

    async def test_app_token_plain(self, svc_env):
        svc_env.setup(TOOL, _oauth_app(access_token="enc:aa", refresh_token="enc:ar"))
        await gt._get_gmail_service(svc_env.ctx)
        kwargs = svc_env.creds_cls.call_args.kwargs
        assert (kwargs["token"], kwargs["refresh_token"]) == ("aa", "ar")


# ---------------------------------------------------------------------------
# Error handling shared by every tool
# ---------------------------------------------------------------------------

TOOL_CALLS = [
    (gt.internal_gmail_list_emails, {}),
    (gt.internal_gmail_search_emails, {"query": "is:unread"}),
    (gt.internal_gmail_get_email, {"message_id": "m1"}),
    (gt.internal_gmail_delete_email, {"message_id": "m1"}),
    (gt.internal_gmail_bulk_delete, {"query": "in:spam"}),
    (gt.internal_gmail_get_labels, {}),
    (gt.internal_gmail_empty_trash, {}),
    (gt.internal_gmail_empty_spam, {}),
    (gt.internal_gmail_send_email, {"to": "a@b.c", "subject": "s", "body": "b"}),
    (gt.internal_gmail_reply, {"message_id": "m1", "body": "b"}),
    (gt.internal_gmail_forward, {"message_id": "m1", "to": "a@b.c"}),
    (gt.internal_gmail_create_draft, {"to": "a@b.c", "subject": "s", "body": "b"}),
    (gt.internal_gmail_list_drafts, {}),
    (gt.internal_gmail_send_draft, {"draft_id": "d1"}),
    (gt.internal_gmail_delete_draft, {"draft_id": "d1"}),
]
TOOL_IDS = [fn.__name__ for fn, _ in TOOL_CALLS]


class TestErrorHandling:
    @pytest.mark.parametrize(("fn", "kwargs"), TOOL_CALLS, ids=TOOL_IDS)
    async def test_http_error_is_reported(self, fn, kwargs):
        with patch(f"{MOD}._get_gmail_service", new_callable=AsyncMock, side_effect=FakeHttpError("rate limited")):
            result = await fn(runtime_context=CTX, **kwargs)
        assert result == {"success": False, "error": "Gmail API error: rate limited"}

    @pytest.mark.parametrize(("fn", "kwargs"), TOOL_CALLS, ids=TOOL_IDS)
    async def test_generic_error_is_reported(self, fn, kwargs):
        with patch(f"{MOD}._get_gmail_service", new_callable=AsyncMock, side_effect=ValueError("not connected")):
            result = await fn(runtime_context=CTX, **kwargs)
        assert result == {"success": False, "error": "not connected"}


# ---------------------------------------------------------------------------
# list / get / delete
# ---------------------------------------------------------------------------


class TestListEmails:
    async def test_lists_with_all_filters(self, service):
        msgs = _messages(service)
        msgs.list.return_value.execute.return_value = {
            "messages": [{"id": "m1"}, {"id": "bad"}],
            "nextPageToken": "next",
            "resultSizeEstimate": 42,
        }
        msgs.get.return_value.execute.side_effect = [
            {
                "id": "m1",
                "threadId": "t1",
                "snippet": "hi",
                "labelIds": ["INBOX"],
                "sizeEstimate": 10,
                "payload": {"headers": _headers(From="a@x.com", To="me@x.com", Subject="Hello", Date="today")},
            },
            FakeHttpError("gone"),
        ]

        result = await gt.internal_gmail_list_emails(
            query="is:unread",
            label_ids=["INBOX"],
            max_results=9999,
            page_token="p1",
            include_spam_trash=True,
            runtime_context=CTX,
        )

        msgs.list.assert_called_once_with(
            userId="me", maxResults=500, includeSpamTrash=True, q="is:unread", labelIds=["INBOX"], pageToken="p1"
        )
        assert result["success"] is True
        assert result["count"] == 1
        assert result["emails"] == [
            {
                "id": "m1",
                "thread_id": "t1",
                "snippet": "hi",
                "from": "a@x.com",
                "to": "me@x.com",
                "subject": "Hello",
                "date": "today",
                "labels": ["INBOX"],
                "size_estimate": 10,
            }
        ]
        assert result["total_estimate"] == 42
        assert result["next_page_token"] == "next"
        assert result["has_more"] is True
        assert result["triage"]["applied"] is False

    async def test_empty_listing(self, service):
        _messages(service).list.return_value.execute.return_value = {}
        result = await gt.internal_gmail_search_emails(query="nothing", runtime_context=CTX)
        assert result["emails"] == []
        assert result["has_more"] is False
        assert _messages(service).list.call_args.kwargs["q"] == "nothing"


class TestGetEmail:
    async def test_multipart_plain_text(self, service):
        _messages(service).get.return_value.execute.return_value = {
            "id": "m1",
            "threadId": "t1",
            "labelIds": ["INBOX"],
            "snippet": "snip",
            "payload": {
                "headers": _headers(From="a@x.com", To="b@x.com", Cc="c@x.com", Subject="S", Date="D"),
                "parts": [
                    {"mimeType": "text/html", "body": {"data": _b64("<p>html</p>")}},
                    {"mimeType": "text/plain", "body": {}},
                    {"mimeType": "text/plain", "body": {"data": _b64("plain body")}},
                ],
            },
        }

        result = await gt.internal_gmail_get_email("m1", format="full", runtime_context=CTX)

        _messages(service).get.assert_called_once_with(userId="me", id="m1", format="full")
        assert result["success"] is True
        assert result["email"]["body"] == "plain body"
        assert result["email"]["cc"] == "c@x.com"
        assert result["email"]["thread_id"] == "t1"

    async def test_single_part_body(self, service):
        _messages(service).get.return_value.execute.return_value = {
            "id": "m2",
            "payload": {"headers": [], "body": {"data": _b64("simple")}},
        }
        result = await gt.internal_gmail_get_email("m2", runtime_context=CTX)
        assert result["email"]["body"] == "simple"
        assert result["email"]["subject"] == "(No Subject)"

    async def test_no_body(self, service):
        _messages(service).get.return_value.execute.return_value = {"id": "m3"}
        result = await gt.internal_gmail_get_email("m3", runtime_context=CTX)
        assert result["email"]["body"] == ""


class TestDeleteEmail:
    async def test_trash(self, service):
        result = await gt.internal_gmail_delete_email("m1", runtime_context=CTX)
        _messages(service).trash.assert_called_once_with(userId="me", id="m1")
        _messages(service).delete.assert_not_called()
        assert result == {"success": True, "message": "Email moved to trash", "message_id": "m1", "permanent": False}

    async def test_permanent(self, service):
        result = await gt.internal_gmail_delete_email("m1", permanent=True, runtime_context=CTX)
        _messages(service).delete.assert_called_once_with(userId="me", id="m1")
        _messages(service).trash.assert_not_called()
        assert result["message"] == "Email permanently deleted"


# ---------------------------------------------------------------------------
# bulk delete / labels / empty folders
# ---------------------------------------------------------------------------


class TestBulkDelete:
    async def test_dry_run_with_ids(self, service):
        result = await gt.internal_gmail_bulk_delete(
            message_ids=["a", "b", "c"], max_delete=2, dry_run=True, runtime_context=CTX
        )
        assert result["dry_run"] is True
        assert result["would_delete"] == 2
        _messages(service).batchModify.assert_not_called()
        _messages(service).batchDelete.assert_not_called()

    async def test_query_no_matches(self, service):
        _messages(service).list.return_value.execute.return_value = {"messages": []}
        result = await gt.internal_gmail_bulk_delete(query="in:spam", runtime_context=CTX)
        assert result == {
            "success": True,
            "deleted": 0,
            "failed": 0,
            "message": "No emails found matching the criteria",
            "query": "in:spam",
        }

    async def test_query_paginates_and_trashes(self, service):
        msgs = _messages(service)
        msgs.list.return_value.execute.side_effect = [
            {"messages": [{"id": "a"}, {"id": "b"}], "nextPageToken": "p2"},
            {"messages": [{"id": "c"}]},
        ]

        result = await gt.internal_gmail_bulk_delete(query="older_than:30d", runtime_context=CTX)

        assert msgs.list.call_args_list[1].kwargs["pageToken"] == "p2"
        msgs.batchModify.assert_called_once_with(
            userId="me", body={"ids": ["a", "b", "c"], "addLabelIds": ["TRASH"], "removeLabelIds": ["INBOX"]}
        )
        assert result["deleted"] == 3
        assert result["failed"] == 0
        assert result["total_found"] == 3
        assert result["message"] == "Successfully moved to trash 3 emails"

    async def test_permanent_batches_and_partial_failure(self, service):
        msgs = _messages(service)
        ids = [f"m{i}" for i in range(150)]
        msgs.batchDelete.return_value.execute.side_effect = [None, FakeHttpError("batch failed")]

        result = await gt.internal_gmail_bulk_delete(message_ids=ids, permanent=True, runtime_context=CTX)

        assert msgs.batchDelete.call_count == 2
        assert msgs.batchDelete.call_args_list[0].kwargs["body"] == {"ids": ids[:100]}
        assert result["deleted"] == 100
        assert result["failed"] == 50
        assert result["permanent"] is True
        assert result["message"] == "Successfully permanently deleted 100 emails, 50 failed"


class TestLabels:
    async def test_get_labels(self, service):
        service.users.return_value.labels.return_value.list.return_value.execute.return_value = {
            "labels": [
                {"id": "INBOX", "name": "INBOX", "type": "system", "messagesTotal": 5, "messagesUnread": 2},
                {"id": "L1", "name": "Mine"},
            ]
        }
        result = await gt.internal_gmail_get_labels(runtime_context=CTX)
        assert result["count"] == 2
        assert result["labels"][0] == {
            "id": "INBOX",
            "name": "INBOX",
            "type": "system",
            "messages_total": 5,
            "messages_unread": 2,
        }
        assert result["labels"][1]["type"] == "user"
        assert result["labels"][1]["messages_total"] == 0


class TestEmptyFolders:
    @pytest.mark.parametrize(
        ("fn", "label", "prefix", "lead_calls"),
        [
            (gt.internal_gmail_empty_trash, "TRASH", "Trash emptied.", 1),
            (gt.internal_gmail_empty_spam, "SPAM", "Spam folder emptied.", 0),
        ],
    )
    async def test_empties_all_pages(self, service, fn, label, prefix, lead_calls):
        msgs = _messages(service)
        pages = [
            {"messages": [{"id": "a"}, {"id": "b"}], "nextPageToken": "p2"},
            {"messages": [{"id": "c"}]},
        ]
        msgs.list.return_value.execute.side_effect = [{}] * lead_calls + pages

        result = await fn(runtime_context=CTX)

        assert result["success"] is True
        assert result["deleted"] == 3
        assert result["message"] == f"{prefix} 3 emails permanently deleted."
        assert [c.kwargs["body"] for c in msgs.batchDelete.call_args_list] == [{"ids": ["a", "b"]}, {"ids": ["c"]}]
        last_list = msgs.list.call_args_list[-1].kwargs
        assert last_list["labelIds"] == [label]
        assert last_list["pageToken"] == "p2"

    @pytest.mark.parametrize("fn", [gt.internal_gmail_empty_trash, gt.internal_gmail_empty_spam])
    async def test_already_empty(self, service, fn):
        _messages(service).list.return_value.execute.return_value = {}
        result = await fn(runtime_context=CTX)
        assert result["deleted"] == 0
        _messages(service).batchDelete.assert_not_called()


# ---------------------------------------------------------------------------
# send / reply / forward
# ---------------------------------------------------------------------------


def _profile(service, address="me@x.com"):
    service.users.return_value.getProfile.return_value.execute.return_value = {"emailAddress": address}


class TestCreateMessageExtras:
    def test_cc_bcc_and_from(self):
        msg = _decode_raw(gt._create_message("to@x.com", "S", "B", from_email="me@x.com", cc="c@x.com", bcc="b@x.com"))
        assert msg["From"] == "me@x.com"
        assert msg["Cc"] == "c@x.com"
        assert msg["Bcc"] == "b@x.com"


class TestSendEmail:
    async def test_sends(self, service):
        _profile(service)
        _messages(service).send.return_value.execute.return_value = {"id": "sent1", "threadId": "t9"}

        result = await gt.internal_gmail_send_email(
            to="to@x.com", subject="Hi", body="Body", cc="cc@x.com", runtime_context=CTX
        )

        sent = _decode_raw(_messages(service).send.call_args.kwargs["body"])
        assert sent["To"] == "to@x.com"
        assert sent["From"] == "me@x.com"
        assert sent["Cc"] == "cc@x.com"
        assert sent["Subject"] == "Hi"
        assert result == {
            "success": True,
            "message_id": "sent1",
            "thread_id": "t9",
            "to": "to@x.com",
            "subject": "Hi",
            "message": "Email sent successfully to to@x.com",
        }


class TestReply:
    def _original(self, service, subject="Question"):
        _messages(service).get.return_value.execute.return_value = {
            "threadId": "t1",
            "payload": {
                "headers": [
                    {"name": "From", "value": "boss@x.com"},
                    {"name": "To", "value": "Me <ME@x.com>, peer@x.com"},
                    {"name": "Cc", "value": "other@x.com"},
                    {"name": "Subject", "value": subject},
                    {"name": "Message-ID", "value": "<orig@x>"},
                ]
            },
        }
        _messages(service).send.return_value.execute.return_value = {"id": "r1", "threadId": "t1"}

    async def test_reply_to_sender_only(self, service):
        _profile(service)
        self._original(service)

        result = await gt.internal_gmail_reply("m1", "Thanks", runtime_context=CTX)

        body = _messages(service).send.call_args.kwargs["body"]
        sent = _decode_raw(body)
        assert body["threadId"] == "t1"
        assert sent["To"] == "boss@x.com"
        assert sent["Subject"] == "Re: Question"
        assert sent["In-Reply-To"] == "<orig@x>"
        assert sent["References"] == "<orig@x>"
        assert sent["Cc"] is None
        assert result["success"] is True
        assert result["cc"] is None
        assert result["reply_all"] is False

    async def test_reply_all_excludes_self_and_keeps_prefix(self, service):
        _profile(service)
        self._original(service, subject="RE: Question")

        result = await gt.internal_gmail_reply("m1", "Thanks all", reply_all=True, runtime_context=CTX)

        assert result["cc"] == "peer@x.com, other@x.com"
        assert result["subject"] == "RE: Question"
        assert _decode_raw(_messages(service).send.call_args.kwargs["body"])["Cc"] == "peer@x.com, other@x.com"

    async def test_reply_all_with_only_self(self, service):
        _profile(service)
        _messages(service).get.return_value.execute.return_value = {
            "payload": {"headers": [{"name": "From", "value": "a@x.com"}, {"name": "To", "value": "me@x.com"}]}
        }
        _messages(service).send.return_value.execute.return_value = {"id": "r2"}

        result = await gt.internal_gmail_reply("m1", "ok", reply_all=True, runtime_context=CTX)

        assert result["cc"] is None
        assert result["subject"] == "Re: "


class TestForward:
    async def test_forward_multipart_prefers_plain(self, service):
        _profile(service)
        _messages(service).get.return_value.execute.return_value = {
            "payload": {
                "headers": _headers(From="a@x.com", To="me@x.com", Date="yesterday", Subject="Report"),
                "parts": [
                    {"mimeType": "text/html", "body": {"data": _b64("<b>html</b>")}},
                    {"mimeType": "text/html", "body": {"data": _b64("ignored second html")}},
                    {"mimeType": "text/plain", "body": {}},
                    {"mimeType": "text/plain", "body": {"data": _b64("plain original")}},
                ],
            }
        }
        _messages(service).send.return_value.execute.return_value = {"id": "f1", "threadId": "tf"}

        result = await gt.internal_gmail_forward("m1", "col@x.com", additional_message="FYI", runtime_context=CTX)

        sent = _decode_raw(_messages(service).send.call_args.kwargs["body"])
        text = sent.get_payload(decode=True).decode()
        assert text.startswith("FYI\n")
        assert "---------- Forwarded message ---------" in text
        assert "From: a@x.com" in text
        assert text.endswith("plain original")
        assert sent["Subject"] == "Fwd: Report"
        assert result["success"] is True
        assert result["original_message_id"] == "m1"
        assert result["thread_id"] == "tf"

    async def test_forward_html_only_part(self, service):
        _profile(service)
        _messages(service).get.return_value.execute.return_value = {
            "payload": {
                "headers": [],
                "parts": [
                    {"mimeType": "text/html", "body": {}},
                    {"mimeType": "text/html", "body": {"data": _b64("<b>only html</b>")}},
                    {"mimeType": "image/png", "body": {}},
                ],
            }
        }
        _messages(service).send.return_value.execute.return_value = {"id": "f2"}

        result = await gt.internal_gmail_forward("m1", "col@x.com", runtime_context=CTX)

        text = _decode_raw(_messages(service).send.call_args.kwargs["body"]).get_payload(decode=True).decode()
        assert text.endswith("<b>only html</b>")
        assert "From: Unknown" in text
        assert result["subject"] == "Fwd: (No Subject)"

    async def test_forward_single_part_keeps_fwd_prefix(self, service):
        _profile(service)
        _messages(service).get.return_value.execute.return_value = {
            "payload": {"headers": _headers(Subject="FWD: Old"), "body": {"data": _b64("flat body")}}
        }
        _messages(service).send.return_value.execute.return_value = {"id": "f3"}

        result = await gt.internal_gmail_forward("m1", "col@x.com", runtime_context=CTX)

        text = _decode_raw(_messages(service).send.call_args.kwargs["body"]).get_payload(decode=True).decode()
        assert text.endswith("flat body")
        assert result["subject"] == "FWD: Old"

    async def test_forward_empty_body(self, service):
        _profile(service)
        _messages(service).get.return_value.execute.return_value = {"payload": {"headers": [], "body": {}}}
        _messages(service).send.return_value.execute.return_value = {"id": "f4"}

        result = await gt.internal_gmail_forward("m1", "col@x.com", runtime_context=CTX)

        text = _decode_raw(_messages(service).send.call_args.kwargs["body"]).get_payload(decode=True).decode()
        assert text.rstrip().endswith("To:")
        assert result["message"] == "Email forwarded successfully to col@x.com"


# ---------------------------------------------------------------------------
# drafts
# ---------------------------------------------------------------------------


class TestDrafts:
    async def test_create_plain_draft(self, service):
        _profile(service)
        _drafts(service).create.return_value.execute.return_value = {"id": "d1", "message": {"id": "m1"}}

        result = await gt.internal_gmail_create_draft(
            to="to@x.com", subject="S", body="B", bcc="b@x.com", runtime_context=CTX
        )

        message = _drafts(service).create.call_args.kwargs["body"]["message"]
        assert "threadId" not in message
        assert _decode_raw(message)["Bcc"] == "b@x.com"
        _messages(service).get.assert_not_called()
        assert result == {
            "success": True,
            "draft_id": "d1",
            "message_id": "m1",
            "to": "to@x.com",
            "subject": "S",
            "message": "Draft created successfully",
        }

    async def test_create_reply_draft(self, service):
        _profile(service)
        _messages(service).get.return_value.execute.return_value = {
            "threadId": "t5",
            "payload": {"headers": [{"name": "Message-ID", "value": "<abc@x>"}]},
        }
        _drafts(service).create.return_value.execute.return_value = {"id": "d2"}

        result = await gt.internal_gmail_create_draft(
            to="to@x.com", subject="Re: S", body="B", reply_to_message_id="m9", runtime_context=CTX
        )

        message = _drafts(service).create.call_args.kwargs["body"]["message"]
        assert message["threadId"] == "t5"
        assert _decode_raw(message)["In-Reply-To"] == "<abc@x>"
        assert result["draft_id"] == "d2"
        assert result["message_id"] is None

    async def test_list_drafts_with_one_failure(self, service):
        drafts = _drafts(service)
        drafts.list.return_value.execute.return_value = {"drafts": [{"id": "d1"}, {"id": "d2"}]}
        drafts.get.return_value.execute.side_effect = [
            {
                "message": {
                    "id": "m1",
                    "snippet": "sn",
                    "payload": {"headers": _headers(To="to@x.com", Subject="Draft S")},
                }
            },
            RuntimeError("fetch failed"),
        ]

        result = await gt.internal_gmail_list_drafts(max_results=5, runtime_context=CTX)

        drafts.list.assert_called_once_with(userId="me", maxResults=5)
        assert result["count"] == 2
        assert result["drafts"][0] == {
            "draft_id": "d1",
            "message_id": "m1",
            "to": "to@x.com",
            "subject": "Draft S",
            "snippet": "sn",
        }
        assert result["drafts"][1] == {"draft_id": "d2", "error": "Failed to fetch details"}

    async def test_send_draft(self, service):
        _drafts(service).send.return_value.execute.return_value = {"id": "m7", "threadId": "t7"}
        result = await gt.internal_gmail_send_draft("d1", runtime_context=CTX)
        _drafts(service).send.assert_called_once_with(userId="me", body={"id": "d1"})
        assert result == {
            "success": True,
            "message_id": "m7",
            "thread_id": "t7",
            "draft_id": "d1",
            "message": "Draft sent successfully",
        }

    async def test_delete_draft(self, service):
        result = await gt.internal_gmail_delete_draft("d1", runtime_context=CTX)
        _drafts(service).delete.assert_called_once_with(userId="me", id="d1")
        assert result == {"success": True, "draft_id": "d1", "message": "Draft deleted successfully"}

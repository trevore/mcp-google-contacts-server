"""Service-layer tests with a mocked googleapiclient — no network, no real creds."""
import json
from unittest.mock import MagicMock

import pytest
from googleapiclient.errors import HttpError

from mcp_google_contacts_server.config import config
from mcp_google_contacts_server.google_contacts_service import (
    GoogleContactsError,
    GoogleContactsService,
)


def make_service(api_mock) -> GoogleContactsService:
    """Build a service instance around a mock API client, skipping auth."""
    svc = GoogleContactsService.__new__(GoogleContactsService)
    svc.service = api_mock
    svc.credentials_info = None
    svc.token_path = None
    return svc


def paged_list_mock(pages, item_key):
    """Mock whose .list(pageToken=...) returns the page for that token."""
    by_token = {}
    token = None
    for i, page in enumerate(pages):
        next_token = f"page{i + 1}" if i + 1 < len(pages) else None
        body = {item_key: page}
        if next_token:
            body["nextPageToken"] = next_token
        by_token[token] = body
        token = next_token

    def list_call(**kwargs):
        request = MagicMock()
        request.execute.return_value = by_token[kwargs.get("pageToken")]
        return request

    return list_call


def person(name, email=None, resource="people/x"):
    p = {"resourceName": resource, "names": [{"displayName": name, "givenName": name}]}
    if email:
        p["emailAddresses"] = [{"value": email}]
    return p


def http_error(status=500):
    resp = MagicMock(status=status, reason="err")
    return HttpError(resp, b"{}")


class TestListContacts:
    def test_paginates_past_first_page(self):
        api = MagicMock()
        pages = [[person(f"A{i}") for i in range(3)], [person(f"B{i}") for i in range(2)]]
        api.people.return_value.connections.return_value.list.side_effect = paged_list_mock(
            pages, "connections"
        )
        contacts = make_service(api).list_contacts(max_results=10)
        assert len(contacts) == 5

    def test_respects_max_results(self):
        api = MagicMock()
        pages = [[person(f"A{i}") for i in range(5)]]
        api.people.return_value.connections.return_value.list.side_effect = paged_list_mock(
            pages, "connections"
        )
        assert len(make_service(api).list_contacts(max_results=2)) == 2

    def test_includes_contacts_without_names(self):
        api = MagicMock()
        nameless = {"resourceName": "people/n", "emailAddresses": [{"value": "n@x.com"}]}
        pages = [[person("Alice"), nameless]]
        api.people.return_value.connections.return_value.list.side_effect = paged_list_mock(
            pages, "connections"
        )
        contacts = make_service(api).list_contacts(max_results=10)
        assert len(contacts) == 2
        assert contacts[1]["email"] == "n@x.com"

    def test_name_filter(self):
        api = MagicMock()
        pages = [[person("Alice"), person("Bob")]]
        api.people.return_value.connections.return_value.list.side_effect = paged_list_mock(
            pages, "connections"
        )
        contacts = make_service(api).list_contacts(name_filter="ali", max_results=10)
        assert [c["displayName"] for c in contacts] == ["Alice"]


class TestGetContact:
    def test_lookup_by_email(self):
        api = MagicMock()
        pages = [[person("Alice", email="alice@x.com")]]
        api.people.return_value.connections.return_value.list.side_effect = paged_list_mock(
            pages, "connections"
        )
        api.otherContacts.return_value.list.side_effect = paged_list_mock([[]], "otherContacts")
        full = {**person("Alice", email="alice@x.com"), "biographies": [{"value": "Hi"}]}
        api.people.return_value.get.return_value.execute.return_value = full
        contact = make_service(api).get_contact("alice@x.com")
        assert contact["displayName"] == "Alice"
        assert contact["notes"] == "Hi"
        assert api.people.return_value.get.call_args.kwargs["resourceName"] == "people/x"


class TestUpdateContact:
    def test_preserves_additional_emails(self):
        api = MagicMock()
        existing = person("Alice", resource="people/a")
        existing["emailAddresses"] = [
            {"value": "old@x.com", "metadata": {"primary": True}},
            {"value": "work@x.com", "type": "work"},
        ]
        api.people.return_value.get.return_value.execute.return_value = existing
        api.people.return_value.updateContact.return_value.execute.return_value = existing

        make_service(api).update_contact("people/a", email="new@x.com")

        _, kwargs = api.people.return_value.updateContact.call_args
        assert kwargs["body"]["emailAddresses"] == [
            {"value": "new@x.com"},
            {"value": "work@x.com", "type": "work"},
        ]


class TestTypedErrors:
    def test_other_contacts_error_is_typed(self):
        api = MagicMock()
        api.otherContacts.return_value.list.return_value.execute.side_effect = http_error()
        with pytest.raises(GoogleContactsError):
            make_service(api).get_other_contacts()

    def test_directory_error_is_typed(self):
        api = MagicMock()
        api.people.return_value.listDirectoryPeople.return_value.execute.side_effect = http_error()
        with pytest.raises(GoogleContactsError):
            make_service(api).list_directory_people()

    def test_directory_403_is_not_an_empty_result(self):
        api = MagicMock()
        api.people.return_value.listDirectoryPeople.return_value.execute.side_effect = http_error(
            403
        )
        with pytest.raises(GoogleContactsError, match="no access to a Google Workspace"):
            make_service(api).list_directory_people()


class TestAuth:
    def _bare_service(self, tmp_path, credentials_info=None):
        svc = GoogleContactsService.__new__(GoogleContactsService)
        svc.credentials_info = credentials_info
        svc.token_path = tmp_path / "token.json"
        return svc

    def test_noninteractive_fails_fast_without_creds(self, tmp_path, monkeypatch):
        monkeypatch.setenv("MCP_NONINTERACTIVE", "1")
        monkeypatch.delenv("GOOGLE_REFRESH_TOKEN", raising=False)
        svc = self._bare_service(
            tmp_path, {"installed": {"client_id": "id", "client_secret": "sec"}}
        )
        with pytest.raises(GoogleContactsError, match="interactive auth is disabled"):
            svc._authenticate()

    def test_stale_scopes_force_reauth(self, tmp_path, monkeypatch):
        monkeypatch.setenv("MCP_NONINTERACTIVE", "1")
        monkeypatch.delenv("GOOGLE_REFRESH_TOKEN", raising=False)
        token = tmp_path / "token.json"
        token.write_text(
            json.dumps(
                {
                    "token": "t",
                    "refresh_token": "r",
                    "client_id": "id",
                    "client_secret": "sec",
                    # Missing the newer scopes -> must be discarded
                    "scopes": ["https://www.googleapis.com/auth/contacts"],
                }
            )
        )
        svc = self._bare_service(tmp_path)
        # Token discarded, no other credential path -> typed failure (not a 403 later)
        with pytest.raises(GoogleContactsError):
            svc._authenticate()

    def test_valid_token_with_current_scopes_builds_service(self, tmp_path, monkeypatch):
        monkeypatch.setenv("MCP_NONINTERACTIVE", "1")
        token = tmp_path / "token.json"
        token.write_text(
            json.dumps(
                {
                    "token": "t",
                    "refresh_token": "r",
                    "client_id": "id",
                    "client_secret": "sec",
                    "scopes": list(config.scopes),
                    # Future expiry -> valid as-is, no refresh, no network
                    "expiry": "2099-01-01T00:00:00.000000Z",
                }
            )
        )
        svc = self._bare_service(tmp_path)
        built = MagicMock()
        monkeypatch.setattr(
            "mcp_google_contacts_server.google_contacts_service.build",
            lambda *a, **k: built,
        )
        assert svc._authenticate() is built

    def test_saved_token_gets_owner_only_perms(self, tmp_path, monkeypatch):
        monkeypatch.setenv("MCP_NONINTERACTIVE", "1")
        monkeypatch.setenv("GOOGLE_REFRESH_TOKEN", "env-refresh")
        svc = self._bare_service(
            tmp_path / "cfg", {"installed": {"client_id": "id", "client_secret": "sec"}}
        )
        svc._save_credentials(svc._load_credentials())
        assert (svc.token_path.stat().st_mode & 0o777) == 0o600
        assert (svc.token_path.parent.stat().st_mode & 0o777) == 0o700

    def test_unsaved_token_still_works(self, tmp_path, monkeypatch):
        svc = self._bare_service(tmp_path)
        creds = MagicMock(valid=False, refresh_token="r")
        creds.refresh.side_effect = lambda _: setattr(creds, "valid", True)
        creds.to_json.side_effect = OSError("disk full")
        monkeypatch.setattr(svc, "_load_credentials", lambda: creds)
        monkeypatch.setattr(
            "mcp_google_contacts_server.google_contacts_service.build", lambda *a, **k: "api")
        assert svc._authenticate() == "api"

    def test_failed_save_keeps_the_old_token(self, tmp_path, monkeypatch):
        svc = self._bare_service(tmp_path)
        svc.token_path.write_text("old")

        class Creds:
            def to_json(self):
                raise OSError("disk full")

        with pytest.raises(OSError):
            svc._save_credentials(Creds())
        assert svc.token_path.read_text() == "old"

    def test_env_refresh_token_used_when_no_token_file(self, tmp_path, monkeypatch):
        monkeypatch.setenv("MCP_NONINTERACTIVE", "1")
        monkeypatch.setenv("GOOGLE_REFRESH_TOKEN", "env-refresh")
        svc = self._bare_service(
            tmp_path, {"installed": {"client_id": "id", "client_secret": "sec"}}
        )
        creds = svc._load_credentials()
        assert creds is not None and creds.refresh_token == "env-refresh"

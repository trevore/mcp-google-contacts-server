"""Creating and editing contact details, through the MCP tools and a fake People API."""
import asyncio
import copy
import threading
import time
from types import SimpleNamespace

import pytest
from fastmcp import Client, FastMCP

from mcp_google_contacts_server import tools
from mcp_google_contacts_server.fields import format_date, parse_date
from mcp_google_contacts_server.google_contacts_service import GoogleContactsService


class Call:
    def __init__(self, fn):
        self.execute = fn


class FakePeopleApi:
    """One contact that behaves like Google's: a sent field is replaced whole."""

    def __init__(self, contact=None):
        self.contact = contact
        self.groups = {
            "contactGroups/myContacts": "myContacts",
            "contactGroups/starred": "starred",
            "contactGroups/a1": "Climbing",
        }
        self.update_mask = None
        self.other = []

    def people(self):
        return self

    contactGroups = people

    def connections(self):
        listing = lambda **_: Call(lambda: {"connections": [copy.deepcopy(self.contact)]})
        return SimpleNamespace(list=listing)

    def otherContacts(self):
        def save(resourceName, body):
            self.contact = {**next(o for o in self.other if o["resourceName"] == resourceName),
                            "resourceName": "people/c1", "etag": "e1"}
            return Call(lambda: self.contact)

        listing = lambda **_: Call(lambda: {"otherContacts": copy.deepcopy(self.other)})
        return SimpleNamespace(list=listing, copyOtherContactToMyContactsGroup=save)

    def get(self, resourceName, personFields, sources=None):
        return Call(lambda: copy.deepcopy(self.contact))

    def createContact(self, body, personFields, sources):
        self.contact = {"resourceName": "people/c1", "etag": "e1", **copy.deepcopy(body)}
        return self.get("people/c1", personFields)

    def updateContact(self, resourceName, updatePersonFields, personFields, sources, body):
        assert sources == ["READ_SOURCE_TYPE_CONTACT"]
        assert body["etag"] == self.contact["etag"]
        self.update_mask = updatePersonFields.split(",")
        assert set(body) - {"resourceName", "etag", "metadata"} == set(self.update_mask)
        for field in self.update_mask:
            self.contact[field] = copy.deepcopy(body[field])
        return self.get(resourceName, personFields)

    def list(self, pageSize, groupFields, pageToken=None):
        return Call(lambda: {"contactGroups": [
            {"resourceName": r, "name": n,
             "groupType": "USER_CONTACT_GROUP" if r[14:] not in ("myContacts", "starred")
             else "SYSTEM_CONTACT_GROUP"}
            for r, n in self.groups.items()]})

    def create(self, body):
        name = body["contactGroup"]["name"]
        self.groups[f"contactGroups/{name}"] = name
        return Call(lambda: {"resourceName": f"contactGroups/{name}", "name": name})


def full_contact():
    def group(name):
        return {"contactGroupMembership": {"contactGroupResourceName": f"contactGroups/{name}"}}

    return {
        "resourceName": "people/c1",
        "etag": "e1",
        "names": [{"givenName": "Alice", "middleName": "Q", "familyName": "Example",
                   "honorificPrefix": "Dr.", "displayName": "Dr. Alice Q Example"}],
        "organizations": [{"name": "Example Co", "title": "Baker", "location": "HQ"}],
        "emailAddresses": [{"value": "a@example.com", "type": "home", "metadata": {"primary": True}},
                           {"value": "b@example.com", "type": "work", "formattedType": "Work"}],
        "phoneNumbers": [{"value": "415-555-0100", "type": "mobile", "canonicalForm": "+14155550100"}],
        "addresses": [{"formattedValue": "1 Example St\nSpringfield", "streetAddress": "1 Example St",
                       "city": "Springfield", "type": "home", "formattedType": "Home"},
                      {"formattedValue": "2 Example St", "type": "work"}],
        "birthdays": [{"date": {"month": 2, "day": 29}}],
        "biographies": [{"value": "Likes bread"}],
        "memberships": [group("myContacts"), group("a1")],
    }


@pytest.fixture
def call(monkeypatch):
    """Call a tool against a fake API holding full_contact()."""
    api = FakePeopleApi(full_contact())
    service = GoogleContactsService.__new__(GoogleContactsService)
    service.service = api
    monkeypatch.setattr(tools, "contacts_service", service)
    mcp = FastMCP("test")
    tools.register_tools(mcp)

    def run(tool, **args):
        async def go():
            async with Client(mcp) as client:
                return (await client.call_tool(tool, args)).content[0].text
        return asyncio.run(go())

    run.api = api
    return run


def update(call, **args):
    text = call("update_contact", resource_name="people/c1", **args)
    assert text.startswith("Contact updated"), text
    return text


def test_create_with_everything(call):
    text = call(
        "create_contact", given_name="Bo", middle_name="M", family_name="Test", prefix="Dr.",
        suffix="Jr.", phonetic_given_name="Boh", nickname="B", company="Co", job_title="Cook",
        department="Kitchen", emails=[{"value": "bo@example.com", "type": "work"}],
        phone="555-0101", addresses=[{"street": "3 Example St", "city": "Springfield"}],
        websites=[{"value": "https://example.com"}], relations=[{"person": "Al", "type": "friend"}],
        events=[{"date": "2020-06-01", "type": "anniversary"}],
        custom_fields=[{"key": "Shoe size", "value": "42"}], birthday="1990-05-17",
        notes="Hi", labels=["climbing", "New"], starred=True)
    for line in ("Prefix: Dr.", "First name: Bo", "Middle name: M", "Last name: Test",
                 "Suffix: Jr.", "Phonetic first name: Boh", "Nickname: B", "Company: Co",
                 "Job title: Cook", "Department: Kitchen", "Birthday: 1990-05-17",
                 "Email: bo@example.com (work)", "Phone: 555-0101",
                 "Address: 3 Example St, Springfield", "Website: https://example.com",
                 "Relation: Al (friend)", "Event: 2020-06-01 (anniversary)",
                 "Custom field: Shoe size = 42", "Labels: Climbing, New", "Starred: yes",
                 "Notes: Hi", "ID: people/c1"):
        assert line in text.splitlines(), text
    groups = GoogleContactsService._group_names(call.api.contact)
    assert "contactGroups/myContacts" in groups


def test_create_sends_only_what_is_given(call):
    call("create_contact", given_name="Bo", family_name="")
    assert set(call.api.contact) == {"resourceName", "etag", "names"}


@pytest.mark.parametrize("args, field", [
    ({"address": "New"}, "addresses"),
    ({"notes": "New"}, "biographies"),
    ({"birthday": "1990-01-02"}, "birthdays"),
    ({"job_title": "Chef"}, "organizations"),
    ({"middle_name": "Z"}, "names"),
    ({"starred": True}, "memberships"),
    ({"clear": ["phones"]}, "phoneNumbers"),
])
def test_update_leaves_every_other_field_alone(call, args, field):
    before = full_contact()
    text = update(call, **args)
    assert call.api.update_mask == [field]
    assert {k: v for k, v in call.api.contact.items() if k != field} == {
        k: v for k, v in before.items() if k != field}
    assert "Before this update:" in text


def test_partial_edits_keep_the_rest_of_the_field(call):
    update(call, family_name="New", job_title="Chef", email="new@example.com", address="New")
    contact = call.api.contact
    assert contact["names"] == [{"givenName": "Alice", "middleName": "Q", "familyName": "New",
                                 "honorificPrefix": "Dr."}]
    assert contact["organizations"] == [{"name": "Example Co", "title": "Chef", "location": "HQ"}]
    assert contact["emailAddresses"] == [{"value": "new@example.com", "type": "home"},
                                         {"value": "b@example.com", "type": "work"}]
    assert contact["addresses"] == [{"formattedValue": "New", "type": "home"},
                                    {"formattedValue": "2 Example St", "type": "work"}]


def test_address_sent_back_as_shown_keeps_its_parts(call):
    assert "Address: 1 Example St, Springfield (home)" in call("get_contact", identifier="people/c1")
    update(call, addresses=[{"value": "1 Example St, Springfield", "type": "home"}, {"value": "Third"}])
    assert call.api.contact["addresses"] == [
        {"formattedValue": "1 Example St\nSpringfield", "streetAddress": "1 Example St",
         "city": "Springfield", "type": "home"},
        {"formattedValue": "Third"}]


def test_labels_and_star(call):
    groups = GoogleContactsService._group_names
    update(call, starred=True)
    assert groups(call.api.contact) == [
        "contactGroups/myContacts", "contactGroups/a1", "contactGroups/starred"]
    update(call, labels=["New"])
    assert groups(call.api.contact) == [
        "contactGroups/myContacts", "contactGroups/starred", "contactGroups/New"]
    update(call, clear=["labels"], starred=False)
    assert groups(call.api.contact) == ["contactGroups/myContacts"]


def test_clear(call):
    update(call, clear=["company", "job_title", "birthday", "notes", "middle_name"])
    contact = call.api.contact
    assert contact["organizations"] == [{"location": "HQ"}]
    assert contact["birthdays"] == contact["biographies"] == []
    assert "middleName" not in contact["names"][0]


@pytest.mark.parametrize("args, message", [
    ({}, "no fields were given"),
    ({"notes": "", "phones": []}, "no fields were given"),
    ({"birthday": "1990-02-30"}, "not a date"),
    ({"email": "x@example.com", "emails": [{"value": "y@example.com"}]}, "not both"),
    ({"notes": "x", "clear": ["notes"]}, "set and clear"),
    ({"address": "x", "clear": ["addresses"]}, "clear addresses"),
    ({"addresses": [{"type": "home"}]}, "at least one part"),
])
def test_bad_updates_change_nothing(call, args, message):
    text = call("update_contact", resource_name="people/c1", **args)
    assert text.startswith("Error") and message in text
    assert call.api.contact == full_contact()


OTHER = {"resourceName": "otherContacts/c9",
         "names": [{"displayName": "Carl Sample", "givenName": "Carl", "familyName": "Sample"}],
         "emailAddresses": [{"value": "carl@example.com"}]}


@pytest.mark.parametrize("query, found", [
    ("carl", "otherContacts/c9"), ("Sample Carl", "otherContacts/c9"),
    ("CARL@example.com", "otherContacts/c9"),
    ("b@example.com", "people/c1"), ("alice exa", "people/c1"),
    ("555-0100", "people/c1"), ("+1 (415) 555 0100", "people/c1"), ("5550100", "people/c1"),
])
def test_search_covers_both_lists_and_every_value(call, query, found):
    call.api.other = [OTHER]
    text = call("search_contacts", query=query)
    assert f"ID: {found}" in text and "Found 1 contact(s)" in text
    assert ("Saved: no" in text) == found.startswith("other")


def test_search_without_a_match(call):
    call.api.other = [OTHER]
    assert call("search_contacts", query="nobody") == "No contacts found matching 'nobody'."
    assert "No contacts" in call("search_contacts", query=" ")


def test_search_says_when_there_are_more(call):
    call.api.other = [OTHER]
    assert "of 2 matches" in call("search_contacts", query="example.com", max_results=1)


@pytest.mark.parametrize("args, found", [
    ({"given_name": "carl", "family_name": "sample"}, "otherContacts/c9"),
    ({"given_name": "C", "emails": [{"value": "Carl@Example.com"}]}, "otherContacts/c9"),
    ({"given_name": "A", "phone": "(415) 555 0100"}, "people/c1"),
])
def test_create_stops_at_someone_already_there(call, args, found):
    call.api.other = [OTHER]
    text = call("create_contact", **args)
    assert text.startswith("Not created") and f"ID: {found}" in text
    assert call.api.contact == full_contact()
    assert "created successfully" in call("create_contact", **args, allow_duplicate=True)


def test_other_contact_can_be_read_saved_and_edited(call):
    call.api.other = [OTHER]
    for identifier in ("otherContacts/c9", "carl@example.com"):
        assert "Name: Carl Sample" in call("get_contact", identifier=identifier)
    assert "not a date" in call("update_contact", resource_name="otherContacts/c9", birthday="x")
    assert call.api.contact == full_contact()
    assert call("update_contact", resource_name="otherContacts/c9").startswith("Saved")
    text = call("update_contact", resource_name="otherContacts/c9", notes="Hi")
    assert "Notes: Hi" in text and "Email: carl@example.com" in text


def test_search_finds_a_company_a_nickname_and_accents(call):
    call.api.contact = {"resourceName": "people/c1", "organizations": [{"name": "Acme Plumbing"}],
                        "nicknames": [{"value": "Zoë"}]}
    for query in ("acme", "zoe", "Zoë"):
        assert "Company: Acme Plumbing" in call("search_contacts", query=query)
    assert "ID: people/c1" in call("list_contacts", name_filter="plumb")


def test_get_by_email_names_the_others_who_share_it(call):
    assert "Others with this email" not in call("get_contact", identifier="b@example.com")
    call.api.other = [{**OTHER, "emailAddresses": [{"value": "B@example.com"}]}]
    text = call("get_contact", identifier="b@example.com")
    assert "ID: people/c1" in text
    assert text.endswith("Others with this email: Carl Sample (otherContacts/c9)")


def test_lists_say_when_there_are_more(call):
    call.api.other = [OTHER, {**OTHER, "resourceName": "otherContacts/c8"}]
    text = call("get_other_contacts", max_results=1)
    assert "Found 1 contact(s)\nThere are more than these 1" in text and "\n1 of these" in text
    assert "There are more" not in call("get_other_contacts", max_results=2)
    assert "There are more" not in call("list_contacts", max_results=1)


def test_profile_details_are_kept_apart(call):
    profile = {"metadata": {"source": {"type": "PROFILE"}}}
    call.api.contact["emailAddresses"] += [{"value": "own@example.com", **profile},
                                           {"value": "b@example.com", **profile}]
    text = call("get_contact", identifier="people/c1")
    saved, extra = text.split("From this person's own Google profile, not saved in the contact:\n")
    assert "own@example.com" not in saved
    assert extra == "  Email: own@example.com\nID: people/c1"
    call.api.contact = full_contact()
    assert "Google profile" not in call("get_contact", identifier="people/c1")


def test_a_saved_change_is_never_reported_as_failed(call, monkeypatch):
    listing, calls = call.api.list, []

    def fails_after_the_write(**kwargs):
        calls.append(1)
        if len(calls) > 1:
            raise TimeoutError("timed out")
        return listing(**kwargs)

    monkeypatch.setattr(call.api, "list", fails_after_the_write)
    text = update(call, notes="New")
    assert "Notes: New" in text and "names could not be read back" in text


def test_other_contact_that_is_saved_but_not_updated_names_the_new_id(call, monkeypatch):
    call.api.other = [OTHER]
    assert "label cannot be blank" in call(
        "update_contact", resource_name="otherContacts/c9", labels=[" "])
    assert call.api.contact == full_contact()

    def fails(**_):
        raise TimeoutError("timed out")

    monkeypatch.setattr(call.api, "updateContact", fails)
    text = call("update_contact", resource_name="otherContacts/c9", notes="Hi")
    assert "timed out" in text and "saved in the contacts now, as people/c1" in text


def test_tools_use_the_google_client_one_at_a_time(monkeypatch):
    busy, overlaps = threading.Lock(), []

    class Service:
        def get_contact(self, identifier):
            if not busy.acquire(blocking=False):
                overlaps.append(identifier)
                return {}
            time.sleep(0.02)
            busy.release()
            return {"resourceName": identifier}

    monkeypatch.setattr(tools, "contacts_service", Service())
    mcp = FastMCP("test")
    tools.register_tools(mcp)

    async def go():
        async with Client(mcp) as client:
            return await asyncio.gather(*(
                client.call_tool("get_contact", {"identifier": f"people/{i}"}) for i in range(5)))

    texts = [r.content[0].text for r in asyncio.run(go())]
    assert not overlaps and texts == [f"ID: people/{i}" for i in range(5)]


def test_dates():
    for text in ("1990-05-17", "02-29"):
        assert format_date(parse_date(text)) == text
    assert parse_date("--05-17") == {"month": 5, "day": 17}
    assert format_date({"year": 1990}) == "1990"

"""The contact fields the tools accept, and their mapping to the People API.

build_changes() turns tool arguments into the People API fields to write, and
describe() turns a People API person back into the same field names. Google
replaces every People API field it is sent as a whole, so build_changes()
starts from the contact as it is and carries over whatever was not asked to
change.
"""
import re
from datetime import date
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


class _Item(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)


class Entry(_Item):
    value: str = Field(min_length=1)
    type: Optional[str] = Field(None, description="Label, e.g. home, work, mobile or any custom text")


class Address(_Item):
    value: Optional[str] = Field(None, description="Whole address as one string; use this or the separate parts")
    street: Optional[str] = None
    extended: Optional[str] = Field(None, description="Apartment, suite or similar")
    city: Optional[str] = None
    region: Optional[str] = Field(None, description="State or province")
    postal_code: Optional[str] = None
    country: Optional[str] = None
    country_code: Optional[str] = Field(None, description="Two-letter country code")
    po_box: Optional[str] = None
    type: Optional[str] = Field(None, description="Label, e.g. home, work or any custom text")


class Relation(_Item):
    person: str = Field(min_length=1)
    type: Optional[str] = Field(None, description="e.g. spouse, child, friend, assistant or any custom text")


class Event(_Item):
    date: str = Field(description="YYYY-MM-DD, or MM-DD without a year")
    type: Optional[str] = Field(None, description="e.g. anniversary or any custom text")


class CustomField(_Item):
    key: str = Field(min_length=1)
    value: str = Field(min_length=1)


Clearable = Literal[
    'given_name', 'middle_name', 'family_name', 'prefix', 'suffix',
    'phonetic_given_name', 'phonetic_middle_name', 'phonetic_family_name',
    'nickname', 'company', 'job_title', 'department', 'emails', 'phones',
    'addresses', 'websites', 'relations', 'events', 'custom_fields',
    'birthday', 'notes', 'labels',
]

NAME_PARTS = {
    'given_name': 'givenName',
    'middle_name': 'middleName',
    'family_name': 'familyName',
    'prefix': 'honorificPrefix',
    'suffix': 'honorificSuffix',
    'phonetic_given_name': 'phoneticGivenName',
    'phonetic_middle_name': 'phoneticMiddleName',
    'phonetic_family_name': 'phoneticFamilyName',
}
# Set by Google or other apps; not offered as arguments, only carried over
OTHER_NAME_PARTS = ('phoneticFullName', 'phoneticHonorificPrefix', 'phoneticHonorificSuffix')

ORGANIZATION_PARTS = {'company': 'name', 'job_title': 'title', 'department': 'department'}

ADDRESS_PARTS = {
    'value': 'formattedValue',
    'street': 'streetAddress',
    'extended': 'extendedAddress',
    'city': 'city',
    'region': 'region',
    'postal_code': 'postalCode',
    'country': 'country',
    'country_code': 'countryCode',
    'po_box': 'poBox',
}

# list argument -> (People API field, {item key: People API key})
LISTS = {
    'emails': ('emailAddresses', {'value': 'value', 'type': 'type'}),
    'phones': ('phoneNumbers', {'value': 'value', 'type': 'type'}),
    'addresses': ('addresses', {**ADDRESS_PARTS, 'type': 'type'}),
    'websites': ('urls', {'value': 'value', 'type': 'type'}),
    'relations': ('relations', {'person': 'person', 'type': 'type'}),
    'events': ('events', {'date': 'date', 'type': 'type'}),
    'custom_fields': ('userDefined', {'key': 'key', 'value': 'value'}),
}

# single-value argument -> the list it sets the first entry of
PRIMARY = {'email': 'emails', 'phone': 'phones', 'address': 'addresses'}

# Output-only keys, which must not be sent back
READ_ONLY = ('metadata', 'formattedType', 'canonicalForm', 'displayNameLastFirst')


def parse_date(text: str) -> Dict[str, int]:
    match = re.fullmatch(r'(?:(\d{4})-|--)?(\d{1,2})-(\d{1,2})', text.strip())
    if not match:
        raise ValueError(f"'{text}' is not a date; use YYYY-MM-DD, or MM-DD without a year")
    year, month, day = (int(part or 0) for part in match.groups())
    try:
        date(year or 2000, month, day)  # 2000 is a leap year, so 02-29 is allowed
    except ValueError as e:
        raise ValueError(f"'{text}' is not a date: {e}") from None
    return {**({'year': year} if year else {}), 'month': month, 'day': day}


def format_date(value: Dict[str, int]) -> str:
    year, month, day = (value.get(k) or 0 for k in ('year', 'month', 'day'))
    if month and day:
        return f"{year:04}-{month:02}-{day:02}" if year else f"{month:02}-{day:02}"
    return f"{year:04}-{month:02}" if month else str(year)


def _writable(entry: Dict) -> Dict:
    return {k: v for k, v in entry.items() if k not in READ_ONLY}


def _first(person: Dict, field: str) -> Dict:
    return (person.get(field) or [{}])[0]


def _identity(name: str, item: Dict) -> Any:
    """What makes two entries of a list the same one, ignoring label and layout."""
    if name == 'events':
        return format_date(item.get('date') or {})
    keys = {'addresses': ('formattedValue',), 'relations': ('person',),
            'custom_fields': ('key', 'value')}.get(name, ('value',))
    return tuple(re.sub(r'[\s,]+', ' ', item.get(k) or '').strip() for k in keys)


def _build_list(name: str, items: List, current: List[Dict]) -> List[Dict]:
    keys = LISTS[name][1]
    built = []
    for item in items:
        # Tools pass validated models; the item models are optional for callers
        values = item.model_dump() if isinstance(item, BaseModel) else item
        entry = {keys[k]: v for k, v in values.items() if v}
        if name == 'events':
            entry['date'] = parse_date(entry['date'])
        if name == 'addresses':
            if not set(entry) - {'type'}:
                raise ValueError("an address needs a value or at least one part")
            if 'formattedValue' in entry and set(entry) - {'formattedValue', 'type'}:
                raise ValueError("give an address either as one value or as separate parts, not both")
        # An entry sent back unchanged keeps the details only Google holds,
        # such as the separate parts of an address.
        if name != 'addresses' or 'formattedValue' in entry:
            same = next((old for old in current
                         if _identity(name, old) == _identity(name, entry)), None)
            if same:
                if name == 'addresses':
                    del entry['formattedValue']  # keep Google's own line breaks
                entry = {**_writable(same), **entry}
        built.append(entry)
    return built


def build_changes(fields: Dict[str, Any], person: Dict) -> Dict[str, List[Dict]]:
    """Return {People API field: complete new content} for the fields given.

    Empty values count as not given; removing something takes `clear`. Labels
    and the star are memberships, which GoogleContactsService handles.

    Args:
        fields: Tool arguments (see Clearable, plus email/phone/address/clear)
        person: The contact as it is now, or {} for a new one
    """
    clear = set(fields.get('clear') or [])
    given = {k: v for k, v in fields.items() if k != 'clear' and v not in (None, '', [])}

    for single, plural in PRIMARY.items():
        if single in given and plural in given:
            raise ValueError(f"give {single} or {plural}, not both")
        if single in given and plural in clear:
            raise ValueError(f"cannot set {single} and clear {plural} at once")
    both = clear & set(given)
    if both:
        raise ValueError(f"cannot set and clear at once: {', '.join(sorted(both))}")

    changes: Dict[str, List[Dict]] = {}

    def touched(names) -> bool:
        return any(name in given or name in clear for name in names)

    if touched(NAME_PARTS):
        current = _first(person, 'names')
        name = {k: current[k] for k in (*NAME_PARTS.values(), *OTHER_NAME_PARTS) if current.get(k)}
        for arg, key in NAME_PARTS.items():
            if arg in clear:
                name.pop(key, None)
            elif arg in given:
                name[key] = given[arg]
        changes['names'] = [name] if name else []

    if touched(ORGANIZATION_PARTS):
        orgs = [_writable(o) for o in person.get('organizations') or []] or [{}]
        for arg, key in ORGANIZATION_PARTS.items():
            if arg in clear:
                orgs[0].pop(key, None)
            elif arg in given:
                orgs[0][key] = given[arg]
        # Drop the entry once nothing but its label or flags is left
        if not set(orgs[0]) - {'type', 'current'}:
            orgs = orgs[1:]
        changes['organizations'] = orgs

    for name, (field, _) in LISTS.items():
        if name in clear:
            changes[field] = []
        elif name in given:
            changes[field] = _build_list(name, given[name], person.get(field) or [])

    for single, plural in PRIMARY.items():
        if single not in given:
            continue
        field = LISTS[plural][0]
        current = person.get(field) or []
        first = {'value': given[single]}
        if current and current[0].get('type'):
            first['type'] = current[0]['type']
        changes[field] = (_build_list(plural, [first], current[:1])
                          + [_writable(entry) for entry in current[1:]])

    if 'nickname' in clear:
        changes['nicknames'] = []
    elif 'nickname' in given:
        rest = [_writable(entry) for entry in (person.get('nicknames') or [])[1:]]
        changes['nicknames'] = [{'value': given['nickname']}] + rest

    if 'birthday' in clear:
        changes['birthdays'] = []
    elif 'birthday' in given:
        changes['birthdays'] = [{'date': parse_date(given['birthday'])}]

    if 'notes' in clear:
        changes['biographies'] = []
    elif 'notes' in given:
        changes['biographies'] = [{'value': given['notes'], 'contentType': 'TEXT_PLAIN'}]

    return changes


def describe(person: Dict) -> Dict[str, Any]:
    """The contact's details under the names the tools use, leaving out empty ones."""
    details: Dict[str, Any] = {}
    name = _first(person, 'names')
    for arg, key in NAME_PARTS.items():
        details[arg] = name.get(key)
    details['nickname'] = _first(person, 'nicknames').get('value')

    organization = _first(person, 'organizations')
    for arg, key in ORGANIZATION_PARTS.items():
        details[arg] = organization.get(key)

    for arg, (field, _) in LISTS.items():
        items = []
        for entry in person.get(field) or []:
            if arg == 'addresses':
                text = entry.get('formattedValue') or ', '.join(
                    entry[k] for k in ADDRESS_PARTS.values() if entry.get(k))
                item = {'value': ', '.join(line.strip(' ,') for line in text.splitlines() if line.strip())}
            elif arg == 'events':
                item = {'date': format_date(entry.get('date') or {})}
            elif arg == 'custom_fields':
                item = {'key': entry.get('key'), 'value': entry.get('value')}
            elif arg == 'relations':
                item = {'person': entry.get('person')}
            else:
                item = {'value': entry.get('value')}
            if entry.get('type'):
                item['type'] = entry['type']
            items.append(item)
        details[arg] = items

    birthday = _first(person, 'birthdays')
    details['birthday'] = (format_date(birthday['date']) if birthday.get('date')
                           else birthday.get('text'))
    details['notes'] = _first(person, 'biographies').get('value')
    return {k: v for k, v in details.items() if v}

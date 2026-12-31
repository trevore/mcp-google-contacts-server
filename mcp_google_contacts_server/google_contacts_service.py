import json
import os
import re
import unicodedata
from typing import Dict, Iterator, List, Optional, Tuple, Union, Any
from pathlib import Path

from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from google.auth.transport.requests import Request
from googleapiclient.errors import HttpError

from mcp_google_contacts_server.config import config, log
from mcp_google_contacts_server.fields import build_changes, describe

def _plain(text: Optional[str]) -> str:
    """Text to compare in a search: no upper case and no accents."""
    decomposed = unicodedata.normalize('NFKD', (text or '').casefold())
    return ''.join(c for c in decomposed if not unicodedata.combining(c))

class GoogleContactsError(Exception):
    """Exception raised for errors in the Google Contacts service."""
    pass

class GoogleContactsService:
    """Service to interact with Google Contacts API."""

    # Upper bound on contacts fetched for client-side filtering/search.
    FETCH_CAP = 10000

    # Everything the tools can show or edit on a single contact. Listings read
    # only the name, nickname, company, email and phone.
    CONTACT_FIELDS = ('names,nicknames,organizations,emailAddresses,phoneNumbers,addresses,'
                      'urls,relations,events,userDefined,birthdays,biographies,memberships')

    MY_CONTACTS = 'contactGroups/myContacts'
    STARRED = 'contactGroups/starred'

    # Only what is saved in the contact, not what the person's own Google profile
    # says. Google mixes the two when this is left out.
    SAVED_ONLY = ['READ_SOURCE_TYPE_CONTACT']
    NO_DIRECTORY = ("this account has no access to a Google Workspace directory (403), "
                    "so nothing was searched")
    PROFILE_SOURCES = ('PROFILE', 'DOMAIN_PROFILE', 'ACCOUNT')

    def _paged(self, make_request, item_key: str, max_results: int) -> List[Dict]:
        """Collect up to max_results items across all response pages.

        Args:
            make_request: Callable taking a page token (or None) and returning
                an unexecuted googleapiclient request.
            item_key: Response key holding the list of items.
            max_results: Stop once this many items are collected.
        """
        items: List[Dict] = []
        page_token = None
        while True:
            response = make_request(page_token).execute()
            items.extend(response.get(item_key, []))
            page_token = response.get('nextPageToken')
            if not page_token or len(items) >= max_results:
                return items[:max_results]

    def __init__(self, credentials_info: Optional[Dict[str, Any]] = None, token_path: Optional[Path] = None):
        """Initialize the Google Contacts service with credentials info.
        
        Args:
            credentials_info: OAuth client credentials information
            token_path: Path to store the token file
        """
        self.credentials_info = credentials_info
        self.token_path = token_path or config.token_path
        self.service = self._authenticate()
    
    @classmethod
    def from_file(cls, credentials_path: Union[str, Path], token_path: Optional[Path] = None) -> 'GoogleContactsService':
        """Create service instance from a credentials file.
        
        Args:
            credentials_path: Path to the credentials.json file
            token_path: Optional custom path to store the token
            
        Returns:
            Configured GoogleContactsService instance
            
        Raises:
            GoogleContactsError: If credentials file cannot be read
        """
        try:
            # Load the credentials from the provided file
            with open(credentials_path, 'r') as file:
                credentials_info = json.load(file)
            
            return cls(credentials_info, token_path)
        except (FileNotFoundError, json.JSONDecodeError, IOError) as e:
            raise GoogleContactsError(f"Failed to load credentials from {credentials_path}: {str(e)}")
    
    @classmethod
    def from_env(cls, token_path: Optional[Path] = None) -> 'GoogleContactsService':
        """Create service instance from environment variables.
        
        Args:
            token_path: Optional custom path to store the token
            
        Returns:
            Configured GoogleContactsService instance
            
        Raises:
            GoogleContactsError: If required environment variables are missing
        """
        client_id = os.environ.get("GOOGLE_CLIENT_ID") or config.google_client_id
        client_secret = os.environ.get("GOOGLE_CLIENT_SECRET") or config.google_client_secret
        
        if not client_id or not client_secret:
            raise GoogleContactsError(
                "Missing Google API credentials. Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET "
                "environment variables or provide a credentials file."
            )
        
        # Build credentials info from environment variables
        credentials_info = {
            "installed": {
                "client_id": client_id,
                "client_secret": client_secret,
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
                "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
                "redirect_uris": ["urn:ietf:wg:oauth:2.0:oob", "http://localhost"]
            }
        }
        
        return cls(credentials_info, token_path)
    
    def _authenticate(self):
        """Authenticate with Google using credentials info.

        Returns:
            Authenticated Google service client

        Raises:
            GoogleContactsError: If authentication fails
        """
        try:
            creds = self._load_credentials()
            changed = False

            # A refresh token alone (env-minted creds, or an expired cached
            # token) is enough to get a fresh access token without a browser.
            if creds and not creds.valid and creds.refresh_token:
                try:
                    creds.refresh(Request())
                    changed = True
                except Exception as e:
                    log(f"Token refresh failed: {e}")
                    creds = None

            if not creds or not creds.valid:
                creds = self._run_interactive_flow()
                changed = True

            if changed:
                try:
                    self._save_credentials(creds)
                except OSError as e:
                    # A full disk is no reason to refuse work: these credentials are good, and
                    # the file still holds the refresh token.
                    log(f"Could not save the token: {e}")

            # Build and return the Google Contacts service
            return build('people', 'v1', credentials=creds)

        except GoogleContactsError:
            raise
        except Exception as e:
            raise GoogleContactsError(f"Authentication failed: {str(e)}")

    def _load_credentials(self) -> Optional[Credentials]:
        """Load credentials from the token file, else mint from a refresh token in env.

        A cached token whose scopes no longer cover config.scopes is discarded,
        so a scope addition forces re-auth instead of silent 403s.
        """
        if self.token_path.exists():
            with open(self.token_path, 'r') as token_file:
                info = json.load(token_file)
            saved_scopes = set(info.get('scopes') or [])
            if set(config.scopes).issubset(saved_scopes):
                return Credentials.from_authorized_user_info(info, config.scopes)
            log("Cached token is missing newly required scopes; re-authenticating.")

        refresh_token = os.environ.get("GOOGLE_REFRESH_TOKEN") or config.google_refresh_token
        if refresh_token and self.credentials_info:
            client_conf = (self.credentials_info.get("installed")
                           or self.credentials_info.get("web") or {})
            return Credentials(
                None,  # No access token initially
                refresh_token=refresh_token,
                token_uri="https://oauth2.googleapis.com/token",
                client_id=client_conf.get("client_id"),
                client_secret=client_conf.get("client_secret"),
                scopes=config.scopes
            )
        return None

    def _run_interactive_flow(self) -> Credentials:
        """Run the browser OAuth consent flow, or fail fast where none can exist."""
        if os.environ.get("MCP_NONINTERACTIVE"):
            raise GoogleContactsError(
                "No valid credentials and interactive auth is disabled "
                "(MCP_NONINTERACTIVE is set). Mount a valid token.json or set "
                "GOOGLE_REFRESH_TOKEN."
            )
        if not self.credentials_info:
            raise GoogleContactsError(
                "No valid credentials found and no credentials info provided for authentication."
            )
        flow = InstalledAppFlow.from_client_config(self.credentials_info, config.scopes)
        return flow.run_local_server(port=0)

    def _save_credentials(self, creds: Credentials) -> None:
        # Owner-only perms on dir and file; the file holds a long-lived refresh
        # token. Never log the token itself.
        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.token_path.parent, 0o700)
        except OSError:
            pass
        # Written next to the token and then moved over it: a full disk or a kill
        # halfway must not leave a broken file where the only live token was.
        temporary = self.token_path.with_name(self.token_path.name + '.tmp')
        temporary.unlink(missing_ok=True)
        with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as token:
            token.write(creds.to_json())
            token.flush()
            os.fsync(token.fileno())
        os.replace(temporary, self.token_path)
        log("New credentials obtained and saved.")
    
    def list_contacts(self, name_filter: Optional[str] = None, 
                     max_results: int = None) -> List[Dict[str, Any]]:
        """List contacts, optionally filtering by name.
        
        Args:
            name_filter: Optional filter to find contacts by name
            max_results: Maximum number of results to return
            
        Returns:
            List of contact dictionaries
            
        Raises:
            GoogleContactsError: If API request fails
        """
        max_results = max_results or config.default_max_results

        try:
            # A name filter is applied client-side, so matches can hide deep in
            # the list — scan up to the fetch cap instead of max_results pages.
            fetch_cap = self.FETCH_CAP if name_filter else max_results
            people = self._paged(
                lambda page_token: self.service.people().connections().list(
                    resourceName='people/me',
                    pageSize=min(fetch_cap, 1000),
                    personFields='names,nicknames,organizations,emailAddresses,phoneNumbers',
                    sortOrder='FIRST_NAME_ASCENDING',
                    pageToken=page_token
                ),
                'connections',
                fetch_cap
            )

            contacts = []
            for person in people:
                contact = self._format_contact(person)
                name = contact['displayName'] or contact['company']
                if name_filter and _plain(name_filter) not in _plain(name):
                    continue
                contacts.append(contact)
                if len(contacts) >= max_results:
                    break

            return contacts

        except HttpError as error:
            raise GoogleContactsError(f"Error listing contacts: {error}")
    
    def get_contact(self, identifier: str) -> Dict[str, Any]:
        """Get a contact with all its details, by resource name or email.
        
        Args:
            identifier: Resource name (people/* or otherContacts/*) or email address
            
        Returns:
            Contact dictionary
            
        Raises:
            GoogleContactsError: If contact cannot be found or API request fails
        """
        others = []
        try:
            if not identifier.startswith('people/'):
                # An email address, or an entry of 'Other contacts', which
                # Google offers no way to read one by one
                match, *others = [
                    c for c in self._everyone() if c['resourceName'] == identifier
                    or identifier.casefold() in (e['value'].casefold() for e in c['emails'])
                ] or [None]
                if not match:
                    raise GoogleContactsError(f"No contact found for {identifier}")
                if self.is_other(match):
                    return {**match, 'same_email': others}
                identifier = match['resourceName']

            person = self.service.people().get(
                resourceName=identifier,
                personFields=self.CONTACT_FIELDS
            ).execute()
            saved, profile = self._split_profile(person)
            contact = self._format_details(saved)
            contact['profile'] = self._not_in(describe(profile), contact)
            contact['same_email'] = others
            return contact
        
        except HttpError as error:
            raise GoogleContactsError(f"Error getting contact: {error}")

    @classmethod
    def _split_profile(cls, person: Dict) -> Tuple[Dict, Dict]:
        """The person as saved in the contact, and what comes from their Google profile."""
        def is_profile(entry: Any) -> bool:
            return (isinstance(entry, dict) and entry.get('metadata', {}).get('source', {})
                    .get('type') in cls.PROFILE_SOURCES)

        saved, profile = {}, {}
        for field, value in person.items():
            if not isinstance(value, list):
                saved[field] = value
                continue
            saved[field] = [entry for entry in value if not is_profile(entry)]
            profile[field] = [entry for entry in value if is_profile(entry)]
        return saved, profile

    @staticmethod
    def _not_in(details: Dict[str, Any], contact: Dict[str, Any]) -> Dict[str, Any]:
        """The details that the contact does not already have, whatever their label."""
        def unlabelled(item: Dict) -> Dict:
            return {k: v for k, v in item.items() if k != 'type'}

        extra = {}
        for key, value in details.items():
            if isinstance(value, list):
                known = [unlabelled(item) for item in contact.get(key) or []]
                value = [item for item in value if unlabelled(item) not in known]
            elif value == contact.get(key):
                continue
            if value:
                extra[key] = value
        return extra
    
    def create_contact(self, **fields: Any) -> Dict:
        """Create a new contact.

        Args:
            fields: See fields.build_changes, plus labels and starred
        """
        try:
            body = self._changes(fields, {})
            person = self.service.people().createContact(
                personFields=self.CONTACT_FIELDS,
                sources=self.SAVED_ONLY,
                body=body
            ).execute()
            return self._format_details(person, written=True)
        
        except ValueError as error:
            raise GoogleContactsError(str(error))
        except HttpError as error:
            raise GoogleContactsError(f"Error creating contact: {error}")

    def update_contact(self, resource_name: str, **fields: Any) -> Dict:
        """Update an existing contact. Only the fields given are changed.

        An entry of 'Other contacts' cannot be edited in place, so it is saved
        to My Contacts first; without any fields, that is all that happens.

        Args:
            resource_name: Contact resource name (people/* or otherContacts/*)
            fields: See fields.build_changes, plus labels and starred

        Returns:
            The updated contact, with the contact as it was under 'previous'
        """
        note = ''
        try:
            saving = resource_name.startswith('otherContacts/')
            if saving:
                # Reject bad fields before saving anything
                build_changes(fields, {})
                self._clean_labels(fields.get('labels') or [])
                resource_name = self.service.otherContacts().copyOtherContactToMyContactsGroup(
                    resourceName=resource_name,
                    body={'copyMask': 'names,emailAddresses,phoneNumbers'}
                ).execute()['resourceName']
                note = f" (the entry is saved in the contacts now, as {resource_name}; use that ID)"

            # Not the person's own Google profile, whose details would otherwise
            # be copied into the contact
            person = self.service.people().get(
                resourceName=resource_name,
                personFields=self.CONTACT_FIELDS + ',metadata',
                sources=self.SAVED_ONLY
            ).execute()

            changes = self._changes(fields, person)
            if not changes:
                if saving:
                    return self._format_details(person, written=True)
                raise GoogleContactsError("Nothing to update: no fields were given")

            previous = self._format_details(person)
            # The etag makes Google refuse the update if the contact changed meanwhile
            updated = self.service.people().updateContact(
                resourceName=resource_name,
                updatePersonFields=','.join(changes),
                personFields=self.CONTACT_FIELDS,
                sources=self.SAVED_ONLY,
                body={
                    'resourceName': resource_name,
                    'etag': person.get('etag'),
                    'metadata': {'sources': person.get('metadata', {}).get('sources', [])},
                    **changes
                }
            ).execute()
            return {**self._format_details(updated, written=True), 'previous': previous}
        
        except GoogleContactsError:
            raise
        except ValueError as error:
            raise GoogleContactsError(f"{error}{note}")
        except Exception as error:  # also a lost connection, which must not hide the note
            raise GoogleContactsError(f"Error updating contact: {error}{note}")

    def _changes(self, fields: Dict[str, Any], person: Dict) -> Dict[str, List[Dict]]:
        """People API fields to write, including memberships."""
        changes = build_changes(fields, person)
        labels = fields.get('labels') or None
        if 'labels' in (fields.get('clear') or []):
            labels = []
        memberships = self._memberships(labels, fields.get('starred'), person)
        if memberships is not None:
            changes['memberships'] = [
                {'contactGroupMembership': {'contactGroupResourceName': group}}
                for group in memberships
            ]
        return changes

    @staticmethod
    def _clean_labels(labels: List[str]) -> List[str]:
        labels = [label.strip() for label in labels]
        if not all(labels):
            raise ValueError("a label cannot be blank")
        return labels

    @staticmethod
    def _group_names(person: Dict) -> List[str]:
        """Resource names of the contact groups the person is in."""
        return [m['contactGroupMembership']['contactGroupResourceName']
                for m in person.get('memberships', []) if m.get('contactGroupMembership')]

    def _labels(self) -> Dict[str, str]:
        """Map the user's own labels, by resource name, to their names."""
        groups = self._paged(
            lambda page_token: self.service.contactGroups().list(
                pageSize=1000, groupFields='name,groupType', pageToken=page_token
            ),
            'contactGroups',
            self.FETCH_CAP
        )
        return {g['resourceName']: g['name'] for g in groups
                if g.get('groupType') == 'USER_CONTACT_GROUP'}

    def _memberships(self, labels: Optional[List[str]], starred: Optional[bool],
                     person: Dict) -> Optional[List[str]]:
        """The groups the contact should be in, or None to leave them alone.

        Labels are the user's own groups; a label that does not exist yet is
        created. My Contacts and other system groups are kept as they are.
        """
        if labels is None and starred is None:
            return None
        groups = self._group_names(person) or [self.MY_CONTACTS]

        if labels is not None:
            labels = self._clean_labels(labels)
            existing = self._labels()
            by_name = {name.casefold(): group for group, name in existing.items()}
            groups = [group for group in groups if group not in existing]
            for label in labels:
                if label.casefold() not in by_name:
                    created = self.service.contactGroups().create(
                        body={'contactGroup': {'name': label}}
                    ).execute()
                    by_name[label.casefold()] = created['resourceName']
                groups.append(by_name[label.casefold()])

        if starred is not None:
            groups = [group for group in groups if group != self.STARRED]
            if starred:
                groups.append(self.STARRED)
        return list(dict.fromkeys(groups))

    def _format_details(self, person: Dict, written: bool = False) -> Dict[str, Any]:
        """Format a person with every detail, on top of the listing's fields.

        Args:
            person: The person as Google returned it
            written: Whether this is the result of a write. Looking up the names of
                its labels is a call of its own, and when that fails the write still
                happened and must not be reported as failed.
        """
        contact = {**self._format_contact(person), **describe(person)}
        groups = self._group_names(person)
        if self.STARRED in groups:
            contact['starred'] = True
        if set(groups) - {self.MY_CONTACTS, self.STARRED}:
            try:
                names = self._labels()
                contact['labels'] = [names[group] for group in groups if group in names]
            except Exception:
                if not written:
                    raise
                contact['labels'] = ['(saved, but their names could not be read back)']
        return contact
    
    def delete_contact(self, resource_name: str) -> Dict:
        """Delete a contact by resource name."""
        try:
            self.service.people().deleteContact(
                resourceName=resource_name
            ).execute()
            
            return {'success': True, 'resourceName': resource_name}
        
        except HttpError as error:
            raise GoogleContactsError(f"Error deleting contact: {error}")
    
    def list_directory_people(self, query: Optional[str] = None, max_results: int = 50) -> List[Dict]:
        """List people from the Google Workspace directory.
        
        Args:
            query: Optional search query to filter directory results
            max_results: Maximum number of results to return
            
        Returns:
            List of formatted directory contact dictionaries
        """
        try:
            directory_fields = 'names,emailAddresses,organizations,phoneNumbers'
            sources = ['DIRECTORY_SOURCE_TYPE_DOMAIN_CONTACT', 'DIRECTORY_SOURCE_TYPE_DOMAIN_PROFILE']

            # Build the request, with or without a query
            if query:
                def make_request(page_token):
                    return self.service.people().searchDirectoryPeople(
                        query=query,
                        readMask=directory_fields,
                        sources=sources,
                        pageSize=min(max_results, 500),
                        pageToken=page_token
                    )
            else:
                def make_request(page_token):
                    return self.service.people().listDirectoryPeople(
                        readMask=directory_fields,
                        sources=sources,
                        pageSize=min(max_results, 1000),
                        pageToken=page_token
                    )

            people = self._paged(make_request, 'people', max_results)
            return [self._format_directory_person(person) for person in people]

        except HttpError as error:
            if error.resp.status == 403:
                raise GoogleContactsError(self.NO_DIRECTORY)
            raise GoogleContactsError(f"Error listing directory people: {error}")
    
    def search_directory(self, query: str, max_results: int = 20) -> List[Dict]:
        """Search for people in the Google Workspace directory.
        
        This is a more focused search function that uses the searchDirectoryPeople endpoint.
        
        Args:
            query: Search query to find specific users
            max_results: Maximum number of results to return
            
        Returns:
            List of matching directory contact dictionaries
        """
        try:
            people = self._paged(
                lambda page_token: self.service.people().searchDirectoryPeople(
                    query=query,
                    readMask='names,emailAddresses,organizations,phoneNumbers',
                    sources=['DIRECTORY_SOURCE_TYPE_DOMAIN_CONTACT', 'DIRECTORY_SOURCE_TYPE_DOMAIN_PROFILE'],
                    pageSize=min(max_results, 500),
                    pageToken=page_token
                ),
                'people',
                max_results
            )
            return [self._format_directory_person(person) for person in people]

        except HttpError as error:
            if error.resp.status == 403:
                raise GoogleContactsError(self.NO_DIRECTORY)
            raise GoogleContactsError(f"Error searching directory: {error}")
    
    @staticmethod
    def is_other(contact: Dict) -> bool:
        """Whether a formatted contact is an unsaved 'Other contacts' entry."""
        return (contact.get('resourceName') or '').startswith('otherContacts/')

    def _everyone(self) -> Iterator[Dict]:
        """All saved contacts, then all of 'Other contacts'.

        Google keeps the people it collected from email in that second list. Its
        website searches both at once, so anything looking for a person must too.
        """
        yield from self.list_contacts(max_results=self.FETCH_CAP)
        yield from self.get_other_contacts(max_results=self.FETCH_CAP)

    @staticmethod
    def _phone_key(text: str) -> str:
        """Digits that identify a phone number, whatever its layout or country prefix."""
        return re.sub(r'\D', '', text)[-9:]

    def search_contacts(self, query: str) -> List[Dict]:
        """Find saved and 'Other' contacts by name, nickname, company, email or phone number."""
        words = _plain(query).split()
        is_phone = re.fullmatch(r'[\d\s()+./-]+', query) is not None
        digits = self._phone_key(query) if is_phone else ''

        def matches(contact: Dict) -> bool:
            phones = [entry['value'] for entry in contact['phones']]
            text = _plain(' '.join([contact['displayName'], contact['nickname'], contact['company'],
                                    *(e['value'] for e in contact['emails']), *phones]))
            return (all(word in text for word in words)
                    or len(digits) >= 5 and any(digits in self._phone_key(p) for p in phones))

        return [contact for contact in self._everyone() if matches(contact)] if words else []

    def find_same(self, fields: Dict[str, Any]) -> List[Dict]:
        """Contacts sharing the name, an email or a phone number with a new contact's fields."""
        def values(single: str, plural: str) -> List[str]:
            found = [fields.get(single)] + [
                e['value'] if isinstance(e, dict) else e.value for e in fields.get(plural) or []]
            return [value for value in found if value]

        def name_key(given: Optional[str], family: Optional[str]) -> str:
            return ' '.join(f"{given or ''} {family or ''}".casefold().split())

        name = name_key(fields.get('given_name'), fields.get('family_name'))
        # A first name alone says too little
        name = name if ' ' in name else None
        emails = {value.strip().casefold() for value in values('email', 'emails')}
        phones = {key for key in map(self._phone_key, values('phone', 'phones')) if len(key) >= 7}
        if not (name or emails or phones):
            return []

        return [c for c in self._everyone()
                if name and name in (name_key(c['givenName'], c['familyName']),
                                     name_key(c['displayName'], None))
                or emails & {e['value'].strip().casefold() for e in c['emails']}
                or phones & {self._phone_key(e['value']) for e in c['phones']}]

    def get_other_contacts(self, max_results: int = 100) -> List[Dict]:
        """Get contacts from the 'Other contacts' section of Google Contacts.
        
        These are contacts that the user has interacted with but has not added to their contacts.
        
        Args:
            max_results: Maximum number of results to return
            
        Returns:
            List of other contact dictionaries
        """
        try:
            other_contacts = self._paged(
                lambda page_token: self.service.otherContacts().list(
                    readMask='names,emailAddresses,phoneNumbers',
                    pageSize=min(max_results, 1000),
                    pageToken=page_token
                ),
                'otherContacts',
                max_results
            )
            return [self._format_contact(person) for person in other_contacts]

        except HttpError as error:
            raise GoogleContactsError(f"Error getting other contacts: {error}")
    
    def _format_contact(self, person: Dict) -> Dict:
        """Format a Google People API person object into a simplified contact."""
        names = person.get('names', [])
        emails = person.get('emailAddresses', [])
        phones = person.get('phoneNumbers', [])
        
        given_name = names[0].get('givenName', '') if names else ''
        family_name = names[0].get('familyName', '') if names else ''
        display_name = names[0].get('displayName', '') if names else f"{given_name} {family_name}".strip()
        
        def entries(items: List[Dict]) -> List[Dict]:
            return [{k: item[k] for k in ('value', 'type') if item.get(k)}
                    for item in items if item.get('value')]

        return {
            'resourceName': person.get('resourceName'),
            'givenName': given_name,
            'familyName': family_name,
            'displayName': display_name,
            'nickname': (person.get('nicknames') or [{}])[0].get('value', ''),
            'company': (person.get('organizations') or [{}])[0].get('name', ''),
            'email': emails[0].get('value') if emails else None,
            'phone': phones[0].get('value') if phones else None,
            'emails': entries(emails),
            'phones': entries(phones)
        }
    
    def _format_directory_person(self, person: Dict) -> Dict:
        """Format a Google Directory API person object into a simplified contact.
        
        This handles the specific format of directory contacts which may have different
        organization and other fields compared to regular contacts.
        """
        names = person.get('names', [])
        emails = person.get('emailAddresses', [])
        phones = person.get('phoneNumbers', [])
        orgs = person.get('organizations', [])
        
        given_name = names[0].get('givenName', '') if names else ''
        family_name = names[0].get('familyName', '') if names else ''
        display_name = names[0].get('displayName', '') if names else f"{given_name} {family_name}".strip()
        
        # Get organization details - these are often present in directory entries
        department = ''
        job_title = ''
        if orgs:
            department = orgs[0].get('department', '')
            job_title = orgs[0].get('title', '')
        
        return {
            'resourceName': person.get('resourceName'),
            'givenName': given_name,
            'familyName': family_name,
            'displayName': display_name,
            'email': emails[0].get('value') if emails else None,
            'phone': phones[0].get('value') if phones else None,
            'department': department,
            'jobTitle': job_title
        }

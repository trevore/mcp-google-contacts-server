import json
import os
from typing import Dict, List, Optional, Union, Any
from pathlib import Path

from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from google.auth.transport.requests import Request
from googleapiclient.errors import HttpError

from mcp_google_contacts_server.config import config, log

class GoogleContactsError(Exception):
    """Exception raised for errors in the Google Contacts service."""
    pass

class GoogleContactsService:
    """Service to interact with Google Contacts API."""

    # Upper bound on contacts fetched for client-side filtering/search.
    FETCH_CAP = 10000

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
                self._save_credentials(creds)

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
        with open(self.token_path, 'w') as token:
            token.write(creds.to_json())
        try:
            os.chmod(self.token_path, 0o600)
        except OSError:
            pass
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
                    personFields='names,emailAddresses,phoneNumbers',
                    sortOrder='FIRST_NAME_ASCENDING',
                    pageToken=page_token
                ),
                'connections',
                fetch_cap
            )

            contacts = []
            for person in people:
                contact = self._format_contact(person)
                if name_filter and name_filter.lower() not in contact['displayName'].lower():
                    continue
                contacts.append(contact)
                if len(contacts) >= max_results:
                    break

            return contacts

        except HttpError as error:
            raise GoogleContactsError(f"Error listing contacts: {error}")
    
    def get_contact(self, identifier: str, include_email: bool = True, 
                   use_directory_api: bool = False) -> Dict[str, Any]:
        """Get a contact by resource name or email.
        
        Args:
            identifier: Resource name (people/*) or email address
            include_email: Whether to include email addresses
            use_directory_api: Whether to try the directory API as well
            
        Returns:
            Contact dictionary
            
        Raises:
            GoogleContactsError: If contact cannot be found or API request fails
        """
        try:
            if identifier.startswith('people/'):
                # Determine which API to use based on parameters
                if use_directory_api:
                    # Directory contacts carry organization info
                    try:
                        person = self.service.people().get(
                            resourceName=identifier,
                            personFields='names,emailAddresses,phoneNumbers,organizations'
                        ).execute()
                    except HttpError:
                        # Fall back to the plain field set if organizations is not readable
                        person = self.service.people().get(
                            resourceName=identifier,
                            personFields='names,emailAddresses,phoneNumbers'
                        ).execute()
                else:
                    # Standard contacts API
                    person = self.service.people().get(
                        resourceName=identifier,
                        personFields='names,emailAddresses,phoneNumbers'
                    ).execute()
                
                return self._format_contact(person)
            else:
                # Assume it's an email address and search for it
                contacts = self.list_contacts(max_results=self.FETCH_CAP)
                for contact in contacts:
                    if contact.get('email') == identifier:
                        return contact
                
                # If not found in regular contacts, try directory
                if use_directory_api:
                    directory_users = self.list_directory_people(query=identifier, max_results=1)
                    if directory_users:
                        return directory_users[0]
                
                raise GoogleContactsError(f"Contact with email {identifier} not found")
        
        except HttpError as error:
            raise GoogleContactsError(f"Error getting contact: {error}")
    
    def create_contact(self, given_name: str, family_name: Optional[str] = None, 
                       email: Optional[str] = None, phone: Optional[str] = None) -> Dict:
        """Create a new contact."""
        try:
            contact_body = {
                'names': [
                    {
                        'givenName': given_name,
                        'familyName': family_name or ''
                    }
                ]
            }
            
            if email:
                contact_body['emailAddresses'] = [{'value': email}]
            
            if phone:
                contact_body['phoneNumbers'] = [{'value': phone}]
            
            person = self.service.people().createContact(
                body=contact_body
            ).execute()
            
            return self._format_contact(person)
        
        except HttpError as error:
            raise GoogleContactsError(f"Error creating contact: {error}")
    
    @staticmethod
    def _slim_entries(entries: List[Dict]) -> List[Dict]:
        """Strip API metadata from email/phone entries, keeping value and type."""
        slim = []
        for entry in entries:
            if not entry.get('value'):
                continue
            slimmed = {'value': entry['value']}
            if entry.get('type'):
                slimmed['type'] = entry['type']
            slim.append(slimmed)
        return slim

    def update_contact(self, resource_name: str, given_name: Optional[str] = None,
                      family_name: Optional[str] = None, email: Optional[str] = None,
                      phone: Optional[str] = None) -> Dict:
        """Update an existing contact.

        email/phone replace the contact's primary entry; any additional
        emails/phones on the contact are preserved.
        """
        try:
            # Get the etag for the contact first
            person = self.service.people().get(
                resourceName=resource_name,
                personFields='names,emailAddresses,phoneNumbers'
            ).execute()
            
            etag = person.get('etag')
            
            # Prepare update masks and body
            update_person = {'etag': etag, 'resourceName': resource_name}
            update_fields = []
            
            # Update name if provided
            if given_name or family_name:
                current_name = person.get('names', [{}])[0]
                update_person['names'] = [{
                    'givenName': given_name if given_name is not None else current_name.get('givenName', ''),
                    'familyName': family_name if family_name is not None else current_name.get('familyName', '')
                }]
                update_fields.append('names')
            
            # Update primary email if provided, preserving additional entries
            if email:
                rest = self._slim_entries(person.get('emailAddresses', [])[1:])
                update_person['emailAddresses'] = [{'value': email}] + rest
                update_fields.append('emailAddresses')

            # Update primary phone if provided, preserving additional entries
            if phone:
                rest = self._slim_entries(person.get('phoneNumbers', [])[1:])
                update_person['phoneNumbers'] = [{'value': phone}] + rest
                update_fields.append('phoneNumbers')
            
            # Execute update
            if update_fields:
                updated_person = self.service.people().updateContact(
                    resourceName=resource_name,
                    updatePersonFields=','.join(update_fields),
                    body=update_person
                ).execute()
                
                return self._format_contact(updated_person)
            else:
                return self._format_contact(person)
        
        except HttpError as error:
            raise GoogleContactsError(f"Error updating contact: {error}")
    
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
            # Handle gracefully if not a Google Workspace account
            if error.resp.status == 403:
                log("Directory API access forbidden. This may not be a Google Workspace account.")
                return []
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
                log("Directory search access forbidden. This may not be a Google Workspace account.")
                return []
            raise GoogleContactsError(f"Error searching directory: {error}")
    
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
        
        return {
            'resourceName': person.get('resourceName'),
            'givenName': given_name,
            'familyName': family_name,
            'displayName': display_name,
            'email': emails[0].get('value') if emails else None,
            'phone': phones[0].get('value') if phones else None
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

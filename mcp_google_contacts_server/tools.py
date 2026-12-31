"""MCP tools implementation for Google Contacts.

Tools are deliberately synchronous (`def`, not `async def`): the Google API
client is blocking, and FastMCP runs sync tools in a worker thread so a slow
Google call doesn't stall the event loop for concurrent requests.

They still run one at a time (`one_at_a_time`): they share one Google client,
whose single connection is not thread-safe. Two calls at once could get each
other's answers, and two creates could both miss the other as a duplicate.
"""
import functools
import threading
from typing import Dict, List, Optional, Any, Union
from fastmcp import FastMCP
import traceback

from mcp_google_contacts_server.google_contacts_service import GoogleContactsService, GoogleContactsError
from mcp_google_contacts_server.formatters import format_contact, format_contacts_list, format_directory_people
from mcp_google_contacts_server.config import config, log
from mcp_google_contacts_server.fields import (
    Address, Clearable, CustomField, Entry, Event, Relation
)

# Global service instance
contacts_service = None

_tool_lock = threading.Lock()

def one_at_a_time(tool):
    """Make a tool wait until no other tool is using the Google client."""
    @functools.wraps(tool)
    def wrapper(*args, **kwargs):
        with _tool_lock:
            return tool(*args, **kwargs)
    return wrapper

def cut(items: List, max_results: int, format_items) -> str:
    """Format at most max_results items, and say so when there were more.

    Args:
        items: What was found; one more than max_results is enough
        max_results: How many to show
        format_items: Formatter for the list
    """
    text = format_items(items[:max_results])
    if len(items) > max_results:
        text += f"\nThere are more than these {max_results}; raise max_results to see them."
    return text

SERVICE_UNAVAILABLE = ("Error: Google Contacts service is not available. "
                       "Please check your credentials.")

def init_service() -> Optional[GoogleContactsService]:
    """Initialize and return a Google Contacts service instance.
    
    Returns:
        GoogleContactsService instance or None if initialization fails
    """
    global contacts_service
    
    if contacts_service:
        return contacts_service
    
    try:
        # First try environment variables
        try:
            contacts_service = GoogleContactsService.from_env()
            log("Successfully loaded credentials from environment variables.")
            return contacts_service
        except GoogleContactsError:
            pass
            
        # Then try default file locations
        for path in config.credentials_paths:
            if path.exists():
                try:
                    log(f"Found credentials file at {path}")
                    contacts_service = GoogleContactsService.from_file(path)
                    log("Successfully loaded credentials from file.")
                    return contacts_service
                except GoogleContactsError as e:
                    log(f"Error with credentials at {path}: {e}")
                    continue
                
        log("No valid credentials found. Please provide credentials to use Google Contacts.")
        return None
        
    except Exception as e:
        log(f"Error initializing Google Contacts service: {str(e)}")
        traceback.print_exc()
        return None

def register_tools(mcp: FastMCP) -> None:
    """Register all Google Contacts tools with the MCP server.
    
    Args:
        mcp: FastMCP server instance
    """
    
    @mcp.tool()
    @one_at_a_time
    def list_contacts(name_filter: Optional[str] = None, max_results: int = 100) -> str:
        """List all contacts or filter by name.
        
        Args:
            name_filter: Optional filter to find contacts by name
            max_results: Maximum number of results to return (default: 100)
        """
        service = init_service()
        if not service:
            return SERVICE_UNAVAILABLE

        try:
            max_results = max_results or config.default_max_results
            contacts = service.list_contacts(name_filter, max_results + 1)
            return cut(contacts, max_results, format_contacts_list)
        except Exception as e:
            return f"Error: Failed to list contacts - {str(e)}"

    @mcp.tool()
    @one_at_a_time
    def get_contact(identifier: str) -> str:
        """Get a contact with all its details, by resource name or email.
        
        Args:
            identifier: Resource name (people/* or otherContacts/*) or email address
        """
        service = init_service()
        if not service:
            return SERVICE_UNAVAILABLE

        try:
            contact = service.get_contact(identifier)
            return format_contact(contact)
        except Exception as e:
            return f"Error: Failed to get contact - {str(e)}"

    @mcp.tool()
    @one_at_a_time
    def create_contact(
        given_name: str,
        middle_name: Optional[str] = None,
        family_name: Optional[str] = None,
        prefix: Optional[str] = None,
        suffix: Optional[str] = None,
        phonetic_given_name: Optional[str] = None,
        phonetic_middle_name: Optional[str] = None,
        phonetic_family_name: Optional[str] = None,
        nickname: Optional[str] = None,
        company: Optional[str] = None,
        job_title: Optional[str] = None,
        department: Optional[str] = None,
        email: Optional[str] = None,
        phone: Optional[str] = None,
        address: Optional[str] = None,
        emails: Optional[List[Entry]] = None,
        phones: Optional[List[Entry]] = None,
        addresses: Optional[List[Address]] = None,
        websites: Optional[List[Entry]] = None,
        relations: Optional[List[Relation]] = None,
        events: Optional[List[Event]] = None,
        custom_fields: Optional[List[CustomField]] = None,
        birthday: Optional[str] = None,
        notes: Optional[str] = None,
        labels: Optional[List[str]] = None,
        starred: Optional[bool] = None,
        allow_duplicate: bool = False,
    ) -> str:
        """Create a new contact.

        If someone with the same name, email or phone number is already there,
        nothing is created and the existing entries are returned instead.
        
        Args:
            given_name: First name
            middle_name: Middle name
            family_name: Last name
            prefix: Name prefix, e.g. Dr.
            suffix: Name suffix, e.g. Jr.
            phonetic_given_name: First name as it sounds
            phonetic_middle_name: Middle name as it sounds
            phonetic_family_name: Last name as it sounds
            nickname: Nickname
            company: Company or organization
            job_title: Job title
            department: Department
            email: Email address; for several or labelled ones use emails
            phone: Phone number; for several or labelled ones use phones
            address: Postal address as one string; for several or labelled ones use addresses
            emails: Email addresses
            phones: Phone numbers
            addresses: Postal addresses
            websites: Websites
            relations: Related people
            events: Dates other than the birthday
            custom_fields: Custom fields
            birthday: YYYY-MM-DD, or MM-DD without a year
            notes: Plain-text notes
            labels: Names of labels (contact groups); a new name creates that label
            starred: Whether the contact is starred
            allow_duplicate: Create it even so, because it is a different person
        """
        fields = dict(locals())  # the arguments; must stay the first statement
        del fields['allow_duplicate']
        service = init_service()
        if not service:
            return SERVICE_UNAVAILABLE

        try:
            same = [] if allow_duplicate else service.find_same(fields)
            if same:
                return ("Not created: this person seems to be there already.\n\n"
                        f"{format_contacts_list(same)}\n\n"
                        "Add the details with update_contact on that ID (this also saves an "
                        "\"Other contacts\" entry), or set allow_duplicate if it is someone else.")
            contact = service.create_contact(**fields)
            return f"Contact created successfully!\n\n{format_contact(contact)}"
        except Exception as e:
            return f"Error: Failed to create contact - {str(e)}"

    @mcp.tool()
    @one_at_a_time
    def update_contact(
        resource_name: str,
        given_name: Optional[str] = None,
        middle_name: Optional[str] = None,
        family_name: Optional[str] = None,
        prefix: Optional[str] = None,
        suffix: Optional[str] = None,
        phonetic_given_name: Optional[str] = None,
        phonetic_middle_name: Optional[str] = None,
        phonetic_family_name: Optional[str] = None,
        nickname: Optional[str] = None,
        company: Optional[str] = None,
        job_title: Optional[str] = None,
        department: Optional[str] = None,
        email: Optional[str] = None,
        phone: Optional[str] = None,
        address: Optional[str] = None,
        emails: Optional[List[Entry]] = None,
        phones: Optional[List[Entry]] = None,
        addresses: Optional[List[Address]] = None,
        websites: Optional[List[Entry]] = None,
        relations: Optional[List[Relation]] = None,
        events: Optional[List[Event]] = None,
        custom_fields: Optional[List[CustomField]] = None,
        birthday: Optional[str] = None,
        notes: Optional[str] = None,
        labels: Optional[List[str]] = None,
        starred: Optional[bool] = None,
        clear: Optional[List[Clearable]] = None,
    ) -> str:
        """Update an existing contact. Anything left out stays as it is.

        List fields and notes are replaced as a whole. To add to them or change
        one entry, read the contact with get_contact first and send every entry
        that should remain. The result shows the contact before and after.
        An "Other contacts" entry is saved to the contacts first; give only its
        ID to do just that.
        
        Args:
            resource_name: Contact resource name (people/* or otherContacts/*)
            given_name: First name
            middle_name: Middle name
            family_name: Last name
            prefix: Name prefix, e.g. Dr.
            suffix: Name suffix, e.g. Jr.
            phonetic_given_name: First name as it sounds
            phonetic_middle_name: Middle name as it sounds
            phonetic_family_name: Last name as it sounds
            nickname: Nickname
            company: Company or organization
            job_title: Job title
            department: Department
            email: Email address; replaces the first one and keeps the others
            phone: Phone number; replaces the first one and keeps the others
            address: Postal address as one string; replaces the first one and keeps the others
            emails: Email addresses; replaces the whole list
            phones: Phone numbers; replaces the whole list
            addresses: Postal addresses; replaces the whole list
            websites: Websites; replaces the whole list
            relations: Related people; replaces the whole list
            events: Dates other than the birthday; replaces the whole list
            custom_fields: Custom fields; replaces the whole list
            birthday: YYYY-MM-DD, or MM-DD without a year
            notes: Plain-text notes; replaces the existing notes
            labels: Names of labels (contact groups); replaces the whole list; a new name creates that label
            starred: Whether the contact is starred
            clear: Fields to empty; leaving a field out or blank does not empty it
        """
        fields = dict(locals())  # the arguments; must stay the first statement
        service = init_service()
        if not service:
            return SERVICE_UNAVAILABLE

        try:
            contact = service.update_contact(**fields)
            if 'previous' not in contact:
                return f"Saved to your contacts.\n\n{format_contact(contact)}"
            return (f"Contact updated successfully!\n\n{format_contact(contact)}"
                    f"\n\nBefore this update:\n{format_contact(contact['previous'])}")
        except Exception as e:
            return f"Error: Failed to update contact - {str(e)}"

    @mcp.tool()
    @one_at_a_time
    def delete_contact(resource_name: str) -> str:
        """Delete a contact by resource name.
        
        Args:
            resource_name: Contact resource name (people/*) to delete
        """
        service = init_service()
        if not service:
            return SERVICE_UNAVAILABLE

        try:
            result = service.delete_contact(resource_name)
            if result.get('success'):
                return f"Contact {resource_name} deleted successfully."
            else:
                return f"Failed to delete contact: {result.get('message', 'Unknown error')}"
        except Exception as e:
            return f"Error: Failed to delete contact - {str(e)}"

    @mcp.tool()
    @one_at_a_time
    def search_contacts(query: str, max_results: int = 10) -> str:
        """Search contacts by name, email, or phone number.

        Covers saved contacts and "Other contacts" (people Google collected from
        email who are not saved), like the search on the Google Contacts website.
        
        Args:
            query: Search term to find in contacts
            max_results: Maximum number of results to return (default: 10)
        """
        service = init_service()
        if not service:
            return SERVICE_UNAVAILABLE

        try:
            matches = service.search_contacts(query)
            if not matches:
                return f"No contacts found matching '{query}'."

            text = f"Search results for '{query}':\n\n{format_contacts_list(matches[:max_results])}"
            if len(matches) > max_results:
                text += f" of {len(matches)} matches; raise max_results to see the rest"
            return text
        except Exception as e:
            return f"Error: Failed to search contacts - {str(e)}"

    @mcp.tool()
    @one_at_a_time
    def list_workspace_users(query: Optional[str] = None, max_results: int = 50) -> str:
        """List Google Workspace users in your organization's directory.
        
        This tool allows you to search and list users in your Google Workspace directory,
        including their email addresses and other information.
        
        Args:
            query: Optional search term to find specific users (name, email, etc.)
            max_results: Maximum number of results to return (default: 50)
        """
        service = init_service()
        if not service:
            return SERVICE_UNAVAILABLE

        try:
            workspace_users = service.list_directory_people(query=query, max_results=max_results + 1)
            return cut(workspace_users, max_results, lambda people: format_directory_people(people, query))
        except Exception as e:
            return f"Error: Failed to list Google Workspace users - {str(e)}"

    @mcp.tool()
    @one_at_a_time
    def search_directory(query: str, max_results: int = 20) -> str:
        """Search for people specifically in the Google Workspace directory.
        
        This performs a more targeted search of your organization's directory.
        
        Args:
            query: Search term to find specific directory members
            max_results: Maximum number of results to return (default: 20)
        """
        service = init_service()
        if not service:
            return SERVICE_UNAVAILABLE

        try:
            results = service.search_directory(query, max_results + 1)
            return cut(results, max_results, lambda people: format_directory_people(people, query))
        except Exception as e:
            return f"Error: Failed to search directory - {str(e)}"

    @mcp.tool()
    @one_at_a_time
    def get_other_contacts(max_results: int = 50) -> str:
        """Retrieve contacts from the 'Other contacts' section.
        
        Other contacts are people you've interacted with but haven't added to your contacts list.
        These often include email correspondents that aren't in your main contacts.
        
        Args:
            max_results: Maximum number of results to return (default: 50)
        """
        service = init_service()
        if not service:
            return SERVICE_UNAVAILABLE

        try:
            other_contacts = service.get_other_contacts(max_results + 1)
            
            if not other_contacts:
                return "No 'Other contacts' found in your Google account."
            
            # Count how many have email addresses
            with_email = sum(1 for c in other_contacts[:max_results] if c.get('email'))
            
            # Format and return the results
            formatted_list = cut(other_contacts, max_results, format_contacts_list)
            return f"Other Contacts (people you've interacted with but haven't added):\n\n{formatted_list}\n\n{with_email} of these contacts have email addresses."
        except Exception as e:
            return f"Error: Failed to retrieve other contacts - {str(e)}"

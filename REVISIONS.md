# REVISIONS.md - MCP Google Contacts Server

This document details the modifications applied to the `rayanzaki/mcp-google-contacts-server` repository to enable successful installation and operation as a Python package.

## Fixes from a review — trevore (2026-12-31)

- **Bug fix:** tools run one at a time. They share one Google connection, and
  calls at the same moment could get each other's answers.
- `search_contacts` also looks at the company and nickname and ignores accents;
  lists show both. The name filter of `list_contacts` ignores accents too, and
  goes by the company for a contact without a name.
- `get_contact` by email names the other contacts with that email.
- A list that is cut off at `max_results` says so.
- `get_contact` shows details from the person's own Google profile apart from
  what is saved in the contact, so they are not written back into it.
- A change that Google saved is no longer reported as failed when only the label
  names could not be read back, and an "Other contacts" entry that was saved but
  not updated reports its new ID.
- No access to a Workspace directory is an error, not "nobody found".
- The token file is replaced in one step, so a full disk cannot destroy it, and
  tools keep working when it cannot be saved.
- Tokens that no person signed in for (Auth0 client credentials) are refused.

## Search covers "Other contacts" — trevore (2026-12-29)

Google keeps people it collected from email in a separate list, "Other
contacts". Its website searches both lists, but `search_contacts` read only the
saved one, so a duplicate was created for someone who was already there.

- `search_contacts` and looking up a contact by email cover both lists, every
  email and phone of a contact, and phone numbers in any layout.
- `create_contact` creates nothing when the name, email or phone is already
  there, unless `allow_duplicate` is set.
- `update_contact` accepts an "Other contacts" entry and saves it first.

## All contact fields — trevore (2026-12-29)

- `create_contact` and `update_contact` now cover every text field in Google
  Contacts (see "Contact fields" in the README) instead of only name, email and
  phone, and `get_contact` shows them all. Lists and search still show name,
  email and phone. No new Google scope.
- `update_contact` changes only what it is given, empties fields only through
  `clear`, and returns the contact before and after.
- **Bug fixes:** changing a first or last name no longer drops the middle name,
  prefix, suffix or phonetic names; replacing the primary email or phone keeps
  its label; an update no longer copies details from the person's own Google
  profile into the contact.
- Removed the unused `include_email` and `use_directory_api` options of
  `GoogleContactsService.get_contact`; no tool passed them.
- Not covered: contact photos, and "File as" (the People API cannot write it).

## Correctness + robustness pass — trevore (2026-07-03)

Full-project code review fixes:

- **Blocking event loop fixed:** MCP tools are now sync `def` (FastMCP runs
  them in a worker thread); previously they were `async def` calling the
  blocking Google client, stalling all concurrent HTTP requests.
- **Pagination:** `list_contacts`, `get_other_contacts` and both directory
  calls now follow `nextPageToken` (accounts with >100 contacts were silently
  truncated everywhere, including search and get-by-email). Client-side search
  scans the full list (capped at `FETCH_CAP` = 10000).
- **Auth hardening:**
  - Cached `token.json` is discarded when its scopes no longer cover
    `config.scopes` (scope additions previously 403'd until the file was
    hand-deleted).
  - `GOOGLE_REFRESH_TOKEN` env creds actually work now — refresh triggers on
    `not valid and refresh_token`, not only `expired` (env-minted creds were
    falling through to the interactive flow).
  - `MCP_NONINTERACTIVE=1` (set in the Dockerfile) makes auth fail fast with a
    clear error instead of hanging in `run_local_server()` in a container.
  - Failed refresh falls back to the interactive flow when allowed.
- **Bug fixes:** removed the invalid `people().people().get()` chain in the
  directory path of `get_contact`; `update_contact` now preserves additional
  emails/phones (replaced only the primary; previously wiped all entries);
  contacts without names are no longer dropped from listings/search;
  directory/otherContacts errors raise typed `GoogleContactsError`.
- **Packaging:** deleted the conflicting `setup.py` (broken `main:main` entry
  point, stale `>=3.6`) and `scripts/fix_layout.sh` (clobbered pyproject.toml
  during release); `pyproject.toml` is the single metadata source and the PyPI
  workflow seds its version from the tag (releases were stuck at 0.1.1). Added
  the missing `__init__.py`.
- **Misc:** Dockerfile layer order (deps cached separately from code),
  `load_config()` is side-effect free, dead code in formatters removed,
  service-layer test suite added (`tests/test_service.py`, mocked API).

## Fork hardening — trevore (2026-06-20)

Security hardening before exposing this server as a remote Claude connector
(2026-06-20 audit). Earlier commits removed stdout credential/PII leaks and set
`token.json` 0600 (`7b9fa40`). This change adds **caller authentication**:

- **OAuth 2.1 resource server.** The HTTP MCP endpoint now requires a valid Auth0
  JWT access token (signature via JWKS, `iss`, `aud`, `exp`) using fastmcp's
  `RemoteAuthProvider` + `JWTVerifier` (`mcp_google_contacts_server/auth.py`).
  Unauthenticated requests get 401 + `WWW-Authenticate`; the server serves RFC 9728
  protected-resource metadata so Claude can discover the AS. HTTP transport
  **refuses to start** without the OAuth env vars (fail closed). Single-user is
  enforced upstream at Auth0; the resource server binds the audience.
- **Migrated to `fastmcp` (v3)** — already declared in the manifest, but the code
  imported the older bundled `mcp.server.fastmcp`. Pinned `fastmcp>=3.4,<4`, fixed
  `requirements.txt` (was the inconsistent `mcp[cli]` + a duplicate `google-auth`),
  and removed the stale `uv.lock` (it pinned `mcp 1.5.0`, no fastmcp) — regenerate
  with `uv lock`.

New env vars: `AUTH0_ISSUER`, `AUTH0_JWKS_URI`, `AUTH0_AUDIENCE`, `MCP_BASE_URL`.
Tests: `pytest tests/test_auth.py`. Unchanged: the 9 tools, Google scopes
(`contacts` + `directory.readonly`), and the server→Google data path.

## Version 0.1.1 (Proposed)

### Fixes:

1.  **Installation Failure (`pip install .`)**: The original `pyproject.toml` expected the package directory to be `mcp_google_contacts_server`, but the source code was located in `src/`. This caused the `pip install .` command to fail with an `error: package directory 'mcp_google_contacts_server' does not exist`.
    *   **Solution**: Renamed the `src/` directory to `mcp_google_contacts_server/`.

2.  **Module Not Found Errors (`ModuleNotFoundError`)**: After initial installation (post-directory rename), running the `mcp-google-contacts` entry point resulted in `ModuleNotFoundError` for internal modules (e.g., `tools`, `config`, `google_contacts_service`, `formatters`). This was due to relative imports being used where absolute imports (relative to the installed package) were required.
    *   **Solution**: Updated all relative import statements in `main.py`, `tools.py`, and `google_contacts_service.py` to use absolute imports (e.g., `from mcp_google_contacts_server.tools import ...`).

### Updated Files:

*   `mcp_google_contacts_server/main.py`
*   `mcp_google_contacts_server/tools.py`
*   `mcp_google_contacts_server/google_contacts_service.py`
*   `pyproject.toml` (version bump)
*   `README.md` (installation instructions updated)

### Installation Steps (Corrected):

To install this package from source after cloning the repository:

1.  **Rename the source directory:**
    ```bash
    mv src mcp_google_contacts_server
    ```
2.  **Install the package:**
    ```bash
    pip install .
    ```

These changes ensure that the package can be installed correctly and its entry point script functions as expected.

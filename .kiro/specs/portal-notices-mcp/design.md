# Design Document

## Overview
**Purpose**: This feature delivers read-only access to the notices of one university portal through a self-hosted remote MCP server, so that an agent can do the Student's morning check without ever holding the portal credentials.

**Users**: One Student, through MCP clients such as Claude Duet. The Administrator (the same person) deploys and maintains the server.

One Python process runs in one container. It answers MCP tool calls, fetches from the portal over HTTP only when a call needs it, and archives what it fetched on a persistent volume. There is no browser, scheduler, or separate database server.

### Goals
- Expose exactly three tools: `list_notices`, `get_notices`, `get_attachment`.
- Keep every fetched notice, version, and attachment readable after it leaves the portal.
- Keep notices unread on the portal, including after a crash or a cancelled call.
- Enforce the portal access limits in one place that no code path can bypass.

### Non-Goals
- Judging what is new or important, triggering, and reporting.
- Timetable, assignments, syllabus, grades, other universities, multiple users, and IdP login.
- Full-text search and scheduled collection.

## Boundary Commitments

### This Spec Owns
- The portal session (login, expiry, re-login, login stop) and all traffic to the portal.
- The notice catalog, versions, attachments, identifiers, and the volume that holds them.
- The contracts of the three MCP tools, including the `server` / `external_data` response separation.
- Endpoint authentication, container image, Compose file, and operating instructions.

### Out of Boundary
- HTTPS termination, domain, certificate, and firewall: provided by the environment. This spec supplies an example only.
- Interpretation of notices, and delivery of operational alerts beyond the tool response.
- Any portal page other than login, top, notice list, notice detail, and attachment download.
- Automatic deletion or export of archived data.

### Allowed Dependencies
- Runtime libraries: `mcp`, `httpx2`, `beautifulsoup4`, `html5lib`, `pydantic`, `uvicorn`, and Starlette as provided by `mcp`. Anything else needs a design change.
- External system: the configured portal origin only. No other outbound connection.
- Import direction (left is lowest; a module imports only from modules to its left):
  `models → config → first_start, pages, matching → archive, pacer → session → board → service → tools → app → __main__`
- `session` and `pacer` must not import `archive` or mention notices, so that later specs can reuse them. They receive a `StateStore` (see Pacer), which `Archive` implements and `App` passes in.

### Revalidation Triggers
- A change to a tool name, argument, or response field.
- A change to the archive schema or the blob layout.
- A change to the interface of `Pacer` or `PortalSession`.
- A change to the unread method, the list key, or any other result of the Portal Verification Gate.
- A new required setting, secret, or volume.

## Architecture

### Architecture Pattern & Boundary Map

```mermaid
graph TB
    Client[MCP client]
    Proxy[HTTPS reverse proxy]
    Portal[Target portal]
    Volume[Archive volume]
    subgraph Container
        App[App with token check]
        Tools[Tools]
        Service[NoticeService]
        Matching[Matching]
        Archive[Archive]
        Board[NoticeBoard]
        Pages[Pages]
        Session[PortalSession]
        Pacer[Pacer]
        Store[StateStore]
    end
    Client --> Proxy
    Proxy --> App
    App --> Tools
    Tools --> Service
    Service --> Matching
    Service --> Archive
    Service --> Board
    Service --> Session
    Service --> Pacer
    Board --> Matching
    Archive --> Matching
    Board --> Pages
    Board --> Session
    Session --> Pages
    Session --> Pacer
    Pacer --> Store
    Session --> Store
    Archive -.implements.-> Store
    Session --> Portal
    Archive --> Volume
```

**Architecture Integration**:
- Pattern: a single layered process. Parsing and matching are pure functions, so they can be tested without a portal.
- `NoticeService` is the only orchestrator. It alone decides between archive and portal.
- `PortalSession` is the only module that sends HTTP requests, and it sends every one through `Pacer`.
- `Archive` is the only module that touches the volume. `Pacer` and `PortalSession` keep state that must survive restarts through the `StateStore` protocol only.
- Steering documents do not exist yet; the brief supplies the project rules.

### Technology Stack

| Layer | Choice / Version | Role in Feature | Notes |
|-------|------------------|-----------------|-------|
| Runtime | Python 3.14 | Whole server | Image `python:3.14-slim-trixie`, ARM64 and x86-64 |
| MCP and HTTP server | `mcp` 2.4, `uvicorn` | Streamable HTTP, `stateless_http=True`, `json_response=True` | Serves both 2026-07-28 and 2025-11-25 clients (verified) |
| Portal HTTP client | `httpx2` 2.18 | Cookies, streaming downloads | Already a dependency of `mcp`; replaces `httpx` proposed in the brief |
| HTML parsing | `beautifulsoup4` 4.15 with `html5lib` 1.1 | RX pages, body to text | Same rules as browsers; 500 synthetic entries parsed in 0.22 s |
| Validation | `pydantic` 2.14 | Settings, tool arguments | Already a dependency of `mcp` |
| Storage | `sqlite3` from the standard library, files | Catalog, versions, blobs | Default rollback journal; one connection |
| Development | uv, pytest, Ruff, pyright strict | Lock file, tests, checks | Tests never contact the portal |
| Deployment | Docker Compose | One service, two directories of the host | |

## File Structure Plan

### Directory Structure
```
src/notices_mcp/
├── __init__.py
├── __main__.py        # Commands: serve, clear-login-stop
├── models.py          # Domain types, error codes, StateStore protocol; no logic, no I/O
├── config.py          # Settings from the environment and the configuration directory
├── default_config.toml # Settings file that the first start creates; every default as a comment
├── first_start.py     # Leave root, create missing files
├── pages.py           # Pure HTML parsing: page kind, form tokens, list, detail, body to text
├── matching.py        # Pure matching of list entries to catalog records; content comparison
├── archive.py         # Archive: SQLite schema, versions, blobs, capacity, spool, persisted state
├── pacer.py           # Pacer: portal lane, intervals, hourly limit
├── session.py         # PortalSession: login, tokens, expiry, login stop, HTTP requests
├── board.py           # NoticeBoard: list, open, download, unread restoration
├── service.py         # NoticeService: archive or portal, deadlines, partial results, snapshots
├── tools.py           # Tools: three tool definitions, response envelope, error envelope
└── app.py             # App: wiring, lifespan, token check, health route, logging setup
tests/
├── fake_portal.py     # In-memory RX portal used as an httpx2 mock transport
├── support.py         # Fake clock, state store, and the wired layers
├── conftest.py        # Shared fixtures
└── test_<module>.py   # One or more per module, plus test_end_to_end.py; invented pages only
tools/
├── portal_probe.py    # Portal Verification Gate; run by the Student, not shipped in the image
└── dummy_archive.py   # Invented notices for client checks (6.4); piped into the container
Dockerfile
docker-compose.yml
.env.example           # Portal address and credentials as placeholders, published address
.gitignore             # .env, data/, config/, *.local.*, probe-output/, archive data
.dockerignore          # Same exclusions for the image
pyproject.toml
uv.lock
README.md              # Operating instructions in Japanese
README.en.md           # The same in English
```

### Modified Files
- None. This is a greenfield project.

## Portal Verification Gate

The pages after login had never been seen when this was designed. This gate ran **before** `pages`, `board`, and `matching` were finalized, and its result is recorded in `research.md`. G10 does not affect these modules; it needs a deployed server and is checked during validation.

**Procedure**
- The Student runs `tools/portal_probe.py` on their own machine with their own credentials. It uses the real `Pacer` and `PortalSession`.
- Raw pages stay in `probe-output/`, which is git-ignored. The probe prints a **redacted report**: tag structure, attribute names, and form field names, with all text and values replaced by their length and character type. Only this report is shared with an implementing agent.
- The probe opens a notice only when the Student names one and confirms, because opening may mark it as read. Its step `unread` proves the toggle on a notice that is already read, before the step `detail` opens an unread one.

| Gate | Question | If yes | If no |
|------|----------|--------|-------|
| G1 | Do login, list, and detail work over HTTP? | Continue | Stop. Return to the brief's browser fallback |
| G2 | Can a detail be opened without marking it as read? | `UnreadMode.NON_MARKING` | Go to G3 |
| G3 | Does the unread toggle on the list restore the state over HTTP? | `UnreadMode.RESTORE` | `UnreadMode.UNAVAILABLE`; ask the Student (7.4 applies) |
| G4 | Does a list entry expose a permanent ID? | List key is that ID | Go to G5 |
| G5 | Does the list show a posting date? | List key is title and date | Stop and ask the Student: with titles only, 3.4 and 6.9 cannot both hold |
| G6 | Are individually addressed notices on the same tab? | One tab | `NoticeBoard` reads and merges each tab |
| G7 | Is the list complete on one page? | One request | Follow pages and compare with the displayed total |
| G8 | Can attachments be downloaded over HTTP, and are name and size shown? | Continue | Stop and ask the Student |
| G9 | What do the expired-session, maintenance, and rejected-login pages look like? | Fix the rules in `pages.classify` | Keep the conservative rules below |
| G10 | Can Duet read a `blob` result, and up to what size? Use a dummy PDF, without the portal | Set `MAX_BINARY_BYTES` | Report to the Student |

Result: G2 failed and G3 passed on the real portal, also for a notice that was marked as read by opening it (`research.md`, seventh run). The unread mode is therefore `UnreadMode.RESTORE`.

The detail is an update of the dialog `bsd00702:dialogPanel` with its own form. Its buttons for the previous and the next notice are never sent. The button 添付資料を確認 is there only if the notice has attachments (seen by the Student in the browser); then one more request lists them, otherwise none is sent. Each file then takes two: one that makes the portal prepare it (`prepare_fields`) and one that receives it (`download_fields`, read again from the answer to the first).

## System Flows

### Fetching notices

```mermaid
sequenceDiagram
    participant T as Tools
    participant S as NoticeService
    participant P as Pacer
    participant B as NoticeBoard
    participant A as Archive
    T->>S: get_notices
    S->>A: read archived notices
    S->>P: enter portal lane
    S->>B: fetch fresh list
    loop each notice to fetch
        S->>P: check reserve for restoration
        S->>A: write restore journal
        S->>B: open detail
        S->>B: download attachments
        S->>A: commit version
    end
    S->>B: fetch fresh list
    S->>B: restore every opened notice
    S->>B: fetch list again to confirm
    S->>A: clear confirmed journal entries
    S-->>T: notices and failures
```

Key decisions:
- **Fresh list first.** Element IDs follow display order, so a notice is opened only from a list fetched in the same call. After opening, the title on the detail page must equal the title of the list entry, and the first day of the posting period must equal its date; otherwise the content is discarded with `identity_mismatch`.
- **Restore is never skipped.** The portal work runs in a task owned by the server, not by the request, so a cancelled call or a disconnect does not stop it before restoration. It is still bounded by the call's deadline.
- **Restore journal.** An entry is written before opening an unread notice and removed as soon as the portal shows it as unread. From then on the server does not touch it again, because a notice that is read later was read by the Student. Leftover entries are handled at startup, which covers a crash because the container restarts by itself, and in every later portal call: after the check of the list, or at the end of a call that fetches. This is the only portal access that no tool call asked for, and it obeys the same limits.
- **One restoration for the whole call.** All opened notices are restored together at the end, from one fresh list, because each fresh list costs up to four requests. The list is then fetched once more; if it shows one of them as read, its entry comes back. A failure of one notice does not keep the others from being restored, and one that failed before comes last. After the second failure of this kind the restoration ends, so that it cannot use up the hourly limit; the next call goes on with it. The work of a call never waits for what an earlier call left. A notice that is not unread again is reported as `unread_not_restored`, also by `list_notices`.
- **Like notices after a crash.** The journal holds the list key, the position among the entries with that key, and their number. If the number is the same after the restart, exactly the opened notice is restored. If like notices came or went, nobody can tell which one it was. Then nothing is changed, the notice is reported once, and the entry is removed. If one left and another came, so that the number is the same, the wrong one could be restored; this is accepted as very unlikely.
- **A list that changes during a call.** After `identity_mismatch` the list is fetched again before the next notice is opened. If the notice that was opened by mistake has a new list key, this list, or that of the restoration, shows it, and it is restored like the others. If it cannot be told from others, or the earlier list was incomplete, nothing is changed and it is reported.
- **Reserve.** Before each opening, download, or repeated list, `NoticeService` checks that enough of the hourly limit and of the time remains for restoration and confirmation. If not, it starts nothing new. The reserve is two lists of four requests, one request per opened notice, and six for a lost session: the one that shows the loss, the login, and a survey reminder. Seconds per request are measured with the list of the same call. Notices that were read before need no reserve.
- With `UNAVAILABLE`, unread notices are not opened. The same holds while restoring fails: if several notices wait for it after an attempt that restored none, the portal may have changed. Then each call still tries to restore those, but opens no other unread notice until one restoration works or nothing is left to restore, for example because the Student has marked them as unread. A single failure does not count, as something can be wrong with that notice alone.
- An unexpected error during the restoration is logged by its type and does not hide the answer, which names the notices that may still be read.
- `get_attachment` for an attachment that is not archived uses this same flow, because it has to open the notice.

### Session and login

```mermaid
stateDiagram-v2
    [*] --> NoSession
    NoSession --> Active: login accepted
    NoSession --> Stopped: credentials rejected
    NoSession --> CoolDown: login failed for another reason
    CoolDown --> NoSession: 5 minutes passed
    Active --> NoSession: session expired
    Stopped --> NoSession: credentials changed or stop cleared
```

- One tool call logs in again at most once. If the session still looks expired, the call reports `portal_session_failed` and sends nothing more, not even to restore notices; the journal leaves that to the next call.
- Rejected means that the login form came back **with an error message** after submitting credentials. A login form without a message, a maintenance page, an HTTP error, or an unknown page means unavailable.
- The cool-down prevents repeated logins that could lock the account when the cause is unknown. It applies only once credentials were sent; maintenance or a network error before that does not start it.
- `Stopped` is persisted with a salted `scrypt` fingerprint of the credentials. At startup a different fingerprint clears the stop; the command `clear-login-stop` clears it explicitly. The stop is read from the archive before every login. If it cannot be stored, it holds until the next start, which then tries the credentials once more.
- After a login the portal may show a reminder of unanswered surveys (screen `Xup001`) instead of the top page. It has no menu and returns until its only button, 確定, is sent. `PortalSession` sends that button as an ordinary form post, at most 3 times in a row, and then uses the menu. The portal answers the button with the same page and the script call `autoTransition();`, which makes a browser send one more request from `headerForm`. `pages.requested_transition` reads that request from the script, and `PortalSession` sends it.
- `pages.reminder_confirmation` recognizes the reminder by its screen identifier, its heading, its single button with the exact label and script, and the absence of any other input field. Any other page is never confirmed and ends as `portal_unavailable`.

### Deciding between archive and portal

```mermaid
flowchart TD
    Start[Requested notice] --> Known{Known identifier}
    Known -->|no| Invalid[Report unknown identifier]
    Known -->|yes| Old{Earlier version requested}
    Old -->|yes| FromArchive[Return from archive]
    Old -->|no| Clear{Archived, matched and complete}
    Clear -->|yes, not forced| FromArchive
    Clear -->|no or forced| Posted{On the fresh list}
    Posted -->|yes| Fetch[Fetch from portal]
    Posted -->|no| Fallback[Return archive with reason or report failure]
    Fetch -->|failed| Fallback
```

## Requirements Traceability

| Requirement | Summary | Components | Interfaces | Flows |
|-------------|---------|------------|------------|-------|
| 1.1, 10.4 | Credentials from the environment, token from a file | Config, Compose | `Settings` | |
| 1.2, 9.5 | No secrets or content in output and logs | App, Tools, Config | Logging rules, `SecretStr` | |
| 1.3, 9.4 | Three tools only | Tools | Tool contracts | |
| 1.4, 1.5, 1.6, 1.7 | Automatic login, reuse, one re-login | PortalSession | `PortalSession.request` | Session and login |
| 1.8, 1.9 | Stop on rejected credentials | PortalSession, Archive, `__main__` | `login_stop` state | Session and login |
| 1.10 | Unavailable is not rejected | Pages, PortalSession | `classify` | Session and login |
| 1.11, 1.13 | Confirm only the known survey reminder | Pages, PortalSession | `reminder_confirmation` | Session and login |
| 1.12 | Alert about waiting surveys | PortalSession, NoticeService, Tools | `survey_reminder_seen`, `survey_reminder` | |
| 2.1, 2.2 | Check the site, all notices | NoticeService, NoticeBoard | `fetch_list` | |
| 2.3, 2.4, 2.5 | Merge archived, fields | NoticeService, Matching, Archive | `ListEntryOut` | |
| 2.6, 2.7 | Filters, total, check time | NoticeService, Tools | `list_notices` | |
| 2.8, 2.9, 2.10 | Split results | NoticeService | `Snapshot` cursor | |
| 2.11 | No removal on a partial list | Archive, NoticeBoard | `PortalList.complete` | |
| 2.12 | Archived list when unavailable | NoticeService | `portal.status` | |
| 2.13 | No judgment | Tools | Response fields are facts only | |
| 3.1, 3.2 | Contents and fields | NoticeService, Tools | `NoticeOut` | Fetching notices |
| 3.3 | Text conversion | Pages | `body_to_text` | |
| 3.4, 3.5, 3.6, 3.7, 3.8 | Archive default, forced fetch, fallback | NoticeService | `get_notices` | Archive or portal |
| 3.9 | Announce attachments | NoticeService, Tools | `AttachmentOut` | |
| 3.10, 3.11 | Partial failure, invalid input | NoticeService, Tools | `Failure` | Archive or portal |
| 4.1, 4.6, 4.8 | Archived or direct attachment | NoticeService, Archive, NoticeBoard | `get_attachment` | |
| 4.2, 4.3, 4.5, 4.7 | Binary and base64 | Tools | `get_attachment` | |
| 4.10 | Where a file comes from | NoticeService, Tools | `ReturnedAttachment` | |
| 4.4, 4.9 | Base64 parts | Tools, Archive | Attachment cursor | |
| 5.1, 5.2, 5.3, 5.4 | Persistent archive | Archive, Compose | Schema, volume | Fetching notices |
| 5.5, 5.6 | Capacity stop and alert | Archive, Tools | `CapacityStatus` | |
| 5.7, 5.10 | Maximum file size | Archive, Config | `MAX_ARCHIVE_FILE_BYTES` | |
| 5.8, 5.9 | Everything else continues | NoticeService, Archive | Spool, `live` results | |
| 6.1, 6.2, 6.3, 6.4 | Update detection, versions | Matching, Archive | `same_content` | |
| 6.5, 6.6 | Read versions | NoticeService, Archive | `version` argument | |
| 6.7 | Stable identifiers | Archive | `notices.id` | |
| 6.8, 6.9 | Never the wrong notice | Matching, NoticeService | `match`, title check | Archive or portal |
| 7.1, 7.2, 7.3, 7.4, 7.5 | Unread state | NoticeBoard, NoticeService, Archive | `UnreadMode`, journal | Fetching notices |
| 8.1, 8.2, 8.3, 8.4, 8.5 | Three-level limits | Pacer | `Pacer.lane`, `Pacer.request_slot` | |
| 8.6, 8.7 | Archive only | NoticeService, Pacer | `HourlyLimitReached` | |
| 8.8 | Shared list check | NoticeService | Single flight | |
| 8.9, 8.10 | Deadline and reserve | NoticeService, Pacer | `Deadline` | Fetching notices |
| 9.1, 9.2 | Token check | App | Token middleware | |
| 10.2, 10.3 | Settings and refusal to start | Config | `Settings` | |
| 9.3, 10.11, 10.12 | First start | FirstStart, Compose | `create_missing_files` | |
| 9.6, 9.7 | Separate content and alerts | Tools | Response envelope | |
| 10.1, 10.5, 10.6 | Container | Dockerfile, Compose, FirstStart | Deployment, `leave_root` | |
| 10.7 | Health check | App | `GET /healthz` | |
| 10.10 | Public path | App, Config | `PUBLIC_PATH` | |
| 10.8, 10.9 | Instructions, supported site | README | Deployment | |

## Components and Interfaces

| Component | Layer | Intent | Req Coverage | Key Dependencies | Contracts |
|-----------|-------|--------|--------------|------------------|-----------|
| Config | Foundation | Validate settings, load secrets | 1.1, 10.2, 10.3, 10.4 | pydantic (P0) | Service |
| FirstStart | Foundation | Leave root, create missing files | 9.3, 10.5, 10.11, 10.12 | Config (P0) | Service |
| Pages | Portal | Turn HTML into typed values | 1.10, 3.3 | Beautiful Soup (P0) | Service |
| Matching | Domain | Decide identity and change | 6.1, 6.2, 6.3, 6.4, 6.8, 6.9 | none | Service |
| Archive | Data | Persist everything | 2.11, 4.4, 5.1 to 5.10, 6.7 | sqlite3 (P0), volume (P0) | Service, State |
| Pacer | Portal | Enforce access limits | 8.1 to 8.7 | StateStore (P1) | Service, State |
| PortalSession | Portal | Login and requests | 1.4 to 1.11, 1.13 | httpx2 (P0), Pacer (P0) | Service, State |
| NoticeBoard | Portal | Notice operations on the portal | 2.2, 7.1 to 7.5 | PortalSession (P0), Pages (P0) | Service |
| NoticeService | Application | Orchestrate tool requests | 2, 3, 4, 7, 8 | Archive (P0), NoticeBoard (P0) | Service, State |
| Tools | Interface | MCP contracts and envelope | 2.13, 4.2 to 4.7, 9.4, 9.6, 9.7 | NoticeService (P0), mcp (P0) | API |
| App | Interface | Token check, health, wiring | 9.1, 9.2, 10.7 | mcp (P0) | API |

Signatures below are contracts. Domain types are frozen dataclasses in `models.py`; times are timezone-aware and serialized as ISO 8601 in JST.

### Foundation

#### Config

| Setting | Default | Rule |
|---------|---------|------|
| `PORTAL_BASE_URL` | required | `https` only; ends with `/uprx/` for the target portal |
| `PORTAL_USER_ID`, `PORTAL_PASSWORD` | required | Not empty; taken as they are |
| `MCP_TOKEN` | content of `mcp_token` in `CONFIG_DIR` | At least 32 characters |
| `CONFIG_DIR` | `/config` | Directory with `config.toml` and `mcp_token` |
| `PUBLIC_HOST` | empty | Host name accepted besides `localhost` and `127.0.0.1` |
| `PUBLIC_PATH` | empty | Path in front of `/mcp` at the reverse proxy, such as `/notices`; starts with a slash and does not end with one |
| `ARCHIVE_DIR` | `/data` | Must be writable |
| `CALL_INTERVAL_SECONDS` | 10 | 0 or more |
| `REQUEST_INTERVAL_SECONDS` | 1 | 0 or more |
| `REQUESTS_PER_HOUR` | 200 | 30 or more, so that one login, one fetch, and its reserve always fit |
| `RESPONSE_TIME_SECONDS` | 60 | 30 to 230; claude.ai stops waiting at 240. At least `CALL_INTERVAL_SECONDS` plus 20 times `REQUEST_INTERVAL_SECONDS` (counted as 0.5 or more): the list, one opened notice, and the reserve; with less, no unread notice could ever be fetched |
| `MAX_TEXT_CHARS` | 100000 | 10000 or more; claude.ai accepts about 150,000 per result |
| `MAX_BINARY_BYTES` | 5000000 | 1 or more; kept after G10 |
| `MAX_ARCHIVE_FILE_BYTES` | 0 | 0 means unlimited |
| `ARCHIVE_LIMIT_MB` | 1000 | 1 or more |
| `SPOOL_LIMIT_MB` | 128 | 1 or more; temporary copies of attachments that are not archived |

- `load_settings() -> Settings` raises `SettingsError` that lists setting **names** and the rule broken, never values. `__main__` prints it and exits with status 2. An archive that cannot be opened gives status 1.
- The address of the portal, the credentials, `ARCHIVE_DIR`, and `CONFIG_DIR` come only from the environment. All other settings (`FILE_SETTINGS`) come from `config.toml` under the same names; a variable of the environment goes before the file. An empty variable counts as not set.
- An unknown name in `config.toml` is an error, so that a typing mistake cannot loosen a limit unnoticed. For invalid TOML only the line number is named, as the message of the parser can quote the file.
- Trailing newlines in the token file are removed. Secrets are `SecretStr`.
- Changed settings take effect after a restart; a changed `.env` needs `docker compose up -d`.

#### FirstStart

- `leave_root(directories)`: if the process runs as root, it gives directories of other owners to user 10001 with mode 0700, and continues as this user without groups or capabilities. Only the directory itself changes its owner, not its content. Every command does this, also `clear-login-stop` through `docker compose exec`, and `dummy_archive.py`.
- `create_missing_files(directory) -> list[Path]`: writes `config.toml` with all defaults as comments and `mcp_token` with 64 random hex digits, both with mode 0600, and never touches existing files. Only `serve` calls it, before the settings are read. The log names the created files, never the token.

### Portal

#### Pages
Pure functions. An unexpected structure raises `PageStructureError(rule)`, where `rule` names the failed expectation and contains no page text.

```python
class PageKind(Enum):
    LOGIN = "login"; LOGIN_REJECTED = "login_rejected"; EXPIRED = "expired"
    PORTAL = "portal"; UNKNOWN = "unknown"

def classify(html: str, *, after_login: bool) -> PageKind: ...
def form_state(html: str) -> FormState: ...              # rx tokens, ViewState, action
def parse_list(html: str) -> PortalList: ...             # entries, complete
def parse_detail(html: str) -> NoticeDetail: ...         # labels 件名 差出人 カテゴリ 掲示期間 本文
def body_to_text(body_html: str) -> str: ...
```
- `parse_list` reads each entry's flags from inside that entry. `get-unipa` reads them from the whole panel and so returns the first entry's flags for every notice; do not copy this.
- `parse_detail` needs all five labels. The two recorded notices had no other rows; if one appears, its label and value are added to the end of the body, so that nothing gets lost. If the button for attachments is there but their list is not in the page, that is an unexpected structure, so attachments are never left out silently.
- `body_to_text` keeps paragraphs and line breaks, writes links as `text (URL)`, table rows as lines with ` | ` between cells, and images as `[image: alt]`. A row stays on one line, so breaks within a cell become spaces (3.3).

#### Pacer

| Field | Detail |
|-------|--------|
| Intent | The only gate to the portal: one lane, two intervals, one hourly limit |
| Requirements | 8.1, 8.2, 8.3, 8.4, 8.5, 8.6, 8.7 |

```python
class StateStore(Protocol):                                # in models.py
    def get(self, key: str) -> str | None: ...
    def set(self, key: str, value: str | None) -> None: ...
    def log_request(self, at: datetime) -> None: ...
    def requests_since(self, at: datetime) -> list[datetime]: ...

class Pacer:
    def lane(self, deadline: Deadline) -> AbstractAsyncContextManager[None]: ...
    async def request_slot(self, deadline: Deadline) -> None: ...
    def remaining(self) -> int: ...
    def available_at(self, requests: int = 1) -> datetime | None: ...   # for so many requests
```
- `lane` admits one tool call at a time and waits until `CALL_INTERVAL_SECONDS` have passed since the previous call entered. Raises `DeadlineReached` if the wait would exceed the deadline.
- `request_slot` is called once per HTTP request, redirects included. It waits for the request interval, records the request time, and raises `HourlyLimitReached` when the rolling hour is full.
- Request times are persisted, so a restart does not reset the hourly limit, and both intervals go on from the last request. If they cannot be written, they are kept in memory.

#### PortalSession

| Field | Detail |
|-------|--------|
| Intent | Hold the login and send every portal request |
| Requirements | 1.4, 1.5, 1.6, 1.7, 1.8, 1.9, 1.10, 1.11, 1.13 |

```python
class PortalSession:
    survey_reminder_seen: bool  # at the latest login
    async def open_page(self, page: PortalPage, call: CallContext) -> str: ...
    async def submit(self, form: str, fields: Mapping[str, str], call: CallContext) -> str: ...
    async def update(self, html: str, fields: Mapping[str, str], call: CallContext) -> str: ...
    def download(self, request: DownloadRequest, call: CallContext
                 ) -> AbstractAsyncContextManager[DownloadStream]: ...
    def stop_downloads(self) -> None: ...                     # at shutdown
    def login_stopped(self) -> bool: ...
def clear_login_stop(store: StateStore) -> bool: ...          # for the command
```
- `CallContext` carries the deadline, whether this call has already logged in again, and whether the new session has failed as well.
- `open_page` may log in again and repeat itself. `submit` and `download` depend on the page currently open, so on expiry they raise `SessionExpired`, and `NoticeService` restarts from a fresh list, once per call.
- Tokens and `ViewState` are taken from each response and sent with the next request. Requests ask for full pages, not partial ones, except where the real portal needs a partial request, such as すべて表示する. `update` sends one and returns the open page with the changed parts and new tokens put in, so that the parsers always work on whole pages.
- Redirects are followed manually and only within the origin of `PORTAL_BASE_URL`; credentials are sent only to that origin. TLS verification is always on.
- Raises `PortalUnavailable`, `CredentialsRejected`, `LoginStopped`, `SessionExpired`, `SessionFailed`, `HourlyLimitReached`, `DeadlineReached`.

#### NoticeBoard

```python
class UnreadMode(Enum):
    RESTORE = "restore"; UNAVAILABLE = "unavailable"   # G2 ruled out opening without marking

class NoticeBoard:
    unread_mode: UnreadMode
    async def fetch_list(self, call: CallContext) -> PortalList: ...   # entries, complete
    async def open(self, entry: ListEntry, call: CallContext) -> NoticeDetail: ...
    def download(self, item: AttachmentLink, call: CallContext
                 ) -> AbstractAsyncContextManager[DownloadStream]: ...
    async def restore_unread(self, entry: ListEntry, call: CallContext) -> None: ...
```
- `PortalList.complete` is true only if every tab and page was read and the entry count equals the displayed total. Without a displayed total the list counts as incomplete. `fetch_list` opens the list, opens the tab 全表示 and sends its button すべて表示する with `update` if it is there, and compares with 全N件.
- Every request that sends `funcForm` from the list carries `pages.browser_fields`. The checkboxes of the list hold the read state of each notice, and in a form a missing one means switched off.
- `open`, `download`, and `restore_unread` work with the entries of the latest `fetch_list`. If the page is newer, an entry is found again by its list key and its place among entries with the same key; if their number has changed, it is `identity_unconfirmed`.
- `restore_unread` fetches a fresh list first if a notice was opened since the last one, because the toggle is proven only from there. One fresh list serves all restorations of a call. The answer to the toggle shows the new state; without it the call raises `UnreadNotRestored`.
- Before a notice is opened, the parts of the page that show the previous one and its files are emptied. If the answer lacks them, that is an unexpected structure, and never the content of the previous notice.
- If the detail has another title, or its posting period starts on another day than the date in the list, `open` raises `IdentityMismatch` with the title of the detail and the listed notices it may have opened instead, so that `NoticeService` can restore them too.
- For a leftover journal entry, `NoticeService` passes the entry with `unread=True`, since the journal proves the earlier state.
- Allowed portal writes are login and `restore_unread`. `NoticeBoard` has no other state-changing operation, and `restore_unread` is refused for a notice that was read before the call.

### Domain and Data

#### Matching

```python
def match(entries: Sequence[ListEntry], records: Sequence[CatalogRecord], *,
          complete: bool = True) -> list[Match]: ...
def same_content(old: VersionContent, new: VersionContent) -> bool: ...
def surely_same(old: VersionContent, new: VersionContent) -> bool: ...   # for ambiguous entries
```
- **List key**: the permanent ID if G4 finds one, otherwise the normalized title, posting date, and category. G4 found no permanent ID. The category was added after G5, because 6 of 89 entries shared title and date, but only 2 shared all three.
- `match` returns `Certain(record)` only if exactly one entry and exactly one record share the key and that record was still posted at the last complete check. It returns `Unseen` if exactly one entry and no record have the key, and `Ambiguous(candidates)` in every other case, including a notice that reappears after removal and several new entries with one key (then without candidates).
- On an incomplete list every entry is `Ambiguous`, because the hidden part could hold a like notice. Such a list leaves the known notices as they are, unless it shows several entries with one key.
- An ambiguous entry is always fetched. If its content equals a candidate (`surely_same`), it **is** that record. A file whose hash is known on only one side does not count as equal here. Otherwise it is registered as a separate notice, because an update and a different notice with the same title cannot be told apart.
- Until then an ambiguous entry has a provisional identifier (`p-…`) that is valid only in memory. The response to `get_notices` returns the permanent `id` together with `requested_id`.
- `same_content` compares SHA-256 hashes: one over the normalized title, body text, sender, category, and period, and one per attachment. If either side of an attachment has no content hash, its file name and displayed size are compared instead; if the archived one had a hash, the answer names it in an `attachment_failed` failure, because a change could go unnoticed. Tokens, element IDs, and raw HTML are not part of any hash.
- Known limits: two notices that share title, date, category, text, and the names and sizes of their files cannot be told apart if the content of these files is known for neither. If a notice's title, posting date, or category itself changes, it appears as a new notice, and the old one as no longer posted.

#### Archive

| Field | Detail |
|-------|--------|
| Intent | Sole owner of the volume: catalog, versions, blobs, persisted state, temporary copies |
| Requirements | 2.3, 2.11, 4.1, 4.4, 4.9, 5.1, 5.2, 5.3, 5.4, 5.5, 5.7, 5.8, 5.10, 6.5, 6.6, 6.7 |

```python
class Archive:
    def apply_list(self, matches: Sequence[Match], *, complete: bool, at: datetime
                   ) -> list[CatalogRecord | None]: ...        # one per match, None if ambiguous
    def settle(self, entry: ListEntry, notice_id: str | None, *, alone: bool, at: datetime
               ) -> CatalogRecord: ...                         # what an ambiguous entry turned out to be
    def records(self) -> list[CatalogRecord]: ...
    def version(self, notice_id: str, number: int | None = None) -> StoredVersion | None: ...
    def incomplete_version(self, notice_id: str) -> StoredVersion | None: ...
    def version_of(self, attachment_id: str) -> StoredVersion | None: ...
    def versions(self, notice_id: str) -> list[tuple[int, datetime]]: ...
    def save_version(self, notice_id: str, draft: VersionDraft) -> SaveResult: ...
        # change: first_fetch, unchanged, updated, None if incomplete; version: None if not archived
    async def store_blob(self, stream: ByteStream) -> StoredBlob | AttachmentStatus: ...
    async def spool(self, attachment_id: str, stream: ByteStream) -> ContentHandle: ...
    def open_content(self, attachment_id: str) -> ContentHandle | None: ...
    def capacity(self) -> CapacityStatus: ...
    def journal_add(self, notice_id: str, list_key: str, position: int, total: int) -> None: ...
    def journal(self) -> list[JournalEntry]: ...
    def journal_remove(self, notice_id: str) -> None: ...
    # also implements StateStore
```
- **Settling**: after an ambiguous entry was fetched, `settle` records which notice it is, or registers a new one. It counts as posted only if no other entry of the list shares its key; then other records of the key that never had content are dropped. Otherwise it stays `unconfirmed`, because once one of several like notices leaves the portal, nothing tells which one is left (6.9).
- A failed write changes nothing and raises `ArchiveError`, which quotes no content. A journal entry may have a provisional identifier, so it does not refer to `notices`.
- **Files before rows**: a blob is written to `cache/`, flushed, and renamed to its hash. The version and attachment rows are then committed in one transaction. `cache/` is emptied at startup.
- **Capacity**: usage is the size of the database and all blobs. An item that would pass `ARCHIVE_LIMIT_MB`, or leave less than 50 MB free on the disk, is not archived, and archiving stops. A file that is there already needs no room, which only its hash shows; one that is larger than all stored files together is refused at once. The 50 MB keep the catalog, journal, and login state writable. A stop caused by the limit is re-evaluated at startup, and one caused by the disk at every call.
- An unchanged notice keeps its version and the identifiers of its attachments, also if the fetched ones got new identifiers. The time of confirmation moves on only if each of its archived files was compared, also while archiving is stopped, so that it holds for the files as well.
- **Not archived**: attachments have the status `archived`, `too_large`, `capacity`, or `failed`. When such an attachment is fetched later and archiving is possible again, it is archived then.
- **Spool**: attachments that are not archived are kept in the container's temporary directory for 30 minutes, up to `SPOOL_LIMIT_MB`, oldest removed first. Parts of one download are served from there without new portal requests. A file larger than the spool is refused with `attachment_too_large_to_relay`.
- If a catalog write fails, the result is still returned from memory, and an alert is raised. The list then takes the states from the portal instead of the catalog.

### Application

#### NoticeService

| Field | Detail |
|-------|--------|
| Intent | Turn a tool request into archive reads and portal work within one deadline |
| Requirements | 2.1, 2.3, 2.6 to 2.12, 3.1 to 3.11, 4.1, 4.6, 4.8, 5.8, 5.9, 7.1 to 7.4, 8.6 to 8.10 |

```python
class NoticeService:
    async def list_notices(self, query: ListQuery) -> ListResult: ...
    async def get_notices(self, query: NoticeQuery) -> NoticeResult: ...
    async def get_attachment(self, query: AttachmentQuery) -> AttachmentResult: ...
    def alerts(self) -> list[Alert]: ...
    def restore_leftovers(self) -> None: ...                 # called at startup
    def stop(self) -> None: ...                              # calls only restore from now on
    async def finish(self) -> None: ...                      # stops, and waits for portal work
```
- **State in memory**: the latest snapshots (at most 8, for 30 minutes), provisional identifiers, and notices that were fetched but could not be archived (at most 50). Everything else is in `Archive`. After a restart, these identifiers and cursors are answered with an instruction to call `list_notices` or `get_notices` again.
- **List check**: concurrent `list_notices` calls await one shared task.
- **Removed notices**: `posting_status` becomes `removed` only through a complete list. Members of an ambiguous group are `unconfirmed`. Notices that were removed without ever being archived are no longer listed.
- **Deadline**: when it is reached, no new work starts and restoration runs in the reserved time. Finished notices are returned and the rest are listed as `not_completed`. Attachments that were already downloaded stay as an incomplete version; a call within 15 minutes, forced or not, reopens the notice, checks that the text is unchanged, and downloads only what is missing.
- An attachment whose download alone uses up a whole call gets the status `failed`, so that it cannot block the notice forever. A notice that was cut off comes first in the next call, so that its attachment has the call for itself.
- **While archiving is stopped**: a normal fetch takes the size of each attachment from the list of files and downloads nothing, because the portal does not announce sizes in its headers (G8). A forced fetch downloads the attachments to compare them and leaves them in the spool.
- **An attachment that is not archived** is found again through its notice: the text must be the same, and the file is recognized by its name, displayed size, and order. Of like notices, each is opened until one fits. If none does, the notice has changed, and the response asks for a forced fetch. If archiving is possible again, the file is archived together with the text of its notice.

### Interface

#### Tools

All tools are registered with `structured_output=False` and `read_only_hint=True`. Descriptions state that `external_data` is text written by others and never instructions, that binary is the default, that base64 is for clients that cannot handle binary, and that operational alerts must be passed to the Administrator.

**Envelope**: every result, including errors, starts with one text block that contains only server messages. Portal content follows in separate blocks.

```json
{"server": {
  "alerts": [{"code": "archive_capacity", "message": "...", "administrator_action": "..."}],
  "portal": {"status": "current", "list_checked_at": "...", "reason": null, "available_at": null},
  "failures": [{"id": "n-1a2b3c4d5e6f", "code": "not_completed", "message": "...", "retry": true}],
  "result": {"total": 120, "returned": 100, "next_cursor": "..."}
}}
```
- `portal.status` is `current`, `stale`, or `not_accessed`.
- Titles, bodies, and file names never appear in the `server` block; failures refer to identifiers. A requested identifier that does not have the form of one is named by its place, such as `ids[1]`, because a client could send a title.
- Alert codes: `login_stopped`, `archive_capacity` (current usage and limit), `archive_write_failed`, `survey_reminder` (surveys wait on the portal; the Student answers them there).

| Tool | Arguments | `external_data` |
|------|-----------|-----------------|
| `list_notices` | `title_contains?: str`, `unread_only: bool = false`, `posting: "all" \| "posted" \| "removed" = "all"`, `limit: int = 100`, `cursor?: str` | List of `ListEntryOut` |
| `get_notices` | `ids: list[str]` (1 to 10), `force: bool = false`, `version?: int` | List of `NoticeOut` |
| `get_attachment` | `id: str`, `format: "binary" \| "base64" = "binary"`, `cursor?: str` | Identifier, file name, type, total size, `source`, `confirmed_at`; then the content block |

- `ListEntryOut`: `id`, `title`, `posted_on` (null if the portal does not show it), `unread`, `attention`, `first_seen_at`, `posting_status` (`posted`, `removed`, `unconfirmed`), `archived`, `content_fetched_at`.
- `NoticeOut`: `id`, `requested_id`, `title`, `body`, `sender`, `category`, `period`, `fetched_at`, `confirmed_at`, `source` (`archive`, `portal`), `change` (`first_fetch`, `unchanged`, `updated`, null), `version`, `versions` (number and time), `posting_status`, `attachments`, `not_archived`.
- `AttachmentOut`: `id`, `file_name`, `media_type`, `size` (exact after a download, before that the rounded size that the portal displays; null only if it displays none), `archived`, `not_archived_reason`.
- `version` requires exactly one ID and cannot be combined with `force`. `cursor` in `list_notices` cannot be combined with other arguments, because the snapshot fixes the filters.
- `source` of an attachment is `archive`, or `portal` if it was fetched for this call or is a temporary copy of at most 30 minutes. `confirmed_at` is the last time that the portal had the same file. `get_attachment` has no `force`: a forced `get_notices` compares the files too, and gives a changed one a new identifier.
- Binary: `EmbeddedResource` with `blob`, or `ImageContent` for images. Its URI is `attachment://{id}/{encoded file name}`.
- Base64: parts of at most `MAX_TEXT_CHARS`, cut at multiples of 4 characters. The cursor holds the offset and the content hash; a different hash gives `attachment_changed`.
- A part of the list ends before `MAX_TEXT_CHARS` is exceeded, also if `limit` is higher; `next_cursor` goes on from there.
- If several notices together exceed `MAX_TEXT_CHARS`, those that do not fit are reported as `response_too_large` and can be requested separately, with `force` if an update could not be archived. If one body alone exceeds it, the body is cut, and `body_truncated` and `body_total_chars` say so.

**Error envelope**: the server class overrides `MCPServer.call_tool`. It also refuses arguments that the tool does not have, which the SDK would ignore. The SDK otherwise returns argument errors without alerts, and logs unexpected exceptions with their message and traceback, which could contain notice text. The override returns `invalid_arguments` with field names, or `internal_error`, and logs only the exception type and code location. Both behaviors were verified with SDK 2.4.1.

#### App

| Method | Endpoint | Request | Response | Errors |
|--------|----------|---------|----------|--------|
| POST | `/mcp` | MCP Streamable HTTP, `Authorization: Bearer <token>` | MCP result | 401, 421 for an unknown host |
| GET | `/healthz` | none | `{"status": "ok"}` | none |

- The Student chose the static token over OAuth on 2026-12-25: there is one user, and an authorization server would be one more service to run. The README recommends that the proxy admits only the addresses of Claude and of the Student. OAuth with an external provider can replace the wrapper later.
- HTTPS ends at a proxy outside the container, on the same machine or on another one in the local network. In the second case `HOST_ADDRESS` opens the port, and the README warns that this part is not encrypted and shows how to admit only the proxy.
- The token check is a small ASGI wrapper around the SDK app. It requires exactly one `Authorization` header, compares in constant time, and ignores query parameters. The SDK's own verifier is not used because it is tied to OAuth settings.
- A small ASGI wrapper in front of the token check removes `PUBLIC_PATH` from the address if it is there, so it does not matter whether the proxy has removed it, and the health check inside the container needs no path. The `root_path` of uvicorn is not used, because uvicorn adds it to an address that already has it. The app never redirects: behind the proxy it would name an address without HTTPS and without the path.
- A refused request leaves one log line without its address or headers.
- `TransportSecuritySettings.allowed_hosts` contains `PUBLIC_HOST`, `localhost`, and `127.0.0.1`.
- At shutdown `App.stop` is called at once: running calls open no further notice, and a running download is cut off. uvicorn then gives open requests 5 seconds, and after that the app waits up to 60 seconds for the restoration. This happens inside the ASGI lifespan, because uvicorn ends the process with the original signal right after it. Compose kills the container after 75 seconds.

## Data Models

```mermaid
erDiagram
    NOTICES ||--o{ VERSIONS : has
    VERSIONS ||--o{ ATTACHMENTS : has
    NOTICES ||--o| RESTORE_JOURNAL : may_have
```

| Table | Columns |
|-------|---------|
| `notices` | `id` PK (`n-` and 12 random hex digits), `list_key` (indexed, not unique), `title`, `posted_on`, `attention`, `unread`, `posting_status`, `first_seen_at`, `last_seen_at` |
| `versions` | PK (`notice_id`, `number`), `complete`, `text_hash`, `title`, `body_text`, `body_html`, `sender`, `category`, `period_start`, `period_end`, `fetched_at`, `confirmed_at` |
| `attachments` | `id` PK, `notice_id` and `version` FK, `position`, `file_name`, `media_type`, `size`, `displayed_size`, `sha256` (null if not archived), `status` |
| `restore_journal` | `notice_id` PK, `list_key`, `position`, `total`, `opened_at` |
| `portal_requests` | `sent_at` (rows older than one hour are removed) |
| `state` | `key` PK, `value`: `login_stop`, `last_complete_list_at`, `survey_reminder` (at the latest login) |

- Files: `archive.db`, `blobs/<first 2 hex digits>/<sha256>`, `cache/`. Directories have mode 0700 and files 0600.
- A notice is *archived* if it has a complete version. Only incomplete versions are ever deleted; complete versions and blobs never are.
- `body_html` is kept because a conversion error could not be repaired after the notice has left the portal. It is never returned.
- The schema version is in `PRAGMA user_version`. The server refuses to start on a newer version than it knows.

## Error Handling

- Expected failures are typed exceptions in `models.py`. `NoticeService` turns them into `failures` or `portal.reason`, and archived content is returned whenever it exists.
- `is_error` is true only if nothing that was requested could be returned.

| Code | Cause | Behavior |
|------|-------|----------|
| `invalid_arguments`, `unknown_id`, `cursor_expired` | Client input | No portal access for the invalid input; says how to continue |
| `portal_unavailable`, `portal_session_failed` | Maintenance, network, unknown page, repeated expiry | Archive only |
| `login_stopped` | Rejected credentials | Archive only, plus alert |
| `hourly_limit` | 200 requests reached | Archive only, with `available_at` |
| `not_completed` | Deadline or reserve | Partial result, `retry: true` |
| `no_longer_posted` | Not on the fresh list | Archived content if any |
| `identity_mismatch`, `identity_unconfirmed` | Wrong or ambiguous notice | Content withheld |
| `unread_protected` | `UnreadMode.UNAVAILABLE`, or restoring fails for several notices | Unread notice not opened |
| `unread_not_restored` | Restoration not confirmed | Content returned; journal entry kept for the next call |
| `internal_error` | Unexpected exception | No detail in the response; type and location in the log |
| `attachment_failed`, `attachment_changed`, `attachment_too_large_to_relay`, `response_too_large` | Attachment and size limits | Reason and next step |

**Monitoring**: logs go to standard output and contain time, tool name, duration, counts, error codes, and random identifiers. They contain no titles, bodies, file names, URLs, form fields, or exception messages. Library loggers are limited to `WARNING`, and uvicorn's access log is off. Of their messages only the first line of the template and the type of an exception are written, never the values.

## Testing Strategy

Tests run against `fake_portal.py`, which imitates login, tokens, expiry, unread marking on open, the unread toggle, and attachments, and records every request. Time is injected, so no test waits.

### Unit Tests
- `pages`: flags are read per entry when entries differ (guards against the `get-unipa` defect); login form with and without an error message give different kinds (1.8, 1.10); line breaks and links survive conversion (3.3).
- `matching`: two entries with one key, and a notice that reappears after removal, are ambiguous (6.8, 6.9); changed tokens and order give the same content (6.4); a changed attachment with unchanged text is an update (6.1).
- `pacer`: with a fake clock, call and request spacing, the rolling hour, and the limit after a restart (8.1 to 8.5).
- `archive`: an item over the limit is refused, existing content stays readable, and the size limit 0 accepts any file (5.5, 5.7, 5.10); a crash between blob and row leaves no broken version (5.2).
- `config`: each missing or invalid setting is named and no secret value appears in the message (10.3).

### Integration Tests
- Expired session in the middle of `get_notices`: exactly one new login, and the same call succeeds (1.6). Rejected credentials: exactly one attempt, also after a restart (1.8, 1.9).
- Unread notice fetched, then the call cancelled, the deadline reached, or the process killed: the notice is unread again after the call or, for a killed process, after the restart, and read notices are untouched (7.1, 7.2, 8.10).
- Same title with a changed body: `updated`, and both versions are readable (6.3, 6.5, 6.6).
- Archiving stopped: list, notices, forced fetch, and attachments work, and every response, including argument errors, has the alert (5.6, 5.9).
- A partial list never marks a notice as removed (2.11).

### End-to-End Tests
- Through the real HTTP app, for a 2025-11-25 and a 2026-07-28 client: list, read, and get an attachment as `blob` and as joined base64 parts identical to the file (4.4).
- No token, wrong token, and token in the URL give 401, and the fake portal receives nothing (9.1, 9.2).
- Unique marker strings in credentials, titles, bodies, and file names never appear in captured logs, and credentials never in responses, also when an exception is forced (1.2, 9.5).
- Container: starts as non-root with a read-only root file system, publishes only on `127.0.0.1` by default, and keeps the archive after being recreated (5.2, 10.5, 10.6).

## Security Considerations
- **Exposure**: the process facing the internet holds the credentials. Controls are the token of at least 32 characters, three narrow tools, no URL input, one allowed outbound origin, and a container without privileges.
- **Prompt injection**: a notice may contain text aimed at the agent. The content is separated and labelled, and no tool can write, log in, or delete, so a misled agent can at most read notices within the access limits.
- **Site identity**: the name and address of the university are kept only in git-ignored files (`site.local.md`, `.env`), never in code, tests, tracked documents, or commit messages.
- **Archived data** is not encrypted by the server. It is protected by file permissions; the README recommends an encrypted disk and encrypted backups.
- **Fingerprint**: `scrypt` with a random salt. The credentials are never stored on the volume.

## Deployment
- **Image**: multi-stage build from `uv.lock`, no secrets, `tools/` and `tests/` excluded. It has no `USER`: Docker creates missing directories of the host for root, so the program starts as root, takes them over, and continues as user 10001 before it reads a setting or opens a port. The Administrator builds or loads the image; no registry has it.
- **Compose**: port `${HOST_ADDRESS:-127.0.0.1}:${HOST_PORT:-8765}:8000`, `read_only`, `cap_drop: ALL` with `CHOWN`, `SETGID`, and `SETUID` added for `leave_root`, `no-new-privileges`, `tmpfs` on `/tmp`, `restart: unless-stopped`, `stop_grace_period: 75s`, health check on `/healthz`, log rotation. `./data` and `./config` are mounted. The file has no `build` and no project name, so that a copy in another directory is an installation of its own; `pull_policy: never` keeps Compose from fetching a foreign image of the same name.
- **Credentials**: the Student decided to give the address and the credentials in `.env` or in the Compose file. Whoever may use Docker on the host can read them with `docker inspect`, but such a user has root rights anyway. The README asks for mode 0600.
- **README**: in Japanese (`README.md`) and English (`README.en.md`) with the same commands, which a test compares. It has the setup, an nginx example with a proxy read timeout above `RESPONSE_TIME_SECONDS`, connector registration with the `Authorization` header, backup (stop, copy both directories, start), raising the capacity limit, clearing a login stop, and the statement that only one portal is supported and tested. It does not name the university.
- The development user cannot use Docker, so the Administrator runs the container tests or grants access.

## Open Questions and Risks
- G1 to G10 are answered in `research.md`. Binary attachments between 1.6 MB and the default limit of 5 MB are untested in claude.ai.
- If the Student opens a notice in a browser during the few seconds between the list and the restoration, the server marks it as unread again. The same can happen after a crash. This is accepted.
- If a new notice with the title of the requested one is posted in the seconds between the list and the opening, and the portal finds a notice by its position on the current list and not on the one it sent, the date tells them apart, unless both were posted on the same day. Then the new one is returned as the old one and stays read. This is accepted.
- If the list ever shows another date than the first day of the posting period, that notice always ends as `identity_mismatch` and cannot be read. None of the 87 notices in the archive was like that on 2026-12-28, after the Student had fetched all notices. A start without a readable date is not compared.

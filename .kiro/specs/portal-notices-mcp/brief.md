# Brief: portal-notices-mcp

Japanese strings are kept verbatim where they are literal UI labels or must be matched against the portal.
"Decided by the user" marks a decision that must not be changed without asking the user.

## Problem
A university student (single user) logs in to the student portal every morning, reads the notices (掲示), and picks out the important ones by hand. They want to delegate this to Claude, but the portal has no public API, and handing the ID and password to an LLM is unsafe.

## Current State
- The target is the portal of one university. Its name, address, and other identifying values are in `site.local.md`, which is git-ignored (decided by the user). Never copy them into tracked files or commit messages.
- The portal runs UNIVERSAL PASSPORT RX and is reachable from off campus.
- Login uses the direct login form on the standard RX login page (`/uprx/up/pk/pky001/Pky00101.xhtml`) (decided by the user).
  - The page labels this form as being for guarantors (保証人), but student accounts can also log in with ID and password only (confirmed by the user). No IdP is involved.
  - The form structure matches what `get-unipa` expects (checked on the public page, 2026-12-25).
  - The SAML login through the university IdP, reached from the student link, is not used.
- Greenfield project: no existing code or specs.
- University constraints (as stated by the user): credentials must not be placed on third-party servers, and mass automated access is not allowed.

## Desired Outcome
- MCP clients such as Claude Duet can get the notice list and notice bodies through read-only tools.
- Every notice posted on the portal at the time of access, not only recent ones, can be retrieved: list entry, body, and attachments (decided by the user).
- Once a notice has been fetched through MCP, its body and attachments are all archived on the server and stay readable after the notice disappears from the portal (decided by the user).
- Access through MCP does not turn notices into "read" on the portal (decided by the user).
- Only important notices are reported to the user each morning. Claude's side handles triggering, judging what is new and important, and reporting.
- Credentials never appear in tool inputs, tool outputs, error messages, or logs.
- Credential storage and access to the university stay entirely within a server the user manages.

## Approach
**Direct HTTP + on-demand fetching (option 3, chosen by the user)**

An MCP server running in one container fetches notices from the portal over HTTP when a tool is called, then formats and returns them. No browser is used.

All login handling happens inside the MCP server (decided by the user):
- The logged-in session is kept in memory and reused by later calls.
- If the session has expired when a tool is called, the server logs in again automatically and continues to fetch the data. The calling Claude does not need to be aware of the re-login.
- There is no login tool.

Reasons for this choice:
- It is the simplest layout: one container and no scheduler. Archived notices live on a persistent Docker volume, with no separate database server.
- The Playwright image is about 970 MB compressed, while the Python slim image is about 44 MB.

Tech stack (language: Python; versions as of 2026-12-25; details to be settled in the design phase):

| Role | Proposed | Reason |
|---|---|---|
| Language / runtime | Python 3.14 | The RX reference implementations are in Python; HTTP and SQLite need few extra parts |
| MCP / HTTP server | Official SDK `mcp` 2.4, `MCPServer` (Starlette inside) | Supports the latest spec (2026-07-28). No separate web framework needed. The static token check is a small addition |
| Portal communication | `httpx2` (changed from `httpx` in the design phase) | Handles cookies out of the box; already a dependency of the MCP SDK |
| HTML parsing | Beautiful Soup 4 + `html5lib` | Parses broken HTML by the same rules as browsers. `html5lib` has had no release since 2020, so compare it with `lxml` in design |
| Notice archive | SQLite (standard `sqlite3`) | No separate server needed |
| Attachment archive | Files on the volume, named by the SHA-256 of their content | Avoids duplicates and also serves update detection |
| Package management | uv | |
| Tests / static checks | pytest, Ruff, pyright. Tests use saved HTML and never connect to the portal | |
| Deployment | Docker Compose, `python:3.14-slim-trixie`, non-root, `secrets`, HTTPS through a reverse proxy | |

Rejected alternatives:
- **TypeScript (SDK v2 + Hono 4 + jsdom)**: worked in a prototype. No RX reference implementation, and extra parts are needed for things like cookie handling.
- **HTTP + scheduled collection (two containers)**: would keep credentials out of the public-facing part and fix the number of accesses, but adds components.
- **Browser (Playwright) + scheduled collection**: heavy image. Kept as the fallback if fetching over HTTP proves impossible.

Risks accepted with option 3, and mitigations:
- **The public-facing process holds the credentials**: authenticate with a static token, pass credentials read-only, run the container as non-root, keep the tool surface narrow.
- **The public-facing process can also read archived notices, including personal ones**: same mitigations, plus restrict which server users can read the archived data.
- **The number of Claude's calls affects the number of portal accesses**: enforce limits on the server side (see Constraints).

## Scope
- **Supported university**: the target portal only at first. Whether it works with RX at other universities is checked from the release candidate (RC) onward (decided by the user). Until then, do not build for other universities. Only keep university-specific values (such as the URL) in configuration.
- **In**:
  - Login to UNIVERSAL PASSPORT RX, session keeping, expiry detection, and automatic re-login
  - Fetching the notice list and bodies, and converting them to text. Covers every notice, including those addressed to the individual (such as summons); nothing is excluded (decided by the user)
  - Three read-only MCP tools (see Tool Layout)
  - Attachment retrieval, as a tool separate from notice retrieval (decided by the user)
    - When a notice is fetched and has attachments, the response says so. Their content is not included in that response.
    - The server also downloads and archives the attachments when it fetches the notice, and serves later requests from the archive. Attachments that could not be archived are fetched from the portal and returned directly (decided by the user).
    - The LLM decides whether it needs an attachment, and calls the separate tool only then.
  - Persistent archive of fetched notices (body and attachments), and serving notices that have disappeared from the portal
  - Preserving the unread state on the portal
  - Detecting notice updates by comparing hashes, and forced fetching from the portal
  - Limiting access to the portal
  - Static token authentication on the MCP endpoint
  - Dockerfile, Compose configuration, and instructions for HTTPS exposure and registration in Claude
- **Out**:
  - Judging what is new or important, the morning trigger, and notifying the user (Claude's side)
  - Write operations on the portal (submitting answers, course registration, changing flags, and so on). The only exception is the server's internal restoration of the unread state
  - Anything other than notices, such as timetable, assignments, syllabus, and grades (future candidates; see Upstream / Downstream)
  - Multiple users, OAuth
  - Login through the university IdP. Reconsider if direct login stops working in the future
  - Recovering notices that disappeared from the portal before their body was ever fetched through MCP
  - Full-text search over bodies that includes unfetched notices (it would require opening every notice, leading to mass access)

## Tool Layout
The three-tool layout is decided by the user. Input and output details are settled in requirements.md and the design phase.

| Tool | Input | Returns |
|---|---|---|
| `list_notices` | Title search term, unread only, posted or no longer posted, count, continuation position (all optional) | Total count, whether more remain, time the portal was checked, and for each notice: ID, title, unread, attention mark, posting date (if available), time the server first saw it, whether it is still posted, whether it is archived, time the archived data was fetched |
| `get_notices` | Notice IDs (multiple, up to about 10 per call), whether to force a fetch (off by default), version (latest by default) | Body, sender, category, posting period, fetch time, whether it came from the archive or the portal, whether it changed since the previous fetch, existing versions, attachment list (attachment ID, file name, type, size) |
| `get_attachment` | Attachment ID, return format (binary or base64 text), continuation position for base64 | Attachment content |

- `list_notices` checks the portal's list first. Notices no longer on the portal are merged in from the archive and marked as no longer posted (decided by the user).
- `get_notices` returns archived data if it exists; otherwise it fetches from the portal and archives the result. When a forced fetch is requested, it fetches from the portal again even if archived (decided by the user).
- A forced fetch also downloads the attachments again. `get_attachment` serves archived data if it exists, otherwise fetches from the portal, and has no force option.
- With no conditions, `list_notices` covers every notice. When there are many, it returns them in parts and always reports the total count and that more remain. It never truncates silently.
- Reading the next part of a split list uses the list obtained by the first call and does not access the portal again.
- The server does not decide whether a notice is new. It returns only facts that help decide (posting date, first-seen time, unread) and leaves the judgment to the LLM (decided by the user).
- Archived notices are still returned when the portal cannot be reached. In that case the response always says that the data is not current and when it was last fetched.
- Login, changing read state or flags, fetching by URL, and deleting archived notices are not offered as tools.

### Identity and update detection
- A notice can be updated while keeping the same title. Hashes are used to verify whether it is the same (decided by the user).
- **Content hash**: computed from the body, title, sender, category, posting period, and the hash of each attachment. When a notice is fetched again, it is compared with the archived one; a difference means it was updated.
- After an update, the new version is returned by default and the response says that it changed. Old versions are also kept and can be read through `get_notices` by specifying the version, so that the LLM can compare changes (decided by the user).
- Exclude values that change independently of the content, such as tokens and display-order IDs, from the hash.
- **Matching with the list**: the content hash cannot be computed until the body is opened. Matching a list entry to archived data therefore uses information available in the list (title, posting date, and so on; prefer a permanent portal ID if one exists).
- When the match is ambiguous, for example several notices share a title, do not use archived data: fetch from the portal and verify by content hash. Never return the body of a different notice.
- Known limitation: updates not visible in the list (such as edits to the body only) go undetected until a forced fetch. Always return the fetch time of archived data so that the LLM can decide.

### How attachments are returned (decided by the user)
- Default: binary as defined by the MCP spec (`blob` in `EmbeddedResource`; `ImageContent` for images).
- For agents that cannot handle binary: base64-encoded text.
- MCP has no way for an agent to announce whether it can handle binary, so the server does not detect it. The LLM chooses through a tool argument.
- Base64 text can be returned in parts so that it fits the result limit.
- Known limitation: an agent that cannot run code cannot read the content from base64 text, and base64 uses many characters.

## Boundary Candidates
- **Portal client**: login, expiry detection and re-login, carrying tokens forward, HTML parsing. Contains the impact of portal page changes. Switching to a browser-based method should only touch this part.
- **Archive**: storing notices and attachments, assigning stable identifiers, hash-based update detection, recording that a notice is no longer posted, search. Independent of the portal.
- **Access control**: intervals, concurrency, total limit, stopping after a login failure.
- **MCP layer**: tool definitions, input validation, static token authentication, error message formatting.
- **Deployment**: Dockerfile, Compose, secret passing, reverse proxy configuration example.

## Out of Boundary
- No general-purpose browsing tools, such as fetching arbitrary URLs or operating arbitrary pages.
- No way to set, change, or read credentials through MCP.
- Judging compliance with the university's terms of use is the user's responsibility.

## Upstream / Downstream
- **Upstream**: the university's UNIVERSAL PASSPORT RX; the server's HTTPS environment (domain, certificate, reverse proxy)
- **Downstream**: Claude Duet, Claude custom connectors, Claude Code. A move to scheduled collection is a future candidate.
- **Information the user wants to make available through MCP in the future** (each as a separate spec, started after notice retrieval works):
  | Information | What is known so far |
  |---|---|
  | Timetable (時間割) | `get-unipa` reads course name, course code, day of week, and period from the クラスプロファイル page (it has a bug that swaps the course name and internal ID). Room and instructor are not covered |
  | Assignments (課題) | Another public project (for RX at University of Hyogo) reads them over HTTP only |
  | Syllabus (シラバス) | No reference implementation checked. The login page of the target portal has a public viewing link (guest login), so it may be retrievable without the student's credentials |
  | Grades (成績) | No reference implementation checked. Sensitive data: the user decides, when work starts, what may be sent to Claude and whether to archive it on the server |
- **What this spec should do for them**: keep login, session, and access control separate from notice handling so that later specs can reuse them. Do not build processing or tools for future features now.

## Existing Spec Touchpoints
- **Extends**: none
- **Adjacent**: none

## Constraints
### Security
- Credentials are a read-only file passed through Compose `secrets`. Do not write them directly in `docker-compose.yml`, to avoid leaking them into git or through `docker inspect`. If environment variables are used, load them from a file outside git.
- The bodies of all notices, including personal ones, are sent to Claude (Anthropic). The user accepts this as a condition of use.
- Notice bodies can contain personal information, so do not log them.
- Treat archived data as containing personal information and do not expose it outside the server. Keep it out of git and the container image.
- Notice bodies are external text. State in the tool descriptions that they are data, not instructions.

### Portal access
- Access is limited at three levels (decided by the user). The numbers are configurable.
  1. **Tool calls**: calls that connect to the portal run at most once every 10 seconds. If the interval is too short, wait for the remaining time instead of returning an error.
  2. **HTTP requests within a call**: always serial, at least 1 second apart.
  3. **Total**: at most 200 HTTP requests per hour, as an emergency stop in case the LLM keeps calling. When reached, return archived data only and say so in the response.
- Forced fetches, login, attachment downloads, and unread restoration all count toward the limits. Calls served from the archive alone count toward none of them.
- `list_notices` checks the portal on every call. Concurrent calls share the result of a single check.
- Fetch the body of requested notices only, and serve archived ones from the archive. Fetch again only when a forced fetch is requested or when the match is ambiguous.
- Record a notice as no longer posted only when the whole list was fetched successfully and the notice was not in it. Never mistake a failed fetch for removal.
- Re-login because of an expired session happens at most once per tool call. If the session still looks expired right after re-login, return an error instead of repeating.
- If the ID or password is rejected, stop all further automatic logins to prevent an account lock. Handle this separately from session expiry. Tool responses must show that login is stopped.

### Preserving the unread state
- Fetching a body or attachment, including by forced fetch, must not leave a previously unread notice marked as read.
- The method is chosen after checking the real portal, in this order of preference:
  1. If there is a way to fetch without marking as read, use it.
  2. Otherwise, the server restores the unread state with the portal's own function right after fetching. Only for notices that were unread before the fetch. Verify that it worked, and report a failure in the tool response.
- If neither is possible, do not fetch the bodies of unread notices, and ask the user how to proceed.

### Claude side
- Custom connectors connect from Anthropic's cloud, so an HTTPS URL reachable from the internet is required.
- Limits on claude.ai and Desktop: 240 seconds per tool call, about 150,000 characters per result. Aim to respond within 60 seconds.
- Receive the static token in a standard header such as `Authorization`. Never put it in the URL.

### Archive capacity (decided by the user)
- The archive has a configurable capacity limit. When it is reached, stop archiving new content and never delete what is already archived.
- Only archiving stops. Every other function continues, and content that cannot be archived is fetched from the portal and returned directly.
- The maximum size per file for archiving is a setting; 0 means unlimited. The default is 0 (proposed, to match the decision to archive all attachments). Larger files are not archived but can still be fetched directly.
- While archiving is stopped, every tool response carries a notice in a dedicated area, addressed to the LLM, asking it to have the MCP administrator take action.

### Runtime environment (if deployed on the development machine)
- The deployment server is undecided, so do not depend on this machine. Keep the public URL and the archive location configurable.
- ARM64. About 1.7 GB of free disk space (97% used, as of 2026-12-25).
- Archived attachments keep growing, so the capacity limit above needs a value that fits the disk. Do not silently skip what could not be archived; report it in the response.
- Ports 80, 443, 3000, and 8080-8082 are in use. Publish the container port on `127.0.0.1` only.
- The development user has no permission to use Docker.
- Python 3.12 is installed, but `python3-venv` and uv are not.

## Research Notes
- Checked the public library [book000/get-unipa](https://github.com/book000/get-unipa) (Python, MIT) on 2026-12-25.
  - It exists, and version 0.8.0 is on PyPI. Last updated in June 2022; the repository is archived and unmaintained.
  - It implements login, the notice list, and notice bodies over HTTP only. Attachment retrieval and read/unread operations are not implemented (issues #45 and #46 are still open).
  - Its login flow still contains development code that writes portal information items to `hoge.html` and prints their titles to standard output. Do not use it as a dependency; use it only as a reference for the procedure.
  - On three public RX login pages (University of Fukui, Nagoya University of Arts and Sciences, Kyoto University of Foreign Studies), the form and field names (`loginForm`, `loginForm:userId`, `loginForm:password`, `loginForm:loginButton`) and `javax.faces.ViewState` matched what the code expects.
  - Whether the pages after login (tokens such as `rx-token`, notice list, notice body) still match is unverified.
- The public project [mahhy122/unipa-scraping](https://github.com/mahhy122/unipa-scraping) (Python, for RX at University of Hyogo, updated April 2026) logs in with `requests` only and reads the assignments page using the same tokens such as `rx-token`. It uses Selenium to get attachments. It shows no license, so do not reuse its code.
- Notes on RX login pages at other universities include: a ban on simultaneous logins from multiple devices (University of Fukui), automatic logout after 60 minutes of inactivity (Nagoya University of Arts and Sciences), and daily maintenance within roughly 2:00-5:00 (all three).
- Nearly all requests are POST. Extract `rx-token`, `rx-loginKey`, `rx-deviceKbn`, `rx-loginType`, and `javax.faces.ViewState` from each response and carry them into the next request.
- According to `get-unipa`, notice element IDs are assigned by display order and are not permanent. The server needs its own stable identifiers.
- From the list, `get-unipa` reads only the title, attention mark, flag, and unread state. Sender, category, and posting period come from the body page.
- Python prototype: verified installing the dependencies, no known vulnerabilities (`pip-audit`), and parsing mock RX HTML with Beautiful Soup + `html5lib`. Running as an MCP server on Python 3.14 was verified in the design phase (see research.md).
- TypeScript prototype (rejected stack): verified a 401 without the static token, initialization from a 2025-11-25 client, a tool that takes 8 seconds to respond, and a response with an embedded PDF (`blob`).

### Attachment delivery methods (researched 2026-12-25)
- **Claude's file transfer feature** (`io.modelcontextprotocol/files`, an experimental extension): according to the official help, it works only for connectors listed in the official directory, not for custom connectors. It also does not work in most scheduled cloud tasks. Not usable here.
- **Embedding in the tool result** (`blob` in `EmbeddedResource`): allowed by the MCP spec, but support on Claude's side is unreliable.
  - It used to cause a validation error, reported as fixed in the desktop app since 2.31226.0 (anthropics/claude-ai-mcp#1086, maintainer comment of 2026-12-24).
  - The same comment says some chats may still treat the file as an unsupported type (#287, open).
  - Behavior in Claude Duet is unknown and unverified.
  - If the result limit (about 150,000 characters) also applies to base64, the original file can be at most about 110 KB.
- Decision: embedding (`blob`) is the default, with base64 text as the alternative.
- **Text** and **images** are officially documented as supported tool results. If Duet can read neither `blob` nor base64, propose server-side text extraction to the user.
- References: https://claude.com/docs/connectors/building/files.md , https://support.claude.com/en/articles/18534325

### Findings on the target portal (2026-12-25, public pages only)
- Daily maintenance is 2:00-5:00 (JST). Schedule the morning retrieval after 5:00.
- The login page shows no ban on simultaneous logins, which matches the user's understanding.
- The top URL moves to `/uprx/` by an HTML `meta refresh`, not an HTTP redirect, so point the client directly at a URL under `/uprx/`.

## Open Questions
To check against the real portal at the very start of implementation:
1. Can login, the list, and bodies be fetched over HTTP only? If not, reconsider the browser-based method.
2. Does opening a body mark the notice as read on the portal? If so, is there a way to fetch without marking it, or a function to set it back to unread?
3. Is the posting date available on the list page?
4. Do notices have a permanent ID? If not, can different notices with the same title be told apart using list information alone?
5. What does the portal return when the session has expired? (Used to decide on re-login.)
6. Do notices addressed to the individual appear in the same list as general ones, or in a separate tab or page?
7. How many notices are there in total, and does the portal's list have pagination or a display limit?
8. Can attachments be downloaded over HTTP only? Which file types are common?
9. Does the server's login affect the user's own browser session?
10. Can Claude Duet read a PDF embedded in a tool result (`blob`), and up to what size? This can be tested with a dummy PDF, without connecting to the portal.

For the user to decide before deployment:
1. The deployment server, the domain to use, and the storage available for archived data (undecided as of 2026-12-25).

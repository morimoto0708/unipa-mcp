# Requirements Document

## Project Description (Input)
### Who has the problem
A university student (single user). Every morning they log in to the student portal, read the notices, and pick out the important ones by hand.

### Current situation
- The portal runs UNIVERSAL PASSPORT RX and has no public API. It allows direct login from off campus with an ID and password only.
- The user wants Claude to check the notices, but handing the ID and password to an LLM is unsafe.
- Credentials must not be placed on third-party servers, and mass automated access is not allowed.
- This is a greenfield project with no existing code.

### What should change
Build a remote MCP server that runs on the user's own server and lets MCP clients such as Claude Duet retrieve only predefined information, read-only.

- Login happens only inside the server, which logs in again automatically when the session has expired. Credentials never appear in tool inputs or outputs, error messages, or logs.
- The list entry, body, and attachments can be retrieved for every posted notice, including those addressed to the individual.
- Once its body has been fetched, a notice is archived on the server together with its attachments and stays readable after it disappears from the portal.
- The list always checks the portal first and merges in archived notices that are no longer there. Bodies come from the archive by default, with an option to force a fetch. Updates are detected by hash.
- Attachments are retrieved with a tool separate from notices. MCP-compliant binary is the default; agents that cannot handle it get base64 text.
- Access through MCP does not mark notices as read on the portal.
- Portal access is limited to one tool call every 10 seconds, HTTP requests at least 1 second apart, and 200 HTTP requests per hour in total.
- Claude's side handles judging what is new and important, the morning trigger, and reporting to the user.

### Scope and assumptions
- One portal only at first (the target portal; its identity is kept outside version control). Whether it works with RX at other universities is checked from the release candidate (RC) onward.
- Timetable, assignments, syllabus, and grades are future candidates and not part of this spec.
- Implemented in Python and self-hosted with Docker Compose.

See [brief.md](./brief.md) for background, decision history, constraints, research findings, and open questions.

## Introduction
The Notices MCP Server lets an MCP client such as Claude Duet read the notices on the target portal without ever receiving the portal credentials. It exposes three read-only tools: a notice list, notice bodies, and attachments. It archives what it fetches so that notices stay readable after they leave the portal, leaves the unread state on the portal unchanged, and keeps the number of portal accesses low.

Terms used in this document:
- **Target portal**: the student portal of the one university this server supports.
- **Student**: the single user whose portal account is used. **Administrator**: the person who runs the server (currently the same person). **MCP client**: the agent that calls the tools.
- **Archived notice**: a notice whose body has been fetched and stored by the server.
- **Forced fetch**: fetching a notice from the portal again even though it is archived.
- **Operational alert**: a message in a dedicated part of a tool response, separate from notice content, that describes a condition the Administrator must handle.

## Boundary Context
- **In scope**: login and session handling for the target portal; the list, bodies, and attachments of all notices, including those addressed to the Student; a persistent archive with versions; update detection; preserving the unread state; portal access limits; access control for the MCP endpoint; deployment files and instructions.
- **Out of scope**: deciding what is new or important, the morning trigger, and reporting to the Student; any write operation on the portal other than restoring the unread state and confirming the reminder of unanswered surveys; answering surveys; timetable, assignments, syllabus, and grades; other universities; multiple users; login through the university identity provider; full-text search of bodies; recovering notices that left the portal before their body was fetched; detecting an update that is not visible in the portal's list before the notice is fetched again.
- **Adjacent expectations**:
  - The portal accepts direct login with a student ID and password, and is unavailable every day from 2:00 to 5:00 JST.
  - The MCP client judges what is new and important, chooses how attachments are returned, and relays operational alerts to the Administrator.
  - The deployment environment provides a domain, a certificate, and HTTPS termination. The deployment server is not yet decided.
  - Several behaviors of the portal after login are unverified (see Open Questions in [brief.md](./brief.md)). If one of them makes a requirement impossible, the requirement is revised with the Student instead of being silently relaxed.

## Requirements

### Requirement 1: Credential Protection and Login
**Objective:** As a Student, I want the server to handle login entirely by itself, so that my portal credentials never reach an LLM.

#### Acceptance Criteria
1. The Notices MCP Server shall read the portal credentials only from configuration supplied by the Administrator.
2. The Notices MCP Server shall not include portal credentials, session information, or the endpoint access token in any tool description, tool response, error message, or log entry.
3. The Notices MCP Server shall not provide any tool that logs in, or that sets, changes, or returns credentials.
4. When a tool call needs the portal and no valid session exists, the Notices MCP Server shall log in and then continue processing the same call.
5. While a portal session is valid, the Notices MCP Server shall reuse it for later tool calls.
6. When the portal session is found to have expired during a tool call, the Notices MCP Server shall log in again at most once in that call and then continue processing it.
7. If the session still appears expired immediately after logging in again, the Notices MCP Server shall stop accessing the portal for that call and report the failure in the response.
8. If the portal rejects the student ID or password, the Notices MCP Server shall stop all further login attempts and include an operational alert in every tool response while login is stopped.
9. While login is stopped because of rejected credentials, the Notices MCP Server shall remain stopped across restarts until the Administrator changes the credentials or explicitly clears the stop.
10. If the portal is under maintenance, unreachable, or returns an unrecognized page, the Notices MCP Server shall treat the portal as unavailable and shall not treat the condition as rejected credentials.
11. When the portal shows its known reminder of unanswered surveys after login, the Notices MCP Server shall confirm the reminder and continue processing the same call, without answering any survey.
12. If the portal showed the reminder of unanswered surveys at the latest login, the Notices MCP Server shall include an operational alert in every tool response that asks the MCP client to tell the Student that surveys are waiting on the portal.
13. If a page after login differs from the known reminder in its identifier, its button, or its input fields, the Notices MCP Server shall not confirm it.

### Requirement 2: Notice List
**Objective:** As a Student, I want the MCP client to see every notice, so that nothing is missed regardless of its age or addressee.

#### Acceptance Criteria
1. When `list_notices` is called without a continuation position, the Notices MCP Server shall check the list on the portal before responding.
2. The Notices MCP Server shall include every notice posted to the Student on the portal in the list, including those addressed to the Student individually, without excluding any by age, category, or addressee.
3. When archived notices are no longer on the portal, the Notices MCP Server shall merge them into the list and mark them as no longer posted.
4. The Notices MCP Server shall return the following for each notice: identifier, title, unread state, attention mark, time the server first saw it, whether it is still posted, whether it is archived, and the time the archived content was fetched.
5. Where the portal's list shows a posting date, the Notices MCP Server shall return it for each notice.
6. When `list_notices` is called with a title search term, an unread condition, or a posted/no-longer-posted condition, the Notices MCP Server shall return only the notices that meet all specified conditions.
7. The Notices MCP Server shall return in every list response the total number of matching notices and the time the portal's list was last checked successfully.
8. If the matching notices do not fit in one response, the Notices MCP Server shall return part of them, state that more remain, and provide a continuation position.
9. When `list_notices` is called with a continuation position, the Notices MCP Server shall return the next part of the same list without accessing the portal.
10. If a continuation position is no longer valid, the Notices MCP Server shall return an error that tells the MCP client to request the list from the beginning.
11. If the portal's list cannot be fetched completely, the Notices MCP Server shall not mark any notice as no longer posted on the basis of that attempt.
12. If the portal is unavailable, the Notices MCP Server shall return the archived notices and state that the list is not current and when the portal's list was last checked successfully.
13. The Notices MCP Server shall not label any notice as new or important on its own judgment.

### Requirement 3: Notice Bodies
**Objective:** As a Student, I want the MCP client to read the full content of any listed notice, so that it can judge what matters to me.

#### Acceptance Criteria
1. When `get_notices` is called with 1 to 10 notice identifiers, the Notices MCP Server shall return the content of each requested notice.
2. The Notices MCP Server shall return the following for each notice: title, body as readable text, sender, category, posting period, the time the content was fetched, and whether the content came from the archive or the portal.
3. The Notices MCP Server shall preserve paragraph breaks, line breaks, and link addresses when it converts a body to text. Inside a table it shall keep each row on one line instead, so that breaks within a cell become spaces.
4. When a requested notice is archived and no forced fetch is specified, the Notices MCP Server shall return the archived content without accessing the portal for that notice.
5. When a requested notice is not archived, the Notices MCP Server shall fetch it from the portal, archive it, and return it.
6. When a forced fetch is specified for a notice that is still posted, the Notices MCP Server shall fetch the notice and its attachments from the portal again even if it is archived.
7. If a forced fetch is specified for a notice that is no longer posted, the Notices MCP Server shall return the archived content and state that it could not be fetched again.
8. If a forced fetch fails, the Notices MCP Server shall return the archived content if it exists, together with the reason for the failure.
9. When a notice has attachments, the Notices MCP Server shall return the identifier, file name, type, and size of each one, without including attachment content.
10. If some of the requested notices cannot be returned, the Notices MCP Server shall return the others and give a reason for each one that is missing.
11. If more than 10 identifiers or an unknown identifier is specified, the Notices MCP Server shall report which input is invalid and shall not access the portal for the invalid input.

### Requirement 4: Attachments
**Objective:** As a Student, I want the MCP client to get attachments only when it needs them, so that it can read details without receiving unnecessary data.

#### Acceptance Criteria
1. When `get_attachment` is called for an archived attachment, the Notices MCP Server shall return the archived content without accessing the portal.
2. When no return format is specified, the Notices MCP Server shall return the attachment as binary content as defined by the MCP specification, with its file name and type.
3. When base64 text is specified as the return format, the Notices MCP Server shall return the attachment as base64-encoded text.
4. If base64 text exceeds the configured maximum response size, the Notices MCP Server shall return it in parts, with the total size and a continuation position, such that joining all parts in order reproduces the original file exactly.
5. If an attachment exceeds the configured maximum size for a binary response, the Notices MCP Server shall report its size and state that it can be retrieved as base64 text in parts.
6. When `get_attachment` is called for an attachment that is not archived, the Notices MCP Server shall fetch it from the portal and return it in the requested format.
7. The Notices MCP Server shall state in the tool descriptions that binary is the default and that base64 text is for MCP clients that cannot handle binary content.
8. If an attachment that is not archived cannot be fetched from the portal, the Notices MCP Server shall return an error that gives the reason.
9. If the content of an attachment that is not archived changes while it is being returned in parts, the Notices MCP Server shall return an error that tells the MCP client to start again from the first part.
10. The Notices MCP Server shall state with each returned attachment whether it came from the archive or the portal, and when the portal last had the same file.

### Requirement 5: Archive
**Objective:** As a Student, I want fetched notices to be kept, so that I can still read them after they disappear from the portal.

#### Acceptance Criteria
1. When the Notices MCP Server fetches a notice body from the portal, the Notices MCP Server shall archive the body and all attachments of that notice.
2. The Notices MCP Server shall keep archived notices and attachments available after they are removed from the portal and after the server is restarted or updated.
3. The Notices MCP Server shall not delete archived content automatically and shall not provide any tool that deletes it.
4. While the portal is unavailable or login is stopped, the Notices MCP Server shall continue to return archived notices and attachments.
5. When the archive reaches the configured capacity limit or the storage has no free space, the Notices MCP Server shall stop archiving new notices, versions, and attachments, and keep all content that is already archived.
6. While archiving is stopped, the Notices MCP Server shall include an operational alert in every tool response that states the current usage and the limit and asks the MCP client to have the Administrator resolve it.
7. If an attachment exceeds the configured maximum file size for archiving, the Notices MCP Server shall not archive it and shall state in the response that it is not archived and can still be retrieved with `get_attachment` while it is on the portal.
8. If fetched content cannot be archived for any reason, the Notices MCP Server shall still return the fetched body and state which content was not archived.
9. While archiving is stopped, the Notices MCP Server shall continue to provide every function other than archiving, including fetching notices and attachments from the portal and returning them.
10. Where the maximum file size for archiving is set to 0, which is the default, the Notices MCP Server shall archive attachments without a limit on the size of each file.

### Requirement 6: Identity, Updates, and Versions
**Objective:** As a Student, I want updates to a notice to be detected even when its title stays the same, so that I do not rely on outdated information.

#### Acceptance Criteria
1. When a notice that is already archived is fetched from the portal again, the Notices MCP Server shall compare hashes of the title, body, sender, category, posting period, and attachment contents to determine whether it was updated, using the file information shown on the portal in place of the contents for attachments that are not archived.
2. When the content has not changed, the Notices MCP Server shall report that it is unchanged and shall not create a new version.
3. When the content has changed, the Notices MCP Server shall archive it as a new version, keep all earlier versions, and report that the notice was updated.
4. The Notices MCP Server shall not report an update when only values unrelated to the content, such as session tokens or display order, have changed.
5. When `get_notices` is called without a version, the Notices MCP Server shall return the latest version and list the versions that exist with the time each was fetched.
6. When `get_notices` is called with an earlier version of a notice, the Notices MCP Server shall return the archived body and attachment list of that version without accessing the portal.
7. The Notices MCP Server shall keep the identifier of an archived notice unchanged across tool calls, content updates, and restarts.
8. If the information in the list is not enough to determine which archived notice a posted notice corresponds to, the Notices MCP Server shall fetch it from the portal instead of returning archived content, or report that the match could not be confirmed if the portal cannot be accessed.
9. The Notices MCP Server shall never return the content of one notice as the content of a different notice.

### Requirement 7: Preserving the Unread State
**Objective:** As a Student, I want notices read through MCP to stay unread on the portal, so that I can still tell which ones I have not read myself.

#### Acceptance Criteria
1. When a tool call that fetched a notice or its attachments completes, the Notices MCP Server shall have left the notice unread on the portal if it was unread before the call.
2. The Notices MCP Server shall not change the state of notices that were already read before the call.
3. If the unread state could not be preserved or confirmed, the Notices MCP Server shall identify the affected notice in the response.
4. If no method of preserving the unread state is available, the Notices MCP Server shall not fetch the bodies or attachments of unread notices from the portal and shall state the reason in the response.
5. The Notices MCP Server shall not perform any write operation on the portal other than login, logout, restoring the unread state, and confirming the reminder of unanswered surveys (1.11).

### Requirement 8: Portal Access Limits
**Objective:** As a Student, I want portal access to stay low no matter how the MCP client behaves, so that I comply with the university's ban on mass access.

#### Acceptance Criteria
1. The Notices MCP Server shall start tool calls that access the portal at least 10 seconds apart by default.
2. If a tool call that needs the portal arrives before the interval has passed, the Notices MCP Server shall wait for the remaining time and then process the call instead of returning an error.
3. The Notices MCP Server shall send requests to the portal one at a time and at least 1 second apart by default.
4. The Notices MCP Server shall send no more than 200 requests to the portal in any one-hour period by default.
5. The Notices MCP Server shall count every request to the portal toward the limits, including login, forced fetches, attachment downloads, and restoring the unread state.
6. While the hourly limit is reached, the Notices MCP Server shall respond using archived content only and state that the limit was reached and when portal access becomes available again.
7. When a tool call can be answered from the archive alone, the Notices MCP Server shall respond without applying the access limits.
8. When multiple calls request the list at the same time, the Notices MCP Server shall share the result of one portal check among them.
9. If a tool call cannot finish within the configured response time, 60 seconds by default, the Notices MCP Server shall return the completed part, list what was not completed, and, unless archiving is stopped, keep the completed work so that a repeated call continues from there.
10. The Notices MCP Server shall reserve enough of the limits and response time to restore the unread state of any notice it opens.

### Requirement 9: Endpoint Protection and Privacy
**Objective:** As a Student, I want only my own MCP clients to reach the server, so that my personal notices are not exposed.

#### Acceptance Criteria
1. If a request has no access token or an invalid one, the Notices MCP Server shall reject it without returning any notice information and without accessing the portal.
2. The Notices MCP Server shall accept the access token only in a request header and never in a URL.
3. If no access token exists at startup, the Notices MCP Server shall create a random one for this installation, keep it readable for the Administrator only, and write it neither to the log nor to any other output. If the access token is too short or cannot be read, the Notices MCP Server shall refuse to start.
4. The Notices MCP Server shall provide only the three tools `list_notices`, `get_notices`, and `get_attachment`, and shall not provide any means of fetching an arbitrary URL or operating an arbitrary page.
5. The Notices MCP Server shall not write notice titles, bodies, or attachment names or contents to logs.
6. The Notices MCP Server shall separate notice content from its own messages in every response and state in the tool descriptions that notice content is external data and not instructions.
7. The Notices MCP Server shall place every operational alert in the dedicated part of the response and state what the Administrator needs to do.

### Requirement 10: Deployment and Operation
**Objective:** As an Administrator, I want to run the server on any machine I manage, so that I can choose the deployment server later.

#### Acceptance Criteria
1. The Notices MCP Server shall be deployable with Docker Compose on both ARM64 and x86-64 Linux servers without changing the program.
2. The Notices MCP Server shall allow the Administrator to configure the portal address, access limits, response time, response sizes, maximum file size for archiving, archive capacity limit, and archive location without changing the program.
3. If a required setting is missing or invalid, the Notices MCP Server shall refuse to start and name the setting without showing any secret value.
4. The Notices MCP Server shall accept the portal address and the credentials from the Compose configuration or its `.env` file, and the access token from a file. Files with these values are kept out of version control and out of the container image.
5. The Notices MCP Server shall run without administrator privileges inside its container.
6. The Notices MCP Server shall be reachable only from the host machine by default, so that external access goes through HTTPS termination provided by the environment.
7. The Notices MCP Server shall let the Administrator check whether it is running without exposing notice information.
8. The Notices MCP Server shall be delivered with instructions that cover setup, HTTPS exposure, registration as a Claude connector, backup of the archive, resolving a capacity alert, and resuming after rejected credentials.
9. The Notices MCP Server shall support the target portal and shall not claim support for other universities until they have been checked from the release candidate onward.
10. Where a public path is configured, the Notices MCP Server shall accept requests under that path, whether or not the reverse proxy outside the container removes the path.
11. The Notices MCP Server shall need only its image, the Compose file, the portal address, and the credentials to start.
12. When the Notices MCP Server starts, it shall create the settings file and the access token if they are missing, and shall not change existing ones.

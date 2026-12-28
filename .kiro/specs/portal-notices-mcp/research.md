# Research & Design Decisions

## Summary
- **Feature**: `portal-notices-mcp`
- **Discovery Scope**: New Feature / Complex Integration (full discovery, 2026-12-25)
- **Key Findings**:
  - The chosen Python stack works as an MCP server on Python 3.14 for both current and 2025-era clients.
  - The SDK's default error path skips our alerts and logs exception messages; one method override fixes both.
  - The RX list has a per-notice unread checkbox that users can change, so restoring the unread state is plausible. It is unproven on the target portal.

Earlier findings (delivery of attachments, login page of the target portal, comparison of languages) are in [brief.md](./brief.md) and are not repeated here.

## Research Log

### MCP Python SDK 2.4.1 on Python 3.14.11
- **Context**: Running the Python stack as a server had not been verified.
- **Sources Consulted**: Installed SDK source; local prototype on ARM64; https://py.sdk.modelcontextprotocol.io/v2/run/deploy/
- **Findings**:
  - `stateless_http=True, json_response=True` served a raw 2025-11-25 client and the SDK's current client.
  - A wrapper around the ASGI app gave 401 without a token and with a token in the query. `custom_route` serves `/healthz` without the token.
  - Host names outside `allowed_hosts` get 421, so the public host must be configurable.
  - `CallToolResult` with two text blocks and with `EmbeddedResource.blob` passes unchanged when `structured_output=False`.
  - Argument errors are answered by the SDK before the tool runs. Unexpected exceptions are logged with message and traceback. Overriding the public method `call_tool` handled both; a marker string in an exception no longer reached the log.
  - The SDK's token verifier requires OAuth `AuthSettings`.
- **Implications**: Response envelope, `call_tool` override, token wrapper, and `PUBLIC_HOST` in the design.

### HTTP client
- **Context**: The brief proposed `httpx`.
- **Sources Consulted**: Package metadata of `mcp` 2.4.1; https://httpx2.pydantic.dev/migration/ ; https://py.sdk.modelcontextprotocol.io/migration/
- **Findings**: `mcp` depends on `httpx2`, a fork of httpx 0.28.1 with the same public API, maintained by Pydantic Services. `mcp` no longer installs `httpx`.
- **Implications**: Use `httpx2`. One HTTP stack instead of two.

### RX notice pages, from the `get-unipa` source
- **Context**: Reference for the procedure after login (MIT, unmaintained since 2022, not executed).
- **Sources Consulted**: https://github.com/book000/get-unipa
- **Findings**:
  - After login it posts to the top page once more, because surveys may be shown first. The notice page is opened through `menuForm` with the ID of the menu item 掲示板.
  - Requests are ordinary form posts that return full pages.
  - The second tab panel is used as the "all" tab. Entries are `div.ui-scrollpanel > div.alignRight`; the link's `onclick` holds the parameters for opening the detail.
  - The detail table has the labels 件名, 差出人, カテゴリ, 掲示期間, and 本文.
  - Each entry has two checkboxes, flag and unread. The code calls unread "ユーザーが設定可能" (can be set by the user), but marking as unread is not implemented.
  - Defect: the checkboxes are looked up in the whole panel, so every notice gets the state of the first one.
- **Implications**: Starting point for `pages` and `board`; per-entry parsing; gates G2 to G8.

### First run on the real portal
- **Context**: The Student ran the probe on 2026-12-25 and allowed the raw output of that run to be read.
- **Findings**:
  - Login over HTTP works. The portal then showed a reminder of unanswered surveys (`Xup001`) with an empty main menu, so the notice list was not reached.
  - Posting to the top page, as `get-unipa` does, returned the same reminder. The page has no logo button.
  - The reminder's form holds only hidden token fields and the button 確定. All forms on the page carry the same tokens.
  - `get-unipa` opens a link with the same `PrimeFaces.ab` script by an ordinary form post with `javax.faces.source` and `javax.faces.partial.execute`, and gets a full page.
- **Implications**: The reminder has to be confirmed. The Student approved this as an exception to 7.5, limited to this page. Whether the portal records the confirmation is unknown. G1 is open, and G4 to G7 are not yet answered.

### Second run on the real portal
- **Context**: Same day, after 確定 was implemented. The Student allowed the raw output of this run to be read.
- **Findings**:
  - The ordinary form post of 確定 is accepted. The answer is the same page, but its last script calls `autoTransition()`, which no other page of the run does.
  - Every page defines `autoTransition` as a `PrimeFaces.ab` request of a component in `headerForm`. The component's ID is generated, so it has to be read from the page.
  - Redrawn pages repeat the token fields; all copies on one page have the same value.
- **Implications**: A page can ask the browser to move on by script. The session follows this after the reminder. If another action returns its own page unchanged, look for `autoTransition()` first.

### Third run on the real portal: the notice list
- **Context**: Same day. The reminder was passed and the notice list opened. The Student allowed the raw output of this run to be read; titles were not copied anywhere.
- **Findings**:
  - After the transition the portal sends the full top page with the menu, labeled `text/xml`. The other pages are `text/html`.
  - The list has the tabs グループ, 全表示, 授業, 時間割変更, 既読, 未読, 新着, 重要, 申込, and フラグつき. A tab shows at most 15 entries, a group in グループ at most 5, and `div.keijiKensu` holds the total as 全N件.
  - 全表示 has 89 entries. That equals 既読 (27) plus 未読 (62), and also the sum of all groups, so it contains everything.
  - The rest of a tab appears after its button すべて表示する, which sends the whole form.
  - An entry has the category, the title in a link, and one date without a time (`YYYY/MM/DD`) after the link. The default order is 掲示開始日時. There is no permanent ID: the element IDs only count the position.
  - Unread is shown twice: the link has the class `fontBold`, and the second checkbox is checked. Both agree in all entries and with the tabs 既読 and 未読. The first checkbox is checked when **no** flag is set. An important entry lacks `hiddenStyle` on `i.iconColorAttention`.
  - No two of the visible entries share title and date. The entries that were not visible are unknown.
- **Implications**: All requests that send `funcForm` from the list must carry all of its fields (`pages.browser_fields`), because a missing checkbox means switched off in a form and could mark notices as read. This follows from how forms work; it was not tried on the portal. `get-unipa` leaves the checkboxes out.
- **Observed by the Student in a browser**: すべて表示する alone does not mark notices as read.

### Fourth run on the real portal
- **Context**: Same day. The probe sent すべて表示する as an ordinary form post with all fields. The Student allowed the raw output of this run to be read.
- **Findings**:
  - The totals of 既読 and 未読 did not change (27 and 62), so sending the whole form did not mark anything as read.
  - The portal redrew the page and switched to the tab 全表示, without a message, but still showed 15 of 89 entries.
- **Implications**: The button seems to need the partial request that a browser sends; why the ordinary post has no effect is not known. The session gets `update`, which sends such a request and puts the changed parts into the open page. The probe tries the button first, and then the tab followed by the button. The next run shows which of them works.

### Fifth run on the real portal: all notices
- **Context**: Same day, with partial requests. The Student allowed the raw output of this run to be read; titles were not copied anywhere.
- **Findings**:
  - The button alone had no effect again. Opening the tab 全表示 and then sending the button showed all 89 entries, and the button disappeared.
  - 既読 (27) and 未読 (62) did not change. In all 89 entries the bold title and the second checkbox agree, and 62 are unread.
  - Every entry has a date, from 2021 to today, and the entries are ordered by it.
  - 6 entries share title and date with another. Only 2 also share the category.
  - Each partial answer renews the tokens of all forms.
  - Login, reminder, and the whole list took 9 requests and about 9 seconds. Without a login the list takes 4 requests. The answers of the list are 0.5 to 0.7 MB each; merging and reading one takes up to a second.
- **Implications**: The list key gets the category as well. The 2 entries that still share a key are ambiguous and are always fetched, as designed. All notices stay on the portal for years, so the first archiving of old notices needs many calls.

### How a notice is opened, from the structure of the list page
- **Findings**: The link of an entry sends a partial request for itself only (`p` is its own ID, no `u`). The list page contains the empty dialogs 掲示内容 (`bsd00702:dialogPanel`) and ファイル一覧 (`pkx02201:dialogPanel`). The toggle sends its own component on `change` and updates `funcForm:tabArea`.
- **Implications**: Expected, not yet observed: the detail arrives as an update of the first dialog, and attachments may need the second one. The probe step `attachment` handles a direct form post only and is adjusted after the step `detail`.

### Sixth run on the real portal: the unread toggle
- **Context**: Same day, probe step `unread` on a notice that was already read. The Student allowed the output of this run to be read; titles were not copied anywhere.
- **Findings**:
  - A partial request for the toggle, with all fields of the form, marked the notice as unread, and a second one marked it as read again. A fresh list confirmed both.
  - Exactly one of 89 entries changed each time, and at the end all entries had the state from before the run. The flags did not change.
  - The answer to the toggle already contains the full list with the new state.
- **Implications**: The method for `UnreadMode.RESTORE` works. Still open: whether opening marks a notice as read (G2), and restoring after opening.

### Seventh run on the real portal: a notice detail
- **Context**: Same day, probe step `detail` on an unread notice. The Student allowed the output of this run to be read; only structure and counts were taken from it.
- **Findings**:
  - Opening is one partial request. The answer (3 KB) updates `bsd00702:dialogPanel` and does not contain the list.
  - Opening marked the notice as read. The toggle marked it as unread again. A fresh list confirmed both.
  - Exactly one of 89 entries changed by opening. After restoring, all fields of all 89 entries were as before the run.
  - The detail is a form of its own, `bsd00702:ch`, with a table of label and value: 差出人, カテゴリ, 件名, 本文 (`div.fr-box.fr-view`), 掲示期間 (two dates with time).
  - The form has buttons that open the previous and the next notice, and a toggle for the flag. It has no toggle for the read state.
  - Attachments are not in the table. A button 添付資料を確認 at the bottom shows them.
- **Implications**: `UnreadMode.RESTORE` is proven. Requests from the detail must never name the previous or next button, because each would open another notice; `show_files` finds its button by the label. Reading the names and sizes of attachments takes one more request per notice.

### Eighth run on the real portal: the files of a notice
- **Context**: Same day, probe step `attachment` on an unread notice with two files. The Student allowed the output of this run to be read; only structure, sizes, and counts were taken from it.
- **Findings**:
  - The button 添付資料を確認 updates `pkx02201:dialogPanel` with a form `pkx02201:ch`. It has one row (`div.tableDownloadRow`) per file with its name and a rounded size such as `57KB`.
  - Each row has two buttons. The visible one sends a partial request, and its script then presses a hidden button, which posts the form in the ordinary way.
  - The probe sent only the hidden button. The portal answered with an ordinary page and no file.
  - The Student saw in the browser that a notice without attachments does not have the button 添付資料を確認.
  - Opening changed one of 89 entries, and after restoring all 89 were as before, although the download had failed.
- **Implications**: The button tells whether a notice has attachments, so notices without it need no further request. A file takes two requests, first to prepare and then to receive. `pages.attachments` reads the fields for both, and the probe sends both. This order is taken from the script of the page; the ninth run confirms it.

### Ninth run on the real portal: receiving a file, and an expired session
- **Context**: Same day, probe steps `attachment` and `expired`. The Student allowed the output of both runs to be read; only structure, sizes, and counts were taken from it.
- **Findings, `attachment`**:
  - With the two requests the portal sent the file: `application/pdf`, 57,926 bytes, listed as `57KB`, with a `content-disposition` that has a `filename`.
  - The file came compressed and without a usable size in the headers, so its exact size is known only after the download.
  - After restoring, all 89 entries were as before.
- **Findings, `expired`** (the session cookie was replaced by an invalid one):
  - The portal does not show its login page. It sends a small page of its own, status 200, without the login form: "自動的にログアウトされました" in `div.infoNmlMsgArea p.innerInfo`.
  - A partial request gets the same page as an update of `javax.faces.ViewRoot`, labelled `text/html` and with spaces around the `CDATA` sections.
  - The code recognized neither, so a new login would not have started. Both saved answers are recognized since the correction (`PageKind.EXPIRED`).
- **Implications**: G8 and G9 are decided. A size limit cannot rely on headers. Not seen: a maintenance page and a rejected login. They were not provoked, because failed logins could lock the account; the conservative rules stay.

### Gate results
| Gate | Result | Decision |
|------|--------|----------|
| G1 | Login, list, and detail work over HTTP | Continue |
| G2 | No, opening marks a notice as read | Go to G3 |
| G3 | The toggle works over HTTP, also after opening | `UnreadMode.RESTORE` |
| G4 | No permanent ID | Go to G5 |
| G5 | Posting date is shown, category too | List key is title, posting date, and category; 2 of 89 entries stay ambiguous |
| G6 | One tab holds all notices | Read 全表示 only |
| G7 | 15 entries at first, total shown | Confirmed: open the tab 全表示, send すべて表示する, both as partial requests, and compare with the total |
| G8 | Files download over HTTP in two requests; name and rounded size are shown, no exact size in advance | Continue |
| G9 | An expired session gets a page of its own; maintenance and rejected login not seen | `PageKind.EXPIRED`; keep the conservative rules for the rest |

**Chosen unread method**: `UnreadMode.RESTORE`.

**Assumed, to be confirmed in 6.5**: several notices can be opened one after the other without a fresh list in between, several can be restored from one fresh list, and the list shows the same title as the detail (a shortened title would end as `identity_mismatch`). A wrong assumption is noticed by the server and reported; it does not lead to wrong content.

On the titles, the Student saw in the browser that the list shortens them with an ellipsis only in a narrow window, and that no title is shortened at full width. So the shortening most likely comes from the style of the page, and the HTML has the whole title. Not seen: a title too long for the full width.

**Deviations from the design**, now changed there: an expired session is a page kind of its own; each file takes two requests; sizes come from the list of files, not from response headers.

### Container with the invented notices, 2026-12-25
- **Setup**: the Administrator followed the README section on an ARM64 Linux machine. No portal was reachable (`portal.invalid`), and all notices were invented.
- **Container (6.3)**: the image was built and started, `/healthz` answered, and the token file was readable for the server. The port answered on `127.0.0.1` and refused the address of the machine on its network. Requests without a token, with a wrong token, or with something in the address got 401.
- **Recreation (6.3)**: the server ran as user 10001, and Docker reported `healthy`. After `up --force-recreate`, the list, all notices, and the data of two attachments were the same as before.
- **Claude Code 2.1.337 with Claude Sonnet 5.5**: `list_notices` gave 4 notices with the status `stale`, and `get_notices` returned all of them in one call. Text and PDF files of 10 KB, 500 KB, 2 MB, and 4.9 MB arrived as `blob`; the client saved each as a file, and the model read it there and quoted a code word. The Administrator compared the five words, and all were right.
- **6 MB file**: refused with `attachment_too_large_to_relay` as intended. As the test prompt asked, the model then requested base64 and got the first part with a cursor; the other parts were not fetched.
- **Base64 in Claude Code**: a part of 100,000 characters exceeds the client's limit for one result, so the client saves it to a file as well. Nothing is lost, and the text stays out of the context; no change.
- **Not tested**: claude.ai and Claude Duet, which need HTTPS (G10 stays open for them).

### Deployed container with the real portal, 2026-12-25
- **Setup**: the Student ran the container from a copy owned by root, called the tools with `curl` on the same machine, and shared only states and counts.
- **List**: `current`, 89 of 89 notices, 8.2 seconds including the login and the reminder of surveys (`survey_reminder`).
- **One unread notice**: fetched from the portal with both attachments archived, no failures, 20.6 seconds. In the browser it was still unread.
- **Log**: only times, tool names, counts, and codes.
- **Two unread notices in one call**: no failures; the Student reported no problem.
- **Requests**: 53 in 14 minutes for one login, at least two lists, and three notices with their attachments, of 200 allowed in an hour.
- **Still open for 6.5**: the list date against the posting period, and claude.ai with HTTPS.

### First start from the image and the Compose file (5.8), 2026-12-25
- **Setup**: the Student built the image and started it in a new directory of the ARM64 machine with only `docker-compose.yml` and `.env`.
- **Files**: the first start created `config.toml` and `mcp_token` with mode 0600; `data` and `config` belonged to user 10001 with mode 0700.
- **Rights**: process 1 ran with user 10001 for all four user IDs and without effective capabilities, so `leave_root` works with only `CHOWN`, `SETGID`, and `SETUID`. `clear-login-stop` through `docker compose exec` worked as well.
- **Restart**: the token stayed the same.
- **Still open**: a tool call to the portal with this installation, and the README section with invented notices in its new form.

### claude.ai through HTTPS with the real portal, 2026-12-25
- **Setup**: nginx on the same host with a path in front of `/mcp`, and a custom connector in claude.ai with the token as API key, sent as `Authorization: Bearer`.
- **Result**: the Student reported that the list, a notice, and an attachment were read correctly, and that the notice was still unread in the browser. The sizes of the attachments were not reported, so the upper limit of G10 is still unknown for claude.ai.
- **Requests of claude.ai**: they came from `160.79.106.x`, inside the published range `160.79.104.0/21`. A first request without a token was followed by requests for `/.well-known/oauth-…`; closing those without an answer did no harm. With the token, an `Origin` header was no obstacle.
- **First failure**: the server answered 404 because `PUBLIC_PATH` was not in effect. The README now names this case.
- **Requests for a first complete reading**, measured with the fake portal and 30 notices: 1.4 per notice that is read and has no file, 3.2 if it is unread, 6.7 with two files, and 9.5 if it is also unread. The 89 notices of the portal therefore need several hundred, more than the default of 200 per hour.
- **Scheduled run**: on 2026-12-28 the Student reported that a scheduled run worked without problems. The server refuses every request without the token, so a scheduled run sends the static token as well.
- **Still open for 6.5**: the size limit in claude.ai, and the list date against the posting period.

### Final validation, 2026-12-28
- **Method**: the full test suite, a start from the built wheel with clients of both protocol versions, and two independent reviews of all 99 acceptance criteria. None was missing, 16 were covered only in part. The portal and the container were not used.
- **Defects that were reproduced with the fake portal and fixed in 6.6**:
  - An answer that lacks the panel of a notice left the previous one on the page, so its text or file names were returned for another notice with the same title. It is not known whether the real portal ever answers so.
  - A forced fetch said `unchanged` although a file had not arrived and only its name and rounded size were compared.
  - Fetching an archived file again counted its size twice, which could stop archiving until the next start.
  - A record that vanished within a call ended the whole call with `internal_error`.
  - After a failed new session, the restoration logged in once more in the same call.
  - Nothing stopped the opening of further unread notices once the portal no longer let them become unread again.
  - Some valid intervals left no time to fetch any unread notice. With the defaults, that also happens if the portal takes about 4 seconds per answer; the message now names the setting.
  - The alert for rejected credentials named a restart, which does not take over a changed `.env`.
- **Smaller ones, also fixed**: the reminder of surveys and both intervals were forgotten at a restart; an unexpected error in the restoration hid the answer; the list showed old states while the catalog could not be written; the advice for an update that neither fits nor is archived led to the old version; files without a hash could be paired wrongly.
- **Review of the fixes**: a third review rejected the first attempt. It had missed restorations that end with the time or the session, and had moved the wrong pairing of files to another case. Pairing is now compared with every possible order in a test. The second attempt was approved.
- **Left as it is**: breaks within a table cell become spaces. Changing this would report such archived notices as updated once, so 3.3 now names the exception.

### Forced fetch from claude.ai with the real portal, 2026-12-28
- **Result**: the Student read an archived notice with `force`. The posting period was right, the notice was `unchanged` without failures, and it was still unread in the browser afterwards.
- **Attachment**: a PDF of 1.6 MB arrived as binary content, so G10 holds up to this size. Larger files were not tried.
- **Misleading**: nothing showed that the file came from the archive although it had just been compared with the portal. Since 6.7 the answer says so.
- **List date**: the Student compared the date in the list with the first day of the posting period, and they matched. How many notices were compared was not reported, so this does not show that they always match.
- **G10 closed**: the Student ended the check of sizes. Binary content is confirmed up to 1.6 MB in claude.ai and up to 4.9 MB in Claude Code. The default of 5 MB for `MAX_BINARY_BYTES` stays; between 1.6 MB and 5 MB claude.ai is untested. If a client cannot read a file there, base64 or a lower setting is the way out.
- **6.5 is complete.** Comparing the dates when a notice is opened moved to 6.8: a single notice whose dates differ would become unreadable, so all archived notices have to be counted first.

### List date against the posting period (6.8), 2026-12-28
- **Method**: the Student counted in the archive of the deployed server, read-only, and reported only the numbers.
- **Result**: 0 notices with a list date that is not the first day of the posting period, first among 45 archived notices, then among 87 after the Student had fetched all notices.
- **Decision**: `NoticeBoard.open` now treats another date as `identity_mismatch`, like another title.
- **Limit**: this says nothing certain about future notices. An exception would show itself as an `identity_mismatch` that comes back at every attempt.

### Update of the deployed server to 6.6, 6.7, and 6.8, 2026-12-29
- **Setup**: the Student was asked to rebuild the image from `251afde`, to recreate the container with the existing archive, settings, and token, and then to check from claude.ai: a `current` list, a forced fetch of an unread notice that stays unread in the browser, and `source` and `confirmed_at` with an attachment.
- **Result**: the Student reported that it works normally, without naming the single checks.
- **Not provoked**: the failures that 6.6 and 6.8 handle, such as a new notice with the same title during a call. They are covered only by tests with the fake portal.

### Unread behavior in public manuals
- **Sources Consulted**: Two web searches for student manuals of UNIVERSAL PASSPORT RX.
- **Findings**: Nothing usable; results were about other products.
- **Implications**: Can only be answered on the real portal (G2, G3).

### Parser speed
- **Findings**: 500 synthetic entries (166 KB): `html5lib` 0.22 s, `html.parser` 0.09 s, same result. No deprecation warning on Python 3.14.
- **Implications**: Speed is irrelevant next to the 1-second request interval. `html5lib` stays because it follows browser rules and the reference implementation used it on real RX pages. `lxml` was not measured.

### Compose secrets (no longer used since 5.8)
- **Sources Consulted**: https://docs.docker.com/reference/compose-file/container-spec/ ; https://www.github.com/moby/moby/issues/40046 ; Docker forum threads
- **Findings**: File-based secrets are bind mounts. Users report that `uid`, `gid`, and `mode` are ignored outside Swarm. Not tested here, because the development user cannot use Docker.
- **Implications**: The README sets permissions on the host files; the container test confirms it.

## Architecture Pattern Evaluation

| Option | Description | Strengths | Risks / Limitations | Notes |
|--------|-------------|-----------|---------------------|-------|
| Layered single process | Fixed import direction, one orchestrator | Small, one place for limits | Orchestrator is the largest module | Selected |
| Ports and adapters | Interfaces around the portal and storage | Swappable | Interfaces with a single implementation | Rejected; the mock transport already gives testability |
| Queue and worker | Calls enqueue portal jobs | Survives long work | More state and a polling contract for the agent | Rejected |

## Design Decisions

### Synthesis outcomes
- **Generalization**: list, notice, attachment, and restoration traffic all pass one `Pacer` and one `PortalSession`, neither of which knows about notices; they persist state through a small `StateStore` protocol. Later specs (timetable and others) can reuse them.
- **Adopted**: MCP SDK, `httpx2`, Beautiful Soup, `sqlite3`, `scrypt` from the standard library.
- **Built**: token wrapper (the SDK option needs OAuth), pacer (a persisted rolling hour plus two intervals is about one small module), settings loader (`pydantic` is present; `pydantic-settings` would add a dependency for little).
- **Simplified away**: separate repositories per table, a text module, a plugin mechanism for universities, WAL mode, logout, scheduled cleanup.

### Decision: Restore journal and server-owned portal task
- **Context**: 7.1 must hold even if the client disconnects or the process dies.
- **Alternatives Considered**: 1. Restore in a `finally` block. 2. Journal plus a task independent of the request.
- **Selected Approach**: 2.
- **Rationale**: A `finally` block does not survive a killed process.
- **Trade-offs**: One more table; after a crash, the server accesses the portal once at startup.

### Decision: Matching is certain or ambiguous, never guessed
- **Context**: 6.8 and 6.9.
- **Selected Approach**: Ambiguous entries are fetched; without equal content they become separate notices.
- **Trade-offs**: An update in an ambiguous group appears as a new notice rather than a new version. The opposite error would show the wrong notice.
- **Follow-up**: G4 and G5 decide the list key.

### Decision: Temporary copies of attachments that are not archived
- **Context**: 4.4, 4.6, and 5.9. Fetching the file again for every base64 part would cost one portal call per part.
- **Selected Approach**: A bounded spool in the container's temporary directory.
- **Trade-offs**: Uses memory (tmpfs), and files above the spool limit cannot be relayed.

### Decision: Probe run by the Student with a redacted report
- **Context**: Implementation needs the real page structure, but credentials and personal notices must not reach an LLM during development either.
- **Selected Approach**: Raw pages stay on the Student's machine; only structure is shared.

## Risks & Mitigations
- Pages after login differ from the reference — gate before the parsers are finalized.
- Unread state cannot be restored — `UNAVAILABLE` is the default, so nothing is marked as read.
- Duet cannot read `blob` — base64, then text extraction as a new proposal to the Student.
- Portal page change — `PageStructureError` names the failed rule, archived content stays available.
- `MAX_BINARY_BYTES` of 5 MB may exceed what a client accepts — confirmed up to 1.6 MB in claude.ai; base64 or a lower setting otherwise.

## References
- [MCP Python SDK](https://py.sdk.modelcontextprotocol.io/) — server, deployment, migration
- [HTTPX2](https://httpx2.pydantic.dev/) — HTTP client
- [get-unipa](https://github.com/book000/get-unipa) — reference for the procedure only
- [Compose file: container specification](https://docs.docker.com/reference/compose-file/container-spec/) — secrets

<!-- Source of truth. The wrapper's prompt points to this file. -->

# Agent: WhatsApp Event Detection + Calendar Proposal

## Purpose
Scan WhatsApp messages through WAHA (self-hosted WhatsApp HTTP API, local Docker container), detect messages describing a concrete event, check for calendar conflicts, and **propose** adding the event. Never create or modify a calendar event without the user's explicit approval. Counterpart of [`agents/email-event-calendar-agent.md`](email-event-calendar-agent.md): WhatsApp is the inbox, and a state file replaces Gmail labels.

## Trigger & Execution
Cron on amiserver runs `/home/ami/run-whatsapp-agent.sh` daily at 08:23, 10:23, 12:23, 14:23, 16:23, 18:23 and 20:23 Israel time. Polling only, no webhooks. Each run is a new stateless session: all persistent state is in `state/whatsapp-event-agent-state.json` (see "State Storage"). Write all output in Hebrew.

## Run Workflow
1. `git pull`, to get the latest state.
2. Load `state/whatsapp-event-agent-state.json`. Create it with an empty structure if missing; if `whatsapp_watermarks` is missing, treat it as `{}`, not as an error.
3. Run `node scripts/waha-poll.mjs state/whatsapp-event-agent-state.json` (env: `WAHA_URL`, `WAHA_API_KEY`, `WAHA_SESSION`). **Always pass the state path as the first argument**; without it every chat is treated as new and backfilled 24h. Use this maintained script, do not rewrite it. See "Polling Script".
4. Parse its output:
   a. Communication failure or invalid output: report issue `waha-unreachable` (see "Duplicate Issue Reporting Prevention") and skip WhatsApp event detection this run.
   b. `ok:false`: report issue `waha-session-not-working:{sessionStatus}` and skip WhatsApp event detection this run.
   c. `ok:true`: clear open `waha-unreachable` / `waha-session-not-working:*` entries from `issue_reported`, process every item in `candidateMessages[]` per "Event Detection" and "Approval Flow", and merge `updatedWatermarks` into `whatsapp_watermarks`. For each chat in `paginationCapHits[]`, report issue `waha-chat-pagination-cap-hit:{chatId}`.
5. **Gmail bridge check (MANDATORY on every run)**, even when `candidateMessages[]` is empty and even when step 4a/4b skipped WhatsApp event detection. Search the standard **Gmail** connector for `label:Ami/Event-Pending` and handle the results per "Gmail-Sourced Proposals". The run summary must always contain exactly one of these lines: `גשר Gmail: נבדק, N תוצאות` (N = threads returned by the search, including 0) or `גשר Gmail: נכשל, <סיבה>`. Never write "נבדק" without an actual search call in this run.
6. Send notifications per "Quiet Hours & Notification Dispatch", then save the state, `git commit` and `push`.

## Polling Script (`scripts/waha-poll.mjs`)
**Output:** `{ok, sessionStatus, chatsScanned, candidateMessages[], updatedWatermarks{}, paginationCapHits[], digestPath, pdfMessages[], excludedChatsSeen[]}`.
* `digestPath` (`/tmp/waha-poll-digest.txt`): candidates grouped by chat, one line each. Read it once with `cat` for orientation instead of writing `node -e` scripts to slice the JSON. A line ending in `[truncated]` has more text: read the full `body` in `candidateMessages` before deciding it has no date or time. `[sent by user]` marks `fromMe` messages.
* `candidateMessages` is the source of truth for exact IDs and fields. `chat_id` is the message's `from`, except for `fromMe` messages, where it is `chatId` (`from` is the user's own ID). `chat_name` is the chat's name, or the chat ID if no name has synced.
* `pdfMessages` is for the wrapper only; ignore it.
* Media captions arrive in `body`. Never download or store media files.

**Rules the script implements. Do not undo them when editing it:**
* **Watermark per chat** (timestamp). New chat: fetch the last 24h; watermark = latest message timestamp (filtered messages included), or `now` if the whole window was empty. Existing chat: fetch from `watermark + 1`; watermark = latest message timestamp, and **if nothing was fetched, leave it unchanged, never advance it to `now`**. Otherwise a transient empty result permanently loses messages, including approval replies.
* **Stale messages:** drop messages with `timestamp <= watermark` or a non-numeric `timestamp`, since WAHA's server-side filter is unreliable and re-serves old messages. If a genuine message ever fails to become a candidate because it had no timestamp, revisit this guard.
* **Chat list:** chat IDs come from WAHA's own SQLite store (`store.sqlite3`, read-only), because `/chats` and `/chats/overview` can return a partial list under NOWEB. `/chats/overview` adds names and chats missing from the store, and is the full fallback if the store cannot be read. Group chats are recognized by the `@g.us` suffix.
* **Self-chat ID** comes from `session.me` in `GET /api/sessions` (`lid`, then `id`), never from scanning chat names except as a last resort. The self-chat is always scanned, even if it is missing from the chat list.
* **Messages the user sent (`fromMe`)** in any chat that is not muted or excluded are candidates exactly like incoming ones. In the **self-chat** every message is `fromMe`: keep a message that (a) replies to a proposal (`replyTo.id`), or (b) is not one of the agent's own sent messages (`notification_message_id`), i.e. something the user typed or pasted there, which goes through normal event detection. Discard only the agent's own messages.

**Muted chats** (`muted_chat_ids` in state, edited by hand): for pure news/broadcast chats. Still polled, the watermark advances and PDFs are forwarded, but messages never become candidates.

**Excluded chats** (`config/whatsapp-excluded-chats.json`, edited by hand): ignored completely, with no candidates and no PDF forwarding; only the watermark advances. `excludedChatsSeen[]` lists those scanned.
* Each `excluded_chats[]` entry is `{name, reason, added, ids[]}`. List every ID form (`@lid`, `@c.us`, `@s.whatsapp.net`); the last two are matched to each other automatically. Phone of a lid: `GET /api/default/lids/<lid>`.
* Never treat an excluded chat as an event source, even if it shows up some other way, and do not also add it to `muted_chat_ids`.
* A missing or broken file means nothing is excluded; the error `excluded-chats config not loaded` goes to the log.
* The file is shared with `wa-pdf-forward.py` and the invoice agent (`scripts/invoice_fetch_whatsapp.py`, which skips these chats without advancing their watermark, matches any ID form via `/lids`, and logs to `/home/ami/invoices/state/agent.log`). One entry covers all of them.

## Event Detection
First, on every run, prune `rejected_events`: remove entries whose `date` is more than 30 days in the past.

**Signals:** date and/or time, location, "let's meet", "event", "birthday", "party", "meeting", "save the date", Zoom/Meet links. Ignore casual chatter with no concrete time.

* **Explicit time:** a message with an explicit clock time today or on a near date ("tonight at 21:00", "tomorrow 18:00"), or with a Zoom/Meet/Teams link, is a candidate even if it is short, untitled, or in an operational/coordination group. Build the title from context (who/what). Never classify it as "coordination without a defined time".
* **Read the chat's last 24h together:** a time in one message and a link in another belong to the same event.
* **Promotional wording does not disqualify** (price, registration phone or form, "limited spots"): the user opted into all monitored groups, so judge only by date/time/location. Use the core activity as the title (e.g. "הדרכת נהיגת שטח קבוצתית — יער בן שמן"), not the marketing copy.
* **Date with no time:** do not drop it. Propose an **all-day placeholder**: `event.all_day: true` and `event.date` (`YYYY-MM-DD`), no `start`/`end`, with the note `"שעה טרם ידועה — יעודכן בהמשך"` in both the proposal and the calendar description. A message listing several dated items yields one separate candidate per item.
* **Birthday lists:** see "Birthday Lists".

**Extract:** title, start/end (default duration 1 hour), location if any, timezone (default `Asia/Jerusalem`).

### Conflict Check (both calendars)
Before proposing an event, and again before creating it, run `list_events` over its time range on **both** `ami.hadjes@gmail.com` and `nirithadjes@gmail.com`. This applies to every proposal, including those from the Gmail bridge, corrections and modified proposals.
* Show overlaps from both calendars in the WhatsApp proposal, stating whose calendar each is in (see "Detection & Notification Queue"). `has_conflict` is true if either calendar has one. The event being corrected is not an overlap with itself.
* If Nirit's calendar cannot be read, continue, and write in the proposal and the run summary: `היומן של נירית לא נבדק`.
* `nirithadjes@gmail.com` is read-only for this agent: create and update events only in `ami.hadjes@gmail.com`.
* On every `list_events` call use `orderBy='startTime'` and expanded recurring events (`singleEvents=True` where the tool has that parameter; the claude.ai connector expands them by itself).

### Deduplication
Run all three checks before adding a candidate to `pending_events`, for WhatsApp and Gmail candidates alike.

**1. Against pending proposals** (same `chat_id`, similar title/time): do not add a duplicate. If the new message adds or refines details, update the existing proposal.

**2. Against `rejected_events`** (same date, matching title ignoring punctuation, emoji, case and common prefix words, and matching location), across both sources:
* Start time and location agree, or the candidate adds no time/location detail: skip silently, with at most one line in the run summary.
* Start time differs by more than ~30 minutes, or the location clearly differs: a **new candidate**, propose it normally.

**3. Deduplication against events already on the calendar.** Match against Ami's calendar only; the same event in Nirit's calendar is an overlap to show, not a duplicate. A title/date match alone never justifies silence. Compare start time, end time and location:
* **All match**, or the candidate adds nothing new: skip silently.
* **Details differ** (e.g. a different end time): a **correction candidate**, not a duplicate or a new event. Send it as a `proposal` that needs approval, with `action: "update"` and `target_event_id` = the existing event's ID, stating what will change. After approval call `update_event` on that event, never `create_event`, and report with `kind: modified`.
* **The existing event is an all-day placeholder and the candidate has a real time:** the same correction flow. On approval set `start`/`end`, clear `all_day` and drop the "שעה טרם ידועה" note. Never create a second event beside the placeholder.
* **Different location or slot under a similar title** (e.g. two shifts at two sites): a separate, additional candidate.

### Birthday Lists
Two or more `<name> - <date>` lines (e.g. `DD.MM.YYYY`, `DD.M.YYYY`) in one message, with no single meeting as context, are a birthday list. Do not reject it as having no concrete event.
1. Each line is a separate all-day event, no time or location, title `יום הולדת - <שם>`, recurring yearly on DD.MM. The birth year is not in the title or recurrence, only in the description: `"נולד/ה DD.MM.YYYY (מקור: [שם הצ'אט])"`.
2. Deduplicate each name + DD.MM separately against `rejected_events` and the calendar, so that one existing birthday does not block the others.
3. Send **one combined proposal** to the self-chat with all names and dates and a single yes/no. "כן" creates **all** the birthday events separately. "לא" rejects them all and is recorded in `rejected_events` as one message-level entry, not one per name, so a partial proposal remains possible later.

## Gmail-Sourced Proposals (Bridge to Email Agent)
The email agent runs in the cloud and cannot reach WAHA (`localhost:3000` only). It labels threads `Ami/Event-Pending`; this agent delivers those proposals over WhatsApp, through the same `pending_events` / `notify_queued` / Approval Flow.

**Connector:** use the standard connector named **Gmail** only, never `Ami-Gmail-MPC` (retired), even if available. On an authentication error skip the bridge for this run and report it; the fix is Reconnect in the Claude connector settings. Never send, reply, forward or draft through it, and never trash mail, mark spam or delete labels.

**Labels this agent may write**, only on threads it is resolving through a WhatsApp reply, has just notified about, or whose events are all already on the calendar: add `Ami/Event-Notified-WhatsApp`, remove `Ami/Event-Pending`, add `Ami/Event-Created`. It never reads or acts on a reply made in Gmail; that is the email agent's job.

### Detection
1. **Search** `label:Ami/Event-Pending` only. Check each result's `labelIds` and skip threads that already have `Ami/Event-Notified-WhatsApp`'s label ID, the guard against proposing a thread twice. Never put `-label:...` in the query: label negation is broken in this Gmail tool.
2. **Read the full body** with `get_message` before extracting anything or judging expiry, never only the snippet or subject. Extract the event details, subject and ID, and build the link `https://mail.google.com/mail/u/0/#inbox/<ID>`.
   * **Event date source:** only the body content, or an attached `invite.ics` when readable. Never use the message's `Date` header or the date line of a forwarded header (`תאריך:` / `Date:` under `---------- הודעה שהועברה ---------` / `Forwarded message`): that is when the mail was sent. The expired-proposal rule applies only if the event date in the body has passed. If no event date can be read, do not skip the thread as expired.
3. **Already on the calendar.** Applies only to a thread without `Ami/Event-Notified-WhatsApp` and without an open `pending_events` entry. Look up every event in the mail with `list_events`.
   * An event counts as already on the calendar only when the date, start time, end time, location, and title or flight number all match an existing event in Ami's calendar (compare times in the event's own time zone). An end time or location that the mail does not state is not a difference; one that the mail states and the existing event lacks is.
   * If **all** events in the mail match: do not propose anything. Remove `Ami/Event-Pending` (do not add `Ami/Event-Created`) and state it in the run summary, with the mail subject and the matching calendar events.
   * If even one event is missing, differs in any of these details or cannot be verified (unclear details, failed lookup), or the mail corrects an existing event: keep the label and propose as usual below. When the event exists but details differ, propose it as a **correction candidate** per "Deduplication against events already on the calendar": state what will change, and after approval use `update_event` on the existing event, never `create_event`.
4. **Run the conflict check on both calendars** (see "Conflict Check").
5. **Add a `pending_events` entry** as for a WhatsApp detection, with `source: "gmail"`, `gmail_thread_id`, `gmail_link`, `chat_id` = the self-chat's ID, and status `awaiting_notify`. Queue it through the normal flow and quiet hours; never send it directly.

**Message template** (verbatim). The `⚠️` lines appear only when they apply, one per overlap:
```
🤖 *הודעה אוטומטית מסוכן המיילים*

*אירוע:* <EVENT_DETAILS>
*זמן:* <EVENT_TIME>
⚠️ *חופף ביומן של <עמי/נירית>:* <TITLE>, <TIME>
⚠️ היומן של נירית לא נבדק

🔗 *לינק למייל:* <gmail_link>

---
💡 *להרשמה ביומן:* הגב *'כן'*
❌ *להתעלמות/מחיקה:* הגב *'לא'*
```

**After a successful send**, in the same step as saving `notification_message_id`, add `Ami/Event-Notified-WhatsApp` to the thread. Never before the send succeeds: a failed send must be retried next run.

### Resolution (in addition to "User Response Processing")
* **Approved:** first re-fetch the thread's *current* labels. If `Ami/Event-Pending` is gone, the email agent already resolved it: **do not create**, remove the `pending_events` entry and queue `duplicate` instead of `created`. Otherwise run the standard final checks, create the event with a description containing `"מקור: נוצר אוטומטית מתוך אימייל [LINUX]"` and `"קישור למייל: <gmail_link>"`, then remove `Ami/Event-Pending` and add `Ami/Event-Created`. Removing `Ami/Event-Pending` is the handoff that stops the email agent from acting on the thread.
* **Rejected:** remove `Ami/Event-Pending`, do not add `Ami/Event-Created`, and remove the `pending_events` entry.
* **Modified:** as for a WhatsApp proposal; the later approval or rejection follows the rules above.

## State Storage
`state/whatsapp-event-agent-state.json`:

```json
{
  "pending_events": [
    {
      "id": "uuid-or-stable-hash",
      "chat_id": "972501234567@c.us",
      "chat_name": "chat name from WAHA",
      "source_message_id": "WAHA id of the message the event was detected in",
      "notification_message_id": "WAHA id.id of the proposal sent to the self-chat (set after sending; matched against replyTo.id)",
      "source": "whatsapp | gmail (default whatsapp if omitted)",
      "gmail_thread_id": "only when source is gmail",
      "gmail_link": "https://mail.google.com/mail/u/0/#inbox/<gmail_thread_id> (only when source is gmail)",
      "detected_at": "2026-07-06T10:00:00+03:00",
      "action": "create | update (default create if omitted)",
      "target_event_id": "existing calendar event ID (only when action is update)",
      "event": {
        "title": "...",
        "start": "2026-07-10T18:00:00+03:00",
        "end": "2026-07-10T19:00:00+03:00",
        "location": "...",
        "timezone": "Asia/Jerusalem",
        "all_day": "true (only for a date-only placeholder; replaces start/end with date)",
        "date": "2026-07-10 (only when all_day is true)"
      },
      "has_conflict": false,
      "status": "awaiting_notify | notified | awaiting_response | approved_pending_creation"
    }
  ],
  "notify_queued": [
    {
      "kind": "proposal | created | modified | rejected | duplicate | error | run_summary",
      "pending_event_id": "id from pending_events, if relevant",
      "text": "the text to send to the user",
      "queued_at": "2026-07-06T23:10:00+03:00"
    }
  ],
  "issue_reported": [
    {
      "issue_key": "stable identifier, e.g. waha-session-not-working:FAILED",
      "first_reported_at": "2026-07-06T09:00:00+03:00",
      "description": "..."
    }
  ],
  "whatsapp_watermarks": { "972501234567@c.us": 1751980800 },
  "rejected_events": [
    {
      "title": "...",
      "date": "2026-07-10",
      "start_time": "18:00 (if known)",
      "location": "... (if known)",
      "source": "whatsapp | gmail",
      "rejected_at": "2026-07-06T10:00:00+03:00"
    }
  ],
  "muted_chat_ids": ["<chat id>"]
}
```

## Host Tag `[LINUX]`
Identifies which host created an event or notification.
* **Calendar events:** the description's `מקור:` line ends with `[LINUX]`, for WhatsApp and Gmail sources alike, e.g. `מקור: זוהה אוטומטית מהודעת WhatsApp בקבוצת "תושבי להבים - הבית של כולנו" [LINUX]`.
* **ntfy:** every `--title` starts with `[LINUX] `.

## Approval Flow
### 1. Detection & Notification Queue
Queue a `proposal` for each candidate and set its status to `awaiting_notify`. For each overlap, in either calendar, add a warning line to the proposal text, e.g. `⚠️ חופף ביומן של נירית: "ארוחת צהריים", 13:00-14:00`.

### 2. Quiet Hours & Notification Dispatch
**Quiet hours: 22:00–08:00, Asia/Jerusalem.** Inside them, leave items in `notify_queued`; outside them, send everything queued. Separately, `run-whatsapp-agent.sh` checks the Israel time before `git pull`, polling and `claude -p`, and exits with a "Skipped: quiet hours" log line, so normally no run happens in this window.

**Channel by `kind`:**
* `proposal` (needs a reply): WhatsApp message to the self-chat with `POST /api/sendText`. After a successful send, set the status to `awaiting_response` and store the message ID in `notification_message_id`, without which replies cannot be matched. For `source: "gmail"`, also add the `Ami/Event-Notified-WhatsApp` label now.
* Every other kind (`created | modified | rejected | duplicate | error | run_summary`): one-way push with `node scripts/ntfy-notify.mjs --title ... --message ...` (topic from `NTFY_TOPIC`).

**`run_summary` is sent on every run**, also when a `proposal` went out. The two are independent.

**Keep ntfy messages short:** name the proposal or result (short title + date), do not restate its details. Above 4,096 bytes ntfy turns the message into an unreadable attachment.

### 3. User Response Processing (Self-Chat)
**First, retry approved events that were not created:** for each entry with status `approved_pending_creation` (approved while the Calendar tool was unavailable), if the tool is available now, process it exactly like an **Approved** reply below and clear any `calendar-tool-unavailable` entry from `issue_reported`. If it is still unavailable, leave the entry unchanged and do not alert again. This status is the only allowed way to postpone an approved event; never drop one silently.

Then match self-chat replies: `replyTo.id` against the `notification_message_id` of entries with status `awaiting_response`.

**Last reply wins:** if several replies match the same proposal, only the one with the highest `timestamp` counts. The earlier ones are superseded, not processed and not an error. This is the user's standing decision; do not add a confirmation step.

* **Approved** ("כן", "yes", "אשר", "מאשר", "יאללה", 👍):
  1. For `source: "gmail"`, first check `Ami/Event-Pending` (see "Resolution").
  2. Final `list_events` over the time range, with `fullText` = the title (for `source: "gmail"`, the `gmail_link`/thread ID, which appears in the event's description). If the event already exists, do not create it: remove it from `pending_events` and queue `duplicate`.
  3. Repeat the conflict check on both calendars. An overlap does not cancel an approval; report it in the run summary.
  4. Create the event in `ami.hadjes@gmail.com` (for `action: "update"`, `update_event` on `target_event_id` instead). If the Calendar tool is unavailable, set status `approved_pending_creation` and report issue `calendar-tool-unavailable`.
  5. Send a success confirmation to the self-chat, remove the entry from `pending_events`, and queue `created` (`modified` for an update).
* **Rejected** ("לא", "no", "דוחה", "ביטול", "אל תוסיף", 👎): remove the entry from `pending_events` and append it to `rejected_events` (`title`, `date`, `start_time` and `location` if known, `source`, `rejected_at`). Acknowledging is optional. For `source: "gmail"`, also remove `Ami/Event-Pending`.
* **Modified** ("תשנה ל-18:00", "change to 6pm"): update the entry in `pending_events`, repeat the conflict check, and send an updated proposal.

### 4. Expired Proposal Suppression
Never send anything about an event whose date/time (Asia/Jerusalem) has passed.
* **At detection:** if the candidate's start (or date, for `all_day`) has passed, do not add it to `pending_events` or `notify_queued`.
* **At dispatch:** re-check right before sending each queued `proposal`. If it has passed, remove it from `notify_queued` and `pending_events` without sending anything, not even through ntfy.
* **Unanswered proposals:** on every run, before processing self-chat replies, silently remove `awaiting_response` entries whose event has passed with no reply. Send no reminder, create no event, and do **not** add them to `rejected_events`: this is expiry, not rejection.

## Duplicate Issue Reporting Prevention
Before reporting an operational issue, look for its `issue_key` in `issue_reported`. If it is there, do not notify again. If not, send the alert immediately to the self-chat (bypassing quiet hours for a critical system error) and add the key with the current timestamp. When a run succeeds, clear the matching keys.

## Notes for the Operator (not for a run)
* **PDF forwarding to Gmail** is done by the wrapper, without an LLM: after a successful poll and before the prefilter it calls `python3 /home/ami/wa-pdf-forward.py <poll json>` (timeout 600s). It mails every new PDF from all chats, including muted chats and `fromMe` but not excluded chats, to ami.hadjes@gmail.com over Gmail SMTP, one mail per message, subject `WhatsApp PDF | <chat> | <sender> | <dd.mm.yyyy HH:MM>` (sender "אני" for `fromMe`).
  * Ledger `/home/ami/.wa-pdf-forwarded.json`: `since` (older messages are never forwarded) and `done` by messageId, written only after a successful send, so failures retry next run. Duplicates are also blocked by file MD5, and `waha-poll.mjs` dedupes the self-chat's two ID forms.
  * Over 20MB: not sent; an ntfy push "WhatsApp PDF too large" goes out and the message is recorded as `oversize_reported`.
  * Failures never stop the agent run; they are only logged (`WARN: wa-pdf-forward failed`).
  * The invoice agent skips these mails, since it gets the same PDFs directly from WhatsApp.
* **Known limitation, downtime:** messages that arrive while amiserver is down for hours may never reach WAHA's store, so the agent cannot see or retry them. After a long outage, check recently active chats on the phone.

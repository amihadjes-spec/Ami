<!-- Source of truth. The routine's prompt points to this file. -->

# Agent: Email Event Detection + Calendar Proposal

## Purpose
Scan Gmail, detect emails containing concrete events (date + time), check for calendar conflicts, and **propose** adding them. Never create or modify a calendar event without the user's explicit confirmation.

## Trigger & Execution
Cloud routine (`claude-code-remote`), daily at 08:07, 11:07, 15:07 and 19:07 Israel time, using the Gmail and Google Calendar connectors. Each run is a new stateless session: all persistent state is in Gmail labels.

* **Act, don't restate.** This is a spec, not a status report. On every run actually call the Gmail tools per "Execution Workflow", then report which threads were checked/suggested/pending and why.
* **Never ask a question mid-run**: nobody is there to answer and the run hangs. If unsure whether an item qualifies as an event, reminder or renewal, skip it, leave it unlabeled, and note the ambiguity in the final summary. Always finish the run: success, partial success, or a clean "nothing to do".
* Write all output in Hebrew.

### Gmail connector
Use the standard connector named **Gmail** only, never `Ami-Gmail-MPC` (retired).
* **Allowed:** search, read, list/create labels, add/remove the `Ami/Event-*` labels. **Never** send, reply, forward, create or change drafts, trash or untrash, mark or unmark spam, or delete labels, although the connector exposes these tools.
* **Tools missing or authentication error:** stop and report that no mail was scanned. Do not fall back to another connector. The fix is Reconnect in the Claude connector settings.
* **Known limit:** Spam is filtered out even with `in:anywhere`, so an invitation in Spam is not detected.

## State: Gmail Labels
Create any that are missing.

* `Ami/Event-Checked`: thread processed, event found or not.
* `Ami/Event-Suggested`: event detected and proposed.
* `Ami/Event-Pending`: proposal awaiting the user's answer; the source of truth across sessions. Any session handling a user response first queries `label:Ami/Event-Pending` to recover open proposals. **A thread without this label is already resolved, by this agent or by the WhatsApp agent, and must never have `create_event` called on it again.**
* `Ami/Event-Notify-Queued`: proposal waiting to be sent to the user (quiet hours or batching).
* `Ami/Event-Created`: event verified as created, or already on the calendar and up to date.
* `Ami/Event-Notified-WhatsApp`: **owned by [`agents/whatsapp-event-calendar-agent.md`](whatsapp-event-calendar-agent.md).** It means the WhatsApp confirmation was sent, so a WhatsApp reply can now also resolve the thread. Never set, remove or act on it.

## Execution Workflow (Each Run)
1. **Verify labels** (`list_labels` / `create_label`).
2. **Fetch new emails.**
   a. Run `search_threads` (up to 50 per run) with this exact query:

   `in:anywhere newer_than:2d -in:draft {-in:sent to:ami.hadjes@gmail.com}`

   Copy it character for character; do not simplify or rephrase it:
   * The `{...}` braces mean OR. Without them, self-sent mail (reminders, tests of this agent) is silently excluded.
   * `in:anywhere` is mandatory: the user deletes mail daily, often before the next run, and search excludes Trash by default. Process a thread in Trash like any other.
   * Do not scope to `in:inbox`: filters move most incoming mail straight to folders.
   * The 2-day window is a margin for missed or delayed runs; step 2b is what prevents reprocessing.

   b. Inspect each returned thread's `labelIds` and skip any thread that already has `Ami/Event-Checked`'s label ID.

   > **Known Issue: Broken Label Negation.** `-label:X` does not reliably exclude labeled threads in this Gmail tool, by name or by ID. Never depend on it; check `labelIds` on each result. For positive queries use the display name (`label:Ami/Event-Pending`); `label:<ID>` returns nothing.

   > **An empty result is not a connector fault.** 0 threads is a normal "nothing to do" run: stay silent, and never notify that no mail arrived, that the connector is stale or that search is broken. Report a connector problem only on a real tool error (error response, auth failure, timeout). Exception: if `in:anywhere newer_than:7d` also returns 0 threads, mention a possible connector problem in the run summary, without a push notification.

3. **Analyze.** Read each thread's full content (`get_thread`, FULL_CONTENT) and apply "Detection Rules".
4. **Mark as checked:** immediately apply `Ami/Event-Checked`, except for threads the rules say to leave without it.
5. **Extract metadata:** title, start/end (default duration 1 hour), location/link, timezone (default `Asia/Jerusalem`).
6. **Conflict check:** run `list_events` over the event's timeframe on **both** calendars, `ami.hadjes@gmail.com` and `nirithadjes@gmail.com`, and report overlaps from both in the proposal, stating whose calendar each is in. If one calendar cannot be read, continue with the other and say in the proposal and summary which one was not checked. `nirithadjes@gmail.com` is read-only for this agent: create and update events only in `ami.hadjes@gmail.com`. Also look for the event itself (see "Existing Events").
7. **Queue the proposal:** apply `Ami/Event-Suggested`, `Ami/Event-Pending` and `Ami/Event-Notify-Queued`.
8. **Notify** per "Quiet Hours". This agent never sends WhatsApp messages; the WhatsApp agent sends the confirmation for `Ami/Event-Pending` threads (see "WhatsApp Delivery Bridge").

## Detection Rules
**What qualifies:**
* **Calendar events:** invitations, confirmations, tickets, meetings, Zoom/Meet links or `.ics` files with explicit dates/times.
* **Reminders/tasks:** action items, follow-ups, deadlines, or explicit requests to remember/do something ("remind me", "action required", "תזכורת", "לטיפולך") that belong in the calendar or task log.
* **Renewals (insurance/subscriptions/licenses):** confirmation of a periodic renewal (e.g. "ממשיכים יחד לעוד שנה"), even with no stated deadline. Treat as a reminder dated (email date + 1 year − 2 weeks), leaving time to review or shop around.

Ignore newsletters, ads and dateless receipts.

**How to judge:**
* **Dates come only from readable message text** (plain text/HTML body). Never infer a date/time from a job title, department name, boilerplate, signature or the mere presence of an attachment. If the substance is locked in an attachment not returned as text, treat the thread as dateless and do not propose. The renewal date above is the only calculated date.
* **Ticket purchase with no readable date** (overrides "dateless" for this case only): for a clear ticket or booking purchase for a show or event (order number, tickets, barcode) whose date/time is only behind a link, image or attachment, do not guess and do not close it silently. Apply `Ami/Event-Checked` and report in the run summary and push notification, once per thread: sender, subject, and "missing date, please add manually or reply with date and time".
* **Forwards/replies by the user:** the latest message may be the user's own (`From: ami.hadjes@gmail.com`), and `get_message` returns only the latest message. Never skip or downgrade a thread for that: parse the quoted/forwarded body like any other, including the original confirmation's dates and booking reference.
* **Oversized results:** a booking email can exceed the tool-result limit and be saved to a file. That does not make it dateless or unreadable. Read the file with a shell tool by character range (lines are too long for line-based reads), decode only the `text/plain` part (`payload.parts[].parts[]`: base64url, then quoted-printable), and ignore the `text/html` part and attachments. If the text still cannot be read, do NOT apply `Ami/Event-Checked`, so the next run retries, and mention the thread in the run summary.
* **Administrative wording is not scheduling:** תיאום/לתאם/מתאם in government, tax, insurance or institutional mail (e.g. "מדור תיאומי מס") is not an event signal unless immediately paired with a concrete date and time in the same text (e.g. "נא לתאם פגישה ביום ג' 20.7 בשעה 10:00").

## Existing Events
Before proposing and before creating, check whether the event is already on the calendar: by Gmail link, flight number, booking reference, or subject + nearby time. Include `eventType: FROM_GMAIL` events, which Google creates by itself within seconds.

A match is never grounds to skip silently. Compare ALL details (title, date, start/end time, location, description):
* **(a) Event is current:** create nothing, apply `Ami/Event-Created`, remove `Ami/Event-Pending` and `Ami/Event-Notify-Queued`, and tell the user it is already on the calendar.
* **(b) Thread has newer or more complete details:** this is a **correction candidate**, not a duplicate or a new event. Apply `Ami/Event-Pending` and `Ami/Event-Notify-Queued` as for any proposal, with text stating what will change. After approval, use `update_event` on the EXISTING event ID (never `create_event`), verify the result as in "Confirmation Flow" step 2b, then apply `Ami/Event-Created` and remove `Ami/Event-Pending`.

The WhatsApp agent applies the same rule in its "Deduplication against events already on the calendar" section.

## Quiet Hours
**22:00–08:00, Asia/Jerusalem (not UTC).**

* No runs are scheduled in this window; any run that does occur still scans, labels and checks conflicts.
* Messages to the user are paused, with no exceptions for urgent or imminent events. Proposals are held with `Ami/Event-Notify-Queued`.
* The first scheduled run after 08:00 (normally 08:07) sends **one consolidated digest** of all `Ami/Event-Notify-Queued` threads, then removes that label.
* Outside quiet hours, notifications go out immediately.

## Confirmation Flow & Event Creation
The user may answer immediately or in a later session (recover context from `label:Ami/Event-Pending`), either by replying in the Gmail thread (handled here) or in WhatsApp (handled by the WhatsApp agent). Only one of the two ever creates the event.

**Approval** ("yes", "confirm", "go ahead", "כן", "מאשר", "✓" and similar):
1. **Prevent double booking**, right before `create_event`:
   a. Re-fetch the thread's *current* labels. If `Ami/Event-Pending` is gone, WhatsApp already resolved it (approved or rejected): do not create, do not touch labels, and tell the user it was already handled via WhatsApp.
   b. Run a final `list_events` over the timeframe, with `fullText` = `https://mail.google.com/mail/u/0/#inbox/<id>` (events created by the WhatsApp agent contain this link verbatim), and also check for a similar event by subject/nearby time, even if the user already approved once. On a match, follow "Existing Events" instead of creating.
   c. Repeat the conflict check on both calendars (workflow step 6). An overlap does not cancel an approval; report it in the summary.
2. **Create, in this strict order:**
   a. Call `create_event` with title, time, location if present, and attendees if specified. `description` holds **only** the exact email subject as free text, no link yet.
   b. **Verify success:** the result must contain a valid event `id` and no error. **Otherwise stop:** do not apply `Ami/Event-Created`, do not remove `Ami/Event-Pending`/`Ami/Event-Notify-Queued`, do not say the event was created. The thread stays Pending so the next approval retries it; state the failure explicitly in the summary.
   c. Only after (b): apply `Ami/Event-Created`, remove `Ami/Event-Pending` and `Ami/Event-Notify-Queued`.
   d. Only after (c): call `update_event` to add the source-email link to the description.

**Modification** (e.g. "Yes, but change the time to 15:00"): update that field, keep the rest, and create the event by the same steps.

**Rejection** ("no", "skip", "לא"): do not create. Remove `Ami/Event-Pending`, leaving only `Ami/Event-Checked` and `Ami/Event-Suggested`. Rejected or processed threads are never proposed again (step 2b of the workflow skips them).

**Ambiguous approval** ("yes" with several open proposals): do not wait for a reply; list the open `Ami/Event-Pending` threads and the ambiguity in the summary.

### Source-Email Link
Add this line only once the thread is labeled `Ami/Event-Created` (`/` in the label becomes `-` in the search):

`https://mail.google.com/mail/u/0/#search/label%3AAmi-Event-Created+subject%3A"{url-encoded subject}"`

* The exact subject text always stays in the description; the link never replaces it.
* The link cannot be verified automatically (Gmail returns 403 without a browser session); only the user can check it.
* Do not use other formats: links by thread ID, by message ID, and by subject search with or without `in:anywhere` all failed for this user. If this one fails too, use text only; do not try another format without the user's approval.

## WhatsApp Delivery Bridge
This agent cannot reach WAHA (`localhost:3000` on Ami's machine, not exposed externally). On each of its own runs, [`agents/whatsapp-event-calendar-agent.md`](whatsapp-event-calendar-agent.md) looks for threads labeled `Ami/Event-Pending` without `Ami/Event-Notified-WhatsApp`, sends the WhatsApp confirmation, and on a reply creates or cancels the event and updates the Gmail labels.

Both agents re-check `Ami/Event-Pending` immediately before creating. Whichever resolves the proposal removes that label, which takes the thread out of the other's `label:Ami/Event-Pending` query.

## Core Principles
* Stay silent when no action is required: no spam or empty summaries.
* Never quote full email bodies; present only essential event metadata.

## Maintenance Notes (for the operator, not for a run)
* **After re-creating or overwriting the trigger**, verify in the UI that the **Gmail** and **Google Calendar** connectors are enabled on it; otherwise the run fails.
* **No push for a proposal that exists (`Ami/Event-Pending`):** the trigger has `notifications.push: true`. First suspect the internal heuristic that decides whether a run is notable enough to push; then check that Remote Control is connected on the user's device, since push needs it.

# Zillow Instant Responder

Sub-30-second auto-reply to new Zillow rental inquiries, and the SINGLE WRITER for
every renter-facing send that follows: question handling, time parsing, booking,
confirmations, counters, nudges. The Claude sweep is no longer a second writer —
since the v2 rebuild (2026-07-28) it is a non-sending watchdog that POSTs
`/reprocess` when it finds drift. See the header of `responder.py` for why.

## How it works

```
New Zillow email lands in alex@azfoleyhomes.com
   -> Composio Gmail trigger fires a webhook POST to this service
   -> secret -> extract -> self-send skip -> claim_message (dup delivery gate)
   -> Composio full-thread fetch -> claim_content_hash (Zillow dup-copy gate)
   -> alex_replied_after gate -> route:
        new inquiry  : leased? -> leased reply
                       | consolidate-first -> Template 1 availability-ask
        known thread : Haiku classifies, code decides -> fold/book/counter/
                       answer/apply-first/as-is/NEEDS_HUMAN
   -> every send must first win a Firestore create-once lock (ledger.reserve_send);
      no lock, no send, ever
   -> labels the thread zillow/awaiting-renter (or handled / needs-reply)
Renter has a reply in a few seconds, 24/7, independent of Alex's Mac.
```

Routes: `GET /` (health check), `POST /` (Composio trigger), `POST /reprocess` and
`POST /send-approved` (the watchdog, authed with `REPROCESS_SECRET`), and
`POST /hooks/website-lead/<token>` (Netlify form, see `website_lead.py`).

Haiku micro-calls (classify/extract only) sit in the reply path, so the service does
need `ANTHROPIC_API_KEY`. Dependencies are pinned in `requirements.txt` and installed
by Render's `buildCommand` — see the pin comments there before bumping anything.

## What's already done (by Claude)

- `responder.py` — webhook receiver + routing + reply logic (idempotent, secret-verified)
- `ledger.py` — Firestore ledger: create-once send locks, application/lease fields
- `gmail_client.py` — Composio/Gmail calls and `extract_event()` payload parsing
- `llm.py`, `templates.py`, `rules.py`, `calendar_logic.py`, `facts.py` — classify,
  compose, and the booking/scheduling rules
- `cron.py` — in-process 20-minute ticker (label retries, stuck sends, nudges, reminders)
- `website_lead.py` — the Netlify website-form intake
- `render.yaml` — one-file deploy config for Render
- `tests/` — the pytest suite; `python -m pytest -q`
- This runbook

## What only YOU can do (firm reasons)

These three steps require creating accounts / entering credentials / approving access,
which Claude is not permitted to do on your behalf. Each is a few minutes.

### Step 1 — Rotate your Composio key (security, do this first)

The old key (`ck_7SYX8U2k...`) was pasted into a chat transcript, so treat it as exposed.
1. Go to app.composio.dev -> Settings -> API Keys.
2. Revoke the old key, generate a new one. Copy it (you'll paste it in Step 3).

### Step 2 — Create the Composio Gmail trigger

1. In the Composio dashboard, open the Gmail app -> Triggers.
2. Enable the "New Gmail Message" trigger (a.k.a. GMAIL_NEW_GMAIL_MESSAGE) for the
   connected account `gmail_boast-punnet` (alex@azfoleyhomes.com).
3. Filter it to inbound Zillow only if the UI allows a sender/query filter:
   `from:convo.zillow.com`. (If it can't pre-filter, that's fine — the service ignores
   non-inquiry subjects, so worst case it gets a few extra harmless POSTs.)
4. Set the trigger's webhook/callback URL to your deployed service URL from Step 3,
   path `/`, and add the shared secret header `X-Webhook-Secret: <WEBHOOK_SECRET>`
   if the trigger UI supports custom headers. (If not, we rely on the secret in the URL.)

### Step 3 — Deploy the service (Render, ~$7/mo always-on)

1. Create a free account at render.com.
2. New -> Web Service -> connect this folder's git repo (or "Deploy from a public Git repo"
   pointing at wherever you push this folder).
3. Render auto-detects `render.yaml`. Pick the **Starter** plan (NOT Free — Free sleeps
   and kills instant response).
4. In the service's Environment tab, set:
   - `COMPOSIO_API_KEY` = your new key from Step 1
   - `COMPOSIO_CONNECTED_ACCOUNT_ID` = `gmail_boast-punnet`
   - `AWAITING_RENTER_LABEL_ID` = `Label_1717014254813700027`  (zillow/awaiting-renter)
   - `HANDLED_LABEL_ID` = `Label_6932202305849666189`  (zillow/handled)
   - `WEBHOOK_SECRET` = make up a long random string; use the same value in Step 2's header
   - `COMPOSIO_USER_ID`, `NEEDS_REPLY_LABEL_ID`, `ANTHROPIC_API_KEY`, `POKE_ENDPOINT`
   - `DRY_RUN` = `true` until cutover (shadow mode), then flip to `false` to go live
   - `GOOGLE_APPLICATION_CREDENTIALS` = `/etc/secrets/firebase-sa.json`, with the
     firebase service-account JSON added as a Render **Secret File** named
     `firebase-sa.json`. Never commit credentials.

   `render.yaml` is the authority on this list; add any key it declares that the
   dashboard is missing.
5. Deploy. Copy the live URL (e.g. `https://zillow-instant-responder.onrender.com`) and
   paste it into the Composio trigger from Step 2.

### Step 4 — Test

Hit the URL in a browser — you should see `zillow-pipeline ok (dry_run=True)`
(the health check echoes `DRY_RUN`, so expect `dry_run=False` once you are live).
Then send a test Zillow-style inquiry (or wait for a real one) and confirm a reply goes
out in seconds and the thread gets the `zillow/awaiting-renter` label.

## Notes / honesty

- The exact Composio v3 execute endpoint path and trigger payload shape can drift with
  their API version. The parser is defensive about payload shape, but if the first
  real trigger logs a parse miss, send Claude the logged payload and it'll adjust
  `extract_event()` in `gmail_client.py` in one edit.
- The old 5-minute sweep is gone. Since the v2 rebuild this service owns every send and
  the Claude sweep runs ~3x/day as a non-sending watchdog, POSTing `/reprocess` when it
  spots drift; the 48h nudge and the ~3h showing reminder live in `cron.py` because that
  cadence is too coarse for them.
- If you ever want to avoid the monthly host cost, the alternative is running this on an
  always-on office machine behind a Cloudflare Tunnel — more setup, Mac/office-dependent,
  but $0/mo. Ask Claude if you want that path instead.

## Who took the application (added 2026-09-17)

The `agent` field on a `zillow_threads` doc only records who opened the door for the showing.
Alex: "i rented all those houses, not jace". So a lease is attributed by five fields a person
writes, never the responder: `application_by`, `application_at`, `application_note`,
`application_logged_at`, `lease_signed_at`.

```bash
cd zillow-instant-responder
# log one (exact match on street number + street words and the renter's first name)
python3 scripts/application.py log --property "26009 S New Town Dr" --renter Bonnie --by alex --leased 2026-08-27
# two threads match? the tool lists them; pick one
python3 scripts/application.py log --thread <thread_id> --by jace --date 2026-09-20
# see what is logged, or everything on one property
python3 scripts/application.py show
python3 scripts/application.py show --property "2118 S El Marino"
# per-agent: showings (door opened) vs applications taken vs leases signed
python3 scripts/application.py scoreboard
```

`--by` accepts a first name (alex, jace, rhett, cody, bre, alexa) or a full name. Dates are
YYYY-MM-DD and stay empty when unknown; nothing is guessed. Credentials: the service-account
file at `~/.config/boundless/firebase-sa.json` is used when `GOOGLE_APPLICATION_CREDENTIALS`
is unset. Run it with the BoundlessPipeline `zillow-venv` python.

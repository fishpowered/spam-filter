# spam-filter

If you've had a Gmail or Hotmail/Outlook account for many years, chances are 
the address has been leaked online many times and now receives a tremendous
amount of spam. Both services are good at identifying spam but they can also
flag legitimate emails which subsequently get buried in the spam folder. 

Neither service provices effective tools for deleting spam automatically so 
this tool is built with that in mind. It runs only inside your junk/spam folder 
and will delete emails according to your defined rules on the sender name, sender 
email, and subject.

The tool is command-line only and runs in preview mode by default so you can
preview what will be deleted before adding the " --execute" param and running
it for real.

## Requirements/Dependencies

1. Requires Python 3, **stdlib only** (no pip installs).
2. To connect to Outlook you will need a Microsoft Azure account.
   They have a "free" tier, but you should read the terms carefully. More details 
   below.

## How it works

| Provider | Transport | Spam folder |
|----------|-----------|-------------|
| Gmail    | IMAP + app password (`imap.gmail.com:993`) | `Spam` |
| Outlook  | Microsoft Graph REST API + OAuth 2.0 | `Junk` (well-known folder ID) |

> **Why not IMAP for Outlook?** Microsoft switched off basic auth — which is
> what an app password is — for personal Outlook.com accounts on
> **16 September 2024**. IMAP login with an app password now fails with
> `NO LOGIN`. The supported path is Microsoft Graph with OAuth, so this tool
> uses the OAuth **device-code flow** (no browser or redirect server needed
> on the NAS).

## Setup

### 1. Rules

Copy `rules.txt.example` to `rules.txt` and edit:

- One keyword/phrase per line
- No `*` → exact match (case-insensitive)
- `free money*` → starts with, `*unsubscribe` → ends with; `*` works anywhere
- Blank lines and `#` comments ignored; unicode/emoji supported
- A message is deleted if **any** rule matches

By default a rule matches the **subject**. Prefix a line with `From:` to match
the **sender** instead — the display name *or* the email address:

```
free money*          # subject starts with "free money"
From: * via Maps     # sender name ends with "via Maps"
From: *@bad.example  # sender address is on bad.example
```

Sender matching is handy for campaigns that vary their subject but reuse an
obvious display name (e.g. `Lisa via Whats App`).

### 2. Gmail account

1. Enable 2-step verification on the Google account
   (https://myaccount.google.com/security).
2. Create an app password (https://myaccount.google.com/apppasswords) and copy it.

### 3. Outlook account (one-time)

1. Register a "free" app: https://portal.azure.com → **Microsoft Entra ID** →
   **App registrations** → *New registration*. Any name; supported account
   types: **"Personal Microsoft accounts only"** (or "and any …").
2. On the app's **Authentication** page, enable **Allow public client flows**
   (Settings → Advanced → Public client flows → Yes). Save.
3. Under API permissions, make sure you have:
   - Microsoft Graph → Delegated permissions → Mail.ReadWrite
   - Microsoft Graph → Delegated permissions → User.Read
4. Copy the **Application (client) ID** from the *Overview* page into the 
   accounts.conf
5. Follow Outlook token auth step

No client secret is needed — the device-code flow uses a public client.

### 4. accounts.conf

```ini
[gmail]
type = imap
email = me@gmail.com
app_password = xxxx xxxx xxxx xxxx

[outlook]
type = graph
client_id = 04xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
```

Then `chmod 600 accounts.conf`. The `type` line is optional (`graph` if a
`client_id` is present, otherwise `imap`).

### 5. Outlook token auth (one-time, interactive)

```sh
python3 spam_remover.py --auth outlook
```

It prints a URL and a code. Open the URL on any device (phone/laptop), sign in
with the Outlook account, enter the code. The script stores the refresh token
in `tokens.json` (chmod 600) and confirms with the signed-in address.

If a run ever reports `refresh token rejected — run --auth outlook`, just
repeat this step (personal-account refresh tokens have a finite lifetime).

## Usage

```sh
# Dry run (default): prints what would be deleted, changes nothing
python3 spam_remover.py --rules rules.txt

# Gmail only
python3 spam_remover.py --account gmail

# Outlook only
python3 spam_remover.py --account outlook

# DELETE EMAILS FOR REAL USING --execute
python3 spam_remover.py --execute

# Append to a log file
python3 spam_remover.py --execute --log spam.log
```

Exit code is 0 on success, 1 if any account failed (so cron mail alerts you).

## Cron example (daily at 08:30)

```cron
30 8 * * * cd ~/Projects/spam-remover && python3 spam_remover.py --execute --rules rules.txt >> spam.log 2>&1
```

## Safety model

- **Dry run by default.** Without `--execute` the tool only reports.
- Only the provider's own spam/junk folder is ever touched.
- Messages matching zero rules stay in the spam folder untouched.
- Deletion is permanent (`\Deleted` + `EXPUNGE` on Gmail, `DELETE` on Graph).

## Files

```
spam_remover.py    # the tool (single file, stdlib only)
rules.txt          # your keyword list
accounts.conf      # credentials  (chmod 600, gitignored)
tokens.json        # Outlook OAuth refresh tokens (chmod 600, gitignored)
tests/test_rules.py
```

## Tests

```sh
python3 -m unittest discover tests -v
```

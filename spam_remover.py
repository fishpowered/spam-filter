#!/usr/bin/env python3
"""spam_remover — delete rule-matching messages from provider spam folders.

Providers:
  Gmail   — IMAP + app password            (folder: Spam)
  Outlook — Microsoft Graph + OAuth 2.0    (folder: Junk, via device-code flow)

Stdlib only. Dry run by default; pass --execute to actually delete.

Usage:
  python3 spam_remover.py --rules rules.txt [--account NAME] [--execute]
                          [--config accounts.conf] [--log spam.log]
  python3 spam_remover.py --auth outlook     # one-time OAuth setup
"""

import argparse
import configparser
import re
import email as emaillib
import fnmatch
import imaplib
import json
import os
import stat
import sys
import time
from datetime import datetime, timezone
from email.header import decode_header
from email.utils import parseaddr
from urllib import error, parse, request

BATCH_SIZE = 50          # IMAP subject fetch batch


def _to_str(data):
    """imaplib returns str or bytes; normalize for error messages."""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    if isinstance(data, list):
        return "; ".join(_to_str(d) for d in data)
    return str(data)
GRAPH_BASE = "https://graph.microsoft.com/v1.0"
MSA_AUTH = "https://login.microsoftonline.com/consumers/oauth2/v2.0"
# SCOPES = "https://graph.microsoft.com/Mail.ReadWrite https://graph.microsoft.com/Mail.Read"
SCOPES = "https://graph.microsoft.com/Mail.ReadWrite offline_access User.Read"

# ---------------------------------------------------------------- rules ----

def load_rules(path):
    """Load rules: one per line, # comments and blanks ignored.

    A bare rule matches the Subject. Prefix with 'From:' to match the
    sender's display name or email address instead, e.g. 'From: * via Maps'.
    Returns a list of (field, display, pattern) tuples where field is
    'subject' or 'from', display is the original text for reporting, and
    pattern is the casefolded text used for matching.
    """
    rules = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            field, body = "subject", s
            if s.lower().startswith("from:"):
                field, body = "from", s[5:].strip()
            if body:
                rules.append((field, body, body.casefold()))
    return rules


def first_matching_rule(rules, subject, from_name="", from_addr=""):
    """Return the display text of the first matching rule, else None.

    'subject' rules match the Subject; 'from' rules match the sender's
    display name or email address. Case-insensitive fnmatch: no '*' means
    exact match, '*' anywhere means wildcard.
    """
    s = (subject or "").casefold()
    for field, display, p in rules:
        if field == "subject":
            if fnmatch.fnmatchcase(s, p):
                return display
        elif ((from_name and fnmatch.fnmatchcase(from_name.casefold(), p))
              or (from_addr and fnmatch.fnmatchcase(from_addr.casefold(), p))):
            return display
    return None


def decode_header_value(raw):
    """Decode an RFC 2047 encoded header value (e.g. '=?UTF-8?B?...?=')."""
    if raw is None:
        return ""
    out = []
    for text, charset in decode_header(raw):
        if isinstance(text, bytes):
            try:
                out.append(text.decode(charset or "utf-8",
                                       errors="replace"))
            except (LookupError, TypeError):
                # malformed/unknown charset in the header — fall back
                out.append(text.decode("utf-8", errors="replace"))
        else:
            out.append(text)
    return "".join(out).strip()


# ---------------------------------------------------------------- config ---

def _warn_if_world_readable(path):
    try:
        mode = os.stat(path).st_mode
        if mode & (stat.S_IRGRP | stat.S_IROTH):
            print(f"WARNING: {path} is readable by group/others; "
                  f"run: chmod 600 {path}", file=sys.stderr)
    except OSError:
        pass


def load_accounts(path):
    if not os.path.exists(path):
        raise SystemExit(
            f"error: no accounts config at {path}\n"
            "see README.md for the expected format")
    _warn_if_world_readable(path)
    cp = configparser.ConfigParser()
    cp.read(path, encoding="utf-8")
    accounts = {}
    for name in cp.sections():
        acct = {k: v.strip() for k, v in cp.items(name)}
        acct["type"] = (acct.get("type") or
                        ("graph" if "client_id" in acct else "imap")).lower()
        accounts[name] = acct
    return accounts


def tokens_path_for(config_path):
    return os.path.join(os.path.dirname(os.path.abspath(config_path)),
                        "tokens.json")


def load_tokens(path):
    if not os.path.exists(path):
        return {}
    _warn_if_world_readable(path)
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError) as e:
        raise RuntimeError(f"cannot read token store {path}: {e}")


def save_tokens(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


# ---------------------------------------------------------------- gmail ----

_LIST_RE = re.compile(
    rb'^\((?P<flags>[^)]*)\)\s+'
    rb'(?:"(?P<delim_q>(?:[^"\\]|\\.)*)"|(?P<delim_a>\S))\s+'
    rb'(?:"(?P<quoted>(?:[^"\\]|\\.)*)"|(?P<atom>\S+))$')


def parse_list_entry(line):
    """Parse one IMAP LIST response line.

    b'(\\Junk) "/" "[Google Mail]/Spam"' -> ('\\Junk', '[Google Mail]/Spam')
    Returns (flags, name) or None if the line doesn't parse.
    """
    m = _LIST_RE.match(line)
    if not m:
        return None
    flags = [f.decode() for f in m.group("flags").split()]
    raw = m.group("quoted") if m.group("quoted") is not None \
        else m.group("atom")
    name = re.sub(rb'\\(.)', rb'\1', raw).decode()
    return flags, name


def _q(name):
    """Quote an IMAP mailbox name for use in SELECT/EXAMINE (imaplib does
    not quote names containing spaces or special characters itself)."""
    if re.search(r'[\s"\\\\]', name):
        return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return name


def _find_folder(conn, wanted, junk_flagged=False):
    r"""Resolve a spam folder name. Tries `wanted` directly; otherwise LISTs
    and returns the first match by exact name or by the \Junk flag."""
    typ, data = conn.select(_q(wanted), readonly=True)
    if typ == "OK":
        return wanted
    typ, lists = conn.list()
    if typ != "OK":
        raise RuntimeError(f"LIST failed: {_to_str(lists)}")
    entries = []
    for entry in lists:
        if not isinstance(entry, (bytes, str)):
            continue
        parsed = parse_list_entry(
            entry if isinstance(entry, bytes) else entry.encode())
        if parsed:
            entries.append(parsed)
    for flags, folder in entries:
        if folder == wanted or (junk_flagged and "\\Junk" in flags):
            return folder
    raise RuntimeError(
        f"no '{wanted}' spam folder found; available: "
        + ", ".join(sorted({folder for _flags, folder in entries})))


def process_gmail(name, acct, patterns, execute):
    """Scan Gmail's Spam folder. Returns (total, matched, deleted).

    matched: list of (date, from, subject, rule) for reporting.
    """
    if "email" not in acct or "app_password" not in acct:
        raise RuntimeError("needs 'email' and 'app_password'")
    conn = imaplib.IMAP4_SSL("imap.gmail.com", 993)
    try:
        try:
            conn.login(acct["email"], acct["app_password"])
        except imaplib.IMAP4.error as e:
            raise RuntimeError(f"login failed: {_to_str(e)}")
        folder = _find_folder(conn, "Spam", junk_flagged=True)
        typ, data = conn.select(_q(folder), readonly=not execute)
        if typ != "OK":
            raise RuntimeError(f"cannot open {folder!r}: {_to_str(data)}")
        total = int(data[0])
        typ, ids = conn.search(None, "ALL")
        if typ != "OK":
            raise RuntimeError(f"search failed: {_to_str(ids)}")
        # SEARCH returns bytes; decode so ranges like "1:50" are clean
        seqs = [s.decode() for s in ids[0].split()]

        matched = []
        for i in range(0, len(seqs), BATCH_SIZE):
            chunk = seqs[i:i + BATCH_SIZE]
            rng = f"{chunk[0]}:{chunk[-1]}"
            # Whole header block. Gmail rejects BODY.PEEK[...] items, so use
            # RFC822.HEADER directly (fine: dry runs open the folder
            # read-only; in execute mode the messages get deleted anyway).
            typ, data = conn.fetch(rng, "(RFC822.HEADER)")
            if typ != "OK":
                raise RuntimeError(f"fetch failed: {_to_str(data)}")
            for item in data:
                if not isinstance(item, tuple):
                    continue
                seq, payload = item
                msg = emaillib.message_from_bytes(payload)
                subject = decode_header_value(msg.get("Subject"))
                from_name, from_addr = parseaddr(
                    decode_header_value(msg.get("From")))
                rule = first_matching_rule(patterns, subject,
                                           from_name, from_addr)
                if rule:
                    matched.append((seq,
                                    (msg.get("Date") or "").strip(),
                                    decode_header_value(msg.get("From")),
                                    subject, rule))

        deleted = 0
        if execute and matched:
            for seq, *_ in matched:
                conn.store(seq, "+FLAGS", "\\Deleted")
            conn.expunge()
            deleted = len(matched)
        return total, matched, deleted
    finally:
        try:
            conn.logout()
        except (imaplib.IMAP4.error, OSError):
            pass


# ---------------------------------------------------------------- graph ----

def http_json(url, data=None, headers=None, method=None):
    """Small stdlib HTTP JSON helper. Returns parsed JSON or {} (e.g. 204)."""
    hdrs = {"Accept": "application/json"}
    hdrs.update(headers or {})
    body = None
    if data is not None:
        body = parse.urlencode(data).encode()
        hdrs["Content-Type"] = "application/x-www-form-urlencoded"
    req = request.Request(url, data=body, headers=hdrs, method=method)
    try:
        with request.urlopen(req, timeout=30) as r:
            raw = r.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}
    except error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:400]
        raise RuntimeError(f"HTTP {e.code} from {url}: {detail}")
    except error.URLError as e:
        raise RuntimeError(f"cannot reach {url}: {e.reason}")


def graph_token(client_id, grant_data):
    return http_json(MSA_AUTH + "/token",
                     data={"client_id": client_id, **grant_data})


def graph_refresh(client_id, refresh_token):
    """Exchange a refresh token. Returns (access_token, new_refresh_token)."""
    data = graph_token(client_id, {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "scope": SCOPES,
    })
    return data["access_token"], data.get("refresh_token")


def graph_device_auth(client_id):
    """Interactive one-time device-code flow. Returns (access, refresh)."""
    dc = http_json(MSA_AUTH + "/devicecode",
                   data={"client_id": client_id, "scope": SCOPES})
    print(f"\n  Open this URL on any device:\n    {dc['verification_uri']}\n"
          f"  and enter code:\n    {dc['user_code']}\n")
    interval = max(int(dc.get("interval", 5)), 1)
    deadline = time.time() + int(dc.get("expires_in", 900))
    while time.time() < deadline:
        time.sleep(interval)
        try:
            data = graph_token(client_id, {
                "grant_type": "device_code",
                "device_code": dc["device_code"],
                "scope": SCOPES,
            })
            return data["access_token"], data.get("refresh_token")
        except RuntimeError as e:
            msg = str(e)
            if "authorization_pending" in msg or "slow_down" in msg:
                continue
            raise
    raise RuntimeError("device code expired before you signed in; "
                       "run --auth again")


def process_outlook(name, acct, patterns, execute, tokens_path):
    """Scan Outlook's Junk folder via Graph. Returns (total, matched, deleted)."""
    if "client_id" not in acct:
        raise RuntimeError("graph account needs 'client_id' (see README)")
    tokens = load_tokens(tokens_path)
    rt = (tokens.get(name) or {}).get("refresh_token")
    if not rt:
        raise RuntimeError("no stored token — run:\n"
                           f"  python3 spam_remover.py --auth {name}")
    try:
        access, new_rt = graph_refresh(acct["client_id"], rt)
    except RuntimeError as e:
        if "HTTP 400" in str(e) or "HTTP 401" in str(e):
            raise RuntimeError(f"refresh token rejected ({e}) — run:\n"
                               f"  python3 spam_remover.py --auth {name}")
        raise
    if new_rt:
        tokens[name] = {"refresh_token": new_rt}
        save_tokens(tokens_path, tokens)

    headers = {"Authorization": f"Bearer {access}"}
    matched = []
    total = 0
    url = (GRAPH_BASE + "/me/mailFolders/junkemail/messages"
           "?$select=id,subject,from,receivedDateTime&$top=100")
    while url:
        data = http_json(url, headers=headers)
        for m in data.get("value", []):
            total += 1
            subject = (m.get("subject") or "").strip()
            sender = m.get("from") or {}
            email_addr = sender.get("emailAddress") or {}
            # Graph puts the display name in 'displayName' for some accounts
            # and only in 'emailAddress.name' for others — check both.
            from_name = (sender.get("displayName")
                         or email_addr.get("name") or "").strip()
            from_addr = (email_addr.get("address") or "").strip()
            rule = first_matching_rule(patterns, subject,
                                       from_name, from_addr)
            if rule:
                sender_disp = (f"{from_name} <{from_addr}>"
                               if from_name else from_addr)
                matched.append((m["id"], m.get("receivedDateTime", ""),
                                sender_disp, subject, rule))
        url = data.get("@odata.nextLink")

    deleted = 0
    if execute:
        for mid, *_ in matched:
            http_json(f"{GRAPH_BASE}/me/messages/{mid}",
                      headers=headers, method="DELETE")
            deleted += 1
    return total, matched, deleted


# ----------------------------------------------------------------- main ----

def say(logf, msg):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
    line = f"{stamp} {msg}"
    print(line)
    if logf:
        logf.write(line + "\n")
        logf.flush()


def run_account(name, acct, patterns, execute, config_path):
    if acct["type"] == "graph":
        return process_outlook(name, acct, patterns, execute,
                               tokens_path_for(config_path))
    if acct["type"] == "imap":
        return process_gmail(name, acct, patterns, execute)
    raise RuntimeError(f"unknown type '{acct['type']}'")


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Delete rule-matching messages from Gmail/Outlook spam "
                    "folders. Dry run unless --execute is given.")
    ap.add_argument("--rules", default="rules.txt",
                    help="path to rules file (default: rules.txt)")
    ap.add_argument("--account", help="process only this account name")
    ap.add_argument("--config", default="accounts.conf",
                    help="path to accounts config (default: accounts.conf)")
    ap.add_argument("--execute", action="store_true",
                    help="actually delete (default is dry run)")
    ap.add_argument("--log", metavar="FILE",
                    help="also append log lines to FILE")
    ap.add_argument("--auth", metavar="ACCOUNT",
                    help="run OAuth device-code setup for a graph account "
                         "and exit")
    args = ap.parse_args(argv)

    accounts = load_accounts(args.config)
    if not accounts:
        raise SystemExit(f"error: no accounts defined in {args.config}")

    logf = open(args.log, "a", encoding="utf-8") if args.log else None
    try:
        if args.auth:
            name = args.auth
            if name not in accounts:
                raise SystemExit(f"error: no account '{name}' in {args.config}")
            acct = accounts[name]
            if acct["type"] != "graph":
                raise SystemExit(f"error: account '{name}' is not a graph "
                                 f"account; --auth only applies to Outlook")
            access, rt = graph_device_auth(acct["client_id"])
            if rt:
                tokens = load_tokens(tokens_path_for(args.config))
                tokens[name] = {"refresh_token": rt}
                save_tokens(tokens_path_for(args.config), tokens)
            me = http_json(GRAPH_BASE + "/me",
                           headers={"Authorization": f"Bearer {access}"})
            print(f"\n  Authenticated as {me.get('mail', '?')} — token stored.")
            return 0

        if not os.path.exists(args.rules):
            raise SystemExit(f"error: no rules file at {args.rules}")
        patterns = load_rules(args.rules)
        if not patterns:
            print("warning: rules file is empty — nothing will match")

        names = [args.account] if args.account else list(accounts)
        failed = False
        for name in names:
            acct = accounts.get(name)
            if acct is None:
                print(f"error: no account '{name}' in {args.config}",
                      file=sys.stderr)
                failed = True
                continue
            try:
                total, matched, deleted = run_account(
                    name, acct, patterns, args.execute, args.config)
                verb = "deleted" if args.execute else "would delete"
                say(logf, f"[{name}] scanned {total} spam messages, "
                          f"{verb} {len(matched)}")
                for _, date, frm, subject, rule in matched:
                    say(logf, f"[{name}]   {date}  {frm}  "
                              f"'{subject}'  (rule: {rule})")
            except Exception as e:
                print(f"error: [{name}] {e}", file=sys.stderr)
                if logf:
                    logf.write(f"{datetime.now(timezone.utc).isoformat()} "
                               f"[{name}] ERROR: {e}\n")
                    logf.flush()
                failed = True
        return 1 if failed else 0
    finally:
        if logf:
            logf.close()


if __name__ == "__main__":
    sys.exit(main())

"""PR links that are posted in the team's Slack channel, and replies under them, both as the Evaluate PR bot."""
import os
import threading
import time
import urllib.parse

import prboard
from prboard import ApiError

from . import github, net

HOURS = 24                 # how long a link counts
EVERY = 3                  # seconds between two looks for new messages: Slack allows 50 a minute
_WHOLE = 60                # and between two at the whole day, for what was edited or deleted
_OVERLAP = 5               # seconds that are read again, in case messages show up in another order
# Slack's kinds of messages that somebody, or an app, has posted. The others say that someone joined, say.
_POSTS = (None, "file_share", "thread_broadcast", "me_message", "bot_message")

_lock = threading.Lock()
_next = 0.0                # when the next message may be written
_kept = {"links": {}, "newest": 0.0, "whole": 0.0, "looked": 0.0, "wait": 0.0, "problem": None}

_NOT_THERE = "The Evaluate PR bot isn't in the channel. Someone has to invite it."
_NO_TOKEN = "Slack doesn't accept the bot's token."
_PROBLEMS = {
    "not_in_channel": _NOT_THERE, "channel_not_found": _NOT_THERE,
    "invalid_auth": _NO_TOKEN, "not_authed": _NO_TOKEN, "account_inactive": _NO_TOKEN,
    "token_revoked": _NO_TOKEN, "token_expired": _NO_TOKEN,
    "missing_scope": "The bot isn't allowed to read the channel. Its Slack app needs the groups:history permission.",
}


class Problem(Exception):
    """Slack didn't do what we asked; the text is shown to people. wait: seconds it wants to be left alone, if it said so."""

    def __init__(self, message, wait=0):
        super().__init__(message)
        self.wait = wait


def ready():
    return bool(os.environ.get("SLACK_BOT_TOKEN") and os.environ.get("SLACK_CHANNEL"))


def channel():
    return os.environ.get("SLACK_CHANNEL_NAME") or "the Slack channel"


def _call(method, write=None, **query):
    """Ask Slack something, or with `write` have it written."""
    try:
        got, _ = net.ask("POST" if write else "GET", f"https://slack.com/api/{method}?{urllib.parse.urlencode(query)}",
                         {"Authorization": f"Bearer {os.environ['SLACK_BOT_TOKEN']}", "User-Agent": "evaluate-pr"},
                         data=write, timeout=15, again=not write)
    except ApiError as e:
        raise Problem("Slack isn't answering right now.", getattr(e, "seconds", 0)) from None
    if not (got or {}).get("ok"):
        raise Problem(_PROBLEMS.get((got or {}).get("error"), f"Slack says: {(got or {}).get('error')}."))
    return got


def _history(oldest, cursor):
    return _call("conversations.history", channel=os.environ["SLACK_CHANNEL"], oldest=f"{oldest:.6f}",
                 limit=200, cursor=cursor)


def reply(thread, text, change=None):
    """Write in a thread, or change what we wrote there before. Returns the id of the message. For one thread only."""
    global _next
    message = {"channel": os.environ["SLACK_CHANNEL"], "text": text}
    if change:
        return _call("chat.update", {**message, "ts": change})["ts"]
    time.sleep(max(0.0, _next - time.time()))          # Slack takes one new message a second
    _next = time.time() + 1
    return _call("chat.postMessage", {**message, "thread_ts": thread, "unfurl_links": False, "unfurl_media": False})["ts"]


def plain(text):
    """Text as it is: in what a PR or a check is called, <!channel> must not call everyone."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _texts(x):
    """Every piece of text in something that Slack sends, however deep."""
    if isinstance(x, str):
        yield x
    elif isinstance(x, (dict, list)):
        for y in x.values() if isinstance(x, dict) else x:
            yield from _texts(y)


def _links(m):
    """
    {(repo in lower case, number): (when, thread, repo)} for the org's PRs that a message links to, no matter who or what
    posted it. Apps can have their links in blocks or attachments, and a message that somebody forwards is an attachment
    too. So are the previews of links, which don't count: the description of a PR can mention other PRs.
    """
    if m.get("subtype") not in _POSTS:
        return {}
    added = [a for a in m.get("attachments") or [] if a.get("is_msg_unfurl") or not (a.get("from_url") or a.get("original_url"))]
    found = prboard.GITHUB_PR_URL_RE.findall("\n".join(_texts([m.get("text"), m.get("blocks"), added])))
    return {(repo.lower(), int(number)): (float(m["ts"]), m.get("thread_ts") or m["ts"], repo)
            for owner, repo, number in found if owner.lower() == github.org().lower()}


def _read(oldest):
    """(the links that were posted since then, when the newest message was written)"""
    links, newest, cursor = {}, 0.0, ""
    while True:
        got = _history(oldest, cursor)
        for m in got["messages"]:
            newest = max(newest, float(m["ts"]))
            for key, this in _links(m).items():
                links[key] = max(links.get(key, this), this)
        cursor = (got.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            return links, newest


def posted():
    """
    {(repo in lower case, number): (when, the thread to reply in, the repo as they spelled it)} for the org's PRs that
    were linked to in the channel in the last HOURS hours; the last time, when it was more than once. Replies in a
    thread don't count. Asks Slack at most every EVERY seconds, and mostly only for what is new.
    """
    with _lock:
        now, k = time.time(), _kept
        if now < k["wait"]:
            raise Problem(k["problem"])
        whole = now - k["whole"] >= _WHOLE
        if whole or now - k["looked"] >= EVERY:
            day = now - HOURS * 3600
            try:
                links, newest = _read(day if whole else max(day, k["newest"] - _OVERLAP))
            except Problem as e:
                k.update(problem=str(e), wait=now + e.wait)
                raise
            if whole:
                k.update(links=links, whole=now)
            else:
                for key, this in links.items():
                    k["links"][key] = max(k["links"].get(key, this), this)
            k.update(newest=max(k["newest"], newest), looked=now, problem=None)
        return dict(k["links"])


def problem():
    """Why the last look at the channel failed, or None."""
    return _kept["problem"]


def forget():
    """Read everything again at the next look."""
    with _lock:
        _kept.update(links={}, newest=0.0, whole=0.0, looked=0.0, wait=0.0, problem=None)

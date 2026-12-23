"""PR links that people post in the team's Slack channel, and replies under them, both as the Evaluate PR bot."""
import os
import threading
import time
import urllib.parse

import prboard
from prboard import ApiError

from . import github

HOURS = 24                 # how long a link counts
_KEEP = 45                 # seconds an answer is used again
_BY_PEOPLE = (None, "file_share", "thread_broadcast")       # Slack's kinds of messages that a person wrote

_lock = threading.Lock()
_kept = {"at": 0.0, "links": {}}

_NOT_THERE = "The Evaluate PR bot isn't in the channel. Someone has to invite it."
_NO_TOKEN = "Slack doesn't accept the bot's token."
_PROBLEMS = {
    "not_in_channel": _NOT_THERE, "channel_not_found": _NOT_THERE,
    "invalid_auth": _NO_TOKEN, "not_authed": _NO_TOKEN, "account_inactive": _NO_TOKEN,
    "token_revoked": _NO_TOKEN, "token_expired": _NO_TOKEN,
    "missing_scope": "The bot isn't allowed to read the channel. Its Slack app needs the groups:history permission.",
}


class Problem(Exception):
    """Slack didn't do what we asked; the text is shown to people."""


def ready():
    return bool(os.environ.get("SLACK_BOT_TOKEN") and os.environ.get("SLACK_CHANNEL"))


def channel():
    return os.environ.get("SLACK_CHANNEL_NAME") or "the Slack channel"


def _call(method, write=None, **query):
    """Ask Slack something, or with `write` have it written."""
    try:
        got, _ = prboard._request(
            f"https://slack.com/api/{method}?{urllib.parse.urlencode(query)}",
            {"Authorization": f"Bearer {os.environ['SLACK_BOT_TOKEN']}", "User-Agent": "evaluate-pr"},
            method="POST" if write else "GET", data=write, timeout=15)
    except (ApiError, ValueError):
        raise Problem("Slack isn't answering right now.") from None
    if not got.get("ok"):
        raise Problem(_PROBLEMS.get(got.get("error"), f"Slack says: {got.get('error')}."))
    return got


def _history(oldest, cursor):
    return _call("conversations.history", channel=os.environ["SLACK_CHANNEL"], oldest=f"{oldest:.6f}",
                 limit=200, cursor=cursor)


def reply(thread, text, change=None):
    """Write in a thread, or change what we wrote there before. Returns the id of the message."""
    message = {"channel": os.environ["SLACK_CHANNEL"], "text": text}
    if change:
        return _call("chat.update", {**message, "ts": change})["ts"]
    return _call("chat.postMessage", {**message, "thread_ts": thread, "unfurl_links": False, "unfurl_media": False})["ts"]


def plain(text):
    """Text as it is: in what a PR or a check is called, <!channel> must not call everyone."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def posted():
    """
    {(repo, number): (when, the thread to reply in)} for the org's PRs that people
    linked to in the channel in the last HOURS hours; the last time, when it was more
    than once. Apps don't count, and neither do replies in a thread.
    """
    with _lock:
        now = time.time()
        if now - _kept["at"] > _KEEP:
            links, cursor = {}, ""
            while True:
                got = _history(now - HOURS * 3600, cursor)
                for m in got["messages"]:
                    if m.get("subtype") not in _BY_PEOPLE or m.get("bot_id") or m.get("app_id"):
                        continue
                    for owner, repo, number in prboard.GITHUB_PR_URL_RE.findall(m.get("text") or ""):
                        if owner.lower() == github.org().lower():
                            key, this = (repo, int(number)), (float(m["ts"]), m.get("thread_ts") or m["ts"])
                            links[key] = max(links.get(key, this), this)
                cursor = (got.get("response_metadata") or {}).get("next_cursor")
                if not cursor:
                    break
            _kept.update(at=now, links=links)
        return dict(_kept["links"])

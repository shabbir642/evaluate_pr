"""Requests to GitHub and Slack, over connections that stay open: a new one takes three more trips."""
import json
import time

import urllib3
from prboard import ApiError

_pool = urllib3.PoolManager(num_pools=4, maxsize=200, retries=False)


class SlowDown(ApiError):
    """They have had enough of us for `seconds`."""

    def __init__(self, status, message, seconds):
        super().__init__(status, message)
        self.seconds = seconds


def pause(headers):
    """How many seconds they want us to wait. A minute, when they don't say."""
    if headers.get("retry-after", "").isdigit():
        return int(headers["retry-after"])
    if headers.get("x-ratelimit-remaining") == "0" and headers.get("x-ratelimit-reset", "").isdigit():
        return max(1, int(headers["x-ratelimit-reset"]) - time.time())
    return 60


def ask(method, url, headers, data=None, timeout=20, again=True):
    """
    (parsed JSON, headers with lower-case names). Raises ApiError; its status is 0 when there was no answer.
    again=False is for what must not happen twice: it isn't sent again when the connection breaks.
    """
    body = None if data is None else json.dumps(data).encode()
    headers = {"Accept-Encoding": "gzip", **({"Content-Type": "application/json"} if body else {}), **headers}
    while True:
        try:
            r = _pool.request(method, url, body=body, headers=headers, timeout=urllib3.Timeout(connect=6, read=timeout))
            break
        except urllib3.exceptions.HTTPError as e:
            # They may close a connection that has been quiet for a while in the moment we use it.
            if not again or not isinstance(e, urllib3.exceptions.ProtocolError):
                raise ApiError(0, type(e).__name__) from None
            again = False
    got = {name.lower(): value for name, value in r.headers.items()}
    try:
        parsed = json.loads(r.data) if r.data else None
    except ValueError:
        parsed = None
        if r.status < 300:
            raise ApiError(502, "That wasn't JSON") from None
    if r.status < 300:
        return parsed, got
    message = parsed.get("message") if isinstance(parsed, dict) else None
    if r.status == 429 or "retry-after" in got or "rate limit" in (message or "").lower():
        raise SlowDown(r.status, message or "Too many requests", pause(got))
    raise ApiError(r.status, message or r.reason or "No reason given")

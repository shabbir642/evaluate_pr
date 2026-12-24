"""The dashboard's web server: its pages, the JSON they read, and sign-in. Run with `gunicorn web.app:app`."""
import collections
import logging
import mimetypes
import os
import re
import threading
import time

from flask import Flask, g, jsonify, redirect, request, send_from_directory

from . import automatic, crypto, db, people, prs, signin, slack

HERE = os.path.dirname(os.path.abspath(__file__))
log = logging.getLogger("evaluate-pr")
log.setLevel(logging.INFO)
log.addHandler(logging.StreamHandler())
mimetypes.add_type("font/woff2", ".woff2")


class Attempts:
    """At most `limit` tries per key in `window` seconds."""

    def __init__(self, limit, window):
        self._limit, self._window = limit, window
        self._seen = collections.defaultdict(collections.deque)
        self._lock = threading.Lock()

    def allow(self, key):
        now = time.monotonic()
        with self._lock:
            for k in [k for k, times in self._seen.items() if not times or now - times[-1] > self._window]:
                del self._seen[k]
            times = self._seen[key]
            while times and now - times[0] > self._window:
                times.popleft()
            if len(times) >= self._limit:
                return False
            times.append(now)
            return True


def _iso(value):
    return value.isoformat() if value else None


REPO = re.compile(r"[A-Za-z0-9._-]{1,100}")


def _error(status, message):
    return jsonify(message=message), status


def create_app():
    import psycopg
    from psycopg_pool import PoolTimeout

    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = 16 * 1024
    token_tries = Attempts(10, 600)

    @app.before_request
    def guard():
        path = request.path
        if request.method not in ("GET", "HEAD") and request.headers.get("Origin") != signin.public_url():
            return _error(403, "That request came from another site.")
        if path == "/" or path.startswith("/api/"):
            g.me = signin.who(request.cookies.get(signin.SESSION_COOKIE))
            if path.startswith("/api/") and not g.me:
                return _error(401, "Sign in first.")
        return None

    @app.after_request
    def headers(response):
        if not request.path.startswith("/assets/"):
            response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.errorhandler(people.Refused)
    def refused(e):
        return _error(422, str(e))

    @app.errorhandler(psycopg.Error)
    @app.errorhandler(PoolTimeout)
    def database(e):
        log.warning("database: %s", type(e).__name__)
        message = "The database isn't answering right now. Try again in a minute."
        return _error(503, message) if request.path.startswith("/api/") else (message, 503)

    # --- pages ------------------------------------------------------------------------

    @app.get("/")
    def page():
        if g.me:
            try:
                prs.renew(g.me)         # the page asks for it in a moment
            except people.Refused:
                pass                    # no token yet
        return send_from_directory(os.path.join(HERE, "pages"), "app.html" if g.me else "signin.html")

    @app.get("/assets/<name>")
    def asset(name):
        # The font never changes; the rest is checked for a newer version on every visit.
        return send_from_directory(os.path.join(HERE, "assets"), name,
                                   max_age=31536000 if name.endswith(".woff2") else None)

    @app.get("/healthz")
    def healthz():
        return "ok"

    @app.get("/debug")               # answered on the server only, see the Caddy site
    def debug():
        def check(work):
            try:
                work()
                return "ok"
            except Exception as e:
                return type(e).__name__

        state = {"database": check(lambda: db.row("SELECT 1 FROM {s}.people LIMIT 1")),
                 "tokenKey": check(lambda: crypto.seal("", 0))}
        return (jsonify(commit=os.environ.get("APP_COMMIT"), automatic=automatic.state(), **state),
                200 if set(state.values()) == {"ok"} else 503)

    # --- sign-in ----------------------------------------------------------------------

    def cookie(response, name, value, seconds):
        response.set_cookie(name, value, max_age=seconds, secure=True, httponly=True, samesite="Lax", path="/")
        return response

    @app.get("/auth/github")
    def auth_start():
        url, state = signin.start()
        return cookie(redirect(url), signin.STATE_COOKIE, state, 600)

    @app.get("/auth/github/callback")
    def auth_finish():
        sid, back = None, "/"
        if request.args.get("error") == "access_denied":
            back = "/?signin=cancelled"
        else:
            try:
                sid = signin.open_session(signin.finish(
                    request.args.get("code"), request.args.get("state"), request.cookies.get(signin.STATE_COOKIE)))
            except signin.Failed as e:
                log.warning("sign-in failed: %s", e)
                back = "/?signin=failed"
        response = cookie(redirect(back), signin.STATE_COOKIE, "", 0)
        return cookie(response, signin.SESSION_COOKIE, sid, signin.DAYS * 86400) if sid else response

    @app.post("/auth/signout")
    def signout():
        signin.close_session(request.cookies.get(signin.SESSION_COOKIE))
        return cookie(app.response_class(status=204), signin.SESSION_COOKIE, "", 0)

    # --- what the pages read ----------------------------------------------------------

    @app.get("/api/me")
    def me():
        token = people.token_info(g.me)
        return jsonify(
            login=g.me["login"], name=g.me["name"], avatar=g.me["avatar"],
            automatic=automatic.switches(g.me) if slack.ready() else None,
            token=token and {"last4": token["last4"], "problem": token["problem"],
                             "expiresAt": _iso(token["expiresAt"]), "addedAt": _iso(token["addedAt"])})

    @app.post("/api/token")
    def add_token():
        body = request.get_json(silent=True)
        token = body.get("token") if isinstance(body, dict) else None
        if not isinstance(token, str) or not token.strip():
            return _error(422, "Paste your token first.")
        if not token_tries.allow(g.me["id"]):
            return _error(429, "That's a lot of tries. Wait ten minutes and try again.")
        people.add_token(g.me, token)
        prs.forget(g.me["id"])
        automatic.changed()
        return me()

    @app.delete("/api/token")
    def remove_token():
        people.remove_token(g.me)
        prs.forget(g.me["id"])
        automatic.changed()
        return me()

    @app.get("/api/repos")
    def repos():
        got = people.repos(g.me, refresh=request.args.get("refresh") == "1")
        return jsonify(**{**got, "checkedAt": _iso(got["checkedAt"])})

    @app.get("/api/prs")
    def pr_list():
        got = prs.listing(g.me, refresh=request.args.get("refresh") == "1")
        return jsonify(**{**got, "at": _iso(got["at"])})

    @app.get("/api/prs/<repo>/<int:number>")
    def pr_details(repo, number):
        if not REPO.fullmatch(repo):
            return _error(404, "There is no such repo.")
        return jsonify(prs.details(g.me, repo, number))

    @app.post("/api/prs/<repo>/<int:number>/<any(approve, merge):kind>")
    def pr_act(kind, repo, number):
        body = request.get_json(silent=True)
        head, seen = (body.get("head"), body.get("seen")) if isinstance(body, dict) else (None, None)
        if not (REPO.fullmatch(repo) and isinstance(head, str) and isinstance(seen, list)
                and all(isinstance(s, str) for s in seen)):
            return _error(400, "That request was incomplete. Reload the page and try again.")
        pr = prs.act(g.me, kind, repo, number, head, seen)
        automatic.changed(repo, number)
        return jsonify(pr)

    @app.errorhandler(prs.Changed)
    def changed(e):
        return jsonify(message=str(e), pr=e.pr), 409

    @app.get("/api/history")
    def history():
        return jsonify(items=[{**a, "at": _iso(a["at"])} for a in prs.history(g.me)])

    @app.get("/api/automatic")
    def automatic_page():
        if not slack.ready():
            return _error(404, "Slack isn't connected to this site.")
        got = automatic.page(g.me)
        return jsonify(**{**got, "posts": [{**p, "at": _iso(p["at"])} for p in got["posts"]]})

    @app.post("/api/automatic")
    def automatic_switch():
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or not all(isinstance(body.get(k), bool) for k in ("on", "merge")):
            return _error(400, "That request was incomplete. Reload the page and try again.")
        automatic.switch(g.me, body["on"], body["merge"])
        return automatic_page()

    @app.post("/api/automatic/rules")
    def automatic_rules():
        body = request.get_json(silent=True)
        if not automatic.complete(body):
            return _error(400, "That request was incomplete. Reload the page and try again.")
        automatic.set_rules(g.me, body)
        return automatic_page()

    return app


app = create_app()
automatic.start()

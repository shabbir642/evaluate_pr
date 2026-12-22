"""
A trusted PR-raising bot may trigger a run only in its own channel, only as a
thread reply, and only when a permitted person started that thread. The PR's
head must then belong to that person's GitHub login. Every unreadable or
unexpected input must do nothing.
"""
import json, os, sys, tempfile, types
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

res = []
def chk(name, cond):
    res.append(bool(cond)); print(f"[{'PASS' if cond else 'FAIL'}] {name}")


def load_prwatch(**env):
    """Import prwatch fresh with slack_sdk stubbed and a given environment."""
    for mod in ("slack_sdk", "slack_sdk.socket_mode", "slack_sdk.socket_mode.request",
                "slack_sdk.socket_mode.response", "slack_sdk.web"):
        m = types.ModuleType(mod); sys.modules[mod] = m
    sys.modules["slack_sdk.socket_mode"].SocketModeClient = object
    sys.modules["slack_sdk.socket_mode.request"].SocketModeRequest = object
    sys.modules["slack_sdk.socket_mode.response"].SocketModeResponse = lambda **kw: None
    sys.modules["slack_sdk.web"].WebClient = object

    saved = {k: os.environ.get(k) for k in
             ("PRBOARD_SLACK_USER", "PRBOARD_ALLOWED_SENDERS", "PRBOARD_CONFIG")}
    os.environ.update({k: v for k, v in env.items()})
    for k in saved:
        if k not in env:
            os.environ.pop(k, None)
    try:
        import importlib.util
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        spec = importlib.util.spec_from_file_location(
            "prwatch_t", os.path.join(root, "prwatch.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        for k, v in saved.items():
            if v is None: os.environ.pop(k, None)
            else: os.environ[k] = v




class FakeReq:
    type = "events_api"
    envelope_id = "e1"
    def __init__(self, event): self.payload = {"event": event}



ME_SLACK = "U02LS4K29KQ"

BOT, BOT_CH, MAIN_CH = "B_RAISER", "C_RAISING", "C_MAIN"
LINK = "https://github.com/vmockinc/jobs-ui/pull/9"
cfg = {"slack_channel": MAIN_CH, "trusted_bots": {BOT: [BOT_CH]},
       "slack_to_github": {ME_SLACK: "shabbir642", "U_OK": "okdev"}}
cfgf = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
json.dump(cfg, cfgf); cfgf.close()


class Web:
    def __init__(self, parent=None, fail=False): self.parent, self.fail = parent, fail
    def conversations_replies(self, channel, ts, limit):
        if self.fail: raise RuntimeError("missing_scope")
        return {"messages": [self.parent] if self.parent else []}


def fires(pw, event, parent=None, fail=False):
    event = dict(event); event.setdefault("type", "message")
    fired = []
    pw.handle_pr = lambda *a, **k: fired.append(a)
    orig = pw.threading.Thread
    pw.threading.Thread = lambda target, args, daemon=True: types.SimpleNamespace(
        start=lambda: target(*args))
    client = types.SimpleNamespace(web_client=Web(parent, fail),
                                   send_socket_mode_response=lambda r: None)
    try:
        pw.on_event(client, FakeReq(event))
    finally:
        pw.threading.Thread = orig
    return bool(fired)


def bot_reply(**kw):
    e = {"bot_id": BOT, "channel": BOT_CH, "ts": "2.0", "thread_ts": "1.0",
         "text": f":rocket: Opened <{LINK}|PR #9>"}
    e.update(kw); return e


MINE = {"ts": "1.0", "user": ME_SLACK, "text": "• jobs-ui: compare link"}
pw = load_prwatch(PRBOARD_SLACK_USER=ME_SLACK, PRBOARD_CONFIG=cfgf.name)

chk("bot reply in a thread you started -> fires", fires(pw, bot_reply(), MINE))
chk("bot reply with subtype bot_message -> fires",
    fires(pw, bot_reply(subtype="bot_message"), MINE))
chk("head must be your login", pw._expected_head.get(("vmockinc", "jobs-ui", 9)) == "shabbir642")
chk("trusted bot in another channel -> ignored",
    not fires(pw, bot_reply(channel=MAIN_CH), MINE))
chk("untrusted bot in the bot channel -> ignored",
    not fires(pw, bot_reply(bot_id="B_OTHER"), MINE))
chk("bot top-level post (no thread) -> ignored",
    not fires(pw, bot_reply(thread_ts=None), MINE))
chk("bot post that is its own thread root -> ignored",
    not fires(pw, bot_reply(ts="1.0"), MINE))
chk("parent unreadable (API error) -> ignored", not fires(pw, bot_reply(), MINE, fail=True))
chk("parent missing -> ignored", not fires(pw, bot_reply(), None))
chk("thread started by a stranger -> ignored",
    not fires(pw, bot_reply(), {"ts": "1.0", "user": "U_STRANGER", "text": f"<@{ME_SLACK}>"}))
chk("thread started by a bot -> ignored",
    not fires(pw, bot_reply(), {"ts": "1.0", "user": ME_SLACK, "bot_id": "B9", "text": "x"}))
chk("bot edit (message_changed) -> ignored",
    not fires(pw, bot_reply(subtype="message_changed"), MINE))

# a colleague: needs to be mapped, and to mention you, and pass the allowlist
pw = load_prwatch(PRBOARD_SLACK_USER=ME_SLACK, PRBOARD_CONFIG=cfgf.name,
                  PRBOARD_ALLOWED_SENDERS="U_OK")
chk("allowed colleague who mentioned you -> fires",
    fires(pw, bot_reply(), {"ts": "1.0", "user": "U_OK", "text": f"<@{ME_SLACK}> links"}))
chk("allowed colleague without a mention -> ignored",
    not fires(pw, bot_reply(), {"ts": "1.0", "user": "U_OK", "text": "links"}))
chk("not-allowed colleague -> ignored",
    not fires(pw, bot_reply(), {"ts": "1.0", "user": "U_NOPE", "text": f"<@{ME_SLACK}>"}))

# without trusted_bots configured, bots stay ignored exactly as before
pw = load_prwatch(PRBOARD_SLACK_USER=ME_SLACK)
chk("no trusted_bots config -> bot ignored",
    not fires(pw, bot_reply(channel=pw.CHANNEL), MINE))

# head-owner check, fail closed
pw = load_prwatch(PRBOARD_SLACK_USER=ME_SLACK, PRBOARD_CONFIG=cfgf.name)
class GH:
    def __init__(self, pr=None, err=False): self.pr, self.err = pr, err
    def get(self, path):
        if self.err: raise RuntimeError("404")
        return self.pr
pr = lambda o: {"head": {"repo": {"owner": {"login": o}}}}
chk("head owned by the requester -> ok", pw.head_owner_ok(GH(pr("shabbir642")), "o", "r", 1, "shabbir642")[0])
chk("head owner compare ignores case", pw.head_owner_ok(GH(pr("Shabbir642")), "o", "r", 1, "shabbir642")[0])
chk("head owned by someone else -> refused", not pw.head_owner_ok(GH(pr("other")), "o", "r", 1, "shabbir642")[0])
chk("head repo deleted -> refused", not pw.head_owner_ok(GH({"head": {"repo": None}}), "o", "r", 1, "shabbir642")[0])
chk("PR unreadable -> refused", not pw.head_owner_ok(GH(err=True), "o", "r", 1, "shabbir642")[0])

# handle_pr must stop before evaluating when the head check fails
pw = load_prwatch(PRBOARD_SLACK_USER=ME_SLACK, PRBOARD_CONFIG=cfgf.name)
evaluated = []
pw.pb = type("P", (), {
    "GitHub": staticmethod(lambda *a, **k: type("G", (), {
        "login": lambda s: "me", "get": lambda s, p: pr("someone-else")})()),
    "wait_until_actionable": staticmethod(lambda *a, **k: evaluated.append(1) or {}),
})()
pw._expected_head[("o", "r", 5)] = "shabbir642"
pw.handle_pr("o", "r", 5, None)
chk("wrong head owner never reaches evaluation", not evaluated)

os.unlink(cfgf.name)
ok = sum(res)
print(f"\n{ok}/{len(res)} passed")
sys.exit(0 if ok == len(res) else 1)

"""Muse as a model provider (owner 26/11/2026): a card on the Models page, connected by pasting a Muse account's
cookie, usable as a fallback and as the background model, through Muse Gateway (server/muse.py).

Run:
    python tests/python/test_muse_provider.py      (no network: a fake gateway on 127.0.0.1)

Locks:
1. Wiring: every table a provider must be in (PROVIDER_DEFS, config defaults, the encrypted-secret list, the chat,
   bot and tool-less paths, background work, agents, Telegram, the dashboard's lists, logo, both dictionaries).
2. Tools through text: the gateway gets no `tools` field and always a last message from the user; earlier calls and
   results come back as plain text; a <tool_calls> block (or fenced JSON) naming a real tool becomes an OpenAI call;
   a JSON sample in an ordinary answer, or a call to a tool that was not offered, never does.
3. The shared tool loop runs Muse end to end: Muse asks for a tool in text, Javis runs it, Muse answers.
4. The Models page routes: connect with a cookie puts Muse in the usage order, removing the last account or
   Disconnect takes it out, the gateway address must be a plain address, and neither the admin key nor a cookie ever
   comes back in /settings.
"""
import asyncio
import inspect
import json
import os
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path

os.environ.setdefault("JAVIS_STATE_DIR", tempfile.mkdtemp(prefix="javis-muse-test-"))
os.environ["JAVIS_API_STREAM_TOOLS"] = "0"
for _k in ("MUSE_GATEWAY_URL", "MUSE_ADMIN_KEY"):
    os.environ.pop(_k, None)
_GW_DIR = tempfile.mkdtemp(prefix="muse-gw-")
os.environ["MUSE_GATEWAY_CONFIG"] = os.path.join(_GW_DIR, "config.json")

import aux_engine  # noqa: E402
import config as cfgmod  # noqa: E402
import engine  # noqa: E402
import main  # noqa: E402
import muse  # noqa: E402

fails = []


def check(name: str, condition: bool, more="") -> None:
    print(("PASS: " if condition else "FAIL: ") + name + (f"  [{more}]" if more and not condition else ""))
    if not condition:
        fails.append(name)


# 2026-12-14: the Models page moved from console.js to console-models.js and the Apps page to console-apps.js (lazy groups "models" and "apps").
CONSOLE_JS = "\n".join((ROOT / "dashboard" / f).read_text(encoding="utf-8") for f in ("console.js", "console-models.js", "console-apps.js"))
LOGOS_JS = (ROOT / "dashboard" / "provider-logos.js").read_text(encoding="utf-8")
VI = json.loads((ROOT / "dashboard" / "i18n" / "vi.json").read_text(encoding="utf-8"))
EN = json.loads((ROOT / "dashboard" / "i18n" / "en.json").read_text(encoding="utf-8"))

# ─────────── 1. Wiring ───────────
_defs = {p["id"]: p for p in main.PROVIDER_DEFS}
_d = _defs.get("muse") or {}
check("in PROVIDER_DEFS as an API card", _d.get("kind") == "api" and _d.get("label") == "Muse")
check("one model, the gateway's", _d.get("default_models") == [muse.MODEL])
check("one gateway, not a list of keys", "muse" in main._ROUTING_SINGLE_KEY)
_dm = cfgmod._DEFAULT["model"]
check("config has the card's fields", all(k in _dm for k in ("muse_on", "muse_base", "muse_key")) and _dm["muse_on"] is False)
check("config has a muse catalog", _dm["catalog"].get("muse") == [muse.MODEL])
check("admin key is in the ENCRYPTED list", "model.muse_key" in cfgmod._SECRET_PATHS)
check("admin key is masked through PROVIDER_DEFS", "muse_key" in main._PROVIDER_KEY_FIELDS)
check("agents can run on Muse", "muse" in main.AGENT_PROVIDERS)
check("hub tools are loaded for Muse", "muse" in main._API_TOOL_PROVIDERS)
for _fn in (main._api_stream_mcp, main._bot_stream_co_tool):
    _src = inspect.getsource(_fn)
    _at = _src.find('if prov == "muse":\n')
    check(f"{_fn.__name__} has its own muse branch", _at >= 0 and "engine.muse_chat_with_mcp(" in _src[_at:_at + 200])
_gen = main._api_stream_goc("muse", "k", "m", [{"role": "user", "content": "x"}], "off")
check("tool-less path picks muse_stream", _gen.__qualname__.startswith("muse_stream"))
_cfg = {"model": {}}
main._set_main_model(_cfg, "muse", muse.MODEL)
check("_set_main_model writes engine muse", _cfg["model"]["engine"] == "muse")
check("_api_label", main._api_label("muse") == "Muse")
check("Telegram knows the card", main._tg_prov_label("muse") == "Muse"
      and main._tg_prov_ready("muse", {"muse_on": True}) and not main._tg_prov_ready("muse", {}))

check("background work: API provider with a key field", "muse" in aux_engine.API_PROVIDERS
      and aux_engine._KEY_FIELD.get("muse") == "muse_key")
_ok, _why = aux_engine.availability({"provider": "muse"}, {"model": {}})
check("background work before connecting says so", _ok is False and "Muse" in _why)
check("background work once connected", aux_engine.availability({"provider": "muse"}, {"model": {"muse_on": True}})[0])
check("background key: none until connected",
      aux_engine.api_key_for("muse", {"model": {}}) == "" and aux_engine.api_key_for("muse", {"model": {"muse_on": True}}))
check("route ready only when connected", not main._route_ready({}, "muse") and main._route_ready({"muse_on": True}, "muse"))
check("chat key: the admin key saved on the page", main._provider_key({"muse_on": True, "muse_key": "k1"}, _d) == "k1")
check("chat key: empty when not connected", main._provider_key({"muse_key": "k1"}, _d) == "")

check("dashboard: no 'no tools' banner for Muse", '"anthropic-compat", "muse"];' in CONSOLE_JS)
check("dashboard: the Muse card is drawn", 'if (p.id === "muse") return museCard(p, ord);' in CONSOLE_JS)
check("dashboard: Muse has no Effort chip", 'p.id === "muse" ? "" : effChip(' in CONSOLE_JS)
check("dashboard: the card's routes", all(r in CONSOLE_JS for r in ("/provider/muse/connect", "/provider/muse/account",
                                                                     "/provider/muse/gateway", "/provider/muse/status")))
check("logo: a real file, mapped", '"muse": "muse"' in LOGOS_JS and (ROOT / "dashboard" / "logos" / "muse.png").is_file())
_keys = [k for k in VI if k.startswith("models.muse_")] + ["models.tag_muse"]
check("every Muse string in both languages", len(_keys) > 15 and all(k in EN for k in _keys),
      [k for k in _keys if k not in EN])
_used = set(__import__("re").findall(r't\("(models\.muse_[a-z0-9_]+)"', CONSOLE_JS))
check("every Muse key the page uses exists", _used and _used <= set(VI), sorted(_used - set(VI)))

# ─────────── 2. Tools through text ───────────
TOOLS_OAI = [{"type": "function", "function": {"name": "javis_read_file", "description": "Read a file in the brain",
                                               "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}},
             {"type": "function", "function": {"name": "javis_connections", "description": "List connections",
                                               "parameters": {"type": "object", "properties": {}}}}]
NAMES = muse.tool_names(TOOLS_OAI)
p = muse.tools_prompt(TOOLS_OAI, "required")
check("prompt lists the tools and the block", "javis_read_file" in p and "<tool_calls>" in p and "MUST call" in p)
msgs = muse.gateway_messages([
    {"role": "system", "content": "You are Javis."},
    {"role": "user", "content": "Read a.md"},
    {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function",
                                                         "function": {"name": "javis_read_file",
                                                                      "arguments": "{\"path\": \"a.md\"}"}}]},
    {"role": "tool", "tool_call_id": "c1", "content": "hello"},
    {"role": "system", "content": "Note from Javis"},
], TOOLS_OAI, None)
check("tools prompt goes first", msgs[0]["role"] == "system" and "TOOLS" in msgs[0]["content"])
check("no tool role reaches the gateway", all(m["role"] in ("system", "user", "assistant") for m in msgs))
check("an earlier call is written as the block", any(m["role"] == "assistant" and "<tool_calls>" in m["content"]
                                                     and "a.md" in m["content"] for m in msgs))
check("a result is a user message naming the tool", any(m["role"] == "user" and
                                                        m["content"].startswith("[tool result: javis_read_file]")
                                                        for m in msgs))
check("the last message is the user's (trailing note folded in)", msgs[-1]["role"] == "user"
      and "Note from Javis" in msgs[-1]["content"])
check("a lone system message still ends with a user one", muse.gateway_messages([{"role": "system", "content": "x"}])[-1]["role"] == "user")

before, calls = muse.parse_tool_calls('Ok.\n<tool_calls>\n[{"name": "javis_read_file", "arguments": {"path": "b.md"}}]\n</tool_calls>', NAMES)
check("block parsed into a call", calls == [{"name": "javis_read_file", "arguments": {"path": "b.md"}}] and before == "Ok.")
_, calls = muse.parse_tool_calls('```json\n{"tool_calls": [{"name": "javis_connections", "arguments": "{}"}]}\n```', NAMES)
check("fenced JSON with a real tool is a call", calls == [{"name": "javis_connections", "arguments": {}}])
txt, calls = muse.parse_tool_calls('Here is a sample:\n```json\n{"name": "Ana", "age": 3}\n```', NAMES)
check("a JSON sample in an answer is not a call", calls == [] and "sample" in txt)
_, calls = muse.parse_tool_calls('<tool_calls>[{"name": "rm_rf", "arguments": {}}]</tool_calls>', NAMES)
check("a tool that was not offered is never called", calls == [])
txt, calls = muse.parse_tool_calls("<tool_calls>not json</tool_calls>", NAMES)
check("a broken block stays text", calls == [] and "not json" in txt)
r = muse.openai_reply({"choices": [{"message": {"content": '<tool_calls>[{"name": "javis_connections", "arguments": {}}]</tool_calls>'}}]}, NAMES)
m0 = r["choices"][0]
check("openai reply carries tool_calls", m0["finish_reason"] == "tool_calls"
      and m0["message"]["tool_calls"][0]["function"]["name"] == "javis_connections")
# #1945: Muse Wonder sometimes answers with a bare JSON call and no block or fence.
before, calls = muse.parse_tool_calls('I will read it.\n[{"name": "javis_read_file", "arguments": {"path": "c.md"}}]', NAMES)
check("a bare JSON list closing the reply is a call", calls == [{"name": "javis_read_file", "arguments": {"path": "c.md"}}]
      and before == "I will read it.", (before, calls))
_, calls = muse.parse_tool_calls('{"name": "javis_connections", "arguments": {}}', NAMES)
check("a bare JSON object is a call", calls == [{"name": "javis_connections", "arguments": {}}])
_, calls = muse.parse_tool_calls('{"function": {"name": "javis_read_file", "parameters": {"path": "d.md"}}}', NAMES)
check("function.parameters are the arguments", calls == [{"name": "javis_read_file", "arguments": {"path": "d.md"}}], calls)
txt, calls = muse.parse_tool_calls('Example: {"name": "javis_read_file", "arguments": {"path": "x"}} is how a call looks.', NAMES)
check("bare JSON in the middle of an answer is not a call", calls == [] and "Example" in txt)
txt, calls = muse.parse_tool_calls('Result: {"name": "Ana", "age": 3}', NAMES)
check("a bare JSON sample with no offered tool is not a call", calls == [] and "Ana" in txt)
_, calls = muse.parse_tool_calls('[{"name": "rm_rf", "arguments": {}}]', NAMES)
check("a bare call to a tool not offered is never made", calls == [])
check("model_name keeps the requested model", muse.model_name("muse-wonder-1.0") == "muse-wonder-1.0")
check("model_name falls back to the default", muse.model_name("") == muse.MODEL and muse.model_name(None) == muse.MODEL
      and muse.model_name("bad model\n") == muse.MODEL)
check("the reply names the requested model", muse.openai_reply({"choices": [{"message": {"content": "hi"}}]}, NAMES,
                                                                 "muse-wonder-1.0")["model"] == "muse-wonder-1.0")
check("the reply keeps the model the gateway names", muse.openai_reply(
    {"model": "muse-x", "choices": [{"message": {"content": "hi"}}]}, NAMES, "muse-wonder-1.0")["model"] == "muse-x")
check("cookie check", muse.valid_cookie("datr=a; hatch_sess=XYZ") and muse.valid_cookie("wss://hatch.x/v1")
      and not muse.valid_cookie("hello"))
for bad in ("127.0.0.1:8080", "http://u:p@127.0.0.1:8080", "http://127.0.0.1:8080/admin", "javascript:x"):
    try:
        muse.clean_base(bad)
        check(f"address refused: {bad}", False)
    except muse.GatewayError:
        check(f"address refused: {bad}", True)
check("address with /v1 is trimmed", muse.clean_base("http://muse:8080/v1/") == "http://muse:8080")

# ─────────── fake gateway ───────────
KEY = "test-admin-key"
STATE = {"accounts": [], "n": 0, "chat": []}


class _Gw(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, code, obj):
        raw = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _auth(self):
        if self.headers.get("Authorization") != "Bearer " + KEY:
            self._json(401, {"error": {"message": "bad key"}})
            return False
        return True

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        if self.path.startswith("/files/"):
            name = self.path.split("?", 1)[0].rsplit("/", 1)[-1]
            blob, ctype = STATE.get("files", {}).get(name, (None, ""))
            if blob is None:
                return self._json(404, {"error": {"message": "missing file"}})
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(blob)))
            self.end_headers()
            self.wfile.write(blob)
            return
        if not self._auth():
            return
        if self.path == "/api/admin/accounts":
            return self._json(200, {"data": [{k: v for k, v in a.items() if k != "credential"}
                                              for a in STATE["accounts"]]})
        if self.path == "/v1/models":
            return self._json(200, {"object": "list", "data": [{"id": "muse-wonder-1.0"}, {"id": "muse-1"},
                                                               {"id": "bad id\n"}]})
        if self.path == "/v1/jobs/job_vid1":
            STATE["polls"] = STATE.get("polls", 0) + 1
            if STATE["polls"] < 2:
                return self._json(200, {"id": "job_vid1", "status": "running"})
            return self._json(200, {"id": "job_vid1", "status": "succeeded",
                                    "output": {"mime_type": "video/mp4",
                                               "url": f"http://127.0.0.1:{self.server.server_address[1]}/files/jump.mp4?sig=9"}})
        self._json(404, {"error": {"message": "nope"}})

    def do_POST(self):
        if not self._auth():
            return
        b = self._body()
        if self.path == "/api/admin/accounts":
            STATE["n"] += 1
            ok = "BAD" not in b["credential"]
            a = {"id": f"acc{STATE['n']}", "name": b["name"], "enabled": True, "credential": b["credential"],
                 "created_at": f"2026-11-26T00:00:{STATE['n']:02d}Z", "live": {"connected": ok},
                 "last_error": "" if ok else "session expired"}
            STATE["accounts"].append(a)
            return self._json(200, {"account": {"id": a["id"]}, "test": {"ok": ok, "error": a["last_error"]}})
        if self.path.endswith("/test"):
            return self._json(200, {"ok": True})
        if self.path == "/v1/videos/generations":
            STATE["video_reqs"] = STATE.get("video_reqs", []) + [b]
            return self._json(200, {"id": "job_vid1", "status": "queued"})
        if self.path == "/v1/images/generations":
            STATE["image_reqs"] = STATE.get("image_reqs", []) + [b]
            return self._json(200, {"id": "job_img1", "status": "succeeded",
                                    "output": {"mime_type": "image/webp",
                                               "url": f"http://127.0.0.1:{self.server.server_address[1]}/files/cat.webp?sig=8"}})
        if self.path == "/v1/chat/completions":
            STATE["chat"].append(b)
            if STATE.get("v2"):
                code, obj = STATE["v2"](b)
                return self._json(code, obj)
            custom = STATE.get("media_reply")
            if custom:
                if b.get("stream"):
                    chunks = []
                    if custom.get("content"):
                        chunks.append({"id": "s1", "choices": [{"index": 0, "delta": {"content": custom["content"]}}]})
                    if custom.get("attachments"):
                        chunks.append({"id": "s1", "choices": [{"index": 0, "delta": {"attachments": custom["attachments"]},
                                                                "finish_reason": "stop"}]})
                    raw = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks).encode() + b"data: [DONE]\n\n"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                return self._json(200, {"id": "m1", "choices": [{"index": 0, "message": {
                    "role": "assistant", "content": custom.get("content", ""),
                    "attachments": custom.get("attachments", [])}, "finish_reason": "stop"}]})
            seen_result = any("[tool result: javis_read_file]" in str(m.get("content")) for m in b["messages"])
            text = ("The file says: hello from the brain" if seen_result else
                    'Let me read it.\n<tool_calls>\n[{"name": "javis_read_file", "arguments": {"path": "notes/a.md"}}]\n</tool_calls>')
            return self._json(200, {"id": "x", "choices": [{"message": {"role": "assistant", "content": text},
                                                             "finish_reason": "stop"}]})
        self._json(404, {"error": {"message": "nope"}})

    def do_PATCH(self):
        if not self._auth():
            return
        a = next((x for x in STATE["accounts"] if x["id"] == self.path.rsplit("/", 1)[1]), None)
        if not a:
            return self._json(404, {"error": {"message": "no account"}})
        b = self._body()
        a.update({k: v for k, v in b.items() if k in ("enabled", "credential")})
        self._json(200, {"ok": True})

    def do_DELETE(self):
        if not self._auth():
            return
        STATE["accounts"] = [x for x in STATE["accounts"] if x["id"] != self.path.rsplit("/", 1)[1]]
        self._json(200, {"ok": True})


_srv = ThreadingHTTPServer(("127.0.0.1", 0), _Gw)
threading.Thread(target=_srv.serve_forever, daemon=True).start()
GW = f"http://127.0.0.1:{_srv.server_address[1]}"
with open(os.environ["MUSE_GATEWAY_CONFIG"], "w", encoding="utf-8") as f:
    json.dump({"admin_key": KEY}, f)
os.environ["MUSE_GATEWAY_URL"] = GW

# ─────────── 3. The shared tool loop on Muse ───────────
TOOLS = [{"fn": "javis_read_file", "server": "javis", "name": "javis_read_file", "description": "Read a file",
          "schema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}]
CALLED = []


async def _read(args):
    CALLED.append(args)
    return "hello from the brain"


async def _collect(gen):
    return [ev async for ev in gen]


cfgmod.write_settings({**cfgmod.read_settings(), "model": {**(cfgmod.read_settings().get("model") or {}), "muse_on": True}})
evs = asyncio.run(_collect(engine.muse_chat_with_mcp(KEY, "", [{"role": "user", "content": "What is in notes/a.md?"}],
                                                     "off", TOOLS, {"javis_read_file": {"call": _read}})))
final = "".join(e.get("content", "") for e in evs if e.get("type") == "text")
check("Muse called the tool in text and Javis ran it", CALLED == [{"path": "notes/a.md"}], CALLED)
check("the turn shows the tool call", any(e.get("type") == "tool_call" and "javis_read_file" in str(e.get("name"))
                                          for e in evs), evs[:4])
check("Muse's final answer comes through", "hello from the brain" in final, final)
check("the gateway never got a tools field", STATE["chat"] and all("tools" not in b and "tool_choice" not in b
                                                                   for b in STATE["chat"]))
check("every gateway request ends with a user message", all(b["messages"][-1]["role"] == "user" for b in STATE["chat"]))
check("the second round carries the tool result", len(STATE["chat"]) >= 2
      and "[tool result: javis_read_file]" in json.dumps(STATE["chat"][1]["messages"], ensure_ascii=False))
check("no model given: the default, unstreamed rounds", all(b["model"] == muse.MODEL and b["stream"] is False for b in STATE["chat"]))

# #1945: an agent on another Muse model must reach the gateway with that model, in every round and in the meta.
STATE["chat"].clear()
CALLED.clear()
evs = asyncio.run(_collect(engine.muse_chat_with_mcp(KEY, "muse-wonder-1.0",
                                                     [{"role": "user", "content": "What is in notes/a.md?"}],
                                                     "off", TOOLS, {"javis_read_file": {"call": _read}})))
check("the agent's model goes to the gateway in every round", len(STATE["chat"]) >= 2
      and all(b["model"] == "muse-wonder-1.0" for b in STATE["chat"]), [b["model"] for b in STATE["chat"]])
check("the turn reports the agent's model", any(e.get("type") == "meta" and e.get("model") == "muse-wonder-1.0"
                                                for e in evs))
check("the tool still runs on that model", CALLED == [{"path": "notes/a.md"}], CALLED)
check("model list: what the gateway serves, default first", muse.models({"muse_on": True}) == ["muse-1", "muse-wonder-1.0"])
check("model list: the default when the gateway is unreachable",
      muse.models({"muse_on": True, "muse_base": "http://127.0.0.1:1"}) == [muse.MODEL])

# ─────────── 4. Models page routes ───────────
from fastapi.testclient import TestClient  # noqa: E402

c = TestClient(main.app, base_url="http://127.0.0.1:8080")
m = cfgmod.read_settings()
m["model"]["muse_on"] = False
cfgmod.write_settings(m)
r = c.post("/provider/muse/connect", json={"label": "Gmail", "cookie": "hello"}).json()
check("a text without hatch_sess is refused", r.get("ok") is False and "hatch_sess" in r.get("error", ""), r)
r = c.post("/provider/muse/connect", json={"label": "Gmail", "cookie": "datr=a; hatch_sess=SECRET_ONE"}).json()
check("connect with a cookie", r == {"ok": True, "error": ""}, r)
mm = cfgmod.read_settings()["model"]
check("the card is connected", mm.get("muse_on") is True)
view = next(p for p in main._providers_view(cfgmod.read_settings()) if p["id"] == "muse")
check("the card reports connected", view["configured"] is True)
check("Muse joins the usage order", "muse" in main._routing_order(mm, main._routing_connected_ids(cfgmod.read_settings())))
r = c.post("/provider/muse/account", json={"op": "add", "label": "Work", "cookie": "hatch_sess=BAD_TWO"}).json()
check("a dead cookie is added with a warning", r.get("ok") is True and "warn" in r, r)
st = c.get("/provider/muse/status").json()
check("status lists both accounts, nothing secret", [a["label"] for a in st["accounts"]] == ["Gmail", "Work"]
      and "SECRET_ONE" not in json.dumps(st) and KEY not in json.dumps(st), st)
r = c.post("/provider/muse/account", json={"op": "off", "id": "acc1"}).json()
check("switch an account off", r.get("ok") and STATE["accounts"][0]["enabled"] is False)
r = c.post("/provider/muse/account", json={"op": "cookie", "id": "acc2", "cookie": "hatch_sess=FRESH"}).json()
check("a fresh cookie for an account", r.get("ok") and STATE["accounts"][1]["credential"] == "hatch_sess=FRESH")
r = c.post("/provider/muse/gateway", json={"base": "http://u:p@evil:1", "key": "x"}).json()
check("a gateway address with a password is refused", r.get("ok") is False)
r = c.post("/provider/muse/gateway", json={"base": GW, "key": KEY}).json()
check("save the gateway address and key", r.get("ok") is True and r.get("key_from") == "page", r)
saved = cfgmod.read_settings()["model"]
check("the key is saved, the address too", saved.get("muse_key") == KEY and saved.get("muse_base") == GW)
s_txt = json.dumps(c.get("/settings").json(), ensure_ascii=False)
check("/settings never returns the admin key or a cookie", KEY not in s_txt and "SECRET_ONE" not in s_txt)
raw = (cfgmod.STATE_DIR / "settings.json").read_text(encoding="utf-8") if (cfgmod.STATE_DIR / "settings.json").is_file() else ""
check("the key is encrypted on disk", raw and KEY not in raw)
# Typed model names (#1945 follow-up): the gateway may serve a model it does not list, so the card takes names too.
check("parse_models: comma or line separated, deduplicated, junk rejected",
      muse.parse_models("muse-wonder-2, muse-1\nmuse-1,, bad name!") == (["muse-wonder-2", "muse-1"], ["bad name!"]))
check("parse_models: at most MAX_TYPED_MODELS",
      len(muse.parse_models([f"m{i}" for i in range(30)])[0]) == muse.MAX_TYPED_MODELS)
check("parse_models: names over the cap are refused out loud, not dropped",
      len(muse.parse_models([f"m{i}" for i in range(30)])[1]) == 30 - muse.MAX_TYPED_MODELS)
r = c.post("/provider/muse/gateway", json={"base": GW, "models": "muse-wonder-2, bad name!"}).json()
check("a junk model name is refused with its name", r.get("ok") is False and "bad name!" in r.get("error", ""), r)
check("and nothing is saved", not cfgmod.read_settings()["model"].get("muse_models"))
r = c.post("/provider/muse/gateway", json={"base": GW, "models": "muse-wonder-2, muse-1"}).json()
saved = cfgmod.read_settings()["model"]
check("typed model names are saved", r.get("ok") is True and saved.get("muse_models") == ["muse-wonder-2", "muse-1"],
      saved.get("muse_models"))
check("the key stays when only the model names change", saved.get("muse_key") == KEY)
check("model list: gateway models first, then typed names, no duplicates",
      muse.models(saved) == ["muse-1", "muse-wonder-1.0", "muse-wonder-2"], muse.models(saved))
check("model list: typed names stay when the gateway cannot be read",
      muse.models({**saved, "muse_base": "http://127.0.0.1:1"}) == ["muse-1", "muse-wonder-2"])
pm = c.get("/provider/models?provider=muse&refresh=1").json()
check("the picker gets the typed name", "muse-wonder-2" in (pm.get("models") or []), pm)
view = next(p for p in main._providers_view(cfgmod.read_settings()) if p["id"] == "muse")
check("the card shows the typed names in its box", view.get("muse_models") == ["muse-wonder-2", "muse-1"],
      view.get("muse_models"))
check("a typed name reaches the gateway as is", muse.model_name("muse-wonder-2") == "muse-wonder-2")
c.post("/provider/muse/gateway", json={"base": GW, "models": ""})
check("an empty box clears the typed names", cfgmod.read_settings()["model"].get("muse_models") == [])

r = c.post("/provider/muse/gateway", json={"base": "http://127.0.0.1:1"}).json()
check("a new address drops the old key (it never follows a new host)", cfgmod.read_settings()["model"].get("muse_key") == "")
c.post("/provider/muse/gateway", json={"base": GW, "key": KEY})

c.post("/settings", data={"section": "model", "data": json.dumps({"clear_key": "muse"})})
after = cfgmod.read_settings()["model"]
check("Disconnect: the card leaves", after.get("muse_on") is False
      and "muse" not in main._routing_order(after, main._routing_connected_ids(cfgmod.read_settings())))
check("Disconnect keeps the gateway's address and key", after.get("muse_base") == GW and after.get("muse_key") == KEY)
r = c.post("/provider/muse/connect", json={}).json()
check("connect again without a cookie uses the gateway's accounts", r.get("ok") is True
      and cfgmod.read_settings()["model"].get("muse_on") is True, r)
for a in list(STATE["accounts"]):
    c.post("/provider/muse/account", json={"op": "remove", "id": a["id"]})
check("removing the last account disconnects the card", cfgmod.read_settings()["model"].get("muse_on") is False)
r = c.post("/provider/muse/connect", json={}).json()
check("connect without a cookie and no account asks for one", r.get("ok") is False and r.get("error"), r)

# ─────────── 5. Media attachments (image & video) and chat parity ───────────
import resonance_grants  # noqa: E402
import turn_context  # noqa: E402
import usage_index  # noqa: E402
import vision_input  # noqa: E402

check("Muse accepts vision image_url input", vision_input.supported("muse"))
check("Muse has Resonance API turn capabilities",
      resonance_grants.engine_caps("muse") == {"turn_key": True, "submit_tool": True, "observed_write": False})
check("Muse is mapped in usage_index events", "muse" in usage_index._EVENT_MUSE)

FAKE_WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 \x18\x00\x00\x000123456789abcdef01234567"
FAKE_MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom01234567"
STATE["files"] = {
    "cat.webp": (FAKE_WEBP, "image/webp"),
    "jump.mp4": (FAKE_MP4, "video/mp4"),
    "evil.webp": (b"<script>alert(1)</script>", "image/webp"),
}
check("sniff_media identifies webp and mp4, rejects html",
      muse.sniff_media(FAKE_WEBP) == ("image", "webp")
      and muse.sniff_media(FAKE_MP4) == ("video", "mp4")
      and muse.sniff_media(b"<html></html>") == ("", ""))

media_brain = tempfile.mkdtemp(prefix="javis-muse-brain-")
tok = turn_context.bind({"kenh": "dashboard", "la_chu": True, "brain": media_brain})
try:
    # 5a. Non-stream tool loop (muse_chat_with_mcp -> ToolTextTransport) with both image and video attachments.
    STATE["media_reply"] = {
        "content": "Here is your cat and clip.",
        "attachments": [
            {"type": "image", "mime_type": "image/webp", "url": f"{GW}/files/cat.webp?sig=1"},
            {"type": "video", "mime_type": "video/mp4", "url": f"{GW}/files/jump.mp4?sig=2"},
            {"type": "image", "mime_type": "image/webp", "url": f"{GW}/files/evil.webp?sig=3"},
            {"type": "image", "mime_type": "image/webp", "url": "http://127.0.0.1:9/files/cat.webp?sig=4"},
            {"type": "image", "mime_type": "image/webp", "url": f"{GW}/api/admin/accounts"},
        ],
    }
    evs = asyncio.run(_collect(engine.muse_chat_with_mcp(
        KEY, "", [{"role": "user", "content": "Draw a cat and make a video"}], "off", TOOLS,
        {"javis_read_file": {"call": _read}})))
    ans = "".join(e.get("content", "") for e in evs if e.get("type") == "text")
    muse_dir = os.path.join(media_brain, "attachments", "muse")
    saved_files = sorted(os.listdir(muse_dir)) if os.path.isdir(muse_dir) else []
    check("ToolTextTransport saves valid webp and mp4 into attachments/muse",
          len(saved_files) == 2 and any(f.endswith(".webp") for f in saved_files)
          and any(f.endswith(".mp4") for f in saved_files), saved_files)
    check("reply embeds image with ![]() and video with []()",
          "![Muse](attachments/muse/" in ans and ".webp)" in ans
          and "](attachments/muse/" in ans and ".mp4)" in ans, ans)

    # 5b. Stream tool-less path (muse_stream -> _openai_compat_stream) with video only and empty text.
    STATE["media_reply"] = {
        "content": "",
        "attachments": [{"type": "video", "mime_type": "video/mp4", "url": f"{GW}/files/jump.mp4?sig=5"}],
    }
    evs_s = asyncio.run(_collect(engine.muse_stream(KEY, "", [{"role": "user", "content": "Make a clip"}])))
    ans_s = "".join(e.get("content", "") for e in evs_s if e.get("type") == "text")
    errs_s = [e for e in evs_s if e.get("type") == "error"]
    check("muse_stream yields video attachment even when text content is empty",
          not errs_s and ".mp4)" in ans_s, (ans_s, errs_s))

    # 5c. OpenAI-Compatible streaming tool loop (_vong_stream) pointing at Muse Gateway.
    m_compat = cfgmod.read_settings()
    m_compat["model"]["openai_compat_base"] = GW + "/v1"
    cfgmod.write_settings(m_compat)
    os.environ["JAVIS_API_STREAM_TOOLS"] = "1"
    STATE["media_reply"] = {
        "content": "Rendered.",
        "attachments": [{"type": "image", "mime_type": "image/webp", "url": f"{GW}/files/cat.webp?sig=6"}],
    }
    evs_c = asyncio.run(_collect(engine.openai_compat_chat_with_mcp(
        KEY, "muse-1", [{"role": "user", "content": "Draw"}], "off", TOOLS,
        {"javis_read_file": {"call": _read}})))
    os.environ["JAVIS_API_STREAM_TOOLS"] = "0"
    deltas_c = "".join(e.get("content", "") for e in evs_c if e.get("type") == "delta")
    text_ev = next((e for e in evs_c if e.get("type") == "text"), {})
    check("openai-compat streaming loop embeds attachment in delta and marks final text streamed",
          "![Muse](attachments/muse/" in deltas_c and text_ev.get("streamed") is True
          and text_ev.get("content") == deltas_c, (deltas_c, text_ev))
finally:
    STATE.pop("media_reply", None)
    turn_context.reset(tok)

# 5d. Non-owner read-only turn must not save files into the brain.
ro_brain = tempfile.mkdtemp(prefix="javis-muse-ro-")
tok_ro = turn_context.bind({"kenh": "dashboard", "la_chu": False, "user_id": "u1",
                            "brain": ro_brain, "brain_name": "ReadOnlyBrain"})
try:
    got_ro = asyncio.run(muse.save_attachments(
        [{"type": "image", "url": f"{GW}/files/cat.webp?sig=7"}], f"{GW}/v1/chat/completions"))
    check("read-only member turn refuses writing attachments",
          got_ro == [] and not os.path.exists(os.path.join(ro_brain, "attachments")), got_ro)
finally:
    turn_context.reset(tok_ro)

# 5e. Dedicated generation endpoints (/v1/images/generations, /v1/videos/generations + /v1/jobs/{id}) and muse-media plugin.
import importlib.util  # noqa: E402
import types  # noqa: E402

gen_brain = tempfile.mkdtemp(prefix="javis-muse-gen-")
res_vid = asyncio.run(muse.generate_media(
    "video", "a cat jumping", aspect_ratio="landscape", duration=5, vault_root=gen_brain,
    mcfg={"muse_base": GW, "muse_key": KEY}, poll_interval_s=0.05))
check("generate_media polls /v1/jobs and saves MP4 into attachments/muse",
      res_vid.get("ok") is True and res_vid.get("rel_path", "").endswith(".mp4")
      and os.path.isfile(res_vid.get("abs_path", "")) and STATE.get("polls", 0) >= 2, res_vid)
check("generate_media maps landscape alias to 16:9 and forwards duration",
      STATE["video_reqs"][-1]["aspect_ratio"] == "16:9" and STATE["video_reqs"][-1]["duration"] == 5,
      STATE.get("video_reqs"))

spec_mm = importlib.util.spec_from_file_location("muse_media_plugin", ROOT / "system" / "plugins" / "muse-media" / "plugin.py")
mod_mm = importlib.util.module_from_spec(spec_mm)
spec_mm.loader.exec_module(mod_mm)
mm_tools = {}
mod_mm.register(types.SimpleNamespace(register_tool=lambda **kw: mm_tools.setdefault(kw["name"], kw)))
check("muse-media plugin registers muse_generate_image and muse_generate_video",
      sorted(mm_tools) == ["muse_generate_image", "muse_generate_video"]
      and all(t["min_mode"] == "safe" for t in mm_tools.values()))
out_img = asyncio.run(mm_tools["muse_generate_image"]["handler"](
    {"prompt": "orange cat", "aspect_ratio": "1:1"}, types.SimpleNamespace(vault_root=gen_brain)))
check("muse_generate_image tool returns saved markdown embed",
      "![Muse](attachments/muse/" in out_img and ".webp)" in out_img, out_img)
out_outside = asyncio.run(muse.generate_media(
    "image", "cat", reference_image="../outside.png", vault_root=gen_brain,
    mcfg={"muse_base": GW, "muse_key": KEY}))
check("reference_image outside the brain is refused", out_outside.get("ok") is False, out_outside)

# ─────────── 6. Spec v2 (18/12/2026): one Muse chat per Javis session, files both ways, buttons ───────────
import base64  # noqa: E402
import hashlib  # noqa: E402

os.environ["MUSE_SESSIONS_FILE"] = os.path.join(tempfile.mkdtemp(prefix="muse-sess-"), "muse_sessions.json")
V2 = {"convs": {}, "n": 0, "reply": None}


def _v2(b):
    """A gateway that keeps conversations like muse-gateway 0.1.0-javis2: 404 for one it does not know."""
    cid = b.get("conversation_id") or ""
    if cid and cid not in V2["convs"]:
        return 404, {"error": {"message": "không có cuộc hội thoại " + cid}}
    if not cid and b.get("store") is not False:
        V2["n"] += 1
        cid = f"conv{V2['n']}"
        V2["convs"][cid] = []
    if cid:
        V2["convs"][cid].append(b)
    msg = {"role": "assistant", "content": "ok", "attachments": [], "widgets": []}
    if callable(V2["reply"]):
        msg.update(V2["reply"](b))
    return 200, {"id": "v2", "choices": [{"index": 0, "message": msg, "finish_reason": "stop"}],
                 "conversation_id": cid if b.get("store") is not False else "", "session_id": "muse-" + cid}


STATE["v2"] = _v2
v2_brain = tempfile.mkdtemp(prefix="javis-muse-v2-")
tok_v2 = turn_context.bind({"kenh": "dashboard", "la_chu": True, "brain": v2_brain, "session_id": "sess-A"})
try:
    # 6a. First turn opens a stored conversation, the next turn continues it with only the new message.
    STATE["chat"].clear()
    h1 = [{"role": "system", "content": "You are Javis."}, {"role": "user", "content": "Xin chào"}]
    asyncio.run(_collect(engine.muse_stream(KEY, "", h1)))
    first = STATE["chat"][-1]
    check("v2: first turn of a session has no conversation_id and is stored",
          "conversation_id" not in first and first.get("store") is not False and len(first["messages"]) >= 2, first)
    rec = muse.get_session("sess-A|" + muse.MODEL)
    check("v2: the session remembers its Muse conversation", rec.get("conversation_id") == "conv1"
          and rec.get("muse_session_id") == "muse-conv1", rec)
    h2 = h1 + [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "Kể tiếp đi"}]
    asyncio.run(_collect(engine.muse_stream(KEY, "", h2)))
    second = STATE["chat"][-1]
    check("v2: the next turn goes to the same conversation with only the new message",
          second.get("conversation_id") == "conv1" and len(second["messages"]) == 1
          and second["messages"][0] == {"role": "user", "content": "Kể tiếp đi"}, second)
    check("v2: no new Muse chat was opened", V2["n"] == 1 and len(V2["convs"]["conv1"]) == 2, V2["n"])
    check("v2: every round carries a client_message_id, a new one per round",
          first.get("client_message_id") and second.get("client_message_id")
          and first["client_message_id"] != second["client_message_id"])
    p1 = muse.build_payload({"messages": h2 + [{"role": "assistant", "content": "ok"},
                                               {"role": "user", "content": "x"}]}, 60, "sess-A|" + muse.MODEL)[0]
    p2 = muse.build_payload({"messages": h2 + [{"role": "assistant", "content": "ok"},
                                               {"role": "user", "content": "x"}]}, 60, "sess-A|" + muse.MODEL)[0]
    check("v2: the same round retried keeps its client_message_id", p1["client_message_id"] == p2["client_message_id"])

    # 6b. Another Javis session gets its own Muse chat.
    tok_b = turn_context.bind({"kenh": "dashboard", "la_chu": True, "brain": v2_brain, "session_id": "sess-B"})
    try:
        asyncio.run(_collect(engine.muse_stream(KEY, "", [{"role": "user", "content": "Phiên khác"}])))
    finally:
        turn_context.reset(tok_b)
    check("v2: another session opens its own conversation", V2["n"] == 2
          and muse.get_session("sess-B|" + muse.MODEL).get("conversation_id") == "conv2")

    # 6c. The gateway lost the conversation: one retry with the full history into a new one.
    V2["convs"].pop("conv1")
    STATE["chat"].clear()
    h3 = h2 + [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "Còn nữa không?"}]
    evs3 = asyncio.run(_collect(engine.muse_stream(KEY, "", h3)))
    check("v2: a lost conversation is reopened with the full history, no error",
          len(STATE["chat"]) == 2 and STATE["chat"][0].get("conversation_id") == "conv1"
          and "conversation_id" not in STATE["chat"][1] and len(STATE["chat"][1]["messages"]) > 1
          and not [e for e in evs3 if e.get("type") == "error"]
          and muse.get_session("sess-A|" + muse.MODEL).get("conversation_id") == "conv3", STATE["chat"])

    # 6d. Tool rounds of one turn stay in the session's chat; round 2 sends only the tool result.
    tok_t = turn_context.bind({"kenh": "dashboard", "la_chu": True, "brain": v2_brain, "session_id": "sess-T"})
    V2["reply"] = lambda b: {"content": (
        "The file says: hello from the brain" if "[tool result: javis_read_file]" in json.dumps(b["messages"], ensure_ascii=False)
        else '<tool_calls>[{"name": "javis_read_file", "arguments": {"path": "notes/a.md"}}]</tool_calls>')}
    STATE["chat"].clear()
    CALLED.clear()
    try:
        evs_t = asyncio.run(_collect(engine.muse_chat_with_mcp(
            KEY, "", [{"role": "user", "content": "What is in notes/a.md?"}], "off", TOOLS,
            {"javis_read_file": {"call": _read}})))
    finally:
        turn_context.reset(tok_t)
        V2["reply"] = None
    fin_t = "".join(e.get("content", "") for e in evs_t if e.get("type") == "text")
    check("v2: the tool loop still works inside a session", CALLED == [{"path": "notes/a.md"}]
          and "hello from the brain" in fin_t, (CALLED, fin_t))
    check("v2: round 2 continues the same chat with only the tool result",
          len(STATE["chat"]) == 2 and "conversation_id" not in STATE["chat"][0]
          and bool(STATE["chat"][1].get("conversation_id")) and len(STATE["chat"][1]["messages"]) == 1
          and str(STATE["chat"][1]["messages"][0]["content"]).startswith("[tool result: javis_read_file]"),
          STATE["chat"][1:] if len(STATE["chat"]) > 1 else STATE["chat"])

    # 6e. An attached file goes to Muse as bytes, never as a path on this machine.
    md_bytes = "# Ghi chú\nNội dung thật của file.\n".encode("utf-8")
    att_path = os.path.join(v2_brain, "attachments", "ghi-chu.md")
    os.makedirs(os.path.dirname(att_path), exist_ok=True)
    with open(att_path, "wb") as f:
        f.write(md_bytes)
    outside = os.path.join(tempfile.mkdtemp(prefix="muse-outside-"), "secret.txt")
    with open(outside, "w", encoding="utf-8") as f:
        f.write("secret")
    ask = (f"[File đính kèm để ĐỌC (đường dẫn):\n- {att_path}\n- {outside}\n"
           f"Mặc định: chỉ đọc file rồi trả lời, KHÔNG tự lưu đi đâu.]\n\nTóm tắt file này")
    STATE["chat"].clear()
    asyncio.run(_collect(engine.muse_stream(KEY, "", [{"role": "user", "content": ask}])))
    sent = STATE["chat"][-1]["messages"][-1]["content"]
    fparts = [p_ for p_ in sent if isinstance(p_, dict) and p_.get("type") == "file"] if isinstance(sent, list) else []
    sent_text = "".join(p_.get("text", "") for p_ in sent if isinstance(p_, dict) and p_.get("type") == "text") \
        if isinstance(sent, list) else str(sent)
    check("v2: the attached .md goes as a file part with its real bytes",
          len(fparts) == 1 and fparts[0]["file"]["filename"] == "ghi-chu.md"
          and base64.b64decode(fparts[0]["file"]["file_data"].split(",", 1)[1]) == md_bytes, sent)
    check("v2: no local path reaches Muse, the user's words stay", v2_brain not in json.dumps(sent, ensure_ascii=False)
          and outside not in json.dumps(sent, ensure_ascii=False) and "Tóm tắt file này" in sent_text, sent_text)
    check("v2: a file outside Javis is not read, and the owner is told", "secret.txt" in sent_text
          and len(fparts) == 1, sent_text)

    # 6f. Files Muse sends back: mp3 and .md saved, a failed or mismatched or runnable file reported, not saved.
    MP3 = b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00" + b"\x00" * 64
    MD = "# Báo cáo\nGateway đã nhận đủ.\n".encode("utf-8")
    STATE["files"].update({"song.mp3": (MP3, "audio/mpeg"), "report.md": (MD, "text/markdown"),
                           "tool.exe": (b"MZ\x90\x00", "application/octet-stream"),
                           "bad.md": (b"changed", "text/markdown")})
    V2["reply"] = lambda b: {"content": "Đây là bài nhạc và báo cáo.", "attachments": [
        {"type": "audio", "url": f"{GW}/files/song.mp3?sig=1", "name": "bai-hat.mp3", "status": "verified",
         "sha256": hashlib.sha256(MP3).hexdigest(), "mime_type": "audio/mpeg"},
        {"type": "file", "url": f"{GW}/files/report.md?sig=2", "name": "bao-cao.md", "status": "verified",
         "sha256": hashlib.sha256(MD).hexdigest(), "mime_type": "text/markdown"},
        {"type": "file", "url": f"{GW}/files/tool.exe?sig=3", "name": "tool.exe", "status": "verified"},
        {"type": "file", "url": f"{GW}/files/bad.md?sig=4", "name": "bad.md", "status": "verified",
         "sha256": "0" * 64},
        {"type": "audio", "label": "lost.mp3", "status": "failed", "error": "byte mismatch after 3 tries"},
    ]}
    try:
        evs_f = asyncio.run(_collect(engine.muse_stream(KEY, "", [{"role": "user", "content": "Gửi nhạc"}])))
    finally:
        V2["reply"] = None
    ans_f = "".join(e.get("content", "") for e in evs_f if e.get("type") == "text")
    mdir = os.path.join(v2_brain, "attachments", "muse")
    saved_f = sorted(os.listdir(mdir)) if os.path.isdir(mdir) else []
    mp3s = [x for x in saved_f if x.endswith(".mp3")]
    mds = [x for x in saved_f if x.endswith(".md")]
    check("v2: the mp3 Muse made is saved with its bytes intact",
          len(mp3s) == 1 and open(os.path.join(mdir, mp3s[0]), "rb").read() == MP3, saved_f)
    check("v2: the .md file Muse made is saved with its bytes intact",
          len(mds) == 1 and "bao-cao" in mds[0] and open(os.path.join(mdir, mds[0]), "rb").read() == MD, saved_f)
    check("v2: a runnable .exe and a SHA-256 mismatch are never saved",
          not any(x.endswith(".exe") for x in saved_f) and len(mds) == 1, saved_f)
    check("v2: the answer links both files", "[bai-hat.mp3](attachments/muse/" in ans_f
          and "[bao-cao.md](attachments/muse/" in ans_f, ans_f)
    check("v2: a failed download is reported in words, not as a broken link",
          "lost.mp3" in ans_f and "byte mismatch" in ans_f and "bad.md" in ans_f and "tool.exe" in ans_f, ans_f)

    # 6g. Muse's quick-reply buttons become Javis buttons; the widget token never shows.
    wid = "widget-e52a52fa-7e9c-4850-9d94-62c2aa48b1cc"
    V2["reply"] = lambda b: {"content": f"Kết quả thế nào? [[hatch_widget:{wid}]]", "widgets": [
        {"widget_id": wid, "kind": "option", "source": "line",
         "options": ["Gateway đã nhận đủ nút và file .md", "Gateway vẫn thiếu nút hoặc file .md"]},
        {"widget_id": "widget-0000", "kind": "option", "source": "missing", "options": []}]}
    try:
        evs_w = asyncio.run(_collect(engine.muse_stream(KEY, "", [{"role": "user", "content": "Hỏi tôi"}])))
    finally:
        V2["reply"] = None
    ans_w = "".join(e.get("content", "") for e in evs_w if e.get("type") == "text")
    card_raw = ans_w.split("<!-- JAVIS_CARD: ", 1)[-1].split(" -->", 1)[0] if "JAVIS_CARD" in ans_w else "{}"
    card = json.loads(card_raw)
    check("v2: the widget token is removed from the text", "hatch_widget" not in ans_w and "Kết quả thế nào?" in ans_w,
          ans_w)
    check("v2: Muse's options become a buttons card that replies with the option's words",
          card.get("type") == "buttons" and [b_["reply"] for b_ in card.get("buttons", [])]
          == ["Gateway đã nhận đủ nút và file .md", "Gateway vẫn thiếu nút hoặc file .md"], ans_w)
    check("v2: the options are also listed in text", "- Gateway vẫn thiếu nút hoặc file .md" in ans_w, ans_w)
finally:
    STATE.pop("v2", None)
    turn_context.reset(tok_v2)

# 6h. No Javis session: stateless as before, the gateway keeps nothing.
STATE["chat"].clear()
STATE["v2"] = _v2
try:
    asyncio.run(_collect(engine.muse_stream(KEY, "", [{"role": "user", "content": "một lần"}])))
finally:
    STATE.pop("v2", None)
check("v2: a turn with no session stays stateless (store false, no client id)",
      STATE["chat"][-1].get("store") is False and "client_message_id" not in STATE["chat"][-1], STATE["chat"][-1])

_srv.shutdown()
print()
if fails:
    print(f"FAIL {len(fails)}: " + "; ".join(fails))
    raise SystemExit(1)
print("ALL PASS")

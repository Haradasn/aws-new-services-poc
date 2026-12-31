"""AWSの外（手元のPC）で動く注文API。同じ要求を2通りで判定し、両方を記録する。

  token_only: 署名、発行元、宛先、期限と、IDの組織名（trust domain）だけを見る
  openfga:    そのうえで、OpenFGAに「このエージェントはこの道具を使ってよいか」を毎回聞く

返事は openfga の判定に従う。トークンは記録しない。
"""
import hmac, http.server, json, ssl, threading, time, urllib.request
import certifi, jwt
from agentcore_openfga import OpenFgaCheckClient, RuleSet, ToolAuthorizer
from openfga_sdk import ClientConfiguration
from openfga_sdk.sync import OpenFgaClient

TOOL = "orders_read"
RULES = {"principal": "agent:{claims.agent_id}", "default": None,
         "tools": {TOOL: [{"relation": "allowed_agent", "object": "tool:{tool}"}]}}
ORDERS = [{"id": "o-001", "item": "見本の本", "qty": 1}, {"id": "o-002", "item": "見本のペン", "qty": 3}]


def agent_id(sub, domain):
    """spiffe://<domain>/... をOpenFGAで使えるIDにする。「:」が2つあるとOpenFGAが受け付けないため、先頭を外す。"""
    want = f"spiffe://{domain}/"
    if not isinstance(sub, str) or not sub.startswith(want) or ":" in (rest := sub.removeprefix("spiffe://")):
        raise jwt.InvalidTokenError("unexpected subject")
    return rest


class Keys:
    """発行元が公開している鍵。1回取って使い回し、知らない鍵の番号が来たときだけ取り直す。"""
    def __init__(self, url):
        self.url, self.keys = url, {}

    def load(self):
        q = urllib.request.Request(self.url, headers={"User-Agent": "iam-agents-poc/1"})
        try:
            with urllib.request.urlopen(q, timeout=10, context=ssl.create_default_context(cafile=certifi.where()) if self.url.startswith("https") else None) as r:
                found = json.load(r)["keys"]
        except (OSError, ValueError, KeyError) as e:
            raise jwt.PyJWKClientError(f"keys: {type(e).__name__}") from None
        self.keys = {x["kid"]: jwt.PyJWK(x, algorithm="RS256").key for x in found if x.get("kty") == "RSA"}
        return found

    def get(self, token):
        kid = jwt.get_unverified_header(token).get("kid")
        if kid not in self.keys:
            self.load()
        if kid not in self.keys:
            raise jwt.PyJWKClientError("unknown key")
        return self.keys[kid]


class Verifier:
    def __init__(self, issuer, audience, domain, jwks_url=None):
        self.issuer, self.audience, self.domain = issuer, audience, domain
        self.keys = Keys(jwks_url or issuer.rstrip("/") + "/.well-known/jwks.json")

    def __call__(self, token):
        """確かめた中身を返す。だめならInvalidTokenError。期限に余裕（leeway）は足さない。"""
        key = self.keys.get(token)
        # 発行時刻が少し先に見えるのは手元の時計のずれなので、それだけでは断らない（ずれは別に測る）
        c = jwt.decode(token, key, algorithms=["RS256"], audience=self.audience, issuer=self.issuer, leeway=0,
                       options={"require": ["exp", "iat", "sub", "aud", "iss"], "verify_iat": False})
        return c | {"agent_id": agent_id(c["sub"], self.domain)}


class Api:
    def __init__(self, verifier, fga_url, store, model, key, port=0):
        cfg = ClientConfiguration(api_url=fga_url, store_id=store, authorization_model_id=model, timeout_millisec=3000)
        self.authz = ToolAuthorizer(OpenFgaCheckClient(OpenFgaClient(cfg), consistency="HIGHER_CONSISTENCY"),
                                    RuleSet.from_dict(RULES))
        self.verify, self.key, self.events, self.lock = verifier, key, [], threading.Lock()
        api = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def do_GET(self): api.get(self)
            def log_message(self, *a): pass
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), H)   # PCの外からは一時URL経由だけ
        self.srv.daemon_threads = True
        self.port = self.srv.server_port
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def decide(self, token):
        try:
            c = self.verify(token)
        except jwt.PyJWTError as e:
            r = type(e).__name__
            return {"token_only": False, "openfga": False, "why": r}, 401
        d = self.authz.authorize_tool_call(TOOL, {}, claims=c)
        return {"token_only": True, "openfga": d.allowed, "why": "" if d.allowed else d.reason.split(" (")[0].split(" lacks")[-1].strip(),
                "id_tail": c["agent_id"].rsplit("/", 1)[-1], "iat": c["iat"], "exp": c["exp"]}, 200 if d.allowed else 403

    def get(self, h):
        t = time.time()
        path, hd = h.path.split("?")[0], h.headers
        if not hmac.compare_digest((hd.get("X-Run-Key") or "").encode(), self.key.encode()):
            return self.reply(h, 404, {})                  # 合い言葉がなければ、何があるかも見せない
        if path == "/healthz":
            return self.reply(h, 200, {"ok": True})
        base = {"t": t, "run": hd.get("X-Run"), "agent": hd.get("X-Agent"), "kind": hd.get("X-Kind"), "seq": int(hd.get("X-Seq") or 0),
                "cred": int(hd.get("X-Cred") or 0), "cred_exp": int(hd.get("X-Cred-Exp") or 0)}
        if path == "/mint-failed":
            self.add(base | {"token_only": False, "openfga": False, "why": f"mint:{(hd.get('X-Reason') or '')[:60]}"})
            return self.reply(h, 200, {})
        if path != "/orders":
            return self.reply(h, 404, {})
        scheme, _, token = (hd.get("Authorization") or "").partition(" ")
        out, status = self.decide(token) if scheme == "Bearer" and token else ({"token_only": False, "openfga": False, "why": "no token"}, 401)
        self.add(base | out)
        self.reply(h, status, {"orders": ORDERS} if status == 200 else {"error": "not authorized"})

    def add(self, e):
        with self.lock:
            self.events.append(e)

    def of(self, run):
        with self.lock:
            return [e for e in self.events if e["run"] == run]

    def reply(self, h, status, body):
        b = json.dumps(body, ensure_ascii=False).encode()
        h.send_response(status)
        h.send_header("Content-Type", "application/json; charset=utf-8"); h.send_header("Content-Length", str(len(b)))
        h.end_headers(); h.wfile.write(b)

    def close(self):
        self.srv.shutdown(); self.srv.server_close()

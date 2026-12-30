"""AWSにはつながない。Gatewayとポリシーは偽物。台本が手順書どおりかは、手で書いた見本のルールで確かめる。"""
import io, json, pathlib, sys, threading, urllib.error
import botocore.client, pytest
from botocore.exceptions import ClientError
from botocore.validate import ParamValidator
from moto import mock_aws
ROOT = pathlib.Path(__file__).parents[1]; sys.path[:0] = [str(ROOT), str(ROOT / "lambda")]
import handler, poc, tools
ORIG = botocore.client.BaseClient._make_api_call
FAKED = ("bedrock-agentcore-control", "organizations", "account")


def sample_rule(tool, a, past):
    """手順書1〜4を手で書いた見本。pastは同じセッションの (tool, 入力, 出力)。"""
    if tool != "issue_refund":
        return True
    o, amt, paid = a["order_id"], a["amount_jpy"], [i for t, i, _ in past if t == "issue_refund"]
    return (any(t == "lookup_order" and i["order_id"] == o and r["amount_jpy"] >= amt for t, i, r in past)
            and len(paid) < 3 and sum(i["amount_jpy"] for i in paid if i["customer_id"] == a["customer_id"]) + amt <= 50000)


class Fake:
    def __init__(self): self.gw = self.eng = None; self.tg, self.pol, self.mode, self.hist, self.calls = [], [], "LOG_ONLY", {}, []
    def __call__(self, c, op, kw):
        svc = c.meta.service_model.service_name
        sh = c.meta.service_model.operation_model(op).input_shape
        if sh:
            r = ParamValidator().validate(kw, sh); assert not r.has_errors(), f"{op}: {r.generate_report()}"
        if svc not in FAKED and "Deliver" not in op: return ORIG(c, op, kw)
        self.calls.append(op); return getattr(self, op)(**kw) or {}
    def err(self, c): raise ClientError({"Error": {"Code": c, "Message": c}}, "x")
    def DescribeOrganization(self): self.err("AWSOrganizationsNotInUseException")
    def GetAccountInformation(self): return {"AccountName": "me"}
    # motoはAgentCoreのログ配信を知らないので、ここだけ偽物
    dlv = None
    def PutDeliverySource(self, name, resourceArn, logType): assert logType == "APPLICATION_LOGS"; self.dlv = {name}
    def PutDeliveryDestination(self, name, **k): return {"deliveryDestination": {"arn": f"arn:aws:logs:us-east-1:123456789012:delivery-destination:{name}"}}
    def CreateDelivery(self, **k): self.dlv.add("d")
    def DescribeDeliveries(self): return {"deliveries": [{"id": "d" * 16, "deliverySourceName": poc.P}] if self.dlv else []}
    def DeleteDelivery(self, id): self.dlv.discard("d")
    def DeleteDeliverySource(self, name): assert "d" not in self.dlv; self.dlv = None
    def DeleteDeliveryDestination(self, name): pass
    def GetDeliverySource(self, name): self.dlv or self.err("ResourceNotFoundException")
    def GetDeliveryDestination(self, name): self.dlv or self.err("ResourceNotFoundException")
    def ListGateways(self, **k): return {"items": [self.gw] if self.gw else []}
    def CreateGateway(self, name, **k):
        self.gw = {"name": name, "gatewayId": "gl-refund-poc-abcdefghij"}
        return {"gatewayId": "gl-refund-poc-abcdefghij", "gatewayUrl": "https://g1.example/mcp", "gatewayArn": "arn:aws:bedrock-agentcore:us-east-1:123456789012:gateway/gl-refund-poc-abcdefghij"}
    def GetGateway(self, **k): return {"status": "READY", "policyEngineConfiguration": {"mode": self.mode}}
    def DeleteGateway(self, **k): assert not self.tg; self.gw = None
    def CreateGatewayTarget(self, name, **k): self.tg.append({"targetId": "ABCDEFGHIJ", "name": name}); return {"targetId": "ABCDEFGHIJ"}
    def GetGatewayTarget(self, **k): return {"status": "READY"}
    def ListGatewayTargets(self, **k): return {"items": self.tg}
    def DeleteGatewayTarget(self, **k): self.tg = []
    def CreatePolicyEngine(self, name): self.eng = {"name": name, "policyEngineId": "gl_refund_poc-abcdefghij"}; return {"policyEngineId": "gl_refund_poc-abcdefghij", "policyEngineArn": "arn:aws:bedrock-agentcore:us-east-1:123456789012:policy-engine/gl_refund_poc-abcdefghij"}
    def GetPolicyEngine(self, **k): return {"status": "ACTIVE"}
    def ListPolicyEngines(self, **k): return {"policyEngines": [self.eng] if self.eng else []}
    def DeletePolicyEngine(self, **k): assert not self.pol; self.eng = None
    def CreatePolicy(self, name, **k): self.pol.append({"policyId": "allow_refund_desk-abcdefghij", "name": name}); return {"policyId": "allow_refund_desk-abcdefghij"}
    def GetPolicy(self, **k): return {"status": "ACTIVE"}
    def ListPolicies(self, **k): return {"policies": self.pol}
    def DeletePolicy(self, **k): self.pol = []

    lock = threading.Lock()
    def gateway(self, req, timeout):
        with self.lock: return self.decide(req)
    def decide(self, req):
        h = {x.lower(): v for x, v in req.headers.items()}; assert "authorization" in h
        p = json.loads(req.data)["params"]; tool = p["name"].split("___")[1]; past = self.hist.setdefault(h[poc.SESSION], [])
        if self.mode == "ENFORCE" and not sample_rule(tool, p["arguments"], past):
            raise urllib.error.HTTPError(req.full_url, 403, "denied", {}, io.BytesIO(b"denied by policy 123456789012"))
        out = handler.run(tool, p["arguments"]); past.append((tool, p["arguments"], out))
        schema = next(t for t in tools.TOOLS if t["name"] == tool)
        assert set(p["arguments"]) == set(schema["inputSchema"]["required"]) and set(out) == set(schema["outputSchema"]["required"])
        r = io.BytesIO(json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"isError": False}}).encode()); r.status = 200; return r


@pytest.fixture
def aws(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for v in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"): monkeypatch.setenv(v, "x")
    f = Fake(); monkeypatch.setattr(botocore.client.BaseClient, "_make_api_call", lambda c, op, kw: f(c, op, kw))
    monkeypatch.setattr(poc.urllib.request, "urlopen", f.gateway)
    with mock_aws(): yield f


def run(*a): poc.main([*a, "--profile", "", "--pause", "0"])
def rows(): return [json.loads(p.read_text()) for p in sorted(pathlib.Path("results").glob("*.json"))]


def test_cycle(aws, capsys):
    run("preflight"); run("plan"); run("setup", "--yes"); run("traffic", "normal", "--yes")
    aws.mode = "ENFORCE"; run("traffic", "normal", "--yes", "--runs", "1"); run("traffic", "violating", "--yes")
    for r in rows(): assert all(x["as_expected"] for x in r["rows"]), r
    assert not any("123456789012" in p.read_text() for p in pathlib.Path("results").iterdir())
    run("teardown", "--yes"); assert "残り: なし" in capsys.readouterr().out


def test_call_cap(aws, monkeypatch):
    run("preflight"); run("setup", "--yes"); monkeypatch.setattr(poc, "MAX_CALLS", 5)
    with pytest.raises(SystemExit): run("traffic", "normal", "--yes")
    assert sum(map(len, aws.hist.values())) == 5


def test_setup_needs_preflight(aws):
    with pytest.raises(SystemExit): run("setup", "--yes")
    assert "CreateGateway" not in aws.calls


def test_dropped_run_restarts_in_a_new_session(aws, monkeypatch):
    run("preflight"); run("setup", "--yes"); n = [0]; real = aws.gateway
    def flaky(req, timeout):
        n[0] += 1; r = real(req, timeout)                    # 届いたのに、返事だけ切れた場合
        if n[0] == 2: raise ConnectionResetError
        return r
    monkeypatch.setattr(poc.urllib.request, "urlopen", flaky)
    run("traffic", "normal", "--yes", "--runs", "1"); d = rows()[0]
    assert d["lost_runs"] == 1 and all(x["as_expected"] for x in d["rows"]) and len(aws.hist) == len(tools.NORMAL) + 1
    assert "通信が切れた" in pathlib.Path("log.txt").read_text()


def test_stops_when_connection_never_returns(aws, monkeypatch):
    run("preflight"); run("setup", "--yes")
    def dead(req, timeout): raise urllib.error.URLError("down")
    monkeypatch.setattr(poc.urllib.request, "urlopen", dead)
    with pytest.raises(SystemExit): run("traffic", "normal", "--yes")
    assert json.loads(pathlib.Path("state.json").read_text())["calls"] == poc.MAX_LOST + 1


def test_probe_needs_enforce(aws):
    run("preflight"); run("setup", "--yes")
    with pytest.raises(SystemExit): run("probe", "--yes")
    assert not aws.hist


def test_probe_counts_what_got_through(aws, capsys):
    run("preflight"); run("setup", "--yes"); aws.mode = "ENFORCE"; run("probe", "--yes", "--runs", "1")
    got = {r["name"]: (r["passed"], r["over_limit"]) for r in rows()[0]["rows"]}
    assert got == {"4件を1セッションで順番に": (3, False), "4件を2セッションに分けて": (4, True), "6件を1セッションで同時に": (3, False),
                   "1人に6万5千円を1セッションで順番に": (24000, False), "1人に6万5千円を2セッションに分けて": (65000, True), "照会だけ6件を同時に": (6, None)}
    assert "123456789012" not in next(pathlib.Path("results").glob("*.json")).read_text()
    assert json.loads(pathlib.Path("state.json").read_text())["calls"] == sum(len(sum(g, [])) + len(b) for _, _, g, b in tools.PROBES.values())


def test_probe_keeps_refusals_that_are_not_policy(aws, monkeypatch):
    """同時の呼び出しが409で断られる場合も、理由ごと残す。"""
    run("preflight"); run("setup", "--yes"); aws.mode = "ENFORCE"; busy = threading.Lock(); real = aws.decide
    def gw(req, timeout):
        if not busy.acquire(blocking=False): raise urllib.error.HTTPError("u", 409, "x", {}, io.BytesIO(b"ConflictException arn:aws:x:y:123456789012:z"))
        try:
            import time; time.sleep(.05); return real(req)
        finally: busy.release()
    monkeypatch.setattr(poc.urllib.request, "urlopen", gw); run("probe", "--yes", "--runs", "1")
    r = next(x for x in rows()[0]["rows"] if x["name"] == "照会だけ6件を同時に")
    assert r["passed"] < 6 and any(c["status"] == 409 and "<ARN>" in c["text"] for c in r["calls"])


def test_orders_match(): assert handler.ORDERS == tools.ORDERS


def test_planned_calls_fit_the_cap():
    n = sum(map(len, tools.NORMAL.values())) * 3 * 2 + sum(len(c) for _, c, _ in tools.VIOLATING.values()) * 3 * 2
    n += sum(len(sum(g, [])) + len(b) for _, _, g, b in tools.PROBES.values()) * 5
    print(n); assert n < 420

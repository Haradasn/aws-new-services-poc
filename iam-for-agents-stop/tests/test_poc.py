"""AWSにもCloudflareにもつながない。IAM/S3/STS/Logsはmoto、新しい操作は偽物（入力の形は本物の定義で検査）。
OpenFGA、注文API、エージェントのループ、署名の確認は、手元で本当に動かす。"""
import copy, datetime, http.server, json, pathlib, sys, threading, time, types, uuid
import boto3, botocore.client, jwt, pytest, re, urllib.error
from botocore.exceptions import ClientError
from botocore.validate import ParamValidator
from cryptography.hazmat.primitives.asymmetric import rsa
from moto import mock_aws
ROOT = pathlib.Path(__file__).parents[1]; sys.path[:0] = [str(ROOT), str(ROOT / "agent")]
import api, poc, why
import main as agent
ORIG, ACCT = botocore.client.BaseClient._make_api_call, "123456789012"
KEY, BAD = (rsa.generate_private_key(public_exponent=65537, key_size=2048) for _ in range(2))
ISS, DOM = "https://abc.workloads.tokens.sts.global.api.aws", f"{ACCT}.aws.internal"
NEW = {"CreateWorkloadIdentityProvider", "GetWorkloadIdentityProvider", "ListWorkloadIdentityProviders", "GetWorkloadIdentityTemplateAttestationPolicy", "DeleteWorkloadIdentityProvider", "GetWorkloadIdentityProviderDeletionStatus",
       "CreateWorkloadIdentityTemplate", "GetWorkloadIdentityTemplate", "DeleteWorkloadIdentityTemplate"}


def token(sub, life=60, key=KEY, **over):
    n = time.time()
    return jwt.encode({"iss": ISS, "aud": poc.AUD, "sub": sub, "iat": int(n), "exp": int(n) + max(1, round(life)) if life > 0 else int(n) - 5, "jti": str(uuid.uuid4())} | over, key, "RS256", headers={"kid": "k1"})


def conditional(op, kw):
    """入力の形の定義には載らず、説明文にだけある決まり。抜けていれば本物と同じように断る。
    説明文の決まりが増えていないかは test_documented_rules_are_all_covered が見る。"""
    if op == "CreateWorkloadIdentityProvider":
        if (kw["Scheme"] == "SPIFFE") != ("WorkloadIdentityDomain" in kw): return "WorkloadIdentityDomain is required."
    if op == "CreateWorkloadIdentityTemplate":
        if "TemplateDefinition" in kw and set(kw) - {"TemplateDefinition", "Tags"}: return "forbidden in template definition mode"
        if "TemplateDefinition" not in kw and not {"Name", "WorkloadIdentityProviderArn", "PathPattern"} <= set(kw): return "required in direct authoring mode"
    if op == "GetWebIdentityToken" and "TokenType" in kw:
        if {"Scope", "SubjectMode"} & set(kw): return "mutually exclusive"
        if kw["TokenType"] == "JWT_SVID" and (len(kw["Audience"]) != 1 or "Tags" in kw): return "exactly one audience"
    if op == "InvokeAgentRuntime" and not kw["agentRuntimeArn"].startswith("arn:") and "accountId" not in kw: return "accountId is required"


def shape_check(c, op, kw):
    r = ParamValidator().validate(kw, c.meta.service_model.operation_model(op).input_shape)
    assert not r.has_errors(), f"{op}: {r.generate_report()}"
    if why := conditional(op, kw): raise ClientError({"Error": {"Code": "ValidationError", "Message": why}}, op)


class Fake:
    """LAG秒遅れて効くAWS。本物と同じく、発行済みのトークンには手を出せない。"""
    LAG = .6
    def __init__(self):
        self.rt, self.tpl, self.tpl_gone, self.prov, self.deny_at, self.n, self.calls, self.role_errors = {}, False, 0, False, None, 0, [], 1
        self.swap = None      # 秒数を入れると、その間隔で認証情報が入れ替わり、拒否は入れ替わったあとの分にだけ効く
        self.slow, self.lag, self.others, self.tags, self.busy = False, 0, [], {}, 0
    def err(self, c, m=None): raise ClientError({"Error": {"Code": c, "Message": m or c}}, "x")
    def __call__(self, c, op, kw):
        svc = c.meta.service_model.service_name
        if svc.startswith("bedrock-agentcore") or op in NEW or op == "GetWebIdentityToken": shape_check(c, op, kw)
        self.calls.append(op)
        if svc in ("organizations", "account") or svc.startswith("bedrock-agentcore") or op in NEW: return copy.deepcopy(getattr(self, op)(**kw) or {})
        if op == "PutRolePolicy" and kw["PolicyName"] == "stop-a": self.deny_at = (time.time() + self.LAG, json.loads(kw["PolicyDocument"])["Statement"][0]["Condition"]["StringEquals"])
        if op == "DeleteRolePolicy" and kw["PolicyName"] == "stop-a": self.deny_at = None
        return ORIG(c, op, kw)
    def DescribeOrganization(self): self.err("AWSOrganizationsNotInUseException")
    def GetAccountInformation(self): return {"AccountName": "me"}
    PROV = f"arn:aws:iam::{ACCT}:workload-identity-provider/{poc.P}"
    def CreateWorkloadIdentityProvider(self, **kw):
        assert kw["WorkloadIdentityDomain"] == DOM and kw["ResourceScope"] == "ACCOUNT"
        if self.prov: self.err("EntityAlreadyExists")
        self.tags["prov"] = kw["Tags"]; self.prov, self.lag = True, 1; return {"Arn": self.PROV, "WorkloadIdentityDomain": DOM} | ({} if self.slow else {"OutboundSigners": {"OidcIssuerUri": ISS}})
    def GetWorkloadIdentityProvider(self, **kw):
        if not self.prov: self.err("NoSuchEntity")
        if self.slow and self.lag: self.lag -= 1; self.err("NoSuchEntity")
        return {"Arn": self.PROV, "OutboundSigners": {"OidcIssuerUri": ISS}, "WorkloadIdentityDomain": DOM, "Tags": self.tags.get("prov", [])}
    def ListWorkloadIdentityProviders(self, **kw): return {"WorkloadIdentityProviders": self.others}
    def GetWorkloadIdentityTemplateAttestationPolicy(self, **kw): return {} if self.tpl else self.err("NoSuchEntity")
    def DeleteWorkloadIdentityProvider(self, **kw):
        if self.tpl: self.err("DeleteConflict")
        if not self.prov: self.err("NoSuchEntity")
        self.prov = False; return {"DeletionTaskId": "t"}
    def GetWorkloadIdentityProviderDeletionStatus(self, **kw): return {"Status": "SUCCEEDED"}
    def CreateWorkloadIdentityTemplate(self, **kw):
        v = kw["TemplateDefinition"]["ReplacementValues"]; assert v == {"Name": {"Values": [poc.P]}, "WorkloadIdentityProviderArn": {"Values": [self.PROV]}}
        assert self.prov
        if self.tpl or time.time() < self.tpl_gone + self.LAG / 3: self.err("EntityAlreadyExists")   # 消した名前は少しの間まだ使えない
        self.tpl, self.tags["tpl"] = True, kw["Tags"]
    def GetWorkloadIdentityTemplate(self, **kw): return {"Tags": self.tags.get("tpl", [])} if self.tpl else self.err("NoSuchEntity")
    def DeleteWorkloadIdentityTemplate(self, **kw):
        if not self.tpl: self.err("NoSuchEntity")
        self.tpl, self.tpl_gone = False, time.time()
    def tpl_ok(self): return self.tpl or time.time() < self.tpl_gone + self.LAG
    def CreateAgentRuntime(self, **kw):
        if self.role_errors: self.role_errors -= 1; self.err("ValidationException", "Role validation failed")
        assert kw["platformVersion"] == "V2" and kw["workloadIdentityTemplateArn"].endswith("/" + poc.P)
        self.n += 1; i = f"{kw['agentRuntimeName']}-{self.n:010d}"; self.rt[i] = kw["agentRuntimeName"]; self.tags[i] = kw["tags"]
        return {"agentRuntimeId": i, "agentRuntimeArn": f"arn:aws:bedrock-agentcore:ap-northeast-1:{ACCT}:runtime/{i}"}
    def GetAgentRuntime(self, **kw): return {"status": "READY"}
    def ListAgentRuntimes(self, **kw): return {"agentRuntimes": [{"agentRuntimeId": i, "agentRuntimeArn": f"arn:aws:bedrock-agentcore:ap-northeast-1:{ACCT}:runtime/{i}", "agentRuntimeName": n, "status": "READY"} for i, n in self.rt.items()]}
    def DeleteAgentRuntime(self, agentRuntimeId):
        if self.busy: self.busy -= 1; self.err("ConflictException")
        del self.rt[agentRuntimeId]
    def ListTagsForResource(self, resourceArn): return {"tags": self.tags.get(resourceArn.rsplit("/", 1)[1], {})}
    def StopRuntimeSession(self, **kw): pass
    def InvokeAgentRuntime(self, agentRuntimeArn, runtimeSessionId, payload, **kw):
        i = agentRuntimeArn.rsplit("/", 1)[1]
        if not self.tpl_ok() or i not in self.rt: self.err("AccessDeniedException")
        sub, me = f"spiffe://{DOM}/ap-northeast-1/bedrock-agentcore/runtime/{self.rt[i]}/{i}", self
        born = time.time()
        class Cred:
            def __init__(self, n, t): self._access_key, self.t = f"ASIAFAKE{runtimeSessionId}{n}", t; self._expiry_time = datetime.datetime.fromtimestamp(t + 900, datetime.timezone.utc)
        class Sts:                                    # 引数は本物のboto3の定義と説明文の決まりで調べる
            real = boto3.client("sts", region_name="ap-northeast-1")
            def get_web_identity_token(self, **kw):
                n = int((time.time() - born) / me.swap) if me.swap else 0
                if not hasattr(self, "_request_signer") or self._request_signer._credentials.t != born + n * (me.swap or 0): self._request_signer = types.SimpleNamespace(_credentials=Cred(n, born + n * (me.swap or 0)))
                shape_check(self.real, "GetWebIdentityToken", kw | {"DurationSeconds": max(60, kw["DurationSeconds"])}); d = me.deny_at
                if not me.tpl_ok() or (d and (self._request_signer._credentials.t if me.swap else time.time()) > d[0] and d[1]["aws:OriginIdentity/Subject"] == sub): me.err("AccessDenied")
                return {"WebIdentityToken": token(sub, kw["DurationSeconds"])}
        def client(region): assert region == "ap-northeast-1"; return Sts()
        agent.sts_client = client
        out = json.dumps(agent.invoke(json.loads(payload)))
        assert "eyJ" not in out                       # トークンは返事に出さない
        class Body:
            def read(self): return out.encode()
        return {"response": Body()}


JWKS = {"keys": [json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key())) | {"kid": "k1", "use": "sig", "alg": "RS256"},
                 {"kty": "EC", "crv": "P-384", "kid": "k2", "x": "x", "y": "y"}]}


@pytest.fixture(scope="session")
def jwks():
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self): b = json.dumps(JWKS).encode(); self.send_response(200); self.end_headers(); self.wfile.write(b)
        def log_message(self, *a): pass
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H); threading.Thread(target=s.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{s.server_port}/"


@pytest.fixture
def aws(tmp_path, monkeypatch, jwks):
    monkeypatch.chdir(tmp_path)
    for v in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"): monkeypatch.setenv(v, "x")
    f = Fake(); monkeypatch.setattr(botocore.client.BaseClient, "_make_api_call", lambda c, op, kw: f(c, op, kw))
    for n, v in dict(HELD=4, FRESH=2, EVERY=.15, BASE=.8, TAIL=.6, SETTLE=0, REPS=1).items(): monkeypatch.setattr(poc, n, v)
    monkeypatch.setattr(poc, "build_zip", lambda: b"zip"); monkeypatch.setattr(poc, "tools_missing", lambda: [])
    monkeypatch.setattr(poc.Local, "verifier", lambda self: api.Verifier(ISS, poc.AUD, DOM, jwks))
    monkeypatch.setattr(poc.Local, "tunnel", lambda self: f"http://127.0.0.1:{self.api.port}")
    with mock_aws(): yield f


def run(*a): poc.main([*a, "--profile", "", "--pause", "0", "--fast", "0.01"])


def test_whole_run_finds_what_the_fake_aws_does(aws, capsys):
    run("preflight"); run("plan"); run("setup", "--yes"); run("measure", "--yes")
    R = {x: json.loads(pathlib.Path(f"out/run-{x}-1.json").read_text())["agents"] for x in poc.LEVERS}
    a = lambda lever, who, what: R[lever][who][what]
    # OpenFGA: すぐ止まるのはopenfga方式だけ。トークンだけを見る方式は、新しいトークンなら最後まで通る
    assert a("openfga", "a", "fresh/openfga")["stopped_s"] < .5 and a("openfga", "a", "held/openfga")["stopped_s"] < .5
    assert a("openfga", "a", "fresh/token_only")["stopped_s"] is None
    # ロールの拒否: 新しいトークンは反映の遅れだけで止まり、発行済みのものは期限まで通る。Bは無事
    assert .4 < a("deny", "a", "fresh/openfga")["stopped_s"] < 1.2 and a("deny", "a", "fresh/openfga")["why"] == "mint:AccessDenied"
    h, exp = a("deny", "a", "held/token_only"), R["deny"]["a"]["held_expires_s"]
    assert exp - .4 < h["last_ok_s"] <= exp and h["why"] == "ExpiredSignatureError"
    assert a("deny", "b", "fresh/openfga")["stopped_s"] is None and a("deny", "b", "held/openfga")["last_ok_s"] > 2
    # テンプレート: Bも巻き込まれる
    assert a("template", "b", "fresh/openfga")["why"] == "mint:AccessDenied" and a("template", "b", "held/openfga")["last_ok_s"] > 2
    assert all(c["clean_before"] for r in R.values() for o in r.values() for c in o.values() if isinstance(c, dict))
    rec = json.loads(pathlib.Path("out/recreated.json").read_text())
    assert not rec["same_id"] and rec["status_with_old_permission"] == 403
    text = "".join(f.read_text() for f in pathlib.Path("out").iterdir())
    assert ACCT not in text and "eyJ" not in text
    run("teardown", "--yes"); assert "残り: なし" in capsys.readouterr().out
    assert not aws.rt and not aws.tpl and not aws.prov


def test_interrupted_run_keeps_results_and_resumes(aws, monkeypatch):
    run("preflight"); run("setup", "--yes")
    real, hit = poc.Bench.restore, []
    def boom(self, lever):
        if lever == "deny" and not hit: hit.append(1); sys.exit("x")
        return real(self, lever)
    monkeypatch.setattr(poc.Bench, "restore", boom)
    with pytest.raises(SystemExit): run("measure", "--yes")
    assert pathlib.Path("out/run-deny-1.json").exists()
    before = pathlib.Path("out/run-openfga-1.json").read_text()
    run("measure", "--yes")                           # 残った拒否を外し、済んだ回は飛ばす
    assert pathlib.Path("out/run-openfga-1.json").read_text() == before and pathlib.Path("out/recreated.json").exists()


def test_budget_stops_before_a_run(aws, monkeypatch):
    run("preflight"); run("setup", "--yes"); monkeypatch.setattr(poc, "MAX_AGENT_H", 0)
    with pytest.raises(SystemExit, match="上限"): run("measure", "--yes")


def test_setup_refuses_leftovers_and_missing_yes(aws):
    with pytest.raises(SystemExit): run("setup")
    with pytest.raises(SystemExit): run("setup", "--yes")          # preflight前
    aws.tpl = True; pathlib.Path("state.json").write_text('{"started": true}')      # 途中で終わった前の実行の記録があっても
    with pytest.raises(SystemExit): run("preflight")
    with pytest.raises(SystemExit): run("setup", "--yes")


SUB = f"spiffe://{DOM}/ap-northeast-1/bedrock-agentcore/runtime/iamag_poc_a/iamag_poc_a-0000000001"


@pytest.mark.parametrize("t,why", [
    (lambda: token(SUB, key=BAD), "InvalidSignatureError"), (lambda: token(SUB, -1), "ExpiredSignatureError"),
    (lambda: token(SUB, aud="https://other"), "InvalidAudienceError"), (lambda: token(SUB, iss="https://evil"), "InvalidIssuerError"),
    (lambda: token("spiffe://evil.aws.internal/x"), "InvalidTokenError"), (lambda: token(SUB + ":x"), "InvalidTokenError"),
    (lambda: jwt.encode({"sub": SUB}, "x" * 32, "HS256", headers={"kid": "k1"}), "InvalidAlgorithmError"), (lambda: "junk", "DecodeError")])
def test_verifier_refuses(t, why, jwks):
    with pytest.raises(jwt.PyJWTError) as e: api.Verifier(ISS, poc.AUD, DOM, jwks)(t())
    assert type(e.value).__name__ == why


def test_api_hides_itself_without_the_run_key(jwks):
    import urllib.request, urllib.error
    s = api.Api(api.Verifier(ISS, poc.AUD, DOM, jwks), "http://127.0.0.1:1", "01ARZ3NDEKTSV4RRFFQ69G5FAV", "01ARZ3NDEKTSV4RRFFQ69G5FAV", "secret")
    def get(path, **h):
        try: return urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{s.port}{path}", headers=h), timeout=15).status
        except urllib.error.HTTPError as e: return e.code
    try:
        auth = {"Authorization": "Bearer " + token(SUB)}
        assert get("/orders", **auth) == 404 and get("/healthz") == 404 and not s.events
        assert get("/orders", **{"X-Run-Key": "secret"}) == 401
        assert get("/orders", **{"X-Run-Key": "secret"}, **auth) == 403        # OpenFGAが応えなければ通さない
        assert s.events[-1]["token_only"] and not s.events[-1]["openfga"]
    finally: s.close()


def test_real_zip_has_arm_parts_and_entry():
    import io, zipfile
    z = zipfile.ZipFile(io.BytesIO(poc.build_zip())); names = z.namelist()
    so = [n for n in names if n.endswith(".so")]
    assert "main.py" in names and "bedrock_agentcore/__init__.py" in names and so and not [n for n in so if "x86_64" in n]
    assert sum(i.file_size for i in z.infolist()) < 750e6 and not any("__pycache__" in n for n in names)


def test_real_lifetimes_and_session_ids_fit_the_api():
    assert 60 <= poc.FRESH <= 3600 and 60 <= poc.HELD <= 3600 and len(f"once-{uuid.uuid4()}") >= 33
    assert poc.HELD + poc.BASE + poc.TAIL + 30 + poc.WARM < 1500 <= 28800       # 1回分がRuntimeの寿命に収まる


def test_missing_domain_is_refused_like_the_real_one():
    c = boto3.client("iam", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x")
    with pytest.raises(ClientError, match="WorkloadIdentityDomain is required"):
        shape_check(c, "CreateWorkloadIdentityProvider", {"ProviderName": "x", "Scheme": "SPIFFE", "ResourceScope": "ACCOUNT"})


# 使う操作の説明文から「条件つきの必須、禁止」を全部拾い、見直した一覧と比べる。boto3が新しくなって決まりが増えると落ちる
REVIEWED = {
    ("CreateWorkloadIdentityProvider", "WorkloadIdentityDomain"), ("CreateWorkloadIdentityTemplate", ""), ("CreateWorkloadIdentityTemplate", "Name"),
    ("CreateWorkloadIdentityTemplate", "Description"), ("CreateWorkloadIdentityTemplate", "ResourceScope"), ("CreateWorkloadIdentityTemplate", "WorkloadIdentityProviderArn"),
    ("CreateWorkloadIdentityTemplate", "PathPrefix"), ("CreateWorkloadIdentityTemplate", "PathPattern"), ("CreateWorkloadIdentityTemplate", "AttestationPolicy"),
    ("CreateWorkloadIdentityTemplate", "TemplateDefinition"), ("GetWebIdentityToken", ""), ("GetWebIdentityToken", "Audience"), ("GetWebIdentityToken", "Scope"),
    ("GetWebIdentityToken", "SubjectMode"), ("GetWebIdentityToken", "Tags"), ("GetWebIdentityToken", "TokenType"), ("InvokeAgentRuntime", "accountId"),
    # ここから下は「省くとACCOUNTになる」「ARNでなければaccountIdも要る」で、スクリプトは当てはまらないか、もう満たしている
    ("CreateWorkloadIdentityProvider", "ResourceScope"), ("ListWorkloadIdentityProviders", "ResourceScope"), ("InvokeAgentRuntime", "agentRuntimeArn")}
OPS = {"iam": [o for o in sorted(NEW)], "sts": ["GetWebIdentityToken"], "bedrock-agentcore": ["InvokeAgentRuntime", "StopRuntimeSession"],
       "bedrock-agentcore-control": ["CreateAgentRuntime", "GetAgentRuntime", "ListAgentRuntimes", "DeleteAgentRuntime"]}


def test_documented_rules_are_all_covered():
    rule = re.compile(r"required (when|if|in)\b|must (specify|supply|also provide|include)|can.t (also )?specify|can.t set|mutually exclusive|do not include|forbidden|parameter is required", re.I)
    found = set()
    for svc, ops in OPS.items():
        m = boto3.client(svc, region_name="ap-northeast-1", aws_access_key_id="x", aws_secret_access_key="x").meta.service_model
        for op in ops:
            o = m.operation_model(op)
            for n, d in [("", o.documentation), *((n, x.documentation) for n, x in (o.input_shape.members if o.input_shape else {}).items())]:
                if rule.search(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", d or ""))): found.add((op, n))
    assert found == REVIEWED


def test_setup_waits_out_slow_iam_and_warns_on_same_domain(aws):
    aws.slow = True; run("preflight"); run("setup", "--yes")
    assert json.loads(pathlib.Path("state.json").read_text())["domain"] == DOM and len(aws.rt) == 2
    aws.others = [{"Arn": "arn:x", "ProviderName": "other", "WorkloadIdentityDomain": DOM}]; pathlib.Path("state.json").unlink()
    with pytest.raises(SystemExit): run("preflight")


def test_refusal_is_one_line_without_the_account(aws, monkeypatch):
    run("preflight"); monkeypatch.setattr(Fake, "CreateWorkloadIdentityProvider", lambda self, **kw: self.err("X", f"no {ACCT}"))
    with pytest.raises(SystemExit) as e: run("setup", "--yes")
    assert "\n" not in str(e.value) and "no 111122223333" in str(e.value) and ACCT not in pathlib.Path("log.txt").read_text()


def test_failed_setup_never_deletes_another_runs_things(aws, capsys):
    """前の実行の物とぶつかって止まった実行が、前の実行の物まで消さないか。"""
    run("preflight"); run("setup", "--yes"); first = pathlib.Path("state.json").read_text()
    with pytest.raises(SystemExit): run("preflight")                   # 見つけて止まる
    out = capsys.readouterr().out; assert "前の実行の残りがある: Runtime iamag_poc_a" in out and "teardown --yes --leftovers" in out
    s = json.loads(first); s["preflight"]["ok"] = True; pathlib.Path("state.json").write_text(json.dumps(s))
    with pytest.raises(SystemExit, match="EntityAlreadyExists"): run("setup", "--yes")    # 確認のすぐあとに割り込まれた場合
    before = (dict(aws.rt), aws.tpl, aws.prov)
    run("teardown", "--yes"); out = capsys.readouterr().out
    assert before == (dict(aws.rt), aws.tpl, aws.prov) and "DeleteAgentRuntime" not in aws.calls and "触らない" in out and "触っていない" in out
    pathlib.Path("state.json").write_text(first); run("teardown", "--yes")                 # 持ち主なら消せる
    assert not aws.rt and not aws.tpl and not aws.prov and "残り: なし" in capsys.readouterr().out


def test_clean_removes_untagged_leftovers_only_when_asked(aws, capsys):
    run("preflight"); run("setup", "--yes"); aws.tags.clear(); pathlib.Path("state.json").unlink()     # 番号のない物
    run("teardown", "--yes"); assert len(aws.rt) == 2 and aws.prov
    n = len(aws.calls); run("look"); assert not [c for c in aws.calls[n:] if c.startswith(("Delete", "Create", "Put"))]
    aws.busy = 2                                                         # 作っている途中で止めた形
    run("teardown", "--yes", "--leftovers"); assert not aws.rt and not aws.prov and "残り: なし" in capsys.readouterr().out


def test_time_used_adds_up_across_runs(aws):
    poc.used(3600); poc.used(1800); assert poc.used() == 1.5


@pytest.mark.parametrize("swap", [None, 2.0])
def test_why_tells_the_two_causes_apart(aws, monkeypatch, capsys, swap):
    """操作からの秒で決まる場合と、認証情報の入れ替わりで決まる場合を、記録だけで見分けられるか。"""
    aws.swap, aws.LAG = swap, (.6 if swap is None else 0)
    for n, v in dict(STOPS=(.5, 1.1, 2.6), WATCH=4, SURE=.5, ASK=.2).items(): monkeypatch.setattr(why, n, v)
    for n in ("OUT", "USAGE", "MAX_MEASURE_S", "MAX_AGENT_H"): monkeypatch.setattr(poc, n, getattr(poc, n))
    run("preflight"); run("plan", "--only-a"); run("setup", "--yes", "--only-a"); assert len(aws.rt) == 1
    run("why", "--yes"); out = capsys.readouterr().out
    R = [json.loads(f.read_text()) for f in sorted(pathlib.Path("out-why").glob("stop*.json"))]; assert len(R) == 6
    for r in R:
        o = r["summary"]; assert o["clean_before"] and o["why"] == "mint:AccessDenied" and bool(r["new_sessions"]) == (r["rep"] == 2)
        if swap is None:
            assert .4 < o["refused_s"] < 1.3 and o["cred_at_last_ok"] == o["cred_at_refused"] == 1
            if r["rep"] == 2: assert o["new_session_last_ok_s"] <= .7 and .4 < o["new_session_refused_s"] < 1.3
        else:                                              # 次の入れ替わりまで通り、入れ替わった最初の回で断られる
            assert o["cred_at_refused"] == o["cred_at_last_ok"] + 1 and 1.7 < o["refused_from_start_s"] % 2.0 + (2 if o["refused_from_start_s"] % 2.0 < 1 else 0) < 2.6
            if r["rep"] == 2: assert o["new_session_last_ok_s"] is None and o["new_session_refused_s"] < 1
    text = "".join(f.read_text() for f in pathlib.Path("out-why").iterdir())
    assert ACCT not in text and "eyJ" not in text and "ASIA" not in text and "拒否を足したタイミング" in out
    n = len(aws.calls); run("why", "--yes"); assert "PutRolePolicy" not in aws.calls[n:]      # 済んだ回は飛ばす
    run("teardown", "--yes"); assert "残り: なし" in capsys.readouterr().out and not aws.rt and not aws.prov


def test_why_fits_the_real_limits(aws, monkeypatch):
    assert max(why.STOPS) + why.WATCH + why.SURE + 30 + poc.WARM < 1500 and why.MAX_AGENT_H * 2 * poc.VCPU_H + why.MAX_AGENT_H * 8 * poc.GB_H < .71
    typical = sum(s + 260 + why.SURE + 120 for s in why.STOPS) * why.REPS; assert typical < 75 * 60 and typical < why.MAX_MEASURE_S
    worst = sum(s + why.WATCH + why.SURE + 60 for s in why.STOPS) * why.REPS / 3600; assert worst < why.MAX_AGENT_H


def test_agent_reads_real_boto3_credentials():
    from botocore.credentials import RefreshableCredentials
    calls = []; t = lambda s: datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=s)
    def refresh(): calls.append(1); return {"access_key": "NEW", "secret_key": "s", "token": "t", "expiry_time": t(3600).isoformat()}
    c = RefreshableCredentials("OLD", "s", "t", t(100), refresh, "m"); s = boto3.client("sts", region_name="ap-northeast-1", aws_access_key_id="x", aws_secret_access_key="x")
    s._request_signer._credentials = c; cred = agent.Cred(s)
    h = cred.headers(); assert h["X-Cred"] == "1" and not calls and abs(int(h["X-Cred-Exp"]) - time.time() - 100) < 3      # 読んでも入れ替わらない
    s.generate_presigned_url("get_caller_identity"); h = cred.headers()
    assert calls and h["X-Cred"] == "2" and int(h["X-Cred-Exp"]) > time.time() + 3000 and "NEW" not in str(h)


def test_openfga_takes_the_name_only_without_its_scheme(aws):
    """OpenFGAは「:」が2つある名前を受け付けない。先頭の spiffe:// を外すと登録できる。"""
    with poc.Local({"issuer": ISS, "domain": DOM}, types.SimpleNamespace(fast=.01)) as local:
        raw = {"user": "agent:" + SUB, "relation": "allowed_agent", "object": f"tool:{api.TOOL}"}
        with pytest.raises(urllib.error.HTTPError) as e: local.post(f"/stores/{local.store}/write", {"writes": {"tuple_keys": [raw]}})
        assert e.value.code == 400
        local.grant(SUB)

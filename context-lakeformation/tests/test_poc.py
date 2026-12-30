"""AWSにはつながない。S3/Glue/IAM/STSはmoto、AWS ContextとLake Formationは偽物で、
渡す引数だけをboto3に入っている本物のAPI定義と照合する。本物のAWSでの動作は何も保証しない。"""
import json, os, pathlib, sys
import botocore.client, pytest
from botocore.exceptions import ClientError, ConnectionClosedError, ReadTimeoutError
from botocore.validate import ParamValidator
from moto import mock_aws

sys.path.insert(0, str(pathlib.Path(__file__).parents[1]))
import make_data, poc

# 公開されている実行例3件と同じ形（ARNがURLエンコードされている）
NODE = "glueTable:arn%3Aaws%3Aglue%3Aus-east-1%3A123456789012%3Atable%2Fctxlf_poc%2Forders"
ORIG = botocore.client.BaseClient._make_api_call


class Fake:
    def __init__(self):
        self.mode, self.conn, self.ac, self.calls, self.reg, self.filters = "OPTED_OUT", None, None, [], set(), set()
        self.conflicts, self.org, self.admins = 1, None, []

    def err(self, c, op):
        raise ClientError({"Error": {"Code": c, "Message": c}}, op)

    def __call__(self, client, op, kw):
        svc = client.meta.service_model.service_name
        if svc not in ("context", "lakeformation", "organizations", "account", "cloudtrail") and "CatalogDiscovery" not in op:
            return ORIG(client, op, kw)
        shape = client.meta.service_model.operation_model(op).input_shape
        if shape:
            report = ParamValidator().validate(kw, shape)
            assert not report.has_errors(), f"{op}: {report.generate_report()}"
        self.calls.append((op, kw))
        return getattr(self, op, lambda **k: {})(**kw) or {}

    def DescribeOrganization(self):
        if not self.org: self.err("AWSOrganizationsNotInUseException", "DescribeOrganization")
        return {"Organization": {"MasterAccountEmail": self.org, "MasterAccountId": "1"}}
    def GetAccountInformation(self): return {"AccountName": "me"}
    def GetDataLakeSettings(self): return {"DataLakeSettings": {"DataLakeAdmins": self.admins}}
    def GetCatalogDiscovery(self): return {"Mode": self.mode}
    def PutCatalogDiscovery(self, Mode): self.mode = Mode; return {"Mode": Mode}
    def RegisterResource(self, ResourceArn, **k): self.reg.add(ResourceArn)
    def DescribeResource(self, ResourceArn):
        if ResourceArn not in self.reg: self.err("EntityNotFoundException", "DescribeResource")
    def DeregisterResource(self, ResourceArn): self.DescribeResource(ResourceArn); self.reg.discard(ResourceArn)
    def CreateConnection(self, **k):
        assert "accessConfig" not in k
        self.conn = "conn-1"; return {"id": "conn-1"}
    def GetConnection(self, **k): return {"status": "ACTIVE"}
    def ListConnections(self, **k): return {"items": [{"id": self.conn, "name": poc.P + "-glue"}] if self.conn else []}
    def CreateAgentContext(self, **k):
        self.ac = "ac-1"; return {"id": "ac-1", "arn": "arn:aws:context:us-east-1:123456789012:agent-context/ac-1"}
    def GetAgentContext(self, **k):
        if not self.ac: self.err("ResourceNotFoundException", "GetAgentContext")
        return {"status": "ACTIVE"}
    def ListAgentContexts(self, **k): return {"items": [{"id": self.ac, "name": poc.P}] if self.ac else []}
    def DeleteAgentContext(self, **k): self.ac = None
    def DeleteConnection(self, **k):
        if self.conflicts: self.conflicts -= 1; self.err("ConflictException", "DeleteConnection")
        self.conn = None
    def SearchAgentContext(self, **k):
        return {"items": [{"nodeId": "glueGlossaryTerm:x"}, {"nodeId": NODE}]}
    def TraverseAgentContext(self, **k): return {"items": [{"nodeId": n} for n, _, _ in make_data.COLUMNS]}
    def LookupEvents(self, **k): return {"Events": [{"CloudTrailEvent": json.dumps({"eventTime": "t", "eventName": "AssumeRole"})}]}
    def ListChangeSets(self, **k): return {"items": []}
    def ExecuteSql(self, query, **k):
        if poc.HIDDEN in query["sql"]["statement"]: self.err("AccessDeniedException", "ExecuteSql")
        return {"rows": []}
    def AgenticRetrieve(self, **k): return {"answer": "account 123456789012"}


@pytest.fixture
def aws(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"): monkeypatch.setenv(k, "x")
    fake = Fake()
    monkeypatch.setattr(botocore.client.BaseClient, "_make_api_call", lambda c, op, kw: fake(c, op, kw))
    with mock_aws(): yield fake


def run(*a): poc.main([*a, "--profile", "", "--pause", "0"])


def ready(): run("preflight"); run("setup", "--yes")


def test_full_cycle_leaves_nothing(aws, capsys):
    run("plan"); assert aws.mode == "OPTED_OUT" and "123456789012" not in capsys.readouterr().out
    ready(); run("wait"); run("ask", "--yes")
    assert sum(op == "AgenticRetrieve" for op, _ in aws.calls) == 24
    out = next(pathlib.Path("results").glob("2*.json")).read_text()
    assert "123456789012" not in out and json.loads(out)["truth"]["net_sales_all"] == 7119700
    run("teardown", "--yes")
    assert "残り: なし" in capsys.readouterr().out and aws.mode == "OPTED_OUT"


def test_call_cap_holds_across_runs(aws):
    ready()
    run("wait")
    for _ in range(3): run("ask", "--yes")
    assert sum(op == "AgenticRetrieve" for op, _ in aws.calls) == poc.MAX_CALLS


def test_teardown_after_half_finished_setup(aws, monkeypatch, capsys):
    monkeypatch.setattr(aws, "CreateDataCellsFilter", lambda **k: aws.err("AccessDeniedException", "x"), raising=False)
    with pytest.raises(ClientError): ready()
    run("teardown", "--yes"); assert "残り: なし" in capsys.readouterr().out


def test_discovery_already_on_stays_on(aws):
    aws.mode = "OPTED_IN"; ready(); run("teardown", "--yes"); assert aws.mode == "OPTED_IN"


def test_check_reports_leftovers(aws, capsys):
    ready()
    with pytest.raises(SystemExit) as e: run("check")
    assert e.value.code == 3; o = capsys.readouterr().out
    for w in ("S3バケット", "Agent Context", "Connection", "Lake Formation", "自動検出"): assert w in o


def test_yes_is_required(aws):
    for c in ("setup", "ask", "teardown"):
        with pytest.raises(SystemExit): run(c)
    assert not aws.calls


READS = ("Get", "List", "Describe")


@pytest.mark.parametrize("org,admins,stops", [(None, [], False), ("a@gmail.com", [], False), ("it@example.co.jp", [], True),
                                              (None, [{"DataLakePrincipalIdentifier": "arn:aws:iam::1:role/x"}], True)])
def test_preflight_only_reads_and_blocks_setup(aws, org, admins, stops):
    aws.org, aws.admins = org, admins
    if not stops:
        run("preflight"); return
    with pytest.raises(SystemExit) as e: run("preflight")
    assert e.value.code == 3 and all(op.startswith(READS) for op, _ in aws.calls)
    with pytest.raises(SystemExit): run("setup", "--yes")
    assert all(op.startswith(READS) for op, _ in aws.calls)
    run("setup", "--yes", "--confirmed"); assert aws.conn


def test_setup_needs_preflight(aws):
    with pytest.raises(SystemExit): run("setup", "--yes")
    assert aws.conn is None


def drops(n, then, exc=ConnectionClosedError):
    """最初のn回は通信が切れ、その後はthenの返事をする。"""
    left = [n]
    def f(**k):
        if left[0]: left[0] -= 1; raise exc(endpoint_url="https://x")
        return then(**k)
    return f


def test_wait_survives_drops_and_logs_state(aws, monkeypatch):
    ready(); steps = iter(["conflict", "empty", "partial"]); search = aws.SearchAgentContext
    def slow(**k):
        x = next(steps, "")
        if x == "conflict": aws.err("ConflictException", "SearchAgentContext")
        monkeypatch.setattr(aws, "TraverseAgentContext", lambda **k: {"items": [{"nodeId": n} for n, _, _ in make_data.COLUMNS][:3 if x == "partial" else None]})
        return {"items": []} if x == "empty" else search(**k)
    monkeypatch.setattr(aws, "SearchAgentContext", drops(2, slow))
    run("wait"); log = pathlib.Path("log.txt").read_text()
    for w in ("切断2回", "ConflictException", "table not found", "columns missing", "cost_price", "PUBLISHED=0"): assert w in log
    s = json.loads(pathlib.Path("state.json").read_text())
    assert s["wait"] == {"looks": 6, "drops": 2, "last": "ok"} and "ingest_seconds" in s
    assert "123456789012" not in log + pathlib.Path("results/wait-last.json").read_text()


def test_wait_stops_at_look_cap_even_when_rerun(aws, monkeypatch):
    ready(); monkeypatch.setattr(aws, "SearchAgentContext", lambda **k: {"items": []})
    for _ in range(2):
        with pytest.raises(SystemExit): run("wait")
    assert json.loads(pathlib.Path("state.json").read_text())["wait"]["looks"] == poc.MAX_LOOKS
    assert "取り込みロールの使用: 1件" in pathlib.Path("log.txt").read_text()
    with pytest.raises(SystemExit): run("ask", "--yes")
    assert not any(op in ("AgenticRetrieve", "ExecuteSql") for op, _ in aws.calls)


def test_ask_keeps_results_and_redoes_only_lost_ones(aws, monkeypatch):
    ready(); run("wait")
    monkeypatch.setattr(aws, "AgenticRetrieve", drops(1, aws.AgenticRetrieve, ReadTimeoutError)); run("ask", "--yes")
    recs = [r for r in json.loads(next(pathlib.Path("results").glob("2*.json")).read_text())["records"] if r["kind"] == "AgenticRetrieve"]
    assert len(recs) == 25 and sum(r["lost"] for r in recs) == 1 and recs[-1]["name"] == recs[0]["name"]


def test_ask_stops_before_paying_when_hq_cannot_read(aws, monkeypatch):
    ready(); run("wait"); monkeypatch.setattr(aws, "ExecuteSql", lambda **k: aws.err("AccessDeniedException", "ExecuteSql"))
    with pytest.raises(SystemExit): run("ask", "--yes")
    assert not any(op == "AgenticRetrieve" for op, _ in aws.calls)


def test_cost_ceiling(): assert poc.MAX_USD < 1.7

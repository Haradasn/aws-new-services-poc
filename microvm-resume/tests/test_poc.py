"""AWSにはつながない。S3/IAM/STS/Logsはmoto、MicroVMは偽物。中のアプリだけは手元で本当に動かす。"""
import json, pathlib, sys, threading, http.server, urllib.request
import botocore.client, pytest
from botocore.exceptions import ClientError
from botocore.validate import ParamValidator
from moto import mock_aws
ROOT = pathlib.Path(__file__).parents[1]; sys.path[:0] = [str(ROOT), str(ROOT / "app")]
import app, poc
ORIG = botocore.client.BaseClient._make_api_call


class Fake:
    def __init__(self): self.vm, self.img, self.n, self.calls = {}, None, 0, []
    def __call__(self, c, op, kw):
        svc = c.meta.service_model.service_name
        if svc not in ("lambda-microvms", "organizations", "account"): return ORIG(c, op, kw)
        sh = c.meta.service_model.operation_model(op).input_shape
        if sh:
            r = ParamValidator().validate(kw, sh); assert not r.has_errors(), f"{op}: {r.generate_report()}"
        self.calls.append(op); return getattr(self, op)(**kw) or {}
    def err(self, c): raise ClientError({"Error": {"Code": c, "Message": c}}, "x")
    def DescribeOrganization(self): self.err("AWSOrganizationsNotInUseException")
    def GetAccountInformation(self): return {"AccountName": "me"}
    def CreateMicrovmImage(self, name, **k): self.img = "CREATED"
    def GetMicrovmImage(self, **k): return {"state": self.img} if self.img else self.err("ResourceNotFoundException")
    def DeleteMicrovmImage(self, **k): self.img = None
    def ListMicrovms(self, **k):
        return {"items": [{"microvmId": i, "state": s, "imageArn": f"arn:aws:lambda:ap-northeast-1:123456789012:microvm-image:{poc.P}"} for i, s in self.vm.items()]}
    def RunMicrovm(self, **k):
        self.n += 1; i = f"mvm-{self.n}"; self.vm[i] = "RUNNING"; return {"microvmId": i, "endpoint": "x"}
    def GetMicrovm(self, microvmIdentifier): return {"state": self.vm[microvmIdentifier]}
    def SuspendMicrovm(self, microvmIdentifier): self.vm[microvmIdentifier] = "SUSPENDED"
    def TerminateMicrovm(self, microvmIdentifier): self.vm[microvmIdentifier] = "TERMINATED"
    def CreateMicrovmAuthToken(self, **k): return {"authToken": {"X-aws-proxy-auth": "t"}}


@pytest.fixture
def aws(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for v in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"): monkeypatch.setenv(v, "x")
    f = Fake(); monkeypatch.setattr(botocore.client.BaseClient, "_make_api_call", lambda c, op, kw: f(c, op, kw))
    monkeypatch.setattr(poc, "SIZES", (0, 1)); monkeypatch.setattr(poc, "CYCLES", 2); monkeypatch.setattr(poc, "FRESH", 2)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
    real = urllib.request.urlopen
    def local(q, timeout):
        assert q.get_header("X-aws-proxy-auth") == "t"
        return real(f"http://127.0.0.1:{srv.server_port}{q.selector}", timeout=5)
    monkeypatch.setattr(poc.urllib.request, "urlopen", local)
    with mock_aws(): yield f
    srv.shutdown()


def run(*a): poc.main([*a, "--profile", "", "--pause", "0", "--fast", "0"])


def test_cycle(aws, capsys):
    run("preflight"); run("plan"); run("setup", "--yes"); run("measure", "--yes")
    r = json.loads(next(pathlib.Path("results").glob("*.json")).read_text())
    assert len(r["rows"]) == 4 and all(x.get("state_kept", True) for x in r["rows"]) and r["fresh_run_to_first_response_s"]["n"] == 2
    assert set(aws.vm.values()) == {"TERMINATED"}
    run("teardown", "--yes"); assert "残り: なし" in capsys.readouterr().out


def test_vm_is_stopped_when_measure_breaks(aws, monkeypatch):
    run("preflight"); run("setup", "--yes")
    monkeypatch.setattr(poc.Vm, "suspend", lambda s: 1 / 0)
    with pytest.raises(ZeroDivisionError): run("measure", "--yes")
    assert set(aws.vm.values()) == {"TERMINATED"}



def test_setup_needs_preflight(aws):
    with pytest.raises(SystemExit): run("setup", "--yes")
    assert "CreateMicrovmImage" not in aws.calls


def flaky(monkeypatch, fail):
    """再開した直後の /ping を、fail回だけ502にする。"""
    import io, urllib.error
    left = {"n": 0}; real = poc.urllib.request.urlopen; sus = poc.Vm.suspend
    def suspend(self): left["n"] = fail; return sus(self)
    def urlopen(q, timeout):
        if left["n"]:
            left["n"] -= 1
            raise urllib.error.HTTPError(q.full_url, 502, "Bad Gateway", {"x-id": "arn:aws:lambda:x:123456789012:y"}, io.BytesIO(b"acct 123456789012"))
        return real(q, timeout=timeout)
    monkeypatch.setattr(poc.Vm, "suspend", suspend); monkeypatch.setattr(poc.urllib.request, "urlopen", urlopen)


def result(): return json.loads(next(pathlib.Path("results").glob("*.json")).read_text())


def test_retry_is_kept_apart_from_first_time_success(aws, monkeypatch):
    run("preflight"); run("setup", "--yes"); flaky(monkeypatch, 1); run("measure", "--yes"); r = result()
    assert r["complete"] and r["first_request_after_suspend_s"]["0"] == {"n": 0}
    assert r["recovered_after_failure_s"]["0"]["n"] == 2 and r["failed_tries"] == {"0": 2, "1": 2}
    e = r["errors"][0]
    assert e["status"] == 502 and e["vm_state"] == "SUSPENDED" and "123456789012" not in json.dumps(r)


def test_stops_at_the_first_cycle_and_keeps_the_record(aws, monkeypatch):
    run("preflight"); run("setup", "--yes"); flaky(monkeypatch, 99)
    with pytest.raises(OSError): run("measure", "--yes")
    r = result()
    assert not r["complete"] and r["rows"] == [] and len(r["errors"]) == poc.TRIES
    assert aws.n == 1 and set(aws.vm.values()) == {"TERMINATED"}


def test_fresh_records_a_failed_launch_and_goes_on(aws, monkeypatch):
    run("preflight"); run("setup", "--yes"); flaky(monkeypatch, 1); real = Fake.RunMicrovm
    def launch(self, **k):
        r = real(self, **k)
        if self.n == 1: self.vm[r["microvmId"]] = "TERMINATED"
        return r
    monkeypatch.setattr(Fake, "RunMicrovm", launch); run("fresh", "--yes"); r = result()
    assert r["complete"] and r["launches"] == 2 and r["launch_failed"] == 1 and r["first_resume_needed_retry"] == 1
    assert r["fresh_run_to_first_response_s"]["n"] == 1 and set(aws.vm.values()) == {"TERMINATED"}

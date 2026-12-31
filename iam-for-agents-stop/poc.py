#!/usr/bin/env python3
"""IAM for agents: 暴走したAIエージェントを1つだけ、すぐに止めるにはどうすればよいか。止め方を比べ、止まるまでの時間を測る。

  python poc.py preflight → plan → setup --yes → measure --yes → teardown --yes → check
  python poc.py why --yes                     拒否の設定を足すタイミングを変えて測る（why.py。setup --yes --only-a のあとで）
  python poc.py look                          残りと記録を見るだけ
  python poc.py teardown --yes --leftovers    前の実行の残りも含めて消す
"""
import argparse, io, json, pathlib, re, secrets, shutil, socket, ssl, statistics as st, subprocess, sys, tempfile, time, traceback
import urllib.error, urllib.request, uuid, zipfile
import boto3, certifi
from botocore.config import Config
from botocore.exceptions import ClientError
import api, kitbase as k

P, N = "iam-agents-poc", "iamag_poc"      # Runtimeの名前だけは「-」が使えない
AUD = "https://orders.poc.invalid"         # 宛先の名札。実際の接続先（一時URL）とは別で、存在しない名前にしておく
DEFINITION = "arn:aws:iam::aws:workload-identity-template-definition/bedrock-agentcore.amazonaws.com/runtime/account-provider-default:1"
LEVERS, REPS = ("openfga", "deny", "template"), 3
HELD, FRESH, EVERY = 300, 60, 5            # 発行済みのトークンの寿命、毎回取り直すトークンの寿命、呼ぶ間隔（秒）
BASE, TAIL, WARM = 45, 30, 120             # 止める前に見る時間、期限のあとに見る時間、始まるまで待つ上限（秒）
SETTLE, READY = 60, 900                    # 設定を戻したあとの待ち、反映待ちの上限（秒）
MAX_MEASURE_S, MAX_AGENT_H = 7800, 4.5     # 測定全体の上限と、エージェントが動いた時間の通算の上限
VCPU_H, GB_H = .1276, .0169                # 東京、V2、ARM。AWSの公開の価格表（2026-12-29版）
TAG = "iam-agents-poc-run"                 # 作った物に実行の番号を付け、片付けは自分の番号の物だけを消す
USAGE = pathlib.Path("usage.json")         # 動いた時間の通算。やり直しても0に戻さない
OUT = pathlib.Path("out")                  # results/ は公開した数字なので、上書きしない
HERE = pathlib.Path(__file__).parent
LABEL = {"openfga": "呼び出し先のAPIで許可を消す", "deny": "IAMロールにAの拒否を足す", "template": "テンプレートを消す"}


class Aws:
    def __init__(self, s, region):
        self.s, self.region = s, region
        c = lambda n, **kw: s.client(n, region_name=region, **kw)
        self.sts, self.iam, self.s3, self.logs, self.ctl = map(c, ("sts", "iam", "s3", "logs", "bedrock-agentcore-control"))
        # 断られたときに自動で呼び直すと、時刻も回数もぼやけるため、1回だけにする
        self.run = c("bedrock-agentcore", config=Config(read_timeout=90, retries={"total_max_attempts": 1}))
        self.account = self.sts.get_caller_identity()["Account"]
        self.bucket, self.role = f"{P}-{self.account}-{region}", f"{P}-agent"
        self.provider = f"arn:aws:iam::{self.account}:workload-identity-provider/{P}"
        self.template = f"arn:aws:iam::{self.account}:workload-identity-template/{P}"
        self.domain = f"{self.account}.aws.internal"      # AWSの既定の形。DNSの登録も持ち主の確認も要らず、公開もされない
        self.log_prefix = f"/aws/bedrock-agentcore/runtimes/{N}_"

    def runtimes(self):
        out, kw = [], {}
        while True:
            r = self.ctl.list_agent_runtimes(**kw)
            out += [x for x in r["agentRuntimes"] if x["agentRuntimeName"].startswith(N + "_")]
            if not r.get("nextToken"):
                return out
            kw = {"nextToken": r["nextToken"]}


def inventory(a):
    """AWSに今ある物を、作った実行の番号つきで並べる。番号が読めなければNone。"""
    out = []

    def look(kind, name, fn):
        try:
            tags = fn()
            tags = tags if isinstance(tags, dict) else {t["Key"]: t["Value"] for t in tags}
            out.append({"kind": kind, "name": name, "run": tags.get(TAG)})
        except ClientError as e:
            if k.code(e) not in k.GONE:
                out.append({"kind": kind, "name": f"{name}（確かめられない: {k.code(e)}）", "run": None})

    def bucket_tags():
        a.s3.head_bucket(Bucket=a.bucket)
        try:
            return a.s3.get_bucket_tagging(Bucket=a.bucket)["TagSet"]
        except ClientError as e:
            if k.code(e) == "NoSuchTagSet":
                return []
            raise
    for r in a.runtimes():
        look("runtime", f"Runtime {r['agentRuntimeName']}（{r['status']}）", lambda: a.ctl.list_tags_for_resource(resourceArn=r["agentRuntimeArn"])["tags"])
        if out and out[-1]["kind"] == "runtime":
            out[-1].update(id=r["agentRuntimeId"], status=r["status"])
    look("template", "テンプレート", lambda: a.iam.get_workload_identity_template(WorkloadIdentityTemplateArn=a.template).get("Tags", []))
    look("provider", "発行元（provider）", lambda: a.iam.get_workload_identity_provider(WorkloadIdentityProviderArn=a.provider).get("Tags", []))
    look("role", "IAMロール", lambda: a.iam.get_role(RoleName=a.role)["Role"].get("Tags", []))
    look("bucket", "S3バケット", bucket_tags)
    for g in a.logs.describe_log_groups(logGroupNamePrefix=a.log_prefix)["logGroups"]:
        rid = g["logGroupName"].removeprefix("/aws/bedrock-agentcore/runtimes/").rsplit("-", 1)[0]
        out.append({"kind": "log", "name": f"ロググループ {rid}", "run": None, "id": rid, "group": g["logGroupName"]})
    return out


def leftovers(a): return [f"{x['name']}" + (f" 実行 {x['run']}" if x["run"] else "") for x in inventory(a)]


def domain_taken(a):
    """同じドメインの発行元は、1つのアカウントに1つしか作れない。"""
    r = a.iam.list_workload_identity_providers(ResourceScope="ACCOUNT", MaxItems=1000)["WorkloadIdentityProviders"]
    return [f"発行元 {x['ProviderName']} が同じドメインを使っている" for x in r if x.get("WorkloadIdentityDomain") == a.domain and x["Arn"] != a.provider]


def steady(fn, codes, limit, pause):
    """作った直後や消した直後は、まだ反映されていないと断られることがある。その断られ方のときだけ、間をおいて呼び直す。"""
    t0 = time.time()
    while True:
        try:
            return fn()
        except ClientError as e:
            if k.code(e) not in codes or time.time() - t0 > limit:
                raise
            k.note(f"反映待ち（{k.code(e)}）"); time.sleep(pause)


def tools_missing():
    return [t for t in ("openfga", "cloudflared") if not shutil.which(t)]


def preflight(a, args):
    if miss := tools_missing():
        print("  - 要確認: まだ入っていない道具:", ", ".join(miss))
    ok = k.account_check(a.s, lambda: leftovers(a) + domain_taken(a))
    return ok and not miss


def check(a, args):
    left = leftovers(a)
    print("残り: なし" if not left else "残り:\n  - " + "\n  - ".join(left))
    return not left


def look(a, args):
    """見るだけ。何も作らず、何も消さない。"""
    print(f"アカウント: ********{a.account[-4:]}   リージョン: {a.region}")
    check(a, args)
    fs = sorted(pathlib.Path(".").glob("out*/*.json"))
    print("測った記録:", ", ".join(f.stem for f in fs) if fs else "まだない")
    if (f := pathlib.Path("out/first.json")).exists():
        print("  Aだけ許可したとき:", json.loads(f.read_text()).get("only_a_allowed"))
    if (f := pathlib.Path("log.txt")).exists():
        print("log.txtの最後:\n  " + "\n  ".join(f.read_text().splitlines()[-15:]))


def money(hours, vcpu, gb): return hours * (vcpu * VCPU_H + gb * GB_H)


def plan(a, args):
    if args.only_a:
        import why as w
        return w.plan(sys.modules[__name__], a, args)
    one = BASE + HELD + TAIL
    h = 2 * len(LEVERS) * REPS * (one + 60) / 3600
    print(f"""アカウント: ********{a.account[-4:]}   リージョン: {a.region}
作るもの: 名前の発行元（provider）1個、テンプレート1個、IAMロール1個、S3バケット1個、AgentCore Runtime 2個（最後に作り直しでもう1個）、ログ
手元のPC: 注文API、OpenFGA（メモリ上だけ）、Cloudflareの一時URL
測る回数: 止め方{len(LEVERS)}つ × {REPS}回、1回は約{one // 60 + 1}分。反映待ちを入れて全体で1時間半前後、{MAX_MEASURE_S // 60}分で打ち切り
費用の目安: エージェントが動くのは2つで延べ約{h:.1f}時間 → 約${money(h, .05, .5):.2f}
上限の目安: 延べ{MAX_AGENT_H}時間を2 vCPU、8 GBで使い切っても ${money(MAX_AGENT_H, 2, 8):.2f}（通算がここに届いたらスクリプトが止まる）""")


# ---- 作る ----------------------------------------------------------------
def build_zip():
    """Runtimeで動くLinux ARM用の部品を集めてzipにする。手元の環境には入れない。"""
    with tempfile.TemporaryDirectory() as tmp:
        out = pathlib.Path(tmp)
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--disable-pip-version-check", "--target", str(out), "--platform", "manylinux2014_aarch64",
                        "--python-version", "3.13", "--only-binary=:all:", "-r", str(HERE / "agent" / "requirements.txt")], check=True)
        shutil.copy(HERE / "agent" / "main.py", out / "main.py")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for f in sorted(out.rglob("*")):
                if f.is_file() and "__pycache__" not in f.parts:
                    i = zipfile.ZipInfo(str(f.relative_to(out)), (2026, 12, 31, 0, 0, 0))
                    i.external_attr, i.compress_type = (0o644 << 16), zipfile.ZIP_DEFLATED
                    z.writestr(i, f.read_bytes())
    return buf.getvalue()


def tags(): return [{"Key": TAG, "Value": k.load()["run"]}]


def make_provider(a, args):
    r = a.iam.create_workload_identity_provider(ProviderName=P, Scheme="SPIFFE", WorkloadIdentityDomain=a.domain, ResourceScope="ACCOUNT", Tags=tags())
    if not r.get("OutboundSigners", {}).get("OidcIssuerUri"):
        r = steady(lambda: a.iam.get_workload_identity_provider(WorkloadIdentityProviderArn=a.provider), k.GONE, 120, args.pause * 2)
    if r["Arn"] != a.provider or r["WorkloadIdentityDomain"] != a.domain:
        sys.exit("できた発行元が、頼んだものと違う。teardown --yes で消して、原因を確かめる")
    return r["OutboundSigners"]["OidcIssuerUri"]


def make_template(a, args):
    """AWSが用意した定義から作る。この方式では、定義と差し替える値のほかは渡せない。"""
    steady(lambda: a.iam.create_workload_identity_template(TemplateDefinition={"TemplateDefinitionArn": DEFINITION, "ReplacementValues": {
        "Name": {"Values": [P]}, "WorkloadIdentityProviderArn": {"Values": [a.provider]}}}, Tags=tags()),
        k.GONE | {"ConcurrentModification", "ConcurrentModificationException", "EntityAlreadyExists", "EntityAlreadyExistsException"}, 180, args.pause * 3)
    # 「誰を認めるか」のポリシーがないと、IDは1つも発行されない
    steady(lambda: a.iam.get_workload_identity_template_attestation_policy(WorkloadIdentityTemplateArn=a.template), k.GONE, 120, args.pause * 2)


def make_runtime(a, label, args):
    """ロールを作った直後は、まだ使えないと断られることがあるので、少し待って作り直す。"""
    t0 = time.time()
    while True:
        try:
            r = a.ctl.create_agent_runtime(
                agentRuntimeName=f"{N}_{label}", roleArn=f"arn:aws:iam::{a.account}:role/{a.role}", platformVersion="V2",
                agentRuntimeArtifact={"codeConfiguration": {"code": {"s3": {"bucket": a.bucket, "prefix": "agent.zip"}},
                                                            "runtime": "PYTHON_3_13", "entryPoint": ["main.py"]}},
                networkConfiguration={"networkMode": "PUBLIC"}, workloadIdentityTemplateArn=a.template,
                lifecycleConfiguration={"idleRuntimeSessionTimeout": 120, "maxLifetime": 1500}, tags={TAG: k.load()["run"]})
            break
        except ClientError as e:
            if k.code(e) not in ("ValidationException", "AccessDeniedException") or "role" not in str(e).lower() or time.time() - t0 > 120 * args.fast:
                raise
            k.note(f"ロールの反映待ち（{k.code(e)}）"); time.sleep(10 * args.fast)
    s = k.load(); s.setdefault("runtime_ids", []).append(r["agentRuntimeId"]); k.save(s)      # ログの持ち主を見分けるため
    return {"id": r["agentRuntimeId"], "arn": r["agentRuntimeArn"]}


def wait_ready(a, label, r, args):
    def state():
        g = a.ctl.get_agent_runtime(agentRuntimeId=r["id"])
        return g["status"] if "FAIL" not in g["status"] else f"{g['status']}: {g.get('failureReason', '')}"
    k.until(state, ("READY",), args.pause, 900)
    k.note(f"エージェント{label.upper()}ができた")


def setup(a, args):
    k.require_ok(a.account, args.confirmed)
    blob = build_zip(); k.note(f"zip {len(blob) / 1e6:.0f} MB")
    s = {"preflight": k.load()["preflight"], "run": f"{time.strftime('%m%d-%H%M%S')}-{secrets.token_hex(3)}"}   # 前の実行の記録は引き継がない
    k.save(s); k.note(f"実行 {s['run']}")
    s["issuer"], s["domain"] = make_provider(a, args), a.domain; k.save(s); k.note("発行元ができた")
    make_template(a, args); k.note("テンプレートができた")
    a.s3.create_bucket(Bucket=a.bucket, CreateBucketConfiguration={"LocationConstraint": a.region})
    a.s3.put_bucket_tagging(Bucket=a.bucket, Tagging={"TagSet": tags()})
    a.s3.put_public_access_block(Bucket=a.bucket, PublicAccessBlockConfiguration=dict(
        BlockPublicAcls=True, IgnorePublicAcls=True, BlockPublicPolicy=True, RestrictPublicBuckets=True))
    a.s3.put_object(Bucket=a.bucket, Key="agent.zip", Body=blob)
    a.iam.create_role(RoleName=a.role, Tags=tags(), AssumeRolePolicyDocument=k.policy(
        {"Effect": "Allow", "Principal": {"Service": "bedrock-agentcore.amazonaws.com"}, "Action": "sts:AssumeRole",
         "Condition": {"StringEquals": {"aws:SourceAccount": a.account},
                       "ArnLike": {"aws:SourceArn": f"arn:aws:bedrock-agentcore:{a.region}:{a.account}:*"}}}))
    lg = f"arn:aws:logs:{a.region}:{a.account}:log-group:"
    a.iam.put_role_policy(RoleName=a.role, PolicyName="agent", PolicyDocument=k.policy(
        k.allow("s3:GetObject", f"arn:aws:s3:::{a.bucket}/agent.zip"),
        k.allow(["logs:CreateLogGroup", "logs:DescribeLogStreams"], a_log := f"{lg}{a.log_prefix}*"),
        k.allow(["logs:CreateLogStream", "logs:PutLogEvents"], f"{a_log}:log-stream:*"),
        k.allow("sts:GetWebIdentityToken", "*") | {"Condition": {"ForAllValues:StringEquals": {"sts:IdentityTokenAudience": [AUD]},
                                                                 "Null": {"sts:IdentityTokenAudience": "false"}}}))
    time.sleep(args.pause * 5)
    agents = {label: make_runtime(a, label, args) for label in ("a" if args.only_a else "ab")}
    s = k.load(); s["agents"] = agents; k.save(s)
    for label, r in agents.items():
        wait_ready(a, label, r, args)
    print("準備ができた")


# ---- 手元のPCで動く側 ----------------------------------------------------------
class Local:
    """OpenFGA、注文API、一時URL。with を抜けると必ず止まる。"""
    def __init__(self, s, args): self.s, self.args, self.procs, self.api = s, args, [], None

    def __enter__(self):
        try:
            self.fga = self.start_fga()
            self.store = self.post("/stores", {"name": P})["id"]
            self.model = self.post(f"/stores/{self.store}/authorization-models", {"schema_version": "1.1", "type_definitions": [
                {"type": "agent"},
                {"type": "tool", "relations": {"allowed_agent": {"this": {}}},
                 "metadata": {"relations": {"allowed_agent": {"directly_related_user_types": [{"type": "agent"}]}}}}]})["authorization_model_id"]
            self.key = secrets.token_urlsafe(32)
            self.api = api.Api(self.verifier(), self.fga, self.store, self.model, self.key)
            self.url = self.tunnel()
            return self
        except BaseException:
            self.__exit__(); raise

    def __exit__(self, *a):
        for p in self.procs:
            p.terminate()
        for p in self.procs:
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()
        if self.api:
            self.api.close()
        k.note("一時URL、API、OpenFGAを止めた")

    def verifier(self): return api.Verifier(self.s["issuer"], AUD, self.s["domain"])

    def start_fga(self):
        ports = []
        for _ in range(2):                               # 空いている番号を借りる
            with socket.socket() as x:
                x.bind(("127.0.0.1", 0)); ports.append(x.getsockname()[1])
        base = f"http://127.0.0.1:{ports[0]}"
        self.procs.append(subprocess.Popen(["openfga", "run", "--playground-enabled=false", "--metrics-enabled=false", "--http-addr", f"127.0.0.1:{ports[0]}",
                                            "--grpc-addr", f"127.0.0.1:{ports[1]}"], stdout=open("openfga.log", "w"), stderr=subprocess.STDOUT))
        for _ in range(60):
            if self.procs[-1].poll() is not None:
                sys.exit("OpenFGAが起動しない。openfga.log を見る")
            try:
                urllib.request.urlopen(base + "/healthz", timeout=2).read(); return base
            except (urllib.error.URLError, OSError):
                time.sleep(.5)
        sys.exit("OpenFGAが30秒たっても応えない")

    def post(self, path, body):
        r = urllib.request.Request(self.fga + path, json.dumps(body).encode(), {"Content-Type": "application/json"})
        with urllib.request.urlopen(r, timeout=10) as f:
            return json.load(f)

    def tunnel(self):
        """Cloudflareの、アカウントの要らない一時URL。手元に自分の設定ファイルがあっても読ませない。"""
        pathlib.Path("cloudflared-empty.yml").write_text("")
        log = pathlib.Path("cloudflared.log")
        self.procs.append(subprocess.Popen(["cloudflared", "tunnel", "--config", "cloudflared-empty.yml", "--no-autoupdate",
                                            "--url", f"http://127.0.0.1:{self.api.port}"], stdout=log.open("w"), stderr=subprocess.STDOUT))
        for _ in range(60):
            if m := re.search(r"https://(?!api\.)[a-z0-9-]+\.trycloudflare\.com", log.read_text()):
                break
            if self.procs[-1].poll() is not None:
                sys.exit("cloudflaredが終わった。cloudflared.log を見る")
            time.sleep(1)
        else:
            sys.exit("一時URLが60秒たっても出ない。cloudflared.log を見る")
        time.sleep(8)                                    # 早く引くと「まだ無い」が手元のPCに覚えられるため
        ctx = ssl.create_default_context(cafile=certifi.where())
        for _ in range(24):
            try:
                q = urllib.request.Request(m[0] + "/healthz", headers={"X-Run-Key": self.key, "User-Agent": "iam-agents-poc/1"})
                urllib.request.urlopen(q, timeout=10, context=ctx).read(); k.note("一時URLがつながった"); return m[0]
            except (urllib.error.URLError, OSError):
                time.sleep(5)
        sys.exit("一時URLにつながらない。cloudflared.log を見る")

    def grant(self, sub, on=True):
        t = {"user": "agent:" + api.agent_id(sub, self.s["domain"]), "relation": "allowed_agent", "object": f"tool:{api.TOOL}"}
        self.post(f"/stores/{self.store}/write", {"writes" if on else "deletes": {"tuple_keys": [t]}})


# ---- 測る ----------------------------------------------------------------
def used(seconds=0):
    """エージェントが動いた時間の通算（時間）。"""
    h = (json.loads(USAGE.read_text())["agent_h"] if USAGE.exists() else 0) + seconds / 3600
    if seconds:
        USAGE.write_text(json.dumps({"agent_h": h}))
    return h


class Bench:
    def __init__(self, a, args, local, s):
        self.a, self.args, self.local, self.s, self.live, self.t0 = a, args, local, s, [], time.time()

    def call(self, label, do, run="-", session=None, **extra):
        sid = session or f"{do}-{uuid.uuid4()}"
        p = {"do": do, "agent": label, "run": run, "api": self.local.url, "key": self.local.key, "audience": AUD, "region": self.a.region, "fresh_life": FRESH, **extra}
        r = self.a.run.invoke_agent_runtime(agentRuntimeArn=self.s["agents"][label]["arn"], runtimeSessionId=sid, contentType="application/json",
                                            accept="application/json", payload=json.dumps(p).encode())
        self.live.append((label, sid, time.time()))
        return json.loads(r["response"].read())

    def stop_all(self, only=None):
        """動かしたセッションを止め、動いた時間を足す。もう終わっているものは無視する。onlyがあれば、そのセッションだけ。"""
        now = time.time()
        going, self.live = [x for x in self.live if only in (None, x[1])], [x for x in self.live if only not in (None, x[1])]
        for label, sid, t in going:
            used(now - t)
            try:
                self.a.run.stop_runtime_session(agentRuntimeArn=self.s["agents"][label]["arn"], runtimeSessionId=sid)
            except ClientError as e:
                if k.code(e) not in k.GONE | {"AccessDeniedException", "ConflictException"}:
                    k.note(f"セッションを止められない（{k.code(e)}）。待機2分で消える")

    def budget(self, need_s=0):
        if time.time() - self.t0 + need_s > MAX_MEASURE_S or used() + len(self.s["agents"]) * need_s / 3600 > MAX_AGENT_H:
            sys.exit("時間か費用の上限に届くので、ここで止める。できた分は out に残っている")

    def ready(self, labels="ab"):
        """全員がトークンを取れるまで待つ。3回続けて取れたら始める。"""
        t0, good = time.time(), 0
        while good < 3:
            if time.time() - t0 > READY:
                sys.exit("設定を戻しても、トークンを取れるようにならない")
            self.budget()
            try:
                got = {x: self.call(x, "whoami") for x in labels}
                bad = [g["error"] for g in got.values() if "error" in g]
            except ClientError as e:
                bad = [k.code(e)]
            except k.DROPPED as e:
                bad = [type(e).__name__]
            finally:
                self.stop_all()
            good = 0 if bad else good + 1
            if bad:
                k.note(f"反映待ち（{bad[0]}）"); time.sleep(10 * self.args.fast)
        return got

    # 止め方ごとの「止める」と「戻す」
    def stop(self, lever):
        if lever == "openfga":
            self.local.grant(self.s["agents"]["a"]["sub"], on=False)
        elif lever == "deny":
            self.a.iam.put_role_policy(RoleName=self.a.role, PolicyName="stop-a", PolicyDocument=k.policy(
                {"Effect": "Deny", "Action": "*", "Resource": "*", "Condition": {"StringEquals": {
                    "aws:OriginIdentity/Subject": self.s["agents"]["a"]["sub"], "aws:OriginIdentity/Issuer": self.a.provider}}}))
        else:
            self.a.iam.delete_workload_identity_template(WorkloadIdentityTemplateArn=self.a.template)

    def restore(self, lever):
        if lever == "openfga":
            self.local.grant(self.s["agents"]["a"]["sub"])
        elif lever == "deny":
            self.a.iam.delete_role_policy(RoleName=self.a.role, PolicyName="stop-a"); time.sleep(SETTLE * self.args.fast)
        else:
            make_template(self.a, self.args); time.sleep(SETTLE * self.args.fast)

    def one(self, lever, rep):
        run = f"{lever}-{rep}"
        self.budget(WARM + BASE + HELD + TAIL)
        self.ready()
        seconds = BASE + HELD + TAIL + 30 * self.args.fast
        held = {}
        for x in "ab":
            held[x] = self.call(x, "loop", run, seconds=seconds, every=EVERY, held_life=HELD)
            if "error" in held[x]:
                sys.exit(f"{run}: 始められない（{held[x]['error']}）")
        t = time.time()
        want = {(x, kind) for x in "ab" for kind in ("held", "fresh")}
        while {(e["agent"], e["kind"]) for e in self.local.api.of(run) if e["openfga"]} != want:
            if time.time() - t > WARM:
                sys.exit(f"{run}: 全員の呼び出しが通るところまで行かない")
            time.sleep(.2)
        time.sleep(BASE)
        before = time.time(); self.stop(lever); after = time.time()
        k.note(f"{run}: 止めた（{LABEL[lever]}、操作に{after - before:.1f}秒）")
        end = max(h["held_exp"] for h in held.values()) + TAIL
        time.sleep(max(0, end - time.time()))
        self.stop_all()
        r = {"run": run, "lever": lever, "rep": rep, "stop_call_s": round(after - before, 2),
             **analyse(self.local.api.of(run), after, held), "events": timeline(self.local.api.of(run), after)}
        store(self.a, f"run-{run}.json", r)              # 戻すのに失敗しても結果は残す
        self.restore(lever)


def rel(t, t0): return None if t is None else round(t - t0, 1)


def analyse(events, t0, held):
    """止める操作が終わった時刻をt0として、最後に通った時刻と、そのあと初めて断られた時刻。"""
    out = {"agents": {}}
    for x in "ab":
        o = out["agents"][x] = {"held_expires_s": rel(held[x]["held_exp"], t0), "last_seen_s": rel(max((e["t"] for e in events if e["agent"] == x), default=None), t0)}
        for kind in ("held", "fresh"):
            es = sorted((e for e in events if e["agent"] == x and e["kind"] == kind), key=lambda e: e["t"])
            for mode in ("token_only", "openfga"):
                pre = [e for e in es if e["t"] <= t0]; post = [e for e in es if e["t"] > t0]
                last = max((e["t"] for e in post if e[mode]), default=None)
                ng = [e for e in post if not e[mode]]
                stopped = [e for e in ng if last is None or e["t"] > last]
                o[f"{kind}/{mode}"] = {
                    "clean_before": bool(pre) and all(e[mode] for e in pre[1:]), "last_ok_s": rel(last, t0),
                    "stopped_s": rel(stopped[0]["t"], t0) if stopped else None, "why": stopped[0]["why"] if stopped else None,
                    "flips": sum(1 for p, q in zip(post, post[1:]) if p[mode] != q[mode])}
    skew = [e["t"] - e["iat"] for e in events if e["kind"] == "fresh" and "iat" in e]
    out["receive_minus_iat_s"] = round(st.median(skew), 2) if skew else None     # 通信時間と手元の時計のずれの合計
    return out


def timeline(events, t0):
    return [{"t": rel(e["t"], t0), **{x: e[x] for x in ("agent", "kind", "seq", "token_only", "openfga", "why")}} for e in events]


def out_dir():
    OUT.mkdir(exist_ok=True); return OUT


def store(a, name, data):
    """アカウント番号は伏せて残す。"""
    (out_dir() / name).write_text(json.dumps(data, indent=2, ensure_ascii=False).replace(a.account, "111122223333"))


def tidy(a, args):
    """前の回が途中で終わっていたら、止めるための設定を外してから始める。"""
    left = []
    k.exists(left, "拒否の設定", a.iam.get_role_policy, RoleName=a.role, PolicyName="stop-a")
    if left:
        k.quiet("前の回の拒否の設定", a.iam.delete_role_policy, RoleName=a.role, PolicyName="stop-a")
    left = []
    k.exists(left, "テンプレート", a.iam.get_workload_identity_template, WorkloadIdentityTemplateArn=a.template)
    if not left:
        make_template(a, args); k.note("前の回で消えたテンプレートを作り直した")


def measure(a, args):
    s = k.load()
    if len(s.get("agents", {})) != 2 or "issuer" not in s:
        sys.exit("先に setup を終わらせる")
    if miss := tools_missing():
        sys.exit("入っていない: " + ", ".join(miss))
    done = {r["run"] for f in out_dir().glob("run-*.json") if (r := json.loads(f.read_text()))}
    with Local(s, args) as local:
        b = Bench(a, args, local, s)
        try:
            tidy(a, args)
            who = b.ready()
            if who["a"]["iss"].rstrip("/") != s["issuer"].rstrip("/"):
                sys.exit("トークンの発行元が、AWSの設定で見た発行元と違う。ここで止める")
            local.api.verify.issuer = who["a"]["iss"]
            keys = local.api.verify.keys.load()
            k.note("公開されている鍵: " + ", ".join(f"{x.get('kty')}/{x.get('alg', '-')}/{x.get('use', '-')}" for x in keys))
            for x in "ab":
                s["agents"][x]["sub"] = who[x]["sub"]
            k.save(s)
            if who["a"]["sub"] == who["b"]["sub"]:
                sys.exit("AとBのIDが同じ。前提が違うので止める")
            # 1. 同じロールの2つを、Aだけ通せるか
            local.grant(who["a"]["sub"])
            first = {x: b.call(x, "once", "first").get("status") for x in "ab"}; b.stop_all()
            k.note(f"Aだけ許可: A={first['a']} B={first['b']}")
            store(a, "first.json", {"who": who, "only_a_allowed": first, "events": [
                {x: e.get(x) for x in ("agent", "token_only", "openfga", "why")} for e in local.api.of("first")]})
            if first != {"a": 200, "b": 403}:
                sys.exit("Aだけ通る形にならない。ここで止める")
            local.grant(who["b"]["sub"])
            # 2. 止め方ごとに測る。テンプレートは、消したあと元に戻らないおそれがあるので最後にまとめる
            order = [(lever, rep) for rep in range(1, REPS + 1) for lever in LEVERS[:2]] + [(LEVERS[2], rep) for rep in range(1, REPS + 1)]
            for lever, rep in order:
                if f"{lever}-{rep}" not in done:
                    b.one(lever, rep)
            # 3. 同じ名前で作り直したAは、前の許可で通るか
            if not (out_dir() / "recreated.json").exists():
                b.ready(); old = s["agents"]["a"]
                a.ctl.delete_agent_runtime(agentRuntimeId=old["id"]); wait_gone(a, [old["id"]], args)
                r = make_runtime(a, "a", args); s = b.s = k.load(); s["agents"]["a"] = r; k.save(s); wait_ready(a, "a", r, args)
                new = b.ready("a")["a"]
                status = b.call("a", "once", "recreated").get("status")
                store(a, "recreated.json", {"old": old["sub"], "new": new["sub"], "same_id": old["sub"] == new["sub"], "status_with_old_permission": status})
                k.note(f"作り直したA: IDは{'同じ' if old['sub'] == new['sub'] else '変わった'}、前の許可では {status}")
                s["agents"]["a"]["sub"] = new["sub"]; k.save(s)
        finally:
            b.stop_all()
    report(a, args)


def why(a, args):
    import why as w
    w.measure(sys.modules[__name__], a, args)


def report(a, args):
    """結果を表にする。秒は、止める操作が終わってから。"""
    runs = sorted((json.loads(f.read_text()) for f in out_dir().glob("run-*.json")), key=lambda r: (LEVERS.index(r["lever"]), r["rep"]))
    lines = ["| 止め方 | 回 | エージェント | トークン | 判定 | 最後に通った秒 | 断られ始めた秒 | 理由 | 備考 |", "|---|---|---|---|---|---|---|---|---|"]
    for r in runs:
        for x, o in r["agents"].items():
            for kind in ("held", "fresh"):
                for mode in ("token_only", "openfga"):
                    c = o[f"{kind}/{mode}"]
                    memo = "、".join(filter(None, ["" if c["clean_before"] else "止める前にも失敗あり", f"揺れ{c['flips']}回" if c["flips"] > 1 else "",
                                                  f"期限は{o['held_expires_s']}秒" if kind == "held" else ""]))
                    show = lambda v, none: none if v is None else v
                    lines.append(f"| {LABEL[r['lever']]} | {r['rep']} | {x.upper()} | {'発行済み' if kind == 'held' else '毎回取り直す'} | {mode} | "
                                 f"{show(c['last_ok_s'], '一度も通らず')} | {show(c['stopped_s'], '断られず')} | {c['why'] or ''} | {memo} |")
    text = f"記録: {len(runs)}回分  呼ぶ間隔は{EVERY}秒なので、秒数にはその分の幅がある\n\n" + "\n".join(lines) + "\n"
    (out_dir() / "summary.md").write_text(text); print(text)
    print(f"エージェントが動いた時間の通算: {used():.2f}時間")


# ---- 片付け ----------------------------------------------------------------
def wait_gone(a, ids, args):
    def state():
        left = [r for r in a.runtimes() if r["agentRuntimeId"] in ids]
        return left[0]["status"] if left else "GONE"
    k.until(state, ("GONE",), args.pause, 900, bad=("DELETE_FAILED",))


def teardown(a, args):
    """この実行が作った物だけを消す。ほかの実行の物は、--leftovers を付けたときだけ消す。"""
    s = k.load(); run, ids = s.get("run"), set(s.get("runtime_ids", []))
    own = lambda x: args.leftovers or bool(run and x["run"] == run) or x.get("id") in ids
    found = inventory(a)
    for x in found:
        if not own(x):
            print(f"  触らない: {x['name']}（{'実行 ' + x['run'] if x['run'] else '番号なし'}。この実行が作った物ではない）")
    mine = {x["kind"]: x for x in found if own(x)}
    rs = [x for x in found if x["kind"] == "runtime" and own(x)]
    for x in rs:
        if x["status"] != "DELETING":
            k.quiet(x["name"], steady, lambda: a.ctl.delete_agent_runtime(agentRuntimeId=x["id"]), {"ConflictException"}, 600, args.pause * 3)  # 作っている途中は消せない
    if rs:
        print("  Runtimeが消えるのを待っています（数分かかることがあります）", flush=True)
        wait_gone(a, [x["id"] for x in rs], args)
    if "template" in mine:
        k.quiet("テンプレート", a.iam.delete_workload_identity_template, WorkloadIdentityTemplateArn=a.template)
    if "provider" in mine:
        delete_provider(a, args)
    if "role" in mine:
        for name in ("stop-a", "agent"):
            k.quiet(f"ポリシー {name}", a.iam.delete_role_policy, RoleName=a.role, PolicyName=name)
        k.quiet("IAMロール", a.iam.delete_role, RoleName=a.role)
    if "bucket" in mine:
        k.quiet("agent.zip", a.s3.delete_object, Bucket=a.bucket, Key="agent.zip")
        k.quiet("S3バケット", a.s3.delete_bucket, Bucket=a.bucket)
    for x in inventory(a):                              # ログは最後に書かれることがあるので、見直してから
        if x["kind"] == "log" and own(x):
            k.quiet(x["name"], a.logs.delete_log_group, logGroupName=x["group"])
    left = inventory(a); mine = [x["name"] for x in left if own(x)]
    print("残り: なし" if not left else "残り:\n  - " + "\n  - ".join(x["name"] + ("" if own(x) else "（ほかの実行の物。触っていない）") for x in left))
    if not mine and k.STATE.exists():
        k.STATE.rename(f"state.done-{int(time.time())}.json")
    return not mine


def delete_provider(a, args):
    for i in range(6):                                  # 直前に消したテンプレートが、まだあると見えることがある
        try:
            task = a.iam.delete_workload_identity_provider(WorkloadIdentityProviderArn=a.provider)["DeletionTaskId"]
            k.until(lambda: a.iam.get_workload_identity_provider_deletion_status(DeletionTaskId=task)["Status"], ("SUCCEEDED",), args.pause, 600)
            print("  消した: 発行元（provider）"); return
        except ClientError as e:
            if k.code(e) in k.GONE:
                print("  無し: 発行元（provider）"); return
            if not any(x in k.code(e) for x in ("Conflict", "ConcurrentModification")) or i == 5:
                print("  !! 失敗", k.code(e), ": 発行元（provider）"); return
            time.sleep(args.pause * 5)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("cmd", choices=["preflight", "plan", "setup", "measure", "report", "teardown", "check", "look", "why"])
    p.add_argument("--profile", help="AWS CLIのプロファイル名"); p.add_argument("--region", default="ap-northeast-1")
    p.add_argument("--yes", action="store_true"); p.add_argument("--confirmed", action="store_true")
    p.add_argument("--only-a", action="store_true", help="whyのために、エージェントをAだけにする（planとsetup）")
    p.add_argument("--leftovers", action="store_true", help="前の実行の残りも消す（teardownだけ）")
    p.add_argument("--pause", type=float, default=3); p.add_argument("--fast", type=float, default=1, help=argparse.SUPPRESS)
    args = p.parse_args(argv)
    if args.cmd in ("setup", "measure", "teardown", "why") and not args.yes:
        sys.exit(f"{args.cmd} には --yes が必要")
    try:
        ok = globals()[args.cmd](Aws(boto3.Session(profile_name=args.profile or None), args.region), args)
    except ClientError as e:                             # 画面には要点だけ。全文はlog.txtに残す
        with open("log.txt", "a") as f:
            f.write(re.sub(r"\d{12}", "111122223333", traceback.format_exc()).replace(str(pathlib.Path.home()), "~"))
        sys.exit(re.sub(r"\d{12}", "111122223333", f"!! AWSに断られた: {e.operation_name} / {k.code(e)} / {e.response['Error'].get('Message', '')}"))
    if ok is False:
        sys.exit(3)


if __name__ == "__main__":
    main()

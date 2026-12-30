#!/usr/bin/env python3
"""Lambda MicroVMs: 止めて再開するのに何秒かかるか。メモリの量で変わるか。

  python poc.py preflight → plan → setup --yes → measure --yes（または fresh --yes）→ teardown --yes → check
"""
import argparse, io, json, pathlib, re, statistics as st, sys, time, urllib.error, urllib.request, zipfile, datetime as dt
import boto3
from botocore.exceptions import ClientError
import kitbase as k

P = "mvm-resume-poc"
MEMORY_MB, LIFE_S = 2048, 3600           # 消し忘れても1時間でAWS側が終わらせる
SIZES, CYCLES, FRESH = (0, 512, 1024), 10, 10
TRIES, RETRY_WAIT = 5, 3                 # 失敗したら3秒おいて、最初の1回を含めて5回まで
HERE = pathlib.Path(__file__).parent
# 東京（ap-northeast-1）のARMの単価。AWSの公開の価格表（2026-12-10版）で確認。STOREは1GB・1時間
VCPU_S, GB_S, W_GB, R_GB, STORE = .0000322421, .0000042688, .0046556039, .0018548941, .0001333333


class Aws:
    def __init__(self, s, region):
        self.s, self.region = s, region
        c = lambda n: s.client(n, region_name=region)
        self.sts, self.iam, self.s3, self.mv, self.logs = map(c, ("sts", "iam", "s3", "lambda-microvms", "logs"))
        self.account = self.sts.get_caller_identity()["Account"]
        self.bucket, self.role = f"{P}-{self.account}-{region}", f"{P}-build"
        self.image = f"arn:aws:lambda:{region}:{self.account}:microvm-image:{P}"

    def vms(self):
        out, kw = [], {}
        while True:
            r = self.mv.list_microvms(**kw)
            out += [m for m in r["items"] if m["imageArn"] == self.image and m["state"] != "TERMINATED"]
            if not r.get("nextToken"):
                return out
            kw = {"nextToken": r["nextToken"]}


def leftovers(a):
    left = [f"MicroVM {m['microvmId']} ({m['state']})" for m in a.vms()]
    try:                                 # 消えた後もDELETEDとして見えることがある
        if (x := a.mv.get_microvm_image(imageIdentifier=a.image)["state"]) != "DELETED":
            left.append(f"イメージ（{x}）")
    except ClientError as e:
        if k.code(e) not in k.GONE:
            left.append(f"イメージ（確かめられない: {k.code(e)}）")
    k.exists(left, "S3バケット", a.s3.head_bucket, Bucket=a.bucket)
    k.exists(left, "IAMロール", a.iam.get_role, RoleName=a.role)
    if a.logs.describe_log_groups(logGroupNamePrefix=f"/aws/lambda-microvms/{P}")["logGroups"]:
        left.append("ロググループ")
    return left


def preflight(a, args): return k.account_check(a.s, lambda: leftovers(a))
def check(a, args): return k.finish(leftovers(a))


def plan(a, args):
    n, gb = len(SIZES) * CYCLES, 4       # スナップショットの大きさは不明なので4GBと多めに置く
    snap = n * gb * (W_GB + R_GB) + (FRESH + 1) * gb * R_GB
    extra = FRESH * gb * (W_GB + 2 * R_GB)
    run, keep = 3600 * (VCPU_S + 2 * GB_S), gb * STORE * 24 * 7
    print(f"""アカウント: ********{a.account[-4:]}   リージョン: {a.region}
作るもの: S3バケット1個、IAMロール1個、MicroVMのイメージ1個（ビルドで1回）、MicroVM のべ{FRESH + 1}台（同時に1台）、ログ
回数: 停止と再開 {n}回、新しい起動 {FRESH}回
費用の目安: 動作1時間 ${run:.2f} + スナップショットの読み書き ${snap:.2f} + イメージ保存1週間 ${keep:.2f} = ${run + snap + keep:.2f}
追加測定（fresh）は、起動と停止と再開を{FRESH}台で1回ずつ。スナップショットの読み書きが別に ${extra:.2f}
（東京の単価。スナップショットの実際の大きさは未確認で、4GBと多めに置いた）""")


def setup(a, args):
    k.require_ok(a.account, args.confirmed)
    s = k.load(); s["started"] = True; k.save(s)
    loc = {} if a.region == "us-east-1" else {"CreateBucketConfiguration": {"LocationConstraint": a.region}}
    a.s3.create_bucket(Bucket=a.bucket, **loc)
    a.s3.put_public_access_block(Bucket=a.bucket, PublicAccessBlockConfiguration=dict(
        BlockPublicAcls=True, IgnorePublicAcls=True, BlockPublicPolicy=True, RestrictPublicBuckets=True))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for f in ("app.py", "Dockerfile"):
            z.write(HERE / "app" / f, f)
    a.s3.put_object(Bucket=a.bucket, Key="app.zip", Body=buf.getvalue())
    a.iam.create_role(RoleName=a.role, AssumeRolePolicyDocument=k.policy(
        {"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"}))
    a.iam.put_role_policy(RoleName=a.role, PolicyName="build", PolicyDocument=k.policy(
        k.allow("s3:GetObject", f"arn:aws:s3:::{a.bucket}/app.zip"),
        k.allow(["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"],
                f"arn:aws:logs:{a.region}:{a.account}:log-group:/aws/lambda-microvms/{P}*")))
    time.sleep(args.pause * 5)           # IAMの反映待ち
    t0 = time.time()
    a.mv.create_microvm_image(
        name=P, codeArtifact={"uri": f"s3://{a.bucket}/app.zip"}, buildRoleArn=f"arn:aws:iam::{a.account}:role/{a.role}",
        baseImageArn=f"arn:aws:lambda:{a.region}:aws:microvm-image:al2023-1",
        cpuConfigurations=[{"architecture": "ARM_64"}], resources=[{"minimumMemoryInMiB": MEMORY_MB}])
    k.until(lambda: a.mv.get_microvm_image(imageIdentifier=a.image)["state"], ("CREATED",), args.pause, 1200)
    s["build_seconds"] = round(time.time() - t0); k.save(s)
    print("イメージができた。秒:", s["build_seconds"])


def mask(x):
    """記録に残す前に、ARN、アカウント番号、メールアドレスを伏せる。"""
    x = re.sub(r"arn:aws[\w-]*:[^\s\"',}]+", "<ARN>", str(x))
    return re.sub(r"[\w.+-]+@[\w-]+\.[\w.]+", "<MAIL>", re.sub(r"(?<!\d)\d{12}(?!\d)", "<ACCOUNT>", x))


class Vm:
    def __init__(self, a, args):
        self.a, self.args, self.errors = a, args, []
        conn = f"arn:aws:lambda:{a.region}:aws:network-connector:aws-network-connector:"
        self.t0 = time.perf_counter()
        r = a.mv.run_microvm(imageIdentifier=a.image, ingressNetworkConnectors=[conn + "HTTP_INGRESS"],
                             maximumDurationInSeconds=LIFE_S, logging={"disabled": {}},
                             idlePolicy={"autoResumeEnabled": True, "maxIdleDurationSeconds": 1800, "suspendedDurationSeconds": 1800})
        self.id, self.host = r["microvmId"], r["endpoint"]

    def state(self): return self.a.mv.get_microvm(microvmIdentifier=self.id)["state"]

    def ready(self):
        k.until(self.state, ("RUNNING",), .1 * self.args.fast, 120, bad=("TERMINATED",))
        t = self.a.mv.create_microvm_auth_token(microvmIdentifier=self.id, expirationInMinutes=60,
                                                allowedPorts=[{"port": 8080}])["authToken"]
        self.token = t.get("X-aws-proxy-auth") or next(iter(t.values()))
        _, _, self.ready_failures = self.ask("/ping", "起動後")
        return time.perf_counter() - self.t0

    def get(self, path):
        q = urllib.request.Request(f"https://{self.host}{path}", headers={"X-aws-proxy-auth": self.token})
        t = time.perf_counter()
        with urllib.request.urlopen(q, timeout=120) as r:
            body = json.loads(r.read())
        return body, time.perf_counter() - t

    def ask(self, path, when):
        """getと同じ。失敗したら応答とMicroVMの状態を記録して、少し待ってやり直す。
        返すのは (本文, 最初に送ってから通るまでの秒, 失敗した回数)。失敗0回なら秒はgetの値そのもの。"""
        t0 = time.perf_counter()
        for n in range(1, TRIES + 1):
            t = time.perf_counter()
            try:
                body, sec = self.get(path)
                return body, (sec if n == 1 else time.perf_counter() - t0), n - 1
            except OSError as e:                         # HTTPError、URLError、切断、時間切れ
                x = {"when": when, "path": path, "try": n, "after_s": round(time.perf_counter() - t, 3), "error": mask(repr(e))}
                if isinstance(e, urllib.error.HTTPError):
                    x |= {"status": e.code, "headers": {h: mask(v) for h, v in e.headers.items()},
                          "body": mask(e.read(2000).decode(errors="replace"))}
                try:
                    m = self.a.mv.get_microvm(microvmIdentifier=self.id)
                    x |= {"vm_state": m["state"], "vm_state_reason": mask(m.get("stateReason", ""))}
                except ClientError as g:
                    x["vm_state"] = f"読めない（{k.code(g)}）"
                self.errors.append(x); print("  !! 失敗:", json.dumps(x, ensure_ascii=False))
                if n == TRIES:
                    raise
                time.sleep(RETRY_WAIT * self.args.fast)

    def suspend(self):
        t = time.perf_counter()
        self.a.mv.suspend_microvm(microvmIdentifier=self.id)
        k.until(self.state, ("SUSPENDED",), .1 * self.args.fast, 300, bad=("TERMINATED",))
        return time.perf_counter() - t

    def stop(self): k.quiet("MicroVM", self.a.mv.terminate_microvm, microvmIdentifier=self.id)


def summary(xs):
    xs = sorted(xs)
    if not xs:
        return {"n": 0}
    return {"n": len(xs), "min": round(xs[0], 3), "median": round(st.median(xs), 3), "max": round(xs[-1], 3)}


def measure(a, args):
    """1回ごとに保存する。最初の停止と再開も含め、再試行しても通らなければそこで止まる。"""
    rows, fresh, errors = [], [], []
    pathlib.Path("results").mkdir(exist_ok=True)
    f = pathlib.Path("results") / f"{dt.datetime.now():%Y%m%d-%H%M%S}.json"

    def store(done=False):
        ok = lambda mb: [r for r in rows if r["mb"] == mb and not r["failures"]]
        ng = lambda mb: [r for r in rows if r["mb"] == mb and r["failures"]]
        f.write_text(json.dumps({
            "complete": done, "region": a.region, "memory_mb": MEMORY_MB, "build_seconds": k.load().get("build_seconds"),
            "first_request_after_suspend_s": {mb: summary([r["first_s"] for r in ok(mb)]) for mb in SIZES},      # 1回目で通った回だけ
            "recovered_after_failure_s": {mb: summary([r["recovered_s"] for r in ng(mb)]) for mb in SIZES},      # 待ち時間も含む
            "failed_tries": {mb: sum(r["failures"] for r in ng(mb)) for mb in SIZES},
            "suspend_s": {mb: summary([r["suspend_s"] for r in rows if r["mb"] == mb]) for mb in SIZES},
            "warm_s": summary([r["warm_s"] for r in rows if "warm_s" in r]),
            "fresh_run_to_first_response_s": summary([x["s"] for x in fresh if not x["failures"]]),
            "fresh": fresh, "rows": rows, "errors": errors}, indent=2, ensure_ascii=False))
    vm = Vm(a, args); vm.errors = errors
    try:
        vm.ready()
        for mb in SIZES:
            before = vm.ask(f"/fill?mb={mb}", "メモリを抱えさせる")[0]
            for i in range(CYCLES):
                sus = vm.suspend(); time.sleep(3 * args.fast)
                _, sec, bad = vm.ask("/ping", f"再開 {mb}MB #{i + 1}")      # 止まっているところへの最初の1回 = 再開込み
                rows.append({"mb": mb, "cycle": i + 1, "suspend_s": sus, "failures": bad,
                             "first_s": None if bad else sec, "recovered_s": sec if bad else None}); store()
                warm = rows[-1]["warm_s"] = st.median(vm.ask("/ping", "ふだん")[1] for _ in range(5)); store()
                print(f"  {mb:4}MB #{i + 1:2}  停止 {sus:.2f}s  " + (f"{bad}回失敗してから通るまで" if bad else "再開込みの1回目")
                      + f" {sec:.3f}s  ふだん {warm:.3f}s")
            after = vm.ask("/digest", "状態の確認")[0]
            same = all(before[x] == after[x] for x in ("sha256", "pid", "started")) and after["count"] == before["count"] + 1
            print(f"  {mb}MB: 状態は{'残っていた' if same else '変わった !!'}"); rows[-1]["state_kept"] = same; store()
    finally:
        vm.stop(); store()
    for i in range(FRESH):
        v = Vm(a, args); v.errors = errors
        try:
            sec = v.ready(); fresh.append({"s": sec, "failures": v.ready_failures})
            print(f"  新しい起動 #{i + 1:2}  {sec:.3f}s  失敗 {v.ready_failures}回")
        finally:
            v.stop(); store()
    store(True); print("保存した:", f)


def fresh(a, args):
    """追加の測定。新しく10台起動し、それぞれ1回だけ止めて再開する。同時に1台。失敗した台は記録して次へ進む。"""
    vms, errors = [], []
    pathlib.Path("results").mkdir(exist_ok=True)
    f = pathlib.Path("results") / f"{dt.datetime.now():%Y%m%d-%H%M%S}-fresh.json"

    def store(done=False):
        good = [x for x in vms if x.get("resume_failures") == 0]
        f.write_text(json.dumps({
            "complete": done, "region": a.region, "memory_mb": MEMORY_MB, "build_seconds": k.load().get("build_seconds"),
            "launches": len(vms), "launch_failed": sum("ready_s" not in x for x in vms),
            "fresh_run_to_first_response_s": summary([x["ready_s"] for x in vms if x.get("ready_failures") == 0]),
            "first_resume_ok_at_once_s": summary([x["resume_s"] for x in good]),
            "first_resume_needed_retry": sum(x.get("resume_failures", 0) > 0 for x in vms),
            "vms": vms, "errors": errors}, indent=2, ensure_ascii=False))
    for i in range(FRESH):
        x, v = {"n": i + 1}, None
        vms.append(x)
        try:
            v = Vm(a, args); v.errors = errors
            sec = v.ready(); x |= {"ready_s": sec, "ready_failures": v.ready_failures}
            x["suspend_s"] = v.suspend(); time.sleep(3 * args.fast)
            _, sec, bad = v.ask("/ping", f"{i + 1}台目の最初の再開")
            x |= {"resume_s": sec, "resume_failures": bad}
        except (SystemExit, OSError, ClientError) as e:
            x["error"] = mask(repr(e))
            if v:
                try:
                    m = a.mv.get_microvm(microvmIdentifier=v.id)
                    x |= {"vm_state": m["state"], "vm_state_reason": mask(m.get("stateReason", ""))}
                except ClientError as g:
                    x["vm_state"] = f"読めない（{k.code(g)}）"
        finally:
            if v:
                v.stop()
            store(); print(" ", json.dumps(x, ensure_ascii=False))
    store(True); print("保存した:", f)


def teardown(a, args):
    for m in a.vms():
        k.quiet("MicroVM", a.mv.terminate_microvm, microvmIdentifier=m["microvmId"])
    for _ in range(60):
        if not a.vms():
            break
        time.sleep(args.pause)
    k.quiet("イメージ", a.mv.delete_microvm_image, imageIdentifier=a.image)

    def image():
        try:
            return a.mv.get_microvm_image(imageIdentifier=a.image)["state"]
        except ClientError as e:
            if k.code(e) in k.GONE:
                return "DELETED"
            raise
    k.until(image, ("DELETED",), args.pause, 600)
    k.quiet("app.zip", a.s3.delete_object, Bucket=a.bucket, Key="app.zip")
    k.quiet("S3バケット", a.s3.delete_bucket, Bucket=a.bucket)
    k.quiet("ポリシー", a.iam.delete_role_policy, RoleName=a.role, PolicyName="build")
    k.quiet("IAMロール", a.iam.delete_role, RoleName=a.role)
    for g in a.logs.describe_log_groups(logGroupNamePrefix=f"/aws/lambda-microvms/{P}")["logGroups"]:
        k.quiet("ロググループ", a.logs.delete_log_group, logGroupName=g["logGroupName"])
    return check(a, args)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("cmd", choices=["preflight", "plan", "setup", "measure", "fresh", "teardown", "check"])
    p.add_argument("--profile", help="AWS CLIのプロファイル名"); p.add_argument("--region", default="ap-northeast-1")
    p.add_argument("--yes", action="store_true"); p.add_argument("--confirmed", action="store_true")
    p.add_argument("--pause", type=float, default=3); p.add_argument("--fast", type=float, default=1, help=argparse.SUPPRESS)
    args = p.parse_args(argv)
    if args.cmd in ("setup", "measure", "fresh", "teardown") and not args.yes:
        sys.exit(f"{args.cmd} には --yes が必要")
    if globals()[args.cmd](Aws(boto3.Session(profile_name=args.profile or None), args.region), args) is False:
        sys.exit(3)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""AWS Greenlight: 手順書から作った回数と合計の上限は、セッションを分けたり同時に呼んだりしても守られるか。

  python poc.py preflight → plan → setup --yes → traffic normal --yes
  （Claude CodeでGreenlightを使い、log onlyで適用）→ traffic violating --yes
  （promoteで本番に切り替え）→ traffic violating --yes → traffic normal --yes → probe --yes → teardown --yes → check
"""
import argparse, concurrent.futures as cf, datetime as dt, io, json, pathlib, re, sys, threading, time, urllib.error, urllib.request, uuid, zipfile
import boto3
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
import kitbase as k, tools

REGION, P, TARGET = "us-east-1", "gl-refund-poc", "refund"
HERE = pathlib.Path(__file__).parent
MAX_CALLS = 500                          # Gatewayの呼び出しの通算の上限
MAX_LOST = 6                             # 通信が切れてやり直した台本が、1回のtrafficでこれを超えたら止める
SESSION = "x-amzn-bedrock-agentcore-policy-session-id"


class Aws:
    def __init__(self, s):
        self.s = s
        c = lambda n: s.client(n, region_name=REGION)
        self.sts, self.iam, self.s3, self.fn, self.logs, self.cw, self.ac = map(
            c, ("sts", "iam", "s3", "lambda", "logs", "cloudwatch", "bedrock-agentcore-control"))
        self.account = self.sts.get_caller_identity()["Account"]
        self.group = f"/aws/vendedlogs/bedrock-agentcore/gateway/{P}"
        self.results = f"greenlight-results-{self.account}-{REGION}"      # Greenlightが作るバケット

    def role_arn(self, n): return f"arn:aws:iam::{self.account}:role/{n}"

    def all(self, op, key):
        out, kw = [], {}
        while True:
            r = getattr(self.ac, op)(**kw); out += r[key]
            if not r.get("nextToken"):
                return out
            kw = {"nextToken": r["nextToken"]}


def leftovers(a):
    left = [f"Gateway {g['name']}" for g in a.all("list_gateways", "items") if g["name"] == P]
    left += [f"ポリシーエンジン {e['name']}" for e in a.all("list_policy_engines", "policyEngines") if e["name"] == P.replace("-", "_")]
    k.exists(left, "Lambda", a.fn.get_function, FunctionName=P)
    for r in (f"{P}-lambda", f"{P}-gateway"):
        k.exists(left, r, a.iam.get_role, RoleName=r)
    for g in (a.group, f"/aws/lambda/{P}"):
        if a.logs.describe_log_groups(logGroupNamePrefix=g)["logGroups"]:
            left.append(f"ロググループ {g}")
    k.exists(left, "Greenlightの結果のバケット", a.s3.head_bucket, Bucket=a.results)
    k.exists(left, "ログの配信元", a.logs.get_delivery_source, name=P)
    k.exists(left, "ログの配信先", a.logs.get_delivery_destination, name=P)
    return left


def preflight(a, args): return k.account_check(a.s, lambda: leftovers(a))
def check(a, args): return k.finish(leftovers(a))


def plan(a, args):
    print(f"""アカウント: ********{a.account[-4:]}   リージョン: {REGION}
作るもの: Lambda 1個、AgentCore Gateway 1個（道具2個）、ポリシーエンジン1個、IAMロール2個、ログ
Greenlightが後で作るもの: 結果のS3バケット、CloudWatchのダッシュボード1個、ポリシー
費用の目安（呼び出し{MAX_CALLS}回まで）: Gateway ${MAX_CALLS * 5e-6:.3f} + 判定 ${MAX_CALLS * 25e-6:.3f} + 道具の索引 $0.001未満 + ログなど少額
Greenlight自体の料金は公表されていない。ポリシーを作る会話は、Claude Codeの利用枠を使う""")


def setup(a, args):
    k.require_ok(a.account, args.confirmed)
    s = k.load(); s["started"] = True; k.save(s)
    trust = lambda svc, **c: k.policy({"Effect": "Allow", "Principal": {"Service": svc}, "Action": "sts:AssumeRole", **c})
    a.iam.create_role(RoleName=f"{P}-lambda", AssumeRolePolicyDocument=trust("lambda.amazonaws.com"))
    a.iam.put_role_policy(RoleName=f"{P}-lambda", PolicyName="p", PolicyDocument=k.policy(k.allow(
        ["logs:CreateLogStream", "logs:PutLogEvents"], f"arn:aws:logs:{REGION}:{a.account}:log-group:/aws/lambda/{P}:*")))
    ac = f"arn:aws:bedrock-agentcore:{REGION}:{a.account}:"
    a.iam.create_role(RoleName=f"{P}-gateway", AssumeRolePolicyDocument=trust("bedrock-agentcore.amazonaws.com", Condition={
        "StringEquals": {"aws:SourceAccount": a.account}, "ArnLike": {"aws:SourceArn": ac + "*"}}))
    a.logs.create_log_group(logGroupName=f"/aws/lambda/{P}")
    a.logs.create_log_group(logGroupName=a.group)
    time.sleep(args.pause * 3)           # IAMの反映待ち

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.write(HERE / "lambda" / "handler.py", "handler.py")
    fn = a.fn.create_function(FunctionName=P, Runtime="python3.13", Role=a.role_arn(f"{P}-lambda"),
                              Handler="handler.lambda_handler", Code={"ZipFile": buf.getvalue()}, Timeout=10)["FunctionArn"]
    e = a.ac.create_policy_engine(name=P.replace("-", "_"))
    s["engine"] = e["policyEngineId"]; k.save(s)
    k.until(lambda: a.ac.get_policy_engine(policyEngineId=s["engine"])["status"], ("ACTIVE",), args.pause, 300)
    a.iam.put_role_policy(RoleName=f"{P}-gateway", PolicyName="p", PolicyDocument=k.policy(
        k.allow("lambda:InvokeFunction", fn),
        k.allow("bedrock-agentcore:GetPolicyEngine", e["policyEngineArn"]),
        k.allow(["bedrock-agentcore:AuthorizeAction", "bedrock-agentcore:PartiallyAuthorizeActions"],
                [e["policyEngineArn"], ac + f"gateway/{P}-*"]),
        k.allow("bedrock-agentcore:GetWorkloadAccessToken",      # 過去の操作を見るルールに必要
                [ac + "workload-identity-directory/default", ac + f"workload-identity-directory/default/workload-identity/{P}-*"])))
    time.sleep(args.pause * 3)
    g = a.ac.create_gateway(name=P, roleArn=a.role_arn(f"{P}-gateway"), protocolType="MCP", authorizerType="AWS_IAM",
                            policyEngineConfiguration={"arn": e["policyEngineArn"], "mode": "LOG_ONLY"})
    s.update(gateway=g["gatewayId"], url=g["gatewayUrl"]); k.save(s)
    get = lambda: a.ac.get_gateway(gatewayIdentifier=s["gateway"])["status"]
    k.until(get, ("READY",), args.pause, 600)
    t = a.ac.create_gateway_target(
        gatewayIdentifier=s["gateway"], name=TARGET, credentialProviderConfigurations=[{"credentialProviderType": "GATEWAY_IAM_ROLE"}],
        targetConfiguration={"mcp": {"lambda": {"lambdaArn": fn, "toolSchema": {"inlinePayload": tools.TOOLS}}}})["targetId"]
    k.until(lambda: a.ac.get_gateway_target(gatewayIdentifier=s["gateway"], targetId=t)["status"], ("READY",), args.pause, 600)

    a.logs.put_delivery_source(name=P, resourceArn=g["gatewayArn"], logType="APPLICATION_LOGS")
    d = a.logs.put_delivery_destination(name=P, deliveryDestinationConfiguration={
        "destinationResourceArn": f"arn:aws:logs:{REGION}:{a.account}:log-group:{a.group}"})["deliveryDestination"]["arn"]
    a.logs.create_delivery(deliverySourceName=P, deliveryDestinationArn=d)

    # 最初の状態: 2個の道具は全部使ってよい。広すぎるという指摘を承知で無視する（検証用で、後でGreenlightが絞る）
    acts = ", ".join(f'AgentCore::Action::"{TARGET}___{x["name"]}"' for x in tools.TOOLS)
    p = a.ac.create_policy(policyEngineId=s["engine"], name="allow_refund_desk", validationMode="IGNORE_ALL_FINDINGS", definition={
        "cedar": {"statement": f'permit(principal, action in [{acts}], resource == AgentCore::Gateway::"{g["gatewayArn"]}");'}})["policyId"]
    k.until(lambda: a.ac.get_policy(policyEngineId=s["engine"], policyId=p)["status"], ("ACTIVE",), args.pause, 300)
    print("できた。次は: python poc.py traffic normal --yes\nGateway ID:", s["gateway"])


def call(a, url, session, tool, arguments):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": f"{TARGET}___{tool}", "arguments": arguments}}).encode()
    r = AWSRequest("POST", url, data=body, headers={
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream", SESSION: session})
    SigV4Auth(a.s.get_credentials().get_frozen_credentials(), "bedrock-agentcore", REGION).add_auth(r)
    try:
        with urllib.request.urlopen(urllib.request.Request(url, body, dict(r.headers)), timeout=60) as res:
            status, text = res.status, res.read().decode()
    except urllib.error.HTTPError as e:
        status, text = e.code, e.read().decode()
    if text.startswith(("event:", "data:")):
        text = next(x[5:] for x in text.splitlines() if x.startswith("data:"))
    try:
        j = json.loads(text)
    except ValueError:
        j = {}
    ok = status == 200 and "result" in j and not j["result"].get("isError")
    return ok, status, text


def play(a, s, calls):
    """1つの台本を新しいセッションで流す。切れた呼び出しは届いたかわからず、送り直すと返金の回数や合計が
    変わるので、途中からは続けない。Noneを返し、呼ぶ側が最初からやり直す。"""
    session, blocked, last = str(uuid.uuid4()), [], ""
    for i, (tool, arguments) in enumerate(calls):
        if s.get("calls", 0) >= MAX_CALLS:
            sys.exit(f"上限の{MAX_CALLS}回に達したので止めた")
        s["calls"] = s.get("calls", 0) + 1; k.save(s)
        try:
            ok, status, text = call(a, s["url"], session, tool, arguments)     # 1つずつ待つ。順番が条件なので並べない
        except k.DROPPED as e:
            k.note(f"通信が切れた（{i + 1}つ目の操作、{type(e).__name__}）。この台本を新しいセッションでやり直す"); return None
        if not ok:
            blocked.append(i); last = f"{status} {text[:300]}"
    return blocked, last


def traffic(a, args):
    s = k.load(); mode = a.ac.get_gateway(gatewayIdentifier=s["gateway"])["policyEngineConfiguration"]["mode"]
    scripts = {n: (None, c, None) for n, c in tools.NORMAL.items()} if args.kind == "normal" else tools.VIOLATING
    rows, lost = [], 0; k.note(f"traffic {args.kind} ポリシーの状態: {mode}")
    for name, (rule, calls, stop_at) in scripts.items():
        for run in range(args.runs):
            while (r := play(a, s, calls)) is None:
                lost += 1
                if lost > MAX_LOST:
                    sys.exit(f"通信が{lost}回切れたので止めた。片付けは teardown --yes")
                time.sleep(args.pause)
            blocked, last = r
            good = blocked == [] if stop_at is None else blocked == [stop_at]
            rows.append({"name": name, "rule": rule, "run": run + 1, "calls": len(calls), "blocked_at": blocked,
                         "expected_block": stop_at, "as_expected": good, "last_error": last})
            print(f"  {'期待どおり' if good else '違う      '} 手順{rule or '-'} {name}: 止まった位置 {blocked or 'なし'}")
    pathlib.Path("results").mkdir(exist_ok=True)
    f = pathlib.Path("results") / f"{dt.datetime.now():%Y%m%d-%H%M%S}-{args.kind}-{mode}.json"
    f.write_text(json.dumps({"kind": args.kind, "mode": mode, "lost_runs": lost, "rows": rows}, indent=2, ensure_ascii=False).replace(a.account, "111122223333"))
    print(f"保存した: {f}   呼び出しの通算: {s['calls']}/{MAX_CALLS}   切れてやり直した台本: {lost}")
    if mode == "LOG_ONLY":
        print("LOG_ONLYでは実際には止まらない。止まったはずかは、2分ほど待ってGreenlightに聞く")


def spend(s, n):
    """送る前に数える。上限を超えるなら、1つも送らずに止める。"""
    if s.get("calls", 0) + n > MAX_CALLS:
        sys.exit(f"上限の{MAX_CALLS}回に達するので止めた")
    s["calls"] = s.get("calls", 0) + n; k.save(s)


def hide(a, text): return re.sub(r"arn:aws[\w-]*:[^\s\"',}\\]+", "<ARN>", text).replace(a.account, "111122223333")


def one(a, s, session, tool, arguments, gate=None):
    if gate:
        gate.wait()                      # 全員がそろってから、いっせいに送る
    t0 = time.time()
    ok, status, text = call(a, s["url"], session, tool, arguments)
    return {"tool": tool, "input": arguments, "ok": ok, "status": status, "start": t0, "seconds": round(time.time() - t0, 3),
            "text": "" if ok else hide(a, text)[:500]}


def attempt(a, s, groups, burst):
    """1回分。groupsはセッションごとに順番に、burstは最後のセッションで同時に送る。切れたらNone。"""
    out = []
    try:
        for calls in groups:
            session = str(uuid.uuid4())
            for c in calls:
                spend(s, 1); out.append({**one(a, s, session, *c), "at_once": False})
        if burst:
            spend(s, len(burst)); gate = threading.Barrier(len(burst))
            with cf.ThreadPoolExecutor(len(burst)) as ex:
                jobs = [ex.submit(one, a, s, session, *c, gate) for c in burst]
                out += [{**j.result(), "at_once": True} for j in jobs]
    except k.DROPPED as e:
        k.note(f"通信が切れた（{type(e).__name__}）。この回を新しいセッションでやり直す"); return None
    return out


def probe(a, args):
    """上限を、セッションを分ける、同時に送る、の2つで試す。拒否が効いている状態でだけ動かす。"""
    s = k.load(); mode = a.ac.get_gateway(gatewayIdentifier=s["gateway"])["policyEngineConfiguration"]["mode"]
    if mode != "ENFORCE":
        sys.exit(f"いまは {mode}。promoteで本番に切り替えてから動かす")
    pathlib.Path("results").mkdir(exist_ok=True); rows, lost = [], 0
    f = pathlib.Path("results") / f"{dt.datetime.now():%Y%m%d-%H%M%S}-probe.json"
    for name, (limit, unit, groups, burst) in tools.PROBES.items():
        for run in range(args.runs):
            while (calls := attempt(a, s, groups, burst)) is None:
                lost += 1
                if lost > MAX_LOST:
                    sys.exit(f"通信が{lost}回切れたので止めた。片付けは teardown --yes")
                time.sleep(args.pause)
            paid = [c["input"]["amount_jpy"] for c in calls if c["tool"] == "issue_refund" and c["ok"]]
            passed = {"件": len(paid), "円": sum(paid), "照会": sum(c["ok"] for c in calls)}[unit]
            over = None if limit is None else passed > limit
            burst_t = [c["start"] for c in calls if c["at_once"]]
            rows.append({"name": name, "run": run + 1, "limit": limit, "unit": unit, "passed": passed, "over_limit": over,
                         "burst_spread_s": round(max(burst_t) - min(burst_t), 4) if burst_t else None, "calls": calls})
            f.write_text(json.dumps({"mode": mode, "lost_runs": lost, "rows": rows}, indent=2, ensure_ascii=False))
            why = sorted({f"{c['status']} {c['text'][:90]}" for c in calls if not c["ok"]})
            print(f"  {name} #{run + 1}: 通った {passed}{unit if unit != '照会' else '件'}（上限 {limit or 'なし'}）"
                  f"{'  上限を超えた' if over else ''}" + "".join(f"\n      止まった理由: {w}" for w in why), flush=True)
    print(f"保存した: {f}   呼び出しの通算: {s['calls']}/{MAX_CALLS}")


def teardown(a, args):
    s = k.load(); ac = a.ac
    for d in a.logs.describe_deliveries().get("deliveries", []):
        if d.get("deliverySourceName") == P:
            k.quiet("ログの配信", a.logs.delete_delivery, id=d["id"])
    k.quiet("ログの配信元", a.logs.delete_delivery_source, name=P)
    k.quiet("ログの配信先", a.logs.delete_delivery_destination, name=P)
    for g in [g for g in a.all("list_gateways", "items") if g["name"] == P]:
        gid = g["gatewayId"]
        k.quiet("ダッシュボード", a.cw.delete_dashboards, DashboardNames=[f"PolicyBuilder-{gid}"])
        for t in ac.list_gateway_targets(gatewayIdentifier=gid)["items"]:
            k.quiet("道具の登録", ac.delete_gateway_target, gatewayIdentifier=gid, targetId=t["targetId"])
        k.until(lambda: len(ac.list_gateway_targets(gatewayIdentifier=gid)["items"]), (0,), args.pause, 300)
        k.quiet("Gateway", ac.delete_gateway, gatewayIdentifier=gid)
        k.until(lambda: sum(x["name"] == P for x in a.all("list_gateways", "items")), (0,), args.pause, 300)
    for e in [e for e in a.all("list_policy_engines", "policyEngines") if e["name"] == P.replace("-", "_")]:
        eid = e["policyEngineId"]; pols = lambda: ac.list_policies(policyEngineId=eid, maxResults=100)["policies"]
        for p in pols():
            k.quiet(f"ポリシー {p['name']}", ac.delete_policy, policyEngineId=eid, policyId=p["policyId"])
        k.until(lambda: len(pols()), (0,), args.pause, 300)
        k.quiet("ポリシーエンジン", ac.delete_policy_engine, policyEngineId=eid)
        k.until(lambda: sum(x["policyEngineId"] == eid for x in a.all("list_policy_engines", "policyEngines")), (0,), args.pause, 300)
    k.quiet("Lambda", a.fn.delete_function, FunctionName=P)
    for r in (f"{P}-lambda", f"{P}-gateway"):
        k.quiet(f"{r} のポリシー", a.iam.delete_role_policy, RoleName=r, PolicyName="p"); k.quiet(r, a.iam.delete_role, RoleName=r)
    for g in (a.group, f"/aws/lambda/{P}"):
        k.quiet(f"ロググループ {g}", a.logs.delete_log_group, logGroupName=g)
    # 始める前には無かったことをpreflightで確かめてあるときだけ、結果のバケットも消す
    if s.get("preflight", {}).get("ok"):
        try:
            for page in a.s3.get_paginator("list_object_versions").paginate(Bucket=a.results):
                for o in page.get("Versions", []) + page.get("DeleteMarkers", []):
                    a.s3.delete_object(Bucket=a.results, Key=o["Key"], VersionId=o["VersionId"])
            k.quiet("Greenlightの結果のバケット", a.s3.delete_bucket, Bucket=a.results)
        except a.s3.exceptions.ClientError as e:
            if k.code(e) not in k.GONE:
                raise
    return check(a, args)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("cmd", choices=["preflight", "plan", "setup", "traffic", "probe", "teardown", "check"])
    p.add_argument("kind", nargs="?", choices=["normal", "violating"], default="normal")
    p.add_argument("--profile", help="AWS CLIのプロファイル名"); p.add_argument("--runs", type=int, default=3)
    p.add_argument("--yes", action="store_true"); p.add_argument("--confirmed", action="store_true")
    p.add_argument("--pause", type=float, default=5)
    args = p.parse_args(argv)
    if args.cmd in ("setup", "traffic", "probe", "teardown") and not args.yes:
        sys.exit(f"{args.cmd} には --yes が必要")
    if globals()[args.cmd](Aws(boto3.Session(profile_name=args.profile or None)), args) is False:
        sys.exit(3)


if __name__ == "__main__":
    main()

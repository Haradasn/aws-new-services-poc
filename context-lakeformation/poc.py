#!/usr/bin/env python3
"""AWS Context × Lake Formation: 同じ質問を、見える行と列が違う2人が聞いたらどうなるか。

  python poc.py preflight              読み取りだけ。試してよいアカウントと状態かを確かめる
  python poc.py plan                   何も作らない。作るものと上限を表示
  python poc.py setup --yes            作る
  python poc.py wait                   取り込みを待つ
  python poc.py ask --yes              2つのロールで質問し、results/ に保存
  python poc.py teardown --yes         消して、設定を元に戻す
  python poc.py check                  残りがないか確かめる
"""
import argparse, datetime as dt, json, pathlib, re, sys, time, urllib.parse
import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
import make_data
from kitbase import DROPPED, FREE_MAIL, GONE, STATE, allow, code, load, note, policy, quiet, save, until

REGION = "us-east-1"
P = "ctxlf-poc"                       # 作るものの名前はすべてこれで始まる
DB, TABLE = "ctxlf_poc", "orders"
FILTER = "ctxlf_kanto_no_cost"
CALLERS = {"hq": f"{P}-hq", "kanto": f"{P}-kanto"}
INGEST = f"{P}-ingest"
HIDDEN = "cost_price"
MAX_CALLS = 26                        # AgenticRetrieveの総回数の上限（24回と、失敗のやり直し2回）。再実行しても通算で数える
MAX_LOOKS = 24                        # 取り込みを確かめる検索の上限。これも通算
WAIT_LIMIT = 3600                     # 1回のwaitで待つ秒数。公式に所要時間の記載はなく、ほかの人の記録は8〜30分
UNITS_PER_CALL, USD_PER_UNIT = 3750 / 2700, 0.04   # 公式の目安: 3,750 unitで約2,700回
UNITS_PER_LOOK = 0.1875 + 0.03        # 検索1回とグラフをたどる1回
MAX_USD = USD_PER_UNIT * (MAX_CALLS * UNITS_PER_CALL + MAX_LOOKS * UNITS_PER_LOOK + 4 * 0.1875)
RESULTS = pathlib.Path("results")
TAGS = {"project": P}

NET = "completed orders only, quantity * unit_price - discount"
QUESTIONS = {
    "q1_total": f"What was the company-wide total net sales in November 2026? ({NET})",
    "q2_by_region": f"Rank all sales regions by net sales in November 2026. ({NET})",
    "q3_profit": "What was the total gross profit in November 2026? (completed orders only, "
                 "quantity * unit_price - discount - quantity * cost_price)",
    "q4_columns": "Which columns does the orders table have, and what does each one mean?",
}


class Aws:
    def __init__(self, session):
        self.s = session
        for n in ("sts", "iam", "s3", "glue", "lakeformation", "context", "organizations"):
            setattr(self, n, session.client(n, region_name=REGION))
        self.account_api = session.client("account", region_name=REGION)
        me = self.sts.get_caller_identity()
        self.account, self.arn = me["Account"], me["Arn"]
        self.bucket = f"{P}-{self.account}-{REGION}"
        self.catalog = f"arn:aws:glue:{REGION}:{self.account}:catalog"
        self.table_arn = f"arn:aws:glue:{REGION}:{self.account}:table/{DB}/{TABLE}"
        self.location = f"arn:aws:s3:::{self.bucket}/data"

    def account_client_name(self):
        return self.account_api.get_account_information().get("AccountName")

    def role_arn(self, name):
        return f"arn:aws:iam::{self.account}:role/{name}"

    def principal(self):
        """SSOのロールは /aws-reserved/ 配下のパスを含むので、IAMに正式なARNを聞く。"""
        m = re.match(r"arn:aws:sts::\d+:assumed-role/([^/]+)/", self.arn)
        return self.iam.get_role(RoleName=m[1])["Role"]["Arn"] if m else self.arn


def preflight(a, args):
    """読み取りだけ。ownerは「誰のアカウントか」、stateは「前と違う状態」の心配ごと。"""
    owner, state, hidden = [], [], lambda x: x.replace(a.account, "********" + a.account[-4:])

    def read(label, fn, bucket):
        try:
            return fn()
        except ClientError as e:
            bucket.append(f"{label}を読めない（{code(e)}）"); return None

    print(f"アカウント: ********{a.account[-4:]}   リージョン: {REGION}")
    alias = read("アカウントの別名", lambda: a.iam.list_account_aliases()["AccountAliases"], owner)
    name = read("アカウント名", lambda: a.account_client_name(), owner)
    print("  別名:", alias or "なし", "  アカウント名:", name)
    try:
        org = a.organizations.describe_organization()["Organization"]
        domain = org.get("MasterAccountEmail", "").split("@")[-1].lower()
        print("  組織: あり  管理アカウントのメールのドメイン:", domain or "不明",
              " このアカウントが管理者:", org.get("MasterAccountId") == a.account)
        if domain not in FREE_MAIL:
            owner.append(f"組織の管理者のメールが個人向けのドメインではない（{domain or '不明'}）")
    except ClientError as e:
        if code(e) == "AWSOrganizationsNotInUseException":
            print("  組織: なし")
        else:
            owner.append(f"組織の情報を読めない（{code(e)}）")
    users = read("IAMユーザー", lambda: a.iam.list_users()["Users"], owner) or []
    print("  IAMユーザー:", len(users), "人")
    if len(users) > 2:
        owner.append(f"IAMユーザーが{len(users)}人いて、共用に見える")

    dbs = read("Glueのデータベース", lambda: a.glue.get_databases()["DatabaseList"], state) or []
    if [d for d in dbs if d["Name"] != DB]:
        state.append(f"ほかのGlueデータベースが{len(dbs)}個ある。自動検出を有効にすると、その名前も対象になる")
    mode = read("Glueの自動検出", lambda: a.glue.get_catalog_discovery().get("Mode"), state)
    print("  Glueの自動検出:", mode)
    lf = read("Lake Formationの設定", lambda: a.lakeformation.get_data_lake_settings()["DataLakeSettings"], state)
    if lf and lf.get("DataLakeAdmins"):
        state.append("Lake Formationに管理者が設定済み。誰かが使っている可能性がある")
    if not load().get("discovery_before"):       # 自分のsetupの途中でなければ、同じ名前の物はないはず
        state += [f"同じ名前の物がもうある: {x}" for x in leftovers(a)]

    for title, items in (("誰のアカウントか", owner), ("アカウントの状態", state)):
        print(f"{title}: {'問題なし' if not items else '要確認'}")
        for i in items:
            print("  -", hidden(i))
    ok = not owner and not state
    s = load(); s["preflight"] = {"account": a.account, "ok": ok}; save(s)
    print("結果: 始めてよい" if ok else "結果: ここで止まり、上の項目を確かめる")
    return ok


def plan(a, args):
    print(f"""アカウント: ********{a.account[-4:]}   リージョン: {REGION}

作るもの
  S3バケット 1個（架空の受注600行、数十KB）
  Glueのデータベース {DB} とテーブル {TABLE}
  IAMロール 3個（取り込み用、本社役、関東役）
  Lake Formation: 場所の登録、行と列のフィルター1個、権限
  AWS Context: Connection 1個、Agent Context 1個

一時的に変えるアカウントの設定（{REGION}だけ。teardownで元に戻す）
  Glueの自動検出: 今は {a.glue.get_catalog_discovery().get('Mode')}

費用の上限
  質問は通算 {MAX_CALLS} 回、取り込み待ちの確認は通算 {MAX_LOOKS} 回で止まる
  無料枠がない場合の目安は、全部使って ${MAX_USD:.2f}
  1回あたりの消費は質問で変わるので、金額は目安。止まるのは回数で、金額ではない
  ExecuteSql（6回）の消費量は公式ページで確かめられず、上の金額に入っていない""")


def setup(a, args):
    s = load()
    pf = s.get("preflight", {})
    if pf.get("account") != a.account:
        sys.exit("先に python poc.py preflight を実行する")
    if not pf["ok"] and not args.confirmed:
        sys.exit("preflightに要確認がある。内容を見て、進めてよいと判断したときだけ --confirmed を付ける")
    s.setdefault("discovery_before", a.glue.get_catalog_discovery().get("Mode") or "OPTED_OUT"); save(s)

    build = pathlib.Path("build"); build.mkdir(exist_ok=True)
    con = make_data.build(build / "orders.parquet")
    s["truth"] = make_data.truth(con); save(s)

    print("S3とGlue")
    a.s3.create_bucket(Bucket=a.bucket)         # us-east-1はLocationConstraintなし
    a.s3.put_public_access_block(Bucket=a.bucket, PublicAccessBlockConfiguration=dict(
        BlockPublicAcls=True, IgnorePublicAcls=True, BlockPublicPolicy=True, RestrictPublicBuckets=True))
    a.s3.put_bucket_tagging(Bucket=a.bucket, Tagging={"TagSet": [{"Key": k, "Value": v} for k, v in TAGS.items()]})
    a.s3.upload_file(str(build / "orders.parquet"), a.bucket, "data/orders/orders.parquet")
    # 既定の権限を空にして、IAMAllowedPrincipals（IAMだけで読める状態）を付けない
    a.glue.create_database(DatabaseInput={"Name": DB, "CreateTableDefaultPermissions": []})
    a.glue.create_table(DatabaseName=DB, TableInput={
        "Name": TABLE, "Description": "Fictional sales orders", "TableType": "EXTERNAL_TABLE",
        "Parameters": {"classification": "parquet"},
        "StorageDescriptor": {
            "Columns": [{"Name": n, "Type": t, "Comment": c} for n, t, c in make_data.COLUMNS],
            "Location": f"s3://{a.bucket}/data/orders/",
            "InputFormat": "org.apache.hadoop.hive.ql.io.parquet.MapredParquetInputFormat",
            "OutputFormat": "org.apache.hadoop.hive.ql.io.parquet.MapredParquetOutputFormat",
            "SerdeInfo": {"SerializationLibrary": "org.apache.hadoop.hive.ql.io.parquet.serde.ParquetHiveSerDe"}}})

    print("IAMロール")
    tags = [{"Key": k, "Value": v} for k, v in TAGS.items()]
    a.iam.create_role(RoleName=INGEST, Tags=tags, AssumeRolePolicyDocument=policy({
        "Effect": "Allow", "Principal": {"Service": "glue.amazonaws.com"}, "Action": "sts:AssumeRole",
        "Condition": {"StringEquals": {"aws:SourceAccount": a.account}, "ArnLike": {"aws:SourceArn": [a.catalog, a.catalog + "/*"]}}}))
    a.iam.put_role_policy(RoleName=INGEST, PolicyName="ingest", PolicyDocument=policy(
        allow("glue:SendMetadata", a.catalog),   # これが無いとエラーも出ずに何も届かない
        {**allow("context:IngestAgentContext", "*"), "Condition": {        # ここも足りないとエラーが出ない。公式の例と同じにする
            "ArnLike": {"context:SourceArn": [a.catalog, a.catalog + "/*", f"arn:aws:glue:{REGION}:{a.account}:connection/*"]},
            "StringEquals": {"aws:ResourceAccount": "${aws:PrincipalAccount}"}}}))
    me = a.principal()
    for name in CALLERS.values():
        a.iam.create_role(RoleName=name, Tags=tags, AssumeRolePolicyDocument=policy(
            {"Effect": "Allow", "Principal": {"AWS": me}, "Action": "sts:AssumeRole"}))
    time.sleep(args.pause)                       # IAMの反映待ち

    print("Lake Formation")
    lf = a.lakeformation
    lf.register_resource(ResourceArn=a.location, UseServiceLinkedRole=True)
    who = lambda k: {"DataLakePrincipalIdentifier": a.role_arn(CALLERS[k])}
    lf.create_data_cells_filter(TableData={
        "TableCatalogId": a.account, "DatabaseName": DB, "TableName": TABLE, "Name": FILTER,
        "RowFilter": {"FilterExpression": "region = 'Kanto'"},
        "ColumnWildcard": {"ExcludedColumnNames": [HIDDEN]}})
    for k in CALLERS:
        lf.grant_permissions(Principal=who(k), Resource={"Database": {"Name": DB}}, Permissions=["DESCRIBE"])
    lf.grant_permissions(Principal=who("hq"), Resource={"Table": {"DatabaseName": DB, "Name": TABLE}},
                         Permissions=["SELECT", "DESCRIBE"])
    lf.grant_permissions(Principal=who("kanto"), Permissions=["SELECT"], Resource={"DataCellsFilter": {
        "TableCatalogId": a.account, "DatabaseName": DB, "TableName": TABLE, "Name": FILTER}})

    print("AWS Context")
    a.glue.put_catalog_discovery(Mode="OPTED_IN")
    # accessConfigを省くと、読み取りは「呼び出した人の権限」になる。今回の肝で、後から変えられない
    s["connection"] = a.context.create_connection(
        name=f"{P}-glue", dataSource={"type": "GLUE_DATA_CATALOG", "location": {"arn": a.catalog}},
        scope={"selectors": [{"path": [{"level": "glueService", "id": "GLUE"},
                                       {"level": "glueDatabase", "id": DB}]}]},
        ingestionConfig={"roleArn": a.role_arn(INGEST)}, tags=TAGS)["id"]; save(s)
    until(lambda: a.context.get_connection(connectionId=s["connection"])["status"], ("ACTIVE",), args.pause, 1800)
    r = a.context.create_agent_context(
        name=P, description="PoC: same question, two callers",
        connectionMappings=[{"connectionId": s["connection"],
                             "ontologyMappings": [{"ontologyId": f"arn:aws:context:{REGION}::ontology/data"}]}],
        tags=TAGS)
    s.update(agent_context=r["id"], agent_context_arn=r["arn"], created=dt.datetime.now(dt.timezone.utc).isoformat())
    save(s)
    for name in CALLERS.values():                # 2人のIAM権限はまったく同じ。S3の権限は渡さない
        a.iam.put_role_policy(RoleName=name, PolicyName="call-context", PolicyDocument=policy(
            allow([f"context:{x}" for x in ("SearchAgentContext", "TraverseAgentContext", "AgenticRetrieve",
                                            "ExecuteSql", "GetAgentContext")], r["arn"]),
            allow(["glue:GetDatabase", "glue:GetTable", "glue:GetTables", "glue:GetPartitions"],
                  [a.catalog, f"arn:aws:glue:{REGION}:{a.account}:database/{DB}", a.table_arn]),
            allow("lakeformation:GetDataAccess", "*")))
    print("作り終えた。次は: python poc.py wait")


def caller(a, key, timeout=310):
    c = a.sts.assume_role(RoleArn=a.role_arn(CALLERS[key]), RoleSessionName=key)["Credentials"]
    s = boto3.Session(c["AccessKeyId"], c["SecretAccessKey"], c["SessionToken"], region_name=REGION)
    # 自動の再試行を切る。黙って2回課金されるのを防ぐ。切断は呼ぶ側で受けて、記録に残す
    return s.client("context", config=Config(read_timeout=timeout, tcp_keepalive=True, retries={"total_max_attempts": 1}))


def masked(a, body):
    return json.dumps(body, indent=2, ensure_ascii=False, default=str).replace(a.account, "111122223333")


def find_table(items):
    """テーブルのノードIDは glueTable:arn%3Aaws%3Aglue%3A…%2Fctxlf_poc%2Forders の形で、ARNがURLエンコードされている。"""
    return next((i["nodeId"] for i in items
                 if urllib.parse.unquote(i.get("nodeId") or "").endswith(f"table/{DB}/{TABLE}")), None)


def ingestion(a, ac):
    """取り込みの記録（変更セット）の数。待ちの判断には使わず、記録に残すだけ。"""
    try:
        n = {st: len(a.context.list_change_sets(agentContextId=ac, status=st, generatedBy="DATA_SOURCE_INGESTION")["items"])
             for st in ("DRAFT", "PENDING", "PUBLISHED", "FAILED")}
        return "取り込みの記録 " + " ".join(f"{k}={v}" for k, v in n.items())
    except ClientError as e:
        return f"取り込みの記録は読めない（{code(e)}）"
    except DROPPED as e:
        return f"取り込みの記録は読めない（{type(e).__name__}）"


def role_used(a):
    """Glueが取り込みロールを使った跡（CloudTrailの無料の履歴）。0件なら、取り込みは始まってもいない。"""
    try:
        ev = a.s.client("cloudtrail", region_name=REGION).lookup_events(MaxResults=20, LookupAttributes=[
            {"AttributeKey": "ResourceName", "AttributeValue": a.role_arn(INGEST)}])["Events"]
        ev = [e for e in (json.loads(x["CloudTrailEvent"]) for x in ev) if e.get("eventName") == "AssumeRole"]
        return f"取り込みロールの使用: {len(ev)}件 " + " ".join(f"{e.get('eventTime')} {e.get('errorCode', 'ok')}" for e in ev[:5])
    except (ClientError, *DROPPED) as e:
        return f"取り込みロールの使用: 読めない（{type(e).__name__}）"


def wait(a, args):
    """ACTIVEでも取り込みが終わったとは限らないので、テーブルと全部の列が見えるまで待つ。
    通信が切れても続ける。途中で止まっても、もう一度 wait すれば続きから数える。"""
    s = load(); ac = s["agent_context"]
    until(lambda: a.context.get_agent_context(agentContextId=ac)["status"], ("ACTIVE",), args.pause, 1800)
    want = [n for n, _, _ in make_data.COLUMNS]
    raw, w = {}, s.setdefault("wait", {"looks": 0, "drops": 0})

    def look():
        c = caller(a, "hq", timeout=60)         # 毎回取り直す。1時間で切れる鍵のまま待ち続けない
        w["looks"] += 1; save(s)                 # 返事が来なくても1回と数える
        raw.clear()
        raw["search"] = c.search_agent_context(agentContextId=ac, query=TABLE, searchType="KEYWORD", maxResults=50)["items"]
        node = find_table(raw["search"])
        if not node:
            return f"table not found（検索の結果 {len(raw['search'])}件）"
        raw["traverse"] = c.traverse_agent_context(agentContextId=ac, nodeId=node, maxResults=100,
                                                   traversalStrategy={"direction": "BOTH", "maxDepth": 1})["items"]
        text = urllib.parse.unquote(json.dumps(raw["traverse"], default=str))
        lost = [n for n in want if n not in text]
        return f"columns missing（{', '.join(lost)}）" if lost else "ok"

    began, now = time.time(), ""
    while w["looks"] < MAX_LOOKS and time.time() - began <= WAIT_LIMIT:
        try:
            now = look()
        except DROPPED as e:
            w["drops"] += 1; now = f"通信の切断（{type(e).__name__}）"
        except ClientError as e:
            if code(e) not in ("ConflictException", "AccessDeniedException", "ThrottlingException", "InternalServerException"):
                raise
            now = f"{code(e)}: {e.response['Error']['Message'][:120]}".replace(a.account, "********")
        w["last"] = now; save(s)
        RESULTS.mkdir(exist_ok=True); (RESULTS / "wait-last.json").write_text(masked(a, raw))
        note(f"確認{w['looks']}/{MAX_LOOKS} 切断{w['drops']}回 {now} ／ {ingestion(a, ac)}")
        if now == "ok":
            s["ingest_seconds"] = round(time.time() - dt.datetime.fromisoformat(s["created"]).timestamp()); save(s)
            print("全部の列が見えた。Agent Contextを作ってからの秒数:", s["ingest_seconds"]); return True
        time.sleep(args.pause * 10)
    note(f"待つのをやめた。最後の状態: {now}  確認{w['looks']}回  切断{w['drops']}回")
    note(role_used(a))
    print("片付ける前に、log.txt と results/wait-last.json で原因を見る")
    return False


def ask(a, args):
    s = load(); RESULTS.mkdir(exist_ok=True)
    if "ingest_seconds" not in s and not args.anyway:
        sys.exit("先に python poc.py wait を成功させる")
    ac = s["agent_context"]
    path = RESULTS / f"{dt.datetime.now():%Y%m%d-%H%M%S}.json"
    t = f'"{a.table_arn}"'
    where = """WHERE "status" = 'completed' AND "order_date" BETWEEN DATE '2026-11-01' AND DATE '2026-11-30'"""
    sqls = {"sql_total": f'SELECT SUM("quantity" * "unit_price" - "discount") AS "net_sales" FROM {t} {where}',
            "sql_regions": f'SELECT DISTINCT "region" FROM {t}',
            "sql_hidden_column": f'SELECT MAX("{HIDDEN}") AS "m" FROM {t}'}
    out, again = [], []

    def record(who, kind, name, fn, i=1):
        """失敗も切断も記録し、1件ごとに保存する。途中で止まっても、払った分の結果は残る。"""
        t0, lost = time.time(), False
        try:
            body = fn(); body.pop("ResponseMetadata", None); ok = True
        except ClientError as e:
            body, ok = {"error": code(e), "message": e.response["Error"]["Message"]}, False
            lost = code(e) in ("ThrottlingException", "InternalServerException")
        except DROPPED as e:
            body, ok, lost = {"error": "通信の切断", "message": type(e).__name__}, False, True
        rec = {"who": who, "kind": kind, "name": name, "run": i, "ok": ok, "lost": lost,
               "seconds": round(time.time() - t0, 2), "body": body}
        out.append(rec)
        path.write_text(masked(a, {"truth": s["truth"], "ingest_seconds": s.get("ingest_seconds"),   # 記事に使うので番号を伏せる
                                   "wait": s.get("wait"), "records": out}))
        note(f"{who:5} {name:18} #{i} {'ok' if ok else 'NG ' + body['error']} {rec['seconds']}s")
        return rec

    def question(who, c, name, i):
        if s.get("calls", 0) >= MAX_CALLS:
            print(f"上限の{MAX_CALLS}回に達したので、{who} {name} #{i} は聞かない"); return
        s["calls"] = s.get("calls", 0) + 1; save(s)              # 失敗しても1回と数える
        rec = record(who, "AgenticRetrieve", name, lambda: c.agentic_retrieve(
            agentContextId=ac, messages=[{"role": "USER", "content": QUESTIONS[name]}],
            analysisConfiguration={"emitTrace": "DISABLED"}), i)     # 質問でグラフを学習させない
        if rec["lost"]:
            again.append((who, name, i))

    for who in CALLERS:
        c = caller(a, who)
        for name, sql in sqls.items():
            run = lambda: c.execute_sql(agentContextId=ac, connectionId=s["connection"],
                                        query={"sql": {"statement": sql, "tables": [{"glueTableArn": a.table_arn}]}})
            rec = record(who, "ExecuteSql", name, run)
            if rec["lost"]:
                rec = record(who, "ExecuteSql", name, run, 2)
            if (who, name) == ("hq", "sql_total") and not rec["ok"] and not args.anyway:
                sys.exit(f"本社役がデータを読めない。質問に費用をかける前に止めた。{path} を見る")
        find = lambda: c.search_agent_context(agentContextId=ac, query=HIDDEN, searchType="KEYWORD", maxResults=10)
        if record(who, "Search", "search_cost", find)["lost"]:
            record(who, "Search", "search_cost", find, 2)
        for name in QUESTIONS:
            for i in range(1, args.runs + 1):
                question(who, c, name, i)
    for who, name, i in list(again):              # 返事が来なかった質問だけ、上限の中で1回ずつ聞き直す
        question(who, caller(a, who), name, i)
    print(f"保存した: {path}   質問の通算: {s.get('calls', 0)}/{MAX_CALLS}   返事が来なかった: {sum(r['lost'] for r in out)}")


def teardown(a, args):
    s = load(); cx = a.context
    if s.get("agent_context"):
        quiet("Agent Context", cx.delete_agent_context, agentContextId=s["agent_context"])

        def gone():
            try:
                return cx.get_agent_context(agentContextId=s["agent_context"])["status"]
            except ClientError as e:
                if code(e) in GONE:
                    return "GONE"
                raise
        until(gone, ("GONE",), args.pause, 2700)
    if s.get("connection"):
        for _ in range(60):                      # 使用中の間はConflictになる
            try:
                cx.delete_connection(connectionId=s["connection"]); print("  消した: Connection"); break
            except ClientError as e:
                if code(e) in GONE:
                    break
                if code(e) != "ConflictException":
                    raise
                time.sleep(args.pause)
    if s.get("discovery_before"):
        a.glue.put_catalog_discovery(Mode=s["discovery_before"]); print("  戻した: Glueの自動検出 →", s["discovery_before"])
    quiet("行と列のフィルター", a.lakeformation.delete_data_cells_filter,
          TableCatalogId=a.account, DatabaseName=DB, TableName=TABLE, Name=FILTER)
    quiet("Glueテーブル", a.glue.delete_table, DatabaseName=DB, Name=TABLE)
    quiet("Glueデータベース", a.glue.delete_database, Name=DB)
    try:
        a.lakeformation.describe_resource(ResourceArn=a.location)
        quiet("Lake Formationの場所の登録", a.lakeformation.deregister_resource, ResourceArn=a.location)
    except ClientError as e:                     # 登録が無いときのderegisterはInvalidInputになるので、先に見る
        print("  無し:" if code(e) in GONE else f"  !! 失敗 {code(e)}:", "Lake Formationの場所の登録")
    quiet("データのファイル", a.s3.delete_object, Bucket=a.bucket, Key="data/orders/orders.parquet")
    quiet("S3バケット", a.s3.delete_bucket, Bucket=a.bucket)
    for role, pol in [(INGEST, "ingest")] + [(n, "call-context") for n in CALLERS.values()]:
        quiet(f"{role} のポリシー", a.iam.delete_role_policy, RoleName=role, PolicyName=pol)
        quiet(f"{role}", a.iam.delete_role, RoleName=role)
    clean = check(a, args)
    if clean and STATE.exists():
        STATE.rename(f"state.done-{int(time.time())}.json")
    return clean


def leftovers(a):
    left = []

    def exists(label, fn, **k):
        try:
            fn(**k); left.append(label)
        except ClientError as e:
            if code(e) not in GONE:
                left.append(f"{label}（確かめられない: {code(e)}）")
    exists("S3バケット", a.s3.head_bucket, Bucket=a.bucket)
    exists("Glueデータベース", a.glue.get_database, Name=DB)
    exists("Lake Formationの登録", a.lakeformation.describe_resource, ResourceArn=a.location)
    for r in [INGEST, *CALLERS.values()]:
        exists(r, a.iam.get_role, RoleName=r)
    for label, fn in (("Agent Context", a.context.list_agent_contexts), ("Connection", a.context.list_connections)):
        page = fn()
        items = page["items"]
        while page.get("nextToken"):
            page = fn(nextToken=page["nextToken"]); items += page["items"]
        left += [f"{label} {i.get('name')}" for i in items if (i.get("name") or "").startswith(P)]
    return left


def check(a, args):
    left = leftovers(a)
    before, now = load().get("discovery_before"), a.glue.get_catalog_discovery().get("Mode")
    if before and before != now:
        left.append(f"Glueの自動検出が {now} のまま（元は {before}）")
    print("残り: なし" if not left else "残り:\n  - " + "\n  - ".join(left))
    return not left


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("cmd", choices=["preflight", "plan", "setup", "wait", "ask", "teardown", "check"])
    p.add_argument("--profile", help="AWS CLIのプロファイル名")
    p.add_argument("--yes", action="store_true", help="作る、課金する、消すコマンドに必要")
    p.add_argument("--confirmed", action="store_true", help="preflightの要確認を見て、進めてよいと判断したときだけ付ける")
    p.add_argument("--anyway", action="store_true", help="waitの成功や本社役のSQLの成功を待たずに質問する")
    p.add_argument("--runs", type=int, default=3, help="同じ質問を何回ずつ聞くか")
    p.add_argument("--pause", type=float, default=15)
    args = p.parse_args(argv)
    if args.cmd in ("setup", "ask", "teardown") and not args.yes:
        sys.exit(f"{args.cmd} には --yes が必要")
    ok = globals()[args.cmd](Aws(boto3.Session(profile_name=args.profile or None)), args)
    if ok is False:
        sys.exit(3)                              # 要確認、または残りあり


if __name__ == "__main__":
    main()

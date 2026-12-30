"""共通の部品。アカウントの確認、IAMの書き方、後片付けの小道具。"""
import datetime as dt, json, pathlib, sys, time, urllib.error
from botocore.exceptions import ClientError, ConnectionError as BotoConnectionError, HTTPClientError

FREE_MAIL = {"gmail.com", "outlook.com", "outlook.jp", "hotmail.com", "icloud.com", "me.com", "yahoo.co.jp", "yahoo.com"}
GONE = {"EntityNotFoundException", "NoSuchEntity", "NoSuchBucket", "ResourceNotFoundException", "404", "NotFoundException"}
STATE = pathlib.Path("state.json")
# 通信が切れただけのもの。AWSが断ったエラー（ClientError）は入れない
DROPPED = (BotoConnectionError, HTTPClientError, ConnectionError, TimeoutError, urllib.error.URLError)


def load(): return json.loads(STATE.read_text()) if STATE.exists() else {}
def save(s): STATE.write_text(json.dumps(s, indent=2))
def code(e): return e.response["Error"]["Code"]
def policy(*st): return json.dumps({"Version": "2012-10-17", "Statement": list(st)})
def allow(actions, resources): return {"Effect": "Allow", "Action": actions, "Resource": resources}


def account_check(session, leftovers):
    """読み取りだけ。個人のアカウントに見えて、同じ名前の物も無ければTrue。"""
    c = lambda n: session.client(n, region_name="us-east-1")
    acct = c("sts").get_caller_identity()["Account"]
    worry = []

    def read(label, fn):
        try:
            return fn()
        except ClientError as e:
            worry.append(f"{label}を読めない（{code(e)}）")
    print(f"アカウント: ********{acct[-4:]}")
    print("  別名:", read("別名", lambda: c("iam").list_account_aliases()["AccountAliases"]) or "なし",
          "  アカウント名:", read("アカウント名", lambda: c("account").get_account_information().get("AccountName")))
    try:
        org = c("organizations").describe_organization()["Organization"]
        domain = org.get("MasterAccountEmail", "").split("@")[-1].lower()
        print("  組織: あり  管理アカウントのメールのドメイン:", domain or "不明")
        if domain not in FREE_MAIL:
            worry.append(f"組織の管理者のメールが個人向けのドメインではない（{domain or '不明'}）")
    except ClientError as e:
        print("  組織: なし") if code(e) == "AWSOrganizationsNotInUseException" else worry.append(f"組織の情報を読めない（{code(e)}）")
    users = read("IAMユーザー", lambda: c("iam").list_users()["Users"]) or []
    if len(users) > 2:
        worry.append(f"IAMユーザーが{len(users)}人いて、共用に見える")
    if not load().get("started"):
        worry += [f"同じ名前の物がもうある: {x}" for x in leftovers()]
    for w in worry:
        print("  - 要確認:", w.replace(acct, "********" + acct[-4:]))
    s = load(); s["preflight"] = {"account": acct, "ok": not worry}; save(s)
    print("結果: ここで止まり、上の項目を確かめる" if worry else "結果: 始めてよい")
    return not worry


def require_ok(acct, confirmed):
    pf = load().get("preflight", {})
    if pf.get("account") != acct:
        sys.exit("先に python poc.py preflight を実行する")
    if not pf["ok"] and not confirmed:
        sys.exit("preflightに要確認がある。内容を見て、進めてよいと判断したときだけ --confirmed を付ける")


def quiet(label, fn, *a, **k):
    """無ければ飛ばす。ほかの失敗は表示して続け、最後のcheckで拾う。"""
    try:
        r = fn(*a, **k); print("  消した:", label); return r
    except ClientError as e:
        print("  無し:" if code(e) in GONE else f"  !! 失敗 {code(e)}:", label)


def exists(left, label, fn, **k):
    try:
        fn(**k); left.append(label)
    except ClientError as e:
        if code(e) not in GONE:
            left.append(f"{label}（確かめられない: {code(e)}）")


def note(text):
    """時刻つきで画面とlog.txtに残す。スリープや切断の跡を後で読めるようにする。"""
    line = f"{dt.datetime.now():%H:%M:%S} {text}"
    print("  " + line, flush=True)
    with open("log.txt", "a") as f:
        f.write(line + "\n")


def dropped(e):
    """HTTPErrorはURLErrorの子だが、返事は来ているので切断ではない。"""
    return isinstance(e, DROPPED) and not isinstance(e, urllib.error.HTTPError)


def until(get, want, pause, limit, bad=("FAILED",)):
    """読み取りだけのgetを、望む状態になるまで繰り返す。通信の切断では止まらない。"""
    t0, drops = time.time(), 0

    def look():
        nonlocal drops
        try:
            return get()
        except DROPPED as e:
            if not dropped(e):
                raise
            drops += 1; note(f"通信が切れた（{drops}回目、{type(e).__name__}）。待ちを続ける"); time.sleep(min(pause, 5))
            return "通信の切断"
    while (now := look()) not in want:
        if now in bad or "FAIL" in str(now) or time.time() - t0 > limit:
            sys.exit(f"待っても {want} にならない（今は {now}）")
        time.sleep(pause)
    return time.time() - t0


def finish(left):
    print("残り: なし" if not left else "残り:\n  - " + "\n  - ".join(left))
    if not left and STATE.exists():
        STATE.rename(f"state.done-{int(time.time())}.json")
    return not left

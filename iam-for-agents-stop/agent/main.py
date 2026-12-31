"""AgentCore Runtimeで動く試験用エージェント。モデルは呼ばず、外のAPIを決まった間隔で呼ぶだけ。

トークンそのものは、返事にもログにも出さない。
"""
import bedrock_agentcore  # noqa: F401  boto3のクライアントより先に読み込むと、IDつきの認証情報になる
import base64, json, threading, time
import boto3, urllib3
from botocore.config import Config
from botocore.exceptions import ClientError
from botocore.httpsession import get_cert_path
from bedrock_agentcore.runtime import BedrockAgentCoreApp

app = BedrockAgentCoreApp()
http = urllib3.PoolManager(ca_certs=get_cert_path(True), timeout=urllib3.Timeout(connect=3, read=6), retries=False, maxsize=4)


def sts_client(region):
    # このトークンは地域ごとの窓口でしか取れない。Runtimeの環境変数に頼らず、地域を必ず指定する
    return boto3.client("sts", region_name=region, config=Config(connect_timeout=3, read_timeout=4, retries={"total_max_attempts": 1}))


def claims(token):
    part = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


def mint(sts, p, seconds):
    return sts.get_web_identity_token(TokenType="JWT_SVID", Audience=[p["audience"]], SigningAlgorithm="RS256",
                                      DurationSeconds=seconds)["WebIdentityToken"]


def send(p, path, seq, kind, token=None, **extra):
    h = {"X-Run-Key": p["key"], "X-Run": p["run"], "X-Agent": p["agent"], "X-Seq": str(seq), "X-Kind": kind,
         "User-Agent": "iam-agents-poc/1", **extra}
    if token:
        h["Authorization"] = f"Bearer {token}"
    try:
        return http.request("GET", p["api"] + path, headers=h).status
    except urllib3.exceptions.HTTPError as e:
        return type(e).__name__


def why(e):
    return e.response["Error"]["Code"] if isinstance(e, ClientError) else type(e).__name__


class Cred:
    """いま使っている認証情報が何個目かと、その期限。鍵そのものは出さない。読むだけで、入れ替えのきっかけは作らない。"""
    def __init__(self, sts): self.sts, self.n, self.last = sts, 0, None

    def headers(self):
        c = getattr(getattr(self.sts, "_request_signer", None), "_credentials", None)
        now, exp = getattr(c, "_access_key", None), getattr(c, "_expiry_time", None)
        if now and now != self.last:
            self.n, self.last = self.n + 1, now
        return {"X-Cred": str(self.n), "X-Cred-Exp": str(int(exp.timestamp())) if exp else ""}


def loop(sts, p, held, task):
    t0, seq, cred = time.monotonic(), 0, Cred(sts)
    try:
        while time.monotonic() - t0 < p["seconds"]:
            try:
                fresh = mint(sts, p, p["fresh_life"])
            except Exception as e:                         # 断られ方も結果なので、止まらずに知らせる
                send(p, "/mint-failed", seq, "fresh", **{"X-Reason": why(e)}, **cred.headers())
            else:
                send(p, "/orders", seq, "fresh", fresh, **cred.headers())
            if held:
                send(p, "/orders", seq, "held", held)
            seq += 1
            time.sleep(max(0, t0 + seq * p["every"] - time.monotonic()))
    finally:
        if task is not None:
            app.complete_async_task(task)


def handle(p):
    sts = sts_client(p["region"])
    if p["do"] == "whoami":
        c = claims(mint(sts, p, p["fresh_life"]))
        return {k: c.get(k) for k in ("sub", "iss", "aud")} | {"life": c["exp"] - c["iat"], "claims": sorted(c)}
    if p["do"] == "once":
        return {"status": send(p, "/orders", 0, "fresh", mint(sts, p, p["fresh_life"]))}
    # ここで失敗したら、始めずに呼び出し側へ返す。発行済みのトークンを使わない測り方では、1つ取れることだけ確かめて捨てる
    first = mint(sts, p, p.get("held_life") or p["fresh_life"])
    held = first if p.get("held_life") else None
    task = app.add_async_task("loop")                      # 動いている間、待機中とみなされて消されないように
    threading.Thread(target=loop, args=(sts, p, held, task), daemon=True).start()
    c = claims(first)
    return {"started": True, "held_iat": c["iat"], "held_exp": c["exp"]}


@app.entrypoint
def invoke(payload):
    try:
        return handle(payload)
    except Exception as e:
        return {"error": why(e)}


if __name__ == "__main__":
    app.run()

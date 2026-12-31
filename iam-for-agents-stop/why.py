"""IAMロールに足した拒否の設定が、効くまで約4分かかった理由を見分ける。poc.pyのwhyから呼ぶ。

measureでは、設定を足すのがいつも動き始めの約48秒後だったので、「足してから約257秒」と「動き始めてから約305秒」を分けられなかった。
ここでは足すタイミングを3通りに変え、あわせて次の2つを記録する。
  - 動いているエージェントが、認証情報を入れ替えた時刻（何個目か、期限はいつか。鍵そのものは残さない）
  - 2回目だけ: 拒否を足したあとに始めた、新しいセッションが断られ始めた時刻。1回目は問い合わせを足さず、measureと同じ条件にする
"""
import json, sys, time, uuid
import kitbase as k
from botocore.exceptions import ClientError

STOPS, REPS = (45, 150, 400), 2            # 動き始めてから、拒否を足すまで（秒）
WATCH, SURE, ASK = 420, 30, 10             # 足したあとに見る上限、断られ続けたと見る長さ、新しいセッションで試す間隔（秒）
MAX_MEASURE_S, MAX_AGENT_H = 6000, 1.8     # whyだけの上限
OUT, USAGE = "out-why", "usage-why.json"


def plan(p, a, args):
    longest = REPS * sum(s + WATCH + SURE + 60 for s in STOPS) / 3600
    print(f"""アカウント: ********{a.account[-4:]}   リージョン: {a.region}
作るもの: 名前の発行元（provider）1個、テンプレート1個、IAMロール1個、S3バケット1個、AgentCore Runtime 1個（Aだけ）、ログ
手元のPC: 注文API、OpenFGA（メモリ上だけ）、Cloudflareの一時URL
測る回数: 拒否を足すタイミング{len(STOPS)}通り（動き始めて{'、'.join(map(str, STOPS))}秒後）× {REPS}回。{MAX_MEASURE_S // 60}分で打ち切り
費用の目安: エージェントが動くのは長くて延べ約{longest:.1f}時間 → 約${p.money(longest, .05, .5):.2f}
上限の目安: 延べ{MAX_AGENT_H}時間を2 vCPU、8 GBで使い切っても ${p.money(MAX_AGENT_H, 2, 8):.2f}（ここに届いたらスクリプトが止まる）""")


def ask_new_session(p, b, asked):
    """新しいセッションを1つ始め、トークンを取れるかだけを見て、すぐ止める。"""
    sid, t = f"ask-{uuid.uuid4()}", time.time()
    try:
        why = b.call("a", "whoami", session=sid).get("error", "")
    except ClientError as e:
        why = "invoke:" + k.code(e)
    except k.DROPPED as e:
        why = "通信:" + type(e).__name__
    finally:
        b.stop_all(sid)
    asked.append({"sent": t, "t": time.time(), "ok": not why, "why": why})


def one(p, b, stop_at, rep):
    f, run, ask = b.args.fast, f"stop{stop_at}-{rep}", rep == 2
    b.budget(p.WARM + stop_at + WATCH + SURE)
    b.ready("a")
    r = b.call("a", "loop", run, seconds=stop_at + WATCH + SURE + 30 * f, every=p.EVERY)
    if "error" in r:
        sys.exit(f"{run}: 始められない（{r['error']}）")
    seen = lambda: b.local.api.of(run)
    t = time.time()
    while not any(e["token_only"] for e in seen()):
        if time.time() - t > p.WARM:
            sys.exit(f"{run}: 呼び出しが通るところまで行かない")
        time.sleep(.2)
    start = seen()[0]["t"]
    time.sleep(max(0, start + stop_at - time.time()))
    before = time.time(); b.stop("deny"); after = time.time()
    k.note(f"{run}: 動き始めて{after - start:.0f}秒で拒否を足した（操作に{after - before:.1f}秒）")
    asked, next_ask, said = [], after, False
    while time.time() < after + WATCH:
        ok = max((e["t"] for e in seen() if e["token_only"]), default=start)
        ng = [e["t"] for e in seen() if e["t"] > max(ok, after) and not e["token_only"]]
        if ng and not said:
            said = True; k.note(f"{run}: 断られ始めた（操作の{ng[0] - after:.0f}秒後）")
        if ng and ng[-1] - ng[0] >= SURE:
            break
        if ask and time.time() >= next_ask:
            next_ask = time.time() + ASK; ask_new_session(p, b, asked)
        time.sleep(min(1, p.EVERY))
    b.stop_all()
    ev = seen()
    p.store(b.a, f"{run}.json", {"run": run, "stop_at": stop_at, "rep": rep, "stop_call_s": round(after - before, 2), "summary": analyse(ev, asked, start, after),
            "new_sessions": [q | {"sent": p.rel(q["sent"], after), "t": p.rel(q["t"], after)} for q in asked],
            "events": [{"t": p.rel(e["t"], after), "seq": e["seq"], "ok": e["token_only"], "why": e["why"] if not e["token_only"] else "", "cred": e["cred"],
                        "cred_left_s": p.rel(e["cred_exp"] or None, e["t"]), "age_s": p.rel(e["t"], e["iat"]) if "iat" in e else None} for e in ev]})
    b.restore("deny")


def analyse(ev, asked, start, t0):
    rel = lambda t, o: None if t is None else round(t - o, 1)
    last = max((e for e in ev if e["token_only"]), key=lambda e: e["t"], default=None)
    ng = min((e for e in ev if not e["token_only"] and e["t"] > max(t0, last["t"])), key=lambda e: e["t"], default=None)
    firsts = {}                                            # 認証情報ごとに、最初に使った時刻
    for e in sorted(ev, key=lambda e: e["t"]):
        firsts.setdefault(e["cred"], e)
    new_ok = [q for q in asked if q["ok"]]; new_ng = [q for q in asked if not q["ok"] and not q["why"].startswith("通信")]
    return {"stop_from_start_s": rel(t0, start), "clean_before": all(e["token_only"] for e in ev if e["t"] <= t0),
            "last_ok_s": rel(last["t"], t0), "refused_s": rel(ng and ng["t"], t0), "refused_from_start_s": rel(ng and ng["t"], start), "why": ng and ng["why"],
            "cred_at_last_ok": last["cred"], "cred_at_refused": ng and ng["cred"],
            "creds": [{"n": n, "first_used_from_start_s": rel(e["t"], start), "left_s": rel(e["cred_exp"] or None, e["t"])} for n, e in firsts.items()],
            "new_session_last_ok_s": rel(new_ok[-1]["sent"], t0) if new_ok else None, "new_session_refused_s": rel(new_ng[0]["t"], t0) if new_ng else None,
            "new_session_why": new_ng[0]["why"] if new_ng else None}


def measure(p, a, args):
    p.OUT, p.USAGE = p.pathlib.Path(OUT), p.pathlib.Path(USAGE)
    p.MAX_MEASURE_S, p.MAX_AGENT_H = MAX_MEASURE_S, MAX_AGENT_H
    s = k.load()
    if "a" not in s.get("agents", {}) or "issuer" not in s:
        sys.exit("先に setup を終わらせる")
    if miss := p.tools_missing():
        sys.exit("入っていない: " + ", ".join(miss))
    with p.Local(s, args) as local:
        b = p.Bench(a, args, local, s)
        try:
            p.tidy(a, args)
            who = b.ready("a")["a"]
            if who["iss"].rstrip("/") != s["issuer"].rstrip("/"):
                sys.exit("トークンの発行元が、AWSの設定で見た発行元と違う。ここで止める")
            local.api.verify.issuer = who["iss"]; local.api.verify.keys.load()
            s["agents"]["a"]["sub"] = who["sub"]; k.save(s); local.grant(who["sub"])
            for rep in range(1, REPS + 1):
                for stop_at in STOPS:
                    if not (p.out_dir() / f"stop{stop_at}-{rep}.json").exists():
                        one(p, b, stop_at, rep)
        finally:
            b.stop_all()
    report(p)


def report(p):
    runs = sorted((json.loads(f.read_text()) for f in p.out_dir().glob("stop*.json")), key=lambda r: (r["stop_at"], r["rep"]))
    show = lambda v, none="-": none if v is None else v
    lines = ["| 拒否を足したタイミング（開始から） | 回 | 最後に通った（操作から） | 断られ始めた（操作から） | 断られ始めた（開始から） | 理由 | 認証情報（何個目 @開始からの秒、残りの秒） | 通った最後→断られた最初 | 新しいセッション（操作から。最後に通った→断られた） |",
             "|---|---|---|---|---|---|---|---|---|"]
    for r in runs:
        o = r["summary"]
        creds = "、".join(f"{c['n']}個目 @{c['first_used_from_start_s']}、残り{show(c['left_s'])}" for c in o["creds"])
        new = "試していない" if not r["new_sessions"] else f"{show(o['new_session_last_ok_s'], '一度も通らず')} → {show(o['new_session_refused_s'], '断られず')}"
        lines.append(f"| {o['stop_from_start_s']} | {r['rep']} | {o['last_ok_s']} | {show(o['refused_s'], '断られず')} | {show(o['refused_from_start_s'])} | {show(o['why'])}"
                     f"{'' if o['clean_before'] else '（足す前にも失敗あり）'} | {creds} | {o['cred_at_last_ok']}個目→{show(o['cred_at_refused'])}個目 | {new} |")
    text = f"記録: {len(runs)}回分  単位は秒。呼ぶ間隔は{p.EVERY}秒なので、その分の幅がある\n\n" + "\n".join(lines) + "\n"
    (p.out_dir() / "summary.md").write_text(text); print(text)
    print(f"エージェントが動いた時間（whyだけ）: {p.used():.2f}時間")

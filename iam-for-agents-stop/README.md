# 暴走したAIエージェントを、1つだけすぐに止められるか

同じIAMロールで動くAIエージェントのうち、1つだけが自分たちのAPIを呼び出し続けています。ほかのエージェントは動かしたまま、その1つをすぐに止めたい。AWSのIAM for agents（試用版）で付くエージェントごとの名前を使い、3つの止め方で、止まるまで何秒かかるかを測ります。

くわしい説明は記事にあります: [暴走したAIエージェントだけをすぐ止めたい。AWSのIAM for agentsで拒否しても4分以上動き続けた](https://qiita.com/Haradasn/items/556fbb3b99e844f8f48a)

## 結果（2026年12月31日、東京、AgentCore Runtime V2）

| 止め方（3回ずつ） | 動いているエージェントが、新しいトークンで呼び出せなくなるまで | 発行済みのトークン | 同じIAMロールのほかのエージェント |
|---|---|---|---|
| 呼び出し先のAPIで、そのエージェントの許可を消す | **次の呼び出し** | 使えなくなる | 影響なし |
| IAMロールに、そのエージェントを拒否する設定を足す | 約257秒 | 有効期限まで使える | 影響なし |
| エージェントに名前を付ける設定（テンプレート）を消す | 約9〜12秒 | 有効期限まで使える | 同じテンプレートなら、一緒に呼び出せなくなる |

拒否の設定は、足すタイミングを変えてもう6回測りました。

| 足したタイミング（動き始めから） | 足してから断られるまで | 動き始めてから断られるまで |
|---|---|---|
| 約46秒後 | 259秒、259秒 | **305秒、305秒** |
| 約151秒後 | 154秒、154秒 | **305秒、305秒** |
| 約401秒後 | 209秒、208秒 | **610秒、610秒** |

- 設定を足して約10秒後に、同じエージェントで新しく始めたセッションは、3回とも断られました。
- AWSが一度出した「許可する」という判定を約5分間使い回していると考えると、この結果に合います。ただし推測で、公式の説明は見つかっていません。
- [EKSで試した記事](https://builder.aws.com/content/3NnAiwvjt2UHwasX34Y22ZNw991)では、15秒後にはもう断られています。いつも約5分かかるとは言えません。

1回ごとの数字は [results/summary.md](results/summary.md) にあります。

## しくみ

| ファイル | 役割 |
|---|---|
| `agent/main.py` | AgentCore Runtimeで動く試験用エージェント。AIモデルは使わず、5秒ごとにトークンを取り直してAPIを呼ぶ |
| `api.py` | 手元のPCで動く注文API（データは架空）。トークンの署名を確かめ、[agentcore-openfga](https://github.com/Haradasn/agentcore-openfga) でOpenFGAに許可を問い合わせる |
| `poc.py` | 作る、測る、表にする、消す |
| `why.py` | 拒否の設定を足すタイミングを変えて測る（`poc.py why`） |
| `kitbase.py` | アカウントの確認や後片付けの部品 |

エージェントから手元のAPIに届くように、測る間だけ、Cloudflareの一時URL（cloudflaredのQuick Tunnel）でインターネットに公開します。実行ごとに作る合い言葉がない呼び出しには、404だけを返します。測り終わるか途中で止まると、一時URLも閉じます。

## 動かし方

**費用がかかります。** 試し用のアカウントで動かしてください。次の物が要ります。

- Python 3.12以上、AWSの認証情報
- [OpenFGA](https://openfga.dev/docs/getting-started/setup-openfga/overview) と [cloudflared](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/)。macOSなら `brew install openfga cloudflared` で入ります。測ったのはmacOSだけです

### 1. 3つの止め方を比べる（1時間半前後）

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python poc.py preflight --profile <プロファイル名>         # 読み取りだけ
.venv/bin/python poc.py plan --profile <プロファイル名>              # 作る物と費用の目安を表示
.venv/bin/python poc.py setup --yes --profile <プロファイル名>
.venv/bin/python poc.py measure --yes --profile <プロファイル名>     # 9回測り、out/summary.md に表を書く
.venv/bin/python poc.py teardown --yes --profile <プロファイル名>
.venv/bin/python poc.py check --profile <プロファイル名>             # 「残り: なし」を確かめる
```

### 2. 拒否の設定を足すタイミングを変える（1時間10分前後）

1を片付けてから始めます。エージェントは1つだけ作ります。

```bash
.venv/bin/python poc.py preflight --profile <プロファイル名>
.venv/bin/python poc.py plan --only-a --profile <プロファイル名>
.venv/bin/python poc.py setup --yes --only-a --profile <プロファイル名>
.venv/bin/python poc.py why --yes --profile <プロファイル名>         # 6回測り、out-why/summary.md に表を書く
.venv/bin/python poc.py teardown --yes --profile <プロファイル名>
.venv/bin/python poc.py check --profile <プロファイル名>
```

- 測る間は、PCをスリープさせないでください。
- 途中で止まっても、同じ `measure` か `why` をもう一度動かすと、済んだ回は飛ばして続きから測ります。初めから測り直すときは、`out/` と `usage.json`（2は `out-why/` と `usage-why.json`）を別の場所に移します。

## 作る物と片付け
- **AWS:** 名前の発行元（workload identity provider）1個、テンプレート1個、IAMロール1個、S3バケット1個、AgentCore Runtime 2個（1の最後に、1個を作り直します）、CloudWatchのロググループ
- **手元のPC:** このフォルダの中のファイルだけです。OpenFGAのデータはメモリ上だけで、止めると消えます

`setup` や測定が途中で失敗したら、またはCtrl+Cで止めたら、必ず `teardown --yes` をしてください。自動では消えません。

- 作った物には実行の番号を付け、`teardown` は今の実行の番号の物だけを消します。
- 前の実行の残りも消すときは、ほかで動いていないことを確かめてから `teardown --yes --leftovers` を使います。
- 動いているエージェントは、消し忘れても、1回につき長くて25分でAWS側が終わらせます。

## 費用
今回エージェントが動いた時間は、1が1.68時間、2が0.74時間でした。AWSのCost Explorerでは、12月31日（UTC）のAgentCore Runtimeの費用は、合わせて約0.10ドルでした。平均すると約0.09 vCPU、約1.8GBです。

- 計算には、東京のAgentCore Runtime V2（ARM）の単価を使いました（1 vCPU時間0.1276ドル、1GB時間0.0169ドル、2026年12月29日の価格表）。`plan` の金額も、`--region` を変えても東京の単価のままです。S3とログの料金は入っていません。
- エージェントが動いた時間が、1は通算4.5時間、2は通算1.8時間に届くとスクリプトが止まります。2 vCPU、8GBを使い切ったとしても、1は約1.76ドル、2は約0.70ドルです。
- IAM for agentsの名前付けは、試用版の間は[追加料金がかかりません](https://docs.aws.amazon.com/IAM/latest/UserGuide/agent-workload-identity.html)。

## 測り方の限界
- IAM for agentsは試用版です。正式版では、動きも設定の方法も変わるかもしれません。
- 5秒ごとに呼び出すので、止まった時刻には約5秒の幅があります。「次の呼び出し」は、許可を消したあと最初に届いた呼び出しを断ったという意味です。
- OpenFGAは1台で、キャッシュを使わず `HIGHER_CONSISTENCY` で問い合わせました。複数台やキャッシュありでは変わるかもしれません。
- 測ったのは、トークンの発行と、自分たちのAPIへの呼び出しだけです。S3など、AWSのサービスを直接呼ぶ場合は測っていません。
- 1の9回を測ったあと、実行の番号、前の残りの確認、トークンの公開鍵の読み込み方、認証情報の記録を足したり直したりしました。止める操作と、エージェントがAPIを呼ぶ流れは同じです。1を今のコードで通したのは、偽のAWSを使ったテストだけです。

## テスト
AWSにもCloudflareにもつながりません。AWSは偽物で、OpenFGA、注文API、エージェントの呼び出しは手元で本当に動かします。`openfga` が要ります。

```bash
.venv/bin/pip install -r requirements-dev.txt && .venv/bin/python -m pytest -q tests
```

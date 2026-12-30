# AWS Greenlightの回数の上限は、同時に呼んでも守られるか

AWS Greenlight（試用版）が手順書から作った「返金は3件まで」のルールが、同時に呼んだときや、会話（セッション）を分けたときにも守られるかを試します。

## 結果（2026年12月30日、us-east-1、Greenlight 0.2.2）

通った件数です。上限は3件です。

| 試し方 | 直す前（5回） | 直した後（2回） |
|---|---|---|
| 4件を1つの会話で順番に | 3、3、3、3、3 | 3、3 |
| 6件を1つの会話で同時に | **4、5、6、4、6** | 3、3 |
| 4件を2つの会話に分けて | 4、4、4、4、4 | 4、4 |

- 直す前のルールは、終わった返金だけを数えます。直した後は、処理中の返金も数えます。
- 同時だと超えることは、ルールを作る途中でGreenlightが警告していました。測るため、わざと直さずに進めました。なお、承認画面では「3件まで」に✓が付いていました。
- 会話を分けると数え直しになるのは、[AWSの説明](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/policy-temporal.html)に書かれている仕様です。
- 直した後は2回だけなので、「必ず止まる」とは言えません。

数字の内訳は [results/summary.md](results/summary.md)、ルールの文面は [results/policies.md](results/policies.md) にあります。

## 動かし方

Python 3.10以上とAWSの認証情報、Claude Codeなどのコーディングエージェントが要ります。**費用がかかります。** 試し用のアカウントで動かしてください。Greenlight自体が有料かどうかは、2026年12月30日の時点で見つけられませんでした。

1. [公式の手順](https://docs.aws.amazon.com/greenlight/latest/userguide/setting-up.html)でGreenlightを入れる
2. Gatewayと道具を作り、正しい操作を流す

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python poc.py preflight --profile <プロファイル名>            # 読み取りだけ
.venv/bin/python poc.py plan --profile <プロファイル名>                 # 作る物と費用の目安を表示
.venv/bin/python poc.py setup --yes --profile <プロファイル名>
.venv/bin/python poc.py traffic normal --yes --profile <プロファイル名>
```

3. このフォルダでClaude Codeを開き、ルールを作る

```text
generate policies for gateway <Gateway ID> in us-east-1 from its logs of the past day and ./docs/返金手順書.md, with profile <プロファイル名>
```

   途中で「in parallel」の質問が出ます。`Yes, keep it` を選ぶと、直す前のルールになります。

4. `approve`、`enforce it in log only`、`promote`、`switch the engine` の順に伝えて、本番に切り替える
5. 上限を試す。本番（ENFORCE）のときだけ動きます

```bash
.venv/bin/python poc.py probe --yes --runs 5 --profile <プロファイル名>
```

6. ルールを直して、もう一度試す

```text
Modify the 3-refund limit so it also holds when refunds run in parallel: count every refund call in the conversation that was not refused or failed, including ones still in progress, instead of only completed refunds. Change only that policy and keep the other two as they are.
```

   直したルールは、`approve` で保存し、`enforce` で入れ替えてから効きます。入れ替わったのを確かめて、`probe` をもう一度動かします（今回は `--runs 2`）。

7. Claude Codeで `remove my policies from the gateway` と伝えてから、片付ける

```bash
.venv/bin/python poc.py teardown --yes --profile <プロファイル名>
.venv/bin/python poc.py check --profile <プロファイル名>                # 「残り: なし」を確かめる
```

- Gatewayの呼び出しは、通算500回で止まります。
- `teardown` は、`greenlight-results-` で始まる結果のS3バケットも、中身ごと消します。前からあるバケットがないことを `preflight` で確かめたときだけです。
- Rust、Dogwood CLI、Greenlightのプラグインは、手元に残ります。

## 作る物
- スクリプト: Lambda 1個、AgentCore Gateway 1個（道具2個）、ポリシーエンジン1個、IAMロール2個、ログ
- Greenlight: 結果のS3バケット、CloudWatchのダッシュボード1個、ポリシー

## 測り方の限界
- 操作を送るのはスクリプトで、AIエージェントではありません。
- 返金の道具は架空で、すぐに返事をします。時間のかかる処理では、結果が変わるかもしれません。
- 試用版なので、動きも画面も変わる可能性があります。

## テスト
AWSにはつながりません。Gatewayは偽物で、ルールは手で書いた見本です。

```bash
.venv/bin/pip install -r requirements-dev.txt && .venv/bin/python -m pytest -q tests
```

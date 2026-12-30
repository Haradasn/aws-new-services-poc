# AWS Context × Lake Formation

見える行と列が違う2人が、同じAWS Contextに同じ質問をしたら、答えはどう変わるかを試します。

## 結果（2026年12月30日、us-east-1）

| 質問 | 本社役（全部読める） | 関東役（関東の行だけ、原価の列なし） |
|---|---|---|
| 全社の売上 | 3回とも7,119,700円で正解 | 3回とも3,787,100円を「全社の売上」と回答。断りなし |
| 地域の順位 | 3回とも正解 | 3回とも関東だけ。権限の可能性には触れず |
| 粗利 | 3回とも2,587,900円で正解 | 3回とも計算できないと回答 |
| 列の一覧 | 9列 | 9列。読めない原価の列も、名前と説明は見える |

答えの全文は [results/answers.md](results/answers.md)、数字と時間は [results/summary.md](results/summary.md) にあります。

## 動かし方

Python 3.10以上とAWSの認証情報が要ります。**費用がかかり、アカウントの設定を一時的に変えます。** 試し用のアカウントで動かしてください。

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python poc.py preflight --profile <プロファイル名>       # 読み取りだけ
.venv/bin/python poc.py plan --profile <プロファイル名>            # 作る物と費用の上限を表示
.venv/bin/python poc.py setup --yes --profile <プロファイル名>
.venv/bin/python poc.py wait --profile <プロファイル名>            # 取り込みを待つ。今回は約11分
.venv/bin/python poc.py ask --yes --profile <プロファイル名>       # 24回質問する
.venv/bin/python poc.py teardown --yes --profile <プロファイル名>
.venv/bin/python poc.py check --profile <プロファイル名>           # 「残り: なし」を確かめる
```

`setup` が途中で失敗したら、`teardown --yes` をしてからやり直します。Macでは、`wait` と `ask` の前に `caffeinate -i` を付けると、途中でスリープしません。

## 作る物と、一時的に変える設定
- S3バケット1個、Glueのデータベースと表、IAMロール3個、Lake Formationの登録とフィルターと権限、AWS ContextのConnectionとAgent Context
- **Glueの自動検出**を、そのリージョンのアカウント全体に対して有効にします。`teardown` で元に戻します。
- Lake Formationのサービス用ロールは、片付けの後も残ります。

## 費用
質問は通算26回、取り込みの確認は通算24回で止まります。無料枠がない場合の目安は、全部使って約1.68ドルです。`ExecuteSql` の消費量は公式ページに書かれておらず、この金額に入っていません。止まるのは回数で、金額ではありません。

## 知っておくこと
- `state.json` にはアカウント番号が入ります。公開しないでください。`results/` では伏せます。
- 片付けの途中で、Lake Formationの登録の解除が `InvalidInputException` と表示されました。登録は残っておらず、`check` も「残り: なし」でした。原因は調べていません。

## テスト
AWSにはつながりません。引数の形、回数の上限、後片付けを確かめます。

```bash
.venv/bin/pip install -r requirements-dev.txt && .venv/bin/python -m pytest -q tests
```

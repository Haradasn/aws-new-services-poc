# AWSの新しいサービスを試したコードと結果

AWSの新しいサービスを個人で試したときの、検証コードと測定結果です。記事の数字は、ここにあるコードで測りました。

| フォルダ | 試したこと | リージョン |
|---|---|---|
| [context-lakeformation](context-lakeformation/) | AWS Contextに、見える行と列が違う2人が同じ質問をしたら、答えはどう変わるか | us-east-1 |
| [greenlight-refund-limit](greenlight-refund-limit/) | AWS Greenlightで作った「返金は3件まで」は、同時に呼んでも守られるか | us-east-1 |
| [microvm-resume](microvm-resume/) | Lambda MicroVMsを止めて再開するのに何秒かかるか | ap-northeast-1 |

## 動かす前に
- **AWSの費用がかかります。** どれも `plan` で、作る物と費用の目安を見られます。
- 試し用のアカウントで動かしてください。作る、課金する、消すコマンドには `--yes` が必要です。
- 終わったら `teardown --yes` で消し、`check` で「残り: なし」を確かめてください。
- データはすべて架空です。コードと資料に出てくる12桁の番号は、`123456789012` や `111122223333` のような見本の番号です。

測定したあと、案内の文、オプションの名前、始める前の確認、費用の表示を公開用に直しました。AWSを呼ぶ処理は測定のときと同じです。

コードと下書きにはClaudeとClaude Codeを使いました。

## ライセンス
[MIT](LICENSE)

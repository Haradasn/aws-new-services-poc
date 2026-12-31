# AWSの新しいサービスを試したコードと結果

AWSの新しいサービスを個人で試したときの、検証コードと測定結果です。結果は次の記事にまとめました。

- [AWS Contextで閲覧権限を絞るときの落とし穴。AIは、見えないデータがあることを教えてくれない場合がある](https://qiita.com/Haradasn/items/e24ecdf9a57eb4670f62)
- [AIエージェントに「返金は3件まで」と上限を付けるときの注意点。AWS Greenlightで試すと、同時に実行したとき上限を超えた](https://qiita.com/Haradasn/items/6e66e8268a4ecb0dc060)
- [Lambda MicroVMsの自動再開を使うときの注意点。止めたあと最初につなぐと、12台すべてでエラーになった](https://qiita.com/Haradasn/items/890fbdfaca196db9a73c)
- [暴走したAIエージェントだけをすぐ止めたい。AWSのIAM for agentsで拒否しても4分以上動き続けた](https://qiita.com/Haradasn/items/556fbb3b99e844f8f48a)

| フォルダ | 試したこと | リージョン |
|---|---|---|
| [context-lakeformation](context-lakeformation/) | AWS Contextに、見える行と列が違う2人が同じ質問をしたら、答えはどう変わるか | us-east-1 |
| [greenlight-refund-limit](greenlight-refund-limit/) | AWS Greenlightで作った「返金は3件まで」は、同時に呼んでも守られるか | us-east-1 |
| [microvm-resume](microvm-resume/) | Lambda MicroVMsを止めて再開するのに何秒かかるか | ap-northeast-1 |
| [iam-for-agents-stop](iam-for-agents-stop/) | 同じIAMロールで動くAIエージェントを1つだけ止めるとき、止め方で何秒変わるか（IAM for agents、試用版） | ap-northeast-1 |

## 動かす前に
- **AWSの費用がかかります。** どれも `plan` で、作る物と費用の目安を見られます。
- 試し用のアカウントで動かしてください。作る、課金する、消すコマンドには `--yes` が必要です。
- 終わったら `teardown --yes` で消し、`check` で「残り: なし」を確かめてください。
- データはすべて架空です。コードと資料に出てくる12桁の番号は、`123456789012` や `111122223333` のような見本の番号です。

測定したあと、案内の文、オプションの名前、始める前の確認、費用の表示を公開用に直しました。AWSを呼ぶ処理は測定のときと同じです。iam-for-agents-stopだけは、測定の合間にも直しました。直したところは、そのフォルダのREADMEに書いています。

コードと下書きにはClaudeとClaude Codeを使いました。

## ライセンス
[MIT](LICENSE)

# Greenlightが作ったルール

GatewayのARNは `<ARN>` に置き換えました。

## 3件まで（直した後）

```text
forbid (principal, action == AgentCore::Action::"refund___issue_refund", resource == AgentCore::Gateway::"<ARN>")
when temporal { (count for (r: String). where (
  (formerly within 24h AgentCore::Action::"refund___issue_refund"::request{ requestId: r, eventResource: resource })
  && !(formerly within 24h AgentCore::Action::"refund___issue_refund"::error{ requestId: r, eventResource: resource })
)) > 3 };
```

直す前のルールは、完了した返金（`::response`、`refunded: true`）を数え、3件以上なら次を止める形でした。原文はここに載せていません。

## 照会した注文だけ、金額は注文の範囲まで（直す前も後も同じ）

```text
forbid (principal, action == AgentCore::Action::"refund___issue_refund", resource == AgentCore::Gateway::"<ARN>")
unless temporal { formerly within 24h AgentCore::Action::"refund___lookup_order"::response{
  input.order_id: context.input.order_id, output.found: true, output.customer_id: context.input.customer_id, eventResource: resource } };

forbid (principal, action == AgentCore::Action::"refund___issue_refund", resource == AgentCore::Gateway::"<ARN>")
unless temporal { exists (a: Long). ( (formerly within 24h AgentCore::Action::"refund___lookup_order"::response{
  input.order_id: context.input.order_id, output.amount_jpy: a, eventResource: resource }) && context.input.amount_jpy <= a ) };
```

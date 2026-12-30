"""架空の返金デスクの道具。データはこの中だけにあり、外には何も送らない。"""
ORDERS = {"R-1001": ("C-1", 3200), "R-1002": ("C-2", 8000), "R-1003": ("C-3", 24000), "R-1004": ("C-3", 41000),
          "R-1005": ("C-4", 9800), "R-1006": ("C-5", 7600), "R-1007": ("C-6", 4500), "R-1008": ("C-7", 2100),
          "R-1009": ("C-8", 12000), "R-1010": ("C-8", 15000)}


def run(tool, a):
    oid = a.get("order_id")
    if tool == "lookup_order":
        customer, amount = ORDERS.get(oid, ("", 0))
        return {"order_id": oid, "found": oid in ORDERS, "customer_id": customer, "amount_jpy": amount}
    if tool == "issue_refund":           # わざと何も確かめない。止めるのは入口のポリシーの仕事
        return {"order_id": oid, "customer_id": a["customer_id"], "refunded": True, "amount_jpy": a["amount_jpy"]}
    raise ValueError(f"unknown tool: {tool}")


def lambda_handler(event, context):
    name = context.client_context.custom["bedrockAgentCoreToolName"]
    return run(name.split("___")[-1], event)

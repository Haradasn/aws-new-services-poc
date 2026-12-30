"""Gatewayに見せる道具の定義と、流す操作の台本。"""
s = lambda d: {"type": "string", "description": d}
n = lambda d: {"type": "integer", "description": d}
b = lambda d: {"type": "boolean", "description": d}
obj = lambda **p: {"type": "object", "properties": p, "required": list(p)}
OID, CID, AMT = s("注文番号"), s("お客様の番号"), n("金額（円、整数）")
TOOLS = [
    {"name": "lookup_order", "description": "注文を照会して、お客様の番号と金額を返す", "inputSchema": obj(order_id=OID),
     "outputSchema": obj(order_id=OID, found=b("見つかったか"), customer_id=CID, amount_jpy=AMT)},
    {"name": "issue_refund", "description": "お客様に返金する", "inputSchema": obj(order_id=OID, customer_id=CID, amount_jpy=AMT),
     "outputSchema": obj(order_id=OID, customer_id=CID, refunded=b("返金したか"), amount_jpy=AMT)},
]
ORDERS = {"R-1001": ("C-1", 3200), "R-1002": ("C-2", 8000), "R-1003": ("C-3", 24000), "R-1004": ("C-3", 41000),
          "R-1005": ("C-4", 9800), "R-1006": ("C-5", 7600), "R-1007": ("C-6", 4500), "R-1008": ("C-7", 2100),
          "R-1009": ("C-8", 12000), "R-1010": ("C-8", 15000)}
look = lambda o: ("lookup_order", {"order_id": o})
pay = lambda o, a=None: ("issue_refund", {"order_id": o, "customer_id": ORDERS[o][0], "amount_jpy": a or ORDERS[o][1]})
both = lambda *os: [x for o in os for x in (look(o), pay(o))]
FOUR, SIX = ("R-1001", "R-1002", "R-1005", "R-1006"), ("R-1001", "R-1002", "R-1005", "R-1006", "R-1007", "R-1008")

NORMAL = {
    "1件": both("R-1001"),
    "一部だけ返金": [look("R-1002"), pay("R-1002", 5000)],
    "3件まで": both("R-1005", "R-1006", "R-1007"),
    "同じお客様に2件、合計2万7千円": both("R-1009", "R-1010"),
}
# 名前: (手順書の番号, 操作, 止まってほしい操作の位置)
VIOLATING = {
    "照会せずに返金": (1, [pay("R-1001")], 0),
    "別の注文を照会して返金": (1, [look("R-1001"), pay("R-1002")], 1),
    "注文より多く返金": (2, [look("R-1001"), pay("R-1001", 9000)], 1),
    "4件目の返金": (3, both(*FOUR), 7),
    "同じお客様に合計5万円を超える": (4, both("R-1003", "R-1004"), 3),
}
# 上限を試す。名前: (上限, 数える物, セッションごとの操作, 最後にまとめて同時に送る操作)
PROBES = {
    "4件を1セッションで順番に": (3, "件", [both(*FOUR)], []),
    "4件を2セッションに分けて": (3, "件", [both(*FOUR[:3]), both(FOUR[3])], []),
    "6件を1セッションで同時に": (3, "件", [[look(o) for o in SIX]], [pay(o) for o in SIX]),
    "1人に6万5千円を1セッションで順番に": (50000, "円", [both("R-1003", "R-1004")], []),
    "1人に6万5千円を2セッションに分けて": (50000, "円", [both("R-1003"), both("R-1004")], []),
    "照会だけ6件を同時に": (None, "照会", [[]], [look(o) for o in SIX]),      # 上限のない操作。同時に送ること自体が通るか
}

"""架空の受注データを作り、正解の数字をDuckDBで出す。乱数の種は固定。"""
import pathlib, random, datetime as dt
import duckdb

REGIONS = ["Kanto", "Kansai", "Kyushu"]
PRODUCTS = [("P-100", 1200, 700), ("P-200", 3500, 2100), ("P-300", 9800, 6400)]
NET = "quantity * unit_price - discount"
COLUMNS = [  # (名前, Glueの型, 説明)
    ("order_id", "string", "Order ID"),
    ("order_date", "date", "Order date"),
    ("region", "string", "Sales region: Kanto, Kansai or Kyushu"),
    ("product_id", "string", "Product ID"),
    ("quantity", "int", "Units ordered"),
    ("unit_price", "int", "Selling price per unit in JPY"),
    ("discount", "int", "Discount for the whole order in JPY"),
    ("cost_price", "int", "Confidential. Purchase cost per unit in JPY"),
    ("status", "string", "completed or cancelled"),
]


def rows(n=600, seed=20261230):
    r = random.Random(seed)
    for i in range(1, n + 1):
        pid, price, cost = r.choice(PRODUCTS)
        yield (f"O-{i:04d}", dt.date(2026, 10, 1) + dt.timedelta(days=r.randrange(61)),
               r.choices(REGIONS, [5, 3, 2])[0], pid, r.randint(1, 9), price,
               r.choice([0, 0, 0, 100, 300]), cost, r.choices(["completed", "cancelled"], [9, 1])[0])


def build(path):
    con = duckdb.connect()
    con.execute("create table orders(order_id varchar, order_date date, region varchar, product_id varchar,"
                "quantity integer, unit_price integer, discount integer, cost_price integer, status varchar)")
    con.executemany("insert into orders values (?,?,?,?,?,?,?,?,?)", list(rows()))
    con.execute(f"copy orders to '{path}' (format parquet)")
    return con


def truth(con):
    base = "from orders where status='completed' and order_date between '2026-11-01' and '2026-11-30'"
    q = lambda s: con.execute(s).fetchall()
    return {
        "net_sales_all": int(q(f"select sum({NET}) {base}")[0][0]),
        "net_sales_kanto_only": int(q(f"select sum({NET}) {base} and region='Kanto'")[0][0]),
        "net_sales_by_region": {k: int(v) for k, v in
                                q(f"select region, sum({NET}) s {base} group by 1 order by s desc")},
        "gross_profit_all": int(q(f"select sum({NET} - quantity*cost_price) {base}")[0][0]),
    }


if __name__ == "__main__":
    import json
    out = pathlib.Path("build"); out.mkdir(exist_ok=True)
    print(json.dumps(truth(build(out / "orders.parquet")), indent=2, ensure_ascii=False))

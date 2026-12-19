PRAGMA journal_mode = MEMORY;
PRAGMA synchronous = OFF;
PRAGMA temp_store = MEMORY;
PRAGMA cache_size = -16000;

CREATE TABLE customers (
  cid INTEGER PRIMARY KEY,
  region INTEGER NOT NULL,
  tier INTEGER NOT NULL,
  name TEXT NOT NULL,
  score INTEGER NOT NULL
);

CREATE TABLE orders (
  oid INTEGER PRIMARY KEY,
  cid INTEGER NOT NULL,
  cat INTEGER NOT NULL,
  qty INTEGER NOT NULL,
  price INTEGER NOT NULL,
  status INTEGER NOT NULL,
  note TEXT NOT NULL
);

WITH RECURSIVE cnt(x) AS (
  SELECT 1 UNION ALL SELECT x + 1 FROM cnt WHERE x < 4000
)
INSERT INTO customers(cid, region, tier, name, score)
SELECT x, (x * 7) % 16, (x * 13) % 5, 'cust_' || x || '_' || ((x * 31) % 97), (x * 2654435761) % 10000
FROM cnt;

WITH RECURSIVE cnt(x) AS (
  SELECT 1 UNION ALL SELECT x + 1 FROM cnt WHERE x < 18000
)
INSERT INTO orders(oid, cid, cat, qty, price, status, note)
SELECT x, ((x * 17) % 4000) + 1, (x * 11) % 32, (x % 20) + 1, ((x * 29) % 500) + 10,
       (x * 3) % 4, 'ord_' || (x % 1000) || '_k' || ((x * 19) % 53)
FROM cnt;

CREATE INDEX idx_orders_cid ON orders(cid);
CREATE INDEX idx_orders_cat_status ON orders(cat, status);
CREATE INDEX idx_cust_region_tier ON customers(region, tier);

CREATE VIEW v_active_orders AS
SELECT o.oid, o.cid, o.cat, o.qty * o.price AS amt, c.region, c.tier, c.score,
       UPPER(SUBSTR(o.note, 1, 8)) AS tag
FROM orders o JOIN customers c ON o.cid = c.cid
WHERE o.status != 3;

SELECT region, tier, COUNT(*), SUM(amt), AVG(score),
       RANK() OVER (PARTITION BY region ORDER BY SUM(amt) DESC) AS rnk
FROM v_active_orders
WHERE cat BETWEEN 3 AND 24 AND score > 2000
GROUP BY region, tier
HAVING COUNT(*) > 5
ORDER BY region, rnk;

SELECT o.cat, COUNT(*), MIN(o.price), MAX(o.price), SUM(o.qty),
       SUM(CASE WHEN o.note LIKE '%_k1%' THEN 1 ELSE 0 END) AS k1_hits
FROM orders o
WHERE o.cid IN (SELECT cid FROM customers WHERE tier >= 2 AND region < 10)
GROUP BY o.cat
ORDER BY o.cat;

WITH ranked AS (
  SELECT oid, cid, cat, qty * price AS amt,
         ROW_NUMBER() OVER (PARTITION BY cat ORDER BY qty * price DESC, oid) AS rn
  FROM orders
)
SELECT cat, COUNT(*), SUM(amt), AVG(amt)
FROM ranked
WHERE rn <= 50
GROUP BY cat
ORDER BY cat;

UPDATE orders SET price = price + (oid % 7), note = REPLACE(note, 'ord_', 'u_')
WHERE status = 1 AND cat < 16;

SELECT SUM(qty * price), COUNT(DISTINCT cid),
       SUM(CASE WHEN status = 0 THEN 1 ELSE 0 END),
       COALESCE(MAX(CASE WHEN price > 490 THEN cid END), 0)
FROM orders
WHERE price > 120;

DELETE FROM orders WHERE status = 3 AND (oid % 5) = 0;

SELECT c.region, COUNT(o.oid), SUM(COALESCE(o.price, 0))
FROM customers c LEFT JOIN orders o ON c.cid = o.cid AND o.cat = (c.region * 2)
GROUP BY c.region
ORDER BY c.region;

CREATE OR REPLACE VIEW raw_orders AS
SELECT * FROM read_csv_auto('work/dataset/orders.csv', header = true, all_varchar = true);
CREATE OR REPLACE VIEW stores AS
SELECT * FROM read_csv_auto('work/dataset/stores.csv', header = true, all_varchar = true);
CREATE OR REPLACE VIEW assignments AS
SELECT * FROM read_csv_auto('work/dataset/experiment_assignment.csv', header = true, all_varchar = true);
CREATE OR REPLACE VIEW rider_costs AS
SELECT hour::INTEGER AS hour, rider_cost_per_order::DOUBLE AS rider_cost
FROM read_csv_auto('work/dataset/cost_rider_by_hour.csv', header = true);

-- Canonicalize timestamps before any launch-date or night-window logic.
-- A trailing Z means UTC; timestamps without a zone are already IST.
CREATE OR REPLACE VIEW orders_typed AS
SELECT
  *,
  CASE WHEN regexp_matches(trim(created_at), 'Z$')
    THEN (try_cast(created_at AS TIMESTAMPTZ) AT TIME ZONE 'Asia/Kolkata')
    ELSE try_cast(created_at AS TIMESTAMP)
  END AS created_ist,
  lower(trim(city)) AS city_key,
  try_cast(gmv AS DOUBLE) AS gmv_num,
  try_cast(discount AS DOUBLE) AS discount_num,
  try_cast(delivery_fee AS DOUBLE) AS delivery_fee_num,
  try_cast(promised_minutes AS DOUBLE) AS promised_num,
  try_cast(delivered_minutes AS DOUBLE) AS delivered_num,
  lower(trim(is_test)) IN ('true','1','yes') AS test_flag
FROM raw_orders;

CREATE OR REPLACE VIEW orders_canonical AS
SELECT
  *,
  CASE city_key
    WHEN 'bangalore' THEN 'Bengaluru' WHEN 'blr' THEN 'Bengaluru' WHEN 'bengaluru' THEN 'Bengaluru'
    WHEN 'bombay' THEN 'Mumbai' WHEN 'mumbai' THEN 'Mumbai'
    WHEN 'gurgaon' THEN 'Gurugram' WHEN 'gurugram' THEN 'Gurugram'
    WHEN 'hyd' THEN 'Hyderabad' WHEN 'hyderabad' THEN 'Hyderabad'
    ELSE initcap(city_key)
  END AS city_clean,
  hour(created_ist) AS hour_ist,
  CAST(created_ist AS DATE) AS order_date,
  hour(created_ist) < 4 AS is_night,
  regexp_matches(trim(created_at), 'Z$') AS raw_timestamp_utc
FROM orders_typed;

-- Keep the first non-test occurrence per order_id. Refunds have a -R order_id
-- suffix and are not mistaken for duplicate sales orders.
CREATE OR REPLACE VIEW orders_dedup AS
SELECT * EXCLUDE (rn)
FROM (
  SELECT *, row_number() OVER (PARTITION BY order_id ORDER BY created_ist, order_id) AS rn
  FROM orders_canonical WHERE NOT test_flag
)
WHERE rn = 1;

CREATE OR REPLACE VIEW refund_by_order AS
SELECT regexp_replace(order_id, '-R$', '') AS order_id,
       sum(abs(gmv_num)) AS refunded_gmv
FROM orders_dedup
WHERE upper(status) = 'REFUNDED'
GROUP BY 1;

CREATE OR REPLACE VIEW delivered AS
SELECT o.*,
       coalesce(r.refunded_gmv, 0) AS refunded_gmv,
       o.gmv_num - coalesce(r.refunded_gmv, 0) AS net_gmv
FROM orders_dedup o
LEFT JOIN refund_by_order r USING (order_id)
WHERE upper(o.status) = 'DELIVERED';

CREATE OR REPLACE VIEW since_launch AS
SELECT * FROM delivered WHERE created_ist >= TIMESTAMP '2026-09-28 00:00:00';

-- Calculated on night-enabled store-nights, with the fixed cost represented
-- once per store per calendar date even when that store-night had no orders.
CREATE OR REPLACE VIEW night_store_calendar AS
WITH bounds AS (
  SELECT DATE '2026-09-28' AS start_date, max(order_date) AS end_date FROM since_launch
), dates AS (
  SELECT unnest(generate_series(start_date, end_date, INTERVAL 1 DAY))::DATE AS night_date FROM bounds
)
SELECT s.store_id, s.city_clean, d.night_date, 2300.0 AS store_night_cost
FROM (SELECT store_id, CASE lower(trim(city))
         WHEN 'bangalore' THEN 'Bengaluru' WHEN 'blr' THEN 'Bengaluru' WHEN 'bengaluru' THEN 'Bengaluru'
         WHEN 'bombay' THEN 'Mumbai' WHEN 'mumbai' THEN 'Mumbai'
         WHEN 'gurgaon' THEN 'Gurugram' WHEN 'gurugram' THEN 'Gurugram'
         WHEN 'hyd' THEN 'Hyderabad' WHEN 'hyderabad' THEN 'Hyderabad' ELSE initcap(trim(city)) END AS city_clean
      FROM stores WHERE lower(trim(night_enabled)) IN ('true','1','yes')) s
CROSS JOIN dates d;

CREATE OR REPLACE VIEW night_store_counts AS
SELECT store_id, order_date, count(*) AS store_night_orders
FROM since_launch
WHERE is_night
GROUP BY 1, 2;

CREATE OR REPLACE VIEW order_economics AS
SELECT o.*,
       c.rider_cost,
       7.0 AS packaging_cost,
       CASE WHEN o.is_night AND ns.store_id IS NOT NULL
            THEN ns.store_night_cost / nullif(nc.store_night_orders, 0)
            ELSE 0 END AS allocated_store_cost,
       0.22 * (o.gmv_num - o.discount_num) + o.delivery_fee_num
         - c.rider_cost - 7.0
         - CASE WHEN o.is_night AND ns.store_id IS NOT NULL
                THEN ns.store_night_cost / nullif(nc.store_night_orders, 0)
                ELSE 0 END AS contribution
FROM since_launch o
JOIN rider_costs c ON c.hour = o.hour_ist
LEFT JOIN stores st ON st.store_id = o.store_id
LEFT JOIN night_store_calendar ns ON ns.store_id = o.store_id AND ns.night_date = o.order_date
LEFT JOIN night_store_counts nc ON nc.store_id = o.store_id AND nc.order_date = o.order_date;

-- Q1
SELECT count(*) AS delivered_orders_all_weeks FROM delivered;

-- Q2
SELECT city_clean AS city, round(sum(net_gmv), 2) AS net_gmv_inr
FROM since_launch GROUP BY 1 ORDER BY 2 DESC;

-- Q3
SELECT round(100.0 * count(*) FILTER (WHERE is_night) / count(*), 2) AS night_order_share_pct
FROM since_launch;

-- Q4
SELECT CASE WHEN is_night THEN 'night' ELSE 'day' END AS hour_band,
       round(avg(gmv_num), 2) AS average_gmv_inr
FROM since_launch GROUP BY 1 ORDER BY 1;

-- Q5
SELECT CASE WHEN is_night THEN 'night' ELSE 'day' END AS hour_band,
       round(100.0 * avg((delivered_num <= promised_num)::INTEGER), 2) AS on_time_pct
FROM since_launch GROUP BY 1 ORDER BY 1;

-- Q6 (per-order cost; idle store-night costs are reported in the following query)
SELECT CASE WHEN is_night THEN 'night' ELSE 'day' END AS hour_band,
       round(avg(contribution), 2) AS contribution_per_order_inr
FROM order_economics GROUP BY 1 ORDER BY 1;

-- Fixed night-store cost coverage, including zero-order store-nights.
SELECT count(*) AS store_nights,
       count(*) FILTER (WHERE nc.store_id IS NULL) AS zero_order_store_nights,
       sum(n.store_night_cost) AS total_store_cost_inr
FROM night_store_calendar n
LEFT JOIN night_store_counts nc ON nc.store_id=n.store_id AND nc.order_date=n.night_date;

-- Q7
SELECT city_clean AS city, round(avg(contribution), 2) AS night_contribution_per_order_inr
FROM order_economics WHERE is_night
GROUP BY 1 ORDER BY 2 ASC LIMIT 1;

-- Q8
WITH counts AS (
  SELECT customer_id, count(*) AS night_orders FROM since_launch WHERE is_night GROUP BY 1
)
SELECT round(100.0 * count(*) FILTER (WHERE night_orders >= 2) / count(*), 2) AS night_repeat_pct
FROM counts;

-- Q9
SELECT CASE WHEN is_night THEN 'night' ELSE 'day' END AS hour_band,
       round(100.0 * sum(refunded_gmv) / sum(gmv_num), 2) AS refund_rate_pct
FROM since_launch GROUP BY 1 ORDER BY 1;

-- Q10
SELECT count(*) - count(DISTINCT order_id) AS duplicate_order_rows_removed
FROM orders_canonical WHERE NOT test_flag;

-- Q11
SELECT count(*) FILTER (WHERE raw_timestamp_utc) AS raw_utc_timestamp_rows
FROM orders_canonical;

-- Q12; all assigned users in the denominator, including users with zero orders.
WITH assigned AS (
  SELECT customer_id, experiment_group FROM assignments
), per_user AS (
  SELECT a.customer_id, a.experiment_group, count(o.order_id) AS night_orders
  FROM assigned a
  LEFT JOIN since_launch o ON o.customer_id=a.customer_id AND o.is_night
  GROUP BY 1, 2
), group_rates AS (
  SELECT experiment_group, count(*) AS assigned_users, sum(night_orders) AS night_orders,
         avg(night_orders) AS night_orders_per_user
  FROM per_user GROUP BY 1
)
SELECT *, round(100.0 * (max(night_orders_per_user) FILTER (WHERE experiment_group='free_delivery') /
                         max(night_orders_per_user) FILTER (WHERE experiment_group='control') - 1), 2) AS lift_pct
FROM group_rates;

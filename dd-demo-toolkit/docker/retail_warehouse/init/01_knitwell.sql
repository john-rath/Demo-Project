-- KnitWell Group warehouse (retail vertical, profile: retail-dataobs).
--
-- Runs once, on first start of an empty volume, as the image superuser
-- (POSTGRES_USER=knitwell, which also owns every table) inside POSTGRES_DB=knitwell.
-- The feed loader (feed_loader.py) keeps these tables moving; while the Talbots
-- stale-inventory incident runs it skips Talbots rows in inventory_levels, so
-- that brand's data really goes stale.

CREATE EXTENSION IF NOT EXISTS pg_stat_statements;

CREATE SCHEMA IF NOT EXISTS knitwell;

-- ---------------------------------------------------------------------------
-- Source tables, one per feed
-- ---------------------------------------------------------------------------
CREATE TABLE knitwell.catalog_items (
    brand         text        NOT NULL,
    sku           text        NOT NULL,
    product_name  text        NOT NULL,
    category      text        NOT NULL,
    updated_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (brand, sku)
);

CREATE TABLE knitwell.prices (
    brand           text          NOT NULL,
    sku             text          NOT NULL,
    list_price_usd  numeric(8, 2) NOT NULL,
    sale_price_usd  numeric(8, 2) NOT NULL,
    updated_at      timestamptz   NOT NULL DEFAULT now(),
    PRIMARY KEY (brand, sku)
);

CREATE TABLE knitwell.inventory_levels (
    brand       text        NOT NULL,
    sku         text        NOT NULL,
    size        text        NOT NULL,
    on_hand     integer     NOT NULL CHECK (on_hand >= 0),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (brand, sku, size)
);

CREATE TABLE knitwell.customer_360 (
    customer_id      text        PRIMARY KEY,
    home_brand       text        NOT NULL,
    loyalty_tier     text        NOT NULL,
    lifetime_orders  integer     NOT NULL,
    last_order_at    timestamptz NOT NULL,
    updated_at       timestamptz NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------------------
-- Recommender output: what the AI recommender will show, per brand. Built from
-- inventory_levels, so a stale inventory snapshot shows up here as a large
-- snapshot_age_min (the recommender thinks those sizes are still in stock).
-- ---------------------------------------------------------------------------
CREATE TABLE knitwell.rec_candidates (
    brand                    text        NOT NULL,
    rank                     integer     NOT NULL,
    sku                      text        NOT NULL,
    size                     text        NOT NULL,
    product_name             text        NOT NULL,
    on_hand_at_snapshot      integer     NOT NULL,
    inventory_snapshot_at    timestamptz NOT NULL,
    snapshot_age_min         integer     NOT NULL,
    generated_at             timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (brand, rank)
);

-- ---------------------------------------------------------------------------
-- Seed: 8 brands x 40 SKUs x 5 sizes. Deterministic, integer stock.
-- ---------------------------------------------------------------------------
WITH brands(brand, code) AS (
    VALUES ('ann-taylor', 'AT'), ('loft', 'LF'), ('talbots', 'TB'), ('chicos', 'CH'),
           ('whbm', 'WH'), ('soma', 'SO'), ('lane-bryant', 'LB'), ('haven-well-within', 'HW')
), cats(i, category, noun) AS (
    VALUES (0, 'tops', 'Knit Tee'), (1, 'sweaters', 'Cashmere Crew'), (2, 'dresses', 'Wrap Dress'),
           (3, 'pants', 'Ankle Pant'), (4, 'denim', 'Straight Jean'), (5, 'outerwear', 'Utility Jacket'),
           (6, 'intimates', 'Lounge Set'), (7, 'activewear', 'Studio Legging')
), colors(i, color) AS (
    VALUES (0, 'Navy'), (1, 'Ivory'), (2, 'Black'), (3, 'Sage'), (4, 'Camel')
)
INSERT INTO knitwell.catalog_items (brand, sku, product_name, category)
SELECT b.brand,
       b.code || '-' || lpad(n::text, 4, '0'),
       c.color || ' ' || k.noun,
       k.category
FROM brands b
CROSS JOIN generate_series(1, 40) AS n
JOIN cats k ON k.i = n % 8
JOIN colors c ON c.i = (n / 8) % 5;

INSERT INTO knitwell.prices (brand, sku, list_price_usd, sale_price_usd)
SELECT brand, sku,
       (39 + (abs(hashtext(sku)) % 12) * 10)::numeric + 0.99,
       (39 + (abs(hashtext(sku)) % 12) * 10)::numeric + 0.99
FROM knitwell.catalog_items;

INSERT INTO knitwell.inventory_levels (brand, sku, size, on_hand)
SELECT ci.brand, ci.sku, s.size, 10 + abs(hashtext(ci.sku || s.size)) % 90
FROM knitwell.catalog_items ci
CROSS JOIN (VALUES ('XS'), ('S'), ('M'), ('L'), ('XL')) AS s(size);

INSERT INTO knitwell.customer_360 (customer_id, home_brand, loyalty_tier, lifetime_orders, last_order_at)
SELECT 'KW' || lpad(n::text, 6, '0'),
       (ARRAY['ann-taylor', 'loft', 'talbots', 'chicos', 'whbm', 'soma', 'lane-bryant', 'haven-well-within'])[1 + n % 8],
       (ARRAY['member', 'silver', 'gold', 'platinum'])[1 + (n / 8) % 4],
       1 + abs(hashtext('orders' || n::text)) % 40,
       now() - make_interval(days => abs(hashtext('last' || n::text)) % 90)
FROM generate_series(1, 2000) AS n;

-- ---------------------------------------------------------------------------
-- Datadog user, exactly as the Data Observability PostgreSQL docs specify:
-- https://docs.datadoghq.com/data_observability/quality_monitoring/transactional_databases/postgres/
-- Demo-only password (local compose network, not a secret).
-- ---------------------------------------------------------------------------
CREATE USER datadog WITH PASSWORD 'datadog';
GRANT pg_monitor TO datadog;
GRANT SELECT ON pg_stat_database TO datadog;

GRANT USAGE ON SCHEMA "knitwell" TO datadog;
GRANT SELECT ON ALL TABLES IN SCHEMA "knitwell" TO datadog;

-- Automatically apply read access to tables created later by the table owner.
ALTER DEFAULT PRIVILEGES FOR ROLE knitwell IN SCHEMA "knitwell"
  GRANT SELECT ON TABLES TO datadog;

-- Database Monitoring (dbm: true) extras from the DBM self-hosted Postgres guide:
-- a datadog schema with the explain-plan helper so the Agent can collect plans.
CREATE SCHEMA IF NOT EXISTS datadog;
GRANT USAGE ON SCHEMA datadog TO datadog;
GRANT USAGE ON SCHEMA public TO datadog;

CREATE OR REPLACE FUNCTION datadog.explain_statement(
   l_query TEXT,
   OUT explain JSON
)
RETURNS SETOF JSON AS
$$
DECLARE
curs REFCURSOR;
plan JSON;

BEGIN
   OPEN curs FOR EXECUTE pg_catalog.concat('EXPLAIN (FORMAT JSON) ', l_query);
   FETCH curs INTO plan;
   CLOSE curs;
   RETURN QUERY SELECT plan;
END;
$$
LANGUAGE 'plpgsql'
RETURNS NULL ON NULL INPUT
SECURITY DEFINER;

-- KnitWell Group warehouse (retail vertical, profile: retail-dataobs).
--
-- Runs once, on first start of an empty volume, as the image superuser
-- (POSTGRES_USER=knitwell, which also owns every table) inside POSTGRES_DB=knitwell.
--
-- One schema per brand, so each brand is its own branch in Data Observability
-- (account retail-warehouse > database knitwell > schema <brand> > tables) and
-- its own lineage path. Schema = brand slug with "_" for "-"
-- (ann-taylor -> ann_taylor). Each brand schema has the same five tables:
--
--   catalog_items, prices, inventory_levels, customer_360  (one per feed)
--   rec_candidates                                          (recommender output)
--
-- The feed loader (feed_loader.py) keeps them moving; while the Talbots
-- stale-inventory incident runs it skips talbots.inventory_levels, so that
-- brand's data really goes stale.

CREATE EXTENSION IF NOT EXISTS pg_stat_statements;

-- Datadog user, as the Data Observability PostgreSQL docs specify:
-- https://docs.datadoghq.com/data_observability/quality_monitoring/transactional_databases/postgres/
-- Demo-only password (local compose network, not a secret).
CREATE USER datadog WITH PASSWORD 'datadog';
GRANT pg_monitor TO datadog;
GRANT SELECT ON pg_stat_database TO datadog;

DO $$
DECLARE
    b record;
BEGIN
    FOR b IN SELECT * FROM (VALUES
        ('ann-taylor', 'ann_taylor', 'AT'), ('loft', 'loft', 'LF'),
        ('talbots', 'talbots', 'TB'), ('chicos', 'chicos', 'CH'),
        ('whbm', 'whbm', 'WH'), ('soma', 'soma', 'SO'),
        ('lane-bryant', 'lane_bryant', 'LB'), ('haven-well-within', 'haven_well_within', 'HW')
    ) AS t(brand, schema_name, code)
    LOOP
        EXECUTE format('CREATE SCHEMA %I', b.schema_name);
        EXECUTE format('COMMENT ON SCHEMA %I IS %L', b.schema_name, 'KnitWell brand: ' || b.brand);

        EXECUTE format($t$
            CREATE TABLE %1$I.catalog_items (
                sku           text        PRIMARY KEY,
                product_name  text        NOT NULL,
                category      text        NOT NULL,
                updated_at    timestamptz NOT NULL DEFAULT now()
            );
            CREATE TABLE %1$I.prices (
                sku             text          PRIMARY KEY,
                list_price_usd  numeric(8, 2) NOT NULL,
                sale_price_usd  numeric(8, 2) NOT NULL,
                updated_at      timestamptz   NOT NULL DEFAULT now()
            );
            CREATE TABLE %1$I.inventory_levels (
                sku         text        NOT NULL,
                size        text        NOT NULL,
                on_hand     integer     NOT NULL CHECK (on_hand >= 0),
                updated_at  timestamptz NOT NULL DEFAULT now(),
                PRIMARY KEY (sku, size)
            );
            CREATE TABLE %1$I.customer_360 (
                customer_id      text        PRIMARY KEY,
                loyalty_tier     text        NOT NULL,
                lifetime_orders  integer     NOT NULL,
                last_order_at    timestamptz NOT NULL,
                updated_at       timestamptz NOT NULL DEFAULT now()
            );
            -- What the AI recommender will show for this brand. Built from
            -- inventory_levels, so a stale inventory snapshot shows up here as a
            -- large snapshot_age_min (it thinks those sizes are still in stock).
            CREATE TABLE %1$I.rec_candidates (
                rank                   integer     PRIMARY KEY,
                sku                    text        NOT NULL,
                size                   text        NOT NULL,
                product_name           text        NOT NULL,
                on_hand_at_snapshot    integer     NOT NULL,
                inventory_snapshot_at  timestamptz NOT NULL,
                snapshot_age_min       integer     NOT NULL,
                generated_at           timestamptz NOT NULL DEFAULT now()
            );
        $t$, b.schema_name);

        -- Seed: 40 SKUs x 5 sizes, deterministic, integer stock.
        EXECUTE format($s$
            INSERT INTO %1$I.catalog_items (sku, product_name, category)
            SELECT %2$L || '-' || lpad(n::text, 4, '0'),
                   (ARRAY['Navy', 'Ivory', 'Black', 'Sage', 'Camel'])[1 + (n / 8) %% 5] || ' ' ||
                   (ARRAY['Knit Tee', 'Cashmere Crew', 'Wrap Dress', 'Ankle Pant', 'Straight Jean',
                          'Utility Jacket', 'Lounge Set', 'Studio Legging'])[1 + n %% 8],
                   (ARRAY['tops', 'sweaters', 'dresses', 'pants', 'denim', 'outerwear',
                          'intimates', 'activewear'])[1 + n %% 8]
            FROM generate_series(1, 40) AS n;

            INSERT INTO %1$I.prices (sku, list_price_usd, sale_price_usd)
            SELECT sku, (39 + (abs(hashtext(sku)) %% 12) * 10)::numeric + 0.99,
                        (39 + (abs(hashtext(sku)) %% 12) * 10)::numeric + 0.99
            FROM %1$I.catalog_items;

            INSERT INTO %1$I.inventory_levels (sku, size, on_hand)
            SELECT c.sku, s.size, 10 + abs(hashtext(c.sku || s.size)) %% 90
            FROM %1$I.catalog_items c
            CROSS JOIN (VALUES ('XS'), ('S'), ('M'), ('L'), ('XL')) AS s(size);

            INSERT INTO %1$I.customer_360 (customer_id, loyalty_tier, lifetime_orders, last_order_at)
            SELECT %2$L || lpad(n::text, 6, '0'),
                   (ARRAY['member', 'silver', 'gold', 'platinum'])[1 + n %% 4],
                   1 + abs(hashtext(%2$L || n::text)) %% 40,
                   now() - make_interval(days => abs(hashtext('last' || %2$L || n::text)) %% 90)
            FROM generate_series(1, 250) AS n;
        $s$, b.schema_name, b.code);

        -- Read access for the datadog user, per schema, exactly as the docs say:
        --   GRANT USAGE ON SCHEMA "<YOUR_SCHEMA>" TO datadog;
        --   GRANT SELECT ON ALL TABLES IN SCHEMA "<YOUR_SCHEMA>" TO datadog;
        --   ALTER DEFAULT PRIVILEGES FOR ROLE <TABLE_OWNER_ROLE> IN SCHEMA "<YOUR_SCHEMA>"
        --     GRANT SELECT ON TABLES TO datadog;
        EXECUTE format('GRANT USAGE ON SCHEMA %I TO datadog', b.schema_name);
        EXECUTE format('GRANT SELECT ON ALL TABLES IN SCHEMA %I TO datadog', b.schema_name);
        EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE knitwell IN SCHEMA %I GRANT SELECT ON TABLES TO datadog',
                       b.schema_name);
    END LOOP;
END
$$;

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

-- Production data surface from the design doc: one Postgres with pgvector and row-level security.
-- NOT exercised by the test suite (which uses the SQLite emulation in resolver/store.py). Run it on a
-- dev database and port BM25Retriever to a PgVectorRetriever that runs the query at the bottom.

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE customers (
  id          text PRIMARY KEY,
  name        text NOT NULL,
  plan        text,
  seats       int,
  admin_email text,
  contract    text
);

CREATE TABLE chunks (
  id         text PRIMARY KEY,
  source_id  text NOT NULL,
  kind       text NOT NULL CHECK (kind IN ('doc', 'ticket', 'account')),
  title      text,
  text       text NOT NULL,
  date       date,
  audience   text NOT NULL,          -- 'all' or a customers.id
  embedding  vector(1536)            -- match your embedding model's dimension
);
CREATE INDEX chunks_embedding_hnsw ON chunks USING hnsw (embedding vector_cosine_ops);
CREATE INDEX chunks_audience ON chunks (audience);

-- The app connects as this role. It must not own the tables and must not have BYPASSRLS.
CREATE ROLE resolver_app NOLOGIN;
GRANT SELECT ON chunks, customers TO resolver_app;

ALTER TABLE chunks    ENABLE ROW LEVEL SECURITY;
ALTER TABLE chunks    FORCE ROW LEVEL SECURITY;
ALTER TABLE customers ENABLE ROW LEVEL SECURITY;
ALTER TABLE customers FORCE ROW LEVEL SECURITY;

CREATE POLICY chunks_customer_scope ON chunks FOR SELECT TO resolver_app
  USING (audience = 'all' OR audience = current_setting('app.customer_id', true));

CREATE POLICY customers_self ON customers FOR SELECT TO resolver_app
  USING (id = current_setting('app.customer_id', true));

-- Per request, inside one transaction, with the customer taken from the verified token:
--   BEGIN;
--   SET LOCAL ROLE resolver_app;
--   SET LOCAL app.customer_id = 'C001';
--   SELECT id, source_id, kind, title, text, date, 1 - (embedding <=> $1) AS score
--     FROM chunks
--    WHERE kind = ANY($2) AND source_id <> ALL($3)      -- $3 = hidden sources in hidden-ticket evals
--    ORDER BY embedding <=> $1
--    LIMIT 5;
--   COMMIT;
-- Isolation test to add: as C002, SELECT count(*) FROM chunks WHERE audience = 'C001' must return 0.

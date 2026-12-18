-- Dedicated pilot database, provisioned explicitly by the job operator.
-- No boot migration or writes to live merchants, offers, search or payments.
CREATE SCHEMA IF NOT EXISTS ucp_feed;
CREATE TABLE IF NOT EXISTS ucp_feed.polls (
    source text PRIMARY KEY,
    contract text NOT NULL,
    next_at timestamptz NOT NULL,
    validators jsonb NOT NULL DEFAULT '{}',
    last_success timestamptz
);
CREATE TABLE IF NOT EXISTS ucp_feed.snapshots (
    source text NOT NULL,
    feed text NOT NULL,
    generated_at timestamptz NOT NULL,
    context jsonb NOT NULL,
    format text NOT NULL,
    manifest_hash text NOT NULL,
    merchant_feed boolean NOT NULL,
    active boolean NOT NULL,
    PRIMARY KEY (source,feed)
);
CREATE TABLE IF NOT EXISTS ucp_feed.records (
    source text NOT NULL,
    feed text NOT NULL,
    record_id text NOT NULL,
    merchant_id text NOT NULL,
    title text NOT NULL,
    body jsonb NOT NULL,
    terms tsvector NOT NULL,
    PRIMARY KEY (source,feed,record_id),
    FOREIGN KEY (source,feed) REFERENCES ucp_feed.snapshots(source,feed)
);
CREATE INDEX IF NOT EXISTS feed_records_terms ON ucp_feed.records USING gin(terms);
CREATE INDEX IF NOT EXISTS feed_records_merchant ON ucp_feed.records(source,merchant_id,feed);

SET lock_timeout = '5s';
CREATE TABLE audit_events (id bigserial PRIMARY KEY, payload jsonb NOT NULL);
CREATE INDEX idx_audit_payload ON audit_events USING gin (payload);
CREATE INDEX CONCURRENTLY idx_orders_created ON orders (created_at);
ALTER TABLE users ADD COLUMN nickname text;
ALTER TABLE users ADD COLUMN plan text NOT NULL DEFAULT 'free';
ALTER TABLE orders ADD CONSTRAINT fk_orders_user FOREIGN KEY (user_id) REFERENCES users (id) NOT VALID;
ALTER TABLE orders VALIDATE CONSTRAINT fk_orders_user;
ALTER TABLE users ADD CONSTRAINT users_email_nn CHECK (email IS NOT NULL) NOT VALID;

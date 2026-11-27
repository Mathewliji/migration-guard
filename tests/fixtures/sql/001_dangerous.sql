-- Add a lookup index and tighten the schema (looks harmless!)
CREATE INDEX idx_orders_user ON orders (user_id);
ALTER TABLE users ADD COLUMN signup_source text NOT NULL;
ALTER TABLE users ALTER COLUMN age TYPE bigint;
ALTER TABLE users DROP COLUMN legacy_phone;
ALTER TABLE orders RENAME COLUMN customer_ref TO customer_id;
ALTER TABLE orders ADD CONSTRAINT fk_orders_user FOREIGN KEY (user_id) REFERENCES users (id);
ALTER TABLE users ALTER COLUMN email SET NOT NULL;
ALTER TABLE users ADD COLUMN token uuid DEFAULT gen_random_uuid();
UPDATE users SET signup_source = 'web';

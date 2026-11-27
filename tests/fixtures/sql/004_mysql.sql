ALTER TABLE users MODIFY COLUMN bio TEXT;
ALTER TABLE users ADD INDEX idx_email (email);

class SafeIndex < ActiveRecord::Migration[7.1]
  disable_ddl_transaction!

  def change
    execute "SET lock_timeout = '5s'"
    add_index :orders, :created_at, algorithm: :concurrently
    add_column :users, :nickname, :string
    add_foreign_key :orders, :users, validate: false
  end
end

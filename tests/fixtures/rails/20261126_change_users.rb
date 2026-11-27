class ChangeUsers < ActiveRecord::Migration[7.1]
  def change
    add_column :users, :signup_source, :string, null: false
    add_index :orders, :user_id
    remove_column :users, :legacy_phone
    rename_column :orders, :customer_ref, :customer_id
    change_column :users, :age, :bigint
    add_foreign_key :orders, :users
    add_reference :invoices, :order, foreign_key: true
  end
end

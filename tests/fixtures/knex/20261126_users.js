exports.up = function (knex) {
  return knex.schema.alterTable('users', (table) => {
    table.string('signup_source').notNullable();
    table.dropColumn('legacy_phone');
    table.renameColumn('full_name', 'display_name');
    table.index(['email']);
    table.bigInteger('age').alter();
  });
};

exports.down = function (knex) {
  return knex.schema.alterTable('users', (table) => {
    table.dropColumn('signup_source');
  });
};

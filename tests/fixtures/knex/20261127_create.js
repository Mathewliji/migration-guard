exports.up = async function (knex) {
  await knex.schema.createTable('webhooks', (table) => {
    table.increments('id');
    table.string('url').notNullable();
    table.index(['url']);
  });
};
exports.down = (knex) => knex.schema.dropTable('webhooks');

/**
 * Build a small, deterministic commerce database with no declared foreign keys.
 *
 *   node samples/profile-demo/build.mjs
 *
 * Thirteen related tables carry nineteen natural, FK-shaped references. The data
 * mixes high-cardinality references worth confirming with low-cardinality
 * lookalikes and two references that contain real orphans, so every evidence
 * grade on the profiling screen has an honest example.
 */
import { mkdirSync, rmSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { DatabaseSync } from 'node:sqlite'

const here = dirname(fileURLToPath(import.meta.url))
const file = join(here, 'commerce-demo.sqlite')
rmSync(file, { force: true })
mkdirSync(here, { recursive: true })

const db = new DatabaseSync(file)
db.exec(`
  PRAGMA foreign_keys = OFF;

  CREATE TABLE regions (
    region_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL
  );

  CREATE TABLE carriers (
    carrier_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL
  );

  CREATE TABLE categories (
    category_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT
  );

  CREATE TABLE brands (
    brand_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL
  );

  CREATE TABLE suppliers (
    supplier_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL
  );

  CREATE TABLE sales_reps (
    rep_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    region_id INTEGER NOT NULL
  );

  CREATE TABLE warehouses (
    warehouse_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    region_id INTEGER NOT NULL
  );

  CREATE TABLE customers (
    customer_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT NOT NULL,
    region_id INTEGER NOT NULL,
    acquired_rep_id INTEGER NOT NULL,
    joined_on TEXT NOT NULL
  );

  CREATE TABLE products (
    product_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    category_id INTEGER NOT NULL,
    brand_id INTEGER NOT NULL,
    supplier_id INTEGER NOT NULL,
    unit_price REAL NOT NULL
  );

  CREATE TABLE orders (
    order_id INTEGER PRIMARY KEY,
    customer_id INTEGER NOT NULL,
    rep_id INTEGER NOT NULL,
    warehouse_id INTEGER NOT NULL,
    shipping_carrier_id INTEGER NOT NULL,
    status TEXT NOT NULL,
    ordered_on TEXT NOT NULL,
    total REAL NOT NULL
  );

  CREATE TABLE order_items (
    order_item_id INTEGER PRIMARY KEY,
    order_id INTEGER NOT NULL,
    product_id INTEGER NOT NULL,
    quantity INTEGER NOT NULL,
    unit_price REAL NOT NULL
  );

  CREATE TABLE shipments (
    shipment_id INTEGER PRIMARY KEY,
    order_id INTEGER NOT NULL,
    carrier_id INTEGER NOT NULL,
    warehouse_id INTEGER NOT NULL,
    tracking_no TEXT NOT NULL,
    shipped_on TEXT NOT NULL
  );

  CREATE TABLE support_tickets (
    ticket_id INTEGER PRIMARY KEY,
    customer_id INTEGER NOT NULL,
    order_id INTEGER NOT NULL,
    assigned_rep_id INTEGER NOT NULL,
    priority TEXT NOT NULL,
    subject TEXT NOT NULL
  );
`)

const insert = (sql, rows) => {
  const statement = db.prepare(sql)
  for (const row of rows) statement.run(...row)
}
const pad = (value, width) => String(value).padStart(width, '0')
const range = (length, make) => Array.from({ length }, (_, index) => make(index + 1, index))

db.exec('BEGIN')
try {
  const regionNames = ['north', 'south', 'east', 'west', 'central']
  insert(
    'INSERT INTO regions (region_id, name) VALUES (?, ?)',
    regionNames.map((name, index) => [index + 1, name]),
  )

  const carrierNames = ['DHL', 'FedEx', 'Royal Mail', 'SF', 'UPS', 'USPS']
  insert(
    'INSERT INTO carriers (carrier_id, name) VALUES (?, ?)',
    carrierNames.map((name, index) => [index + 1, name]),
  )

  const categoryNames = [
    'Audio', 'Books', 'Cameras', 'Furniture', 'Garden', 'Grocery',
    'Home', 'Kitchen', 'Outdoors', 'Phones', 'Toys', 'Wearables',
  ]
  insert(
    'INSERT INTO categories (category_id, name, description) VALUES (?, ?, ?)',
    categoryNames.map((name, index) => [index + 1, name, `Demo catalog group for ${name}`]),
  )

  const brandNames = ['Alder', 'Brisk', 'Cedar', 'Drift', 'Ember', 'Fjord']
  insert(
    'INSERT INTO brands (brand_id, name) VALUES (?, ?)',
    brandNames.map((name, index) => [index + 1, name]),
  )

  insert(
    'INSERT INTO suppliers (supplier_id, name) VALUES (?, ?)',
    range(8, (id) => [id, `Supplier ${pad(id, 2)}`]),
  )

  insert(
    'INSERT INTO sales_reps (rep_id, name, region_id) VALUES (?, ?, ?)',
    range(12, (id, index) => [id, `Sales Rep ${pad(id, 2)}`, 1 + (index % 5)]),
  )

  insert(
    'INSERT INTO warehouses (warehouse_id, name, region_id) VALUES (?, ?, ?)',
    range(12, (id, index) => [id, `Warehouse ${pad(id, 2)}`, 1 + (index % 5)]),
  )

  insert(
    'INSERT INTO customers (customer_id, name, email, region_id, acquired_rep_id, joined_on) VALUES (?, ?, ?, ?, ?, ?)',
    range(320, (id, index) => [
      id,
      `Customer ${pad(id, 3)}`,
      `customer${pad(id, 3)}@demo.example`,
      1 + (index % 5),
      1 + (index % 12),
      `2025-${pad(1 + (index % 12), 2)}-${pad(1 + (index % 27), 2)}`,
    ]),
  )

  insert(
    'INSERT INTO products (product_id, name, category_id, brand_id, supplier_id, unit_price) VALUES (?, ?, ?, ?, ?, ?)',
    range(600, (id, index) => [
      id,
      `${categoryNames[index % categoryNames.length]} item ${pad(id, 3)}`,
      1 + (index % 12),
      1 + (index % 6),
      1 + (index % 8),
      Number((8 + ((index * 37) % 240) + 0.9).toFixed(2)),
    ]),
  )

  insert(
    'INSERT INTO orders (order_id, customer_id, rep_id, warehouse_id, shipping_carrier_id, status, ordered_on, total) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
    range(1800, (id, index) => [
      id,
      1 + ((index * 37 + Math.floor(index / 11) * 13) % 320),
      1 + (index % 12),
      1 + ((index * 5) % 12),
      1 + ((index * 3) % 6),
      ['pending', 'paid', 'shipped', 'cancelled'][index % 4],
      `2026-${pad(1 + (index % 12), 2)}-${pad(1 + (index % 28), 2)}`,
      Number((25 + ((index * 53) % 475) + 0.5).toFixed(2)),
    ]),
  )

  insert(
    'INSERT INTO order_items (order_item_id, order_id, product_id, quantity, unit_price) VALUES (?, ?, ?, ?, ?)',
    range(5400, (id, index) => {
      const productId = 1 + ((index * 53 + Math.floor(index / 3) * 7) % 600)
      return [
        id,
        1 + Math.floor(index / 3),
        productId,
        1 + (index % 3),
        Number((8 + ((productId * 37) % 240) + 0.9).toFixed(2)),
      ]
    }),
  )

  insert(
    'INSERT INTO shipments (shipment_id, order_id, carrier_id, warehouse_id, tracking_no, shipped_on) VALUES (?, ?, ?, ?, ?, ?)',
    range(1500, (id, index) => [
      id,
      1 + ((index * 11) % 1800),
      1 + (index % 6),
      1 + ((index * 5) % 12),
      `TRK-${pad(id, 6)}`,
      `2026-${pad(1 + (index % 12), 2)}-${pad(1 + (index % 28), 2)}`,
    ]),
  )

  insert(
    'INSERT INTO support_tickets (ticket_id, customer_id, order_id, assigned_rep_id, priority, subject) VALUES (?, ?, ?, ?, ?, ?)',
    range(420, (id, index) => {
      // The first 360 tickets name a real customer and order. The last 60 carry
      // legacy import ids that no longer exist: real references, real orphans.
      const current = index < 360
      return [
        id,
        current ? 1 + ((index * 17) % 320) : 9000 + (index - 359),
        current ? 1 + ((index * 13) % 1800) : 9500 + (index - 359),
        1 + (index % 12),
        ['low', 'normal', 'high'][index % 3],
        `Demo support topic ${id}`,
      ]
    }),
  )
  db.exec('COMMIT')
} catch (error) {
  db.exec('ROLLBACK')
  throw error
}

const count = (table) => db.prepare(`SELECT count(*) AS n FROM ${table}`).get().n
const tables = [
  'regions', 'carriers', 'categories', 'brands', 'suppliers', 'sales_reps', 'warehouses',
  'customers', 'products', 'orders', 'order_items', 'shipments', 'support_tickets',
]
const summary = Object.fromEntries(tables.map((table) => [table, count(table)]))
db.close()
process.stdout.write(`${file}\n${JSON.stringify(summary)}\n`)

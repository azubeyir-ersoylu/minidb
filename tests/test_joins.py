"""Phase 7: joins (inner, left, cross, multi-way, self, non-equi)."""

from __future__ import annotations

import pytest

from tests.conftest import rows


@pytest.fixture
def shop(db):
    db.execute("CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT, country TEXT)")
    db.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER, amount REAL, status TEXT)")
    db.execute("CREATE TABLE items (order_id INTEGER, product TEXT, qty INTEGER)")
    db.execute("INSERT INTO customers VALUES (1, 'ann', 'TR'), (2, 'bob', 'DE'), (3, 'cem', 'TR'), (4, 'dan', NULL)")
    db.execute("""INSERT INTO orders VALUES (10, 1, 100.0, 'paid'), (11, 1, 50.0, 'open'),
                  (12, 2, 75.5, 'paid'), (13, 99, 10.0, 'paid'), (14, NULL, 5.0, 'open')""")
    db.execute("INSERT INTO items VALUES (10, 'pen', 2), (10, 'ink', 1), (12, 'pad', 5), (11, 'pen', 1)")
    return db


def test_inner_join(shop):
    assert sorted(rows(shop, "SELECT c.name, o.id FROM customers c JOIN orders o ON o.customer_id = c.id")) == [
        ("ann", 10), ("ann", 11), ("bob", 12)]


def test_inner_join_with_where_and_using_names(shop):
    assert rows(shop, """SELECT customers.name, orders.amount FROM customers
                         INNER JOIN orders ON customers.id = orders.customer_id
                         WHERE orders.status = 'paid' AND customers.country = 'TR'""") == [("ann", 100.0)]


def test_left_join_keeps_unmatched_rows(shop):
    result = rows(shop, """SELECT c.name, o.id FROM customers c LEFT JOIN orders o ON o.customer_id = c.id
                           ORDER BY c.name, o.id""")
    assert result == [("ann", 10), ("ann", 11), ("bob", 12), ("cem", None), ("dan", None)]


def test_left_join_on_filter_vs_where_filter(shop):
    # A condition on the right table in ON keeps every customer...
    on = rows(shop, """SELECT c.name, o.id FROM customers c
                       LEFT JOIN orders o ON o.customer_id = c.id AND o.status = 'paid' ORDER BY c.name""")
    assert on == [("ann", 10), ("bob", 12), ("cem", None), ("dan", None)]
    # ... while the same condition in WHERE removes the NULL-extended rows.
    where = rows(shop, """SELECT c.name, o.id FROM customers c
                          LEFT JOIN orders o ON o.customer_id = c.id WHERE o.status = 'paid' ORDER BY c.name""")
    assert where == [("ann", 10), ("bob", 12)]
    # IS NULL in WHERE finds customers without orders (anti-join).
    assert rows(shop, """SELECT c.name FROM customers c LEFT JOIN orders o ON o.customer_id = c.id
                         WHERE o.id IS NULL ORDER BY c.name""") == [("cem",), ("dan",)]


def test_left_join_condition_on_left_table_in_on(shop):
    # ON conditions that only mention the left table never drop left rows.
    result = rows(shop, """SELECT c.name, o.id FROM customers c
                           LEFT JOIN orders o ON o.customer_id = c.id AND c.country = 'DE' ORDER BY c.name""")
    assert result == [("ann", None), ("bob", 12), ("cem", None), ("dan", None)]


def test_three_way_join(shop):
    result = rows(shop, """SELECT c.name, i.product, i.qty FROM customers c
                           JOIN orders o ON o.customer_id = c.id
                           JOIN items i ON i.order_id = o.id
                           ORDER BY c.name, i.product, i.qty""")
    assert result == [("ann", "ink", 1), ("ann", "pen", 1), ("ann", "pen", 2), ("bob", "pad", 5)]


def test_left_then_inner(shop):
    result = rows(shop, """SELECT c.name, o.id, i.product FROM customers c
                           LEFT JOIN orders o ON o.customer_id = c.id
                           LEFT JOIN items i ON i.order_id = o.id
                           WHERE c.country = 'TR' ORDER BY c.name, o.id, i.product""")
    assert result == [("ann", 10, "ink"), ("ann", 10, "pen"), ("ann", 11, "pen"), ("cem", None, None)]


def test_cross_join(shop):
    assert rows(shop, "SELECT COUNT(*) FROM customers, items") == [(16,)]
    assert rows(shop, "SELECT COUNT(*) FROM customers CROSS JOIN orders WHERE customers.id = orders.customer_id") == [(3,)]


def test_self_join(shop):
    result = rows(shop, """SELECT a.name, b.name FROM customers a JOIN customers b
                           ON a.country = b.country AND a.id < b.id""")
    assert result == [("ann", "cem")]


def test_non_equi_join(shop):
    result = rows(shop, """SELECT c.name, o.id FROM customers c JOIN orders o ON o.amount > c.id * 60
                           ORDER BY c.name, o.id""")
    assert result == [("ann", 10), ("ann", 12)]


def test_join_with_aggregation(shop):
    result = rows(shop, """SELECT c.name, COUNT(o.id) AS n, SUM(o.amount) AS total
                           FROM customers c LEFT JOIN orders o ON o.customer_id = c.id
                           GROUP BY c.name ORDER BY total DESC, c.name""")
    assert result == [("ann", 2, 150.0), ("bob", 1, 75.5), ("cem", 0, None), ("dan", 0, None)]


def test_join_star_expansion(shop):
    result = shop.execute("SELECT c.*, o.id FROM customers c JOIN orders o ON o.customer_id = c.id WHERE o.id = 12")
    assert result.columns == ["id", "name", "country", "id"]
    assert result.rows == [(2, "bob", "DE", 12)]
    assert len(shop.execute("SELECT * FROM customers c JOIN orders o ON o.customer_id = c.id").columns) == 7


def test_join_on_mixed_numeric_types(db):
    db.execute("CREATE TABLE a (x INTEGER)")
    db.execute("CREATE TABLE b (y REAL, s TEXT)")
    db.execute("INSERT INTO a VALUES (1), (2)")
    db.execute("INSERT INTO b VALUES (1.0, 'one'), (2.5, 'x')")
    assert rows(db, "SELECT a.x, b.s FROM a JOIN b ON a.x = b.y") == [(1, "one")]
    # A number never equals a string.
    assert rows(db, "SELECT COUNT(*) FROM a JOIN b ON a.x = b.s") == [(0,)]

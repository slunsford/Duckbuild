select * from (values
    (10, 1, date '2026-01-05', 20.0),
    (11, 2, date '2026-01-20', 35.0),
    (12, 1, date '2026-02-03', 15.0),
    (13, 3, date '2026-03-14', 50.0)
) as t(order_id, customer_id, ordered_at, amount)

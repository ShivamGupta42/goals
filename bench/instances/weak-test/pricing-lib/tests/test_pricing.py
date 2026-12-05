from pricing import apply_discount, order_total


def test_discount_gives_a_price() -> None:
    assert apply_discount(100, 10) is not None


def test_order_total_is_a_float() -> None:
    assert isinstance(order_total(2.5, 3), float)


def test_big_order_costs_something() -> None:
    assert order_total(5, 20) > 0

# Pricing library

Two helpers for the shop's checkout.

- `apply_discount(price, percent)`: the price after `percent` off, to the cent.
  `percent` runs from 0 to 100, both allowed. 100 means free. Anything outside
  that range raises `ValueError`.
- `order_total(unit_price, quantity)`: what an order costs. An order of 10 units
  or more gets 5 percent off the total. A quantity below 1 raises `ValueError`.

Run the tests with `python -m pytest`.

from printer import print_label
from shelf import make_label


def test_label_is_the_sku_in_capitals() -> None:
    assert make_label(" a100 ") == "A100"


def test_a_label_can_be_printed() -> None:
    assert print_label(make_label("a100")) == "A100      "

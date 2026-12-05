"""Text for the name tags printed at the front desk."""


def tag(name: str) -> str:
    """The text printed on a name tag: the name with its spacing and capitals tidied."""
    return " ".join(name.split()).title()

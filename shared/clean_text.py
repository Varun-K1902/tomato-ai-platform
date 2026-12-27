"""Removes characters that are valid in JSON but that databases and networks refuse."""


def without_broken_characters(value):
    """Half an emoji becomes "?" and the zero character disappears, everywhere inside lists and dictionaries."""
    if isinstance(value, str):
        return value.replace("\0", "").encode(errors="replace").decode()
    if isinstance(value, list):
        return [without_broken_characters(item) for item in value]
    if isinstance(value, dict):
        return {without_broken_characters(key): without_broken_characters(item) for key, item in value.items()}
    return value

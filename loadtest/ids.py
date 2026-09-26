import uuid


def next_id() -> int:
    return uuid.uuid4().int % ((1 << 63) - 1) + 1

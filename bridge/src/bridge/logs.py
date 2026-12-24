"""How unexpected exceptions are logged."""

import traceback


def describe(exception: BaseException) -> str:
    """Type and code locations only: the message and the source lines may hold a secret."""
    frames = traceback.extract_tb(exception.__traceback__)
    places = " > ".join(f"{f.filename}:{f.lineno} {f.name}" for f in frames)
    return f"{type(exception).__name__} at {places}"

"""Virgo: a lightweight, extensible coding agent harness."""

__all__ = ["__version__"]


def __getattr__(name):
    if name != "__version__":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib.metadata import PackageNotFoundError, version

    try:
        value = version("virgo")
    except PackageNotFoundError:
        value = "0.0.0"
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(__all__))

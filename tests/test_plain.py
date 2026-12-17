"""Errors a user can see are explained in everyday words, never as a Python class name."""

import errno
import socket
import ssl

import httpx
import pytest

from meshhound.plain import GENERIC, explain


@pytest.mark.parametrize(
    "exc, words",
    [
        (TimeoutError(), "didn't respond in time"),
        (socket.gaierror(-2, "Name or service not known"), "can't find that name"),
        (ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"), "refused the connection"),
        (OSError(errno.EHOSTUNREACH, "No route to host"), "no route to that address"),
        (OSError(errno.ENETUNREACH, "Network is unreachable"), "network is unreachable"),
        (ssl.SSLCertVerificationError("certificate verify failed"), "security certificate isn't valid"),
        (httpx.ConnectError("All connection attempts failed"), "couldn't connect"),
        (httpx.ReadTimeout("timed out"), "didn't respond in time"),
        (PermissionError(errno.EACCES, "Permission denied"), "isn't allowed"),
        (ValueError("enter a port between 1 and 65535"), "enter a port between 1 and 65535"),
    ],
)
def test_common_failures_in_plain_words(exc, words):
    text = explain(exc)
    assert words in text
    assert type(exc).__name__ not in text and "Errno" not in text


def test_the_errno_of_a_wrapped_cause_is_found():
    try:
        try:
            raise OSError(errno.EHOSTUNREACH, "No route to host")
        except OSError as inner:
            raise httpx.ConnectError("boom") from inner
    except httpx.ConnectError as e:
        assert "no route" in explain(e)


def test_unknown_errors_stay_short_and_without_a_class_name():
    class WeirdLibraryError(Exception):
        pass

    assert explain(WeirdLibraryError("frobnicator jammed")) == f"{GENERIC} (frobnicator jammed)"
    assert explain(WeirdLibraryError()) == GENERIC
    assert len(explain(ValueError("x" * 500))) == 150


def test_config_mistakes_in_plain_words():
    assert explain(KeyError("name")) == "a required value is missing: name"
    assert "wrong type" in explain(TypeError("'int' object is not iterable"))

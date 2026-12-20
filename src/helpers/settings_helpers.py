import collections.abc
import os
import typing

import loguru

from .constants import LOG_VERBOSE_LEVELS, SETTINGS_MIN_TOKEN_LENGTH, SETTINGS_PREFIX


class SettingSpec(typing.TypedDict):
    """
    Declaration of one setting read from an environment variable.
    """

    # Type the raw text is converted to
    type: type
    # None when the type alone is enough
    validator: collections.abc.Callable[[typing.Any], bool] | None
    # Used only by optional settings
    default: typing.NotRequired[typing.Any]
    # The value never reaches the log
    is_secret: typing.NotRequired[bool]


def _isVerboseLevel(value: str) -> bool:
    """
    Check that a value names one of the console verbosity levels.

    :param value: Value of ``MCP_VERBOSE_LEVEL``.
    :type value: str

    :return: True when the value is a key of ``LOG_VERBOSE_LEVELS``, in any
        letter case.
    :rtype: bool
    """

    return value.upper() in LOG_VERBOSE_LEVELS


def _isPort(value: int) -> bool:
    """
    Check that a value is a TCP port number.

    :param value: Value of ``MCP_PORT``.
    :type value: int

    :return: True when the value is between 1 and 65535.
    :rtype: bool
    """

    return 1 <= value <= 65535


def _isAuthTokenList(value: list[str]) -> bool:
    """
    Check that the list of tokens is empty or holds only tokens long enough to
    resist guessing, none of them twice.

    :param value: Value of ``MCP_AUTH_TOKEN``.
    :type value: list[str]

    :return: True when the list is empty or every token has at least
        ``SETTINGS_MIN_TOKEN_LENGTH`` characters, no whitespace and appears
        once. Two equal tokens would be one client.
    :rtype: bool
    """

    return len(set(value)) == len(value) and all(
        len(token) >= SETTINGS_MIN_TOKEN_LENGTH
        and not any(character.isspace() for character in token)
        for token in value
    )


def _isHostList(value: list[str]) -> bool:
    """
    Check that every entry is a host name, address or pattern the proxy can
    match against the ``Host`` header.

    :param value: Value of ``MCP_ALLOWED_HOSTS``.
    :type value: list[str]

    :return: True when no entry contains whitespace or ``/`` and no entry
        is a bare ``*``, which would let every ``Host`` through.
    :rtype: bool
    """

    return all(
        entry != "*"
        and "/" not in entry
        and not any(character.isspace() for character in entry)
        for entry in value
    )


#################### Settings ####################

# Settings that must be declared, even if empty
REQUIRED_SETTINGS: dict[str, SettingSpec] = {
    # Bearer tokens of the clients, comma separated, one per client. Declared empty
    # it turns authentication off
    "MCP_AUTH_TOKEN": {
        "type": list,
        "validator": _isAuthTokenList,
        "is_secret": True,
    },
}

# Settings that fall back to their default when missing or empty
OPTIONAL_SETTINGS: dict[str, SettingSpec] = {
    "MCP_VERBOSE_LEVEL": {
        "type": str,
        "validator": _isVerboseLevel,
        "default": "HIGH",
    },
    "MCP_RELOAD_PACKAGES": {
        "type": bool,
        "validator": None,
        "default": False,
    },
    # 0.0.0.0 is needed for a port published by Docker
    "MCP_HOST": {
        "type": str,
        "validator": None,
        "default": "0.0.0.0",
    },
    "MCP_PORT": {
        "type": int,
        "validator": _isPort,
        "default": 8000,
    },
    # Host header values accepted besides the local ones
    "MCP_ALLOWED_HOSTS": {
        "type": list,
        "validator": _isHostList,
        "default": [],
    },
}


def _convertValue(raw_value: str, value_type: type) -> typing.Any:
    """
    Convert the text of an environment variable to the declared type.

    :param raw_value: Value of the variable, already stripped. A list is
        written as comma separated entries.
    :type raw_value: str

    :param value_type: Declared type of the setting.
    :type value_type: type

    :return: The converted value.
    :rtype: Any

    :raises ValueError: When the text cannot be converted.
    :raises TypeError: When the declared type is not supported.
    """

    # bool("false") is True, so booleans are parsed by hand
    if value_type is bool:
        if raw_value.lower() not in ("true", "false"):
            raise ValueError("must be true or false")
        return raw_value.lower() == "true"

    if value_type is list:
        entries: list[str] = [
            entry.strip() for entry in raw_value.split(",") if entry.strip()
        ]
        # An empty list has to be written as an empty value. Commas alone, e.g.
        # from unset variables, would turn authentication off by mistake
        if raw_value and not entries:
            raise ValueError("has commas but no entries")
        return entries

    if value_type in (int, float, str):
        try:
            return value_type(raw_value)
        except ValueError:
            raise ValueError(f"must be of type {value_type.__name__}") from None

    raise TypeError(f"unsupported setting type {value_type.__name__}")


def loadSettings() -> dict[str, typing.Any]:
    """
    Read, convert and validate all declared settings from the environment.

    All problems are reported together in one error.

    :return: Setting names mapped to their converted values, defaults
        included.
    :rtype: dict[str, Any]

    :raises ValueError: When a required setting is not declared, or a
        setting has a value of the wrong type or one its validator rejects.
    """

    all_settings: dict[str, SettingSpec] = REQUIRED_SETTINGS | OPTIONAL_SETTINGS
    settings: dict[str, typing.Any] = {}
    errors: list[str] = []

    name: str
    spec: SettingSpec
    for name, spec in all_settings.items():
        # Reported together with the other missing ones below
        if name in REQUIRED_SETTINGS and name not in os.environ:
            continue

        raw_value: str = os.environ.get(name, "").strip()

        if not raw_value and name in OPTIONAL_SETTINGS:
            settings[name] = spec["default"]
            continue

        # A secret never reaches the log, not even in an error
        shown_value: str = (
            "<hidden>" if spec.get("is_secret", False) else repr(raw_value)
        )

        try:
            value: typing.Any = _convertValue(raw_value, spec["type"])
        except ValueError as error:
            errors.append(f"{name} {error}, got {shown_value}")
            continue

        if spec["validator"] is not None and not spec["validator"](value):
            errors.append(f"{name} has an invalid value {shown_value}")
            continue

        settings[name] = value

    missing_settings: list[str] = [
        name for name in REQUIRED_SETTINGS if name not in os.environ
    ]
    errors += [
        f"{name} is required, declare it even when its value is empty"
        for name in missing_settings
    ]

    if errors:
        raise ValueError("Invalid configuration:\n" + "\n".join(errors))

    return settings


def logSettings(settings: dict[str, typing.Any]) -> None:
    """
    Log the values of all settings and every unknown ``MCP_*`` variable.

    Called after ``setupLogger``, so the lines reach the log file and follow
    ``MCP_VERBOSE_LEVEL``.

    :param settings: The settings returned by ``loadSettings``.
    :type settings: dict[str, Any]
    """

    all_settings: dict[str, SettingSpec] = REQUIRED_SETTINGS | OPTIONAL_SETTINGS
    name: str
    spec: SettingSpec
    for name, spec in all_settings.items():
        shown_value: typing.Any = (
            "<hidden>" if spec.get("is_secret", False) else settings[name]
        )
        is_default: bool = name in OPTIONAL_SETTINGS and not (
            os.environ.get(name, "").strip()
        )
        loguru.logger.info(
            "{}: {}{}", name, shown_value, " (default)" if is_default else ""
        )

    variable_name: str
    for variable_name in os.environ:
        if (
            variable_name.startswith(SETTINGS_PREFIX)
            and variable_name not in all_settings
        ):
            loguru.logger.warning("Unknown setting {} is ignored", variable_name)

import ctypes
import subprocess

import loguru

from .constants import (
    LANDLOCK_CREATE_RULESET_VERSION,
    LANDLOCK_SCOPE_MIN_ABI,
    LANDLOCK_SYSCALL_CREATE_RULESET,
    NETWORK_CHAIN,
    NETWORK_COMMAND_TIMEOUT,
    NETWORK_DOCKER_DNS,
    USERS_MAX_UID,
    USERS_MIN_UID,
)


def _runIptables(command: list[str], check: bool = True) -> bool:
    """
    Run an ``iptables`` or ``ip6tables`` command.

    :param command: Full command as an argument list.
    :type command: list[str]

    :param check: Log and raise when the command fails.
    :type check: bool

    :return: True when the command succeeded.
    :rtype: bool

    :raises OSError: When the command cannot be started.
    :raises TimeoutExpired: When the command runs longer than
        ``NETWORK_COMMAND_TIMEOUT``.
    :raises CalledProcessError: When ``check`` is set and the command fails.
    """

    result: subprocess.CompletedProcess[str] = subprocess.run(
        command,
        check=False,
        capture_output=True,
        text=True,
        timeout=NETWORK_COMMAND_TIMEOUT,
    )
    if result.returncode != 0 and check:
        loguru.logger.error(
            "Command {!r} exited with code {}: {}",
            command,
            result.returncode,
            result.stderr.strip(),
        )
        raise subprocess.CalledProcessError(
            result.returncode, command, result.stdout, result.stderr
        )
    return result.returncode == 0


def _ensureRule(base: list[str], rule: list[str]) -> None:
    """
    Append an ``iptables`` or ``ip6tables`` rule unless it is already there.

    :param base: Program and its leading options.
    :type base: list[str]

    :param rule: Chain and the rest of the rule.
    :type rule: list[str]

    :raises OSError: When the command cannot be started.
    :raises TimeoutExpired: When a command runs longer than
        ``NETWORK_COMMAND_TIMEOUT``.
    :raises CalledProcessError: When the rule cannot be added.
    """

    # -C only checks whether the rule is already there
    if not _runIptables([*base, "-C", *rule], check=False):
        _runIptables([*base, "-A", *rule])


def isolateToolNetwork() -> None:
    """
    Block connections of tool users to any address of the container itself,
    and every incoming UDP packet that does not answer an outgoing one.

    Safe to run again, the rules are rebuilt.

    :raises OSError: When ``iptables`` cannot be started.
    :raises TimeoutExpired: When a command runs longer than
        ``NETWORK_COMMAND_TIMEOUT``.
    :raises CalledProcessError: When a rule cannot be added, e.g. because
        the container lacks the ``NET_ADMIN`` capability.
    """

    tool_uids: str = f"{USERS_MIN_UID}-{USERS_MAX_UID}"

    program: str
    for program in ("iptables", "ip6tables"):
        # -w waits for the lock instead of failing when another command holds it
        base: list[str] = [program, "-w"]

        # Step 1: create the chain, or empty it when it exists from an earlier start
        _runIptables([*base, "-N", NETWORK_CHAIN], check=False)
        _runIptables([*base, "-F", NETWORK_CHAIN])

        # Step 2: let through the answers of tool services to their clients
        _runIptables(
            [
                *base,
                "-A",
                NETWORK_CHAIN,
                "-m",
                "conntrack",
                "--ctstate",
                "ESTABLISHED,RELATED",
                "-j",
                "RETURN",
            ]
        )
        # Step 3: let through the DNS server of Docker, which has an IPv4 address only
        if program == "iptables":
            _runIptables(
                [*base, "-A", NETWORK_CHAIN, "-d", NETWORK_DOCKER_DNS, "-j", "RETURN"]
            )
        # Step 4: reject every other connection to an address of the container
        _runIptables(
            [
                *base,
                "-A",
                NETWORK_CHAIN,
                "-m",
                "addrtype",
                "--dst-type",
                "LOCAL",
                "-j",
                "REJECT",
            ]
        )

        # Step 5: send the traffic of tool users through the chain
        jump_rule: list[str] = [
            "OUTPUT",
            "-m",
            "owner",
            "--uid-owner",
            tool_uids,
            "-j",
            NETWORK_CHAIN,
        ]
        _ensureRule(base, jump_rule)

        # Step 6: drop incoming UDP that is not an answer. Broadcast and
        # multicast sent by a tool come back through this chain, so tools
        # cannot reach each other over UDP, and none can serve UDP
        _ensureRule(
            base,
            [
                "INPUT",
                "-p",
                "udp",
                "-m",
                "conntrack",
                "--ctstate",
                "ESTABLISHED,RELATED",
                "-j",
                "ACCEPT",
            ],
        )
        _ensureRule(base, ["INPUT", "-p", "udp", "-j", "DROP"])

    loguru.logger.info(
        "Tool users (UID {}) cannot connect to addresses of the container",
        tool_uids,
    )
    loguru.logger.info("Incoming UDP is dropped unless it answers an outgoing packet")


def warnAboutAbstractSockets() -> None:
    """
    Log a warning when the kernel cannot stop tools from connecting to each
    other through abstract unix sockets.

    Landlock scopes them from ABI ``LANDLOCK_SCOPE_MIN_ABI`` on (Linux 6.12).
    Nothing is logged when Landlock is missing, the tools report that when
    they start.
    """

    libc: ctypes.CDLL = ctypes.CDLL(None, use_errno=True)
    abi: int = libc.syscall(
        ctypes.c_long(LANDLOCK_SYSCALL_CREATE_RULESET),
        None,
        ctypes.c_size_t(0),
        ctypes.c_uint32(LANDLOCK_CREATE_RULESET_VERSION),
    )
    if 0 <= abi < LANDLOCK_SCOPE_MIN_ABI:
        loguru.logger.warning(
            "Landlock ABI {} cannot scope abstract unix sockets, ABI {} "
            "(Linux 6.12) or newer is needed. Tools can connect to each other "
            "through them",
            abi,
            LANDLOCK_SCOPE_MIN_ABI,
        )

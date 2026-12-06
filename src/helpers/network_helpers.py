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

# x86_64 number of capget()
_SYSCALL_CAPGET: int = 125

# x86_64 number of capset()
_SYSCALL_CAPSET: int = 126

# Version of the capability structures that hold 64 capabilities
_LINUX_CAPABILITY_VERSION_3: int = 0x20080522

# prctl() option that removes a capability from the bounding set
_PR_CAPBSET_DROP: int = 24

# Number of the capability to change the capabilities of a process
_CAP_SETPCAP: int = 8

# Number of the capability to change the network settings
_CAP_NET_ADMIN: int = 12


class _CapabilityHeader(ctypes.Structure):
    """
    Mirror of ``struct __user_cap_header_struct``.
    """

    _fields_ = [("version", ctypes.c_uint32), ("pid", ctypes.c_int)]


class _CapabilityData(ctypes.Structure):
    """
    Mirror of ``struct __user_cap_data_struct``, which holds 32 capabilities.
    """

    _fields_ = [
        ("effective", ctypes.c_uint32),
        ("permitted", ctypes.c_uint32),
        ("inheritable", ctypes.c_uint32),
    ]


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
    and every incoming UDP packet that does not answer an outgoing one or
    query the DNS server of Docker.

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
        # Step 3: let through the DNS server of Docker, which has an IPv4 address
        # only. Only port 53 is let through, as Docker moves the query to another
        # port of the same address, the original port is matched. Every other
        # port of that address is a port of this container, e.g. of another tool
        if program == "iptables":
            protocol: str
            for protocol in ("udp", "tcp"):
                _runIptables(
                    [
                        *base,
                        "-A",
                        NETWORK_CHAIN,
                        "-p",
                        protocol,
                        "-d",
                        NETWORK_DOCKER_DNS,
                        "-m",
                        "conntrack",
                        "--ctorigdstport",
                        "53",
                        "-j",
                        "RETURN",
                    ]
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
        # A query to the DNS server of Docker also passes through this chain.
        # The original port is matched, because Docker moves the query to
        # another port of the same address
        if program == "iptables":
            _ensureRule(
                base,
                [
                    "INPUT",
                    "-p",
                    "udp",
                    "-d",
                    NETWORK_DOCKER_DNS,
                    "-m",
                    "conntrack",
                    "--ctorigdstport",
                    "53",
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


def dropNetworkAdmin() -> None:
    """
    Take ``NET_ADMIN`` and ``SETPCAP`` away from this process and from every
    program it starts later.

    ``SETPCAP`` is needed to change the bounding set, so it goes last. Call it
    once the ``iptables`` rules are set, from the only thread of the process,
    because capabilities belong to a thread.

    :raises OSError: When the container lacks ``SETPCAP`` or the kernel
        refuses to change the capabilities.
    """

    libc: ctypes.CDLL = ctypes.CDLL(None, use_errno=True)

    # The bounding set decides what a program started as root can get
    capability: int
    for capability in (_CAP_NET_ADMIN, _CAP_SETPCAP):
        if libc.prctl(
            ctypes.c_int(_PR_CAPBSET_DROP),
            ctypes.c_ulong(capability),
            ctypes.c_ulong(0),
            ctypes.c_ulong(0),
            ctypes.c_ulong(0),
        ):
            raise OSError(ctypes.get_errno(), "prctl(PR_CAPBSET_DROP) failed")

    header: _CapabilityHeader = _CapabilityHeader(_LINUX_CAPABILITY_VERSION_3, 0)
    data: ctypes.Array[_CapabilityData] = (_CapabilityData * 2)()
    if libc.syscall(
        ctypes.c_long(_SYSCALL_CAPGET), ctypes.byref(header), ctypes.byref(data)
    ):
        raise OSError(ctypes.get_errno(), "capget() failed")

    # Both capabilities are among the first 32, so only the first entry matters
    keep: int = ~((1 << _CAP_NET_ADMIN) | (1 << _CAP_SETPCAP)) & 0xFFFFFFFF
    data[0].effective &= keep
    data[0].permitted &= keep
    data[0].inheritable &= keep
    if libc.syscall(
        ctypes.c_long(_SYSCALL_CAPSET), ctypes.byref(header), ctypes.byref(data)
    ):
        raise OSError(ctypes.get_errno(), "capset() failed")

    loguru.logger.info("The runner gave up NET_ADMIN, the rules cannot be changed")

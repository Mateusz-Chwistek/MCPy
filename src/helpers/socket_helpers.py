import pathlib
import shutil
import socket
import typing

import loguru

from .constants import SOCKETS_DIR, SOCKETS_FILE_MODE, SOCKETS_GROUP, SOCKETS_SUFFIX


def getSocketPath(user_name: str) -> pathlib.Path:
    """
    Build the path of the socket of a tool user.

    :param user_name: Tool user, also the name of the socket file.
    :type user_name: str

    :return: Path of the socket file, e.g. ``/run/mcpy/mcpy_100001.sock``.
    :rtype: pathlib.Path
    """

    return pathlib.Path(SOCKETS_DIR) / f"{user_name}{SOCKETS_SUFFIX}"


def removeOldSockets() -> None:
    """
    Remove the socket files left by the previous start, also of tools that are
    gone.

    ``SOCKETS_DIR`` lies in the container layer, so it outlives a restart.

    :raises OSError: When a file cannot be removed.
    """

    socket_path: pathlib.Path
    for socket_path in pathlib.Path(SOCKETS_DIR).glob(f"*{SOCKETS_SUFFIX}"):
        if socket_path.is_socket():
            socket_path.unlink()


def createUnixSocket(socket_path: pathlib.Path) -> socket.socket:
    """
    Create a listening unix socket owned by ``root`` and ``SOCKETS_GROUP``,
    which only the group and root can connect to.

    A stale socket file left by a previous run is replaced.

    :param socket_path: Path of the socket file.
    :type socket_path: pathlib.Path

    :return: The bound, listening socket.
    :rtype: socket.socket

    :raises OSError: When the socket cannot be created, bound or given its
        owner and mode.
    :raises LookupError: When ``SOCKETS_GROUP`` does not exist.
    """

    socket_path.parent.mkdir(parents=True, exist_ok=True)

    # bind() fails with "Address already in use" while a stale socket file exists
    if socket_path.is_socket():
        socket_path.unlink()

    server_socket: socket.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        server_socket.bind(str(socket_path))

        # Never a tool: an owner could change the mode and let other tools connect
        shutil.chown(socket_path, user="root", group=SOCKETS_GROUP)
        socket_path.chmod(SOCKETS_FILE_MODE)

        server_socket.listen()
    except (OSError, LookupError) as error:
        loguru.logger.error("Creating socket {} failed: {}", socket_path, error)
        server_socket.close()
        # A half-created socket file would block the next attempt
        socket_path.unlink(missing_ok=True)
        raise

    loguru.logger.info("Listening on {}", socket_path)
    return server_socket


def closeUnixSocket(
    socket_path: pathlib.Path, server_socket: socket.socket | None
) -> None:
    """
    Close a socket created by ``createUnixSocket`` and remove its file. A second
    call does nothing.

    :param socket_path: Path of the socket file.
    :type socket_path: pathlib.Path

    :param server_socket: The listening socket, or ``None`` when the runner
        has already closed its copy and only the file is left.
    :type server_socket: socket.socket | None
    """

    if server_socket is not None:
        server_socket.close()
    try:
        socket_path.unlink()
    except FileNotFoundError:
        # Closed already, e.g. by the thread of a start that was interrupted
        return
    loguru.logger.info("Closed {}", socket_path)


def createTcpSockets(host: str, port: int) -> list[socket.socket]:
    """
    Create a listening TCP socket on every address ``host`` resolves to.

    :param host: Address or name to listen on.
    :type host: str

    :param port: Port to listen on.
    :type port: int

    :return: The bound, listening sockets, one per address.
    :rtype: list[socket.socket]

    :raises OSError: When the address cannot be resolved or one of the
        addresses cannot be bound, in which case no socket stays open.
    """

    addresses: list[tuple[typing.Any, ...]] = socket.getaddrinfo(
        host, port, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE
    )
    has_ipv4: bool = any(address[0] == socket.AF_INET for address in addresses)

    server_sockets: list[socket.socket] = []
    family: socket.AddressFamily
    address: typing.Any
    for family, _, _, _, address in addresses:
        server_socket: socket.socket = socket.socket(family, socket.SOCK_STREAM)
        server_sockets.append(server_socket)
        try:
            # Connections of the previous container may still wait in TIME_WAIT
            server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if family == socket.AF_INET6 and has_ipv4:
                server_socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            server_socket.bind(address)
            server_socket.listen(socket.SOMAXCONN)
        except OSError as error:
            loguru.logger.error(
                "Listening on {} port {} failed: {}", address[0], port, error
            )
            # A socket left open would hold its address after the runner exits
            for opened_socket in server_sockets:
                opened_socket.close()
            raise

        loguru.logger.info("Listening on {} port {}", address[0], port)

    return server_sockets

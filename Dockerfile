# The optional scripts/ folder of the build folder, an empty stage without it
FROM scratch AS user_scripts
COPY [s]cripts/ /

FROM python:3.14-slim

COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv

# iptables is used to deny tools connections to localhost (other tools)
RUN apt-get update \
    && apt-get install -y --no-install-recommends iptables \
    && rm -rf /var/lib/apt/lists/*

# Own setup of the image, e.g. certificates, packages or hardening. Runs every
# *.sh of scripts/ in name order, with bash -e, from inside that folder. The
# folder is only mounted for this step, so nothing of it stays in the image
RUN --mount=type=bind,from=user_scripts,target=/mnt/user_scripts \
    set -e; \
    for script in /mnt/user_scripts/*.sh; do \
        [ -e "$script" ] || continue; \
        echo "Running $script"; \
        (cd /mnt/user_scripts && bash -e "$script"); \
    done

WORKDIR /app

# A lock file with the hashes of every package, generated from requirements.in
COPY requirements.txt .
RUN uv pip install --system --no-cache --require-hashes -r requirements.txt

# Constraints of every tool install, so packages of a tool fit the ones of the server
RUN uv pip freeze --system > server_constraints.txt

# Create proxy user and group so it can r/w tools sockets
RUN groupadd --gid 48213 mcpy \
    && useradd --uid 48213 --gid 48213 --no-log-init --create-home --shell /usr/sbin/nologin mcpy \
    && mkdir /app_store \
    # Tool users cannot enter it and only see their own copy
    && mkdir --mode=700 /app_private \
    # Shared temporary folders would let one tool fill the disk or
    # plant files for another
    && chmod 755 /tmp /var/tmp /run/lock \
    # The runner starts no setuid program, so none of them is worth keeping
    && find / -xdev -type f \( -perm -4000 -o -perm -2000 \) -exec chmod a-s {} + \
    # A file everyone can write to, e.g. the lock file uv leaves in /tmp, would
    # let a tool fill the container layer, which no volume limit covers
    && find / -xdev ! -type l ! -type d -perm -0002 -exec chmod o-w {} +

COPY src/ .
# COPY keeps the modes of the build folder, which may let tools change this code
RUN chmod -R go-w /app

# The runner stays root: it creates the tool users
# and starts every process with assigned users
CMD ["python", "MCPy_runner.py"]

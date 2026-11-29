DOCKER=(docker)
if ! docker info >/dev/null 2>&1; then
    if [ "$(uname -s)" = Linux ]; then
        DOCKER=(sudo docker)
    else
        echo "Docker is not running: start Docker Desktop and retry" >&2
        exit 1
    fi
fi
CPUS=$("${DOCKER[@]}" info --format '{{.NCPU}}')
MEM_GB=$("${DOCKER[@]}" info --format '{{.MemTotal}}' | awk '{print int($1 / 1073741824)}')
if [ "$MEM_GB" -lt 8 ]; then
    echo "Docker has only ${MEM_GB} GiB; raise it (Docker Desktop: Settings > Resources) to at least 16" >&2
fi

#!/usr/bin/env bash

set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
base_compose=(env COMPOSE_IGNORE_ORPHANS=true docker compose --project-name moneta-e2e -f "$root/docker-compose.zookeeper.yml")
full_compose=("${base_compose[@]}" -f "$root/docker-compose.moneta.yml")
compose=("${base_compose[@]}")
services=(zk1 zk2 zk3)
moneta_services=(moneta1 moneta2 moneta3)
network="moneta-e2e_default"

usage() {
    cat <<'EOF'
Usage: test-e2e/chaos.sh <command> [service]

Commands:
  up                 Start the three-node cluster
  up-moneta          Build and start ZooKeeper plus three Moneta nodes
  moneta-status      Show each Moneta node's cluster state
  status             Show container and ZooKeeper role status
  stop <service>     Stop zk1, zk2, or zk3
  start <service>    Start a stopped service
  restart <service>  Restart a service
  pause <service>    Freeze a service to simulate an unresponsive node
  resume <service>   Resume a paused service
  disconnect <node>  Disconnect moneta1, moneta2, or moneta3 from ZooKeeper
  reconnect <node>   Reconnect a Moneta node to ZooKeeper
  fail-leader        Stop the current ZooKeeper leader
  lose-quorum        Stop zk2 and zk3, leaving no quorum
  restore            Resume and start all services
  reset              Stop the cluster and delete its local data
  down               Stop the cluster while preserving its local data
EOF
}

validate_service() {
    case "${1:-}" in
        zk1|zk2|zk3) ;;
        *)
            echo "Expected one service: zk1, zk2, or zk3" >&2
            exit 2
            ;;
    esac
}

validate_moneta_service() {
    case "${1:-}" in
        moneta1|moneta2|moneta3) ;;
        *)
            echo "Expected one Moneta service: moneta1, moneta2, or moneta3" >&2
            exit 2
            ;;
    esac
}

leader() {
    local service
    for service in "${services[@]}"; do
        if "${compose[@]}" exec -T "$service" zkServer.sh status 2>/dev/null | grep -q '^Mode: leader$'; then
            echo "$service"
            return
        fi
    done
    echo "No running ZooKeeper leader found; start the cluster and wait for the quorum." >&2
    return 1
}

status() {
    "${compose[@]}" ps
    local service mode
    for service in "${services[@]}"; do
        mode="$("${compose[@]}" exec -T "$service" zkServer.sh status 2>/dev/null | sed -n 's/^Mode: //p')" || mode=""
        printf '%-4s %s\n' "$service" "${mode:-unavailable}"
    done
}

moneta_status() {
    local service port reply
    for service in "${moneta_services[@]}"; do
        case "$service" in
            moneta1) port=3211 ;;
            moneta2) port=3212 ;;
            moneta3) port=3213 ;;
        esac
        reply="$(curl --silent --show-error --max-time 3 "http://127.0.0.1:$port/status" 2>&1)" || reply="unavailable"
        printf '%-7s %s\n' "$service" "$reply"
    done
}

restore() {
    local service container paused
    for service in "${services[@]}"; do
        container="$("${compose[@]}" ps -aq "$service")"
        if [[ -n "$container" ]]; then
            paused="$(docker inspect --format '{{.State.Paused}}' "$container")"
            if [[ "$paused" == "true" ]]; then
                docker unpause "$container" >/dev/null
            fi
        fi
    done
    "${compose[@]}" up -d
}

case "${1:-}" in
    up)
        "${base_compose[@]}" up -d
        ;;
    up-moneta)
        "${full_compose[@]}" up -d --build
        ;;
    moneta-status)
        moneta_status
        ;;
    status)
        status
        ;;
    stop|start|restart|pause|resume)
        validate_service "${2:-}"
        if [[ "$1" == "resume" ]]; then
            "${compose[@]}" unpause "$2"
        else
            "${compose[@]}" "$1" "$2"
        fi
        ;;
    disconnect|reconnect)
        validate_moneta_service "${2:-}"
        container="$("${full_compose[@]}" ps -q "$2")"
        if [[ -z "$container" ]]; then
            echo "Moneta service $2 is not running" >&2
            exit 1
        fi
        if [[ "$1" == "disconnect" ]]; then
            docker network disconnect "$network" "$container"
        else
            docker network connect "$network" "$container"
        fi
        ;;
    fail-leader)
        service="$(leader)"
        echo "Stopping leader $service"
        "${compose[@]}" stop "$service"
        ;;
    lose-quorum)
        echo "Stopping zk2 and zk3; zk1 will remain alive without a quorum."
        "${compose[@]}" stop zk2 zk3
        ;;
    restore)
        restore
        ;;
    reset)
        "${full_compose[@]}" down -v --remove-orphans
        ;;
    down)
        "${full_compose[@]}" down --remove-orphans
        ;;
    -h|--help|help|"")
        usage
        ;;
    *)
        usage >&2
        exit 2
        ;;
esac

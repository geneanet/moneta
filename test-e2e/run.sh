#!/usr/bin/env bash

set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
chaos="$root/chaos.sh"
compose=(docker compose --project-name moneta-e2e -f "$root/docker-compose.zookeeper.yml" -f "$root/docker-compose.moneta.yml")
ports=(3211 3212 3213)
services=(moneta1 moneta2 moneta3)
keep=false
connected_services=()

if [[ "${1:-}" == "--keep" ]]; then
    keep=true
elif [[ $# -ne 0 ]]; then
    echo "Usage: $0 [--keep]" >&2
    exit 2
fi

log() {
    printf '\n==> %s\n' "$1"
}

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

cleanup() {
    local service
    trap - EXIT INT TERM
    for service in "${connected_services[@]}"; do
        "$chaos" reconnect "$service" >/dev/null 2>&1 || true
    done
    "$chaos" restore >/dev/null 2>&1 || true
    if [[ "$keep" == false ]]; then
        "$chaos" reset >/dev/null 2>&1 || true
    fi
}
trap cleanup EXIT INT TERM

http() {
    local method=$1 port=$2 path=$3 data=${4:-}
    if [[ -n "$data" ]]; then
        curl --silent --show-error --fail --max-time 10 -X "$method" \
            -H 'Content-Type: application/json' --data "$data" \
            "http://127.0.0.1:$port$path"
    else
        curl --silent --show-error --fail --max-time 10 -X "$method" \
            "http://127.0.0.1:$port$path"
    fi
}

service_port() {
    case "$1" in
        moneta1) echo 3211 ;;
        moneta2) echo 3212 ;;
        moneta3) echo 3213 ;;
        *) return 1 ;;
    esac
}

leader_service() {
    local port service
    for service in "${services[@]}"; do
        port="$(service_port "$service")"
        if http GET "$port" /status 2>/dev/null | grep -q '"leader": true'; then
            echo "$service"
            return
        fi
    done
    return 1
}

wait_healthy_cluster() {
    local deadline=$((SECONDS + ${1:-45})) statuses leaders port service
    while (( SECONDS < deadline )); do
        statuses=0
        leaders=0
        for service in "${services[@]}"; do
            port="$(service_port "$service")"
            if response="$(http GET "$port" /status 2>/dev/null)"; then
                if [[ "$response" == *'"cluster_joined": true'* &&
                      "$response" == *'"pools_joined": true'* &&
                      "$response" == *'"contending_for_lead": true'* ]]; then
                    statuses=$((statuses + 1))
                    if [[ "$response" == *'"leader": true'* &&
                          "$response" == *'"scheduler_running": true'* ]]; then
                        leaders=$((leaders + 1))
                    fi
                fi
            fi
        done
        if (( statuses == 3 && leaders == 1 )); then
            return
        fi
        sleep 1
    done
    "$chaos" moneta-status >&2
    fail "cluster did not reach a healthy state"
}

assert_cluster_members() {
    local expected=$1
    shift
    local check_ports=("$@") port response nodes
    if (( ${#check_ports[@]} == 0 )); then
        check_ports=("${ports[@]}")
    fi
    for port in "${check_ports[@]}"; do
        response="$(http GET "$port" /cluster/status)"
        nodes="$(grep -o '"address"' <<<"$response" | wc -l)"
        (( nodes == expected )) || fail "port $port sees $nodes members instead of $expected"
    done
}

disconnect() {
    connected_services+=("$1")
    "$chaos" disconnect "$1"
}

reconnect() {
    "$chaos" reconnect "$1"
    connected_services=("${connected_services[@]/$1}")
}

create_task() {
    local id=$1 command=$2
    http PUT 3211 "/tasks/$id" \
        "{\"name\":\"e2e-$id\",\"enabled\":true,\"mode\":\"any\",\"pools\":[\"default\"],\"schedules\":[],\"command\":$(printf '%s' "$command" | python3 -c 'import json,sys; print(json.dumps(sys.stdin.read()))')}" >/dev/null
}

execute_local() {
    local service=$1 task=$2 port
    port="$(service_port "$service")"
    http EXECUTE "$port" "/tasks/$task?target=local&force" >/dev/null
}

wait_for_marker() {
    local service=$1 marker=$2 deadline=$((SECONDS + ${3:-30}))
    while (( SECONDS < deadline )); do
        if docker exec "moneta-node-${service#moneta}" test -f "$marker"; then
            return
        fi
        sleep 1
    done
    fail "task marker $marker was not created in $service"
}

assert_no_fatal_logs() {
    local service matches
    for service in "${services[@]}"; do
        matches="$(docker logs "moneta-node-${service#moneta}" 2>&1 | grep -Ei 'traceback|critical|fatal|An exception occurred|Traceback' || true)"
        [[ -z "$matches" ]] || fail "fatal output found in $service: $matches"
    done
}

set_shared_tick() {
    local value=$1 deadline=$((SECONDS + 60))
    while (( SECONDS < deadline )); do
        if http PUT 3211 /cluster/config/tick "$value" >/dev/null 2>&1; then
            return
        fi
        sleep 1
    done
    fail "could not update shared tick after ZooKeeper recovery"
}

wait_shared_tick() {
    local value=$1 deadline=$((SECONDS + 60)) port converged
    while (( SECONDS < deadline )); do
        converged=true
        for port in "${ports[@]}"; do
            if [[ "$(http GET "$port" /cluster/config/tick 2>/dev/null || true)" != "$value" ]]; then
                converged=false
                break
            fi
        done
        if [[ "$converged" == true ]]; then
            return
        fi
        sleep 1
    done
    for port in "${ports[@]}"; do
        printf '%s=' "$port" >&2
        http GET "$port" /cluster/config/tick >&2 || true
        echo >&2
    done
    fail "shared tick did not converge to $value"
}

log "Starting a clean three-node ZooKeeper and Moneta cluster"
"$chaos" reset
"$chaos" up-moneta
wait_healthy_cluster
assert_cluster_members 3

log "Testing ZooKeeper follower outage"
"$chaos" stop zk2
sleep 8
wait_healthy_cluster
"$chaos" start zk2
wait_healthy_cluster

log "Testing short task during ZooKeeper leader failover"
create_task shortleader "sleep 1; echo complete > /tmp/e2e-short-leader"
execute_local moneta1 shortleader
"$chaos" fail-leader
wait_for_marker moneta1 /tmp/e2e-short-leader 15
wait_healthy_cluster
"$chaos" restore
wait_healthy_cluster

log "Testing Moneta follower stop and recovery"
"${compose[@]}" stop moneta1
sleep 12
assert_cluster_members 2 3212 3213
"${compose[@]}" start moneta1
wait_healthy_cluster
assert_cluster_members 3

log "Testing Moneta leader stop and re-election"
old_leader="$(leader_service)"
"${compose[@]}" stop "$old_leader"
sleep 12
new_leader="$(leader_service)" || fail "no Moneta leader was elected"
[[ "$new_leader" != "$old_leader" ]] || fail "stopped node remained leader"
"${compose[@]}" start "$old_leader"
wait_healthy_cluster

log "Testing a long task while its Moneta node is isolated"
create_task longnetwork "sleep 15; echo complete > /tmp/e2e-long-network"
isolated="$(leader_service)"
execute_local "$isolated" longnetwork
sleep 2
disconnect "$isolated"
sleep 18
wait_for_marker "$isolated" /tmp/e2e-long-network 5
reconnect "$isolated"
wait_healthy_cluster

log "Testing repeated short Moneta network interruptions"
flapping="$(leader_service)"
for attempt in 1 2 3; do
    disconnect "$flapping"
    sleep 3
    reconnect "$flapping"
    sleep 5
done
wait_healthy_cluster

log "Testing a long task across complete ZooKeeper quorum loss"
create_task longquorum "sleep 20; echo complete > /tmp/e2e-long-quorum"
task_node="$(leader_service)"
execute_local "$task_node" longquorum
sleep 2
"$chaos" lose-quorum
sleep 18
statuses="$(for port in "${ports[@]}"; do http GET "$port" /status || true; done)"
[[ "$statuses" != *'"scheduler_running": true'* ]] || fail "a scheduler stayed active without quorum"
wait_for_marker "$task_node" /tmp/e2e-long-quorum 5
"$chaos" restore
wait_healthy_cluster

log "Testing shared configuration replication"
set_shared_tick 7
wait_shared_tick 7
set_shared_tick 60
wait_shared_tick 60

log "Checking logs and final state"
wait_healthy_cluster
assert_cluster_members 3
assert_no_fatal_logs
echo "PASS: all Moneta/ZooKeeper end-to-end stability tests completed."

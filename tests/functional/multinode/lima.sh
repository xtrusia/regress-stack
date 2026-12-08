#!/bin/bash
# Copyright 2026 - Canonical Ltd
# SPDX-License-Identifier: GPL-3.0-only
#
# Run the hyperconverged multinode test on three Lima VMs on an arm64 Mac.
# The guest phases are run.sh's (guest.sh, same order and inventory shape);
# only the LXD/Terraform transport is replaced by limactl.
#
# Topology:
#   eth0       Lima's default user-v2 network: SSH and internet
#   lima1      Lima network rsmgmt, 192.168.110.0/24, static, VIP .10
#   lima2      Lima network rsprov, 192.168.111.0/24, no host address
#   Lima renames its NICs to eth0/lima1/lima2 on every boot, so the
#   inventory uses those names instead of CI's mgmt0/provider0.
#   router VM  .254 on both networks; plays the CI host between them
#
# Usage: MULTINODE_WORK_DIR=DIR lima.sh PHASE  (set LIMA_HOME to place the VMs)
#   Run the phases in order. create makes the two networks if they are
#   missing. MULTINODE_COMMIT (default HEAD) picks the source to test.
#   After all VMs have been powered off, MySQL group replication does not
#   re-form on its own, so deploy fresh (stop, delete the VMs, create).
# Phases: create provision install setup ready test ready-after stop delete
set -Eeuo pipefail
umask 077

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd -- "$SCRIPT_DIR/../../.." && pwd)
phase=${1:?phase}
: "${MULTINODE_WORK_DIR:?}"
work=$MULTINODE_WORK_DIR
prefix=${MULTINODE_PREFIX:-rsmn}
commit=${MULTINODE_COMMIT:-HEAD}
image=${MULTINODE_IMAGE:-template:ubuntu-24.04}
nodes=(node1 node2 node3)
mgmt=192.168.110
prov=192.168.111
router=$prefix-router

log() { printf '%s [%s] %s\n' "$(date -u +%FT%TZ)" "$phase" "$*"; }
vm() { printf '%s-%s' "$prefix" "$1"; }
guest() { local n=$1; shift; limactl shell --workdir / "$(vm "$n")" sudo "$@"; }
on() { local name=$1; shift; limactl shell --workdir / "$name" sudo "$@"; }

# Run a step with a timeout; keep its private output in the work directory.
run() {
    local name=$1 seconds=$2 status=0
    shift 2
    log "$name: starting"
    # timeout needs a program, so run shell functions through bash.
    timeout "${seconds}s" bash -c '"$@"' run "$@" > "$work/logs/$name.stdout" \
        2> "$work/logs/$name.stderr" < /dev/null || status=$?
    log "$name: exit status $status"
    return "$status"
}

push() {  # push LOCAL NODE DEST MODE
    local base
    base=$(basename "$3")
    limactl copy "$1" "$(vm "$2"):/tmp/$base"
    guest "$2" install -m "$4" -o root -g root "/tmp/$base" "$3"
    guest "$2" rm -f "/tmp/$base"
}

create_vm() {  # create_vm NAME CPUS MEMORY DISK
    if limactl list -q | grep -qx "$1"; then limactl start --tty=false "$1"; return; fi
    limactl create --tty=false --name "$1" --vm-type vz --nested-virt \
        --cpus "$2" --memory "$3" --disk "$4" --mount-none \
        --network lima:user-v2 --network lima:rsmgmt --network lima:rsprov "$image"
    limactl start --tty=false "$1"
}

mac_of() { on "$1" cat "/sys/class/net/$2/address"; }

# Pin addressing by MAC, keep eth0 as Lima set it up, and stop cloud-init
# from rewriting either on later boots.
configure_net() {  # configure_net VM HOSTNAME MGMT_ADDR(with /24) MGMT_NAME PROV_NAME PROV_ADDR ROUTES
    local name=$1 host=$2 address=$3 mname=$4 pname=$5 paddr=$6 routes=$7
    local m1 m2 plan
    m1=$(mac_of "$name" lima1)
    m2=$(mac_of "$name" lima2)
    plan=$(cat <<EOF
network:
  version: 2
  ethernets:
    $mname:
      match: {macaddress: "$m1"}
      set-name: $mname
      dhcp4: false
      dhcp6: false
      addresses: [$address]
$routes
    $pname:
      match: {macaddress: "$m2"}
      set-name: $pname
      dhcp4: false
      dhcp6: false
      accept-ra: false
      link-local: []
      optional: true
EOF
)
    if [[ -n "$paddr" ]]; then
        plan=${plan/link-local: []/addresses: [$paddr]}
    fi
    on "$name" bash -s <<EOF
set -euo pipefail
printf 'network: {config: disabled}\npreserve_hostname: true\n' \
    > /etc/cloud/cloud.cfg.d/99-regress-multinode.cfg
python3 - <<'PY'
import yaml, glob
for path in glob.glob("/etc/netplan/50-cloud-init.yaml"):
    data = yaml.safe_load(open(path))
    eth = data["network"]["ethernets"]
    for key in [k for k in eth if k != "eth0"]:
        del eth[key]
    yaml.safe_dump(data, open(path, "w"))
PY
cat > /etc/netplan/60-regress-multinode.yaml <<'PLAN'
$plan
PLAN
chmod 600 /etc/netplan/60-regress-multinode.yaml
hostnamectl set-hostname $host
sed -i '/^127\.0\.1\.1 /d' /etc/hosts
echo "127.0.1.1 $host" >> /etc/hosts
EOF
    on "$name" netplan apply
}

# Jammy's 5.15 kernel oopses in KVM under Apple's nested virtualization when
# qemu reads the vCPU cache registers; the HWE kernel does not.
use_hwe_kernel() {  # use_hwe_kernel NODE
    # The test is expanded in the guest.
    # shellcheck disable=SC2016
    guest "$1" bash -c \
        '. /etc/os-release; [[ $VERSION_CODENAME == jammy && $(uname -r) == 5.15.* ]]' \
        || return 0
    guest "$1" env DEBIAN_FRONTEND=noninteractive bash -c \
        'apt-get -q update && apt-get -qy install linux-generic-hwe-22.04' &&
        limactl stop "$(vm "$1")" &&
        limactl start --tty=false "$(vm "$1")"
}

create() {
    mkdir -m 0700 -p "$work/logs"
    git -C "$ROOT" rev-parse "$commit" > "$work/commit"
    git -C "$ROOT" archive --format=tar "$commit" src pyproject.toml > "$work/source.tar"
    jq -n --arg m "$mgmt" --arg p "$prov" '{
        schema: 1, profile: "hyperconverged",
        controllers: [range(1;4) | {name: "node\(.)", address: "\($m).1\(.)",
            management_interface: "lima1", provider_interface: "lima2"}],
        computes: [], api_address: "\($m).10", management_cidr: "\($m).0/24",
        provider: {cidr: "\($p).0/24", gateway: "\($p).254",
            allocation_start: "\($p).20", allocation_end: "\($p).80"}}' \
        > "$work/inventory.json"

    local net
    for net in "rsmgmt $mgmt.1/24" "rsprov $prov.1/24"; do
        set -- $net
        if ! limactl network list | awk 'NR > 1 {print $1}' | grep -qx "$1"; then
            limactl network create "$1" --gateway "$2"
        fi
    done

    run router-create 900 create_vm "$router" 1 1 10
    run router-net 600 configure_net "$router" router "$mgmt.254/24" lima1 lima2 \
        "$prov.254/24" ""
    on "$router" bash -s <<EOF
set -euo pipefail
echo net.ipv4.ip_forward=1 > /etc/sysctl.d/60-regress-router.conf
sysctl -q -p /etc/sysctl.d/60-regress-router.conf
iptables -t nat -C POSTROUTING -s $prov.0/24 -o eth0 -j MASQUERADE 2>/dev/null \
    || iptables -t nat -A POSTROUTING -s $prov.0/24 -o eth0 -j MASQUERADE
EOF

    local i node
    for i in 1 2 3; do
        node=node$i
        run "$node-create" 1200 create_vm "$(vm "$node")" 8 24 80
        run "$node-net" 600 configure_net "$(vm "$node")" "$node" "$mgmt.1$i/24" \
            lima1 lima2 "" \
            "      routes: [{to: $prov.0/24, via: $mgmt.254}]"
        run "$node-kernel" 1800 use_hwe_kernel "$node"
        guest "$node" test -e /dev/kvm
        guest "$node" bash -c "hostname; ip -br addr show lima1; ip -br addr show lima2"
    done
}

provision() {
    local node
    for node in "${nodes[@]}"; do
        # Exit 2 is "degraded done": Lima's own user-data uses deprecated keys.
        run "$node-cloud-init" 600 guest "$node" bash -c \
            'cloud-init status --wait >/dev/null; rc=$?; ((rc == 0 || rc == 2))'
        guest "$node" mkdir -p /root/regress-stack
        push "$work/source.tar" "$node" /root/source.tar 0600
        guest "$node" tar xf /root/source.tar -C /root/regress-stack
        push "$work/inventory.json" "$node" /root/inventory.json 0600
        push "$SCRIPT_DIR/guest.sh" "$node" /root/multinode-guest.sh 0700
    done
}

install_() {
    local node
    for node in "${nodes[@]}"; do
        run "$node-install" 2400 guest "$node" bash /root/multinode-guest.sh install "$node"
        run "$node-packages" 60 guest "$node" dpkg-query -W
    done
}

setup() {
    local node
    run node1-bootstrap 3600 guest node1 bash /root/multinode-guest.sh setup
    for node in node2 node3; do
        guest node1 cat "/root/preseeds/$node.json" > "$work/$node-preseed.json"
        chmod 0600 "$work/$node-preseed.json"
        push "$work/$node-preseed.json" "$node" /root/preseed.json 0600
        rm -f "$work/$node-preseed.json"
        run "$node-join" 3600 guest "$node" bash /root/multinode-guest.sh join
    done
}

ready() {
    local node attempt=0 deadline=$((SECONDS + 900)) pending=(node1 node2 node3) next=()
    while ((SECONDS < deadline)); do
        attempt=$((attempt + 1))
        next=()
        for node in "${pending[@]}"; do
            run "$node-$phase-$attempt" 180 guest "$node" bash /root/multinode-guest.sh ready \
                || next+=("$node")
        done
        ((${#next[@]})) || return 0
        pending=("${next[@]}")
        sleep 10
    done
    log "Readiness timed out on ${pending[*]}"
    return 1
}

stop_() {
    local name
    for name in "$(vm node3)" "$(vm node2)" "$(vm node1)" "$router"; do
        limactl stop "$name" || true
    done
}

export prefix mgmt prov image router
export -f log vm guest on push create_vm mac_of configure_net use_hwe_kernel

delete_() {
    local name
    for name in "$(vm node3)" "$(vm node2)" "$(vm node1)" "$router"; do
        limactl delete --force "$name" || true
    done
}

case "$phase" in
    create) create ;;
    provision) provision ;;
    install) install_ ;;
    setup) setup ;;
    ready|ready-after) ready ;;
    test) run node1-tempest 7200 guest node1 bash /root/multinode-guest.sh test ;;
    stop) stop_ ;;
    delete) delete_ ;;
    *) echo "Unknown phase: $phase" >&2; exit 2 ;;
esac

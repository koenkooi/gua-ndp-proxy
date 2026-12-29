#!/bin/sh
# SPDX-License-Identifier: MIT
# Runs the daemon against a real kernel inside an unprivileged user+network
# namespace, so no root is needed. Exits 77 (skip) where that is unavailable.
set -eu

HERE=$(cd "$(dirname "$0")" && pwd)
DAEMON=${GUA_DAEMON:-$HERE/../src/gua_ndp_proxy.py}

if [ -z "${GUA_NETNS:-}" ]; then
    unshare -Urnm true 2>/dev/null || { echo "SKIP: cannot create user+net+mount namespace"; exit 77; }
    command -v ip >/dev/null || { echo "SKIP: iproute2 missing"; exit 77; }
    GUA_NETNS=1 GUA_DAEMON=$DAEMON exec unshare -Urnm "$0" "$@"
fi

# /sys still describes the parent network namespace until it is remounted;
# the daemon discovers links through it.
mount -t sysfs sysfs /sys 2>/dev/null || { echo "SKIP: cannot mount sysfs"; exit 77; }

fail() { echo "FAIL: $*"; exit 1; }
run_daemon() { python3 "$DAEMON" --once --uplink up0 --downstream dn0 \
    --no-gadget-discovery "$@"; }

LL=fe80::200:5eff:fe00:5301
GUA=2001:db8:1234:5678:200:5eff:fe00:5301

ip link set lo up
ip link add up0 type dummy
ip link add dn0 type dummy
ip link set up0 up
ip link set dn0 up
ip -6 addr add 2001:db8:1234:5678::2/64 dev up0 nodad
echo 1 > /proc/sys/net/ipv6/conf/all/forwarding
echo 1 > /proc/sys/net/ipv6/conf/all/proxy_ndp
echo 2 > /proc/sys/net/ipv6/conf/up0/accept_ra

echo "== device appears: route and proxy entry installed"
ip -6 neigh add "$LL" lladdr 00:00:5e:00:53:01 dev dn0 nud permanent
run_daemon
ip -6 route show table main proto 76 | grep -q "^$GUA dev dn0" \
    || fail "host route missing"
ip -6 neigh show proxy dev up0 | grep -q "^$GUA " || fail "proxy entry missing"

echo "== second pass is a no-op"
run_daemon --verbose 2>&1 | grep -q "route $GUA" && fail "route re-applied"

echo "== a route we do not own is never touched"
ip -6 route add 2001:db8:1234:5678:dead::1/128 dev dn0
run_daemon
ip -6 route show table main | grep -q "^2001:db8:1234:5678:dead::1 " \
    || fail "foreign route was removed"
ip -6 route del 2001:db8:1234:5678:dead::1/128 dev dn0

echo "== an address someone else routes elsewhere is refused"
ip link add other0 type dummy
ip link set other0 up
ip -6 route add 2001:db8:1234:5678:200:5eff:fe00:5307/128 dev other0
ip -6 neigh add fe80::200:5eff:fe00:5307 lladdr 00:00:5e:00:53:07 dev dn0 nud permanent
run_daemon
ip -6 route show table main | grep -q "^2001:db8:1234:5678:200:5eff:fe00:5307 dev other0 " \
    || fail "foreign host route was replaced"
ip -6 neigh show proxy dev up0 | grep -q "fe00:5307" && fail "proxied a foreign-routed address"
ip -6 neigh del fe80::200:5eff:fe00:5307 dev dn0
ip link del other0

echo "== device leaves: everything we installed is removed"
ip -6 neigh del "$LL" dev dn0
run_daemon
ip -6 route show table main proto 76 | grep -q "$GUA" && fail "route not removed"
ip -6 neigh show proxy dev up0 | grep -q "$GUA" && fail "proxy entry not removed"

echo "== address already answered on the uplink is refused"
ip -6 neigh add 2001:db8:1234:5678:200:5eff:fe00:5302 lladdr 02:00:00:00:00:01 \
    dev up0 nud permanent
ip -6 neigh add fe80::200:5eff:fe00:5302 lladdr 02:00:00:00:00:02 dev dn0 nud permanent
run_daemon
ip -6 route show table main proto 76 | grep -q "fe00:5302" \
    && fail "proxied an address another host owns"

echo "== our own address is refused"
ip -6 neigh add fe80::2 lladdr 02:00:00:00:00:03 dev dn0 nud permanent
run_daemon
ip -6 route show table main proto 76 | grep -q "5678::2 " \
    && fail "proxied this host's own address"

echo "== dry run changes nothing"
ip -6 neigh replace "$LL" lladdr 00:00:5e:00:53:01 dev dn0 nud permanent
run_daemon --dry-run
ip -6 route show table main proto 76 | grep -q "$GUA" && fail "dry run installed a route"

echo "== uplink auto: the interface carrying the default route is used"
ip -6 route add default via fe80::1 dev up0
python3 "$DAEMON" --once --uplink auto --downstream dn0 --no-gadget-discovery
ip -6 neigh show proxy dev up0 | grep -q "^$GUA " || fail "auto uplink did not proxy on up0"
ip -6 route del default via fe80::1 dev up0
ip -6 route del "$GUA/128" dev dn0 proto 76
ip -6 neigh del proxy "$GUA" dev up0

echo "== a missing uplink is a clear startup error"
out=$(python3 "$DAEMON" --once --uplink nosuch0 --downstream dn0 \
    --no-gadget-discovery 2>&1) && fail "started without its uplink"
echo "$out" | grep -q "nosuch0 does not exist" || fail "unclear error: $out"

echo "== daemon mode: reacts to a new device, idles quietly, cleans up on SIGTERM"
ip -6 neigh flush dev dn0 2>/dev/null || true
ip -6 neigh flush dev up0 2>/dev/null || true
python3 "$DAEMON" --uplink up0 --downstream dn0 --no-gadget-discovery &
PID=$!
sleep 1
ip -6 neigh replace "$LL" lladdr 00:00:5e:00:53:01 dev dn0 nud permanent
n=0
until ip -6 route show table main proto 76 | grep -q "^$GUA "; do
    n=$((n + 1)); [ $n -le 15 ] || { kill "$PID"; fail "daemon never installed the route"; }
    sleep 1
done
ticks() { awk '{print $14 + $15}' "/proc/$PID/stat"; }
before=$(ticks)
sleep 8
used=$(( $(ticks) - before ))
echo "daemon CPU over 8s idle: ${used} ticks (100/s)"
[ "$used" -lt 80 ] || { kill "$PID"; fail "daemon is busy-looping"; }
kill -TERM "$PID"
wait "$PID" || fail "daemon exited non-zero on SIGTERM"
ip -6 route show table main proto 76 | grep -q "$GUA" && fail "route survived shutdown"
ip -6 neigh show proxy dev up0 | grep -q "$GUA" && fail "proxy entry survived shutdown"

echo "== daemon adopts state left by an earlier run and removes it on SIGTERM"
run_daemon
ip -6 neigh show proxy dev up0 | grep -q "^$GUA " || fail "--once did not install the proxy entry"
python3 "$DAEMON" --uplink up0 --downstream dn0 --no-gadget-discovery &
PID=$!
sleep 3
kill -TERM "$PID"
wait "$PID" || fail "daemon exited non-zero on SIGTERM"
ip -6 neigh show proxy dev up0 | grep -q "$GUA" && fail "inherited proxy entry survived shutdown"

echo "== end to end: a link-local-only device is found and a LAN host reaches it"
# Real neighbor discovery between namespaces instead of static entries: the
# daemon's ff02::1 ping must find the device, and the proxy entry must make
# the kernel answer the LAN host's solicitation.
mount -t tmpfs tmpfs /run
ip netns add lan
ip netns add dev
ip link add up1 type veth peer name eth0 netns lan
ip link add dn1 type veth peer name eth0 netns dev
ip link set up1 up
ip link set dn1 up
E2E_GUA=2001:db8:1234:5679:200:5eff:fe00:5311
ip -6 addr add 2001:db8:1234:5679::2/64 dev up1 nodad
ip netns exec lan ip link set eth0 up
ip netns exec lan ip -6 addr add 2001:db8:1234:5679::99/64 dev eth0 nodad
ip netns exec dev ip link set eth0 address 00:00:5e:00:53:11
# A router solicitation would put the device in the neighbor table by itself.
ip netns exec dev sh -c 'echo 0 > /proc/sys/net/ipv6/conf/eth0/router_solicitations'
ip netns exec dev ip link set eth0 up
ip netns exec dev ip -6 addr add "$E2E_GUA/128" dev eth0 nodad
n=0
until ip -6 -o addr show dev dn1 scope link | grep -qv tentative \
        && ip netns exec dev ip -6 -o addr show dev eth0 scope link | grep -qv tentative; do
    n=$((n + 1)); [ $n -le 10 ] || fail "link-local addresses never became usable"
    sleep 1
done
gw_ll=$(ip -6 -o addr show dev dn1 scope link | awk '{print $4}' | cut -d/ -f1)
ip netns exec dev ip -6 route add default via "$gw_ll" dev eth0
python3 "$DAEMON" --once --uplink up1 --downstream dn1 --no-gadget-discovery
ip -6 route show table main proto 76 | grep -q "^$E2E_GUA dev dn1" \
    || fail "device not discovered by the multicast ping"
ip netns exec lan ping -6 -c 1 -W 2 "$E2E_GUA" >/dev/null \
    || fail "LAN host cannot reach the proxied device"

echo "== a device that already knows our link-layer address is found"
# It answers the multicast ping without soliciting us, so it never enters our
# neighbor table; the reply is the only sign of it.
ip -6 route del "$E2E_GUA/128" dev dn1 proto 76
ip -6 neigh del proxy "$E2E_GUA" dev up1
ip netns exec dev ip -6 neigh replace "$gw_ll" \
    lladdr "$(cat /sys/class/net/dn1/address)" dev eth0 nud permanent
ip -6 neigh flush dev dn1
[ -z "$(ip -6 neigh show dev dn1)" ] || fail "neighbor table not empty before the test"
python3 "$DAEMON" --once --uplink up1 --downstream dn1 --no-gadget-discovery
ip -6 route show table main proto 76 | grep -q "^$E2E_GUA dev dn1" \
    || fail "device that only answers pings was not found"
[ "$(ip -6 route show table main proto 76 | wc -l)" = 1 ] \
    || fail "the gateway's own ping reply was proxied"
ip netns exec lan ping -6 -c 1 -W 2 "$E2E_GUA" >/dev/null \
    || fail "LAN host cannot reach the device found by its reply"

echo "== shared bridge: a silent client keeps its route while another is active"
# The Bluetooth PAN case: the client stops answering but its bridge port stays,
# as when a device reboots. The active client must not hide the silent one.
ip link add br1 type bridge
ip link set br1 up
for n in 1 2; do
    ip netns add "pan$n"
    ip link add "bp$n" type veth peer name eth0 netns "pan$n"
    ip link set "bp$n" master br1 up
    ip netns exec "pan$n" ip link set eth0 address "00:00:5e:00:53:2$n"
    ip netns exec "pan$n" ip link set eth0 up
done
# Counts passes: each one runs ping on ff02::1 once for the only downstream link.
SHIM=$(mktemp -d)
{
    echo '#!/bin/sh'
    echo "case \"\$*\" in *ff02::1) echo pass >> '$SHIM/passes' ;; esac"
    echo "exec '$(command -v ping)' \"\$@\""
} > "$SHIM/ping"
chmod +x "$SHIM/ping"
PATH="$SHIM:$PATH" python3 "$DAEMON" --uplink up1 --downstream br1 \
    --no-gadget-discovery &
PID=$!
stop_and_fail() { kill "$PID"; rm -r "$SHIM"; fail "$*"; }
has_route() {
    ip -6 route show table main proto 76 \
        | grep -q "^2001:db8:1234:5679:200:5eff:fe00:532$1 dev br1"
}
n=0
until has_route 1 && has_route 2; do
    n=$((n + 1)); [ $n -le 40 ] || stop_and_fail "bridge clients never got routes"
    sleep 1
done
ip netns exec pan2 ip link set eth0 down
n=0
until ip -6 neigh show dev br1 | grep "^fe80::200:5eff:fe00:5322 " | grep -Eq "FAILED|INCOMPLETE"; do
    n=$((n + 1)); [ $n -le 60 ] || stop_and_fail "silent client never became unreachable"
    sleep 1
done
: > "$SHIM/passes"
sleep 20
passes=$(wc -l < "$SHIM/passes")
echo "daemon passes over 20s with a silent client: $passes"
has_route 2 || stop_and_fail "silent client lost its route"
has_route 1 || stop_and_fail "active client lost its route"
[ "$passes" -le 3 ] || stop_and_fail "a silent client keeps triggering passes"
kill -TERM "$PID"
wait "$PID" || fail "daemon exited non-zero on SIGTERM"
rm -r "$SHIM"

echo "PASS"

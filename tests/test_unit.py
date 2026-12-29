# SPDX-License-Identifier: MIT
import argparse
import ipaddress
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from unittest import mock

import gua_ndp_proxy as g

A = ipaddress.IPv6Address
PREFIX = ipaddress.IPv6Network("2001:db8:1234:5678::/64")
LL = A("fe80::200:5eff:fe00:5301")
GUA = A("2001:db8:1234:5678:200:5eff:fe00:5301")


class Derivation(unittest.TestCase):
    def test_derive_gua_keeps_interface_id(self):
        self.assertEqual(g.derive_gua(LL, PREFIX), GUA)

    def test_link_local_is_inverse(self):
        self.assertEqual(g.link_local_for(GUA), LL)

    def test_derive_other_prefix(self):
        other = ipaddress.IPv6Network("2001:db8:aaaa:bbbb::/64")
        self.assertEqual(str(g.derive_gua(LL, other)),
                         "2001:db8:aaaa:bbbb:200:5eff:fe00:5301")


class Parsing(unittest.TestCase):
    def test_neighbors(self):
        text = (
            "fe80::200:5eff:fe00:5301 dev btpan0 lladdr 00:00:5e:00:53:01 REACHABLE\n"
            "fe80::1 dev btpan0 router STALE\n"
            "garbage\n"
            "fe80::2 dev btpan0 FAILED\n"
        )
        got = g.parse_neighbors(text)
        self.assertEqual([(str(a), s) for a, s in got], [
            ("fe80::200:5eff:fe00:5301", "REACHABLE"),
            ("fe80::1", "STALE"),
            ("fe80::2", "FAILED"),
        ])

    def test_ping_replies(self):
        text = (
            "PING ff02::1 (ff02::1) from fe80::1%dn0 dn0: 56 data bytes\n"
            "64 bytes from fe80::1%dn0: icmp_seq=1 ttl=64 time=0.086 ms\n"
            "64 bytes from fe80::200:5eff:fe00:5301%dn0: icmp_seq=1 ttl=64 time=1.18 ms (DUP!)\n"
            "64 bytes from fe80::200:5eff:fe00:5302: icmp_seq=1 ttl=64 time=1.18 ms\n"
            "From fe80::9%dn0 icmp_seq=2 Destination unreachable: Address unreachable\n"
            "64 bytes from 2001:db8::5: icmp_seq=2 ttl=64 time=1.18 ms\n"
            "2 packets transmitted, 2 received, +2 duplicates, 0% packet loss\n")
        self.assertEqual(g.parse_ping_replies(text), {
            A("fe80::1"), LL, A("fe80::200:5eff:fe00:5302")})
        self.assertEqual(g.parse_ping_replies(""), set())

    def test_proxy_entries(self):
        text = "2001:db8:1234:5678:200:5eff:fe00:5301 proxy\nnot-an-address proxy\n"
        self.assertEqual(g.parse_proxy_entries(text),
                         {"2001:db8:1234:5678:200:5eff:fe00:5301"})

    def test_addresses_with_flags(self):
        text = (
            "2: eth0    inet6 2001:db8:1234:5678::2/64 scope global dynamic "
            "mngtmpaddr noprefixroute \\       valid_lft 3598sec\n"
            "2: eth0    inet6 fe80::1/64 scope link \\       valid_lft forever\n"
            "2: eth0    inet ignored\n"
        )
        got = g.parse_addresses(text)
        self.assertEqual([str(a) for a, _ in got],
                         ["2001:db8:1234:5678::2", "fe80::1"])
        self.assertIn("mngtmpaddr", got[0][1])

    def test_host_routes_bare_and_slash128(self):
        text = (
            "2001:db8:1234:5678:200:5eff:fe00:5301 dev btpan0 metric 1024 pref medium\n"
            "2001:db8:1234:5678:1::1/128 dev usb0 metric 1024\n"
            "2001:db8:1234:5678::/64 dev eth0 proto kernel\n"
            "default via fe80::1 dev eth0\n"
        )
        self.assertEqual(g.parse_host_routes(text), {
            "2001:db8:1234:5678:200:5eff:fe00:5301": "btpan0",
            "2001:db8:1234:5678:1::1": "usb0",
        })

    def test_route_destinations_any_type(self):
        text = (
            "2001:db8:1234:5678::77 dev wg0 metric 1024 pref medium\n"
            "unreachable 2001:db8:1234:5678:1::/80 dev lo metric 1024 pref medium\n"
            "2001:db8:1234:5678:2::/80 proto static metric 1024 pref medium\n"
            "\tnexthop via fe80::1 dev eth0 weight 1\n"
            "default via fe80::1 dev eth0\n"
        )
        self.assertEqual([str(n) for n in g.parse_route_destinations(text)], [
            "2001:db8:1234:5678::77/128",
            "2001:db8:1234:5678:1::/80",
            "2001:db8:1234:5678:2::/80",
        ])


class DefaultRoutes(unittest.TestCase):
    def test_single(self):
        self.assertEqual(g.default_route_devices(
            "default via fe80::1 dev eth0 proto ra metric 1024 expires 1790sec pref medium\n"),
            ["eth0"])

    def test_best_metric_first(self):
        self.assertEqual(g.default_route_devices(
            "default via fe80::1 dev wlan0 proto ra metric 600 pref medium\n"
            "default via fe80::1 dev eth0 proto ra metric 100 pref medium\n"),
            ["eth0", "wlan0"])

    def test_multipath_uses_first_nexthop(self):
        self.assertEqual(g.default_route_devices(
            "default proto ra metric 1024 expires 1790sec pref medium\n"
            "\tnexthop via fe80::1 dev eth1 weight 1\n"
            "\tnexthop via fe80::2 dev eth0 weight 1\n"), ["eth1"])

    def test_none(self):
        self.assertEqual(g.default_route_devices(""), [])


class UplinkPrefix(unittest.TestCase):
    def addrs(self, *items):
        return [(A(a), set(f.split())) for a, f in items]

    def test_picks_global(self):
        got = g.uplink_prefix(self.addrs(
            ("fe80::1", "scope link"),
            ("fd00::5", "scope global"),
            ("2001:db8:1234:5678::2", "scope global dynamic")))
        self.assertEqual(got, PREFIX)

    def test_skips_temporary_and_deprecated(self):
        got = g.uplink_prefix(self.addrs(
            ("2001:db8:1::5", "temporary"),
            ("2001:db8:2::5", "deprecated"),
            ("2001:db8:1234:5678::2", "dynamic")))
        self.assertEqual(got, PREFIX)

    def test_none_without_global(self):
        self.assertIsNone(g.uplink_prefix(self.addrs(("fe80::1", ""), ("fd00::1", ""))))


class Candidates(unittest.TestCase):
    def test_link_local_derives_global(self):
        got = g.candidate_addresses([(LL, "REACHABLE")], PREFIX)
        self.assertEqual(got, {GUA})

    def test_bad_states_ignored(self):
        self.assertEqual(g.candidate_addresses(
            [(LL, "FAILED"), (A("fe80::5"), "INCOMPLETE")], PREFIX), set())

    def test_direct_prefix_entry_kept(self):
        self.assertEqual(g.candidate_addresses([(GUA, "STALE")], PREFIX), {GUA})

    def test_zero_interface_id_skipped(self):
        self.assertEqual(g.candidate_addresses([(A("fe80::"), "STALE")], PREFIX), set())

    def test_foreign_global_ignored(self):
        self.assertEqual(g.candidate_addresses(
            [(A("2001:db8:ffff::1"), "STALE")], PREFIX), set())


class Selection(unittest.TestCase):
    def pick(self, cands, **kw):
        base = dict(local=set(), on_uplink=set(), known=set(), limit=8)
        base.update(kw)
        return [str(a) for a in g.select_addresses(cands, **base)]

    def test_never_proxies_own_address(self):
        self.assertEqual(self.pick({GUA}, local={str(GUA)}), [])

    def test_never_proxies_address_answered_on_uplink(self):
        self.assertEqual(self.pick({GUA}, on_uplink={str(GUA)}), [])

    def test_never_overrides_foreign_route(self):
        foreign = [ipaddress.IPv6Network("2001:db8:1234:5678:200::/72")]
        self.assertEqual(self.pick({GUA}, foreign=foreign), [])

    def test_limit_prefers_known(self):
        cands = {A(f"2001:db8:1234:5678::{i}") for i in range(1, 6)}
        got = self.pick(cands, known={"2001:db8:1234:5678::5"}, limit=2)
        self.assertEqual(len(got), 2)
        self.assertIn("2001:db8:1234:5678::5", got)


class Planning(unittest.TestCase):
    def test_new_address(self):
        p = g.plan({"a": "usb0"}, {}, set(), set())
        self.assertEqual(p.route_set, {"a": "usb0"})
        self.assertEqual(p.proxy_add, {"a"})
        self.assertFalse(p.route_del or p.proxy_del)

    def test_steady_state_is_empty(self):
        p = g.plan({"a": "usb0"}, {"a": "usb0"}, {"a"}, {"a"})
        self.assertTrue(p.empty())

    def test_moved_interface_replaces_route(self):
        p = g.plan({"a": "usb1"}, {"a": "usb0"}, {"a"}, {"a"})
        self.assertEqual(p.route_set, {"a": "usb1"})

    def test_departed_address_removed(self):
        p = g.plan({}, {"a": "usb0"}, {"a"}, {"a"})
        self.assertEqual(p.route_del, {"a": "usb0"})
        self.assertEqual(p.proxy_del, {"a"})

    def test_foreign_proxy_entry_left_alone(self):
        p = g.plan({}, {}, {"foreign"}, set())
        self.assertTrue(p.empty())


class Events(unittest.TestCase):
    def test_uplink_chatter_ignored(self):
        self.assertFalse(g.relevant_events(
            b"fe80::1 dev eth0 lladdr 00:11:22:33:44:55 REACHABLE\n", {"usb0"}))

    def test_unwatched_interface_ignored(self):
        self.assertFalse(g.relevant_events(
            b"fe80::1 dev docker0 lladdr 00:11:22:33:44:55 REACHABLE\n", {"usb0"}))

    def test_downstream_event_relevant(self):
        self.assertTrue(g.relevant_events(
            b"Deleted fe80::2 dev usb0 lladdr 00:11:22:33:44:55 STALE\n", {"usb0"}))

    def test_failed_lookup_ignored(self):
        self.assertFalse(g.relevant_events(b"fe80::2 dev usb0 FAILED\n", {"usb0"}))
        self.assertTrue(g.relevant_events(
            b"fe80::2 dev usb0 FAILED\n"
            b"fe80::3 dev usb0 lladdr 00:11:22:33:44:55 REACHABLE\n", {"usb0"}))

    def test_only_losing_our_own_route_is_relevant(self):
        route = b"2001:db8::1 dev usb0 proto 76 metric 1024 pref medium\n"
        for line, expected in (
                (b"Deleted " + route, True),
                (route, False),
                (b"Deleted " + route.replace(b"usb0", b"usb9"), False),
                (b"Deleted fe80::/64 dev usb0 proto kernel metric 256 pref medium\n",
                 False)):
            with self.subTest(line=line):
                self.assertEqual(g.relevant_events(line, {"usb0"}), expected)
                self.assertEqual(g.routes_removed(line, {"usb0"}), expected)

    def test_neighbor_event_is_not_a_lost_route(self):
        self.assertFalse(g.routes_removed(
            b"Deleted fe80::2 dev usb0 lladdr 00:11:22:33:44:55 STALE\n", {"usb0"}))


class Config(unittest.TestCase):
    def ns(self, **kw):
        base = dict(uplink=None, prefix=None, downstream=None, gadget_driver=None,
                    no_gadget_discovery=False, interval=None,
                    max_per_interface=None, advertise=False, dry_run=False)
        base.update(kw)
        return argparse.Namespace(**base)

    def test_uplink_defaults_to_auto(self):
        self.assertIsNone(g.build_config(self.ns(), {}).uplink)
        self.assertIsNone(g.build_config(self.ns(), {"uplink": "auto"}).uplink)
        self.assertIsNone(g.build_config(self.ns(uplink="auto"), {"uplink": "eth0"}).uplink)

    def test_cli_overrides_file(self):
        cfg = g.build_config(self.ns(uplink="eth1"), {"uplink": "eth0"})
        self.assertEqual(cfg.uplink, "eth1")

    def test_file_values(self):
        cfg = g.build_config(self.ns(), {
            "uplink": "eth0", "prefix": "2001:db8:1234:5678::/64",
            "downstream": "br0 usb0", "gadget_drivers": "none",
            "interval": "60", "max_per_interface": "3"})
        self.assertEqual(cfg.prefix, PREFIX)
        self.assertEqual(cfg.downstream, ("br0", "usb0"))
        self.assertEqual(cfg.gadget_drivers, ())
        self.assertEqual((cfg.interval, cfg.max_per_interface), (60.0, 3))

    def test_auto_prefix(self):
        self.assertIsNone(g.build_config(self.ns(uplink="eth0"), {}).prefix)

    def test_rejects_non_64_prefix(self):
        with self.assertRaises(ValueError):
            g.build_config(self.ns(uplink="eth0", prefix="2001:db8::/48"), {})

    def test_rejects_bad_interface_name(self):
        with self.assertRaises(ValueError):
            g.build_config(self.ns(uplink="eth0", downstream=["../x"]), {})

    def test_rejects_nothing_to_watch(self):
        with self.assertRaises(ValueError):
            g.build_config(self.ns(uplink="eth0", no_gadget_discovery=True), {})

    def test_rejects_tiny_interval(self):
        with self.assertRaises(ValueError):
            g.build_config(self.ns(uplink="eth0", interval=0.1), {})


class Sysctls(unittest.TestCase):
    def check(self, values):
        with tempfile.TemporaryDirectory() as root:
            for key, value in values.items():
                path = os.path.join(root, key)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w", encoding="ascii") as fh:
                    fh.write(value + "\n")
            with mock.patch.object(g, "PROC_SYS", root), \
                    mock.patch.object(g.log, "warning") as warn:
                g.check_sysctls("up0")
            return [c.args[0] for c in warn.call_args_list]

    def test_uplink_proxy_ndp_is_enough(self):
        self.assertEqual(self.check({
            "net/ipv6/conf/all/forwarding": "1",
            "net/ipv6/conf/all/proxy_ndp": "0",
            "net/ipv6/conf/up0/proxy_ndp": "1",
            "net/ipv6/conf/up0/accept_ra": "2"}), [])

    def test_warns_without_proxy_ndp(self):
        got = self.check({"net/ipv6/conf/all/forwarding": "1",
                          "net/ipv6/conf/all/proxy_ndp": "0",
                          "net/ipv6/conf/up0/proxy_ndp": "0"})
        self.assertEqual(len(got), 1)
        self.assertIn("proxy_ndp", got[0])


class FakeIp:
    """Just enough of `ip` and `ping` to drive Proxy.reconcile() in-process."""

    def __init__(self, uplink_addr="2001:db8:1234:5678::2"):
        self.uplink_addr = uplink_addr
        self.own_ll = "fe80::a"
        self.neigh = {"up0": [], "dn0": [], "a0": []}
        self.answering = {}
        self.routes = {}
        self.proxy = set()
        self.defaults = ["up0"]
        self.failing = set()
        self.calls = []

    def __call__(self, argv, timeout=10.0):
        cmd = tuple(argv)
        self.calls.append(cmd)
        if cmd in self.failing:
            return subprocess.CompletedProcess(argv, 1, "", "simulated failure")
        out = ""
        if cmd[0] == "ping":
            if cmd[-1] == "ff02::1":
                iface = cmd[cmd.index("-I") + 1]
                out = "".join(
                    f"64 bytes from {a}%{iface}: icmp_seq=1 ttl=64 time=1 ms\n"
                    for a in [self.own_ll, *self.answering.get(iface, [])])
        elif cmd[:5] == ("ip", "-6", "-o", "addr", "show"):
            out = (f"2: up0    inet6 {self.uplink_addr}/64 scope global\n"
                   f"3: dn0    inet6 {self.own_ll}/64 scope link\n")
        elif cmd == ("ip", "-6", "route", "show", "default"):
            out = "".join(f"default via fe80::1 dev {d} proto ra metric 1024\n"
                          for d in self.defaults)
        elif cmd[:6] == ("ip", "-6", "route", "show", "table", "main"):
            out = "".join(f"{a} dev {d} metric 1024\n" for a, d in self.routes.items())
        elif cmd[:5] == ("ip", "-6", "neigh", "show", "proxy"):
            out = "".join(f"{a} proxy\n" for a in self.proxy)
        elif cmd[:4] == ("ip", "-6", "neigh", "show"):
            out = "".join(f"{line}\n" for line in self.neigh[cmd[5]])
        elif cmd[:4] == ("ip", "-6", "route", "replace"):
            self.routes[cmd[4][:-4]] = cmd[6]
        elif cmd[:4] == ("ip", "-6", "route", "del"):
            self.routes.pop(cmd[4][:-4], None)
        elif cmd[:5] == ("ip", "-6", "neigh", "replace", "proxy"):
            self.proxy.add(cmd[5])
        elif cmd[:5] == ("ip", "-6", "neigh", "del", "proxy"):
            self.proxy.discard(cmd[5])
        else:
            raise AssertionError(f"unexpected command {argv}")
        return subprocess.CompletedProcess(argv, 0, out, "")


class Reconcile(unittest.TestCase):
    def setUp(self):
        self.ip = FakeIp()
        for patch in (mock.patch.object(g, "run", self.ip),
                      mock.patch.object(g, "link_present", lambda name: True),
                      mock.patch.object(g, "check_sysctls", lambda uplink: None)):
            patch.start()
            self.addCleanup(patch.stop)
        self.proxy = g.Proxy(g.Config(uplink="up0", downstream=("dn0",),
                                      gadget_drivers=()))

    def device_present(self):
        self.ip.neigh["dn0"] = [f"{LL} dev dn0 lladdr 00:00:5e:00:53:01 REACHABLE"]

    def test_device_proxied(self):
        self.device_present()
        self.proxy.reconcile()
        self.assertEqual(self.ip.routes, {str(GUA): "dn0"})
        self.assertEqual(self.ip.proxy, {str(GUA)})

    def test_device_found_by_its_ping_reply_alone(self):
        self.ip.answering["dn0"] = [LL]
        self.proxy.reconcile()
        self.assertEqual(self.ip.routes, {str(GUA): "dn0"})
        self.assertEqual(self.ip.proxy, {str(GUA)})

    def test_own_ping_reply_is_not_a_device(self):
        self.proxy.reconcile()
        self.assertEqual(self.ip.routes, {})
        self.assertEqual(self.ip.proxy, set())

    def test_remembered_address_dropped_when_lan_host_claims_it(self):
        self.device_present()
        self.proxy.reconcile()
        self.ip.neigh["up0"] = [f"{GUA} dev up0 lladdr 00:00:5e:00:53:99 REACHABLE"]
        self.proxy.reconcile()
        self.assertEqual(self.ip.routes, {})
        self.assertEqual(self.ip.proxy, set())

    def test_remembered_address_dropped_when_prefix_moves(self):
        self.device_present()
        self.proxy.reconcile()
        self.ip.neigh["dn0"] = []
        self.ip.uplink_addr = "2001:db8:aaaa:bbbb::2"
        self.proxy.reconcile()
        self.assertNotIn(str(GUA), self.ip.routes)
        self.assertNotIn(str(GUA), self.ip.proxy)

    def two_clients(self):
        """Both on one bridge, then only the second still answers."""
        self.now = 1000.0
        clock = mock.patch.object(g.time, "monotonic", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        other = "fe80::200:5eff:fe00:5302 dev dn0 lladdr 00:00:5e:00:53:02 REACHABLE"
        self.device_present()
        self.ip.neigh["dn0"].append(other)
        self.proxy.reconcile()
        self.assertEqual(len(self.ip.routes), 2)
        self.ip.neigh["dn0"] = [f"{LL} dev dn0 FAILED", other]

    def test_active_client_does_not_hide_a_quiet_one(self):
        self.two_clients()
        for _ in range(4):
            self.now += 30
            self.proxy.reconcile()
        self.assertEqual(self.ip.routes.get(str(GUA)), "dn0")
        self.assertIn(str(GUA), self.ip.proxy)

    def test_quiet_client_expires(self):
        self.two_clients()
        self.now += g.REMEMBER_FOR - 1
        self.proxy.reconcile()
        self.assertIn(str(GUA), self.ip.routes)
        self.now += 1
        self.proxy.reconcile()
        self.assertNotIn(str(GUA), self.ip.routes)
        self.assertNotIn(str(GUA), self.ip.proxy)
        self.assertEqual(len(self.ip.routes), 1)

    def test_quiet_client_does_not_use_up_the_limit(self):
        self.proxy.cfg.max_per_interface = 2
        self.two_clients()
        self.ip.neigh["dn0"].append(
            "fe80::200:5eff:fe00:5303 dev dn0 lladdr 00:00:5e:00:53:03 REACHABLE")
        with self.assertLogs(g.log, "WARNING"):
            self.proxy.reconcile()
        self.assertEqual(set(self.ip.routes), {
            "2001:db8:1234:5678:200:5eff:fe00:5302",
            "2001:db8:1234:5678:200:5eff:fe00:5303"})

    def test_device_that_moved_is_not_held_by_its_old_link(self):
        self.device_present()
        self.proxy.reconcile()
        self.proxy.cfg.downstream = ("a0", "dn0")
        self.ip.neigh["a0"], self.ip.neigh["dn0"] = [
            f"{LL} dev a0 lladdr 00:00:5e:00:53:01 REACHABLE"], []
        self.proxy.reconcile()
        self.assertEqual(self.ip.routes, {str(GUA): "a0"})
        self.assertEqual(self.proxy.last_known["dn0"], {})

    def test_failed_query_skips_the_pass(self):
        # fe80::2 derives to the gateway's own uplink address.
        self.ip.neigh["dn0"] = ["fe80::2 dev dn0 lladdr 00:00:5e:00:53:02 REACHABLE"]
        for cmd in (("ip", "-6", "-o", "addr", "show"),
                    ("ip", "-6", "neigh", "show", "dev", "up0")):
            self.ip.failing = {cmd}
            with self.assertLogs(g.log, "ERROR"):
                self.proxy.reconcile()
            self.assertEqual(self.ip.routes, {}, cmd)
            self.assertEqual(self.ip.proxy, set(), cmd)

    def test_second_link_cannot_take_over_an_address(self):
        self.device_present()
        self.proxy.reconcile()
        self.proxy.cfg.downstream = ("a0", "dn0")
        self.ip.neigh["a0"] = [f"{LL} dev a0 lladdr 00:00:5e:00:53:66 REACHABLE"]
        with self.assertLogs(g.log, "WARNING"):
            self.proxy.reconcile()
        self.assertEqual(self.ip.routes, {str(GUA): "dn0"})


class AutoUplink(Reconcile):
    """Reruns every Reconcile test with the uplink detected, not configured."""

    def setUp(self):
        super().setUp()
        self.proxy = g.Proxy(g.Config(downstream=("dn0",), gadget_drivers=()))

    def test_picks_the_default_route_interface(self):
        self.device_present()
        self.proxy.reconcile()
        self.assertEqual(self.proxy.uplink, "up0")
        self.assertIn(("ip", "-6", "neigh", "replace", "proxy", str(GUA), "dev", "up0"),
                      self.ip.calls)

    def test_waits_without_a_default_route(self):
        self.device_present()
        self.ip.defaults = []
        with self.assertLogs(g.log, "WARNING") as logs:
            self.proxy.reconcile()
        self.assertIn("no IPv6 default route", logs.output[0])
        self.assertEqual((self.ip.routes, self.ip.proxy), ({}, set()))
        self.ip.defaults = ["up0"]
        self.proxy.reconcile()
        self.assertEqual(self.ip.proxy, {str(GUA)})

    def test_never_picks_a_downstream_link(self):
        self.ip.defaults = ["dn0"]
        with self.assertLogs(g.log, "WARNING"):
            self.proxy.reconcile()
        self.assertIsNone(self.proxy.uplink)

    def test_route_move_clears_the_old_uplink(self):
        self.device_present()
        self.proxy.reconcile()
        self.ip.defaults = ["a0"]
        self.proxy.reconcile()
        self.assertEqual(self.proxy.uplink, "a0")
        self.assertIn(("ip", "-6", "neigh", "del", "proxy", str(GUA), "dev", "up0"),
                      self.ip.calls)
        self.assertIn(("ip", "-6", "neigh", "replace", "proxy", str(GUA), "dev", "a0"),
                      self.ip.calls)


class MissingUplink(unittest.TestCase):
    def test_exits_naming_the_interfaces_that_exist(self):
        with tempfile.TemporaryDirectory() as sysfs:
            for name in ("lo", "end0", "wlan0"):
                os.mkdir(os.path.join(sysfs, name))
            with mock.patch.object(g, "SYSFS_NET", sysfs), \
                    mock.patch.object(g, "DEFAULT_CONFIG", os.path.join(sysfs, "none")), \
                    mock.patch.object(g, "setup_logging", lambda verbose: None), \
                    self.assertLogs(g.log, "ERROR") as logs:
                rc = g.main(["--uplink", "eth0", "--once"])
        self.assertEqual(rc, 2)
        self.assertIn("eth0 does not exist", logs.output[0])
        self.assertIn("end0, wlan0;", logs.output[0])


class Advertisement(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.sys = os.path.join(self.root, "sys")
        self.links = os.path.join(self.root, "links")
        self.run = os.path.join(self.root, "network")
        os.makedirs(self.links)
        for name, value in (("SYSFS_NET", self.sys), ("NETIF_LINKS", self.links),
                            ("NETWORKD_RUN", self.run)):
            patcher = mock.patch.object(g, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.proxy = g.Proxy(g.Config(uplink="eth0", downstream=("br0", "usb0"),
                                      gadget_drivers=(), advertise=True))
        self.reloads = 0
        self.reload_ok = True
        self.proxy._apply = self.fake_apply

    def fake_apply(self, argv):
        self.assertEqual(argv, ["networkctl", "reload"])
        self.reloads += 1
        return self.reload_ok

    def link(self, name, ifindex, network_file):
        os.makedirs(os.path.join(self.sys, name), exist_ok=True)
        with open(os.path.join(self.sys, name, "ifindex"), "w") as fh:
            fh.write(f"{ifindex}\n")
        with open(os.path.join(self.links, str(ifindex)), "w") as fh:
            fh.write("ADMIN_STATE=configured\n")
            if network_file:
                fh.write(f"NETWORK_FILE={network_file}\n")

    def dropin(self, base):
        return os.path.join(self.run, base + ".d", g.DROPIN_NAME)

    def read(self, base):
        with open(self.dropin(base)) as fh:
            return fh.read()

    def test_writes_dropin_and_reloads(self):
        self.link("usb0", 7, "/etc/systemd/network/05-usb.network")
        self.proxy.sync_advertisement(PREFIX)
        self.assertEqual(self.read("05-usb.network"), g.advert_dropin(PREFIX))
        self.assertIn("Prefix=2001:db8:1234:5678::/64\n", self.read("05-usb.network"))
        self.assertIn("OnLink=no\n", self.read("05-usb.network"))
        self.assertEqual(self.reloads, 1)

    def test_dropin_is_readable_by_networkd_under_the_units_umask(self):
        # networkd runs unprivileged; the unit sets UMask=0077.
        self.link("usb0", 7, "/etc/systemd/network/05-usb.network")
        old = os.umask(0o077)
        self.addCleanup(os.umask, old)
        self.proxy.sync_advertisement(PREFIX)
        path = self.dropin("05-usb.network")
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o644)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode), 0o755)

    def test_unchanged_prefix_does_not_reload(self):
        self.link("usb0", 7, "/etc/systemd/network/05-usb.network")
        self.proxy.sync_advertisement(PREFIX)
        self.proxy.sync_advertisement(PREFIX)
        self.assertEqual(self.reloads, 1)

    def test_bridge_without_members_is_included(self):
        self.link("br0", 4, "/etc/systemd/network/25-br.network")
        os.makedirs(os.path.join(self.sys, "br0", "bridge"))
        os.makedirs(os.path.join(self.sys, "br0", "brif"))
        self.proxy.sync_advertisement(PREFIX)
        self.assertTrue(os.path.exists(self.dropin("25-br.network")))

    def test_prefix_change_rewrites_unplugged_links_too(self):
        self.link("usb0", 7, "/etc/systemd/network/05-usb.network")
        self.proxy.sync_advertisement(PREFIX)
        shutil.rmtree(os.path.join(self.sys, "usb0"))
        other = ipaddress.IPv6Network("2001:db8:aaaa:bbbb::/64")
        self.proxy.sync_advertisement(other)
        self.assertEqual(self.read("05-usb.network"), g.advert_dropin(other))
        self.assertEqual(self.reloads, 2)

    def test_link_not_matched_yet_is_skipped(self):
        self.link("usb0", 7, None)
        self.proxy.sync_advertisement(PREFIX)
        self.assertEqual(self.reloads, 0)

    def test_odd_network_file_name_is_refused(self):
        self.assertIsNone(g.dropin_path("/etc/systemd/network/x y.network"))
        self.assertIsNone(g.dropin_path("/etc/systemd/network/x.conf"))

    def test_failed_reload_is_retried(self):
        self.link("usb0", 7, "/etc/systemd/network/05-usb.network")
        self.reload_ok = False
        self.proxy.sync_advertisement(PREFIX)
        self.reload_ok = True
        self.proxy.sync_advertisement(PREFIX)
        self.proxy.sync_advertisement(PREFIX)
        self.assertEqual(self.reloads, 2)

    def test_dry_run_writes_nothing(self):
        self.proxy.cfg.dry_run = True
        self.link("usb0", 7, "/etc/systemd/network/05-usb.network")
        self.proxy.sync_advertisement(PREFIX)
        self.assertFalse(os.path.exists(self.dropin("05-usb.network")))
        self.assertEqual(self.reloads, 0)

    def test_remove_cleans_up_and_reloads(self):
        self.link("usb0", 7, "/etc/systemd/network/05-usb.network")
        self.proxy.sync_advertisement(PREFIX)
        self.proxy.remove_advertisement()
        self.assertFalse(os.path.exists(os.path.dirname(self.dropin("05-usb.network"))))
        self.assertEqual(self.reloads, 2)
        self.proxy.remove_advertisement()
        self.assertEqual(self.reloads, 2)

    def test_parse_network_file(self):
        self.assertEqual(g.parse_network_file("A=1\nNETWORK_FILE=/x/y.network\n"), "/x/y.network")
        self.assertIsNone(g.parse_network_file("A=1\n"))

    def test_parse_bool(self):
        self.assertTrue(g.parse_bool("Yes"))
        self.assertFalse(g.parse_bool("off"))
        with self.assertRaises(ValueError):
            g.parse_bool("maybe")


if __name__ == "__main__":
    unittest.main()

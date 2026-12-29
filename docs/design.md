# Design

## The problem

A gateway has a wired uplink in a globally routed IPv6 /64 and one or more
downstream links to small devices: a USB network gadget, a Bluetooth PAN
bridge, a point-to-point tunnel. Each downstream link is private, not a
segment of the LAN.

The devices should be reachable from the rest of the LAN at a real IPv6
address. The obvious options do not fit:

- **NAT** works outbound, but nothing on the LAN can reach the device
  without per-service port forwarding.
- **Bridging the link onto the LAN** is not possible: it is a private link to
  one device, not something the uplink's switch can extend into.
- **Routing a delegated sub-prefix** per link needs DHCPv6-PD or a /56 to
  hand out, which many networks do not offer, and the uplink router must be
  taught the route.

## The approach

1. **Advertise the uplink's /64 downstream, off-link.** The gateway sends
   router advertisements on each downstream link with a prefix option for the
   same /64 the uplink is in, with the on-link flag clear and the autonomous
   (address-configuration) flag set. The device SLAACs a global address in
   that prefix but does not assume the rest of the /64 is on its link, so
   everything else still goes through the gateway as its default router. The gateway itself holds no address in that prefix on
   the downstream link, so it does not grow a bogus on-link route for the whole
   /64.

2. **Install a host route and an NDP proxy entry per device.** For every
   device address it finds, this daemon adds a `/128` route towards the
   downstream interface and an `ip -6 neigh add proxy` entry on the uplink.
   Other LAN hosts then resolve the device's address to the gateway's MAC and
   the gateway forwards to the device.

3. **Find the address without waiting for it to show up.** The gateway
   routes the device off-link, so it never performs neighbor discovery for the
   device's global address: that address does not appear in the neighbor
   table. The device's link-local address does appear (it is needed to reach
   the default router). With EUI-64 SLAAC the two share one interface
   identifier, so the global address is derived from the link-local one.

## Keeping it working

- **Idle links.** The kernel can garbage-collect the neighbor entry for a
  quiet link entirely, which would drop the proxy even though the device's
  address is still valid. Each pass pings the link-local address of every
  proxied device, and the daemon remembers each address for 30 minutes after it
  last saw it, or until the link goes away. That also carries a device through
  a reboot. Remembered addresses are checked again on every pass and dropped
  if they leave the prefix or another host claims them, and they give way to
  devices that are answering: on another link (the device moved) or when the
  link is at its address cap.
- **Reconnects.** A fresh interface starts with an empty neighbor table and
  nothing guarantees the device speaks first, so each pass also pings
  `ff02::1` on every downstream link and takes the devices from the replies as
  well as from the neighbor table. The table alone is not enough: a device that
  already has the gateway's link-layer address, for example from its router
  advertisement, answers without soliciting it and leaves no entry behind.
- **Lost routes.** systemd-networkd drops routes it does not know when it
  reconfigures a link. The daemon watches for the removal of its own routes and
  puts them back at once instead of at the next interval.
- **Event storms.** The daemon's own pings cause neighbor events. Events on
  the uplink and on interfaces that are not downstream links are ignored, as
  are failed lookups, which are the outcome of pinging a silent device,
  and reconciles are at least two seconds apart, so it does not feed itself.
- **Bridges.** A bridge outlives its clients, so a bridge only counts as
  present while it has member ports. A client that leaves while others stay
  attached keeps its route until its address expires.

## Scope of changes

The daemon only manages routes tagged `proto 76` and proxy entries inside the
configured prefix (or ones it added), and removes them on SIGTERM. What it
refuses to proxy, and why, is in [SECURITY.md](../SECURITY.md).

## Limitations

- **EUI-64 only.** Devices that use RFC 7217 stable-privacy or random
  interface identifiers for their global address end up with an identifier
  that differs from their link-local one, so the derived address is wrong and
  the device is not proxied. Configure the device so both addresses use the
  same identifier, or give it a static address inside the prefix, which is
  picked up directly once it appears in the gateway's neighbor table (after
  the device has sent from it). The keep-alive ping goes to the link-local
  address derived from the proxied one, which does not exist for such a
  device, so the entry can lapse while the device is idle. On a device running
  systemd-networkd, `IPv6LinkLocalAddressGenerationMode=` in `[Network]` sets
  how the link-local address is built and `Token=` in `[IPv6AcceptRA]` sets
  the identifier used for SLAAC addresses (see `systemd.network(5)`).
- **Advertisement needs systemd-networkd to be automatic.** With
  `advertise = yes` the daemon keeps the advertisement on the current prefix
  through networkd drop-ins, which generators of the main `.network` file
  cannot overwrite. Without it, or with another router-advertisement daemon,
  the prefix must be kept up to date by whatever manages that configuration,
  and the daemon only logs an error when a configured prefix no longer matches
  the uplink. Either way, networkd sends no zero-lifetime withdrawal for an old
  prefix, so devices keep such an address until it expires.
- **IPv6 only, one /64.** There is no IPv4 handling and no prefix delegation.
- **Trusted downstream links.** See the threat model in
  [SECURITY.md](../SECURITY.md).

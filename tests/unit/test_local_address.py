"""Unit tests for picking the address that goes into the link and QR code."""

from __future__ import annotations

from omnistream.config import _mac_lan_address

LOOPBACK = """\
lo0: flags=8049<UP,LOOPBACK,RUNNING,MULTICAST> mtu 16384
	inet 127.0.0.1 netmask 0xff000000
"""
WIFI = """\
en0: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
	ether 00:00:5e:00:53:01
	inet6 fe80::1c2b:3a4d:5e6f:7081%en0 prefixlen 64 secured scopeid 0xb
	inet 192.168.1.42 netmask 0xffffff00 broadcast 192.168.1.255
	status: active
"""
UNPLUGGED = """\
en5: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
	inet 10.9.9.9 netmask 0xffffff00 broadcast 10.9.9.255
	status: inactive
"""
VIRTUAL_MACHINES = """\
bridge100: flags=8a63<UP,BROADCAST,SMART,RUNNING,ALLMULTI,SIMPLEX,MULTICAST> mtu 1500
	inet 192.168.139.3 netmask 0xfffffe00 broadcast 192.168.139.255
	status: active
"""
VPN = """\
utun4: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 1380
	inet 10.8.0.2 --> 10.8.0.1 netmask 0xffffffff
"""
IPV6_HOTSPOT = """\
en0: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
	inet6 fe80::1c2b:3a4d:5e6f:7081%en0 prefixlen 64 secured scopeid 0xb
	inet6 2001:db8::7777 prefixlen 64 autoconf temporary
	inet6 2001:db8::5 prefixlen 64 autoconf secured
	inet 192.0.0.2 netmask 0xffffffff broadcast 192.0.0.2
	inet6 2001:db8::c1a7 prefixlen 64 clat46
	status: active
"""


def test_wifi() -> None:
    assert _mac_lan_address(LOOPBACK + WIFI, "192.168.1.42") == "192.168.1.42"


def test_virtual_machines_and_vpns_are_not_the_network() -> None:
    """Phones can't reach these, even when this Mac sends its own traffic that way."""
    everything = LOOPBACK + VPN + VIRTUAL_MACHINES + UNPLUGGED + WIFI
    for routed in ("192.168.139.3", "10.8.0.2", ""):
        assert _mac_lan_address(everything, routed) == "192.168.1.42"


def test_ethernet_and_wifi() -> None:
    ethernet = WIFI.replace("en0", "en7").replace("192.168.1.42", "10.0.0.5")
    assert _mac_lan_address(WIFI + ethernet, "10.0.0.5") == "10.0.0.5"


def test_hotspot_without_ipv4() -> None:
    """192.0.0.2 only works on the Mac itself, and temporary addresses expire."""
    assert _mac_lan_address(LOOPBACK + IPV6_HOTSPOT, "") == "2001:db8::5"


def test_no_network() -> None:
    assert _mac_lan_address(LOOPBACK + UNPLUGGED + VIRTUAL_MACHINES, "") == ""

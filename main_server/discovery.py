"""
Finds the Raspberry Pis on the network by MAC address.

Pis get their IP addresses from DHCP, so the IPs are not known in advance and
can change. Each Pi reports its MAC address at /api/status. To find the Pis,
this asks every address on the networks this computer is connected to.
"""

import ipaddress
import socket
from concurrent.futures import ThreadPoolExecutor

import psutil
import requests

# Virtual interfaces created by Docker. The Pis are never on these.
VIRTUAL_INTERFACES = ('docker', 'br-', 'veth')

# Largest network to search in full (/20 = 4094 addresses). On a larger one,
# only the /20 block around this computer's own address is searched.
MAX_PREFIX = 20

SEARCH_THREADS = 64
CONNECT_TIMEOUT = 0.5  # seconds
STATUS_TIMEOUT = 5     # seconds


def get_local_networks():
    """Get the IPv4 networks this computer is directly connected to"""
    stats = psutil.net_if_stats()
    networks = set()
    for interface, addresses in psutil.net_if_addrs().items():
        if interface.startswith(VIRTUAL_INTERFACES) or (interface in stats and not stats[interface].isup):
            continue
        for address in addresses:
            if address.family != socket.AF_INET or not address.netmask:
                continue
            network = ipaddress.ip_interface(f'{address.address}/{address.netmask}').network
            if network.is_loopback or network.is_link_local:
                continue
            if network.prefixlen < MAX_PREFIX:
                network = ipaddress.ip_interface(f'{address.address}/{MAX_PREFIX}').network
            networks.add(network)
    return networks


def get_mac_at(ip, port):
    """Get the MAC address reported by the Pi server at this address, or None if there isn't one"""
    try:
        socket.create_connection((ip, port), timeout=CONNECT_TIMEOUT).close()
        response = requests.get(f'http://{ip}:{port}/api/status', timeout=STATUS_TIMEOUT)
        return response.json()['mac_address'].lower()
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None  # nothing there, or not one of our Pis


def find_pis(wanted):
    """
    Search the local networks for Pis.

    Args:
        wanted: {pi_id: (mac_address, port)}

    Returns:
        dict: {pi_id: ip_address} for each Pi that was found
    """
    networks = get_local_networks()
    print(f"Searching for {', '.join(sorted(wanted))} on: {', '.join(sorted(map(str, networks))) or 'no networks'}")

    ports = {port for _, port in wanted.values()}
    targets = [(str(ip), port) for ip in {host for net in networks for host in net.hosts()} for port in ports]
    with ThreadPoolExecutor(SEARCH_THREADS) as pool:
        macs = pool.map(lambda target: get_mac_at(*target), targets)
        seen = {(mac, port): ip for (ip, port), mac in zip(targets, macs) if mac}

    found = {pi_id: seen[key] for pi_id, key in wanted.items() if key in seen}
    for pi_id in wanted:
        print(f"  {pi_id}: {'found at ' + found[pi_id] if pi_id in found else 'not found'}")
    return found

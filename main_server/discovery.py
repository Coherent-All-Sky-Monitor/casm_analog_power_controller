"""
Finds the Raspberry Pis on the network by MAC address.

Pis get their IP addresses from DHCP, so the IPs are not known in advance and
can change. Each Pi reports its MAC address at /api/status. To find the Pis,
this asks every address on search_network from main_config.yaml, or, if that is
blank, on every network this computer is connected to.
"""

import ipaddress
import socket
from concurrent.futures import ThreadPoolExecutor

import psutil
import requests

# Virtual interfaces created by Docker. The Pis are never on these.
VIRTUAL_INTERFACES = ('docker', 'br-', 'veth')

# Largest network to search (/20 = 4094 addresses). If search_network is blank and
# this computer is on a larger network, only the /20 block around its own address
# is searched.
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


def parse_search_network(value):
    """
    Read the search_network setting from main_config.yaml.

    Returns:
        The network to search, or None if the setting is blank
    """
    if not value:
        return None
    try:
        if '/' not in str(value):
            raise ValueError('the network size is missing, such as /24')
        network = ipaddress.IPv4Network(str(value).strip(), strict=False)
        if network.prefixlen < MAX_PREFIX:
            raise ValueError(f'the network is too large, use /{MAX_PREFIX} or smaller')
    except ValueError as e:
        raise ValueError(
            f"\nERROR: Invalid search_network in main_config.yaml: {value}\n"
            f"Reason: {e}\n"
            f'Use a network such as "192.168.1.0/24", or leave it blank to search every network'
        ) from None
    return network


def get_mac_at(ip, port):
    """Get the MAC address reported by the Pi server at this address, or None if there isn't one"""
    try:
        socket.create_connection((ip, port), timeout=CONNECT_TIMEOUT).close()
        response = requests.get(f'http://{ip}:{port}/api/status', timeout=STATUS_TIMEOUT)
        return response.json()['mac_address'].lower()
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None  # nothing there, or not one of our Pis


def find_pis(wanted, search_network=None):
    """
    Search the network for Pis.

    Args:
        wanted: {pi_id: (mac_address, port)}
        search_network: The only network to search, or None for every local network

    Returns:
        dict: {pi_id: ip_address} for each Pi that was found
    """
    networks = {search_network} if search_network else get_local_networks()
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

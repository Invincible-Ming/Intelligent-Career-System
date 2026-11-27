"""Install a deny-by-default firewall, then permanently drop privileges."""
import ipaddress
import os
import socket
import subprocess
import sys

from policy import public_address
from search_config import provider_host


def ipv4_addresses(host):
    return sorted({item[4][0] for item in socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)})


def firewall(destinations):
    # No runtime DNS. Both TLS and libpq connect to the already-resolved IPs.
    for binary in ("iptables", "ip6tables"):
        subprocess.run([binary, "-F", "OUTPUT"], check=True)
        subprocess.run([binary, "-P", "OUTPUT", "DROP"], check=True)
    for address, port in destinations:
        ipaddress.IPv4Address(address)
        subprocess.run(["iptables", "-A", "OUTPUT", "-p", "tcp", "-d", address,
                        "--dport", str(port), "-m", "conntrack", "--ctstate", "NEW,ESTABLISHED", "-j", "ACCEPT"],
                       check=True)


mode = sys.argv[1]
if mode != "broker":
    raise SystemExit("Unsupported firewall mode")

addresses = ipv4_addresses(provider_host())
if not addresses or not all(public_address(a) for a in addresses):
    raise SystemExit("Search DNS must resolve exclusively to public IPv4 addresses")
firewall([(address, 443) for address in addresses])
os.environ["MCP_SEARCH_ADDRESSES"] = ",".join(addresses)
os.chown("/run/search", 10001, 10001)
program = "broker.py"

# No MCP/network-serving process ever runs as root or keeps NET_ADMIN.
os.execvp("setpriv", ["setpriv", "--reuid=10001", "--regid=10001", "--clear-groups",
                      "--bounding-set=-all", "--inh-caps=-all", "--ambient-caps=-all",
                      "--no-new-privs", "python", "-u", "/app/" + program, mode])

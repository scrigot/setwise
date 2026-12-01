"""Show which ports on this laptop a tailnet source can reach, from the packet
filter Tailscale actually pushed here (all matching rules combined).

    python scripts/check-tailnet-access.py                  # every peer
    python scripts/check-tailnet-access.py --tag tag:grokbot --expect 8443

With --expect, exits non-zero unless each matching peer reaches exactly those
TCP ports. Reads `tailscale debug netmap` and `tailscale status --json`; prints
only IPs, names, tags and ports.
"""
import argparse
import ipaddress
import json
import subprocess
import sys

TCP = 6


def tailscale_json(*args):
    return json.loads(subprocess.run(["tailscale", *args], check=True, capture_output=True, text=True).stdout)


def in_src(ip, entry):
    if entry == "*":
        return True
    if "-" in entry:
        first, last = (ipaddress.ip_address(x) for x in entry.split("-"))
        return first.version == ip.version and first <= ip <= last
    return ip in ipaddress.ip_network(entry, strict=False)


def reachable_tcp_ports(rules, src, self_ips):
    """Union of TCP port ranges on this node that any rule grants to src."""
    ranges = []
    for rule in rules:
        if "DstPorts" not in rule or not any(in_src(src, s) for s in rule.get("SrcIPs", [])):
            continue
        protos = rule.get("IPProto") or [TCP]  # Tailscale's default set includes TCP
        if TCP not in protos:
            continue
        for dst in rule["DstPorts"]:
            if dst["IP"] == "*" or any(ip in ipaddress.ip_network(dst["IP"], strict=False) for ip in self_ips):
                ranges.append((dst["Ports"]["First"], dst["Ports"]["Last"]))
    return sorted(set(ranges))


def describe(ranges):
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in ranges) or "nothing"


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--tag", help="Only peers with this tag, e.g. tag:grokbot")
    parser.add_argument("--expect", type=int, nargs="*", help="Exact TCP ports each matching peer may reach")
    args = parser.parse_args()

    rules = tailscale_json("debug", "netmap").get("PacketFilterRules") or []
    status = tailscale_json("status", "--json")
    self_ips = [ipaddress.ip_address(x) for x in status["Self"]["TailscaleIPs"]]
    peers = [p for p in status.get("Peer", {}).values() if "tag:ingress" not in (p.get("Tags") or [])]
    if args.tag:
        peers = [p for p in peers if args.tag in (p.get("Tags") or [])]
        if not peers:
            sys.exit(f"No peer with {args.tag} is visible to this laptop yet.")

    failed = False
    for peer in peers:
        for addr in peer["TailscaleIPs"]:
            ranges = reachable_tcp_ports(rules, ipaddress.ip_address(addr), self_ips)
            tags = ",".join(peer.get("Tags") or []) or "untagged"
            print(f"{peer['HostName']} [{tags}] {addr} -> this laptop TCP: {describe(ranges)}")
            if args.expect is not None and ranges != sorted((p, p) for p in set(args.expect)):
                failed = True
    if failed:
        sys.exit(f"FAIL: expected exactly TCP {describe([(p, p) for p in sorted(set(args.expect))])}")


if __name__ == "__main__":
    main()

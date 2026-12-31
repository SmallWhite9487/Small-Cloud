import ipaddress
import re


_IP_LITERAL = re.compile(
    r"(?<!\w)(?:[0-9a-f]*:){2,}[0-9a-f:.]*(?:%[\w.-]+)?"
    r"|(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?!\w)", re.IGNORECASE
)
_LOCAL_NETWORKS = tuple(ipaddress.ip_network(cidr) for cidr in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7",
))
_URL_CREDENTIALS = re.compile(r"(https?://)[^/\s?#]*@", re.IGNORECASE)


def mask_ips(text):
    def replace(match):
        value = match.group().rstrip(".")
        try:
            ip = ipaddress.ip_address(value)
        except ValueError:
            # Keep non-address tokens such as timestamps unchanged.
            return match.group()
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if ip.is_loopback or ip.is_link_local or ip.is_unspecified or any(ip in net for net in _LOCAL_NETWORKS):
            return match.group()
        return "****" + match.group()[len(value):]

    return _IP_LITERAL.sub(replace, _URL_CREDENTIALS.sub(r"\1****@", text))

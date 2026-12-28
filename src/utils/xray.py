import base64
import json
import urllib.parse
from typing import List, Optional

from src.inbounds.schemas import InboundSecurity


def generate_vless_config(
    address: str,
    port: str,
    uuid: str,
    host: str,
    sni: str,
    fp: str,
    path: str,
    security: str,
    remark: str,
    sid: str,
    spx: str,
    pbk: str,
    flow: str,
    network_type: str = "ws",
    alpns: List[str] = None,
):
    prefix_txt = "%s@%s:%s" % (uuid, address, port)
    prefix = "vless://" + prefix_txt
    postfix_list = [
        "path=%s" % urllib.parse.quote((path or "").encode("utf8")),
        "security=%s" % security,
        "encryption=%s" % "none",
        "fp=%s" % fp,
        "type=%s" % network_type,
    ]

    if sni:
        postfix_list.append("sni=%s" % sni)

    if host:
        postfix_list.append("host=%s" % host)
        postfix_list.append("headerType=%s" % "http")

    if flow:
        postfix_list.append("flow=%s" % flow)

    if security == InboundSecurity.reality.value:
        if sid:
            postfix_list.append("sid=%s" % sid)
        if pbk:
            postfix_list.append("pbk=%s" % pbk)
        if spx:
            postfix_list.append("spx=%s" % urllib.parse.quote(spx.encode("utf8")))
    # postfix_list.append('alpn=%s' % urllib.parse.quote(alpn.encode('utf8')))
    if alpns:
        alpns_str = ",".join(alpns) if alpns else None
        postfix_list.append("alpn=%s" % urllib.parse.quote(alpns_str.encode("utf8")))
    link = (
        prefix
        + "?"
        + "&".join(postfix_list)
        + "#"
        + urllib.parse.quote((remark or "").encode("utf8"))
    )
    return link


def generate_vmess_config(
    address: str,
    port: int,
    uuid: str,
    host: str = "",
    sni: str = "",
    fp: str = "",
    path: str = "",
    security: str = "none",
    remark: str = "",
    network_type: str = "ws",
    alpns: Optional[List[str]] = None,
) -> str:
    """Generate a standard V2RayN v2 vmess:// Base64 JSON configuration link."""
    net = (network_type or "tcp").lower()
    sec = (security or "none").lower()
    host_val = host or ""
    path_val = path or ""

    # Only TCP with a custom Host header uses HTTP header obfuscation;
    # ws / httpupgrade / grpc / splithttp / kcp keep header type "none".
    if net == "tcp" and host_val:
        header_type = "http"
        if not path_val:
            path_val = "/"
    else:
        header_type = "none"

    tls_val = "tls" if sec == InboundSecurity.tls.value else ""
    sni_val = sni if (tls_val and sni) else ""
    alpn_val = ",".join(alpns) if (tls_val and alpns) else ""
    fp_val = fp if (tls_val and fp and fp != "none") else ""

    vmess_payload = {
        "v": "2",
        "ps": remark or "",
        "add": address,
        "port": str(port),
        "id": uuid,
        "aid": "0",
        "scy": "auto",
        "net": net,
        "type": header_type,
        "host": host_val,
        "path": path_val,
        "tls": tls_val,
        "sni": sni_val,
        "alpn": alpn_val,
        "fp": fp_val,
    }
    raw_json = json.dumps(vmess_payload, ensure_ascii=False, separators=(",", ":"))
    b64 = base64.b64encode(raw_json.encode("utf-8")).decode("ascii")
    return "vmess://" + b64


def generate_trojan_config(
    address: str,
    port: int,
    password: str,
    host: str = "",
    sni: str = "",
    fp: str = "",
    path: str = "",
    security: str = "tls",
    remark: str = "",
    sid: str = "",
    spx: str = "",
    pbk: str = "",
    network_type: str = "ws",
    alpns: Optional[List[str]] = None,
) -> str:
    """Generate a standard trojan:// configuration link."""
    prefix = f"trojan://{urllib.parse.quote(password)}@{address}:{port}"
    postfix_list = [
        "security=%s" % (security or "tls"),
        "type=%s" % (network_type or "tcp"),
    ]
    if path:
        postfix_list.append("path=%s" % urllib.parse.quote(path.encode("utf8")))
    if host:
        postfix_list.append("host=%s" % host)
        if (network_type or "").lower() == "tcp":
            postfix_list.append("headerType=http")
    if sni:
        postfix_list.append("sni=%s" % sni)
    if fp and fp != "none":
        postfix_list.append("fp=%s" % fp)
    if security == InboundSecurity.reality.value:
        if sid:
            postfix_list.append("sid=%s" % sid)
        if pbk:
            postfix_list.append("pbk=%s" % pbk)
        if spx:
            postfix_list.append("spx=%s" % urllib.parse.quote(spx.encode("utf8")))
    if alpns:
        alpns_str = ",".join(alpns)
        postfix_list.append("alpn=%s" % urllib.parse.quote(alpns_str.encode("utf8")))
    return (
        prefix
        + "?"
        + "&".join(postfix_list)
        + "#"
        + urllib.parse.quote((remark or "").encode("utf8"))
    )

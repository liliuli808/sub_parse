"""Offline unit tests for subparse CLI (URI, GCP matcher, firewall, Clash validation)."""

import os
import sys
import unittest

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)

from cli.clash import validate_clash_yaml
from cli.gcp import (
    GCPInstance,
    RemoteProxyInfo,
    check_port_allowed,
    match_instances_to_nodes,
)
from cli.uri import (
    build_hysteria2_uri,
    mutate_node,
    parse_links,
    parse_node,
    pw_hash,
    redact_uri,
)


class TestURI(unittest.TestCase):
    def test_parse_ipv4_ipv6_port_range_and_chinese(self):
        raw = "\n".join(
            [
                "hysteria2://secret1@198.51.100.10:8443/?insecure=1&sni=bing.com#GCP-Hy2",
                "hysteria2://secret2@[2001:db8::10]:20000/?sni=www.bing.com&insecure=1#%E5%A5%94%E5%93%A5-v6",
                "hy2://secret3@hy.example.com:24500-24515?sni=example.com#端口跳跃",
            ]
        )
        nodes = parse_links(raw)
        self.assertEqual(len(nodes), 3)

        self.assertEqual(nodes[0].name, "GCP-Hy2")
        self.assertEqual(nodes[0].host, "198.51.100.10")
        self.assertEqual(nodes[0].port, 8443)
        self.assertEqual(nodes[0].password_hash, pw_hash("secret1"))

        self.assertEqual(nodes[1].name, "奔哥-v6")
        self.assertEqual(nodes[1].host, "2001:db8::10")
        self.assertEqual(nodes[1].port, 20000)

        self.assertEqual(nodes[2].protocol, "hysteria2")
        self.assertEqual(nodes[2].port, 24500)
        self.assertEqual(nodes[2].port_range, "24500-24515")

    def test_mutate_preserves_secret_and_ipv6_brackets(self):
        node = parse_node(
            "hysteria2://myPass!@198.51.100.10:8443/?insecure=1&sni=bing.com#GCP-Hy2"
        )
        assert node is not None
        updated = mutate_node(node, host="203.0.113.20")
        self.assertEqual(updated.host, "203.0.113.20")
        self.assertEqual(updated.port, 8443)
        self.assertEqual(updated.password_hash, node.password_hash)
        self.assertEqual(updated.get_param("sni"), "bing.com")
        self.assertEqual(updated.name, "GCP-Hy2")

        v6 = mutate_node(node, host="2001:db8::1")
        self.assertIn("[2001:db8::1]:8443", v6.raw)
        self.assertEqual(v6.host, "2001:db8::1")

    def test_redact_uri(self):
        u = build_hysteria2_uri("1.2.3.4", 8443, "super-secret-pw", "NodeA")
        red = redact_uri(u)
        self.assertNotIn("super-secret-pw", red)
        self.assertIn("hysteria2://***@1.2.3.4:8443", red)


class TestGCPMatchingAndFirewall(unittest.TestCase):
    def test_match_by_password_hash_after_ip_change(self):
        nodes = parse_links(
            "\n".join(
                [
                    "hysteria2://pw_hk@198.51.100.10:8443/?insecure=1&sni=bing.com#GCP-Hy2",
                    "hysteria2://pw_us@192.0.2.30:443/?insecure=1#HY2-GCP",
                ]
            )
        )
        inst_hk = GCPInstance(
            name="vm-hk",
            zone="asia-east2-c",
            region="asia-east2",
            status="RUNNING",
            external_ip="203.0.113.20",
            access_config_name="External NAT",
            network="default",
            tags=[],
            proxy=RemoteProxyInfo(
                protocol="hysteria2",
                port=8443,
                password="pw_hk",
                password_hash=pw_hash("pw_hk"),
                sni="www.bing.com",
            ),
        )
        inst_us = GCPInstance(
            name="vm-us",
            zone="us-central1-c",
            region="us-central1",
            status="RUNNING",
            external_ip="192.0.2.30",
            access_config_name="External NAT",
            network="default",
            tags=[],
            proxy=RemoteProxyInfo(
                protocol="hysteria2",
                port=443,
                password="pw_us",
                password_hash=pw_hash("pw_us"),
            ),
        )

        matches = match_instances_to_nodes([inst_hk, inst_us], nodes)
        self.assertEqual(len(matches), 2)
        self.assertEqual(matches[0].node.name, "GCP-Hy2")
        self.assertEqual(matches[0].match_by, "password_hash+port")
        self.assertTrue(matches[0].needs_update)
        self.assertEqual(matches[0].old_host, "198.51.100.10")
        self.assertEqual(matches[0].new_host, "203.0.113.20")

        self.assertEqual(matches[1].node.name, "HY2-GCP")
        self.assertFalse(matches[1].needs_update)

    def test_firewall_port_range_and_tags(self):
        rules = [
            {
                "name": "allow-hy2-udp-8443",
                "network": "https://.../networks/default",
                "direction": "INGRESS",
                "allowed": [{"IPProtocol": "udp", "ports": ["8443"]}],
            },
            {
                "name": "allow-tagged-range",
                "network": "default",
                "direction": "INGRESS",
                "targetTags": ["hy2-node"],
                "allowed": [{"IPProtocol": "udp", "ports": ["20000-30000"]}],
            },
        ]
        self.assertEqual(check_port_allowed(rules, port=8443, protocol="udp"), "allow-hy2-udp-8443")
        self.assertIsNone(check_port_allowed(rules, port=25000, protocol="udp", instance_tags=[]))
        self.assertEqual(
            check_port_allowed(rules, port=25000, protocol="udp", instance_tags=["hy2-node"]),
            "allow-tagged-range",
        )


class TestClashValidation(unittest.TestCase):
    def test_valid_yaml(self):
        sample = """
proxies:
  - { name: NodeA, type: hysteria2, server: 1.2.3.4, port: 8443, password: x }
proxy-groups:
  - { name: Main, type: select, proxies: [NodeA, DIRECT] }
rules:
  - IP-CIDR,127.0.0.0/8,DIRECT,no-resolve
  - IP-CIDR,10.0.0.0/8,DIRECT,no-resolve
  - IP-CIDR,172.16.0.0/12,DIRECT,no-resolve
  - IP-CIDR,192.168.0.0/16,DIRECT,no-resolve
  - DOMAIN-REGEX,^[^.]+$,DIRECT
  - MATCH,Main
"""
        res = validate_clash_yaml(sample)
        self.assertTrue(res["ok"], res["problems"])
        self.assertEqual(res["proxy_count"], 1)


if __name__ == "__main__":
    unittest.main()

"""DNS rebinding: outbound calls connect to the address that passed the checks, never to a second DNS answer.
No network: the resolver and httpcore's TCP connect are stubbed; the HTTP exchange runs through real httpx/httpcore."""
import ipaddress
import socket
import ssl

import httpcore._backends.sync as backend
import pytest

from linkiq.auth import Denied
from linkiq.systems import Http


class Stream:
    """A connected socket that records TLS and answers one HTTP/1.1 200."""

    def __init__(self, log):
        self.log, self.sent, self.answer = log, b"", b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        self.log["tls"] = (server_hostname, ssl_context.check_hostname, ssl_context.verify_mode)
        return self

    def write(self, buffer, timeout=None):
        self.sent += buffer
        self.log["sent"] = self.sent

    def read(self, max_bytes, timeout=None):
        out, self.answer = self.answer, b""
        return out

    def close(self):
        pass

    def get_extra_info(self, info):
        return None


@pytest.fixture
def net(monkeypatch):
    """`answers`: what each DNS lookup returns, in order (the last repeats). Connects resolve like the real backend."""
    log = {"lookups": 0, "connects": [], "hosts": [], "answers": []}

    def getaddrinfo(host, port, *a, **k):
        try:
            ip = ipaddress.ip_address(host)  # a literal resolves to itself, without a lookup
        except ValueError:
            ip = ipaddress.ip_address(log["answers"][min(log["lookups"], len(log["answers"]) - 1)])
            log["lookups"] += 1
        if ip.version == 6:
            return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", (str(ip), port, 0, 0))]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (str(ip), port))]

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        log["hosts"].append(host)
        log["connects"].append((getaddrinfo(host, port)[0][4][0], port))
        return Stream(log)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(backend.SyncBackend, "connect_tcp", connect_tcp)
    monkeypatch.delenv("LINKIQ_SYSTEMS_PRIVATE", raising=False)
    monkeypatch.delenv("LINKIQ_SYSTEMS_HTTP_HOSTS", raising=False)
    return log


def test_a_second_dns_answer_never_reaches_loopback(net):
    net["answers"] = ["93.184.216.34", "127.0.0.1"]  # public for the check, loopback for the connect
    with pytest.raises(Denied) as e:
        Http().request("GET", "https://rebind.example/x")
    assert e.value.code == "private_address" and net["connects"] == []


def test_a_second_dns_answer_never_reaches_metadata(net, monkeypatch):
    monkeypatch.setenv("LINKIQ_SYSTEMS_PRIVATE", "1")
    net["answers"] = ["93.184.216.34", "169.254.169.254"]
    with pytest.raises(Denied) as e:
        Http().request("GET", "https://rebind.example/x")
    assert e.value.code == "blocked_address" and net["connects"] == []


def test_the_vetted_ip_is_connected_with_the_hostname_for_host_and_tls(net):
    net["answers"] = ["93.184.216.34", "93.184.216.35"]
    reply = Http().request("GET", "https://acme.example/x")
    assert reply.status == 200 and reply.body == b"ok"
    assert net["connects"] == [("93.184.216.35", 443)]  # the address the transport itself resolved and vetted
    assert net["hosts"] == ["93.184.216.35"]  # an IP literal: the TCP connect never resolves the name again
    assert net["tls"] == ("acme.example", True, ssl.CERT_REQUIRED)  # SNI and certificate checks use the hostname
    assert b"\r\nHost: acme.example\r\n" in net["sent"]


def test_a_vetted_ipv6_address_works(net):
    net["answers"] = ["2606:4700:4700::1111"]
    assert Http().request("GET", "https://six.example:8443/x").status == 200
    assert net["connects"] == [("2606:4700:4700::1111", 8443)]
    assert net["tls"][0] == "six.example" and b"\r\nHost: six.example:8443\r\n" in net["sent"]


def test_private_addresses_only_with_the_switch(net, monkeypatch):
    net["answers"] = ["10.0.0.5"]
    with pytest.raises(Denied) as e:
        Http().request("GET", "https://intranet.example/x")
    assert e.value.code == "private_address" and net["connects"] == []
    monkeypatch.setenv("LINKIQ_SYSTEMS_PRIVATE", "1")
    assert Http().request("GET", "https://intranet.example/x").status == 200
    assert net["connects"] == [("10.0.0.5", 443)]


@pytest.mark.parametrize("ip", ["169.254.169.254", "100.100.100.200", "fd00:ec2::254", "::ffff:169.254.169.254"])
def test_metadata_addresses_are_always_blocked(net, monkeypatch, ip):
    monkeypatch.setenv("LINKIQ_SYSTEMS_PRIVATE", "1")
    net["answers"] = [ip]
    with pytest.raises(Denied) as e:
        Http().request("GET", "https://meta.example/x")
    assert e.value.code in ("blocked_address", "private_address") and net["connects"] == []

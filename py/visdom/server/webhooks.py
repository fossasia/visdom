#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Whether the server may post a webhook, and where.

A rule's url is shape-checked where the rule is built
(:func:`visdom.experiments.alerts.parse_webhook_url`). What is decided here is
the question that depends on the server rather than on the rule: may this
server make an outbound request at all, and is this host one the operator
named. Both are the operator's answers, so both come from flags, and both
default to no.

The reason that split exists is that the two questions have different
lifetimes. A rule outlives the process that stored it -- it is on the
experiment record, forked and reloaded with the environment -- while the flags
belong to the server that happens to be running. A rule written on a server
with webhooks on has to reload on a server with them off without becoming
unreadable, and it does: it reloads, and it is refused when it tries to go
out.
"""

import ipaddress
import json
import logging
from urllib.parse import urlsplit

from tornado.httpclient import AsyncHTTPClient, HTTPClientError, HTTPRequest

from visdom.utils.shared_utils import NanSafeEncoder

logger = logging.getLogger(__name__)

# Hostnames that name this machine without being an address.
LOCAL_NAMES = ("localhost", "localhost.localdomain", "ip6-localhost")

# Seconds a webhook post may take before it is given up on. A rule fires on
# the loop's clock, so a slow receiver must not hold anything open for it.
WEBHOOK_TIMEOUT = 10.0


def redact_url(url):
    """``url`` with only its scheme and host left, for logs and replies.

    A Slack or Discord webhook carries its secret in the path, so anything
    past the host is a credential: whoever reads it can post to that channel.
    The port stays because it says which receiver was meant, and nothing
    else does.
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except (TypeError, ValueError):
        return "<invalid url>"
    if not parts.scheme or not host:
        return "<invalid url>"
    if ":" in host:
        host = "[{0}]".format(host)
    if port is not None:
        host = "{0}:{1}".format(host, port)
    return "{0}://{1}".format(parts.scheme, host)


def _host_of(url):
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _is_slack(url):
    host = _host_of(url)
    return host == "hooks.slack.com" or host.endswith(".hooks.slack.com")


def _is_discord(url):
    host = _host_of(url)
    if host not in ("discord.com", "discordapp.com") and not host.endswith(
        (".discord.com", ".discordapp.com")
    ):
        return False
    return urlsplit(url).path.startswith("/api/webhooks/")


def webhook_body(url, payload):
    """The body to post to ``url`` for an alert described by ``payload``.

    Slack's incoming webhooks read the message from ``text`` and Discord's
    from ``content``; neither shows anything for the generic payload, so a
    rule pointed at either would post and produce no message at all. Those
    two get the one field they read. Every other receiver gets the generic
    payload unchanged, which carries the message as well as the numbers
    behind it.
    """
    message = payload.get("message") or ""
    if _is_slack(url):
        return {"text": message}
    if _is_discord(url):
        # Discord refuses content over 2000 characters.
        return {"content": message[:2000]}
    return payload


def _failure_reason(error):
    """What went wrong with a delivery, without anything that names the url.

    An exception's own text can quote the url it was raised for, so only its
    status or its type is kept.
    """
    if isinstance(error, HTTPClientError):
        return "HTTP {0}".format(error.code)
    return type(error).__name__


async def post_alert(url, payload):
    """POST ``payload`` to ``url`` as JSON; a failure is logged, never raised.

    The caller has already committed the observation that fired the rule, so
    a receiver that is down or refuses the post cannot fail the request that
    logged it. Redirects are not followed: a redirect would send the payload
    to a destination the policy never looked at.

    The log line names the receiver by scheme and host only, and the failure
    by its status or type: the rest of the url is the webhook's secret.
    """
    request = HTTPRequest(
        url,
        method="POST",
        body=json.dumps(webhook_body(url, payload), cls=NanSafeEncoder),
        headers={"Content-Type": "application/json"},
        request_timeout=WEBHOOK_TIMEOUT,
        follow_redirects=False,
    )
    try:
        await AsyncHTTPClient().fetch(request)
    except Exception as error:
        logger.warning(
            "could not deliver the webhook alert to %s: %s",
            redact_url(url),
            _failure_reason(error),
        )


def _is_local_address(host):
    """Whether ``host`` is a literal address that never leaves the network.

    Loopback, link-local, private and the rest of the ranges that are not a
    destination on the internet. Link-local is the one that matters most:
    ``169.254.169.254`` is the cloud metadata service, and a server that will
    POST wherever a rule says is a server that will read its own credentials
    out and hand them to whoever wrote the rule.

    The named predicates miss some of those ranges -- ``100.64.0.0/10``, the
    carrier-grade NAT space, is neither private nor global -- so anything the
    ``ipaddress`` module does not call globally reachable is refused too. An
    IPv4 address written as IPv6 (``::ffff:127.0.0.1``) is judged as the
    IPv4 address it carries.

    A *name* that resolves to one of these is not caught here, because the
    resolution would be a blocking call on the event loop and the answer can
    change between the check and the request anyway. So a name on the
    allowlist is posted to wherever it resolves, private or not, and
    ``-allow_local_webhooks`` does not change that: the allowlist is what
    actually bounds where this server posts, and this is the floor under it.
    """
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host.lower() in LOCAL_NAMES
    if address.version == 6 and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return (
        address.is_loopback
        or address.is_link_local
        or address.is_private
        or address.is_unspecified
        or address.is_reserved
        or address.is_multicast
        or not address.is_global
    )


def parse_hosts(value):
    """The allowlist as the ``-webhook_hosts`` flag spells it.

    A comma-separated list, because that is how every other list-shaped flag
    on this server is written. Entries are lowercased here so the comparison
    does not have to be, and an empty entry is dropped rather than becoming a
    host that matches nothing.
    """
    if not value:
        return ()
    if isinstance(value, str):
        candidates = value.split(",")
    else:
        candidates = list(value)
    return tuple(
        sorted({entry.strip().lower() for entry in candidates if entry.strip()})
    )


class WebhookPolicy:
    """The operator's answer to "may the server post this, and where".

    Three flags, and all three default to refusing:

    * ``enabled`` (``-allow_webhooks``) -- off, so upgrading adds no outbound
      traffic to a server that did not ask for any.
    * ``hosts`` (``-webhook_hosts``) -- an allowlist, and an empty one refuses
      every target rather than allowing all of them. The url is written by
      whoever can reach the endpoint while the *server* is what makes the
      request, so without an allowlist a rule is a request this server will
      make to anywhere its network can reach.
    * ``allow_local`` (``-allow_local_webhooks``) -- loopback, link-local and
      private targets are refused unless the operator opts in. Opting in does
      not skip the allowlist; it only stops the address range itself being the
      refusal, which is what lets an operator point a rule at a relay running
      beside the server. Only literal addresses and ``localhost`` names are
      judged this way: an allowlisted hostname is not resolved, so it is
      posted to wherever it points (see :func:`_is_local_address`).

    An entry matches a host exactly, case-insensitively. An entry written with
    a leading dot (``.example.com``) matches that domain and its subdomains,
    which is the one form that is worth having: a webhook provider hands out
    per-integration subdomains, and naming them one by one would mean
    restarting the server for every new rule.
    """

    def __init__(self, enabled=False, hosts=(), allow_local=False):
        self.enabled = bool(enabled)
        self.hosts = parse_hosts(hosts)
        self.allow_local = bool(allow_local)

    def __repr__(self):  # pragma: no cover - diagnostics only
        return "WebhookPolicy(enabled={0!r}, hosts={1!r}, allow_local={2!r})".format(
            self.enabled, self.hosts, self.allow_local
        )

    def allows(self, host):
        """Whether ``host`` is named by the allowlist."""
        host = (host or "").lower()
        if not host:
            return False
        for entry in self.hosts:
            if entry.startswith("."):
                if host == entry[1:] or host.endswith(entry):
                    return True
            elif host == entry:
                return True
        return False

    def refusal(self, url):
        """Why ``url`` may not be posted to, or ``None`` when it may.

        A sentence rather than a boolean, because every caller of this has to
        tell somebody why: the endpoint puts it in the body of a 403, and the
        dispatch puts it in a log line. Each one names the flag that would
        change the answer -- a refusal an operator cannot act on is a bug
        report they have to write instead.
        """
        if not self.enabled:
            return (
                "webhook alerts are disabled on this server; start it with "
                "-allow_webhooks to allow them"
            )
        try:
            host = urlsplit(url).hostname
        except ValueError:
            host = None
        if not host:
            return "{0!r} names no host to post to".format(url)
        if "%" in host:
            # An IPv6 zone id: "[::ffff:1.2.3.4%.allowed.com]" ends like an
            # allowed name but connects to the address in front of it.
            return "{0!r} is not a webhook host: it holds a '%'".format(host)
        if not self.allow_local and _is_local_address(host):
            return (
                "{0!r} is not a destination on the network; start the server "
                "with -allow_local_webhooks to post to one anyway".format(host)
            )
        if not self.allows(host):
            return (
                "{0!r} is not an allowed webhook host; name it in "
                "-webhook_hosts".format(host)
            )
        return None

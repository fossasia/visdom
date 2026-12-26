#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Whether the server may post a webhook, where, and the posting itself.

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

import asyncio
import ipaddress
import json
import logging
import socket
from urllib.parse import urlsplit

from tornado.httpclient import AsyncHTTPClient, HTTPClientError
from tornado.netutil import Resolver

from visdom.utils.shared_utils import NanSafeEncoder

logger = logging.getLogger(__name__)

# Hostnames that name this machine without being an address.
LOCAL_NAMES = ("localhost", "localhost.localdomain", "ip6-localhost")

# A webhook is a courtesy to a third party rather than part of the observation
# the caller asked to have recorded, so it is kept on a short leash.
CONNECT_TIMEOUT = 2
REQUEST_TIMEOUT = 5

# How long a shutdown waits for deliveries already in flight.
SHUTDOWN_DRAIN = 2

# The most deliveries that may be in flight at once. A receiver that hangs holds
# each one for up to REQUEST_TIMEOUT, so without a bound a flapping metric on a
# busy server could pile up sockets without limit.
MAX_PENDING = 100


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

    A *name* is not judged here: it is judged where it resolves, by
    :class:`_CheckedResolver`, which applies this same test to the addresses
    the connection would use. The allowlist is what actually bounds where this
    server posts; this is the floor under it.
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
      beside the server.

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


def payload(event, env_id, message):
    """The JSON body one firing is posted as.

    ``message`` is the sentence the toast would have carried, since a chat
    endpoint renders a body it does not understand as nothing at all; the rest
    is the firing taken apart for a receiver that is a program. The firing
    count and time are the event's own, not the rule's: the rule may have fired
    again while this body was waiting to be sent.
    """
    alert = event.alert
    return {
        "env": env_id,
        "metric": alert.key,
        "condition": alert.condition,
        "threshold": alert.threshold,
        "value": event.value,
        "step": event.step,
        "message": message,
        "fire_count": event.fire_count,
        "fired_at": event.fired_at,
    }


class DestinationRefused(Exception):
    """A name that resolved to an address this server does not post to."""


class _CheckedResolver(Resolver):
    """Resolves a webhook host, refusing the answers that are not allowed.

    The check sits where the connection is made, not beside the hostname
    check. The addresses this returns are the only ones the client connects
    to, so a name that resolves to an internal address is refused here
    whatever the name looks like, and a later answer cannot be swapped in
    between the check and the connection. Literal addresses go through the
    same resolution, so they are covered too.
    """

    def initialize(self, allow_local=False):
        self.allow_local = allow_local
        self._inner = Resolver()

    async def resolve(self, host, port, family=socket.AF_UNSPEC):
        answers = await self._inner.resolve(host, port, family)
        if not self.allow_local:
            for _family, sockaddr in answers:
                if _is_local_address(sockaddr[0]):
                    raise DestinationRefused(
                        "resolved to an address that is not on the network"
                    )
        return answers


def _new_client(allow_local):
    """A client whose connections are checked as the policy says."""
    return AsyncHTTPClient(
        force_instance=True, resolver=_CheckedResolver(allow_local=allow_local)
    )


def _unreachable(error):
    """Why a request got no answer, as a sentence that names no url.

    The exception's own text is left out: a client's message can carry the url
    it was given, and for a chat endpoint that url is the secret.
    """
    if isinstance(error, DestinationRefused):
        return "was refused: {0}".format(error)
    if error is None:
        return "could not be reached"
    return "could not be reached ({0})".format(_failure_reason(error))


async def post(url, body, client=None, allow_local=False):
    """POST one webhook. Answers with what went wrong, never by raising.

    Nothing from the rule reaches the request except its url: the method, the
    headers and the body are the server's own, redirects are not followed so an
    allowlisted host cannot bounce the request elsewhere, and the timeouts are
    short because nobody is waiting on the answer. ``allow_local`` is the
    policy's answer, and it decides which resolved addresses the connection may
    use when this function makes its own client.

    The reason it returns names no part of the url and no raw exception text,
    since either can carry the secret a chat endpoint keeps in its path.
    """
    owned = client is None
    if owned:
        client = _new_client(allow_local)
    try:
        response = await client.fetch(
            url,
            method="POST",
            body=json.dumps(webhook_body(url, body), cls=NanSafeEncoder),
            headers={"Content-Type": "application/json"},
            follow_redirects=False,
            connect_timeout=CONNECT_TIMEOUT,
            request_timeout=REQUEST_TIMEOUT,
            raise_error=False,
        )
    except Exception as error:
        # ``raise_error=False`` covers a refused connection, not a url the
        # client cannot start on at all, nor a destination the resolver refused.
        return _unreachable(error)
    finally:
        if owned:
            client.close()

    code = getattr(response, "code", None)
    if code == 599:
        # Tornado's code for a request that got no answer at all.
        return _unreachable(getattr(response, "error", None))
    if 200 <= code < 300:
        return None
    if 300 <= code < 400:
        return "answered {0} with a redirect, which is not followed".format(code)
    return "answered {0}".format(code)


async def post_alert(url, body, client=None, allow_local=False):
    """One delivery attempt, with its failure ending in the log."""
    refusal = await post(url, body, client=client, allow_local=allow_local)
    if refusal is not None:
        logger.warning("the alert webhook to %s %s", redact_url(url), refusal)


def dispatch(policy, event, env_id, message, pending, client=None):
    """Send one fired rule to its webhook, without waiting for the answer.

    The observation is recorded either way, so an endpoint that is down is no
    reason to fail the training loop that logged a number: the task is started,
    registered in ``pending`` so nothing garbage-collects it mid-flight, and
    its failure ends in a log line. The policy is asked again here, and not
    only at set time, because a rule outlives the flags it was set under.
    """
    refusal = policy.refusal(event.alert.url)
    if refusal is not None:
        logger.warning(
            "not posting the alert for %r in %r: %s",
            event.alert.key,
            env_id,
            refusal,
        )
        return None

    if len(pending) >= MAX_PENDING:
        logger.warning(
            "skipping the alert webhook for %r in %r: %d already in flight",
            event.alert.key,
            env_id,
            len(pending),
        )
        return None

    body = payload(event, env_id, message)
    try:
        task = asyncio.ensure_future(
            post_alert(
                event.alert.url,
                body,
                client=client,
                allow_local=policy.allow_local,
            )
        )
    except RuntimeError:
        # No running loop to attach to, and still not a reason to fail the
        # thing that fired.
        logger.warning(
            "could not schedule the alert webhook for %r in %r", event.alert.key, env_id
        )
        return None
    pending.add(task)
    task.add_done_callback(pending.discard)
    return task


async def drain(pending, timeout=None):
    """Wait for the deliveries already in flight.

    For the two callers that have to: a test asserting on what arrived, and a
    shutdown that would rather let a POST finish than kill it in flight.
    """
    while pending:
        awaiting = list(pending)
        if timeout is None:
            await asyncio.gather(*awaiting, return_exceptions=True)
        else:
            await asyncio.wait(awaiting, timeout=timeout)
            return

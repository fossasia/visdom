import { POLLING_INTERVAL } from '../settings.js';

// Allow slow message batches while keeping the server's 15-second lease alive.
const QUERY_TIMEOUT = 60000;
const HEARTBEAT_INTERVAL = 5000;
const HEARTBEAT_TIMEOUT = 10000;
const MAX_HEARTBEATS_PENDING = 2;
const SETUP_TIMEOUT = 30000;
const SEND_TIMEOUT = 60000;

/**
 * Dispatch an array of raw server messages through a handler.
 *
 * Each message is wrapped in { data: msg } to match the WebSocket
 * MessageEvent interface, since handleMessage in ApiProvider.js
 * reads evt.data to parse incoming commands. This wrapper is
 * required because polling responses return raw JSON strings,
 * unlike WebSocket which provides MessageEvent objects natively.
 *
 * The handler parses evt.data itself, so we do not pre-parse here.
 * The server encodes non-finite numbers as null; forward messages unchanged
 * so quoted text and identifiers are preserved.
 * A try/catch guards the dispatch instead, so a single malformed
 * message is skipped with a warning rather than aborting the poll.
 */
function dispatchMessages(messages, handler) {
  if (!Array.isArray(messages)) {
    return;
  }
  messages.forEach((msg) => {
    if (msg == null) {
      return;
    }
    try {
      handler({ data: msg });
    } catch (e) {
      console.warn('Skipping invalid message:', e.message);
    }
  });
}

function postData(url = ``, data = {}, signal) {
  return fetch(url, {
    method: 'POST',
    mode: 'cors',
    cache: 'no-cache',
    credentials: 'same-origin',
    headers: {
      'Content-Type': 'application/json; charset=utf-8',
    },
    redirect: 'follow',
    referrer: 'no-referrer',
    body: JSON.stringify(data),
    signal,
  });
}

class Poller {
  /**
   * Wrapper around what would regularly be socket communications, but handled
   * through a POST-based polling loop
   */
  constructor(correctPathname, _handleMessage, onConnect, onDisconnect) {
    this.onConnect = onConnect;
    this.onDisconnect = onDisconnect;
    this.queryPending = false;
    this.batch = 1;
    this.queryTimeout = QUERY_TIMEOUT;
    this.queryAgain = false;
    this.heartbeatsPending = 0;
    this.closed = false;
    this.lastSend = Promise.resolve();
    this.requests = new Map();
    var url = window.location;
    this.target =
      url.protocol + '//' + url.host + correctPathname() + 'socket_wrap';
    this.onmessage = _handleMessage;
    this.request('setup', SETUP_TIMEOUT)
      .then((data) => {
        if (typeof data.sid !== 'string' || !data.sid) {
          throw new Error('Missing polling session id');
        }
        this.finishSetup(data.sid);
      })
      .catch(() => this.close());
  }

  finishSetup = (sid) => {
    if (this.closed) return;
    this.sid = sid;
    this.lastHeartbeat = performance.now();
    this.poller_id = window.setInterval(() => this.poll(), POLLING_INTERVAL);
    this.onConnect(true);
  };

  close = () => {
    if (this.closed) return;
    this.closed = true;
    window.clearInterval(this.poller_id);
    this.requests.forEach((timer, controller) => {
      window.clearTimeout(timer);
      controller.abort();
    });
    this.requests.clear();
    this.queryPending = false;
    this.queryAgain = false;
    this.onDisconnect();
  };

  request = (messageType, timeout, message) => {
    const controller = new AbortController();
    // The deadline includes both receiving headers and reading the JSON body.
    const deadline = new Promise((_, reject) => {
      const timer = window.setTimeout(() => {
        reject(new DOMException('Polling request timed out', 'TimeoutError'));
        controller.abort();
      }, timeout);
      this.requests.set(controller, timer);
    });
    const response =
      messageType === 'setup'
        ? fetch(this.target, { signal: controller.signal })
        : postData(
            this.target,
            {
              message_type: messageType,
              sid: this.sid,
              message,
              batch: messageType === 'query' ? this.batch : undefined,
            },
            controller.signal
          );
    return Promise.race([response.then((res) => res.json()), deadline]).finally(
      () => {
        window.clearTimeout(this.requests.get(controller));
        this.requests.delete(controller);
      }
    );
  };

  keepAlive = () => {
    if (
      this.heartbeatsPending >= MAX_HEARTBEATS_PENDING ||
      performance.now() - this.lastHeartbeat < HEARTBEAT_INTERVAL
    ) {
      return;
    }
    this.lastHeartbeat = performance.now();
    this.heartbeatsPending++;
    this.request('heartbeat', HEARTBEAT_TIMEOUT)
      .then((result) => {
        if (!this.closed && !result.success) this.close();
      })
      .catch(() => this.close())
      .finally(() => {
        this.heartbeatsPending--;
      });
  };

  send = (msg) => {
    if (this.closed) return;
    // Wait for the previous command's acknowledgment before sending the next.
    this.lastSend = this.lastSend.then(async () => {
      if (this.closed) return;
      try {
        const result = await this.request('send', SEND_TIMEOUT, msg);
        if (this.closed) return;
        if (!result.success) {
          this.close();
        } else {
          // Query once the current batch has been dispatched.
          this.poll(true);
        }
      } catch {
        // A timed-out command may already have run. Never replay it.
        this.close();
      }
    });
  };

  poll = (followUp = false) => {
    if (this.closed) return;
    // Keep response batches in order, including polls triggered by send().
    // A query stays pending until its body has been read and dispatched.
    if (this.queryPending) {
      // Only send acknowledgments request an immediate follow-up. Timer ticks
      // keep the session alive without draining another batch out of order.
      if (followUp) this.queryAgain = true;
      this.keepAlive();
      return;
    }
    this.queryPending = true;
    this.lastHeartbeat = performance.now();
    // Post message to query possible socket messages
    this.request('query', this.queryTimeout)
      .then(
        (result) => {
          if (this.closed) return;
          if (!result.success) {
            this.close();
          } else {
            dispatchMessages(result.messages, this.onmessage);
            this.batch++;
            this.queryTimeout = QUERY_TIMEOUT;
          }
        },
        (error) => {
          if (error.name === 'TimeoutError') {
            // Retry the same batch. Allow a slow transfer longer on replay.
            // The largest timeout supported by browser timers is 2^31 - 1 ms.
            this.queryTimeout = Math.min(this.queryTimeout * 2, 0x7fffffff);
            this.queryAgain = true;
          } else {
            this.close();
          }
        }
      )
      .finally(() => {
        this.queryPending = false;
        if (!this.closed && this.queryAgain) {
          this.queryAgain = false;
          this.poll();
        }
      });
  };
}

export default Poller;

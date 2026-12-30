import { POLLING_INTERVAL } from '../settings.js';

const HANDSHAKE_TIMEOUT_MS = 10000;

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

function postData(url = ``, data = {}) {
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
    var url = window.location;
    this.target =
      url.protocol + '//' + url.host + correctPathname() + 'socket_wrap';
    this.onmessage = _handleMessage;
    this.closed = false;
    this.handshakeController =
      typeof AbortController !== 'undefined' ? new AbortController() : null;
    this.handshakeTimer = window.setTimeout(() => {
      if (!this.closed) {
        // eslint-disable-next-line no-console
        console.error('[Visdom API] Polling handshake timed out.');
        this.close();
      }
    }, HANDSHAKE_TIMEOUT_MS);
    fetch(
      this.target,
      this.handshakeController
        ? { signal: this.handshakeController.signal }
        : undefined
    )
      .then((res) => {
        if (!res.ok) {
          throw new Error(`HTTP ${res.status}`);
        }
        return res.json();
      })
      .then((data) => {
        window.clearTimeout(this.handshakeTimer);
        if (this.closed) {
          return;
        }
        if (!data || !data.success || !data.sid) {
          // eslint-disable-next-line no-console
          console.error(
            '[Visdom API] Polling handshake failed: missing or unsuccessful session ID.',
            data
          );
          this.close();
          return;
        }
        this.finishSetup(data.sid);
      })
      .catch((err) => {
        window.clearTimeout(this.handshakeTimer);
        if (!this.closed) {
          // eslint-disable-next-line no-console
          console.error('[Visdom API] Polling handshake failed:', err);
          this.close();
        }
      });
  }

  finishSetup = (sid) => {
    this.sid = sid;
    this.poller_id = window.setInterval(() => this.poll(), POLLING_INTERVAL);
    this.onConnect(true);
  };

  close = () => {
    this.closed = true;
    window.clearTimeout(this.handshakeTimer);
    if (this.handshakeController) {
      this.handshakeController.abort();
    }
    this.onDisconnect();
    window.clearInterval(this.poller_id);
  };

  send = (msg) => {
    // Post a messge containing the desired command
    postData(this.target, { message_type: 'send', sid: this.sid, message: msg })
      .then((res) => res.json())
      .then(
        (result) => {
          if (!result.success) {
            this.close();
          } else {
            this.poll(); // Get a response right now if there is one
          }
        },
        () => {
          this.close();
        }
      );
  };

  poll = () => {
    // Post message to query possible socket messages
    postData(this.target, { message_type: 'query', sid: this.sid })
      .then((res) => res.json())
      .then(
        (result) => {
          if (!result.success) {
            this.close();
          } else {
            dispatchMessages(result.messages, this.onmessage);
          }
        },
        () => {
          this.close();
        }
      );
  };
}

export default Poller;

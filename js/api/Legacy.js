import { POLLING_INTERVAL } from '../settings.js';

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

// Give up on a command without an answer, as the next ones wait for it.
const SEND_TIMEOUT = 60 * 1000;
// The same for a query: the server answers one at once, and the next waits.
const QUERY_TIMEOUT = SEND_TIMEOUT;

function postData(url = ``, data = {}, signal = undefined) {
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
    this.closed = false;
    this.lastSend = Promise.resolve();
    this.querying = false;
    this.queryAgain = false;
    this.onConnect = onConnect;
    this.onDisconnect = onDisconnect;
    var url = window.location;
    this.target =
      url.protocol + '//' + url.host + correctPathname() + 'socket_wrap';
    this.onmessage = _handleMessage;
    fetch(this.target)
      .then((res) => {
        return res.json();
      })
      .then((data) => {
        this.finishSetup(data.sid);
      });
  }

  finishSetup = (sid) => {
    this.sid = sid;
    this.poller_id = window.setInterval(() => this.poll(), POLLING_INTERVAL);
    this.onConnect(true);
  };

  close = () => {
    this.closed = true;
    this.onDisconnect();
    window.clearInterval(this.poller_id);
  };

  send = (msg) => {
    // Post a messge containing the desired command, after the previous one is
    // answered: requests sent side by side can arrive in any order.
    this.lastSend = this.lastSend.then(() => {
      if (this.closed) return undefined;
      return postData(
        this.target,
        { message_type: 'send', sid: this.sid, message: msg },
        AbortSignal.timeout(SEND_TIMEOUT)
      )
        .then((res) => res.json())
        .then(
          (result) => {
            if (!result.success) {
              this.close();
            } else if (!this.closed) {
              this.poll(); // Get a response right now if there is one
            }
          },
          () => {
            this.close();
          }
        );
    });
  };

  poll = () => {
    // Post message to query possible socket messages, one query at a time:
    // each takes every message queued so far, so a later query answered first
    // would hand the page newer messages ahead of older ones.
    if (this.closed) return;
    if (this.querying) {
      // Asked again meanwhile, by the timer or after a send: query once more
      // when this one is answered, for what was queued after it was taken.
      this.queryAgain = true;
      return;
    }
    this.querying = true;
    let signal;
    let timer = null;
    if (
      typeof AbortSignal !== 'undefined' &&
      typeof AbortSignal.timeout === 'function'
    ) {
      signal = AbortSignal.timeout(QUERY_TIMEOUT);
    } else {
      // Without AbortSignal.timeout, a timer gives up on the query and closes.
      // The next query still waits for this one to settle.
      const controller =
        typeof AbortController === 'function' ? new AbortController() : null;
      signal = controller ? controller.signal : undefined;
      timer = window.setTimeout(() => {
        if (controller) controller.abort();
        if (!this.closed) this.close();
      }, QUERY_TIMEOUT);
    }
    postData(this.target, { message_type: 'query', sid: this.sid }, signal)
      .then((res) => res.json())
      .then(
        (result) => {
          if (this.closed) return;
          if (!result.success) {
            this.close();
          } else {
            dispatchMessages(result.messages, this.onmessage);
          }
        },
        () => {
          if (!this.closed) this.close();
        }
      )
      .finally(() => {
        window.clearTimeout(timer);
        this.querying = false;
        if (this.queryAgain) {
          this.queryAgain = false;
          this.poll();
        }
      });
  };
}

export default Poller;

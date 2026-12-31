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
      // eslint-disable-next-line no-console
      console.warn('Skipping invalid message:', e.message);
    }
  });
}
    
    
    try {
      handler({ data: msg });
    } catch (e) {
      // eslint-disable-next-line no-console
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
  closed = false;
  readyState = 0; // 0 connecting, 1 open, 3 closed (same values as WebSocket)
  abortController = new AbortController();

  constructor(correctPathname, _handleMessage, onConnect, onDisconnect) {
    this.onConnect = onConnect;
    this.onDisconnect = onDisconnect;
    const url = window.location;
    this.target =
      url.protocol + '//' + url.host + correctPathname() + 'socket_wrap';
    this.onmessage = _handleMessage;

    fetch(this.target, { signal: this.abortController.signal })
      .then((res) => {
        if (!res.ok) {
          throw new Error('HTTP ' + res.status);
        }
        return res.json();
      })
      .then((data) => {
        if (!data || !data.sid) {
          throw new Error('missing sid in socket_wrap response');
        }
        this.finishSetup(data.sid);
      })
      .catch((err) => {
        if (this.closed) {
          return; // aborted by close(), not a real failure
        }
        // eslint-disable-next-line no-console
        console.error('[Visdom API] Poller setup failed:', err);
        this.close();
      });
  }

  finishSetup = (sid) => {
    if (this.closed) {
      return; // disconnected while setup was in flight
    }
    this.sid = sid;
    this.readyState = 1;
    this.poller_id = window.setInterval(() => this.poll(), POLLING_INTERVAL);
    this.onConnect(true);
  };

  close = () => {
    if (this.closed) {
      return;
    }
    this.closed = true;
    this.readyState = 3;
    this.abortController.abort(); // cancel in-flight requests
    window.clearInterval(this.poller_id);
    this.onDisconnect();
  };

  send = (msg) => {
    if (this.closed || this.readyState !== 1) {
      return;
    }
    // Post a message containing the desired command
    postData(
      this.target,
      { message_type: 'send', sid: this.sid, message: msg },
      this.abortController.signal
    )
      .then((res) => res.json())
      .then(
        (result) => {
          if (this.closed) {
            return;
          }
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
    if (this.closed || this.readyState !== 1) {
      return;
    }
    // Post message to query possible socket messages
    postData(
      this.target,
      { message_type: 'query', sid: this.sid },
      this.abortController.signal
    )
      .then((res) => res.json())
      .then(
        (result) => {
          if (this.closed) {
            return;
          }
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

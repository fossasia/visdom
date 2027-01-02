// SPDX-License-Identifier: Apache-2.0
// https://www.apache.org/licenses/LICENSE-2.0

const REFRESH_INTERVAL = 250;
const SNAPSHOT_IDLE_TIMEOUT = 60000;
const INVALID_ENV =
  'Could not load environment: invalid environment JSON format';
const INVALID_COMPARISON =
  'Could not compare environments: invalid environment JSON format';

// HTTP completion and the socket's final layout message may arrive in either
// order. Wait for both before asking the same subscriber for another snapshot.
export default class EnvRequests {
  desired = null;
  active = null;
  pending = null;
  timer = null;
  lastStart = -Infinity;

  request(target, live) {
    if (live && this.desired?.key !== target.key) return;
    if (
      !live &&
      !this.active?.layout &&
      this.active?.target === this.desired &&
      this.desired?.key === target.key
    )
      return;

    if (!live) {
      this.cancelDeferredAction();
      this.desired = target;
    }
    // A live invalidation cannot delay a pending explicit navigation.
    if (!live || !this.pending) {
      this.pending = { target: this.desired, live };
    }
    this.schedule();
  }

  schedule() {
    clearTimeout(this.timer);
    this.timer = null;
    if (!this.pending) return;
    if (this.active) {
      const { target, live } = this.pending;
      if (
        this.active.failed &&
        !this.active.layout &&
        !live &&
        target.selectionKey !== this.active.target.selectionKey
      ) {
        // An explicit navigation can reload on registration with a new SID.
        // The old SID may still receive a snapshot, so it must stay isolated.
        target.reconnect();
      }
      return;
    }
    const delay = this.pending.live
      ? this.lastStart + REFRESH_INTERVAL - Date.now()
      : 0;
    if (delay > 0) {
      this.timer = setTimeout(() => this.schedule(), delay);
      return;
    }
    const { target } = this.pending;
    this.pending = null;
    this.lastStart = Date.now();
    const active = {
      target,
      panes: [],
      layout: false,
      failed: false,
      http: false,
      reloaded: false,
    };
    this.active = active;
    this.restartIdleTimer();
    target.send((ok, lost = false) => {
      if (this.active !== active) return false;
      const current = !this.obsolete;
      if (lost) this.reset();
      else {
        active.http = true;
        if (!ok) active.failed = true;
        if (active.layout) this.finish();
        else {
          this.restartIdleTimer();
          if (active.failed) this.schedule();
        }
      }
      return lost || current;
    });
  }

  get obsolete() {
    return !!this.active && this.active.target !== this.desired;
  }

  restartIdleTimer() {
    const active = this.active;
    clearTimeout(active.timeout);
    active.timeout = setTimeout(() => {
      // Without completion, late frames cannot be correlated safely.
      this.reset();
      active.target.timeout();
    }, SNAPSHOT_IDLE_TIMEOUT);
  }

  receiveReload() {
    const active = this.active;
    if (!active || active.layout || active.reloaded) return;
    active.reloaded = true;
    this.restartIdleTimer();
  }

  receivePane(pane) {
    const active = this.active;
    if (!active || active.layout || pane.command === 'window_update') return;
    if (active.target.compare) {
      if (pane.has_compare !== true || pane.eid !== undefined) return;
      this.restartIdleTimer();
      if (!this.obsolete && !active.failed) active.panes.push(pane);
    } else if (active.reloaded && pane.eid === active.target.eid) {
      // Single-environment snapshots send reload before their full panes.
      // Live panes before this marker cannot be attributed to the snapshot.
      this.restartIdleTimer();
    }
  }

  receiveHandledFailure(message) {
    const active = this.active;
    if (!active || active.layout) return;
    // These targeted server notifications terminate a failed env request.
    const expected = active.target.compare ? INVALID_COMPARISON : INVALID_ENV;
    if (message !== expected) return;
    active.failed = true;
    this.receiveLayout();
  }

  receiveLayout(apply) {
    const active = this.active;
    if (!active || active.layout) return;
    active.layout = true;
    active.apply = apply;
    if (active.http) this.finish();
    else this.restartIdleTimer();
  }

  finish() {
    const active = this.active;
    clearTimeout(active.timeout);
    try {
      // A proxy can fail the POST even after the layout has arrived.
      if (!this.obsolete && !active.failed) {
        active.apply(active.target.compare ? active.panes : null);
      }
    } finally {
      this.active = null;
      active.afterSnapshot?.(true);
      this.schedule();
    }
  }

  invalidate() {
    clearTimeout(this.timer);
    this.desired = this.pending = this.timer = null;
    this.cancelDeferredAction();
  }

  cancelDeferredAction() {
    if (!this.active?.afterSnapshot) return;
    const callback = this.active.afterSnapshot;
    this.active.afterSnapshot = null;
    callback(false);
  }

  afterSnapshot(callback) {
    if (this.active) {
      this.active.afterSnapshot = callback;
    } else {
      callback(true);
    }
  }

  reset() {
    clearTimeout(this.active?.timeout);
    this.active = null;
    this.invalidate();
    this.lastStart = -Infinity;
  }
}

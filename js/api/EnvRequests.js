// SPDX-License-Identifier: Apache-2.0
// https://www.apache.org/licenses/LICENSE-2.0

const REFRESH_INTERVAL = 250;
const RESPONSE_TIMEOUT = 60000;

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

    if (!live) this.desired = target;
    // A live invalidation cannot delay a pending explicit navigation.
    if (!live || !this.pending) {
      this.pending = { target: this.desired, live };
    }
    this.schedule();
  }

  schedule() {
    clearTimeout(this.timer);
    this.timer = null;
    if (this.active || !this.pending) return;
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
      http: false,
      timeout: setTimeout(() => {
        // Without the boundary, late frames cannot be correlated safely.
        this.reset();
        target.timeout();
      }, RESPONSE_TIMEOUT),
    };
    this.active = active;
    target.send((ok, lost = false) => {
      if (this.active !== active) return false;
      const current = !this.obsolete;
      if (lost) this.reset();
      else {
        active.http = true;
        if (!ok || active.layout) this.finish();
      }
      return lost || current;
    });
  }

  get obsolete() {
    return !!this.active && this.active.target !== this.desired;
  }

  receivePane(pane) {
    if (!this.obsolete && this.active?.target.compare && !this.active.layout) {
      this.active.panes.push(pane);
    }
  }

  receiveLayout(apply) {
    const active = this.active;
    if (!active || active.layout) return;
    active.layout = true;
    if (!this.obsolete) apply(active.target.compare ? active.panes : null);
    if (this.active === active && active.http) this.finish();
  }

  finish() {
    clearTimeout(this.active.timeout);
    this.active = null;
    this.schedule();
  }

  reset() {
    clearTimeout(this.timer);
    clearTimeout(this.active?.timeout);
    this.desired = this.active = this.pending = this.timer = null;
    this.lastStart = -Infinity;
  }
}
